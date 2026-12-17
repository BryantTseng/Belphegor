//! Webhook catch-all for unmatched `POST` requests
//! (`belphegor/web/server.py:1314-1345`).
//!
//! Python's `do_POST` falls through to the provider's `parse_webhook` for every
//! path no explicit `POST` route claims, including paths that only have a `GET`
//! handler. Axum would answer `405` for those `get(...)` routes and the ported
//! GET handlers answer a bare `404`; [`get_only`] routes both cases through
//! [`handle`] while keeping every other method at a bare `404`. [`routes::fallback`]
//! covers unknown paths and static/console paths.

use std::collections::HashMap;
use std::sync::{Arc, LazyLock, RwLock};

use axum::extract::{Request, State};
use axum::handler::Handler;
use axum::http::{HeaderMap, Method, StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::routing::MethodRouter;

use crate::api::AppState;

/// The comment subset the webhook filter needs (`providers.Comment`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WebhookComment {
    pub id: String,
    pub is_bot: bool,
}

/// Python's `providers.WebhookEvent`: `event_type`, `task_id`, optional
/// `comment` and `doer_username`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WebhookEvent {
    pub event_type: String,
    pub task_id: String,
    pub comment: Option<WebhookComment>,
    pub doer_username: Option<String>,
}

/// Provider parse outcomes: Python's `PermissionError` and every other
/// exception map to `401` and `400` respectively.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WebhookError {
    PermissionDenied,
    Other(String),
}

/// Injectable provider seam (default: the built-in SQLite provider).
pub trait WebhookParser: Send + Sync {
    fn parse_webhook(
        &self,
        headers: &HashMap<String, String>,
        body: &[u8],
    ) -> Result<Option<WebhookEvent>, WebhookError>;

    /// `BOARD.is_from_bot(comment, doer_username)`; providers may override when
    /// classification needs a board lookup.
    fn is_from_bot(&self, comment: &WebhookComment, doer_username: Option<&str>) -> bool {
        let _ = doer_username;
        comment.is_bot
    }
}

/// Built-in SQLite provider (`providers/sqlite.py:1444-1447`): polling-only, no
/// inbound webhooks.
#[derive(Debug, Default, Clone, Copy)]
pub struct BuiltinWebhookParser;

impl WebhookParser for BuiltinWebhookParser {
    fn parse_webhook(
        &self,
        _headers: &HashMap<String, String>,
        _body: &[u8],
    ) -> Result<Option<WebhookEvent>, WebhookError> {
        Ok(None)
    }
}

type SharedParser = Arc<dyn WebhookParser>;

static PARSER: LazyLock<RwLock<Option<SharedParser>>> = LazyLock::new(|| RwLock::new(None));

/// Install the active provider's webhook parser; `None` restores the built-in
/// polling-only parser. The router reads this slot on every request.
pub fn set_webhook_parser(parser: Option<SharedParser>) {
    *PARSER
        .write()
        .unwrap_or_else(|poisoned| poisoned.into_inner()) = parser;
}

fn active_parser() -> SharedParser {
    PARSER
        .read()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .clone()
        .unwrap_or_else(|| Arc::new(BuiltinWebhookParser))
}

/// Register a `GET`-only handler so `POST` falls through to the webhook while
/// `HEAD`/`PUT`/`PATCH`/`DELETE`/`OPTIONS` stay a bare `404` (axum's `get`
/// would otherwise answer `HEAD` and `405` for other methods).
pub fn get_only<H, T>(handler: H) -> MethodRouter<AppState>
where
    H: Handler<T, AppState>,
    T: 'static,
{
    axum::routing::get(handler)
        .head(bare_not_found)
        .fallback(webhook_or_not_found)
}

async fn bare_not_found() -> Response {
    StatusCode::NOT_FOUND.into_response()
}

async fn webhook_or_not_found(State(state): State<AppState>, req: Request) -> Response {
    if req.method() == Method::POST {
        handle(state, req).await
    } else {
        StatusCode::NOT_FOUND.into_response()
    }
}

/// Production entry point used by [`get_only`] and [`crate::routes::fallback`].
pub async fn handle(state: AppState, request: Request) -> Response {
    handle_with(active_parser().as_ref(), &state, request).await
}

/// The webhook handler with an explicit parser seam (tests inject a fake
/// provider; the router uses [`active_parser`]).
///
/// Order matches Python: read the declared `Content-Length` body, lowercase the
/// headers, parse (401 `PermissionError`, 400 other errors), check shutdown for
/// 503, then answer 200 and enqueue non-bot events.
pub async fn handle_with(
    parser: &dyn WebhookParser,
    state: &AppState,
    request: Request,
) -> Response {
    let (parts, body) = request.into_parts();
    let declared = declared_content_length(&parts.headers);
    let body = if declared == 0 {
        Vec::new()
    } else {
        axum::body::to_bytes(body, declared)
            .await
            .map(|bytes| bytes.to_vec())
            .unwrap_or_default()
    };
    let headers = lowercase_headers(&parts.headers);
    let event = match parser.parse_webhook(&headers, &body) {
        Ok(event) => event,
        Err(WebhookError::PermissionDenied) => {
            return StatusCode::UNAUTHORIZED.into_response();
        }
        Err(WebhookError::Other(_)) => {
            return StatusCode::BAD_REQUEST.into_response();
        }
    };

    if crate::status::is_shutting_down() {
        return StatusCode::SERVICE_UNAVAILABLE.into_response();
    }

    if let Some(event) = event {
        tracing::info!(event_type = %event.event_type, task_id = %event.task_id, "event");
        let skip = event.event_type == "task.comment.created"
            && event
                .comment
                .as_ref()
                .is_some_and(|comment| parser.is_from_bot(comment, event.doer_username.as_deref()));
        if !skip {
            // shortcut: the Rust board has no snapshot cache yet, so there is
            // nothing to invalidate (`kanban.invalidate()` in Python).
            state.runner.enqueue(&event.task_id);
        }
    }
    StatusCode::OK.into_response()
}

/// Python's `int(self.headers.get("Content-Length", 0) or 0)`, limited to a
/// non-negative byte count.
fn declared_content_length(headers: &HeaderMap) -> usize {
    headers
        .get(header::CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|text| text.trim().parse::<i64>().ok())
        .filter(|length| *length > 0)
        .map(|length| length as usize)
        .unwrap_or(0)
}

fn lowercase_headers(headers: &HeaderMap) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for (name, value) in headers {
        out.insert(
            name.as_str().to_ascii_lowercase(),
            String::from_utf8_lossy(value.as_bytes()).into_owned(),
        );
    }
    out
}
