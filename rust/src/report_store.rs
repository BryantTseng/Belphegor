//! Signed report links and persisted report JSON, mirroring `report/store.py`.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

/// HMAC-SHA256 as lowercase hex (stdlib-free; `sha2` is already a dependency).
pub(crate) fn hmac_sha256_hex(secret: &str, message: &str) -> String {
    let mut key = secret.as_bytes().to_vec();
    if key.len() > 64 {
        key = Sha256::digest(&key).to_vec();
    }
    key.resize(64, 0);
    let mut inner = Vec::with_capacity(64 + message.len());
    let mut outer = Vec::with_capacity(64 + 32);
    for byte in &key {
        inner.push(byte ^ 0x36);
        outer.push(byte ^ 0x5c);
    }
    inner.extend_from_slice(message.as_bytes());
    let inner_hash = Sha256::digest(&inner);
    outer.extend_from_slice(&inner_hash);
    let digest = Sha256::digest(&outer);
    let mut out = String::with_capacity(64);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(out, "{byte:02x}");
    }
    out
}

/// HMAC-SHA256 signature for a task report URL (first 32 hex chars).
pub fn sign_report(secret: &str, task_id: &str, comment_id: &str) -> String {
    let msg = format!("report|{task_id}|{comment_id}");
    hmac_sha256_hex(secret, &msg).chars().take(32).collect()
}

/// Constant-time verification of a report URL signature.
pub fn verify_report_sig(secret: &str, task_id: &str, comment_id: &str, sig: &str) -> bool {
    constant_time_eq(
        sig.as_bytes(),
        sign_report(secret, task_id, comment_id).as_bytes(),
    )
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

/// Build a signed `/report?...` URL (`t`, `c`, `s` order, `quote_plus` encoded).
pub fn report_link(base_url: &str, secret: &str, task_id: &str, comment_id: &str) -> String {
    let sig = sign_report(secret, task_id, comment_id);
    format!(
        "{}/report?t={}&c={}&s={}",
        base_url.trim_end_matches('/'),
        quote_plus(task_id),
        quote_plus(comment_id),
        quote_plus(&sig),
    )
}

/// Python `urllib.parse.quote_plus` with its default safe set.
pub(crate) fn quote_plus(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for &byte in raw.as_bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'_' | b'.' | b'-' | b'~' => {
                out.push(byte as char)
            }
            b' ' => out.push('+'),
            _ => {
                use std::fmt::Write as _;
                let _ = write!(out, "%{byte:02X}");
            }
        }
    }
    out
}

/// `urllib.parse.urlencode(pairs)` (default `quote_plus`, empty safe set).
pub(crate) fn form_urlencode(pairs: &[(&str, &str)]) -> String {
    pairs
        .iter()
        .map(|(key, value)| format!("{}={}", quote_plus(key), quote_plus(value)))
        .collect::<Vec<_>>()
        .join("&")
}

/// Persist `{task_id}_{comment_id}.json` plus `{task_id}_latest.json`.
pub fn save_report(reports_dir: &Path, report: &Value) -> io::Result<PathBuf> {
    fs::create_dir_all(reports_dir)?;
    let task_id = report
        .get("task_id")
        .map(value_to_string)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "report has no task_id"))?;
    let comment_id = report
        .get("comment_id")
        .map(value_to_string)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "report has no comment_id"))?;

    let mut payload = match report {
        Value::Object(map) => map.clone(),
        _ => Map::new(),
    };
    let needs_saved_at = match payload.get("saved_at") {
        None | Some(Value::Null) => true,
        Some(Value::String(text)) => text.is_empty(),
        Some(_) => false,
    };
    if needs_saved_at {
        payload.insert("saved_at".into(), Value::String(now_iso()));
    }
    let rendered = serde_json::to_string_pretty(&Value::Object(payload))
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;

    let path = reports_dir.join(format!("{task_id}_{comment_id}.json"));
    fs::write(&path, &rendered)?;
    fs::write(
        reports_dir.join(format!("{task_id}_latest.json")),
        &rendered,
    )?;
    Ok(path)
}

fn value_to_string(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        other => other.to_string(),
    }
}

/// Load a saved report; an empty comment id means the `_latest` file only.
pub fn load_report(reports_dir: &Path, task_id: &str, comment_id: &str) -> Option<Value> {
    let name = if comment_id.is_empty() {
        format!("{task_id}_latest.json")
    } else {
        format!("{task_id}_{comment_id}.json")
    };
    let path = reports_dir.join(name);
    if !path.exists() {
        return None;
    }
    fs::read_to_string(path)
        .ok()
        .and_then(|text| serde_json::from_str(&text).ok())
}

fn now_iso() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs() as i64)
        .unwrap_or(0);
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    let hour = rem / 3_600;
    let minute = (rem % 3_600) / 60;
    let second = rem % 60;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}+00:00")
}

/// Howard Hinnant's days-to-civil-date algorithm (no chrono dependency).
fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let mut year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = mp + if mp < 10 { 3 } else { -9 };
    if month <= 2 {
        year += 1;
    }
    (year, month, day)
}
