//! Workspace preparation, branch renaming and git footer helpers for the
//! Phase-3 runner, mirroring `belphegor/workspace.py`.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use serde::{Deserialize, Serialize};

use crate::config::Config;
use crate::db;
use crate::preview_support::{
    RepoCtx, RepoEntry, TaskRow, preview_workspace, resolve_workdir, workspace_mode_of,
};

const RESERVED_BRANCH_NAMES: [&str; 5] = ["main", "master", "trunk", "head", "detached"];
const BRANCH_SLUG_MAX: usize = 48;

/// Full Python `repo_ctx` shape for a provisioned workspace, including the
/// source repo and per-sub-repo worktree paths that `preview_support::RepoCtx`
/// (a read-only preview type) deliberately omits.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OwnedRepoEntry {
    pub name: String,
    pub repo_path: PathBuf,
    pub worktree: PathBuf,
    pub branch: String,
    pub base_ref: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OwnedRepoCtx {
    pub name: String,
    pub repo_path: PathBuf,
    pub branch: String,
    pub base_ref: String,
    pub mode: String,
    pub multi_repo: bool,
    pub repos: Vec<OwnedRepoEntry>,
}

impl OwnedRepoCtx {
    /// Project the owned paths onto the shared read-only preview context.
    pub fn to_repo_ctx(&self) -> RepoCtx {
        RepoCtx {
            name: self.name.clone(),
            branch: self.branch.clone(),
            base_ref: self.base_ref.clone(),
            mode: self.mode.clone(),
            multi_repo: self.multi_repo,
            repos: self
                .repos
                .iter()
                .map(|entry| RepoEntry {
                    name: entry.name.clone(),
                    branch: entry.branch.clone(),
                    base_ref: entry.base_ref.clone(),
                })
                .collect(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PreparedWorkspace {
    pub cwd: PathBuf,
    pub repo_ctx: Option<RepoCtx>,
    /// Source repo (or umbrella parent, matching Python's `repo_ctx["repo_path"]`).
    pub repo_path: Option<PathBuf>,
    pub warning: Option<String>,
}

pub const WORKSPACE_PLAN_FILE: &str = ".belphegor-workspace.json";

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct WorkspacePlan {
    #[serde(default)]
    pub repos: Vec<String>,
    #[serde(default)]
    pub branch: Option<String>,
}

/// Read the saved multi-repo workspace plan from an umbrella directory.
pub fn read_workspace_plan(cwd: &Path) -> Option<WorkspacePlan> {
    let bytes = fs::read(cwd.join(WORKSPACE_PLAN_FILE)).ok()?;
    serde_json::from_slice(&bytes).ok()
}

/// Persist the multi-repo workspace plan atomically enough for later turns.
pub fn save_workspace_plan(cwd: &Path, plan: &WorkspacePlan) -> Result<(), String> {
    fs::create_dir_all(cwd).map_err(|err| err.to_string())?;
    let text = serde_json::to_string_pretty(plan).map_err(|err| err.to_string())?;
    let path = cwd.join(WORKSPACE_PLAN_FILE);
    let tmp = cwd.join(format!("{WORKSPACE_PLAN_FILE}.tmp-{}", std::process::id()));
    fs::write(&tmp, text).map_err(|err| err.to_string())?;
    fs::rename(&tmp, &path).map_err(|err| {
        let _ = fs::remove_file(&tmp);
        err.to_string()
    })
}

/// Validate and canonicalize requested repo names against the task workdir.
pub fn select_workdir_repos(
    config: &Config,
    task: &TaskRow,
    names: &[String],
) -> Result<Vec<String>, String> {
    let Some((workdir_name, repo_list)) = resolve_workdir(config, task)? else {
        return Err("Card has no multi-repo workdir (available: none).".to_string());
    };
    let available = repo_list
        .iter()
        .map(|(name, _)| name.as_str())
        .collect::<Vec<_>>()
        .join(", ");
    if repo_list.len() <= 1 {
        return Err(format!(
            "Workdir `{workdir_name}` is not multi-repo (available: {available})."
        ));
    }
    if names.is_empty() {
        return Err(format!(
            "No repos selected for workdir `{workdir_name}` (available: {available})."
        ));
    }
    let mut selected: Vec<String> = Vec::new();
    for raw in names {
        let key = db::py_strip(raw).to_lowercase();
        if key.is_empty() {
            return Err(format!(
                "Repo name must not be empty for workdir `{workdir_name}` (available: {available})."
            ));
        }
        let Some((canonical, _)) = repo_list
            .iter()
            .find(|(name, _)| name.to_lowercase() == key)
        else {
            return Err(format!(
                "Unknown repo `{}` for workdir `{workdir_name}` (available: {available}).",
                db::py_strip(raw)
            ));
        };
        if !selected.contains(canonical) {
            selected.push(canonical.clone());
        }
    }
    Ok(selected)
}

/// `workspace.ensure_task_workspace`: create/reuse the real task workspace
/// (single worktree, multi-repo umbrella, in-place checkout, or scratch repo)
/// and return `(cwd, owned_repo_ctx)`.
pub fn ensure_task_workspace(
    config: &Config,
    task: &TaskRow,
    plan_only: bool,
) -> Result<(PathBuf, Option<OwnedRepoCtx>), String> {
    let title_slug = title_slug(&task.title);
    let branch_slug = branch_placeholder(&task.id);
    let ws_mode = workspace_mode_of(config, task)?;
    let resolved = resolve_workdir(config, task)?;
    let agent = git_agent_name(&config.agent);

    if let Some((workdir_name, repo_list)) = resolved {
        if repo_list.len() == 1 {
            let (repo_name, repo_path) = &repo_list[0];
            if !repo_path.join(".git").exists() {
                return Err(format!(
                    "Configured repo `{repo_name}` is not a git repo: {}",
                    repo_path.display()
                ));
            }
            if ws_mode.as_deref() == Some("in-place") {
                let branch =
                    git_stdout_agent(repo_path, &["rev-parse", "--abbrev-ref", "HEAD"], &agent);
                let branch = if branch.is_empty() {
                    "HEAD".to_string()
                } else {
                    branch
                };
                let base_ref = default_base_ref(repo_path, &agent);
                return Ok((
                    repo_path.clone(),
                    Some(OwnedRepoCtx {
                        name: repo_name.clone(),
                        repo_path: repo_path.clone(),
                        branch,
                        base_ref,
                        mode: "in-place".to_string(),
                        multi_repo: false,
                        repos: Vec::new(),
                    }),
                ));
            }
            let existing = sorted_task_dirs(
                &config.tasks_root,
                &format!("{workdir_name}-task-{}-", task.id),
            );
            let wt = match existing.first() {
                Some(first) if first.join(".git").exists() => first.clone(),
                _ => config
                    .tasks_root
                    .join(format!("{workdir_name}-task-{}-{branch_slug}", task.id)),
            };
            let (branch, base_ref) = ensure_git_worktree(
                repo_path,
                &wt,
                &branch_slug,
                repo_name,
                Some(&branch_slug),
                &agent,
            )?;
            return Ok((
                wt.clone(),
                Some(OwnedRepoCtx {
                    name: repo_name.clone(),
                    repo_path: repo_path.clone(),
                    branch,
                    base_ref,
                    mode: "worktree".to_string(),
                    multi_repo: false,
                    repos: Vec::new(),
                }),
            ));
        }

        if repo_list.len() > 1 {
            if ws_mode.as_deref() == Some("in-place") {
                let parent_dir = parent_or_self(&repo_list[0].1);
                let mut repos = Vec::new();
                for (sname, spath) in &repo_list {
                    let branch =
                        git_stdout_agent(spath, &["rev-parse", "--abbrev-ref", "HEAD"], &agent);
                    let branch = if branch.is_empty() {
                        "HEAD".to_string()
                    } else {
                        branch
                    };
                    repos.push(OwnedRepoEntry {
                        name: sname.clone(),
                        repo_path: spath.clone(),
                        worktree: spath.clone(),
                        branch,
                        base_ref: default_base_ref(spath, &agent),
                    });
                }
                let branch = repos
                    .first()
                    .map(|entry| entry.branch.clone())
                    .unwrap_or_default();
                let base_ref = repos
                    .first()
                    .map(|entry| entry.base_ref.clone())
                    .unwrap_or_default();
                return Ok((
                    parent_dir.clone(),
                    Some(OwnedRepoCtx {
                        name: workdir_name,
                        repo_path: parent_dir,
                        branch,
                        base_ref,
                        mode: "in-place".to_string(),
                        multi_repo: true,
                        repos,
                    }),
                ));
            }
            let existing = sorted_task_dirs(
                &config.tasks_root,
                &format!("{workdir_name}-task-{}-", task.id),
            );
            let umbrella = match existing.first() {
                Some(first) if first.is_dir() => first.clone(),
                _ => config
                    .tasks_root
                    .join(format!("{workdir_name}-task-{}-{branch_slug}", task.id)),
            };
            let repo_path = parent_or_self(&repo_list[0].1);
            if plan_only {
                let first_base = default_base_ref(&repo_list[0].1, &agent);
                let fallback_branch = branch_slug.clone();
                let mut repos = Vec::new();
                for (sname, spath) in &repo_list {
                    let wt = umbrella.join(sname);
                    if !wt.join(".git").exists() {
                        continue;
                    }
                    let current =
                        git_stdout_agent(&wt, &["rev-parse", "--abbrev-ref", "HEAD"], &agent);
                    let branch = if current.is_empty() {
                        fallback_branch.clone()
                    } else {
                        current
                    };
                    repos.push(OwnedRepoEntry {
                        name: sname.clone(),
                        repo_path: spath.clone(),
                        worktree: wt,
                        branch,
                        base_ref: first_base.clone(),
                    });
                }
                let branch = repos
                    .first()
                    .map(|entry| entry.branch.clone())
                    .unwrap_or(fallback_branch);
                let base_ref = repos
                    .first()
                    .map(|entry| entry.base_ref.clone())
                    .unwrap_or(first_base);
                return Ok((
                    umbrella,
                    Some(OwnedRepoCtx {
                        name: workdir_name,
                        repo_path,
                        branch,
                        base_ref,
                        mode: "worktree".to_string(),
                        multi_repo: true,
                        repos,
                    }),
                ));
            }
            let umbrella_lock = repo_lock(&format!("{workdir_name}::umbrella"));
            let _guard = umbrella_lock.lock().unwrap_or_else(|err| err.into_inner());
            fs::create_dir_all(&umbrella).map_err(|err| err.to_string())?;
            let plan = read_workspace_plan(&umbrella);
            let selected: HashSet<String> = plan
                .as_ref()
                .map(|plan| {
                    plan.repos
                        .iter()
                        .map(|name| db::py_strip(name).to_lowercase())
                        .collect()
                })
                .unwrap_or_default();
            let effective: Vec<(String, PathBuf)> = repo_list
                .iter()
                .filter(|(sname, _)| {
                    selected.contains(&sname.to_lowercase())
                        || umbrella.join(sname).join(".git").exists()
                })
                .cloned()
                .collect();
            // Reuse an existing worktree's live branch so newly selected repos share it.
            let existing_branch = effective.iter().find_map(|(sname, _)| {
                let wt = umbrella.join(sname);
                if !wt.join(".git").exists() {
                    return None;
                }
                let current = git_stdout_agent(&wt, &["rev-parse", "--abbrev-ref", "HEAD"], &agent);
                (!current.is_empty() && current != "HEAD").then_some(current)
            });
            let shared_branch = existing_branch.unwrap_or_else(|| {
                let effective_paths: Vec<PathBuf> =
                    effective.iter().map(|(_, path)| path.clone()).collect();
                unique_branch_name(&effective_paths, &branch_slug)
            });
            let mut repos = Vec::new();
            for (sname, spath) in &effective {
                let wt = umbrella.join(sname);
                let (branch, base_ref) = ensure_git_worktree(
                    spath,
                    &wt,
                    &shared_branch,
                    &format!("{workdir_name}/{sname}"),
                    None,
                    &agent,
                )?;
                repos.push(OwnedRepoEntry {
                    name: sname.clone(),
                    repo_path: spath.clone(),
                    worktree: wt,
                    branch,
                    base_ref,
                });
            }
            let branch = repos
                .first()
                .map(|entry| entry.branch.clone())
                .unwrap_or_else(|| shared_branch.clone());
            let base_ref = repos
                .first()
                .map(|entry| entry.base_ref.clone())
                .unwrap_or_else(|| default_base_ref(&repo_list[0].1, &agent));
            return Ok((
                umbrella,
                Some(OwnedRepoCtx {
                    name: workdir_name,
                    repo_path,
                    branch,
                    base_ref,
                    mode: "worktree".to_string(),
                    multi_repo: true,
                    repos,
                }),
            ));
        }
    }

    let existing = sorted_task_dirs(&config.tasks_root, &format!("task-{}-", task.id));
    let dir = existing.first().cloned().unwrap_or_else(|| {
        config
            .tasks_root
            .join(format!("task-{}-{title_slug}", task.id))
    });
    fs::create_dir_all(&dir).map_err(|err| err.to_string())?;
    ensure_repo_as(&dir, &agent);
    Ok((dir, None))
}

/// Provision the workspace for a run, logging (never panicking) on failure and
/// falling back to the read-only preview path with a warning.
pub fn prepare_workspace(config: &Config, task: &TaskRow, plan_only: bool) -> PreparedWorkspace {
    match ensure_task_workspace(config, task, plan_only) {
        Ok((cwd, owned)) => {
            ensure_git_exclude(&cwd, ".kanban-attachments/");
            ensure_git_exclude(&cwd, ".agents/");
            PreparedWorkspace {
                cwd,
                repo_ctx: owned.as_ref().map(OwnedRepoCtx::to_repo_ctx),
                repo_path: owned.map(|ctx| ctx.repo_path),
                warning: None,
            }
        }
        Err(err) => {
            tracing::warn!(error = %err, "ensure_task_workspace failed; falling back to a context-free directory");
            let preview = preview_workspace(config, task);
            if let Err(io_err) = fs::create_dir_all(&preview.cwd) {
                tracing::warn!(
                    path = %preview.cwd.display(),
                    %io_err,
                    "could not create task workspace directory"
                );
            }
            let warning = Some(match preview.warning {
                Some(source) => format!(
                    "{source} Could not provision workspace ({err}); running without repo context."
                ),
                None => {
                    format!("Could not provision workspace ({err}); running without repo context.")
                }
            });
            PreparedWorkspace {
                cwd: preview.cwd,
                repo_ctx: None,
                repo_path: None,
                warning,
            }
        }
    }
}

fn git_agent_name(agent: &str) -> String {
    let name = db::py_strip(agent);
    if name.is_empty() {
        "opencode".to_string()
    } else {
        name.to_string()
    }
}

fn git_command_agent(cwd: &Path, args: &[&str], agent: &str) -> Command {
    let mut command = Command::new("git");
    command
        .arg("-c")
        .arg(format!("user.name={agent}"))
        .arg("-c")
        .arg(format!("user.email={agent}@kanban.local"))
        .arg("-c")
        .arg("commit.gpgsign=false")
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null());
    command
}

/// Run a git command and return trimmed stdout regardless of exit status
/// (Python `workspace.git` ignores the return code and returns stdout).
fn git_stdout_agent(cwd: &Path, args: &[&str], agent: &str) -> String {
    let Ok(output) = git_command_agent(cwd, args, agent).output() else {
        return String::new();
    };
    String::from_utf8_lossy(&output.stdout).trim().to_string()
}

/// `workspace._repo_lock`: process-wide per-key serialization.
fn repo_lock(key: &str) -> Arc<Mutex<()>> {
    static LOCKS: OnceLock<Mutex<HashMap<String, Arc<Mutex<()>>>>> = OnceLock::new();
    let map = LOCKS.get_or_init(|| Mutex::new(HashMap::new()));
    let mut guard = map.lock().unwrap_or_else(|err| err.into_inner());
    Arc::clone(
        guard
            .entry(key.to_string())
            .or_insert_with(|| Arc::new(Mutex::new(()))),
    )
}

fn column_safe_names(paths: &[PathBuf]) -> HashSet<String> {
    let pairs: Vec<(String, PathBuf)> = paths
        .iter()
        .enumerate()
        .map(|(index, path)| (index.to_string(), path.clone()))
        .collect();
    repo_branch_names(&pairs)
}

/// `workspace._unique_branch_name` (without the rename-only `ignore` set).
fn unique_branch_name(repo_paths: &[PathBuf], slug: &str) -> String {
    let stripped = db::py_strip(slug);
    let base = if stripped.is_empty() {
        "task"
    } else {
        stripped
    };
    let taken = column_safe_names(repo_paths);
    if !taken.contains(base) {
        return base.to_string();
    }
    for number in 2..=50 {
        let candidate = format!("{base}-{number}");
        if !taken.contains(&candidate) {
            return candidate;
        }
    }
    format!("{base}-51")
}

/// `workspace._default_base_ref`.
fn default_base_ref(repo_path: &Path, agent: &str) -> String {
    for reference in ["origin/main", "origin/master", "main", "master"] {
        let found = git_stdout_agent(
            repo_path,
            &["rev-parse", "-q", "--verify", reference],
            agent,
        );
        if !found.is_empty() {
            return reference.to_string();
        }
    }
    "HEAD".to_string()
}

/// `workspace._ensure_git_worktree`: create or reuse a worktree under the
/// per-repo lock; `slug` picks a collision-free branch inside the same lock.
fn ensure_git_worktree(
    repo_path: &Path,
    wt: &Path,
    branch: &str,
    lock_key: &str,
    slug: Option<&str>,
    agent: &str,
) -> Result<(String, String), String> {
    if !repo_path.join(".git").exists() {
        return Err(format!(
            "Configured repo `{}` is not a git repo: {}",
            repo_path
                .file_name()
                .map(|name| name.to_string_lossy().into_owned())
                .unwrap_or_default(),
            repo_path.display()
        ));
    }
    let lock = repo_lock(lock_key);
    let _guard = lock.lock().unwrap_or_else(|err| err.into_inner());
    if wt.exists() && wt.join(".git").exists() {
        let cur = git_stdout_agent(wt, &["rev-parse", "--abbrev-ref", "HEAD"], agent);
        let cur_branch = if cur.is_empty() {
            branch.to_string()
        } else {
            cur
        };
        return Ok((cur_branch, default_base_ref(repo_path, agent)));
    }
    let mut branch = branch.to_string();
    if let Some(slug) = slug {
        branch = unique_branch_name(std::slice::from_ref(&repo_path.to_path_buf()), slug);
    }
    if let Some(parent) = wt.parent() {
        fs::create_dir_all(parent).map_err(|err| err.to_string())?;
    }
    let fetch = git_command_agent(repo_path, &["fetch", "--prune", "origin"], agent);
    let _ = crate::tools::run_with_timeout(fetch, Duration::from_secs(30));
    let base_ref = default_base_ref(repo_path, agent);
    let exists = !git_stdout_agent(
        repo_path,
        &[
            "rev-parse",
            "-q",
            "--verify",
            &format!("refs/heads/{branch}"),
        ],
        agent,
    )
    .is_empty();
    let wt_text = wt.to_string_lossy().into_owned();
    let mut command = git_command_agent(repo_path, &[], agent);
    if exists {
        command.args(["worktree", "add", &wt_text, &branch]);
    } else {
        command.args(["worktree", "add", "-b", &branch, &wt_text, &base_ref]);
    }
    let output = command.output().map_err(|err| err.to_string())?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
        let detail = if !stderr.is_empty() { stderr } else { stdout };
        let repo_name = repo_path
            .file_name()
            .map(|name| name.to_string_lossy().into_owned())
            .unwrap_or_default();
        return Err(format!("git worktree add failed for {repo_name}: {detail}"));
    }
    tracing::info!(
        path = %wt.display(),
        %branch,
        %base_ref,
        "created worktree"
    );
    Ok((branch, base_ref))
}

/// `workspace.ensure_repo`: turn a scratch directory into a git repo and record
/// pre-existing files in an initial commit.
pub fn ensure_repo(cwd: &Path) -> Result<(), String> {
    ensure_repo_as(cwd, "opencode");
    Ok(())
}

fn ensure_repo_as(cwd: &Path, agent: &str) {
    if cwd.join(".git").exists() {
        return;
    }
    let init = git_command_agent(cwd, &["init", "-q"], agent).output();
    if let Err(err) = init {
        tracing::warn!(path = %cwd.display(), %err, "could not initialize scratch repo");
        return;
    }
    let _ = git_command_agent(cwd, &["add", "-A"], agent).output();
    let _ = git_command_agent(
        cwd,
        &[
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "start (files present before git tracking)",
        ],
        agent,
    )
    .output();
}

/// `workspace._ensure_git_exclude`: add `pattern` to the repository's shared
/// `<git-common-dir>/info/exclude` (works for linked worktrees too).
pub fn ensure_git_exclude(cwd: &Path, pattern: &str) {
    let common = git_stdout_plain(cwd, &["rev-parse", "--git-common-dir"]);
    if common.is_empty() {
        return;
    }
    let mut git_dir = PathBuf::from(&common);
    if !git_dir.is_absolute() {
        git_dir = cwd.join(git_dir);
        git_dir = fs::canonicalize(&git_dir).unwrap_or(git_dir);
    }
    let exclude = git_dir.join("info").join("exclude");
    if let Err(err) = (|| -> std::io::Result<()> {
        if let Some(parent) = exclude.parent() {
            fs::create_dir_all(parent)?;
        }
        let existing = if exclude.exists() {
            fs::read_to_string(&exclude).unwrap_or_default()
        } else {
            String::new()
        };
        if existing.lines().any(|line| line.trim() == pattern) {
            return Ok(());
        }
        let mut file = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&exclude)?;
        use std::io::Write;
        if !existing.is_empty() && !existing.ends_with('\n') {
            writeln!(file)?;
        }
        writeln!(file, "{pattern}")?;
        Ok(())
    })() {
        tracing::warn!(
            path = %exclude.display(),
            %err,
            "could not update git exclude"
        );
    }
}

fn git_stdout_plain(cwd: &Path, args: &[&str]) -> String {
    let Ok(output) = Command::new("git")
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .output()
    else {
        return String::new();
    };
    String::from_utf8_lossy(&output.stdout).trim().to_string()
}

fn sorted_task_dirs(tasks_root: &Path, prefix: &str) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let Ok(entries) = fs::read_dir(tasks_root) else {
        return out;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name) = name.to_str() else {
            continue;
        };
        if name.starts_with(prefix) {
            out.push(entry.path());
        }
    }
    out.sort();
    out
}

fn parent_or_self(path: &Path) -> PathBuf {
    match path.parent() {
        Some(parent) if parent.as_os_str().is_empty() => PathBuf::from("."),
        Some(parent) => parent.to_path_buf(),
        None => path.to_path_buf(),
    }
}

const DIRTY_FILES_LIMIT: usize = 8;
const DIRTY_IGNORED_PREFIXES: [&str; 2] = [".agents/", ".kanban-attachments/"];

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct DirtySummary {
    pub modified: i64,
    pub added: i64,
    pub deleted: i64,
    pub untracked: i64,
}

impl DirtySummary {
    fn total(&self) -> i64 {
        self.modified + self.added + self.deleted + self.untracked
    }

    fn merge(&mut self, other: &DirtySummary) {
        self.modified += other.modified;
        self.added += other.added;
        self.deleted += other.deleted;
        self.untracked += other.untracked;
    }
}

/// `kanban._workspace_for` (`kanban.py:348-423`), in Python's key order.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct WorkspaceView {
    pub mode: Option<String>,
    pub path: Option<String>,
    pub branch: Option<String>,
    pub head: Option<String>,
    pub dirty: Option<bool>,
    pub dirty_count: i64,
    pub dirty_files: Vec<String>,
    pub dirty_summary: DirtySummary,
}

fn valid_workspace_card_id(card_id: &str) -> bool {
    !card_id.is_empty()
        && card_id.len() <= 128
        && card_id
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

fn workspace_dirs(tasks_root: &Path, card_id: &str) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(tasks_root) else {
        return Vec::new();
    };
    let mid = format!("-task-{card_id}-");
    let prefix = format!("task-{card_id}-");
    let mut out = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if !(name.contains(&mid) || name.starts_with(&prefix)) {
            continue;
        }
        let path = entry.path();
        if path.is_dir() {
            out.push(path);
        }
    }
    out
}

fn workspace_git_repos(path: &Path) -> Vec<(PathBuf, String)> {
    if path.join(".git").exists() {
        return vec![(path.to_path_buf(), String::new())];
    }
    let Ok(entries) = fs::read_dir(path) else {
        return Vec::new();
    };
    let mut children: Vec<(String, PathBuf)> = Vec::new();
    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name();
        let name = name.to_string_lossy().into_owned();
        if name.starts_with('.') || !path.is_dir() || !path.join(".git").exists() {
            continue;
        }
        children.push((name, path));
    }
    children.sort_by(|left, right| left.0.cmp(&right.0));
    children
        .into_iter()
        .map(|(name, path)| (path, format!("{name}/")))
        .collect()
}

fn select_workspace_dir(
    dirs: &[PathBuf],
    mode: Option<&str>,
    card_id: &str,
    workdir_name: Option<&str>,
) -> Option<PathBuf> {
    if dirs.is_empty() {
        return None;
    }
    let scratch_prefix = format!("task-{card_id}-");
    let workdir_prefix = workdir_name.map(|name| format!("{name}-task-{card_id}-"));
    let mut best: Option<((i32, i32, i32, String), PathBuf)> = None;
    for path in dirs {
        let name = path
            .file_name()
            .map(|part| part.to_string_lossy().into_owned())
            .unwrap_or_default();
        let has_git = if workspace_git_repos(path).is_empty() {
            1
        } else {
            0
        };
        let workdir_mismatch = match &workdir_prefix {
            Some(prefix) if name.starts_with(prefix.as_str()) => 0,
            Some(_) => 1,
            None => 0,
        };
        let is_scratch = name.starts_with(&scratch_prefix);
        let mode_mismatch = match mode {
            Some("scratch") if is_scratch => 0,
            Some("scratch") => 1,
            Some("worktree") if is_scratch => 1,
            Some("worktree") => 0,
            _ => 0,
        };
        let key = (has_git, workdir_mismatch, mode_mismatch, name);
        let better = match &best {
            None => true,
            Some((best_key, _)) => key < *best_key,
        };
        if better {
            best = Some((key, path.clone()));
        }
    }
    best.map(|(_, path)| path)
}

fn classify_dirty(code: &str) -> &'static str {
    if code.contains("??") {
        "untracked"
    } else if code.contains('A') {
        "added"
    } else if code.contains('D') {
        "deleted"
    } else {
        "modified"
    }
}

fn is_ignored_dirty_path(target: &str) -> bool {
    DIRTY_IGNORED_PREFIXES.iter().any(|ignored| {
        let bare = ignored.trim_end_matches('/');
        target == bare || target.starts_with(ignored)
    })
}

/// `kanban._dirty_for_repo` (`kanban.py:288-345`): NUL-delimited porcelain
/// records, lenient UTF-8, rename/copy originals skipped, bridge dirs filtered.
fn dirty_for_repo(path: &Path, prefix: &str) -> Option<(DirtySummary, Vec<String>)> {
    let mut command = Command::new("git");
    command
        .args(["status", "--porcelain", "-z"])
        .current_dir(path);
    let (status, stdout) = crate::tools::run_with_timeout(command, Duration::from_secs(30))?;
    if !status.success() {
        return None;
    }
    let raw = String::from_utf8_lossy(&stdout);
    let records: Vec<&str> = raw.split('\0').collect();
    let mut summary = DirtySummary::default();
    let mut files = Vec::new();
    let mut index = 0;
    while index < records.len() {
        let entry = records[index];
        index += 1;
        if db::py_strip(entry).is_empty() {
            continue;
        }
        let chars: Vec<char> = entry.chars().collect();
        let code: String = chars.iter().take(2).collect();
        let target: String = if chars.len() > 3 {
            chars[3..].iter().collect()
        } else {
            String::new()
        };
        if code.contains('R') || code.contains('C') {
            index += 1;
        }
        if target.is_empty() || is_ignored_dirty_path(&target) {
            continue;
        }
        match classify_dirty(&code) {
            "untracked" => summary.untracked += 1,
            "added" => summary.added += 1,
            "deleted" => summary.deleted += 1,
            _ => summary.modified += 1,
        }
        if files.len() < DIRTY_FILES_LIMIT {
            files.push(format!("{prefix}{target}"));
        }
    }
    Some((summary, files))
}

fn git_trimmed(cwd: &Path, args: &[&str]) -> Option<String> {
    let output = Command::new("git")
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .output()
        .ok()?;
    let text = String::from_utf8_lossy(&output.stdout).trim().to_string();
    (!text.is_empty()).then_some(text)
}

/// Best-effort workspace metadata for a card (`kanban._workspace_for`), never
/// raising. The board name is intentionally absent, matching Python's
/// `_task_from_card` (`kanban.py:189-205`), which leaves `project_name` empty.
pub fn workspace_for(
    config: &Config,
    card_id: &str,
    title: &str,
    labels: &[String],
) -> Option<WorkspaceView> {
    if !valid_workspace_card_id(card_id) {
        return None;
    }
    let dirs = workspace_dirs(&config.tasks_root, card_id);
    let task = TaskRow {
        id: card_id.to_string(),
        title: title.to_string(),
        description: String::new(),
        board_name: String::new(),
        labels: labels.to_vec(),
    };
    let mut mode = workspace_mode_of(config, &task).unwrap_or(None);
    let workdir_name = match resolve_workdir(config, &task) {
        Ok(Some((name, _repos))) => Some(name),
        _ => None,
    };
    let path = select_workspace_dir(&dirs, mode.as_deref(), card_id, workdir_name.as_deref());
    let scratch_prefix = format!("task-{card_id}-");
    if mode.is_none()
        && let Some(selected) = &path
    {
        let name = selected
            .file_name()
            .map(|part| part.to_string_lossy().into_owned())
            .unwrap_or_default();
        mode = Some(if name.starts_with(&scratch_prefix) {
            "scratch".to_string()
        } else {
            "worktree".to_string()
        });
    }
    if mode.is_none() && path.is_none() {
        return None;
    }

    let mut branch = None;
    let mut head = None;
    let mut dirty = None;
    let mut dirty_count = 0;
    let mut dirty_files = Vec::new();
    let mut dirty_summary = DirtySummary::default();
    let repos = path.as_deref().map(workspace_git_repos).unwrap_or_default();
    if !repos.is_empty() {
        branch = git_trimmed(&repos[0].0, &["rev-parse", "--abbrev-ref", "HEAD"]);
        head = git_trimmed(&repos[0].0, &["rev-parse", "--short", "HEAD"]);
        let mut unknown = false;
        for (repo, prefix) in &repos {
            match dirty_for_repo(repo, prefix) {
                None => unknown = true,
                Some((summary, files)) => {
                    dirty_summary.merge(&summary);
                    for rel in files {
                        if dirty_files.len() >= DIRTY_FILES_LIMIT {
                            break;
                        }
                        dirty_files.push(rel);
                    }
                }
            }
        }
        dirty_count = dirty_summary.total();
        dirty = if unknown { None } else { Some(dirty_count > 0) };
    }

    Some(WorkspaceView {
        mode,
        path: path.map(|selected| selected.to_string_lossy().into_owned()),
        branch,
        head,
        dirty,
        dirty_count,
        dirty_files,
        dirty_summary,
    })
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct RenameResult {
    pub ok: bool,
    pub changed: bool,
    pub branch: Option<String>,
    pub old: Option<String>,
    pub reason: Option<String>,
    pub changed_repos: Vec<String>,
}

fn fail_result(
    branch: Option<String>,
    old: Option<String>,
    reason: impl Into<String>,
) -> RenameResult {
    RenameResult {
        ok: false,
        changed: false,
        branch,
        old,
        reason: Some(reason.into()),
        changed_repos: Vec::new(),
    }
}

pub fn is_protected_branch(name: &str) -> bool {
    RESERVED_BRANCH_NAMES.contains(&name.trim().to_lowercase().as_str())
}

/// Current branch name, or `""` outside a git repository.
pub fn current_branch(cwd: &Path) -> String {
    git_raw(cwd, &["rev-parse", "--abbrev-ref", "HEAD"]).unwrap_or_default()
}

/// `git status --porcelain` text (`""` when git is unavailable).
pub fn status_porcelain(cwd: &Path) -> String {
    git_raw(cwd, &["status", "--porcelain"]).unwrap_or_default()
}

/// True when porcelain reports tracked work: untracked `??` lines are
/// deliverables, never unfinished work (`runner._tracked_dirty_lines`).
pub fn tracked_dirty_lines(porcelain: &str) -> bool {
    porcelain
        .lines()
        .any(|line| !line.trim().is_empty() && !line.starts_with("??"))
}

fn heads_key(cwd: &Path, name: &str) -> String {
    if name.is_empty() {
        cwd.file_name()
            .map(|part| part.to_string_lossy().into_owned())
            .unwrap_or_default()
    } else {
        name.to_string()
    }
}

/// Per-worktree HEAD shas keyed exactly like the plan-only guard compares them:
/// `repo.name` for a multi-repo context, otherwise the context name (or the cwd
/// directory name for scratch work).
pub fn workspace_heads(
    cwd: &Path,
    repo_ctx: &Option<RepoCtx>,
) -> std::collections::HashMap<String, String> {
    let mut heads = std::collections::HashMap::new();
    match repo_ctx {
        Some(ctx) if ctx.multi_repo && !ctx.repos.is_empty() => {
            for repo in &ctx.repos {
                let head = head_full(&cwd.join(&repo.name));
                if !head.is_empty() {
                    heads.insert(repo.name.clone(), head);
                }
            }
        }
        Some(ctx) => {
            let head = head_full(cwd);
            if !head.is_empty() {
                heads.insert(heads_key(cwd, &ctx.name), head);
            }
        }
        None => {
            let head = head_full(cwd);
            if !head.is_empty() {
                heads.insert(heads_key(cwd, ""), head);
            }
        }
    }
    heads
}

/// Full HEAD sha, or `""` outside a repository.
pub fn head_full(cwd: &Path) -> String {
    git_raw(cwd, &["rev-parse", "HEAD"]).unwrap_or_default()
}

/// Commit whatever the run changed; `None` when nothing changed
/// (`workspace.commit_run`).
pub fn commit_run(cwd: &Path, message: &str) -> Option<String> {
    let _ = git_raw(cwd, &["add", "-A"]);
    if status_porcelain(cwd).is_empty() {
        return None;
    }
    let _ = git_raw(cwd, &["commit", "-q", "-m", message]);
    git_raw(cwd, &["rev-parse", "--short", "HEAD"])
        .ok()
        .filter(|hash| !hash.is_empty())
}

/// `workspace._normalize_branch_slug` (`workspace.py:536-545`), capped at 48.
fn normalize_branch_slug(slug: &str) -> String {
    let lowered = db::py_strip(slug).to_lowercase();
    let mut mapped = String::new();
    let mut in_unsafe = false;
    for ch in lowered.chars() {
        if ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '-' || ch == '/' {
            mapped.push(ch);
            in_unsafe = false;
        } else if !in_unsafe {
            mapped.push('-');
            in_unsafe = true;
        }
    }
    let mut collapsed = String::new();
    let mut previous = None;
    for ch in mapped.chars() {
        if previous == Some(ch) && (ch == '-' || ch == '/') {
            continue;
        }
        collapsed.push(ch);
        previous = Some(ch);
    }
    let trimmed = collapsed.trim_matches(|ch| ch == '-' || ch == '/');
    let cut: String = trimmed.chars().take(BRANCH_SLUG_MAX).collect();
    cut.trim_matches(|ch| ch == '-' || ch == '/').to_string()
}

/// `task_model._slug` (`task_model.py:140-141`).
fn title_slug(title: &str) -> String {
    let lowered = title.to_lowercase();
    let mut out = String::new();
    let mut last_dash = false;
    for ch in lowered.chars() {
        if ch.is_ascii_lowercase() || ch.is_ascii_digit() {
            out.push(ch);
            last_dash = false;
        } else if !last_dash {
            out.push('-');
            last_dash = true;
        }
    }
    let trimmed = out.trim_matches('-');
    let cut: String = trimmed.chars().take(40).collect();
    if cut.is_empty() {
        "task".to_string()
    } else {
        cut
    }
}

/// `task_model.branch_placeholder` (`task_model.py:147-154`).
fn branch_placeholder(task_id: &str) -> String {
    let digest = sha1_hex(task_id.as_bytes());
    format!("wip-{}", &digest[..8])
}

fn is_placeholder_branch(branch: &str, task_id: &str) -> bool {
    let name = branch.trim();
    if name.is_empty() {
        return false;
    }
    let placeholder = branch_placeholder(task_id);
    if name == placeholder {
        return true;
    }
    name.strip_prefix(&format!("{placeholder}-"))
        .is_some_and(|suffix| !suffix.is_empty() && suffix.chars().all(|ch| ch.is_ascii_digit()))
}

/// `workspace.rename_task_branch` (`workspace.py:619-750`).
pub fn rename_branch(
    cwd: &Path,
    repo_ctx: &Option<RepoCtx>,
    task_id: &str,
    title: &str,
    slug: &str,
    plan_approved: bool,
) -> RenameResult {
    let Some(ctx) = repo_ctx else {
        return fail_result(None, None, "not a git worktree");
    };
    let ctx_branch = Some(ctx.branch.clone()).filter(|branch| !branch.is_empty());
    if ctx.mode != "worktree" {
        return fail_result(ctx_branch.clone(), ctx_branch, "not a git worktree");
    }

    let worktrees: Vec<(String, PathBuf)> = if ctx.multi_repo && !ctx.repos.is_empty() {
        ctx.repos
            .iter()
            .map(|entry| (entry.name.clone(), cwd.join(&entry.name)))
            .collect()
    } else {
        let name = if ctx.name.is_empty() {
            cwd.file_name()
                .map(|part| part.to_string_lossy().into_owned())
                .unwrap_or_default()
        } else {
            ctx.name.clone()
        };
        vec![(name, cwd.to_path_buf())]
    };

    let mut live: Vec<String> = Vec::new();
    for (_name, wt) in &worktrees {
        if !wt.join(".git").exists() {
            continue;
        }
        if let Ok(branch) = git_raw(wt, &["rev-parse", "--abbrev-ref", "HEAD"])
            && !branch.is_empty()
            && branch != "HEAD"
        {
            live.push(branch);
        }
    }
    let current = live.first().cloned().or(ctx_branch.clone());
    if live.iter().any(|branch| is_protected_branch(branch)) {
        return fail_result(current.clone(), current, "live branch is protected");
    }

    let mut raw_slug = slug.to_string();
    if db::py_strip(&raw_slug).is_empty()
        && plan_approved
        && current
            .as_deref()
            .is_some_and(|branch| is_placeholder_branch(branch, task_id))
    {
        raw_slug = title_slug(title);
    }
    let target = normalize_branch_slug(&raw_slug);
    if target.is_empty() {
        return fail_result(
            current.clone(),
            current,
            "branch name is empty after normalization",
        );
    }
    if is_protected_branch(&target) {
        return fail_result(
            current.clone(),
            current,
            format!("`{target}` is a reserved branch name"),
        );
    }
    if target.starts_with("origin/") {
        return fail_result(
            current.clone(),
            current,
            "branch names may not start with `origin/`",
        );
    }
    if !live.is_empty() && live.iter().all(|branch| branch == &target) {
        return RenameResult {
            ok: true,
            changed: false,
            branch: Some(target),
            old: current,
            reason: None,
            changed_repos: Vec::new(),
        };
    }
    if live.is_empty() {
        return fail_result(current.clone(), current, "no git worktree found");
    }

    let live_set: HashSet<String> = live.iter().cloned().collect();
    if branch_is_pushed(&worktrees, &live_set) {
        return fail_result(current.clone(), current, "branch already pushed");
    }

    let mut taken = repo_branch_names(&worktrees);
    for branch in &live_set {
        taken.remove(branch);
    }
    let new_name = if !taken.contains(&target) {
        target.clone()
    } else {
        let mut chosen = format!("{target}-51");
        for number in 2..=50 {
            let candidate = format!("{target}-{number}");
            if !taken.contains(&candidate) {
                chosen = candidate;
                break;
            }
        }
        chosen
    };

    let mut applied: Vec<(PathBuf, String)> = Vec::new();
    let mut renamed: Vec<(String, String)> = Vec::new();
    let mut error: Option<String> = None;
    for (name, wt) in &worktrees {
        if !wt.join(".git").exists() {
            error = Some(format!("{name}: worktree is not a git checkout"));
            break;
        }
        let old = git_raw(wt, &["rev-parse", "--abbrev-ref", "HEAD"]).unwrap_or_default();
        if old.is_empty() || old == "HEAD" {
            error = Some(format!("{name}: detached HEAD"));
            break;
        }
        if old == new_name {
            continue;
        }
        if let Err(err) = git_raw(wt, &["branch", "-m", &old, &new_name]) {
            let text = if err.trim().is_empty() {
                format!("{name}: git branch -m failed")
            } else {
                err
            };
            error = Some(text);
            break;
        }
        applied.push((wt.clone(), old.clone()));
        let verified = git_raw(wt, &["rev-parse", "--abbrev-ref", "HEAD"]).unwrap_or_default();
        if verified != new_name {
            error = Some(format!(
                "{name}: rename verification failed (HEAD on {})",
                if verified.is_empty() {
                    "unknown"
                } else {
                    verified.as_str()
                }
            ));
            break;
        }
        renamed.push((name.clone(), old));
    }

    if let Some(err) = error {
        for (wt, old) in applied.iter().rev() {
            let _ = git_raw(wt, &["branch", "-m", &new_name, old]);
        }
        let reason: String = err.trim().chars().take(200).collect();
        return fail_result(current.clone(), current, reason);
    }

    let previous = if current.as_deref() == Some(new_name.as_str()) && !renamed.is_empty() {
        Some(renamed[0].1.clone())
    } else {
        current
    };
    RenameResult {
        ok: true,
        changed: true,
        branch: Some(new_name),
        old: previous,
        reason: None,
        changed_repos: renamed.into_iter().map(|(name, _old)| name).collect(),
    }
}

/// Approximate `runner.py:1115-1138` git footer for the published reply.
pub fn git_footer(cwd: &Path, repo_ctx: &Option<RepoCtx>) -> Option<String> {
    let ctx = repo_ctx.as_ref()?;
    if ctx.multi_repo && !ctx.repos.is_empty() {
        let mut sub_parts: Vec<String> = Vec::new();
        let mut any_git = false;
        for repo in &ctx.repos {
            let wt = cwd.join(&repo.name);
            let branch_result = git_raw(&wt, &["rev-parse", "--abbrev-ref", "HEAD"]);
            let head_result = git_raw(&wt, &["rev-parse", "--short", "HEAD"]);
            if branch_result.is_ok() || head_result.is_ok() {
                any_git = true;
            }
            let br = branch_result.unwrap_or_else(|_| repo.branch.clone());
            let hd = head_result.unwrap_or_default();
            let dirty = git_raw(&wt, &["status", "--porcelain"])
                .map(|text| !text.is_empty())
                .unwrap_or(false);
            let base_hd =
                git_raw(&wt, &["rev-parse", "--short", &repo.base_ref]).unwrap_or_default();
            if dirty || (!hd.is_empty() && !base_hd.is_empty() && hd != base_hd) {
                let mut tag = format!("`{}` (`{br}`", repo.name);
                if !hd.is_empty() {
                    tag.push_str(&format!(" · `{hd}`"));
                }
                if dirty {
                    tag.push_str(", dirty");
                }
                tag.push(')');
                sub_parts.push(tag);
            }
        }
        if !any_git {
            return None;
        }
        if !sub_parts.is_empty() {
            return Some(format!(
                "workdir `{}` · {}",
                ctx.name,
                sub_parts.join(" · ")
            ));
        }
        return Some(format!("workdir `{}` · branch `{}`", ctx.name, ctx.branch));
    }

    let branch_out = git_raw(cwd, &["rev-parse", "--abbrev-ref", "HEAD"]).ok()?;
    let branch = if branch_out.is_empty() {
        ctx.branch.clone()
    } else {
        branch_out
    };
    let head = git_raw(cwd, &["rev-parse", "--short", "HEAD"]).unwrap_or_default();
    let dirty = git_raw(cwd, &["status", "--porcelain"])
        .map(|text| !text.is_empty())
        .unwrap_or(false);
    let mut parts = vec![format!("repo `{}`", ctx.name), format!("branch `{branch}`")];
    if !head.is_empty() {
        parts.push(format!("HEAD `{head}`"));
    }
    if dirty {
        parts.push("uncommitted changes present".to_string());
    }
    Some(parts.join(" · "))
}

fn branch_is_pushed(worktrees: &[(String, PathBuf)], branches: &HashSet<String>) -> bool {
    if branches.is_empty() {
        return false;
    }
    for (_name, wt) in worktrees {
        if !wt.join(".git").exists() {
            continue;
        }
        let Ok(out) = git_raw(
            wt,
            &["for-each-ref", "--format=%(refname)", "refs/remotes/"],
        ) else {
            continue;
        };
        for line in out.lines() {
            let reference = line.trim();
            let Some(rest) = reference.strip_prefix("refs/remotes/") else {
                continue;
            };
            let mut candidates: HashSet<&str> = HashSet::new();
            if let Some(last) = rest.rsplit('/').next() {
                candidates.insert(last);
            }
            if let Some((_remote, branch_part)) = rest.split_once('/') {
                candidates.insert(branch_part);
            }
            if candidates.iter().any(|name| branches.contains(*name)) {
                return true;
            }
        }
    }
    false
}

fn repo_branch_names(worktrees: &[(String, PathBuf)]) -> HashSet<String> {
    let mut names = HashSet::new();
    for (_name, wt) in worktrees {
        if !wt.join(".git").exists() {
            continue;
        }
        let Ok(out) = git_raw(
            wt,
            &["for-each-ref", "--format=%(refname:short)", "refs/heads/"],
        ) else {
            continue;
        };
        for line in out.lines() {
            let line = line.trim();
            if !line.is_empty() {
                names.insert(line.to_string());
            }
        }
    }
    names
}

fn git_raw(cwd: &Path, args: &[&str]) -> Result<String, String> {
    let output = Command::new("git")
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .output()
        .map_err(|err| err.to_string())?;
    if output.status.success() {
        Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
    } else {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        if stderr.is_empty() {
            Err(String::from_utf8_lossy(&output.stdout).trim().to_string())
        } else {
            Err(stderr)
        }
    }
}

fn sha1_hex(data: &[u8]) -> String {
    let mut h: [u32; 5] = [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0];
    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut message = data.to_vec();
    message.push(0x80);
    while message.len() % 64 != 56 {
        message.push(0);
    }
    message.extend_from_slice(&bit_len.to_be_bytes());
    for chunk in message.as_chunks::<64>().0 {
        let mut words = [0u32; 80];
        for (index, word) in words.iter_mut().take(16).enumerate() {
            *word = u32::from_be_bytes([
                chunk[index * 4],
                chunk[index * 4 + 1],
                chunk[index * 4 + 2],
                chunk[index * 4 + 3],
            ]);
        }
        for index in 16..80 {
            words[index] =
                (words[index - 3] ^ words[index - 8] ^ words[index - 14] ^ words[index - 16])
                    .rotate_left(1);
        }
        let (mut a, mut b, mut c, mut d, mut e) = (h[0], h[1], h[2], h[3], h[4]);
        for (index, &word) in words.iter().enumerate() {
            let (f, k) = match index {
                0..=19 => ((b & c) | ((!b) & d), 0x5A827999),
                20..=39 => (b ^ c ^ d, 0x6ED9EBA1),
                40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1BBCDC),
                _ => (b ^ c ^ d, 0xCA62C1D6),
            };
            let temp = a
                .rotate_left(5)
                .wrapping_add(f)
                .wrapping_add(e)
                .wrapping_add(k)
                .wrapping_add(word);
            e = d;
            d = c;
            c = b.rotate_left(30);
            b = a;
            a = temp;
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
    }
    let mut digest = String::with_capacity(40);
    for word in h {
        for byte in word.to_be_bytes() {
            digest.push_str(&format!("{byte:02x}"));
        }
    }
    digest
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn git(cwd: &Path, args: &[&str]) -> String {
        let output = Command::new("git")
            .args(args)
            .current_dir(cwd)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "git {:?} failed: {}",
            args,
            String::from_utf8_lossy(&output.stderr)
        );
        String::from_utf8_lossy(&output.stdout).trim().to_string()
    }

    fn init_repo(path: &Path, branch: &str) {
        std::fs::create_dir_all(path).unwrap();
        git(path, &["init", "-q", "-b", branch]);
        git(path, &["config", "user.email", "test@example.com"]);
        git(path, &["config", "user.name", "Test"]);
        std::fs::write(path.join("file.txt"), "hello\n").unwrap();
        git(path, &["add", "file.txt"]);
        git(path, &["commit", "-qm", "init"]);
    }

    fn ctx(name: &str, branch: &str) -> Option<RepoCtx> {
        Some(RepoCtx {
            name: name.to_string(),
            branch: branch.to_string(),
            base_ref: "main".to_string(),
            mode: "worktree".to_string(),
            multi_repo: false,
            repos: Vec::new(),
        })
    }

    #[test]
    fn normalize_slug_and_placeholder_vectors() {
        assert_eq!(normalize_branch_slug("  My Feature!! "), "my-feature");
        assert_eq!(normalize_branch_slug("a//b--c"), "a/b-c");
        assert_eq!(normalize_branch_slug(&"a".repeat(80)).len(), 48);
        assert_eq!(normalize_branch_slug("!!!"), "");
        assert_eq!(branch_placeholder("555"), "wip-cfa1150f");
        assert!(is_placeholder_branch("wip-cfa1150f-2", "555"));
        assert!(!is_placeholder_branch("wip-cfa1150f-x", "555"));
        assert_eq!(title_slug("  Fix Thing!! "), "fix-thing");
        assert_eq!(title_slug("!!!"), "task");
    }

    #[test]
    fn rename_branch_is_idempotent_and_refuses_protected_names() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("repo");
        init_repo(&repo, "main");
        let placeholder = branch_placeholder("555");
        git(&repo, &["checkout", "-qb", &placeholder]);
        let repo_ctx = ctx("repo", &placeholder);

        let result = rename_branch(&repo, &repo_ctx, "555", "Fix Thing", "My Feature!!", false);
        assert!(result.ok);
        assert!(result.changed);
        assert_eq!(result.branch.as_deref(), Some("my-feature"));
        assert_eq!(result.old.as_deref(), Some(placeholder.as_str()));
        assert_eq!(result.reason, None);
        assert_eq!(result.changed_repos, vec!["repo".to_string()]);
        assert_eq!(
            git(&repo, &["rev-parse", "--abbrev-ref", "HEAD"]),
            "my-feature"
        );

        let again = rename_branch(
            &repo,
            &ctx("repo", "my-feature"),
            "555",
            "Fix Thing",
            "my-feature",
            false,
        );
        assert!(again.ok);
        assert!(!again.changed);
        assert_eq!(again.branch.as_deref(), Some("my-feature"));
        assert_eq!(again.changed_repos, Vec::<String>::new());

        // Starting from the placeholder, a reserved target is refused.
        git(&repo, &["checkout", "-qb", &placeholder]);
        let reserved = rename_branch(&repo, &repo_ctx, "555", "Fix Thing", "main", false);
        assert!(!reserved.ok);
        assert!(!reserved.changed);
        assert_eq!(
            reserved.reason.as_deref(),
            Some("`main` is a reserved branch name")
        );
        assert_eq!(
            git(&repo, &["rev-parse", "--abbrev-ref", "HEAD"]),
            placeholder
        );

        // A protected live branch is refused before reading the slug.
        git(&repo, &["checkout", "-q", "main"]);
        let protected = rename_branch(
            &repo,
            &ctx("repo", "main"),
            "555",
            "Fix Thing",
            "my-feature",
            false,
        );
        assert!(!protected.ok);
        assert!(!protected.changed);
        assert_eq!(
            protected.reason.as_deref(),
            Some("live branch is protected")
        );
        assert_eq!(git(&repo, &["rev-parse", "--abbrev-ref", "HEAD"]), "main");

        // Non-worktree mode and missing context do not rename.
        let mut inplace = ctx("repo", "main").unwrap();
        inplace.mode = "in-place".to_string();
        let refused = rename_branch(&repo, &Some(inplace), "555", "Fix", "feature", false);
        assert!(!refused.ok);
        assert_eq!(refused.reason.as_deref(), Some("not a git worktree"));
        let none = rename_branch(&repo, &None, "555", "Fix", "feature", false);
        assert!(!none.ok);
        assert_eq!(none.reason.as_deref(), Some("not a git worktree"));
    }

    #[test]
    fn approved_plan_falls_back_to_title_slug_on_placeholder() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("repo");
        let placeholder = branch_placeholder("555");
        init_repo(&repo, &placeholder);
        let result = rename_branch(
            &repo,
            &ctx("repo", &placeholder),
            "555",
            "Fix the Thing!",
            "",
            true,
        );
        assert!(result.ok);
        assert!(result.changed);
        assert_eq!(result.branch.as_deref(), Some("fix-the-thing"));
        assert_eq!(result.old.as_deref(), Some(placeholder.as_str()));
    }

    #[test]
    fn git_footer_reports_branch_head_and_dirtiness() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("repo");
        init_repo(&repo, "main");
        let repo_ctx = ctx("repo", "main");
        let footer = git_footer(&repo, &repo_ctx).unwrap();
        let head = git(&repo, &["rev-parse", "--short", "HEAD"]);
        assert_eq!(
            footer,
            format!("repo `repo` · branch `main` · HEAD `{head}`")
        );
        std::fs::write(repo.join("file.txt"), "changed\n").unwrap();
        let dirty = git_footer(&repo, &repo_ctx).unwrap();
        assert!(dirty.contains("uncommitted changes present"));
        assert!(git_footer(&repo, &None).is_none());
        let not_repo = dir.path().join("plain");
        std::fs::create_dir_all(&not_repo).unwrap();
        assert!(git_footer(&not_repo, &repo_ctx).is_none());
    }

    #[test]
    fn prepare_workspace_creates_scratch_directory() {
        let dir = tempfile::tempdir().unwrap();
        let tasks = dir.path().join("tasks");
        let repos = dir.path().join("repos");
        let env = HashMap::from([
            (
                "BELPHEGOR_TASKS_ROOT".to_string(),
                tasks.display().to_string(),
            ),
            (
                "BELPHEGOR_REPOS_ROOT".to_string(),
                repos.display().to_string(),
            ),
            (
                "BELPHEGOR_STATE_ROOT".to_string(),
                dir.path().join("state").display().to_string(),
            ),
        ]);
        let config = Config::resolve(&env, &dir.path().join("absent.toml"));
        let task = TaskRow {
            id: "555".to_string(),
            title: "Fix Thing".to_string(),
            description: String::new(),
            board_name: "General".to_string(),
            labels: vec!["scratch".to_string()],
        };
        let prepared = prepare_workspace(&config, &task, false);
        assert!(prepared.repo_ctx.is_none());
        assert!(prepared.warning.is_none());
        assert!(prepared.cwd.ends_with("task-555-fix-thing"));
        assert!(prepared.cwd.is_dir());
    }

    #[test]
    fn workspace_heads_key_multi_repo_by_repo_name() {
        let dir = tempfile::tempdir().unwrap();
        let mut repos = Vec::new();
        for name in ["alpha", "beta"] {
            let cwd = dir.path().join(name);
            std::fs::create_dir_all(&cwd).unwrap();
            std::process::Command::new("git")
                .args(["init", "-q"])
                .current_dir(&cwd)
                .status()
                .unwrap();
            std::process::Command::new("git")
                .args([
                    "-c",
                    "user.email=t@example.test",
                    "-c",
                    "user.name=Test",
                    "commit",
                    "-q",
                    "--allow-empty",
                    "-m",
                    "start",
                ])
                .current_dir(&cwd)
                .status()
                .unwrap();
            repos.push(crate::preview_support::RepoEntry {
                name: name.to_string(),
                branch: format!("wip-{name}"),
                base_ref: "origin/main".to_string(),
            });
        }
        let ctx = Some(RepoCtx {
            name: "multi".to_string(),
            branch: "wip-alpha".to_string(),
            base_ref: "origin/main".to_string(),
            mode: "worktree".to_string(),
            multi_repo: true,
            repos,
        });
        let heads = workspace_heads(dir.path(), &ctx);
        assert_eq!(heads.len(), 2);
        assert!(heads.contains_key("alpha"));
        assert!(heads.contains_key("beta"));
        for (key, head) in &heads {
            assert_eq!(head, &head_full(&dir.path().join(key)));
        }
    }

    #[test]
    fn protected_branches_and_commit_run_match_python() {
        for name in ["main", " MASTER ", "trunk", "HEAD", "detached"] {
            assert!(is_protected_branch(name), "{name}");
        }
        assert!(!is_protected_branch("feature/x"));
        assert!(!tracked_dirty_lines("?? screenshot.png\n"));
        assert!(tracked_dirty_lines(" M src/lib.rs\n?? shot.png\n"));

        let dir = tempfile::tempdir().unwrap();
        let cwd = dir.path();
        let git = |args: &[&str]| {
            std::process::Command::new("git")
                .args(args)
                .current_dir(cwd)
                .output()
                .unwrap()
        };
        git(&["init", "-q"]);
        git(&["config", "user.email", "t@example.test"]);
        git(&["config", "user.name", "Test"]);
        std::fs::write(cwd.join("a.txt"), "one").unwrap();
        git(&["add", "-A"]);
        git(&["commit", "-q", "-m", "start"]);
        std::fs::write(cwd.join("a.txt"), "two").unwrap();
        let commit = commit_run(cwd, "run: second").expect("tracked change committed");
        assert!(!commit.is_empty());
        assert!(status_porcelain(cwd).is_empty());
        assert!(commit_run(cwd, "run: third").is_none());
    }

    fn workspace_config(root: &Path) -> Config {
        let tasks = root.join("tasks");
        let repos = root.join("repos");
        std::fs::create_dir_all(&tasks).unwrap();
        std::fs::create_dir_all(&repos).unwrap();
        let env = HashMap::from([
            (
                "BELPHEGOR_TASKS_ROOT".to_string(),
                tasks.display().to_string(),
            ),
            (
                "BELPHEGOR_REPOS_ROOT".to_string(),
                repos.display().to_string(),
            ),
            (
                "BELPHEGOR_STATE_ROOT".to_string(),
                root.join("state").display().to_string(),
            ),
        ]);
        Config::resolve(&env, &root.join("absent.toml"))
    }

    fn suite_task(board: &str) -> TaskRow {
        TaskRow {
            id: "777".to_string(),
            title: "Cross fix".to_string(),
            description: String::new(),
            board_name: board.to_string(),
            labels: Vec::new(),
        }
    }

    #[test]
    fn multi_repo_plans_lazily_and_provisions_only_selected_repos() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = workspace_config(dir.path());
        init_repo(&cfg.repos_root.join("suite").join("api"), "main");
        init_repo(&cfg.repos_root.join("suite").join("web"), "main");
        let row = suite_task("suite");
        let placeholder = branch_placeholder("777");

        // Fresh planning creates no worktrees and no branches.
        let (cwd, ctx) = ensure_task_workspace(&cfg, &row, true).unwrap();
        let owned = ctx.unwrap();
        assert!(owned.multi_repo);
        assert_eq!(owned.mode, "worktree");
        assert!(owned.repos.is_empty());
        assert_eq!(owned.branch, placeholder);
        assert!(!cwd.join("api").exists());
        assert!(!cwd.join("web").exists());
        assert!(
            git(
                &cfg.repos_root.join("suite/api"),
                &["branch", "--list", &placeholder]
            )
            .is_empty()
        );

        // Missing metadata on implementation creates no worktrees.
        let (cwd2, ctx2) = ensure_task_workspace(&cfg, &row, false).unwrap();
        assert_eq!(cwd2, cwd);
        let owned2 = ctx2.unwrap();
        assert!(owned2.repos.is_empty());
        assert!(!cwd.join("api").exists());
        assert!(!cwd.join("web").exists());

        // A stored selection provisions only the selected repo on the shared branch.
        save_workspace_plan(
            &cwd,
            &WorkspacePlan {
                repos: vec!["web".to_string()],
                branch: None,
            },
        )
        .unwrap();
        let (selected_cwd, selected_ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
        assert_eq!(selected_cwd, cwd);
        let selected = selected_ctx.unwrap();
        assert_eq!(
            selected
                .repos
                .iter()
                .map(|repo| repo.name.as_str())
                .collect::<Vec<_>>(),
            vec!["web"]
        );
        assert_eq!(selected.branch, placeholder);
        assert!(!cwd.join("api").exists());
        assert!(cwd.join("web/.git").exists());
        assert_eq!(
            git(&cwd.join("web"), &["rev-parse", "--abbrev-ref", "HEAD"]),
            placeholder
        );

        // Planning reuses existing worktrees without provisioning others.
        let (_, plan_ctx) = ensure_task_workspace(&cfg, &row, true).unwrap();
        let plan_owned = plan_ctx.unwrap();
        assert_eq!(
            plan_owned
                .repos
                .iter()
                .map(|repo| repo.name.as_str())
                .collect::<Vec<_>>(),
            vec!["web"]
        );
        assert!(!cwd.join("api").exists());

        // Without metadata, an existing legacy worktree is still reused.
        std::fs::remove_file(cwd.join(WORKSPACE_PLAN_FILE)).unwrap();
        let (_, legacy_ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
        let legacy = legacy_ctx.unwrap();
        assert_eq!(
            legacy
                .repos
                .iter()
                .map(|repo| repo.name.as_str())
                .collect::<Vec<_>>(),
            vec!["web"]
        );
        assert!(!cwd.join("api").exists());
    }

    #[test]
    fn select_workdir_repos_validates_and_canonicalizes_names() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = workspace_config(dir.path());
        init_repo(&cfg.repos_root.join("clerk"), "main");
        init_repo(&cfg.repos_root.join("suite").join("api"), "main");
        init_repo(&cfg.repos_root.join("suite").join("web"), "main");

        let row = suite_task("suite");
        let selected = select_workdir_repos(
            &cfg,
            &row,
            &["WEB".to_string(), "api".to_string(), "web".to_string()],
        )
        .unwrap();
        assert_eq!(selected, vec!["web".to_string(), "api".to_string()]);

        let unknown = select_workdir_repos(&cfg, &row, &["missing".to_string()]).unwrap_err();
        assert!(unknown.contains("available: api, web"), "{unknown}");
        let empty = select_workdir_repos(&cfg, &row, &[]).unwrap_err();
        assert!(empty.contains("available: api, web"), "{empty}");

        let single = suite_task("clerk");
        let single_err = select_workdir_repos(&cfg, &single, &["clerk".to_string()]).unwrap_err();
        assert!(single_err.contains("not multi-repo"), "{single_err}");
        let no_workdir =
            select_workdir_repos(&cfg, &suite_task("General"), &["api".to_string()]).unwrap_err();
        assert!(no_workdir.contains("no multi-repo workdir"), "{no_workdir}");
    }

    #[test]
    fn workspace_plan_round_trips_and_tolerates_missing_fields() {
        let dir = tempfile::tempdir().unwrap();
        let plan = WorkspacePlan {
            repos: vec!["api".to_string()],
            branch: Some("feature".to_string()),
        };
        save_workspace_plan(dir.path(), &plan).unwrap();
        assert_eq!(read_workspace_plan(dir.path()), Some(plan));
        std::fs::write(
            dir.path().join(WORKSPACE_PLAN_FILE),
            "{\"repos\":[\"api\"]}",
        )
        .unwrap();
        assert_eq!(
            read_workspace_plan(dir.path()),
            Some(WorkspacePlan {
                repos: vec!["api".to_string()],
                branch: None,
            })
        );
        std::fs::write(dir.path().join(WORKSPACE_PLAN_FILE), "not json").unwrap();
        assert_eq!(read_workspace_plan(dir.path()), None);
    }
}
