//! Process-wide runtime state: board/journal/liveness/procs/jobs plus the
//! per-card steering and cancellation maps (`runtime.py`).

use std::collections::{BTreeMap, HashMap};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, RwLock};

use crate::config::Config;
use crate::jobs::JobManager;
use crate::live_transcript::LiveTranscriptStore;
use crate::liveness::Liveness;
use crate::process::ProcRegistry;
use crate::repository::board_ops::Board;
use crate::repository::journal::Journal;

/// One queued steering comment from an Interrupt & send.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SteerItem {
    pub comment_id: String,
    pub text: String,
}

fn card_key(card_id: &str) -> Option<String> {
    let text = card_id.trim();
    (!text.is_empty()).then(|| text.to_string())
}

/// Effective provider/model settings for one run, turn or audit. Captured at
/// start so a settings save cannot change an in-flight run mid-turn.
#[derive(Clone, Debug)]
pub struct LiveSnapshot {
    pub env: HashMap<String, String>,
    pub agent: String,
}

impl LiveSnapshot {
    /// A config clone with the snapshot's provider selected for prompt/helper
    /// code that still reads `Config::agent`.
    pub fn config(&self, base: &Config) -> Config {
        let mut config = base.clone();
        config.agent = self.agent.clone();
        config
    }
}

/// Shared mutable state owned by the runner and read by the API layer.
pub struct Runtime {
    pub config: Config,
    /// Base env/default state: `apply_runtime_env` plus process/config env, with
    /// no live SQLite overrides merged in.
    pub env: HashMap<String, String>,
    /// Shared live snapshot: base env/TOML defaults plus SQLite overrides.
    live_state: RwLock<LiveSnapshot>,
    pub board: Board,
    pub journal: Journal,
    pub liveness: Liveness,
    pub procs: Arc<ProcRegistry>,
    pub live: Arc<LiveTranscriptStore>,
    pub jobs: Arc<JobManager>,
    pub active_jobs: Arc<Mutex<HashMap<String, String>>>,
    cancel: Arc<Mutex<HashMap<String, String>>>,
    steer_inbox: Mutex<HashMap<String, Vec<SteerItem>>>,
    shutdown: Arc<AtomicBool>,
    force: Arc<AtomicBool>,
    shutdown_reason: Mutex<String>,
}

impl Runtime {
    pub fn new(
        config: Config,
        mut env: HashMap<String, String>,
        active_jobs: Arc<Mutex<HashMap<String, String>>>,
    ) -> Arc<Self> {
        // Keep the base env free of live overrides; only the shared snapshot
        // merges them so deleting an override restores the TOML/env default.
        config.apply_runtime_env(&mut env);
        let live_state = live_snapshot_for(&config, &env);
        let timeout = config.run_timeout as f64;
        let journal = Journal::new(config.state_root.clone(), timeout);
        let liveness = Liveness::new(config.state_root.clone(), timeout);
        let procs = Arc::new(ProcRegistry::new());
        let live = Arc::new(LiveTranscriptStore::new());
        let shutdown = Arc::new(AtomicBool::new(false));
        let force = Arc::new(AtomicBool::new(false));
        let jobs = JobManager::new(
            config.max_concurrent.max(1) as usize,
            Arc::clone(&active_jobs),
            Arc::clone(&shutdown),
        );
        let board = Board::new(&config);
        Arc::new(Self {
            config,
            env,
            live_state: RwLock::new(live_state),
            board,
            journal,
            liveness,
            procs,
            live,
            jobs,
            active_jobs,
            cancel: Arc::new(Mutex::new(HashMap::new())),
            steer_inbox: Mutex::new(HashMap::new()),
            shutdown,
            force,
            shutdown_reason: Mutex::new("stop".to_string()),
        })
    }

    // ---- live provider/model snapshot -----------------------------------

    pub fn live_snapshot(&self) -> LiveSnapshot {
        self.live_state
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone()
    }

    pub fn live_agent(&self) -> String {
        self.live_snapshot().agent
    }

    /// Reload SQLite overrides after a settings save and publish a new shared
    /// snapshot; runs already holding their own clone keep their old values.
    pub fn refresh_live_settings(&self) {
        let snapshot = live_snapshot_for(&self.config, &self.env);
        *self
            .live_state
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = snapshot;
    }

    // ---- steering / cancellation ----------------------------------------

    pub fn queue_steer(&self, card_id: &str, comment_id: &str, text: &str) {
        let Some(key) = card_key(card_id) else {
            return;
        };
        self.steer_inbox
            .lock()
            .unwrap()
            .entry(key)
            .or_default()
            .push(SteerItem {
                comment_id: comment_id.to_string(),
                text: text.to_string(),
            });
    }

    pub fn peek_steer(&self, card_id: &str) -> Vec<SteerItem> {
        let Some(key) = card_key(card_id) else {
            return Vec::new();
        };
        self.steer_inbox
            .lock()
            .unwrap()
            .get(&key)
            .cloned()
            .unwrap_or_default()
    }

    /// Atomically drain queued steering items. With `items`, only matching
    /// `(comment_id, text)` entries are removed; anything queued after the read
    /// stays for the next turn.
    pub fn take_steer(&self, card_id: &str, items: Option<&[SteerItem]>) -> Vec<SteerItem> {
        let Some(key) = card_key(card_id) else {
            return Vec::new();
        };
        let mut inbox = self.steer_inbox.lock().unwrap();
        let queued = inbox.get(&key).cloned().unwrap_or_default();
        match items {
            None => {
                inbox.remove(&key);
                queued
            }
            Some(wanted) => {
                let wanted_set: std::collections::HashSet<(String, String)> = wanted
                    .iter()
                    .map(|item| (item.comment_id.clone(), item.text.clone()))
                    .collect();
                let mut removed = Vec::new();
                let mut kept = Vec::new();
                for entry in queued {
                    if wanted_set.contains(&(entry.comment_id.clone(), entry.text.clone())) {
                        removed.push(entry);
                    } else {
                        kept.push(entry);
                    }
                }
                if kept.is_empty() {
                    inbox.remove(&key);
                } else {
                    inbox.insert(key, kept);
                }
                removed
            }
        }
    }

    pub fn cancel_card(&self, card_id: &str, reason: &str) {
        let Some(key) = card_key(card_id) else {
            return;
        };
        let normalized = if reason.trim().eq_ignore_ascii_case("stop") {
            "stop"
        } else {
            "steer"
        };
        self.cancel
            .lock()
            .unwrap()
            .insert(key, normalized.to_string());
    }

    pub fn cancel_reason(&self, card_id: &str) -> Option<String> {
        let key = card_key(card_id)?;
        self.cancel.lock().unwrap().get(&key).cloned()
    }

    pub fn is_cancelled(&self, card_id: &str) -> bool {
        self.cancel_reason(card_id).is_some()
    }

    pub fn clear_cancel(&self, card_id: &str) {
        if let Some(key) = card_key(card_id) {
            self.cancel.lock().unwrap().remove(&key);
        }
    }

    /// Shared cancel map handle for provider `cancelled` callbacks.
    pub fn cancel_handle(&self) -> Arc<Mutex<HashMap<String, String>>> {
        Arc::clone(&self.cancel)
    }

    // ---- processes -------------------------------------------------------

    pub fn kill_card_procs(&self, card_id: &str) -> usize {
        let Some(key) = card_key(card_id) else {
            return 0;
        };
        self.procs.kill_card(Some(&key), 5.0)
    }

    pub fn has_procs(&self, card_id: &str) -> bool {
        let Some(key) = card_key(card_id) else {
            return false;
        };
        self.procs.has_card(Some(&key))
    }

    // ---- active job / liveness ------------------------------------------

    pub fn active_kinds(&self) -> BTreeMap<String, String> {
        let map: BTreeMap<String, String> = self
            .active_jobs
            .lock()
            .unwrap()
            .iter()
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        self.liveness.active_kinds(&map)
    }

    pub fn active_kind(&self, card_id: &str) -> Option<String> {
        let map: BTreeMap<String, String> = self
            .active_jobs
            .lock()
            .unwrap()
            .iter()
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        self.liveness.active_kind(card_id, &map)
    }

    pub fn queued_ids(&self) -> std::collections::HashSet<String> {
        self.jobs.queued_ids()
    }

    // ---- shutdown --------------------------------------------------------

    pub const EXIT_RELOAD: i32 = 3;

    pub fn shutdown(&self) {
        self.shutdown.store(true, Ordering::SeqCst);
        self.jobs.shutdown();
    }

    pub fn is_shutdown(&self) -> bool {
        self.shutdown.load(Ordering::SeqCst)
    }

    pub fn shutdown_reason(&self) -> String {
        self.shutdown_reason
            .lock()
            .unwrap_or_else(|err| err.into_inner())
            .clone()
    }

    pub fn set_shutdown_reason(&self, reason: &str) {
        *self
            .shutdown_reason
            .lock()
            .unwrap_or_else(|err| err.into_inner()) = reason.to_string();
    }

    /// `runtime.request_service_action` plus the graceful-drain flag and
    /// `status.shutting_down` bit used by `/api/status` and the webhook 503.
    pub fn request_service_action(&self, action: &str) -> Result<&'static str, String> {
        match action {
            "restart" => {
                self.set_shutdown_reason("reload");
                self.shutdown();
                crate::status::set_shutting_down(true);
                Ok("Restarting Belphegor after active runs finish...")
            }
            "stop" => {
                self.set_shutdown_reason("stop");
                self.shutdown();
                crate::status::set_shutting_down(true);
                Ok("Stopping Belphegor after active runs finish...")
            }
            other => Err(format!(
                "Unsupported service action: {}",
                crate::repository::db::py_repr_str(other)
            )),
        }
    }

    /// Exit status for `main` after the HTTP server drains: 3 reload, else 0.
    pub fn exit_code(&self) -> i32 {
        if self.shutdown_reason() == "reload" {
            Self::EXIT_RELOAD
        } else {
            0
        }
    }

    /// Wait up to `timeout` for shutdown (polling keeps the runtime free of a
    /// second condvar shared with `JobManager`).
    pub fn wait_for_shutdown(&self, timeout: std::time::Duration) {
        let deadline = std::time::Instant::now() + timeout;
        while !self.is_shutdown() {
            let now = std::time::Instant::now();
            if now >= deadline {
                break;
            }
            std::thread::sleep((deadline - now).min(std::time::Duration::from_millis(200)));
        }
    }

    pub fn force(&self) -> bool {
        self.force.load(Ordering::SeqCst)
    }

    pub fn set_force(&self, value: bool) {
        self.force.store(value, Ordering::SeqCst);
    }
}

fn live_snapshot_for(config: &Config, base_env: &HashMap<String, String>) -> LiveSnapshot {
    let mut env = base_env.clone();
    // Config TOML is the default layer even when a caller built Runtime from a
    // bare env map; live overrides win over both.
    for (key, value) in crate::settings::read_config_values(&config.config_file) {
        if crate::repository::runtime_settings::is_live_key(&key) {
            env.insert(key, value);
        }
    }
    for (key, value) in crate::repository::runtime_settings::load_overrides(&config.db_path) {
        env.insert(key, value);
    }
    let agent = env
        .get("BELPHEGOR_AGENT_PROVIDER")
        .map(|value| value.trim())
        .filter(|value| !value.is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| config.agent.trim().to_string());
    LiveSnapshot { env, agent }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    fn test_runtime() -> Arc<Runtime> {
        let config = Config::resolve(&HashMap::new(), Path::new("/nonexistent/config.toml"));
        Runtime::new(config, HashMap::new(), Arc::new(Mutex::new(HashMap::new())))
    }

    #[test]
    fn steer_identity_take_removes_only_the_prompted_items() {
        let rt = test_runtime();
        rt.queue_steer("c1", "1", "first");
        rt.queue_steer("c1", "2", "second");
        let peeked = rt.peek_steer("c1");
        assert_eq!(peeked.len(), 2);

        let wanted = vec![SteerItem {
            comment_id: "1".into(),
            text: "first".into(),
        }];
        let removed = rt.take_steer("c1", Some(&wanted));
        assert_eq!(removed, wanted);
        // The unprompted item stays for the next turn.
        assert_eq!(
            rt.peek_steer("c1"),
            vec![SteerItem {
                comment_id: "2".into(),
                text: "second".into()
            }]
        );
        assert_eq!(
            rt.take_steer("c1", None),
            vec![SteerItem {
                comment_id: "2".into(),
                text: "second".into()
            }]
        );
        assert!(rt.peek_steer("c1").is_empty());
    }

    #[test]
    fn take_steer_keeps_items_queued_after_the_prompt_read() {
        let rt = test_runtime();
        rt.queue_steer("c1", "1", "first");
        let taken = rt.take_steer(
            "c1",
            Some(&[SteerItem {
                comment_id: "1".into(),
                text: "first".into(),
            }]),
        );
        assert_eq!(taken.len(), 1);
        rt.queue_steer("c1", "2", "late");
        let removed = rt.take_steer(
            "c1",
            Some(&[SteerItem {
                comment_id: "1".into(),
                text: "first".into(),
            }]),
        );
        assert!(removed.is_empty());
        assert_eq!(rt.peek_steer("c1").len(), 1);
    }

    #[test]
    fn cancel_normalizes_stop_and_clears() {
        let rt = test_runtime();
        rt.cancel_card("c1", "STOP");
        assert_eq!(rt.cancel_reason("c1").as_deref(), Some("stop"));
        rt.cancel_card("c2", "anything");
        assert_eq!(rt.cancel_reason("c2").as_deref(), Some("steer"));
        assert!(rt.is_cancelled("c1"));
        rt.clear_cancel("c1");
        assert!(!rt.is_cancelled("c1"));
        rt.cancel_card("   ", "stop");
        assert!(rt.cancel_reason("").is_none());
    }

    #[test]
    fn card_key_normalizes_blank_ids() {
        assert_eq!(card_key("  c1 "), Some("c1".to_string()));
        assert_eq!(card_key("   "), None);
        assert_eq!(card_key(""), None);
    }
}
