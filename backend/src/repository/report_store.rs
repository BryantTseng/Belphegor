//! Signed report links and persisted report JSON.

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

/// Byte-exact HMAC-SHA256 as lowercase hex.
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

/// Encode a query component, using `+` for spaces and leaving no reserved characters raw.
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

/// Encode key/value pairs as a query string using `quote_plus`.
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
    write_atomic(&path, &rendered)?;
    write_atomic(
        &reports_dir.join(format!("{task_id}_latest.json")),
        &rendered,
    )?;
    Ok(path)
}

fn write_atomic(path: &Path, contents: &str) -> io::Result<()> {
    use std::io::Write as _;

    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let file_name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("report.json");
    let pid = std::process::id();
    let mut temp_path = PathBuf::new();
    let mut opened = None;
    for attempt in 0..32u32 {
        let candidate = parent.join(format!(".{file_name}.{pid}.{attempt}.tmp"));
        match fs::OpenOptions::new()
            .write(true)
            .create_new(true)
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
        return Err(io::Error::other("could not create a report temp file"));
    };
    let written = (|| -> io::Result<()> {
        file.write_all(contents.as_bytes())?;
        file.flush()?;
        file.sync_all()?;
        Ok(())
    })();
    drop(file);
    if let Err(err) = written.and_then(|()| fs::rename(&temp_path, path)) {
        let _ = fs::remove_file(&temp_path);
        return Err(err);
    }
    Ok(())
}

/// Escape non-ASCII as `\uXXXX` (with surrogate pairs) while saving pretty-printed JSON.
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
    struct PlanCandidate {
        modified: SystemTime,
        timestamp: String,
        comment_num: Option<u64>,
        name: String,
        markdown: String,
    }
    let mut best: Option<PlanCandidate> = None;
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
        let timestamp = ["generated_at", "created_at", "saved_at"]
            .iter()
            .find_map(|key| {
                report
                    .get(*key)
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
            })
            .unwrap_or("")
            .to_string();
        let comment_num = report
            .get("comment_id")
            .and_then(|v| match v {
                Value::Number(n) => n.as_u64(),
                Value::String(s) => s.trim().parse::<u64>().ok(),
                _ => None,
            })
            .or_else(|| {
                let stem = &name[prefix.len()..name.len() - 5];
                stem.parse::<u64>().ok()
            });
        let candidate = PlanCandidate {
            modified,
            timestamp,
            comment_num,
            name,
            markdown,
        };
        let newer = match &best {
            None => true,
            Some(prev) => {
                if candidate.modified != prev.modified {
                    candidate.modified > prev.modified
                } else if !candidate.timestamp.is_empty()
                    && !prev.timestamp.is_empty()
                    && candidate.timestamp != prev.timestamp
                {
                    candidate.timestamp > prev.timestamp
                } else if let (Some(c_num), Some(p_num)) = (candidate.comment_num, prev.comment_num)
                    && c_num != p_num
                {
                    c_num > p_num
                } else {
                    candidate.name > prev.name
                }
            }
        };
        if newer {
            best = Some(candidate);
        }
    }
    best.map(|candidate| candidate.markdown)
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
    fn hmac_matches_standard_vectors_including_long_keys_and_utf8() {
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
    fn save_report_matches_indent_and_ascii_escaping() {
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

    #[test]
    fn save_report_leaves_no_temp_files_and_plan_tie_breaks_by_timestamp_and_numeric_id() {
        let dir = std::env::temp_dir().join(format!(
            "belphegor-plan-tiebreak-test-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        save_report(
            &dir,
            &serde_json::json!({
                "task_id": "t1",
                "comment_id": "9",
                "phase": "plan",
                "saved_at": "2026-01-01T00:00:00+00:00",
                "raw_markdown": "older plan 9",
            }),
        )
        .unwrap();
        save_report(
            &dir,
            &serde_json::json!({
                "task_id": "t1",
                "comment_id": "10",
                "phase": "plan",
                "saved_at": "2026-01-01T00:00:00+00:00",
                "raw_markdown": "newer plan 10",
            }),
        )
        .unwrap();
        save_report(
            &dir,
            &serde_json::json!({
                "task_id": "t1",
                "comment_id": "2",
                "phase": "implement",
                "saved_at": "2026-01-01T00:00:01+00:00",
                "raw_markdown": "impl",
            }),
        )
        .unwrap();
        // No leftover .tmp files
        let has_tmp = fs::read_dir(&dir)
            .unwrap()
            .flatten()
            .any(|e| e.file_name().to_string_lossy().ends_with(".tmp"));
        assert!(!has_tmp);
        assert_eq!(
            load_latest_plan_report(&dir, "t1").as_deref(),
            Some("newer plan 10")
        );
        let _ = fs::remove_dir_all(&dir);
    }
}
