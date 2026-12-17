//! Signed report links and persisted report JSON, mirroring `report/store.py`.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

/// HMAC-SHA256 as lowercase hex (stdlib-free; `sha2` is already a dependency).
pub fn hmac_sha256_hex(secret: &str, message: &str) -> String {
    hmac_sha256_hex_bytes(secret, message.as_bytes())
}

/// Byte-exact HMAC-SHA256 as lowercase hex (matches Python `hmac.new`).
pub(crate) fn hmac_sha256_hex_bytes(secret: &str, message: &[u8]) -> String {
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
    inner.extend_from_slice(message);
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

pub(crate) fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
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
    let rendered = escape_non_ascii(
        &serde_json::to_string_pretty(&Value::Object(payload))
            .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?,
    );

    let path = reports_dir.join(format!("{task_id}_{comment_id}.json"));
    fs::write(&path, &rendered)?;
    fs::write(
        reports_dir.join(format!("{task_id}_latest.json")),
        &rendered,
    )?;
    Ok(path)
}

/// Python `json.dumps(..., indent=2)` defaults to `ensure_ascii=True`.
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

/// Load the newest saved plan-phase report's raw markdown for `task_id`.
/// Checks `_latest.json` first, then scans `{task_id}_*.json` by mtime.
pub fn load_latest_plan_report(reports_dir: &Path, task_id: &str) -> Option<String> {
    let plan_text = |report: &Value| -> Option<String> {
        if report.get("phase").and_then(Value::as_str) != Some("plan") {
            return None;
        }
        report
            .get("raw_markdown")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .map(str::to_string)
    };
    if let Some(report) = load_report(reports_dir, task_id, "")
        && let Some(text) = plan_text(&report)
    {
        return Some(text);
    }
    let prefix = format!("{task_id}_");
    let mut best: Option<(SystemTime, String, String)> = None;
    for entry in fs::read_dir(reports_dir).ok()?.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        if !name.starts_with(&prefix)
            || !name.ends_with(".json")
            || name.ends_with("_latest.json")
            || name[prefix.len()..].starts_with('.')
        {
            continue;
        }
        let path = entry.path();
        let Ok(text) = fs::read_to_string(&path) else {
            continue;
        };
        let Ok(report) = serde_json::from_str::<Value>(&text) else {
            continue;
        };
        let Some(markdown) = plan_text(&report) else {
            continue;
        };
        let modified = entry
            .metadata()
            .and_then(|meta| meta.modified())
            .unwrap_or(UNIX_EPOCH);
        let newer = match &best {
            None => true,
            Some((best_time, best_name, _)) => {
                modified > *best_time || (modified == *best_time && name > *best_name)
            }
        };
        if newer {
            best = Some((modified, name, markdown));
        }
    }
    best.map(|(_, _, markdown)| markdown)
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hmac_matches_python_vectors_including_long_keys_and_utf8() {
        assert_eq!(
            hmac_sha256_hex(&"k".repeat(65), "hello"),
            "edbbe32a95786f734ec02887a09a8814b83f71be6ed8ff8d5c6049bdc2d035cc"
        );
        assert_eq!(
            sign_report("s3cr3t", "t 1/ü", "c-2"),
            "3a0fb48a14cbe176b8f1375b033a7161"
        );
        assert_eq!(
            sign_report("k".repeat(65).as_str(), "t1", "c1"),
            "61bb46934d9116590358420cb8daebb3"
        );
    }

    #[test]
    fn save_report_matches_python_indent_and_ascii_escaping() {
        let dir = std::env::temp_dir().join(format!(
            "belphegor-report-store-test-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        let report = serde_json::json!({
            "task_id": "t1",
            "comment_id": "c1",
            "title": "é😀",
            "saved_at": "2026-01-01T00:00:00+00:00",
        });
        let path = save_report(&dir, &report).unwrap();
        let expected = "{\n  \"task_id\": \"t1\",\n  \"comment_id\": \"c1\",\n  \"title\": \"\\u00e9\\ud83d\\ude00\",\n  \"saved_at\": \"2026-01-01T00:00:00+00:00\"\n}";
        assert_eq!(fs::read_to_string(&path).unwrap(), expected);
        assert_eq!(
            fs::read_to_string(dir.join("t1_latest.json")).unwrap(),
            expected
        );
        assert_eq!(load_report(&dir, "t1", "c1").unwrap()["title"], "é😀");
        assert!(load_report(&dir, "t1", "missing").is_none());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn load_latest_plan_report_prefers_plan_phase_and_skips_latest_implement() {
        let dir =
            std::env::temp_dir().join(format!("belphegor-plan-report-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let plan = serde_json::json!({
            "task_id": "t1",
            "comment_id": "c1",
            "phase": "plan",
            "raw_markdown": "## TL;DR\nApproved plan body.\n```openui\nroot = Report(\"x\", \"DONE\", [])\n```",
        });
        save_report(&dir, &plan).unwrap();
        assert!(
            load_latest_plan_report(&dir, "t1")
                .unwrap()
                .contains("Approved plan body.")
        );
        let implement = serde_json::json!({
            "task_id": "t1",
            "comment_id": "c2",
            "phase": "implement",
            "raw_markdown": "implemented",
        });
        save_report(&dir, &implement).unwrap();
        // `_latest` is now implement; fall back to the saved plan report.
        assert!(
            load_latest_plan_report(&dir, "t1")
                .unwrap()
                .contains("Approved plan body.")
        );
        assert!(load_latest_plan_report(&dir, "missing").is_none());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn report_signature_verification_is_constant_time_exact() {
        assert!(verify_report_sig(
            "s3cr3t",
            "t1",
            "c1",
            &sign_report("s3cr3t", "t1", "c1")
        ));
        assert!(!verify_report_sig("s3cr3t", "t1", "c1", "deadbeef"));
        assert!(!verify_report_sig(
            "s3cr3t",
            "t1",
            "c1",
            &sign_report("other", "t1", "c1")
        ));
    }
}
