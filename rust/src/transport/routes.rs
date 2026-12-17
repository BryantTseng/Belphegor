//! Non-API routes: entry redirects, console static files and console pages.
//!
//! Mirrors `belphegor/web/server.py:427-503` (route order, method gates) and
//! `console/assets.py:44-73` (`resolve_static`). Everything here is reached
//! through the router fallback, so axum's implicit `HEAD`-serves-`GET` rule
//! cannot apply; unmatched `POST`s go to [`crate::webhook`]. Page markup lives
//! in [`crate::console`].

use std::path::{Path, PathBuf};

use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{Method, StatusCode, header};
use axum::response::{IntoResponse, Response};

use crate::api::{AppState, hex_digit};

/// Root-level icon probes browsers make on their own (`server.py:73-79`).
const ROOT_ICON_ALIASES: [&str; 4] = [
    "/favicon.ico",
    "/favicon.svg",
    "/apple-touch-icon.png",
    "/site.webmanifest",
];

/// Console asset directory: `BELPHEGOR_STATIC_DIR`, else the repo's
/// `console/static` next to the crate.
pub fn static_dir() -> PathBuf {
    match std::env::var("BELPHEGOR_STATIC_DIR") {
        Ok(path) if !path.trim().is_empty() => PathBuf::from(path.trim()),
        _ => Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap_or_else(|| Path::new("."))
            .join("console/static"),
    }
}

/// Catch-all for paths no JSON route claims (`server.py:453-466`, `do_GET`).
///
/// Python answers a bare 404 for every method except GET and POST; POST falls
/// through to the webhook catch-all (`server.py:1314-1345`), after the legacy
/// `/board*` redirect (`server.py:806-807`).
pub async fn fallback(State(state): State<AppState>, req: Request) -> Response {
    let method = req.method().clone();
    if method == Method::POST {
        if is_legacy_board_redirect(req.uri().path()) {
            return redirect_to_kanban();
        }
        return crate::webhook::handle(state, req).await;
    }
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    let path = req.uri().path();
    if is_redirect(path) {
        return redirect_to_kanban();
    }
    if let Some(relative) = path.strip_prefix("/static/") {
        return static_response(&state.static_dir, relative);
    }
    if ROOT_ICON_ALIASES.contains(&path) {
        return static_response(&state.static_dir, path.trim_start_matches('/'));
    }
    if let Some(page) = crate::console::document(path, &crate::config::version(), &state.static_dir)
    {
        return html_response(page);
    }
    StatusCode::NOT_FOUND.into_response()
}

/// `_send_html` (`server.py:201-213`): content type and length, no `Cache-Control`.
fn html_response(body: String) -> Response {
    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, "text/html; charset=utf-8")
        .header(header::CONTENT_LENGTH, body.len())
        .body(Body::from(body))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

/// `/board` and every `/board/...` (`server.py:441-447`, POST included).
fn is_legacy_board_redirect(path: &str) -> bool {
    path == "/board" || path.starts_with("/board/")
}

/// `/`, `/ui`, `/board` and every `/board/...` (`server.py:432-447`).
fn is_redirect(path: &str) -> bool {
    matches!(path, "/" | "/ui") || is_legacy_board_redirect(path)
}

/// 302 to the native board: `Location` and `Content-Length: 0`, no content type.
fn redirect_to_kanban() -> Response {
    Response::builder()
        .status(StatusCode::FOUND)
        .header(header::LOCATION, "/kanban")
        .header(header::CONTENT_LENGTH, "0")
        .body(Body::empty())
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

fn static_response(root: &Path, relative: &str) -> Response {
    match resolve_static(root, relative) {
        Some((content_type, bytes)) => Response::builder()
            .status(StatusCode::OK)
            .header(header::CONTENT_TYPE, content_type)
            .header(header::CACHE_CONTROL, "no-cache")
            .header(header::CONTENT_LENGTH, bytes.len())
            .body(Body::from(bytes))
            .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response()),
        None => Response::builder()
            .status(StatusCode::NOT_FOUND)
            .header(header::CONTENT_TYPE, "text/plain; charset=utf-8")
            .header(header::CACHE_CONTROL, "no-cache")
            .header(header::CONTENT_LENGTH, "not found".len())
            .body(Body::from("not found"))
            .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response()),
    }
}

/// Map a `/static/`-relative request path to `(content_type, bytes)`, or `None`
/// for the 404 cases: empty, absolute, backslash, NUL, traversal outside the
/// root, missing or non-file targets (`console/assets.py:44-73`).
fn resolve_static(root: &Path, relative: &str) -> Option<(&'static str, Vec<u8>)> {
    // Decode percent-encoding so `%2e%2e%2f` cannot smuggle a `..` segment.
    let decoded = unquote(relative);
    if decoded.is_empty()
        || decoded.starts_with('/')
        || decoded.contains('\\')
        || decoded.contains('\0')
    {
        return None;
    }
    let base = std::fs::canonicalize(root).ok()?;
    let candidate = std::fs::canonicalize(base.join(&decoded)).ok()?;
    if !candidate.starts_with(&base) || !candidate.is_file() {
        return None;
    }
    let bytes = std::fs::read(&candidate).ok()?;
    Some((content_type(&suffix(&candidate)), bytes))
}

/// Content types from `console/assets.py:16-31`; everything else is binary.
fn content_type(suffix: &str) -> &'static str {
    match suffix {
        ".css" => "text/css; charset=utf-8",
        ".js" => "text/javascript; charset=utf-8",
        ".svg" => "image/svg+xml",
        ".ico" => "image/x-icon",
        ".json" | ".map" => "application/json; charset=utf-8",
        ".webmanifest" => "application/manifest+json",
        ".woff2" => "font/woff2",
        ".woff" => "font/woff",
        ".ttf" => "font/ttf",
        ".otf" => "font/otf",
        ".png" => "image/png",
        ".webp" => "image/webp",
        _ => "application/octet-stream",
    }
}

/// Python's `Path.suffix.lower()`: the dot-suffix of the last component.
fn suffix(path: &Path) -> String {
    let name = path
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default();
    match name.rfind('.') {
        Some(index) if index > 0 => name[index..].to_ascii_lowercase(),
        _ => String::new(),
    }
}

/// `urllib.parse.unquote`: percent-decode, keep other bytes, decode as UTF-8
/// with replacement. Unlike query decoding, `+` stays a literal plus.
fn unquote(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%'
            && i + 2 < bytes.len()
            && let (Some(high), Some(low)) = (hex_digit(bytes[i + 1]), hex_digit(bytes[i + 2]))
        {
            out.push(high << 4 | low);
            i += 3;
            continue;
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}
