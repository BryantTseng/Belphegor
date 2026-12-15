//! Read-only support data for `GET /api/prompts/preview` parity with Python:
//! card/comments lookup, journal approval state, workspace preview derivation,
//! and available access tool descriptions.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

use rusqlite::OptionalExtension;

use crate::config::{Config, python_resolve_path};
use crate::db;

const WORKTREE_LABEL: &str = "worktree";
const INPLACE_LABEL: &str = "in-place";
const SCRATCH_LABEL: &str = "scratch";
const REPO_LABEL_PREFIX: &str = "repo:";
const GIT_BRANCH_TIMEOUT: Duration = Duration::from_secs(30);

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TaskRow {
    pub id: String,
    pub title: String,
    pub description: String,
    pub board_name: String,
    pub labels: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommentRow {
    pub body_text: String,
    pub is_bot: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RepoEntry {
    pub name: String,
    pub branch: String,
    pub base_ref: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RepoCtx {
    pub name: String,
    pub branch: String,
    pub base_ref: String,
    pub mode: String,
    pub multi_repo: bool,
    pub repos: Vec<RepoEntry>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorkspacePreview {
    pub cwd: PathBuf,
    pub repo_ctx: Option<RepoCtx>,
    pub warning: Option<String>,
}

/// `sqlite.get_task` + `sqlite.get_comments` (`providers/sqlite.py:566-606,
/// 971-1019`): validated id, session-stripped description, labels in board
/// order (plus the description-derived session label), comments in
/// `created_at, seq` order with stripped bodies and stored bot kind.
pub fn load_task_and_comments(
    config: &Config,
    card_id: &str,
) -> Result<(TaskRow, Vec<CommentRow>), String> {
    let tid = db::py_strip(card_id);
    if !valid_task_id(tid) {
        return Err("invalid task id".to_string());
    }
    let conn = db::open(&config.db_path).map_err(|err| err.to_string())?;
    let card = conn
        .query_row(
            "SELECT c.title, c.description, b.name FROM cards c \
             JOIN boards b ON b.id = c.board_id \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [tid],
            |row| {
                Ok((
                    row.get::<_, Option<String>>(0)?,
                    row.get::<_, Option<String>>(1)?,
                    row.get::<_, Option<String>>(2)?,
                ))
            },
        )
        .optional()
        .map_err(|err| err.to_string())?;
    let Some((title, description, board_name)) = card else {
        return Err(format!("card {tid} not found"));
    };
    let (description, session_id) = db::split_session(description.as_deref().unwrap_or(""));
    let mut labels: Vec<String> = db::label_dicts(&conn, tid)
        .map_err(db_error_string)?
        .into_iter()
        .map(|label| label.title)
        .collect();
    if let Some(session_id) = session_id
        && !labels.iter().any(|title| title.starts_with("session:"))
    {
        labels.push(format!("session:{session_id}"));
    }

    let mut stmt = conn
        .prepare(
            "SELECT body_text, author_kind FROM comments \
             WHERE card_id = ?1 ORDER BY created_at, seq",
        )
        .map_err(|err| err.to_string())?;
    let rows = stmt
        .query_map([tid], |row| {
            Ok((
                row.get::<_, Option<String>>(0)?,
                row.get::<_, Option<String>>(1)?,
            ))
        })
        .map_err(|err| err.to_string())?;
    let mut comments = Vec::new();
    for row in rows {
        let (body_text, author_kind) = row.map_err(|err| err.to_string())?;
        let body_text = db::py_strip(body_text.as_deref().unwrap_or("")).to_string();
        let raw_kind = author_kind.unwrap_or_default();
        let kind = if raw_kind.is_empty() {
            "bot".to_string()
        } else {
            raw_kind
        };
        comments.push(CommentRow {
            body_text,
            is_bot: kind.to_lowercase() == "bot",
        });
    }

    Ok((
        TaskRow {
            id: tid.to_string(),
            title: title.unwrap_or_default(),
            description,
            board_name: board_name.unwrap_or_default(),
            labels,
        },
        comments,
    ))
}

fn valid_task_id(card_id: &str) -> bool {
    !card_id.is_empty()
        && card_id.len() <= 128
        && card_id
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

fn db_error_string(err: db::DbError) -> String {
    match err {
        db::DbError::Value(message) | db::DbError::Key(message) => message,
        db::DbError::Db(err) => err.to_string(),
        db::DbError::Io(err) => err.to_string(),
    }
}

/// `run_events.has_approved_plan` (`run_events.py:490-590,826-839`): true
/// when any journal event stream for this card contains a `run.started` with
/// `kind == "implement"`. Corrupt lines/files are skipped; any failure is
/// treated as not approved.
pub fn has_approved_plan(state_root: &Path, task_id: &str) -> bool {
    let root = state_root.join("runs").join(journal_slug(task_id));
    if !root.is_dir() {
        return false;
    }
    let Ok(entries) = fs::read_dir(&root) else {
        return false;
    };
    for entry in entries.flatten() {
        let path = entry.path().join("events.jsonl");
        let Ok(bytes) = fs::read(&path) else {
            continue;
        };
        let text = String::from_utf8_lossy(&bytes);
        let mut kinds: HashMap<String, bool> = HashMap::new();
        for raw in text.lines() {
            if raw.trim().is_empty() {
                continue;
            }
            let Ok(value) = serde_json::from_str::<serde_json::Value>(raw) else {
                continue;
            };
            let Some(event) = value.as_object() else {
                continue;
            };
            let rid = json_rid(event.get("run_id"));
            if rid.is_empty() {
                continue;
            }
            let started = matches!(
                event.get("type"),
                Some(serde_json::Value::String(kind)) if kind == "run.started"
            );
            if started {
                let approved = matches!(
                    event.get("kind"),
                    Some(serde_json::Value::String(kind)) if kind == "implement"
                );
                kinds.insert(rid, approved);
            } else {
                kinds.entry(rid).or_insert(false);
            }
        }
        if kinds.values().any(|approved| *approved) {
            return true;
        }
    }
    false
}

fn json_rid(value: Option<&serde_json::Value>) -> String {
    use serde_json::Value;
    match value {
        None | Some(Value::Null) => String::new(),
        Some(Value::Bool(flag)) => {
            if *flag {
                "True".to_string()
            } else {
                String::new()
            }
        }
        Some(Value::Number(number)) => {
            if number.as_f64() == Some(0.0) {
                String::new()
            } else {
                number.to_string()
            }
        }
        Some(Value::String(text)) => text.clone(),
        Some(Value::Array(items)) if items.is_empty() => String::new(),
        Some(Value::Object(table)) if table.is_empty() => String::new(),
        Some(other) => other.to_string(),
    }
}

/// `run_events._slug(raw, "task")` (`run_events.py:141-143`).
fn journal_slug(value: &str) -> String {
    let raw = db::py_strip(value);
    let mut cleaned = String::new();
    let mut in_unsafe = false;
    for ch in raw.chars() {
        if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
            cleaned.push(ch);
            in_unsafe = false;
        } else if !in_unsafe {
            cleaned.push('_');
            in_unsafe = true;
        }
    }
    let truncated: String = cleaned.chars().take(120).collect();
    let trimmed = truncated.trim_matches(|ch| ch == '.' || ch == '_');
    if trimmed.is_empty() {
        "task".to_string()
    } else {
        trimmed.to_string()
    }
}

/// Derive the workspace a run would use without creating anything, matching
/// `workspace.preview_workspace` (`belphegor/workspace.py:379-524`). Any
/// derivation error falls back to synthetic preview defaults with a warning.
pub fn preview_workspace(config: &Config, task: &TaskRow) -> WorkspacePreview {
    match derive_workspace(config, task) {
        Ok((cwd, repo_ctx)) => WorkspacePreview {
            cwd,
            repo_ctx,
            warning: None,
        },
        Err(error) => WorkspacePreview {
            cwd: config.tasks_root.join("preview"),
            repo_ctx: Some(RepoCtx {
                name: "repo".to_string(),
                branch: "preview".to_string(),
                base_ref: "origin/main".to_string(),
                mode: WORKTREE_LABEL.to_string(),
                multi_repo: false,
                repos: Vec::new(),
            }),
            warning: Some(format!(
                "Could not derive workspace ({error}); using preview defaults."
            )),
        },
    }
}

fn derive_workspace(config: &Config, task: &TaskRow) -> Result<(PathBuf, Option<RepoCtx>), String> {
    let title_slug = title_slug(&task.title);
    let branch_slug = branch_placeholder(&task.id);
    let ws_mode = workspace_mode_of(config, task)?;
    let resolved = resolve_workdir(config, task)?;

    if let Some((workdir_name, repo_list)) = resolved {
        if repo_list.len() == 1 {
            let (repo_name, repo_path) = &repo_list[0];
            if !repo_path.join(".git").exists() {
                return Err(format!(
                    "Configured repo `{repo_name}` is not a git repo: {}",
                    repo_path.display()
                ));
            }
            if ws_mode.as_deref() == Some(INPLACE_LABEL) {
                let branch = git(repo_path, &["rev-parse", "--abbrev-ref", "HEAD"])?;
                let branch = if branch.is_empty() {
                    "HEAD".to_string()
                } else {
                    branch
                };
                let base_ref = default_base_ref(repo_path)?;
                return Ok((
                    repo_path.clone(),
                    Some(RepoCtx {
                        name: repo_name.clone(),
                        branch,
                        base_ref,
                        mode: INPLACE_LABEL.to_string(),
                        multi_repo: false,
                        repos: Vec::new(),
                    }),
                ));
            }

            let default_branch = unique_branch_name(std::slice::from_ref(repo_path), &branch_slug);
            let existing = glob_task_dirs(
                &config.tasks_root,
                &format!("{workdir_name}-task-{}-", task.id),
            );
            let wt = match existing.first() {
                Some(first) if first.join(".git").exists() => first.clone(),
                _ => config
                    .tasks_root
                    .join(format!("{workdir_name}-task-{}-{branch_slug}", task.id)),
            };
            let branch = if wt.join(".git").exists() {
                git(&wt, &["rev-parse", "--abbrev-ref", "HEAD"])?
            } else {
                default_branch.clone()
            };
            let branch = if branch.is_empty() {
                default_branch
            } else {
                branch
            };
            let base_ref = default_base_ref(repo_path)?;
            return Ok((
                wt,
                Some(RepoCtx {
                    name: repo_name.clone(),
                    branch,
                    base_ref,
                    mode: WORKTREE_LABEL.to_string(),
                    multi_repo: false,
                    repos: Vec::new(),
                }),
            ));
        }

        if repo_list.len() > 1 {
            let existing = glob_task_dirs(
                &config.tasks_root,
                &format!("{workdir_name}-task-{}-", task.id),
            );
            let existing_dir = existing.first().filter(|path| path.is_dir()).cloned();
            let umbrella = existing_dir.clone().unwrap_or_else(|| {
                config
                    .tasks_root
                    .join(format!("{workdir_name}-task-{}-{branch_slug}", task.id))
            });
            if ws_mode.as_deref() == Some(INPLACE_LABEL) {
                let parent_dir = parent_or_self(&repo_list[0].1);
                let mut repos = Vec::new();
                for (name, path) in &repo_list {
                    let branch = git(path, &["rev-parse", "--abbrev-ref", "HEAD"])?;
                    let branch = if branch.is_empty() {
                        "HEAD".to_string()
                    } else {
                        branch
                    };
                    repos.push(RepoEntry {
                        name: name.clone(),
                        branch,
                        base_ref: default_base_ref(path)?,
                    });
                }
                let branch = repos[0].branch.clone();
                let base_ref = repos[0].base_ref.clone();
                return Ok((
                    parent_dir,
                    Some(RepoCtx {
                        name: workdir_name,
                        branch,
                        base_ref,
                        mode: INPLACE_LABEL.to_string(),
                        multi_repo: true,
                        repos,
                    }),
                ));
            }

            let plan = crate::workspace_ops::read_workspace_plan(&umbrella);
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
                .filter(|(name, _)| {
                    selected.contains(&name.to_lowercase())
                        || umbrella.join(name).join(".git").exists()
                })
                .cloned()
                .collect();
            let existing_branch = effective.iter().find_map(|(name, _)| {
                let wt = umbrella.join(name);
                if !wt.join(".git").exists() {
                    return None;
                }
                let current = git(&wt, &["rev-parse", "--abbrev-ref", "HEAD"]).ok()?;
                (!current.is_empty() && current != "HEAD").then_some(current)
            });
            let fallback = existing_branch.unwrap_or_else(|| {
                let effective_paths: Vec<PathBuf> =
                    effective.iter().map(|(_, path)| path.clone()).collect();
                unique_branch_name(&effective_paths, &branch_slug)
            });
            let mut repos = Vec::new();
            for (name, path) in &effective {
                let wt = umbrella.join(name);
                let mut branch = if wt.join(".git").exists() {
                    git(&wt, &["rev-parse", "--abbrev-ref", "HEAD"])?
                } else {
                    String::new()
                };
                if branch.is_empty() {
                    branch = fallback.clone();
                }
                repos.push(RepoEntry {
                    name: name.clone(),
                    branch,
                    base_ref: default_base_ref(path)?,
                });
            }
            let branch = repos
                .first()
                .map(|entry| entry.branch.clone())
                .unwrap_or_else(|| fallback.clone());
            let base_ref = match repos.first() {
                Some(entry) => entry.base_ref.clone(),
                None => default_base_ref(&repo_list[0].1)?,
            };
            return Ok((
                umbrella,
                Some(RepoCtx {
                    name: workdir_name,
                    branch,
                    base_ref,
                    mode: WORKTREE_LABEL.to_string(),
                    multi_repo: true,
                    repos,
                }),
            ));
        }
    }

    let existing = glob_task_dirs(&config.tasks_root, &format!("task-{}-", task.id));
    let dir = existing.first().cloned().unwrap_or_else(|| {
        config
            .tasks_root
            .join(format!("task-{}-{title_slug}", task.id))
    });
    Ok((dir, None))
}

/// `workspace.workspace_mode_of` + `task_model.workspace_mode_of`
/// (`belphegor/workspace.py:147-163`, `task_model.py:172-204`).
pub(crate) fn workspace_mode_of(config: &Config, task: &TaskRow) -> Result<Option<String>, String> {
    let low: Vec<String> = task
        .labels
        .iter()
        .map(|label| db::py_strip(label).to_lowercase())
        .collect();
    let board_key = db::py_strip(&task.board_name).to_lowercase();
    if !board_key.is_empty() {
        let workdirs = discover_workdirs(config)?;
        if !workdirs.contains_key(&board_key) {
            return Ok(Some(SCRATCH_LABEL.to_string()));
        }
    }
    if low.iter().any(|label| label == SCRATCH_LABEL) {
        return Ok(Some(SCRATCH_LABEL.to_string()));
    }
    if low
        .iter()
        .any(|label| *label == config.just_do_it_label.to_lowercase())
    {
        return Ok(Some(WORKTREE_LABEL.to_string()));
    }
    if low.iter().any(|label| label == INPLACE_LABEL) {
        return Ok(Some(INPLACE_LABEL.to_string()));
    }
    if low.iter().any(|label| label == WORKTREE_LABEL) {
        return Ok(Some(WORKTREE_LABEL.to_string()));
    }
    if low.iter().any(|label| label.starts_with(REPO_LABEL_PREFIX)) {
        return Ok(Some(WORKTREE_LABEL.to_string()));
    }
    if !board_key.is_empty() {
        return Ok(Some(WORKTREE_LABEL.to_string()));
    }
    Ok(None)
}

pub(crate) type ResolvedWorkdir = Option<(String, Vec<(String, PathBuf)>)>;

/// `workspace.resolve_workdir` (`belphegor/workspace.py:111-144`).
pub(crate) fn resolve_workdir(config: &Config, task: &TaskRow) -> Result<ResolvedWorkdir, String> {
    let stripped: Vec<String> = task
        .labels
        .iter()
        .map(|label| db::py_strip(label).to_string())
        .collect();
    let lower: Vec<String> = stripped.iter().map(|label| label.to_lowercase()).collect();
    if lower.iter().any(|label| label == SCRATCH_LABEL) {
        return Ok(None);
    }
    let workdirs = discover_workdirs(config)?;
    let board_key = db::py_strip(&task.board_name).to_lowercase();
    if !board_key.is_empty() {
        if let Some(repo_list) = workdirs.get(&board_key) {
            return Ok(Some((board_key, repo_list.clone())));
        }
        return Ok(None);
    }
    let repos = discover_repos(config)?;
    for (raw, low) in stripped.iter().zip(lower.iter()) {
        if !low.starts_with(REPO_LABEL_PREFIX) {
            continue;
        }
        let after_prefix: String = raw
            .chars()
            .skip(REPO_LABEL_PREFIX.chars().count())
            .collect();
        let val = db::py_strip(&after_prefix);
        let key = val.to_lowercase();
        if let Some(repo_list) = workdirs.get(&key) {
            return Ok(Some((key, repo_list.clone())));
        }
        if let Some(path) = repos.get(&key) {
            return Ok(Some((key.clone(), vec![(key, path.clone())])));
        }
        let path = python_resolve_path(val);
        if path.is_dir() && path.join(".git").exists() {
            let name = path
                .file_name()
                .map(|part| part.to_string_lossy().to_lowercase())
                .unwrap_or_default();
            return Ok(Some((name.clone(), vec![(name, path)])));
        }
        let mut available: Vec<&String> = workdirs.keys().collect();
        available.sort();
        let available_text = if available.is_empty() {
            "none".to_string()
        } else {
            available
                .iter()
                .map(|name| name.as_str())
                .collect::<Vec<_>>()
                .join(", ")
        };
        return Err(format!(
            "Card requests `repo:{val}`, which was not found under {} or BELPHEGOR_REPOS (available: {}).",
            config.repos_root.display(),
            available_text
        ));
    }
    Ok(None)
}

/// `workspace.discover_repos` (`belphegor/workspace.py:27-37`).
pub(crate) fn discover_repos(config: &Config) -> Result<HashMap<String, PathBuf>, String> {
    let mut out = HashMap::new();
    if config.repos_root.is_dir() {
        for child in read_dir_sorted(&config.repos_root)? {
            let name = file_name_string(&child);
            if name.starts_with('.') {
                continue;
            }
            if child.is_dir() && child.join(".git").exists() {
                let resolved = fs::canonicalize(&child).unwrap_or(child);
                out.insert(name.to_lowercase(), resolved);
            }
        }
    }
    for (name, path) in &config.extra_repos {
        out.insert(name.clone(), path.clone());
    }
    Ok(out)
}

/// `workspace.discover_workdirs` (`belphegor/workspace.py:40-75`).
pub(crate) fn discover_workdirs(
    config: &Config,
) -> Result<HashMap<String, Vec<(String, PathBuf)>>, String> {
    let mut out: HashMap<String, Vec<(String, PathBuf)>> = HashMap::new();
    if config.repos_root.is_dir() {
        for child in read_dir_sorted(&config.repos_root)? {
            let name = file_name_string(&child);
            if name.starts_with('.') || !child.is_dir() {
                continue;
            }
            let key = name.to_lowercase();
            if child.join(".git").exists() {
                let resolved = fs::canonicalize(&child).unwrap_or(child);
                out.insert(key.clone(), vec![(key, resolved)]);
            } else {
                let mut subs = Vec::new();
                for sub in read_dir_sorted(&child)? {
                    let sub_name = file_name_string(&sub);
                    if sub_name.starts_with('.') || !sub.is_dir() || !sub.join(".git").exists() {
                        continue;
                    }
                    let sub_key = sub_name.to_lowercase();
                    let resolved = fs::canonicalize(&sub).unwrap_or(sub);
                    subs.push((sub_key, resolved));
                }
                if !subs.is_empty() {
                    out.insert(key, subs);
                }
            }
        }
    }
    for (name, path) in &config.extra_repos {
        if path.join(".git").exists() {
            out.insert(name.clone(), vec![(name.clone(), path.clone())]);
        } else if path.is_dir() {
            let mut subs = Vec::new();
            for sub in read_dir_sorted(path)? {
                let sub_name = file_name_string(&sub);
                if sub_name.starts_with('.') || !sub.is_dir() || !sub.join(".git").exists() {
                    continue;
                }
                let sub_key = sub_name.to_lowercase();
                let resolved = fs::canonicalize(&sub).unwrap_or(sub);
                subs.push((sub_key, resolved));
            }
            if !subs.is_empty() {
                out.insert(name.clone(), subs);
            }
        }
    }
    Ok(out)
}

fn file_name_string(path: &Path) -> String {
    path.file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default()
}

fn read_dir_sorted(path: &Path) -> Result<Vec<PathBuf>, String> {
    let mut out = Vec::new();
    let entries = fs::read_dir(path).map_err(|err| err.to_string())?;
    for entry in entries {
        let entry = entry.map_err(|err| err.to_string())?;
        out.push(entry.path());
    }
    out.sort();
    Ok(out)
}

/// `sorted(TASKS_ROOT.glob(pattern))` where the only wildcard is the trailing
/// `*` on a task directory name.
fn glob_task_dirs(tasks_root: &Path, prefix: &str) -> Vec<PathBuf> {
    // shortcut: a workdir directory name containing glob metacharacters is
    // matched literally; upgrade if repo names may use `*`, `?`, or `[...]`.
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

/// `task_model._slug` (`belphegor/task_model.py:140-141`).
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

/// `task_model.branch_placeholder` (`belphegor/task_model.py:147-154`).
fn branch_placeholder(task_id: &str) -> String {
    let digest = sha1_hex(task_id.as_bytes());
    format!("wip-{}", &digest[..8])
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

/// `workspace._default_base_ref` (`belphegor/workspace.py:164-168`).
fn default_base_ref(repo_path: &Path) -> Result<String, String> {
    for reference in ["origin/main", "origin/master", "main", "master"] {
        if !git(repo_path, &["rev-parse", "-q", "--verify", reference])?.is_empty() {
            return Ok(reference.to_string());
        }
    }
    Ok("HEAD".to_string())
}

/// Read-only `git rev-parse` in `cwd`; stdout stripped, stale errors ignored.
fn git(cwd: &Path, args: &[&str]) -> Result<String, String> {
    let output = Command::new("git")
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .output()
        .map_err(|err| err.to_string())?;
    Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
}

/// `workspace._repo_branch_names` + `workspace._unique_branch_name`
/// (`belphegor/workspace.py:221-267`).
fn unique_branch_name(repo_paths: &[PathBuf], slug: &str) -> String {
    let stripped = db::py_strip(slug);
    let base = if stripped.is_empty() {
        "task"
    } else {
        stripped
    };
    let taken = repo_branch_names(repo_paths);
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

fn repo_branch_names(repo_paths: &[PathBuf]) -> HashSet<String> {
    let mut names = HashSet::new();
    for repo_path in repo_paths {
        let mut command = Command::new("git");
        command.arg("-C").arg(repo_path).args([
            "for-each-ref",
            "--format=%(refname:short)",
            "refs/heads/",
        ]);
        let Some((status, stdout)) = crate::tools::run_with_timeout(command, GIT_BRANCH_TIMEOUT)
        else {
            continue;
        };
        if !status.success() {
            continue;
        }
        let text = String::from_utf8_lossy(&stdout);
        for line in text.lines() {
            let line = line.trim();
            if !line.is_empty() {
                names.insert(line.to_string());
            }
        }
    }
    names
}

fn parent_or_self(path: &Path) -> PathBuf {
    match path.parent() {
        Some(parent) if parent.as_os_str().is_empty() => PathBuf::from("."),
        Some(parent) => parent.to_path_buf(),
        None => path.to_path_buf(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn config_for(dir: &Path) -> Config {
        let repos_root = dir.join("repos");
        let tasks_root = dir.join("tasks");
        fs::create_dir_all(&repos_root).unwrap();
        fs::create_dir_all(&tasks_root).unwrap();
        let env = HashMap::from([
            (
                "BELPHEGOR_REPOS_ROOT".to_string(),
                repos_root.display().to_string(),
            ),
            (
                "BELPHEGOR_TASKS_ROOT".to_string(),
                tasks_root.display().to_string(),
            ),
            (
                "BELPHEGOR_STATE_ROOT".to_string(),
                dir.join("state").display().to_string(),
            ),
        ]);
        Config::resolve(&env, &dir.join("absent.toml"))
    }

    fn task(id: &str, board: &str, labels: &[&str]) -> TaskRow {
        TaskRow {
            id: id.to_string(),
            title: "Fix thing".to_string(),
            description: String::new(),
            board_name: board.to_string(),
            labels: labels.iter().map(|label| label.to_string()).collect(),
        }
    }

    fn fake_repo(path: &Path) {
        fs::create_dir_all(path.join(".git")).unwrap();
    }

    #[test]
    fn sha1_and_slug_match_python_vectors() {
        assert_eq!(sha1_hex(b""), "da39a3ee5e6b4b0d3255bfef95601890afd80709");
        assert_eq!(sha1_hex(b"abc"), "a9993e364706816aba3e25717850c26c9cd0d89d");
        assert_eq!(branch_placeholder("555"), "wip-cfa1150f");
        assert_eq!(title_slug("  WTF is dirty? "), "wtf-is-dirty");
        assert_eq!(title_slug("!!!"), "task");
        assert_eq!(title_slug(&"a".repeat(50)), "a".repeat(40));
    }

    #[test]
    fn has_approved_plan_scans_journal_and_falls_back_false() {
        let dir = tempfile::tempdir().unwrap();
        let state = dir.path();
        assert!(!has_approved_plan(state, "card1"));
        let session = state.join("runs").join("card1").join("ses_a");
        fs::create_dir_all(&session).unwrap();
        fs::write(
            session.join("events.jsonl"),
            "not json\n{\"type\":\"run.started\",\"run_id\":\"r1\",\"kind\":\"plan\"}\n{\"type\":\"run.finished\",\"run_id\":\"r1\"}\n",
        )
        .unwrap();
        assert!(!has_approved_plan(state, "card1"));
        fs::write(
            session.join("events.jsonl"),
            "{\"type\":\"run.started\",\"run_id\":\"r2\",\"kind\":\"implement\"}\n",
        )
        .unwrap();
        assert!(has_approved_plan(state, "card1"));
        // Corrupt sibling journal files do not hide an approved stream.
        let other = state.join("runs").join("card1").join("ses_b");
        fs::create_dir_all(&other).unwrap();
        fs::write(other.join("events.jsonl"), "{broken\n").unwrap();
        assert!(has_approved_plan(state, "card1"));
        assert!(!has_approved_plan(state, "missing"));
    }

    #[test]
    fn workspace_modes_and_paths_follow_label_precedence() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = config_for(dir.path());
        fake_repo(&cfg.repos_root.join("clerk"));
        fake_repo(&cfg.repos_root.join("suite").join("api"));
        fake_repo(&cfg.repos_root.join("suite").join("web"));

        // Repo board defaults to worktree with placeholder branch and no writes.
        let preview = preview_workspace(&cfg, &task("555", "clerk", &[]));
        assert!(preview.warning.is_none());
        let ctx = preview.repo_ctx.unwrap();
        assert_eq!(ctx.mode, "worktree");
        assert_eq!(ctx.name, "clerk");
        assert_eq!(ctx.branch, "wip-cfa1150f");
        assert!(preview.cwd.ends_with("clerk-task-555-wip-cfa1150f"));
        assert!(!preview.cwd.exists());

        // scratch label wins over the repo board and resolves to scratch path.
        let preview = preview_workspace(&cfg, &task("555", "clerk", &["scratch"]));
        assert!(preview.warning.is_none());
        assert!(preview.repo_ctx.is_none());
        assert!(preview.cwd.ends_with("task-555-fix-thing"));
        assert!(!preview.cwd.exists());

        // in-place keeps the repo path and reports its branch.
        let preview = preview_workspace(&cfg, &task("555", "clerk", &["in-place"]));
        let ctx = preview.repo_ctx.unwrap();
        assert_eq!(ctx.mode, "in-place");
        assert_eq!(preview.cwd, cfg.repos_root.join("clerk"));

        // general board is always scratch, even with a repo label.
        let preview = preview_workspace(&cfg, &task("555", "General", &["repo:clerk"]));
        assert!(preview.repo_ctx.is_none());
        assert!(preview.cwd.ends_with("task-555-fix-thing"));

        // Fresh multi-repo workdir has no worktrees yet, so no repos are shown.
        let preview = preview_workspace(&cfg, &task("555", "suite", &[]));
        let ctx = preview.repo_ctx.unwrap();
        assert!(ctx.multi_repo);
        assert_eq!(ctx.branch, "wip-cfa1150f");
        assert!(ctx.repos.is_empty());
        assert!(preview.cwd.ends_with("suite-task-555-wip-cfa1150f"));
        assert!(!preview.cwd.exists());

        // Saved selection shows only the selected repo; legacy worktree dirs are reused.
        crate::workspace_ops::save_workspace_plan(
            &preview.cwd,
            &crate::workspace_ops::WorkspacePlan {
                repos: vec!["web".to_string()],
                branch: None,
            },
        )
        .unwrap();
        let selected = preview_workspace(&cfg, &task("555", "suite", &[]));
        let ctx = selected.repo_ctx.unwrap();
        assert_eq!(
            ctx.repos
                .iter()
                .map(|repo| (repo.name.as_str(), repo.branch.as_str()))
                .collect::<Vec<_>>(),
            vec![("web", "wip-cfa1150f")]
        );

        // Without metadata, an existing worktree subdir is still shown (never all repos).
        std::fs::remove_file(preview.cwd.join(crate::workspace_ops::WORKSPACE_PLAN_FILE)).unwrap();
        fake_repo(&preview.cwd.join("api"));
        let legacy = preview_workspace(&cfg, &task("555", "suite", &[]));
        let ctx = legacy.repo_ctx.unwrap();
        assert_eq!(
            ctx.repos
                .iter()
                .map(|repo| repo.name.as_str())
                .collect::<Vec<_>>(),
            vec!["api"]
        );
    }

    #[test]
    fn missing_repo_label_falls_back_with_warning() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = config_for(dir.path());
        let preview = preview_workspace(&cfg, &task("555", "", &["repo:missing"]));
        assert_eq!(preview.cwd, cfg.tasks_root.join("preview"));
        let ctx = preview.repo_ctx.unwrap();
        assert_eq!(ctx.name, "repo");
        assert_eq!(ctx.branch, "preview");
        assert_eq!(ctx.base_ref, "origin/main");
        assert_eq!(ctx.mode, "worktree");
        let warning = preview.warning.unwrap();
        assert!(warning.starts_with("Could not derive workspace (Card requests `repo:missing`"));
        assert!(warning.ends_with("); using preview defaults."));
        assert!(!preview.cwd.exists());
    }

    #[test]
    fn task_and_comments_load_from_read_only_db() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("board.sqlite3");
        {
            let conn = rusqlite::Connection::open(&db_path).unwrap();
            conn.execute_batch(
                "CREATE TABLE boards (id TEXT PRIMARY KEY, name TEXT NOT NULL);
                 CREATE TABLE lists (id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'active');
                 CREATE TABLE cards (id TEXT PRIMARY KEY, board_id TEXT NOT NULL, list_id TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '');
                 CREATE TABLE labels (id TEXT PRIMARY KEY, board_id TEXT NOT NULL, title TEXT NOT NULL, color TEXT NOT NULL DEFAULT '', position REAL NOT NULL DEFAULT 0);
                 CREATE TABLE card_labels (card_id TEXT NOT NULL, label_id TEXT NOT NULL);
                 CREATE TABLE comments (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, card_id TEXT NOT NULL, body_text TEXT NOT NULL DEFAULT '', author_kind TEXT NOT NULL DEFAULT 'bot', created_at TEXT NOT NULL);
                 INSERT INTO boards VALUES ('b1', 'clerk');
                 INSERT INTO lists VALUES ('l1', 'To-Do', 'active');
                 INSERT INTO cards VALUES ('555', 'b1', 'l1', 'Preview card', 'Body\n\n<!-- opencode-session:ses_abc -->');
                 INSERT INTO labels VALUES ('lb2', 'b1', 'ai', '', 2), ('lb1', 'b1', 'repo:clerk', '', 1);
                 INSERT INTO card_labels VALUES ('555', 'lb2'), ('555', 'lb1');
                 INSERT INTO comments (id, card_id, body_text, author_kind, created_at) VALUES
                   ('c2', '555', '  bot reply  ', 'BOT', '2026-01-01T00:00:02'),
                   ('c1', '555', '  user note  ', 'human', '2026-01-01T00:00:01');",
            )
            .unwrap();
        }
        let env = HashMap::from([(
            "BELPHEGOR_BOARD_DB".to_string(),
            db_path.display().to_string(),
        )]);
        let cfg = Config::resolve(&env, &dir.path().join("absent.toml"));
        let (task, comments) = load_task_and_comments(&cfg, " 555 ").unwrap();
        assert_eq!(task.title, "Preview card");
        assert_eq!(task.description, "Body");
        assert_eq!(task.board_name, "clerk");
        assert_eq!(task.labels, vec!["repo:clerk", "ai", "session:ses_abc"]);
        assert_eq!(
            comments,
            vec![
                CommentRow {
                    body_text: "user note".to_string(),
                    is_bot: false
                },
                CommentRow {
                    body_text: "bot reply".to_string(),
                    is_bot: true
                }
            ]
        );
        assert_eq!(
            load_task_and_comments(&cfg, "bad/id").unwrap_err(),
            "invalid task id"
        );
        assert_eq!(
            load_task_and_comments(&cfg, "999").unwrap_err(),
            "card 999 not found"
        );
    }
}
