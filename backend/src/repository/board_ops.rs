//! Write-side board operations for the runner.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use rusqlite::{Connection, OptionalExtension};

use crate::config::Config;
use crate::repository::db;

/// Placeholder description while a run or audit is working.
pub const PH_WORKING: &str = "⏳ _Working on it…_";
pub const PH_AUDIT: &str = "⏳ **🔍 Audit**: _reviewing…_";

/// Placeholder description while a run or audit is queued.
pub fn queued_text(kind: &str, max_concurrent: i64) -> String {
    if kind == "audit" {
        format!("⏳ _Queued for audit: waiting for a free slot ({max_concurrent} runs at a time)…_")
    } else {
        format!("⏳ _Queued: waiting for a free slot ({max_concurrent} runs at a time)…_")
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Label {
    pub id: String,
    pub title: String,
    pub color: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Comment {
    pub id: String,
    pub body_text: String,
    pub is_bot: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Task {
    pub id: String,
    pub title: String,
    pub description: String,
    pub board_id: String,
    pub board_name: String,
    pub list_id: String,
    pub list_name: String,
    pub done: bool,
    pub labels: Vec<Label>,
    pub session_id: Option<String>,
    pub comments: Vec<Comment>,
}

#[derive(Debug, Clone)]
pub struct Board {
    pub db_path: PathBuf,
    pub trigger_label: String,
    pub bot_username: String,
    pub public_url: String,
}

impl Board {
    pub fn new(config: &Config) -> Self {
        Self {
            db_path: config.db_path.clone(),
            trigger_label: config.trigger_label.clone(),
            bot_username: "belphegor".to_string(),
            public_url: config.public_url.clone(),
        }
    }

    fn with_write<T>(&self, f: impl FnOnce(&Connection) -> Result<T, String>) -> Result<T, String> {
        let conn = db::open_rw(&self.db_path).map_err(|err| err.to_string())?;
        conn.execute_batch("BEGIN IMMEDIATE")
            .map_err(|err| err.to_string())?;
        match f(&conn) {
            Ok(value) => {
                conn.execute_batch("COMMIT")
                    .map_err(|err| err.to_string())?;
                db::secure_db_files(&self.db_path);
                Ok(value)
            }
            Err(err) => {
                let _ = conn.execute_batch("ROLLBACK");
                Err(err)
            }
        }
    }

    pub fn load_task(&self, card_id: &str) -> Result<Task, String> {
        let tid = db::trim_whitespace(card_id);
        if !valid_id(tid) {
            return Err("invalid task id".to_string());
        }
        let conn = db::open(&self.db_path).map_err(|err| err.to_string())?;
        let row = conn
            .query_row(
                "SELECT c.title, c.description, c.board_id, b.name, c.list_id, \
                        l.name, l.type \
                 FROM cards c JOIN boards b ON b.id = c.board_id \
                 JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
                [tid],
                |row| {
                    Ok((
                        row.get::<_, Option<String>>(0)?,
                        row.get::<_, Option<String>>(1)?,
                        row.get::<_, String>(2)?,
                        row.get::<_, Option<String>>(3)?,
                        row.get::<_, String>(4)?,
                        row.get::<_, Option<String>>(5)?,
                        row.get::<_, Option<String>>(6)?,
                    ))
                },
            )
            .optional()
            .map_err(|err| err.to_string())?;
        let Some((title, description, board_id, board_name, list_id, list_name, list_type)) = row
        else {
            return Err(format!("card {tid} not found"));
        };
        let (description, session_id) = db::split_session(description.as_deref().unwrap_or(""));
        let mut labels = labels_for_card(&conn, tid).map_err(|err| err.to_string())?;
        if let Some(session_id) = &session_id
            && !labels
                .iter()
                .any(|label| label.title.starts_with("session:"))
        {
            labels.push(Label {
                id: "__desc_session__".to_string(),
                title: format!("session:{session_id}"),
                color: "9e9e9e".to_string(),
            });
        }
        let list_name_raw = list_name.unwrap_or_default();
        let list_name = db::trim_whitespace(&list_name_raw).to_string();
        let done = matches!(list_name.to_lowercase().as_str(), "done")
            || list_type.as_deref() == Some("closed");
        let comments = query_comments(&conn, tid).map_err(|err| err.to_string())?;
        Ok(Task {
            id: tid.to_string(),
            title: title.unwrap_or_default(),
            description,
            board_id,
            board_name: board_name.unwrap_or_default(),
            list_id,
            list_name,
            done,
            labels,
            session_id,
            comments,
        })
    }

    pub fn get_comments(&self, card_id: &str) -> Result<Vec<Comment>, String> {
        let conn = db::open(&self.db_path).map_err(|err| err.to_string())?;
        query_comments(&conn, card_id).map_err(|err| err.to_string())
    }

    pub fn post_comment(&self, card_id: &str, text: &str) -> Result<String, String> {
        let tid = db::trim_whitespace(card_id);
        self.with_write(|conn| {
            ensure_card(conn, tid)?;
            let id = new_id();
            insert_comment(conn, tid, &id, text, "bot", &self.bot_username)?;
            Ok(id)
        })
    }

    pub fn post_user_comment(&self, card_id: &str, text: &str) -> Result<String, String> {
        let tid = db::trim_whitespace(card_id);
        self.with_write(|conn| {
            ensure_card(conn, tid)?;
            let id = new_id();
            insert_comment(conn, tid, &id, text, "human", "you")?;
            Ok(id)
        })
    }

    pub fn publish(&self, card_id: &str, placeholder_id: &str, text: &str) -> Result<(), String> {
        let tid = db::trim_whitespace(card_id);
        let cid = db::trim_whitespace(placeholder_id);
        self.with_write(|conn| {
            ensure_card(conn, tid)?;
            if valid_id(cid) {
                let changed = conn
                    .execute(
                        "UPDATE comments SET body_text = ?1, body_raw = ?1, updated_at = ?2 \
                         WHERE id = ?3 AND card_id = ?4",
                        rusqlite::params![text, now_iso(), cid, tid],
                    )
                    .map_err(|err| err.to_string())?;
                if changed > 0 {
                    return Ok(());
                }
            }
            let insert_id = if valid_id(cid) {
                cid.to_string()
            } else {
                new_id()
            };
            if insert_comment(conn, tid, &insert_id, text, "bot", &self.bot_username).is_err() {
                insert_comment(conn, tid, &new_id(), text, "bot", &self.bot_username)?;
            }
            Ok(())
        })
    }

    pub fn edit_comment(&self, card_id: &str, comment_id: &str, text: &str) -> Result<(), String> {
        let tid = db::trim_whitespace(card_id);
        let cid = db::trim_whitespace(comment_id);
        if !valid_id(cid) {
            return Err("invalid comment id".to_string());
        }
        self.with_write(|conn| {
            let changed = conn
                .execute(
                    "UPDATE comments SET body_text = ?1, body_raw = ?1, updated_at = ?2 \
                     WHERE id = ?3 AND card_id = ?4",
                    rusqlite::params![text, now_iso(), cid, tid],
                )
                .map_err(|err| err.to_string())?;
            if changed == 0 {
                return Err(format!("comment {cid} not found on card {tid}"));
            }
            Ok(())
        })
    }

    /// Newest human comment id on a card, optionally requiring matching `text`.
    pub fn newest_human_comment_id(&self, card_id: &str, text: &str) -> Option<String> {
        let comments = self.get_comments(card_id).ok()?;
        let wanted = db::trim_whitespace(text);
        for comment in comments.iter().rev() {
            if comment.is_bot {
                continue;
            }
            if !wanted.is_empty() && db::trim_whitespace(&comment.body_text) != wanted {
                return None;
            }
            let id = db::trim_whitespace(&comment.id);
            return if id.is_empty() {
                None
            } else {
                Some(id.to_string())
            };
        }
        None
    }

    pub fn add_label(&self, card_id: &str, title: &str, color: &str) -> Result<(), String> {
        let label_title = db::trim_whitespace(title);
        if label_title.is_empty() {
            return Ok(());
        }
        let tid = db::trim_whitespace(card_id);
        self.with_write(|conn| {
            let board_id = ensure_card(conn, tid)?;
            let existing: Option<String> = conn
                .query_row(
                    "SELECT id FROM labels WHERE board_id = ?1 AND lower(title) = lower(?2)",
                    rusqlite::params![board_id, label_title],
                    |row| row.get(0),
                )
                .optional()
                .map_err(|err| err.to_string())?;
            let label_id = match existing {
                Some(id) => id,
                None => {
                    let id = new_id();
                    let now = now_iso();
                    let max_pos: f64 = conn
                        .query_row(
                            "SELECT COALESCE(MAX(position), 0) + 65536 FROM labels WHERE board_id = ?1",
                            [&board_id],
                            |row| row.get(0),
                        )
                        .map_err(|err| err.to_string())?;
                    conn.execute(
                        "INSERT INTO labels \
                            (id, board_id, title, color, position, created_at, updated_at) \
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
                        rusqlite::params![id, board_id, label_title, color, max_pos, now],
                    )
                    .map_err(|err| err.to_string())?;
                    id
                }
            };
            conn.execute(
                "INSERT OR IGNORE INTO card_labels(card_id, label_id, created_at) \
                 VALUES (?1, ?2, ?3)",
                rusqlite::params![tid, label_id, now_iso()],
            )
            .map_err(|err| err.to_string())?;
            Ok(())
        })
    }

    pub fn remove_labels<F>(&self, task: &Task, predicate: F) -> Result<(), String>
    where
        F: Fn(&str) -> bool,
    {
        self.with_write(|conn| {
            for label in &task.labels {
                if label.id == "__desc_session__" {
                    continue;
                }
                if !predicate(&label.title) {
                    continue;
                }
                conn.execute(
                    "DELETE FROM card_labels WHERE card_id = ?1 AND label_id = ?2",
                    rusqlite::params![task.id, label.id],
                )
                .map_err(|err| err.to_string())?;
            }
            Ok(())
        })
    }

    pub fn attach_session_label(
        &self,
        card_id: &str,
        session_id: &str,
        _prefix: &str,
        _color: &str,
        provider: &str,
    ) -> Result<(), String> {
        let sid = db::trim_whitespace(session_id);
        if sid.is_empty() {
            return Ok(());
        }
        let tid = db::trim_whitespace(card_id);
        let marker = if valid_provider(provider) {
            db::trim_whitespace(provider)
        } else {
            "kanban"
        };
        let tag = format!("<!-- {marker}-session:{sid} -->");
        self.with_write(|conn| {
            ensure_card(conn, tid)?;
            let raw: Option<String> = conn
                .query_row(
                    "SELECT description FROM cards WHERE id = ?1",
                    [tid],
                    |row| row.get(0),
                )
                .optional()
                .map_err(|err| err.to_string())?
                .flatten();
            let clean = strip_session_tags(raw.as_deref().unwrap_or(""));
            let new_desc = if clean.is_empty() {
                tag.clone()
            } else {
                format!("{clean}\n\n{tag}")
            };
            conn.execute(
                "UPDATE cards SET description = ?1, updated_at = ?2 WHERE id = ?3",
                rusqlite::params![new_desc, now_iso(), tid],
            )
            .map_err(|err| err.to_string())?;
            Ok(())
        })
    }

    /// Remove session footer tags from the card description (only the given
    /// provider's marker when specified).
    pub fn clear_session_label(&self, card_id: &str, provider: Option<&str>) -> Result<(), String> {
        let tid = db::trim_whitespace(card_id);
        if tid.is_empty() {
            return Ok(());
        }
        let marker: Option<String> = provider.map(|raw| {
            let trimmed = db::trim_whitespace(raw);
            if valid_provider(trimmed) {
                trimmed.to_string()
            } else {
                "kanban".to_string()
            }
        });
        self.with_write(|conn| {
            let row: Option<Option<String>> = conn
                .query_row(
                    "SELECT description FROM cards WHERE id = ?1",
                    [tid],
                    |row| row.get(0),
                )
                .optional()
                .map_err(|err| err.to_string())?;
            let Some(description) = row else {
                return Ok(());
            };
            let raw = description.unwrap_or_default();
            let new_desc = drop_session_tags(&raw, marker.as_deref())
                .trim_matches('\n')
                .to_string();
            if new_desc == raw {
                return Ok(());
            }
            conn.execute(
                "UPDATE cards SET description = ?1, updated_at = ?2 WHERE id = ?3",
                rusqlite::params![new_desc, now_iso(), tid],
            )
            .map_err(|err| err.to_string())?;
            Ok(())
        })
    }

    /// Compare-and-set the card title; returns true only when the row changed.
    pub fn rename_card_title(
        &self,
        card_id: &str,
        expected_title: &str,
        new_title: &str,
    ) -> Result<bool, String> {
        let tid = db::trim_whitespace(card_id);
        let new_title = db::trim_whitespace(new_title);
        if new_title.is_empty() {
            return Err("title cannot be empty".to_string());
        }
        self.with_write(|conn| {
            ensure_card(conn, tid)?;
            let changed = conn
                .execute(
                    "UPDATE cards SET title = ?1, updated_at = ?2 \
                     WHERE id = ?3 AND title = ?4 AND title != ?1",
                    rusqlite::params![new_title, now_iso(), tid, expected_title],
                )
                .map_err(|err| err.to_string())?;
            Ok(changed > 0)
        })
    }

    pub fn move_to(&self, task: &Task, bucket: &str) -> Result<bool, String> {
        let target = db::trim_whitespace(bucket).to_lowercase();
        if target.is_empty() {
            return Ok(false);
        }
        self.with_write(|conn| {
            let list_id: Option<String> = conn
                .query_row(
                    "SELECT id FROM lists \
                     WHERE board_id = ?1 AND type IN ('active', 'closed') \
                       AND lower(name) = ?2 \
                     ORDER BY position, id LIMIT 1",
                    rusqlite::params![task.board_id, target],
                    |row| row.get(0),
                )
                .optional()
                .map_err(|err| err.to_string())?;
            let Some(list_id) = list_id else {
                return Ok(false);
            };
            let changed = conn
                .execute(
                    "UPDATE cards SET list_id = ?1, position = 65536, updated_at = ?2 \
                     WHERE id = ?3",
                    rusqlite::params![list_id, now_iso(), task.id],
                )
                .map_err(|err| err.to_string())?;
            Ok(changed > 0)
        })
    }

    /// Move a card to the Need Action list, best effort.
    pub fn move_to_needs_action(&self, card_id: &str) -> bool {
        let tid = db::trim_whitespace(card_id);
        if tid.is_empty() {
            return false;
        }
        let result = self.with_write(|conn| {
            let board_id: Option<String> = conn
                .query_row("SELECT board_id FROM cards WHERE id = ?1", [tid], |row| {
                    row.get(0)
                })
                .optional()
                .map_err(|err| err.to_string())?;
            let Some(board_id) = board_id else {
                return Ok(false);
            };
            let list_id: Option<String> = conn
                .query_row(
                    "SELECT id FROM lists \
                     WHERE board_id = ?1 AND type IN ('active', 'closed') \
                       AND lower(name) = 'need action' \
                     ORDER BY position, id LIMIT 1",
                    [&board_id],
                    |row| row.get(0),
                )
                .optional()
                .map_err(|err| err.to_string())?;
            let Some(list_id) = list_id else {
                return Ok(false);
            };
            let changed = conn
                .execute(
                    "UPDATE cards SET list_id = ?1, position = 65536, updated_at = ?2 \
                     WHERE id = ?3",
                    rusqlite::params![list_id, now_iso(), tid],
                )
                .map_err(|err| err.to_string())?;
            Ok(changed > 0)
        });
        result.unwrap_or(false)
    }

    pub fn current_bucket(&self, task: &Task) -> Result<Option<String>, String> {
        let conn = db::open(&self.db_path).map_err(|err| err.to_string())?;
        let name: Option<Option<String>> = conn
            .query_row(
                "SELECT l.name FROM cards c JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
                [&task.id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|err| err.to_string())?;
        Ok(name.map(|raw| db::trim_whitespace(raw.as_deref().unwrap_or("")).to_lowercase()))
    }

    pub fn sync_checklist(
        &self,
        card_id: &str,
        name: &str,
        items: &[(String, bool)],
        replace: bool,
    ) -> Result<(), String> {
        if items.is_empty() && !replace {
            return Ok(());
        }
        let tid = db::trim_whitespace(card_id);
        let raw_name = db::trim_whitespace(name);
        let target_name = truncate_chars(
            if raw_name.is_empty() {
                "Tasks"
            } else {
                raw_name
            },
            128,
        );
        self.with_write(|conn| {
            ensure_card(conn, tid)?;
            let now = now_iso();
            let mut checklist_id: Option<String> = conn
                .query_row(
                    "SELECT id FROM checklists WHERE card_id = ?1 AND lower(name) = lower(?2)",
                    rusqlite::params![tid, target_name],
                    |row| row.get(0),
                )
                .optional()
                .map_err(|err| err.to_string())?;
            if checklist_id.is_none() {
                if items.is_empty() {
                    return Ok(());
                }
                let id = new_id();
                let max_pos: f64 = conn
                    .query_row(
                        "SELECT COALESCE(MAX(position), 0) + 65536 FROM checklists \
                         WHERE card_id = ?1",
                        [tid],
                        |row| row.get(0),
                    )
                    .map_err(|err| err.to_string())?;
                conn.execute(
                    "INSERT INTO checklists \
                        (id, card_id, name, position, created_at, updated_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5, ?5)",
                    rusqlite::params![id, tid, target_name, max_pos, now],
                )
                .map_err(|err| err.to_string())?;
                checklist_id = Some(id);
            }
            let checklist_id = checklist_id.unwrap();

            let existing: Vec<(String, String, bool, f64)> = {
                let mut stmt = conn
                    .prepare(
                        "SELECT id, text, done, position FROM checklist_items \
                         WHERE checklist_id = ?1 ORDER BY position, id",
                    )
                    .map_err(|err| err.to_string())?;
                let rows = stmt
                    .query_map([&checklist_id], |row| {
                        Ok((
                            row.get::<_, String>(0)?,
                            row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                            row.get::<_, i64>(2).unwrap_or(0) != 0,
                            row.get::<_, f64>(3).unwrap_or(0.0),
                        ))
                    })
                    .map_err(|err| err.to_string())?;
                rows.collect::<Result<Vec<_>, _>>()
                    .map_err(|err| err.to_string())?
            };
            let mut by_norm: HashMap<String, (String, bool)> = HashMap::new();
            let mut max_item_pos = 0.0_f64;
            for (id, text, done, position) in &existing {
                let norm = db::trim_whitespace(text).to_lowercase();
                by_norm.entry(norm).or_insert_with(|| (id.clone(), *done));
                if *position > max_item_pos {
                    max_item_pos = *position;
                }
            }
            if replace {
                let incoming: HashSet<String> = items
                    .iter()
                    .filter_map(|(raw, _)| {
                        let stripped = db::trim_whitespace(raw);
                        if stripped.is_empty() {
                            None
                        } else {
                            Some(truncate_chars(stripped, 1024).to_lowercase())
                        }
                    })
                    .collect();
                for (id, text, _done, _position) in &existing {
                    let norm = db::trim_whitespace(text).to_lowercase();
                    if incoming.contains(&norm) {
                        continue;
                    }
                    conn.execute("DELETE FROM checklist_items WHERE id = ?1", [id])
                        .map_err(|err| err.to_string())?;
                    by_norm.remove(&norm);
                }
            }
            for (raw_name, is_done) in items {
                let item_text = truncate_chars(db::trim_whitespace(raw_name), 1024);
                if item_text.is_empty() {
                    continue;
                }
                let key = item_text.to_lowercase();
                if let Some((item_id, current_done)) = by_norm.get(&key) {
                    if *current_done != *is_done {
                        conn.execute(
                            "UPDATE checklist_items SET done = ?1, updated_at = ?2 WHERE id = ?3",
                            rusqlite::params![if *is_done { 1 } else { 0 }, now, item_id],
                        )
                        .map_err(|err| err.to_string())?;
                    }
                    continue;
                }
                max_item_pos += 65536.0;
                let item_id = new_id();
                conn.execute(
                    "INSERT INTO checklist_items \
                        (id, checklist_id, text, done, position, created_at, updated_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
                    rusqlite::params![
                        item_id,
                        checklist_id,
                        item_text,
                        if *is_done { 1 } else { 0 },
                        max_item_pos,
                        now
                    ],
                )
                .map_err(|err| err.to_string())?;
                by_norm.insert(key, (item_id, *is_done));
            }
            Ok(())
        })
    }

    pub fn open_checklist_items(
        &self,
        card_id: &str,
        exclude: &[&str],
    ) -> Result<Vec<String>, String> {
        let skip: HashSet<String> = exclude
            .iter()
            .map(|name| db::trim_whitespace(name).to_lowercase())
            .collect();
        let conn = db::open(&self.db_path).map_err(|err| err.to_string())?;
        let mut stmt = conn
            .prepare(
                "SELECT i.text, cl.name FROM checklist_items i \
                 JOIN checklists cl ON cl.id = i.checklist_id \
                 WHERE cl.card_id = ?1 AND i.done = 0 \
                 ORDER BY cl.position, i.position, i.id",
            )
            .map_err(|err| err.to_string())?;
        let rows = stmt
            .query_map([card_id], |row| {
                Ok((
                    row.get::<_, Option<String>>(0)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                ))
            })
            .map_err(|err| err.to_string())?;
        let mut out = Vec::new();
        for row in rows {
            let (text, list_name) = row.map_err(|err| err.to_string())?;
            let list_name = db::trim_whitespace(&list_name).to_lowercase();
            if skip.contains(&list_name) {
                continue;
            }
            out.push(db::trim_whitespace(&text).to_string());
        }
        Ok(out)
    }

    pub fn complete_checklists(&self, card_id: &str, names: &[&str]) -> Result<usize, String> {
        let tid = db::trim_whitespace(card_id);
        let targets: HashSet<String> = names
            .iter()
            .map(|name| db::trim_whitespace(name).to_lowercase())
            .collect();
        self.with_write(|conn| {
            let rows: Vec<(String, String)> = {
                let mut stmt = conn
                    .prepare(
                        "SELECT i.id, cl.name FROM checklist_items i \
                         JOIN checklists cl ON cl.id = i.checklist_id \
                         WHERE cl.card_id = ?1 AND i.done = 0 \
                         ORDER BY cl.position, i.position, i.id",
                    )
                    .map_err(|err| err.to_string())?;
                let rows = stmt
                    .query_map([tid], |row| {
                        Ok((
                            row.get::<_, String>(0)?,
                            row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                        ))
                    })
                    .map_err(|err| err.to_string())?;
                rows.collect::<Result<Vec<_>, _>>()
                    .map_err(|err| err.to_string())?
            };
            let ids: Vec<String> = rows
                .into_iter()
                .filter(|(_, list_name)| {
                    targets.contains(&db::trim_whitespace(list_name).to_lowercase())
                })
                .map(|(id, _)| id)
                .collect();
            if !ids.is_empty() {
                let now = now_iso();
                for id in &ids {
                    conn.execute(
                        "UPDATE checklist_items SET done = 1, updated_at = ?1 WHERE id = ?2",
                        rusqlite::params![now, id],
                    )
                    .map_err(|err| err.to_string())?;
                }
            }
            Ok(ids.len())
        })
    }

    /// True when any blocker sits outside a done/closed list. Query errors fail
    /// open (false).
    pub fn unfinished_blockers(&self, card_id: &str) -> bool {
        let result = (|| -> Result<bool, String> {
            let conn = db::open(&self.db_path).map_err(|err| err.to_string())?;
            let mut stmt = conn
                .prepare(
                    "SELECT l.name, l.type FROM card_links cl \
                     JOIN cards c ON c.id = cl.blocker_id \
                     JOIN lists l ON l.id = c.list_id \
                     WHERE cl.blocked_id = ?1 \
                     ORDER BY cl.created_at, cl.blocker_id",
                )
                .map_err(|err| err.to_string())?;
            let rows = stmt
                .query_map([card_id], |row| {
                    Ok((
                        row.get::<_, Option<String>>(0)?.unwrap_or_default(),
                        row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                    ))
                })
                .map_err(|err| err.to_string())?;
            for row in rows {
                let (list_name, list_type) = row.map_err(|err| err.to_string())?;
                if !link_done(&list_name, &list_type) {
                    return Ok(true);
                }
            }
            Ok(false)
        })();
        result.unwrap_or(false)
    }

    /// Card IDs directly blocked by `blocker_id`, in link creation order.
    pub fn blocked_card_ids(&self, blocker_id: &str) -> Result<Vec<String>, String> {
        let conn = db::open(&self.db_path).map_err(|err| err.to_string())?;
        db::blocked_card_ids(&conn, blocker_id).map_err(|err| match err {
            db::DbError::Value(message) | db::DbError::Key(message) => message,
            db::DbError::Db(err) => err.to_string(),
            db::DbError::Io(err) => err.to_string(),
        })
    }

    pub fn task_labels(&self, card_id: &str) -> Result<Vec<Label>, String> {
        let conn = db::open(&self.db_path).map_err(|err| err.to_string())?;
        labels_for_card(&conn, card_id).map_err(|err| err.to_string())
    }

    /// Store an `ATTACH:` file via `db::upload_attachment`, then read back the
    /// resolved MIME type.
    pub fn upload_attachment_file(
        &self,
        card_id: &str,
        attachments_dir: &std::path::Path,
        file_path: &std::path::Path,
        name: Option<&str>,
        max_bytes: i64,
    ) -> Result<Option<(crate::api::Attachment, String)>, String> {
        if !file_path.is_file() {
            return Ok(None);
        }
        let data = std::fs::read(file_path).map_err(|err| err.to_string())?;
        if data.len() as i64 > max_bytes {
            tracing::warn!(card = card_id, path = %file_path.display(), "attachment exceeds size limit");
            return Ok(None);
        }
        let raw_name = name.unwrap_or("").replace('\\', "/");
        let base = raw_name.rsplit('/').next().unwrap_or("").trim().to_string();
        let chosen = if base.is_empty() {
            file_path
                .file_name()
                .map(|part| part.to_string_lossy().into_owned())
                .unwrap_or_default()
        } else {
            with_source_extension(base, file_path)
        };
        let conn = db::open_rw(&self.db_path).map_err(|err| err.to_string())?;
        // `header_mime` is only used to suffix an extensionless name; the stored
        // MIME is resolved from the name and bytes (`db::upload_attachment`).
        let attachment = db::upload_attachment(&conn, card_id, &chosen, &data, "", attachments_dir)
            .map_err(|err| match err {
                db::DbError::Value(message) | db::DbError::Key(message) => message,
                db::DbError::Db(err) => err.to_string(),
                db::DbError::Io(err) => err.to_string(),
            })?;
        db::secure_db_files(&self.db_path);
        let mime: String = conn
            .query_row(
                "SELECT mime_type FROM attachments WHERE id = ?1",
                [&attachment.id],
                |row| row.get::<_, Option<String>>(0),
            )
            .optional()
            .ok()
            .flatten()
            .flatten()
            .unwrap_or_default();
        Ok(Some((attachment, mime)))
    }

    /// Copy card files into `<dest>` and return the prompt-list entries.
    pub fn sync_attachments_in(
        &self,
        card_id: &str,
        dest_dir: &std::path::Path,
        attachments_dir: &std::path::Path,
        max_bytes: i64,
    ) -> Result<Vec<crate::agent_output::InboundAttachment>, String> {
        use crate::agent_output::InboundAttachment;
        use std::os::unix::fs::PermissionsExt;
        let conn = db::open(&self.db_path).map_err(|err| err.to_string())?;
        let mut stmt = conn
            .prepare(
                "SELECT id, name, kind, url, mime_type, size_bytes, storage_path \
                 FROM attachments WHERE card_id = ?1 ORDER BY created_at, id",
            )
            .map_err(|err| err.to_string())?;
        let rows: Vec<(String, String, String, String, String, i64, String)> = stmt
            .query_map([card_id], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, Option<String>>(1)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(2)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(3)?.unwrap_or_default(),
                    row.get::<_, Option<String>>(4)?.unwrap_or_default(),
                    row.get::<_, i64>(5).unwrap_or(0),
                    row.get::<_, Option<String>>(6)?.unwrap_or_default(),
                ))
            })
            .map_err(|err| err.to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|err| err.to_string())?;
        drop(stmt);
        let mut results = Vec::new();
        for (id, raw_name, raw_kind, url, stored_mime, mut size_bytes, storage_path) in rows {
            let name = {
                let stripped = db::trim_whitespace(&raw_name);
                if stripped.is_empty() {
                    "attachment".to_string()
                } else {
                    stripped.to_string()
                }
            };
            let kind = raw_kind.trim().to_lowercase();
            if kind == "link" {
                results.push(InboundAttachment {
                    id,
                    name,
                    kind: "link".to_string(),
                    url,
                    mime_type: String::new(),
                    size_bytes: 0,
                    is_image: false,
                    local_path: None,
                });
                continue;
            }
            if kind != "file" {
                continue;
            }
            let storage = std::path::PathBuf::from(&storage_path);
            let source = if storage.is_absolute() {
                storage
            } else {
                attachments_dir.join(storage)
            };
            let mut head = Vec::new();
            if stored_mime.trim().is_empty()
                || stored_mime
                    .trim()
                    .to_lowercase()
                    .split(';')
                    .next()
                    .map(|base| base == "application/octet-stream")
                    .unwrap_or(false)
                    && source.is_file()
            {
                head = std::fs::read(&source)
                    .map(|data| data[..data.len().min(32)].to_vec())
                    .unwrap_or_default();
            }
            let mime_type = resolve_inbound_mime(&stored_mime, &name, &head, &source);
            let is_image = matches!(
                mime_type
                    .to_lowercase()
                    .split(';')
                    .next()
                    .unwrap_or("")
                    .trim(),
                "image/png" | "image/jpeg" | "image/gif" | "image/webp" | "image/avif"
            );
            let mut local_path = None;
            if size_bytes <= max_bytes && source.is_file() {
                let (stem, ext) = split_name(&name);
                let ext_final = ext;
                let filename = format!(
                    "{}-{}{}",
                    id.chars()
                        .rev()
                        .take(6)
                        .collect::<String>()
                        .chars()
                        .rev()
                        .collect::<String>(),
                    safe_inbound_name(&stem),
                    ext_final
                );
                let _ = std::fs::create_dir_all(dest_dir);
                let _ = std::fs::set_permissions(dest_dir, std::fs::Permissions::from_mode(0o700));
                let candidate = dest_dir.join(&filename);
                let reusable = candidate.is_file()
                    && candidate.metadata().map(|m| m.len()).unwrap_or(0) > 0
                    && (size_bytes == 0
                        || candidate.metadata().map(|m| m.len() as i64).unwrap_or(-1)
                            == size_bytes);
                let mut ok = reusable;
                if !reusable {
                    let tmp = candidate.with_file_name(format!("{filename}.part"));
                    let copied = std::fs::read(&source).ok().and_then(|bytes| {
                        std::fs::write(&tmp, bytes).ok()?;
                        let _ =
                            std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600));
                        std::fs::rename(&tmp, &candidate).ok()
                    });
                    if copied.is_some() {
                        ok = true;
                    } else {
                        let _ = std::fs::remove_file(&tmp);
                    }
                }
                if ok {
                    if let Ok(meta) = candidate.metadata() {
                        size_bytes = meta.len() as i64;
                    }
                    local_path = Some(candidate);
                }
            }
            results.push(InboundAttachment {
                url: format!("/api/kanban/attachment?id={id}"),
                id,
                name,
                kind: "file".to_string(),
                mime_type,
                size_bytes,
                is_image,
                local_path,
            });
        }
        Ok(results)
    }
}

fn safe_inbound_name(name: &str) -> String {
    let cleaned: String = name
        .trim()
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
                ch
            } else {
                '_'
            }
        })
        .collect();
    let trimmed = cleaned.trim_matches(|ch| ch == '.' || ch == '_');
    let clipped: String = trimmed.chars().take(100).collect();
    if clipped.is_empty() {
        "attachment".to_string()
    } else {
        clipped
    }
}

fn split_name(name: &str) -> (String, String) {
    let slash = name.replace('\\', "/");
    let base = slash.rsplit('/').next().unwrap_or(name);
    match base.rfind('.') {
        Some(idx) if idx > 0 => {
            let stem = base[..idx].to_string();
            let ext = base[idx..].to_string();
            if base.rsplit('.').next().unwrap_or("").contains('/') {
                (base.to_string(), String::new())
            } else {
                (stem, ext)
            }
        }
        _ => (base.to_string(), String::new()),
    }
}

fn resolve_inbound_mime(stored: &str, name: &str, head: &[u8], source: &std::path::Path) -> String {
    let stored_text = stored.trim();
    let generic = {
        let base = stored_text
            .to_lowercase()
            .split(';')
            .next()
            .unwrap_or("")
            .trim()
            .to_string();
        base.is_empty() || base == "application/octet-stream"
    };
    if !generic {
        return stored_text.to_string();
    }
    let _ = source;
    if head.starts_with(b"\x89PNG\r\n\x1a\n") {
        return "image/png".to_string();
    }
    if head.starts_with(b"\xff\xd8\xff") {
        return "image/jpeg".to_string();
    }
    if head.starts_with(b"GIF87a") || head.starts_with(b"GIF89a") {
        return "image/gif".to_string();
    }
    if head.len() >= 12 && &head[..4] == b"RIFF" && &head[8..12] == b"WEBP" {
        return "image/webp".to_string();
    }
    let lower = name.to_lowercase();
    let table = [
        (".png", "image/png"),
        (".jpg", "image/jpeg"),
        (".jpeg", "image/jpeg"),
        (".gif", "image/gif"),
        (".webp", "image/webp"),
        (".avif", "image/avif"),
        (".pdf", "application/pdf"),
        (".txt", "text/plain"),
        (".md", "text/markdown"),
        (".json", "application/json"),
        (".html", "text/html"),
        (".svg", "image/svg+xml"),
    ];
    for (suffix, mime) in table {
        if lower.ends_with(suffix) {
            return mime.to_string();
        }
    }
    "application/octet-stream".to_string()
}

fn valid_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

fn valid_provider(provider: &str) -> bool {
    let mut chars = provider.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    first.is_ascii_alphabetic()
        && provider.len() <= 32
        && chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

fn ensure_card(conn: &Connection, card_id: &str) -> Result<String, String> {
    conn.query_row(
        "SELECT c.board_id FROM cards c JOIN boards b ON b.id = c.board_id \
         JOIN lists l ON l.id = c.list_id WHERE c.id = ?1",
        [card_id],
        |row| row.get(0),
    )
    .optional()
    .map_err(|err| err.to_string())?
    .ok_or_else(|| format!("card {card_id} not found"))
}

fn insert_comment(
    conn: &Connection,
    card_id: &str,
    comment_id: &str,
    text: &str,
    kind: &str,
    username: &str,
) -> Result<(), String> {
    let now = now_iso();
    conn.execute(
        "INSERT INTO comments \
            (id, card_id, body_text, body_raw, author_kind, author_username, \
             created_at, updated_at) \
         VALUES (?1, ?2, ?3, ?3, ?4, ?5, ?6, ?6)",
        rusqlite::params![comment_id, card_id, text, kind, username, now],
    )
    .map_err(|err| err.to_string())?;
    Ok(())
}

fn query_comments(conn: &Connection, card_id: &str) -> rusqlite::Result<Vec<Comment>> {
    let mut stmt = conn.prepare(
        "SELECT id, body_text, author_kind FROM comments \
         WHERE card_id = ?1 ORDER BY created_at, seq",
    )?;
    let rows = stmt.query_map([card_id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, Option<String>>(1)?,
            row.get::<_, Option<String>>(2)?,
        ))
    })?;
    let mut out = Vec::new();
    for row in rows {
        let (id, body_text, author_kind) = row?;
        let raw_kind = author_kind.unwrap_or_default();
        let kind = if raw_kind.is_empty() {
            "bot".to_string()
        } else {
            raw_kind
        };
        out.push(Comment {
            id,
            body_text: db::trim_whitespace(body_text.as_deref().unwrap_or("")).to_string(),
            is_bot: kind.to_lowercase() == "bot",
        });
    }
    Ok(out)
}

fn labels_for_card(conn: &Connection, card_id: &str) -> rusqlite::Result<Vec<Label>> {
    let mut stmt = conn.prepare(
        "SELECT lb.id, lb.title, lb.color FROM card_labels cl \
         JOIN labels lb ON lb.id = cl.label_id WHERE cl.card_id = ?1 \
         ORDER BY lb.position, lb.id",
    )?;
    let rows = stmt.query_map([card_id], |row| {
        Ok(Label {
            id: row.get(0)?,
            title: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
            color: row.get::<_, Option<String>>(2)?.unwrap_or_default(),
        })
    })?;
    rows.collect()
}

fn link_done(list_name: &str, list_type: &str) -> bool {
    db::trim_whitespace(list_name).to_lowercase() == "done" || list_type == "closed"
}

fn truncate_chars(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}

/// Remove every session tag, then right-strip the result.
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
    db::trim_end_whitespace(&out).to_string()
}

/// Match length of an inline session tag at `raw`.
fn session_tag_at(raw: &str) -> Option<usize> {
    session_tag_with_provider(raw).map(|(length, _)| length)
}

/// Match length and provider of `SESSION_TAG_ANYWHERE_RE` at `raw`.
fn session_tag_with_provider(raw: &str) -> Option<(usize, String)> {
    let rest = raw.strip_prefix("<!--")?;
    let mut index = raw.len() - rest.len() + skip_space(rest);
    let provider_start = index;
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
    let mut split = None;
    for length in (1..=provider.min(32)).rev() {
        if raw[index + length..].starts_with("-session:") {
            split = Some(length);
            break;
        }
    }
    let split = split?;
    let provider_name = raw[provider_start..provider_start + split].to_string();
    index += split + "-session:".len();
    let session = class_run(&raw[index..], |ch| {
        ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-')
    });
    if session == 0 {
        return None;
    }
    let mut end = index + session;
    while end > index {
        let gap = skip_space(&raw[end..]);
        if raw[end + gap..].starts_with("-->") {
            return Some((end + gap + 3, provider_name));
        }
        end -= 1;
    }
    None
}

/// Drop session tags (and their preceding blank lines) matching `marker` (all
/// when `None`); used by `clear_session_label`.
fn drop_session_tags(raw: &str, marker: Option<&str>) -> String {
    let mut out = String::with_capacity(raw.len());
    let mut index = 0;
    while index < raw.len() {
        if raw[index..].starts_with('\n') {
            let mut end = index;
            while raw[end..].starts_with('\n') {
                end += 1;
            }
            if end - index >= 2
                && raw[end..].starts_with("<!--")
                && let Some((length, provider)) = session_tag_with_provider(&raw[end..])
            {
                let span_end = end + length;
                if marker.is_none_or(|wanted| wanted == provider) {
                    index = span_end;
                    continue;
                }
                out.push_str(&raw[index..span_end]);
                index = span_end;
                continue;
            }
            out.push_str(&raw[index..end]);
            index = end;
            continue;
        }
        if raw[index..].starts_with("<!--")
            && let Some((length, provider)) = session_tag_with_provider(&raw[index..])
        {
            if marker.is_none_or(|wanted| wanted == provider) {
                index += length;
                continue;
            }
            out.push_str(&raw[index..index + length]);
            index += length;
            continue;
        }
        let ch = raw[index..]
            .chars()
            .next()
            .expect("index is on a char boundary");
        out.push(ch);
        index += ch.len_utf8();
    }
    out
}

fn class_run(text: &str, allowed: impl Fn(char) -> bool) -> usize {
    let mut len = 0;
    for ch in text.chars() {
        if !allowed(ch) {
            break;
        }
        len += ch.len_utf8();
    }
    len
}

fn skip_space(text: &str) -> usize {
    let mut len = 0;
    for ch in text.chars() {
        if !is_whitespace(ch) {
            break;
        }
        len += ch.len_utf8();
    }
    len
}

fn is_whitespace(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\u{1c}'..='\u{1f}')
}

/// A 19-digit monotonic id derived from the nanosecond clock.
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

/// UTC ISO-8601 timestamp with seconds precision and a `Z` suffix.
fn now_iso() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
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

fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (if m <= 2 { y + 1 } else { y }, m as u32, d as u32)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    const SCHEMA: &str = "
        CREATE TABLE boards (id TEXT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE lists (
            id TEXT PRIMARY KEY, board_id TEXT NOT NULL, name TEXT NOT NULL,
            type TEXT NOT NULL DEFAULT 'active', position REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE cards (
            id TEXT PRIMARY KEY, board_id TEXT NOT NULL, list_id TEXT NOT NULL,
            title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            position REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE labels (
            id TEXT PRIMARY KEY, board_id TEXT NOT NULL, title TEXT NOT NULL,
            color TEXT NOT NULL DEFAULT '', position REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE card_labels (
            card_id TEXT NOT NULL, label_id TEXT NOT NULL,
            created_at TEXT NOT NULL, PRIMARY KEY (card_id, label_id)
        );
        CREATE TABLE comments (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
            card_id TEXT NOT NULL, body_text TEXT NOT NULL DEFAULT '',
            body_raw TEXT NOT NULL DEFAULT '', author_kind TEXT NOT NULL DEFAULT 'bot',
            author_username TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE checklists (
            id TEXT PRIMARY KEY, card_id TEXT NOT NULL, name TEXT NOT NULL,
            position REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE checklist_items (
            id TEXT PRIMARY KEY, checklist_id TEXT NOT NULL, text TEXT NOT NULL,
            done INTEGER NOT NULL DEFAULT 0, position REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE card_links (
            blocker_id TEXT NOT NULL, blocked_id TEXT NOT NULL,
            created_at TEXT NOT NULL, PRIMARY KEY (blocker_id, blocked_id)
        );
        INSERT INTO boards VALUES ('b1', 'clerk');
        INSERT INTO lists VALUES ('l1', 'b1', 'To-Do', 'active', 1);
        INSERT INTO lists VALUES ('l2', 'b1', 'Done', 'closed', 2);
        INSERT INTO lists VALUES ('l3', 'b1', 'Need Action', 'active', 3);
        INSERT INTO cards VALUES
            ('c1', 'b1', 'l1', 'Card One', 'Body', 65536, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
            ('c2', 'b1', 'l2', 'Card Two', '', 65536, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
    ";

    fn board_with_db(path: &std::path::Path) -> Board {
        let conn = Connection::open(path).unwrap();
        conn.execute_batch(SCHEMA).unwrap();
        drop(conn);
        let env = HashMap::from([("BELPHEGOR_BOARD_DB".to_string(), path.display().to_string())]);
        let config = Config::resolve(&env, &path.with_extension("absent.toml"));
        Board::new(&config)
    }

    fn setup() -> (tempfile::TempDir, Board) {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("board.sqlite3");
        let board = board_with_db(&path);
        (dir, board)
    }

    #[test]
    fn queued_text_matches_runtime() {
        assert_eq!(
            queued_text("run", 2),
            "⏳ _Queued: waiting for a free slot (2 runs at a time)…_"
        );
        assert_eq!(
            queued_text("audit", 3),
            "⏳ _Queued for audit: waiting for a free slot (3 runs at a time)…_"
        );
        assert_eq!(PH_WORKING, "⏳ _Working on it…_");
    }

    #[test]
    fn load_comments_publish_and_steer_lookup() {
        let (_dir, board) = setup();
        assert_eq!(board.load_task("bad/id").unwrap_err(), "invalid task id");
        assert_eq!(board.load_task("999").unwrap_err(), "card 999 not found");
        let task = board.load_task(" c1 ").unwrap();
        assert_eq!(task.title, "Card One");
        assert_eq!(
            (task.board_id.as_str(), task.list_name.as_str()),
            ("b1", "To-Do")
        );
        assert!(!task.done);
        assert!(board.load_task("c2").unwrap().done);

        let cid = board.post_comment("c1", "  bot hello  ").unwrap();
        assert_eq!(cid.len(), 19);
        let comments = board.get_comments("c1").unwrap();
        assert_eq!(comments.len(), 1);
        assert_eq!(comments[0].body_text, "bot hello");
        assert!(comments[0].is_bot);

        // Publish updates the placeholder in place.
        board.publish("c1", &cid, "published").unwrap();
        let comments = board.get_comments("c1").unwrap();
        assert_eq!(comments.len(), 1);
        assert_eq!(comments[0].id, cid);
        assert_eq!(comments[0].body_text, "published");

        // Publish with a missing valid id keeps that id when it is free.
        let kept = "1234567890123456789";
        board.publish("c1", kept, "fresh").unwrap();
        assert!(
            board
                .get_comments("c1")
                .unwrap()
                .iter()
                .any(|c| c.id == kept)
        );
        // Republishing the same placeholder on the same card updates in place.
        board.publish("c1", kept, "edited").unwrap();
        assert_eq!(board.get_comments("c1").unwrap().len(), 2);
        // A conflicting id on another card falls back to a new one.
        board.publish("c2", kept, "again").unwrap();
        let c2_comments = board.get_comments("c2").unwrap();
        assert_eq!(c2_comments.len(), 1);
        assert_ne!(c2_comments[0].id, kept);
        assert_eq!(c2_comments[0].body_text, "again");

        // Edit comment.
        board.edit_comment("c1", kept, "edited again").unwrap();
        assert_eq!(
            board
                .get_comments("c1")
                .unwrap()
                .into_iter()
                .find(|c| c.id == kept)
                .unwrap()
                .body_text,
            "edited again"
        );
        assert_eq!(
            board.edit_comment("c1", "bad/id", "x").unwrap_err(),
            "invalid comment id"
        );
        assert!(
            board
                .edit_comment("c1", "9999999999999999999", "x")
                .is_err()
        );

        // Newest human comment: bots are skipped, latest human must match.
        let uid = board.post_user_comment("c1", "  steer me  ").unwrap();
        assert_eq!(
            board.newest_human_comment_id("c1", "steer me").as_deref(),
            Some(uid.as_str())
        );
        assert_eq!(board.newest_human_comment_id("c1", "other"), None);
        board.post_comment("c1", "bot after").unwrap();
        assert_eq!(
            board.newest_human_comment_id("c1", "steer me").as_deref(),
            Some(uid.as_str())
        );
        assert_eq!(board.newest_human_comment_id("c2", "steer me"), None);
    }

    #[test]
    fn rename_card_title_is_compare_and_set_and_keeps_description() {
        let (_dir, board) = setup();
        board
            .attach_session_label("c1", "ses_keep", "", "", "opencode")
            .unwrap();
        let raw_before: String = db::open(&board.db_path)
            .unwrap()
            .query_row("SELECT description FROM cards WHERE id = 'c1'", [], |r| {
                r.get(0)
            })
            .unwrap();

        assert!(
            board
                .rename_card_title("c1", "Card One", "Renamed Card")
                .unwrap()
        );
        let task = board.load_task("c1").unwrap();
        assert_eq!(task.title, "Renamed Card");
        assert_eq!(task.session_id.as_deref(), Some("ses_keep"));
        let raw_after: String = db::open(&board.db_path)
            .unwrap()
            .query_row("SELECT description FROM cards WHERE id = 'c1'", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert_eq!(raw_after, raw_before);

        // Already equal to the requested title: no-op.
        assert!(
            !board
                .rename_card_title("c1", "Renamed Card", "Renamed Card")
                .unwrap()
        );
        // Expected title mismatch: no-op, manual title preserved.
        assert!(
            !board
                .rename_card_title("c1", "Card One", "Stale Title")
                .unwrap()
        );
        assert_eq!(board.load_task("c1").unwrap().title, "Renamed Card");
        // Empty titles are rejected.
        assert!(board.rename_card_title("c1", "Renamed Card", "  ").is_err());
        assert_eq!(board.load_task("c1").unwrap().title, "Renamed Card");
    }

    #[test]
    fn labels_reuse_board_names_without_moving_card_timestamps() {
        let (_dir, board) = setup();
        board.add_label("c1", "repo:clerk", "111111").unwrap();
        board.add_label("c1", "Repo:CLERK", "222222").unwrap();
        board.add_label("c1", "ai", "333333").unwrap();
        let labels = board.load_task("c1").unwrap().labels;
        assert_eq!(
            labels.iter().map(|l| l.title.as_str()).collect::<Vec<_>>(),
            vec!["repo:clerk", "ai"]
        );
        let conn = db::open(&board.db_path).unwrap();
        let (count, updated): (i64, String) = conn
            .query_row(
                "SELECT (SELECT COUNT(*) FROM labels), updated_at FROM cards WHERE id = 'c1'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(count, 2);
        assert_eq!(updated, "2026-01-01T00:00:00Z");

        // Session footer derived label is appended and remove_labels skips it.
        board
            .attach_session_label("c1", "ses_abc", "", "", "opencode")
            .unwrap();
        let task = board.load_task("c1").unwrap();
        assert_eq!(task.description, "Body");
        assert_eq!(task.session_id.as_deref(), Some("ses_abc"));
        assert_eq!(task.labels.last().unwrap().title, "session:ses_abc");
        assert_eq!(task.labels.last().unwrap().id, "__desc_session__");
        board
            .remove_labels(&task, |title| title.starts_with("session:"))
            .unwrap();
        assert_eq!(board.task_labels("c1").unwrap().len(), 2);

        // Replacing the footer strips all existing tags; invalid provider -> kanban.
        board
            .attach_session_label("c1", "ses_new", "", "", "bad provider!")
            .unwrap();
        let raw: String = db::open(&board.db_path)
            .unwrap()
            .query_row("SELECT description FROM cards WHERE id = 'c1'", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert_eq!(raw, "Body\n\n<!-- kanban-session:ses_new -->");
    }

    #[test]
    fn clear_session_label_removes_only_matching_provider_tags() {
        let (_dir, board) = setup();
        let conn = db::open_rw(&board.db_path).unwrap();
        conn.execute(
            "UPDATE cards SET description = ?1 WHERE id = 'c1'",
            ["Body\n\n<!-- claude-session:cl-1 -->\n\n<!-- opencode-session:or-1 -->"],
        )
        .unwrap();
        drop(conn);
        board.clear_session_label("c1", Some("opencode")).unwrap();
        let raw: String = db::open(&board.db_path)
            .unwrap()
            .query_row("SELECT description FROM cards WHERE id = 'c1'", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert_eq!(raw, "Body\n\n<!-- claude-session:cl-1 -->");

        let task = board.load_task("c1").unwrap();
        assert_eq!(task.session_id.as_deref(), Some("cl-1"));
        board.clear_session_label("c1", Some("claude")).unwrap();
        let task = board.load_task("c1").unwrap();
        assert_eq!(task.description, "Body");
        assert!(task.session_id.is_none());
        assert!(!task.labels.iter().any(|l| l.title.starts_with("session:")));

        // No provider clears every tag; missing card/blank id are no-ops.
        board
            .attach_session_label("c1", "ses_new", "", "", "opencode")
            .unwrap();
        board.clear_session_label("c1", None).unwrap();
        assert!(board.load_task("c1").unwrap().session_id.is_none());
        board.clear_session_label("c1", Some("opencode")).unwrap();
        board
            .clear_session_label("missing", Some("opencode"))
            .unwrap();
        board.clear_session_label("   ", None).unwrap();
    }

    #[test]
    fn move_current_bucket_and_needs_action() {
        let (_dir, board) = setup();
        let mut task = board.load_task("c1").unwrap();
        assert_eq!(
            board.current_bucket(&task).unwrap().as_deref(),
            Some("to-do")
        );
        assert!(board.move_to(&task, " DONE ").unwrap());
        task = board.load_task("c1").unwrap();
        assert_eq!(task.list_id, "l2");
        assert_eq!(
            board.current_bucket(&task).unwrap().as_deref(),
            Some("done")
        );
        assert!(task.done);
        assert!(!board.move_to(&task, "missing").unwrap());
        assert!(board.move_to_needs_action("c1"));
        assert_eq!(
            board
                .current_bucket(&board.load_task("c1").unwrap())
                .unwrap()
                .as_deref(),
            Some("need action")
        );
        assert!(!board.move_to_needs_action("missing"));
    }

    #[test]
    fn checklist_sync_replace_complete_and_blockers() {
        let (_dir, board) = setup();
        let items = vec![("First".to_string(), false), ("second".to_string(), true)];
        board.sync_checklist("c1", "Tasks", &items, false).unwrap();
        board
            .sync_checklist("c1", "Review", &[("Check diff".to_string(), false)], false)
            .unwrap();
        assert_eq!(
            board.open_checklist_items("c1", &[]).unwrap(),
            vec!["First", "Check diff"]
        );
        assert_eq!(
            board.open_checklist_items("c1", &[" tasks "]).unwrap(),
            vec!["Check diff"]
        );

        // Update by text and replace removes missing items.
        let updated = vec![("first".to_string(), true), ("Third".to_string(), false)];
        board.sync_checklist("c1", "tasks", &updated, true).unwrap();
        assert_eq!(
            board.open_checklist_items("c1", &[]).unwrap(),
            vec!["Third", "Check diff"]
        );
        assert_eq!(board.complete_checklists("c1", &["Tasks"]).unwrap(), 1);
        assert_eq!(
            board.open_checklist_items("c1", &[]).unwrap(),
            vec!["Check diff"]
        );

        // Blockers: c2 is in Done, c1 is not done/closed -> unfinished.
        let conn = Connection::open(&board.db_path).unwrap();
        conn.execute(
            "INSERT INTO card_links VALUES ('c2', 'c1', '2026-01-01T00:00:00Z')",
            [],
        )
        .unwrap();
        assert!(!board.unfinished_blockers("c1"));
        conn.execute(
            "INSERT INTO card_links VALUES ('c1', 'c2', '2026-01-01T00:00:00Z')",
            [],
        )
        .unwrap();
        assert!(board.unfinished_blockers("c2"));
        assert!(!board.unfinished_blockers("missing"));
    }
}

/// A caption used as the file name (`Public ALBs (PDF)`) keeps the source
/// file's extension, so the stored type and the download name stay right.
fn with_source_extension(name: String, source: &std::path::Path) -> String {
    let Some(ext) = source.extension().and_then(|ext| ext.to_str()) else {
        return name;
    };
    let has_ext = std::path::Path::new(&name)
        .extension()
        .and_then(|own| own.to_str())
        .is_some_and(|own| own.eq_ignore_ascii_case(ext));
    if has_ext || ext.is_empty() {
        name
    } else {
        format!("{name}.{ext}")
    }
}

#[cfg(test)]
mod source_extension_tests {
    use super::with_source_extension;
    use std::path::Path;

    #[test]
    fn caption_names_keep_the_source_extension() {
        let pdf = Path::new("/w/out/report.pdf");
        assert_eq!(
            with_source_extension("Public ALBs (PDF)".into(), pdf),
            "Public ALBs (PDF).pdf"
        );
        assert_eq!(with_source_extension("final.PDF".into(), pdf), "final.PDF");
        assert_eq!(
            with_source_extension("notes".into(), Path::new("/w/notes")),
            "notes"
        );
    }
}
