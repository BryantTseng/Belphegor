//! Task-directory and session-log inspection behind `GET /api/tasks` and
//! `GET /api/logs`, mirroring `ui_backend/tasks.py` and `ui_backend/logs.py`
//! (`belphegor/web/server.py:534-537`, `576-590`).

use std::collections::HashMap;
use std::ffi::{OsStr, OsString};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use serde_json::{Map, Value};

use crate::repository::db::{py_repr_str, py_strip};

/// `list_recent_logs(..., limit=30)` (`ui_backend/logs.py:12`).
pub const RECENT_LOG_LIMIT: usize = 30;

/// `tail=200` when the query omits it (`server.py:582`).
pub const DEFAULT_LOG_TAIL: i64 = 200;

/// One direct child directory of the tasks root (`ui_backend/tasks.py:74`).
#[derive(Serialize)]
pub struct TaskDir {
    pub name: String,
    pub size_bytes: u64,
    pub mtime: i64,
}

/// `list_task_dirs` (`ui_backend/tasks.py:40-87`).
#[derive(Serialize)]
pub struct TasksOverview {
    pub root: String,
    pub exists: bool,
    pub total_bytes: u64,
    pub count: usize,
    pub dirs: Vec<TaskDir>,
}

/// `list_recent_logs` (`ui_backend/logs.py:12-40`), wrapped in the route's key.
#[derive(Serialize)]
pub struct RecentLogs {
    pub recent_logs: Vec<RecentLog>,
}

#[derive(Serialize)]
pub struct RecentLog {
    pub session_id: String,
    pub size_bytes: u64,
    pub mtime: i64,
}

/// `read_log_tail` (`ui_backend/logs.py:43-61`).
#[derive(Serialize)]
pub struct LogTail {
    pub session_id: String,
    pub total_lines: usize,
    pub lines: Vec<String>,
}

/// `read_log_tail`'s two exceptions plus an unreadable file (`server.py:587-590`
/// answers only `FileNotFoundError` -> 404 and `ValueError` -> 400).
pub enum LogError {
    Invalid(String),
    NotFound(String),
    Failed(String),
}

/// `list_task_dirs`: sizes and mtimes of every real child directory, plus the
/// root totals. Symlinked children are skipped, files count toward the total
/// only, and filesystem errors are ignored (`ui_backend/tasks.py:40-87`).
pub fn tasks_overview(tasks_root: &Path) -> TasksOverview {
    let mut overview = TasksOverview {
        root: resolved_display(tasks_root),
        exists: false,
        total_bytes: 0,
        count: 0,
        dirs: Vec::new(),
    };
    if !tasks_root.is_dir() {
        return overview;
    }
    overview.exists = true;
    let Ok(entries) = std::fs::read_dir(tasks_root) else {
        return overview;
    };
    // Python sorts every child by name before filtering (`tasks.py:58`).
    let mut children: Vec<(String, PathBuf)> = entries
        .flatten()
        .map(|entry| {
            (
                entry.file_name().to_string_lossy().into_owned(),
                entry.path(),
            )
        })
        .collect();
    children.sort_by(|left, right| left.0.cmp(&right.0));

    let mut total = 0u64;
    let mut dirs = Vec::new();
    for (name, path) in children {
        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            continue;
        };
        let file_type = meta.file_type();
        if file_type.is_symlink() {
            continue;
        }
        if file_type.is_dir() {
            let size = dir_size_bytes(&path);
            let mtime = meta.modified().map(mtime_seconds).unwrap_or(0);
            dirs.push(TaskDir {
                name,
                size_bytes: size,
                mtime,
            });
            total = total.saturating_add(size);
        } else if file_type.is_file() {
            total = total.saturating_add(meta.len());
        }
    }
    overview.total_bytes = total;
    overview.count = dirs.len();
    overview.dirs = dirs;
    overview
}

/// `_dir_size_bytes` (`ui_backend/tasks.py:16-37`): the recursive sum of regular
/// entries, never following or counting a symlink, skipping unreadable entries.
fn dir_size_bytes(path: &Path) -> u64 {
    let mut total = 0u64;
    let mut pending = vec![path.to_path_buf()];
    while let Some(dir) = pending.pop() {
        let Ok(entries) = std::fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let Ok(file_type) = entry.file_type() else {
                continue;
            };
            if file_type.is_symlink() {
                continue;
            }
            if file_type.is_dir() {
                pending.push(entry.path());
                continue;
            }
            if let Ok(meta) = entry.metadata() {
                total = total.saturating_add(meta.len());
            }
        }
    }
    total
}

/// `int(st_mtime)`: whole seconds, truncating toward zero like Python.
fn mtime_seconds(time: SystemTime) -> i64 {
    match time.duration_since(UNIX_EPOCH) {
        Ok(since) => since.as_secs() as i64,
        Err(before) => -(before.duration().as_secs() as i64),
    }
}

/// `str(Path.resolve())` (`ui_backend/tasks.py:43-46`): canonical when the path
/// exists, otherwise the existing ancestors stay canonical and the rest is
/// appended, like Python's non-strict `resolve()`.
fn resolved_display(path: &Path) -> String {
    resolved_path(path).to_string_lossy().into_owned()
}

fn resolved_path(path: &Path) -> PathBuf {
    resolved_path_depth(path, 0)
}

fn resolved_path_depth(path: &Path, depth: usize) -> PathBuf {
    let absolute = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir().unwrap_or_default().join(path)
    };
    let mut base = absolute.clone();
    let mut tail: Vec<OsString> = Vec::new();
    let resolved = loop {
        match std::fs::canonicalize(&base) {
            Ok(resolved) => break Some(resolved),
            Err(_) => {
                // Python's non-strict `resolve()` follows a dangling symlink to
                // its (missing) target too, unlike `canonicalize`.
                if depth < 40
                    && std::fs::symlink_metadata(&base)
                        .map(|meta| meta.file_type().is_symlink())
                        .unwrap_or(false)
                    && let Ok(link) = std::fs::read_link(&base)
                {
                    let target = if link.is_absolute() {
                        link
                    } else {
                        base.parent().unwrap_or(Path::new("")).join(link)
                    };
                    let mut resolved = resolved_path_depth(&target, depth + 1);
                    for name in tail.iter().rev() {
                        resolved.push(name);
                    }
                    return resolved;
                }
                match (base.parent(), base.file_name()) {
                    (Some(parent), Some(name)) => {
                        tail.push(name.to_os_string());
                        base = parent.to_path_buf();
                    }
                    _ => break None,
                }
            }
        }
    };
    let Some(mut display) = resolved else {
        return absolute;
    };
    for name in tail.iter().rev() {
        display.push(name);
    }
    display
}

/// `delete_task_dir` / `delete_all_task_dirs` failures (`server.py:957-965`):
/// `ValueError` -> 400, `FileNotFoundError` -> 404, `OSError` -> 400, the rest
/// -> 500.
#[derive(Debug)]
pub enum DeleteError {
    Invalid(String),
    NotFound(String),
    Io(String),
    Failed(String),
}

impl DeleteError {
    pub fn status(&self) -> u16 {
        match self {
            DeleteError::Invalid(_) => 400,
            DeleteError::NotFound(_) => 404,
            DeleteError::Io(_) => 400,
            DeleteError::Failed(_) => 500,
        }
    }

    pub fn message(&self) -> &str {
        match self {
            DeleteError::Invalid(message)
            | DeleteError::NotFound(message)
            | DeleteError::Io(message)
            | DeleteError::Failed(message) => message,
        }
    }
}

struct RemovedDir {
    deleted: String,
    path: String,
    freed_bytes: u64,
}

/// `task_dir_conflicts_active` (`ui_backend/tasks.py:216-225`):
/// `(?:^|-)task-<escaped-id>(?:-|$)` for every non-empty stripped active id.
pub fn task_dir_conflicts_active(name: &str, active_task_ids: &[&str]) -> bool {
    for raw in active_task_ids {
        let id = py_strip(raw);
        if id.is_empty() {
            continue;
        }
        let needle = format!("task-{id}");
        let bytes = name.as_bytes();
        let mut offset = 0;
        while let Some(found) = name[offset..].find(&needle) {
            let start = offset + found;
            let end = start + needle.len();
            let before_ok = start == 0 || bytes[start - 1] == b'-';
            let after_ok = end == bytes.len() || bytes[end] == b'-';
            if before_ok && after_ok {
                return true;
            }
            offset = start + 1;
        }
    }
    false
}

/// `_git_worktree_mainrepo` (`ui_backend/tasks.py:90-110`): read the `.git`
/// pointer file of a linked worktree and return the main repo root; never raises.
fn git_worktree_mainrepo(target: &Path) -> Option<PathBuf> {
    let git_file = target.join(".git");
    if !git_file.is_file() {
        return None;
    }
    let bytes = std::fs::read(&git_file).ok()?;
    let text = String::from_utf8_lossy(&bytes);
    let content = py_strip(&text);
    let rest = content.strip_prefix("gitdir:")?;
    let mut gitdir = PathBuf::from(py_strip(rest));
    if !gitdir.is_absolute() {
        gitdir = resolved_path(&target.join(gitdir));
    }
    let parent = gitdir.parent()?;
    if parent.file_name().and_then(|name| name.to_str()) != Some("worktrees") {
        return None;
    }
    let grand = parent.parent()?;
    if grand.file_name().and_then(|name| name.to_str()) != Some(".git") {
        return None;
    }
    grand.parent().map(Path::to_path_buf)
}

/// `_prune_git_worktree` (`ui_backend/tasks.py:113-128`): best-effort
/// `git -C <mainrepo> worktree prune` with a 30s timeout; never raises.
fn prune_git_worktree(mainrepo: &Path) {
    let Ok(mut child) = Command::new("git")
        .arg("-C")
        .arg(mainrepo)
        .args(["worktree", "prune"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    else {
        return;
    };
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                break;
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(10)),
            Err(_) => break,
        }
    }
}

fn os_error_text(err: &std::io::Error, path: &Path) -> String {
    match err.raw_os_error() {
        Some(code) => {
            let reason = match code {
                1 => "Operation not permitted",
                2 => "No such file or directory",
                13 => "Permission denied",
                20 => "Not a directory",
                21 => "Is a directory",
                39 => "Directory not empty",
                _ => return err.to_string(),
            };
            format!("[Errno {code}] {reason}: '{}'", path.display())
        }
        None => err.to_string(),
    }
}

/// `_remove_child_dir` (`ui_backend/tasks.py:131-139`): size, capture the
/// worktree mainrepo, remove the resolved directory, then best-effort prune.
fn remove_child_dir(root: &Path, name: &str) -> Result<RemovedDir, DeleteError> {
    let target = resolved_path(&root.join(name));
    let freed = dir_size_bytes(&target);
    let mainrepo = git_worktree_mainrepo(&target);
    std::fs::remove_dir_all(&target)
        .map_err(|err| DeleteError::Io(os_error_text(&err, &target)))?;
    if let Some(mainrepo) = mainrepo {
        prune_git_worktree(&mainrepo);
    }
    Ok(RemovedDir {
        deleted: name.to_string(),
        path: target.to_string_lossy().into_owned(),
        freed_bytes: freed,
    })
}

/// `^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$` (`ui_backend/tasks.py:12`).
fn valid_task_dir_name(raw: &str) -> bool {
    let bytes = raw.as_bytes();
    if bytes.is_empty() || bytes.len() > 256 {
        return false;
    }
    bytes[0].is_ascii_alphanumeric()
        && bytes[1..]
            .iter()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b'-'))
}

/// `delete_task_dir` (`ui_backend/tasks.py:142-153`): validated single child
/// deletion with traversal/symlink-escape guards.
pub fn delete_task_dir(tasks_root: &Path, name: &str) -> Result<Value, DeleteError> {
    let raw = py_strip(name);
    if raw.is_empty() || raw == "." || raw == ".." || !valid_task_dir_name(raw) {
        return Err(DeleteError::Invalid(
            "Invalid task directory name".to_string(),
        ));
    }
    let root = resolved_path(tasks_root);
    let target = resolved_path(&root.join(raw));
    if target.parent() != Some(root.as_path()) {
        return Err(DeleteError::Invalid(
            "Invalid task directory path".to_string(),
        ));
    }
    if !target.is_dir() {
        return Err(DeleteError::NotFound(format!(
            "Task directory not found: {raw}"
        )));
    }
    let removed = remove_child_dir(&root, raw)?;
    let mut result = Map::new();
    result.insert("deleted".to_string(), Value::String(removed.deleted));
    result.insert("path".to_string(), Value::String(removed.path));
    result.insert(
        "freed_bytes".to_string(),
        Value::Number(removed.freed_bytes.into()),
    );
    Ok(Value::Object(result))
}

/// `delete_all_task_dirs` (`ui_backend/tasks.py:156-184`): every real child
/// directory, symlinks/files skipped, per-child failures collected.
pub fn delete_all_task_dirs(tasks_root: &Path) -> Value {
    let mut deleted: Vec<Value> = Vec::new();
    let mut failed: Vec<Value> = Vec::new();
    let mut freed = 0u64;
    let root = resolved_path(tasks_root);
    let build = |deleted: Vec<Value>, freed: u64, failed: Vec<Value>| {
        let mut result = Map::new();
        result.insert("deleted".to_string(), Value::Array(deleted));
        result.insert("freed_bytes".to_string(), Value::Number(freed.into()));
        result.insert("failed".to_string(), Value::Array(failed));
        Value::Object(result)
    };
    if !root.is_dir() {
        return build(deleted, 0, failed);
    }
    let entries = match std::fs::read_dir(&root) {
        Ok(entries) => entries,
        Err(err) => {
            let mut failure = Map::new();
            failure.insert(
                "name".to_string(),
                Value::String(root.to_string_lossy().into_owned()),
            );
            failure.insert(
                "error".to_string(),
                Value::String(os_error_text(&err, &root)),
            );
            failed.push(Value::Object(failure));
            return build(deleted, 0, failed);
        }
    };
    let mut children: Vec<(String, PathBuf)> = entries
        .flatten()
        .map(|entry| {
            (
                entry.file_name().to_string_lossy().into_owned(),
                entry.path(),
            )
        })
        .collect();
    children.sort_by(|left, right| left.0.cmp(&right.0));
    for (name, path) in children {
        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            continue;
        };
        if meta.file_type().is_symlink() || !meta.file_type().is_dir() {
            continue;
        }
        match remove_child_dir(&root, &name) {
            Ok(removed) => {
                freed = freed.saturating_add(removed.freed_bytes);
                deleted.push(Value::String(removed.deleted));
            }
            Err(err) => {
                let mut failure = Map::new();
                failure.insert("name".to_string(), Value::String(name));
                failure.insert(
                    "error".to_string(),
                    Value::String(err.message().to_string()),
                );
                failed.push(Value::Object(failure));
            }
        }
    }
    build(deleted, freed, failed)
}

fn py_falsy(value: &Value) -> bool {
    match value {
        Value::Null | Value::Bool(false) => true,
        Value::Bool(true) => false,
        Value::Number(number) => number.as_f64() == Some(0.0),
        Value::String(text) => text.is_empty(),
        Value::Array(items) => items.is_empty(),
        Value::Object(map) => map.is_empty(),
    }
}

/// `str(value or "")`: falsy/missing becomes empty, strings stay verbatim.
fn py_or_empty_str(value: Option<&Value>) -> String {
    match value {
        None => String::new(),
        Some(value) if py_falsy(value) => String::new(),
        Some(Value::String(text)) => text.clone(),
        Some(Value::Bool(true)) => "True".to_string(),
        Some(Value::Number(number)) => number.to_string(),
        Some(other) => other.to_string(),
    }
}

fn error_body(message: &str) -> Value {
    let mut body = Map::new();
    body.insert("error".to_string(), Value::String(message.to_string()));
    Value::Object(body)
}

/// `POST /api/tasks/delete` (`server.py:927-965`) over an already-parsed JSON
/// body. Returns `(status, ordered JSON body)`: success is
/// `{"ok": true, ...result, "tasks_overview": ...}` with `result` keys in
/// Python's order (`deleted`, `path` only for single, `freed_bytes`, `failed`
/// only for all); refusals are `{"error": ...}`.
///
/// Active runs come from the injected map (`runtime.active_jobs()` in Python);
/// the binary passes an empty map until the runner slice wires jobs.
pub fn handle_delete_task_dirs(
    data: &Value,
    active: &HashMap<String, String>,
    tasks_root: &Path,
) -> (u16, Value) {
    let Value::Object(map) = data else {
        return (400, error_body("Expected JSON object"));
    };
    if map.get("all") == Some(&Value::Bool(true)) {
        if !active.is_empty() {
            let mut ids: Vec<&str> = active.keys().map(String::as_str).collect();
            ids.sort_unstable();
            return (
                409,
                error_body(&format!(
                    "Refusing to delete all task dirs while {} run(s) are active: {}",
                    active.len(),
                    ids.join(", ")
                )),
            );
        }
        let result = delete_all_task_dirs(tasks_root);
        return success_delete_response(result, tasks_root);
    }
    let raw = py_or_empty_str(map.get("name"));
    let name = py_strip(&raw).to_string();
    let ids: Vec<&str> = active.keys().map(String::as_str).collect();
    if task_dir_conflicts_active(&name, &ids) {
        return (
            409,
            error_body(&format!(
                "Refusing to delete {}: this task directory is owned by an active run",
                py_repr_str(&name)
            )),
        );
    }
    match delete_task_dir(tasks_root, &name) {
        Ok(result) => success_delete_response(result, tasks_root),
        Err(err) => (err.status(), error_body(err.message())),
    }
}

fn success_delete_response(result: Value, tasks_root: &Path) -> (u16, Value) {
    let mut body = Map::new();
    body.insert("ok".to_string(), Value::Bool(true));
    if let Value::Object(result) = result {
        for (key, value) in result {
            body.insert(key, value);
        }
    }
    body.insert(
        "tasks_overview".to_string(),
        serde_json::to_value(tasks_overview(tasks_root)).unwrap_or(Value::Null),
    );
    (200, Value::Object(body))
}

/// `list_recent_logs` (`ui_backend/logs.py:12-40`): `*.jsonl` files newest
/// first, limited to `limit`. A missing or unreadable directory lists nothing.
pub fn list_recent_logs(logs_dir: &Path, limit: usize) -> Vec<RecentLog> {
    if !logs_dir.is_dir() {
        return Vec::new();
    }
    let Ok(entries) = std::fs::read_dir(logs_dir) else {
        return Vec::new();
    };
    let mut found: Vec<(SystemTime, RecentLog)> = Vec::new();
    for entry in entries.flatten() {
        // `p.is_file()`/`p.stat()` follow symlinks (`logs.py:19-21`), so a linked
        // log is listed with its target's size and mtime: `fs::metadata`, not
        // `DirEntry::metadata` (which is `lstat`).
        let Ok(meta) = std::fs::metadata(entry.path()) else {
            continue;
        };
        if !meta.is_file() {
            continue;
        }
        let Some(session_id) = jsonl_stem(&entry.file_name()) else {
            continue;
        };
        let modified = meta.modified().unwrap_or(UNIX_EPOCH);
        found.push((
            modified,
            RecentLog {
                session_id,
                size_bytes: meta.len(),
                mtime: mtime_seconds(modified),
            },
        ));
    }
    // Python's `sort(reverse=True)` is stable, so equal mtimes keep directory order.
    found.sort_by_key(|entry| std::cmp::Reverse(entry.0));
    found.truncate(limit);
    found.into_iter().map(|(_, log)| log).collect()
}

/// Python `Path.stem` for entries whose `Path.suffix` is exactly `.jsonl`: the
/// last dot-suffix counts, and a leading dot alone is not one (`logs.py:19,35`).
fn jsonl_stem(name: &OsStr) -> Option<String> {
    let text = name.to_string_lossy();
    let index = text.rfind('.')?;
    if index == 0 || &text[index..] != ".jsonl" {
        return None;
    }
    Some(text[..index].to_string())
}

/// `read_log_tail` (`ui_backend/logs.py:43-61`): the last `max(1, min(1000,
/// tail))` lines of `<logs_dir>/<session_id>.jsonl`, never outside the logs dir.
pub fn read_log_tail(logs_dir: &Path, session_id: &str, tail: i64) -> Result<LogTail, LogError> {
    let sid = py_strip(session_id);
    if sid.is_empty() || !valid_session_id(sid) {
        return Err(LogError::Invalid("Invalid session_id".to_string()));
    }
    let root = PathBuf::from(resolved_display(logs_dir));
    let raw = logs_dir.join(format!("{sid}.jsonl"));
    let path = match std::fs::canonicalize(&raw) {
        Ok(resolved) => resolved,
        // Python's `resolve()` follows a dangling symlink to its missing target,
        // so an unresolvable link is not provably inside: refuse it (fails closed).
        Err(_)
            if std::fs::symlink_metadata(&raw)
                .map(|meta| meta.file_type().is_symlink())
                .unwrap_or(false) =>
        {
            return Err(LogError::Invalid("Invalid log path".to_string()));
        }
        Err(_) => PathBuf::from(resolved_display(&raw)),
    };
    // `root not in path.parents` (`logs.py:50`): a symlink may not lead out.
    if path == root || !path.starts_with(&root) {
        return Err(LogError::Invalid("Invalid log path".to_string()));
    }
    if !path.is_file() {
        return Err(LogError::NotFound(format!("Log not found: {sid}")));
    }
    let bytes = std::fs::read(&path).map_err(|err| LogError::Failed(err.to_string()))?;
    let text = String::from_utf8_lossy(&bytes);
    let lines = py_splitlines(&text);
    let total = lines.len();
    let capped = tail.clamp(1, 1000) as usize;
    let start = total.saturating_sub(capped);
    Ok(LogTail {
        session_id: sid.to_string(),
        total_lines: total,
        lines: lines[start..]
            .iter()
            .map(|line| (*line).to_string())
            .collect(),
    })
}

/// `_SAFE_SESSION_RE` (`ui_backend/logs.py:9`): `^[A-Za-z0-9_.-]+$`.
fn valid_session_id(session_id: &str) -> bool {
    session_id
        .chars()
        .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '-'))
}

/// `str.splitlines()` (`ui_backend/logs.py:54`): every Unicode line boundary,
/// `\r\n` counting once, and no empty line after a trailing boundary.
fn py_splitlines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    while start < text.len() {
        let boundary = text[start..]
            .char_indices()
            .find(|(_, ch)| is_line_boundary(*ch));
        let Some((offset, ch)) = boundary else {
            lines.push(&text[start..]);
            break;
        };
        let index = start + offset;
        lines.push(&text[start..index]);
        start = index + ch.len_utf8();
        if ch == '\r' && text[start..].starts_with('\n') {
            start += 1;
        }
    }
    lines
}

fn is_line_boundary(ch: char) -> bool {
    matches!(
        ch,
        '\n' | '\r'
            | '\u{0b}'
            | '\u{0c}'
            | '\u{1c}'
            | '\u{1d}'
            | '\u{1e}'
            | '\u{85}'
            | '\u{2028}'
            | '\u{2029}'
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splitlines_matches_python_boundaries() {
        assert!(py_splitlines("").is_empty());
        assert_eq!(py_splitlines("a\nb"), ["a", "b"]);
        assert_eq!(py_splitlines("a\r\nb\r"), ["a", "b"]);
        assert_eq!(
            py_splitlines("a\u{2028}b\u{2029}c\u{85}d"),
            ["a", "b", "c", "d"]
        );
        assert_eq!(
            py_splitlines("a\u{0b}b\u{0c}c\u{1c}d"),
            ["a", "b", "c", "d"]
        );
    }

    #[test]
    fn jsonl_stem_follows_path_suffix_and_stem() {
        assert_eq!(jsonl_stem(OsStr::new("abc.jsonl")).as_deref(), Some("abc"));
        assert_eq!(jsonl_stem(OsStr::new("a.b.jsonl")).as_deref(), Some("a.b"));
        assert_eq!(
            jsonl_stem(OsStr::new(".hidden.jsonl")).as_deref(),
            Some(".hidden")
        );
        assert_eq!(jsonl_stem(OsStr::new(".jsonl")), None);
        assert_eq!(jsonl_stem(OsStr::new("abc.jsonl.bak")), None);
        assert_eq!(jsonl_stem(OsStr::new("abc.JSONL")), None);
        assert_eq!(jsonl_stem(OsStr::new("abc")), None);
    }

    #[test]
    fn active_conflicts_match_task_word_boundaries() {
        assert!(task_dir_conflicts_active("dotfiles-task-123-abc", &["123"]));
        assert!(!task_dir_conflicts_active("task-999-x", &["123"]));
        assert!(!task_dir_conflicts_active("task-12-x", &["123"]));
        assert!(task_dir_conflicts_active("task-123", &["123"]));
        assert!(!task_dir_conflicts_active("", &["123"]));
        assert!(!task_dir_conflicts_active("task--x", &["  "]));
        assert!(task_dir_conflicts_active("x-task-a.b-y", &["a.b"]));
    }

    #[test]
    fn delete_single_and_all_follow_python_shapes() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("tasks");
        std::fs::create_dir_all(root.join("task-a/sub")).unwrap();
        std::fs::write(root.join("task-a/a.txt"), b"aaaaa").unwrap();
        std::fs::write(root.join("task-a/sub/b.txt"), b"bbbbbbb").unwrap();
        std::fs::write(root.join("root.txt"), b"root").unwrap();
        std::fs::create_dir_all(root.join("empty")).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            std::fs::create_dir_all(dir.path().join("outside")).unwrap();
            std::fs::write(dir.path().join("outside/keep"), b"keep").unwrap();
            symlink(dir.path().join("outside"), root.join("escape")).unwrap();
        }
        let empty = HashMap::new();

        let (status, body) =
            handle_delete_task_dirs(&serde_json::json!({"name": "task-a"}), &empty, &root);
        assert_eq!(status, 200);
        assert_eq!(body["ok"], true);
        assert_eq!(body["deleted"], "task-a");
        assert_eq!(body["freed_bytes"], 12);
        assert_eq!(body["path"], resolved_display(&root.join("task-a")));
        assert!(!root.join("task-a").exists());
        let keys: Vec<&str> = body
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(
            keys,
            ["ok", "deleted", "path", "freed_bytes", "tasks_overview"]
        );
        assert_eq!(body["tasks_overview"]["count"], 1);

        let (status, body) =
            handle_delete_task_dirs(&serde_json::json!({"all": true}), &empty, &root);
        assert_eq!(status, 200);
        assert_eq!(body["ok"], true);
        assert_eq!(body["deleted"], serde_json::json!(["empty"]));
        assert_eq!(body["freed_bytes"], 0);
        assert_eq!(body["failed"], serde_json::json!([]));
        assert!(dir.path().join("outside/keep").exists());
        assert!(root.join("root.txt").exists());
        let keys: Vec<&str> = body
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(
            keys,
            ["ok", "deleted", "freed_bytes", "failed", "tasks_overview"]
        );

        for (payload, status, error) in [
            (
                serde_json::json!({"name": "../evil"}),
                400,
                "Invalid task directory name",
            ),
            (
                serde_json::json!({"name": ""}),
                400,
                "Invalid task directory name",
            ),
            (
                serde_json::json!({"name": "missing"}),
                404,
                "Task directory not found: missing",
            ),
            (
                serde_json::json!({"all": 1}),
                400,
                "Invalid task directory name",
            ),
        ] {
            let (actual_status, body) = handle_delete_task_dirs(&payload, &empty, &root);
            assert_eq!(actual_status, status, "{payload}");
            assert_eq!(body["error"], error, "{payload}");
        }
    }

    #[test]
    fn active_runs_refuse_deletes_with_python_messages() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("tasks");
        std::fs::create_dir_all(root.join("repo-task-55-wip")).unwrap();
        let mut active = HashMap::new();
        active.insert("55".to_string(), "run".to_string());

        let (status, body) =
            handle_delete_task_dirs(&serde_json::json!({"all": true}), &active, &root);
        assert_eq!(status, 409);
        assert_eq!(
            body["error"],
            "Refusing to delete all task dirs while 1 run(s) are active: 55"
        );

        let (status, body) = handle_delete_task_dirs(
            &serde_json::json!({"name": "repo-task-55-wip"}),
            &active,
            &root,
        );
        assert_eq!(status, 409);
        assert_eq!(
            body["error"],
            "Refusing to delete 'repo-task-55-wip': this task directory is owned by an active run"
        );
        assert!(root.join("repo-task-55-wip").is_dir());
    }

    #[cfg(unix)]
    #[test]
    fn delete_refuses_symlink_escape_and_follows_in_root_symlink() {
        use std::os::unix::fs::symlink;
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("tasks");
        std::fs::create_dir_all(root.join("real")).unwrap();
        std::fs::write(root.join("real/file"), b"4567").unwrap();
        std::fs::create_dir_all(dir.path().join("outside")).unwrap();
        symlink(dir.path().join("outside"), root.join("escape")).unwrap();
        symlink(root.join("real"), root.join("alias")).unwrap();
        let empty = HashMap::new();

        let (status, body) =
            handle_delete_task_dirs(&serde_json::json!({"name": "escape"}), &empty, &root);
        assert_eq!(status, 400);
        assert_eq!(body["error"], "Invalid task directory path");
        assert!(dir.path().join("outside").is_dir());

        // A dangling link outside still resolves outside and is refused.
        symlink(
            dir.path().join("missing-outside"),
            root.join("dangling-out"),
        )
        .unwrap();
        let (status, body) =
            handle_delete_task_dirs(&serde_json::json!({"name": "dangling-out"}), &empty, &root);
        assert_eq!(status, 400);
        assert_eq!(body["error"], "Invalid task directory path");
        // A dangling link inside resolves to a missing in-root target.
        symlink(root.join("missing-in"), root.join("dangling-in")).unwrap();
        let (status, body) =
            handle_delete_task_dirs(&serde_json::json!({"name": "dangling-in"}), &empty, &root);
        assert_eq!(status, 404);
        assert_eq!(body["error"], "Task directory not found: dangling-in");

        let (status, body) =
            handle_delete_task_dirs(&serde_json::json!({"name": "alias"}), &empty, &root);
        assert_eq!(status, 200);
        assert_eq!(body["deleted"], "alias");
        assert_eq!(body["freed_bytes"], 4);
        assert_eq!(body["path"], resolved_display(&root.join("real")));
        assert!(!root.join("real").exists());
        assert!(root.join("alias").symlink_metadata().is_ok());
    }

    #[cfg(unix)]
    #[test]
    fn delete_prunes_git_worktree_registration() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("tasks");
        std::fs::create_dir_all(&root).unwrap();
        let mainrepo = dir.path().join("mainrepo");
        let status = Command::new("git")
            .args(["init", "-b", "main"])
            .arg(&mainrepo)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .unwrap();
        assert!(status.success());
        let status = Command::new("git")
            .args([
                "-c",
                "user.name=belphegor",
                "-c",
                "user.email=belphegor@localhost",
            ])
            .arg("-C")
            .arg(&mainrepo)
            .args(["commit", "--allow-empty", "-m", "Initial commit"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .unwrap();
        assert!(status.success());
        let worktree = root.join("repo-task-300-wt");
        let status = Command::new("git")
            .arg("-C")
            .arg(&mainrepo)
            .arg("worktree")
            .arg("add")
            .arg(&worktree)
            .args(["-b", "wt-branch"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .unwrap();
        assert!(status.success());
        let listing = Command::new("git")
            .arg("-C")
            .arg(&mainrepo)
            .args(["worktree", "list", "--porcelain"])
            .output()
            .unwrap();
        assert!(String::from_utf8_lossy(&listing.stdout).contains("repo-task-300-wt"));

        let (status, _body) = handle_delete_task_dirs(
            &serde_json::json!({"name": "repo-task-300-wt"}),
            &HashMap::new(),
            &root,
        );
        assert_eq!(status, 200);
        assert!(!worktree.exists());
        let listing = Command::new("git")
            .arg("-C")
            .arg(&mainrepo)
            .args(["worktree", "list", "--porcelain"])
            .output()
            .unwrap();
        assert!(!String::from_utf8_lossy(&listing.stdout).contains("repo-task-300-wt"));
    }
}
