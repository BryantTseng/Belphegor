//! Declared external access tools for `GET /api/tools`.
//!
//! Mirrors `tools/__init__.py:116-157` and `belphegor/web/server.py:538-539`:
//! the config file is re-read on each request (missing or invalid TOML yields
//! an empty list), declaration order is preserved, and each tool's `check`
//! decides `enabled` vs `unavailable`.

use std::io::Read;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, ExitStatus, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use serde::Serialize;

use crate::config::Config;
use crate::repository::db::py_strip;

const CHECK_TIMEOUT: Duration = Duration::from_secs(30);
const CREDENTIAL_TIMEOUT: Duration = Duration::from_secs(60);
const RETIRED_KEYS: [&str; 3] = ["enabled", "aws_readonly_profiles", "ap_bin"];

/// One row of `describe_access_tools(env)`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ToolInfo {
    pub kind: String,
    pub description: String,
    pub state: &'static str,
}

/// One declared `[tools.<kind>]` table (`tools.Tool`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ToolSpec {
    pub kind: String,
    pub description: String,
    pub check: String,
    /// Env entries in declaration order; non-`cmd:` values already have
    /// `~`/`$VAR` expansion applied (`tools.Tool.__init__`).
    pub env: Vec<(String, String)>,
    pub opens_pr: bool,
    pub one_run: bool,
}

impl ToolSpec {
    /// `Tool.available()`: empty check is available, else `check` exits 0.
    pub fn available(&self) -> bool {
        spec_available(self)
    }

    /// `Tool.describe()`.
    pub fn describe(&self) -> String {
        if self.description.is_empty() {
            self.kind.clone()
        } else {
            format!("{} ({})", self.kind, self.description)
        }
    }

    /// `Tool.credentials(tmpdir)`: resolve `cmd:` and `{tmpdir}` entries.
    pub fn credentials(&self, tmpdir: &Path) -> Result<Vec<(String, String)>, String> {
        let mut resolved: Vec<(String, String)> = Vec::new();
        let tmp = tmpdir.to_string_lossy();
        for (key, value) in &self.env {
            if let Some(command) = value.strip_prefix("cmd:") {
                let mut shell = Command::new("/bin/sh");
                shell.arg("-c").arg(command);
                let (status, stdout, stderr) = match run_capture(shell, CREDENTIAL_TIMEOUT) {
                    Some((status, stdout, stderr)) => (status, stdout, stderr),
                    None => {
                        return Err(format!(
                            "`{command}` failed: timed out after {} seconds",
                            CREDENTIAL_TIMEOUT.as_secs()
                        ));
                    }
                };
                if !status.success() {
                    let stderr = String::from_utf8_lossy(&stderr).trim().to_string();
                    let stdout = String::from_utf8_lossy(&stdout).trim().to_string();
                    let detail = if !stderr.is_empty() { stderr } else { stdout };
                    let code = status
                        .code()
                        .map(|code| code.to_string())
                        .unwrap_or_else(|| "signal".to_string());
                    return Err(format!("`{command}` failed (exit {code}): {detail}"));
                }
                resolved.push((
                    key.clone(),
                    String::from_utf8_lossy(&stdout).trim().to_string(),
                ));
            } else {
                resolved.push((key.clone(), value.replace("{tmpdir}", &tmp)));
            }
        }
        Ok(resolved)
    }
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
            let available = spec_available(&spec);
            ToolInfo {
                kind: spec.kind,
                description: spec.description,
                state: if available { "enabled" } else { "unavailable" },
            }
        })
        .collect()
}

/// `tools.load_access_tools(env)` + `Tool.describe()` for agent prompts:
/// the config file is re-read fresh, unavailable tools are dropped, and
/// declaration order is preserved.
pub fn available_access_tool_descriptions(config: &Config) -> Vec<String> {
    load_tool_specs(&config.config_file)
        .into_iter()
        .filter(spec_available)
        .map(|spec| spec.describe())
        .collect()
}

/// `declared_access_tools(env)` (`tools/__init__.py:116-148`): every valid
/// declared tool, declaration order, without running `check`.
pub fn declared_tool_specs(path: &Path) -> Vec<ToolSpec> {
    load_tool_specs(path)
}

/// `load_access_tools(env)` (`tools/__init__.py:160-166`): declared tools whose
/// `check` passes, declaration order.
pub fn available_tool_specs(path: &Path) -> Vec<ToolSpec> {
    load_tool_specs(path)
        .into_iter()
        .filter(spec_available)
        .collect()
}

fn spec_available(spec: &ToolSpec) -> bool {
    spec.check.is_empty() || shell_exit_ok(&spec.check, CHECK_TIMEOUT)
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

    let mut specs: Vec<ToolSpec> = Vec::new();
    for (raw_key, value) in table {
        let kind = py_strip(raw_key).to_string();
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
        let mut env: Vec<(String, String)> = Vec::new();
        if let Some(table) = spec.get("env").and_then(toml::Value::as_table) {
            for (key, value) in table {
                let text = py_str_value(value);
                let resolved = if text.starts_with("cmd:") {
                    text
                } else {
                    expand_vars(&expand_user(&text))
                };
                env.push((key.clone(), resolved));
            }
        }
        let opens_pr = spec.get("opens_pr").is_some_and(py_truthy);
        let one_run = spec.get("one_run").is_some_and(py_truthy);
        if let Some(existing) = specs.iter_mut().find(|entry| entry.kind == kind) {
            existing.description = description;
            existing.check = check;
            existing.env = env;
            existing.opens_pr = opens_pr;
            existing.one_run = one_run;
        } else {
            specs.push(ToolSpec {
                kind,
                description,
                check,
                env,
                opens_pr,
                one_run,
            });
        }
    }
    specs
}

fn py_truthy(value: &toml::Value) -> bool {
    !py_falsy(value)
}

/// `os.path.expanduser` for the `~`/`~/` forms.
fn expand_user(text: &str) -> String {
    if text == "~" {
        return std::env::var("HOME").unwrap_or_else(|_| text.to_string());
    }
    if let Some(rest) = text.strip_prefix("~/")
        && let Ok(home) = std::env::var("HOME")
    {
        return format!("{home}/{rest}");
    }
    text.to_string()
}

/// `os.path.expandvars` for `$NAME` / `${NAME}` with process env.
fn expand_vars(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] != b'$' {
            let ch = text[i..].chars().next().unwrap();
            out.push(ch);
            i += ch.len_utf8();
            continue;
        }
        let start = i;
        if bytes.get(i + 1) == Some(&b'{') {
            if let Some(close) = text[i + 2..].find('}') {
                let name = &text[i + 2..i + 2 + close];
                if !name.is_empty()
                    && name
                        .chars()
                        .all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
                    && let Ok(value) = std::env::var(name)
                {
                    out.push_str(&value);
                    i = i + 2 + close + 1;
                    continue;
                }
            }
            out.push('$');
            i += 1;
        } else {
            let mut end = i + 1;
            while end < bytes.len() && (bytes[end].is_ascii_alphanumeric() || bytes[end] == b'_') {
                end += 1;
            }
            if end > i + 1 {
                let name = &text[i + 1..end];
                if let Ok(value) = std::env::var(name) {
                    out.push_str(&value);
                    i = end;
                    continue;
                }
            }
            out.push('$');
            i = start + 1;
        }
    }
    out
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

/// `str(spec.get(key) or "")`: Python truthiness, then `str()` semantics.
fn py_str_or_empty(value: Option<&toml::Value>) -> String {
    match value {
        Some(value) if !py_falsy(value) => py_str_value(value),
        _ => String::new(),
    }
}

fn py_falsy(value: &toml::Value) -> bool {
    match value {
        toml::Value::String(text) => text.is_empty(),
        toml::Value::Integer(number) => *number == 0,
        toml::Value::Float(number) => *number == 0.0,
        toml::Value::Boolean(flag) => !*flag,
        toml::Value::Datetime(_) => false,
        toml::Value::Array(items) => items.is_empty(),
        toml::Value::Table(table) => table.is_empty(),
    }
}

fn py_str_value(value: &toml::Value) -> String {
    match value {
        toml::Value::String(text) => text.clone(),
        toml::Value::Integer(number) => number.to_string(),
        toml::Value::Float(number) => py_float_str(*number),
        toml::Value::Boolean(flag) => if *flag { "True" } else { "False" }.to_string(),
        toml::Value::Datetime(datetime) => py_datetime_str(datetime),
        toml::Value::Array(_) | toml::Value::Table(_) => py_repr_value(value),
    }
}

fn py_repr_value(value: &toml::Value) -> String {
    match value {
        toml::Value::String(text) => py_str_repr(text),
        toml::Value::Integer(number) => number.to_string(),
        toml::Value::Float(number) => py_float_str(*number),
        toml::Value::Boolean(flag) => if *flag { "True" } else { "False" }.to_string(),
        // shortcut: datetime inside a container uses Python str() rather than
        // datetime.datetime(...) repr; upgrade if a config puts one there.
        toml::Value::Datetime(datetime) => py_datetime_str(datetime),
        toml::Value::Array(items) => format!(
            "[{}]",
            items
                .iter()
                .map(py_repr_value)
                .collect::<Vec<_>>()
                .join(", ")
        ),
        toml::Value::Table(table) => format!(
            "{{{}}}",
            table
                .iter()
                .map(|(key, value)| format!("{}: {}", py_str_repr(key), py_repr_value(value)))
                .collect::<Vec<_>>()
                .join(", ")
        ),
    }
}

fn py_str_repr(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::new();
    out.push(quote);
    for ch in text.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            ch if ch == quote => {
                out.push('\\');
                out.push(ch);
            }
            ch if (ch as u32) < 0x20 || ch as u32 == 0x7f => {
                out.push_str(&format!("\\x{:02x}", ch as u32));
            }
            ch => out.push(ch),
        }
    }
    out.push(quote);
    out
}

fn py_datetime_str(datetime: &toml::value::Datetime) -> String {
    let mut out = String::new();
    if let Some(date) = &datetime.date {
        out.push_str(&format!(
            "{:04}-{:02}-{:02}",
            date.year, date.month, date.day
        ));
    }
    if let Some(time) = &datetime.time {
        if !out.is_empty() {
            out.push(' ');
        }
        let second = time.second.unwrap_or(0);
        out.push_str(&format!(
            "{:02}:{:02}:{:02}",
            time.hour, time.minute, second
        ));
        let micros = time.nanosecond.unwrap_or(0) / 1_000;
        if micros != 0 {
            out.push_str(&format!(".{micros:06}"));
        }
    }
    if let Some(offset) = &datetime.offset {
        let minutes = match offset {
            toml::value::Offset::Z => 0,
            toml::value::Offset::Custom { minutes } => *minutes,
        };
        let sign = if minutes < 0 { '-' } else { '+' };
        let magnitude = minutes.unsigned_abs();
        out.push_str(&format!(
            "{sign}{:02}:{:02}",
            magnitude / 60,
            magnitude % 60
        ));
    }
    out
}

/// Match Python's `str(float)` / `repr(float)`: shortest round-trip digits,
/// scientific notation when the decimal exponent is below -4 or at least 16
/// (`1e+20`, `1e-05`, `1.5e+20`), otherwise fixed decimal with `.0` for
/// integral values (`100000.0`, `0.0`, `-0.0`).
fn py_float_str(number: f64) -> String {
    if number.is_nan() {
        return "nan".to_string();
    }
    if number.is_infinite() {
        return if number > 0.0 { "inf" } else { "-inf" }.to_string();
    }
    if number == 0.0 {
        return if number.is_sign_negative() {
            "-0.0"
        } else {
            "0.0"
        }
        .to_string();
    }
    let shortest = format!("{number:e}");
    let unsigned = shortest.strip_prefix('-').unwrap_or(&shortest);
    let Some((short_mantissa, _)) = unsigned.split_once('e') else {
        return number.to_string();
    };
    let digit_count = short_mantissa
        .bytes()
        .filter(u8::is_ascii_digit)
        .count()
        .max(1);
    // Rust's shortest formatter can pick the other side of an exact decimal
    // midpoint (e.g. .25 between .2 and .3). Re-round the exact binary value to
    // the same digit count with Rust's exact half-even formatter and keep it
    // when it still round-trips; otherwise keep the shortest round-trip form.
    let rounded = format!("{:.*e}", digit_count - 1, number);
    let scientific = match rounded.parse::<f64>() {
        Ok(parsed) if parsed.to_bits() == number.to_bits() => rounded,
        _ => shortest,
    };
    let (negative, rest) = match scientific.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, scientific.as_str()),
    };
    let Some((mantissa_raw, exp_raw)) = rest.split_once('e') else {
        return number.to_string();
    };
    let Ok(exponent) = exp_raw.parse::<i32>() else {
        return number.to_string();
    };
    let (int_part, frac_raw) = mantissa_raw.split_once('.').unwrap_or((mantissa_raw, ""));
    let frac = frac_raw.trim_end_matches('0');
    let mut digits = int_part.to_string();
    digits.push_str(frac);
    let mut out = String::new();
    if negative {
        out.push('-');
    }
    if !(-4..16).contains(&exponent) {
        let mantissa = if frac.is_empty() {
            int_part.to_string()
        } else {
            format!("{int_part}.{frac}")
        };
        let sign = if exponent < 0 { '-' } else { '+' };
        let magnitude = exponent.unsigned_abs();
        out.push_str(&format!("{mantissa}e{sign}{magnitude:02}"));
        return out;
    }
    let point = exponent + 1;
    if point <= 0 {
        out.push_str("0.");
        for _ in 0..(-point) {
            out.push('0');
        }
        out.push_str(&digits);
    } else {
        let point = point as usize;
        if point >= digits.len() {
            out.push_str(&digits);
            for _ in 0..(point - digits.len()) {
                out.push('0');
            }
            out.push_str(".0");
        } else {
            out.push_str(&digits[..point]);
            out.push('.');
            out.push_str(&digits[point..]);
        }
    }
    out
}

/// Run a command in its own process group, draining stdout/stderr until both
/// pipes close, all within `timeout`. On timeout the whole group is killed so a
/// background descendant cannot keep the pipes open past the deadline.
pub(crate) fn run_with_timeout(
    command: Command,
    timeout: Duration,
) -> Option<(ExitStatus, Vec<u8>)> {
    run_capture(command, timeout).map(|(status, stdout, _stderr)| (status, stdout))
}

/// Like [`run_with_timeout`] but also returns captured stderr.
fn run_capture(mut command: Command, timeout: Duration) -> Option<(ExitStatus, Vec<u8>, Vec<u8>)> {
    command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0);
    let mut child = command.spawn().ok()?;
    let pgid = child.id() as i32;
    let out = child.stdout.take().map(drain);
    let err = child.stderr.take().map(drain);
    let deadline = Instant::now() + timeout;

    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() >= deadline => {
                kill_group(pgid, &mut child);
                return None;
            }
            Ok(None) => thread::sleep(Duration::from_millis(5)),
            Err(_) => {
                kill_group(pgid, &mut child);
                return None;
            }
        }
    };

    let Some(stdout) = wait_drain(out, deadline) else {
        kill_group(pgid, &mut child);
        return None;
    };
    let Some(stderr) = wait_drain(err, deadline) else {
        kill_group(pgid, &mut child);
        return None;
    };
    Some((status, stdout, stderr))
}

fn wait_drain(handle: Option<thread::JoinHandle<Vec<u8>>>, deadline: Instant) -> Option<Vec<u8>> {
    let Some(handle) = handle else {
        return Some(Vec::new());
    };
    while !handle.is_finished() {
        if Instant::now() >= deadline {
            return None;
        }
        thread::sleep(Duration::from_millis(5));
    }
    handle.join().ok()
}

fn kill_group(pgid: i32, child: &mut std::process::Child) {
    let _ = Command::new("/bin/kill")
        .args(["-KILL", "--", &format!("-{pgid}")])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
    let _ = child.kill();
    let _ = child.wait();
}

/// Run `/bin/sh -c <check>` with stdin null and captured output; exit 0 is
/// available. OSError, nonzero exit, and timeout are all unavailable.
fn shell_exit_ok(check: &str, timeout: Duration) -> bool {
    let mut command = Command::new("/bin/sh");
    command.arg("-c").arg(check);
    run_with_timeout(command, timeout).is_some_and(|(status, _)| status.success())
}

fn drain(mut pipe: impl Read + Send + 'static) -> thread::JoinHandle<Vec<u8>> {
    thread::spawn(move || {
        let mut bytes = Vec::new();
        let _ = pipe.read_to_end(&mut bytes);
        bytes
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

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

        let path = dir.path().join("top-inline.toml");
        std::fs::write(
            &path,
            "tools = { zeta = { description = \"z\" }, alpha = { check = \"\" } }\n",
        )
        .unwrap();
        let specs = load_tool_specs(&path);
        let kinds: Vec<&str> = specs.iter().map(|spec| spec.kind.as_str()).collect();
        assert_eq!(kinds, ["zeta", "alpha"]);

        // A multiline value mentioning another table must not reorder tools.
        let path = dir.path().join("multiline.toml");
        std::fs::write(
            &path,
            "[tools.zeta]\ndescription = \"\"\"\n[tools.gamma]\n\"\"\"\n\n[tools.alpha]\ncheck = \"\"\n\n[tools.gamma]\ncheck = \"\"\n",
        )
        .unwrap();
        let specs = load_tool_specs(&path);
        let kinds: Vec<&str> = specs.iter().map(|spec| spec.kind.as_str()).collect();
        assert_eq!(kinds, ["zeta", "alpha", "gamma"]);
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
        fn toml_value(source: &str) -> toml::Value {
            toml::from_str::<toml::Table>(source)
                .unwrap()
                .get("v")
                .unwrap()
                .clone()
        }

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
        assert_eq!(py_str_or_empty(Some(&toml::Value::Float(1.0))), "1.0");
        assert_eq!(py_str_or_empty(Some(&toml::Value::Array(vec![]))), "");
        assert_eq!(
            py_str_or_empty(Some(&toml::Value::Table(toml::Table::new()))),
            ""
        );
        assert_eq!(py_str_or_empty(Some(&toml_value("v = [\"x\"]"))), "['x']");
        assert_eq!(
            py_str_or_empty(Some(&toml_value("v = { k = 1, z = \"v\" }"))),
            "{'k': 1, 'z': 'v'}"
        );
        assert_eq!(
            py_str_or_empty(Some(&toml_value(
                "v = [1, true, 2.5, [\"x\"], { k = \"v\" }]"
            ))),
            "[1, True, 2.5, ['x'], {'k': 'v'}]"
        );
        assert_eq!(
            py_str_or_empty(Some(&toml_value(
                "v = [1e20, 1e-5, 1.5e20, -887777373534812.2]"
            ))),
            "[1e+20, 1e-05, 1.5e+20, -887777373534812.2]"
        );
        assert_eq!(
            py_str_or_empty(Some(&toml_value("v = { k = 1e20, z = 1e-5 }"))),
            "{'k': 1e+20, 'z': 1e-05}"
        );
        assert_eq!(
            py_str_or_empty(Some(&toml_value("v = 1979-05-27T07:32:00Z"))),
            "1979-05-27 07:32:00+00:00"
        );
        assert_eq!(
            py_str_or_empty(Some(&toml_value("v = 1979-05-27"))),
            "1979-05-27"
        );
        assert_eq!(
            py_str_or_empty(Some(&toml_value("v = 07:32:00.123"))),
            "07:32:00.123000"
        );
    }

    #[test]
    fn float_string_matches_python_str_thresholds() {
        for (value, expected) in [
            (-887777373534812.2, "-887777373534812.2"),
            (2139774337014592.2, "2139774337014592.2"),
            (-1183798242844144.2, "-1183798242844144.2"),
            (7.120236347223045e-307, "7.120236347223045e-307"),
            (7.291122019556398e-304, "7.291122019556398e-304"),
            (5.858190679279809e-244, "5.858190679279809e-244"),
            (1e20, "1e+20"),
            (1e-5, "1e-05"),
            (1.5e20, "1.5e+20"),
            (-1e20, "-1e+20"),
            (100000.0, "100000.0"),
            (0.0, "0.0"),
            (-0.0, "-0.0"),
            (0.0001, "0.0001"),
            (1e15, "1000000000000000.0"),
            (1e16, "1e+16"),
            (123.45, "123.45"),
            (1.66185e-6, "1.66185e-06"),
            (f64::MAX, "1.7976931348623157e+308"),
            (5e-324, "5e-324"),
            (f64::MIN_POSITIVE, "2.2250738585072014e-308"),
            (9999999999999998.0, "9999999999999998.0"),
            (9007199254740992.0, "9007199254740992.0"),
            (f64::INFINITY, "inf"),
            (f64::NEG_INFINITY, "-inf"),
            (f64::NAN, "nan"),
        ] {
            assert_eq!(py_float_str(value), expected, "{value:?}");
        }
    }

    #[test]
    fn float_string_roundtrips_deterministic_f64_corpus() {
        let mut state: u64 = 0x9e37_79b9_7f4a_7c15;
        for _ in 0..2000 {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            if (state >> 52) & 0x7ff == 0x7ff {
                continue;
            }
            let value = f64::from_bits(state);
            let text = py_float_str(value);
            let parsed = text.parse::<f64>().unwrap_or_else(|err| {
                panic!("{value:?} -> {text:?} did not parse: {err}");
            });
            assert_eq!(parsed.to_bits(), value.to_bits(), "{value:?} -> {text}");
        }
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

    #[test]
    fn timeout_kills_background_process_holding_pipes() {
        let dir = tempfile::tempdir().unwrap();
        let pid_file = dir.path().join("bg.pid");
        let check = format!("sleep 5 & echo $! > '{}'", pid_file.display());
        let start = Instant::now();
        assert!(!shell_exit_ok(&check, Duration::from_millis(50)));
        assert!(start.elapsed() < Duration::from_secs(2));
        let pid: i32 = std::fs::read_to_string(&pid_file)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        let mut dead = false;
        for _ in 0..100 {
            let stat = std::fs::read_to_string(format!("/proc/{pid}/stat"));
            match stat {
                Err(_) => {
                    dead = true;
                    break;
                }
                Ok(stat)
                    if stat
                        .rsplit_once(')')
                        .and_then(|(_, rest)| rest.split_whitespace().next())
                        == Some("Z") =>
                {
                    dead = true;
                    break;
                }
                Ok(_) => std::thread::sleep(Duration::from_millis(10)),
            }
        }
        assert!(dead, "background sleep {pid} is still running");
    }

    #[test]
    fn available_tool_descriptions_filter_and_format() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        std::fs::write(
            &path,
            "[tools.free]\ndescription = \"no check\"\n[tools.bare]\ncheck = \"exit 0\"\n[tools.gone]\ndescription = \"missing\"\ncheck = \"exit 1\"\n[tools.enabled]\ndescription = \"retired\"\ncheck = \"exit 0\"\n[tools.Bad]\ndescription = \"invalid\"\ncheck = \"exit 0\"\n",
        )
        .unwrap();
        let cfg = Config::resolve(&HashMap::new(), &path);
        assert_eq!(
            available_access_tool_descriptions(&cfg),
            vec!["free (no check)".to_string(), "bare".to_string()]
        );
        assert!(
            available_access_tool_descriptions(&Config::resolve(
                &HashMap::new(),
                &dir.path().join("absent.toml")
            ))
            .is_empty()
        );
    }
}
