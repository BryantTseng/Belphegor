//! JSON shapes and handlers for the board API: the read routes plus the writes
//! (`POST /api/kanban/cards`, `/comments`, `/move`, `/edit`, `/delete`,
//! `/labels`, `/links`, `/audit`), maintenance routes (settings, prompts,
//! boards, service, tasks) and the raw-body attachment upload (`/attachments`).
//!
//! Shapes and key order mirror `belphegor/web/server.py:503-623` and
//! `providers/sqlite.py::board_snapshot` / `card_detail`.

use std::collections::HashMap;
use std::sync::{Arc, Mutex, RwLock};

use axum::Router;
use axum::body::Body;
use axum::extract::{RawQuery, Request, State};
use axum::http::{HeaderMap, HeaderName, HeaderValue, Method, StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::routing::any;
use serde::Serialize;
use serde_json::{Value, json};

use crate::activity;
use crate::attachment;
use crate::boards;
use crate::catalog;
use crate::config::Config;
use crate::lifecycle;
use crate::prompt_build;
use crate::prompts;
use crate::purge;
use crate::repository::db::{self, DbError};
use crate::runner::{self, InterruptError};
use crate::settings;
use crate::settings_write;
use crate::tools;
use crate::transcript_stream;
use crate::ui_backend::{self, LogError};

#[derive(Clone)]
pub struct AppState {
    pub config: Arc<Config>,
    /// Settings snapshot; `POST /api/settings` refreshes it after a write.
    pub settings: Arc<RwLock<settings::Settings>>,
    /// Env snapshot the settings routes resolve against; a successful write
    /// merges into it (`runtime.ENV.update`) so the next GET sees the values.
    pub env: Arc<Mutex<HashMap<String, String>>>,
    /// `runtime.active_jobs()`: task id -> `run`/`plan`/`audit`. Shared with the
    /// runner, which owns the dispatch loop.
    pub active_jobs: Arc<Mutex<HashMap<String, String>>>,
    /// Task dispatch, run journal, process registry and live transcript store.
    pub runner: Arc<runner::Runner>,
    pub version: Arc<str>,
    pub build_id: Arc<str>,
    /// Console asset root served under `/static/` (`routes::static_dir`).
    pub static_dir: std::path::PathBuf,
    /// In-process pricing/catalog cache shared by `/api/models` requests.
    pub catalog: Arc<catalog::CatalogState>,
}

impl AppState {
    /// The snapshot behind the two settings GET routes.
    fn settings(&self) -> std::sync::RwLockReadGuard<'_, settings::Settings> {
        self.settings
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }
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

/// `GET /api/settings/meta` body (`ui_backend/settings.py:75-83`), in Python's
/// key order.
#[derive(Serialize)]
pub struct SettingsMeta<'a> {
    pub env_path: &'a str,
    pub config_path: &'a str,
    pub values: &'a serde_json::Map<String, Value>,
    pub secrets: &'a serde_json::Map<String, Value>,
    pub restart_keys: &'a [String],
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
    pub mode: String,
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
    /// The type the attachment is served as, so the UI can preview it inline.
    pub mime: String,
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
pub struct CardDetail {
    pub card: DetailCard,
    pub runs: Vec<serde_json::Value>,
    /// `kanban._workspace_for`: `null` when no board mode exists; otherwise
    /// `{mode, path: null, ...}` when no task directory exists yet.
    pub workspace: Option<crate::workspace_ops::WorkspaceView>,
    #[serde(skip)]
    pub board_name: String,
}

/// `{"ok": true, "card_id", "delivery", "comment_id"}` for an interrupt/stop
/// (`server.py:1312-1320` merges the service's dict under `ok`).
#[derive(Serialize)]
pub struct InterruptResponse {
    pub ok: bool,
    pub card_id: String,
    pub delivery: String,
    pub comment_id: Option<String>,
}

/// The `{"ok": true, "card": <detail card>}` envelope for card creation
/// (`server.py:1305-1311`).
#[derive(Serialize)]
pub struct CreateCardResponse {
    pub ok: bool,
    pub card: DetailCard,
}

/// `kanban.edit_card`'s `{"card", "runs", "workspace"}` merged under `ok`
/// (`server.py:1165-1168`): the same dict the card detail route returns.
#[derive(Serialize)]
pub struct EditCardResponse {
    pub ok: bool,
    #[serde(flatten)]
    pub detail: CardDetail,
}

/// The `{"ok": true}` payload every native-board write returns (`server.py:1315`).
#[derive(Serialize)]
pub struct OkResponse {
    pub ok: bool,
}

/// `{"ok": true, "label": <row>}` for a label edit (`server.py:1202-1205`).
#[derive(Serialize)]
pub struct EditLabelResponse {
    pub ok: bool,
    pub label: Label,
}

/// `{"ok": true, "deleted": <label_id>}` for a label delete
/// (`server.py:1187-1191`): the id Python echoes, not a bool.
#[derive(Serialize)]
pub struct DeleteLabelResponse {
    pub ok: bool,
    pub deleted: String,
}

/// `{"ok": true, "card_id": <id>, "deleted": true}` for a card delete
/// (`server.py:1169-1180`, `kanban.py:679`).
#[derive(Serialize)]
pub struct DeleteCardResponse {
    pub ok: bool,
    pub card_id: String,
    pub deleted: bool,
}

/// `{"ok": true, "card_id": <id>}` for a manual session reset.
#[derive(Serialize)]
pub struct ResetSessionResponse {
    pub ok: bool,
    pub card_id: String,
}

/// The `{"ok": true, "result": <scalar>}` envelope for a write whose service
/// result is not a dict (`server.py:1304-1311`).
#[derive(Serialize)]
pub struct MoveResponse {
    pub ok: bool,
    pub result: bool,
}

/// `{"ok": true, "card": <detail card>}` for a link write
/// (`server.py:1281-1283`): only the inner card is echoed, never `runs` or
/// `workspace`.
#[derive(Serialize)]
pub struct LinkResponse {
    pub ok: bool,
    pub card: DetailCard,
}

/// `{"ok": true, "attachment": <frontend shape>}` for an upload
/// (`server.py:1060-1061`, `kanban.py:1227-1249`).
#[derive(Serialize)]
pub struct UploadResponse {
    pub ok: bool,
    pub attachment: Attachment,
}

/// `{"ok": true, "unit": <payload>}` for a prompt override save
/// (`server.py:856-860`).
#[derive(Serialize)]
pub struct PromptUnitResponse {
    pub ok: bool,
    pub unit: prompts::UnitPayload,
}

/// `{"ok": true, "path", "units", "cards"}` for a reset (`server.py:865-875`).
#[derive(Serialize)]
pub struct PromptResetResponse {
    pub ok: bool,
    pub path: String,
    pub units: Vec<prompts::UnitPayload>,
    pub cards: serde_json::Map<String, Value>,
}

/// `{"ok": true, "cards"}` for a per-card extra (`server.py:882-884`).
#[derive(Serialize)]
pub struct PromptCardResponse {
    pub ok: bool,
    pub cards: serde_json::Map<String, Value>,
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

    pub fn forbidden(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::FORBIDDEN,
            message: message.into(),
        }
    }

    pub fn conflict(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::CONFLICT,
            message: message.into(),
        }
    }

    pub fn not_found(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::NOT_FOUND,
            message: message.into(),
        }
    }

    fn from_db(err: DbError) -> Self {
        match err {
            // `server.py:264-271`: ValueError -> 400, everything else -> 500.
            DbError::Value(message) => Self::bad_request(message),
            // A KeyError answers 404 with `str(exc)`, which Python renders as the
            // repr of the exception's single argument (so it keeps its quotes).
            DbError::Key(message) => Self {
                status: StatusCode::NOT_FOUND,
                message: format!("'{message}'"),
            },
            DbError::Db(err) => Self::internal(err.to_string()),
            DbError::Io(err) => Self::internal(err.to_string()),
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
    crate::status::init_start_time();
    Router::new()
        .route("/health", any(health))
        .route("/api/status", any(crate::status::status_route))
        .route("/api/tasks", any(tasks))
        .route("/api/logs", any(logs))
        .route("/api/settings", any(settings_payload))
        .route("/api/settings/meta", any(settings_meta))
        .route("/api/prompts", any(prompts_route))
        .route("/api/prompts/reset", any(prompts_reset_route))
        .route("/api/prompts/card", any(prompts_card_route))
        .route("/api/boards", any(boards_route))
        .route("/api/service", any(service_route))
        .route("/api/tasks/delete", any(delete_tasks_route))
        .route("/api/tools", any(access_tools))
        .route("/api/models", any(models))
        .route("/api/prompts/preview", any(prompts_preview))
        .route("/api/kanban/boards", any(kanban_boards))
        .route("/api/kanban/board", any(kanban_board))
        .route("/api/kanban/card", any(kanban_card))
        .route("/api/kanban/cards", any(create_card))
        .route("/api/kanban/edit", any(edit_card))
        .route("/api/kanban/delete", any(delete_card))
        .route("/api/kanban/labels", any(labels))
        .route("/api/kanban/audit", any(audit_card))
        .route("/api/kanban/comments", any(comments))
        .route("/api/kanban/move", any(move_card))
        .route("/api/kanban/interrupt", any(interrupt))
        .route("/api/kanban/stop", any(stop))
        .route("/api/kanban/reset-session", any(reset_session))
        .route("/mcp", any(crate::mcp::mcp_route))
        .route("/api/kanban/activity", any(activity_route))
        .route("/api/kanban/transcript", any(transcript_route))
        .route(
            "/api/kanban/transcript/stream",
            any(transcript_stream_route),
        )
        .route("/api/kanban/links", any(links))
        .route("/api/kanban/pr-sync", any(pr_sync_route))
        .route("/api/kanban/attachments", any(attachments))
        .route("/api/kanban/attachment", any(attachment_get))
        .route("/access", any(crate::signed_routes::access_route))
        .route("/proceed", any(crate::signed_routes::proceed_route))
        .route("/setup", any(crate::signed_routes::setup_route))
        .route("/report", any(crate::report_routes::report_page_route))
        .route(
            "/api/kanban/report",
            any(crate::report_routes::report_api_route),
        )
        .route(
            "/api/kanban/access",
            any(crate::signed_routes::access_api_route),
        )
        .fallback(crate::routes::fallback)
        .with_state(state)
}

async fn health(State(state): State<AppState>, method: Method) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    JsonBody(
        StatusCode::OK,
        Health {
            ok: true,
            board: "builtin",
            agent: state.runner.runtime().live_agent(),
            version: state.version.to_string(),
        },
    )
    .into_response()
}

async fn kanban_boards(State(state): State<AppState>, method: Method) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    match boards(State(state)).await {
        Ok(body) => body.into_response(),
        Err(err) => err.into_response(),
    }
}

async fn kanban_board(State(state): State<AppState>, method: Method, query: RawQuery) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    match board(State(state), query).await {
        Ok(body) => body.into_response(),
        Err(err) => err.into_response(),
    }
}

async fn kanban_card(State(state): State<AppState>, method: Method, query: RawQuery) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    match card(State(state), query).await {
        Ok(body) => body.into_response(),
        Err(err) => err.into_response(),
    }
}

// ---------------------------------------------------------------------------
// Runner overlays and live transcript routes (Phase 3)
// ---------------------------------------------------------------------------

/// `liveness.active_kind(cid) or ("queued" if cid in jobs.queued_ids() else None)`
/// (`kanban.py:468-470`).
fn card_active(state: &AppState, card_id: &str) -> Option<String> {
    state.runner.active_kind(card_id).or_else(|| {
        state
            .runner
            .queued_ids()
            .contains(card_id)
            .then(|| "queued".to_string())
    })
}

/// `_last_run_status` (`kanban.py:445-462`): newest journaled status, degraded to
/// `None` when the journal has nothing to say.
fn newest_run_status(state: &AppState, card_id: &str) -> Option<String> {
    state
        .runner
        .journal()
        .list_runs(card_id)
        .first()
        .and_then(|run| run.get("status"))
        .and_then(Value::as_str)
        .filter(|status| !status.is_empty())
        .map(str::to_string)
}

/// `_runs_for` (`kanban.py:426-442`), in Python's key order.
fn runs_for(state: &AppState, card_id: &str, session_id: Option<&str>) -> Vec<Value> {
    let mut runs = Vec::new();
    if let Some(kind) = state.runner.active_kind(card_id) {
        runs.push(json!({
            "id": card_id,
            "kind": kind,
            "status": "active",
            "active": true,
        }));
    } else if state.runner.queued_ids().contains(card_id) {
        runs.push(json!({
            "id": card_id,
            "kind": "queued",
            "status": "queued",
            "active": true,
        }));
    }
    if let Some(session_id) = session_id.filter(|value| !value.is_empty()) {
        runs.push(json!({
            "session_id": session_id,
            "kind": "session",
            "status": "attached",
            "active": false,
        }));
    }
    runs
}

fn stamp_card(state: &AppState, card: &mut DetailCard) {
    card.active = card_active(state, &card.core.id);
    card.last_run_status = newest_run_status(state, &card.core.id);
}

fn stamp_detail(state: &AppState, detail: &mut CardDetail) {
    stamp_card(state, &mut detail.card);
    detail.runs = runs_for(
        state,
        &detail.card.core.id,
        detail.card.core.session_id.as_deref(),
    );
    let labels: Vec<String> = detail
        .card
        .core
        .labels
        .iter()
        .map(|label| label.title.clone())
        .collect();
    detail.workspace = crate::workspace_ops::workspace_for(
        &state.config,
        &detail.card.core.id,
        &detail.card.core.title,
        &detail.board_name,
        &labels,
    );
}

/// `POST /api/kanban/interrupt` (`server.py:1295-1320`): `kanban.interrupt`
/// (`kanban.py:1074-1135`) steers a fresh turn, or stops with no text.
pub(crate) async fn interrupt(State(state): State<AppState>, request: Request) -> Response {
    interrupt_route(state, request, false).await
}

/// The legacy stop endpoint: the same service call, never steered.
pub(crate) async fn stop(State(state): State<AppState>, request: Request) -> Response {
    interrupt_route(state, request, true).await
}

async fn interrupt_route(state: AppState, request: Request, force_stop: bool) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let card_id = py_text(data.get("card_id"));
    if card_id.is_empty() {
        return ApiError::bad_request("card_id is required").into_response();
    }
    // The type gate runs before the stop route drops the text (`server.py:1301-1307`).
    let text = match data.get("text") {
        None | Some(Value::Null) => None,
        Some(Value::String(text)) => Some(text.as_str()),
        Some(_) => return ApiError::bad_request("text must be a string").into_response(),
    };
    let text = if force_stop { None } else { text };
    match state.runner.interrupt(&card_id, text) {
        Ok(result) => JsonBody(
            StatusCode::OK,
            InterruptResponse {
                ok: true,
                card_id: result.card_id,
                delivery: result.delivery,
                comment_id: result.comment_id,
            },
        )
        .into_response(),
        Err(err) => interrupt_error(&err).into_response(),
    }
}

fn interrupt_error(err: &InterruptError) -> ApiError {
    match err.status_code() {
        400 => ApiError::bad_request(err.message()),
        404 => ApiError::not_found(err.message()),
        409 => ApiError::conflict(err.message()),
        _ => ApiError::internal(err.message()),
    }
}

/// The `card_id`/`node_id`/`after`/`limit`/`tail`/`updated_after` query snapshot
/// shared by `/api/kanban/transcript` and its SSE variant (`server.py:297-330`,
/// `661-717`).
struct TranscriptQuery {
    card_id: String,
    node_id: String,
    after: i64,
    limit: i64,
    tail: bool,
    updated_after: Option<i64>,
}

fn transcript_query(raw: &str, default_limit: i64) -> Result<TranscriptQuery, ApiError> {
    let card_id = query_value(raw, "card_id")
        .unwrap_or_default()
        .trim()
        .to_string();
    let node_id = query_value(raw, "node_id")
        .unwrap_or_default()
        .trim()
        .to_string();
    if card_id.is_empty() || node_id.is_empty() {
        return Err(ApiError::bad_request("card_id and node_id are required"));
    }
    let after = match query_value(raw, "after") {
        Some(raw) => py_int(&raw)
            .ok_or_else(|| ApiError::bad_request("after must be an integer"))?
            .max(0),
        None => 0,
    };
    let limit = match query_value(raw, "limit") {
        Some(raw) => {
            py_int(&raw).ok_or_else(|| ApiError::bad_request("limit must be an integer"))?
        }
        None => default_limit,
    };
    let limit = limit.clamp(1, activity::MAX_LIMIT);
    let tail = matches!(
        query_value(raw, "tail")
            .unwrap_or_default()
            .trim()
            .to_lowercase()
            .as_str(),
        "1" | "true" | "yes" | "on"
    );
    let updated_after = match query_value(raw, "updated_after") {
        None => None,
        Some(raw) => {
            let value = py_int(&raw).ok_or_else(|| {
                ApiError::bad_request("updated_after must be a non-negative integer")
            })?;
            if value < 0 {
                return Err(ApiError::bad_request(
                    "updated_after must be a non-negative integer",
                ));
            }
            Some(value)
        }
    };
    Ok(TranscriptQuery {
        card_id,
        node_id,
        after,
        limit,
        tail,
        updated_after,
    })
}

/// The card's session footer, resolved through the card detail like
/// `kanban.card(...).get("session_id")` (`server.py:316-318`, `645-648`).
async fn card_session(state: &AppState, card_id: &str) -> Result<Option<String>, ApiError> {
    let attachments_dir = state.config.attachments_dir.clone();
    let card_id = card_id.to_string();
    let detail = with_db(state.config.db_path.clone(), move |conn| {
        db::card(conn, &card_id, &attachments_dir)
    })
    .await?;
    Ok(detail.card.core.session_id)
}

async fn transcript_page(state: &AppState, query: &TranscriptQuery) -> Result<Value, ApiError> {
    let session_id = card_session(state, &query.card_id).await?;
    let active = state.runner.active_kind(&query.card_id).is_some();
    let config = state.runner.runtime().live_snapshot().config(&state.config);
    let store = Arc::clone(state.runner.live());
    let card_id = query.card_id.clone();
    let node_id = query.node_id.clone();
    let after = query.after;
    let limit = query.limit;
    let tail = query.tail;
    let updated_after = query.updated_after;
    tokio::task::spawn_blocking(move || {
        activity::read_transcript(
            &card_id,
            &node_id,
            &config.agent,
            &config.state_root,
            &config.logs_dir(),
            active,
            after,
            limit,
            Some(&card_id),
            session_id.as_deref(),
            tail,
            updated_after,
            Some(store.as_ref()),
        )
    })
    .await
    .map_err(|err| ApiError::internal(format!("transcript task failed: {err}")))
}

/// `GET /api/kanban/transcript` (`server.py:661-717`).
async fn transcript_route(
    State(state): State<AppState>,
    method: Method,
    RawQuery(query): RawQuery,
) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    let params = match transcript_query(query.as_deref().unwrap_or(""), 2000) {
        Ok(params) => params,
        Err(err) => return err.into_response(),
    };
    match transcript_page(&state, &params).await {
        Ok(page) => JsonBody(StatusCode::OK, page).into_response(),
        Err(err) => err.into_response(),
    }
}

/// `GET /api/kanban/transcript/stream` (`server.py:297-337`): snapshot read,
/// then SSE frames until `done` or the client disconnects.
async fn transcript_stream_route(
    State(state): State<AppState>,
    method: Method,
    RawQuery(query): RawQuery,
) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    let params = match transcript_query(query.as_deref().unwrap_or(""), 200) {
        Ok(params) => params,
        Err(err) => return err.into_response(),
    };
    let snapshot = match transcript_page(&state, &params).await {
        Ok(snapshot) => snapshot,
        Err(err) => return err.into_response(),
    };
    let body = sse_body(Arc::clone(state.runner.live()), &params.node_id, snapshot);
    (
        StatusCode::OK,
        [
            (header::CONTENT_TYPE, "text/event-stream"),
            (header::CACHE_CONTROL, "no-cache"),
            (header::CONNECTION, "close"),
            (HeaderName::from_static("x-accel-buffering"), "no"),
        ],
        body,
    )
        .into_response()
}

/// One background thread drains the synchronous SSE iterator into a bounded
/// tokio channel; dropping the response body closes the receiver, the next send
/// fails and the thread unsubscribes (`server.py:328-337`).
fn sse_body(
    store: Arc<crate::live_transcript::LiveTranscriptStore>,
    node_id: &str,
    snapshot: Value,
) -> Body {
    let (sender, receiver) = tokio::sync::mpsc::channel::<Vec<u8>>(64);
    let node_id = node_id.to_string();
    std::thread::spawn(move || {
        let mut stream = transcript_stream::transcript_stream_events(
            Some(store),
            &node_id,
            &snapshot,
            transcript_stream::SSE_PING_SECONDS,
        );
        while let Some(frame) = stream.next_frame() {
            if sender.blocking_send(frame).is_err() {
                break;
            }
        }
    });
    let frames = futures_util::stream::unfold(receiver, |mut receiver| async move {
        receiver
            .recv()
            .await
            .map(|frame| (Ok::<Vec<u8>, std::convert::Infallible>(frame), receiver))
    });
    Body::from_stream(frames)
}

/// `GET /api/kanban/activity` (`server.py:634-652`): the card's run history and
/// agent tree, live transcript included.
async fn activity_route(
    State(state): State<AppState>,
    method: Method,
    RawQuery(query): RawQuery,
) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    let card_id = query_value(query.as_deref().unwrap_or(""), "card_id")
        .unwrap_or_default()
        .trim()
        .to_string();
    if card_id.is_empty() {
        return ApiError::bad_request("card_id is required").into_response();
    }
    let session_id = match card_session(&state, &card_id).await {
        Ok(session_id) => session_id,
        Err(err) => return err.into_response(),
    };
    let active = state.runner.active_kind(&card_id).is_some();
    let snapshot = state.runner.runtime().live_snapshot();
    let config = snapshot.config(&state.config);
    let env = snapshot.env.clone();
    let store = Arc::clone(state.runner.live());
    let run_card_id = card_id.clone();
    let built = tokio::task::spawn_blocking(move || {
        let mut activity = activity::build_activity(
            &run_card_id,
            session_id.as_deref(),
            &config.agent,
            &config.state_root,
            &config.logs_dir(),
            active,
            Some(&run_card_id),
            Some(store.as_ref()),
        );
        activity::estimate_node_costs(&mut activity, &env);
        activity
    })
    .await;
    match built {
        Ok(value) => JsonBody(StatusCode::OK, value).into_response(),
        Err(err) => ApiError::internal(format!("activity task failed: {err}")).into_response(),
    }
}

/// `GET /api/tasks` (`server.py:534-537`): `overview.tasks_overview(force)`
/// (`overview.py:100-111`).
///
/// Python caches the walk for 15s, so `force=1` only bypasses that cache: this
/// port walks every request and accepts the parameter without reading it.
async fn tasks(State(state): State<AppState>, method: Method) -> Response {
    if method != Method::GET {
        // Python's route table only lists GET, so every other method answers
        // the bare 404 (`server.py:455-466`).
        return StatusCode::NOT_FOUND.into_response();
    }
    let root = state.config.tasks_root.clone();
    match tokio::task::spawn_blocking(move || ui_backend::tasks_overview(&root)).await {
        Ok(overview) => JsonBody(StatusCode::OK, overview).into_response(),
        Err(err) => ApiError::internal(format!("tasks walk failed: {err}")).into_response(),
    }
}

/// `GET /api/logs` (`server.py:576-590`): the recent `*.jsonl` list, or one
/// session log's tail when `id` is given.
async fn logs(
    State(state): State<AppState>,
    method: Method,
    RawQuery(query): RawQuery,
) -> Response {
    if method != Method::GET {
        // Same as `/api/tasks`: bare 404 for every non-GET (`server.py:455-466`).
        return StatusCode::NOT_FOUND.into_response();
    }
    let raw = query.as_deref().unwrap_or("");
    // `sid = (qs.get("id") or [""])[0]`: not stripped, `read_log_tail` does it.
    let session_id = query_value(raw, "id").unwrap_or_default();
    let logs_dir = state.config.logs_dir();
    if session_id.is_empty() {
        let limit = ui_backend::RECENT_LOG_LIMIT;
        let listed =
            tokio::task::spawn_blocking(move || ui_backend::list_recent_logs(&logs_dir, limit))
                .await;
        return match listed {
            Ok(recent_logs) => {
                JsonBody(StatusCode::OK, ui_backend::RecentLogs { recent_logs }).into_response()
            }
            Err(err) => ApiError::internal(format!("log listing failed: {err}")).into_response(),
        };
    }
    // `int((qs.get("tail") or ["200"])[0])`, with `ValueError` -> 200.
    let tail = query_value(raw, "tail")
        .as_deref()
        .and_then(py_int)
        .unwrap_or(ui_backend::DEFAULT_LOG_TAIL);
    let read = tokio::task::spawn_blocking(move || {
        ui_backend::read_log_tail(&logs_dir, &session_id, tail)
    })
    .await;
    match read {
        Ok(Ok(tail)) => JsonBody(StatusCode::OK, tail).into_response(),
        Ok(Err(LogError::Invalid(message))) => ApiError::bad_request(message).into_response(),
        Ok(Err(LogError::NotFound(message))) => ApiError::not_found(message).into_response(),
        Ok(Err(LogError::Failed(message))) => ApiError::internal(message).into_response(),
        Err(err) => ApiError::internal(format!("log read failed: {err}")).into_response(),
    }
}

/// `GET` / `POST /api/settings` (`server.py:540-541`, `816-847`,
/// `ui_backend/settings.py:35-41`): the editable keys, or a validated write that
/// persists `config.toml`, merges the values into the env map and refreshes the
/// snapshot. Only `restarting` echoes the request flag; the process never
/// restarts here.
async fn settings_payload(State(state): State<AppState>, request: Request) -> Response {
    if request.method() == Method::GET {
        return JsonBody(StatusCode::OK, state.settings().editable.clone()).into_response();
    }
    if request.method() != Method::POST {
        // Same bare 404 as `/api/tasks` (`server.py:455-466`).
        return StatusCode::NOT_FOUND.into_response();
    }
    let bytes = match read_declared_body(request).await {
        Ok(bytes) => bytes,
        Err(err) => return err.into_response(),
    };
    let text = match decode_utf8(&bytes) {
        Ok(text) => text,
        Err(message) => return ApiError::bad_request(message).into_response(),
    };
    let data: Value = match serde_json::from_str(&text) {
        Ok(data) => data,
        Err(err) => {
            return ApiError::bad_request(python_json_error(&err, &text)).into_response();
        }
    };
    let raw_settings = match data
        .as_object()
        .and_then(|object| object.get("settings"))
        .and_then(Value::as_object)
    {
        Some(settings) => settings,
        None => {
            return ApiError::bad_request("Expected JSON object with 'settings'").into_response();
        }
    };
    let restart = data.get("restart").is_some_and(|value| !py_falsy(value));
    let (config_path, env_path, env_snapshot) = {
        let env = state
            .env
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        (
            settings::config_path(&env),
            settings::env_path(&env),
            env.clone(),
        )
    };
    let response = match settings_write::update_settings_with_db(
        &config_path,
        &env_path,
        &state.config.db_path,
        &env_snapshot,
        raw_settings,
        restart,
    ) {
        Ok(response) => response,
        Err(message) => return ApiError::bad_request(message).into_response(),
    };
    {
        let mut env = state
            .env
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        settings::merge_updates_into_env(&mut env, &response.updated);
        let mut snapshot = state
            .settings
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        snapshot.refresh_with_db(&env, &state.config.db_path);
    }
    state.runner.runtime().refresh_live_settings();
    JsonBody(StatusCode::OK, response).into_response()
}

/// `GET /api/tools` (`server.py:538-539`, `tools/__init__.py:116-157`): the
/// declared access tools in config order with their `check` state.
async fn access_tools(State(state): State<AppState>, method: Method) -> Response {
    if method != Method::GET {
        // Same bare 404 as `/api/tasks` (`server.py:455-466`).
        return StatusCode::NOT_FOUND.into_response();
    }
    let tools = tools::list_tools(&state.config.config_file).await;
    JsonBody(StatusCode::OK, tools).into_response()
}

/// `GET /api/models`: provider model catalogs and catalog provenance.
async fn models(State(state): State<AppState>, method: Method) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    let snapshot = state.runner.runtime().live_snapshot();
    let config = snapshot.config(&state.config);
    let response = catalog::models_response(&state.catalog, &config, &snapshot.env).await;
    JsonBody(StatusCode::OK, response).into_response()
}

/// `GET /api/prompts/preview?card_id=` (`server.py:568-576`,
/// `belphegor/prompt_build.py::preview_prompts`): the exact prompt a new session
/// would receive, or a synthetic example when no card id is given.
async fn prompts_preview(
    State(state): State<AppState>,
    method: Method,
    RawQuery(query): RawQuery,
) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    let raw = query.as_deref().unwrap_or("");
    let card_id = query_value(raw, "card_id")
        .map(|raw| db::py_strip(&raw).to_string())
        .filter(|id| !id.is_empty());
    let live_config = state.runner.runtime().live_snapshot().config(&state.config);
    match prompt_build::preview_prompts(&live_config, card_id.as_deref()) {
        Ok(response) => JsonBody(StatusCode::OK, response).into_response(),
        Err(message) => ApiError::bad_request(message).into_response(),
    }
}

/// `GET /api/settings/meta` (`server.py:542-543`, `ui_backend/settings.py:75-83`):
/// every non-secret value, the two secret status booleans, and the sorted restart
/// keys.
async fn settings_meta(State(state): State<AppState>, method: Method) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    let settings = state.settings();
    JsonBody(
        StatusCode::OK,
        SettingsMeta {
            env_path: &settings.env_path,
            config_path: &settings.config_path,
            values: &settings.values,
            secrets: &settings.secrets,
            restart_keys: &settings.restart_keys,
        },
    )
    .into_response()
}

/// `GET` / `POST /api/prompts` (`server.py:559-566`, `848-860`): the unit list,
/// or one override save. GET answers the payload directly (no `ok` wrapper).
async fn prompts_route(State(state): State<AppState>, request: Request) -> Response {
    if request.method() == Method::GET {
        let path = state.config.prompts_file.clone();
        return JsonBody(StatusCode::OK, prompts::list_prompts(&path)).into_response();
    }
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let unit_id = py_text(data.get("id"));
    if unit_id.is_empty() {
        return ApiError::bad_request("id is required").into_response();
    }
    let Some(Value::String(text)) = data.get("text") else {
        return ApiError::bad_request("text must be a string").into_response();
    };
    match prompts::save_override(&state.config.prompts_file, &unit_id, text) {
        Ok(unit) => JsonBody(StatusCode::OK, PromptUnitResponse { ok: true, unit }).into_response(),
        Err(message) => ApiError::bad_request(message).into_response(),
    }
}

/// `POST /api/prompts/reset` (`server.py:861-877`): `all is true` clears every
/// override, anything else resets the named unit and answers the full state.
async fn prompts_reset_route(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let path = &state.config.prompts_file;
    if data.get("all") == Some(&Value::Bool(true)) {
        if let Err(message) = prompts::reset_all(path) {
            return ApiError::bad_request(message).into_response();
        }
    } else {
        let unit_id = py_text(data.get("id"));
        if unit_id.is_empty() {
            return ApiError::bad_request("id or all=true is required").into_response();
        }
        if let Err(message) = prompts::reset_override(path, &unit_id) {
            return ApiError::bad_request(message).into_response();
        }
    }
    JsonBody(
        StatusCode::OK,
        PromptResetResponse {
            ok: true,
            path: prompts::store_path_string(path),
            units: prompts::list_units(path),
            cards: prompts::list_cards(path),
        },
    )
    .into_response()
}

/// `POST /api/prompts/card` (`server.py:878-885`): save or blank-delete one
/// card's prompt extra and answer the card map.
async fn prompts_card_route(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let card_id = py_text(data.get("card_id"));
    if card_id.is_empty() {
        return ApiError::bad_request("card_id is required").into_response();
    }
    let Some(Value::String(text)) = data.get("text") else {
        return ApiError::bad_request("text must be a string").into_response();
    };
    let path = &state.config.prompts_file;
    if let Err(message) = prompts::set_card_extra(path, &card_id, text) {
        return ApiError::bad_request(message).into_response();
    }
    JsonBody(
        StatusCode::OK,
        PromptCardResponse {
            ok: true,
            cards: prompts::list_cards(path),
        },
    )
    .into_response()
}

/// `GET /api/boards` (`server.py:530-533`): the board/repo dashboard; every
/// other method falls through to the existing `POST /api/boards` handler
/// (which answers a bare 404 for anything but POST).
async fn boards_route(State(state): State<AppState>, request: Request) -> Response {
    if request.method() == Method::GET {
        let config = state.config.clone();
        return match tokio::task::spawn_blocking(move || crate::overview::boards_overview(&config))
            .await
        {
            Ok(payload) => JsonBody(StatusCode::OK, payload).into_response(),
            Err(err) => {
                ApiError::internal(format!("boards overview failed: {err}")).into_response()
            }
        };
    }
    create_board_route(State(state), request).await
}

/// `POST /api/boards` (`server.py:903-917`): create a board, plus a git repo
/// under the repos root for worktree mode. Python's raw `json.loads` here means
/// an empty body is `{}` while malformed JSON answers the decoder text directly.
async fn create_board_route(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    let bytes = match read_declared_body(request).await {
        Ok(bytes) => bytes,
        Err(err) => return err.into_response(),
    };
    let text = match decode_utf8(&bytes) {
        Ok(text) => text,
        Err(message) => return ApiError::bad_request(message).into_response(),
    };
    let source = if text.is_empty() { "{}" } else { text.as_str() };
    let data: Value = match serde_json::from_str(source) {
        Ok(data) => data,
        Err(err) => {
            return ApiError::bad_request(python_json_error(&err, source)).into_response();
        }
    };
    let config = state.config.clone();
    let result = tokio::task::spawn_blocking(move || {
        boards::handle_create_board(
            &data,
            &config.repos_root,
            &config.tasks_root,
            &config.db_path,
            &config.public_url,
            &config.trigger_label,
        )
    })
    .await;
    match result {
        Ok((status, body)) => json_value(status, body),
        Err(err) => ApiError::internal(format!("create board failed: {err}")).into_response(),
    }
}

/// `POST /api/service` (`server.py:918-926`): report the restart/stop message
/// and request a graceful drain with the matching shutdown reason.
async fn service_route(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    let bytes = match read_declared_body(request).await {
        Ok(bytes) => bytes,
        Err(err) => return err.into_response(),
    };
    let text = match decode_utf8(&bytes) {
        Ok(text) => text,
        Err(message) => return ApiError::bad_request(message).into_response(),
    };
    let data: Value = match serde_json::from_str(&text) {
        Ok(data) => data,
        Err(err) => {
            return ApiError::bad_request(python_json_error(&err, &text)).into_response();
        }
    };
    let (status, body) = boards::handle_service_with_runtime(state.runner.runtime(), &data);
    json_value(status, body)
}

/// `POST /api/kanban/pr-sync` (`server.py:1074-1122`): force a PR link sync
/// for one card and return the persisted links plus non-secret sync metadata.
async fn pr_sync_route(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let card_value = data
        .get("card_id")
        .filter(|value| !py_falsy(value))
        .or_else(|| data.get("task_id").filter(|value| !py_falsy(value)));
    let card_id = match crate::reports::validate_id(&py_str(card_value), "card_id") {
        Ok(card_id) => card_id,
        Err(message) => return ApiError::bad_request(message).into_response(),
    };
    let runtime = Arc::clone(state.runner.runtime());
    let requested_id = card_id.clone();
    let result = tokio::task::spawn_blocking(move || {
        let task = match runtime.board.load_task(&card_id) {
            Ok(task) => task,
            Err(_) => {
                return (404, json!({"error": "card not found"}));
            }
        };
        let row = crate::preview_support::TaskRow {
            id: task.id.clone(),
            title: task.title.clone(),
            description: task.description.clone(),
            board_name: task.board_name.clone(),
            labels: task
                .labels
                .iter()
                .map(|label| label.title.clone())
                .collect(),
        };
        let preview = crate::preview_support::preview_workspace(&runtime.config, &row);
        let repo_ctx = preview
            .repo_ctx
            .as_ref()
            .map(|ctx| pr_repo_ctx_from_preview(&preview.cwd, ctx));
        let reports_dir = runtime.config.state_root.join("reports");
        let links = crate::pr_links::sync_pr_links(
            &card_id,
            &reports_dir,
            Some(&runtime.config.tasks_root),
            repo_ctx.as_ref(),
            Some(&preview.cwd),
            true,
            Some(&runtime.env),
            None,
            None,
        );
        let sync_state = crate::pr_links::load_pr_link_state(&reports_dir, &card_id);
        let mut pr_sync = serde_json::Map::new();
        pr_sync.insert(
            "last_checked_at".to_string(),
            sync_state
                .last_checked_at
                .map(Value::String)
                .unwrap_or(Value::Null),
        );
        pr_sync.insert(
            "last_error".to_string(),
            sync_state
                .last_error
                .map(Value::String)
                .unwrap_or(Value::Null),
        );
        let mut body = serde_json::Map::new();
        body.insert("ok".to_string(), Value::Bool(true));
        body.insert("card_id".to_string(), Value::String(requested_id));
        body.insert("links".to_string(), Value::Array(links));
        body.insert("pr_sync".to_string(), Value::Object(pr_sync));
        (200, Value::Object(body))
    })
    .await;
    match result {
        Ok((status, body)) => json_value(status, body),
        Err(_) => ApiError::internal("PR sync failed").into_response(),
    }
}

fn pr_repo_ctx_from_preview(
    cwd: &std::path::Path,
    ctx: &crate::preview_support::RepoCtx,
) -> crate::pr_links::PrRepoCtx {
    let mut repos = Vec::new();
    if ctx.multi_repo {
        for repo in &ctx.repos {
            repos.push(crate::pr_links::PrRepoEntry {
                worktree: Some(cwd.join(&repo.name)),
                repo_path: None,
                branch: Some(repo.branch.clone()),
            });
        }
    }
    crate::pr_links::PrRepoCtx {
        branch: Some(ctx.branch.clone()),
        repo_path: None,
        repos,
    }
}

/// `POST /api/tasks/delete` (`server.py:927-975`): delete one task directory or
/// all of them after the active-run checks, then answer the fresh overview.
async fn delete_tasks_route(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    let bytes = match read_declared_body(request).await {
        Ok(bytes) => bytes,
        Err(err) => return err.into_response(),
    };
    let text = match decode_utf8(&bytes) {
        Ok(text) => text,
        // `except Exception: Invalid JSON body` also covers an undecodable body.
        Err(_) => return ApiError::bad_request("Invalid JSON body").into_response(),
    };
    let source = if text.is_empty() { "{}" } else { text.as_str() };
    let data: Value = match serde_json::from_str(source) {
        Ok(data) => data,
        Err(_) => return ApiError::bad_request("Invalid JSON body").into_response(),
    };
    let active = state
        .active_jobs
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .clone();
    let tasks_root = state.config.tasks_root.clone();
    let result = tokio::task::spawn_blocking(move || {
        ui_backend::handle_delete_task_dirs(&data, &active, &tasks_root)
    })
    .await;
    match result {
        Ok((status, body)) => json_value(status, body),
        Err(err) => ApiError::internal(format!("task delete failed: {err}")).into_response(),
    }
}

/// Wrap an already-ordered `(status, body)` pair from the maintenance handlers.
fn json_value(status: u16, body: Value) -> Response {
    JsonBody(
        StatusCode::from_u16(status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
        body,
    )
    .into_response()
}

pub(crate) async fn boards(
    State(state): State<AppState>,
) -> Result<JsonBody<BoardsResponse>, ApiError> {
    let public_url = state.config.public_url.clone();
    let boards = with_db(state.config.db_path.clone(), move |conn| {
        db::boards(conn, &public_url)
    })
    .await?;
    Ok(JsonBody(StatusCode::OK, BoardsResponse { boards }))
}

pub(crate) async fn board(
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
    let mut snapshot = with_db(state.config.db_path.clone(), move |conn| {
        db::board(conn, &board_id, &trigger_label, &build_id)
    })
    .await?;
    snapshot.mode = crate::preview_support::board_workspace_mode(&state.config, &snapshot.name)
        .ok()
        .flatten()
        .unwrap_or_else(|| "scratch".to_string());
    for card in &mut snapshot.cards {
        card.active = card_active(&state, &card.core.id);
    }
    Ok(JsonBody(StatusCode::OK, snapshot))
}

pub(crate) async fn card(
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
    let mut detail = with_db(state.config.db_path.clone(), move |conn| {
        db::card(conn, &card_id, &attachments_dir)
    })
    .await?;
    stamp_detail(&state, &mut detail);
    Ok(JsonBody(StatusCode::OK, detail))
}

/// `POST /api/kanban/cards` (`server.py:1133-1148`): `kanban.create_card`
/// (`kanban.py:508-545`) -> the provider's `create_card` + `add_label`
/// (`sqlite.py:2203-2249`, `1246-1291`).
///
/// Python also enqueues a run when the card carries the trigger label
/// (`kanban.py:534-535`); the job queue stays in the Python runner (Phase 3), so
/// this route only writes the card and its labels.
pub(crate) async fn create_card(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let board_id = py_text(data.get("board_id"));
    let list_id = py_text(data.get("list_id"));
    let title = py_text(data.get("title"));
    if board_id.is_empty() || list_id.is_empty() || title.is_empty() {
        return ApiError::bad_request("board_id, list_id and title are required").into_response();
    }
    let labels = match data.get("labels") {
        None | Some(Value::Null) => Vec::new(),
        Some(Value::Array(items)) => normalize_labels(items),
        Some(_) => return ApiError::bad_request("labels must be a list").into_response(),
    };
    let blocker_ids = match data.get("blocker_ids") {
        None | Some(Value::Null) => Vec::new(),
        Some(Value::Array(items)) => {
            let mut ids: Vec<String> = Vec::with_capacity(items.len());
            for item in items {
                let Value::String(raw) = item else {
                    return ApiError::bad_request(
                        "blocker_ids must be a list of non-empty strings",
                    )
                    .into_response();
                };
                let id = db::py_strip(raw);
                if id.is_empty() {
                    return ApiError::bad_request(
                        "blocker_ids must be a list of non-empty strings",
                    )
                    .into_response();
                }
                if !ids.iter().any(|existing| existing.as_str() == id) {
                    ids.push(id.to_string());
                }
            }
            ids
        }
        Some(_) => {
            return ApiError::bad_request("blocker_ids must be a list of non-empty strings")
                .into_response();
        }
    };
    // `str(data.get("description") or "")` is not stripped (`server.py:1146`).
    let description = py_str(data.get("description"));
    let trigger_label = state.config.trigger_label.clone();
    let requested_trigger = labels.iter().any(|(title, _)| title == &trigger_label);
    let attachments_dir = state.config.attachments_dir.clone();
    let created = with_write_db(state.config.db_path.clone(), move |conn| {
        db::create_card(
            conn,
            &board_id,
            &list_id,
            &title,
            &description,
            &labels,
            &blocker_ids,
            &attachments_dir,
        )
        .map_err(link_error)
    })
    .await;
    match created {
        Ok(mut card) => {
            let present_trigger = card
                .core
                .labels
                .iter()
                .any(|label| label.title == trigger_label);
            let card_id = card.core.id.clone();
            if requested_trigger || present_trigger {
                state.runner.enqueue_once(&card_id);
            }
            stamp_card(&state, &mut card);
            JsonBody(StatusCode::OK, CreateCardResponse { ok: true, card }).into_response()
        }
        Err(err) => err.into_response(),
    }
}

/// `_normalize_labels` (`kanban.py:491-505`): each entry becomes a
/// `(title, color)` pair — dicts read `title`/`name` + `color`, arrays read
/// `[title, color]`, anything else is its own title — and a blank title is
/// dropped. Entries are not validated further: label creation is the provider's.
fn normalize_labels(labels: &[Value]) -> Vec<(String, String)> {
    const DEFAULT_COLOR: &str = "4f7cff";
    let mut out = Vec::new();
    for raw in labels {
        let (title, color) = match raw {
            Value::Object(map) => {
                // `str(raw.get("title") or raw.get("name") or "")`: Python's `or`
                // skips falsy values, so `{"title": 0, "name": "x"}` names "x".
                let title = match (map.get("title"), map.get("name")) {
                    (Some(value), _) if !py_falsy(value) => py_repr(value),
                    (_, Some(value)) if !py_falsy(value) => py_repr(value),
                    _ => String::new(),
                };
                let color = match map.get("color") {
                    Some(value) if !py_falsy(value) => py_repr(value),
                    _ => DEFAULT_COLOR.to_string(),
                };
                (title, color)
            }
            Value::Array(items) if !items.is_empty() => {
                let title = py_str(Some(&items[0]));
                // `str(raw[1] if len(raw) > 1 else "4f7cff")` has no `or`, so an
                // explicit `null` color is Python's "None".
                let color = match items.get(1) {
                    Some(value) => py_repr(value),
                    None => DEFAULT_COLOR.to_string(),
                };
                (title, color)
            }
            other => (py_str(Some(other)), DEFAULT_COLOR.to_string()),
        };
        let title = db::py_strip(&title).to_string();
        if !title.is_empty() {
            out.push((title, color));
        }
    }
    out
}

/// `POST /api/kanban/comments` (`server.py:1229-1240`), the first Phase-2 write.
///
/// Replaces `kanban.comment` (`kanban.py:930-938`) -> `post_user_comment`
/// (`sqlite.py:1215-1226`). Python also enqueues a follow-up run for the card;
/// the job queue stays in the Python runner (Phase 3), so this route only writes
/// the comment row.
pub(crate) async fn comments(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        // Python only dispatches POSTs here; every other method keeps the bare
        // 404 of the fallback (`server.py:1310`, `routes::fallback`).
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let card_id = py_text(data.get("card_id"));
    let text = py_text(data.get("text"));
    if card_id.is_empty() || text.is_empty() {
        return ApiError::bad_request("card_id and text are required").into_response();
    }
    let run_id = card_id.clone();
    let written = with_write_db(state.config.db_path.clone(), move |conn| {
        db::add_comment(conn, &run_id, &text).map_err(ApiError::from_db)
    })
    .await;
    match written {
        Ok(()) => {
            state.runner.enqueue_once(&card_id);
            JsonBody(StatusCode::OK, OkResponse { ok: true }).into_response()
        }
        Err(err) => err.into_response(),
    }
}

/// `POST /api/kanban/move` (`server.py:1217-1242`): `kanban.move_card`
/// (`kanban.py:853-868`) -> the provider's `move_card` (`sqlite.py:2251-2270`).
///
/// Python also invalidates the snapshot cache and enqueues a run when the card
/// lands in an action column; both live in the Python runner (Phase 3), so this
/// route only writes the card row.
pub(crate) async fn move_card(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let card_id = py_text(data.get("card_id"));
    let list_id = py_text(data.get("list_id"));
    if card_id.is_empty() || list_id.is_empty() {
        return ApiError::bad_request("card_id and list_id are required").into_response();
    }
    // `position is None` takes the legacy two-argument call, so the provider
    // writes its own default (`server.py:1223-1225`, `sqlite.py:2257`).
    let position = match data.get("position") {
        None | Some(Value::Null) => None,
        Some(value) => match py_position(value) {
            Some(position) => Some(position),
            None => return ApiError::bad_request(POSITION_ERROR).into_response(),
        },
    };
    let lookup_id = card_id.clone();
    let moved = with_write_db(state.config.db_path.clone(), move |conn| {
        let moved =
            db::move_card(conn, &lookup_id, &list_id, position).map_err(ApiError::from_db)?;
        let (list_name, list_done) = if moved {
            (
                db::card_list_name(conn, &lookup_id).map_err(ApiError::from_db)?,
                db::card_list_done(conn, &lookup_id).map_err(ApiError::from_db)?,
            )
        } else {
            (None, false)
        };
        Ok((moved, list_name, list_done))
    })
    .await;
    match moved {
        Ok((result, list_name, list_done)) => {
            if result {
                let target = list_name.unwrap_or_default().trim().to_lowercase();
                if list_done {
                    let runner = state.runner.clone();
                    let cleanup_id = card_id.clone();
                    drop(tokio::task::spawn_blocking(move || {
                        lifecycle::cleanup_done_workspace(runner.runtime(), &cleanup_id);
                    }));
                } else if matches!(
                    target.as_str(),
                    "planning" | "doing" | "need action" | "to-do" | "todo"
                ) {
                    state.runner.enqueue_once(&card_id);
                }
            }
            JsonBody(StatusCode::OK, MoveResponse { ok: true, result }).into_response()
        }
        Err(err) => err.into_response(),
    }
}

/// `POST /api/kanban/links` (`server.py:1254-1283`): `kanban.add_link` /
/// `remove_link` (`kanban.py:757-763` via `_link` `736-754`) -> the provider's
/// `add_card_link` / `remove_card_link` (`sqlite.py:1101-1136`) and the detail
/// re-read `kanban.card` takes (`kanban.py:462-481`).
///
/// This write type-checks its three fields strictly (`server.py:1255-1266`): a
/// number, bool or `null` in any of them, a blank id, or an action other than
/// `add`/`remove` is the one `400 {"error": "invalid request"}`. Four kernel
/// messages escape the shared `_kanban_error`: `unknown card` is a 404 and
/// `cycle`/`self link`/`cross board` are 409s (`server.py:1274-1280`).
async fn links(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    // The origin gate runs before the body and the database, like every write
    // (`server.py:1122-1123`).
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let (
        Some(Value::String(card_id)),
        Some(Value::String(blocker_id)),
        Some(Value::String(action)),
    ) = (
        data.get("card_id"),
        data.get("blocker_id"),
        data.get("action"),
    )
    else {
        return ApiError::bad_request("invalid request").into_response();
    };
    let card_id = db::py_strip(card_id).to_string();
    let blocker_id = db::py_strip(blocker_id).to_string();
    // `action.strip().lower()` matches `add`/`remove` (case-insensitively).
    let add = match db::py_strip(action).to_lowercase().as_str() {
        "add" => true,
        "remove" => false,
        _ => return ApiError::bad_request("invalid request").into_response(),
    };
    if card_id.is_empty() || blocker_id.is_empty() {
        return ApiError::bad_request("invalid request").into_response();
    }
    let attachments_dir = state.config.attachments_dir.clone();
    let write_card_id = card_id.clone();
    let written = with_write_db(state.config.db_path.clone(), move |conn| {
        db::link_card(conn, &write_card_id, &blocker_id, add, &attachments_dir).map_err(link_error)
    })
    .await;
    match written {
        Ok(mut detail) => {
            if add {
                let parked = match state.runner.runtime().board.load_task(&card_id) {
                    Ok(task) => lifecycle::park_blocked_in_queue(state.runner.runtime(), &task),
                    Err(_) => false,
                };
                if parked {
                    let attachments_dir = state.config.attachments_dir.clone();
                    let lookup_id = card_id.clone();
                    detail = match with_db(state.config.db_path.clone(), move |conn| {
                        db::card(conn, &lookup_id, &attachments_dir)
                    })
                    .await
                    {
                        Ok(fresh) => fresh,
                        Err(err) => return err.into_response(),
                    };
                }
            }
            stamp_card(&state, &mut detail.card);
            JsonBody(
                StatusCode::OK,
                LinkResponse {
                    ok: true,
                    card: detail.card,
                },
            )
            .into_response()
        }
        Err(err) => err.into_response(),
    }
}

/// The link route's exception map (`server.py:1274-1280`): `unknown card` is a
/// 404, `cycle`/`self link`/`cross board` are 409s, and any other `ValueError`
/// stays the shared 400 of `_kanban_error`.
fn link_error(err: DbError) -> ApiError {
    match err {
        DbError::Value(message) => {
            let status = match message.as_str() {
                "unknown card" => StatusCode::NOT_FOUND,
                "cycle" | "self link" | "cross board" => StatusCode::CONFLICT,
                _ => StatusCode::BAD_REQUEST,
            };
            ApiError { status, message }
        }
        other => ApiError::from_db(other),
    }
}

/// `POST /api/kanban/attachments` (`server.py:1025-1063`): a raw-body upload
/// with `?card_id&name`, answered with `{ok, attachment}`.
///
/// The order matches Python exactly: the origin gate, then the Content-Length
/// checks (413 before any byte is read), the required-field gate, then
/// `kanban.upload_attachment` (`kanban.py:1163`). The job queue and the snapshot
/// cache Python also touches live in the Python runner (Phase 3).
async fn attachments(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let query = request.uri().query().unwrap_or("").to_string();
    let card_id = query_value(&query, "card_id")
        .map_or_else(String::new, |raw| db::py_strip(&raw).to_string());
    let name =
        query_value(&query, "name").map_or_else(String::new, |raw| db::py_strip(&raw).to_string());
    // `int(self.headers.get("Content-Length", 0) or 0)` (`server.py:1031-1034`):
    // an absent or blank header is 0, anything unparseable or negative is 400.
    // `int()` is arbitrary precision, so only the sign and the decimal magnitude
    // matter: a positive length of any width above the cap is a 413, never the
    // unparseable 400 a fixed-width `i64`/`u64` parse would answer.
    let declared = match request.headers().get(header::CONTENT_LENGTH) {
        None => 0_u128,
        Some(raw) => {
            let text = raw.to_str().unwrap_or("").trim();
            if text.is_empty() {
                0
            } else {
                let unsigned = text.strip_prefix('+').unwrap_or(text);
                let (negative, digits) = match unsigned.strip_prefix('-') {
                    Some(rest) => (true, rest),
                    None => (false, unsigned),
                };
                if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
                    return ApiError::bad_request("Invalid Content-Length header").into_response();
                }
                match digits.trim_start_matches('0') {
                    "" => 0,
                    _ if negative => {
                        return ApiError::bad_request("Invalid Content-Length header")
                            .into_response();
                    }
                    // More digits than `u128` holds is far over any cap; keep the
                    // value saturated so the 413 below still answers.
                    significant => significant.parse::<u128>().unwrap_or(u128::MAX),
                }
            }
        }
    };
    let cap = state.config.max_attachment_bytes;
    if declared > cap as u128 {
        return JsonBody(
            StatusCode::PAYLOAD_TOO_LARGE,
            ErrorBody {
                error: format!("attachment exceeds the maximum allowed size ({cap} bytes)"),
            },
        )
        .into_response();
    }
    let declared = declared as usize;
    // `data = self.rfile.read(length) if length else b""` (`server.py:1047`).
    let content_type = request
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .unwrap_or("")
        .to_string();
    let data = if declared == 0 {
        Vec::new()
    } else {
        match axum::body::to_bytes(request.into_body(), declared).await {
            Ok(bytes) => bytes.to_vec(),
            // hyper frames the body at exactly Content-Length, so a read error
            // here is a broken or truncated request, never a partial upload.
            Err(_) => {
                return ApiError::bad_request("Invalid Content-Length header").into_response();
            }
        }
    };
    if card_id.is_empty() || name.is_empty() || data.is_empty() {
        return ApiError::bad_request("card_id, name and file data are required").into_response();
    }
    // `kanban._ID_RE.fullmatch` (`kanban.py:1171-1173`) runs before the provider.
    if !valid_card_id(&card_id) {
        return ApiError::bad_request("invalid card_id").into_response();
    }
    let attachments_dir = state.config.attachments_dir.clone();
    let uploaded = with_write_db(state.config.db_path.clone(), move |conn| {
        db::upload_attachment(
            conn,
            &card_id,
            &name,
            &data,
            &content_type,
            &attachments_dir,
        )
        .map_err(ApiError::from_db)
    })
    .await;
    match uploaded {
        Ok(attachment) => JsonBody(
            StatusCode::OK,
            UploadResponse {
                ok: true,
                attachment,
            },
        )
        .into_response(),
        Err(err) => err.into_response(),
    }
}

/// Types a browser renders inline without a sandbox (`server.py:48-62`).
const NATIVE_INLINE_TYPES: [&str; 15] = [
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
    "application/pdf",
    "text/plain",
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "audio/mpeg",
    "audio/mp4",
    "audio/ogg",
    "audio/wav",
    "audio/x-wav",
];

/// Active content (`server.py:60-62`): inline only under a sandbox CSP.
const ACTIVE_CONTENT_TYPES: [&str; 3] = ["text/html", "application/xhtml+xml", "image/svg+xml"];

/// `GET /api/kanban/attachment?id=` (`server.py:703-775`): one smart endpoint.
///
/// Without a flag: natively renderable types are inline, active content is
/// inline under the sandbox CSP, text-ish types get a `<pre>` preview page and
/// everything else a "no inline preview" page with a Download button. The
/// legacy `inline=1` is accepted and ignored, and `download=1` forces the
/// attachment download.
///
/// Python's route table lists only GET, so every other method answers the bare
/// 404 (`server.py:453-466`, the same convention as every other route here).
async fn attachment_get(
    State(state): State<AppState>,
    method: Method,
    RawQuery(query): RawQuery,
) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    let query = query.unwrap_or_default();
    let id =
        query_value(&query, "id").map_or_else(String::new, |raw| db::py_strip(&raw).to_string());
    if id.is_empty() {
        return ApiError::bad_request("id is required").into_response();
    }
    let download = query_value(&query, "download").is_some_and(|raw| {
        matches!(
            db::py_strip(&raw).to_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        )
    });
    let cap = state.config.max_attachment_bytes;
    let attachments_dir = state.config.attachments_dir.clone();
    let lookup_id = id.clone();
    let found = with_db(state.config.db_path.clone(), move |conn| {
        db::attachment_bytes(conn, &lookup_id, cap, &attachments_dir)
    })
    .await;
    let (data, content_type, filename) = match found {
        Ok(Some(found)) => found,
        // `if not result` (`server.py:739-740`): unknown id, wrong kind, no file.
        Ok(None) => return ApiError::not_found("attachment not found").into_response(),
        Err(err) => return err.into_response(),
    };
    let filename = if filename.is_empty() {
        "attachment".to_string()
    } else {
        filename
    };
    let lowered = content_type.to_lowercase();
    let base_type = lowered.split(';').next().unwrap_or("").trim();
    if download {
        return send_attachment(&data, &content_type, &filename, false, false);
    }
    if NATIVE_INLINE_TYPES.contains(&base_type) {
        return send_attachment(&data, &content_type, &filename, true, false);
    }
    if ACTIVE_CONTENT_TYPES.contains(&base_type) {
        return send_attachment(&data, &content_type, &filename, true, true);
    }
    let download_url = format!("/api/kanban/attachment?id={id}&download=1");
    let (text, truncated) = if attachment::is_text_preview_type(base_type) {
        let (text, truncated) = attachment::preview_text(&data);
        (Some(text), truncated)
    } else {
        (None, false)
    };
    let mime = if content_type.is_empty() {
        "application/octet-stream"
    } else {
        &content_type
    };
    let page = attachment::render_preview_page(
        &filename,
        mime,
        data.len() as i64,
        &download_url,
        text.as_deref(),
        truncated,
    );
    send_attachment_page(&page)
}

/// `_send_attachment` (`server.py:333-369`): the exact download contract.
///
/// Without `sandbox` an active stored type is downgraded to
/// `application/octet-stream` (the forced-download path), and only a sandboxed
/// or natively renderable response is ever `inline`.
fn send_attachment(
    data: &[u8],
    content_type: &str,
    filename: &str,
    inline: bool,
    sandbox: bool,
) -> Response {
    let stored = content_type.trim();
    let safe_type = if stored.is_empty() {
        "application/octet-stream"
    } else {
        stored
    };
    let lowered = safe_type.to_lowercase();
    let base_type = lowered.split(';').next().unwrap_or("").trim();
    let safe_type = if !sandbox && ACTIVE_CONTENT_TYPES.contains(&base_type) {
        "application/octet-stream"
    } else {
        safe_type
    };
    let renderable = sandbox || NATIVE_INLINE_TYPES.contains(&base_type);
    let disposition = if inline && renderable {
        "inline"
    } else {
        "attachment"
    };
    let mut builder = Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, content_type_value(safe_type))
        .header(header::CONTENT_LENGTH, data.len())
        .header(
            header::CONTENT_DISPOSITION,
            header_value(&attachment::content_disposition(disposition, filename)),
        )
        .header(header::X_CONTENT_TYPE_OPTIONS, "nosniff");
    if sandbox {
        builder = builder.header(header::CONTENT_SECURITY_POLICY, attachment::SANDBOX_CSP);
    }
    builder
        .body(Body::from(data.to_vec()))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

/// `_send_attachment_page` (`server.py:371-380`): a generated preview page,
/// non-cacheable and `nosniff`.
fn send_attachment_page(page: &str) -> Response {
    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, "text/html; charset=utf-8")
        .header(header::CACHE_CONTROL, "no-store")
        .header(header::CONTENT_LENGTH, page.len())
        .header(header::X_CONTENT_TYPE_OPTIONS, "nosniff")
        .body(Body::from(page.to_string()))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

/// A stored header value; an empty fallback keeps an unencodable byte from
/// panicking (the stored MIME type and the disposition are ASCII by contract).
fn header_value(value: &str) -> HeaderValue {
    HeaderValue::from_str(value).unwrap_or_else(|_| HeaderValue::from_static(""))
}

/// `Content-Type` falls back to the generic type (`_send_attachment`'s
/// `content_type or "application/octet-stream"`), never to an empty header.
fn content_type_value(value: &str) -> HeaderValue {
    HeaderValue::from_str(value)
        .unwrap_or_else(|_| HeaderValue::from_static("application/octet-stream"))
}

/// `POST /api/kanban/edit` (`server.py:1149-1168`): the field gates, then
/// `kanban.edit_card` (`kanban.py:548-573`) -> the provider's `edit_card`
/// (`sqlite.py:2279-2330`) and the detail re-read `kanban.card` takes
/// (`kanban.py:462-481`).
///
/// Python also drops the snapshot cache (`kanban.py:572`); that cache lives in
/// the Python reader (Phase 3), so nothing is invalidated here. `runs` comes
/// from the run journal in Python (`kanban.py:426-442`), which is not ported
/// either, so only the session entry the card's own footer implies is returned.
pub(crate) async fn edit_card(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let card_id = py_text(data.get("card_id"));
    if card_id.is_empty() {
        return ApiError::bad_request("card_id is required").into_response();
    }
    let mut title: Option<&str> = None;
    let mut description: Option<&str> = None;
    // `for name in ("title", "description")` (`server.py:1154-1162`): only the
    // fields present are checked, and `bool`/numbers/`null` are not strings.
    for name in ["title", "description"] {
        let Some(value) = data.get(name) else {
            continue;
        };
        let Value::String(value) = value else {
            return ApiError::bad_request(format!("{name} must be a string")).into_response();
        };
        if name == "title" {
            title = Some(value);
        } else {
            description = Some(value);
        }
    }
    if title.is_none() && description.is_none() {
        return ApiError::bad_request("title or description is required").into_response();
    }
    // `kanban._ID_RE.fullmatch` (`kanban.py:31,555-557`), checked before the
    // title/description rules the provider applies afterwards.
    if !valid_card_id(&card_id) {
        return ApiError::bad_request("invalid card_id").into_response();
    }
    let title = match title {
        Some(title) => {
            let name = db::py_strip(title);
            if name.is_empty() {
                return ApiError::bad_request("card title cannot be empty").into_response();
            }
            Some(name.to_string())
        }
        None => None,
    };
    if let Some(description) = description {
        // `len(description) > 20000` counts code points (`kanban.py:566-570`).
        if description.chars().count() > DESCRIPTION_LIMIT {
            return ApiError::bad_request("description is too long").into_response();
        }
    }
    let description = description.map(str::to_string);
    let attachments_dir = state.config.attachments_dir.clone();
    let edited = with_write_db(state.config.db_path.clone(), move |conn| {
        db::edit_card(
            conn,
            &card_id,
            title.as_deref(),
            description.as_deref(),
            &attachments_dir,
        )
        .map_err(ApiError::from_db)
    })
    .await;
    match edited {
        Ok(mut detail) => {
            stamp_detail(&state, &mut detail);
            JsonBody(StatusCode::OK, EditCardResponse { ok: true, detail }).into_response()
        }
        Err(err) => err.into_response(),
    }
}

/// `POST /api/kanban/labels` (`server.py:1181-1216`): the four label actions.
///
/// `add`/`remove` go through `kanban.add_label`/`remove_label`
/// (`kanban.py:696-726`) and answer the refreshed card detail; `edit`/`delete`
/// go through `kanban.edit_label`/`delete_label` (`kanban.py:807-836`) and
/// answer the label row / the deleted id. Python also enqueues a run when `add`
/// attaches the trigger label (`kanban.py:706-708`); the job queue stays in the
/// Python runner (Phase 3), so this route only writes the rows.
pub(crate) async fn labels(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    // The origin gate runs before the body and the database, like every write
    // (`server.py:1122-1123`).
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    // `str(data.get("action") or "add").strip().lower()` (`server.py:1182`):
    // `edit`/`delete` are matched first, and `add` is the default.
    let action = match data.get("action") {
        None => "add".to_string(),
        Some(value) if py_falsy(value) => "add".to_string(),
        Some(value) => db::py_strip(&py_repr(value)).to_lowercase(),
    };
    if action == "edit" || action == "delete" {
        let label_id = py_text(data.get("label_id"));
        if label_id.is_empty() {
            return ApiError::bad_request("label_id is required").into_response();
        }
        if action == "delete" {
            let trigger_label = state.config.trigger_label.clone();
            let deleted_id = label_id.clone();
            let deleted = with_write_db(state.config.db_path.clone(), move |conn| {
                db::delete_label(conn, &label_id, &trigger_label).map_err(ApiError::from_db)
            })
            .await;
            return match deleted {
                Ok(()) => JsonBody(
                    StatusCode::OK,
                    DeleteLabelResponse {
                        ok: true,
                        deleted: deleted_id,
                    },
                )
                .into_response(),
                Err(err) => err.into_response(),
            };
        }
        // `for name in ("title", "color")` (`server.py:1192-1201`): only the
        // fields present are checked, and `bool`/numbers/`null` are not strings.
        let mut title: Option<String> = None;
        let mut color: Option<String> = None;
        for name in ["title", "color"] {
            let Some(value) = data.get(name) else {
                continue;
            };
            let Value::String(value) = value else {
                return ApiError::bad_request(format!("{name} must be a string")).into_response();
            };
            if name == "title" {
                title = Some(value.clone());
            } else {
                color = Some(value.clone());
            }
        }
        if title.is_none() && color.is_none() {
            return ApiError::bad_request("title or color is required").into_response();
        }
        let trigger_label = state.config.trigger_label.clone();
        let edited = with_write_db(state.config.db_path.clone(), move |conn| {
            db::edit_label(
                conn,
                &label_id,
                title.as_deref(),
                color.as_deref(),
                &trigger_label,
            )
            .map_err(ApiError::from_db)
        })
        .await;
        return match edited {
            Ok(label) => {
                JsonBody(StatusCode::OK, EditLabelResponse { ok: true, label }).into_response()
            }
            Err(err) => err.into_response(),
        };
    }
    // Both card fields are `str(... or "").strip()` (`server.py:1206-1207`), so
    // numbers and `true` arrive as text and falsy values as an empty string.
    let card_id = py_text(data.get("card_id"));
    let title = py_text(data.get("title"));
    if action != "add" && action != "remove" {
        return ApiError::bad_request("action must be 'add' or 'remove'").into_response();
    }
    let attachments_dir = state.config.attachments_dir.clone();
    let trigger_request = action == "add" && title == state.config.trigger_label;
    let written = if action == "add" {
        // `color is not None and not isinstance(color, str)` (`server.py:1211-1213`).
        let color = match data.get("color") {
            None | Some(Value::Null) => None,
            Some(Value::String(value)) => Some(value.clone()),
            Some(_) => return ApiError::bad_request("color must be a string").into_response(),
        };
        let lookup_id = card_id.clone();
        with_write_db(state.config.db_path.clone(), move |conn| {
            db::add_label(conn, &lookup_id, &title, color.as_deref(), &attachments_dir)
                .map_err(ApiError::from_db)
        })
        .await
    } else {
        let lookup_id = card_id.clone();
        with_write_db(state.config.db_path.clone(), move |conn| {
            db::remove_label(conn, &lookup_id, &title, &attachments_dir).map_err(ApiError::from_db)
        })
        .await
    };
    match written {
        Ok(mut detail) => {
            stamp_detail(&state, &mut detail);
            if trigger_request {
                state.runner.enqueue_once(&card_id);
            }
            JsonBody(StatusCode::OK, EditCardResponse { ok: true, detail }).into_response()
        }
        Err(err) => err.into_response(),
    }
}

#[derive(Serialize)]
pub struct AuditCardResponse {
    pub ok: bool,
    pub card_id: String,
    pub queued: bool,
}

/// `POST /api/kanban/audit` (`server.py:1253-1258`): attach `audit-request` and
/// enqueue an audit without moving the card (`kanban.request_audit`).
pub(crate) async fn audit_card(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let card_id = py_text(data.get("card_id"));
    if card_id.is_empty() {
        return ApiError::bad_request("card_id is required").into_response();
    }
    match state.runner.request_audit(&card_id) {
        Ok(result) => JsonBody(
            StatusCode::OK,
            AuditCardResponse {
                ok: true,
                card_id: result.card_id,
                queued: result.queued,
            },
        )
        .into_response(),
        Err(err) => JsonBody(
            StatusCode::from_u16(err.status_code()).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
            ErrorBody {
                error: err.message(),
            },
        )
        .into_response(),
    }
}

/// `kanban.delete_card`'s busy gate (`kanban.py:651-681`): the runner reports an
/// audit or a live/claimed/registered turn. The initial check runs before the
/// drain, the re-check after it.
fn delete_card_busy(state: &AppState, card_id: &str) -> Option<String> {
    state.runner.delete_busy_reason(card_id)
}

/// `POST /api/kanban/delete` (`server.py:1169-1180`): `kanban.delete_card`
/// (`kanban.py:651-681`) -> the provider's `delete_card`
/// (`sqlite.py:1063-1090`) -> `kanban._purge_card_artifacts`.
///
/// The provider row goes first; the best-effort artifact purge (reports,
/// receipt, prompt extra, journal, task dirs) runs only after a card was
/// actually deleted. Session logs are never touched.
pub(crate) async fn delete_card(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let card_id = py_text(data.get("card_id"));
    if card_id.is_empty() {
        return ApiError::bad_request("card_id is required").into_response();
    }
    if !valid_card_id(&card_id) {
        return ApiError::bad_request("invalid card_id").into_response();
    }
    if let Some(message) = delete_card_busy(&state, &card_id) {
        return JsonBody(StatusCode::CONFLICT, ErrorBody { error: message }).into_response();
    }
    state.runner.before_delete_drain(&card_id);
    if let Some(message) = delete_card_busy(&state, &card_id) {
        return JsonBody(StatusCode::CONFLICT, ErrorBody { error: message }).into_response();
    }
    let attachments_dir = state.config.attachments_dir.clone();
    let lookup_id = card_id.clone();
    let deleted = with_write_db(state.config.db_path.clone(), move |conn| {
        db::delete_card(conn, &lookup_id, &attachments_dir).map_err(ApiError::from_db)
    })
    .await;
    match deleted {
        Ok(true) => {
            let config = state.config.clone();
            let purge_id = card_id.clone();
            if let Err(err) = tokio::task::spawn_blocking(move || {
                purge::purge_card_artifacts(&config, &purge_id);
            })
            .await
            {
                tracing::warn!(card = %card_id, %err, "card artifact purge failed");
            }
            state.runner.liveness().reset_cache();
            JsonBody(
                StatusCode::OK,
                DeleteCardResponse {
                    ok: true,
                    card_id,
                    deleted: true,
                },
            )
            .into_response()
        }
        Ok(false) => ApiError::not_found(format!("card {card_id} not found")).into_response(),
        Err(err) => err.into_response(),
    }
}

/// `POST /api/kanban/reset-session`: clear a card's stored session so the next
/// turn starts fresh (recording a handoff and draining queued/steer state).
pub(crate) async fn reset_session(State(state): State<AppState>, request: Request) -> Response {
    if request.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(request.headers()) {
        return ApiError::forbidden("cross-origin writes are not allowed").into_response();
    }
    let data = match read_json_body(request).await {
        Ok(data) => data,
        Err(err) => return err.into_response(),
    };
    let Value::Object(data) = data else {
        return ApiError::bad_request("Expected JSON object").into_response();
    };
    let card_id = py_text(data.get("card_id"));
    if card_id.is_empty() {
        return ApiError::bad_request("card_id is required").into_response();
    }
    match state.runner.reset_session(&card_id) {
        Ok(card_id) => {
            JsonBody(StatusCode::OK, ResetSessionResponse { ok: true, card_id }).into_response()
        }
        Err(err) => JsonBody(
            StatusCode::from_u16(err.status_code()).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
            ErrorBody {
                error: err.message(),
            },
        )
        .into_response(),
    }
}

/// `kanban._ID_RE` (`kanban.py:31`): `[A-Za-z0-9_-]{1,128}`. The classes are
/// ASCII, so the byte length is the character count.
pub(crate) fn valid_card_id(card_id: &str) -> bool {
    !card_id.is_empty()
        && card_id.len() <= 128
        && card_id
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

const DESCRIPTION_LIMIT: usize = 20_000;

const POSITION_ERROR: &str = "position must be a finite non-negative number";

/// The `position` gate (`server.py:1226-1240`): a JSON number `float()` accepts
/// and `math.isfinite` keeps non-negative. `bool` is not a number in Python, so
/// `Value::Bool` is rejected along with strings and containers.
fn py_position(value: &Value) -> Option<f64> {
    match value {
        Value::Number(number) => number
            .as_f64()
            .filter(|position| position.is_finite() && *position >= 0.0),
        _ => None,
    }
}

/// Body cap shared with `_read_json_body` (`server.py:410-426`).
const JSON_BODY_LIMIT: usize = 1024 * 1024;

/// `int(self.headers.get("Content-Length", 0) or 0)`: only the declared bytes
/// are the body, and a missing or blank header reads none. A chunked or
/// no-length POST therefore reads an empty body and never consumes the stream,
/// exactly like Python's `rfile.read(length) if length else b""`.
async fn read_declared_body(request: Request) -> Result<Vec<u8>, ApiError> {
    let declared = match request.headers().get(header::CONTENT_LENGTH) {
        None => 0_u64,
        Some(raw) => {
            let text = raw.to_str().unwrap_or("").trim();
            if text.is_empty() {
                0
            } else {
                text.parse::<u64>()
                    .map_err(|_| ApiError::bad_request("Invalid Content-Length header"))?
            }
        }
    };
    if declared == 0 {
        return Ok(Vec::new());
    }
    let limit = usize::try_from(declared).unwrap_or(usize::MAX);
    axum::body::to_bytes(request.into_body(), limit)
        .await
        .map(|bytes| bytes.to_vec())
        .map_err(|_| ApiError::bad_request("Invalid Content-Length header"))
}

/// `body.decode("utf-8")` with Python's `UnicodeDecodeError` text, because the
/// routes that skip `_read_json_body` answer the decoder message directly.
fn decode_utf8(bytes: &[u8]) -> Result<String, String> {
    match std::str::from_utf8(bytes) {
        Ok(text) => Ok(text.to_string()),
        // shortcut: names the error the way CPython's UTF-8 decoder does for the
        // common invalid-lead / continuation / truncated cases only. Upgrade if
        // a parity fixture sends a rarer malformed sequence.
        Err(err) => {
            let position = err.valid_up_to();
            let message = match err.error_len() {
                None => format!(
                    "'utf-8' codec can't decode bytes in position {position}-{}: unexpected end of data",
                    bytes.len().saturating_sub(1)
                ),
                Some(1) => {
                    let byte = bytes[position];
                    let reason = if matches!(byte, 0xc2..=0xf4) {
                        "invalid continuation byte"
                    } else {
                        "invalid start byte"
                    };
                    format!(
                        "'utf-8' codec can't decode byte 0x{byte:02x} in position {position}: {reason}"
                    )
                }
                Some(len) => format!(
                    "'utf-8' codec can't decode bytes in position {position}-{}: invalid continuation byte",
                    position + len - 1
                ),
            };
            Err(message)
        }
    }
}

/// `_read_json_body`: `Content-Length` checks, then UTF-8 JSON, with an empty
/// body read as `{}`, and Python's error text from `python_json_error`.
async fn read_json_body(request: Request) -> Result<Value, ApiError> {
    let declared = match request.headers().get(header::CONTENT_LENGTH) {
        Some(raw) => raw
            .to_str()
            .unwrap_or("")
            .trim()
            .parse::<i64>()
            .map_err(|_| ApiError::bad_request("Invalid Content-Length header"))?,
        None => 0,
    };
    if declared < 0 {
        return Err(ApiError::bad_request("Invalid Content-Length header"));
    }
    let too_large = || {
        ApiError::bad_request(format!(
            "Request body too large (limit {JSON_BODY_LIMIT} bytes)"
        ))
    };
    if declared as usize > JSON_BODY_LIMIT {
        return Err(too_large());
    }
    // `raw = self.rfile.read(length) if length else b""` (`server.py:419`): only
    // the declared bytes are the body. A chunked or missing-length POST declares
    // none, so it reads as `{}` and the stream is never consumed — the case that
    // keeps a no-length body from being accepted here but rejected in Python.
    let bytes = if declared == 0 {
        Vec::new()
    } else {
        // hyper frames a `Content-Length` body at exactly `declared`, so the cap
        // bounds the read to the declared length like Python's `read(length)`.
        axum::body::to_bytes(request.into_body(), declared as usize)
            .await
            .map_err(|_| too_large())?
            .to_vec()
    };
    let text = std::str::from_utf8(&bytes)
        .map_err(|err| ApiError::bad_request(format!("Invalid JSON body: {err}")))?;
    let source = if text.is_empty() { "{}" } else { text };
    serde_json::from_str(source).map_err(|err| {
        ApiError::bad_request(format!(
            "Invalid JSON body: {}",
            python_json_error(&err, source)
        ))
    })
}

/// Python `json.JSONDecodeError` text for a serde error, because the write parity
/// harness compares the parser's wording and position as answered
/// (`server.py:420-424`).
///
/// The common wordings are translated and serde's byte column is turned into
/// Python's code-point `line` / `column` / `char`; Python's end-of-input
/// positions are re-derived from the body.
fn python_json_error(err: &serde_json::Error, text: &str) -> String {
    let raw = err.to_string();
    let message = raw
        .split_once(" at line ")
        .map_or(raw.as_str(), |(head, _)| head);
    let (translated, at_end) = match message {
        "key must be a string" => ("Expecting property name enclosed in double quotes", false),
        "expected value" => ("Expecting value", false),
        "trailing characters" => ("Extra data", false),
        "expected `:`" => ("Expecting ':' delimiter", false),
        "expected `,` or `}`" | "expected `,` or `]`" => ("Expecting ',' delimiter", false),
        "EOF while parsing a value" => match (last_significant(text), enclosing_opener(text)) {
            // A dangling comma closed a pair inside an object, so Python wanted
            // the next property name rather than a value.
            (Some(','), Some('{')) => ("Expecting property name enclosed in double quotes", true),
            _ => ("Expecting value", true),
        },
        // Python names the token it wanted next at the end of the body; a fresh
        // container or a dangling comma says which one.
        "EOF while parsing an object"
            if matches!(last_significant(text), Some('{') | Some(',')) =>
        {
            ("Expecting property name enclosed in double quotes", true)
        }
        "EOF while parsing a list" if matches!(last_significant(text), Some('[') | Some(',')) => {
            ("Expecting value", true)
        }
        // shortcut: the remaining wordings (unterminated string, a truncated
        // object after a key or value, trailing comma, invalid escape, and EOF
        // right after an object comma) keep serde's text. Upgrade only if a
        // golden corpus sends one of those bodies.
        other => (other, false),
    };
    let line = err.line().max(1);
    let (column, char) = python_position(text, line, err.column(), at_end);
    format!("{translated}: line {line} column {column} (char {char})")
}

/// Last non-whitespace character of a body, for Python's expected-token naming
/// at end of input.
fn last_significant(text: &str) -> Option<char> {
    text.chars().rev().find(|ch| !ch.is_whitespace())
}

/// The `{` or `[` that opened the last unfinished nesting level (brace counting,
/// which a brace inside a string can still fool; see the `shortcut:` note).
fn enclosing_opener(text: &str) -> Option<char> {
    let mut depth = 0usize;
    for ch in text.chars().rev() {
        match ch {
            '}' | ']' => depth += 1,
            '{' | '[' if depth == 0 => return Some(ch),
            '{' | '[' => depth -= 1,
            _ => {}
        }
    }
    None
}

/// 1-based `column` and 0-based `char` for serde's 1-based *byte* column of
/// `line`, or for the end of the body (`at_end`), which Python reports as the
/// position of the last character it consumed.
fn python_position(text: &str, line: usize, column: usize, at_end: bool) -> (usize, usize) {
    let mut line_start = 0;
    let mut line_no = 1;
    for (index, ch) in text.char_indices() {
        if line_no >= line {
            break;
        }
        if ch == '\n' {
            line_no += 1;
            line_start = index + 1;
        }
    }
    let offset = if at_end {
        text.len()
    } else {
        (line_start + column.saturating_sub(1)).min(text.len())
    };
    let offset = text.floor_char_boundary(offset);
    let before = text[..line_start].chars().count();
    let within = text[line_start..offset].chars().count();
    (within + 1, before + within)
}

/// `str(data.get(field) or "").strip()` (`server.py:1230-1231`): Python truthiness
/// first, then `str()`, so numbers and `true` arrive as text and every falsy value
/// (missing, `null`, `false`, `0`, `""`, `[]`, `{}`) as `""`.
fn py_text(value: Option<&Value>) -> String {
    db::py_strip(&py_str(value)).to_string()
}

/// `str(value or "")` without the strip, for fields Python keeps verbatim
/// (`description`, `server.py:1146`).
fn py_str(value: Option<&Value>) -> String {
    match value {
        None => String::new(),
        Some(value) if py_falsy(value) => String::new(),
        Some(value) => py_repr(value),
    }
}

/// Python truthiness for a JSON value: `null`, `false`, `0`, `""`, `[]` and `{}`.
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

/// `str(value)` for a JSON value, without the `or ""` truthiness gate.
fn py_repr(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        // shortcut: `str()` on a Python number is not what serde prints — an f64
        // reads `1e-7` here where Python stores `1e-07`, and a JSON integer too
        // large for `i64`/`u64` falls back to f64 and loses digits. Upgrade if a
        // client sends non-string numbers for these fields at those extremes.
        Value::Number(number) => number.to_string(),
        Value::String(text) => text.clone(),
        // shortcut: Python `repr` spells containers (`[1, 2]`, `{'a': 1}`); JSON
        // separators already match, only nested quotes differ. Upgrading is worth
        // it only if a golden corpus sends containers for these fields.
        other => python_separators(&other.to_string()),
    }
}

/// `_cross_origin_write` (`server.py:382-406`): reject a write whose `Origin`
/// host:port differs from the request `Host`. A missing `Origin` (curl, agents)
/// is allowed. An unparseable URL is treated as foreign.
pub(crate) fn cross_origin_write(headers: &HeaderMap) -> bool {
    let Some(origin) = headers.get(header::ORIGIN) else {
        return false;
    };
    let Ok(origin) = origin.to_str() else {
        return true;
    };
    if origin.is_empty() {
        return false;
    }
    let host = headers
        .get(header::HOST)
        .and_then(|value| value.to_str().ok())
        .unwrap_or("")
        .trim();
    let (Some((origin_scheme, origin_host, origin_port)), Some((_, host_name, host_port))) =
        (split_url(origin), split_url(host))
    else {
        return true;
    };
    if origin_scheme.is_empty() || origin_host.is_empty() {
        return true;
    }
    let default_port = if origin_scheme == "https" { 443 } else { 80 };
    (origin_host, origin_port.unwrap_or(default_port))
        != (host_name, host_port.unwrap_or(default_port))
}

/// `urlsplit` for the two things the origin gate needs: scheme, host and port.
/// Userinfo is dropped, `[::1]` brackets are stripped, and an unusable port
/// returns `None` -> the caller fails closed with a 403 (Python's unhandled
/// `ValueError` there drops the connection instead).
fn split_url(raw: &str) -> Option<(String, String, Option<u16>)> {
    let (scheme, rest) = match raw.split_once("://") {
        Some((scheme, rest)) => (scheme.to_ascii_lowercase(), rest),
        None => (String::new(), raw),
    };
    let rest = rest.strip_prefix("//").unwrap_or(rest);
    let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let authority = &rest[..end];
    let host_port = authority
        .rsplit_once('@')
        .map_or(authority, |(_, host)| host);
    let (host, port) = match host_port.strip_prefix('[') {
        Some(literal) => {
            let (host, tail) = literal.split_once(']')?;
            (host, tail.strip_prefix(':'))
        }
        None => match host_port.rsplit_once(':') {
            Some((host, port)) => (host, Some(port)),
            None => (host_port, None),
        },
    };
    let port = match port {
        Some(port) => Some(port.parse::<u16>().ok()?),
        None => None,
    };
    Some((scheme, host.to_ascii_lowercase(), port))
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

/// Same as [`with_db`] but read-write, for the write routes. The board files are
/// secured to `0600` right after opening (like `_connect`) and again after the
/// work, like `_write`'s `_secure_db_files`. The work maps its own errors, so a
/// route that owns its status codes (`/links`) keeps them (`ApiError::from_db`
/// for everyone else).
async fn with_write_db<T, F>(path: std::path::PathBuf, work: F) -> Result<T, ApiError>
where
    T: Send + 'static,
    F: FnOnce(&rusqlite::Connection) -> Result<T, ApiError> + Send + 'static,
{
    tokio::task::spawn_blocking(move || {
        let conn = db::open_rw(&path).map_err(|err| {
            ApiError::internal(format!(
                "board database unavailable ({}): {err}",
                path.display()
            ))
        })?;
        // `_connect` secures the files right after opening them (`sqlite.py:437-441`),
        // so a rejected write still leaves a board that arrived 0644 at 0600.
        db::secure_db_files(&path);
        let out = work(&conn)?;
        db::secure_db_files(&path);
        Ok(out)
    })
    .await
    .map_err(|err| ApiError::internal(format!("database task failed: {err}")))?
}

/// First non-blank `key=value` pair, like `parse_qs(...)[0]` (which drops
/// blank values by default).
fn query_value(raw: &str, key: &str) -> Option<String> {
    raw.split('&').find_map(|pair| {
        let (name, value) = pair.split_once('=')?;
        let value = percent_decode(value);
        (percent_decode(name) == key && !value.is_empty()).then_some(value)
    })
}

/// `int(text)` for the `tail` query (`server.py:581-584`): trimmed, optional
/// sign, decimal digits. Anything else is Python's `ValueError` -> 200.
///
/// shortcut: Python also accepts `_` separators and non-ASCII digits here;
/// upgrade only if a client sends those for `tail`.
fn py_int(text: &str) -> Option<i64> {
    let trimmed = db::py_strip(text);
    let digits = trimmed.strip_prefix(['+', '-']).unwrap_or(trimmed);
    if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    // Python ints are unbounded; saturate so a huge `tail` still means "all".
    let magnitude = digits.bytes().fold(0i64, |total, byte| {
        total
            .saturating_mul(10)
            .saturating_add(i64::from(byte - b'0'))
    });
    Some(if trimmed.starts_with('-') {
        -magnitude
    } else {
        magnitude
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
        assert_eq!(
            query_value("board_id=&board_id=b1", "board_id"),
            Some("b1".to_string())
        );
        assert_eq!(query_value("board_id=&board_id=", "board_id"), None);
        assert_eq!(query_value("board_id", "board_id"), None);
        assert_eq!(query_value("q=&q=gemini", "q"), Some("gemini".to_string()));
        assert_eq!(
            query_value("limit=&limit=2", "limit"),
            Some("2".to_string())
        );
    }

    /// `_normalize_labels` (`kanban.py:491-505`): dicts, pairs and plain titles,
    /// Python's `or`-truthiness for the name fallback, and blank titles dropped.
    #[test]
    fn labels_normalize_like_kanban_normalize_labels() {
        let labels: Vec<Value> = serde_json::from_str(
            r#"[
                "  ai  ",
                "",
                "   ",
                {"title": " bug ", "color": "ff0000"},
                {"name": "from-name"},
                {"title": "", "name": "fallback"},
                {"title": 0, "name": "after-zero"},
                {"color": "only-color"},
                ["pair", "00ff00"],
                ["one"],
                [null, null],
                [],
                {"title": 7},
                {"title": true}
            ]"#,
        )
        .unwrap();
        let pairs = super::normalize_labels(&labels);
        let expected: Vec<(&str, &str)> = vec![
            ("ai", "4f7cff"),
            ("bug", "ff0000"),
            ("from-name", "4f7cff"),
            ("fallback", "4f7cff"),
            ("after-zero", "4f7cff"),
            ("pair", "00ff00"),
            ("one", "4f7cff"),
            ("7", "4f7cff"),
            ("True", "4f7cff"),
        ];
        let actual: Vec<(&str, &str)> = pairs
            .iter()
            .map(|(title, color)| (title.as_str(), color.as_str()))
            .collect();
        assert_eq!(actual, expected);
    }

    /// Expected strings are verbatim `json.loads` output for the same body.
    #[test]
    fn json_errors_use_python_wording_and_positions() {
        for (body, expected) in [
            (
                "{not json",
                "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
            ),
            (
                r#"{"card_id": "#,
                "Expecting value: line 1 column 13 (char 12)",
            ),
            ("   ", "Expecting value: line 1 column 4 (char 3)"),
            (r#"{"a":}"#, "Expecting value: line 1 column 6 (char 5)"),
            (r#"{"a":1}x"#, "Extra data: line 1 column 8 (char 7)"),
            (
                "{",
                "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
            ),
            ("[", "Expecting value: line 1 column 2 (char 1)"),
            ("[1,", "Expecting value: line 1 column 4 (char 3)"),
            (
                r#"{"a": 1,"#,
                "Expecting property name enclosed in double quotes: line 1 column 9 (char 8)",
            ),
            (
                r#"{"a": [1, 2}"#,
                "Expecting ',' delimiter: line 1 column 12 (char 11)",
            ),
            (r#"{"a":"#, "Expecting value: line 1 column 6 (char 5)"),
            (
                "{\"\u{e9}\": x}",
                "Expecting value: line 1 column 7 (char 6)",
            ),
            (
                "{\"\u{e9}\":\n}",
                "Expecting value: line 2 column 1 (char 6)",
            ),
            (
                "\n\n  {not",
                "Expecting property name enclosed in double quotes: line 3 column 4 (char 5)",
            ),
        ] {
            let err = serde_json::from_str::<Value>(body).expect_err(body);
            assert_eq!(python_json_error(&err, body), expected, "body {body:?}");
        }
    }
}
