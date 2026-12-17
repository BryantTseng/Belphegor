//! Live run/subagent activity and transcript readers for the native board.
//!
//! OpenCode sessions and parts come from its persistent SQLite store (opened
//! strictly read-only). Claude uses JSONL transcripts discovered under the
//! logs dir, `~/.claude/projects`, and legacy task state roots. Provider
//! failures degrade to an empty root node/transcript instead of an error.

#![allow(clippy::too_many_arguments, clippy::type_complexity)]

use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags, OptionalExtension, params, params_from_iter};
use serde_json::{Map, Value, json};

use crate::live_transcript::LiveTranscriptStore;
use crate::repository::journal::Journal;

/// Maximum number of nodes returned.
pub const MAX_NODES: usize = 200;
/// Maximum characters stored per entry text.
pub const MAX_ENTRY_TEXT: usize = 8000;
/// Maximum characters stored per entry summary.
pub const MAX_ENTRY_SUMMARY: usize = 240;
/// Default page size for transcript queries.
pub const DEFAULT_LIMIT: i64 = 200;
/// Maximum page size for transcript queries.
pub const MAX_LIMIT: i64 = 500;
/// Overlap in milliseconds for incremental transcript queries.
pub const UPDATE_OVERLAP_MS: i64 = 5000;
/// Slack before a run window start when matching node timestamps.
pub const RUN_START_SLACK: f64 = 5.0;
/// Grace on top of the run timeout before a run is considered stalled.
pub const STALE_GRACE_SECONDS: f64 = 300.0;
/// Default run timeout in seconds.
pub const DEFAULT_RUN_TIMEOUT: f64 = 3600.0;
/// Values above this are treated as epoch milliseconds rather than seconds.
pub const EPOCH_MS_THRESHOLD: f64 = 10_000_000_000.0;

const OC_SESSION_COLUMNS: &str = "id, parent_id, title, agent, model, cost, \
tokens_input, tokens_output, tokens_cache_read, tokens_cache_write, \
time_created, time_updated, time_busy, time_idle, idle_outcome";

const PART_SELECT: &str = "SELECT sp.rowid AS rid, sp.ordinal, sp.type AS ptype, \
sp.data AS pdata, sp.time_created AS ptime, sp.time_updated AS pupdated, \
sm.id AS mid \
FROM session_part sp \
JOIN session_message sm ON sm.id = sp.message_id ";

// ---------------------------------------------------------------------------
// Generic helpers
// ---------------------------------------------------------------------------

fn unix_now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs_f64())
        .unwrap_or(0.0)
}

fn json_number(value: f64) -> Value {
    if value.is_finite() {
        serde_json::Number::from_f64(value)
            .map(Value::Number)
            .unwrap_or(Value::Null)
    } else {
        Value::Null
    }
}

fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64().is_some_and(|n| n != 0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

/// Convert a JSON value to text: strings verbatim, booleans `True`/`False`, null `None`.
fn json_str(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::String(text) => text.clone(),
        Value::Number(number) => number.to_string(),
        Value::Array(_) | Value::Object(_) => json_dumps(value),
    }
}

/// Convert a truthy JSON value to text, or `""` when absent or falsy.
fn json_str_or_empty(value: Option<&Value>) -> String {
    match value {
        Some(item) if truthy(item) => json_str(item),
        _ => String::new(),
    }
}

/// Parse a JSON value as an integer, defaulting to 0 when absent or falsy.
fn json_int(value: Option<&Value>) -> i64 {
    let Some(item) = value else {
        return 0;
    };
    if !truthy(item) {
        return 0;
    }
    match item {
        Value::Bool(_) => 1,
        Value::Number(number) => {
            if let Some(int) = number.as_i64() {
                int
            } else if let Some(int) = number.as_u64() {
                int as i64
            } else if let Some(float) = number.as_f64() {
                if float.is_finite() {
                    float.trunc() as i64
                } else {
                    0
                }
            } else {
                0
            }
        }
        Value::String(text) => text.trim().parse::<i64>().unwrap_or(0),
        _ => 0,
    }
}

fn parse_float(text: &str) -> Option<f64> {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return None;
    }
    match trimmed.to_ascii_lowercase().as_str() {
        "nan" | "+nan" | "-nan" => return Some(f64::NAN),
        "inf" | "+inf" | "infinity" | "+infinity" => return Some(f64::INFINITY),
        "-inf" | "-infinity" => return Some(f64::NEG_INFINITY),
        _ => {}
    }
    trimmed.parse::<f64>().ok()
}

/// Parse a JSON value as a floating-point number, returning `None` when it
/// cannot be converted.
fn json_float(value: Option<&Value>) -> Option<f64> {
    let item = value?;
    match item {
        Value::Null => None,
        Value::Bool(flag) => Some(if *flag { 1.0 } else { 0.0 }),
        Value::Number(number) => number.as_f64(),
        Value::String(text) => parse_float(text),
        _ => None,
    }
}

/// Serialize a JSON value with `", "` and `": "` separators and non-ASCII kept verbatim.
fn json_dumps(value: &Value) -> String {
    match value {
        Value::Null => "null".to_string(),
        Value::Bool(true) => "true".to_string(),
        Value::Bool(false) => "false".to_string(),
        Value::Number(number) => number.to_string(),
        Value::String(text) => serde_json::to_string(text).unwrap_or_else(|_| "\"\"".to_string()),
        Value::Array(items) => {
            let parts: Vec<String> = items.iter().map(json_dumps).collect();
            format!("[{}]", parts.join(", "))
        }
        Value::Object(map) => {
            let parts: Vec<String> = map
                .iter()
                .map(|(key, item)| {
                    format!(
                        "{}: {}",
                        serde_json::to_string(key).unwrap_or_else(|_| "\"\"".to_string()),
                        json_dumps(item)
                    )
                })
                .collect();
            format!("{{{}}}", parts.join(", "))
        }
    }
}

fn clip_str(text: &str, limit: usize) -> String {
    if limit == 0 {
        return String::new();
    }
    let count = text.chars().count();
    if count <= limit {
        return text.to_string();
    }
    let prefix: String = text.chars().take(limit - 1).collect();
    format!("{prefix}…")
}

/// Clip a value's text representation to `limit` characters.
fn clip_value(text: &Value, limit: usize) -> String {
    match text {
        Value::Null => String::new(),
        Value::String(string) => clip_str(string, limit),
        other => clip_str(&json_dumps(other), limit),
    }
}

fn split_lines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0usize;
    let mut chars = text.char_indices().peekable();
    while let Some((index, ch)) = chars.next() {
        let is_break = matches!(
            ch,
            '\n' | '\r'
                | '\u{000b}'
                | '\u{000c}'
                | '\u{001c}'
                | '\u{001d}'
                | '\u{001e}'
                | '\u{0085}'
                | '\u{2028}'
                | '\u{2029}'
        );
        if is_break {
            lines.push(&text[start..index]);
            let mut next_start = index + ch.len_utf8();
            if ch == '\r'
                && let Some(&(next_index, '\n')) = chars.peek()
            {
                chars.next();
                next_start = next_index + 1;
            }
            start = next_start;
        }
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// First non-empty trimmed line, clipped to `limit` characters.
fn first_line(text: &str, limit: usize) -> String {
    for line in split_lines(text) {
        let stripped = line.trim();
        if !stripped.is_empty() {
            return clip_str(stripped, limit);
        }
    }
    String::new()
}

fn tool_result_summary(text: &str, max_len: usize) -> String {
    for line in split_lines(text) {
        let trimmed = line.trim();
        if trimmed.is_empty()
            || trimmed.starts_with("Created At:")
            || trimmed.starts_with("Completed At:")
        {
            continue;
        }
        return first_line(line, max_len);
    }
    first_line(text, max_len)
}

fn civil_from_days(z: i128) -> (i64, i64, i64) {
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
    (year as i64, month as i64, day as i64)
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

fn iso_from_epoch(value: f64) -> Option<String> {
    if !value.is_finite() {
        return None;
    }
    let micros_float = value * 1_000_000.0;
    if !micros_float.is_finite() || !(-6.4e16..=2.54e17).contains(&micros_float) {
        return None;
    }
    let total_micros = micros_float.round_ties_even() as i128;
    let seconds = total_micros.div_euclid(1_000_000);
    let micros = total_micros.rem_euclid(1_000_000);
    let days = seconds.div_euclid(86_400);
    let second_of_day = seconds.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    if !(1..=9999).contains(&year) {
        return None;
    }
    let hour = second_of_day / 3600;
    let minute = (second_of_day % 3600) / 60;
    let second = second_of_day % 60;
    let millis = micros / 1000;
    Some(format!(
        "{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{millis:03}Z"
    ))
}

/// Convert a timestamp JSON value to ISO-8601 text, or null when invalid.
fn iso_value(ts: &Value) -> Value {
    let iso = match ts {
        Value::Null => None,
        Value::Bool(flag) => iso_from_epoch(if *flag { 1.0 } else { 0.0 }),
        Value::Number(number) => number.as_f64().and_then(|raw| {
            let value = if raw > EPOCH_MS_THRESHOLD {
                raw / 1000.0
            } else {
                raw
            };
            iso_from_epoch(value)
        }),
        Value::String(text) => {
            if let Some(parsed) = parse_float(text) {
                let value = if parsed > EPOCH_MS_THRESHOLD {
                    parsed / 1000.0
                } else {
                    parsed
                };
                iso_from_epoch(value)
            } else if !text.trim().is_empty() {
                Some(text.clone())
            } else {
                None
            }
        }
        _ => None,
    };
    iso.map(Value::String).unwrap_or(Value::Null)
}

/// Return a non-empty string timestamp trimmed, otherwise normalize it.
fn iso_from_any(value: &Value) -> Value {
    if let Value::String(text) = value {
        let trimmed = text.trim();
        if !trimmed.is_empty() {
            return Value::String(trimmed.to_string());
        }
    }
    iso_value(value)
}

fn epoch_number(value: f64) -> Option<f64> {
    if !value.is_finite() {
        return None;
    }
    let mut value = value;
    if value.abs() > EPOCH_MS_THRESHOLD {
        value /= 1000.0;
    }
    Some(value)
}

fn parse_digits(bytes: &[u8], start: usize, len: usize) -> Option<i64> {
    if start + len > bytes.len() {
        return None;
    }
    let slice = &bytes[start..start + len];
    if !slice.iter().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    std::str::from_utf8(slice).ok()?.parse::<i64>().ok()
}

fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn days_in_month(year: i64, month: i64) -> i64 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap_year(year) {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

fn epoch_from_iso(text: &str) -> Option<f64> {
    let bytes = text.as_bytes();
    let mut end = bytes.len();
    let mut offset_seconds: i64 = 0;
    if end > 0 && (bytes[end - 1] == b'Z' || bytes[end - 1] == b'z') {
        end -= 1;
    } else if end > 10 {
        let offset_pos = (10..end).find(|index| bytes[*index] == b'+' || bytes[*index] == b'-');
        if let Some(pos) = offset_pos {
            let sign: i64 = if bytes[pos] == b'-' { -1 } else { 1 };
            let offset_text = &text[pos + 1..end];
            let parts: Vec<&str> = offset_text.split(':').collect();
            if parts.is_empty() || parts.len() > 3 {
                return None;
            }
            let parse_part = |part: &str| -> Option<i64> {
                if part.is_empty() || !part.bytes().all(|b| b.is_ascii_digit()) {
                    return None;
                }
                part.parse::<i64>().ok()
            };
            let hours = parse_part(parts[0])?;
            let minutes = if parts.len() >= 2 {
                parse_part(parts[1])?
            } else {
                0
            };
            let seconds = if parts.len() >= 3 {
                parse_part(parts[2])?
            } else {
                0
            };
            if hours > 23 || minutes > 59 || seconds > 59 {
                return None;
            }
            offset_seconds = sign * (hours * 3600 + minutes * 60 + seconds);
            end = pos;
        }
    }
    let body = &text[..end];
    if body.len() < 10 {
        return None;
    }
    let body_bytes = body.as_bytes();
    if body_bytes[4] != b'-' || body_bytes[7] != b'-' {
        return None;
    }
    let year = parse_digits(body_bytes, 0, 4)?;
    let month = parse_digits(body_bytes, 5, 2)?;
    let day = parse_digits(body_bytes, 8, 2)?;
    if !(1..=12).contains(&month) || day < 1 || day > days_in_month(year, month) {
        return None;
    }
    let mut hour = 0i64;
    let mut minute = 0i64;
    let mut second = 0i64;
    let mut micros = 0i64;
    if body.len() > 10 {
        let separator = body_bytes[10];
        if !(separator == b'T' || separator == b't' || separator == b' ') {
            return None;
        }
        let mut time_part = &body[11..];
        if time_part.is_empty() {
            return None;
        }
        if let Some(dot) = time_part.find(['.', ',']) {
            let fraction = &time_part[dot + 1..];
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
            time_part = &time_part[..dot];
        }
        let parts: Vec<&str> = time_part.split(':').collect();
        if parts.len() < 2 || parts.len() > 3 {
            return None;
        }
        let parse_time = |part: &str| -> Option<i64> {
            if part.is_empty() || !part.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            part.parse::<i64>().ok()
        };
        hour = parse_time(parts[0])?;
        minute = parse_time(parts[1])?;
        if parts.len() == 3 {
            second = parse_time(parts[2])?;
        }
        if hour > 23 || minute > 59 || second > 59 {
            return None;
        }
    }
    let days = days_from_civil(year, month, day);
    let epoch = days as f64 * 86_400.0
        + hour as f64 * 3600.0
        + minute as f64 * 60.0
        + second as f64
        + micros as f64 / 1_000_000.0
        - offset_seconds as f64;
    Some(epoch)
}

/// Convert a timestamp JSON value to epoch seconds.
pub fn epoch_value(value: Option<&Value>) -> Option<f64> {
    let value = value?;
    match value {
        Value::Null | Value::Bool(_) => None,
        Value::Number(number) => number.as_f64().and_then(epoch_number),
        Value::String(text) => {
            let trimmed = text.trim();
            if trimmed.is_empty() {
                return None;
            }
            if let Some(parsed) = parse_float(trimmed) {
                return epoch_number(parsed);
            }
            epoch_from_iso(trimmed)
        }
        _ => None,
    }
}

/// Accept a node id only when non-empty and limited to ASCII letters, digits, `.`, `_` and `-`.
pub fn safe_node_id(node_id: Option<&str>) -> Option<String> {
    let value = node_id.unwrap_or("").trim();
    if value.is_empty() {
        return None;
    }
    if value
        .chars()
        .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-'))
    {
        Some(value.to_string())
    } else {
        None
    }
}

/// Normalize an agent name by trimming and lowercasing.
pub fn normalize_agent(agent_name: &str) -> String {
    agent_name.trim().to_lowercase()
}

fn expanduser(raw: &str) -> PathBuf {
    if raw == "~" {
        if let Some(home) = std::env::var_os("HOME") {
            return PathBuf::from(home);
        }
    } else if let Some(rest) = raw.strip_prefix("~/")
        && let Some(home) = std::env::var_os("HOME")
    {
        return PathBuf::from(home).join(rest);
    }
    PathBuf::from(raw)
}

/// Path to the OpenCode SQLite store, overridable with `BELPHEGOR_OPENCODE_DB`.
pub fn opencode_db_path() -> PathBuf {
    let raw = std::env::var("BELPHEGOR_OPENCODE_DB")
        .ok()
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| "~/.local/share/opencode/opencode.db".to_string());
    expanduser(&raw)
}

fn make_entry(
    seq: i64,
    ts: &Value,
    role: &str,
    kind: &str,
    text: &Value,
    tool: Option<String>,
    status: Option<String>,
    summary: Option<String>,
    key: Option<String>,
) -> Value {
    let key = key.unwrap_or_else(|| seq.to_string());
    let clipped_text = clip_value(text, MAX_ENTRY_TEXT);
    let clipped_summary = match summary {
        Some(value) => clip_str(&value, MAX_ENTRY_SUMMARY),
        None => {
            let raw = json_str_or_empty(Some(text));
            let line = first_line(&raw, MAX_ENTRY_SUMMARY);
            clip_str(&line, MAX_ENTRY_SUMMARY)
        }
    };
    json!({
        "seq": seq,
        "key": key,
        "ts": iso_from_any(ts),
        "role": role,
        "kind": kind,
        "tool": tool.map(Value::String).unwrap_or(Value::Null),
        "status": status.map(Value::String).unwrap_or(Value::Null),
        "text": clipped_text,
        "summary": clipped_summary,
        "live": false,
    })
}

fn empty_root(
    _card_id: &str,
    session_id: Option<&str>,
    agent_name: &str,
    available: bool,
    state: &str,
) -> Value {
    let node_id = match session_id {
        Some(session) if !session.is_empty() => session.to_string(),
        _ => "main".to_string(),
    };
    let agent = if agent_name.is_empty() {
        "agent"
    } else {
        agent_name
    };
    json!({
        "id": node_id,
        "parent_id": Value::Null,
        "name": format!("{agent} main session"),
        "kind": "main",
        "role": "main",
        "state": state,
        "model": Value::Null,
        "started_at": Value::Null,
        "ended_at": Value::Null,
        "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
        "cost_usd": Value::Null,
        "has_transcript": false,
        "available": available,
        "run_id": Value::Null,
        "skills_used": [],
    })
}

// ---------------------------------------------------------------------------
// OpenCode (SQLite, read-only)
// ---------------------------------------------------------------------------

fn value_at(row: &rusqlite::Row<'_>, index: usize) -> Value {
    match row.get_ref(index) {
        Ok(ValueRef::Null) => Value::Null,
        Ok(ValueRef::Integer(value)) => Value::from(value),
        Ok(ValueRef::Real(value)) => json_number(value),
        Ok(ValueRef::Text(bytes)) | Ok(ValueRef::Blob(bytes)) => {
            Value::String(String::from_utf8_lossy(bytes).into_owned())
        }
        Err(_) => Value::Null,
    }
}

fn connect_ro(path: &Path) -> Option<Connection> {
    if !path.is_file() {
        return None;
    }
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(path, flags).ok()?;
    let _ = conn.busy_timeout(Duration::from_secs(2));
    let _ = conn.execute_batch("PRAGMA query_only=1;");
    Some(conn)
}

#[derive(Clone, Debug)]
struct OcSessionRow {
    id: String,
    parent_id: Value,
    title: Value,
    agent: Value,
    model: Value,
    cost: Value,
    tokens_input: Value,
    tokens_output: Value,
    tokens_cache_read: Value,
    tokens_cache_write: Value,
    time_created: Value,
    time_busy: Value,
    time_idle: Value,
    idle_outcome: Value,
}

fn map_oc_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<OcSessionRow> {
    Ok(OcSessionRow {
        id: json_str(&value_at(row, 0)),
        parent_id: value_at(row, 1),
        title: value_at(row, 2),
        agent: value_at(row, 3),
        model: value_at(row, 4),
        cost: value_at(row, 5),
        tokens_input: value_at(row, 6),
        tokens_output: value_at(row, 7),
        tokens_cache_read: value_at(row, 8),
        tokens_cache_write: value_at(row, 9),
        time_created: value_at(row, 10),
        time_busy: value_at(row, 12),
        time_idle: value_at(row, 13),
        idle_outcome: value_at(row, 14),
    })
}

fn oc_rows(conn: &Connection, ids: &[String]) -> HashMap<String, OcSessionRow> {
    let mut out = HashMap::new();
    if ids.is_empty() {
        return out;
    }
    for batch in ids.chunks(100) {
        let placeholders = vec!["?"; batch.len()].join(",");
        let sql =
            format!("SELECT {OC_SESSION_COLUMNS} FROM session_v2 WHERE id IN ({placeholders})");
        let mut stmt = match conn.prepare(&sql) {
            Ok(stmt) => stmt,
            Err(_) => continue,
        };
        let rows = match stmt.query_map(
            params_from_iter(batch.iter().map(|id| id.as_str())),
            map_oc_row,
        ) {
            Ok(rows) => rows,
            Err(_) => continue,
        };
        for row in rows.flatten() {
            out.insert(row.id.clone(), row);
        }
    }
    out
}

/// Breadth-first walk of `session_v2.parent_id` starting at `root_id`.
fn oc_descendant_rows(conn: &Connection, root_id: &str) -> Vec<OcSessionRow> {
    let root_key = vec![root_id.to_string()];
    let rows = oc_rows(conn, &root_key);
    let Some(root) = rows.get(root_id).cloned() else {
        return Vec::new();
    };
    let mut ordered = vec![root];
    let mut frontier = vec![root_id.to_string()];
    let mut seen: HashSet<String> = HashSet::from([root_id.to_string()]);
    while !frontier.is_empty() && ordered.len() < MAX_NODES {
        let mut children: Vec<String> = Vec::new();
        for batch in frontier.chunks(100) {
            let placeholders = vec!["?"; batch.len()].join(",");
            let sql = format!("SELECT id FROM session_v2 WHERE parent_id IN ({placeholders})");
            let mut stmt = match conn.prepare(&sql) {
                Ok(stmt) => stmt,
                Err(_) => continue,
            };
            let found = match stmt.query_map(
                params_from_iter(batch.iter().map(|id| id.as_str())),
                |row| Ok(json_str(&value_at(row, 0))),
            ) {
                Ok(found) => found,
                Err(_) => continue,
            };
            for child in found.flatten() {
                if !seen.contains(&child) && seen.len() < MAX_NODES {
                    seen.insert(child.clone());
                    children.push(child);
                }
            }
        }
        if children.is_empty() {
            break;
        }
        let child_rows = oc_rows(conn, &children);
        for child in &children {
            if let Some(row) = child_rows.get(child) {
                ordered.push(row.clone());
            }
        }
        frontier = children;
    }
    ordered
}

fn oc_model_label(raw: &Value) -> Option<String> {
    if !truthy(raw) {
        return None;
    }
    if let Value::Object(map) = raw {
        let model_id = map
            .get("id")
            .filter(|value| truthy(value))
            .or_else(|| map.get("modelID").filter(|value| truthy(value)));
        let model_id = model_id.map(json_str)?;
        let provider = map
            .get("providerID")
            .filter(|value| truthy(value))
            .or_else(|| map.get("provider").filter(|value| truthy(value)))
            .map(json_str);
        return Some(match provider {
            Some(provider) if !model_id.contains('/') => format!("{provider}/{model_id}"),
            _ => model_id,
        });
    }
    let text = json_str(raw).trim().to_string();
    if text.starts_with('{') {
        return match serde_json::from_str::<Value>(&text) {
            Ok(parsed) => oc_model_label(&parsed),
            Err(_) => None,
        };
    }
    if text.is_empty() { None } else { Some(text) }
}

fn oc_terminal_state(row: &OcSessionRow) -> &'static str {
    let outcome = json_str_or_empty(Some(&row.idle_outcome))
        .trim()
        .to_lowercase();
    match outcome.as_str() {
        "succeeded" | "success" | "completed" | "done" | "ok" => "completed",
        "failed" | "error" | "errored" => "failed",
        "cancelled" | "canceled" | "aborted" | "interrupted" => "cancelled",
        _ => "idle",
    }
}

fn oc_state(row: &OcSessionRow, root: bool, active: bool) -> &'static str {
    if !active {
        return oc_terminal_state(row);
    }
    if root {
        return "running";
    }
    if row.time_idle.is_null() || json_int(Some(&row.time_busy)) > json_int(Some(&row.time_idle)) {
        return "running";
    }
    oc_terminal_state(row)
}

fn oc_skills_for_session(conn: &Connection, session_id: &str) -> Vec<String> {
    let mut used: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let Ok(mut stmt) = conn.prepare(
        "SELECT sp.type, sp.data FROM session_part sp WHERE sp.session_id = ? ORDER BY sp.rowid",
    ) else {
        return used;
    };
    let Ok(rows) = stmt.query_map(params![session_id], |row| {
        Ok((value_at(row, 0), value_at(row, 1)))
    }) else {
        return used;
    };
    for (ptype_value, pdata) in rows.flatten() {
        let data = parse_part(&pdata);
        let Some(data_map) = data.as_object() else {
            continue;
        };
        let ptype_raw = if truthy(&ptype_value) {
            ptype_value.clone()
        } else {
            data_map.get("type").cloned().unwrap_or(Value::Null)
        };
        let ptype = if truthy(&ptype_raw) {
            json_str(&ptype_raw)
        } else {
            String::new()
        };
        if ptype.trim().to_lowercase() != "tool" {
            continue;
        }
        let tool = data_map
            .get("name")
            .filter(|value| truthy(value))
            .or_else(|| data_map.get("tool").filter(|value| truthy(value)))
            .map(json_str)
            .unwrap_or_default();
        if tool.trim().to_lowercase() != "skill" {
            continue;
        }
        let empty_state = Map::new();
        let state = data_map
            .get("state")
            .and_then(Value::as_object)
            .unwrap_or(&empty_state);
        let status = state
            .get("status")
            .filter(|value| truthy(value))
            .map(json_str)
            .unwrap_or_default()
            .trim()
            .to_lowercase();
        if !status.is_empty() && status != "completed" && status != "done" {
            continue;
        }
        let empty_input = Map::new();
        let input = state
            .get("input")
            .and_then(Value::as_object)
            .unwrap_or(&empty_input);
        let mut skill = String::new();
        for key in ["id", "skill", "name"] {
            if let Some(value) = input.get(key).filter(|value| truthy(value)) {
                skill = json_str(value).trim().to_string();
                break;
            }
        }
        if !skill.is_empty() && seen.insert(skill.clone()) {
            used.push(skill);
        }
    }
    used
}

/// OpenCode titles task sessions `<description> (@<agent> subagent)`; the
/// role is shown separately, so keep only the description (as Claude does).
fn oc_plain_title(title: &str) -> String {
    let trimmed = title.trim();
    if let Some(head) = trimmed.strip_suffix(" subagent)")
        && let Some(at) = head.rfind(" (@")
        && !head[at + 3..].contains(char::is_whitespace)
    {
        return trimmed[..at].trim_end().to_string();
    }
    trimmed.to_string()
}

fn oc_node(row: &OcSessionRow, root_id: &str, active: bool, skills_used: Vec<String>) -> Value {
    let is_root = row.id == root_id;
    let state = oc_state(row, is_root, active);
    let parent_id = if is_root {
        Value::Null
    } else if truthy(&row.parent_id) {
        Value::String(json_str(&row.parent_id))
    } else {
        Value::Null
    };
    let name = if truthy(&row.title) {
        oc_plain_title(&json_str(&row.title))
    } else if truthy(&row.agent) {
        json_str(&row.agent)
    } else {
        let short: String = row.id.chars().take(8).collect();
        format!("session {short}")
    };
    let model = oc_model_label(&row.model)
        .map(Value::String)
        .unwrap_or(Value::Null);
    let ended_at = if state == "running" {
        Value::Null
    } else {
        iso_value(&row.time_idle)
    };
    let cost_usd = json_float(Some(&row.cost))
        .map(json_number)
        .unwrap_or(Value::Null);
    let role = if is_root {
        "main".to_string()
    } else {
        let agent = normalize_agent(&json_str_or_empty(Some(&row.agent)));
        if agent.is_empty() {
            "subagent".to_string()
        } else {
            agent
        }
    };
    json!({
        "id": row.id,
        "parent_id": parent_id,
        "name": name,
        "kind": if is_root { "main" } else { "subagent" },
        "role": role,
        "state": state,
        "model": model,
        "started_at": iso_value(&row.time_created),
        "ended_at": ended_at,
        "tokens": {
            "input": json_int(Some(&row.tokens_input)),
            "output": json_int(Some(&row.tokens_output)),
            "cache_read": json_int(Some(&row.tokens_cache_read)),
            "cache_write": json_int(Some(&row.tokens_cache_write)),
        },
        "cost_usd": cost_usd,
        "has_transcript": true,
        "available": true,
        "skills_used": skills_used,
    })
}

fn oc_session_live(conn: &Connection, session_id: &str) -> bool {
    let keys = vec![session_id.to_string()];
    let rows = oc_rows(conn, &keys);
    let Some(row) = rows.get(session_id) else {
        return false;
    };
    row.time_idle.is_null() || json_int(Some(&row.time_busy)) > json_int(Some(&row.time_idle))
}

fn oc_build_at(db_path: &Path, session_id: Option<&str>, active: bool) -> (Vec<Value>, bool) {
    let Some(conn) = connect_ro(db_path) else {
        return (Vec::new(), false);
    };
    let Some(session_id) = session_id.filter(|value| !value.is_empty()) else {
        return (Vec::new(), false);
    };
    let rows = oc_descendant_rows(&conn, session_id);
    if rows.is_empty() {
        return (Vec::new(), false);
    }
    let nodes = rows
        .iter()
        .map(|row| {
            let skills_used = oc_skills_for_session(&conn, &row.id);
            oc_node(row, session_id, active, skills_used)
        })
        .collect();
    (nodes, true)
}

// ---------------------------------------------------------------------------
// Claude Code (JSONL transcripts)
// ---------------------------------------------------------------------------

fn claude_project_roots(task_id: Option<&str>, state_root: &Path) -> Vec<PathBuf> {
    let mut roots = Vec::new();
    let host = expanduser("~/.claude/projects");
    if host.is_dir() {
        roots.push(host);
    }
    if let Some(task_id) = task_id.filter(|value| !value.is_empty()) {
        let primary = state_root
            .join("state")
            .join(format!("task-{task_id}"))
            .join("projects");
        if primary.is_dir() {
            roots.push(primary);
        }
        let legacy = state_root.join(format!("task-{task_id}")).join("projects");
        if legacy.is_dir() {
            roots.push(legacy);
        }
    }
    roots
}

fn glob_project_session_files(root: &Path, session_id: &str) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let file_name = format!("{session_id}.jsonl");
    let Ok(entries) = fs::read_dir(root) else {
        return out;
    };
    for entry in entries.flatten() {
        let project = entry.path();
        if !project.is_dir() {
            continue;
        }
        let candidate = project.join(&file_name);
        if candidate.is_file() {
            out.push(candidate);
        }
    }
    out
}

fn claude_main_files(
    session_id: &str,
    task_id: Option<&str>,
    state_root: &Path,
    logs_dir: &Path,
) -> Vec<PathBuf> {
    let mut files: Vec<PathBuf> = Vec::new();
    let primary = logs_dir.join(format!("{session_id}.jsonl"));
    if primary.is_file() {
        files.push(primary);
    }
    let host = expanduser("~/.claude/projects");
    if host.is_dir() {
        for path in glob_project_session_files(&host, session_id) {
            if path.is_file() && !files.contains(&path) {
                files.push(path);
            }
        }
    }
    if let Some(task_id) = task_id.filter(|value| !value.is_empty())
        && state_root.is_dir()
    {
        let task_projects = state_root.join(format!("task-{task_id}")).join("projects");
        if task_projects.is_dir() {
            for path in glob_project_session_files(&task_projects, session_id) {
                if path.is_file() && !files.contains(&path) {
                    files.push(path);
                }
            }
        }
    }
    files
}

fn resolved_key(path: &Path) -> PathBuf {
    fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf())
}

fn claude_subagent_files(
    session_id: &str,
    task_id: Option<&str>,
    state_root: &Path,
) -> Vec<PathBuf> {
    if session_id.is_empty() {
        return Vec::new();
    }
    let mut files: Vec<PathBuf> = Vec::new();
    let mut seen: HashSet<PathBuf> = HashSet::new();
    for base in claude_project_roots(task_id, state_root) {
        let Ok(projects) = fs::read_dir(&base) else {
            continue;
        };
        for project in projects.flatten() {
            let sub_dir = project.path().join(session_id).join("subagents");
            let Ok(entries) = fs::read_dir(&sub_dir) else {
                continue;
            };
            for entry in entries.flatten() {
                let name = entry.file_name().to_string_lossy().to_string();
                if !(name.starts_with("agent-") && name.ends_with(".jsonl")) {
                    continue;
                }
                let path = entry.path();
                if !path.is_file() {
                    continue;
                }
                let key = resolved_key(&path);
                if seen.insert(key) {
                    files.push(path);
                }
            }
        }
    }
    files
}

fn jsonl_objects(path: &Path) -> Vec<Value> {
    let mut out = Vec::new();
    let Ok(bytes) = fs::read(path) else {
        return out;
    };
    let text = String::from_utf8_lossy(&bytes);
    for raw in split_lines(&text) {
        if let Ok(value) = serde_json::from_str::<Value>(raw)
            && value.is_object()
        {
            out.push(value);
        }
    }
    out
}

/// Stream-json logs interleave every subagent's messages with the main
/// session's, tagged with `parent_tool_use_id`. Those belong to the subagent's
/// own node (its own JSONL file), never to the main node.
fn is_subagent_event(object: &Value) -> bool {
    object.get("parent_tool_use_id").is_some_and(truthy)
}

/// Non-empty, non-synthetic model id (`<synthetic>` marks CLI-made error turns).
fn real_model(value: &Value) -> Option<String> {
    let text = json_str(value);
    let text = text.trim();
    (truthy(value) && !text.is_empty() && text != "<synthetic>").then(|| text.to_string())
}

fn first_timestamp<'a>(mut objects: impl Iterator<Item = &'a Value>) -> Value {
    objects
        .find_map(|object| {
            object
                .get("timestamp")
                .filter(|value| truthy(value))
                .cloned()
        })
        .unwrap_or(Value::Null)
}

fn claude_child_name(path: &Path, objects: &[Value]) -> String {
    for object in objects {
        if is_subagent_event(object) || object.get("type").and_then(Value::as_str) != Some("user") {
            continue;
        }
        let Some(message) = object.get("message").and_then(Value::as_object) else {
            continue;
        };
        let Some(content) = message.get("content") else {
            continue;
        };
        match content {
            Value::String(text) => {
                let trimmed = text.trim();
                if !trimmed.is_empty() {
                    let first = trimmed
                        .split('\n')
                        .next()
                        .unwrap_or(trimmed)
                        .trim_end_matches('\r');
                    return clip_str(first, 80);
                }
            }
            Value::Array(blocks) => {
                for block in blocks {
                    let Some(block) = block.as_object() else {
                        continue;
                    };
                    if block.get("type").and_then(Value::as_str) != Some("text") {
                        continue;
                    }
                    if let Some(text) = block.get("text").filter(|value| truthy(value)) {
                        let raw = json_str(text);
                        let trimmed = raw.trim();
                        if !trimmed.is_empty() {
                            let first = trimmed
                                .split('\n')
                                .next()
                                .unwrap_or(trimmed)
                                .trim_end_matches('\r');
                            return clip_str(first, 80);
                        }
                    }
                }
            }
            _ => {}
        }
    }
    path.file_stem()
        .map(|stem| stem.to_string_lossy().into_owned())
        .unwrap_or_default()
}

fn claude_usage(objects: &[Value]) -> (i64, i64, i64, i64, Option<String>) {
    let mut input = 0i64;
    let mut output = 0i64;
    let mut cache_read = 0i64;
    let mut cache_write = 0i64;
    let mut model: Option<String> = None;
    for object in objects {
        if is_subagent_event(object) {
            continue;
        }
        let Some(message) = object.get("message").and_then(Value::as_object) else {
            continue;
        };
        if let Some(usage) = message.get("usage").and_then(Value::as_object) {
            input += json_int(usage.get("input_tokens"));
            output += json_int(usage.get("output_tokens"));
            cache_read += json_int(usage.get("cache_read_input_tokens"));
            cache_write += json_int(usage.get("cache_creation_input_tokens"));
        }
        if let Some(found) = message.get("model").and_then(real_model) {
            model = Some(found);
        }
    }
    (input, output, cache_read, cache_write, model)
}

fn claude_state(objects: &[Value], active: bool) -> &'static str {
    if active {
        return "running";
    }
    for object in objects.iter().rev() {
        let Some(map) = object.as_object() else {
            continue;
        };
        if map.get("type").and_then(Value::as_str) == Some("result") {
            return if map.get("is_error").is_some_and(truthy) {
                "failed"
            } else {
                "completed"
            };
        }
        if let Some(message) = map.get("message").and_then(Value::as_object)
            && matches!(
                message.get("stop_reason").and_then(Value::as_str),
                Some("end_turn") | Some("stop_sequence")
            )
        {
            return "completed";
        }
    }
    "idle"
}

/// A subagent's lifecycle as the parent's stream-json log reports it.
#[derive(Debug, Default, Clone, PartialEq)]
struct ClaudeTaskLife {
    started_at: Option<String>,
    ended_at: Option<String>,
    status: Option<String>,
}

/// `system` `task_started` / `task_updated` / `task_notification` events by
/// task id (the subagent file is `agent-<task id>.jsonl`). Subagent logs never
/// record their own end, so these are the only reliable state signal.
fn claude_task_lives(objects: &[Value]) -> HashMap<String, ClaudeTaskLife> {
    let mut lives: HashMap<String, ClaudeTaskLife> = HashMap::new();
    for object in objects {
        if object.get("type").and_then(Value::as_str) != Some("system") {
            continue;
        }
        let Some(task_id) = object.get("task_id").and_then(Value::as_str) else {
            continue;
        };
        let at = ["written_at", "timestamp"]
            .iter()
            .find_map(|key| object.get(*key).and_then(Value::as_str))
            .map(str::to_string);
        let status = match object.get("subtype").and_then(Value::as_str) {
            Some("task_started") => {
                let life = lives.entry(task_id.to_string()).or_default();
                if life.started_at.is_none() {
                    life.started_at = at;
                }
                continue;
            }
            Some("task_updated") => object.pointer("/patch/status"),
            Some("task_notification") => object.get("status"),
            _ => continue,
        };
        let Some(status) = status.and_then(Value::as_str).map(str::trim) else {
            continue;
        };
        if status.is_empty() || matches!(status, "running" | "pending" | "started") {
            continue;
        }
        let life = lives.entry(task_id.to_string()).or_default();
        if life.status.is_none() {
            life.status = Some(status.to_lowercase());
            life.ended_at = at;
        }
    }
    lives
}

/// Apply the parent-reported lifecycle to a subagent node: real start/end
/// times, and a state that is `running` only while the task is unfinished in
/// a live session.
fn apply_task_life(node: &mut Value, life: &ClaudeTaskLife, active: bool) {
    let Some(map) = node.as_object_mut() else {
        return;
    };
    if let Some(started) = &life.started_at {
        map.insert("started_at".into(), Value::String(started.clone()));
    }
    let state = match life.status.as_deref() {
        Some("completed") | Some("done") | Some("success") => "completed",
        Some("failed") | Some("error") => "failed",
        Some(_) => "cancelled",
        None if active => "running",
        None => "idle",
    };
    map.insert("state".into(), Value::String(state.to_string()));
    match (&life.ended_at, state) {
        (_, "running") => {
            map.insert("ended_at".into(), Value::Null);
        }
        (Some(ended), _) => {
            map.insert("ended_at".into(), Value::String(ended.clone()));
        }
        _ => {}
    }
}

/// The CLI's `agent-<id>.meta.json` sidecar next to a subagent log.
fn claude_subagent_meta(path: &Path) -> Option<Value> {
    let stem = path.file_stem()?.to_string_lossy().into_owned();
    let bytes = fs::read(path.with_file_name(format!("{stem}.meta.json"))).ok()?;
    serde_json::from_slice(&bytes).ok()
}

/// The Task tool's short `description`, the same text OpenCode titles its
/// child sessions with, so both providers name subagents alike.
fn claude_subagent_description(path: &Path) -> Option<String> {
    let meta = claude_subagent_meta(path)?;
    let text = meta.get("description")?.as_str()?.trim();
    (!text.is_empty()).then(|| clip_str(text, 80))
}

fn claude_subagent_role(path: &Path) -> String {
    let fallback = || "subagent".to_string();
    let Some(meta) = claude_subagent_meta(path) else {
        return fallback();
    };
    let role = meta
        .get("agentType")
        .and_then(Value::as_str)
        .map(normalize_agent)
        .unwrap_or_default();
    if role.is_empty() { fallback() } else { role }
}

fn claude_skills(objects: &[Value]) -> Vec<String> {
    let mut calls: Vec<(String, String)> = Vec::new();
    let mut errors: HashSet<String> = HashSet::new();
    for object in objects {
        let Some(message) = object.get("message").and_then(Value::as_object) else {
            continue;
        };
        let Some(content) = message.get("content").and_then(Value::as_array) else {
            continue;
        };
        for item in content {
            let Some(item) = item.as_object() else {
                continue;
            };
            match item.get("type").and_then(Value::as_str) {
                Some("tool_use") => {
                    let name = item
                        .get("name")
                        .filter(|value| truthy(value))
                        .map(json_str)
                        .unwrap_or_default();
                    if name.trim().to_lowercase() != "skill" {
                        continue;
                    }
                    let empty_input = Map::new();
                    let input = item
                        .get("input")
                        .and_then(Value::as_object)
                        .unwrap_or(&empty_input);
                    let mut skill = String::new();
                    for key in ["skill", "name", "id", "command"] {
                        if let Some(value) = input.get(key).filter(|value| truthy(value)) {
                            skill = json_str(value).trim().trim_start_matches('/').to_string();
                            break;
                        }
                    }
                    if !skill.is_empty() {
                        let call_id = item
                            .get("id")
                            .filter(|value| truthy(value))
                            .map(json_str)
                            .unwrap_or_default();
                        calls.push((call_id, skill));
                    }
                }
                Some("tool_result") if item.get("is_error").is_some_and(truthy) => {
                    let call_id = item
                        .get("tool_use_id")
                        .filter(|value| truthy(value))
                        .map(json_str)
                        .unwrap_or_default();
                    errors.insert(call_id);
                }
                _ => {}
            }
        }
    }
    let mut used: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    for (call_id, skill) in calls {
        if !call_id.is_empty() && errors.contains(&call_id) {
            continue;
        }
        if seen.insert(skill.clone()) {
            used.push(skill);
        }
    }
    used
}

fn claude_node(
    node_id: &str,
    objects: &[Value],
    parent_id: Option<&str>,
    name: &str,
    kind: &str,
    active: bool,
    path: &Path,
) -> Value {
    let role = if kind == "main" {
        "main".to_string()
    } else {
        claude_subagent_role(path)
    };
    let (input, output, cache_read, cache_write, model) = claude_usage(objects);
    let skills_used = claude_skills(objects);
    // Stream-json logs open with system events and close with the `result`
    // event, none of which carry a timestamp: use the first/last that do.
    // Subagent logs open with `attachment` rows copied from the parent, all
    // stamped with the parent's time: start at the first real message.
    let is_message = |object: &&Value| {
        matches!(
            object.get("type").and_then(Value::as_str),
            Some("user") | Some("assistant")
        )
    };
    let mut started = match first_timestamp(objects.iter().filter(is_message)) {
        Value::Null => first_timestamp(objects.iter()),
        found => found,
    };
    let mut ended = first_timestamp(objects.iter().rev());
    if (!truthy(&started) || !truthy(&ended))
        && let Ok(metadata) = fs::metadata(path)
        && let Ok(modified) = metadata.modified()
    {
        let mtime = match modified.duration_since(UNIX_EPOCH) {
            Ok(duration) => duration.as_secs_f64(),
            Err(err) => -err.duration().as_secs_f64(),
        };
        let iso = iso_value(&json_number(mtime));
        if !truthy(&started) {
            started = iso.clone();
        }
        if !truthy(&ended) {
            ended = iso;
        }
    }
    json!({
        "id": node_id,
        "parent_id": parent_id.map(|value| Value::String(value.to_string())).unwrap_or(Value::Null),
        "name": name,
        "kind": kind,
        "role": role,
        "state": claude_state(objects, active),
        "model": model.map(Value::String).unwrap_or(Value::Null),
        "started_at": iso_from_any(&started),
        "ended_at": iso_from_any(&ended),
        "tokens": {
            "input": input,
            "output": output,
            "cache_read": cache_read,
            "cache_write": cache_write,
        },
        "cost_usd": Value::Null,
        "has_transcript": true,
        "available": true,
        "skills_used": skills_used,
    })
}

fn claude_build(
    session_id: Option<&str>,
    active: bool,
    state_root: &Path,
    logs_dir: &Path,
    task_id: Option<&str>,
) -> (Vec<Value>, bool) {
    let Some(session_id) = session_id.filter(|value| !value.is_empty()) else {
        return (Vec::new(), false);
    };
    let main_files = claude_main_files(session_id, task_id, state_root, logs_dir);
    let main_objects = main_files
        .first()
        .map(|path| jsonl_objects(path))
        .unwrap_or_default();
    // The main log carries no readable prompt (stream-json omits it, and the
    // host transcript opens with the bridge preamble); `label_roots` names it
    // after the run that opened the session.
    let name = "Main session".to_string();
    let fallback_path = logs_dir.join(format!("{session_id}.jsonl"));
    let main_path = main_files.first().unwrap_or(&fallback_path);
    let mut main_node = claude_node(
        session_id,
        &main_objects,
        None,
        &name,
        "main",
        active,
        main_path,
    );
    if main_files.is_empty()
        && let Some(map) = main_node.as_object_mut()
    {
        map.insert("has_transcript".into(), Value::Bool(false));
        map.insert("available".into(), Value::Bool(false));
    }
    // Task lifecycle events live in the bridge's stream log; scan every main
    // file in case the host transcript came first.
    let mut lives = claude_task_lives(&main_objects);
    for path in main_files.iter().skip(1) {
        for (id, life) in claude_task_lives(&jsonl_objects(path)) {
            lives.entry(id).or_insert(life);
        }
    }
    let mut nodes = vec![main_node];
    for path in claude_subagent_files(session_id, task_id, state_root) {
        let objects = jsonl_objects(&path);
        let stem = path
            .file_stem()
            .map(|value| value.to_string_lossy().into_owned())
            .unwrap_or_default();
        let name = claude_subagent_description(&path)
            .unwrap_or_else(|| claude_child_name(&path, &objects));
        let mut node = claude_node(
            &stem,
            &objects,
            Some(session_id),
            &name,
            "subagent",
            active,
            &path,
        );
        if let Some(life) = stem.strip_prefix("agent-").and_then(|id| lives.get(id)) {
            apply_task_life(&mut node, life, active);
        }
        nodes.push(node);
    }
    let available = !main_files.is_empty();
    (nodes, available)
}

fn claude_owning_root(
    node_id: &str,
    candidates: &[String],
    task_id: Option<&str>,
    state_root: &Path,
    logs_dir: &Path,
) -> Option<String> {
    if candidates.iter().any(|session| session == node_id) {
        return Some(node_id.to_string());
    }
    for session in candidates {
        let main_match = claude_main_files(session, task_id, state_root, logs_dir)
            .iter()
            .any(|path| path.file_stem().and_then(|value| value.to_str()) == Some(node_id));
        if main_match {
            return Some(session.clone());
        }
        let sub_match = claude_subagent_files(session, task_id, state_root)
            .iter()
            .any(|path| path.file_stem().and_then(|value| value.to_str()) == Some(node_id));
        if sub_match {
            return Some(session.clone());
        }
    }
    None
}

fn glob_subagent_by_node(root: &Path, node_file: &str) -> Option<PathBuf> {
    let Ok(projects) = fs::read_dir(root) else {
        return None;
    };
    for project in projects.flatten() {
        let candidate = project.path().join("subagents").join(node_file);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

fn search_subagent_recursive(dir: &Path, node_file: &str, depth: usize) -> Option<PathBuf> {
    if depth > 8 {
        return None;
    }
    let Ok(entries) = fs::read_dir(dir) else {
        return None;
    };
    let entries: Vec<_> = entries.flatten().collect();
    for entry in &entries {
        let path = entry.path();
        if !path.is_dir() {
            continue;
        }
        if entry.file_name().to_string_lossy() == "subagents" {
            let candidate = path.join(node_file);
            if candidate.is_file() {
                return Some(candidate);
            }
            continue;
        }
        if let Some(found) = search_subagent_recursive(&path, node_file, depth + 1) {
            return Some(found);
        }
    }
    None
}

fn claude_transcript_file(
    node_id: &str,
    session_id: Option<&str>,
    task_id: Option<&str>,
    state_root: &Path,
    logs_dir: &Path,
) -> Option<PathBuf> {
    let node = safe_node_id(Some(node_id))?;
    if node != node_id {
        return None;
    }
    let main_session = match session_id {
        Some(session) if !session.is_empty() => session,
        _ => node.as_str(),
    };
    let main_files = claude_main_files(main_session, task_id, state_root, logs_dir);
    for path in &main_files {
        let stem = path
            .file_stem()
            .map(|value| value.to_string_lossy().into_owned())
            .unwrap_or_default();
        if node == main_session || stem == node {
            return Some(path.clone());
        }
    }
    for path in claude_subagent_files(session_id.unwrap_or(""), task_id, state_root) {
        let stem = path
            .file_stem()
            .map(|value| value.to_string_lossy().into_owned())
            .unwrap_or_default();
        if stem == node {
            return Some(path);
        }
    }
    if session_id.filter(|value| !value.is_empty()).is_none() {
        let roots = vec![expanduser("~/.claude/projects"), state_root.join("state")];
        let node_file = format!("{node}.jsonl");
        for base in roots {
            if !base.is_dir() {
                continue;
            }
            if let Some(found) = glob_subagent_by_node(&base, &node_file) {
                return Some(found);
            }
            if let Some(found) = search_subagent_recursive(&base, &node_file, 0) {
                return Some(found);
            }
        }
    }
    let candidate = logs_dir.join(format!("{node}.jsonl"));
    if candidate.is_file() {
        Some(candidate)
    } else {
        None
    }
}

fn claude_entries_from_text(text: &str, cursor: i64, mut emit: impl FnMut(Value) -> bool) {
    let mut tool_names: HashMap<String, String> = HashMap::new();
    for (line_index, raw) in split_lines(text).into_iter().enumerate() {
        let line_no = (line_index + 1) as i64;
        let Ok(object) = serde_json::from_str::<Value>(raw) else {
            continue;
        };
        if is_subagent_event(&object) {
            continue;
        }
        let Some(object_map) = object.as_object() else {
            continue;
        };
        let message = object_map.get("message").and_then(Value::as_object);
        let role_value = message
            .and_then(|map| map.get("role"))
            .filter(|value| truthy(value))
            .or_else(|| object_map.get("type").filter(|value| truthy(value)));
        let role = role_value
            .map(json_str)
            .unwrap_or_else(|| "assistant".to_string());
        let content = message.and_then(|map| map.get("content"));
        let blocks: Vec<Value> = match content {
            Some(Value::Array(items)) => items.clone(),
            Some(value) if truthy(value) => {
                vec![json!({"type": "text", "text": value})]
            }
            _ => Vec::new(),
        };
        let ts = object_map.get("timestamp").cloned().unwrap_or(Value::Null);
        for (idx, block) in blocks.iter().enumerate() {
            let Some(block_map) = block.as_object() else {
                continue;
            };
            let seq = line_no * 1000 + idx as i64;
            let kind_value = block_map
                .get("type")
                .filter(|value| truthy(value))
                .map(json_str)
                .unwrap_or_default()
                .to_lowercase();
            // Remember tool names before the cursor check so a result on a
            // later page still knows which tool produced it.
            if kind_value == "tool_use"
                && let (Some(id), Some(name)) = (
                    block_map.get("id").and_then(Value::as_str),
                    block_map.get("name").and_then(Value::as_str),
                )
            {
                tool_names.insert(id.to_string(), name.to_string());
            }
            if seq <= cursor {
                continue;
            }
            let key = format!("claude:{seq}");
            match kind_value.as_str() {
                "text" if block_map.get("text").is_some_and(truthy) => {
                    let text = block_map.get("text").cloned().unwrap_or(Value::Null);
                    let entry =
                        make_entry(seq, &ts, &role, "text", &text, None, None, None, Some(key));
                    if !emit(entry) {
                        return;
                    }
                }
                "tool_use" => {
                    let tool = block_map
                        .get("name")
                        .filter(|value| truthy(value))
                        .map(json_str)
                        .unwrap_or_else(|| "tool".to_string());
                    let summary = format!("{tool}: {}", tool_input_hint(block_map.get("input")));
                    let input = block_map.get("input").cloned().unwrap_or(Value::Null);
                    let entry = make_entry(
                        seq,
                        &ts,
                        "assistant",
                        "tool",
                        &input,
                        Some(tool),
                        None,
                        Some(summary),
                        Some(key),
                    );
                    if !emit(entry) {
                        return;
                    }
                }
                "tool_result" => {
                    let content = block_map.get("content").cloned().unwrap_or(Value::Null);
                    let status = if block_map.get("is_error").is_some_and(truthy) {
                        "error"
                    } else {
                        "completed"
                    };
                    let tool = block_map
                        .get("tool_use_id")
                        .and_then(Value::as_str)
                        .and_then(|id| tool_names.get(id).cloned());
                    let text = tool_result_text(&content);
                    let preview = first_line(&text, MAX_ENTRY_SUMMARY);
                    let summary = if preview.trim().is_empty() {
                        "(no output)".to_string()
                    } else {
                        preview
                    };
                    let entry =
                        make_entry(
                            seq,
                            &ts,
                            "tool",
                            "tool_result",
                            &Value::String(text),
                            Some(tool.map_or_else(
                                || "result".to_string(),
                                |name| format!("{name} result"),
                            )),
                            Some(status.to_string()),
                            Some(summary),
                            Some(key),
                        );
                    if !emit(entry) {
                        return;
                    }
                }
                _ => {}
            }
        }
    }
}

/// Plain text of a `tool_result` content (string or text blocks).
fn tool_result_text(content: &Value) -> String {
    match content {
        Value::String(text) => text.clone(),
        Value::Array(blocks) => blocks
            .iter()
            .filter_map(|block| {
                let map = block.as_object()?;
                match map.get("type").and_then(Value::as_str) {
                    Some("text") => map.get("text").map(json_str),
                    Some("image") => Some("[image]".to_string()),
                    _ => None,
                }
            })
            .collect::<Vec<_>>()
            .join("\n"),
        Value::Null => String::new(),
        other => json_str(other),
    }
}

fn claude_transcript(
    node_id: &str,
    session_id: Option<&str>,
    task_id: Option<&str>,
    after: i64,
    limit: i64,
    tail: bool,
    active: bool,
    state_root: &Path,
    logs_dir: &Path,
) -> Value {
    let Some(path) = claude_transcript_file(node_id, session_id, task_id, state_root, logs_dir)
    else {
        return empty_transcript(node_id, after);
    };
    let cursor = after.max(0);
    let page_limit = limit.max(1) as usize;
    let Ok(bytes) = fs::read(&path) else {
        return empty_transcript(node_id, after);
    };
    let text = String::from_utf8_lossy(&bytes);
    if tail {
        let mut recent: VecDeque<Value> = VecDeque::with_capacity(page_limit);
        claude_entries_from_text(&text, cursor, |entry| {
            if recent.len() == page_limit {
                recent.pop_front();
            }
            recent.push_back(entry);
            true
        });
        let visible: Vec<Value> = recent.into_iter().collect();
        let next_cursor = visible
            .last()
            .map(|entry| json_int(entry.get("seq")))
            .unwrap_or(cursor);
        return json!({
            "node_id": node_id,
            "entries": visible,
            "next_cursor": next_cursor,
            "next_updated_at": Value::Null,
            "done": !active,
            "available": true,
        });
    }
    let mut entries: Vec<Value> = Vec::new();
    let mut has_more = false;
    claude_entries_from_text(&text, cursor, |entry| {
        if entries.len() >= page_limit {
            has_more = true;
            return false;
        }
        entries.push(entry);
        true
    });
    let next_cursor = entries
        .last()
        .map(|entry| json_int(entry.get("seq")))
        .unwrap_or(cursor);
    json!({
        "node_id": node_id,
        "entries": entries,
        "next_cursor": next_cursor,
        "next_updated_at": Value::Null,
        "done": (!has_more) && !active,
        "available": true,
    })
}

// ---------------------------------------------------------------------------
// Agy activity + transcript
// ---------------------------------------------------------------------------

struct AgySubagentRecord {
    id: String,
    role: String,
    type_name: String,
    log_path: Option<PathBuf>,
}

fn agy_subagent_records(objects: &[Value]) -> Vec<AgySubagentRecord> {
    let mut records: Vec<AgySubagentRecord> = Vec::new();
    let mut by_id: HashMap<String, usize> = HashMap::new();
    for obj in objects {
        if obj.get("event").and_then(Value::as_str) != Some("step_update") {
            continue;
        }
        let Some(subagents) = obj
            .get("step_update")
            .and_then(|u| u.get("subagent_info"))
            .and_then(|info| info.get("subagents"))
            .and_then(Value::as_array)
        else {
            continue;
        };
        for sub in subagents {
            let Some(cid) = sub
                .get("conversation_id")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            else {
                continue;
            };
            let type_name = sub
                .get("type_name")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or("subagent")
                .to_string();
            let role = sub
                .get("role")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .unwrap_or_else(|| type_name.clone());
            let log_path = sub
                .get("log_uri")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|uri| PathBuf::from(uri.strip_prefix("file://").unwrap_or(uri)));
            if let Some(&idx) = by_id.get(cid) {
                records[idx].role = role;
                records[idx].type_name = type_name;
                if log_path.is_some() {
                    records[idx].log_path = log_path;
                }
            } else {
                by_id.insert(cid.to_string(), records.len());
                records.push(AgySubagentRecord {
                    id: cid.to_string(),
                    role,
                    type_name,
                    log_path,
                });
            }
        }
    }
    records
}

fn agy_build_subagent_node(
    parent_id: &str,
    rec: &AgySubagentRecord,
    parent_active: bool,
    fallback_ts: &Value,
) -> Value {
    let existing_path = rec.log_path.as_deref().filter(|p| p.is_file());
    let sub_objects = existing_path.map(jsonl_objects).unwrap_or_default();
    let mut model: Option<String> = None;
    let mut input: i64 = 0;
    let mut output: i64 = 0;
    let mut cache_read: i64 = 0;
    let mut cache_write: i64 = 0;
    let mut started = Value::Null;
    let mut ended = Value::Null;

    for obj in &sub_objects {
        if let Some(m) = obj
            .get("model")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|m| !m.is_empty())
        {
            model = Some(m.to_string());
        }
        input += json_int(obj.get("input_tokens"));
        output += json_int(obj.get("output_tokens"));
        cache_read += json_int(obj.get("cache_read_tokens"));
        cache_write += json_int(obj.get("cache_write_tokens"));
        if let Some(ts) = obj.get("created_at").filter(|v| truthy(v)) {
            if !truthy(&started) {
                started = ts.clone();
            }
            ended = ts.clone();
        }
    }
    if !truthy(&started) {
        started = fallback_ts.clone();
    }
    if !truthy(&ended) {
        ended = fallback_ts.clone();
    }

    let last = sub_objects.last();
    let last_status = last
        .and_then(|o| o.get("status"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let last_is_final_reply = last
        .map(|o| {
            o.get("type").and_then(Value::as_str) == Some("PLANNER_RESPONSE")
                && o.get("tool_calls")
                    .and_then(Value::as_array)
                    .is_none_or(Vec::is_empty)
                && last_status == "DONE"
        })
        .unwrap_or(false);
    let state = if matches!(last_status, "ERROR" | "FAILED" | "CANCELED") {
        "failed"
    } else if matches!(last_status, "RUNNING" | "ACTIVE") || (parent_active && !last_is_final_reply)
    {
        "running"
    } else if !sub_objects.is_empty() {
        "completed"
    } else if parent_active {
        "running"
    } else {
        "unknown"
    };

    json!({
        "id": rec.id,
        "parent_id": parent_id,
        "name": rec.role,
        "kind": "subagent",
        "role": rec.type_name,
        "state": state,
        "model": model.map(Value::String).unwrap_or(Value::Null),
        "started_at": iso_from_any(&started),
        "ended_at": iso_from_any(&ended),
        "tokens": {
            "input": input,
            "output": output,
            "cache_read": cache_read,
            "cache_write": cache_write,
        },
        "cost_usd": Value::Null,
        "has_transcript": existing_path.is_some(),
        "available": true,
        "skills_used": Vec::<String>::new(),
    })
}

fn agy_log_file(session_id: &str, logs_dir: &Path) -> Option<PathBuf> {
    let candidate = logs_dir.join(format!("{session_id}.jsonl"));
    candidate.is_file().then_some(candidate)
}

fn agy_find_subagent_log(node_id: &str, candidates: &[String], logs_dir: &Path) -> Option<PathBuf> {
    for sid in candidates {
        let Some(path) = agy_log_file(sid, logs_dir) else {
            continue;
        };
        let objects = jsonl_objects(&path);
        for rec in agy_subagent_records(&objects) {
            if rec.id == node_id
                && let Some(log_path) = rec.log_path
                && log_path.is_file()
            {
                return Some(log_path);
            }
        }
    }
    None
}

fn agy_build(session_id: Option<&str>, active: bool, logs_dir: &Path) -> (Vec<Value>, bool) {
    let Some(sid) = session_id.filter(|value| !value.is_empty()) else {
        return (Vec::new(), false);
    };
    let Some(path) = agy_log_file(sid, logs_dir) else {
        return (Vec::new(), false);
    };
    let objects = jsonl_objects(&path);
    if objects.is_empty() {
        return (Vec::new(), false);
    }

    let mut model: Option<String> = None;
    let mut input: i64 = 0;
    let mut output: i64 = 0;
    let mut cache_read: i64 = 0;
    let mut cache_write: i64 = 0;
    let mut saw_result = false;
    let mut result_error = false;
    let mut last_step_usage: Option<&Map<String, Value>> = None;

    for obj in &objects {
        match obj.get("event").and_then(Value::as_str).unwrap_or("") {
            "init" => {
                if let Some(m) = obj
                    .get("init")
                    .and_then(|i| i.get("model"))
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|m| !m.is_empty())
                {
                    model = Some(m.to_string());
                }
            }
            "step_update" => {
                if let Some(usage) = obj
                    .get("step_update")
                    .and_then(|u| u.get("usage"))
                    .and_then(Value::as_object)
                {
                    last_step_usage = Some(usage);
                }
            }
            "result" => {
                saw_result = true;
                if let Some(r) = obj.get("result").and_then(Value::as_object) {
                    if let Some(m) = r
                        .get("model")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|m| !m.is_empty())
                    {
                        model = Some(m.to_string());
                    }
                    let status = r.get("status").and_then(Value::as_str).unwrap_or("SUCCESS");
                    result_error = !status.eq_ignore_ascii_case("SUCCESS");
                    if let Some(usage) = r.get("usage").and_then(Value::as_object) {
                        input += json_int(usage.get("input_tokens"));
                        output += json_int(usage.get("output_tokens"));
                        cache_read += json_int(usage.get("cache_read_tokens"));
                        cache_write += json_int(usage.get("cache_write_tokens"));
                    }
                }
            }
            _ => {}
        }
    }

    if !saw_result && let Some(usage) = last_step_usage {
        input = json_int(usage.get("input_tokens"));
        output = json_int(usage.get("output_tokens"));
        cache_read = json_int(usage.get("cache_read_tokens"));
        cache_write = json_int(usage.get("cache_write_tokens"));
    }

    let mtime_iso = fs::metadata(&path)
        .ok()
        .and_then(|m| m.modified().ok())
        .map(|modified| {
            let secs = match modified.duration_since(UNIX_EPOCH) {
                Ok(duration) => duration.as_secs_f64(),
                Err(err) => -err.duration().as_secs_f64(),
            };
            iso_value(&json_number(secs))
        })
        .unwrap_or(Value::Null);

    let state = if active {
        "running"
    } else if result_error {
        "failed"
    } else if saw_result {
        "completed"
    } else {
        "unknown"
    };

    let main_node = json!({
        "id": sid,
        "parent_id": Value::Null,
        "name": "Main agent",
        "kind": "main",
        "role": "main",
        "state": state,
        "model": model.map(Value::String).unwrap_or(Value::Null),
        "started_at": iso_from_any(&mtime_iso),
        "ended_at": iso_from_any(&mtime_iso),
        "tokens": {
            "input": input,
            "output": output,
            "cache_read": cache_read,
            "cache_write": cache_write,
        },
        "cost_usd": Value::Null,
        "has_transcript": true,
        "available": true,
        "skills_used": Vec::<String>::new(),
    });
    let mut nodes = vec![main_node];
    for rec in agy_subagent_records(&objects) {
        nodes.push(agy_build_subagent_node(sid, &rec, active, &mtime_iso));
    }
    (nodes, true)
}

fn agy_entries_from_text(text: &str, cursor: i64, mut emit: impl FnMut(Value) -> bool) {
    // Accumulate text_delta per step_index and emit completed/latest entries in step order.
    let mut order: Vec<i64> = Vec::new();
    let mut step_text: HashMap<i64, String> = HashMap::new();
    let mut step_thinking: HashMap<i64, String> = HashMap::new();
    let mut step_tool: HashMap<i64, (String, Value, String, Option<String>)> = HashMap::new();

    for line in text.lines() {
        let Some(ev) = crate::providers::parse_json_line(line) else {
            continue;
        };
        if ev.get("event").and_then(Value::as_str) != Some("step_update") {
            continue;
        }
        let Some(update) = ev.get("step_update").and_then(Value::as_object) else {
            continue;
        };
        let step_index = update
            .get("step_index")
            .and_then(Value::as_i64)
            .unwrap_or(-1);
        if step_index < 0 {
            continue;
        }
        if !order.contains(&step_index) {
            order.push(step_index);
        }
        if let Some(thinking) = update.get("thinking_delta").and_then(Value::as_str) {
            step_thinking
                .entry(step_index)
                .or_default()
                .push_str(thinking);
        }
        if let Some(delta) = update.get("text_delta").and_then(Value::as_str) {
            step_text.entry(step_index).or_default().push_str(delta);
        }
        let is_tool = update.get("step_type").and_then(Value::as_str) == Some("tool")
            || update.get("tool_name").and_then(Value::as_str).is_some();
        if is_tool {
            let name = update
                .get("tool_name")
                .and_then(Value::as_str)
                .or_else(|| {
                    update
                        .get("tool_info")
                        .and_then(|info| info.get("name"))
                        .and_then(Value::as_str)
                })
                .unwrap_or("tool")
                .to_string();
            let params = update
                .get("tool_info")
                .and_then(|info| info.get("parameters"))
                .cloned()
                .or_else(|| update.get("subagent_info").cloned())
                .unwrap_or_else(|| json!({}));
            let status = match update.get("state").and_then(Value::as_str).unwrap_or("") {
                "ERROR" | "FAILED" => "error",
                "DONE" => "completed",
                _ => "running",
            }
            .to_string();
            let output = update
                .get("tool_info")
                .and_then(|info| info.get("output"))
                .and_then(Value::as_str)
                .map(str::to_string);
            step_tool.insert(step_index, (name, params, status, output));
        }
    }

    let mut seq: i64 = 0;
    for step_index in order {
        if let Some(thinking) = step_thinking
            .get(&step_index)
            .filter(|s| !s.trim().is_empty())
        {
            seq += 1;
            if seq > cursor {
                let summary = first_line(thinking, MAX_ENTRY_SUMMARY);
                let entry = make_entry(
                    seq,
                    &Value::Null,
                    "assistant",
                    "reasoning",
                    &Value::String(thinking.clone()),
                    None,
                    None,
                    Some(summary),
                    Some(format!("agy:thinking:{step_index}")),
                );
                if !emit(entry) {
                    return;
                }
            }
        }
        if let Some((name, params, status, output)) = step_tool.get(&step_index) {
            seq += 1;
            if seq > cursor {
                let params_str = serde_json::to_string(params).unwrap_or_default();
                let summary = first_line(&format!("{name}: {params_str}"), MAX_ENTRY_SUMMARY);
                let entry = make_entry(
                    seq,
                    &Value::Null,
                    "assistant",
                    "tool",
                    params,
                    Some(name.clone()),
                    Some(status.clone()),
                    Some(summary),
                    Some(format!("tool:{step_index}")),
                );
                if !emit(entry) {
                    return;
                }
            }
            if let Some(out) = output.as_deref().filter(|s| !s.trim().is_empty()) {
                seq += 1;
                if seq > cursor {
                    let summary = tool_result_summary(out, MAX_ENTRY_SUMMARY);
                    let entry = make_entry(
                        seq,
                        &Value::Null,
                        "tool",
                        "tool_result",
                        &Value::String(out.to_string()),
                        Some(format!("{name} result")),
                        Some(status.clone()),
                        Some(summary),
                        Some(format!("tool_result:{step_index}")),
                    );
                    if !emit(entry) {
                        return;
                    }
                }
            }
        }
        if let Some(body) = step_text.get(&step_index).filter(|s| !s.trim().is_empty()) {
            seq += 1;
            if seq > cursor {
                let summary = first_line(body, MAX_ENTRY_SUMMARY);
                let entry = make_entry(
                    seq,
                    &Value::Null,
                    "assistant",
                    "text",
                    &Value::String(body.clone()),
                    None,
                    None,
                    Some(summary),
                    Some(format!("agy:step:{step_index}")),
                );
                if !emit(entry) {
                    return;
                }
            }
        }
    }
}

fn agy_brain_entries_from_text(text: &str, cursor: i64, mut emit: impl FnMut(Value) -> bool) {
    let mut seq: i64 = 0;
    let mut pending_tools: VecDeque<String> = VecDeque::new();
    for line in text.lines() {
        let Some(ev) = crate::providers::parse_json_line(line) else {
            continue;
        };
        let step_index = ev.get("step_index").and_then(Value::as_i64).unwrap_or(seq);
        let ts = ev.get("created_at").cloned().unwrap_or(Value::Null);
        let step_type = ev.get("type").and_then(Value::as_str).unwrap_or("");
        let status = ev.get("status").and_then(Value::as_str).unwrap_or("");

        match step_type {
            "PLANNER_RESPONSE" => {
                if let Some(thinking) = ev
                    .get("thinking")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                {
                    seq += 1;
                    if seq > cursor {
                        let summary = first_line(thinking, MAX_ENTRY_SUMMARY);
                        let entry = make_entry(
                            seq,
                            &ts,
                            "assistant",
                            "reasoning",
                            &Value::String(thinking.to_string()),
                            None,
                            None,
                            Some(summary),
                            Some(format!("agy:brain:thinking:{step_index}")),
                        );
                        if !emit(entry) {
                            return;
                        }
                    }
                }
                if let Some(calls) = ev.get("tool_calls").and_then(Value::as_array) {
                    for (idx, call) in calls.iter().enumerate() {
                        let name = call
                            .get("name")
                            .and_then(Value::as_str)
                            .unwrap_or("tool")
                            .to_string();
                        pending_tools.push_back(name.clone());
                        let args = call.get("args").cloned().unwrap_or_else(|| json!({}));
                        seq += 1;
                        if seq > cursor {
                            let args_str = serde_json::to_string(&args).unwrap_or_default();
                            let summary =
                                first_line(&format!("{name}: {args_str}"), MAX_ENTRY_SUMMARY);
                            let entry = make_entry(
                                seq,
                                &ts,
                                "assistant",
                                "tool",
                                &args,
                                Some(name),
                                Some("completed".to_string()),
                                Some(summary),
                                Some(format!("agy:brain:tool:{step_index}:{idx}")),
                            );
                            if !emit(entry) {
                                return;
                            }
                        }
                    }
                }
                if let Some(body) = ev
                    .get("content")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                {
                    seq += 1;
                    if seq > cursor {
                        let summary = first_line(body, MAX_ENTRY_SUMMARY);
                        let entry = make_entry(
                            seq,
                            &ts,
                            "assistant",
                            "text",
                            &Value::String(body.to_string()),
                            None,
                            None,
                            Some(summary),
                            Some(format!("agy:brain:step:{step_index}")),
                        );
                        if !emit(entry) {
                            return;
                        }
                    }
                }
            }
            "GENERIC" => {
                let tool_label = pending_tools
                    .pop_front()
                    .map(|name| format!("{name} result"))
                    .unwrap_or_else(|| "result".to_string());
                let body = ev
                    .get("error")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                    .or_else(|| {
                        ev.get("content")
                            .and_then(Value::as_str)
                            .filter(|s| !s.trim().is_empty())
                    });
                if let Some(out) = body {
                    let result_status = if matches!(status, "ERROR" | "FAILED" | "CANCELED") {
                        "error"
                    } else {
                        "completed"
                    };
                    seq += 1;
                    if seq > cursor {
                        let summary = tool_result_summary(out, MAX_ENTRY_SUMMARY);
                        let entry = make_entry(
                            seq,
                            &ts,
                            "tool",
                            "tool_result",
                            &Value::String(out.to_string()),
                            Some(tool_label),
                            Some(result_status.to_string()),
                            Some(summary),
                            Some(format!("agy:brain:result:{step_index}")),
                        );
                        if !emit(entry) {
                            return;
                        }
                    }
                }
            }
            "SYSTEM_MESSAGE" | "USER_INPUT" => {
                if let Some(body) = ev
                    .get("content")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                {
                    seq += 1;
                    if seq > cursor {
                        let summary = first_line(body, MAX_ENTRY_SUMMARY);
                        let entry = make_entry(
                            seq,
                            &ts,
                            "user",
                            "text",
                            &Value::String(body.to_string()),
                            None,
                            None,
                            Some(summary),
                            Some(format!("agy:brain:input:{step_index}")),
                        );
                        if !emit(entry) {
                            return;
                        }
                    }
                }
            }
            _ => {}
        }
    }
}

fn agy_transcript(
    node_id: &str,
    candidates: &[String],
    after: i64,
    limit: i64,
    tail: bool,
    active: bool,
    logs_dir: &Path,
) -> Value {
    let (path, is_brain) = if let Some(p) = agy_log_file(node_id, logs_dir) {
        (p, false)
    } else if let Some(p) = agy_find_subagent_log(node_id, candidates, logs_dir) {
        (p, true)
    } else {
        return empty_transcript(node_id, after);
    };
    let cursor = after.max(0);
    let page_limit = limit.max(1) as usize;
    let Ok(bytes) = fs::read(&path) else {
        return empty_transcript(node_id, after);
    };
    let text = String::from_utf8_lossy(&bytes);
    let emit_all = |mut sink: Box<dyn FnMut(Value) -> bool>| {
        if is_brain {
            agy_brain_entries_from_text(&text, cursor, &mut sink);
        } else {
            agy_entries_from_text(&text, cursor, &mut sink);
        }
    };
    if tail {
        let mut recent: VecDeque<Value> = VecDeque::with_capacity(page_limit);
        emit_all(Box::new(|entry| {
            if recent.len() == page_limit {
                recent.pop_front();
            }
            recent.push_back(entry);
            true
        }));
        let visible: Vec<Value> = recent.into_iter().collect();
        let next_cursor = visible
            .last()
            .map(|entry| json_int(entry.get("seq")))
            .unwrap_or(cursor);
        return json!({
            "node_id": node_id,
            "entries": visible,
            "next_cursor": next_cursor,
            "next_updated_at": Value::Null,
            "done": !active,
            "available": true,
        });
    }
    let mut entries: Vec<Value> = Vec::new();
    let mut has_more = false;
    emit_all(Box::new(|entry| {
        if entries.len() >= page_limit {
            has_more = true;
            return false;
        }
        entries.push(entry);
        true
    }));
    let next_cursor = entries
        .last()
        .map(|entry| json_int(entry.get("seq")))
        .unwrap_or(cursor);
    json!({
        "node_id": node_id,
        "entries": entries,
        "next_cursor": next_cursor,
        "next_updated_at": Value::Null,
        "done": (!has_more) && !active,
        "available": true,
    })
}

// ---------------------------------------------------------------------------
// Run attribution
// ---------------------------------------------------------------------------

fn value_is_none_or_null(map: &Map<String, Value>, key: &str) -> bool {
    match map.get(key) {
        None | Some(Value::Null) => true,
        Some(_) => false,
    }
}

/// True when a run is stalled under the default run timeout.
pub fn run_stalled(run: &Value, now: Option<f64>) -> bool {
    run_stalled_timeout(run, now, DEFAULT_RUN_TIMEOUT)
}

/// True when a run is stalled under an explicit timeout.
pub fn run_stalled_timeout(run: &Value, now: Option<f64>, run_timeout: f64) -> bool {
    let Some(map) = run.as_object() else {
        return false;
    };
    if map.get("stalled").is_some_and(truthy) {
        return true;
    }
    if !value_is_none_or_null(map, "ended_ts") || !value_is_none_or_null(map, "ended_at") {
        return false;
    }
    let started = epoch_value(map.get("started_ts")).or_else(|| epoch_value(map.get("started_at")));
    let Some(started) = started else {
        return false;
    };
    let moment = now.unwrap_or_else(unix_now);
    started < moment - (run_timeout + STALE_GRACE_SECONDS)
}

#[derive(Clone, Debug)]
pub struct RunWindow {
    pub run_id: Value,
    pub started: f64,
    pub ended: Option<f64>,
    pub stalled: bool,
    pub interrupted: bool,
}

/// Build run time windows, including stalled and interrupted state.
pub fn run_windows(runs: &[Value], now: Option<f64>, run_timeout: f64) -> Vec<RunWindow> {
    let mut windows = Vec::new();
    let moment = now.unwrap_or_else(unix_now);
    for run in runs {
        let Some(map) = run.as_object() else {
            continue;
        };
        let started =
            epoch_value(map.get("started_ts")).or_else(|| epoch_value(map.get("started_at")));
        let Some(started) = started else {
            continue;
        };
        let mut ended =
            epoch_value(map.get("ended_ts")).or_else(|| epoch_value(map.get("ended_at")));
        let stalled = run_stalled_timeout(run, Some(moment), run_timeout);
        if ended.is_none() && stalled {
            ended = Some(started + run_timeout + STALE_GRACE_SECONDS);
        }
        windows.push(RunWindow {
            run_id: map.get("run_id").cloned().unwrap_or(Value::Null),
            started,
            ended,
            stalled,
            interrupted: map.get("interrupted").is_some_and(truthy),
        });
    }
    windows.sort_by(|left, right| {
        left.started
            .partial_cmp(&right.started)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    windows
}

fn node_timestamp(node: &Value) -> Option<f64> {
    let map = node.as_object()?;
    epoch_value(map.get("started_at")).or_else(|| epoch_value(map.get("ended_at")))
}

fn window_contains(ts: f64, window: &RunWindow, windows: &[RunWindow], index: usize) -> bool {
    if ts < window.started {
        return false;
    }
    if let Some(ended) = window.ended {
        return ts <= ended;
    }
    if index + 1 < windows.len() {
        return ts < windows[index + 1].started;
    }
    true
}

fn in_run_window(ts: f64, window: &RunWindow, windows: &[RunWindow], index: usize) -> bool {
    if ts < window.started - RUN_START_SLACK {
        return false;
    }
    if let Some(ended) = window.ended {
        return ts <= ended;
    }
    if index + 1 < windows.len() {
        return ts < windows[index + 1].started;
    }
    true
}

/// Attach run ids to nodes by matching node timestamps to run windows.
pub fn attribute_runs(nodes: &mut [Value], runs: &[Value]) -> Vec<Value> {
    for node in nodes.iter_mut() {
        if let Some(map) = node.as_object_mut() {
            map.insert("run_id".into(), Value::Null);
        }
    }
    let windows = run_windows(runs, None, DEFAULT_RUN_TIMEOUT);
    if windows.is_empty() {
        return runs.to_vec();
    }
    for node in nodes.iter_mut() {
        let (is_root, ts) = {
            let Some(map) = node.as_object() else {
                continue;
            };
            if map.get("kind").and_then(Value::as_str) == Some("main")
                || value_is_none_or_null(map, "parent_id")
            {
                continue;
            }
            (false, node_timestamp(node))
        };
        let _ = is_root;
        let Some(ts) = ts else {
            continue;
        };
        let mut matched: Option<usize> = None;
        for (index, window) in windows.iter().enumerate() {
            if window_contains(ts, window, &windows, index) {
                matched = Some(index);
            }
        }
        if matched.is_none() {
            let mut nearest: Option<(f64, usize)> = None;
            for (index, window) in windows.iter().enumerate() {
                if !in_run_window(ts, window, &windows, index) {
                    continue;
                }
                let distance = (ts - window.started).abs();
                if nearest.is_none_or(|(best, _)| distance <= best) {
                    nearest = Some((distance, index));
                }
            }
            matched = nearest.map(|(_, index)| index);
        }
        if let Some(index) = matched
            && let Some(map) = node.as_object_mut()
        {
            map.insert("run_id".into(), windows[index].run_id.clone());
        }
    }
    runs.to_vec()
}

fn run_end_iso(run: &Value, node: &Value) -> Value {
    if let Some(map) = run.as_object() {
        if let Some(ended) = map.get("ended_ts")
            && !ended.is_null()
        {
            let iso = iso_value(ended);
            if truthy(&iso) {
                return iso;
            }
        }
        if let Some(ended_at) = map.get("ended_at") {
            let iso = iso_from_any(ended_at);
            if truthy(&iso) {
                return iso;
            }
        }
    }
    if let Some(map) = node.as_object() {
        if let Some(ended) = map.get("ended_at").filter(|value| truthy(value)) {
            return ended.clone();
        }
        if let Some(started) = map.get("started_at").filter(|value| truthy(value)) {
            return started.clone();
        }
    }
    Value::Null
}

/// Settle running/idle nodes from their matching run summary.
pub fn settle_nodes(nodes: &mut [Value], runs: &[Value]) -> Vec<Value> {
    let mut summaries: HashMap<String, Value> = HashMap::new();
    for run in runs {
        let Some(map) = run.as_object() else {
            continue;
        };
        let rid = map
            .get("run_id")
            .map(|value| json_str_or_empty(Some(value)))
            .unwrap_or_default();
        if !rid.is_empty() && !summaries.contains_key(&rid) {
            summaries.insert(rid, run.clone());
        }
    }
    if summaries.is_empty() {
        return runs.to_vec();
    }
    let now = unix_now();
    for node in nodes.iter_mut() {
        let (state, run_key, node_ended_truthy) = {
            let Some(map) = node.as_object() else {
                continue;
            };
            let Some(state) = map.get("state").and_then(Value::as_str).map(str::to_string) else {
                continue;
            };
            if state != "running" && state != "idle" {
                continue;
            }
            let run_key = map
                .get("run_id")
                .filter(|value| truthy(value))
                .map(json_str)
                .unwrap_or_default();
            let ended_truthy = map.get("ended_at").is_some_and(truthy);
            (state, run_key, ended_truthy)
        };
        let Some(run) = summaries.get(&run_key) else {
            continue;
        };
        let Some(run_map) = run.as_object() else {
            continue;
        };
        let unfinished = value_is_none_or_null(run_map, "ended_ts")
            && value_is_none_or_null(run_map, "ended_at");
        if unfinished && !run_stalled_timeout(run, Some(now), DEFAULT_RUN_TIMEOUT) {
            continue;
        }
        let interrupted = run_map.get("interrupted").is_some_and(truthy);
        if state == "running" {
            let ended = run_end_iso(run, node);
            if let Some(map) = node.as_object_mut() {
                map.insert(
                    "state".into(),
                    Value::String(if interrupted {
                        "cancelled".to_string()
                    } else {
                        "idle".to_string()
                    }),
                );
                map.insert("ended_at".into(), ended);
            }
        } else if interrupted && !node_ended_truthy {
            let ended = run_end_iso(run, node);
            if let Some(map) = node.as_object_mut() {
                map.insert("state".into(), Value::String("cancelled".to_string()));
                map.insert("ended_at".into(), ended);
            }
        }
    }
    runs.to_vec()
}

/// Name each session root after the run that opened it (runs are newest
/// first, so the last match is the oldest), prefixed with the session's run
/// range (`#1–#10 · `) so rotated sessions opened by the same request stay
/// distinguishable, and fill a missing model from the session's runs.
fn label_roots(nodes: &mut [Value], runs: &[Value]) {
    for node in nodes.iter_mut() {
        let Some(map) = node.as_object_mut() else {
            continue;
        };
        if map.get("kind").and_then(Value::as_str) != Some("main") {
            continue;
        }
        let Some(id) = map.get("id").and_then(Value::as_str).map(str::to_string) else {
            continue;
        };
        let session_runs: Vec<&Value> = runs
            .iter()
            .filter(|run| run.get("session_id").and_then(Value::as_str) == Some(id.as_str()))
            .collect();
        let Some(oldest) = session_runs.last() else {
            continue;
        };
        let label = ["label", "trigger"]
            .iter()
            .find_map(|key| {
                oldest
                    .get(*key)
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|text| !text.is_empty())
            })
            .map(|text| clip_str(text, 80));
        let index_of = |run: &&Value| run.get("index").and_then(Value::as_i64).filter(|i| *i > 0);
        let range = match (
            session_runs.iter().filter_map(index_of).min(),
            session_runs.iter().filter_map(index_of).max(),
        ) {
            (Some(lo), Some(hi)) if lo == hi => Some(format!("#{lo}")),
            (Some(lo), Some(hi)) => Some(format!("#{lo}–#{hi}")),
            _ => None,
        };
        let name = match (range, label) {
            (Some(range), Some(label)) => Some(format!("{range} · {label}")),
            (range, label) => label.or(range),
        };
        if let Some(name) = name {
            map.insert("name".into(), Value::String(name));
        }
        if map.get("model").is_none_or(|value| !truthy(value))
            && let Some(model) = session_runs
                .iter()
                .find_map(|run| run.get("model").and_then(real_model))
        {
            map.insert("model".into(), Value::String(model));
        }
    }
}

// ---------------------------------------------------------------------------
// Public activity API
// ---------------------------------------------------------------------------

fn latest_run_session(task_id: Option<&str>, card_id: &str, state_root: &Path) -> Option<String> {
    let key = match task_id {
        Some(value) if !value.is_empty() => value.to_string(),
        _ => card_id.to_string(),
    };
    let journal = Journal::new(state_root, DEFAULT_RUN_TIMEOUT);
    let runs = journal.list_runs(&key);
    for run in runs {
        let Some(map) = run.as_object() else {
            continue;
        };
        let session = map
            .get("session_id")
            .map(|value| json_str_or_empty(Some(value)))
            .unwrap_or_default();
        let session = session.trim().to_string();
        if !session.is_empty() {
            return Some(session);
        }
    }
    None
}

fn candidate_sessions(effective_session: Option<&str>, runs: &[Value]) -> Vec<String> {
    let mut sessions: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut add = |raw: Option<&str>| {
        if let Some(session) = raw.map(str::trim).filter(|value| !value.is_empty())
            && seen.insert(session.to_string())
        {
            sessions.push(session.to_string());
        }
    };
    add(effective_session);
    for run in runs {
        let session = run
            .get("session_id")
            .map(|value| json_str_or_empty(Some(value)))
            .unwrap_or_default();
        add(Some(session.as_str()));
    }
    sessions
}

fn build_all_sessions(
    sessions: &[String],
    effective_session: Option<&str>,
    active: bool,
    mut build: impl FnMut(&str, bool) -> (Vec<Value>, bool),
) -> (Vec<Value>, bool) {
    let mut nodes: Vec<Value> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut available = false;
    for session in sessions {
        let session_active = active && Some(session.as_str()) == effective_session;
        let (tree_nodes, tree_available) = build(session, session_active);
        available = available || tree_available;
        for node in tree_nodes {
            if nodes.len() >= MAX_NODES {
                break;
            }
            let id = node
                .get("id")
                .map(|value| json_str_or_empty(Some(value)))
                .unwrap_or_default();
            if seen.insert(id) {
                nodes.push(node);
            }
        }
    }
    (nodes, available)
}

fn build_activity_inner(
    card_id: &str,
    session_id: Option<&str>,
    agent_name: &str,
    state_root: &Path,
    logs_dir: &Path,
    active: bool,
    task_id: Option<&str>,
    oc_db_override: Option<&Path>,
) -> Value {
    let mut runs: Vec<Value> = Vec::new();
    if let Some(task_id) = task_id.filter(|value| !value.is_empty()) {
        let journal = Journal::new(state_root, DEFAULT_RUN_TIMEOUT);
        runs = journal.list_runs(task_id);
    }
    let agent = normalize_agent(agent_name);
    let effective_session = session_id
        .filter(|value| !value.is_empty())
        .map(str::to_string)
        .or_else(|| latest_run_session(task_id, card_id, state_root));
    let effective_session = effective_session.as_deref();
    let sessions = candidate_sessions(effective_session, &runs);
    let (mut nodes, available) = match agent.as_str() {
        "opencode" => {
            let db_path = oc_db_override
                .map(Path::to_path_buf)
                .unwrap_or_else(opencode_db_path);
            build_all_sessions(
                &sessions,
                effective_session,
                active,
                |sid, session_active| oc_build_at(&db_path, Some(sid), session_active),
            )
        }
        "claude" => build_all_sessions(
            &sessions,
            effective_session,
            active,
            |sid, session_active| {
                claude_build(Some(sid), session_active, state_root, logs_dir, task_id)
            },
        ),
        "agy" => build_all_sessions(
            &sessions,
            effective_session,
            active,
            |sid, session_active| agy_build(Some(sid), session_active, logs_dir),
        ),
        _ => (Vec::new(), false),
    };
    attribute_runs(&mut nodes, &runs);
    settle_nodes(&mut nodes, &runs);
    label_roots(&mut nodes, &runs);

    if nodes.is_empty() {
        let live = active && effective_session.is_some();
        let mut root = empty_root(
            card_id,
            effective_session,
            agent_name,
            false,
            if live { "running" } else { "unknown" },
        );
        if live && let Some(map) = root.as_object_mut() {
            map.insert("has_transcript".into(), Value::Bool(true));
        }
        return json!({
            "card_id": card_id,
            "runs": runs,
            "nodes": vec![root],
            "available": false,
        });
    }

    if active
        && let Some(session) = effective_session
        && !nodes
            .iter()
            .any(|node| node.get("id").and_then(Value::as_str) == Some(session))
    {
        let mut root = empty_root(card_id, Some(session), agent_name, false, "running");
        if let Some(map) = root.as_object_mut() {
            map.insert("has_transcript".into(), Value::Bool(true));
        }
        nodes.insert(0, root);
    }

    if let Some(latest) = runs.first_mut() {
        let stalled = run_stalled(latest, None);
        let root_running = nodes
            .first()
            .and_then(|node| node.get("state"))
            .and_then(Value::as_str)
            == Some("running");
        if let Some(map) = latest.as_object_mut() {
            let status = map.get("status");
            let status_text = status.and_then(Value::as_str);
            let is_terminal = matches!(status_text, Some("failed") | Some("cancelled"));
            let running = (active && !stalled && !is_terminal)
                || (!stalled
                    && root_running
                    && (status_text == Some("running") || value_is_none_or_null(map, "status")));
            if running {
                map.insert("status".into(), Value::String("running".to_string()));
            }
        }
    }
    if active
        && let Some(root) = nodes.first_mut()
        && let Some(map) = root.as_object_mut()
    {
        let is_effective = effective_session
            .is_none_or(|session| map.get("id").and_then(Value::as_str) == Some(session));
        let terminal = matches!(
            map.get("state").and_then(Value::as_str),
            Some("completed") | Some("failed") | Some("cancelled")
        );
        if is_effective && !terminal {
            map.insert("state".into(), Value::String("running".to_string()));
        }
    }
    json!({
        "card_id": card_id,
        "runs": runs,
        "nodes": nodes,
        "available": available,
    })
}

/// Fill `cost_usd` for nodes whose provider reports none (Claude logs carry
/// tokens only) from the same pricing table the audit uses, so every
/// provider's nodes show a cost.
pub fn estimate_node_costs(activity: &mut Value, env: &HashMap<String, String>) {
    let Some(nodes) = activity.get_mut("nodes").and_then(Value::as_array_mut) else {
        return;
    };
    for node in nodes {
        if node.get("cost_usd").is_some_and(|value| !value.is_null()) {
            continue;
        }
        let Some(model) = node
            .get("model")
            .and_then(Value::as_str)
            .map(str::to_string)
        else {
            continue;
        };
        let tokens = &node["tokens"];
        let count = |key: &str| tokens.get(key).and_then(Value::as_i64).unwrap_or(0);
        let usage = crate::providers::common::ModelUsage {
            model,
            input_tokens: count("input"),
            output_tokens: count("output"),
            cache_read_tokens: count("cache_read"),
            cache_write_tokens: count("cache_write"),
            reported_cost_usd: None,
        };
        if let Some(cost) = crate::providers::common::estimate_model_cost_usd(&usage, env)
            && let Some(map) = node.as_object_mut()
        {
            map.insert("cost_usd".into(), json_number(cost));
        }
    }
}

/// Return the run history and agent tree for one card (`build_activity`).
pub fn build_activity(
    card_id: &str,
    session_id: Option<&str>,
    agent_name: &str,
    state_root: &Path,
    logs_dir: &Path,
    active: bool,
    task_id: Option<&str>,
    _live: Option<&LiveTranscriptStore>,
) -> Value {
    build_activity_inner(
        card_id, session_id, agent_name, state_root, logs_dir, active, task_id, None,
    )
}

// ---------------------------------------------------------------------------
// Live (in-memory) transcript merge
// ---------------------------------------------------------------------------

/// Adapter for the provider's live transcript store (and test fakes).
pub trait LiveSource {
    fn snapshot(&self, session_id: &str) -> Vec<Value>;
    fn is_live(&self, session_id: &str) -> bool;
}

impl LiveSource for LiveTranscriptStore {
    fn snapshot(&self, session_id: &str) -> Vec<Value> {
        LiveTranscriptStore::snapshot(self, session_id)
    }

    fn is_live(&self, session_id: &str) -> bool {
        LiveTranscriptStore::is_live(self, session_id)
    }
}

fn live_entry(item: &Value) -> Value {
    let mut entry = match item {
        Value::Object(map) => Value::Object(map.clone()),
        _ => json!({}),
    };
    let seq = json_int(entry.get("seq"));
    if let Some(map) = entry.as_object_mut() {
        let key = match map.get("key").filter(|value| truthy(value)) {
            Some(value) => json_str(value),
            None => seq.to_string(),
        };
        map.insert("seq".into(), Value::from(seq));
        map.insert("key".into(), Value::String(key));
        let text = clip_value(map.get("text").unwrap_or(&Value::Null), MAX_ENTRY_TEXT);
        map.insert("text".into(), Value::String(text));
        let summary = match map.get("summary") {
            Some(value) if !value.is_null() => clip_value(value, MAX_ENTRY_SUMMARY),
            _ => {
                let raw = json_str_or_empty(map.get("text"));
                let line = first_line(&raw, MAX_ENTRY_SUMMARY);
                clip_str(&line, MAX_ENTRY_SUMMARY)
            }
        };
        map.insert("summary".into(), Value::String(summary));
        map.insert("live".into(), Value::Bool(true));
    }
    entry
}

fn normalize_live_text(value: Option<&Value>) -> String {
    let raw = json_str_or_empty(value);
    raw.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn live_duplicates_canonical(entry: &Value, canonical: &[Value], agent: Option<&str>) -> bool {
    if agent != Some("claude") {
        return false;
    }
    let live_text = normalize_live_text(entry.get("text"));
    if live_text.is_empty() {
        return false;
    }
    let kind = json_str_or_empty(entry.get("kind"));
    for stored in canonical {
        if json_str_or_empty(stored.get("kind")) != kind {
            continue;
        }
        let stored_text = normalize_live_text(stored.get("text"));
        if stored_text.is_empty() {
            continue;
        }
        if stored_text == live_text || live_text.starts_with(&stored_text) {
            return true;
        }
    }
    false
}

/// Upsert live entries into a transcript page by `key`.
fn merge_live(
    entries: &[Value],
    node_id: &str,
    agent: Option<&str>,
    live: Option<&dyn LiveSource>,
) -> Vec<Value> {
    let mut merged: Vec<Value> = entries
        .iter()
        .filter(|entry| entry.is_object())
        .cloned()
        .collect();
    let Some(store) = live else {
        return merged;
    };
    let snapshot = store.snapshot(node_id);
    if snapshot.is_empty() {
        return merged;
    }
    let canonical = merged.clone();
    let mut index: HashMap<String, usize> = HashMap::new();
    for (pos, entry) in merged.iter().enumerate() {
        if let Some(key) = entry.get("key").filter(|value| truthy(value)) {
            index.insert(json_str(key), pos);
        }
    }
    for item in &snapshot {
        if !item.is_object() {
            continue;
        }
        let entry = live_entry(item);
        let key = entry
            .get("key")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        if let Some(&pos) = index.get(&key) {
            merged[pos] = entry;
            continue;
        }
        if live_duplicates_canonical(&entry, &canonical, agent) {
            continue;
        }
        index.insert(key, merged.len());
        merged.push(entry);
    }
    merged.sort_by_key(|entry| json_int(entry.get("seq")));
    merged
}

fn with_live(page: &mut Value, node_id: &str, agent: Option<&str>, live: Option<&dyn LiveSource>) {
    let live_flag = live.is_some_and(|store| store.is_live(node_id));
    if let Some(map) = page.as_object_mut() {
        map.insert("live".into(), Value::Bool(live_flag));
    }
    let entries: Vec<Value> = page
        .get("entries")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let mut merged = entries;
    if live_flag || merged.is_empty() {
        merged = merge_live(&merged, node_id, agent, live);
        if let Some(map) = page.as_object_mut() {
            map.insert("entries".into(), Value::Array(merged.clone()));
        }
    }
    if live_flag
        && !merged.is_empty()
        && let Some(map) = page.as_object_mut()
    {
        map.insert("available".into(), Value::Bool(true));
        map.insert("done".into(), Value::Bool(false));
    }
}

// ---------------------------------------------------------------------------
// Transcripts
// ---------------------------------------------------------------------------

fn empty_transcript(node_id: &str, after: i64) -> Value {
    json!({
        "node_id": node_id,
        "entries": [],
        "next_cursor": after.max(0),
        "next_updated_at": Value::Null,
        "done": true,
        "available": false,
        "live": false,
    })
}

#[derive(Clone, Debug)]
struct PartRow {
    rid: i64,
    ordinal: Value,
    ptype: Value,
    pdata: Value,
    ptime: Value,
    pupdated: Value,
    mid: String,
}

fn map_part_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<PartRow> {
    Ok(PartRow {
        rid: json_int(Some(&value_at(row, 0))),
        ordinal: value_at(row, 1),
        ptype: value_at(row, 2),
        pdata: value_at(row, 3),
        ptime: value_at(row, 4),
        pupdated: value_at(row, 5),
        mid: json_str(&value_at(row, 6)),
    })
}

fn query_parts<P: rusqlite::Params>(
    conn: &Connection,
    sql: &str,
    params: P,
) -> rusqlite::Result<Vec<PartRow>> {
    let mut stmt = conn.prepare(sql)?;
    let rows = stmt.query_map(params, map_part_row)?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row?);
    }
    Ok(out)
}

fn parse_part(raw: &Value) -> Value {
    if raw.is_object() {
        return raw.clone();
    }
    let Value::String(text) = raw else {
        return json!({});
    };
    match serde_json::from_str::<Value>(text) {
        Ok(value) if value.is_object() => value,
        _ => json!({}),
    }
}

fn tool_state_text(state: &Map<String, Value>) -> String {
    if let Some(Value::Array(content)) = state.get("content") {
        let mut parts = Vec::new();
        for item in content {
            match item {
                Value::Object(map) => {
                    if let Some(text) = map.get("text").filter(|value| truthy(value)) {
                        parts.push(json_str(text));
                    }
                }
                Value::String(text) => parts.push(text.clone()),
                _ => {}
            }
        }
        if !parts.is_empty() {
            return parts.join("\n");
        }
    }
    if let Some(output) = state.get("output") {
        match output {
            Value::String(text) if !text.is_empty() => return text.clone(),
            Value::Object(_) | Value::Array(_) => return json_dumps(output),
            _ => {}
        }
    }
    if let Some(inp) = state.get("input") {
        match inp {
            Value::Object(_) | Value::Array(_) => return json_dumps(inp),
            _ => return json_str_or_empty(Some(inp)),
        }
    }
    String::new()
}

fn tool_input_hint(inp: Option<&Value>) -> String {
    match inp {
        Some(Value::Object(map)) => {
            for key in [
                "description",
                "command",
                "filePath",
                "file_path",
                "path",
                "pattern",
                "url",
                "prompt",
            ] {
                if let Some(value) = map.get(key).filter(|value| truthy(value)) {
                    let text = json_str(value).replace('\n', " ");
                    return clip_str(&text, 120);
                }
            }
            clip_str(&json_dumps(inp.unwrap()), 120)
        }
        Some(value) => clip_str(&json_str_or_empty(Some(value)), 120),
        None => String::new(),
    }
}

fn oc_transcript_at(
    db_path: &Path,
    node_id: &str,
    after: i64,
    limit: i64,
    active: bool,
    root_session: Option<&str>,
    tail: bool,
    updated_after: Option<i64>,
) -> Value {
    let Some(conn) = connect_ro(db_path) else {
        return empty_transcript(node_id, after);
    };
    match oc_transcript_query(
        &conn,
        node_id,
        after,
        limit,
        active,
        root_session,
        tail,
        updated_after,
    ) {
        Ok(page) => page,
        Err(_) => empty_transcript(node_id, after),
    }
}

fn oc_transcript_query(
    conn: &Connection,
    node_id: &str,
    after: i64,
    limit: i64,
    active: bool,
    root_session: Option<&str>,
    tail: bool,
    updated_after: Option<i64>,
) -> rusqlite::Result<Value> {
    let exists: Option<i64> = conn
        .query_row(
            "SELECT 1 FROM session_v2 WHERE id = ? LIMIT 1",
            params![node_id],
            |row| row.get(0),
        )
        .optional()?;
    if exists.is_none() {
        return Ok(empty_transcript(node_id, after));
    }
    let page_limit = limit.max(1);
    let cursor = after.max(0);
    let mut has_more = false;
    let mut update_rows: Vec<PartRow> = Vec::new();
    let mut update_has_more = false;
    let next_updated_at: Value;
    let mut rows: Vec<PartRow>;
    if tail {
        let sql = format!("{PART_SELECT} WHERE sp.session_id = ? ORDER BY sp.rowid DESC LIMIT ?");
        rows = query_parts(conn, &sql, params![node_id, page_limit])?;
        rows.reverse();
        next_updated_at = if rows.is_empty() {
            Value::Null
        } else {
            let value = rows
                .iter()
                .map(|row| json_int(Some(&row.pupdated)))
                .max()
                .unwrap_or(0);
            Value::from(value)
        };
    } else {
        let sql = format!(
            "{PART_SELECT} WHERE sp.session_id = ? AND sp.rowid > ? ORDER BY sp.rowid LIMIT ?"
        );
        rows = query_parts(conn, &sql, params![node_id, cursor, page_limit + 1])?;
        has_more = rows.len() as i64 > page_limit;
        if has_more {
            rows.truncate(page_limit as usize);
        }
        if let Some(updated_after) = updated_after {
            let sql = format!(
                "{PART_SELECT} WHERE sp.session_id = ? AND sp.rowid <= ? AND sp.time_updated >= ? \
                 ORDER BY sp.time_updated, sp.rowid LIMIT ?"
            );
            let threshold = updated_after.saturating_sub(UPDATE_OVERLAP_MS).max(0);
            update_rows = query_parts(
                conn,
                &sql,
                params![node_id, cursor, threshold, page_limit + 1],
            )?;
            update_has_more = update_rows.len() as i64 > page_limit;
            if update_has_more {
                update_rows.truncate(page_limit as usize);
            }
        }
        let scanned_empty = rows.is_empty() && update_rows.is_empty();
        if !scanned_empty {
            let mut max_value: Option<i64> = None;
            for row in rows.iter().chain(update_rows.iter()) {
                let value = json_int(Some(&row.pupdated));
                max_value = Some(match max_value {
                    Some(current) => current.max(value),
                    None => value,
                });
            }
            next_updated_at = Value::from(max_value.unwrap_or(0));
        } else {
            next_updated_at = updated_after.map(Value::from).unwrap_or(Value::Null);
        }
    }
    let forward_last_rid = rows.last().map(|row| row.rid);
    let mut merged: BTreeMap<i64, PartRow> = BTreeMap::new();
    for row in update_rows {
        merged.insert(row.rid, row);
    }
    for row in rows {
        merged.insert(row.rid, row);
    }
    let mut entries: Vec<Value> = Vec::new();
    for row in merged.into_values() {
        let data = parse_part(&row.pdata);
        let data_map = data.as_object();
        let ptype_raw = if truthy(&row.ptype) {
            row.ptype.clone()
        } else {
            data_map
                .and_then(|map| map.get("type"))
                .filter(|value| truthy(value))
                .cloned()
                .unwrap_or(Value::Null)
        };
        let ptype = if truthy(&ptype_raw) {
            json_str(&ptype_raw)
        } else {
            String::new()
        }
        .trim()
        .to_lowercase();
        if ptype != "text" && ptype != "reasoning" && ptype != "tool" {
            continue;
        }
        let key = format!("{}:{}", row.mid, json_str(&row.ordinal));
        let ts = iso_from_any(&row.ptime);
        if ptype == "tool" {
            let empty_state = Map::new();
            let state = data_map
                .and_then(|map| map.get("state"))
                .and_then(Value::as_object)
                .unwrap_or(&empty_state);
            let tool = data_map
                .and_then(|map| map.get("name").filter(|value| truthy(value)))
                .or_else(|| data_map.and_then(|map| map.get("tool").filter(|value| truthy(value))))
                .map(json_str)
                .unwrap_or_else(|| "tool".to_string());
            let status = state
                .get("status")
                .filter(|value| truthy(value))
                .map(json_str)
                .unwrap_or_default();
            let status = status.trim().to_string();
            let status = if status.is_empty() {
                None
            } else {
                Some(status)
            };
            let text = tool_state_text(state);
            let summary = if state.get("input").is_some_and(truthy) {
                format!("{tool}: {}", tool_input_hint(state.get("input")))
            } else {
                tool.clone()
            };
            entries.push(make_entry(
                row.rid,
                &ts,
                "tool",
                "tool",
                &Value::String(text),
                Some(tool),
                status,
                Some(summary),
                Some(key),
            ));
        } else {
            let text = data_map
                .and_then(|map| map.get("text").filter(|value| truthy(value)))
                .or_else(|| {
                    data_map.and_then(|map| map.get("content").filter(|value| truthy(value)))
                })
                .cloned()
                .unwrap_or_else(|| Value::String(String::new()));
            entries.push(make_entry(
                row.rid,
                &ts,
                "assistant",
                &ptype,
                &text,
                None,
                None,
                None,
                Some(key),
            ));
        }
    }
    let running = active && (root_session == Some(node_id) || oc_session_live(conn, node_id));
    if tail {
        let next_cursor = entries
            .last()
            .map(|entry| json_int(entry.get("seq")))
            .unwrap_or(cursor);
        return Ok(json!({
            "node_id": node_id,
            "entries": entries,
            "next_cursor": next_cursor,
            "next_updated_at": next_updated_at,
            "done": !running,
            "available": true,
        }));
    }
    let next_cursor = forward_last_rid.unwrap_or(cursor);
    Ok(json!({
        "node_id": node_id,
        "entries": entries,
        "next_cursor": next_cursor,
        "next_updated_at": next_updated_at,
        "done": (!has_more) && (!update_has_more) && !running,
        "available": true,
    }))
}

fn read_transcript_inner(
    card_id: &str,
    node_id_raw: &str,
    agent_name: &str,
    state_root: &Path,
    logs_dir: &Path,
    active: bool,
    after: i64,
    limit: i64,
    task_id: Option<&str>,
    session_id: Option<&str>,
    tail: bool,
    updated_after: Option<i64>,
    live: Option<&dyn LiveSource>,
    oc_db_override: Option<&Path>,
) -> Value {
    let Some(node) = safe_node_id(Some(node_id_raw)) else {
        return empty_transcript(node_id_raw, after);
    };
    let raw_limit = if limit == 0 { DEFAULT_LIMIT } else { limit };
    let page_limit = raw_limit.clamp(1, MAX_LIMIT);
    let agent = normalize_agent(agent_name);
    let provider = matches!(agent.as_str(), "opencode" | "claude" | "agy");
    let root_session = if provider {
        session_id
            .filter(|value| !value.is_empty())
            .map(str::to_string)
            .or_else(|| latest_run_session(task_id, card_id, state_root))
    } else {
        None
    };
    let node = if provider && node == "main" {
        root_session.clone().unwrap_or(node)
    } else {
        node
    };
    let mut page = match agent.as_str() {
        "opencode" => {
            let db_path = oc_db_override
                .map(Path::to_path_buf)
                .unwrap_or_else(opencode_db_path);
            oc_transcript_at(
                &db_path,
                &node,
                after,
                page_limit,
                active,
                root_session.as_deref(),
                tail,
                updated_after,
            )
        }
        "claude" => {
            let run_key = task_id.filter(|value| !value.is_empty()).unwrap_or(card_id);
            let runs = Journal::new(state_root, DEFAULT_RUN_TIMEOUT).list_runs(run_key);
            let candidates = candidate_sessions(root_session.as_deref(), &runs);
            let owning_root = claude_owning_root(&node, &candidates, task_id, state_root, logs_dir)
                .or_else(|| root_session.clone());
            let node_active = active && owning_root.as_deref() == root_session.as_deref();
            claude_transcript(
                &node,
                owning_root.as_deref(),
                task_id,
                after,
                page_limit,
                tail,
                node_active,
                state_root,
                logs_dir,
            )
        }
        "agy" => {
            let run_key = task_id.filter(|value| !value.is_empty()).unwrap_or(card_id);
            let runs = Journal::new(state_root, DEFAULT_RUN_TIMEOUT).list_runs(run_key);
            let candidates = candidate_sessions(root_session.as_deref(), &runs);
            agy_transcript(
                &node,
                &candidates,
                after,
                page_limit,
                tail,
                active,
                logs_dir,
            )
        }
        _ => empty_transcript(&node, after),
    };
    with_live(&mut page, &node, Some(agent.as_str()), live);
    page
}

/// Return a page of transcript entries for one activity node (`read_transcript`).
#[allow(clippy::too_many_arguments)]
pub fn read_transcript(
    card_id: &str,
    node_id: &str,
    agent_name: &str,
    state_root: &Path,
    logs_dir: &Path,
    active: bool,
    after: i64,
    limit: i64,
    task_id: Option<&str>,
    session_id: Option<&str>,
    tail: bool,
    updated_after: Option<i64>,
    live: Option<&LiveTranscriptStore>,
) -> Value {
    read_transcript_inner(
        card_id,
        node_id,
        agent_name,
        state_root,
        logs_dir,
        active,
        after,
        limit,
        task_id,
        session_id,
        tail,
        updated_after,
        live.map(|store| store as &dyn LiveSource),
        None,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    fn make_opencode_db(path: &Path) {
        let conn = Connection::open(path).unwrap();
        conn.execute_batch(
            "CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                parent_id TEXT,
                title TEXT,
                agent TEXT,
                model TEXT,
                cost REAL DEFAULT 0 NOT NULL,
                tokens_input INTEGER DEFAULT 0 NOT NULL,
                tokens_output INTEGER DEFAULT 0 NOT NULL,
                tokens_reasoning INTEGER DEFAULT 0 NOT NULL,
                tokens_cache_read INTEGER DEFAULT 0 NOT NULL,
                tokens_cache_write INTEGER DEFAULT 0 NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                time_busy INTEGER,
                time_idle INTEGER,
                idle_outcome TEXT
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                type TEXT NOT NULL,
                seq INTEGER NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE session_part (
                message_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                type TEXT NOT NULL,
                call_id TEXT,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (message_id, ordinal)
            );
            CREATE TABLE account (id TEXT PRIMARY KEY, email TEXT, access_token TEXT);",
        )
        .unwrap();
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO session_v2 (id, project_id, parent_id, title, agent, model, cost, \
             tokens_input, tokens_output, tokens_cache_read, tokens_cache_write, \
             time_created, time_updated, time_busy, time_idle, idle_outcome) \
             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            params![
                "ses_root",
                "proj",
                Option::<String>::None,
                "Main task",
                Option::<String>::None,
                r#"{"id":"deepseek-v4.1-flash","providerID":"opencode-go"}"#,
                0.25,
                100,
                20,
                300,
                4,
                now,
                now + 1000,
                now + 10,
                now + 900,
                "succeeded"
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO session_v2 (id, project_id, parent_id, title, agent, model, cost, \
             tokens_input, tokens_output, tokens_cache_read, tokens_cache_write, \
             time_created, time_updated, time_busy, time_idle, idle_outcome) \
             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            params![
                "ses_child",
                "proj",
                "ses_root",
                "Explore code",
                "explore",
                r#"{"id":"deepseek-v4.1-flash","providerID":"opencode-go"}"#,
                0.1,
                50,
                10,
                60,
                0,
                now + 100,
                now + 500,
                now + 200,
                Option::<i64>::None,
                Option::<String>::None
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO account (id, email, access_token) VALUES ('a1','x@example.com','SEKRET_TOKEN')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) \
             VALUES (?,?,?,?,?,?,?)",
            params!["msg_1", "ses_root", "assistant", 1, now + 200, now + 200, "{}"],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) \
             VALUES (?,?,?,?,?,?,?)",
            params!["msg_2", "ses_root", "assistant", 2, now + 300, now + 300, "{}"],
        )
        .unwrap();
        let parts: Vec<(&str, &str, i64, &str, Option<&str>, i64, String)> = vec![
            (
                "msg_1",
                "ses_root",
                0,
                "text",
                None,
                now + 210,
                json!({"type": "text", "text": "hello"}).to_string(),
            ),
            (
                "msg_1",
                "ses_root",
                1,
                "reasoning",
                None,
                now + 220,
                json!({"type": "reasoning", "text": "thinking"}).to_string(),
            ),
            (
                "msg_1",
                "ses_root",
                2,
                "tool",
                Some("call_1"),
                now + 230,
                json!({
                    "type": "tool",
                    "name": "bash",
                    "state": {
                        "status": "completed",
                        "input": {"command": "ls"},
                        "content": [{"type": "text", "text": "a\nb"}],
                    }
                })
                .to_string(),
            ),
            (
                "msg_2",
                "ses_root",
                0,
                "text",
                None,
                now + 310,
                json!({"type": "text", "text": "done"}).to_string(),
            ),
        ];
        for (message_id, session_id, ordinal, ptype, call_id, created, data) in parts {
            conn.execute(
                "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, \
                 time_created, time_updated, data) VALUES (?,?,?,?,?,?,?,?)",
                params![
                    message_id, session_id, ordinal, ptype, call_id, created, created, data
                ],
            )
            .unwrap();
        }
    }

    fn insert_oc_session(
        conn: &Connection,
        id: &str,
        parent_id: Option<&str>,
        title: &str,
        agent: Option<&str>,
        created_ms: i64,
        busy_ms: i64,
        idle_ms: i64,
        outcome: &str,
    ) {
        conn.execute(
            "INSERT INTO session_v2 (id, project_id, parent_id, title, agent, model, cost, \
             tokens_input, tokens_output, tokens_cache_read, tokens_cache_write, \
             time_created, time_updated, time_busy, time_idle, idle_outcome) \
             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            params![
                id,
                "proj",
                parent_id,
                title,
                agent,
                r#"{"id":"deepseek-v4.1-flash","providerID":"opencode-go"}"#,
                0.0,
                10,
                5,
                0,
                0,
                created_ms,
                idle_ms,
                busy_ms,
                idle_ms,
                outcome
            ],
        )
        .unwrap();
    }

    fn write_run_journal(
        state: &Path,
        task_id: &str,
        session_id: &str,
        run_id: &str,
        started_ts: f64,
        ended_ts: Option<f64>,
    ) {
        let dir = state.join("runs").join(task_id).join(session_id);
        fs::create_dir_all(&dir).unwrap();
        let mut lines = vec![json!({
            "seq": 1,
            "ts": started_ts,
            "run_id": run_id,
            "type": "run.started",
            "task_id": task_id,
            "session_id": session_id,
            "agent": "opencode",
        })];
        if let Some(ended_ts) = ended_ts {
            lines.push(json!({
                "seq": 2,
                "ts": ended_ts,
                "run_id": run_id,
                "type": "run.finished",
                "status": "DONE",
            }));
        }
        let text = lines
            .iter()
            .map(|value| value.to_string())
            .collect::<Vec<_>>()
            .join("\n")
            + "\n";
        fs::write(dir.join("events.jsonl"), text).unwrap();
    }

    struct FakeLive {
        snapshots: HashMap<String, Vec<Value>>,
        live: bool,
    }

    impl FakeLive {
        fn new(snapshots: HashMap<String, Vec<Value>>, live: bool) -> Self {
            Self { snapshots, live }
        }
    }

    impl LiveSource for FakeLive {
        fn snapshot(&self, session_id: &str) -> Vec<Value> {
            self.snapshots.get(session_id).cloned().unwrap_or_default()
        }

        fn is_live(&self, _session_id: &str) -> bool {
            self.live
        }
    }

    fn live_part(key: &str, seq: i64, text: &str) -> Value {
        json!({
            "seq": seq,
            "key": key,
            "ts": "2026-01-01T00:00:05.000Z",
            "role": "assistant",
            "kind": "text",
            "text": text,
            "summary": text.lines().next().unwrap_or(""),
            "tool": null,
            "status": null,
            "done": false,
            "live": true,
        })
    }

    fn base_paths(dir: &Path) -> (PathBuf, PathBuf) {
        (dir.join("state"), dir.join("logs"))
    }

    #[test]
    fn build_activity_tree_and_security() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let (state, logs) = base_paths(dir.path());
        let result = build_activity_inner(
            "card-1",
            Some("ses_root"),
            "opencode",
            &state,
            &logs,
            false,
            None,
            Some(&db),
        );
        assert_eq!(result["card_id"], "card-1");
        assert_eq!(result["available"], true);
        let nodes = result["nodes"].as_array().unwrap();
        assert_eq!(nodes.len(), 2);
        let root = &nodes[0];
        let child = &nodes[1];
        assert_eq!(root["id"], "ses_root");
        assert_eq!(root["kind"], "main");
        assert_eq!(root["role"], "main");
        assert_eq!(root["skills_used"], json!([]));
        assert_eq!(child["skills_used"], json!([]));
        assert_eq!(root["state"], "completed");
        assert_eq!(root["model"], "opencode-go/deepseek-v4.1-flash");
        assert_eq!(root["tokens"]["input"], 100);
        assert_eq!(root["tokens"]["output"], 20);
        assert_eq!(root["tokens"]["cache_read"], 300);
        assert_eq!(root["tokens"]["cache_write"], 4);
        assert_eq!(root["cost_usd"], 0.25);
        assert_eq!(root["has_transcript"], true);
        assert!(root["started_at"].as_str().unwrap().ends_with('Z'));
        assert_eq!(child["id"], "ses_child");
        assert_eq!(child["parent_id"], "ses_root");
        assert_eq!(child["kind"], "subagent");
        assert_eq!(child["role"], "explore");
        assert_eq!(child["state"], "idle");
        assert!(!result.to_string().contains("SEKRET_TOKEN"));
    }

    #[test]
    fn oc_subagent_role_falls_back_to_subagent_when_agent_missing() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let conn = Connection::open(&db).unwrap();
        conn.execute(
            "UPDATE session_v2 SET agent = NULL WHERE id = 'ses_child'",
            [],
        )
        .unwrap();
        drop(conn);
        let (state, logs) = base_paths(dir.path());
        let result = build_activity_inner(
            "card-1",
            Some("ses_root"),
            "opencode",
            &state,
            &logs,
            false,
            None,
            Some(&db),
        );
        let nodes = result["nodes"].as_array().unwrap();
        assert_eq!(nodes[1]["kind"], "subagent");
        assert_eq!(nodes[1]["role"], "subagent");
    }

    #[test]
    fn opencode_skills_used_are_filtered_per_node() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let conn = Connection::open(&db).unwrap();
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) \
             VALUES (?,?,?,?,?,?,?)",
            params!["msg_child", "ses_child", "assistant", 1, now + 400, now + 400, "{}"],
        )
        .unwrap();
        let parts = vec![
            (
                "msg_1",
                "ses_root",
                10,
                "tool",
                json!({
                    "type": "tool",
                    "name": "Skill",
                    "state": {
                        "status": "completed",
                        "input": {"id": "alpha", "skill": "ignored"}
                    }
                })
                .to_string(),
            ),
            (
                "msg_1",
                "ses_root",
                11,
                "tool",
                json!({
                    "type": "tool",
                    "tool": "skill",
                    "state": {"status": "DONE", "input": {"name": "beta"}}
                })
                .to_string(),
            ),
            (
                "msg_2",
                "ses_root",
                10,
                "tool",
                json!({
                    "type": "tool",
                    "name": "skill",
                    "state": {"status": "", "input": {"id": " alpha "}}
                })
                .to_string(),
            ),
            (
                "msg_2",
                "ses_root",
                11,
                "tool",
                json!({
                    "type": "tool",
                    "name": "skill",
                    "state": {"status": "completed", "input": {"skill": "  gamma  "}}
                })
                .to_string(),
            ),
            (
                "msg_2",
                "ses_root",
                12,
                "tool",
                json!({
                    "type": "tool",
                    "name": "skill",
                    "state": {"status": "error", "input": {"id": "failed"}}
                })
                .to_string(),
            ),
            (
                "msg_2",
                "ses_root",
                13,
                "tool",
                json!({
                    "type": "tool",
                    "name": "skill",
                    "state": {"status": "running", "input": {"id": "running"}}
                })
                .to_string(),
            ),
            ("msg_2", "ses_root", 14, "tool", "not json".to_string()),
            (
                "msg_2",
                "ses_root",
                15,
                "text",
                json!({
                    "type": "text",
                    "name": "skill",
                    "state": {"status": "completed", "input": {"id": "not-a-tool"}}
                })
                .to_string(),
            ),
            (
                "msg_child",
                "ses_child",
                0,
                "tool",
                json!({
                    "type": "tool",
                    "name": "skill",
                    "state": {"status": "completed", "input": {"skill": "child-skill"}}
                })
                .to_string(),
            ),
        ];
        for (message_id, session_id, ordinal, ptype, data) in parts {
            conn.execute(
                "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, \
                 time_created, time_updated, data) VALUES (?,?,?,?,?,?,?,?)",
                params![
                    message_id,
                    session_id,
                    ordinal,
                    ptype,
                    Option::<String>::None,
                    now + 500,
                    now + 500,
                    data
                ],
            )
            .unwrap();
        }
        drop(conn);
        let (state, logs) = base_paths(dir.path());
        let result = build_activity_inner(
            "card-1",
            Some("ses_root"),
            "opencode",
            &state,
            &logs,
            false,
            None,
            Some(&db),
        );
        let nodes = result["nodes"].as_array().unwrap();
        let root = nodes.iter().find(|node| node["id"] == "ses_root").unwrap();
        let child = nodes.iter().find(|node| node["id"] == "ses_child").unwrap();
        assert_eq!(root["skills_used"], json!(["alpha", "beta", "gamma"]));
        assert_eq!(child["skills_used"], json!(["child-skill"]));
    }

    #[test]
    fn claude_skills_used_are_filtered_per_node() {
        let dir = tempfile::tempdir().unwrap();
        let (state, logs) = base_paths(dir.path());
        fs::create_dir_all(&logs).unwrap();
        let main_lines = [
            "not json".to_string(),
            json!({
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "call_1", "name": "Skill", "input": {"skill": " /brainstorming "}},
                        {"type": "tool_use", "id": "call_2", "name": "skill", "input": {"name": "from-name", "id": "from-id"}},
                        {"type": "tool_use", "id": "call_3", "name": "SKILL", "input": {"id": "from-id"}},
                        {"type": "tool_use", "id": "call_4", "name": "skill", "input": {"command": "/cmd-skill"}},
                        {"type": "tool_use", "id": "call_fail", "name": "skill", "input": {"skill": "failed-skill"}},
                        {"type": "tool_use", "id": "call_5", "name": "skill", "input": {"skill": "brainstorming"}}
                    ]
                }
            })
            .to_string(),
            json!({
                "type": "user",
                "timestamp": "2026-01-01T00:00:02Z",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "call_fail", "is_error": true}
                    ]
                }
            })
            .to_string(),
        ];
        fs::write(logs.join("ses_skills.jsonl"), main_lines.join("\n") + "\n").unwrap();
        let project_dir = dir
            .path()
            .join("state/task-card-s/projects/proj/ses_skills/subagents");
        fs::create_dir_all(&project_dir).unwrap();
        fs::write(
            project_dir.join("agent-sub1.jsonl"),
            json!({
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:03Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "s1", "name": "Skill", "input": {"skill": "sub-skill"}}
                    ]
                }
            })
            .to_string()
                + "\n",
        )
        .unwrap();
        let result = build_activity_inner(
            "card-s",
            Some("ses_skills"),
            "claude",
            &state,
            &logs,
            false,
            Some("card-s"),
            None,
        );
        let nodes = result["nodes"].as_array().unwrap();
        let main = nodes
            .iter()
            .find(|node| node["id"] == "ses_skills")
            .unwrap();
        let sub = nodes
            .iter()
            .find(|node| node["id"] == "agent-sub1")
            .unwrap();
        assert_eq!(
            main["skills_used"],
            json!(["brainstorming", "from-name", "from-id", "cmd-skill"])
        );
        assert_eq!(sub["skills_used"], json!(["sub-skill"]));

        fs::write(logs.join("ses_empty.jsonl"), "not json\n").unwrap();
        let empty = build_activity_inner(
            "card-s",
            Some("ses_empty"),
            "claude",
            &state,
            &logs,
            false,
            None,
            None,
        );
        assert_eq!(empty["nodes"][0]["skills_used"], json!([]));
    }

    #[test]
    fn build_activity_active_marks_root_and_live_child_running() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let (state, logs) = base_paths(dir.path());
        let result = build_activity_inner(
            "card-1",
            Some("ses_root"),
            "opencode",
            &state,
            &logs,
            true,
            Some("card-1"),
            Some(&db),
        );
        let nodes = result["nodes"].as_array().unwrap();
        assert_eq!(nodes[0]["state"], "running");
        assert!(nodes[0]["ended_at"].is_null());
        assert_eq!(nodes[1]["state"], "running");
        assert!(nodes[1]["ended_at"].is_null());
    }

    #[test]
    fn build_activity_missing_provider_degrades_to_empty_root() {
        let dir = tempfile::tempdir().unwrap();
        let (state, logs) = base_paths(dir.path());
        let result = build_activity_inner(
            "card-2",
            Some("ses_root"),
            "opencode",
            &state,
            &logs,
            false,
            None,
            Some(&dir.path().join("missing.db")),
        );
        assert_eq!(result["available"], false);
        let nodes = result["nodes"].as_array().unwrap();
        assert_eq!(nodes.len(), 1);
        assert_eq!(nodes[0]["id"], "ses_root");
        assert_eq!(nodes[0]["role"], "main");
        assert_eq!(nodes[0]["has_transcript"], false);
        assert_eq!(nodes[0]["available"], false);
        assert_eq!(nodes[0]["state"], "unknown");
    }

    #[test]
    fn activity_resolves_session_from_latest_run_when_footer_missing() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let (state, logs) = base_paths(dir.path());
        let journal = Journal::new(&state, DEFAULT_RUN_TIMEOUT);
        journal.start_run(&crate::repository::journal::RunStart {
            task_id: "card-j",
            agent: "opencode",
            session_id: Some("ses_root"),
            ..Default::default()
        });
        let result = build_activity_inner(
            "card-j",
            None,
            "opencode",
            &state,
            &logs,
            false,
            Some("card-j"),
            Some(&db),
        );
        assert_eq!(result["available"], true);
        assert_eq!(result["nodes"][0]["id"], "ses_root");
    }

    #[test]
    fn activity_live_fallback_root_uses_resolved_session() {
        let dir = tempfile::tempdir().unwrap();
        let (state, logs) = base_paths(dir.path());
        let missing = dir.path().join("missing.db");
        let journal = Journal::new(&state, DEFAULT_RUN_TIMEOUT);
        journal.start_run(&crate::repository::journal::RunStart {
            task_id: "card-live",
            agent: "opencode",
            session_id: Some("ses_live"),
            ..Default::default()
        });
        let result = build_activity_inner(
            "card-live",
            None,
            "opencode",
            &state,
            &logs,
            true,
            Some("card-live"),
            Some(&missing),
        );
        let nodes = result["nodes"].as_array().unwrap();
        assert_eq!(nodes.len(), 1);
        assert_eq!(nodes[0]["id"], "ses_live");
        assert_eq!(nodes[0]["state"], "running");
        assert_eq!(nodes[0]["has_transcript"], true);

        let unresolved = build_activity_inner(
            "card-none",
            None,
            "opencode",
            &state,
            &logs,
            true,
            Some("card-none"),
            Some(&missing),
        );
        let root = &unresolved["nodes"][0];
        assert_eq!(root["id"], "main");
        assert_eq!(root["state"], "unknown");
        assert_eq!(root["has_transcript"], false);
    }

    #[test]
    fn activity_includes_rotated_journal_sessions() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let base_sec: f64 = 1_700_000_000.0;
        let base_ms: i64 = 1_700_000_000_000;
        let conn = Connection::open(&db).unwrap();
        insert_oc_session(
            &conn,
            "ses_old",
            None,
            "Old task",
            Some("build"),
            base_ms,
            base_ms,
            base_ms + 50_000,
            "succeeded",
        );
        insert_oc_session(
            &conn,
            "ses_old_child",
            Some("ses_old"),
            "Old explore",
            Some("explore"),
            base_ms + 1_000,
            base_ms + 1_000,
            base_ms + 40_000,
            "succeeded",
        );
        insert_oc_session(
            &conn,
            "ses_new",
            None,
            "New task",
            Some("build"),
            base_ms + 100_000,
            base_ms + 100_000,
            base_ms + 150_000,
            "succeeded",
        );
        insert_oc_session(
            &conn,
            "ses_new_child",
            Some("ses_new"),
            "New explore",
            Some("explore"),
            base_ms + 110_000,
            base_ms + 110_000,
            base_ms + 140_000,
            "succeeded",
        );
        drop(conn);
        let (state, logs) = base_paths(dir.path());
        write_run_journal(
            &state,
            "card-rot",
            "ses_old",
            "card-rot/ses_old/r-old",
            base_sec,
            Some(base_sec + 50.0),
        );
        write_run_journal(
            &state,
            "card-rot",
            "ses_new",
            "card-rot/ses_new/r-new",
            base_sec + 100.0,
            Some(base_sec + 150.0),
        );
        let result = build_activity_inner(
            "card-rot",
            None,
            "opencode",
            &state,
            &logs,
            true,
            Some("card-rot"),
            Some(&db),
        );
        assert_eq!(result["available"], true);
        let nodes = result["nodes"].as_array().unwrap();
        let by_id = |id: &str| nodes.iter().find(|node| node["id"] == id).unwrap();
        let old_root = by_id("ses_old");
        let old_child = by_id("ses_old_child");
        let new_child = by_id("ses_new_child");
        assert_eq!(old_root["kind"], "main");
        assert_eq!(old_child["kind"], "subagent");
        assert_eq!(old_child["parent_id"], "ses_old");
        assert_eq!(new_child["parent_id"], "ses_new");
        assert_eq!(old_child["run_id"], "card-rot/ses_old/r-old");
        assert_eq!(new_child["run_id"], "card-rot/ses_new/r-new");
        assert_ne!(old_root["state"], "running");
        assert_ne!(old_child["state"], "running");
        let new_pos = nodes
            .iter()
            .position(|node| node["id"] == "ses_new")
            .unwrap();
        let old_pos = nodes
            .iter()
            .position(|node| node["id"] == "ses_old")
            .unwrap();
        assert!(new_pos < old_pos);
    }

    #[test]
    fn build_activity_includes_live_effective_root_when_old_sessions_remain() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let base_sec: f64 = 1_700_000_000.0;
        let base_ms: i64 = 1_700_000_000_000;
        let conn = Connection::open(&db).unwrap();
        insert_oc_session(
            &conn,
            "ses_old",
            None,
            "Old task",
            Some("build"),
            base_ms,
            base_ms,
            base_ms + 50_000,
            "succeeded",
        );
        insert_oc_session(
            &conn,
            "ses_old_child",
            Some("ses_old"),
            "Old explore",
            Some("explore"),
            base_ms + 1_000,
            base_ms + 1_000,
            base_ms + 40_000,
            "succeeded",
        );
        drop(conn);
        let (state, logs) = base_paths(dir.path());
        write_run_journal(
            &state,
            "card-live-root",
            "ses_old",
            "card-live-root/ses_old/r-old",
            base_sec,
            Some(base_sec + 50.0),
        );
        let result = build_activity_inner(
            "card-live-root",
            Some("ses_rotated"),
            "opencode",
            &state,
            &logs,
            true,
            Some("card-live-root"),
            Some(&db),
        );
        assert_eq!(result["available"], true);
        let nodes = result["nodes"].as_array().unwrap();
        let root = &nodes[0];
        assert_eq!(root["id"], "ses_rotated");
        assert_eq!(root["state"], "running");
        assert_eq!(root["has_transcript"], true);
        let old_root = nodes.iter().find(|node| node["id"] == "ses_old").unwrap();
        let old_child = nodes
            .iter()
            .find(|node| node["id"] == "ses_old_child")
            .unwrap();
        assert_eq!(old_root["state"], "completed");
        assert_eq!(old_child["state"], "completed");
        assert_eq!(old_child["parent_id"], "ses_old");
    }

    fn read_oc(
        db: &Path,
        node: &str,
        active: bool,
        after: i64,
        limit: i64,
        tail: bool,
        updated_after: Option<i64>,
        live: Option<&dyn LiveSource>,
    ) -> Value {
        let dir = tempfile::tempdir().unwrap();
        let (state, logs) = base_paths(dir.path());
        read_transcript_inner(
            "card-1",
            node,
            "opencode",
            &state,
            &logs,
            active,
            after,
            limit,
            None,
            Some("ses_root"),
            tail,
            updated_after,
            live,
            Some(db),
        )
    }

    #[test]
    fn read_transcript_cursor_and_limit() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let page = read_oc(&db, "ses_root", false, 0, 200, false, None, None);
        assert_eq!(page["available"], true);
        let kinds: Vec<&str> = page["entries"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| entry["kind"].as_str().unwrap())
            .collect();
        assert_eq!(kinds, vec!["text", "reasoning", "tool", "text"]);
        let entries = page["entries"].as_array().unwrap();
        assert_eq!(entries[2]["tool"], "bash");
        assert_eq!(entries[2]["status"], "completed");
        assert!(entries[2]["text"].as_str().unwrap().contains("a\nb"));
        assert_eq!(page["next_cursor"], 4);
        assert_eq!(entries[3]["seq"], page["next_cursor"]);
        assert_eq!(page["done"], true);
        assert_eq!(entries[0]["key"], "msg_1:0");
        assert_eq!(entries[1]["key"], "msg_1:1");

        let tail = read_oc(&db, "ses_root", false, 2, 200, false, None, None);
        let seqs: Vec<i64> = tail["entries"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| entry["seq"].as_i64().unwrap())
            .collect();
        assert_eq!(seqs, vec![3, 4]);

        let empty = read_oc(&db, "ses_root", false, 4, 200, false, None, None);
        assert!(empty["entries"].as_array().unwrap().is_empty());
        assert_eq!(empty["next_cursor"], 4);

        let one = read_oc(&db, "ses_root", false, 0, 1, false, None, None);
        assert_eq!(one["entries"].as_array().unwrap().len(), 1);
        assert_eq!(one["done"], false);
        assert_eq!(one["next_cursor"], 1);
    }

    #[test]
    fn read_transcript_tail_returns_newest_entries_ascending() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let page = read_oc(&db, "ses_root", false, 0, 2, true, None, None);
        let seqs: Vec<i64> = page["entries"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| entry["seq"].as_i64().unwrap())
            .collect();
        assert_eq!(seqs, vec![3, 4]);
        assert_eq!(page["next_cursor"], 4);
        assert_eq!(page["done"], true);
        assert!(page["next_updated_at"].is_i64());

        let live = read_oc(&db, "ses_root", true, 0, 2, true, None, None);
        assert_eq!(live["done"], false);
    }

    #[test]
    fn read_transcript_rejects_bad_node_and_unknown_session() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let bad = read_oc(&db, "../etc/passwd", false, 0, 200, false, None, None);
        assert_eq!(bad["available"], false);
        let missing = read_oc(&db, "ses_missing", false, 0, 200, false, None, None);
        assert_eq!(missing["available"], false);
        assert!(missing["entries"].as_array().unwrap().is_empty());
    }

    #[test]
    fn transcript_synthetic_main_node_resolves_to_root_session() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let (state, logs) = base_paths(dir.path());
        let journal = Journal::new(&state, DEFAULT_RUN_TIMEOUT);
        journal.start_run(&crate::repository::journal::RunStart {
            task_id: "card-1",
            agent: "opencode",
            session_id: Some("ses_root"),
            ..Default::default()
        });
        let page = read_transcript_inner(
            "card-1",
            "main",
            "opencode",
            &state,
            &logs,
            false,
            0,
            200,
            Some("card-1"),
            None,
            false,
            None,
            None,
            Some(&db),
        );
        assert_eq!(page["node_id"], "ses_root");
        assert_eq!(page["available"], true);
        assert_eq!(page["entries"].as_array().unwrap().len(), 4);

        let child = read_transcript_inner(
            "card-1",
            "ses_child",
            "opencode",
            &state,
            &logs,
            false,
            0,
            200,
            Some("card-1"),
            None,
            false,
            None,
            None,
            Some(&db),
        );
        assert_eq!(child["node_id"], "ses_child");

        let (claude_state, claude_logs) = base_paths(&dir.path().join("claude"));
        fs::create_dir_all(&claude_logs).unwrap();
        fs::write(
            claude_logs.join("ses_claude.jsonl"),
            json!({
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}
            })
            .to_string()
                + "\n",
        )
        .unwrap();
        let claude_page = read_transcript_inner(
            "card-c",
            "main",
            "claude",
            &claude_state,
            &claude_logs,
            false,
            0,
            200,
            None,
            Some("ses_claude"),
            false,
            None,
            None,
            None,
        );
        assert_eq!(claude_page["node_id"], "ses_claude");
        assert_eq!(claude_page["available"], true);
        assert_eq!(claude_page["entries"].as_array().unwrap().len(), 1);
    }

    #[test]
    fn transcript_resolves_old_claude_session_nodes() {
        let dir = tempfile::tempdir().unwrap();
        let (state, logs) = base_paths(dir.path());
        fs::create_dir_all(&logs).unwrap();
        let base_sec: f64 = 1_700_000_000.0;
        write_run_journal(
            &state,
            "card-oldrot",
            "ses_old",
            "card-oldrot/ses_old/r-old",
            base_sec,
            Some(base_sec + 50.0),
        );
        write_run_journal(
            &state,
            "card-oldrot",
            "ses_new",
            "card-oldrot/ses_new/r-new",
            base_sec + 100.0,
            Some(base_sec + 150.0),
        );
        let project = dir.path().join("state/task-card-oldrot/projects/proj");
        fs::create_dir_all(project.join("ses_old/subagents")).unwrap();
        fs::write(
            project.join("ses_old.jsonl"),
            json!({
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "old main"}]
                }
            })
            .to_string()
                + "\n",
        )
        .unwrap();
        fs::write(
            project.join("ses_old/subagents/agent-old.jsonl"),
            json!({
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:02Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "old sub"}]
                }
            })
            .to_string()
                + "\n",
        )
        .unwrap();
        let root_page = read_transcript_inner(
            "card-oldrot",
            "ses_old",
            "claude",
            &state,
            &logs,
            true,
            0,
            200,
            Some("card-oldrot"),
            Some("ses_new"),
            false,
            None,
            None,
            None,
        );
        assert_eq!(root_page["available"], true);
        assert_eq!(root_page["entries"][0]["text"], "old main");
        assert_eq!(root_page["done"], true);
        let sub_page = read_transcript_inner(
            "card-oldrot",
            "agent-old",
            "claude",
            &state,
            &logs,
            true,
            0,
            200,
            Some("card-oldrot"),
            Some("ses_new"),
            false,
            None,
            None,
            None,
        );
        assert_eq!(sub_page["available"], true);
        assert_eq!(sub_page["entries"][0]["text"], "old sub");
        assert_eq!(sub_page["done"], true);
    }

    #[test]
    fn transcript_live_only_session_is_available_and_not_done() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let (state, logs) = base_paths(dir.path());
        let mut snapshots = HashMap::new();
        snapshots.insert(
            "ses_live".to_string(),
            vec![live_part("live:0", 1_000_000_000_000, "streaming")],
        );
        let store = FakeLive::new(snapshots, true);
        let page = read_transcript_inner(
            "card-live",
            "main",
            "opencode",
            &state,
            &logs,
            true,
            0,
            200,
            Some("card-live"),
            Some("ses_live"),
            false,
            None,
            Some(&store),
            Some(&db),
        );
        assert_eq!(page["node_id"], "ses_live");
        assert_eq!(page["live"], true);
        assert_eq!(page["available"], true);
        assert_eq!(page["done"], false);
        let entries = page["entries"].as_array().unwrap();
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0]["key"], "live:0");
    }

    #[test]
    fn transcript_done_reflects_child_liveness_and_active_root() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        // Fixture child has time_idle=NULL -> live during an active run.
        let child_live = read_oc(&db, "ses_child", true, 0, 200, false, None, None);
        assert_eq!(child_live["available"], true);
        assert_eq!(child_live["done"], false);
        // Root is forced live by the card's active run even after its last row.
        let root_live = read_oc(&db, "ses_root", true, 1_000_000_000, 200, false, None, None);
        assert_eq!(root_live["available"], true);
        assert!(root_live["entries"].as_array().unwrap().is_empty());
        assert_eq!(root_live["done"], false);
        // Ended child with idle_outcome null and time_idle set is done.
        let conn = Connection::open(&db).unwrap();
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "UPDATE session_v2 SET time_busy = ?, time_idle = ? WHERE id = ?",
            params![now + 200, now + 800, "ses_child"],
        )
        .unwrap();
        drop(conn);
        let child_done = read_oc(&db, "ses_child", true, 0, 200, false, None, None);
        assert_eq!(child_done["available"], true);
        assert_eq!(child_done["done"], true);
    }

    #[test]
    fn in_place_part_update_is_returned_without_advancing_cursor() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let baseline = read_oc(&db, "ses_root", false, 0, 200, false, None, None);
        let reasoning = baseline["entries"]
            .as_array()
            .unwrap()
            .iter()
            .find(|entry| entry["kind"] == "reasoning")
            .unwrap()
            .clone();
        assert_eq!(reasoning["text"], "thinking");
        let baseline_cursor = baseline["next_cursor"].as_i64().unwrap();
        let baseline_updated = baseline["next_updated_at"].as_i64().unwrap();
        let new_updated: i64 = 1_700_000_000_000 + 220 + 1000;
        let conn = Connection::open(&db).unwrap();
        conn.execute(
            "UPDATE session_part SET data = ?, time_updated = ? WHERE message_id = ? AND ordinal = ?",
            params![
                json!({"type": "reasoning", "text": "thinking much more"}).to_string(),
                new_updated,
                "msg_1",
                1
            ],
        )
        .unwrap();
        drop(conn);
        let updated = read_oc(
            &db,
            "ses_root",
            false,
            baseline_cursor,
            200,
            false,
            Some(baseline_updated),
            None,
        );
        assert_eq!(updated["available"], true);
        let entries = updated["entries"].as_array().unwrap();
        let found = entries
            .iter()
            .find(|entry| entry["seq"] == reasoning["seq"])
            .unwrap();
        assert_eq!(found["text"], "thinking much more");
        assert_eq!(updated["next_cursor"], baseline_cursor);
        assert!(updated["next_updated_at"].as_i64().unwrap() >= new_updated);
        let legacy = read_oc(
            &db,
            "ses_root",
            false,
            baseline_cursor,
            200,
            false,
            None,
            None,
        );
        assert!(legacy["entries"].as_array().unwrap().is_empty());
        assert_eq!(legacy["next_cursor"], baseline_cursor);
        let tail = read_oc(&db, "ses_root", false, 0, 200, true, None, None);
        assert!(tail["next_updated_at"].is_i64());
    }

    #[test]
    fn live_merge_upserts_and_never_advances_cursor() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let baseline = read_oc(&db, "ses_root", false, 0, 200, false, None, None);
        let mut snapshots = HashMap::new();
        snapshots.insert(
            "ses_root".to_string(),
            vec![
                live_part("msg_1:1", 5_000_000_000, "thinking much further"),
                live_part("msg_2:0", 1_000_000_000_000, "done"),
                live_part("live:extra", 1_000_000_000_001, "not yet stored"),
            ],
        );
        let store = FakeLive::new(snapshots, true);
        let page = read_oc(&db, "ses_root", false, 0, 200, false, None, Some(&store));
        assert_eq!(page["live"], true);
        assert_eq!(page["next_cursor"], baseline["next_cursor"]);
        let entries = page["entries"].as_array().unwrap();
        assert_eq!(entries.len(), 5);
        let keys: Vec<&str> = entries
            .iter()
            .map(|entry| entry["key"].as_str().unwrap())
            .collect();
        assert_eq!(keys.iter().filter(|key| **key == "msg_1:1").count(), 1);
        assert_eq!(keys[0], "msg_1:0");
        assert_eq!(keys[4], "live:extra");
        let reasoning = entries
            .iter()
            .find(|entry| entry["key"] == "msg_1:1")
            .unwrap();
        assert_eq!(reasoning["text"], "thinking much further");
        assert_eq!(reasoning["live"], true);
        let seqs: Vec<i64> = entries
            .iter()
            .map(|entry| entry["seq"].as_i64().unwrap())
            .collect();
        let mut sorted = seqs.clone();
        sorted.sort();
        assert_eq!(seqs, sorted);
    }

    #[test]
    fn live_text_is_capped() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let huge = "x".repeat(MAX_ENTRY_TEXT + 500);
        let mut snapshots = HashMap::new();
        snapshots.insert(
            "ses_root".to_string(),
            vec![live_part("live:huge", 1_000_000_000_000, &huge)],
        );
        let store = FakeLive::new(snapshots, true);
        let page = read_oc(&db, "ses_root", false, 0, 200, false, None, Some(&store));
        let entry = page["entries"]
            .as_array()
            .unwrap()
            .iter()
            .find(|entry| entry["key"] == "live:huge")
            .unwrap();
        let text = entry["text"].as_str().unwrap();
        assert_eq!(text.chars().count(), MAX_ENTRY_TEXT);
        assert!(text.ends_with('…'));
    }

    #[test]
    fn no_live_store_leaves_page_unchanged() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        make_opencode_db(&db);
        let page = read_oc(&db, "ses_root", false, 0, 200, false, None, None);
        assert_eq!(page["live"], false);
        let keys: Vec<&str> = page["entries"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| entry["key"].as_str().unwrap())
            .collect();
        assert_eq!(keys, vec!["msg_1:0", "msg_1:1", "msg_1:2", "msg_2:0"]);
        assert!(
            page["entries"]
                .as_array()
                .unwrap()
                .iter()
                .all(|entry| entry["live"] == false)
        );
    }

    #[test]
    fn live_dedupe_claude_only() {
        let canonical = |seq: i64, kind: &str, text: &str| json!({"seq": seq, "key": format!("claude:{seq}"), "kind": kind, "text": text, "live": false});
        let merge = |entries: Vec<Value>, live: Value, agent: &str| {
            let mut snapshots = HashMap::new();
            snapshots.insert("ses_x".to_string(), vec![live]);
            let store = FakeLive::new(snapshots, true);
            merge_live(&entries, "ses_x", Some(agent), Some(&store))
        };
        let merged = merge(
            vec![canonical(1, "text", "hello   world")],
            live_part("claude:0", 1_000_000_000_000, "hello world"),
            "claude",
        );
        assert_eq!(merged.len(), 1);
        assert_eq!(merged[0]["live"], false);

        let mut prefix_live = live_part("claude:0", 1_000_000_000_000, "I will list the files");
        prefix_live["kind"] = json!("reasoning");
        let merged = merge(
            vec![canonical(1, "reasoning", "I will list")],
            prefix_live,
            "claude",
        );
        assert_eq!(merged.len(), 1);

        let merged = merge(
            vec![canonical(1, "text", "finished output")],
            live_part("claude:0", 1_000_000_000_000, "brand new output"),
            "claude",
        );
        let keys: Vec<&str> = merged
            .iter()
            .map(|entry| entry["key"].as_str().unwrap())
            .collect();
        assert_eq!(keys, vec!["claude:1", "claude:0"]);
        assert_eq!(merged[1]["live"], true);

        let mut tool_live = live_part("claude:0", 1_000_000_000_000, "tool output");
        tool_live["kind"] = json!("tool");
        let merged = merge(vec![canonical(1, "tool", "")], tool_live, "claude");
        assert_eq!(merged.len(), 2);

        let merged = merge(
            vec![canonical(1, "text", "same text")],
            live_part("m:0", 1_000_000_000_000, "same text"),
            "opencode",
        );
        assert_eq!(merged.len(), 2);
    }

    #[test]
    fn claude_task_lives_drive_subagent_state_and_times() {
        let objects = vec![
            json!({"type": "system", "subtype": "task_started", "task_id": "a1", "written_at": "T1"}),
            json!({"type": "system", "subtype": "task_started", "task_id": "a2", "written_at": "T2"}),
            json!({"type": "system", "subtype": "task_progress", "task_id": "a1", "written_at": "T3"}),
            json!({"type": "system", "subtype": "task_updated", "task_id": "a1",
                "patch": {"status": "completed"}, "written_at": "T4"}),
            json!({"type": "system", "subtype": "task_notification", "task_id": "a1",
                "status": "completed", "written_at": "T5"}),
            json!({"type": "system", "subtype": "task_started", "task_id": "a3", "written_at": "T6"}),
            json!({"type": "system", "subtype": "task_notification", "task_id": "a3",
                "status": "failed", "written_at": "T7"}),
        ];
        let lives = claude_task_lives(&objects);
        let stale = || json!({"state": "idle", "started_at": "T0", "ended_at": "T0"});

        let mut done = stale();
        apply_task_life(&mut done, &lives["a1"], true);
        assert_eq!(done["state"], "completed");
        assert_eq!(done["started_at"], "T1");
        assert_eq!(done["ended_at"], "T4");

        let mut live = stale();
        apply_task_life(&mut live, &lives["a2"], true);
        assert_eq!(live["state"], "running");
        assert_eq!(live["started_at"], "T2");
        assert!(live["ended_at"].is_null());

        let mut orphan = stale();
        apply_task_life(&mut orphan, &lives["a2"], false);
        assert_eq!(orphan["state"], "idle");

        let mut failed = stale();
        apply_task_life(&mut failed, &lives["a3"], false);
        assert_eq!(failed["state"], "failed");
        assert_eq!(failed["ended_at"], "T7");
    }

    #[test]
    fn oc_plain_title_drops_the_subagent_suffix() {
        assert_eq!(
            oc_plain_title("Redesign PDF (@general subagent)"),
            "Redesign PDF"
        );
        assert_eq!(oc_plain_title("Plain title"), "Plain title");
        assert_eq!(
            oc_plain_title("Why (@ two words subagent)"),
            "Why (@ two words subagent)"
        );
    }

    #[test]
    fn claude_subagent_is_named_by_its_task_description() {
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("agent-a1.jsonl");
        fs::write(&log, "").unwrap();
        fs::write(
            dir.path().join("agent-a1.meta.json"),
            json!({"agentType": "general-purpose", "description": "Redesign LB PDF"}).to_string(),
        )
        .unwrap();
        assert_eq!(
            claude_subagent_description(&log).as_deref(),
            Some("Redesign LB PDF")
        );
        assert_eq!(
            claude_subagent_description(&dir.path().join("agent-none.jsonl")),
            None
        );
    }

    #[test]
    fn estimate_node_costs_preserves_reported_costs() {
        let env = HashMap::new();
        let mut activity = json!({"nodes": [
            {"model": "test-model", "cost_usd": null, "tokens": {"input": 3, "output": 4}},
            {"model": "test-model", "cost_usd": 9.5, "tokens": {"input": 3}},
            {"model": null, "cost_usd": null, "tokens": {}},
        ]});
        estimate_node_costs(&mut activity, &env);
        assert!(activity["nodes"][0]["cost_usd"].is_null());
        assert_eq!(activity["nodes"][1]["cost_usd"], 9.5);
        assert!(activity["nodes"][2]["cost_usd"].is_null());
    }

    #[test]
    fn label_roots_prefixes_each_session_with_its_run_range() {
        let mut nodes = vec![
            json!({"id": "s1", "kind": "main", "name": "```openui"}),
            json!({"id": "s2", "kind": "main", "name": "API Error: 400"}),
            json!({"id": "c1", "kind": "subagent", "parent_id": "s1", "name": "child"}),
        ];
        // Newest first, as the journal lists them.
        let runs = vec![
            json!({"session_id": "s2", "index": 3, "label": "Plan — retry"}),
            json!({"session_id": "s1", "index": 2, "label": "Follow-up — more"}),
            json!({"session_id": "s1", "index": 1, "label": "Plan — list ALBs"}),
        ];
        label_roots(&mut nodes, &runs);
        assert_eq!(nodes[0]["name"], "#1–#2 · Plan — list ALBs");
        assert_eq!(nodes[1]["name"], "#3 · Plan — retry");
        assert_eq!(nodes[2]["name"], "child");
    }

    #[test]
    fn claude_stream_log_main_node_ignores_interleaved_subagent_events() {
        let dir = tempfile::tempdir().unwrap();
        let (state, logs) = base_paths(dir.path());
        fs::create_dir_all(&logs).unwrap();
        let lines = [
            json!({"type": "system", "subtype": "init"}),
            json!({
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {"role": "assistant", "model": "claude-main",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                    "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}
            }),
            json!({
                "type": "user",
                "timestamp": "2026-01-01T00:00:02Z",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "a.txt\nb.txt"}]}
            }),
            json!({
                "type": "user",
                "parent_tool_use_id": "toolu_sub",
                "timestamp": "2026-01-01T00:00:03Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "Goal: subagent prompt"}]}
            }),
            json!({
                "type": "assistant",
                "parent_tool_use_id": "toolu_sub",
                "timestamp": "2026-01-01T00:00:04Z",
                "message": {"role": "assistant", "model": "claude-sub",
                    "usage": {"input_tokens": 1000, "output_tokens": 1000},
                    "content": [{"type": "text", "text": "sub work"}]}
            }),
            json!({
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:05Z",
                "message": {"role": "assistant", "model": "<synthetic>",
                    "content": [{"type": "text", "text": "API Error: 400"}]}
            }),
            json!({"type": "result", "is_error": false}),
        ];
        fs::write(
            logs.join("ses_stream.jsonl"),
            lines
                .iter()
                .map(Value::to_string)
                .collect::<Vec<_>>()
                .join("\n")
                + "\n",
        )
        .unwrap();
        let run_dir = state.join("runs").join("card-s").join("ses_stream");
        fs::create_dir_all(&run_dir).unwrap();
        fs::write(
            run_dir.join("events.jsonl"),
            json!({"seq": 1, "ts": 1767225600.0, "run_id": "card-s/ses_stream/r1",
                "type": "run.started", "task_id": "card-s", "session_id": "ses_stream",
                "agent": "claude", "label": "Plan — List public ALBs"})
            .to_string()
                + "\n",
        )
        .unwrap();
        let result = build_activity_inner(
            "card-s",
            Some("ses_stream"),
            "claude",
            &state,
            &logs,
            false,
            Some("card-s"),
            None,
        );
        let main = result["nodes"]
            .as_array()
            .unwrap()
            .iter()
            .find(|node| node["id"] == "ses_stream")
            .unwrap()
            .clone();
        assert_eq!(main["name"], "#1 · Plan — List public ALBs");
        assert_eq!(main["model"], "claude-main");
        assert_eq!(main["tokens"]["input"], 10);
        assert_eq!(main["tokens"]["output"], 5);
        assert_eq!(main["started_at"], "2026-01-01T00:00:01Z");
        assert_eq!(main["ended_at"], "2026-01-01T00:00:05Z");

        let page = claude_transcript(
            "ses_stream",
            Some("ses_stream"),
            Some("card-s"),
            0,
            100,
            false,
            false,
            &state,
            &logs,
        );
        let entries = page["entries"].as_array().unwrap();
        assert!(entries.iter().all(|entry| entry["text"] != "sub work"));
        let result_entry = entries
            .iter()
            .find(|entry| entry["kind"] == "tool_result")
            .unwrap();
        assert_eq!(result_entry["tool"], "Bash result");
        assert_eq!(result_entry["summary"], "a.txt");
        let call = entries
            .iter()
            .find(|entry| entry["tool"] == "Bash")
            .unwrap();
        assert!(call["status"].is_null());
    }

    #[test]
    fn claude_transcript_nodes_entries_and_cursor() {
        let dir = tempfile::tempdir().unwrap();
        let (state, logs) = base_paths(dir.path());
        fs::create_dir_all(&logs).unwrap();
        let main = logs.join("ses_claude.jsonl");
        let main_lines = [
            json!({
                "type": "user",
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "Do work"}]}
            }),
            json!({
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                    "content": [
                        {"type": "text", "text": "Working"},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}
                    ]
                }
            }),
        ];
        fs::write(
            &main,
            main_lines
                .iter()
                .map(|value| value.to_string())
                .collect::<Vec<_>>()
                .join("\n")
                + "\n",
        )
        .unwrap();
        let sub = logs.join("agent-abc123.jsonl");
        fs::write(
            &sub,
            json!({
                "type": "user",
                "timestamp": "2026-01-01T00:00:02Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "Explore repo"}]}
            })
            .to_string()
                + "\n",
        )
        .unwrap();
        // The subagent file is discovered through the session's project root.
        let project_dir = dir
            .path()
            .join("state/task-card-c/projects/proj/ses_claude/subagents");
        fs::create_dir_all(&project_dir).unwrap();
        fs::write(
            project_dir.join("agent-abc123.jsonl"),
            fs::read(&sub).unwrap(),
        )
        .unwrap();
        fs::write(
            project_dir.join("agent-abc123.meta.json"),
            json!({"agentType": "Explore"}).to_string(),
        )
        .unwrap();
        fs::write(project_dir.join("agent-nometa.jsonl"), "").unwrap();
        let result = build_activity_inner(
            "card-c",
            Some("ses_claude"),
            "claude",
            &state,
            &logs,
            false,
            Some("card-c"),
            None,
        );
        assert_eq!(result["available"], true);
        let ids: HashSet<String> = result["nodes"]
            .as_array()
            .unwrap()
            .iter()
            .map(|node| node["id"].as_str().unwrap().to_string())
            .collect();
        assert!(ids.contains("ses_claude"));
        assert!(ids.contains("agent-abc123"));
        let nodes = result["nodes"].as_array().unwrap();
        let main_node = nodes
            .iter()
            .find(|node| node["id"] == "ses_claude")
            .unwrap();
        let child_node = nodes
            .iter()
            .find(|node| node["id"] == "agent-abc123")
            .unwrap();
        let no_meta_node = nodes
            .iter()
            .find(|node| node["id"] == "agent-nometa")
            .unwrap();
        assert_eq!(main_node["kind"], "main");
        assert_eq!(main_node["role"], "main");
        assert_eq!(child_node["kind"], "subagent");
        assert_eq!(child_node["role"], "explore");
        assert_eq!(no_meta_node["kind"], "subagent");
        assert_eq!(no_meta_node["role"], "subagent");

        let page = read_transcript_inner(
            "card-c",
            "ses_claude",
            "claude",
            &state,
            &logs,
            false,
            0,
            DEFAULT_LIMIT,
            None,
            None,
            false,
            None,
            None,
            None,
        );
        assert_eq!(page["available"], true);
        let entries = page["entries"].as_array().unwrap();
        let kinds: Vec<&str> = entries
            .iter()
            .map(|entry| entry["kind"].as_str().unwrap())
            .collect();
        assert_eq!(kinds, vec!["text", "text", "tool"]);
        assert_eq!(entries[2]["tool"], "Read");
        let keys: Vec<&str> = entries
            .iter()
            .map(|entry| entry["key"].as_str().unwrap())
            .collect();
        assert_eq!(keys, vec!["claude:1000", "claude:2000", "claude:2001"]);
    }

    #[test]
    fn claude_cursor_keeps_remaining_blocks_and_tail() {
        let dir = tempfile::tempdir().unwrap();
        let (state, logs) = base_paths(dir.path());
        fs::create_dir_all(&logs).unwrap();
        let file = logs.join("ses_cursor.jsonl");
        let text = [
            json!({
                "type": "user",
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "Go"}]}
            }),
            json!({
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "first"},
                        {"type": "text", "text": "second"},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}
                    ]
                }
            }),
        ]
        .iter()
        .map(|value| value.to_string())
        .collect::<Vec<_>>()
        .join("\n")
            + "\n";
        fs::write(&file, text).unwrap();
        let page = read_transcript_inner(
            "card-c",
            "ses_cursor",
            "claude",
            &state,
            &logs,
            false,
            2000,
            DEFAULT_LIMIT,
            None,
            Some("ses_cursor"),
            false,
            None,
            None,
            None,
        );
        assert_eq!(page["available"], true);
        let texts: Vec<&str> = page["entries"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| entry["text"].as_str().unwrap())
            .collect();
        assert_eq!(texts, vec!["second", "{\"file_path\": \"a.py\"}"]);
        assert_eq!(page["entries"].as_array().unwrap()[1]["kind"], "tool");

        let tail = read_transcript_inner(
            "card-c",
            "ses_cursor",
            "claude",
            &state,
            &logs,
            false,
            0,
            2,
            None,
            Some("ses_cursor"),
            true,
            None,
            None,
            None,
        );
        let seqs: Vec<i64> = tail["entries"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| entry["seq"].as_i64().unwrap())
            .collect();
        assert_eq!(seqs, vec![2001, 2002]);
        assert_eq!(tail["next_cursor"], 2002);
        assert_eq!(tail["done"], true);

        let active = read_transcript_inner(
            "card-c",
            "ses_cursor",
            "claude",
            &state,
            &logs,
            true,
            0,
            2,
            Some("card-c"),
            Some("ses_cursor"),
            true,
            None,
            None,
            None,
        );
        assert_eq!(active["done"], false);
    }

    fn run(run_id: &str, started_ts: f64, ended_ts: Option<f64>, interrupted: bool) -> Value {
        let iso = |ts: f64| iso_value(&json_number(ts));
        json!({
            "run_id": run_id,
            "status": "succeeded",
            "started_ts": started_ts,
            "ended_ts": ended_ts.map(json_number).unwrap_or(Value::Null),
            "started_at": iso(started_ts),
            "ended_at": ended_ts.map(iso).unwrap_or(Value::Null),
            "interrupted": interrupted,
            "stalled": false,
        })
    }

    fn node(
        node_id: &str,
        parent_id: Option<&str>,
        kind: &str,
        started_at: Option<String>,
        ended_at: Option<String>,
        state: &str,
    ) -> Value {
        json!({
            "id": node_id,
            "parent_id": parent_id.map(|value| Value::String(value.to_string())).unwrap_or(Value::Null),
            "name": node_id,
            "kind": kind,
            "state": state,
            "model": Value::Null,
            "started_at": started_at.map(Value::String).unwrap_or(Value::Null),
            "ended_at": ended_at.map(Value::String).unwrap_or(Value::Null),
            "tokens": {},
            "cost_usd": Value::Null,
            "has_transcript": true,
            "available": true,
        })
    }

    const BASE: f64 = 1_700_000_000.0;

    fn iso_at(ts: f64) -> String {
        iso_value(&json_number(ts)).as_str().unwrap().to_string()
    }

    #[test]
    fn attributes_children_to_runs_with_containment_and_slack() {
        let runs = vec![
            run("run-2", BASE + 1000.0, Some(BASE + 2000.0), false),
            run("run-1", BASE, Some(BASE + 900.0), false),
        ];
        let mut nodes = vec![
            node(
                "ses_root",
                None,
                "main",
                Some(iso_at(BASE + 50.0)),
                None,
                "completed",
            ),
            node(
                "child-1",
                Some("ses_root"),
                "subagent",
                Some(iso_at(BASE + 100.0)),
                None,
                "completed",
            ),
            node(
                "child-2",
                Some("ses_root"),
                "subagent",
                Some(iso_at(BASE + 1500.0)),
                None,
                "completed",
            ),
        ];
        attribute_runs(&mut nodes, &runs);
        assert_eq!(nodes[0]["run_id"], Value::Null);
        assert_eq!(nodes[1]["run_id"], "run-1");
        assert_eq!(nodes[2]["run_id"], "run-2");

        // Slack only applies outside every window.
        let slack_runs = vec![run("run-1", BASE + 100.0, Some(BASE + 300.0), false)];
        let mut slack_nodes = vec![
            node(
                "near",
                Some("ses_root"),
                "subagent",
                Some(iso_at(BASE + 96.0)),
                None,
                "completed",
            ),
            node(
                "too-early",
                Some("ses_root"),
                "subagent",
                Some(iso_at(BASE + 94.0)),
                None,
                "completed",
            ),
        ];
        attribute_runs(&mut slack_nodes, &slack_runs);
        assert_eq!(slack_nodes[0]["run_id"], "run-1");
        assert_eq!(slack_nodes[1]["run_id"], Value::Null);
    }

    #[test]
    fn settling_cancels_or_idles_zombie_children() {
        let now = unix_now();
        let run_6_start = now - 5.8;
        let run_5_end = run_6_start - 0.021;
        let run_5 = run("run-5", run_6_start - 24.022, Some(run_5_end), true);
        let run_6 = run("run-6", run_6_start, None, false);
        let mut nodes = vec![
            node(
                "ses_root",
                None,
                "main",
                Some(iso_at(run_6_start - 24.0)),
                None,
                "completed",
            ),
            node(
                "zombie",
                Some("ses_root"),
                "subagent",
                Some(iso_at(run_6_start - 20.0)),
                None,
                "running",
            ),
            node(
                "live-child",
                Some("ses_root"),
                "subagent",
                Some(iso_at(now - 2.0)),
                None,
                "running",
            ),
        ];
        attribute_runs(&mut nodes, &[run_6, run_5]);
        settle_nodes(
            &mut nodes,
            &[
                run("run-6", run_6_start, None, false),
                run("run-5", run_6_start - 24.022, Some(run_5_end), true),
            ],
        );
        assert_eq!(nodes[1]["run_id"], "run-5");
        assert_eq!(nodes[1]["state"], "cancelled");
        assert_eq!(nodes[1]["ended_at"], iso_at(run_5_end));
        assert_eq!(nodes[2]["run_id"], "run-6");
        assert_eq!(nodes[2]["state"], "running");

        // Idle fallback of an interrupted run becomes cancelled at run end.
        let run_5_end = now - 60.0;
        let interrupted = run("run-5", now - 200.0, Some(run_5_end), true);
        let mut idle_nodes = vec![
            node(
                "ses_root",
                None,
                "main",
                Some(iso_at(now - 200.0)),
                None,
                "completed",
            ),
            node(
                "no-outcome",
                Some("ses_root"),
                "subagent",
                Some(iso_at(now - 180.0)),
                None,
                "idle",
            ),
            node(
                "finished",
                Some("ses_root"),
                "subagent",
                Some(iso_at(now - 170.0)),
                Some(iso_at(now - 150.0)),
                "completed",
            ),
        ];
        attribute_runs(&mut idle_nodes, std::slice::from_ref(&interrupted));
        settle_nodes(&mut idle_nodes, &[interrupted]);
        assert_eq!(idle_nodes[1]["state"], "cancelled");
        assert_eq!(idle_nodes[1]["ended_at"], iso_at(run_5_end));
        assert_eq!(idle_nodes[2]["state"], "completed");
        assert_eq!(idle_nodes[2]["ended_at"], iso_at(now - 150.0));
    }

    #[test]
    fn epoch_parser_variants() {
        assert_eq!(
            epoch_value(Some(&json!("2023-11-14T22:13:20Z"))),
            Some(BASE)
        );
        assert_eq!(
            epoch_value(Some(&json!("2023-11-15T00:13:20+02:00"))),
            Some(BASE)
        );
        assert_eq!(epoch_value(Some(&json!("2023-11-14T22:13:20"))), Some(BASE));
        assert_eq!(
            epoch_value(Some(&json!((BASE * 1000.0) as i64))),
            Some(BASE)
        );
        assert_eq!(epoch_value(Some(&json!("nope"))), None);
        assert_eq!(epoch_value(Some(&Value::Null)), None);
    }

    #[test]
    fn malformed_timestamps_and_stalled_runs_are_tolerated() {
        let runs = vec![
            json!({"run_id": "bad-run", "started_ts": "not-a-number", "ended_ts": null}),
            run("run-1", BASE, Some(BASE + 1000.0), false),
        ];
        let mut nodes = vec![
            node("ses_root", None, "main", None, None, "completed"),
            node(
                "garbage",
                Some("ses_root"),
                "subagent",
                Some("not-a-date".into()),
                None,
                "completed",
            ),
            node(
                "valid",
                Some("ses_root"),
                "subagent",
                Some(iso_at(BASE + 10.0)),
                None,
                "completed",
            ),
        ];
        attribute_runs(&mut nodes, &runs);
        assert_eq!(nodes[1]["run_id"], Value::Null);
        assert_eq!(nodes[2]["run_id"], "run-1");

        let now = unix_now();
        let started = now - (DEFAULT_RUN_TIMEOUT + STALE_GRACE_SECONDS + 60.0);
        let stalled_run = json!({
            "run_id": "run-old",
            "status": "active",
            "started_ts": started,
            "ended_ts": null,
            "started_at": iso_value(&json_number(started)),
            "ended_at": null,
            "interrupted": false,
            "stalled": false,
        });
        assert!(run_stalled(&stalled_run, None));
        let mut stalled_nodes = vec![node(
            "stuck-child",
            Some("ses_root"),
            "subagent",
            Some(iso_at(started + 5.0)),
            None,
            "running",
        )];
        attribute_runs(&mut stalled_nodes, std::slice::from_ref(&stalled_run));
        settle_nodes(&mut stalled_nodes, std::slice::from_ref(&stalled_run));
        assert_eq!(stalled_nodes[0]["run_id"], "run-old");
        assert_eq!(stalled_nodes[0]["state"], "idle");
        assert_eq!(stalled_nodes[0]["ended_at"], iso_at(started + 5.0));
    }

    #[test]
    fn run_summary_fields_pass_through_untouched() {
        let runs = vec![json!({
            "run_id": "run-1",
            "status": "DONE",
            "started_ts": BASE,
            "ended_ts": BASE + 60.0,
            "label": "Implement approved plan",
            "kind": "implement",
            "index": 2,
            "total": 5,
            "summary": "Shipped the change.",
        })];
        let mut nodes = vec![node(
            "ses_root",
            None,
            "main",
            Some(iso_at(BASE)),
            None,
            "completed",
        )];
        attribute_runs(&mut nodes, &runs);
        settle_nodes(&mut nodes, &runs);
        assert_eq!(runs[0]["label"], "Implement approved plan");
        assert_eq!(runs[0]["kind"], "implement");
        assert_eq!(runs[0]["index"], 2);
        assert_eq!(runs[0]["total"], 5);
        assert_eq!(runs[0]["summary"], "Shipped the change.");
    }

    #[test]
    fn safe_node_id_and_clip_helpers() {
        assert_eq!(safe_node_id(Some(" ../etc/passwd ")), None);
        assert_eq!(
            safe_node_id(Some("ses_root-1.0")),
            Some("ses_root-1.0".to_string())
        );
        assert_eq!(safe_node_id(Some("   ")), None);
        assert_eq!(clip_str("hello", 5), "hello");
        assert_eq!(clip_str("hello!", 5), "hell…");
        assert_eq!(first_line("\n  a b  \nc", 240), "a b");
        // Silence unused import warning in builds where a test mutex is not used.
        let _guard: Mutex<()> = Mutex::new(());
    }

    #[test]
    fn agy_activity_and_transcript_round_trip() {
        let tmp = tempfile::TempDir::new().unwrap();
        let logs = tmp.path().join("logs");
        fs::create_dir_all(&logs).unwrap();
        let state = tmp.path().join("state");
        fs::create_dir_all(&state).unwrap();
        fs::write(
            logs.join("conv-agy-1.jsonl"),
            concat!(
                "{\"event\":\"init\",\"conversation_id\":\"conv-agy-1\",\"init\":{\"model\":\"gemini-4-neon-medium\"}}\n",
                "{\"event\":\"step_update\",\"step_update\":{\"conversation_id\":\"conv-agy-1\",\"step_index\":1,\"state\":\"DONE\",\"step_type\":\"tool\",\"tool_name\":\"run_command\",\"tool_info\":{\"name\":\"run_command\",\"parameters\":{\"CommandLine\":\"echo ok\"},\"output\":\"ok\"}}}\n",
                "{\"event\":\"step_update\",\"step_update\":{\"conversation_id\":\"conv-agy-1\",\"step_index\":2,\"state\":\"ACTIVE\",\"step_type\":\"agent_response\",\"text_delta\":\"All \"}}\n",
                "{\"event\":\"step_update\",\"step_update\":{\"conversation_id\":\"conv-agy-1\",\"step_index\":2,\"state\":\"DONE\",\"step_type\":\"agent_response\",\"text_delta\":\"done\"}}\n",
                "{\"event\":\"result\",\"result\":{\"conversation_id\":\"conv-agy-1\",\"status\":\"SUCCESS\",\"response\":\"All done\",\"usage\":{\"input_tokens\":500,\"output_tokens\":25,\"cache_read_tokens\":100}}}\n"
            ),
        )
        .unwrap();

        let graph = build_activity(
            "card-1",
            Some("conv-agy-1"),
            "agy",
            &state,
            &logs,
            false,
            Some("card-1"),
            None,
        );
        assert_eq!(graph["available"], true);
        let nodes = graph["nodes"].as_array().unwrap();
        assert_eq!(nodes.len(), 1);
        assert_eq!(nodes[0]["id"], "conv-agy-1");
        assert_eq!(nodes[0]["state"], "completed");
        assert_eq!(nodes[0]["model"], "gemini-4-neon-medium");
        assert_eq!(nodes[0]["tokens"]["input"], 500);
        assert_eq!(nodes[0]["tokens"]["output"], 25);
        assert_eq!(nodes[0]["tokens"]["cache_read"], 100);

        let page = read_transcript(
            "card-1",
            "conv-agy-1",
            "agy",
            &state,
            &logs,
            false,
            0,
            50,
            Some("conv-agy-1"),
            Some("card-1"),
            false,
            None,
            None,
        );
        assert_eq!(page["available"], true);
        let entries = page["entries"].as_array().unwrap();
        assert_eq!(entries.len(), 3);
        assert_eq!(entries[0]["kind"], "tool");
        assert_eq!(entries[1]["kind"], "tool_result");
        assert_eq!(entries[2]["kind"], "text");
        assert_eq!(entries[2]["text"], "All done");
    }

    #[test]
    fn agy_subagent_nodes_and_brain_transcript() {
        let tmp = tempfile::TempDir::new().unwrap();
        let logs = tmp.path().join("logs");
        fs::create_dir_all(&logs).unwrap();
        let state = tmp.path().join("state");
        fs::create_dir_all(&state).unwrap();
        let sub_log = tmp.path().join("sub-transcript.jsonl");
        fs::write(
            &sub_log,
            concat!(
                "{\"step_index\":0,\"source\":\"SYSTEM\",\"type\":\"SYSTEM_MESSAGE\",\"status\":\"DONE\",\"created_at\":\"2026-12-17T11:18:46Z\",\"content\":\"Investigate CSS\"}\n",
                "{\"step_index\":1,\"source\":\"MODEL\",\"type\":\"PLANNER_RESPONSE\",\"status\":\"DONE\",\"created_at\":\"2026-12-17T11:18:47Z\",\"model\":\"gemini-4-neon-medium\",\"input_tokens\":400,\"cache_read_tokens\":100,\"output_tokens\":50,\"thinking\":\"Checking files\",\"tool_calls\":[{\"name\":\"read_file\",\"args\":{\"Path\":\"board.css\"}}]}\n",
                "{\"step_index\":2,\"source\":\"MODEL\",\"type\":\"GENERIC\",\"status\":\"DONE\",\"created_at\":\"2026-12-17T11:18:48Z\",\"content\":\"border-radius: 12px\"}\n",
                "{\"step_index\":3,\"source\":\"MODEL\",\"type\":\"PLANNER_RESPONSE\",\"status\":\"DONE\",\"created_at\":\"2026-12-17T11:18:49Z\",\"model\":\"gemini-4-neon-medium\",\"input_tokens\":100,\"cache_read_tokens\":400,\"output_tokens\":20,\"content\":\"Found root cause\"}\n"
            ),
        )
        .unwrap();
        let log_uri = format!("file://{}", sub_log.display());
        let sub_ev = json!({
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-main",
                "step_index": 4,
                "state": "DONE",
                "step_type": "subagent",
                "tool_name": "invoke_subagent",
                "subagent_info": {
                    "subagents": [{
                        "type_name": "research",
                        "role": "Frontend CSS Researcher",
                        "initial_prompt": "Inspect border",
                        "conversation_id": "conv-sub-1",
                        "log_uri": log_uri,
                    }]
                }
            }
        });
        fs::write(
            logs.join("conv-main.jsonl"),
            format!(
                "{{\"event\":\"init\",\"conversation_id\":\"conv-main\",\"init\":{{\"model\":\"gemini-4-neon-medium\"}}}}\n{}\n{{\"event\":\"result\",\"result\":{{\"conversation_id\":\"conv-main\",\"status\":\"SUCCESS\",\"response\":\"Done\"}}}}\n",
                sub_ev
            ),
        )
        .unwrap();

        let graph = build_activity(
            "card-sub",
            Some("conv-main"),
            "agy",
            &state,
            &logs,
            false,
            Some("card-sub"),
            None,
        );
        let nodes = graph["nodes"].as_array().unwrap();
        assert_eq!(nodes.len(), 2);
        assert_eq!(nodes[1]["id"], "conv-sub-1");
        assert_eq!(nodes[1]["parent_id"], "conv-main");
        assert_eq!(nodes[1]["kind"], "subagent");
        assert_eq!(nodes[1]["name"], "Frontend CSS Researcher");
        assert_eq!(nodes[1]["role"], "research");
        assert_eq!(nodes[1]["state"], "completed");
        assert_eq!(nodes[1]["model"], "gemini-4-neon-medium");
        assert_eq!(nodes[1]["tokens"]["input"], 500);
        assert_eq!(nodes[1]["tokens"]["output"], 70);
        assert_eq!(nodes[1]["has_transcript"], true);

        let page = read_transcript(
            "card-sub",
            "conv-sub-1",
            "agy",
            &state,
            &logs,
            false,
            0,
            50,
            Some("card-sub"),
            Some("conv-main"),
            false,
            None,
            None,
        );
        assert_eq!(page["available"], true);
        let entries = page["entries"].as_array().unwrap();
        assert_eq!(entries.len(), 5);
        assert_eq!(entries[1]["kind"], "reasoning");
        assert_eq!(entries[2]["kind"], "tool");
        assert_eq!(entries[2]["tool"], "read_file");
        assert_eq!(entries[3]["kind"], "tool_result");
        assert_eq!(entries[3]["tool"], "read_file result");
        assert_eq!(entries[3]["summary"], "border-radius: 12px");
        assert_eq!(entries[4]["kind"], "text");
        assert_eq!(entries[4]["text"], "Found root cause");
    }

    #[test]
    fn agy_brain_tool_result_pairing_and_summary_headers() {
        let log = concat!(
            "{\"step_index\":1,\"type\":\"PLANNER_RESPONSE\",\"status\":\"DONE\",\"created_at\":\"2026-12-17T11:18:47Z\",\"tool_calls\":[{\"name\":\"read_file\",\"args\":{\"Path\":\"a.rs\"}},{\"name\":\"run_command\",\"args\":{\"CommandLine\":\"true\"}},{\"name\":\"edit_file\",\"args\":{\"Path\":\"a.rs\"}}]}\n",
            "{\"step_index\":2,\"type\":\"GENERIC\",\"status\":\"DONE\",\"created_at\":\"2026-12-17T11:18:48Z\",\"content\":\"\\nCreated At: 2026-12-17T11:18:47Z\\nCompleted At: 2026-12-17T11:18:48Z\\n\\nfn main() {}\\n\"}\n",
            "{\"step_index\":3,\"type\":\"GENERIC\",\"status\":\"DONE\",\"created_at\":\"2026-12-17T11:18:49Z\",\"content\":\"   \"}\n",
            "{\"step_index\":4,\"type\":\"GENERIC\",\"status\":\"DONE\",\"created_at\":\"2026-12-17T11:18:50Z\",\"content\":\"Created At: 2026-12-17T11:18:49Z\\nCompleted At: 2026-12-17T11:18:50Z\\n\"}\n",
            "{\"step_index\":5,\"type\":\"GENERIC\",\"status\":\"DONE\",\"created_at\":\"2026-12-17T11:18:51Z\",\"content\":\"unmatched output\"}\n"
        );
        let mut entries = Vec::new();
        agy_brain_entries_from_text(log, 0, |entry| {
            entries.push(entry);
            true
        });

        let results: Vec<&Value> = entries
            .iter()
            .filter(|entry| entry["kind"] == "tool_result")
            .collect();
        assert_eq!(results.len(), 3);

        // First GENERIC pairs with read_file; headers skipped in summary, preserved in text.
        assert_eq!(results[0]["tool"], "read_file result");
        assert_eq!(results[0]["summary"], "fn main() {}");
        assert_eq!(
            results[0]["text"],
            "\nCreated At: 2026-12-17T11:18:47Z\nCompleted At: 2026-12-17T11:18:48Z\n\nfn main() {}\n"
        );

        // Empty GENERIC (step 3) popped run_command, so step 4 pairs with edit_file.
        // Header-only output falls back gracefully to first_line.
        assert_eq!(results[1]["tool"], "edit_file result");
        assert_eq!(results[1]["summary"], "Created At: 2026-12-17T11:18:49Z");
        assert_eq!(
            results[1]["text"],
            "Created At: 2026-12-17T11:18:49Z\nCompleted At: 2026-12-17T11:18:50Z\n"
        );

        // Unmatched GENERIC falls back to "result".
        assert_eq!(results[2]["tool"], "result");
        assert_eq!(results[2]["summary"], "unmatched output");
    }

    #[test]
    fn agy_entries_tool_result_strips_timestamp_headers_in_summary() {
        let raw_output = "Created At: 2026-12-17T11:18:47Z\nCompleted At: 2026-12-17T11:18:48Z\n\nCommand exited with code 0\n";
        let ev = json!({
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "step_type": "tool",
                "tool_name": "run_command",
                "state": "DONE",
                "tool_info": {
                    "parameters": {"CommandLine": "cargo test"},
                    "output": raw_output,
                }
            }
        });
        let text = format!("{ev}\n");
        let mut entries = Vec::new();
        agy_entries_from_text(&text, 0, |entry| {
            entries.push(entry);
            true
        });

        assert_eq!(entries.len(), 2);
        assert_eq!(entries[1]["kind"], "tool_result");
        assert_eq!(entries[1]["tool"], "run_command result");
        assert_eq!(entries[1]["summary"], "Command exited with code 0");
        assert_eq!(entries[1]["text"], raw_output);
    }
}
