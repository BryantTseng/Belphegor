//! Persistent per-card handoff records for automatic session rotation.
//!
//! Files live at `<state_root>/handoffs/<slug>.json`, created `0600` inside a
//! `0700` directory and written atomically. Every public function is defensive
//! and logs instead of propagating failures.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::{Value, json};

static LOCK: Mutex<()> = Mutex::new(());
static TEMP_SEQ: AtomicU64 = AtomicU64::new(0);

/// Slugify a task id for handoff filenames: safe ASCII chars kept, unsafe runs
/// -> `_`, trim `.`/`_`, cap at 120 chars, fallback `task`.
pub fn handoff_slug(task_id: &str) -> String {
    let raw = crate::repository::db::trim_whitespace(task_id);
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

fn handoff_path(state_root: &Path, task_id: &str) -> PathBuf {
    state_root
        .join("handoffs")
        .join(format!("{}.json", handoff_slug(task_id)))
}

fn ensure_private_dir(path: &Path) -> std::io::Result<()> {
    fs::create_dir_all(path)?;
    let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o700));
    Ok(())
}

fn record_inner(
    state_root: &Path,
    task_id: &str,
    provider: Option<&str>,
    old_session_id: Option<&str>,
    context_tokens: Option<i64>,
) -> std::io::Result<()> {
    let raw = crate::repository::db::trim_whitespace(task_id);
    if raw.is_empty() {
        return Ok(());
    }
    let payload = json!({
        "context_tokens": match context_tokens { Some(n) => json!(n), None => Value::Null },
        "old_session_id": match old_session_id { Some(s) => json!(s), None => Value::Null },
        "provider": match provider { Some(s) => json!(s), None => Value::Null },
        "recorded_at": crate::live_transcript::now_iso(),
        "task_id": raw,
    });
    let mut text = serde_json::to_string(&payload).map_err(std::io::Error::other)?;
    text.push('\n');
    let path = handoff_path(state_root, raw);
    let parent = path
        .parent()
        .ok_or_else(|| std::io::Error::other("handoff path has no parent"))?;
    ensure_private_dir(parent)?;
    let name = path
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("handoff.json");
    let pid = std::process::id();
    let mut temp = None;
    for _ in 0..100 {
        let seq = TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let candidate = path.with_file_name(format!(".{name}.{pid}.{seq}.tmp"));
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&candidate)
        {
            Ok(mut file) => {
                let written = file
                    .write_all(text.as_bytes())
                    .and_then(|()| file.sync_all());
                drop(file);
                if let Err(err) = written {
                    let _ = fs::remove_file(&candidate);
                    return Err(err);
                }
                temp = Some(candidate);
                break;
            }
            Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err),
        }
    }
    let Some(temp) = temp else {
        return Err(std::io::Error::other("could not create handoff temp file"));
    };
    if let Err(err) = fs::rename(&temp, &path) {
        let _ = fs::remove_file(&temp);
        return Err(err);
    }
    let _ = fs::set_permissions(&path, fs::Permissions::from_mode(0o600));
    Ok(())
}

/// Persist the handoff record for `task_id` under `state_root`; never panics.
pub fn record_handoff(
    state_root: &Path,
    task_id: &str,
    provider: Option<&str>,
    old_session_id: Option<&str>,
    context_tokens: Option<i64>,
) {
    let _guard = LOCK.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    if let Err(err) = record_inner(
        state_root,
        task_id,
        provider,
        old_session_id,
        context_tokens,
    ) {
        tracing::warn!(task = task_id, %err, "session rotation: record_handoff failed");
    }
}

/// Return the card's handoff record, or `None` when absent/unreadable.
pub fn load_handoff(state_root: &Path, task_id: &str) -> Option<Value> {
    let raw = crate::repository::db::trim_whitespace(task_id);
    if raw.is_empty() {
        return None;
    }
    let _guard = LOCK.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    let path = handoff_path(state_root, raw);
    let text = match fs::read_to_string(&path) {
        Ok(text) => text,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return None,
        Err(err) => {
            tracing::warn!(task = raw, %err, "session rotation: load_handoff failed");
            return None;
        }
    };
    match serde_json::from_str::<Value>(&text) {
        Ok(value) if value.is_object() => Some(value),
        Ok(_) => None,
        Err(err) => {
            tracing::warn!(task = raw, %err, "session rotation: load_handoff failed");
            None
        }
    }
}

/// Remove the card's handoff record; safe when absent; never panics.
pub fn clear_handoff(state_root: &Path, task_id: &str) {
    let raw = crate::repository::db::trim_whitespace(task_id);
    if raw.is_empty() {
        return;
    }
    let _guard = LOCK.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    match fs::remove_file(handoff_path(state_root, raw)) {
        Ok(()) => {}
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
        Err(err) => {
            tracing::warn!(task = raw, %err, "session rotation: clear_handoff failed");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn record_load_clear_roundtrip_with_private_permissions() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        assert!(load_handoff(root, "t1").is_none());
        record_handoff(root, "t1", Some("opencode"), Some("ses_old"), Some(160000));
        let handoff = load_handoff(root, "t1").unwrap();
        assert_eq!(handoff["task_id"], "t1");
        assert_eq!(handoff["provider"], "opencode");
        assert_eq!(handoff["old_session_id"], "ses_old");
        assert_eq!(handoff["context_tokens"], 160000);
        assert!(
            handoff["recorded_at"]
                .as_str()
                .is_some_and(|s| !s.is_empty())
        );
        let handoff_dir = root.join("handoffs");
        assert_eq!(
            fs::metadata(handoff_dir.join("t1.json"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
        assert_eq!(
            fs::metadata(&handoff_dir).unwrap().permissions().mode() & 0o777,
            0o700
        );
        clear_handoff(root, "t1");
        assert!(load_handoff(root, "t1").is_none());
        clear_handoff(root, "t1");
    }

    #[test]
    fn invalid_task_id_is_a_noop_and_errors_never_panic() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        record_handoff(root, "   ", None, Some("x"), None);
        assert!(load_handoff(root, "   ").is_none());
        clear_handoff(root, "");
        let blocker = root.join("not-a-dir");
        fs::write(&blocker, "x").unwrap();
        record_handoff(&blocker, "t1", None, Some("s1"), None);
        assert!(load_handoff(&blocker, "t1").is_none());
        clear_handoff(&blocker, "t1");
    }

    #[test]
    fn slug_uses_expected_safety_rules() {
        assert_eq!(handoff_slug("a b/c"), "a_b_c");
        assert_eq!(handoff_slug("  .._x_y_.. "), "x_y");
        assert_eq!(handoff_slug("   "), "task");
        assert_eq!(handoff_slug(&"a".repeat(150)).len(), 120);
    }
}
