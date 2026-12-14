//! Task-directory and session-log inspection behind `GET /api/tasks` and
//! `GET /api/logs`, mirroring `ui_backend/tasks.py` and `ui_backend/logs.py`
//! (`belphegor/web/server.py:534-537`, `576-590`).

use std::ffi::{OsStr, OsString};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::Serialize;

use crate::db::py_strip;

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
            Err(_) => match (base.parent(), base.file_name()) {
                (Some(parent), Some(name)) => {
                    tail.push(name.to_os_string());
                    base = parent.to_path_buf();
                }
                _ => break None,
            },
        }
    };
    let Some(mut display) = resolved else {
        return absolute.to_string_lossy().into_owned();
    };
    for name in tail.iter().rev() {
        display.push(name);
    }
    display.to_string_lossy().into_owned()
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
}
