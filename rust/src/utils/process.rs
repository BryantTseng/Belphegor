//! Per-card process supervision, mirroring `providers/common.py::ProcRegistry`
//! and the essentials of `providers/streaming.py`.
//!
//! Every agent CLI runs in its own process group (`process_group(0)`), so one
//! card's turn can be interrupted without touching another card. `kill_card`
//! sends `SIGTERM` to the group, waits up to `grace` seconds, then escalates to
//! `SIGKILL` (and stops a known Docker container first).

use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdout, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const SIGTERM: i32 = 15;
const SIGKILL: i32 = 9;
const ESRCH: i32 = 3;
const POLL_INTERVAL: Duration = Duration::from_millis(50);

unsafe extern "C" {
    fn killpg(pgrp: i32, sig: i32) -> i32;
}

/// `providers.common.COMMON_SECRET_KEYS`: stripped from inherited environments.
pub const COMMON_SECRET_KEYS: &[&str] = &[
    "PLANKA_API_KEY",
    "PLANKA_BOT_API_KEY",
    "PLANKA_DB_PASSWORD",
    "PLANKA_SECRET_KEY",
    "PLANKA_ADMIN_PASSWORD",
    "VIKUNJA_TOKEN",
    "WEBHOOK_SECRET",
    "BOT_TOKEN",
    "BOT_PASSWORD",
    "CLAUDE_OAUTH_TOKEN",
    "TEAMS_WEBHOOK_URL",
    "OPENROUTER_API_KEY",
];

/// `providers.__init__.cwd_env`: pin `PWD` to `cwd` and drop `OLDPWD`.
pub fn cwd_env(env: &HashMap<String, String>, cwd: &Path) -> HashMap<String, String> {
    let mut out = env.clone();
    out.insert("PWD".to_string(), cwd.display().to_string());
    out.remove("OLDPWD");
    out
}

/// Remove the bridge's secret-bearing variables (`COMMON_SECRET_KEYS`).
pub fn scrub_secret_env(env: &mut HashMap<String, String>) {
    for key in COMMON_SECRET_KEYS {
        env.remove(*key);
    }
}

/// `providers.common.kill_proc_group`: `docker kill` (optional) plus `SIGKILL`.
pub fn kill_proc_group(pid: i32, container: Option<&str>) {
    if let Some(container) = container {
        docker_kill(container);
    }
    signal_group(pid, SIGKILL);
}

/// Send `sig` to the process group led by `pid`, swallowing `ESRCH`.
fn signal_group(pid: i32, sig: i32) {
    if pid <= 0 {
        return;
    }
    // SAFETY: killpg reads only the group id and the signal number.
    let rc = unsafe { killpg(pid, sig) };
    if rc != 0 && io::Error::last_os_error().raw_os_error() != Some(ESRCH) {
        tracing::debug!(pid, sig, "killpg failed");
    }
}

fn docker_kill(container: &str) {
    let _ = Command::new("docker")
        .args(["kill", container])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}

fn child_exited(child: &Arc<Mutex<Child>>) -> bool {
    match child.lock().unwrap().try_wait() {
        Ok(Some(_)) => true,
        Ok(None) => false,
        Err(_) => true,
    }
}

struct Entry {
    child: Arc<Mutex<Child>>,
    card_id: Option<String>,
    container: Option<String>,
}

/// Thread-safe registry of live agent processes, scoped per card.
#[derive(Default)]
pub struct ProcRegistry {
    inner: Mutex<HashMap<i32, Entry>>,
}

impl ProcRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Register `child` under `card_id` (and its container, when given).
    pub fn add(
        &self,
        child: Arc<Mutex<Child>>,
        card_id: Option<String>,
        container: Option<String>,
    ) {
        let pid = child.lock().unwrap().id() as i32;
        self.inner.lock().unwrap().insert(
            pid,
            Entry {
                child,
                card_id,
                container,
            },
        );
    }

    /// Remove a process by pid; unknown pids are a no-op.
    pub fn discard(&self, pid: i32) {
        self.inner.lock().unwrap().remove(&pid);
    }

    /// True when any registered process belongs to `card_id`.
    pub fn has_card(&self, card_id: Option<&str>) -> bool {
        let Some(wanted) = card_id else {
            return false;
        };
        self.inner
            .lock()
            .unwrap()
            .values()
            .any(|entry| entry.card_id.as_deref() == Some(wanted))
    }

    /// Terminate every process of `card_id`; returns how many were signalled.
    ///
    /// `SIGTERM` (and `docker kill`) first, a shared `grace` deadline, then
    /// `SIGKILL` for survivors. Other cards are never touched.
    pub fn kill_card(&self, card_id: Option<&str>, grace: f64) -> usize {
        let Some(wanted) = card_id else {
            return 0;
        };
        let targets: Vec<(i32, Arc<Mutex<Child>>, Option<String>)> = {
            let inner = self.inner.lock().unwrap();
            inner
                .iter()
                .filter(|(_pid, entry)| entry.card_id.as_deref() == Some(wanted))
                .map(|(pid, entry)| (*pid, Arc::clone(&entry.child), entry.container.clone()))
                .collect()
        };
        if targets.is_empty() {
            return 0;
        }

        for (pid, _child, container) in &targets {
            if let Some(container) = container {
                docker_kill(container);
            }
            signal_group(*pid, SIGTERM);
        }

        let deadline = Instant::now() + Duration::from_secs_f64(grace.max(0.0));
        loop {
            if targets.iter().all(|(_, child, _)| child_exited(child)) {
                break;
            }
            if Instant::now() >= deadline {
                break;
            }
            thread::sleep(POLL_INTERVAL);
        }

        for (pid, child, _container) in &targets {
            if !child_exited(child) {
                signal_group(*pid, SIGKILL);
            }
        }
        targets.len()
    }

    pub fn len(&self) -> usize {
        self.inner.lock().unwrap().len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn contains(&self, pid: i32) -> bool {
        self.inner.lock().unwrap().contains_key(&pid)
    }

    pub fn pids(&self) -> Vec<i32> {
        let mut pids: Vec<i32> = self.inner.lock().unwrap().keys().copied().collect();
        pids.sort_unstable();
        pids
    }
}

/// Everything needed to spawn one streamed agent process.
pub struct StreamSpec {
    pub cmd: Vec<String>,
    pub cwd: PathBuf,
    pub env: HashMap<String, String>,
    pub timeout: Duration,
    pub card_id: Option<String>,
    pub container: Option<String>,
    pub stdin_text: Option<String>,
    pub source_roots: Vec<PathBuf>,
    pub readonly_roots: Vec<PathBuf>,
}

/// A spawned process whose stdout streams, stderr is buffered privately, and a
/// watchdog enforces the wall-clock timeout.
pub struct StreamProcess {
    pid: i32,
    child: Arc<Mutex<Child>>,
    stdout: Option<ChildStdout>,
    stderr_file: File,
    timed_out: Arc<AtomicBool>,
    cmd: Vec<String>,
    timeout: Duration,
    container: Option<String>,
    cancel: Option<mpsc::Sender<()>>,
    registry: Option<Arc<ProcRegistry>>,
}

/// Spawn `spec.cmd` in its own process group and arm the timeout watchdog.
pub fn spawn_stream(
    spec: StreamSpec,
    registry: Option<Arc<ProcRegistry>>,
) -> io::Result<StreamProcess> {
    if spec.cmd.is_empty() {
        return Err(io::Error::new(io::ErrorKind::InvalidInput, "empty command"));
    }
    let stderr_file = anonymous_temp_file()?;
    let stderr_child = stderr_file.try_clone()?;
    let env = cwd_env(&spec.env, &spec.cwd);
    let mut command = crate::sandbox::build_command(&crate::sandbox::SandboxSpec {
        cmd: &spec.cmd,
        cwd: &spec.cwd,
        env: &spec.env,
        source_roots: &spec.source_roots,
        readonly_roots: &spec.readonly_roots,
    })?;
    command
        .current_dir(&spec.cwd)
        .env_clear()
        .envs(&env)
        .stdout(Stdio::piped())
        .stderr(Stdio::from(stderr_child))
        .stdin(if spec.stdin_text.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .process_group(0);
    let mut child = command.spawn()?;
    let pid = child.id() as i32;
    let stdout = child.stdout.take();
    if let Some(text) = spec.stdin_text.as_deref()
        && let Some(mut stdin) = child.stdin.take()
    {
        stdin.write_all(text.as_bytes())?;
    }
    let child = Arc::new(Mutex::new(child));
    if let Some(registry) = &registry {
        registry.add(
            Arc::clone(&child),
            spec.card_id.clone(),
            spec.container.clone(),
        );
    }

    let timed_out = Arc::new(AtomicBool::new(false));
    let (cancel, receiver) = mpsc::channel::<()>();
    let watchdog_child = Arc::clone(&child);
    let watchdog_flag = Arc::clone(&timed_out);
    let container = spec.container.clone();
    thread::spawn(move || {
        if let Err(mpsc::RecvTimeoutError::Timeout) = receiver.recv_timeout(spec.timeout) {
            watchdog_flag.store(true, Ordering::SeqCst);
            if let Some(container) = container.as_deref() {
                docker_kill(container);
            }
            signal_group(pid, SIGKILL);
            // Reap so the caller's wait cannot block on an already killed child.
            let _ = watchdog_child.lock().unwrap().wait();
        }
    });

    Ok(StreamProcess {
        pid,
        child,
        stdout,
        stderr_file,
        timed_out,
        cmd: spec.cmd,
        timeout: spec.timeout,
        container: spec.container,
        cancel: Some(cancel),
        registry,
    })
}

impl StreamProcess {
    pub fn pid(&self) -> i32 {
        self.pid
    }

    pub fn cmd(&self) -> &[String] {
        &self.cmd
    }

    pub fn timeout(&self) -> Duration {
        self.timeout
    }

    pub fn timed_out(&self) -> bool {
        self.timed_out.load(Ordering::SeqCst)
    }

    pub fn stdout(&mut self) -> Option<&mut ChildStdout> {
        self.stdout.as_mut()
    }

    pub fn try_wait(&self) -> io::Result<Option<ExitStatus>> {
        self.child.lock().unwrap().try_wait()
    }

    pub fn wait(&self) -> io::Result<ExitStatus> {
        self.child.lock().unwrap().wait()
    }

    /// Kill the whole process group (and container, when known).
    pub fn kill(&self) {
        kill_proc_group(self.pid, self.container.as_deref());
    }

    /// Read the buffered stderr tail (the file is private and already unlinked).
    pub fn read_stderr(&self) -> String {
        let mut file = &self.stderr_file;
        if file.seek(SeekFrom::Start(0)).is_err() {
            return String::new();
        }
        let mut out = String::new();
        let _ = file.read_to_string(&mut out);
        out
    }
}

impl Drop for StreamProcess {
    fn drop(&mut self) {
        // Dropping the sender wakes the watchdog immediately instead of at the
        // timeout, matching Python's `timer.cancel()`.
        self.cancel.take();
        if let Some(registry) = &self.registry {
            registry.discard(self.pid);
        }
    }
}

/// A read/write temp file, unlinked right after opening so it is anonymous.
fn anonymous_temp_file() -> io::Result<File> {
    let unique = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    let name = format!(".belphegor-stderr-{}-{unique:x}", std::process::id());
    let path = std::env::temp_dir().join(name);
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)?;
    let _ = fs::remove_file(&path);
    Ok(file)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn spawn_script(script: &str) -> (Arc<Mutex<Child>>, i32) {
        let child = Command::new("/bin/sh")
            .arg("-c")
            .arg(script)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .process_group(0)
            .spawn()
            .expect("spawn test script");
        let pid = child.id() as i32;
        (Arc::new(Mutex::new(child)), pid)
    }

    fn proc_alive(pid: i32) -> bool {
        let Ok(text) = fs::read_to_string(format!("/proc/{pid}/stat")) else {
            return false;
        };
        let state = text
            .rsplit_once(')')
            .and_then(|(_comm, rest)| rest.trim_start().chars().next());
        !matches!(state, None | Some('Z') | Some('X'))
    }

    fn wait_dead(pid: i32, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if !proc_alive(pid) {
                return true;
            }
            thread::sleep(Duration::from_millis(20));
        }
        !proc_alive(pid)
    }

    fn wait_for_file(path: &Path) -> String {
        let deadline = Instant::now() + Duration::from_secs(3);
        while Instant::now() < deadline {
            if let Ok(text) = fs::read_to_string(path)
                && !text.trim().is_empty()
            {
                return text.trim().to_string();
            }
            thread::sleep(Duration::from_millis(20));
        }
        panic!("pid file never appeared");
    }

    #[test]
    fn add_discard_and_card_membership() {
        let registry = ProcRegistry::new();
        let (a, a_pid) = spawn_script("sleep 30");
        let (b, b_pid) = spawn_script("sleep 30");
        registry.add(Arc::clone(&a), Some("A".to_string()), None);
        registry.add(Arc::clone(&b), Some("B".to_string()), None);
        assert_eq!(registry.len(), 2);
        assert!(registry.contains(a_pid));
        assert!(registry.contains(b_pid));
        assert!(registry.has_card(Some("A")));
        assert!(!registry.has_card(Some("missing")));
        assert!(!registry.has_card(None));

        registry.discard(a_pid);
        assert_eq!(registry.len(), 1);
        assert!(!registry.contains(a_pid));
        registry.discard(a_pid);
        registry.discard(999_999);
        assert_eq!(registry.len(), 1);

        assert_eq!(registry.kill_card(Some("B"), 1.0), 1);
        assert!(!proc_alive(b_pid));
        registry.discard(a_pid);
        registry.discard(b_pid);
        assert!(registry.is_empty());
    }

    #[test]
    fn kill_card_signals_only_that_card() {
        let registry = ProcRegistry::new();
        let (a, a_pid) = spawn_script("sleep 30");
        let (b, b_pid) = spawn_script("sleep 30");
        registry.add(Arc::clone(&a), Some("A".to_string()), None);
        registry.add(Arc::clone(&b), Some("B".to_string()), None);

        assert_eq!(registry.kill_card(Some("A"), 1.0), 1);
        assert!(!proc_alive(a_pid));
        assert!(proc_alive(b_pid));
        assert!(registry.has_card(Some("B")));

        assert_eq!(registry.kill_card(None, 0.0), 0);
        assert_eq!(registry.kill_card(Some("missing"), 0.0), 0);
        registry.kill_card(Some("B"), 1.0);
    }

    #[test]
    fn kill_card_escalates_to_sigkill_for_term_ignoring_groups() {
        let dir = tempfile::tempdir().unwrap();
        let pid_file = dir.path().join("grandchild.pid");
        let script = format!(
            "trap '' TERM; sleep 30 & echo $! > '{}'; wait",
            pid_file.display()
        );
        let registry = ProcRegistry::new();
        let (child, pid) = spawn_script(&script);
        registry.add(Arc::clone(&child), Some("A".to_string()), None);

        let grandchild: i32 = wait_for_file(&pid_file).parse().unwrap();
        assert!(proc_alive(grandchild));

        let started = Instant::now();
        assert_eq!(registry.kill_card(Some("A"), 0.2), 1);
        assert!(started.elapsed() >= Duration::from_millis(200));
        assert!(wait_dead(pid, Duration::from_secs(2)));
        assert!(wait_dead(grandchild, Duration::from_secs(2)));
        registry.discard(pid);
    }

    #[test]
    fn spawn_stream_pipes_stdout_buffers_stderr_and_registers() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Arc::new(ProcRegistry::new());
        let mut stream = spawn_stream(
            StreamSpec {
                cmd: vec![
                    "/bin/sh".to_string(),
                    "-c".to_string(),
                    "echo out; echo boom >&2".to_string(),
                ],
                cwd: dir.path().to_path_buf(),
                env: HashMap::new(),
                timeout: Duration::from_secs(10),
                card_id: Some("A".to_string()),
                container: None,
                stdin_text: None,
                source_roots: Vec::new(),
                readonly_roots: Vec::new(),
            },
            Some(Arc::clone(&registry)),
        )
        .unwrap();

        assert_eq!(stream.cmd()[0], "/bin/sh");
        assert!(registry.has_card(Some("A")));
        let mut stdout = String::new();
        stream
            .stdout()
            .unwrap()
            .read_to_string(&mut stdout)
            .unwrap();
        assert_eq!(stdout.trim(), "out");
        stream.wait().unwrap();
        assert!(stream.read_stderr().contains("boom"));
        assert!(!stream.timed_out());

        let pid = stream.pid();
        drop(stream);
        assert!(!registry.contains(pid));
        assert!(!registry.has_card(Some("A")));
    }

    #[test]
    fn spawn_stream_accepts_source_root_and_allows_worktree_writes() {
        let dir = tempfile::tempdir().unwrap();
        let mut stream = spawn_stream(
            StreamSpec {
                cmd: vec![
                    "/bin/sh".to_string(),
                    "-c".to_string(),
                    "printf ok > marker.txt; cat marker.txt".to_string(),
                ],
                cwd: dir.path().to_path_buf(),
                env: HashMap::from([(
                    "PATH".to_string(),
                    std::env::var("PATH").unwrap_or_default(),
                )]),
                timeout: Duration::from_secs(10),
                card_id: None,
                container: None,
                stdin_text: None,
                source_roots: vec![dir.path().to_path_buf()],
                readonly_roots: Vec::new(),
            },
            None,
        )
        .unwrap();
        let mut stdout = String::new();
        stream
            .stdout()
            .unwrap()
            .read_to_string(&mut stdout)
            .unwrap();
        assert!(stream.wait().unwrap().success());
        assert_eq!(stdout, "ok");
        assert_eq!(
            fs::read_to_string(dir.path().join("marker.txt")).unwrap(),
            "ok"
        );
    }

    #[test]
    fn wall_timeout_kills_the_group_and_sets_the_flag() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Arc::new(ProcRegistry::new());
        let stream = spawn_stream(
            StreamSpec {
                cmd: vec![
                    "/bin/sh".to_string(),
                    "-c".to_string(),
                    "sleep 30".to_string(),
                ],
                cwd: dir.path().to_path_buf(),
                env: HashMap::new(),
                timeout: Duration::from_millis(150),
                card_id: Some("A".to_string()),
                container: None,
                stdin_text: None,
                source_roots: Vec::new(),
                readonly_roots: Vec::new(),
            },
            Some(Arc::clone(&registry)),
        )
        .unwrap();
        let pid = stream.pid();

        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline && !stream.timed_out() {
            thread::sleep(Duration::from_millis(20));
        }
        assert!(stream.timed_out());
        stream.wait().unwrap();
        assert!(wait_dead(pid, Duration::from_secs(2)));
    }

    #[test]
    fn cwd_env_pins_pwd_and_drops_oldpwd() {
        let env = HashMap::from([
            ("PWD".to_string(), "/wrong".to_string()),
            ("OLDPWD".to_string(), "/old".to_string()),
            ("KEEP".to_string(), "yes".to_string()),
        ]);
        let out = cwd_env(&env, Path::new("/work/tree"));
        assert_eq!(out["PWD"], "/work/tree");
        assert!(!out.contains_key("OLDPWD"));
        assert_eq!(out["KEEP"], "yes");
    }

    #[test]
    fn secret_env_keys_are_stripped() {
        let mut env = HashMap::from([
            ("WEBHOOK_SECRET".to_string(), "s".to_string()),
            ("PLANKA_API_KEY".to_string(), "k".to_string()),
            ("PATH".to_string(), "/bin".to_string()),
        ]);
        scrub_secret_env(&mut env);
        assert_eq!(env.len(), 1);
        assert_eq!(env["PATH"], "/bin");
    }
}
