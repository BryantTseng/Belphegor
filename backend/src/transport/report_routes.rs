//! Report routes: `/report` page and `/api/kanban/report` JSON.

use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{HeaderMap, StatusCode, header};
use axum::response::{IntoResponse, Response};
use serde_json::{Map, Value};

use crate::api::{AppState, JsonBody};
use crate::approvals_format::access_link_with;
use crate::lifecycle;
use crate::markdown::html_escape;
use crate::report_page::{ReportAccessLinks, pending_access, render_report_page_with_context};
use crate::reports::{
    ReportError, apply_report_action_with, build_qa_form, is_truthy, link_still_open,
    parse_qs_first, parse_qs_keep_blank, report_detail, report_summary, report_url, reports_dir,
};
use crate::repository::board_ops::Board;
use crate::repository::report_store::{load_report, verify_report_sig};

const JSON_BODY_LIMIT: usize = 1024 * 1024;

fn html_response_owned(status: StatusCode, body: String) -> Response {
    let len = body.len().to_string();
    Response::builder()
        .status(status)
        .header(header::CONTENT_TYPE, "text/html; charset=utf-8")
        .header(header::CONTENT_LENGTH, len)
        .body(Body::from(body))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

fn json_error_body(status: StatusCode, message: impl Into<String>) -> Response {
    JsonBody(
        status,
        crate::api::ErrorBody {
            error: message.into(),
        },
    )
    .into_response()
}

fn webhook_secret(state: &AppState) -> String {
    let from_env = state
        .env
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .get("WEBHOOK_SECRET")
        .cloned()
        .unwrap_or_default();
    if !from_env.is_empty() {
        return from_env;
    }
    crate::settings::read_config_values(&state.config.config_file)
        .remove("WEBHOOK_SECRET")
        .unwrap_or_default()
}

fn env_value(state: &AppState, key: &str) -> String {
    state
        .env
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .get(key)
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_default()
}

fn approval_base(state: &AppState) -> String {
    let configured = env_value(state, "BELPHEGOR_PUBLIC_URL");
    let base_url = if !configured.is_empty() {
        configured
    } else {
        state.config.public_url.clone()
    };
    let base = env_value(state, "BELPHEGOR_APPROVAL_BASE");
    if !base.is_empty() { base } else { base_url }
}

fn public_base(public_url: &str) -> String {
    let trimmed = public_url.trim().trim_end_matches('/');
    trimmed
        .strip_suffix("/kanban")
        .unwrap_or(trimmed)
        .to_string()
}

fn task_url(state: &AppState, task_id: &str) -> String {
    let configured = state.config.public_url.trim();
    let raw = if configured.is_empty() {
        env_value(state, "BELPHEGOR_PUBLIC_URL")
    } else {
        configured.to_string()
    };
    let base = public_base(&raw);
    if base.is_empty() {
        format!("/kanban#card={task_id}")
    } else {
        format!("{base}/kanban#card={task_id}")
    }
}

fn error_page(message: &str) -> String {
    crate::signed_routes::access_page(
        "Error",
        &format!("<p>{}</p>", html_escape(message)),
        None,
        None,
    )
}

// ---------- /report ----------

fn cleanup_report_done(
    state: &AppState,
    action: &str,
    card_id: &str,
    result: &Result<(u16, String), String>,
) {
    let moved = result
        .as_ref()
        .is_ok_and(|(_, message)| message == "Card moved to Done.");
    if action != "mark_done" || !moved {
        return;
    }
    let runner = state.runner.clone();
    let id = card_id.to_string();
    drop(tokio::task::spawn_blocking(move || {
        lifecycle::cleanup_done_workspace(runner.runtime(), &id);
        lifecycle::enqueue_unblocked_dependents(runner.runtime(), &id);
    }));
}

async fn handle_report_click(
    state: &AppState,
    method: &str,
    query: &str,
    post_body: Vec<u8>,
) -> Response {
    let q = parse_qs_first(query);
    let (Some(task_id), Some(sig)) = (q.get("t"), q.get("s")) else {
        return html_response_owned(
            StatusCode::BAD_REQUEST,
            crate::signed_routes::access_page(
                "Bad link",
                "<p>This report link is malformed.</p>",
                None,
                None,
            ),
        );
    };
    let comment_id = q.get("c").cloned().unwrap_or_default();
    let secret = webhook_secret(state);
    if !verify_report_sig(&secret, task_id, &comment_id, sig) {
        return html_response_owned(
            StatusCode::FORBIDDEN,
            crate::signed_routes::access_page(
                "Invalid link",
                "<p>This report link's signature doesn't match.</p>",
                None,
                None,
            ),
        );
    }
    let dir = reports_dir(&state.config);
    let loaded = load_report(&dir, task_id, &comment_id);
    let Some(mut report) = loaded.filter(is_truthy) else {
        let link = task_url(state, task_id);
        let body = format!(
            "<p>No saved report found for task #{}.</p><p><a href=\"{}\">Back to the card</a></p>",
            html_escape(task_id),
            link
        );
        return html_response_owned(
            StatusCode::NOT_FOUND,
            crate::signed_routes::access_page("Report not found", &body, None, None),
        );
    };
    let config = state.config.as_ref();
    let board = Board::new(config);
    let comments = match board.get_comments(task_id) {
        Ok(comments) => comments,
        Err(err) => {
            return html_response_owned(StatusCode::INTERNAL_SERVER_ERROR, error_page(&err));
        }
    };
    let still_open = link_still_open(&comments, &comment_id);
    let mut report_comment_id = comment_id.clone();
    if let Ok(detail) = report_detail(config, task_id, &comment_id) {
        if let Some(access) = detail.get("access")
            && !access.is_null()
            && let Some(obj) = report.as_object_mut()
        {
            obj.insert("access".into(), access.clone());
        }
        if let Some(stored) = detail.get("comment_id").and_then(Value::as_str) {
            report_comment_id = stored.to_string();
        }
    }
    let card_url = task_url(state, task_id);
    let access_links = pending_access(&report, still_open).map(|(items, _)| {
        let base = approval_base(state);
        let secret = webhook_secret(state);
        ReportAccessLinks {
            approve: access_link_with(
                &base,
                &secret,
                task_id,
                &report_comment_id,
                "approve",
                &items,
            ),
            deny: access_link_with(&base, &secret, task_id, &report_comment_id, "deny", &items),
        }
    });
    let render = |open: bool, flash: &str| {
        render_report_page_with_context(
            &report,
            &card_url,
            open,
            flash,
            Some(&dir),
            Some(config),
            access_links.as_ref(),
        )
    };

    if method == "GET" {
        let page = render(still_open, "");
        return html_response_owned(StatusCode::OK, page);
    }
    let lock = report_action_lock(task_id, &report_comment_id);
    let _guard = lock.lock().await;
    let comments = match board.get_comments(task_id) {
        Ok(comments) => comments,
        Err(err) => {
            return html_response_owned(StatusCode::INTERNAL_SERVER_ERROR, error_page(&err));
        }
    };
    let still_open = link_still_open(&comments, &comment_id);
    if !still_open {
        let page = render(false, "");
        return html_response_owned(StatusCode::CONFLICT, page);
    }
    let decoded = String::from_utf8_lossy(&post_body).into_owned();
    let form = parse_qs_keep_blank(&decoded);
    let action = form
        .get("action")
        .and_then(|values| values.first())
        .cloned()
        .unwrap_or_else(|| "submit".to_string());
    let runner = state.runner.clone();
    let result = apply_report_action_with(
        config,
        &board,
        &report,
        &action,
        &form,
        Some(true),
        |task_id| runner.enqueue(task_id),
    );
    cleanup_report_done(state, &action, task_id, &result);
    let flash = match result {
        Ok((_, message)) => message,
        Err(err) => {
            return html_response_owned(StatusCode::INTERNAL_SERVER_ERROR, error_page(&err));
        }
    };
    let page = render(false, &flash);
    html_response_owned(StatusCode::OK, page)
}

async fn declared_body(request: Request) -> Result<Vec<u8>, String> {
    let limit = match request.headers().get(header::CONTENT_LENGTH) {
        None => JSON_BODY_LIMIT,
        Some(raw) => {
            let text = raw.to_str().unwrap_or("").trim();
            if text.is_empty() {
                JSON_BODY_LIMIT
            } else {
                let declared = text
                    .parse::<i64>()
                    .map_err(|_| "Invalid Content-Length header".to_string())?;
                if declared < 0 {
                    return Err("Invalid Content-Length header".to_string());
                }
                let declared = usize::try_from(declared).unwrap_or(usize::MAX);
                if declared > JSON_BODY_LIMIT {
                    return Err(format!(
                        "Request body too large (limit {JSON_BODY_LIMIT} bytes)"
                    ));
                }
                declared
            }
        }
    };
    let bytes = axum::body::to_bytes(request.into_body(), limit)
        .await
        .map_err(|_| "Invalid Content-Length header".to_string())?;
    Ok(bytes.to_vec())
}

pub async fn report_page_route(State(state): State<AppState>, req: Request) -> Response {
    let method = req.method().clone();
    if req.uri().query().is_none() {
        return StatusCode::NOT_FOUND.into_response();
    }
    let method_str = method.as_str().to_string();
    if method_str != "GET" && method_str != "POST" {
        return StatusCode::NOT_FOUND.into_response();
    }
    let query = req.uri().query().unwrap_or("").to_string();
    let post_body = if method_str == "POST" {
        match declared_body(req).await {
            Ok(body) => body,
            Err(err) => {
                return html_response_owned(StatusCode::INTERNAL_SERVER_ERROR, error_page(&err));
            }
        }
    } else {
        Vec::new()
    };
    handle_report_click(&state, &method_str, &query, post_body).await
}

// ---------- /api/kanban/report ----------

fn cross_origin_write(headers: &HeaderMap) -> bool {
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

fn status_for_report_error(error: &ReportError) -> StatusCode {
    match error {
        ReportError::Value(_) => StatusCode::BAD_REQUEST,
        ReportError::Lookup(_) => StatusCode::NOT_FOUND,
        ReportError::Other(_) => StatusCode::INTERNAL_SERVER_ERROR,
    }
}

fn trimmed_text_field(map: &Map<String, Value>, key: &str) -> String {
    match map.get(key) {
        Some(value) if is_truthy(value) => match value {
            Value::String(text) => text.clone(),
            Value::Bool(true) => "True".to_string(),
            Value::Bool(false) => "False".to_string(),
            Value::Number(number) => number.to_string(),
            other => other.to_string(),
        }
        .trim()
        .to_string(),
        _ => String::new(),
    }
}

fn json_decode_error(err: &serde_json::Error, text: &str) -> String {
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
            (Some(','), Some('{')) => ("Expecting property name enclosed in double quotes", true),
            _ => ("Expecting value", true),
        },
        "EOF while parsing an object"
            if matches!(last_significant(text), Some('{') | Some(',')) =>
        {
            ("Expecting property name enclosed in double quotes", true)
        }
        "EOF while parsing a list" if matches!(last_significant(text), Some('[') | Some(',')) => {
            ("Expecting value", true)
        }
        other => (other, false),
    };
    let line = err.line().max(1);
    let (column, char) = json_error_position(text, line, err.column(), at_end);
    format!("{translated}: line {line} column {column} (char {char})")
}

fn last_significant(text: &str) -> Option<char> {
    text.chars().rev().find(|ch| !ch.is_whitespace())
}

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

fn json_error_position(text: &str, line: usize, column: usize, at_end: bool) -> (usize, usize) {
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

async fn read_report_json_body(request: Request) -> Result<Value, String> {
    let too_large = || format!("Request body too large (limit {JSON_BODY_LIMIT} bytes)");
    let limit = match request.headers().get(header::CONTENT_LENGTH) {
        Some(raw) => {
            let text = raw.to_str().unwrap_or("").trim();
            if text.is_empty() {
                JSON_BODY_LIMIT
            } else {
                let declared = text
                    .parse::<i64>()
                    .map_err(|_| "Invalid Content-Length header".to_string())?;
                if declared < 0 {
                    return Err("Invalid Content-Length header".to_string());
                }
                let declared = usize::try_from(declared).unwrap_or(usize::MAX);
                if declared > JSON_BODY_LIMIT {
                    return Err(too_large());
                }
                declared
            }
        }
        None => JSON_BODY_LIMIT,
    };
    let bytes = axum::body::to_bytes(request.into_body(), limit)
        .await
        .map_err(|_| too_large())?;
    let text = std::str::from_utf8(&bytes).map_err(|err| format!("Invalid JSON body: {err}"))?;
    let source = if text.is_empty() { "{}" } else { text };
    serde_json::from_str(source)
        .map_err(|err| format!("Invalid JSON body: {}", json_decode_error(&err, source)))
}

async fn report_api_get(state: AppState, query: &str) -> Response {
    let q = parse_qs_first(query);
    let card_id = q
        .get("card_id")
        .map(|s| s.trim().to_string())
        .unwrap_or_default();
    let comment_id = q
        .get("comment_id")
        .map(|s| s.trim().to_string())
        .unwrap_or_default();
    if !comment_id.is_empty() {
        match report_detail(&state.config, &card_id, &comment_id) {
            Ok(detail) => {
                let url = match report_url(
                    &approval_base(&state),
                    &webhook_secret(&state),
                    &card_id,
                    &comment_id,
                ) {
                    Ok(url) => url,
                    Err(err) => {
                        return json_error_body(status_for_report_error(&err), err.message());
                    }
                };
                let mut body = Map::new();
                body.insert("report".into(), detail);
                body.insert("url".into(), Value::String(url));
                JsonBody(StatusCode::OK, Value::Object(body)).into_response()
            }
            Err(err) => json_error_body(status_for_report_error(&err), err.message()),
        }
    } else {
        match report_summary(&state.config, &card_id) {
            Ok(summary) => {
                let mut body = Map::new();
                body.insert("report".into(), summary.unwrap_or(Value::Null));
                JsonBody(StatusCode::OK, Value::Object(body)).into_response()
            }
            Err(err) => json_error_body(status_for_report_error(&err), err.message()),
        }
    }
}

fn report_action_lock(card_id: &str, comment_id: &str) -> std::sync::Arc<tokio::sync::Mutex<()>> {
    use std::collections::HashMap;
    use std::sync::{Arc, Mutex, OnceLock};

    type ReportActionLockMap = Mutex<HashMap<(String, String), Arc<tokio::sync::Mutex<()>>>>;

    static LOCKS: OnceLock<ReportActionLockMap> = OnceLock::new();
    let map = LOCKS.get_or_init(|| Mutex::new(HashMap::new()));
    let mut guard = map.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    guard
        .entry((card_id.to_string(), comment_id.to_string()))
        .or_insert_with(|| Arc::new(tokio::sync::Mutex::new(())))
        .clone()
}

async fn report_api_post(state: AppState, request: Request) -> Response {
    if cross_origin_write(request.headers()) {
        return json_error_body(StatusCode::FORBIDDEN, "cross-origin writes are not allowed");
    }
    let data = match read_report_json_body(request).await {
        Ok(data) => data,
        Err(message) => return json_error_body(StatusCode::BAD_REQUEST, message),
    };
    let Value::Object(data) = data else {
        return json_error_body(StatusCode::BAD_REQUEST, "Expected JSON object");
    };
    let card_id = trimmed_text_field(&data, "card_id");
    let comment_id = trimmed_text_field(&data, "comment_id");
    let action = trimmed_text_field(&data, "action");
    let answers = data.get("answers");
    let reply_text = data.get("reply_text");
    let form = match build_qa_form(&action, answers, reply_text) {
        Ok(form) => form,
        Err(message) => return json_error_body(StatusCode::BAD_REQUEST, message),
    };
    let lock = report_action_lock(&card_id, &comment_id);
    let _guard = lock.lock().await;
    let report = match report_detail(&state.config, &card_id, &comment_id) {
        Ok(report) => report,
        Err(err) => return json_error_body(status_for_report_error(&err), err.message()),
    };
    let still_open = report.get("still_open").and_then(Value::as_bool);
    let config = state.config.as_ref();
    let board = Board::new(config);
    let runner = state.runner.clone();
    let result = apply_report_action_with(
        config,
        &board,
        &report,
        &action,
        &form,
        still_open,
        |task_id| runner.enqueue(task_id),
    );
    cleanup_report_done(&state, &action, &card_id, &result);
    match result {
        Ok((409, message)) => json_error_body(StatusCode::CONFLICT, message),
        Ok((_, message)) => {
            let mut body = Map::new();
            body.insert("ok".into(), Value::Bool(true));
            body.insert("flash".into(), Value::String(message));
            JsonBody(StatusCode::OK, Value::Object(body)).into_response()
        }
        Err(err) => json_error_body(StatusCode::INTERNAL_SERVER_ERROR, err),
    }
}

pub async fn report_api_route(State(state): State<AppState>, req: Request) -> Response {
    let method = req.method().clone();
    if method == axum::http::Method::GET {
        let query = req.uri().query().unwrap_or("").to_string();
        return report_api_get(state, &query).await;
    }
    if method == axum::http::Method::POST {
        return report_api_post(state, req).await;
    }
    StatusCode::NOT_FOUND.into_response()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn body_readers_handle_missing_content_length() {
        let req_form = Request::builder()
            .method("POST")
            .uri("/report?t=t1&c=c1&s=sig")
            .body(Body::from("action=proceed"))
            .unwrap();
        assert_eq!(declared_body(req_form).await.unwrap(), b"action=proceed");

        let req_json = Request::builder()
            .method("POST")
            .uri("/api/kanban/report")
            .body(Body::from(r#"{"card_id":"t1","action":"proceed"}"#))
            .unwrap();
        let parsed = read_report_json_body(req_json).await.unwrap();
        assert_eq!(parsed["card_id"], "t1");
        assert_eq!(parsed["action"], "proceed");
    }
}
