//! Signed-link routes: `/access`, `/proceed`, `/setup`, `/api/kanban/access`.
//!
//! Mirrors `belphegor/approvals.py`, `belphegor/intake.py`,
//! `belphegor/web/server.py` (`do_GET`/`do_POST` and the JSON helpers) and
//! `page_theme.py` for the standalone pages.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{HeaderMap, Method, StatusCode, header};
use axum::response::{IntoResponse, Response};
use serde::Serialize;
use serde_json::Value;

use crate::api::AppState;
use crate::approvals_format::ACCESS_REQUEST_HEAD;
use crate::board_ops::{Board, Comment, Task};
use crate::config::Config;
use crate::page_theme::{BODY_FONT, FONT_FACE_CSS, THEME_COLOR_LIGHT, theme_css_all};
use crate::report_store::hmac_sha256_hex;

const INTAKE_HEAD: &str = "⚙️ Configure this run";
const REPO_LABEL_PREFIX: &str = "repo:";
const SCRATCH_LABEL: &str = "scratch";
const WORKTREE_LABEL: &str = "worktree";
const INPLACE_LABEL: &str = "in-place";
const JSON_BODY_LIMIT: usize = 1024 * 1024;

// ---------------------------------------------------------------------------
// Standalone page shell (`approvals.access_page` + `_access_page_css`)
// ---------------------------------------------------------------------------

fn access_page_css() -> String {
    let primary_button = "font:inherit;font-size:.88rem;font-weight:500;padding:8px 14px;\
border:1px solid var(--md-primary);border-radius:8px;background:var(--md-primary);\
color:var(--md-on-primary);cursor:pointer";
    let mut css = String::new();
    css.push_str(FONT_FACE_CSS);
    css.push_str(&theme_css_all("  "));
    css.push_str(&format!(
        "body{{font:16px/1.5 {BODY_FONT};background:var(--bg);color:var(--text);\
display:grid;place-items:center;min-height:100vh;margin:0;padding:24px;box-sizing:border-box}}\
main{{width:min(28rem,100%);padding:24px;background:var(--card);\
border:1px solid var(--border);border-radius:12px}}\
h2{{margin:0 0 12px;font-size:1.1rem}}\
p{{margin:.5rem 0}}\
button{{{primary_button}}}\
button:hover{{border-color:var(--accent)}}\
button:focus-visible{{outline:2px solid var(--accent);outline-offset:1px}}\
a{{color:var(--accent)}}\
code{{background:var(--input);padding:.1rem .3rem;border-radius:4px;\
font-family:var(--mono)}}\
fieldset{{border:1px solid var(--border);border-radius:8px;padding:.8rem 1rem;\
margin:0 0 1rem}}\
legend{{color:var(--muted)}}\
.access-select,.access-input{{width:100%;box-sizing:border-box;padding:7px 9px;\
border:1px solid var(--border);border-radius:8px;background:var(--input);\
color:var(--text);font:inherit;font-size:.88rem}}\
.access-select{{font-family:var(--mono)}}\
.access-input{{margin-top:.55rem}}\
.access-select:focus,.access-input:focus{{outline:none;border-color:var(--accent)}}\
.access-note{{color:var(--muted);font-size:.82rem}}"
    ));
    css
}

/// `approvals.access_page`: standalone signed-link page shell.
pub fn access_page(
    title: &str,
    body: &str,
    button: Option<&str>,
    auto_close_url: Option<&str>,
) -> String {
    let form = match button.filter(|text| !text.is_empty()) {
        Some(label) => format!(
            "<form method=\"post\"><button type=\"submit\">{}</button></form>",
            html_escape(label)
        ),
        None => String::new(),
    };
    let script = match auto_close_url.filter(|url| !url.is_empty()) {
        Some(url) => format!(
            "<script>setTimeout(() => {{ try {{ window.close(); }} catch (_) {{}} \
setTimeout(() => {{ if (!window.closed) location.replace({}); }}, 250);}}, 350);</script>",
            py_json_dumps_string(url)
        ),
        None => String::new(),
    };
    let escaped = html_escape(title);
    format!(
        "<!doctype html><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width\">\n\
<link rel=\"icon\" href=\"/static/favicon.svg\" type=\"image/svg+xml\">\n\
<link rel=\"icon\" href=\"/static/favicon.ico\" sizes=\"any\">\n\
<link rel=\"apple-touch-icon\" href=\"/static/apple-touch-icon.png\">\n\
<link rel=\"manifest\" href=\"/static/site.webmanifest\">\n\
<meta name=\"theme-color\" content=\"{THEME_COLOR_LIGHT}\">\n\
<title>{escaped}</title>\n\
<script src=\"/static/theme.js\"></script>\n\
<style>{}</style>\n\
<main><h2>{escaped}</h2>{body}{form}</main>{script}",
        access_page_css()
    )
}

fn html_escape(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#x27;"),
            other => out.push(other),
        }
    }
    out
}

fn py_json_dumps_string(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            ch if (ch as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", ch as u32));
            }
            ch if (ch as u32) <= 0x7f => out.push(ch),
            ch if (ch as u32) <= 0xffff => {
                out.push_str(&format!("\\u{:04x}", ch as u32));
            }
            ch => {
                let code = ch as u32 - 0x10000;
                let high = 0xd800 + (code >> 10);
                let low = 0xdc00 + (code & 0x3ff);
                out.push_str(&format!("\\u{high:04x}\\u{low:04x}"));
            }
        }
    }
    out.push('"');
    out
}

fn py_capitalize(text: &str) -> String {
    let mut chars = text.chars();
    let Some(first) = chars.next() else {
        return String::new();
    };
    let mut out = first.to_uppercase().collect::<String>();
    out.push_str(&chars.as_str().to_lowercase());
    out
}

fn html_response(status: u16, page: String) -> Response {
    let code = StatusCode::from_u16(status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    Response::builder()
        .status(code)
        .header(header::CONTENT_TYPE, "text/html; charset=utf-8")
        .header(header::CONTENT_LENGTH, page.len())
        .body(Body::from(page))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

fn error_page_response(message: &str) -> Response {
    html_response(
        500,
        access_page(
            "Error",
            &format!("<p>{}</p>", html_escape(message)),
            None,
            None,
        ),
    )
}

// ---------------------------------------------------------------------------
// Query/form parsing and crypto helpers
// ---------------------------------------------------------------------------

fn is_py_space(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\u{1c}'..='\u{1f}')
}

fn hex_digit(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

/// `urllib.parse.unquote_plus`: `+` -> space, percent-decode, UTF-8 replace.
fn unquote_plus(raw: &str) -> String {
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

/// `{k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}`: blank values
/// dropped, first non-blank value wins, `+` -> space, UTF-8 replacement.
fn parse_qs_first(raw: &str) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for field in raw.split('&') {
        if field.is_empty() {
            continue;
        }
        let (name, value) = match field.split_once('=') {
            Some((name, value)) => (name, value),
            None => (field, ""),
        };
        let value = unquote_plus(value);
        if value.is_empty() {
            continue;
        }
        let name = unquote_plus(name);
        out.entry(name).or_insert(value);
    }
    out
}

fn sign_access_value(
    secret: &str,
    task_id: &str,
    comment_id: &str,
    action: &str,
    items: &[String],
) -> String {
    let msg = format!("{task_id}|{comment_id}|{action}|{}", items.join(","));
    hmac_sha256_hex(secret, &msg)[..32].to_string()
}

fn sign_proceed_value(secret: &str, task_id: &str, comment_id: &str) -> String {
    let msg = format!("{task_id}|{comment_id}|proceed");
    hmac_sha256_hex(secret, &msg)[..32].to_string()
}

fn sign_setup_value(secret: &str, task_id: &str) -> String {
    let msg = format!("setup|{task_id}");
    hmac_sha256_hex(secret, &msg)[..32].to_string()
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    let mut diff = a.len() ^ b.len();
    for idx in 0..a.len().max(b.len()) {
        let left = a.get(idx).copied().unwrap_or(0);
        let right = b.get(idx).copied().unwrap_or(0);
        diff |= usize::from(left ^ right);
    }
    diff == 0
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

fn public_url(state: &AppState) -> String {
    let configured = state.config.public_url.trim().to_string();
    if !configured.is_empty() {
        return configured;
    }
    state
        .env
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .get("BELPHEGOR_PUBLIC_URL")
        .map(|value| value.trim().to_string())
        .unwrap_or_default()
}

fn task_url(state: &AppState, task_id: &str) -> String {
    let mut base = public_url(state);
    while base.ends_with('/') {
        base.pop();
    }
    if let Some(stripped) = base.strip_suffix("/kanban") {
        base = stripped.to_string();
    }
    let id = crate::db::py_strip(task_id);
    if base.is_empty() {
        format!("/kanban#card={id}")
    } else {
        format!("{base}/kanban#card={id}")
    }
}

fn back_link(task_url: &str, label: &str) -> String {
    format!("<p><a href=\"{task_url}\">{label}</a></p>")
}

// ---------------------------------------------------------------------------
// Access items parsing (state-aware port of `approvals.parse_access_items`)
// ---------------------------------------------------------------------------

fn available_access_kinds(config_file: &Path) -> Vec<String> {
    crate::tools::list_tools_sync(config_file)
        .into_iter()
        .filter(|tool| tool.state == "enabled")
        .map(|tool| tool.kind)
        .collect()
}

fn normalize_access_item(item: &str, known: &[String]) -> Result<String, String> {
    let item = item.trim().trim_matches('`').to_lowercase();
    if let Some((kind, _)) = item.split_once(':') {
        return Err(format!(
            "`{item}`: access items are bare tool kinds; `{kind}:<variant>` is not supported"
        ));
    }
    if !known.iter().any(|candidate| candidate == &item) {
        return Err(format!("`{item}`: unknown or disabled access type"));
    }
    Ok(item)
}

fn parse_access_items_known(raw: &str, known: &[String]) -> (Vec<String>, Vec<String>) {
    let Some(tokens) = leading_access_items(raw) else {
        return scan_known_access_items(raw, known);
    };
    let mut items = Vec::new();
    let mut errors = Vec::new();
    for token in tokens {
        match normalize_access_item(&token, known) {
            Ok(item) => items.push(item),
            Err(error) => errors.push(error),
        }
    }
    (items, errors)
}

fn leading_access_items(raw: &str) -> Option<Vec<String>> {
    let text =
        raw.trim_start_matches(|c: char| is_py_space(c) || matches!(c, '*' | '>' | '_' | '~'));
    let bytes = text.as_bytes();
    let mut tokens: Vec<String> = Vec::new();
    let mut pos = 0;
    loop {
        let Some((token, end)) = access_token_at(text, pos) else {
            return if tokens.is_empty() {
                None
            } else {
                Some(tokens)
            };
        };
        tokens.push(token);
        pos = end;
        let mut j = pos;
        while j < bytes.len() && matches!(bytes[j], b' ' | b'\t') {
            j += 1;
        }
        if j < bytes.len() && bytes[j] == b',' {
            pos = j + 1;
            while pos < bytes.len() && matches!(bytes[pos], b' ' | b'\t') {
                pos += 1;
            }
            continue;
        }
        if j >= bytes.len() {
            return Some(tokens);
        }
        let next = text[j..].chars().next()?;
        if "\n\r.;!)]}(—–-".contains(next) {
            return Some(tokens);
        }
        return None;
    }
}

fn access_token_at(text: &str, pos: usize) -> Option<(String, usize)> {
    let mut rest = &text[pos..];
    if let Some(stripped) = rest.strip_prefix('`') {
        rest = stripped;
    }
    let (body, consumed) = take_access_body(rest)?;
    let mut token = body.to_string();
    rest = &rest[consumed..];
    if let Some(after_colon) = rest.strip_prefix(':')
        && let Some((variant, variant_len)) = take_access_body(after_colon)
    {
        token.push(':');
        token.push_str(variant);
        rest = &after_colon[variant_len..];
    }
    if let Some(stripped) = rest.strip_prefix('`') {
        rest = stripped;
    }
    Some((token, text.len() - rest.len()))
}

fn take_access_body(text: &str) -> Option<(&str, usize)> {
    let first = text.chars().next()?;
    if !first.is_ascii_alphanumeric() {
        return None;
    }
    let mut end = 0;
    for (index, ch) in text.char_indices() {
        if !(ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '-')) {
            break;
        }
        end = index + ch.len_utf8();
    }
    let body = text[..end].trim_end_matches(|c: char| !c.is_ascii_alphanumeric());
    if body.is_empty() {
        return None;
    }
    Some((body, body.len()))
}

fn scan_known_access_items(raw: &str, known: &[String]) -> (Vec<String>, Vec<String>) {
    let haystack = raw.to_ascii_lowercase();
    let bytes = haystack.as_bytes();
    let mut found: Vec<(usize, String)> = Vec::new();
    for kind in known {
        let needle = kind.to_ascii_lowercase();
        if needle.is_empty() {
            continue;
        }
        let mut from = 0;
        while let Some(offset) = haystack[from..].find(&needle) {
            let start = from + offset;
            let end = start + needle.len();
            let before_ok = start == 0 || {
                let previous = bytes[start - 1];
                !(previous.is_ascii_alphanumeric() || matches!(previous, b'_' | b':' | b'-'))
            };
            let after_ok = match bytes.get(end) {
                None => true,
                Some(byte) => !(byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-')),
            };
            if before_ok && after_ok {
                found.push((start, kind.to_string()));
                break;
            }
            from = start + needle.len().max(1);
        }
    }
    found.sort_by_key(|(position, _)| *position);
    let mut items = Vec::new();
    let mut errors = Vec::new();
    for (_, kind) in found {
        match normalize_access_item(&kind, known) {
            Ok(item) => items.push(item),
            Err(error) => errors.push(error),
        }
    }
    (items, errors)
}

// ---------------------------------------------------------------------------
// Open-link helpers (`agent_output.link_still_open` / `request_still_open`)
// ---------------------------------------------------------------------------

fn is_regex_space(ch: char) -> bool {
    is_py_space(ch)
}

fn strip_bold_marker_line(body: &str) -> &str {
    let trimmed = body.trim_start_matches(is_regex_space);
    let Some(after) = trimmed.strip_prefix("**") else {
        return body;
    };
    let mut count = 0usize;
    let mut close: Option<usize> = None;
    for (index, ch) in after.char_indices() {
        if ch == '*' || ch == '\n' {
            if ch == '*' && after[index..].starts_with("**") && (1..=80).contains(&count) {
                close = Some(index + 2);
            }
            break;
        }
        count += 1;
        if count > 80 {
            break;
        }
    }
    let Some(end) = close else {
        return body;
    };
    let rest = &after[end..];
    let ws_len = rest
        .find(|ch: char| !is_regex_space(ch))
        .unwrap_or(rest.len());
    if rest[..ws_len].contains('\n') {
        &rest[ws_len..]
    } else {
        body
    }
}

fn pr_link_url(body: &str) -> Option<&str> {
    let body = strip_bold_marker_line(body);
    let mut text = body.trim_start_matches(is_regex_space);
    if let Some(rest) = text.strip_prefix('🔗') {
        text = rest.trim_start_matches(is_regex_space);
    }
    let prefix = text.get(.."pull request:".len())?;
    if !prefix.eq_ignore_ascii_case("pull request:") {
        return None;
    }
    let rest = text["pull request:".len()..].trim_matches(is_regex_space);
    if rest.is_empty() || rest.chars().any(is_regex_space) {
        return None;
    }
    Some(rest)
}

fn is_word_char(ch: char) -> bool {
    ch.is_alphanumeric() || ch == '_'
}

fn is_pr_url(url: &str) -> bool {
    let Some(rest) = url.strip_prefix("https://") else {
        return false;
    };
    let Some((authority, path)) = rest.split_once('/') else {
        return false;
    };
    let host = match authority.rsplit_once(':') {
        Some((host, port)) if !port.is_empty() && port.bytes().all(|b| b.is_ascii_digit()) => host,
        _ => authority,
    };
    if host.is_empty() {
        return false;
    }
    let labels: Vec<&str> = host.split('.').collect();
    if labels.len() < 2 {
        return false;
    }
    for label in &labels[..labels.len() - 1] {
        let mut chars = label.chars();
        let Some(first) = chars.next() else {
            return false;
        };
        let Some(last) = label.chars().last() else {
            return false;
        };
        if !first.is_ascii_alphanumeric() || !last.is_ascii_alphanumeric() {
            return false;
        }
        if !label
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '-')
        {
            return false;
        }
    }
    let last = labels[labels.len() - 1];
    if last.len() < 2 || last.bytes().any(|b| !b.is_ascii_alphabetic()) {
        return false;
    }
    let parts: Vec<&str> = path.split('/').collect();
    !(parts.len() != 4
        || parts[0].is_empty()
        || parts[1].is_empty()
        || !parts[2].eq_ignore_ascii_case("pull")
        || parts[3].is_empty()
        || !parts[3].bytes().all(|b| b.is_ascii_digit()))
}

fn is_pr_link_comment(comment: &Comment) -> bool {
    pr_link_url(&comment.body_text).is_some_and(is_pr_url)
}

fn link_still_open(comments: &[Comment], comment_id: &str) -> bool {
    if comments.is_empty() {
        return false;
    }
    if comment_id.is_empty() {
        return true;
    }
    let Some(index) = comments.iter().position(|c| c.id == comment_id) else {
        return false;
    };
    comments[index + 1..].iter().all(is_pr_link_comment)
}

fn request_still_open(board: &Board, task_id: &str, comment_id: &str) -> Result<bool, String> {
    let comments = board.get_comments(task_id)?;
    if !link_still_open(&comments, comment_id) {
        return Ok(false);
    }
    let target = comments.iter().find(|c| c.id == comment_id);
    Ok(target.is_some_and(|c| c.body_text.contains(ACCESS_REQUEST_HEAD)))
}

// ---------------------------------------------------------------------------
// Access decisions
// ---------------------------------------------------------------------------

fn pending_request_items(
    state: &AppState,
    board: &Board,
    task_id: &str,
    comment_id: &str,
) -> Result<Vec<String>, String> {
    let comments = board.get_comments(task_id)?;
    let target = comments.iter().find(|c| c.id == comment_id);
    let body = target.map(|c| c.body_text.as_str()).unwrap_or("");
    let Some(pos) = body.find(ACCESS_REQUEST_HEAD) else {
        return Ok(Vec::new());
    };
    let raw = &body[pos + ACCESS_REQUEST_HEAD.len()..];
    let known = available_access_kinds(&state.config.config_file);
    let (items, _errors) = parse_access_items_known(raw, &known);
    Ok(items)
}

fn decide_access(
    state: &AppState,
    board: &Board,
    task_id: &str,
    comment_id: &str,
    action: &str,
    items: Option<&[String]>,
) -> Result<(u16, String), String> {
    let action = crate::db::py_strip(action).to_lowercase();
    if action != "approve" && action != "deny" {
        return Ok((400, "Unknown access action.".to_string()));
    }

    let pending = pending_request_items(state, board, task_id, comment_id)?;
    let selected: Vec<String> = match items {
        None => pending.clone(),
        Some(list) => {
            let mut selected = Vec::new();
            for raw in list {
                let stripped = crate::db::py_strip(raw);
                if !stripped.is_empty() {
                    selected.push(stripped.trim_matches('`').to_lowercase());
                }
            }
            selected
        }
    };

    if !request_still_open(board, task_id, comment_id)? {
        return Ok((
            409,
            "This request was already answered or superseded.".to_string(),
        ));
    }
    if selected.is_empty() {
        return Ok((400, "No access items were requested.".to_string()));
    }
    let not_requested: Vec<String> = selected
        .iter()
        .filter(|item| !pending.contains(item))
        .cloned()
        .collect();
    if !not_requested.is_empty() {
        return Ok((
            400,
            format!(
                "These items were not part of the request: {}.",
                not_requested.join(", ")
            ),
        ));
    }

    board.post_user_comment(task_id, &format!("{action} {}", selected.join(" ")))?;
    state.runner.enqueue(task_id);
    let joined = selected.join(", ");
    if action == "approve" {
        Ok((
            200,
            format!("Access approved: {joined}. The agent will resume shortly."),
        ))
    } else {
        Ok((
            200,
            format!("Access denied: {joined}. The agent will continue shortly."),
        ))
    }
}

// ---------------------------------------------------------------------------
// `/access`
// ---------------------------------------------------------------------------

pub async fn access_route(State(state): State<AppState>, req: Request) -> Response {
    let method = req.method().clone();
    if req.uri().query().is_none() {
        if method == Method::POST {
            return crate::webhook::handle(state, req).await;
        }
        return StatusCode::NOT_FOUND.into_response();
    }
    if method != Method::GET && method != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    let query = req.uri().query().unwrap_or("").to_string();
    if method == Method::POST {
        let _ = read_declared_body(req).await;
    }
    match handle_access_click(&state, &method, &query) {
        Ok((status, page)) => html_response(status, page),
        Err(message) => error_page_response(&message),
    }
}

fn handle_access_click(
    state: &AppState,
    method: &Method,
    query: &str,
) -> Result<(u16, String), String> {
    let q = parse_qs_first(query);
    let (Some(task_id), Some(comment_id), Some(action)) = (q.get("t"), q.get("c"), q.get("a"))
    else {
        return Ok((
            400,
            access_page("Bad link", "<p>This link is malformed.</p>", None, None),
        ));
    };
    let raw_i = q.get("i").map(String::as_str).unwrap_or("");
    let items: Vec<String> = raw_i
        .split(',')
        .filter(|item| !item.is_empty())
        .map(str::to_string)
        .collect();

    let secret = webhook_secret(state);
    let expected = sign_access_value(&secret, task_id, comment_id, action, &items);
    let supplied = q.get("s").map(String::as_str).unwrap_or("");
    if !matches!(action.as_str(), "approve" | "deny")
        || !constant_time_eq(supplied.as_bytes(), expected.as_bytes())
    {
        return Ok((
            403,
            access_page(
                "Invalid link",
                "<p>This link's signature doesn't match.</p>",
                None,
                None,
            ),
        ));
    }

    let url = task_url(state, task_id);
    let back = back_link(&url, "Back to the task");
    let board = &state.runner.runtime().board;
    if !request_still_open(board, task_id, comment_id)? {
        return Ok((
            409,
            access_page(
                "Already answered",
                &format!("<p>This request was already answered or superseded.</p>{back}"),
                None,
                None,
            ),
        ));
    }

    let what = items
        .iter()
        .map(|item| format!("<code>{}</code>", html_escape(item)))
        .collect::<Vec<_>>()
        .join(", ");
    if method == Method::GET {
        let verb = if action == "approve" { "Grant" } else { "Deny" };
        return Ok((
            200,
            access_page(
                &format!("{verb} access for task #{task_id}?"),
                &format!(
                    "<p>{verb} {what} to {} for this task.</p>",
                    html_escape(&state.config.agent)
                ),
                Some(&format!("{verb} access")),
                None,
            ),
        ));
    }

    let selected = if items.is_empty() {
        None
    } else {
        Some(items.as_slice())
    };
    let (status, message) = decide_access(state, board, task_id, comment_id, action, selected)?;
    if status == 409 {
        return Ok((
            409,
            access_page(
                "Already answered",
                &format!("<p>{}</p>{back}", html_escape(&message)),
                None,
                None,
            ),
        ));
    }
    if status == 400 {
        return Ok((
            400,
            access_page(
                "Cannot grant access",
                &format!("<p>{}</p>{back}", html_escape(&message)),
                None,
                None,
            ),
        ));
    }
    let done = if action == "approve" {
        "Approved"
    } else {
        "Denied"
    };
    let listed = if items.is_empty() {
        "access request".to_string()
    } else {
        items.join(", ")
    };
    Ok((
        200,
        access_page(
            &format!("{done}: {listed}"),
            &format!("<p>The agent will continue shortly. Returning to card…</p>{back}"),
            None,
            Some(&url),
        ),
    ))
}

// ---------------------------------------------------------------------------
// `/proceed`
// ---------------------------------------------------------------------------

pub async fn proceed_route(State(state): State<AppState>, req: Request) -> Response {
    let method = req.method().clone();
    if req.uri().query().is_none() {
        if method == Method::POST {
            return crate::webhook::handle(state, req).await;
        }
        return StatusCode::NOT_FOUND.into_response();
    }
    if method != Method::GET && method != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    let query = req.uri().query().unwrap_or("").to_string();
    match handle_proceed_click(&state, &method, &query) {
        Ok((status, page)) => html_response(status, page),
        Err(message) => error_page_response(&message),
    }
}

fn handle_proceed_click(
    state: &AppState,
    method: &Method,
    query: &str,
) -> Result<(u16, String), String> {
    let q = parse_qs_first(query);
    let (Some(task_id), Some(comment_id)) = (q.get("t"), q.get("c")) else {
        return Ok((
            400,
            access_page("Bad link", "<p>This link is malformed.</p>", None, None),
        ));
    };
    let secret = webhook_secret(state);
    let expected = sign_proceed_value(&secret, task_id, comment_id);
    let supplied = q.get("s").map(String::as_str).unwrap_or("");
    if !constant_time_eq(supplied.as_bytes(), expected.as_bytes()) {
        return Ok((
            403,
            access_page(
                "Invalid link",
                "<p>This link's signature doesn't match.</p>",
                None,
                None,
            ),
        ));
    }

    let url = task_url(state, task_id);
    let back = back_link(&url, "Back to the task");
    let board = &state.runner.runtime().board;
    let comments = board.get_comments(task_id)?;
    if !link_still_open(&comments, comment_id) {
        return Ok((
            409,
            access_page(
                "Already answered",
                &format!("<p>This spec was already answered or superseded.</p>{back}"),
                None,
                None,
            ),
        ));
    }
    if method == Method::GET {
        return Ok((
            200,
            access_page(
                &format!("Implement task #{task_id}?"),
                &format!(
                    "<p>{} will exit plan-only mode and implement the spec.</p>",
                    html_escape(&state.config.agent)
                ),
                Some("Do it"),
                None,
            ),
        ));
    }
    board.post_user_comment(task_id, "do it")?;
    state.runner.enqueue(task_id);
    Ok((
        200,
        access_page(
            "Starting implementation",
            &format!("<p>The agent will start implementing shortly. Returning to card…</p>{back}"),
            None,
            Some(&url),
        ),
    ))
}

// ---------------------------------------------------------------------------
// `/setup`
// ---------------------------------------------------------------------------

fn file_name_string(path: &Path) -> String {
    path.file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default()
}

fn read_dir_sorted(path: &Path) -> Result<Vec<PathBuf>, String> {
    let mut out = Vec::new();
    let entries = std::fs::read_dir(path).map_err(|err| err.to_string())?;
    for entry in entries {
        let entry = entry.map_err(|err| err.to_string())?;
        out.push(entry.path());
    }
    out.sort();
    Ok(out)
}

fn insert_ordered(out: &mut Vec<(String, PathBuf)>, key: String, value: PathBuf) {
    if let Some(existing) = out.iter_mut().find(|(name, _)| *name == key) {
        existing.1 = value;
    } else {
        out.push((key, value));
    }
}

/// `workspace.discover_repos`, preserving Python dict insertion order.
fn discover_repos_ordered(config: &Config) -> Result<Vec<(String, PathBuf)>, String> {
    let mut out: Vec<(String, PathBuf)> = Vec::new();
    if config.repos_root.is_dir() {
        for child in read_dir_sorted(&config.repos_root)? {
            let name = file_name_string(&child);
            if name.starts_with('.') {
                continue;
            }
            if child.is_dir() && child.join(".git").exists() {
                let resolved = std::fs::canonicalize(&child).unwrap_or(child);
                insert_ordered(&mut out, name.to_lowercase(), resolved);
            }
        }
    }
    for (name, path) in &config.extra_repos {
        insert_ordered(&mut out, name.clone(), path.clone());
    }
    Ok(out)
}

/// `workspace.discover_workdirs` keys only, for workspace-mode classification.
fn discover_workdir_keys(config: &Config) -> Result<HashSet<String>, String> {
    let mut out: HashSet<String> = HashSet::new();
    if config.repos_root.is_dir() {
        for child in read_dir_sorted(&config.repos_root)? {
            let name = file_name_string(&child);
            if name.starts_with('.') || !child.is_dir() {
                continue;
            }
            let key = name.to_lowercase();
            if child.join(".git").exists() {
                out.insert(key);
            } else {
                for sub in read_dir_sorted(&child)? {
                    let sub_name = file_name_string(&sub);
                    if sub_name.starts_with('.') || !sub.is_dir() || !sub.join(".git").exists() {
                        continue;
                    }
                    out.insert(key);
                    break;
                }
            }
        }
    }
    for (name, path) in &config.extra_repos {
        if path.join(".git").exists() {
            out.insert(name.clone());
        } else if path.is_dir() {
            for sub in read_dir_sorted(path)? {
                let sub_name = file_name_string(&sub);
                if sub_name.starts_with('.') || !sub.is_dir() || !sub.join(".git").exists() {
                    continue;
                }
                out.insert(name.clone());
                break;
            }
        }
    }
    Ok(out)
}

fn workspace_mode_of(
    task: &Task,
    config: &Config,
    workdir_keys: &HashSet<String>,
) -> Option<String> {
    let low: Vec<String> = task
        .labels
        .iter()
        .map(|label| crate::db::py_strip(&label.title).to_lowercase())
        .collect();
    let board_key = crate::db::py_strip(&task.board_name).to_lowercase();
    if !board_key.is_empty() && !workdir_keys.contains(&board_key) {
        return Some(SCRATCH_LABEL.to_string());
    }
    if low.iter().any(|label| label == SCRATCH_LABEL) {
        return Some(SCRATCH_LABEL.to_string());
    }
    if low
        .iter()
        .any(|label| *label == config.just_do_it_label.to_lowercase())
    {
        return Some(WORKTREE_LABEL.to_string());
    }
    if low.iter().any(|label| label == INPLACE_LABEL) {
        return Some(INPLACE_LABEL.to_string());
    }
    if low.iter().any(|label| label == WORKTREE_LABEL) {
        return Some(WORKTREE_LABEL.to_string());
    }
    if low.iter().any(|label| label.starts_with(REPO_LABEL_PREFIX)) {
        return Some(WORKTREE_LABEL.to_string());
    }
    if !board_key.is_empty() {
        return Some(WORKTREE_LABEL.to_string());
    }
    None
}

fn resolve_repo_name(
    task: &Task,
    repos: &[(String, PathBuf)],
    config: &Config,
) -> Result<Option<String>, String> {
    let keys: HashMap<&str, &PathBuf> = repos
        .iter()
        .map(|(key, path)| (key.as_str(), path))
        .collect();
    let stripped: Vec<String> = task
        .labels
        .iter()
        .map(|label| crate::db::py_strip(&label.title).to_string())
        .collect();
    let lower: Vec<String> = stripped.iter().map(|label| label.to_lowercase()).collect();
    if lower.iter().any(|label| label == SCRATCH_LABEL) {
        return Ok(None);
    }
    for (raw, low) in stripped.iter().zip(lower.iter()) {
        if !low.starts_with(REPO_LABEL_PREFIX) {
            continue;
        }
        let val = crate::db::py_strip(&raw[REPO_LABEL_PREFIX.len()..]);
        let key = val.to_lowercase();
        if keys.contains_key(key.as_str()) {
            return Ok(Some(key));
        }
        let path = crate::config::python_resolve_path(val);
        if path.is_dir() && path.join(".git").exists() {
            return Ok(Some(file_name_string(&path).to_lowercase()));
        }
        let mut available: Vec<&str> = keys.keys().copied().collect();
        available.sort();
        let available_text = if available.is_empty() {
            "none".to_string()
        } else {
            available.join(", ")
        };
        return Err(format!(
            "Card requests `repo:{val}`, which was not found under {} or BELPHEGOR_REPOS (available: {}).",
            config.repos_root.display(),
            available_text
        ));
    }
    let board_key = crate::db::py_strip(&task.board_name).to_lowercase();
    if !board_key.is_empty() && keys.contains_key(board_key.as_str()) {
        return Ok(Some(board_key));
    }
    Ok(None)
}

fn word_bounded_find(text: &str, needle: &str) -> bool {
    if needle.is_empty() {
        return false;
    }
    let first = needle.chars().next().unwrap_or('\0');
    let last = needle.chars().last().unwrap_or('\0');
    let mut offset = 0usize;
    while offset <= text.len() {
        let Some(found) = text[offset..].find(needle) else {
            return false;
        };
        let start = offset + found;
        let end = start + needle.len();
        let before_word = text[..start].chars().next_back().is_some_and(is_word_char);
        let after_word = text[end..].chars().next().is_some_and(is_word_char);
        if before_word != is_word_char(first) && after_word != is_word_char(last) {
            return true;
        }
        let Some(next_char) = text[start..].chars().next() else {
            return false;
        };
        offset = start + next_char.len_utf8();
    }
    false
}

fn guess_repo_from_text(task: &Task, repos: &[(String, PathBuf)]) -> Option<String> {
    let haystack = format!("{}\n{}", task.title, task.description).to_lowercase();
    let mut names: Vec<&String> = repos.iter().map(|(name, _)| name).collect();
    names.sort();
    for name in names {
        if word_bounded_find(&haystack, name) {
            return Some(name.clone());
        }
    }
    None
}

#[derive(Debug)]
enum SelectionError {
    Value(String),
    Other(String),
}

fn apply_intake_selection(
    board: &Board,
    task: &Task,
    config: &Config,
    repo_choice: &str,
    custom_path: &str,
) -> Result<String, SelectionError> {
    let repos = discover_repos_ordered(config).map_err(SelectionError::Other)?;
    let keys: HashSet<&str> = repos.iter().map(|(key, _)| key.as_str()).collect();
    board
        .remove_labels(task, |title| {
            crate::db::py_strip(title)
                .to_lowercase()
                .starts_with(REPO_LABEL_PREFIX)
        })
        .map_err(SelectionError::Other)?;

    let custom_path = crate::db::py_strip(custom_path).to_string();
    let repo_choice = crate::db::py_strip(repo_choice).to_lowercase();

    if !custom_path.is_empty() {
        let path = crate::config::python_resolve_path(&custom_path);
        if !(path.is_dir() && path.join(".git").exists()) {
            return Err(SelectionError::Value(format!(
                "Custom path is not a git repository: {custom_path}"
            )));
        }
        let matched = repos
            .iter()
            .find(|(_, candidate)| *candidate == path)
            .map(|(key, _)| key.clone());
        let label_val = matched.unwrap_or_else(|| path.display().to_string());
        board
            .add_label(&task.id, &format!("repo:{label_val}"), "1e88e5")
            .map_err(SelectionError::Other)?;
        Ok(format!("custom repository `{label_val}`"))
    } else if repo_choice.is_empty() || repo_choice == SCRATCH_LABEL {
        Ok("board default target".to_string())
    } else {
        if !keys.contains(repo_choice.as_str()) {
            return Err(SelectionError::Value(format!(
                "Unknown repository: {}",
                crate::db::py_repr_str(&repo_choice)
            )));
        }
        board
            .add_label(&task.id, &format!("repo:{repo_choice}"), "1e88e5")
            .map_err(SelectionError::Other)?;
        Ok(format!("repo `{repo_choice}`"))
    }
}

pub async fn setup_route(State(state): State<AppState>, req: Request) -> Response {
    let method = req.method().clone();
    if req.uri().query().is_none() {
        if method == Method::POST {
            return crate::webhook::handle(state, req).await;
        }
        return StatusCode::NOT_FOUND.into_response();
    }
    if method != Method::GET && method != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    let query = req.uri().query().unwrap_or("").to_string();
    let body = if method == Method::POST {
        match read_declared_body(req).await {
            Ok(bytes) => bytes,
            Err(message) => return error_page_response(&message),
        }
    } else {
        Vec::new()
    };
    match handle_setup_click(&state, &method, &query, &body) {
        Ok((status, page)) => html_response(status, page),
        Err(message) => error_page_response(&message),
    }
}

fn handle_setup_click(
    state: &AppState,
    method: &Method,
    query: &str,
    post_body: &[u8],
) -> Result<(u16, String), String> {
    let q = parse_qs_first(query);
    let task_id = q.get("t").cloned().unwrap_or_default();
    let secret = webhook_secret(state);
    let expected = sign_setup_value(&secret, &task_id);
    let supplied = q.get("s").map(String::as_str).unwrap_or("");
    if task_id.is_empty() || !constant_time_eq(supplied.as_bytes(), expected.as_bytes()) {
        return Ok((
            403,
            access_page(
                "Invalid link",
                "<p>This setup link's signature doesn't match.</p>",
                None,
                None,
            ),
        ));
    }

    let url = task_url(state, &task_id);
    let back = back_link(&url, "Back to the card");
    let board = &state.runner.runtime().board;
    let task = board.load_task(&task_id)?;
    let labels: Vec<String> = task.labels.iter().map(|l| l.title.clone()).collect();
    if crate::task_model::session_of(&labels, &state.config.agent).is_some() {
        return Ok((
            409,
            access_page(
                "Already started",
                &format!("<p>This card already has an active session.</p>{back}"),
                None,
                None,
            ),
        ));
    }

    if method == Method::GET {
        let repos = discover_repos_ordered(&state.config)?;
        let cur_repo = resolve_repo_name(&task, &repos, &state.config)?;
        let workdir_keys = discover_workdir_keys(&state.config)?;
        let cur_ws = workspace_mode_of(&task, &state.config, &workdir_keys);
        let default_repo = if cur_ws.as_deref() == Some(SCRATCH_LABEL) {
            String::new()
        } else if let Some(repo) = cur_repo {
            repo
        } else {
            guess_repo_from_text(&task, &repos).unwrap_or_default()
        };

        let mut options = vec![format!(
            "<option value=\"\"{}>None — board default target</option>",
            if default_repo.is_empty() {
                " selected"
            } else {
                ""
            }
        )];
        let mut sorted_repos = repos.clone();
        sorted_repos.sort_by(|a, b| a.0.cmp(&b.0));
        for (name, path) in sorted_repos {
            let selected = if name == default_repo {
                " selected"
            } else {
                ""
            };
            options.push(format!(
                "<option value=\"{}\"{}>{} ({})</option>",
                html_escape(&name),
                selected,
                html_escape(&name),
                html_escape(&path.display().to_string())
            ));
        }
        let agent = py_capitalize(&state.config.agent);
        let body = format!(
            "<p><strong>{}</strong></p>\
<form method=\"post\"><fieldset><legend>Repository</legend>\
<select id=\"repo\" name=\"repo\" class=\"access-select\">{}</select>\
<input id=\"custom_path\" name=\"custom_path\" class=\"access-input\" \
placeholder=\"Or custom git repo path (optional)\">\
</fieldset>\
<p class=\"access-note\">Every card always runs plan-first + orchestrated. \
The board decides the workspace: repo/workdir boards use an isolated worktree, \
the general board runs standalone scratch. \
There is no direct/just-do-it opt-out; comment to approve the plan and unlock implementation.</p>\
<button type=\"submit\">Save &amp; Start {}</button></form>{}",
            html_escape(&task.title),
            options.join(""),
            html_escape(&agent),
            back
        );
        let card_index: String = task
            .id
            .chars()
            .rev()
            .take(4)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect();
        let display_id = if card_index.is_empty() {
            task.id.as_str()
        } else {
            card_index.as_str()
        };
        return Ok((
            200,
            access_page(&format!("Configure card #{display_id}"), &body, None, None),
        ));
    }

    let text = String::from_utf8_lossy(post_body);
    let form = parse_qs_first(&text);
    let summary = match apply_intake_selection(
        board,
        &task,
        &state.config,
        form.get("repo").map(String::as_str).unwrap_or(""),
        form.get("custom_path").map(String::as_str).unwrap_or(""),
    ) {
        Ok(summary) => summary,
        Err(SelectionError::Value(message)) => {
            return Ok((
                400,
                access_page(
                    "Invalid selection",
                    &format!("<p>{}</p>{back}", html_escape(&message)),
                    None,
                    None,
                ),
            ));
        }
        Err(SelectionError::Other(message)) => return Err(message),
    };

    let comments = board.get_comments(&task_id)?;
    if let Some(intake) = comments
        .iter()
        .rev()
        .find(|comment| comment.is_bot && comment.body_text.contains(INTAKE_HEAD))
    {
        let _ = board.edit_comment(
            &task_id,
            &intake.id,
            &format!("⚙️ _Configured: `{summary}` — starting run…_"),
        );
    }
    state.runner.enqueue(&task_id);
    let agent = py_capitalize(&state.config.agent);
    Ok((
        200,
        access_page(
            &format!("Configured: {summary}"),
            &format!(
                "<p>{} is starting now. Returning to card…</p>{back}",
                html_escape(&agent)
            ),
            None,
            Some(&url),
        ),
    ))
}

// ---------------------------------------------------------------------------
// `/api/kanban/access`
// ---------------------------------------------------------------------------

#[derive(Serialize)]
struct AccessApiOk {
    ok: bool,
    flash: String,
}

#[derive(Serialize)]
struct AccessApiError {
    error: String,
}

fn json_error(status: StatusCode, message: String) -> Response {
    crate::api::JsonBody(status, AccessApiError { error: message }).into_response()
}

pub async fn access_api_route(State(state): State<AppState>, req: Request) -> Response {
    if req.method() != Method::POST {
        return StatusCode::NOT_FOUND.into_response();
    }
    if cross_origin_write(req.headers()) {
        return json_error(
            StatusCode::FORBIDDEN,
            "cross-origin writes are not allowed".to_string(),
        );
    }
    let data = match read_json_body(req).await {
        Ok(value) => value,
        Err(message) => return json_error(StatusCode::BAD_REQUEST, message),
    };
    let Value::Object(map) = data else {
        return json_error(StatusCode::BAD_REQUEST, "Expected JSON object".to_string());
    };
    let card_id = match validate_board_id(map.get("card_id"), "card_id") {
        Ok(id) => id,
        Err(message) => return json_error(StatusCode::BAD_REQUEST, message),
    };
    let comment_id = match validate_board_id(map.get("comment_id"), "comment_id") {
        Ok(id) => id,
        Err(message) => return json_error(StatusCode::BAD_REQUEST, message),
    };
    let action = py_text(map.get("action"));
    let items = match map.get("items") {
        None | Some(Value::Null) => None,
        Some(Value::Array(values)) => Some(values.iter().map(py_json_str).collect::<Vec<String>>()),
        Some(_) => {
            return json_error(StatusCode::BAD_REQUEST, "items must be a list".to_string());
        }
    };
    let board = &state.runner.runtime().board;
    match decide_access(
        &state,
        board,
        &card_id,
        &comment_id,
        &action,
        items.as_deref(),
    ) {
        Ok((200, message)) => crate::api::JsonBody(
            StatusCode::OK,
            AccessApiOk {
                ok: true,
                flash: message,
            },
        )
        .into_response(),
        Ok((status, message)) => json_error(
            StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_REQUEST),
            message,
        ),
        Err(message) => json_error(StatusCode::INTERNAL_SERVER_ERROR, message),
    }
}

fn validate_board_id(value: Option<&Value>, name: &str) -> Result<String, String> {
    let text = py_text(value);
    if text.is_empty() {
        return Err(format!("{name} is required"));
    }
    let valid = text.len() <= 128
        && !text.is_empty()
        && text
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-');
    if !valid {
        return Err(format!("invalid {name}"));
    }
    Ok(text)
}

/// Python truthiness for a JSON value.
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

/// `str(value)` for a JSON value, rendered like Python's `str`.
fn py_json_str(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(number) => number.to_string(),
        Value::String(text) => text.clone(),
        Value::Array(_) | Value::Object(_) => py_json_repr(value),
    }
}

fn py_json_repr(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(number) => number.to_string(),
        Value::String(text) => crate::db::py_repr_str(text),
        Value::Array(items) => format!(
            "[{}]",
            items
                .iter()
                .map(py_json_repr)
                .collect::<Vec<_>>()
                .join(", ")
        ),
        Value::Object(map) => format!(
            "{{{}}}",
            map.iter()
                .map(|(key, value)| format!(
                    "{}: {}",
                    crate::db::py_repr_str(key),
                    py_json_repr(value)
                ))
                .collect::<Vec<_>>()
                .join(", ")
        ),
    }
}

/// `str(value or "").strip()` (`server.py:1230-1231`).
fn py_text(value: Option<&Value>) -> String {
    match value {
        None => String::new(),
        Some(value) if py_falsy(value) => String::new(),
        Some(value) => crate::db::py_strip(&py_json_str(value)).to_string(),
    }
}

/// `_cross_origin_write` (`server.py:382-406`): reject a write whose `Origin`
/// host:port differs from the request `Host`.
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

async fn read_declared_body(request: Request) -> Result<Vec<u8>, String> {
    let declared = match request.headers().get(header::CONTENT_LENGTH) {
        None => 0i64,
        Some(raw) => {
            let text = raw
                .to_str()
                .map_err(|_| "Invalid Content-Length header".to_string())?
                .trim();
            if text.is_empty() {
                0
            } else {
                text.parse::<i64>()
                    .map_err(|_| "Invalid Content-Length header".to_string())?
            }
        }
    };
    if declared < 0 {
        return Err("Invalid Content-Length header".to_string());
    }
    let length = usize::try_from(declared).unwrap_or(0);
    if length == 0 {
        return Ok(Vec::new());
    }
    axum::body::to_bytes(request.into_body(), length)
        .await
        .map(|bytes| bytes.to_vec())
        .map_err(|_| "Invalid Content-Length header".to_string())
}

/// `_read_json_body`: `Content-Length` checks, then UTF-8 JSON, with an empty
/// body read as `{}` and Python's error text from `python_json_error`.
async fn read_json_body(request: Request) -> Result<Value, String> {
    let declared = match request.headers().get(header::CONTENT_LENGTH) {
        Some(raw) => raw
            .to_str()
            .unwrap_or("")
            .trim()
            .parse::<i64>()
            .map_err(|_| "Invalid Content-Length header".to_string())?,
        None => 0,
    };
    if declared < 0 {
        return Err("Invalid Content-Length header".to_string());
    }
    let too_large = || format!("Request body too large (limit {JSON_BODY_LIMIT} bytes)");
    if declared as usize > JSON_BODY_LIMIT {
        return Err(too_large());
    }
    let bytes = if declared == 0 {
        Vec::new()
    } else {
        axum::body::to_bytes(request.into_body(), declared as usize)
            .await
            .map_err(|_| too_large())?
            .to_vec()
    };
    let text = std::str::from_utf8(&bytes).map_err(|err| format!("Invalid JSON body: {err}"))?;
    let source = if text.is_empty() { "{}" } else { text };
    serde_json::from_str(source)
        .map_err(|err| format!("Invalid JSON body: {}", python_json_error(&err, source)))
}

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
    let (column, char) = python_position(text, line, err.column(), at_end);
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn page_shell_matches_theme_form_and_auto_close() {
        let page = access_page("Title & <x>", "<p>Body</p>", Some("Approve"), None);
        assert!(page.starts_with("<!doctype html><meta charset=\"utf-8\">"));
        assert!(page.contains("<title>Title &amp; &lt;x&gt;</title>"));
        assert!(page.contains("<main><h2>Title &amp; &lt;x&gt;</h2><p>Body</p>"));
        assert!(page.contains(
            "<form method=\"post\"><button type=\"submit\">Approve</button></form></main>"
        ));
        assert!(page.contains("<meta name=\"theme-color\" content=\"#D8D1C3\">"));
        assert!(page.contains(":root[data-theme=\"dark\"] {"));
        assert!(page.contains(".access-select,.access-input{"));
        assert!(page.ends_with("</main>"));

        let closing = access_page("Done", "<p>Bye</p>", None, Some("http://board/c1\u{e9}"));
        assert!(closing.contains("window.close()"));
        assert!(closing.contains("http://board/c1\\u00e9"));
        assert!(!closing.contains("<form"));
    }

    #[test]
    fn page_shell_is_byte_identical_to_python_oracle() {
        use sha2::{Digest, Sha256};
        let css = access_page_css();
        let css_hash = format!("{:x}", Sha256::digest(css.as_bytes()));
        assert_eq!(css.len(), 6843);
        assert_eq!(
            css_hash,
            "50e23c1ec2a06ec334f57ad5ad6d052ac8b3623312bdf814f64b435caf0cbabd"
        );
        let page = access_page(
            "Title & <x>",
            "<p>Body</p>",
            Some("Approve"),
            Some("http://board/c1\u{e9}"),
        );
        let page_hash = format!("{:x}", Sha256::digest(page.as_bytes()));
        assert_eq!(page.len(), 7603);
        assert_eq!(
            page_hash,
            "797f6e8ce839763644dfa93c021fe10e7ba5028c4bf07d4197fe8aebd10dca8e"
        );
    }

    #[test]
    fn query_parsing_drops_blanks_decodes_plus_and_first_wins() {
        let q = parse_qs_first("t=a+b&t=second&c=&i=gh%2Cdeploy&x=v&=v");
        assert_eq!(q.get("t").map(String::as_str), Some("a b"));
        assert_eq!(q.get("c"), None);
        assert_eq!(q.get("i").map(String::as_str), Some("gh,deploy"));
        assert_eq!(q.get("x").map(String::as_str), Some("v"));
        assert_eq!(unquote_plus("caf%C3%A9+ok%ZZ"), "caf\u{e9} ok%ZZ");
    }

    #[test]
    fn signatures_are_32_char_lowercase_hex_and_verified() {
        let items = vec!["gh".to_string(), "deploy".to_string()];
        let expected = crate::report_store::hmac_sha256_hex("s", "t1|c1|approve|gh,deploy");
        assert_eq!(
            sign_access_value("s", "t1", "c1", "approve", &items),
            expected[..32]
        );
        assert_eq!(sign_proceed_value("s", "t1", "c1").len(), 32);
        assert_eq!(sign_setup_value("s", "t1").len(), 32);
        assert!(constant_time_eq(b"abc", b"abc"));
        assert!(!constant_time_eq(b"abc", b"abd"));
    }

    #[test]
    fn open_link_accepts_trailing_pr_link_announcements() {
        let target = Comment {
            id: "m1".into(),
            body_text: format!("{ACCESS_REQUEST_HEAD} `deploy`"),
            is_bot: true,
        };
        let pr = Comment {
            id: "m2".into(),
            body_text: "🔗 Pull request: https://github.com/acme/repo/pull/12".into(),
            is_bot: true,
        };
        let answer = Comment {
            id: "m3".into(),
            body_text: "1. yes".into(),
            is_bot: false,
        };
        assert!(link_still_open(&[target.clone(), pr.clone()], "m1"));
        assert!(!link_still_open(&[target, pr, answer], "m1"));
        assert!(is_pr_link_comment(&Comment {
            id: "x".into(),
            body_text: "**Belphegor**\n🔗 Pull request: https://github.com/acme/repo/pull/12"
                .into(),
            is_bot: true,
        }));
        assert!(!is_pr_link_comment(&Comment {
            id: "y".into(),
            body_text: "🔗 Pull request: http://github.com/acme/repo/pull/12".into(),
            is_bot: true,
        }));
    }

    #[test]
    fn access_item_parsing_matches_python_shapes() {
        let known = vec!["gh".to_string(), "deploy".to_string()];
        assert_eq!(
            parse_access_items_known("gh, deploy — deploy it", &known),
            (vec!["gh".to_string(), "deploy".to_string()], vec![])
        );
        assert_eq!(
            parse_access_items_known("** `gh`", &known),
            (vec!["gh".to_string()], vec![])
        );
        let (items, errors) = parse_access_items_known("gh, nope", &known);
        assert_eq!(items, vec!["gh".to_string()]);
        assert_eq!(errors.len(), 1);
        let (items, errors) = parse_access_items_known("aws:prod", &known);
        assert!(items.is_empty());
        assert!(errors[0].contains("bare tool kinds"));
    }

    #[test]
    fn python_json_str_handles_containers_and_bools() {
        let value: Value = serde_json::json!({"a": [1, true, "x'y", null]});
        assert_eq!(py_json_str(&value), "{'a': [1, True, \"x'y\", None]}");
        assert_eq!(py_json_str(&Value::from(5)), "5");
    }
}
