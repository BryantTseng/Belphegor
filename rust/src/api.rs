//! JSON shapes and handlers for the four read-only routes.
//!
//! Shapes and key order mirror `belphegor/web/server.py:503-623` and
//! `providers/sqlite.py::board_snapshot` / `card_detail`.

use std::sync::Arc;

use axum::Router;
use axum::extract::{RawQuery, State};
use axum::http::{StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::routing::get;
use serde::Serialize;

use crate::config::Config;
use crate::db::{self, DbError};

#[derive(Clone)]
pub struct AppState {
    pub config: Arc<Config>,
    pub version: Arc<str>,
    pub build_id: Arc<str>,
    /// Console asset root served under `/static/` (`routes::static_dir`).
    pub static_dir: std::path::PathBuf,
}

#[derive(Serialize)]
pub struct ErrorBody {
    pub error: String,
}

#[derive(Serialize)]
pub struct Health {
    pub ok: bool,
    pub board: &'static str,
    pub agent: String,
    pub version: String,
}

#[derive(Serialize)]
pub struct BoardSummary {
    pub id: String,
    pub name: String,
    pub url: String,
    pub columns: Vec<String>,
    pub card_count: i64,
}

#[derive(Serialize)]
pub struct BoardsResponse {
    pub boards: Vec<BoardSummary>,
}

#[derive(Serialize)]
pub struct Column {
    pub id: String,
    pub name: String,
    #[serde(rename = "type")]
    pub list_type: String,
}

#[derive(Serialize)]
pub struct Label {
    pub id: String,
    pub title: String,
    pub color: String,
}

#[derive(Serialize)]
pub struct LinkRef {
    pub id: String,
    pub title: String,
    pub list_name: String,
    pub done: bool,
}

/// The `_card_dict` payload shared by the snapshot and the card detail.
#[derive(Serialize)]
pub struct CardCore {
    pub id: String,
    pub title: String,
    pub description: String,
    pub comment_count: i64,
    pub list_id: String,
    pub list_name: String,
    pub position: f64,
    pub index: String,
    pub done: bool,
    pub has_session: bool,
    pub session_id: Option<String>,
    pub labels: Vec<Label>,
}

#[derive(Serialize)]
pub struct SnapshotCard {
    #[serde(flatten)]
    pub core: CardCore,
    pub blocked_by: Vec<LinkRef>,
    pub blocks: Vec<LinkRef>,
    /// Always `null` in Phase 1a: `kanban._apply_active` stamps live run state.
    pub active: Option<String>,
}

#[derive(Serialize)]
pub struct BoardSnapshot {
    pub id: String,
    pub name: String,
    pub columns: Vec<Column>,
    pub labels: Vec<Label>,
    pub cards: Vec<SnapshotCard>,
    pub trigger_label: String,
    pub build_id: String,
}

#[derive(Serialize)]
pub struct Comment {
    pub id: String,
    pub author: String,
    pub is_bot: bool,
    pub is_self: Option<bool>,
    pub body_text: String,
    pub body_html: String,
    pub created_at: String,
}

#[derive(Serialize)]
pub struct ChecklistItem {
    pub id: String,
    pub text: String,
    pub done: bool,
}

#[derive(Serialize)]
pub struct Checklist {
    pub name: String,
    pub items: Vec<ChecklistItem>,
}

#[derive(Serialize)]
pub struct Attachment {
    pub id: String,
    pub name: String,
    pub is_image: bool,
    pub size_bytes: i64,
    pub url: String,
}

#[derive(Serialize)]
pub struct DetailCard {
    #[serde(flatten)]
    pub core: CardCore,
    pub body_html: String,
    pub comments: Vec<Comment>,
    pub checklists: Vec<Checklist>,
    pub attachments: Vec<Attachment>,
    pub blocked_by: Vec<LinkRef>,
    pub blocks: Vec<LinkRef>,
    pub active: Option<String>,
    pub last_run_status: Option<String>,
}

#[derive(Serialize)]
pub struct SessionRun {
    pub session_id: String,
    pub kind: &'static str,
    pub status: &'static str,
    pub active: bool,
}

#[derive(Serialize)]
pub struct CardDetail {
    pub card: DetailCard,
    pub runs: Vec<SessionRun>,
    /// Always `null` in Phase 1a: workspace/git inspection is not ported yet.
    pub workspace: Option<()>,
}

/// Success/error JSON with Python's headers (`server.py:255-262`).
pub struct JsonBody<T>(pub StatusCode, pub T);

impl<T: Serialize> IntoResponse for JsonBody<T> {
    fn into_response(self) -> Response {
        let body = python_json(&self.1);
        (
            self.0,
            [
                (header::CONTENT_TYPE, "application/json; charset=utf-8"),
                (header::CACHE_CONTROL, "no-store"),
            ],
            body,
        )
            .into_response()
    }
}

/// Serialize like `json.dumps`: default `", "` / `": "` separators and
/// `ensure_ascii=True` (`server.py:255-262` only compacts SSE frames).
pub fn python_json<T: Serialize>(value: &T) -> String {
    let text = serde_json::to_string(value)
        .unwrap_or_else(|err| format!("{{\"error\": \"serialization failed: {err}\"}}"));
    escape_non_ascii(&python_separators(&text))
}

/// Rewrite compact JSON with Python's default separators, leaving string bodies
/// (including escapes) untouched.
fn python_separators(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + text.len() / 8);
    let mut in_string = false;
    let mut escaped = false;
    for ch in text.chars() {
        out.push(ch);
        if in_string {
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_string = false;
            }
            continue;
        }
        match ch {
            '"' => in_string = true,
            ':' | ',' => out.push(' '),
            _ => {}
        }
    }
    out
}

fn escape_non_ascii(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        let code = ch as u32;
        if code < 0x80 {
            out.push(ch);
        } else if code <= 0xFFFF {
            out.push_str(&format!("\\u{code:04x}"));
        } else {
            let rest = code - 0x10000;
            out.push_str(&format!("\\u{:04x}", 0xD800 + (rest >> 10)));
            out.push_str(&format!("\\u{:04x}", 0xDC00 + (rest & 0x3FF)));
        }
    }
    out
}

pub struct ApiError {
    status: StatusCode,
    message: String,
}

impl ApiError {
    pub fn bad_request(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::BAD_REQUEST,
            message: message.into(),
        }
    }

    pub fn internal(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::INTERNAL_SERVER_ERROR,
            message: message.into(),
        }
    }

    fn from_db(err: DbError) -> Self {
        match err {
            // `server.py:264-271`: ValueError -> 400, everything else -> 500.
            DbError::Value(message) => Self::bad_request(message),
            DbError::Db(err) => Self::internal(err.to_string()),
        }
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        JsonBody(
            self.status,
            ErrorBody {
                error: self.message,
            },
        )
        .into_response()
    }
}

pub fn router(state: AppState) -> Router {
    Router::new()
        .route("/health", get(health))
        .route("/api/kanban/boards", get(boards))
        .route("/api/kanban/board", get(board))
        .route("/api/kanban/card", get(card))
        .fallback(crate::routes::fallback)
        .with_state(state)
}

async fn health(State(state): State<AppState>) -> JsonBody<Health> {
    JsonBody(
        StatusCode::OK,
        Health {
            ok: true,
            board: "builtin",
            agent: state.config.agent.clone(),
            version: state.version.to_string(),
        },
    )
}

async fn boards(State(state): State<AppState>) -> Result<JsonBody<BoardsResponse>, ApiError> {
    let public_url = state.config.public_url.clone();
    let boards = with_db(state.config.db_path.clone(), move |conn| {
        db::boards(conn, &public_url)
    })
    .await?;
    Ok(JsonBody(StatusCode::OK, BoardsResponse { boards }))
}

async fn board(
    State(state): State<AppState>,
    RawQuery(query): RawQuery,
) -> Result<JsonBody<BoardSnapshot>, ApiError> {
    let board_id = query_value(query.as_deref().unwrap_or(""), "board_id")
        .unwrap_or_default()
        .trim()
        .to_string();
    if board_id.is_empty() {
        return Err(ApiError::bad_request("board_id is required"));
    }
    let trigger_label = state.config.trigger_label.clone();
    let build_id = state.build_id.to_string();
    let snapshot = with_db(state.config.db_path.clone(), move |conn| {
        db::board(conn, &board_id, &trigger_label, &build_id)
    })
    .await?;
    Ok(JsonBody(StatusCode::OK, snapshot))
}

async fn card(
    State(state): State<AppState>,
    RawQuery(query): RawQuery,
) -> Result<JsonBody<CardDetail>, ApiError> {
    let card_id = query_value(query.as_deref().unwrap_or(""), "card_id")
        .unwrap_or_default()
        .trim()
        .to_string();
    if card_id.is_empty() {
        return Err(ApiError::bad_request("card_id is required"));
    }
    let attachments_dir = state.config.attachments_dir.clone();
    let detail = with_db(state.config.db_path.clone(), move |conn| {
        db::card(conn, &card_id, &attachments_dir)
    })
    .await?;
    Ok(JsonBody(StatusCode::OK, detail))
}

/// Run blocking SQLite work off the async runtime, one read-only connection per
/// request (the Python provider keeps one per thread; `sqlite.py:433-450`).
async fn with_db<T, F>(path: std::path::PathBuf, work: F) -> Result<T, ApiError>
where
    T: Send + 'static,
    F: FnOnce(&rusqlite::Connection) -> Result<T, DbError> + Send + 'static,
{
    tokio::task::spawn_blocking(move || {
        let conn = db::open(&path).map_err(|err| {
            ApiError::internal(format!(
                "board database unavailable ({}): {err}",
                path.display()
            ))
        })?;
        work(&conn).map_err(ApiError::from_db)
    })
    .await
    .map_err(|err| ApiError::internal(format!("database task failed: {err}")))?
}

/// First `key=value` pair, like `parse_qs(...)[0]`.
fn query_value(raw: &str, key: &str) -> Option<String> {
    raw.split('&').find_map(|pair| {
        let (name, value) = pair.split_once('=').unwrap_or((pair, ""));
        (percent_decode(name) == key).then(|| percent_decode(value))
    })
}

fn percent_decode(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b'%' if i + 2 < bytes.len() => match (hex_digit(bytes[i + 1]), hex_digit(bytes[i + 2]))
            {
                (Some(high), Some(low)) => {
                    out.push(high << 4 | low);
                    i += 3;
                }
                _ => {
                    out.push(b'%');
                    i += 1;
                }
            },
            byte => {
                out.push(byte);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

pub(crate) fn hex_digit(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_json_escapes_non_ascii_like_json_dumps() {
        let text = python_json(&ErrorBody {
            error: "caf\u{e9} \u{1f600}".to_string(),
        });
        assert_eq!(text, "{\"error\": \"caf\\u00e9 \\ud83d\\ude00\"}");
    }

    #[test]
    fn python_json_uses_python_separators_only_outside_strings() {
        let text = python_json(&Health {
            ok: true,
            board: "builtin",
            agent: "a,b:c".to_string(),
            version: "1".to_string(),
        });
        assert_eq!(
            text,
            "{\"ok\": true, \"board\": \"builtin\", \"agent\": \"a,b:c\", \"version\": \"1\"}"
        );
    }

    #[test]
    fn query_values_are_percent_decoded_first_wins() {
        assert_eq!(
            query_value("board_id=b%31&board_id=b2", "board_id"),
            Some("b1".to_string())
        );
        assert_eq!(query_value("x=1", "board_id"), None);
        assert_eq!(query_value("board_id=a+b", "board_id"), Some("a b".into()));
    }
}
