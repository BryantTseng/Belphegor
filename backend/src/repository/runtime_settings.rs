//! Live provider/model overrides persisted in the board SQLite database.
//!
//! `config.toml` remains the default layer; this table only stores values the
//! settings UI saved that differ from the resolved default. Reads tolerate a
//! missing database/table or corrupt rows and fall back to defaults.

use std::collections::HashMap;
use std::path::Path;

/// Keys applied to live runs/audits without restarting the daemon.
pub const LIVE_KEYS: [&str; 16] = [
    "BELPHEGOR_AGENT_PROVIDER",
    "BELPHEGOR_OPENCODE_MODEL",
    "BELPHEGOR_OPENCODE_AGENT",
    "BELPHEGOR_OPENCODE_BIN",
    "BELPHEGOR_RESEARCHER_MODEL",
    "BELPHEGOR_WORKER_MODEL",
    "BELPHEGOR_INTEGRATOR_MODEL",
    "BELPHEGOR_REVIEWER_MODEL",
    "BELPHEGOR_ORCHESTRATOR_MODEL",
    "BELPHEGOR_AUDITOR_MODEL",
    "BELPHEGOR_CLAUDE_MODEL",
    "CLAUDE_BIN",
    "BELPHEGOR_AGY_MODEL",
    "BELPHEGOR_AGY_AGENT",
    "BELPHEGOR_AGY_BIN",
    "OPENCODE_CONFIG",
];

pub fn is_live_key(key: &str) -> bool {
    LIVE_KEYS.contains(&key)
}

/// Load validated live overrides; a missing DB/table or corrupt row is ignored.
pub fn load_overrides(db_path: &Path) -> HashMap<String, String> {
    if !db_path.is_file() {
        return HashMap::new();
    }
    let Ok(conn) = crate::repository::db::open(db_path) else {
        return HashMap::new();
    };
    let Ok(mut stmt) = conn.prepare("SELECT key, value FROM runtime_settings") else {
        return HashMap::new();
    };
    let Ok(rows) = stmt.query_map([], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
    }) else {
        return HashMap::new();
    };
    let mut out = HashMap::new();
    for pair in rows.flatten() {
        let (key, value) = pair;
        if !is_live_key(&key) {
            continue;
        }
        let Some(setting) = crate::settings::setting_by_key(&key) else {
            continue;
        };
        let stripped = crate::repository::db::trim_whitespace(&value);
        if stripped.contains('\n') || stripped.contains('\r') {
            continue;
        }
        if let Ok(normalized) =
            crate::service::settings_write::validate_setting_value(setting, stripped)
            && !normalized.contains('\n')
            && !normalized.contains('\r')
        {
            out.insert(key, normalized);
        }
    }
    out
}

/// Persist validated live values atomically. Values matching their resolved
/// default delete the override row so the default layer stays authoritative.
pub fn apply_overrides(
    db_path: &Path,
    updates: &[(String, String)],
    defaults: &HashMap<String, String>,
) -> Result<(), String> {
    if updates.is_empty() || !db_path.is_file() {
        return Ok(());
    }
    let conn = crate::repository::db::open_rw(db_path).map_err(|err| err.to_string())?;
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS runtime_settings ( \
             key TEXT PRIMARY KEY, \
             value TEXT NOT NULL, \
             updated_at TEXT NOT NULL \
         )",
    )
    .map_err(|err| err.to_string())?;
    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|err| err.to_string())?;
    let result = (|| -> rusqlite::Result<()> {
        let now = crate::service::live_transcript::now_iso();
        for (key, value) in updates {
            if !is_live_key(key) {
                continue;
            }
            let default = defaults.get(key).map(String::as_str).unwrap_or("");
            if value == default {
                conn.execute("DELETE FROM runtime_settings WHERE key = ?1", [key])?;
            } else {
                conn.execute(
                    "INSERT INTO runtime_settings (key, value, updated_at) VALUES (?1, ?2, ?3) \
                     ON CONFLICT(key) DO UPDATE SET \
                         value = excluded.value, updated_at = excluded.updated_at",
                    rusqlite::params![key, value, now],
                )?;
            }
        }
        Ok(())
    })();
    match result {
        Ok(()) => {
            conn.execute_batch("COMMIT")
                .map_err(|err| err.to_string())?;
            drop(conn);
            crate::repository::db::secure_db_files(db_path);
            Ok(())
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err.to_string())
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn seed_db(dir: &tempfile::TempDir) -> std::path::PathBuf {
        let db = dir.path().join("board.sqlite3");
        let conn = rusqlite::Connection::open(&db).unwrap();
        // Minimal board fixture: no runtime_settings table yet.
        conn.execute_batch("CREATE TABLE cards (id TEXT PRIMARY KEY);")
            .unwrap();
        db
    }

    #[test]
    fn persist_load_and_default_deletion() {
        let dir = tempfile::tempdir().unwrap();
        let db = seed_db(&dir);
        let mut defaults = HashMap::new();
        defaults.insert(
            "BELPHEGOR_AGENT_PROVIDER".to_string(),
            "opencode".to_string(),
        );
        defaults.insert("BELPHEGOR_OPENCODE_MODEL".to_string(), "".to_string());
        let updates = vec![
            ("BELPHEGOR_AGENT_PROVIDER".to_string(), "claude".to_string()),
            ("BELPHEGOR_OPENCODE_MODEL".to_string(), "m1".to_string()),
        ];
        apply_overrides(&db, &updates, &defaults).unwrap();
        let loaded = load_overrides(&db);
        assert_eq!(
            loaded.get("BELPHEGOR_AGENT_PROVIDER").map(String::as_str),
            Some("claude")
        );
        assert_eq!(
            loaded.get("BELPHEGOR_OPENCODE_MODEL").map(String::as_str),
            Some("m1")
        );

        // Saving the resolved default removes the row (falls back to config/env).
        let reset = vec![(
            "BELPHEGOR_AGENT_PROVIDER".to_string(),
            "opencode".to_string(),
        )];
        apply_overrides(&db, &reset, &defaults).unwrap();
        let loaded = load_overrides(&db);
        assert!(!loaded.contains_key("BELPHEGOR_AGENT_PROVIDER"));
        assert_eq!(
            loaded.get("BELPHEGOR_OPENCODE_MODEL").map(String::as_str),
            Some("m1")
        );
        let rows: i64 = rusqlite::Connection::open(&db)
            .unwrap()
            .query_row("SELECT COUNT(*) FROM runtime_settings", [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(rows, 1);
    }

    #[test]
    fn missing_db_and_missing_table_yield_no_overrides_without_creating_files() {
        let dir = tempfile::tempdir().unwrap();
        let missing = dir.path().join("absent.sqlite3");
        assert!(load_overrides(&missing).is_empty());
        apply_overrides(
            &missing,
            &[("BELPHEGOR_AGENT_PROVIDER".into(), "claude".into())],
            &HashMap::new(),
        )
        .unwrap();
        assert!(!missing.exists(), "saving must not seed a stray database");

        let db = seed_db(&dir);
        assert!(load_overrides(&db).is_empty());
    }

    #[test]
    fn corrupt_or_non_live_rows_fall_back_to_default() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("board.sqlite3");
        let conn = rusqlite::Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE TABLE runtime_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
             INSERT INTO runtime_settings VALUES ('BELPHEGOR_AGENT_PROVIDER', 'bogus', 'now');
             INSERT INTO runtime_settings VALUES ('BELPHEGOR_REVIEWER_MODEL', 'a,b', 'now');
             INSERT INTO runtime_settings VALUES ('BELPHEGOR_OPENCODE_MODEL', ' good, model ', 'now');
             INSERT INTO runtime_settings VALUES ('UNRELATED_KEY', 'x', 'now');",
        )
        .unwrap();
        let loaded = load_overrides(&db);
        assert!(!loaded.contains_key("BELPHEGOR_AGENT_PROVIDER"));
        assert!(!loaded.contains_key("BELPHEGOR_REVIEWER_MODEL"));
        assert!(!loaded.contains_key("UNRELATED_KEY"));
        assert_eq!(
            loaded.get("BELPHEGOR_OPENCODE_MODEL").map(String::as_str),
            Some("good, model")
        );
    }
}
