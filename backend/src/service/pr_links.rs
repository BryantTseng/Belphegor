//! Persisted pull-request links for kanban tasks.
//!
//! PR links are data: every discovered link is persisted in a per-task sidecar
//! (`<reports_dir>/<task_id>.prs.json`) as pretty-printed JSON (two-space
//! indent, sorted keys, non-ASCII preserved) plus a trailing newline, written
//! atomically with mode `0600`. Legacy bare-list sidecars are accepted.
//!
//! Runtime globals are explicit parameters here (`reports_dir`, `tasks_root`,
//! `env`, `now`) so the runner/reconcile wiring can pass the config snapshot.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use serde_json::{Map, Value};

pub const GH_TIMEOUT_SECONDS: u64 = 30;
pub const GH_LIMIT: i64 = 100;
pub const RETRY_DELAY_SECONDS: f64 = 0.5;
pub const DEFAULT_PR_SYNC_INTERVAL: i64 = 900;
pub const TOKEN_KEYS: [&str; 3] = ["GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"];
pub const TRAILING_URL_PUNCT: &str = ".,;:!?)]}>\"'`";
const PROTECTED_HEAD_BRANCHES: [&str; 3] = ["main", "master", "trunk"];

// ---------------------------------------------------------------------------
// Small JSON coercion helpers
// ---------------------------------------------------------------------------

/// Whitespace definition: Unicode whitespace plus the `U+001C`–`U+001F`
/// separator controls.
fn is_space(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\u{1c}'..='\u{1f}')
}

fn strip_text(text: &str) -> &str {
    text.trim_matches(is_space)
}

fn is_protected_head(branch: &str) -> bool {
    let normalized = strip_text(branch).to_lowercase();
    PROTECTED_HEAD_BRANCHES.contains(&normalized.as_str())
}

/// A `gh`-sourced link whose branch is a protected head (`main`/`master`/`trunk`).
pub(crate) fn is_gh_protected_link(link: &Value) -> bool {
    let Some(map) = link.as_object() else {
        return false;
    };
    if map.get("source").and_then(Value::as_str) != Some("gh") {
        return false;
    }
    let branch = match map.get("branch") {
        Some(value) if is_truthy(value) => text_value(value),
        _ => String::new(),
    };
    is_protected_head(&branch)
}

fn is_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64().is_some_and(|n| n != 0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

fn float_text(value: f64) -> String {
    if value.is_finite() && value.fract() == 0.0 {
        format!("{value:.1}")
    } else {
        value.to_string()
    }
}

fn quote_text(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(text.len() + 2);
    out.push(quote);
    for ch in text.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            other if other == quote => {
                out.push('\\');
                out.push(other);
            }
            other => out.push(other),
        }
    }
    out.push(quote);
    out
}

fn repr_value(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(number) => number
            .as_i64()
            .map(|n| n.to_string())
            .or_else(|| number.as_u64().map(|n| n.to_string()))
            .or_else(|| number.as_f64().map(float_text))
            .unwrap_or_else(|| number.to_string()),
        Value::String(text) => quote_text(text),
        Value::Array(items) => {
            let parts: Vec<String> = items.iter().map(repr_value).collect();
            format!("[{}]", parts.join(", "))
        }
        Value::Object(map) => {
            let parts: Vec<String> = map
                .iter()
                .map(|(key, item)| format!("{}: {}", quote_text(key), repr_value(item)))
                .collect();
            format!("{{{}}}", parts.join(", "))
        }
    }
}

/// Stringify a JSON-ish value: strings as-is, other values in literal repr form.
fn text_value(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        other => repr_value(other),
    }
}

fn text_or_empty(value: Option<&Value>) -> String {
    match value {
        Some(item) if is_truthy(item) => text_value(item),
        _ => String::new(),
    }
}

fn lowercase(text: &str) -> String {
    text.to_lowercase()
}

// ---------------------------------------------------------------------------
// URL parsing / normalization
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ParsedPrUrl {
    pub host: String,
    pub owner: String,
    pub repo: String,
    pub number: String,
    pub url: String,
}

fn is_trailing_url_punct(ch: char) -> bool {
    TRAILING_URL_PUNCT.contains(ch)
}

fn split_url(raw: &str) -> (String, String, String) {
    let mut scheme = String::new();
    let mut rest = raw;
    if let Some(colon) = raw.find(':') {
        let candidate = &raw[..colon];
        if !candidate.is_empty()
            && candidate.as_bytes()[0].is_ascii_alphabetic()
            && candidate
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'))
        {
            scheme = candidate.to_ascii_lowercase();
            rest = &raw[colon + 1..];
        }
    }
    if let Some(after) = rest.strip_prefix("//") {
        let netloc_end = after.find(['/', '?', '#']).unwrap_or(after.len());
        let netloc = after[..netloc_end].to_string();
        let tail = &after[netloc_end..];
        let path_end = tail.find(['?', '#']).unwrap_or(tail.len());
        let path = if tail.starts_with('/') {
            tail[..path_end].to_string()
        } else {
            String::new()
        };
        (scheme, netloc, path)
    } else {
        let path_end = rest.find(['?', '#']).unwrap_or(rest.len());
        (scheme, String::new(), rest[..path_end].to_string())
    }
}

fn parse_pr_path(path: &str) -> Option<(String, String, String, String)> {
    let mut content = path.strip_prefix('/')?;
    if let Some(stripped) = content.strip_suffix('/') {
        content = stripped;
    }
    if content.is_empty() {
        return None;
    }
    let segments: Vec<&str> = content.split('/').collect();
    if segments.len() < 4 || segments.iter().any(|segment| segment.is_empty()) {
        return None;
    }
    let len = segments.len();
    if segments[len - 2] != "pull" || !segments[len - 1].bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let owner = segments[len - 4].to_string();
    let mut repo = segments[len - 3].to_string();
    if lowercase(&repo).ends_with(".git") {
        repo.truncate(repo.len() - 4);
    }
    let digits = segments[len - 1];
    let trimmed = digits.trim_start_matches('0');
    let number = if trimmed.is_empty() {
        "0".to_string()
    } else {
        trimmed.to_string()
    };
    let prefix = if len == 4 {
        "/".to_string()
    } else {
        format!("/{}/", segments[..len - 4].join("/"))
    };
    Some((prefix, owner, repo, number))
}

/// Return `{host, owner, repo, number, url}` for a pull-request URL, else `None`.
pub fn parse_pr_url(url: &str) -> Option<ParsedPrUrl> {
    let mut raw = strip_text(url);
    raw = raw.trim_matches(|ch| matches!(ch, '<' | '>' | '`' | '\'' | '"' | '('));
    raw = raw.trim_end_matches(is_trailing_url_punct);
    if raw.is_empty() {
        return None;
    }
    let (scheme, netloc, path) = split_url(raw);
    if (scheme != "http" && scheme != "https") || netloc.is_empty() {
        return None;
    }
    let (prefix, owner, repo, number) = parse_pr_path(&path)?;
    let host = netloc
        .rsplit_once('@')
        .map(|(_, host)| host)
        .unwrap_or(netloc.as_str())
        .to_lowercase();
    let normalized = format!("{scheme}://{host}{prefix}{owner}/{repo}/pull/{number}");
    Some(ParsedPrUrl {
        host,
        owner,
        repo,
        number,
        url: normalized,
    })
}

/// Normalize a PR URL (strip query/fragment/trailing punctuation) or `None`.
pub fn normalize_pr_url(url: &str) -> Option<String> {
    parse_pr_url(url).map(|parsed| parsed.url)
}

fn match_url_prefix(rest: &str) -> Option<usize> {
    let bytes = rest.as_bytes();
    for (pattern, len) in [("http://", 7usize), ("https://", 8usize)] {
        if bytes.len() >= len
            && bytes[..len]
                .iter()
                .zip(pattern.bytes())
                .all(|(left, right)| left.eq_ignore_ascii_case(&right))
        {
            return Some(len);
        }
    }
    None
}

/// Return unique normalized PR URLs found anywhere in `text` (order preserved).
pub fn find_pr_urls(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = std::collections::HashSet::new();
    let mut index = 0usize;
    while index < text.len() {
        if let Some(prefix_len) = match_url_prefix(&text[index..]) {
            let start = index + prefix_len;
            let mut end = start;
            for (offset, ch) in text[start..].char_indices() {
                if is_space(ch) || matches!(ch, '<' | '>' | '"' | '\'' | '`') {
                    break;
                }
                end = start + offset + ch.len_utf8();
            }
            if let Some(normalized) = normalize_pr_url(&text[index..end])
                && seen.insert(normalized.clone())
            {
                out.push(normalized);
            }
            index = end;
        } else {
            let Some(ch) = text[index..].chars().next() else {
                break;
            };
            index += ch.len_utf8();
        }
    }
    out
}

/// Return `owner/repo` for a PR URL (`""` when it is not a PR URL).
pub fn pr_repo(url: &str) -> String {
    parse_pr_url(url)
        .map(|parsed| format!("{}/{}", parsed.owner, parsed.repo))
        .unwrap_or_default()
}

/// Canonical PR comment marker; returns the URL captured after
/// `🔗 Pull request:`.
pub fn canonical_pr_comment_url(text: &str) -> Option<String> {
    let mut index = 0usize;
    while let Some(found) = text[index..].find('🔗') {
        let mut pos = index + found + '🔗'.len_utf8();
        let ws = text[pos..]
            .char_indices()
            .take_while(|(_, ch)| is_space(*ch))
            .last()
            .map(|(off, ch)| off + ch.len_utf8())
            .unwrap_or(0);
        pos += ws;
        let rest = &text[pos..];
        let marker = "pull request:";
        if rest.len() >= marker.len()
            && rest.as_bytes()[..marker.len()]
                .iter()
                .zip(marker.bytes())
                .all(|(left, right)| left.eq_ignore_ascii_case(&right))
        {
            let mut after = pos + marker.len();
            let ws2 = text[after..]
                .char_indices()
                .take_while(|(_, ch)| is_space(*ch))
                .last()
                .map(|(off, ch)| off + ch.len_utf8())
                .unwrap_or(0);
            after += ws2;
            let capture_len = text[after..]
                .char_indices()
                .take_while(|(_, ch)| !is_space(*ch))
                .last()
                .map(|(off, ch)| off + ch.len_utf8())
                .unwrap_or(0);
            if capture_len > 0 {
                return Some(text[after..after + capture_len].to_string());
            }
        }
        index = pos.max(index + found + '🔗'.len_utf8());
        if index > text.len() {
            break;
        }
    }
    None
}

// ---------------------------------------------------------------------------
// ISO timestamps
// ---------------------------------------------------------------------------

fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    if month <= 2 {
        year += 1;
    }
    (year, month, day)
}

fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let y = if month <= 2 { year - 1 } else { year };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let mp = (month + 9) % 12;
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// Format a Unix timestamp as ISO-8601 UTC to whole seconds (`+00:00`, never `Z`).
pub fn iso_from_epoch(epoch: f64) -> String {
    let seconds = epoch.floor() as i64;
    let days = seconds.div_euclid(86_400);
    let sod = seconds.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    let hour = sod / 3600;
    let minute = (sod % 3600) / 60;
    let second = sod % 60;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}+00:00")
}

pub fn now_epoch_seconds() -> f64 {
    match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(duration) => duration.as_secs_f64(),
        Err(err) => -err.duration().as_secs_f64(),
    }
}

fn parse_digits(bytes: &[u8], start: usize, len: usize) -> Option<i64> {
    let slice = bytes.get(start..start + len)?;
    if slice.is_empty() || !slice.iter().all(|b| b.is_ascii_digit()) {
        return None;
    }
    std::str::from_utf8(slice).ok()?.parse::<i64>().ok()
}

fn days_in_month(year: i64, month: i64) -> i64 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if (year % 4 == 0 && year % 100 != 0) || year % 400 == 0 {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

/// Parse an ISO-8601 timestamp to epoch seconds (UTC); naive values are UTC.
pub fn parse_iso(text: &str) -> Option<f64> {
    let trimmed = strip_text(text);
    if trimmed.is_empty() {
        return None;
    }
    let normalized = trimmed.replace('Z', "+00:00");
    let bytes = normalized.as_bytes();
    if bytes.len() < 10 || bytes[4] != b'-' || bytes[7] != b'-' {
        return None;
    }
    let year = parse_digits(bytes, 0, 4)?;
    let month = parse_digits(bytes, 5, 2)?;
    let day = parse_digits(bytes, 8, 2)?;
    if !(1..=12).contains(&month) || day < 1 || day > days_in_month(year, month) {
        return None;
    }
    let mut hour = 0i64;
    let mut minute = 0i64;
    let mut second = 0i64;
    let mut micros = 0i64;
    let mut offset_seconds = 0i64;
    if bytes.len() > 10 {
        let sep = bytes[10];
        if !matches!(sep, b'T' | b't' | b' ') {
            return None;
        }
        let time_and_offset = &normalized[11..];
        if time_and_offset.is_empty() {
            return None;
        }
        let offset_pos = time_and_offset
            .char_indices()
            .find(|(_, ch)| *ch == '+' || *ch == '-')
            .map(|(index, _)| index);
        let (time_part, offset_part) = match offset_pos {
            Some(pos) => (&time_and_offset[..pos], Some(&time_and_offset[pos..])),
            None => (time_and_offset, None),
        };
        if let Some(offset) = offset_part {
            let sign = if offset.starts_with('-') { -1 } else { 1 };
            let digits = &offset[1..];
            let (hours, minutes, seconds) = if digits.contains(':') {
                let parts: Vec<&str> = digits.split(':').collect();
                if parts.len() < 2 || parts.len() > 3 {
                    return None;
                }
                let parse_part = |part: &str| -> Option<i64> {
                    if part.is_empty() || !part.bytes().all(|b| b.is_ascii_digit()) {
                        return None;
                    }
                    part.parse::<i64>().ok()
                };
                let hours = parse_part(parts[0])?;
                let minutes = parse_part(parts[1])?;
                let seconds = if parts.len() == 3 {
                    parse_part(parts[2])?
                } else {
                    0
                };
                (hours, minutes, seconds)
            } else if digits.len() == 4 || digits.len() == 6 {
                let hours = parse_digits(digits.as_bytes(), 0, 2)?;
                let minutes = parse_digits(digits.as_bytes(), 2, 2)?;
                let seconds = if digits.len() == 6 {
                    parse_digits(digits.as_bytes(), 4, 2)?
                } else {
                    0
                };
                (hours, minutes, seconds)
            } else if digits.len() == 2 {
                (parse_digits(digits.as_bytes(), 0, 2)?, 0, 0)
            } else {
                return None;
            };
            if hours > 23 || minutes > 59 || seconds > 59 {
                return None;
            }
            offset_seconds = sign * (hours * 3600 + minutes * 60 + seconds);
        }
        let (clock, fraction) = match time_part
            .char_indices()
            .find(|(_, ch)| *ch == '.' || *ch == ',')
        {
            Some((pos, _)) => (&time_part[..pos], Some(&time_part[pos + 1..])),
            None => (time_part, None),
        };
        if let Some(fraction) = fraction {
            if fraction.is_empty() || !fraction.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            let mut padded = String::new();
            for ch in fraction.chars().take(6) {
                padded.push(ch);
            }
            while padded.len() < 6 {
                padded.push('0');
            }
            micros = padded.parse::<i64>().ok()?;
        }
        let parse_clock_part = |part: &str| -> Option<i64> {
            if part.is_empty() || !part.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            part.parse::<i64>().ok()
        };
        if clock.contains(':') {
            let parts: Vec<&str> = clock.split(':').collect();
            if parts.len() < 2 || parts.len() > 3 {
                return None;
            }
            hour = parse_clock_part(parts[0])?;
            minute = parse_clock_part(parts[1])?;
            if parts.len() == 3 {
                second = parse_clock_part(parts[2])?;
            }
        } else if clock.len() == 4 || clock.len() == 6 {
            hour = parse_digits(clock.as_bytes(), 0, 2)?;
            minute = parse_digits(clock.as_bytes(), 2, 2)?;
            if clock.len() == 6 {
                second = parse_digits(clock.as_bytes(), 4, 2)?;
            }
        } else {
            return None;
        }
        if hour > 23 || minute > 59 || second > 59 {
            return None;
        }
    }
    let days = days_from_civil(year, month, day);
    Some(
        days as f64 * 86_400.0
            + hour as f64 * 3600.0
            + minute as f64 * 60.0
            + second as f64
            + micros as f64 / 1_000_000.0
            - offset_seconds as f64,
    )
}

// ---------------------------------------------------------------------------
// Link dict helpers
// ---------------------------------------------------------------------------

fn parse_pr_number(value: &str) -> Value {
    if let Ok(number) = value.parse::<u64>() {
        Value::from(number)
    } else if let Ok(number) = value.parse::<i64>() {
        Value::from(number)
    } else {
        Value::String(value.to_string())
    }
}

fn int_value(value: &Value) -> Option<Value> {
    match value {
        Value::Bool(flag) => Some(Value::from(if *flag { 1 } else { 0 })),
        Value::Number(number) => {
            if let Some(int) = number.as_i64() {
                Some(Value::from(int))
            } else if let Some(uint) = number.as_u64() {
                Some(Value::from(uint))
            } else {
                let float = number.as_f64()?;
                if !float.is_finite() || float < i64::MIN as f64 || float > i64::MAX as f64 {
                    return None;
                }
                Some(Value::from(float.trunc() as i64))
            }
        }
        Value::String(text) => {
            let stripped = strip_text(text);
            if stripped.is_empty() {
                return None;
            }
            let cleaned: String = stripped.chars().filter(|ch| *ch != '_').collect();
            let (sign, digits) = match cleaned.strip_prefix('-') {
                Some(rest) => (-1i128, rest),
                None => (1i128, cleaned.strip_prefix('+').unwrap_or(&cleaned)),
            };
            if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            let magnitude = digits.parse::<u128>().ok()?;
            let signed = sign * i128::try_from(magnitude).ok()?;
            if let Ok(value) = i64::try_from(signed) {
                Some(Value::from(value))
            } else if let Ok(value) = u64::try_from(signed) {
                Some(Value::from(value))
            } else {
                None
            }
        }
        _ => None,
    }
}

/// Build a new PR link object with the standard keys and current timestamp.
pub fn new_link(
    url: &str,
    repo: &str,
    branch: &str,
    state: &str,
    source: &str,
    first_seen_at: Option<f64>,
    announced: bool,
) -> Value {
    let mut link = Map::new();
    link.insert("url".to_string(), Value::String(url.to_string()));
    link.insert("repo".to_string(), Value::String(repo.to_string()));
    link.insert("branch".to_string(), Value::String(branch.to_string()));
    link.insert("state".to_string(), Value::String(state.to_string()));
    link.insert("source".to_string(), Value::String(source.to_string()));
    link.insert(
        "first_seen_at".to_string(),
        Value::String(iso_from_epoch(
            first_seen_at.unwrap_or_else(now_epoch_seconds),
        )),
    );
    link.insert("announced".to_string(), Value::Bool(announced));
    if let Some(parsed) = parse_pr_url(url) {
        link.insert("number".to_string(), parse_pr_number(&parsed.number));
    }
    Value::Object(link)
}

fn earliest(left: Option<&str>, right: Option<&str>) -> Option<String> {
    let left_value = left.filter(|text| !text.is_empty());
    let right_value = right.filter(|text| !text.is_empty());
    match (left_value, right_value) {
        (None, right) => right.map(str::to_string),
        (left, None) => left.map(str::to_string),
        (Some(left), Some(right)) => {
            let left_date = parse_iso(left);
            let right_date = parse_iso(right);
            match (left_date, right_date) {
                (Some(ld), Some(rd)) => {
                    if ld <= rd {
                        Some(left.to_string())
                    } else {
                        Some(right.to_string())
                    }
                }
                _ => Some(left.to_string()),
            }
        }
    }
}

/// Merge link dicts, deduping by normalized URL and preserving earliest sighting.
pub fn merge_links(groups: &[&[Value]]) -> Vec<Value> {
    let mut merged: Map<String, Value> = Map::new();
    for group in groups {
        for link in *group {
            let Some(link_map) = link.as_object() else {
                continue;
            };
            let raw_url = text_or_empty(link_map.get("url"));
            let Some(url) = normalize_pr_url(&raw_url) else {
                continue;
            };
            let mut base = Map::new();
            base.insert("url".to_string(), Value::String(url.clone()));
            for key in ["repo", "branch", "state"] {
                base.insert(
                    key.to_string(),
                    Value::String(text_or_empty(link_map.get(key))),
                );
            }
            let source = match link_map.get("source") {
                Some(item) if is_truthy(item) => text_value(item),
                _ => "gh".to_string(),
            };
            base.insert("source".to_string(), Value::String(source));
            let first_seen = match link_map.get("first_seen_at") {
                Some(item) if is_truthy(item) => text_value(item),
                _ => iso_from_epoch(now_epoch_seconds()),
            };
            base.insert("first_seen_at".to_string(), Value::String(first_seen));
            base.insert(
                "announced".to_string(),
                Value::Bool(link_map.get("announced").map(is_truthy).unwrap_or(false)),
            );
            if let Some(number) = link_map.get("number") {
                let skip = match number {
                    Value::Null => true,
                    Value::String(text) => text.is_empty(),
                    _ => false,
                };
                if !skip {
                    let converted = int_value(number).unwrap_or_else(|| number.clone());
                    base.insert("number".to_string(), converted);
                }
            }
            if let Some(current_value) = merged.get_mut(&url) {
                if let Some(current) = current_value.as_object_mut() {
                    for key in ["repo", "branch", "state", "source"] {
                        if let Some(item) = base.get(key)
                            && is_truthy(item)
                        {
                            current.insert(key.to_string(), item.clone());
                        }
                    }
                    if let Some(number) = base.get("number") {
                        current.insert("number".to_string(), number.clone());
                    }
                    let left = current.get("first_seen_at").and_then(Value::as_str);
                    let right = base.get("first_seen_at").and_then(Value::as_str);
                    let seen = earliest(left, right)
                        .unwrap_or_else(|| iso_from_epoch(now_epoch_seconds()));
                    current.insert("first_seen_at".to_string(), Value::String(seen));
                    let announced = current.get("announced").map(is_truthy).unwrap_or(false)
                        || base.get("announced").map(is_truthy).unwrap_or(false);
                    current.insert("announced".to_string(), Value::Bool(announced));
                }
            } else {
                merged.insert(url, Value::Object(base));
            }
        }
    }
    merged.into_iter().map(|(_, value)| value).collect()
}

// ---------------------------------------------------------------------------
// Sidecar persistence
// ---------------------------------------------------------------------------

/// `reports_dir/<task_id>.prs.json`.
pub fn sidecar_path(reports_dir: &Path, task_id: &str) -> PathBuf {
    reports_dir.join(format!("{task_id}.prs.json"))
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PrLinkState {
    pub task_id: String,
    pub links: Vec<Value>,
    pub last_checked_at: Option<String>,
    pub last_error: Option<String>,
}

impl PrLinkState {
    /// State dict in fixed key order (`task_id, links, last_checked_at, last_error`).
    pub fn to_value(&self) -> Value {
        let mut map = Map::new();
        map.insert("task_id".to_string(), Value::String(self.task_id.clone()));
        map.insert("links".to_string(), Value::Array(self.links.clone()));
        map.insert(
            "last_checked_at".to_string(),
            self.last_checked_at
                .clone()
                .map(Value::String)
                .unwrap_or(Value::Null),
        );
        map.insert(
            "last_error".to_string(),
            self.last_error
                .clone()
                .map(Value::String)
                .unwrap_or(Value::Null),
        );
        Value::Object(map)
    }
}

fn empty_state(task_id: &str) -> PrLinkState {
    PrLinkState {
        task_id: task_id.to_string(),
        links: Vec::new(),
        last_checked_at: None,
        last_error: None,
    }
}

/// Tolerate legacy bare-list sidecars (already announced) and dict payloads
/// (`links`, `last_checked_at`, `last_error`).
pub fn coerce_state(payload: Option<&Value>, task_id: &str) -> PrLinkState {
    let mut raw_links: Vec<Value> = Vec::new();
    let mut last_checked_at = None;
    let mut last_error = None;
    match payload {
        Some(Value::Array(items)) => {
            for item in items {
                if let Value::Object(map) = item {
                    if !map.contains_key("announced") {
                        let mut adapted = map.clone();
                        adapted.insert("announced".to_string(), Value::Bool(true));
                        raw_links.push(Value::Object(adapted));
                    } else {
                        raw_links.push(item.clone());
                    }
                } else {
                    raw_links.push(item.clone());
                }
            }
        }
        Some(Value::Object(map)) => {
            if let Some(Value::Array(items)) = map.get("links") {
                raw_links = items.clone();
            }
            last_checked_at = map
                .get("last_checked_at")
                .and_then(Value::as_str)
                .map(str::to_string);
            last_error = map
                .get("last_error")
                .and_then(Value::as_str)
                .map(str::to_string);
        }
        _ => {}
    }
    raw_links.retain(|link| !is_gh_protected_link(link));
    PrLinkState {
        task_id: task_id.to_string(),
        links: merge_links(&[&raw_links]),
        last_checked_at,
        last_error,
    }
}

/// Load the sidecar state, tolerating both list (legacy) and dict payloads.
pub fn load_pr_link_state(reports_dir: &Path, task_id: &str) -> PrLinkState {
    let path = sidecar_path(reports_dir, task_id);
    let bytes = match fs::read(&path) {
        Ok(bytes) => bytes,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return empty_state(task_id),
        Err(err) => {
            tracing::warn!(task_id, path = %path.display(), %err, "unreadable PR link sidecar");
            return empty_state(task_id);
        }
    };
    let text = match String::from_utf8(bytes) {
        Ok(text) => text,
        Err(err) => {
            tracing::warn!(task_id, path = %path.display(), %err, "unreadable PR link sidecar");
            return empty_state(task_id);
        }
    };
    match serde_json::from_str::<Value>(&text) {
        Ok(payload) => coerce_state(Some(&payload), task_id),
        Err(err) => {
            tracing::warn!(task_id, path = %path.display(), %err, "unreadable PR link sidecar");
            empty_state(task_id)
        }
    }
}

/// Return the persisted PR links for `task_id` (empty when absent).
pub fn load_pr_links(reports_dir: &Path, task_id: &str) -> Vec<Value> {
    load_pr_link_state(reports_dir, task_id).links
}

fn push_json_string(out: &mut String, text: &str) {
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
            c if (c as u32) < 0x20 => {
                use std::fmt::Write as _;
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn push_pretty(out: &mut String, value: &Value, depth: usize) {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(number) => out.push_str(&number.to_string()),
        Value::String(text) => push_json_string(out, text),
        Value::Array(items) => {
            if items.is_empty() {
                out.push_str("[]");
                return;
            }
            out.push_str("[\n");
            for (index, item) in items.iter().enumerate() {
                out.push_str(&"  ".repeat(depth + 1));
                push_pretty(out, item, depth + 1);
                if index + 1 < items.len() {
                    out.push(',');
                }
                out.push('\n');
            }
            out.push_str(&"  ".repeat(depth));
            out.push(']');
        }
        Value::Object(map) => {
            if map.is_empty() {
                out.push_str("{}");
                return;
            }
            let mut entries: Vec<(&String, &Value)> = map.iter().collect();
            entries.sort_by(|left, right| left.0.cmp(right.0));
            let entry_count = entries.len();
            out.push_str("{\n");
            for (index, (key, item)) in entries.into_iter().enumerate() {
                out.push_str(&"  ".repeat(depth + 1));
                push_json_string(out, key);
                out.push_str(": ");
                push_pretty(out, item, depth + 1);
                if index + 1 < entry_count {
                    out.push(',');
                }
                out.push('\n');
            }
            out.push_str(&"  ".repeat(depth));
            out.push('}');
        }
    }
}

/// Pretty-print JSON with two-space indent, sorted keys, and unescaped
/// non-ASCII characters.
fn pretty_json_sorted(value: &Value) -> String {
    let mut out = String::new();
    push_pretty(&mut out, value, 0);
    out
}

static TEMP_SEQ: AtomicU64 = AtomicU64::new(0);

fn random_hex8() -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos() as u64)
        .unwrap_or(0);
    let seq = TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let mixed =
        nanos ^ (u64::from(std::process::id()) << 32) ^ seq.wrapping_mul(0x9e37_79b9_7f4a_7c15);
    format!("{:08x}", (mixed & 0xffff_ffff) as u32)
}

fn write_state(reports_dir: &Path, task_id: &str, state: &PrLinkState) -> io::Result<PathBuf> {
    let path = sidecar_path(reports_dir, task_id);
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent)?;
    }
    let mut payload = Map::new();
    payload.insert("version".to_string(), Value::from(1));
    payload.insert("task_id".to_string(), Value::String(task_id.to_string()));
    payload.insert("links".to_string(), Value::Array(state.links.clone()));
    payload.insert(
        "last_checked_at".to_string(),
        state
            .last_checked_at
            .clone()
            .map(Value::String)
            .unwrap_or(Value::Null),
    );
    payload.insert(
        "last_error".to_string(),
        state
            .last_error
            .clone()
            .map(Value::String)
            .unwrap_or(Value::Null),
    );
    payload.insert(
        "updated_at".to_string(),
        Value::String(iso_from_epoch(now_epoch_seconds())),
    );
    let mut rendered = pretty_json_sorted(&Value::Object(payload));
    rendered.push('\n');

    let name = path
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_else(|| format!("{task_id}.prs.json"));
    let mut temp_path = PathBuf::new();
    let mut opened = None;
    for _ in 0..100 {
        let candidate = path.with_file_name(format!(".{name}.{}.tmp", random_hex8()));
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&candidate)
        {
            Ok(file) => {
                temp_path = candidate;
                opened = Some(file);
                break;
            }
            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err),
        }
    }
    let Some(mut file) = opened else {
        return Err(io::Error::other("could not create a PR link temp file"));
    };
    let written = (|| -> io::Result<()> {
        file.write_all(rendered.as_bytes())?;
        file.flush()?;
        file.sync_all()?;
        Ok(())
    })();
    drop(file);
    if let Err(err) = written.and_then(|()| fs::rename(&temp_path, &path)) {
        let _ = fs::remove_file(&temp_path);
        return Err(err);
    }
    let _ = fs::set_permissions(&path, fs::Permissions::from_mode(0o600));
    Ok(path)
}

/// Persist `links` (merged with what is already stored) atomically at mode 0600.
pub fn save_pr_links(reports_dir: &Path, task_id: &str, links: &[Value]) -> io::Result<PathBuf> {
    let mut state = load_pr_link_state(reports_dir, task_id);
    state.links = merge_links(&[&state.links, links]);
    write_state(reports_dir, task_id, &state)
}

/// Persist links plus reconcile-throttle metadata.
pub fn save_pr_link_state(
    reports_dir: &Path,
    task_id: &str,
    links: &[Value],
    last_checked_at: Option<&str>,
    last_error: Option<&str>,
) -> io::Result<PathBuf> {
    let mut state = load_pr_link_state(reports_dir, task_id);
    state.links = merge_links(&[&state.links, links]);
    if let Some(checked_at) = last_checked_at {
        state.last_checked_at = Some(checked_at.to_string());
    }
    state.last_error = last_error.map(str::to_string);
    write_state(reports_dir, task_id, &state)
}

// ---------------------------------------------------------------------------
// Secret redaction / GitHub CLI environment
// ---------------------------------------------------------------------------

/// Token values inherited from `env` that are long enough to redact.
pub fn secret_values(env: Option<&HashMap<String, String>>) -> Vec<String> {
    let mut values = Vec::new();
    let Some(env) = env else {
        return values;
    };
    for key in TOKEN_KEYS {
        if let Some(value) = env.get(key)
            && value.chars().count() >= 8
        {
            values.push(value.clone());
        }
    }
    values
}

fn secret_pattern_lengths(text: &str, start: usize) -> Option<usize> {
    let rest = &text[start..];
    let bytes = rest.as_bytes();
    // github_pat_[A-Za-z0-9_]{20,}
    let pat_prefix = b"github_pat_";
    if bytes.len() >= pat_prefix.len() && bytes[..pat_prefix.len()].eq_ignore_ascii_case(pat_prefix)
    {
        let mut end = pat_prefix.len();
        while end < bytes.len() && (bytes[end].is_ascii_alphanumeric() || bytes[end] == b'_') {
            end += 1;
        }
        if end - pat_prefix.len() >= 20 {
            return Some(end);
        }
    }
    // gh[pousr]_[A-Za-z0-9]{20,}
    if bytes.len() >= 4
        && bytes[0] == b'g'
        && bytes[1] == b'h'
        && matches!(bytes[2], b'p' | b'o' | b'u' | b's' | b'r')
        && bytes[3] == b'_'
    {
        let mut end = 4;
        while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
            end += 1;
        }
        if end - 4 >= 20 {
            return Some(end);
        }
    }
    None
}

/// Redact GitHub token shapes and `env` token values, strip and cap at 300 chars.
pub fn redact(text: &str, env: Option<&HashMap<String, String>>) -> String {
    let mut out = String::with_capacity(text.len());
    let mut index = 0usize;
    while index < text.len() {
        if let Some(len) = secret_pattern_lengths(text, index) {
            out.push_str("***");
            index += len;
        } else {
            let Some(ch) = text[index..].chars().next() else {
                break;
            };
            out.push(ch);
            index += ch.len_utf8();
        }
    }
    for secret in secret_values(env) {
        out = out.replace(&secret, "***");
    }
    strip_text(&out).chars().take(300).collect()
}

/// Process environment for `gh`/`git` calls: inherited env plus non-empty token
/// keys and `GH_HOST` from `env`.
pub fn gh_env(env: Option<&HashMap<String, String>>) -> HashMap<String, String> {
    let mut proc_env: HashMap<String, String> = std::env::vars().collect();
    if let Some(env) = env {
        for key in TOKEN_KEYS.into_iter().chain(["GH_HOST"]) {
            if let Some(value) = env.get(key)
                && !value.is_empty()
            {
                proc_env.insert(key.to_string(), value.clone());
            }
        }
    }
    proc_env
}

// ---------------------------------------------------------------------------
// Process execution
// ---------------------------------------------------------------------------

enum RunError {
    NotFound,
    Timeout,
    Os(String),
}

struct RunOutput {
    returncode: i32,
    stdout: String,
    stderr: String,
}

fn run_command(
    cmd: &[String],
    cwd: &Path,
    env: Option<&HashMap<String, String>>,
    timeout: Duration,
) -> Result<RunOutput, RunError> {
    let Some((program, args)) = cmd.split_first() else {
        return Err(RunError::Os("OSError: empty command".to_string()));
    };
    let mut command = Command::new(program);
    command
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .env_clear()
        .envs(gh_env(env));
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(err) => {
            return Err(match err.kind() {
                io::ErrorKind::NotFound => RunError::NotFound,
                io::ErrorKind::PermissionDenied => RunError::Os(format!("PermissionError: {err}")),
                _ => RunError::Os(format!("OSError: {err}")),
            });
        }
    };
    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();
    let stdout_reader = thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = stdout_pipe {
            let _ = pipe.read_to_end(&mut bytes);
        }
        bytes
    });
    let stderr_reader = thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = stderr_pipe {
            let _ = pipe.read_to_end(&mut bytes);
        }
        bytes
    });
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let stdout = stdout_reader.join().unwrap_or_default();
                let stderr = stderr_reader.join().unwrap_or_default();
                let returncode = status
                    .code()
                    .unwrap_or_else(|| -status.signal().unwrap_or(1));
                return Ok(RunOutput {
                    returncode,
                    stdout: String::from_utf8_lossy(&stdout).into_owned(),
                    stderr: String::from_utf8_lossy(&stderr).into_owned(),
                });
            }
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(RunError::Timeout);
            }
            Ok(None) => thread::sleep(Duration::from_millis(5)),
            Err(err) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(RunError::Os(format!("OSError: {err}")));
            }
        }
    }
}

fn cmd(args: &[&str]) -> Vec<String> {
    args.iter().map(|arg| (*arg).to_string()).collect()
}

// ---------------------------------------------------------------------------
// Repo detection / git helpers
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RepoInfo {
    pub host: String,
    pub owner: String,
    pub repo: String,
    pub slug: String,
}

fn parse_scp_remote(raw: &str) -> Option<(String, String)> {
    let colon = raw.find(':')?;
    let prefix = &raw[..colon];
    if prefix.is_empty() || prefix.chars().any(is_space) {
        return None;
    }
    let at = prefix.find('@')?;
    let local = &prefix[..at];
    let host = &prefix[at + 1..];
    if local.is_empty()
        || local.contains('/')
        || local.contains('@')
        || local.chars().any(is_space)
        || host.is_empty()
        || host.chars().any(is_space)
    {
        return None;
    }
    Some((host.to_string(), raw[colon + 1..].to_string()))
}

/// Parse an ssh/https git remote URL into `{host, owner, repo, slug}`.
pub fn parse_remote_url(remote: &str) -> Option<RepoInfo> {
    let raw = strip_text(remote);
    if raw.is_empty() {
        return None;
    }
    let (host, path) = if raw.contains("://") {
        let (_, netloc, path) = split_url(raw);
        let host = netloc
            .rsplit_once('@')
            .map(|(_, host)| host)
            .unwrap_or(netloc.as_str())
            .to_string();
        (host, path)
    } else if let Some((host, path)) = parse_scp_remote(raw) {
        (host, path)
    } else {
        return None;
    };
    let segments: Vec<&str> = path
        .trim_matches('/')
        .split('/')
        .filter(|segment| !segment.is_empty())
        .collect();
    if segments.len() < 2 {
        return None;
    }
    let mut repo = segments[segments.len() - 1].to_string();
    if let Some(stripped) = repo.strip_suffix(".git") {
        repo = stripped.to_string();
    }
    let owner = segments[segments.len() - 2].to_string();
    if host.is_empty() || owner.is_empty() || repo.is_empty() {
        return None;
    }
    let host = host.to_lowercase();
    Some(RepoInfo {
        host,
        owner: owner.clone(),
        repo: repo.clone(),
        slug: format!("{owner}/{repo}"),
    })
}

/// `gh --repo` argument: host-qualified for non-github.com hosts.
pub fn repo_arg(info: &RepoInfo) -> String {
    let host = info.host.to_lowercase();
    if !host.is_empty() && host != "github.com" && host != "www.github.com" {
        format!("{host}/{}", info.slug)
    } else {
        info.slug.clone()
    }
}

fn git_stdout(
    args: &[String],
    cwd: &Path,
    env: Option<&HashMap<String, String>>,
) -> Option<String> {
    let output = run_command(args, cwd, env, Duration::from_secs(GH_TIMEOUT_SECONDS)).ok()?;
    if output.returncode == 0 {
        Some(output.stdout)
    } else {
        None
    }
}

/// Return `{host, owner, repo, slug}` for the repo at `cwd` (origin first).
pub fn detect_repo_slug(cwd: &Path, env: Option<&HashMap<String, String>>) -> Option<RepoInfo> {
    let cwd_str = cwd.to_string_lossy().into_owned();
    if let Some(stdout) = git_stdout(
        &cmd(&[
            "git",
            "-C",
            &cwd_str,
            "config",
            "--get",
            "remote.origin.url",
        ]),
        cwd,
        env,
    ) {
        let trimmed = strip_text(&stdout);
        if !trimmed.is_empty()
            && let Some(parsed) = parse_remote_url(trimmed)
        {
            return Some(parsed);
        }
    }
    if let Some(stdout) = git_stdout(
        &cmd(&[
            "gh",
            "repo",
            "view",
            "--json",
            "nameWithOwner",
            "--jq",
            ".nameWithOwner",
        ]),
        cwd,
        env,
    ) {
        let trimmed = strip_text(&stdout);
        if !trimmed.is_empty()
            && let Some((owner, repo)) = trimmed.split_once('/')
            && !owner.is_empty()
            && !repo.is_empty()
        {
            return Some(RepoInfo {
                host: "github.com".to_string(),
                owner: owner.to_string(),
                repo: repo.to_string(),
                slug: trimmed.to_string(),
            });
        }
    }
    None
}

/// Map remote name -> parsed repo info (best effort, first line wins).
pub fn remotes(cwd: &Path, env: Option<&HashMap<String, String>>) -> HashMap<String, RepoInfo> {
    let mut out = HashMap::new();
    let cwd_str = cwd.to_string_lossy().into_owned();
    let Some(stdout) = git_stdout(&cmd(&["git", "-C", &cwd_str, "remote", "-v"]), cwd, env) else {
        return out;
    };
    for line in stdout.lines() {
        let fields: Vec<&str> = line.split_whitespace().collect();
        if fields.len() < 2 {
            continue;
        }
        let name = fields[0];
        let url = fields[1];
        if out.contains_key(name) {
            continue;
        }
        if let Some(parsed) = parse_remote_url(url) {
            out.insert(name.to_string(), parsed);
        }
    }
    out
}

/// Current git branch, or `None` for detached HEAD / outside a repo.
pub fn current_branch(cwd: &Path, env: Option<&HashMap<String, String>>) -> Option<String> {
    let cwd_str = cwd.to_string_lossy().into_owned();
    let stdout = git_stdout(
        &cmd(&["git", "-C", &cwd_str, "rev-parse", "--abbrev-ref", "HEAD"]),
        cwd,
        env,
    )?;
    let branch = strip_text(&stdout);
    if branch.is_empty() || branch == "HEAD" {
        None
    } else {
        Some(branch.to_string())
    }
}

fn dedupe(values: impl IntoIterator<Item = String>) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for value in values {
        let stripped = strip_text(&value);
        if !stripped.is_empty() && stripped != "HEAD" && seen.insert(stripped.to_string()) {
            out.push(stripped.to_string());
        }
    }
    out
}

/// Local branches that may carry this task's PR (worktree marker + legacy refs).
pub fn expected_task_branches(
    cwd: &Path,
    task_id: &str,
    env: Option<&HashMap<String, String>>,
) -> Vec<String> {
    let marker = if task_id.is_empty() {
        String::new()
    } else {
        format!("-task-{task_id}-")
    };
    let short: String = {
        let chars: Vec<char> = task_id.chars().collect();
        if chars.len() > 6 {
            chars[chars.len() - 6..].iter().collect()
        } else {
            task_id.to_string()
        }
    };
    let legacy_prefix = if short.is_empty() {
        String::new()
    } else {
        format!("kanban/{short}")
    };
    let cwd_str = cwd.to_string_lossy().into_owned();
    let mut branches = Vec::new();
    if !marker.is_empty()
        && let Some(stdout) = git_stdout(
            &cmd(&["git", "-C", &cwd_str, "worktree", "list", "--porcelain"]),
            cwd,
            env,
        )
    {
        let mut worktree_path = String::new();
        for line in stdout.lines() {
            if let Some(path) = line.strip_prefix("worktree ") {
                worktree_path = path.to_string();
            } else if let Some(reference) = line.strip_prefix("branch ") {
                let reference = strip_text(reference);
                let name = reference.strip_prefix("refs/heads/").unwrap_or(reference);
                if !name.is_empty() && name != "HEAD" && worktree_path.contains(&marker) {
                    branches.push(name.to_string());
                }
                worktree_path.clear();
            } else if strip_text(line).is_empty() {
                worktree_path.clear();
            }
        }
    }
    if !legacy_prefix.is_empty()
        && let Some(stdout) = git_stdout(
            &cmd(&[
                "git",
                "-C",
                &cwd_str,
                "for-each-ref",
                "--format=%(refname:short)",
                "refs/heads/",
            ]),
            cwd,
            env,
        )
    {
        for line in stdout.lines() {
            let name = strip_text(line);
            if !name.is_empty() && name.starts_with(&legacy_prefix) {
                branches.push(name.to_string());
            }
        }
    }
    dedupe(branches)
}

// ---------------------------------------------------------------------------
// `gh pr list` queries
// ---------------------------------------------------------------------------

/// Parse `gh pr list --json` output, tolerating plain URL lines.
pub fn parse_gh_rows(stdout: &str, fallback_branch: &str) -> (Vec<Value>, Option<String>) {
    let text = strip_text(stdout);
    if text.is_empty() {
        return (Vec::new(), None);
    }
    let parsed = match serde_json::from_str::<Value>(text) {
        Ok(value) => value,
        Err(_) => {
            let urls = find_pr_urls(text);
            let rows: Vec<Value> = urls
                .into_iter()
                .map(|url| {
                    let mut row = Map::new();
                    row.insert("url".to_string(), Value::String(url));
                    row.insert(
                        "headRefName".to_string(),
                        Value::String(fallback_branch.to_string()),
                    );
                    row.insert("state".to_string(), Value::String(String::new()));
                    Value::Object(row)
                })
                .collect();
            let error = if rows.is_empty() {
                Some("unparseable JSON from gh pr list".to_string())
            } else {
                None
            };
            return (rows, error);
        }
    };
    match parsed {
        Value::Object(_) => (vec![parsed], None),
        Value::Array(items) => (items, None),
        _ => (
            Vec::new(),
            Some("unexpected JSON from gh pr list".to_string()),
        ),
    }
}

fn rows_to_links(
    rows: &[Value],
    repo: &str,
    fallback_branch: &str,
    source: &str,
    first_seen_at: Option<f64>,
    announced: bool,
) -> Vec<Value> {
    let mut links = Vec::new();
    for row in rows {
        let Some(map) = row.as_object() else {
            continue;
        };
        let raw_url = text_or_empty(map.get("url"));
        let Some(url) = normalize_pr_url(&raw_url) else {
            continue;
        };
        let branch = match map.get("headRefName") {
            Some(item) if is_truthy(item) => text_value(item),
            _ => {
                if !fallback_branch.is_empty() {
                    fallback_branch.to_string()
                } else {
                    String::new()
                }
            }
        };
        let state = match map.get("state") {
            Some(item) if is_truthy(item) => lowercase(&text_value(item)),
            _ => String::new(),
        };
        links.push(new_link(
            &url,
            repo,
            &branch,
            &state,
            source,
            first_seen_at,
            announced,
        ));
    }
    merge_links(&[&links])
}

/// Run `gh pr list` for one branch (retries once), returning actionable errors.
pub fn query_prs(
    cwd: &Path,
    branch: &str,
    repo_info: &RepoInfo,
    head: Option<&str>,
    limit: i64,
    env: Option<&HashMap<String, String>>,
) -> (Vec<Value>, Vec<String>) {
    let branch = strip_text(branch);
    if branch.is_empty() || branch == "HEAD" {
        return (Vec::new(), Vec::new());
    }
    let head = head.filter(|value| !value.is_empty()).unwrap_or(branch);
    let head = strip_text(head);
    let repo_arg = repo_arg(repo_info);
    let command = cmd(&[
        "gh",
        "pr",
        "list",
        "--repo",
        &repo_arg,
        "--head",
        head,
        "--state",
        "all",
        "--json",
        "url,headRefName,state,createdAt",
        "--limit",
        &limit.to_string(),
    ]);
    let mut last_error = String::new();
    for attempt in 0..2 {
        match run_command(&command, cwd, env, Duration::from_secs(GH_TIMEOUT_SECONDS)) {
            Err(RunError::NotFound) => {
                return (
                    Vec::new(),
                    vec!["gh CLI not found; install `gh` to sync pull requests".to_string()],
                );
            }
            Err(RunError::Timeout) => {
                last_error = format!("timed out after {GH_TIMEOUT_SECONDS}s");
            }
            Err(RunError::Os(message)) => {
                last_error = message;
            }
            Ok(output) => {
                if output.returncode == 0 {
                    let (rows, parse_error) = parse_gh_rows(&output.stdout, branch);
                    if let Some(parse_error) = parse_error {
                        return (
                            Vec::new(),
                            vec![format!(
                                "gh pr list {repo_arg} --head {head}: {parse_error}"
                            )],
                        );
                    }
                    return (rows, Vec::new());
                }
                let detail_source = if !output.stderr.is_empty() {
                    &output.stderr
                } else {
                    &output.stdout
                };
                let detail = redact(detail_source, env);
                last_error = format!("exit {}", output.returncode);
                if !detail.is_empty() {
                    last_error.push_str(": ");
                    last_error.push_str(&detail);
                }
            }
        }
        if attempt == 0 {
            thread::sleep(Duration::from_secs_f64(RETRY_DELAY_SECONDS));
        }
    }
    (
        Vec::new(),
        vec![format!(
            "gh pr list {repo_arg} --head {head} failed ({last_error})"
        )],
    )
}

fn parse_repo_arg(repo: &str) -> RepoInfo {
    let slug = strip_text(repo).trim_matches('/');
    let segments: Vec<&str> = slug.split('/').collect();
    let len = segments.len();
    let host = if len >= 3 { segments[0] } else { "github.com" };
    let owner = if len >= 2 { segments[len - 2] } else { "" };
    let name = segments.last().copied().unwrap_or("");
    RepoInfo {
        host: host.to_string(),
        owner: owner.to_string(),
        repo: name.to_string(),
        slug: if len >= 2 {
            format!("{owner}/{name}")
        } else {
            name.to_string()
        },
    }
}

/// Return `(links, errors)` for `branch` using `gh pr list`.
pub fn list_branch_prs(
    cwd: &Path,
    branch: &str,
    repo: Option<&str>,
    limit: i64,
    env: Option<&HashMap<String, String>>,
) -> (Vec<Value>, Vec<String>) {
    if branch.is_empty() || branch == "HEAD" {
        return (Vec::new(), Vec::new());
    }
    let repo_info = match repo {
        Some(repo) if !repo.is_empty() => parse_repo_arg(repo),
        _ => match detect_repo_slug(cwd, env) {
            Some(info) => info,
            None => {
                return (
                    Vec::new(),
                    vec![format!(
                        "{}: could not detect a GitHub repo (no usable origin remote)",
                        cwd.display()
                    )],
                );
            }
        },
    };
    let (rows, errors) = query_prs(cwd, branch, &repo_info, None, limit, env);
    let links = rows_to_links(&rows, &repo_info.slug, branch, "gh", None, false);
    (links, errors)
}

// ---------------------------------------------------------------------------
// Discovery during a run
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PrRepoEntry {
    pub worktree: Option<PathBuf>,
    pub repo_path: Option<PathBuf>,
    pub branch: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct PrRepoCtx {
    pub branch: Option<String>,
    pub repo_path: Option<PathBuf>,
    pub repos: Vec<PrRepoEntry>,
}

impl PrRepoCtx {
    /// Build from a workspace `repo_ctx` mapping (`branch`, `repo_path`, `repos`).
    pub fn from_json(value: &Value) -> Option<Self> {
        let map = value.as_object()?;
        let string_opt = |item: Option<&Value>| -> Option<String> {
            match item {
                Some(value) if is_truthy(value) => Some(text_value(value)),
                _ => None,
            }
        };
        let branch = string_opt(map.get("branch"));
        let repo_path = string_opt(map.get("repo_path")).map(PathBuf::from);
        let mut repos = Vec::new();
        if let Some(items) = map.get("repos").and_then(Value::as_array) {
            for item in items {
                if let Some(entry) = item.as_object() {
                    repos.push(PrRepoEntry {
                        worktree: string_opt(entry.get("worktree")).map(PathBuf::from),
                        repo_path: string_opt(entry.get("repo_path")).map(PathBuf::from),
                        branch: string_opt(entry.get("branch")),
                    });
                }
            }
        }
        Some(PrRepoCtx {
            branch,
            repo_path,
            repos,
        })
    }
}

/// Build `(path, candidate-branches)` pairs from repo ctx + live git state.
pub fn workspace_targets(
    repo_ctx: Option<&PrRepoCtx>,
    cwd: Option<&Path>,
    task_id: &str,
    env: Option<&HashMap<String, String>>,
) -> Vec<(PathBuf, Vec<String>)> {
    let mut entries: Vec<(PathBuf, Option<String>)> = Vec::new();
    if let Some(ctx) = repo_ctx {
        if !ctx.repos.is_empty() {
            for entry in &ctx.repos {
                let raw_path = entry
                    .worktree
                    .as_ref()
                    .filter(|path| !path.as_os_str().is_empty())
                    .or_else(|| {
                        entry
                            .repo_path
                            .as_ref()
                            .filter(|path| !path.as_os_str().is_empty())
                    });
                if let Some(path) = raw_path {
                    entries.push((path.clone(), entry.branch.clone()));
                }
            }
        } else {
            let path = cwd
                .map(Path::to_path_buf)
                .or_else(|| {
                    ctx.repo_path
                        .as_ref()
                        .filter(|path| !path.as_os_str().is_empty())
                        .cloned()
                })
                .unwrap_or_else(|| PathBuf::from("."));
            entries.push((path, ctx.branch.clone()));
        }
    }
    if entries.is_empty()
        && let Some(cwd) = cwd
    {
        entries.push((cwd.to_path_buf(), None));
    }
    if let Some(cwd) = cwd
        && cwd.is_dir()
        && !cwd.join(".git").exists()
    {
        let mut subs = Vec::new();
        if let Ok(read_dir) = fs::read_dir(cwd) {
            for entry in read_dir.flatten() {
                let sub = entry.path();
                if sub.is_dir() && sub.join(".git").exists() {
                    subs.push(sub);
                }
            }
        }
        subs.sort_by(|left, right| left.as_os_str().cmp(right.as_os_str()));
        for sub in subs {
            entries.push((sub, None));
        }
    }

    let mut targets = Vec::new();
    for (path, ctx_branch) in entries {
        if !path.is_dir() {
            continue;
        }
        let mut candidates = vec![current_branch(&path, env).unwrap_or_default()];
        if let Some(branch) = ctx_branch.as_deref()
            && !branch.is_empty()
        {
            candidates.push(branch.to_string());
        }
        candidates.extend(expected_task_branches(&path, task_id, env));
        let branches: Vec<String> = dedupe(candidates)
            .into_iter()
            .filter(|branch| !is_protected_head(branch))
            .collect();
        if !branches.is_empty() {
            targets.push((path, branches));
        }
    }
    targets
}

/// Return `(repo_info, branch, head-spec)` rows, including fork/upstream heads.
pub fn candidate_queries(
    path: &Path,
    branches: &[String],
    env: Option<&HashMap<String, String>>,
) -> Vec<(RepoInfo, String, String)> {
    let Some(primary) = detect_repo_slug(path, env) else {
        return Vec::new();
    };
    let remotes = remotes(path, env);
    let upstream = remotes.get("upstream").cloned();
    let fork_owners: BTreeSet<String> = remotes
        .iter()
        .filter(|(name, info)| {
            name.as_str() != "upstream" && !info.owner.is_empty() && info.owner != primary.owner
        })
        .map(|(_, info)| info.owner.clone())
        .collect();
    let mut queries: Vec<(RepoInfo, String, String)> = Vec::new();
    let mut seen: std::collections::HashSet<(String, String, String)> =
        std::collections::HashSet::new();
    let add = |queries: &mut Vec<(RepoInfo, String, String)>,
               seen: &mut std::collections::HashSet<(String, String, String)>,
               info: &RepoInfo,
               branch: &str,
               head: String| {
        let key = (repo_arg(info), branch.to_string(), head.clone());
        if seen.insert(key) {
            queries.push((info.clone(), branch.to_string(), head));
        }
    };
    for branch in branches {
        add(&mut queries, &mut seen, &primary, branch, branch.clone());
        for owner in &fork_owners {
            add(
                &mut queries,
                &mut seen,
                &primary,
                branch,
                format!("{owner}:{branch}"),
            );
        }
        if let Some(upstream) = &upstream
            && !upstream.slug.is_empty()
            && upstream.slug != primary.slug
        {
            add(
                &mut queries,
                &mut seen,
                upstream,
                branch,
                format!("{}:{branch}", primary.owner),
            );
            add(&mut queries, &mut seen, upstream, branch, branch.clone());
        }
    }
    queries
}

/// Discover PR links from `reply` and candidate branches.
pub fn collect_pr_links(
    task_id: &str,
    repo_ctx: Option<&PrRepoCtx>,
    cwd: Option<&Path>,
    reply: &str,
    started_at: Option<f64>,
    env: Option<&HashMap<String, String>>,
) -> (Vec<Value>, Vec<String>) {
    let mut links: Vec<Value> = Vec::new();
    let mut errors: Vec<String> = Vec::new();
    for url in find_pr_urls(reply) {
        links.push(new_link(
            &url,
            &pr_repo(&url),
            "",
            "",
            "reply",
            started_at,
            false,
        ));
    }
    let targets = workspace_targets(repo_ctx, cwd, task_id, env);
    if targets.is_empty() {
        errors.push("no workspace/branch available to query for pull requests".to_string());
    }
    for (path, branches) in targets {
        let queries = candidate_queries(&path, &branches, env);
        if queries.is_empty() {
            errors.push(format!(
                "{}: could not detect a GitHub repo (no usable origin remote)",
                path.display()
            ));
            continue;
        }
        for (repo_info, branch, head) in queries {
            let (rows, query_errors) =
                query_prs(&path, &branch, &repo_info, Some(&head), GH_LIMIT, env);
            errors.extend(query_errors);
            links.extend(rows_to_links(
                &rows,
                &repo_info.slug,
                &branch,
                "gh",
                started_at,
                false,
            ));
        }
    }
    (merge_links(&[&links]), errors)
}

// ---------------------------------------------------------------------------
// Late / manual PR reconciliation
// ---------------------------------------------------------------------------

/// Find the task directory under `tasks_root` by trying the name patterns in
/// order.
pub fn infer_cwd(tasks_root: &Path, task_id: &str) -> Option<PathBuf> {
    let patterns = [
        format!("*task-{task_id}-*"),
        format!("*task-{task_id}"),
        format!("task-{task_id}*"),
    ];
    let names: Vec<String> = fs::read_dir(tasks_root)
        .ok()?
        .flatten()
        .filter_map(|entry| entry.file_name().into_string().ok())
        .collect();
    for pattern in patterns {
        let mut candidates: Vec<PathBuf> = names
            .iter()
            .filter(|name| match pattern.as_str() {
                value if value.starts_with('*') && value.ends_with('*') => {
                    let needle = &value[1..value.len() - 1];
                    name.contains(needle)
                }
                value if value.starts_with('*') => {
                    let needle = &value[1..];
                    name.ends_with(needle)
                }
                value if value.ends_with('*') => {
                    let needle = &value[..value.len() - 1];
                    name.starts_with(needle)
                }
                value => name.as_str() == value,
            })
            .map(|name| tasks_root.join(name))
            .filter(|path| path.is_dir())
            .collect();
        candidates.sort_by(|left, right| left.as_os_str().cmp(right.as_os_str()));
        if let Some(found) = candidates.into_iter().next() {
            return Some(found);
        }
    }
    None
}

fn default_pr_sync_interval_from(raw: Option<&str>) -> i64 {
    match raw {
        Some(text) => strip_text(text)
            .parse::<i64>()
            .unwrap_or(DEFAULT_PR_SYNC_INTERVAL),
        None => DEFAULT_PR_SYNC_INTERVAL,
    }
}

/// `BELPHEGOR_PR_SYNC_INTERVAL` from an env map (fallback process env, then 900).
pub fn pr_sync_interval(env: Option<&HashMap<String, String>>) -> i64 {
    if let Some(env) = env
        && let Some(raw) = env.get("BELPHEGOR_PR_SYNC_INTERVAL")
    {
        return default_pr_sync_interval_from(Some(raw));
    }
    default_pr_sync_interval_from(std::env::var("BELPHEGOR_PR_SYNC_INTERVAL").ok().as_deref())
}

fn backlog_bucket(env: Option<&HashMap<String, String>>) -> String {
    let raw = env
        .and_then(|map| map.get("BELPHEGOR_BACKLOG_BUCKET"))
        .cloned()
        .or_else(|| std::env::var("BELPHEGOR_BACKLOG_BUCKET").ok())
        .unwrap_or_else(|| "backlog".to_string());
    lowercase(strip_text(&raw))
}

/// Return `true` when the task's PR links are due for a reconcile check.
pub fn should_sync(
    task_id: &str,
    reports_dir: &Path,
    now: Option<f64>,
    interval: Option<i64>,
    state: Option<&PrLinkState>,
) -> bool {
    let interval = interval.unwrap_or_else(|| pr_sync_interval(None));
    let loaded;
    let state = match state {
        Some(state) => state,
        None => {
            loaded = load_pr_link_state(reports_dir, task_id);
            &loaded
        }
    };
    let Some(last) = state.last_checked_at.as_deref().and_then(parse_iso) else {
        return true;
    };
    let current = now.unwrap_or_else(now_epoch_seconds);
    current - last >= interval as f64
}

/// Pick up late/manual PRs for `task_id` and persist them; never raises.
#[allow(clippy::too_many_arguments)]
pub fn sync_pr_links(
    task_id: &str,
    reports_dir: &Path,
    tasks_root: Option<&Path>,
    repo_ctx: Option<&PrRepoCtx>,
    cwd: Option<&Path>,
    force: bool,
    env: Option<&HashMap<String, String>>,
    now: Option<f64>,
    interval: Option<i64>,
) -> Vec<Value> {
    let interval = interval.unwrap_or_else(|| pr_sync_interval(env));
    let state = load_pr_link_state(reports_dir, task_id);
    if !force && !should_sync(task_id, reports_dir, now, Some(interval), Some(&state)) {
        return state.links;
    }
    let current = now.unwrap_or_else(now_epoch_seconds);
    let cwd_path = match cwd {
        Some(path) => Some(path.to_path_buf()),
        None => tasks_root.and_then(|root| infer_cwd(root, task_id)),
    };
    let links: Vec<Value>;
    let errors: Vec<String>;
    match cwd_path {
        None => {
            links = Vec::new();
            errors = vec!["no task workspace found for PR sync".to_string()];
        }
        Some(path) => {
            let (found, collected_errors) =
                collect_pr_links(task_id, repo_ctx, Some(&path), "", Some(current), env);
            links = found;
            errors = collected_errors;
        }
    }
    let merged = merge_links(&[&state.links, &links]);
    let checked_at = iso_from_epoch(current);
    let last_error = if errors.is_empty() {
        None
    } else {
        Some(errors.join("; "))
    };
    if let Err(err) = save_pr_link_state(
        reports_dir,
        task_id,
        &merged,
        Some(&checked_at),
        last_error.as_deref(),
    ) {
        tracing::warn!(task_id, %err, "saving PR link sync state failed");
    }
    merged
}

/// One task row for `sync_stale_pr_links`.
#[derive(Debug, Clone, Default)]
pub struct StalePrTask {
    pub id: String,
    pub done: bool,
    pub bucket: Option<String>,
    pub cwd: Option<PathBuf>,
    pub repo_ctx: Option<PrRepoCtx>,
}

/// Reconcile helper: sync PR links for active, due tasks; never raises.
pub fn sync_stale_pr_links(
    tasks: &[StalePrTask],
    reports_dir: &Path,
    tasks_root: Option<&Path>,
    env: Option<&HashMap<String, String>>,
    now: Option<f64>,
    interval: Option<i64>,
    force: bool,
) -> BTreeMap<String, Vec<Value>> {
    let interval = interval.unwrap_or_else(|| pr_sync_interval(env));
    let skip_backlog = backlog_bucket(env);
    let mut results = BTreeMap::new();
    for task in tasks {
        if task.id.is_empty() || task.done {
            continue;
        }
        if !force && !should_sync(&task.id, reports_dir, now, Some(interval), None) {
            continue;
        }
        if let Some(bucket) = task.bucket.as_deref() {
            let normalized = lowercase(strip_text(bucket));
            if normalized == "done" || normalized == skip_backlog {
                continue;
            }
        }
        let cwd = match &task.cwd {
            Some(path) => Some(path.clone()),
            None => tasks_root.and_then(|root| infer_cwd(root, &task.id)),
        };
        if cwd.is_none() && task.repo_ctx.is_none() {
            continue;
        }
        let links = sync_pr_links(
            &task.id,
            reports_dir,
            tasks_root,
            task.repo_ctx.as_ref(),
            cwd.as_deref(),
            true,
            env,
            now,
            Some(interval),
        );
        results.insert(task.id.clone(), links);
    }
    results
}
