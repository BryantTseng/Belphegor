//! Board queries and the Phase-2 writes.
//!
//! SQL mirrors `providers/sqlite.py` (`list_boards`, `board_snapshot`,
//! `card_detail`, `post_user_comment`, `move_card`) so the same SQLite file
//! serves both backends. Reads open `SQLITE_OPEN_READ_ONLY`; the writers
//! (`add_comment`, `move_card`) run on their own read-write connection.

use std::collections::HashMap;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Duration;

use rusqlite::{Connection, OpenFlags, OptionalExtension};

use crate::api::{
    Attachment, BoardSnapshot, BoardSummary, CardCore, CardDetail, Checklist, ChecklistItem,
    Column, Comment, DetailCard, Label, LinkRef, SessionRun, SnapshotCard,
};
use crate::markdown::markdown_to_html;

/// Imported boards may still carry the retired lists; snapshots hide them
/// (`sqlite.py:58`, `board_snapshot`).
const RETIRED_LISTS: &str = "lower(trim(l.name)) IN ('auditing', 'flagged')";
const INLINE_IMAGES: [&str; 5] = [
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
];

#[derive(Debug)]
pub enum DbError {
    /// Python's `ValueError` branch: 400 with the message.
    Value(String),
    /// Python's `KeyError` branch: 404 with `str(exc)`, the repr of the message.
    Key(String),
    Db(rusqlite::Error),
}

impl From<rusqlite::Error> for DbError {
    fn from(err: rusqlite::Error) -> Self {
        DbError::Db(err)
    }
}

/// The provider's `user_username` default (`sqlite.py:365`); never env-driven.
const USER_USERNAME: &str = "you";

pub fn open(path: &Path) -> rusqlite::Result<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_millis(5000))?;
    Ok(conn)
}

/// Read-write open for the write routes (`_connect`, `sqlite.py:437-451`), with
/// the provider's pragmas. No `CREATE`: a missing board file stays missing, so a
/// write can never seed a stray database.
pub fn open_rw(path: &Path) -> rusqlite::Result<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_millis(5000))?;
    conn.execute_batch("PRAGMA foreign_keys=ON; PRAGMA journal_mode=WAL;")?;
    Ok(conn)
}

/// `_secure_db_files` (`sqlite.py:452-458`): the board and its WAL sidecars stay
/// `0600`, as the provider leaves them after a commit.
pub fn secure_db_files(path: &Path) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;

        for suffix in ["", "-wal", "-shm"] {
            let target = PathBuf::from(format!("{}{suffix}", path.display()));
            if target.exists() {
                let _ = std::fs::set_permissions(&target, std::fs::Permissions::from_mode(0o600));
            }
        }
    }
    #[cfg(not(unix))]
    let _ = path;
}

/// `post_user_comment` (`sqlite.py:1215-1226`) inside `_write`'s
/// `BEGIN IMMEDIATE` / `COMMIT` (`sqlite.py:472-482`). Touches nothing else: no
/// card timestamp, no board metadata, no label.
pub fn add_comment(conn: &Connection, card_id: &str, text: &str) -> Result<(), DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match insert_comment(conn, card_id, text) {
        Ok(()) => {
            conn.execute_batch("COMMIT")?;
            Ok(())
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn insert_comment(conn: &Connection, card_id: &str, text: &str) -> Result<(), DbError> {
    let exists = conn
        .query_row(
            "SELECT 1 FROM cards c JOIN boards b ON b.id = c.board_id \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    if !exists {
        // `_ensure_card` (`sqlite.py:633-637`) raises ValueError -> 400.
        return Err(DbError::Value(format!("card {card_id} not found")));
    }
    let now = now_iso();
    conn.execute(
        "INSERT INTO comments \
            (id, card_id, body_text, body_raw, author_kind, author_username, \
             created_at, updated_at) \
         VALUES (?1, ?2, ?3, ?3, 'human', ?4, ?5, ?5)",
        rusqlite::params![new_id(), card_id, text, USER_USERNAME, now],
    )?;
    Ok(())
}

/// `kanban._link` (`kanban.py:736-754`) plus the provider's `add_card_link` /
/// `remove_card_link` (`sqlite.py:1101-1136`) inside `_write`'s `BEGIN IMMEDIATE`
/// / `COMMIT`, then the detail re-read `kanban.card` takes (`kanban.py:462-481`).
///
/// `card_id` is the blocked side and `blocker_id` the card it waits for, like
/// Python's `add_card_link(bid, cid)`. Removal never probes the graph and never
/// reports whether a row went (`sqlite.py:1130-1136`).
pub fn link_card(
    conn: &Connection,
    card_id: &str,
    blocker_id: &str,
    add: bool,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    // `_ID_RE.fullmatch` on both ids is one "unknown card" (`kanban.py:739-740`),
    // checked before the self-link test.
    if !crate::api::valid_card_id(card_id) || !crate::api::valid_card_id(blocker_id) {
        return Err(DbError::Value("unknown card".to_string()));
    }
    if card_id == blocker_id {
        return Err(DbError::Value("self link".to_string()));
    }
    // `_link_task` resolves each side (`kanban.py:743-744`), then the board.
    let blocked_board = link_card_board(conn, card_id)?;
    let blocker_board = link_card_board(conn, blocker_id)?;
    if blocked_board != blocker_board {
        return Err(DbError::Value("cross board".to_string()));
    }
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match write_card_link(conn, blocker_id, card_id, add) {
        Ok(()) => conn.execute_batch("COMMIT")?,
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    }
    card(conn, card_id, attachments_dir)
}

/// The `get_task` lookup behind `_link_task` (`sqlite.py:971-979`): a card the
/// board and list joins cannot resolve is "unknown card".
fn link_card_board(conn: &Connection, card_id: &str) -> Result<String, DbError> {
    conn.query_row(
        "SELECT c.board_id FROM cards c JOIN boards b ON b.id = c.board_id \
         JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
        [card_id],
        |row| row.get(0),
    )
    .optional()?
    .ok_or_else(|| DbError::Value("unknown card".to_string()))
}

/// `add_card_link` (`sqlite.py:1101-1128`): the cycle probe and the insert share
/// the caller's write transaction, so two concurrent adds cannot store a cycle.
/// The probe asks whether the blocked card already (transitively) blocks the
/// blocker, walking `card_links` exactly like Python's recursive CTE.
fn write_card_link(
    conn: &Connection,
    blocker_id: &str,
    blocked_id: &str,
    add: bool,
) -> Result<(), DbError> {
    if !add {
        conn.execute(
            "DELETE FROM card_links WHERE blocker_id = ?1 AND blocked_id = ?2",
            rusqlite::params![blocker_id, blocked_id],
        )?;
        return Ok(());
    }
    let cycle = conn
        .query_row(
            "WITH RECURSIVE blockers(id) AS ( \
                SELECT blocker_id FROM card_links WHERE blocked_id = ?1 \
                UNION \
                SELECT cl.blocker_id FROM card_links cl \
                JOIN blockers ON cl.blocked_id = blockers.id \
             ) SELECT 1 FROM blockers WHERE id = ?2",
            rusqlite::params![blocker_id, blocked_id],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    if cycle {
        return Err(DbError::Value("cycle".to_string()));
    }
    conn.execute(
        "INSERT OR IGNORE INTO card_links(blocker_id, blocked_id, created_at) \
         VALUES (?1, ?2, ?3)",
        rusqlite::params![blocker_id, blocked_id, now_iso()],
    )?;
    Ok(())
}

/// The provider's default `65536`: a move with no drop position
/// (`sqlite.py:2257`) and the first card of an empty list (`sqlite.py:2227`).
const DEFAULT_POSITION: f64 = 65536.0;

/// `move_card` (`sqlite.py:2251-2270`) inside `_write`'s `BEGIN IMMEDIATE` /
/// `COMMIT` (`sqlite.py:472-482`). A card or list that does not resolve, or a
/// list on another board, is a `false` result (still committed, like Python's
/// normal exit from the `with` block), not an error.
pub fn move_card(
    conn: &Connection,
    card_id: &str,
    list_id: &str,
    position: Option<f64>,
) -> Result<bool, DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match update_move(conn, card_id, list_id, position.unwrap_or(DEFAULT_POSITION)) {
        Ok(moved) => {
            conn.execute_batch("COMMIT")?;
            Ok(moved)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn update_move(
    conn: &Connection,
    card_id: &str,
    list_id: &str,
    position: f64,
) -> Result<bool, DbError> {
    let card_board: Option<String> = conn
        .query_row(
            "SELECT board_id FROM cards WHERE id = ?1",
            [card_id],
            |row| row.get(0),
        )
        .optional()?;
    let list_board: Option<String> = conn
        .query_row(
            "SELECT board_id FROM lists WHERE id = ?1",
            [list_id],
            |row| row.get(0),
        )
        .optional()?;
    let (Some(card_board), Some(list_board)) = (card_board, list_board) else {
        return Ok(false);
    };
    if card_board != list_board {
        return Ok(false);
    }
    let changed = conn.execute(
        "UPDATE cards SET list_id = ?, position = ?, updated_at = ? WHERE id = ?",
        rusqlite::params![list_id, position, now_iso(), card_id],
    )?;
    Ok(changed > 0)
}

/// `BuiltinBoard.edit_card` (`sqlite.py:2279-2330`) inside `_write`'s
/// `BEGIN IMMEDIATE` / `COMMIT` (`sqlite.py:472-482`), then the detail re-read
/// `kanban.edit_card` returns (`kanban.py:571-573`).
pub fn edit_card(
    conn: &Connection,
    card_id: &str,
    title: Option<&str>,
    description: Option<&str>,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match update_card(conn, card_id, title, description) {
        Ok(()) => {
            conn.execute_batch("COMMIT")?;
            card(conn, card_id, attachments_dir)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn update_card(
    conn: &Connection,
    card_id: &str,
    title: Option<&str>,
    description: Option<&str>,
) -> Result<(), DbError> {
    let name = match title {
        Some(title) => {
            let name = py_strip(title);
            if name.is_empty() {
                return Err(DbError::Value("card title cannot be empty".to_string()));
            }
            Some(name.to_string())
        }
        None => None,
    };
    let old: Option<Option<String>> = conn
        .query_row(
            "SELECT description FROM cards WHERE id = ?1",
            [card_id],
            |row| row.get(0),
        )
        .optional()?;
    let Some(old) = old else {
        return Err(DbError::Value(format!("card {card_id} not found")));
    };
    let mut fields: Vec<(&str, String)> = Vec::new();
    if let Some(name) = name {
        fields.push(("title", name));
    }
    if let Some(description) = description {
        // `sqlite.py:2306-2313`: every session tag in the new text is dropped,
        // and the footer already on the row is re-attached exactly as written.
        let clean = strip_session_tags(description);
        let value = match trailing_session_tag(old.as_deref().unwrap_or("")) {
            Some((_, tag, _)) if clean.is_empty() => tag,
            Some((_, tag, _)) => format!("{clean}\n\n{tag}"),
            None => clean,
        };
        fields.push(("description", value));
    }
    if fields.is_empty() {
        // `sqlite.py:2314-2315`; unreachable through HTTP (`server.py:1163`).
        return Err(DbError::Value(
            "title or description is required".to_string(),
        ));
    }
    let assignments = fields
        .iter()
        .map(|(column, _)| format!("{column} = ?"))
        .collect::<Vec<_>>()
        .join(", ");
    let mut values: Vec<rusqlite::types::Value> = fields
        .into_iter()
        .map(|(_, value)| rusqlite::types::Value::from(value))
        .collect();
    values.push(now_iso().into());
    values.push(card_id.to_string().into());
    conn.execute(
        &format!("UPDATE cards SET {assignments}, updated_at = ? WHERE id = ?"),
        rusqlite::params_from_iter(values),
    )?;
    Ok(())
}

/// `provider.create_card` (`sqlite.py:2203-2249`) plus the label attach loop of
/// `kanban.create_card` (`kanban.py:508-545`), inside `_write`'s
/// `BEGIN IMMEDIATE` / `COMMIT` (`sqlite.py:472-482`). The returned card is the
/// re-read detail snapshot Python takes after the labels were attached.
pub fn create_card(
    conn: &Connection,
    board_id: &str,
    list_id: &str,
    title: &str,
    description: &str,
    labels: &[(String, String)],
    attachments_dir: &Path,
) -> Result<DetailCard, DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let created = insert_card(conn, board_id, list_id, title, description)
        .and_then(|card_id| attach_labels(conn, board_id, &card_id, labels).map(|()| card_id));
    let card_id = match created {
        Ok(card_id) => {
            conn.execute_batch("COMMIT")?;
            card_id
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    };
    // `kanban.create_card` re-reads the card so the UI sees the labels.
    Ok(card(conn, &card_id, attachments_dir)?.card)
}

fn insert_card(
    conn: &Connection,
    board_id: &str,
    list_id: &str,
    title: &str,
    description: &str,
) -> Result<String, DbError> {
    let target: Option<String> = conn
        .query_row(
            "SELECT board_id FROM lists WHERE id = ?1",
            [list_id],
            |row| row.get(0),
        )
        .optional()?;
    if target.as_deref() != Some(board_id) {
        // `sqlite.py:2218-2219`: an unknown list and a foreign list are one error.
        return Err(DbError::Value(
            "list does not belong to the requested board".to_string(),
        ));
    }
    let (count, max): (i64, Option<f64>) = conn.query_row(
        "SELECT COUNT(*), MAX(position) FROM cards WHERE list_id = ?1",
        [list_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    // `sqlite.py:2220-2227`: an empty list starts at 65536, a used one at MAX+1.
    let position = if count > 0 {
        max.unwrap_or(0.0) + 1.0
    } else {
        DEFAULT_POSITION
    };
    let card_id = new_id();
    let now = now_iso();
    conn.execute(
        "INSERT INTO cards \
            (id, board_id, list_id, title, description, position, created_at, updated_at) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?7)",
        rusqlite::params![
            card_id,
            board_id,
            list_id,
            title,
            description,
            position,
            now
        ],
    )?;
    Ok(card_id)
}

/// `add_label` (`sqlite.py:1246-1291`): reuse the board label matching
/// case-insensitively, else create it a `65536` step past the board's last one,
/// then attach it (idempotently) to the card.
fn attach_labels(
    conn: &Connection,
    board_id: &str,
    card_id: &str,
    labels: &[(String, String)],
) -> Result<(), DbError> {
    for (title, color) in labels {
        let existing: Option<String> = conn
            .query_row(
                "SELECT id FROM labels WHERE board_id = ?1 AND lower(title) = lower(?2)",
                rusqlite::params![board_id, title],
                |row| row.get(0),
            )
            .optional()?;
        let label_id = match existing {
            Some(label_id) => label_id,
            None => {
                let label_id = new_id();
                let max_pos: Option<f64> = conn.query_row(
                    "SELECT MAX(position) FROM labels WHERE board_id = ?1",
                    [board_id],
                    |row| row.get(0),
                )?;
                let position = max_pos.unwrap_or(0.0) + 65536.0;
                let now = now_iso();
                conn.execute(
                    "INSERT INTO labels \
                        (id, board_id, title, color, position, created_at, updated_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
                    rusqlite::params![label_id, board_id, title, color, position, now],
                )?;
                label_id
            }
        };
        conn.execute(
            "INSERT OR IGNORE INTO card_labels(card_id, label_id, created_at) \
             VALUES (?1, ?2, ?3)",
            rusqlite::params![card_id, label_id, now_iso()],
        )?;
    }
    Ok(())
}

/// The provider's `4f7cff` default when an attach carries no color
/// (`kanban.py:704`).
const DEFAULT_LABEL_COLOR: &str = "4f7cff";
const BRIDGE_LABEL_ERROR: &str = "bridge-managed labels cannot be edited from the board";

/// `_BRIDGE_LABEL_RE` (`kanban.py:682-684`): run metadata and audit state the
/// bridge owns, so the board may neither attach, detach, rename nor delete them.
fn is_bridge_label(title: &str) -> bool {
    // shortcut: `re.IGNORECASE` also folds a few exotic Unicode letters that
    // `str.lower` leaves alone (`ſession:`), so those spellings are not caught.
    // Upgrade only if a board ships such a title.
    let lowered = title.to_lowercase();
    lowered.starts_with("model:")
        || lowered.starts_with("session:")
        || lowered.starts_with("access:")
        || lowered.starts_with("audit:")
        || lowered == "audited"
        || lowered == "audit-request"
}

/// `_label_title` (`kanban.py:687-693`): stripped, non-empty, at most 128 code
/// points. The bridge-name rules are separate, like Python's.
fn label_title(raw: &str) -> Result<String, DbError> {
    let title = py_strip(raw);
    if title.is_empty() {
        return Err(DbError::Value("label title is required".to_string()));
    }
    if title.chars().count() > 128 {
        return Err(DbError::Value("label title is too long".to_string()));
    }
    Ok(title.to_string())
}

/// The attach/detach guard (`kanban.py:702,719`): only the bridge's own names.
fn guard_bridge_label(title: &str) -> Result<(), DbError> {
    if is_bridge_label(title) {
        return Err(DbError::Value(BRIDGE_LABEL_ERROR.to_string()));
    }
    Ok(())
}

/// `_guard_label_title` (`kanban.py:782-791`): renaming or deleting a board
/// label may not touch a bridge-managed name, a `repo:` label, or the trigger.
fn guard_label_title(title: &str, trigger_label: &str) -> Result<(), DbError> {
    let current = py_strip(title);
    let lowered = current.to_lowercase();
    if is_bridge_label(current)
        || lowered.starts_with("repo:")
        || lowered == py_strip(trigger_label).to_lowercase()
    {
        return Err(DbError::Value(BRIDGE_LABEL_ERROR.to_string()));
    }
    Ok(())
}

/// `_label_color` (`kanban.py:772-779`): an optional `#` and 3, 4, 6 or 8 hex
/// digits, or empty to clear the color; the stripped text is stored verbatim.
fn label_color(raw: &str) -> Result<String, DbError> {
    let color = py_strip(raw);
    let digits = color.strip_prefix('#').unwrap_or(color);
    if color.is_empty() {
        return Ok(String::new());
    }
    if !matches!(digits.len(), 3 | 4 | 6 | 8) || !digits.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(DbError::Value("invalid label color".to_string()));
    }
    Ok(color.to_string())
}

/// `kanban.add_label` (`kanban.py:696-710`) and the provider's `add_label`
/// (`sqlite.py:1246-1291`) inside `_write`'s `BEGIN IMMEDIATE` / `COMMIT`.
///
/// Only a newly created label and the `card_labels` link get a fresh
/// `created_at`: an attached existing label and the card's own timestamps are
/// untouched. Adding the trigger label is what makes Python enqueue a run
/// (`kanban.py:706-708`); the job queue stays in the Python runner.
pub fn add_label(
    conn: &Connection,
    card_id: &str,
    title: &str,
    color: Option<&str>,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    if !crate::api::valid_card_id(card_id) {
        return Err(DbError::Value("invalid card_id".to_string()));
    }
    let label_title = label_title(title)?;
    guard_bridge_label(&label_title)?;
    // `str(color or "").strip() or "4f7cff"` (`kanban.py:704`): attaching does
    // not validate the board color format.
    let color = py_strip(color.unwrap_or(""));
    let label_color = if color.is_empty() {
        DEFAULT_LABEL_COLOR
    } else {
        color
    };
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match attach_card_label(conn, card_id, &label_title, label_color) {
        Ok(()) => conn.execute_batch("COMMIT")?,
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    }
    card(conn, card_id, attachments_dir)
}

/// The `_ensure_card` + `add_label` body of [`add_label`] (`sqlite.py:633-637`).
fn attach_card_label(
    conn: &Connection,
    card_id: &str,
    title: &str,
    color: &str,
) -> Result<(), DbError> {
    let board_id: Option<String> = conn
        .query_row(
            "SELECT c.board_id FROM cards c JOIN boards b ON b.id = c.board_id \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |row| row.get(0),
        )
        .optional()?;
    let Some(board_id) = board_id else {
        return Err(DbError::Value(format!("card {card_id} not found")));
    };
    attach_labels(
        conn,
        &board_id,
        card_id,
        &[(title.to_string(), color.to_string())],
    )
}

/// `kanban.remove_label` (`kanban.py:713-726`) and the provider's
/// `remove_labels` (`sqlite.py:1324-1336`) inside `_write`'s transaction: the
/// case-insensitively matching labels are detached, the board label rows stay,
/// and no timestamp moves.
pub fn remove_label(
    conn: &Connection,
    card_id: &str,
    title: &str,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    if !crate::api::valid_card_id(card_id) {
        return Err(DbError::Value("invalid card_id".to_string()));
    }
    let label_title = label_title(title)?;
    guard_bridge_label(&label_title)?;
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match detach_card_labels(conn, card_id, &label_title) {
        Ok(()) => conn.execute_batch("COMMIT")?,
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    }
    card(conn, card_id, attachments_dir)
}

fn detach_card_labels(conn: &Connection, card_id: &str, title: &str) -> Result<(), DbError> {
    // `get_task` (`sqlite.py:971-979`) resolves the card before the detach.
    let exists = conn
        .query_row(
            "SELECT 1 FROM cards c JOIN boards b ON b.id = c.board_id \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    if !exists {
        return Err(DbError::Value(format!("card {card_id} not found")));
    }
    let mut stmt = conn.prepare(
        "SELECT lb.id, lb.title FROM card_labels cl JOIN labels lb ON lb.id = cl.label_id \
         WHERE cl.card_id = ?1 ORDER BY lb.position, lb.id",
    )?;
    let rows = stmt
        .query_map([card_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, Option<String>>(1)?.unwrap_or_default(),
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);
    let wanted = title.to_lowercase();
    for (label_id, label_title) in rows {
        if py_strip(&label_title).to_lowercase() != wanted {
            continue;
        }
        conn.execute(
            "DELETE FROM card_labels WHERE card_id = ?1 AND label_id = ?2",
            rusqlite::params![card_id, label_id],
        )?;
    }
    Ok(())
}

/// `kanban.edit_label` (`kanban.py:807-826`) and the provider's `edit_label`
/// (`sqlite.py:1351-1386`) inside `_write`'s transaction.
///
/// Order matters: the row is resolved first (404), then the new title/color are
/// validated, then the bridge guards run, then a rename may not collide with
/// another label. `updated_at` is bumped on every accepted edit.
pub fn edit_label(
    conn: &Connection,
    label_id: &str,
    title: Option<&str>,
    color: Option<&str>,
    trigger_label: &str,
) -> Result<Label, DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match update_label(conn, label_id, title, color, trigger_label) {
        Ok(label) => {
            conn.execute_batch("COMMIT")?;
            Ok(label)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn update_label(
    conn: &Connection,
    label_id: &str,
    title: Option<&str>,
    color: Option<&str>,
    trigger_label: &str,
) -> Result<Label, DbError> {
    let current: Option<(String, String)> = conn
        .query_row(
            "SELECT board_id, title FROM labels WHERE id = ?1",
            [label_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                ))
            },
        )
        .optional()?;
    // `kanban.label` (`kanban.py:802-804`) raises the KeyError that becomes 404.
    let Some((board_id, current_title)) = current else {
        return Err(DbError::Key(format!("label {label_id} not found")));
    };
    let mut fields: Vec<(&str, String)> = Vec::new();
    if let Some(title) = title {
        fields.push(("title", label_title(title)?));
    }
    if let Some(color) = color {
        fields.push(("color", label_color(color)?));
    }
    if fields.is_empty() {
        // `kanban.py:818-819`; unreachable through HTTP (`server.py:1200-1201`).
        return Err(DbError::Value("title or color is required".to_string()));
    }
    guard_label_title(&current_title, trigger_label)?;
    // A rename must not mint a bridge-managed name the bridge would trust later.
    if let Some((_, new_title)) = fields.iter().find(|(name, _)| *name == "title") {
        guard_label_title(new_title, trigger_label)?;
        // Case-only renames are legal; any other collision hits
        // `idx_labels_board_title`, so it is reported as a clear ValueError.
        if new_title.to_lowercase() != py_strip(&current_title).to_lowercase() {
            let clash = conn
                .query_row(
                    "SELECT 1 FROM labels WHERE board_id = ?1 AND id != ?2 \
                     AND lower(trim(title)) = ?3",
                    rusqlite::params![board_id, label_id, new_title.to_lowercase()],
                    |_| Ok(()),
                )
                .optional()?
                .is_some();
            if clash {
                return Err(DbError::Value(
                    "a label with that name already exists".to_string(),
                ));
            }
        }
    }
    let assignments = fields
        .iter()
        .map(|(name, _)| format!("{name} = ?"))
        .collect::<Vec<_>>()
        .join(", ");
    let mut values: Vec<rusqlite::types::Value> = fields
        .into_iter()
        .map(|(_, value)| rusqlite::types::Value::from(value))
        .collect();
    values.push(now_iso().into());
    values.push(label_id.to_string().into());
    conn.execute(
        &format!("UPDATE labels SET {assignments}, updated_at = ? WHERE id = ?"),
        rusqlite::params_from_iter(values),
    )?;
    label_row(conn, label_id)
}

/// `kanban.delete_label` (`kanban.py:829-836`) and the provider's `delete_label`
/// (`sqlite.py:1388-1399`) inside `_write`'s transaction.
pub fn delete_label(conn: &Connection, label_id: &str, trigger_label: &str) -> Result<(), DbError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match delete_label_row(conn, label_id, trigger_label) {
        Ok(()) => {
            conn.execute_batch("COMMIT")?;
            Ok(())
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn delete_label_row(conn: &Connection, label_id: &str, trigger_label: &str) -> Result<(), DbError> {
    let title: Option<Option<String>> = conn
        .query_row(
            "SELECT title FROM labels WHERE id = ?1",
            [label_id],
            |row| row.get(0),
        )
        .optional()?;
    let Some(title) = title else {
        return Err(DbError::Key(format!("label {label_id} not found")));
    };
    guard_label_title(&title.unwrap_or_default(), trigger_label)?;
    // The schema cascades, but detaching explicitly mirrors the provider.
    conn.execute("DELETE FROM card_labels WHERE label_id = ?1", [label_id])?;
    conn.execute("DELETE FROM labels WHERE id = ?1", [label_id])?;
    Ok(())
}

/// The provider's `label` row (`sqlite.py:1338-1349`) as the API returns it.
fn label_row(conn: &Connection, label_id: &str) -> Result<Label, DbError> {
    conn.query_row(
        "SELECT id, title, color FROM labels WHERE id = ?1",
        [label_id],
        |row| {
            Ok(Label {
                id: row.get(0)?,
                title: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                color: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
            })
        },
    )
    .optional()?
    .ok_or_else(|| DbError::Key(format!("label {label_id} not found")))
}

/// `_new_id` (`sqlite.py:98-116`): a 19-digit monotonic id from `time_ns`.
fn new_id() -> String {
    static LAST_ID: Mutex<u128> = Mutex::new(0);

    let mut last = LAST_ID.lock().unwrap_or_else(|err| err.into_inner());
    let mut value = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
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

/// `_now` (`sqlite.py:109-110`): UTC ISO-8601, seconds precision, `Z` suffix.
fn now_iso() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs())
        .unwrap_or(0);
    let (year, month, day) = civil_from_days((secs / 86_400) as i64);
    let rem = secs % 86_400;
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

/// Howard Hinnant's `civil_from_days` (days since 1970-01-01 -> y/m/d).
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (yoe as i64 + era * 400 + i64::from(month <= 2), month, day)
}

pub fn boards(conn: &Connection, public_url: &str) -> Result<Vec<BoardSummary>, DbError> {
    let mut stmt = conn.prepare("SELECT id, name FROM boards ORDER BY position, id")?;
    let rows = stmt
        .query_map([], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut out = Vec::with_capacity(rows.len());
    for (id, name) in rows {
        let columns = list_names(conn, &id)?;
        let card_count = card_count(conn, &id)?;
        out.push(BoardSummary {
            url: board_url(public_url, &id),
            id,
            name: name.unwrap_or_default(),
            columns,
            card_count,
        });
    }
    Ok(out)
}

pub fn board(
    conn: &Connection,
    board_id: &str,
    trigger_label: &str,
    build_id: &str,
) -> Result<BoardSnapshot, DbError> {
    let head = conn
        .query_row(
            "SELECT id, name FROM boards WHERE id = ?1",
            [board_id],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?)),
        )
        .optional()?;
    let Some((id, name)) = head else {
        return Err(DbError::Value(format!("board {board_id} not found")));
    };
    let bid = id.as_str();

    let mut stmt = conn.prepare(&format!(
        "SELECT l.id, l.name, l.type FROM lists l \
         WHERE l.board_id = ?1 AND l.type IN ('active', 'closed') \
           AND NOT ({RETIRED_LISTS}) ORDER BY l.position, l.id"
    ))?;
    let columns = stmt
        .query_map([bid], |row| {
            Ok(Column {
                id: row.get(0)?,
                name: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                list_type: row
                    .get::<_, Option<String>>(2)?
                    .unwrap_or_else(|| "active".to_string()),
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut stmt = conn.prepare(
        "SELECT id, title, color FROM labels WHERE board_id = ?1 \
         ORDER BY lower(title), id",
    )?;
    let labels = stmt
        .query_map([bid], |row| {
            Ok(Label {
                id: row.get(0)?,
                title: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                color: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut stmt = conn.prepare(&format!(
        "SELECT c.id, c.title, c.description, c.list_id, l.name, l.type, c.position \
         FROM cards c JOIN boards b ON b.id = c.board_id JOIN lists l ON l.id = c.list_id \
         WHERE c.board_id = ?1 AND l.type IN ('active', 'closed') \
           AND NOT ({RETIRED_LISTS}) \
         ORDER BY l.position, l.id, c.position, c.id"
    ))?;
    let rows = stmt
        .query_map([bid], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, Option<String>>(1)?,
                row.get::<_, Option<String>>(2)?,
                row.get::<_, String>(3)?,
                row.get::<_, Option<String>>(4)?,
                row.get::<_, Option<String>>(5)?,
                row.get::<_, f64>(6)?,
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut labels_by_card = card_labels(conn, bid)?;
    let mut counts = comment_counts(conn, bid)?;
    let mut link_maps = link_maps(conn, bid)?;

    let mut cards = Vec::with_capacity(rows.len());
    for (id, title, description, list_id, list_name, list_type, position) in rows {
        let core = card_core(
            id.clone(),
            title,
            description,
            list_id,
            list_name,
            list_type,
            position,
            labels_by_card.remove(&id).unwrap_or_default(),
            counts.remove(&id).unwrap_or(0),
        );
        cards.push(SnapshotCard {
            core,
            blocked_by: link_maps.blocked_by.remove(&id).unwrap_or_default(),
            blocks: link_maps.blocks.remove(&id).unwrap_or_default(),
            // Live run state is not ported in Phase 1a (`kanban.py:156`).
            active: None,
        });
    }

    Ok(BoardSnapshot {
        id,
        name: name.unwrap_or_default(),
        columns,
        labels,
        cards,
        trigger_label: trigger_label.to_string(),
        build_id: build_id.to_string(),
    })
}

pub fn card(
    conn: &Connection,
    card_id: &str,
    attachments_dir: &Path,
) -> Result<CardDetail, DbError> {
    let row = conn
        .query_row(
            "SELECT c.id, c.title, c.description, c.list_id, l.name, l.type, c.position, \
                    c.board_id \
             FROM cards c JOIN boards b ON b.id = c.board_id \
             JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
            [card_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, Option<String>>(1)?,
                    row.get::<_, Option<String>>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, Option<String>>(4)?,
                    row.get::<_, Option<String>>(5)?,
                    row.get::<_, f64>(6)?,
                    row.get::<_, String>(7)?,
                ))
            },
        )
        .optional()?;
    let Some((id, title, description, list_id, list_name, list_type, position, board_id)) = row
    else {
        return Err(DbError::Value(format!("card {card_id} not found")));
    };

    let comment_count: i64 = conn.query_row(
        "SELECT COUNT(*) FROM comments WHERE card_id = ?1",
        [card_id],
        |row| row.get(0),
    )?;
    let core = card_core(
        id.clone(),
        title,
        description,
        list_id,
        list_name,
        list_type,
        position,
        label_dicts(conn, card_id)?,
        comment_count,
    );
    let body_html = markdown_to_html(&core.description);

    let mut stmt = conn.prepare(
        "SELECT id, body_text, author_kind, author_username, created_at FROM comments \
         WHERE card_id = ?1 ORDER BY created_at, seq",
    )?;
    let comments = stmt
        .query_map([card_id], |row| {
            let body_text = row.get::<_, Option<String>>(1)?.unwrap_or_default();
            let is_bot = row
                .get::<_, Option<String>>(2)?
                .unwrap_or_default()
                .eq_ignore_ascii_case("bot");
            let author = row.get::<_, Option<String>>(3)?.unwrap_or_default();
            Ok(Comment {
                id: row.get(0)?,
                is_self: if author.is_empty() {
                    None
                } else {
                    Some(!is_bot)
                },
                author,
                is_bot,
                body_html: markdown_to_html(body_text.trim()),
                body_text: body_text.trim().to_string(),
                created_at: row.get::<_, Option<String>>(4)?.unwrap_or_default(),
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut stmt =
        conn.prepare("SELECT id, name FROM checklists WHERE card_id = ?1 ORDER BY position, id")?;
    let checklist_rows = stmt
        .query_map([card_id], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);
    let mut checklists = Vec::with_capacity(checklist_rows.len());
    for (checklist_id, name) in checklist_rows {
        let mut stmt = conn.prepare(
            "SELECT id, text, done FROM checklist_items WHERE checklist_id = ?1 \
             ORDER BY position, id",
        )?;
        let items = stmt
            .query_map([&checklist_id], |row| {
                Ok(ChecklistItem {
                    id: row.get(0)?,
                    text: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                    done: row.get::<_, i64>(2)? != 0,
                })
            })?
            .collect::<Result<Vec<_>, _>>()?;
        checklists.push(Checklist {
            name: name.unwrap_or_default(),
            items,
        });
    }

    let mut stmt = conn.prepare(
        "SELECT id, name, mime_type, size_bytes, storage_path FROM attachments \
         WHERE card_id = ?1 ORDER BY created_at, id",
    )?;
    let attachments = stmt
        .query_map([card_id], |row| {
            let id = row.get::<_, String>(0)?;
            let name = row.get::<_, Option<String>>(1)?.unwrap_or_default();
            let stored = row.get::<_, Option<String>>(2)?.unwrap_or_default();
            let storage_path = row.get::<_, Option<String>>(4)?.unwrap_or_default();
            Ok(Attachment {
                is_image: attachment_is_image(&name, &stored, &storage_path, attachments_dir),
                url: format!("/api/kanban/attachment?id={id}"),
                id,
                name,
                size_bytes: row.get::<_, i64>(3)?,
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(stmt);

    let mut link_maps = link_maps(conn, &board_id)?;
    let blocked_by = link_maps.blocked_by.remove(&id).unwrap_or_default();
    let blocks = link_maps.blocks.remove(&id).unwrap_or_default();

    let runs = match core.session_id.clone() {
        Some(session_id) => vec![SessionRun {
            session_id,
            kind: "session",
            status: "attached",
            active: false,
        }],
        None => Vec::new(),
    };

    Ok(CardDetail {
        card: DetailCard {
            core,
            body_html,
            comments,
            checklists,
            attachments,
            blocked_by,
            blocks,
            // Live run state and the run journal are not ported in Phase 1a.
            active: None,
            last_run_status: None,
        },
        runs,
        workspace: None,
    })
}

fn list_names(conn: &Connection, board_id: &str) -> Result<Vec<String>, DbError> {
    let mut stmt = conn.prepare(&format!(
        "SELECT l.name FROM lists l WHERE l.board_id = ?1 AND l.type IN ('active', 'closed') \
           AND NOT ({RETIRED_LISTS}) ORDER BY l.position, l.id"
    ))?;
    let rows = stmt
        .query_map([board_id], |row| row.get::<_, Option<String>>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(rows
        .into_iter()
        .map(|name| name.unwrap_or_default())
        .collect())
}

fn card_count(conn: &Connection, board_id: &str) -> Result<i64, DbError> {
    let sql = format!(
        "SELECT COUNT(*) FROM cards c JOIN lists l ON l.id = c.list_id \
         WHERE c.board_id = ?1 AND l.type IN ('active', 'closed') \
           AND NOT ({RETIRED_LISTS})"
    );
    Ok(conn.query_row(&sql, [board_id], |row| row.get(0))?)
}

fn label_dicts(conn: &Connection, card_id: &str) -> Result<Vec<Label>, DbError> {
    let mut stmt = conn.prepare(
        "SELECT lb.id, lb.title, lb.color FROM card_labels cl \
         JOIN labels lb ON lb.id = cl.label_id WHERE cl.card_id = ?1 \
         ORDER BY lb.position, lb.id",
    )?;
    let labels = stmt
        .query_map([card_id], |row| {
            Ok(Label {
                id: row.get(0)?,
                title: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                color: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(labels)
}

fn card_labels(conn: &Connection, board_id: &str) -> Result<HashMap<String, Vec<Label>>, DbError> {
    let mut stmt = conn.prepare(
        "SELECT cl.card_id, lb.id, lb.title, lb.color FROM card_labels cl \
         JOIN labels lb ON lb.id = cl.label_id JOIN cards c ON c.id = cl.card_id \
         WHERE c.board_id = ?1 ORDER BY cl.card_id, lb.position, lb.id",
    )?;
    let mut out: HashMap<String, Vec<Label>> = HashMap::new();
    let rows = stmt.query_map([board_id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            Label {
                id: row.get(1)?,
                title: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
                color: row.get::<_, Option<String>>(3)?.unwrap_or_default(),
            },
        ))
    })?;
    for row in rows {
        let (card_id, label) = row?;
        out.entry(card_id).or_default().push(label);
    }
    Ok(out)
}

fn comment_counts(conn: &Connection, board_id: &str) -> Result<HashMap<String, i64>, DbError> {
    let mut stmt = conn.prepare(
        "SELECT cm.card_id, COUNT(*) FROM comments cm JOIN cards c ON c.id = cm.card_id \
         WHERE c.board_id = ?1 GROUP BY cm.card_id",
    )?;
    let rows = stmt.query_map([board_id], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?))
    })?;
    let mut out = HashMap::new();
    for row in rows {
        let (card_id, count) = row?;
        out.insert(card_id, count);
    }
    Ok(out)
}

#[derive(Default)]
struct LinkMaps {
    blocked_by: HashMap<String, Vec<LinkRef>>,
    blocks: HashMap<String, Vec<LinkRef>>,
}

fn link_maps(conn: &Connection, board_id: &str) -> Result<LinkMaps, DbError> {
    let mut stmt = conn.prepare(
        "SELECT cl.blocker_id, cl.blocked_id, b.title, bl.name, bl.type, d.title, dl.name, dl.type \
         FROM card_links cl JOIN cards b ON b.id = cl.blocker_id \
         JOIN lists bl ON bl.id = b.list_id JOIN cards d ON d.id = cl.blocked_id \
         JOIN lists dl ON dl.id = d.list_id \
         WHERE b.board_id = ?1 AND d.board_id = ?1 \
         ORDER BY cl.created_at, cl.blocker_id, cl.blocked_id",
    )?;
    let mut maps = LinkMaps::default();
    let rows = stmt.query_map([board_id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, String>(1)?,
            LinkRef {
                id: row.get(0)?,
                title: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
                list_name: row.get::<_, Option<String>>(3)?.unwrap_or_default(),
                done: link_done(
                    row.get::<_, Option<String>>(3)?.as_deref(),
                    row.get::<_, Option<String>>(4)?.as_deref(),
                ),
            },
            LinkRef {
                id: row.get(1)?,
                title: row.get::<_, Option<String>>(5)?.unwrap_or_default(),
                list_name: row.get::<_, Option<String>>(6)?.unwrap_or_default(),
                done: link_done(
                    row.get::<_, Option<String>>(6)?.as_deref(),
                    row.get::<_, Option<String>>(7)?.as_deref(),
                ),
            },
        ))
    })?;
    for row in rows {
        let (blocker_id, blocked_id, blocker, blocked) = row?;
        maps.blocked_by.entry(blocked_id).or_default().push(blocker);
        maps.blocks.entry(blocker_id).or_default().push(blocked);
    }
    Ok(maps)
}

fn link_done(list_name: Option<&str>, list_type: Option<&str>) -> bool {
    list_name
        .map(|name| name.trim().to_lowercase() == "done")
        .unwrap_or(false)
        || list_type == Some("closed")
}

#[allow(clippy::too_many_arguments)]
fn card_core(
    id: String,
    title: Option<String>,
    description: Option<String>,
    list_id: String,
    list_name: Option<String>,
    list_type: Option<String>,
    position: f64,
    labels: Vec<Label>,
    comment_count: i64,
) -> CardCore {
    let (description, session_id) = split_session(description.as_deref().unwrap_or(""));
    let list_name = list_name.unwrap_or_default().trim().to_string();
    let done = list_name.to_lowercase() == "done" || list_type.as_deref() == Some("closed");
    let index: String = id
        .chars()
        .rev()
        .take(4)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .collect();
    CardCore {
        has_session: session_id.is_some(),
        session_id,
        id,
        title: title.unwrap_or_default(),
        description,
        comment_count,
        list_id,
        list_name,
        position,
        index,
        done,
        labels,
    }
}

/// Split the trailing `<!-- <provider>-session:<id> -->` footer
/// (`sqlite.py:86-96,216-221`).
fn split_session(raw: &str) -> (String, Option<String>) {
    match parse_session_footer(raw) {
        Some((description, session_id)) => (description, Some(session_id)),
        None => (py_strip(raw).to_string(), None),
    }
}

fn parse_session_footer(raw: &str) -> Option<(String, String)> {
    let (description, _tag, session) = trailing_session_tag(raw)?;
    Some((description, session))
}

/// The trailing footer of `SESSION_TAG_RE` (`sqlite.py:86-88`) as
/// `(description before it, the tag text, its session id)`.
fn trailing_session_tag(raw: &str) -> Option<(String, String, String)> {
    let trimmed = py_rstrip(raw);
    let body = trimmed.strip_suffix("-->")?;
    let start = body.rfind("<!--")?;
    let inner = py_strip(&body[start + 4..]);
    let (provider, session) = inner.split_once("-session:")?;
    let provider_ok = provider.len() <= 32
        && provider.starts_with(|c: char| c.is_ascii_alphabetic())
        && provider
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-');
    let session = py_strip(session);
    let session_ok = !session.is_empty()
        && session
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'));
    if !provider_ok || !session_ok {
        return None;
    }
    Some((
        py_rstrip(&raw[..start]).to_string(),
        raw[start..trimmed.len()].to_string(),
        session.to_string(),
    ))
}

/// `_strip_session_tags` (`sqlite.py:224-225`): every session tag removed, then
/// the result right-stripped.
fn strip_session_tags(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(start) = rest.find("<!--") {
        out.push_str(&rest[..start]);
        match session_tag_at(&rest[start..]) {
            Some(length) => rest = &rest[start + length..],
            None => {
                out.push_str("<!--");
                rest = &rest[start + 4..];
            }
        }
    }
    out.push_str(rest);
    py_rstrip(&out).to_string()
}

/// Match length of `SESSION_TAG_ANYWHERE_RE` (`sqlite.py:89-91`) at `raw`:
/// `<!--\s*[A-Za-z][A-Za-z0-9_-]{0,31}-session:[A-Za-z0-9._-]+\s*-->`.
fn session_tag_at(raw: &str) -> Option<usize> {
    let rest = raw.strip_prefix("<!--")?;
    let mut index = raw.len() - rest.len() + skip_space(rest);
    let provider = class_run(&raw[index..], |ch| {
        ch.is_ascii_alphanumeric() || ch == '_' || ch == '-'
    });
    if provider == 0
        || !raw[index..]
            .chars()
            .next()
            .is_some_and(|ch| ch.is_ascii_alphabetic())
    {
        return None;
    }
    // `-` is a provider char, so the name may end inside the run: try the
    // longest the `{0,31}` budget allows, then backtrack like the regex.
    let mut split = None;
    for length in (1..=provider.min(32)).rev() {
        if raw[index + length..].starts_with("-session:") {
            split = Some(length);
            break;
        }
    }
    index += split? + "-session:".len();
    let session = class_run(&raw[index..], |ch| {
        ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-')
    });
    if session == 0 {
        return None;
    }
    // The session class also matches the footer's own dashes, so shorten it
    // until `\s*-->` fits (session chars are ASCII, so one byte per step).
    let mut end = index + session;
    while end > index {
        let gap = skip_space(&raw[end..]);
        if raw[end + gap..].starts_with("-->") {
            return Some(end + gap + 3);
        }
        end -= 1;
    }
    None
}

/// Python's `\s` for a `str` pattern: Unicode whitespace plus the separator
/// controls `char::is_whitespace` leaves out.
fn is_py_space(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\u{1c}'..='\u{1f}')
}

/// `str.strip()`: Python's `str.isspace()` takes U+001C–U+001F as whitespace,
/// `char::is_whitespace` keeps them as text.
pub(crate) fn py_strip(text: &str) -> &str {
    text.trim_matches(is_py_space)
}

/// `str.rstrip()`, for the description rstrip (`sqlite.py:224-225,2306-2313`).
pub(crate) fn py_rstrip(text: &str) -> &str {
    text.trim_end_matches(is_py_space)
}

/// Byte length of the leading run of `text` whose chars `allowed` accepts.
fn class_run(text: &str, allowed: impl Fn(char) -> bool) -> usize {
    text.char_indices()
        .find(|(_, ch)| !allowed(*ch))
        .map_or(text.len(), |(index, _)| index)
}

fn skip_space(text: &str) -> usize {
    class_run(text, is_py_space)
}

fn attachment_is_image(
    name: &str,
    stored: &str,
    storage_path: &str,
    attachments_dir: &Path,
) -> bool {
    let stored = stored.trim();
    if !is_generic_mime(stored) {
        return is_inline_image(stored);
    }
    let path = attachment_path(storage_path, attachments_dir);
    if let Some(mime) = sniff_image_mime(&path) {
        return is_inline_image(mime);
    }
    match guess_image_mime(name) {
        Some(mime) => is_inline_image(mime),
        None => false,
    }
}

fn attachment_path(storage_path: &str, attachments_dir: &Path) -> PathBuf {
    let path = PathBuf::from(storage_path);
    if path.is_absolute() {
        path
    } else {
        attachments_dir.join(path)
    }
}

fn sniff_image_mime(path: &Path) -> Option<&'static str> {
    let mut head = [0u8; 32];
    let mut file = std::fs::File::open(path).ok()?;
    let read = file.read(&mut head).ok()?;
    let data = &head[..read];
    if data.starts_with(b"\x89PNG\r\n\x1a\n") {
        return Some("image/png");
    }
    if data.starts_with(b"\xff\xd8\xff") {
        return Some("image/jpeg");
    }
    if data.starts_with(b"GIF87a") || data.starts_with(b"GIF89a") {
        return Some("image/gif");
    }
    if data.len() >= 12 && &data[..4] == b"RIFF" && &data[8..12] == b"WEBP" {
        return Some("image/webp");
    }
    if data.len() >= 12
        && &data[4..8] == b"ftyp"
        && (&data[8..12] == b"avif" || &data[8..12] == b"avis")
    {
        return Some("image/avif");
    }
    None
}

/// Only the inline-image suffixes matter for `is_image` (`sqlite.py:126-128`).
fn guess_image_mime(name: &str) -> Option<&'static str> {
    let extension = Path::new(name)
        .extension()
        .and_then(|value| value.to_str())?
        .to_ascii_lowercase();
    match extension.as_str() {
        "png" => Some("image/png"),
        "jpg" | "jpeg" => Some("image/jpeg"),
        "gif" => Some("image/gif"),
        "webp" => Some("image/webp"),
        "avif" => Some("image/avif"),
        _ => None,
    }
}

fn is_generic_mime(mime: &str) -> bool {
    let base = mime.to_lowercase();
    let base = base.split(';').next().unwrap_or("").trim();
    base.is_empty() || base == "application/octet-stream"
}

fn is_inline_image(mime: &str) -> bool {
    let lowered = mime.to_lowercase();
    let base = lowered.split(';').next().unwrap_or("").trim();
    INLINE_IMAGES.contains(&base)
}

/// Mirrors `BuiltinBoard._board_url` (`sqlite.py:493-498`): `public_url` is already
/// `rstrip("/")`-ed by the provider (`sqlite.py:370`).
fn board_url(public_url: &str, board_id: &str) -> String {
    let trimmed = public_url.trim_end_matches('/');
    let base = trimmed.strip_suffix("/kanban").unwrap_or(trimmed);
    if base.is_empty() {
        format!("/kanban#board={board_id}")
    } else {
        format!("{base}/kanban#board={board_id}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn session_footer_is_split_like_the_provider() {
        assert_eq!(
            split_session("body\n\n<!-- opencode-session:ses_abc-1 -->  "),
            ("body".to_string(), Some("ses_abc-1".to_string()))
        );
        assert_eq!(
            split_session("plain text  "),
            ("plain text".to_string(), None)
        );
        assert_eq!(
            split_session("body <!-- bad provider!:x -->"),
            ("body <!-- bad provider!:x -->".to_string(), None)
        );
    }

    /// `_strip_session_tags` (`sqlite.py:224-225`) and the tag `edit_card`
    /// re-attaches (`sqlite.py:2306-2313`), against the same inputs Python's
    /// `SESSION_TAG_ANYWHERE_RE` / `SESSION_TAG_RE` see.
    #[test]
    fn session_tags_strip_and_reattach_like_the_provider() {
        assert_eq!(
            strip_session_tags("body <!-- opencode-session:ses_abc -->  "),
            "body"
        );
        assert_eq!(strip_session_tags("a<!--opencode-session:ses_1-->b"), "ab");
        assert_eq!(
            strip_session_tags("two <!--a-session:x--><!--b-session:y--> tags  "),
            "two  tags"
        );
        // Not tags: a provider name must start with a letter and a session id
        // may not contain spaces.
        for text in [
            "body <!-- 1bad-session:x -->",
            "body <!-- opencode-session:bad id -->",
            "body <!-- opencode-session: -->",
            "body <!-- opencode-session:ok",
        ] {
            assert_eq!(strip_session_tags(text), text.trim_end(), "{text:?}");
        }
        assert_eq!(
            trailing_session_tag("Body\n\n<!--opencode-session:ses_abc-->"),
            Some((
                "Body".to_string(),
                "<!--opencode-session:ses_abc-->".to_string(),
                "ses_abc".to_string(),
            ))
        );
        // `-` belongs to the session class too, so the regex backtracks to
        // leave the closing `-->` for the pattern.
        assert_eq!(
            trailing_session_tag("<!--x-session:ses-->"),
            Some((
                String::new(),
                "<!--x-session:ses-->".to_string(),
                "ses".to_string(),
            ))
        );
        assert_eq!(trailing_session_tag("body <!--x-session:ses--> tail"), None);
    }

    #[test]
    fn python_strip_treats_the_separator_controls_as_whitespace() {
        // `str.isspace()` takes U+001C–U+001F; `char::is_whitespace` does not.
        for sep in ['\u{1c}', '\u{1d}', '\u{1e}', '\u{1f}'] {
            assert_eq!(py_strip(&format!("{sep}body{sep}")), "body", "{sep:?}");
            assert_eq!(py_rstrip(&format!("body{sep}")), "body", "{sep:?}");
        }
        // Not whitespace to Python either, so it stays part of the text.
        assert_eq!(py_strip("\u{1b}body"), "\u{1b}body");
        assert_eq!(strip_session_tags("body\u{1c}"), "body");
        assert_eq!(
            split_session("body\u{1c}\n\n<!--x-session:ses_1-->\u{1c}"),
            ("body".to_string(), Some("ses_1".to_string()))
        );
    }

    #[test]
    fn board_url_matches_provider_shape() {
        assert_eq!(board_url("", "b1"), "/kanban#board=b1");
        assert_eq!(
            board_url("http://localhost:8787", "b1"),
            "http://localhost:8787/kanban#board=b1"
        );
        assert_eq!(
            board_url("http://localhost:8787/kanban", "b1"),
            "http://localhost:8787/kanban#board=b1"
        );
        // The provider rstrip("/")s `public_url`, so trailing slashes never double up.
        assert_eq!(
            board_url("http://localhost:8787/", "b1"),
            "http://localhost:8787/kanban#board=b1"
        );
        assert_eq!(board_url("/", "b1"), "/kanban#board=b1");
    }

    #[test]
    fn comment_ids_and_timestamps_use_the_provider_format() {
        let first = new_id();
        let second = new_id();
        assert_eq!(first.len(), 19, "19-digit numeric id");
        assert!(first.chars().all(|c| c.is_ascii_digit()));
        assert!(second > first, "ids must increase monotonically");

        let now = now_iso();
        assert_eq!(now.len(), 20, "seconds precision plus Z: {now}");
        assert!(now.ends_with('Z'), "{now}");
        assert_eq!(now.as_bytes()[10], b'T', "{now}");
    }

    #[test]
    fn civil_from_days_matches_known_dates() {
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(civil_from_days(19_723), (2024, 1, 1));
        assert_eq!(civil_from_days(11_016), (2000, 2, 29));
        assert_eq!(civil_from_days(20_801), (2026, 12, 14));
    }
}
