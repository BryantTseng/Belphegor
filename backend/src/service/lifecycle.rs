//! Startup recovery, reconciliation, force stop and shutdown helpers, plus board
//! setup/trigger-listing helpers for the built-in SQLite provider.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use rusqlite::{Connection, OptionalExtension};

use crate::config::Config;
use crate::intake;
use crate::notifications;
use crate::preview_support::CommentRow;
use crate::repository::board_ops::{Board, Comment, Task};
use crate::repository::db;
use crate::runtime::Runtime;
use crate::task_model;

pub const NEEDS_ACTION: &str = "need action";
pub const AUDIT_REQUEST_LABEL: &str = "audit-request";
pub const AUDIT_REQUEST_COLOR: &str = "ff9800";
const STANDARD_COLUMNS: [(&str, &str); 7] = [
    ("Backlog", "active"),
    ("To-Do", "active"),
    ("Queue", "active"),
    ("Need Action", "active"),
    ("Planning", "active"),
    ("Doing", "active"),
    ("Done", "closed"),
];
const RETIRED_LABELS: [&str; 7] = [
    "plan-first",
    "orchestrator",
    "worktree",
    "scratch",
    "in-place",
    "just-do-it",
    "direct",
];
const LEGACY_PLACEHOLDERS: [&str; 2] = ["Working on it…", "🔍 Audit: reviewing…"];

fn resolved_setting(
    config: &Config,
    env: &HashMap<String, String>,
    key: &str,
    default: &str,
) -> String {
    let from_file = crate::settings::read_config_values(&config.config_file);
    if let Some(value) = from_file.get(key)
        && !value.is_empty()
    {
        return value.clone();
    }
    if let Some(value) = env.get(key)
        && !value.trim().is_empty()
    {
        return value.trim().to_string();
    }
    default.to_string()
}

fn bucket_setting(
    config: &Config,
    env: &HashMap<String, String>,
    key: &str,
    default: &str,
) -> String {
    db::trim_whitespace(&resolved_setting(config, env, key, default)).to_lowercase()
}

pub fn queue_bucket(rt: &Runtime) -> String {
    bucket_setting(&rt.config, &rt.env, "BELPHEGOR_QUEUE_BUCKET", "queue")
}

fn backlog_bucket(rt: &Runtime) -> String {
    bucket_setting(&rt.config, &rt.env, "BELPHEGOR_BACKLOG_BUCKET", "backlog")
}

/// Safety-net reconcile interval in seconds.
pub const RECONCILE_INTERVAL_SECS: u64 = 15;

fn new_id() -> String {
    static LAST_ID: Mutex<u128> = Mutex::new(0);
    let mut last = LAST_ID.lock().unwrap_or_else(|err| err.into_inner());
    let mut value = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_nanos())
        .unwrap_or(0);
    if value <= *last {
        value = *last + 1;
    }
    *last = value;
    let mut text = value.to_string();
    while text.len() < 19 {
        value *= 10;
        text = value.to_string();
    }
    text.truncate(19);
    text
}

fn now_iso() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs())
        .unwrap_or(0);
    let days = (secs / 86_400) as i64;
    let rem = secs % 86_400;
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = if m <= 2 { y + 1 } else { y };
    format!(
        "{year:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

fn seed_labels(
    conn: &Connection,
    board_id: &str,
    now: &str,
    defaults: &[(&str, &str)],
) -> rusqlite::Result<()> {
    let mut stmt = conn.prepare("SELECT title FROM labels WHERE board_id = ?1")?;
    let existing: HashSet<String> = stmt
        .query_map([board_id], |row| row.get::<_, String>(0))?
        .collect::<Result<Vec<_>, _>>()?
        .into_iter()
        .map(|title| db::trim_whitespace(&title).to_lowercase())
        .collect();
    drop(stmt);
    let mut position: i64 = conn.query_row(
        "SELECT COALESCE(MAX(position), 0) FROM labels WHERE board_id = ?1",
        [board_id],
        |row| row.get::<_, f64>(0),
    )? as i64;
    for (title, color) in defaults {
        if existing.contains(&db::trim_whitespace(title).to_lowercase()) {
            continue;
        }
        position += 65536;
        conn.execute(
            "INSERT INTO labels (id, board_id, title, color, position, created_at, updated_at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
            rusqlite::params![new_id(), board_id, title, color, position as f64, now],
        )?;
    }
    Ok(())
}

/// Idempotently converge every board on the 7-column pipeline, workflow labels
/// and retired cleanup.
pub fn ensure_setup(rt: &Runtime) -> Result<(), String> {
    let board_name_raw = resolved_setting(
        &rt.config,
        &rt.env,
        "BELPHEGOR_DEFAULT_BOARD_NAME",
        "General",
    );
    let board_name = {
        let stripped = db::trim_whitespace(&board_name_raw);
        if stripped.is_empty() {
            "General".to_string()
        } else {
            stripped.to_string()
        }
    };
    let trigger = if rt.board.trigger_label.is_empty() {
        "ai".to_string()
    } else {
        rt.board.trigger_label.clone()
    };
    let conn = db::open_rw(&rt.board.db_path).map_err(|err| err.to_string())?;
    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|err| err.to_string())?;
    let result = (|| -> rusqlite::Result<()> {
        let now = now_iso();
        let existing: Option<String> = conn
            .query_row(
                "SELECT id FROM boards WHERE lower(name) = lower(?1)",
                [&board_name],
                |row| row.get(0),
            )
            .optional()?;
        let board_id = match existing {
            None => {
                let id = new_id();
                let board_pos: f64 = conn.query_row(
                    "SELECT COALESCE(MAX(position), 0) + 65536 FROM boards",
                    [],
                    |row| row.get(0),
                )?;
                conn.execute(
                    "INSERT INTO boards(id, name, position, created_at, updated_at) \
                     VALUES (?1, ?2, ?3, ?4, ?4)",
                    rusqlite::params![id, board_name, board_pos, now],
                )?;
                for (index, (name, list_type)) in STANDARD_COLUMNS.iter().enumerate() {
                    conn.execute(
                        "INSERT INTO lists (id, board_id, name, type, position, created_at, updated_at) \
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
                        rusqlite::params![
                            new_id(),
                            id,
                            name,
                            list_type,
                            ((index + 1) * 65536) as f64,
                            now
                        ],
                    )?;
                }
                id
            }
            Some(id) => {
                let mut stmt = conn.prepare("SELECT name FROM lists WHERE board_id = ?1")?;
                let existing_columns: HashSet<String> = stmt
                    .query_map([&id], |row| row.get::<_, String>(0))?
                    .collect::<Result<Vec<_>, _>>()?
                    .into_iter()
                    .map(|name| db::trim_whitespace(&name).to_lowercase())
                    .collect();
                drop(stmt);
                let mut max_list_pos: i64 = conn.query_row(
                    "SELECT COALESCE(MAX(position), 0) FROM lists WHERE board_id = ?1",
                    [&id],
                    |row| row.get::<_, f64>(0),
                )? as i64;
                for (name, list_type) in STANDARD_COLUMNS {
                    if existing_columns.contains(&name.to_lowercase()) {
                        continue;
                    }
                    max_list_pos += 65536;
                    conn.execute(
                        "INSERT INTO lists (id, board_id, name, type, position, created_at, updated_at) \
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
                        rusqlite::params![new_id(), id, name, list_type, max_list_pos as f64, now],
                    )?;
                }
                id
            }
        };

        let defaults = [(trigger.as_str(), "4f7cff")];
        let board_ids: Vec<String> = {
            let mut stmt = conn.prepare("SELECT id FROM boards")?;
            stmt.query_map([], |row| row.get(0))?
                .collect::<Result<Vec<_>, _>>()?
        };
        for board_row_id in &board_ids {
            seed_labels(&conn, board_row_id, &now, &defaults)?;
            // Swap legacy Planning-before-Need-Action order in place.
            let rows: Vec<(String, String, f64)> = {
                let mut stmt = conn.prepare(
                    "SELECT id, name, position FROM lists WHERE board_id = ?1 \
                     ORDER BY position, id",
                )?;
                stmt.query_map([board_row_id], |row| {
                    Ok((
                        row.get(0)?,
                        row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                        row.get(2)?,
                    ))
                })?
                .collect::<Result<Vec<_>, _>>()?
            };
            let planning = rows
                .iter()
                .find(|(_, name, _)| db::trim_whitespace(name).to_lowercase() == "planning");
            let need_action = rows
                .iter()
                .find(|(_, name, _)| db::trim_whitespace(name).to_lowercase() == "need action");
            if let (Some(planning), Some(need_action)) = (planning, need_action)
                && planning.2 < need_action.2
            {
                conn.execute(
                    "UPDATE lists SET position = ?1, updated_at = ?2 WHERE id = ?3",
                    rusqlite::params![need_action.2, now, planning.0],
                )?;
                conn.execute(
                    "UPDATE lists SET position = ?1, updated_at = ?2 WHERE id = ?3",
                    rusqlite::params![planning.2, now, need_action.0],
                )?;
            }
        }

        // Convergent purge of retired built-in labels; never the trigger label.
        let trigger_low = trigger.trim().to_lowercase();
        let names: Vec<&str> = RETIRED_LABELS
            .iter()
            .copied()
            .filter(|name| *name != trigger_low)
            .collect();
        if !names.is_empty() {
            let placeholders = vec!["?"; names.len()].join(",");
            let matching_qualified = format!("lower(trim(labels.title)) IN ({placeholders})");
            let matching_plain = format!("lower(trim(title)) IN ({placeholders})");
            conn.execute(
                &format!(
                    "DELETE FROM card_labels WHERE label_id IN \
                     (SELECT id FROM labels WHERE {matching_qualified})"
                ),
                rusqlite::params_from_iter(names.iter()),
            )?;
            conn.execute(
                &format!("DELETE FROM labels WHERE {matching_plain}"),
                rusqlite::params_from_iter(names.iter()),
            )?;
        }

        // Convergent purge of legacy `model:*` and `repo:*` labels; never the trigger label.
        conn.execute(
            "DELETE FROM card_labels WHERE label_id IN \
             (SELECT id FROM labels \
              WHERE (lower(trim(title)) LIKE 'model:%' OR lower(trim(title)) LIKE 'repo:%') \
              AND lower(trim(title)) != ?1)",
            rusqlite::params![trigger_low],
        )?;
        conn.execute(
            "DELETE FROM labels \
             WHERE (lower(trim(title)) LIKE 'model:%' OR lower(trim(title)) LIKE 'repo:%') \
             AND lower(trim(title)) != ?1",
            rusqlite::params![trigger_low],
        )?;

        // Retire imported Auditing/Flagged lists on the default board.
        let need_action_id: Option<String> = conn
            .query_row(
                "SELECT id FROM lists WHERE board_id = ?1 AND lower(trim(name)) = 'need action'",
                [&board_id],
                |row| row.get(0),
            )
            .optional()?;
        if let Some(target_id) = need_action_id {
            let retired: Vec<String> = {
                let mut stmt = conn.prepare(
                    "SELECT id FROM lists WHERE board_id = ?1 \
                     AND lower(trim(name)) IN ('auditing', 'flagged')",
                )?;
                stmt.query_map([&board_id], |row| row.get(0))?
                    .collect::<Result<Vec<_>, _>>()?
            };
            if !retired.is_empty() {
                let placeholders = vec!["?"; retired.len()].join(",");
                let mut next_pos: f64 = conn.query_row(
                    "SELECT COALESCE(MAX(position), 0) FROM cards WHERE list_id = ?1",
                    [&target_id],
                    |row| row.get(0),
                )?;
                let card_ids: Vec<String> = {
                    let mut stmt = conn.prepare(&format!(
                        "SELECT id FROM cards WHERE list_id IN ({placeholders}) \
                         ORDER BY position, id"
                    ))?;
                    stmt.query_map(rusqlite::params_from_iter(retired.iter()), |row| row.get(0))?
                        .collect::<Result<Vec<_>, _>>()?
                };
                for card_id in card_ids {
                    next_pos += 65536.0;
                    conn.execute(
                        "UPDATE cards SET list_id = ?1, position = ?2, updated_at = ?3 WHERE id = ?4",
                        rusqlite::params![target_id, next_pos, now, card_id],
                    )?;
                }
                conn.execute(
                    &format!("DELETE FROM lists WHERE id IN ({placeholders})"),
                    rusqlite::params_from_iter(retired.iter()),
                )?;
            }
        }

        conn.execute(
            "UPDATE lists SET type = 'closed', updated_at = ?1 \
             WHERE lower(name) = 'done' AND type = 'active'",
            [&now],
        )?;
        Ok(())
    })();
    match result {
        Ok(()) => {
            conn.execute_batch("COMMIT")
                .map_err(|err| err.to_string())?;
            db::secure_db_files(&rt.board.db_path);
            Ok(())
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err.to_string())
        }
    }
}

/// List tasks on a board carrying `trigger_label` in non-archived lists.
pub fn list_triggered_tasks(board: &Board, trigger_label: &str) -> Result<Vec<Task>, String> {
    let wanted = db::trim_whitespace(trigger_label);
    if wanted.is_empty() {
        return Ok(Vec::new());
    }
    let conn = db::open(&board.db_path).map_err(|err| err.to_string())?;
    let ids: Vec<String> = {
        let mut stmt = conn
            .prepare(
                "SELECT DISTINCT c.id FROM cards c \
                 JOIN boards b ON b.id = c.board_id \
                 JOIN lists l ON l.id = c.list_id \
                 JOIN card_labels cl ON cl.card_id = c.id \
                 JOIN labels lb ON lb.id = cl.label_id \
                 WHERE lower(lb.title) = lower(?1) \
                   AND lb.board_id = c.board_id \
                   AND l.type NOT IN ('archive', 'trash') \
                 ORDER BY l.position, c.position, c.id",
            )
            .map_err(|err| err.to_string())?;
        stmt.query_map([wanted], |row| row.get(0))
            .map_err(|err| err.to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|err| err.to_string())?
    };
    let mut tasks = Vec::new();
    for id in ids {
        tasks.push(board.load_task(&id)?);
    }
    Ok(tasks)
}

/// Per-card lock shared by run dispatch and workspace cleanup so a delete can
/// never overlap a turn that is starting or running.
pub(crate) fn card_workspace_lock(card_id: &str) -> Arc<Mutex<()>> {
    static LOCKS: OnceLock<Mutex<HashMap<String, Arc<Mutex<()>>>>> = OnceLock::new();
    let map = LOCKS.get_or_init(|| Mutex::new(HashMap::new()));
    let mut guard = map.lock().unwrap_or_else(|err| err.into_inner());
    Arc::clone(
        guard
            .entry(card_id.to_string())
            .or_insert_with(|| Arc::new(Mutex::new(()))),
    )
}

fn workspace_busy(rt: &Runtime, card_id: &str) -> bool {
    let active = rt
        .active_jobs
        .lock()
        .unwrap_or_else(|err| err.into_inner())
        .contains_key(card_id);
    active || rt.jobs.is_busy(card_id) || rt.jobs.has_claimed(card_id) || rt.has_procs(card_id)
}

fn card_is_done(board: &Board, card_id: &str) -> bool {
    let Ok(conn) = db::open(&board.db_path) else {
        return false;
    };
    let row: Option<(Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT l.name, l.type FROM cards c \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()
        .ok()
        .flatten();
    row.is_some_and(|(name, list_type)| {
        db::trim_whitespace(&name.unwrap_or_default()).to_lowercase() == "done"
            || list_type.as_deref() == Some("closed")
    })
}

/// Remove a Done card's workspace once no run owns it. Returns false when
/// cleanup was skipped because the card is busy, no longer Done, or a run
/// acquired the card lock first.
pub fn cleanup_done_workspace(rt: &Runtime, card_id: &str) -> bool {
    if workspace_busy(rt, card_id) {
        return false;
    }
    let lock = card_workspace_lock(card_id);
    let Ok(_guard) = lock.try_lock() else {
        return false;
    };
    if workspace_busy(rt, card_id) || !card_is_done(&rt.board, card_id) {
        return false;
    }
    crate::purge::purge_card_workspace(&rt.config, card_id);
    true
}

fn list_done_card_ids(board: &Board) -> Result<Vec<String>, String> {
    let conn = db::open(&board.db_path).map_err(|err| err.to_string())?;
    let mut stmt = conn
        .prepare(
            "SELECT DISTINCT c.id FROM cards c \
             JOIN lists l ON l.id = c.list_id \
             WHERE lower(l.name) = 'done' OR l.type = 'closed' \
             ORDER BY c.id",
        )
        .map_err(|err| err.to_string())?;
    stmt.query_map([], |row| row.get(0))
        .map_err(|err| err.to_string())?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|err| err.to_string())
}

fn cleanup_done_workspaces(rt: &Runtime) {
    let ids = match list_done_card_ids(&rt.board) {
        Ok(ids) => ids,
        Err(err) => {
            tracing::warn!(%err, "reconcile: listing Done cards failed");
            return;
        }
    };
    for card_id in ids {
        cleanup_done_workspace(rt, &card_id);
    }
}

pub(crate) fn delete_comment(board: &Board, card_id: &str, comment_id: &str) -> Result<(), String> {
    let conn = db::open_rw(&board.db_path).map_err(|err| err.to_string())?;
    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|err| err.to_string())?;
    let result = conn
        .execute(
            "DELETE FROM comments WHERE id = ?1 AND card_id = ?2",
            rusqlite::params![comment_id, card_id],
        )
        .map_err(|err| err.to_string());
    match result {
        Ok(_) => {
            conn.execute_batch("COMMIT")
                .map_err(|err| err.to_string())?;
            db::secure_db_files(&board.db_path);
            Ok(())
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn is_placeholder(comment: &Comment) -> bool {
    let mut text = comment.body_text.clone();
    for marker in ["🤖 Agy", "🤖 Claude", "🤖 Agent"] {
        text = text.replace(marker, "");
    }
    let text = text.trim();
    text.starts_with('⏳') || LEGACY_PLACEHOLDERS.contains(&text)
}

fn comment_rows(comments: &[Comment]) -> Vec<CommentRow> {
    comments
        .iter()
        .map(|comment| CommentRow {
            body_text: comment.body_text.clone(),
            is_bot: comment.is_bot,
        })
        .collect()
}

fn comment_titles(task: &Task) -> Vec<String> {
    task.labels
        .iter()
        .map(|label| label.title.clone())
        .collect()
}

/// Repair interrupted/queued markers on triggered cards, restore audit intent,
/// and optionally close orphan runs.
pub fn recover_interrupted(rt: &Runtime, close_orphans: bool) {
    if close_orphans {
        let active: HashSet<String> = rt
            .active_jobs
            .lock()
            .unwrap_or_else(|err| err.into_inner())
            .keys()
            .cloned()
            .collect();
        let closed = rt.journal.finish_orphan_runs(
            &active,
            "interrupted",
            Some("Bridge restarted before this run finished."),
        );
        tracing::info!(closed, "recovery: closed orphaned run journal entries");
    }

    let tasks = match list_triggered_tasks(&rt.board, &rt.config.trigger_label) {
        Ok(tasks) => tasks,
        Err(err) => {
            tracing::warn!(%err, "recovery: listing triggered tasks failed");
            return;
        }
    };
    let queue = queue_bucket(rt);
    for task in tasks {
        let mut interrupted_run = false;
        let mut queued_markers: Vec<Comment> = Vec::new();
        let mut queued_audit = false;
        let comments = rt.board.get_comments(&task.id).unwrap_or_default();
        for comment in comments {
            if !(comment.is_bot && is_placeholder(&comment)) {
                continue;
            }
            let body = comment.body_text.clone();
            if body.contains("Queued") {
                if body.to_lowercase().contains("audit") {
                    queued_audit = true;
                }
                queued_markers.push(comment);
                continue;
            }
            if body.contains("Audit") {
                let _ = rt.board.edit_comment(
                    &task.id,
                    &comment.id,
                    "⚠️ _Audit interrupted (bridge restarted)._",
                );
            } else {
                let _ = rt.board.edit_comment(
                    &task.id,
                    &comment.id,
                    "⚠️ _Interrupted: the bridge restarted during this run. Comment to continue._",
                );
                interrupted_run = true;
            }
        }

        let delete_queued = |markers: &[Comment]| {
            for marker in markers {
                if let Err(err) = delete_comment(&rt.board, &task.id, &marker.id) {
                    tracing::warn!(task = task.id, %err, "deleting queued marker failed");
                }
            }
        };
        let bucket = rt.board.current_bucket(&task).ok().flatten();
        let is_blocked = blocked(rt, &task.id);
        if !queued_markers.is_empty()
            && !queue.is_empty()
            && bucket.as_deref() == Some(queue.as_str())
        {
            if is_blocked {
                tracing::info!(
                    task = task.id,
                    "blocked queued card stays in Queue after restart"
                );
                delete_queued(&queued_markers);
            } else {
                let target = if queued_audit { NEEDS_ACTION } else { "to-do" };
                let kind = if queued_audit { "audit" } else { "run/plan" };
                let routed = match rt.board.move_to(&task, target) {
                    Ok(moved) => moved,
                    Err(err) => {
                        tracing::warn!(
                            task = task.id,
                            %err,
                            %target,
                            "returning queued card failed"
                        );
                        false
                    }
                };
                if routed {
                    tracing::info!(
                        task = task.id,
                        kind,
                        target,
                        "queued card returned after restart"
                    );
                    delete_queued(&queued_markers);
                } else {
                    tracing::warn!(
                        task = task.id,
                        kind,
                        target,
                        "could not route queued card; retaining marker"
                    );
                    notifications::notify(
                        &rt.env,
                        &task,
                        "⚠️ Queued card could not be routed",
                        &format!(
                            "This card was queued when the bridge restarted and could not be moved to \
                         {target}; it will be retried on the next restart."
                        ),
                    );
                }
            }
        } else if !queued_markers.is_empty() {
            delete_queued(&queued_markers);
        } else if !queue.is_empty() && bucket.as_deref() == Some(queue.as_str()) {
            if is_blocked {
                tracing::info!(
                    task = task.id,
                    "blocked unmarked queued card stays in Queue after restart"
                );
            } else {
                if let Err(err) = rt.board.move_to(&task, NEEDS_ACTION) {
                    tracing::warn!(
                        task = task.id,
                        %err,
                        "moving unmarked queued card to Need Action failed"
                    );
                }
                notifications::notify(
                    &rt.env,
                    &task,
                    "⚠️ Queued card needs attention",
                    "This card was queued when the bridge restarted and its run type is unknown; \
                     re-drag it to the column you want.",
                );
                tracing::info!(
                    task = task.id,
                    "unmarked queued card returned to Need Action"
                );
            }
        }

        if interrupted_run && !task.done {
            if let Err(err) = rt.board.move_to(&task, NEEDS_ACTION) {
                tracing::warn!(task = task.id, %err, "moving interrupted card failed");
            }
            notifications::notify(
                &rt.env,
                &task,
                &format!("⚠️ {} run was interrupted", rt.live_agent()),
                "The bridge restarted mid-run. Comment on the task to continue.",
            );
            tracing::info!(task = task.id, "marked interrupted run");
        }

        let labels = comment_titles(&task);
        if !task.done && (queued_audit || labels.iter().any(|l| l == AUDIT_REQUEST_LABEL)) {
            if !labels.iter().any(|l| l == AUDIT_REQUEST_LABEL)
                && let Err(err) =
                    rt.board
                        .add_label(&task.id, AUDIT_REQUEST_LABEL, AUDIT_REQUEST_COLOR)
            {
                tracing::warn!(task = task.id, %err, "restoring audit-request label failed");
            }
            if !is_blocked && !rt.jobs.is_busy(&task.id) {
                rt.jobs.enqueue(&task.id);
            }
        }
    }
}

pub(crate) fn blocked(rt: &Runtime, task_id: &str) -> bool {
    rt.board.unfinished_blockers(task_id)
}

/// Park a blocked triggered card in the configured Queue bucket.
pub fn park_blocked_in_queue(rt: &Runtime, task: &Task) -> bool {
    if task.done
        || rt
            .active_jobs
            .lock()
            .unwrap_or_else(|err| err.into_inner())
            .contains_key(&task.id)
    {
        return false;
    }
    let trigger = db::trim_whitespace(&rt.config.trigger_label).to_lowercase();
    if trigger.is_empty()
        || !task
            .labels
            .iter()
            .any(|label| db::trim_whitespace(&label.title).to_lowercase() == trigger)
    {
        return false;
    }
    let queue = queue_bucket(rt);
    if queue.is_empty() {
        return false;
    }
    let backlog = backlog_bucket(rt);
    let bucket = match rt.board.current_bucket(task) {
        Ok(bucket) => bucket,
        Err(err) => {
            tracing::warn!(task = task.id, %err, "reading the bucket failed");
            return false;
        }
    };
    if let Some(current) = bucket.as_deref()
        && (current == queue.as_str()
            || (!backlog.is_empty() && current == backlog.as_str())
            || current == NEEDS_ACTION)
    {
        return false;
    }
    if !blocked(rt, &task.id) {
        return false;
    }
    match rt.board.move_to(task, &queue) {
        Ok(true) => {
            tracing::info!(task = task.id, queue = %queue, "blocked card parked in Queue");
            true
        }
        Ok(false) => {
            tracing::warn!(
                task = task.id,
                queue = %queue,
                "parking blocked card failed: queue bucket not found"
            );
            false
        }
        Err(err) => {
            tracing::warn!(
                task = task.id,
                queue = %queue,
                %err,
                "parking blocked card failed"
            );
            false
        }
    }
}

/// Whether background reconciliation should pick this card up.
pub fn needs_work(rt: &Runtime, task: &Task) -> bool {
    let backlog = backlog_bucket(rt);
    if !backlog.is_empty()
        && rt.board.current_bucket(task).ok().flatten().as_deref() == Some(backlog.as_str())
    {
        return false;
    }
    if blocked(rt, &task.id) {
        return false;
    }
    let labels = comment_titles(task);
    let session_id = task_model::session_of(&labels, &rt.live_agent());
    if session_id.is_none() {
        if task.done {
            return false;
        }
        if intake::needs_intake(rt, task) {
            let comments = rt.board.get_comments(&task.id).unwrap_or_default();
            if intake::has_intake_comment(&comments).is_none() {
                return true;
            }
            let rows = comment_rows(&comments);
            return !task_model::pending_user_comments(&rows).is_empty();
        }
        let bucket = match rt.board.current_bucket(task) {
            Ok(bucket) => bucket,
            Err(err) => {
                tracing::warn!(task = task.id, %err, "reading the bucket failed");
                return false;
            }
        };
        if bucket.as_deref() == Some(NEEDS_ACTION) {
            return false;
        }
        return true;
    }
    let comments = rt.board.get_comments(&task.id).unwrap_or_default();
    let rows = comment_rows(&comments);
    if !task_model::pending_user_comments(&rows).is_empty() {
        return true;
    }
    task_model::wants_audit(&labels)
}

/// Throttled late/manual PR sync for active cards.
pub fn sync_late_pr_links(
    rt: &Runtime,
    tasks: &[Task],
    interval: Option<i64>,
) -> BTreeMap<String, Vec<serde_json::Value>> {
    let stale: Vec<crate::pr_links::StalePrTask> = tasks
        .iter()
        .map(|task| crate::pr_links::StalePrTask {
            id: task.id.clone(),
            done: task.done,
            bucket: rt.board.current_bucket(task).ok().flatten(),
            cwd: None,
            repo_ctx: None,
        })
        .collect();
    let reports_dir = rt.config.state_root.join("reports");
    crate::pr_links::sync_stale_pr_links(
        &stale,
        &reports_dir,
        Some(&rt.config.tasks_root),
        Some(&rt.env),
        None,
        interval,
        false,
    )
}

/// One reconcile pass: setup, enqueue triggered cards with work, PR sync.
pub fn reconcile_once(rt: &Runtime) {
    if let Err(err) = ensure_setup(rt) {
        tracing::error!(%err, "reconcile: ensure_setup failed");
        return;
    }
    cleanup_done_workspaces(rt);
    let tasks = match list_triggered_tasks(&rt.board, &rt.config.trigger_label) {
        Ok(tasks) => tasks,
        Err(err) => {
            tracing::error!(%err, "reconcile: list_triggered_tasks failed");
            return;
        }
    };
    for task in &tasks {
        if rt.jobs.is_busy(&task.id) {
            continue;
        }
        if needs_work(rt, task) {
            tracing::info!(task = task.id, "picked up by reconcile");
            rt.jobs.enqueue(&task.id);
        } else {
            park_blocked_in_queue(rt, task);
        }
    }
    let _ = sync_late_pr_links(rt, &tasks, None);
}

/// Enqueue `card_id` immediately if it is idle, carries the trigger label, and
/// needs work.
pub fn enqueue_if_unblocked(rt: &Runtime, card_id: &str) -> bool {
    if rt.jobs.is_busy(card_id) {
        return false;
    }
    let Ok(task) = rt.board.load_task(card_id) else {
        return false;
    };
    let trigger = db::trim_whitespace(&rt.config.trigger_label).to_lowercase();
    if trigger.is_empty()
        || !task
            .labels
            .iter()
            .any(|label| db::trim_whitespace(&label.title).to_lowercase() == trigger)
    {
        return false;
    }
    if needs_work(rt, &task) {
        tracing::info!(task = task.id, "unblocked card enqueued immediately");
        rt.jobs.enqueue(&task.id);
        return true;
    }
    false
}

/// Enqueue every card in `card_ids` that is now unblocked and needs work.
pub fn enqueue_unblocked_ids(rt: &Runtime, card_ids: &[String]) -> usize {
    card_ids
        .iter()
        .filter(|id| enqueue_if_unblocked(rt, id))
        .count()
}

/// Enqueue every dependent of `blocker_id` that is now unblocked and needs work.
pub fn enqueue_unblocked_dependents(rt: &Runtime, blocker_id: &str) -> usize {
    let ids = match rt.board.blocked_card_ids(blocker_id) {
        Ok(ids) => ids,
        Err(err) => {
            tracing::warn!(task = blocker_id, %err, "reading blocked dependents failed");
            return 0;
        }
    };
    enqueue_unblocked_ids(rt, &ids)
}

/// Reconcile loop for the integrator to spawn on a background thread.
pub fn reconcile_loop(rt: &Runtime) {
    recover_interrupted(rt, true);
    while !rt.is_shutdown() {
        reconcile_once(rt);
        rt.wait_for_shutdown(Duration::from_secs(RECONCILE_INTERVAL_SECS));
    }
}

/// `"task a (run), task b (plan)"` or `"none"`.
pub fn describe_jobs(running: &BTreeMap<String, String>) -> String {
    if running.is_empty() {
        return "none".to_string();
    }
    running
        .iter()
        .map(|(task, kind)| format!("task {task} ({kind})"))
        .collect::<Vec<_>>()
        .join(", ")
}

/// SIGKILL every registered process group and wait (up to 30 s) for active jobs
/// to drain.
pub fn force_stop(rt: &Runtime) {
    let active = rt.active_kinds();
    tracing::warn!(jobs = %describe_jobs(&active), "stopping now: interrupting");
    rt.set_force(true);
    for pid in rt.procs.pids() {
        crate::process::kill_proc_group(pid, None);
    }
    let deadline = Instant::now() + Duration::from_secs(30);
    while !rt.active_kinds().is_empty() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(500));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use std::sync::{Arc, Mutex};

    fn test_runtime(dir: &Path) -> Arc<Runtime> {
        let db_path = dir.join("board.sqlite3");
        let conn = Connection::open(&db_path).unwrap();
        conn.execute_batch(
            "CREATE TABLE boards (id TEXT PRIMARY KEY, name TEXT NOT NULL);
             CREATE TABLE lists (
                id TEXT PRIMARY KEY, board_id TEXT NOT NULL, name TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'active'
             );
             CREATE TABLE cards (
                id TEXT PRIMARY KEY, board_id TEXT NOT NULL, list_id TEXT NOT NULL,
                title TEXT NOT NULL
             );
             INSERT INTO boards VALUES ('b1', 'General');
             INSERT INTO lists VALUES ('l_done', 'b1', 'Done', 'closed');
             INSERT INTO lists VALUES ('l_todo', 'b1', 'To-Do', 'active');
             INSERT INTO cards VALUES ('c_done', 'b1', 'l_done', 'Done card');
             INSERT INTO cards VALUES ('c_todo', 'b1', 'l_todo', 'Active card');",
        )
        .unwrap();
        drop(conn);
        let mut env = HashMap::new();
        env.insert(
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.join("state").display().to_string(),
        );
        env.insert(
            "BELPHEGOR_TASKS_ROOT".to_string(),
            dir.join("tasks").display().to_string(),
        );
        env.insert(
            "BELPHEGOR_BOARD_DB".to_string(),
            db_path.display().to_string(),
        );
        env.insert(
            "BELPHEGOR_BOARD_ATTACHMENTS".to_string(),
            dir.join("attachments").display().to_string(),
        );
        let config = Config::resolve(&env, &dir.join("absent.toml"));
        Runtime::new(config, env, Arc::new(Mutex::new(HashMap::new())))
    }

    #[test]
    fn done_workspace_cleanup_skips_busy_and_removes_idle_cards() {
        let dir = tempfile::tempdir().unwrap();
        let rt = test_runtime(dir.path());
        let tasks_root = &rt.config.tasks_root;
        let done_workspace = tasks_root.join("repo-task-c_done-wip");
        let active_workspace = tasks_root.join("repo-task-c_todo-wip");
        std::fs::create_dir_all(&done_workspace).unwrap();
        std::fs::create_dir_all(&active_workspace).unwrap();

        rt.active_jobs
            .lock()
            .unwrap()
            .insert("c_done".to_string(), "run".to_string());
        cleanup_done_workspaces(&rt);
        assert!(
            done_workspace.exists(),
            "busy Done card keeps its workspace"
        );
        assert!(
            active_workspace.exists(),
            "non-Done card keeps its workspace"
        );

        rt.active_jobs.lock().unwrap().remove("c_done");
        cleanup_done_workspaces(&rt);
        assert!(!done_workspace.exists(), "idle Done card workspace removed");
        assert!(active_workspace.exists(), "non-Done workspace untouched");
    }

    fn unblock_test_runtime(dir: &Path) -> Arc<Runtime> {
        let db_path = dir.join("board.sqlite3");
        let conn = Connection::open(&db_path).unwrap();
        conn.execute_batch(
            "CREATE TABLE boards (id TEXT PRIMARY KEY, name TEXT NOT NULL);
             CREATE TABLE lists (
                id TEXT PRIMARY KEY, board_id TEXT NOT NULL, name TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'active', position REAL NOT NULL DEFAULT 0
             );
             CREATE TABLE cards (
                id TEXT PRIMARY KEY, board_id TEXT NOT NULL, list_id TEXT NOT NULL,
                title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                position REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT 'now', updated_at TEXT NOT NULL DEFAULT 'now'
             );
             CREATE TABLE labels (
                id TEXT PRIMARY KEY, board_id TEXT NOT NULL, title TEXT NOT NULL,
                color TEXT NOT NULL DEFAULT '', position REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT 'now', updated_at TEXT NOT NULL DEFAULT 'now'
             );
             CREATE TABLE card_labels (
                card_id TEXT NOT NULL, label_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT 'now',
                PRIMARY KEY (card_id, label_id)
             );
             CREATE TABLE comments (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                card_id TEXT NOT NULL, body_text TEXT NOT NULL DEFAULT '',
                body_raw TEXT NOT NULL DEFAULT '', author_kind TEXT NOT NULL DEFAULT 'bot',
                author_username TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT 'now', updated_at TEXT NOT NULL DEFAULT 'now'
             );
             CREATE TABLE card_links (
                blocker_id TEXT NOT NULL, blocked_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT 'now',
                PRIMARY KEY (blocker_id, blocked_id)
             );
             INSERT INTO boards VALUES ('b1', 'General');
             INSERT INTO lists VALUES ('l_done', 'b1', 'Done', 'closed', 1);
             INSERT INTO lists VALUES ('l_todo', 'b1', 'To-Do', 'active', 2);
             INSERT INTO lists VALUES ('l_queue', 'b1', 'Queue', 'active', 3);
             INSERT INTO lists VALUES ('l_backlog', 'b1', 'Backlog', 'active', 4);
             INSERT INTO lists VALUES ('l_need', 'b1', 'Need Action', 'active', 5);
             INSERT INTO labels VALUES ('lab_ai', 'b1', 'ai', '4f7cff', 1, 'now', 'now');
             INSERT INTO cards VALUES ('blocker_done', 'b1', 'l_done', 'Blocker Done', 'desc', 1, 'now', 'now');
             INSERT INTO cards VALUES ('blocker_open', 'b1', 'l_todo', 'Blocker Open', 'desc', 2, 'now', 'now');
             INSERT INTO cards VALUES ('dep_ready', 'b1', 'l_queue', 'Ready Dependent', 'desc', 3, 'now', 'now');
             INSERT INTO cards VALUES ('dep_still_blocked', 'b1', 'l_queue', 'Still Blocked', 'desc', 4, 'now', 'now');
             INSERT INTO cards VALUES ('dep_backlog', 'b1', 'l_backlog', 'Backlog Dep', 'desc', 5, 'now', 'now');
             INSERT INTO cards VALUES ('dep_need', 'b1', 'l_need', 'Need Action Dep', 'desc', 6, 'now', 'now');
             INSERT INTO cards VALUES ('dep_untriggered', 'b1', 'l_queue', 'Untriggered Dep', 'desc', 7, 'now', 'now');
             INSERT INTO card_labels VALUES
                ('dep_ready', 'lab_ai', 'now'),
                ('dep_still_blocked', 'lab_ai', 'now'),
                ('dep_backlog', 'lab_ai', 'now'),
                ('dep_need', 'lab_ai', 'now');
             INSERT INTO card_links VALUES ('blocker_done', 'dep_ready', '2026-01-01T00:00:01Z');
             INSERT INTO card_links VALUES ('blocker_done', 'dep_still_blocked', '2026-01-01T00:00:02Z');
             INSERT INTO card_links VALUES ('blocker_open', 'dep_still_blocked', '2026-01-01T00:00:03Z');
             INSERT INTO card_links VALUES ('blocker_done', 'dep_backlog', '2026-01-01T00:00:04Z');
             INSERT INTO card_links VALUES ('blocker_done', 'dep_need', '2026-01-01T00:00:05Z');
             INSERT INTO card_links VALUES ('blocker_done', 'dep_untriggered', '2026-01-01T00:00:06Z');",
        )
        .unwrap();
        drop(conn);
        let mut env = HashMap::new();
        env.insert(
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.join("state").display().to_string(),
        );
        env.insert(
            "BELPHEGOR_TASKS_ROOT".to_string(),
            dir.join("tasks").display().to_string(),
        );
        env.insert(
            "BELPHEGOR_BOARD_DB".to_string(),
            db_path.display().to_string(),
        );
        env.insert(
            "BELPHEGOR_BOARD_ATTACHMENTS".to_string(),
            dir.join("attachments").display().to_string(),
        );
        env.insert("BELPHEGOR_TRIGGER_LABEL".to_string(), "ai".to_string());
        env.insert("BELPHEGOR_REQUIRE_INTAKE".to_string(), "0".to_string());
        let config = Config::resolve(&env, &dir.join("absent.toml"));
        Runtime::new(config, env, Arc::new(Mutex::new(HashMap::new())))
    }

    #[test]
    fn enqueue_unblocked_dependents_enqueues_only_unblocked_triggered_work() {
        let dir = tempfile::tempdir().unwrap();
        let rt = unblock_test_runtime(dir.path());
        let enqueued = Arc::new(Mutex::new(Vec::<String>::new()));
        let seen = Arc::clone(&enqueued);
        rt.jobs.configure(move |task_id| {
            seen.lock().unwrap().push(task_id.to_string());
        });

        let count = enqueue_unblocked_dependents(&rt, "blocker_done");
        assert_eq!(count, 1);

        // Wait briefly for the worker thread to invoke the handler.
        let deadline = std::time::Instant::now() + Duration::from_secs(2);
        while std::time::Instant::now() < deadline {
            if !enqueued.lock().unwrap().is_empty() {
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(*enqueued.lock().unwrap(), vec!["dep_ready".to_string()]);
        rt.jobs.shutdown();
    }
}
