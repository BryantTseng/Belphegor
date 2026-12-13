//! Read-only board queries.
//!
//! SQL mirrors `providers/sqlite.py` (`list_boards`, `board_snapshot`,
//! `card_detail`) so the same SQLite file serves both backends. Nothing here
//! writes: connections are opened `SQLITE_OPEN_READ_ONLY`.

use std::collections::HashMap;
use std::io::Read;
use std::path::{Path, PathBuf};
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
    Db(rusqlite::Error),
}

impl From<rusqlite::Error> for DbError {
    fn from(err: rusqlite::Error) -> Self {
        DbError::Db(err)
    }
}

pub fn open(path: &Path) -> rusqlite::Result<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_millis(5000))?;
    Ok(conn)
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
        None => (raw.trim().to_string(), None),
    }
}

fn parse_session_footer(raw: &str) -> Option<(String, String)> {
    let body = raw.trim_end().strip_suffix("-->")?;
    let start = body.rfind("<!--")?;
    let inner = body[start + 4..].trim();
    let (provider, session) = inner.split_once("-session:")?;
    let provider_ok = provider.len() <= 32
        && provider.starts_with(|c: char| c.is_ascii_alphabetic())
        && provider
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-');
    let session = session.trim();
    let session_ok = !session.is_empty()
        && session
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'));
    if !provider_ok || !session_ok {
        return None;
    }
    Some((raw[..start].trim_end().to_string(), session.to_string()))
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
}
