//! Declared external access tools for `GET /api/tools`.
//!
//! Mirrors `tools/__init__.py:116-157` and `belphegor/web/server.py:538-539`:
//! the config file is re-read on each request (missing or invalid TOML yields
//! an empty list), declaration order is preserved, and each tool's `check`
//! decides `enabled` vs `unavailable`.

use std::io::Read;
use std::path::Path;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use serde::Serialize;

use crate::db::py_strip;

const CHECK_TIMEOUT: Duration = Duration::from_secs(30);
const RETIRED_KEYS: [&str; 3] = ["enabled", "aws_readonly_profiles", "ap_bin"];

/// One row of `describe_access_tools(env)`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ToolInfo {
    pub kind: String,
    pub description: String,
    pub state: &'static str,
}

struct ToolSpec {
    kind: String,
    description: String,
    check: String,
}

/// Async entry point for the axum route.
pub async fn list_tools(config_file: &Path) -> Vec<ToolInfo> {
    let path = config_file.to_path_buf();
    tokio::task::spawn_blocking(move || list_tools_sync(&path))
        .await
        .unwrap_or_default()
}

/// Synchronous core: parse the config and run each tool's `check`.
pub fn list_tools_sync(config_file: &Path) -> Vec<ToolInfo> {
    load_tool_specs(config_file)
        .into_iter()
        .map(|spec| {
            let available = spec.check.is_empty() || shell_exit_ok(&spec.check, CHECK_TIMEOUT);
            ToolInfo {
                kind: spec.kind,
                description: spec.description,
                state: if available { "enabled" } else { "unavailable" },
            }
        })
        .collect()
}

fn load_tool_specs(path: &Path) -> Vec<ToolSpec> {
    let Ok(text) = std::fs::read_to_string(path) else {
        return Vec::new();
    };
    let root: toml::Value = match toml::from_str(&text) {
        Ok(value) => value,
        Err(err) => {
            tracing::warn!(path = %path.display(), %err, "could not read access tools");
            return Vec::new();
        }
    };
    let Some(table) = root.get("tools").and_then(toml::Value::as_table) else {
        return Vec::new();
    };

    // The toml crate's map is sorted unless `preserve_order` is enabled, so
    // recover `[tools.<name>]` declaration order from the file text.
    let mut keys = scan_tool_key_order(&text);
    for key in table.keys() {
        if !keys.contains(key) {
            keys.push(key.clone());
        }
    }

    let mut specs: Vec<ToolSpec> = Vec::new();
    for raw_key in keys {
        let Some(value) = table.get(&raw_key) else {
            continue;
        };
        let kind = py_strip(&raw_key).to_string();
        if RETIRED_KEYS.contains(&kind.as_str()) {
            continue;
        }
        if !valid_kind(&kind) {
            tracing::warn!(kind = %raw_key, "ignoring access tool: invalid kind");
            continue;
        }
        let Some(spec) = value.as_table() else {
            tracing::warn!(kind = %kind, "ignoring access tool: expected a table");
            continue;
        };
        let description = py_str_or_empty(spec.get("description"));
        let check = py_str_or_empty(spec.get("check"));
        if let Some(existing) = specs.iter_mut().find(|entry| entry.kind == kind) {
            existing.description = description;
            existing.check = check;
        } else {
            specs.push(ToolSpec {
                kind,
                description,
                check,
            });
        }
    }
    specs
}

/// `^[a-z0-9][a-z0-9_-]{0,31}$`.
fn valid_kind(kind: &str) -> bool {
    let bytes = kind.as_bytes();
    if bytes.is_empty() || bytes.len() > 32 {
        return false;
    }
    let first = bytes[0];
    if !(first.is_ascii_lowercase() || first.is_ascii_digit()) {
        return false;
    }
    bytes[1..]
        .iter()
        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'_' || *b == b'-')
}

/// `str(spec.get(key) or "")`: Python truthiness plus `str()` for scalars.
fn py_str_or_empty(value: Option<&toml::Value>) -> String {
    let Some(value) = value else {
        return String::new();
    };
    match value {
        toml::Value::String(text) => text.clone(),
        toml::Value::Boolean(false) => String::new(),
        toml::Value::Boolean(true) => "True".to_string(),
        toml::Value::Integer(0) => String::new(),
        toml::Value::Integer(number) => number.to_string(),
        toml::Value::Float(number) if *number == 0.0 => String::new(),
        toml::Value::Float(number) => py_float_str(*number),
        toml::Value::Array(items) if items.is_empty() => String::new(),
        toml::Value::Table(table) if table.is_empty() => String::new(),
        other => other.to_string(),
    }
}

fn py_float_str(number: f64) -> String {
    if number.is_nan() {
        return "nan".to_string();
    }
    if number.is_infinite() {
        return if number > 0.0 { "inf" } else { "-inf" }.to_string();
    }
    let text = number.to_string();
    if text.contains('.') || text.contains('e') || text.contains('E') {
        text
    } else {
        format!("{text}.0")
    }
}

/// Run `/bin/sh -c <check>` with stdin null and captured output; exit 0 is
/// available. OSError, nonzero exit, and timeout are all unavailable.
fn shell_exit_ok(check: &str, timeout: Duration) -> bool {
    let child = Command::new("/bin/sh")
        .arg("-c")
        .arg(check)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn();
    let Ok(mut child) = child else {
        return false;
    };
    let out = child.stdout.take().map(drain);
    let err = child.stderr.take().map(drain);
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                thread::sleep(Duration::from_millis(10));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
        }
    };
    let Some(status) = status else {
        return false;
    };
    if let Some(handle) = out {
        let _ = handle.join();
    }
    if let Some(handle) = err {
        let _ = handle.join();
    }
    status.success()
}

fn drain(mut pipe: impl Read + Send + 'static) -> thread::JoinHandle<Vec<u8>> {
    thread::spawn(move || {
        let mut bytes = Vec::new();
        let _ = pipe.read_to_end(&mut bytes);
        bytes
    })
}

/// Recover the declaration order of tool keys from the raw TOML text:
/// `[tools.<name>]` headers and `[tools]` key/value entries.
fn scan_tool_key_order(text: &str) -> Vec<String> {
    let mut order: Vec<String> = Vec::new();
    let mut in_tools_section = false;
    for line in text.lines() {
        let trimmed = line.trim_start();
        if trimmed.starts_with('[') {
            in_tools_section = false;
            if trimmed.starts_with("[[") {
                continue;
            }
            let Some(inner) = header_inner(trimmed) else {
                continue;
            };
            let Some(segments) = split_header_segments(inner) else {
                continue;
            };
            if segments.len() == 1 && segments[0] == "tools" {
                in_tools_section = true;
            } else if segments.len() >= 2 && segments[0] == "tools" {
                push_unique(&mut order, segments[1].clone());
            }
            continue;
        }
        if in_tools_section && let Some(key) = line_key(trimmed) {
            push_unique(&mut order, key);
        }
    }
    order
}

fn push_unique(order: &mut Vec<String>, key: String) {
    if !order.contains(&key) {
        order.push(key);
    }
}

/// The first dotted key segment before a top-level `=`.
fn line_key(line: &str) -> Option<String> {
    let mut quote: Option<char> = None;
    let mut escaped = false;
    let mut equals = None;
    for (index, ch) in line.char_indices() {
        if let Some(q) = quote {
            if q == '"' {
                if escaped {
                    escaped = false;
                } else if ch == '\\' {
                    escaped = true;
                } else if ch == '"' {
                    quote = None;
                }
            } else if ch == '\'' {
                quote = None;
            }
            continue;
        }
        match ch {
            '"' | '\'' => quote = Some(ch),
            '=' => {
                equals = Some(index);
                break;
            }
            _ => {}
        }
    }
    let key = line[..equals?].trim();
    if key.is_empty() {
        return None;
    }
    split_header_segments(key)?.into_iter().next()
}

fn header_inner(line: &str) -> Option<&str> {
    let mut quote: Option<char> = None;
    let mut escaped = false;
    for (index, ch) in line.char_indices().skip(1) {
        if let Some(q) = quote {
            if q == '"' {
                if escaped {
                    escaped = false;
                } else if ch == '\\' {
                    escaped = true;
                } else if ch == '"' {
                    quote = None;
                }
            } else if ch == '\'' {
                quote = None;
            }
            continue;
        }
        match ch {
            '"' | '\'' => quote = Some(ch),
            ']' => return Some(&line[1..index]),
            '[' => return None,
            _ => {}
        }
    }
    None
}

fn split_header_segments(inner: &str) -> Option<Vec<String>> {
    let mut raw_segments: Vec<String> = Vec::new();
    let mut start = 0usize;
    let mut quote: Option<char> = None;
    let mut escaped = false;
    for (index, ch) in inner.char_indices() {
        if let Some(q) = quote {
            if q == '"' {
                if escaped {
                    escaped = false;
                } else if ch == '\\' {
                    escaped = true;
                } else if ch == '"' {
                    quote = None;
                }
            } else if ch == '\'' {
                quote = None;
            }
            continue;
        }
        match ch {
            '"' | '\'' => quote = Some(ch),
            '.' => {
                raw_segments.push(inner[start..index].trim().to_string());
                start = index + 1;
            }
            _ => {}
        }
    }
    if quote.is_some() {
        return None;
    }
    raw_segments.push(inner[start..].trim().to_string());

    let mut segments = Vec::with_capacity(raw_segments.len());
    for raw in raw_segments {
        if raw.is_empty() {
            return None;
        }
        segments.push(decode_key_segment(&raw)?);
    }
    Some(segments)
}

fn decode_key_segment(raw: &str) -> Option<String> {
    if raw.starts_with('"') || raw.starts_with('\'') {
        let parsed: toml::Table = toml::from_str(&format!("k = {raw}")).ok()?;
        parsed.get("k")?.as_str().map(str::to_string)
    } else {
        Some(raw.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn declaration_order_is_preserved_even_for_quoted_and_nested_tables() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        std::fs::write(
            &path,
            "[tools.zeta]\ndescription = \"last alphabetically\"\n\n[tools.alpha]\ndescription = \"first alphabetically\"\n\n[tools.\"mi-ddle\"]\ncheck = \"\"\n\n[tools.nested.extra]\ndescription = \"table\"\n",
        )
        .unwrap();
        let specs = load_tool_specs(&path);
        let kinds: Vec<&str> = specs.iter().map(|spec| spec.kind.as_str()).collect();
        assert_eq!(kinds, ["zeta", "alpha", "mi-ddle", "nested"]);

        let path = dir.path().join("inline.toml");
        std::fs::write(
            &path,
            "[tools]\nzeta = { description = \"z\" }\nalpha = { check = \"\" }\n",
        )
        .unwrap();
        let specs = load_tool_specs(&path);
        let kinds: Vec<&str> = specs.iter().map(|spec| spec.kind.as_str()).collect();
        assert_eq!(kinds, ["zeta", "alpha"]);
    }

    #[test]
    fn invalid_retired_and_non_table_entries_are_skipped() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        std::fs::write(
            &path,
            "[tools.enabled]\ncheck = \"true\"\n[tools.aws_readonly_profiles]\ncheck = \"true\"\n[tools.ap_bin]\ncheck = \"true\"\n[tools.Bad]\ncheck = \"true\"\n[tools.\"9ok\"]\ncheck = \"\"\n[tools.\"-bad\"]\ncheck = \"\"\n[tools.\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"]\ncheck = \"\"\n[tools]\nnot_a_table = \"x\"\n[tools.good-one_2]\ndescription = 42\ncheck = \"\"\n",
        )
        .unwrap();
        let specs = load_tool_specs(&path);
        let kinds: Vec<&str> = specs.iter().map(|spec| spec.kind.as_str()).collect();
        assert_eq!(kinds, ["9ok", "good-one_2"]);
        assert_eq!(specs[1].description, "42");
        assert_eq!(specs[1].check, "");
    }

    #[test]
    fn description_coercion_matches_python_or_empty() {
        assert_eq!(py_str_or_empty(None), "");
        assert_eq!(
            py_str_or_empty(Some(&toml::Value::String("hi".into()))),
            "hi"
        );
        assert_eq!(py_str_or_empty(Some(&toml::Value::Boolean(false))), "");
        assert_eq!(py_str_or_empty(Some(&toml::Value::Boolean(true))), "True");
        assert_eq!(py_str_or_empty(Some(&toml::Value::Integer(0))), "");
        assert_eq!(py_str_or_empty(Some(&toml::Value::Integer(7))), "7");
        assert_eq!(py_str_or_empty(Some(&toml::Value::Float(0.0))), "");
        assert_eq!(py_str_or_empty(Some(&toml::Value::Float(1.5))), "1.5");
        assert_eq!(py_str_or_empty(Some(&toml::Value::Array(vec![]))), "");
        assert_eq!(
            py_str_or_empty(Some(&toml::Value::Table(toml::Table::new()))),
            ""
        );
    }

    #[test]
    fn missing_or_invalid_config_yields_empty_list() {
        let dir = tempfile::tempdir().unwrap();
        assert!(load_tool_specs(&dir.path().join("absent.toml")).is_empty());
        let path = dir.path().join("bad.toml");
        std::fs::write(&path, "not toml [").unwrap();
        assert!(load_tool_specs(&path).is_empty());
        let path = dir.path().join("no-tools.toml");
        std::fs::write(&path, "[tools]\ngh = \"not a table\"\n").unwrap();
        assert!(load_tool_specs(&path).is_empty());
    }

    #[tokio::test]
    async fn availability_uses_empty_check_true_and_shell_exit_status() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        std::fs::write(
            &path,
            "[tools.free]\ndescription = \"no check\"\n[tools.yes]\ncheck = \"exit 0\"\n[tools.no]\ncheck = \"exit 3\"\n",
        )
        .unwrap();
        let tools = list_tools(&path).await;
        assert_eq!(
            serde_json::to_value(&tools).unwrap(),
            serde_json::json!([
                {"kind": "free", "description": "no check", "state": "enabled"},
                {"kind": "yes", "description": "", "state": "enabled"},
                {"kind": "no", "description": "", "state": "unavailable"}
            ])
        );
        assert_eq!(
            serde_json::to_string(&tools[0]).unwrap(),
            r#"{"kind":"free","description":"no check","state":"enabled"}"#
        );
    }

    #[test]
    fn timeout_kills_the_child() {
        let start = Instant::now();
        assert!(!shell_exit_ok("exec sleep 5", Duration::from_millis(50)));
        assert!(start.elapsed() < Duration::from_secs(2));
    }
}
