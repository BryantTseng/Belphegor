//! Saved report metadata/detail, attachments, Q&A forms and report actions.

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use serde_json::{Map, Value};

use crate::config::Config;
use crate::markdown::{format_qa_reply, markdown_to_html, normalize_followups, normalize_pr_links};
use crate::repository::board_ops::{Board, Comment, Task};
use crate::repository::db;
use crate::repository::report_store::{load_report, quote_plus, report_link};

const CLOSED_MESSAGE: &str = "This report has already been answered or superseded.";

#[derive(Debug)]
pub enum ReportError {
    Value(String),
    Lookup(String),
    Other(String),
}

impl ReportError {
    pub fn message(&self) -> &str {
        match self {
            ReportError::Value(msg) | ReportError::Lookup(msg) | ReportError::Other(msg) => msg,
        }
    }
}

pub fn reports_dir(config: &Config) -> PathBuf {
    config.state_root.join("reports")
}

fn is_valid_id(text: &str) -> bool {
    !text.is_empty()
        && text.len() <= 128
        && text
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

pub fn validate_id(value: &str, name: &str) -> Result<String, String> {
    let text = value.trim();
    if text.is_empty() {
        return Err(format!("{name} is required"));
    }
    if !is_valid_id(text) {
        return Err(format!("invalid {name}"));
    }
    Ok(text.to_string())
}

// ---------- small JSON-coercion helpers ----------

pub(crate) fn is_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

fn text_value(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(number) => number.to_string(),
        Value::String(text) => text.clone(),
        Value::Array(items) => format!(
            "[{}]",
            items.iter().map(repr_value).collect::<Vec<_>>().join(", ")
        ),
        Value::Object(map) => format!(
            "{{{}}}",
            map.iter()
                .map(|(k, v)| format!("{k:?}: {}", repr_value(v)))
                .collect::<Vec<_>>()
                .join(", ")
        ),
    }
}

fn repr_value(value: &Value) -> String {
    match value {
        Value::String(text) => format!("{text:?}").replace('\'', "'"),
        other => text_value(other),
    }
}

/// Use the value's string form when truthy, else the default (no trimming).
fn string_or(value: Option<&Value>, default: &str) -> String {
    match value {
        Some(value) if is_truthy(value) => text_value(value),
        _ => default.to_string(),
    }
}

fn trimmed_or(value: Option<&Value>) -> String {
    match value {
        Some(value) if is_truthy(value) => text_value(value).trim().to_string(),
        _ => String::new(),
    }
}

fn truthy_opt(value: Option<&Value>) -> bool {
    value.is_some_and(is_truthy)
}

/// String-coerced report field, or `""` when missing/falsy.
fn truthy_text(value: Option<&Value>) -> String {
    string_or(value, "")
}

// ---------- URL helpers ----------

#[derive(Debug, Clone, Default)]
struct UrlParts {
    scheme: String,
    netloc: String,
    path: String,
    query: String,
    fragment: String,
}

fn split_url(raw: &str) -> UrlParts {
    let mut rest = raw;
    let mut fragment = String::new();
    if let Some(idx) = rest.find('#') {
        fragment = rest[idx + 1..].to_string();
        rest = &rest[..idx];
    }
    let mut query = String::new();
    if let Some(idx) = rest.find('?') {
        query = rest[idx + 1..].to_string();
        rest = &rest[..idx];
    }
    let mut scheme = String::new();
    if let Some(colon) = rest.find(':') {
        let candidate = &rest[..colon];
        let mut chars = candidate.chars();
        let valid = chars.next().is_some_and(|c| c.is_ascii_alphabetic())
            && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'));
        if valid {
            scheme = candidate.to_ascii_lowercase();
            rest = &rest[colon + 1..];
        }
    }
    let mut netloc = String::new();
    if let Some(after) = rest.strip_prefix("//") {
        let end = after.find(['/', '?', '#']).unwrap_or(after.len());
        netloc = after[..end].to_string();
        rest = &after[end..];
    }
    UrlParts {
        scheme,
        netloc,
        path: rest.to_string(),
        query,
        fragment,
    }
}

fn urlunsplit(parts: &UrlParts) -> String {
    let mut out = String::new();
    if !parts.scheme.is_empty() {
        out.push_str(&parts.scheme);
        out.push(':');
    }
    if !parts.netloc.is_empty() || (!parts.scheme.is_empty() && parts.path.starts_with("//")) {
        out.push_str("//");
        out.push_str(&parts.netloc);
    }
    out.push_str(&parts.path);
    if !parts.query.is_empty() {
        out.push('?');
        out.push_str(&parts.query);
    }
    if !parts.fragment.is_empty() {
        out.push('#');
        out.push_str(&parts.fragment);
    }
    out
}

fn percent_decode(raw: &str) -> Vec<u8> {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b'%' if i + 2 < bytes.len() => {
                let hex = [bytes[i + 1], bytes[i + 2]];
                if hex.iter().all(|b| b.is_ascii_hexdigit()) {
                    let text = std::str::from_utf8(&hex).unwrap_or("");
                    if let Ok(byte) = u8::from_str_radix(text, 16) {
                        out.push(byte);
                        i += 3;
                        continue;
                    }
                }
                out.push(b'%');
                i += 1;
            }
            byte => {
                out.push(byte);
                i += 1;
            }
        }
    }
    out
}

fn percent_decode_str(raw: &str) -> String {
    String::from_utf8_lossy(&percent_decode(raw)).into_owned()
}

/// URL-encode a sequence of key/value pairs (`&`-joined `key=value`).
fn urlencode_pairs(pairs: &[(String, String)]) -> String {
    pairs
        .iter()
        .map(|(key, value)| format!("{}={}", quote_plus(key), quote_plus(value)))
        .collect::<Vec<_>>()
        .join("&")
}

fn parse_qsl(raw: &str, keep_blank: bool) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for field in raw.split('&') {
        if field.is_empty() {
            continue;
        }
        let (key, value) = match field.split_once('=') {
            Some((key, value)) => (key, value),
            None => (field, ""),
        };
        if !keep_blank && value.is_empty() {
            continue;
        }
        out.push((percent_decode_str(key), percent_decode_str(value)));
    }
    out
}

fn parse_qs_get(raw: &str, wanted: &str) -> Option<String> {
    parse_qsl(raw, false)
        .into_iter()
        .find(|(key, _)| key == wanted)
        .map(|(_, value)| value)
}

/// Parse a query string into the first value per key, dropping blanks.
pub fn parse_qs_first(raw: &str) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for (key, value) in parse_qsl(raw, false) {
        out.entry(key).or_insert(value);
    }
    out
}

/// Parse a query string keeping every value per key, including blanks.
pub fn parse_qs_keep_blank(raw: &str) -> HashMap<String, Vec<String>> {
    let mut out: HashMap<String, Vec<String>> = HashMap::new();
    for (key, value) in parse_qsl(raw, true) {
        out.entry(key).or_default().push(value);
    }
    out
}

// ---------- attachments ----------

const NATIVE_ATTACHMENT_PATH: &str = "/api/kanban/attachment";

fn attachment_id_re_match(path: &str) -> Option<String> {
    let marker = "/attachments/";
    let mut search = 0usize;
    while let Some(pos) = path[search..].find(marker) {
        let start = search + pos + marker.len();
        let rest = &path[start..];
        if rest.is_empty() {
            search = start;
            continue;
        }
        let end = rest.find('/').unwrap_or(rest.len());
        if end > 0 {
            return Some(rest[..end].to_string());
        }
        if rest.is_empty() {
            return Some(String::new());
        }
        search = start;
    }
    None
}

fn attachment_id_from_url(url: &str) -> Option<String> {
    let parsed = split_url(url);
    if let Some(raw) = attachment_id_re_match(&parsed.path) {
        let id = percent_decode_str(&raw).trim().to_string();
        return is_valid_id(&id).then_some(id);
    }
    if parsed.path == NATIVE_ATTACHMENT_PATH {
        let id = parse_qs_get(&parsed.query, "id")
            .unwrap_or_default()
            .trim()
            .to_string();
        return is_valid_id(&id).then_some(id);
    }
    None
}

fn attachment_api_url(url: &str, is_image: bool) -> String {
    let parsed = split_url(url);
    if let Some(raw) = attachment_id_re_match(&parsed.path) {
        let attachment_id = percent_decode_str(&raw).trim().to_string();
        if !is_valid_id(&attachment_id) {
            return url.to_string();
        }
        let mut pairs = vec![("id".to_string(), attachment_id)];
        if is_image {
            pairs.push(("inline".to_string(), "1".to_string()));
        }
        return format!("{NATIVE_ATTACHMENT_PATH}?{}", urlencode_pairs(&pairs));
    }
    if parsed.path != NATIVE_ATTACHMENT_PATH || !parsed.netloc.is_empty() {
        return url.to_string();
    }
    if !is_image {
        return url.to_string();
    }
    let pairs = parse_qsl(&parsed.query, true);
    let mut normalized: Vec<(String, String)> = Vec::new();
    let mut inline_seen = false;
    for (key, value) in pairs {
        if key == "inline" {
            if inline_seen {
                continue;
            }
            inline_seen = true;
            normalized.push((key, "1".to_string()));
            continue;
        }
        normalized.push((key, value));
    }
    if !inline_seen {
        normalized.push(("inline".to_string(), "1".to_string()));
    }
    let mut parts = parsed.clone();
    parts.query = urlencode_pairs(&normalized);
    urlunsplit(&parts)
}

fn mime_base(mime: &str) -> String {
    let base = mime
        .to_lowercase()
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_string();
    if base.is_empty() || base == "application/octet-stream" {
        String::new()
    } else {
        base
    }
}

fn name_looks_image(name: &str) -> bool {
    let lower = name.to_lowercase();
    [".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"]
        .iter()
        .any(|ext| lower.ends_with(ext))
}

fn probe_attachment_mime(config: &Config, attachment_id: &str) -> Option<String> {
    let conn = db::open(&config.db_path).ok()?;
    db::attachment_mime_by_id(&conn, attachment_id, &config.attachments_dir)
}

fn probe_attachment_is_image(config: &Config, attachment_id: &str) -> Option<bool> {
    let conn = db::open(&config.db_path).ok()?;
    db::attachment_is_image_by_id(&conn, attachment_id, &config.attachments_dir).unwrap_or_default()
}

pub fn report_attachments(config: &Config, raw: Option<&Value>) -> Vec<Value> {
    let items: &[Value] = match raw {
        Some(Value::Array(items)) => items,
        _ => return Vec::new(),
    };
    let raster = [
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/avif",
    ];
    let mut out = Vec::new();
    for att in items {
        let Some(obj) = att.as_object() else { continue };
        let name = match obj.get("name") {
            Some(value) if is_truthy(value) => text_value(value),
            _ => "attachment".to_string(),
        };
        let url = truthy_text(obj.get("url"));
        let mime = match obj.get("mime") {
            Some(value) if is_truthy(value) => text_value(value).trim().to_string(),
            _ => match obj.get("mime_type") {
                Some(value) if is_truthy(value) => text_value(value).trim().to_string(),
                _ => String::new(),
            },
        };
        // Older reports saved `application/octet-stream` for every agent file;
        // re-resolve it from the stored attachment so the UI can preview it.
        let mime = if mime_base(&mime).is_empty()
            && let Some(id) = attachment_id_from_url(&url)
            && let Some(real) = probe_attachment_mime(config, &id)
        {
            real
        } else {
            mime
        };
        let base = mime_base(&mime);
        let mut is_image = if matches!(obj.get("is_image"), Some(Value::Bool(true))) {
            true
        } else if !base.is_empty() {
            raster.contains(&base.as_str())
        } else {
            name_looks_image(&name)
        };
        if !is_image
            && base.is_empty()
            && let Some(id) = attachment_id_from_url(&url)
            && probe_attachment_is_image(config, &id) == Some(true)
        {
            is_image = true;
        }
        let normalized_url = attachment_api_url(&url, is_image);
        let mut item = Map::new();
        item.insert("name".into(), Value::String(name));
        item.insert("url".into(), Value::String(normalized_url));
        item.insert("is_image".into(), Value::Bool(is_image));
        if !mime.is_empty() {
            item.insert("mime".into(), Value::String(mime));
        }
        out.push(Value::Object(item));
    }
    out
}

// ---------- PR sidecar ----------

fn parse_pr_url(raw: &str) -> Option<(String, String, String, String, String)> {
    let trimmed = raw.trim();
    let trimmed = trimmed.trim_matches(|c: char| "<>`'\"(".contains(c));
    let trimmed = trimmed.trim_end_matches(|c: char| ".,;:!?)]}>\"'`".contains(c));
    if trimmed.is_empty() {
        return None;
    }
    let parts = split_url(trimmed);
    if (parts.scheme != "http" && parts.scheme != "https") || parts.netloc.is_empty() {
        return None;
    }
    let path = parts.path.trim_end_matches('/');
    let trimmed_path = path.strip_prefix('/')?;
    let segs: Vec<&str> = trimmed_path.split('/').collect();
    if segs.len() < 4 {
        return None;
    }
    if segs[segs.len() - 2] != "pull" {
        return None;
    }
    let number_raw = segs[segs.len() - 1];
    if number_raw.is_empty() || !number_raw.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let number = number_raw.parse::<u64>().ok()?.to_string();
    let repo_raw = segs[segs.len() - 3];
    let owner = segs[segs.len() - 4];
    if owner.is_empty() || repo_raw.is_empty() || owner.contains('?') || repo_raw.contains('?') {
        return None;
    }
    let repo = if repo_raw.to_lowercase().ends_with(".git") {
        &repo_raw[..repo_raw.len() - 4]
    } else {
        repo_raw
    };
    let host = parts
        .netloc
        .rsplit_once('@')
        .map(|(_, host)| host)
        .unwrap_or(&parts.netloc)
        .to_lowercase();
    let prefix_segs = &segs[..segs.len() - 4];
    let prefix = if prefix_segs.is_empty() {
        "/".to_string()
    } else {
        format!("/{}/", prefix_segs.join("/"))
    };
    let normalized = format!(
        "{}://{}{}{}/{}/pull/{}",
        parts.scheme.to_lowercase(),
        host,
        prefix,
        owner,
        repo,
        number
    );
    Some((
        host,
        owner.to_string(),
        repo.to_string(),
        number,
        normalized,
    ))
}

fn normalize_pr_url(raw: &str) -> Option<String> {
    parse_pr_url(raw).map(|(_, _, _, _, normalized)| normalized)
}

fn merge_links(items: &[Value]) -> Vec<Value> {
    let mut merged: Vec<(String, Map<String, Value>)> = Vec::new();
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let url_text = truthy_text(obj.get("url"));
        let Some(url) = normalize_pr_url(&url_text) else {
            continue;
        };
        let mut base = Map::new();
        base.insert("url".into(), Value::String(url.clone()));
        base.insert("repo".into(), Value::String(truthy_text(obj.get("repo"))));
        base.insert(
            "branch".into(),
            Value::String(truthy_text(obj.get("branch"))),
        );
        base.insert("state".into(), Value::String(truthy_text(obj.get("state"))));
        let source = match obj.get("source") {
            Some(value) if is_truthy(value) => text_value(value),
            _ => "gh".to_string(),
        };
        base.insert("source".into(), Value::String(source));
        if let Some(value) = obj.get("first_seen_at").filter(|v| is_truthy(v)) {
            base.insert("first_seen_at".into(), Value::String(text_value(value)));
        }
        base.insert(
            "announced".into(),
            Value::Bool(match obj.get("announced") {
                Some(Value::Bool(flag)) => *flag,
                _ => false,
            }),
        );
        if let Some(number) = obj.get("number")
            && !number.is_null()
            && !(matches!(number, Value::String(t) if t.is_empty()))
        {
            let converted = match number {
                Value::String(text) => text.trim().parse::<i64>().ok().map(Value::from),
                Value::Number(n) => n.as_i64().map(Value::from).or_else(|| Some(number.clone())),
                Value::Bool(flag) => Some(Value::from(if *flag { 1 } else { 0 })),
                _ => None,
            };
            if let Some(converted) = converted {
                base.insert("number".into(), converted);
            } else {
                base.insert("number".into(), number.clone());
            }
        }
        if let Some((_, current)) = merged.iter_mut().find(|(key, _)| key == &url) {
            for key in ["repo", "branch", "state", "source"] {
                if let Some(value) = base.get(key).and_then(Value::as_str)
                    && !value.is_empty()
                {
                    current.insert(key.into(), Value::String(value.to_string()));
                }
            }
            if let Some(number) = base.get("number") {
                current.insert("number".into(), number.clone());
            }
            let current_seen = current
                .get("first_seen_at")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let base_seen = base
                .get("first_seen_at")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let earliest = if current_seen.is_empty() {
                base_seen
            } else if base_seen.is_empty() || current_seen <= base_seen {
                current_seen
            } else {
                base_seen
            };
            if !earliest.is_empty() {
                current.insert("first_seen_at".into(), Value::String(earliest));
            }
            let announced = current
                .get("announced")
                .and_then(Value::as_bool)
                .unwrap_or(false)
                || base
                    .get("announced")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
            current.insert("announced".into(), Value::Bool(announced));
        } else {
            merged.push((url, base));
        }
    }
    merged
        .into_iter()
        .map(|(_, map)| Value::Object(map))
        .collect()
}

/// Load PR-link state from the sidecar path under the reports directory;
/// legacy bare lists are accepted, and missing/corrupt files yield defaults.
pub fn load_pr_link_state(reports_dir: &Path, task_id: &str) -> Value {
    let path = reports_dir.join(format!("{task_id}.prs.json"));
    let payload = std::fs::read_to_string(&path)
        .ok()
        .and_then(|text| serde_json::from_str::<Value>(&text).ok());
    let mut links: Vec<Value> = Vec::new();
    let mut last_checked_at: Option<Value> = None;
    let mut last_error: Option<Value> = None;
    match payload {
        Some(Value::Array(items)) => {
            links = items
                .into_iter()
                .map(|mut item| {
                    if let Value::Object(map) = &mut item
                        && !map.contains_key("announced")
                    {
                        map.insert("announced".into(), Value::Bool(true));
                    }
                    item
                })
                .collect();
        }
        Some(Value::Object(map)) => {
            if let Some(Value::Array(items)) = map.get("links") {
                links = items.clone();
            }
            last_checked_at = match map.get("last_checked_at") {
                Some(Value::String(text)) => Some(Value::String(text.clone())),
                _ => Some(Value::Null),
            };
            last_error = match map.get("last_error") {
                Some(Value::String(text)) => Some(Value::String(text.clone())),
                _ => Some(Value::Null),
            };
        }
        _ => {}
    }
    links.retain(|link| !crate::pr_links::is_gh_protected_link(link));
    let mut state = Map::new();
    state.insert("task_id".into(), Value::String(task_id.to_string()));
    state.insert("links".into(), Value::Array(merge_links(&links)));
    state.insert(
        "last_checked_at".into(),
        last_checked_at.unwrap_or(Value::Null),
    );
    state.insert("last_error".into(), last_error.unwrap_or(Value::Null));
    Value::Object(state)
}

// ---------- comments / still-open / access ----------

fn pr_url_matches(url: &str) -> bool {
    let Some(rest) = url.strip_prefix("https://") else {
        return false;
    };
    let Some((host_part, path_part)) = rest.split_once('/') else {
        return false;
    };
    if host_part.is_empty() {
        return false;
    }
    let host_core = host_part.split_once(':').map(|(h, port)| {
        if !port.is_empty() && port.chars().all(|c| c.is_ascii_digit()) {
            Some(h)
        } else {
            None
        }
    });
    let host_main = match host_core {
        None => host_part,
        Some(None) => return false,
        Some(Some(h)) => h,
    };
    let mut labels = host_main.split('.');
    let mut count = 0usize;
    let mut last_tld = "";
    for label in &mut labels {
        count += 1;
        if label.is_empty() {
            return false;
        }
        let chars: Vec<char> = label.chars().collect();
        if let Some(first) = chars.first()
            && !first.is_ascii_alphanumeric()
        {
            return false;
        }
        if let Some(last) = chars.last()
            && !last.is_ascii_alphanumeric()
        {
            return false;
        }
        if !chars.iter().all(|c| c.is_ascii_alphanumeric() || *c == '-') {
            return false;
        }
        last_tld = label;
    }
    if count < 2 || last_tld.len() < 2 || !last_tld.chars().all(|c| c.is_ascii_alphabetic()) {
        return false;
    }
    let segs: Vec<&str> = path_part.split('/').collect();
    if segs.len() != 4 {
        return false;
    }
    if segs[2] != "pull" || segs[0].is_empty() || segs[1].is_empty() {
        return false;
    }
    let number = segs[3];
    !number.is_empty() && number.chars().all(|c| c.is_ascii_digit())
}

fn looks_like_pr_link_comment(body: &str) -> bool {
    let mut text = body;
    // Strip at most one leading `**<marker>**` line.
    let trimmed_start = text.trim_start();
    if let Some(after_open) = trimmed_start.strip_prefix("**")
        && let Some(close_rel) = after_open.find("**")
    {
        let inner = &after_open[..close_rel];
        let valid_inner = !inner.is_empty()
            && inner.chars().count() <= 80
            && !inner.contains('*')
            && !inner.contains('\n');
        if valid_inner {
            let after = &after_open[close_rel + 2..];
            let ws_end = after
                .char_indices()
                .find(|(_, c)| !c.is_whitespace())
                .map(|(i, _)| i)
                .unwrap_or(after.len());
            let ws = &after[..ws_end];
            if ws.contains('\n') {
                text = &after[ws_end..];
            }
        }
    }
    let trimmed = text.trim();
    let rest = trimmed.strip_prefix('🔗').unwrap_or(trimmed).trim_start();
    let lower: String = rest
        .chars()
        .take(13)
        .collect::<String>()
        .to_ascii_lowercase();
    if !lower.starts_with("pull request:") {
        return false;
    }
    let after_colon = &rest["pull request:".len()..];
    let url = after_colon.trim();
    if url.chars().any(char::is_whitespace) {
        return false;
    }
    pr_url_matches(url)
}

fn looks_like_report_comment(body: &str) -> bool {
    body.contains("/report?") || body.contains("📊 Open report") || body.contains("📝 Answer ")
}

/// True when no user decision (non-access comment) or superseding report
/// follows `comment_id` (an empty id counts as open; a missing id counts as
/// closed). Unrelated system/bot/notice comments and `approve`/`deny` access
/// commands do not close the report's Q&A/plan decision.
pub fn link_still_open(comments: &[Comment], comment_id: &str) -> bool {
    if comments.is_empty() {
        return false;
    }
    if comment_id.is_empty() {
        return true;
    }
    let Some(idx) = comments.iter().position(|c| c.id == comment_id) else {
        return false;
    };
    comments[idx + 1..].iter().all(|c| {
        if looks_like_pr_link_comment(&c.body_text) {
            return true;
        }
        if c.is_bot {
            !looks_like_report_comment(&c.body_text)
        } else {
            crate::approvals_format::parse_access_command(&c.body_text).is_some()
        }
    })
}

pub fn report_still_open(comments: &[Comment], comment_id: &str) -> bool {
    link_still_open(comments, comment_id)
}

fn access_reason_from_body(body: &str) -> String {
    for line in body.lines() {
        let text = line.trim();
        if let Some(rest) = text.strip_prefix("_Why:_") {
            return rest.trim().to_string();
        }
    }
    String::new()
}

fn report_access(
    report: &Value,
    comments: &[Comment],
    comment_id: &str,
    still_open: bool,
) -> Value {
    let mut items: Vec<String> = Vec::new();
    let mut reason = String::new();
    if let Some(Value::Array(stored)) = report.get("requested_access") {
        items = stored
            .iter()
            .map(|v| text_value(v).trim().to_string())
            .filter(|text| !text.is_empty())
            .collect();
    }
    if !items.is_empty() {
        reason = trimmed_or(report.get("access_reason"));
    }
    if items.is_empty()
        && let Some(target) = comments.iter().find(|c| c.id == comment_id)
    {
        let body = target.body_text.clone();
        if let Some((_, after)) = body.split_once(crate::approvals_format::ACCESS_REQUEST_HEAD) {
            let (parsed, _errors) = crate::approvals_format::parse_access_items(after);
            items = parsed;
            reason = access_reason_from_body(&body);
        }
    }
    if items.is_empty() {
        return Value::Null;
    }

    let (open_items, access_still_open) = if !still_open {
        (items, false)
    } else {
        let tail = if comment_id.is_empty() {
            comments
        } else if let Some(idx) = comments.iter().position(|c| c.id == comment_id) {
            &comments[idx + 1..]
        } else {
            &[]
        };
        let mut remaining = items.clone();
        for c in tail {
            if c.is_bot {
                if c.body_text
                    .contains(crate::approvals_format::ACCESS_REQUEST_HEAD)
                {
                    remaining.clear();
                    break;
                }
                continue;
            }
            if let Some((_, explicit)) = crate::approvals_format::parse_access_command(&c.body_text)
            {
                if explicit.is_empty() {
                    remaining.clear();
                    break;
                }
                let decided: Vec<String> = explicit
                    .iter()
                    .map(|s| s.trim().trim_matches('`').trim().to_lowercase())
                    .filter(|s| !s.is_empty())
                    .collect();
                remaining.retain(|item| !decided.contains(&item.to_lowercase()));
            }
        }
        if remaining.is_empty() {
            (items, false)
        } else {
            (remaining, true)
        }
    };

    let mut access = Map::new();
    access.insert(
        "items".into(),
        Value::Array(open_items.into_iter().map(Value::String).collect()),
    );
    access.insert("reason".into(), Value::String(reason));
    access.insert("still_open".into(), Value::Bool(access_still_open));
    Value::Object(access)
}

// ---------- summary / detail ----------

pub fn report_summary(config: &Config, task_id: &str) -> Result<Option<Value>, ReportError> {
    let task_id = validate_id(task_id, "task_id").map_err(ReportError::Value)?;
    let dir = reports_dir(config);
    let Some(report) = load_report(&dir, &task_id, "") else {
        return Ok(None);
    };
    if !is_truthy(&report) {
        return Ok(None);
    }
    let mut out = Map::new();
    out.insert(
        "comment_id".into(),
        Value::String(truthy_text(report.get("comment_id"))),
    );
    out.insert(
        "title".into(),
        Value::String(string_or(report.get("title"), &format!("Task #{task_id}"))),
    );
    out.insert(
        "status".into(),
        Value::String(string_or(report.get("status"), "NEEDS_INPUT")),
    );
    out.insert(
        "saved_at".into(),
        Value::String(truthy_text(report.get("saved_at"))),
    );
    Ok(Some(Value::Object(out)))
}

fn report_questions(raw: Option<&Value>) -> Vec<Value> {
    let Some(Value::Array(items)) = raw else {
        return Vec::new();
    };
    let mut questions = Vec::new();
    for q in items {
        let Some(obj) = q.as_object() else { continue };
        let mut options = Vec::new();
        if let Some(Value::Array(opts)) = obj.get("options") {
            for opt in opts {
                let Some(opt_obj) = opt.as_object() else {
                    continue;
                };
                let mut item = Map::new();
                item.insert(
                    "label".into(),
                    Value::String(truthy_text(opt_obj.get("label"))),
                );
                item.insert(
                    "recommended".into(),
                    Value::Bool(truthy_opt(opt_obj.get("recommended"))),
                );
                options.push(Value::Object(item));
            }
        }
        let mut question = Map::new();
        question.insert("id".into(), Value::String(truthy_text(obj.get("id"))));
        question.insert(
            "prompt".into(),
            Value::String(truthy_text(obj.get("prompt"))),
        );
        question.insert("options".into(), Value::Array(options));
        question.insert("multi".into(), Value::Bool(truthy_opt(obj.get("multi"))));
        questions.push(Value::Object(question));
    }
    questions
}

fn report_pr_sync(raw: Option<&Value>) -> Value {
    match raw {
        Some(Value::Object(map)) => Value::Object(map.clone()),
        _ => Value::Object(Map::new()),
    }
}

/// Strip a legacy trailing `*Skills used: ...*` footer line from report markdown
/// for display only. Stored report JSON is left untouched.
pub(crate) fn strip_skills_footer(markdown: &str) -> &str {
    let trimmed = markdown.trim_end();
    let line_start = trimmed.rfind('\n').map_or(0, |idx| idx + 1);
    let line = trimmed[line_start..].trim();
    let Some(delim) = line.chars().next().filter(|ch| *ch == '*' || *ch == '_') else {
        return markdown;
    };
    if line.chars().count() < 2 || !line.ends_with(delim) {
        return markdown;
    }
    if !line.trim_matches(delim).starts_with("Skills used:") {
        return markdown;
    }
    trimmed[..line_start].trim_end()
}

// ---------- reader-first progressive disclosure ----------

/// Stored reports stamped with `report_format >= 2` opt into the reader-first
/// display layer; historical reports keep their legacy shape untouched.
pub(crate) fn is_reader_first(report: &Value) -> bool {
    report
        .get("report_format")
        .and_then(Value::as_f64)
        .is_some_and(|format| format >= 2.0)
}

fn strip_html_tags(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(pos) = rest.find('<') {
        let after = &rest[pos..];
        if let Some(close) = after.find('>') {
            let starts_tag = after[1..]
                .chars()
                .next()
                .is_some_and(|ch| matches!(ch, '!' | '?' | '/' | 'a'..='z' | 'A'..='Z'));
            if starts_tag {
                out.push_str(&rest[..pos]);
                rest = &after[close + 1..];
                continue;
            }
        }
        out.push_str(&rest[..pos]);
        out.push('<');
        rest = &after[1..];
    }
    out.push_str(rest);
    out
}

fn find_heading_open(html: &str, from: usize, max_level: u8) -> Option<(u8, usize, usize)> {
    let bytes = html.as_bytes();
    let mut pos = from;
    while let Some(rel) = html[pos..].find('<') {
        let start = pos + rel;
        let mut idx = start + 1;
        if bytes.get(idx) != Some(&b'/') {
            let name_start = idx;
            while idx < bytes.len() && bytes[idx].is_ascii_alphanumeric() {
                idx += 1;
            }
            let tag = &html[name_start..idx];
            let level = if tag.eq_ignore_ascii_case("h1") {
                Some(1u8)
            } else if tag.eq_ignore_ascii_case("h2") {
                Some(2u8)
            } else if tag.eq_ignore_ascii_case("h3") {
                Some(3u8)
            } else {
                None
            };
            if let Some(level) = level
                && level <= max_level
                && bytes
                    .get(idx)
                    .is_some_and(|byte| matches!(*byte, b'>' | b'/') || byte.is_ascii_whitespace())
                && let Some(gt) = html[idx..].find('>')
            {
                return Some((level, start, idx + gt + 1));
            }
        }
        pos = start + 1;
    }
    None
}

fn find_heading_close(html: &str, level: u8, from: usize) -> Option<(usize, usize)> {
    let expected = match level {
        1 => "h1",
        2 => "h2",
        3 => "h3",
        _ => return None,
    };
    let bytes = html.as_bytes();
    let mut pos = from;
    while let Some(rel) = html[pos..].find('<') {
        let start = pos + rel;
        if bytes.get(start + 1) == Some(&b'/') {
            let mut idx = start + 2;
            let name_start = idx;
            while idx < bytes.len() && bytes[idx].is_ascii_alphanumeric() {
                idx += 1;
            }
            if html[name_start..idx].eq_ignore_ascii_case(expected)
                && bytes
                    .get(idx)
                    .is_some_and(|byte| *byte == b'>' || byte.is_ascii_whitespace())
                && let Some(gt) = html[idx..].find('>')
            {
                return Some((start, idx + gt + 1));
            }
        }
        pos = start + 1;
    }
    None
}

/// Wrap everything after `<h2>Details</h2>` or `<h3>Details</h3>` up to the
/// next heading of the same or higher level in a collapsed `<details>` block.
/// Leaves malformed/non-matching HTML unchanged.
pub(crate) fn collapse_details_section(html: &str) -> String {
    let mut search = 0usize;
    loop {
        let Some((level, open_start, open_end)) = find_heading_open(html, search, 3) else {
            return html.to_string();
        };
        if level < 2 {
            search = open_end;
            continue;
        }
        let Some((close_start, close_end)) = find_heading_close(html, level, open_end) else {
            return html.to_string();
        };
        let inner = &html[open_end..close_start];
        if strip_html_tags(inner)
            .trim()
            .eq_ignore_ascii_case("details")
        {
            let content_start = close_end;
            let content_end = find_heading_open(html, content_start, level)
                .map(|(_, start, _)| start)
                .unwrap_or(html.len());
            let content = &html[content_start..content_end];
            if content.trim().is_empty() {
                return html.to_string();
            }
            let mut out = String::with_capacity(html.len() + 96);
            out.push_str(&html[..content_start]);
            out.push_str("<details class=\"kb-report-details\"><summary>Show details</summary>");
            out.push_str(content);
            out.push_str("</details>");
            out.push_str(&html[content_end..]);
            return out;
        }
        let _ = open_start;
        search = close_end;
    }
}

fn live_card_followups(config: &Config, task_id: &str) -> Option<Vec<String>> {
    let conn = db::open(&config.db_path).ok()?;
    let mut cl_stmt = conn
        .prepare("SELECT id FROM checklists WHERE card_id = ?1 AND lower(name) = 'follow-ups'")
        .ok()?;
    let has_followups_list = cl_stmt
        .query_map([task_id], |row| row.get::<_, String>(0))
        .ok()?
        .filter_map(Result::ok)
        .next()
        .is_some();
    if !has_followups_list {
        return None;
    }
    let mut stmt = conn
        .prepare(
            "SELECT i.text FROM checklist_items i \
             JOIN checklists cl ON cl.id = i.checklist_id \
             WHERE cl.card_id = ?1 AND lower(cl.name) = 'follow-ups' AND i.done = 0 \
             ORDER BY cl.position, i.position, i.id",
        )
        .ok()?;
    let items: Vec<String> = stmt
        .query_map([task_id], |row| row.get::<_, Option<String>>(0))
        .ok()?
        .filter_map(Result::ok)
        .flatten()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    Some(items)
}

pub fn report_detail(
    config: &Config,
    task_id: &str,
    comment_id: &str,
) -> Result<Value, ReportError> {
    let task_id = validate_id(task_id, "task_id").map_err(ReportError::Value)?;
    let comment_id = validate_id(comment_id, "comment_id").map_err(ReportError::Value)?;
    let dir = reports_dir(config);
    let Some(report) = load_report(&dir, &task_id, &comment_id) else {
        return Err(ReportError::Lookup("report not found".into()));
    };
    if !is_truthy(&report) {
        return Err(ReportError::Lookup("report not found".into()));
    }
    let reader_first = is_reader_first(&report);
    let stored_comment_id = string_or(report.get("comment_id"), &comment_id);
    let board = Board::new(config);
    let comments = board.get_comments(&task_id).map_err(ReportError::Other)?;
    let still_open = link_still_open(&comments, &stored_comment_id);
    let saved_pr_links = normalize_pr_links(report.get("pr_links").unwrap_or(&Value::Null));
    let mut pr_sync = report_pr_sync(report.get("pr_sync"));
    let sidecar = load_pr_link_state(&dir, &task_id);
    let sidecar_links = normalize_pr_links(sidecar.get("links").unwrap_or(&Value::Null));
    let mut merged_links: Vec<Value> = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    for link in sidecar_links.iter().chain(saved_pr_links.iter()) {
        let Some(url) = link.get("url").and_then(Value::as_str) else {
            continue;
        };
        if seen.iter().any(|u| u == url) {
            continue;
        }
        seen.push(url.to_string());
        merged_links.push(link.clone());
    }
    if let Some(checked) = sidecar.get("last_checked_at")
        && is_truthy(checked)
    {
        let mut sync_map = Map::new();
        sync_map.insert("last_checked_at".into(), checked.clone());
        sync_map.insert(
            "last_error".into(),
            sidecar.get("last_error").cloned().unwrap_or(Value::Null),
        );
        pr_sync = Value::Object(sync_map);
    }
    let access = report_access(&report, &comments, &stored_comment_id, still_open);
    let raw_markdown = truthy_text(report.get("raw_markdown"));
    let body_markdown = strip_skills_footer(&raw_markdown);
    let body_html = markdown_to_html(body_markdown);
    let body_html = if reader_first {
        collapse_details_section(&body_html)
    } else {
        body_html
    };
    let mut out = Map::new();
    out.insert(
        "task_id".into(),
        Value::String(string_or(report.get("task_id"), &task_id)),
    );
    out.insert("comment_id".into(), Value::String(stored_comment_id));
    out.insert(
        "title".into(),
        Value::String(string_or(report.get("title"), &format!("Task #{task_id}"))),
    );
    out.insert(
        "status".into(),
        Value::String(string_or(report.get("status"), "NEEDS_INPUT")),
    );
    out.insert(
        "mode".into(),
        Value::String(truthy_text(report.get("mode"))),
    );
    out.insert(
        "phase".into(),
        Value::String(truthy_text(report.get("phase"))),
    );
    out.insert(
        "agent_name".into(),
        Value::String(truthy_text(report.get("agent_name"))),
    );
    out.insert(
        "model".into(),
        Value::String(truthy_text(report.get("model"))),
    );
    out.insert(
        "git_footer".into(),
        Value::String(truthy_text(report.get("git_footer"))),
    );
    out.insert(
        "saved_at".into(),
        Value::String(truthy_text(report.get("saved_at"))),
    );
    out.insert("body_html".into(), Value::String(body_html));
    out.insert(
        "attachments".into(),
        Value::Array(report_attachments(config, report.get("attachments"))),
    );
    out.insert(
        "questions".into(),
        Value::Array(report_questions(report.get("questions"))),
    );
    out.insert("pr_links".into(), Value::Array(merged_links));
    out.insert("pr_sync".into(), pr_sync);
    let followups = match live_card_followups(config, &task_id) {
        Some(live) => {
            let values: Vec<Value> = live.into_iter().map(Value::String).collect();
            normalize_followups(&Value::Array(values))
        }
        None => normalize_followups(report.get("followups").unwrap_or(&Value::Null)),
    };
    out.insert(
        "followups".into(),
        Value::Array(followups.into_iter().map(Value::String).collect()),
    );
    out.insert("still_open".into(), Value::Bool(still_open));
    out.insert("access".into(), access);
    out.insert("reader_first".into(), Value::Bool(reader_first));
    Ok(Value::Object(out))
}

pub fn report_url(
    base_url: &str,
    secret: &str,
    task_id: &str,
    comment_id: &str,
) -> Result<String, ReportError> {
    let task_id = validate_id(task_id, "task_id").map_err(ReportError::Value)?;
    let comment_id = validate_id(comment_id, "comment_id").map_err(ReportError::Value)?;
    Ok(report_link(base_url, secret, &task_id, &comment_id))
}

// ---------- Q&A form / actions ----------

const REPORT_ACTIONS: [&str; 6] = [
    "submit",
    "proceed",
    "proceed_defaults",
    "free_reply",
    "mark_done",
    "audit",
];

/// Build the Q&A form payload from an action, answers, and reply text.
pub fn build_qa_form(
    action: &str,
    answers: Option<&Value>,
    reply_text: Option<&Value>,
) -> Result<HashMap<String, Vec<String>>, String> {
    let action = action.trim();
    if !REPORT_ACTIONS.contains(&action) {
        return Err("invalid action".into());
    }
    let mut form: HashMap<String, Vec<String>> = HashMap::new();
    if let Some(answers) = answers {
        if answers.is_null() {
            // JSON null is treated as absent.
        } else {
            let Some(map) = answers.as_object() else {
                return Err("answers must be an object".into());
            };
            for (key, value) in map {
                if key.is_empty() {
                    return Err("answers keys must be non-empty strings".into());
                }
                match value {
                    Value::Null => {
                        form.insert(key.clone(), Vec::new());
                    }
                    Value::String(text) => {
                        form.insert(key.clone(), vec![text.clone()]);
                    }
                    Value::Array(items) if items.iter().all(|v| v.is_string()) => {
                        form.insert(
                            key.clone(),
                            items
                                .iter()
                                .filter_map(Value::as_str)
                                .map(str::to_string)
                                .collect(),
                        );
                    }
                    Value::Object(obj) => {
                        let selected = obj.get("selected");
                        let selected_values = match selected {
                            None | Some(Value::Null) => Vec::new(),
                            Some(Value::String(text)) => vec![text.clone()],
                            Some(Value::Array(items)) if items.iter().all(|v| v.is_string()) => {
                                items
                                    .iter()
                                    .filter_map(Value::as_str)
                                    .map(str::to_string)
                                    .collect()
                            }
                            _ => {
                                return Err(
                                    "answers selected values must be strings or string lists"
                                        .into(),
                                );
                            }
                        };
                        form.insert(key.clone(), selected_values);
                        match obj.get("note") {
                            None | Some(Value::Null) => {}
                            Some(Value::String(note)) => {
                                if !note.trim().is_empty() {
                                    form.insert(format!("{key}_note"), vec![note.clone()]);
                                }
                            }
                            Some(_) => {
                                return Err("answers note values must be strings".into());
                            }
                        }
                    }
                    _ => {
                        return Err("answers values must be strings or string lists".into());
                    }
                }
            }
        }
    }
    form.insert("action".into(), vec![action.to_string()]);
    if action == "free_reply" {
        let text = match reply_text {
            Some(value) if is_truthy(value) => text_value(value),
            _ => String::new(),
        };
        form.insert("free_reply_text".into(), vec![text]);
    }
    Ok(form)
}

/// Apply a report action using the built-in board and an enqueue
/// callback provided by the caller.
pub fn apply_report_action_with<F>(
    config: &Config,
    board: &Board,
    report: &Value,
    action: &str,
    form: &HashMap<String, Vec<String>>,
    still_open: Option<bool>,
    mut enqueue: F,
) -> Result<(u16, String), String>
where
    F: FnMut(&str),
{
    let task_id = truthy_text(report.get("task_id"));
    let comment_id = truthy_text(report.get("comment_id"));
    let still_open = match still_open {
        Some(value) => value,
        None => {
            let comments = if task_id.is_empty() {
                Vec::new()
            } else {
                board.get_comments(&task_id)?
            };
            link_still_open(&comments, &comment_id)
        }
    };
    if !still_open {
        return Ok((409, CLOSED_MESSAGE.to_string()));
    }
    if action == "mark_done" {
        let task: Task = board.load_task(&task_id)?;
        if board.move_to(&task, "done")? {
            board.post_comment(&task_id, "✅ _Moved to Done._")?;
            return Ok((200, "Card moved to Done.".to_string()));
        }
        return Ok((200, "Could not find a Done list on this board.".to_string()));
    }
    if action == "audit" {
        crate::audit::request_audit_with(board, &task_id, |id| enqueue(id))
            .map_err(|err| err.message())?;
        return Ok((200, "Audit requested.".to_string()));
    }
    let questions = report
        .get("questions")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let reply_text = format_qa_reply(&questions, form);
    board.post_user_comment(&task_id, &reply_text)?;
    enqueue(&task_id);
    let _ = config;
    Ok((
        200,
        "Reply posted to the board — agent will resume shortly.".to_string(),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::markdown::pr_link_label;
    use crate::repository::report_store::save_report;
    use serde_json::json;

    #[test]
    fn strip_skills_footer_removes_only_trailing_legacy_footer() {
        assert_eq!(
            strip_skills_footer("## Summary\n\nBody\n\n*Skills used: a, b*"),
            "## Summary\n\nBody"
        );
        assert_eq!(
            strip_skills_footer("Body\n\n*Skills used: none*\n  \n"),
            "Body"
        );
        assert_eq!(strip_skills_footer("Body\n\n_Skills used: a_"), "Body");
        assert_eq!(strip_skills_footer("Body\n\n**Skills used: a**"), "Body");
        let middle = "We mention *Skills used: a* here.\n\nMore text.";
        assert_eq!(strip_skills_footer(middle), middle);
        let inline = "Line\n\nHere is *Skills used: a* inline";
        assert_eq!(strip_skills_footer(inline), inline);
        let no_footer = "## TL;DR\nNo footer.";
        assert_eq!(strip_skills_footer(no_footer), no_footer);
    }

    #[test]
    fn report_detail_hides_legacy_skills_footer_without_editing_stored_json() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("board.sqlite3");
        let conn = rusqlite::Connection::open(&db_path).unwrap();
        conn.execute_batch(
            "CREATE TABLE comments (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                card_id TEXT NOT NULL, body_text TEXT NOT NULL DEFAULT '',
                author_kind TEXT NOT NULL DEFAULT 'bot',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            INSERT INTO comments (id, card_id, body_text, author_kind, created_at, updated_at)
            VALUES ('c1', 't1', 'report', 'bot', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');",
        )
        .unwrap();
        drop(conn);
        let env = HashMap::from([
            (
                "BELPHEGOR_BOARD_DB".to_string(),
                db_path.display().to_string(),
            ),
            (
                "BELPHEGOR_STATE_ROOT".to_string(),
                dir.path().display().to_string(),
            ),
            (
                "BELPHEGOR_TASKS_ROOT".to_string(),
                dir.path().join("tasks").display().to_string(),
            ),
        ]);
        let config = Config::resolve(&env, &dir.path().join("absent.toml"));
        let raw = "## TL;DR\nHello\n\n*Skills used: skill-a, skill-b*";
        save_report(
            &reports_dir(&config),
            &json!({
                "task_id": "t1",
                "comment_id": "c1",
                "title": "Card 1",
                "status": "DONE",
                "raw_markdown": raw,
            }),
        )
        .unwrap();
        let detail = report_detail(&config, "t1", "c1").unwrap();
        let body = detail["body_html"].as_str().unwrap();
        assert!(body.contains("TL;DR"));
        assert!(!body.contains("Skills used"));
        let stored = load_report(&reports_dir(&config), "t1", "c1").unwrap();
        assert_eq!(stored["raw_markdown"], raw);
    }

    #[test]
    fn id_validation_and_form_validation() {
        assert!(validate_id(" a ", "task_id").is_ok());
        assert_eq!(
            validate_id("", "task_id").unwrap_err(),
            "task_id is required"
        );
        assert_eq!(
            validate_id("../x", "task_id").unwrap_err(),
            "invalid task_id"
        );
        let form = build_qa_form(
            "submit",
            Some(&json!({"q1": {"selected": ["Beta"], "note": "custom"}})),
            None,
        )
        .unwrap();
        assert_eq!(form["q1"], vec!["Beta"]);
        assert_eq!(form["q1_note"], vec!["custom"]);
        assert_eq!(
            build_qa_form("bogus", None, None).unwrap_err(),
            "invalid action"
        );
    }

    #[test]
    fn attachments_rewrites_legacy_and_native_urls() {
        assert_eq!(
            attachment_api_url("/attachments/a1/download/pic.png", true),
            "/api/kanban/attachment?id=a1&inline=1"
        );
        assert_eq!(
            attachment_api_url("/api/kanban/attachment?id=a1", false),
            "/api/kanban/attachment?id=a1"
        );
        assert_eq!(
            attachment_api_url("/api/kanban/attachment?id=a4&download=1#frag", true),
            "/api/kanban/attachment?id=a4&download=1&inline=1#frag"
        );
        assert_eq!(
            attachment_api_url("https://example.com/files/a.png", true),
            "https://example.com/files/a.png"
        );
    }

    #[test]
    fn pr_link_comments_still_open() {
        let comments = vec![
            Comment {
                id: "c1".into(),
                body_text: "report".into(),
                is_bot: true,
            },
            Comment {
                id: "c2".into(),
                body_text: "🔗 Pull request: https://github.com/o/r/pull/9".into(),
                is_bot: true,
            },
        ];
        assert!(link_still_open(&comments, "c1"));
        let closed = vec![
            Comment {
                id: "c1".into(),
                body_text: "report".into(),
                is_bot: true,
            },
            Comment {
                id: "c2".into(),
                body_text: "reply".into(),
                is_bot: false,
            },
        ];
        assert!(!link_still_open(&closed, "c1"));
    }

    #[test]
    fn apply_action_rejects_closed_report_before_touching_board() {
        let dir =
            std::env::temp_dir().join(format!("belphegor-report-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut env = HashMap::new();
        env.insert("PATH".to_string(), String::new());
        let config = Config::resolve(&env, &dir.join("absent.toml"));
        let board = Board::new(&config);
        let report = json!({"task_id": "t1", "comment_id": "c1"});
        let mut form = HashMap::new();
        form.insert("action".to_string(), vec!["submit".to_string()]);
        let (status, message) = apply_report_action_with(
            &config,
            &board,
            &report,
            "submit",
            &form,
            Some(false),
            |_| panic!("must not enqueue"),
        )
        .unwrap();
        assert_eq!(status, 409);
        assert_eq!(
            message,
            "This report has already been answered or superseded."
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn pr_helpers_keep_saved_links_and_sidecar_shape() {
        let links = normalize_pr_links(&json!([
            {"url":"https://github.com/o/r/pull/55","repo":"o/r","branch":"kanban/x","number":55},
            "https://github.com/o/r/pull/55",
            {"url":"javascript:alert(1)"}
        ]));
        assert_eq!(links.len(), 1);
        assert_eq!(links[0]["url"], "https://github.com/o/r/pull/55");
        assert_eq!(pr_link_label(&links[0]), "o/r #55");
    }

    #[test]
    fn reader_first_flag_accepts_numeric_format_only() {
        assert!(!is_reader_first(&json!({"status": "DONE"})));
        assert!(!is_reader_first(&json!({"report_format": 1})));
        assert!(!is_reader_first(&json!({"report_format": "2"})));
        assert!(is_reader_first(&json!({"report_format": 2})));
        assert!(is_reader_first(&json!({"report_format": 2.0})));
        assert!(is_reader_first(&json!({"report_format": 3})));
    }

    #[test]
    fn reader_first_keeps_tldr_in_body_once_and_legacy_is_unchanged() {
        let raw = "## TL;DR\nLegacy **summary**.\n\n## Details\nOld detail.";
        let legacy = markdown_to_html(raw);
        assert_eq!(legacy.matches("<h2>TL;DR</h2>").count(), 1);
        assert!(!legacy.contains("kb-report-details"));

        let reader_first = collapse_details_section(&legacy);
        assert_eq!(reader_first.matches("<h2>TL;DR</h2>").count(), 1);
        assert!(reader_first.contains("Legacy <strong>summary</strong>."));
        assert!(reader_first.contains("<details class=\"kb-report-details\">"));
    }

    #[test]
    fn collapse_details_section_only_wraps_details_content() {
        let html = "<h2>TL;DR</h2>\n<p>Summary</p>\n<h2>Details</h2>\n<p>Body one</p>\n<ul><li>x</li></ul>\n<h2>Appendix</h2>\n<p>Tail</p>";
        let collapsed = collapse_details_section(html);
        assert!(collapsed.starts_with(
            "<h2>TL;DR</h2>\n<p>Summary</p>\n<h2>Details</h2><details class=\"kb-report-details\">"
        ));
        assert!(collapsed.contains(
            "<details class=\"kb-report-details\"><summary>Show details</summary>\n<p>Body one</p>\n<ul><li>x</li></ul>\n</details><h2>Appendix</h2>"
        ));
        assert!(collapsed.contains("<h2>Appendix</h2>\n<p>Tail</p>"));

        let spaced = collapse_details_section("<h2>  details </h2><p>x</p>");
        assert!(spaced.contains("<details class=\"kb-report-details\">"));
        assert!(spaced.ends_with("</details>"));

        let no_heading = "<h2>Summary</h2><p>x</p>";
        assert_eq!(collapse_details_section(no_heading), no_heading);
        let no_content = "<h2>Details</h2>  ";
        assert_eq!(collapse_details_section(no_content), no_content);
        let malformed = "<h2>Details<p>x</p>";
        assert_eq!(collapse_details_section(malformed), malformed);
    }

    #[test]
    fn collapse_details_section_keeps_escaped_content_safe() {
        let html = markdown_to_html(
            "## TL;DR\nShort\n\n## Details\n</details><script>alert(1)</script>\n\n<p>bad</p>",
        );
        let collapsed = collapse_details_section(&html);
        assert!(collapsed.contains("<details class=\"kb-report-details\">"));
        assert!(collapsed.contains("&lt;/details&gt;&lt;script&gt;alert(1)&lt;/script&gt;"));
        assert!(!collapsed.contains("<script>"));
        assert_eq!(collapsed.matches("</details>").count(), 1);
        assert_eq!(collapsed.matches("<details").count(), 1);
    }

    #[test]
    fn collapse_details_section_handles_h3_details_and_stops_at_h2_or_h3() {
        let html = "<h2>TL;DR</h2>\n<p>Summary</p>\n<h3>Details</h3>\n<p>Body</p>\n<h3>Next</h3>\n<p>After</p>";
        let collapsed = collapse_details_section(html);
        assert!(collapsed.contains(
            "<h3>Details</h3><details class=\"kb-report-details\"><summary>Show details</summary>\n<p>Body</p>\n</details><h3>Next</h3>"
        ));
    }

    #[test]
    fn partial_access_approval_and_bot_notices_do_not_close_report_or_remaining_access() {
        let report = json!({
            "task_id": "t1",
            "comment_id": "c1",
            "requested_access": ["gh", "deploy"],
            "access_reason": "Need PR and deploy",
        });
        let comments = vec![
            Comment {
                id: "c1".into(),
                body_text: "report".into(),
                is_bot: true,
            },
            Comment {
                id: "c2".into(),
                body_text: "⏳ Queued for review".into(),
                is_bot: true,
            },
            Comment {
                id: "c3".into(),
                body_text: "approve gh".into(),
                is_bot: false,
            },
        ];
        let still_open = link_still_open(&comments, "c1");
        assert!(still_open);
        let access = report_access(&report, &comments, "c1", still_open);
        assert_eq!(access["still_open"], json!(true));
        assert_eq!(access["items"], json!(["deploy"]));

        // Second approval closes access, but Q&A/Review Actions remain open.
        let mut all_approved = comments.clone();
        all_approved.push(Comment {
            id: "c4".into(),
            body_text: "approve deploy".into(),
            is_bot: false,
        });
        let still_open_after = link_still_open(&all_approved, "c1");
        assert!(still_open_after);
        let access_after = report_access(&report, &all_approved, "c1", still_open_after);
        assert_eq!(access_after["still_open"], json!(false));

        // Regular user reply closes report.still_open and access.still_open.
        all_approved.push(Comment {
            id: "c5".into(),
            body_text: "proceed with option A".into(),
            is_bot: false,
        });
        assert!(!link_still_open(&all_approved, "c1"));
    }

    #[test]
    fn report_detail_prefers_sidecar_pr_state_live_followups_and_deterministic_merge_links() {
        let merged =
            merge_links(&[json!({"url": "https://github.com/o/r/pull/5", "state": "OPEN"})]);
        assert!(merged[0].get("first_seen_at").is_none());

        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("board.sqlite3");
        let conn = rusqlite::Connection::open(&db_path).unwrap();
        conn.execute_batch(
            "CREATE TABLE comments (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                card_id TEXT NOT NULL, body_text TEXT NOT NULL DEFAULT '',
                author_kind TEXT NOT NULL DEFAULT 'bot',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE checklists (
                id TEXT PRIMARY KEY, card_id TEXT NOT NULL, name TEXT NOT NULL,
                position REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE checklist_items (
                id TEXT PRIMARY KEY, checklist_id TEXT NOT NULL, text TEXT NOT NULL,
                done INTEGER NOT NULL DEFAULT 0, position REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            INSERT INTO comments (id, card_id, body_text, author_kind, created_at, updated_at)
            VALUES ('c1', 't1', 'report', 'bot', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            INSERT INTO checklists (id, card_id, name, position, created_at, updated_at)
            VALUES ('cl1', 't1', 'Follow-ups', 0, 'now', 'now');
            INSERT INTO checklist_items (id, checklist_id, text, done, position, created_at, updated_at)
            VALUES ('ci1', 'cl1', 'Done item', 1, 0, 'now', 'now'),
                   ('ci2', 'cl1', 'Live open item', 0, 1, 'now', 'now');",
        )
        .unwrap();
        drop(conn);
        let env = HashMap::from([
            (
                "BELPHEGOR_BOARD_DB".to_string(),
                db_path.display().to_string(),
            ),
            (
                "BELPHEGOR_STATE_ROOT".to_string(),
                dir.path().display().to_string(),
            ),
            (
                "BELPHEGOR_TASKS_ROOT".to_string(),
                dir.path().join("tasks").display().to_string(),
            ),
        ]);
        let config = Config::resolve(&env, &dir.path().join("absent.toml"));
        let rdir = reports_dir(&config);
        save_report(
            &rdir,
            &json!({
                "task_id": "t1",
                "comment_id": "c1",
                "title": "Card 1",
                "status": "DONE",
                "raw_markdown": "Body",
                "pr_links": [{"url": "https://github.com/o/r/pull/5", "state": "OPEN"}],
                "followups": ["Stale snapshot item"],
            }),
        )
        .unwrap();
        std::fs::write(
            rdir.join("t1.prs.json"),
            json!({
                "links": [{"url": "https://github.com/o/r/pull/5", "state": "MERGED", "first_seen_at": "2026-01-01T00:00:00Z"}]
            })
            .to_string(),
        )
        .unwrap();

        let detail = report_detail(&config, "t1", "c1").unwrap();
        assert_eq!(detail["pr_links"][0]["state"], "MERGED");
        assert_eq!(detail["followups"], json!(["Live open item"]));
    }
}
