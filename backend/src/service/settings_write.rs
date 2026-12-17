//! `POST /api/settings` write path.
//!
//! Integration contract:
//! - The route parses the request JSON itself, checks `settings` is an object
//!   (else error `Expected JSON object with 'settings'`), and turns the JSON
//!   `restart` value's truthiness into the `restart` flag.
//! - Call [`update_settings`] (or [`update_settings_with_db`]) with the resolved
//!   config/env paths, board SQLite path and env map. On success serialize
//!   [`SettingsUpdateResponse`] verbatim (field order `ok`, `updated`,
//!   `restarting`, `restart_required`, `restart_keys`), merge non-live
//!   `updated` values into the in-memory env map with
//!   [`crate::settings::merge_updates_into_env`], and refresh the snapshot with
//!   [`crate::settings::Settings::refresh`] (or `Settings::load(&env)`) so
//!   subsequent `GET /api/settings` answers see the new values.
//! - On `Err(message)` answer `400 {"error": message}` and do not touch the
//!   snapshot. The path never restarts the process; `restarting` just echoes
//!   truthiness (the caller may request the service action separately).

use std::collections::{HashMap, HashSet};
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::Serialize;
use serde_json::Value;

use crate::settings::{self, Kind, SETTINGS, Setting};

const CONFIG_VERSION: i64 = 1;
const SECTION_ORDER: [&str; 8] = [
    "runtime", "models", "board", "tools", "paths", "pricing", "secrets", "extra",
];
const TRUE_VALUES: [&str; 4] = ["1", "true", "yes", "on"];
const FALSE_VALUES: [&str; 4] = ["0", "false", "no", "off"];
const RETIRED_ENV_PREFIXES: [&str; 1] = ["PLANKA_"];

/// `POST /api/settings` response, exact key order.
#[derive(Debug, Clone, Serialize)]
pub struct SettingsUpdateResponse {
    pub ok: bool,
    pub updated: serde_json::Map<String, Value>,
    pub restarting: bool,
    pub restart_required: bool,
    pub restart_keys: Vec<String>,
}

/// Validate and persist `raw_settings`, then compute the response fields.
///
/// `config_path` and `env_path` are the already-resolved paths (or `~`-paths;
/// they are expanded with `env`); `env` is the process/config env snapshot the
/// GET route uses. Validation happens before any read/write, in JSON order.
/// Live keys go to the board SQLite overrides; non-live keys go to config.toml.
pub fn update_settings(
    config_path: &Path,
    env_path: &Path,
    env: &HashMap<String, String>,
    raw_settings: &serde_json::Map<String, Value>,
    restart: bool,
) -> Result<SettingsUpdateResponse, String> {
    let config_file = expand_path(config_path, env);
    let toml = settings::read_config_values(&config_file);
    let db_path = settings::board_db_path(env, &toml);
    update_settings_with_db(config_path, env_path, &db_path, env, raw_settings, restart)
}

/// [`update_settings`] with the resolved board SQLite path supplied explicitly.
pub fn update_settings_with_db(
    config_path: &Path,
    env_path: &Path,
    db_path: &Path,
    env: &HashMap<String, String>,
    raw_settings: &serde_json::Map<String, Value>,
    restart: bool,
) -> Result<SettingsUpdateResponse, String> {
    let config_file = expand_path(config_path, env);
    let env_file = expand_path(env_path, env);

    // Old values are read before the write, from config.toml over the env
    // snapshot. While config.toml is absent the runtime env also carries the
    // legacy env-file fallback, so include it when computing old values for
    // the changed/restart diff.
    let config_exists = config_file.is_file();
    let legacy: HashMap<String, String> = if config_exists {
        HashMap::new()
    } else {
        load_env_file(&env_file).into_iter().collect()
    };
    let config_values = settings::read_config_values(&config_file);
    let old_settings = if config_exists {
        read_editable_settings(&config_file, env)
    } else {
        read_editable_settings_with_legacy(&config_file, env, &legacy)
    };

    // Validate in JSON insertion order.
    let mut updates: Vec<(String, String)> = Vec::new();
    let mut updated = serde_json::Map::new();
    for (key, value) in raw_settings {
        let setting = match settings::setting_by_key(key) {
            Some(setting) if !setting.secret && !setting.read_only => setting,
            _ => {
                return Err(format!(
                    "Setting {} is not editable via UI",
                    settings::quote_repr(key)
                ));
            }
        };
        let raw_text = stringify_json_value(value);
        let stripped = crate::repository::db::trim_whitespace(&raw_text).to_string();
        if stripped.contains('\n') || stripped.contains('\r') {
            return Err(format!(
                "Setting {} must be single-line",
                settings::quote_repr(key)
            ));
        }
        let normalized = validate_setting_value(setting, &stripped)?;
        updated.insert(key.clone(), Value::String(normalized.clone()));
        updates.push((key.clone(), normalized));
    }

    // The second pass encodes the already-normalized strings to TOML natives.
    let mut parsed: Vec<(&'static Setting, Native)> = Vec::with_capacity(updates.len());
    let mut live_updates: Vec<(String, String)> = Vec::new();
    let mut has_live = false;
    for (key, text) in &updates {
        let setting = settings::setting_by_key(key)
            .ok_or_else(|| format!("unknown setting {}", settings::quote_repr(key)))?;
        if setting.section.is_none() || setting.toml_key.is_none() {
            return Err(format!(
                "setting {} is derived and cannot be persisted",
                settings::quote_repr(key)
            ));
        }
        if setting.secret {
            return Err(format!(
                "setting {} is secret and cannot be updated here",
                settings::quote_repr(key)
            ));
        }
        if text.contains('\n') || text.contains('\r') {
            return Err(format!(
                "setting {} must be single-line",
                settings::quote_repr(key)
            ));
        }
        if crate::repository::runtime_settings::is_live_key(key) {
            has_live = true;
            live_updates.push((key.clone(), normalize_live_value(setting, text)));
        } else {
            parsed.push((setting, encode_setting_value(setting, text)?));
        }
    }

    // A live-only save leaves config.toml untouched; mixed saves still update
    // config.toml for their non-live keys and never write live keys into it.
    if !(has_live && parsed.is_empty()) {
        apply_config_update(&config_file, &env_file, &parsed)?;
    }
    if !live_updates.is_empty() {
        let mut defaults = HashMap::new();
        for (key, _) in &live_updates {
            if let Some(setting) = settings::setting_by_key(key) {
                defaults.insert(
                    key.clone(),
                    normalize_live_value(
                        setting,
                        &live_default_value(setting, env, &config_values, &legacy),
                    ),
                );
            }
        }
        crate::repository::runtime_settings::apply_overrides(db_path, &live_updates, &defaults)?;
    }

    // Changed keys compare the pre-write editable view to the validated
    // `updated` map; restart keys are sorted schema keys. Live keys apply
    // without a restart and are excluded.
    let mut restart_keys: Vec<String> = updates
        .iter()
        .filter(|(key, value)| {
            !crate::repository::runtime_settings::is_live_key(key)
                && old_settings.get(key).map_or("", String::as_str) != value.as_str()
                && settings::setting_by_key(key)
                    .is_some_and(|setting| setting.restart && !setting.secret && !setting.read_only)
        })
        .map(|(key, _)| key.clone())
        .collect();
    restart_keys.sort();
    restart_keys.dedup();
    let restart_required = !restart_keys.is_empty();

    Ok(SettingsUpdateResponse {
        ok: true,
        updated,
        restarting: restart,
        restart_required,
        restart_keys,
    })
}

/// Live override comparison base: TOML value, then env, then legacy env file
/// (when config.toml is absent), then the schema default.
fn live_default_value(
    setting: &Setting,
    env: &HashMap<String, String>,
    toml: &HashMap<String, String>,
    legacy: &HashMap<String, String>,
) -> String {
    let nonempty = |value: &str| {
        let stripped = crate::repository::db::trim_whitespace(value);
        (!stripped.is_empty()).then(|| stripped.to_string())
    };
    if let Some(value) = toml.get(setting.key).and_then(|value| nonempty(value)) {
        return value;
    }
    if let Some(value) = env.get(setting.key).and_then(|value| nonempty(value)) {
        return value;
    }
    if let Some(value) = legacy.get(setting.key).and_then(|value| nonempty(value)) {
        return value;
    }
    setting.default.to_string()
}

/// Canonical comparison/storage form for a live value: same validation as the
/// write path, with comma lists normalized (trimmed, deduplicated, joined by
/// `,`) so TOML defaults and UI-submitted lists compare equal.
fn normalize_live_value(setting: &Setting, value: &str) -> String {
    let stripped = crate::repository::db::trim_whitespace(value);
    let normalized =
        validate_setting_value(setting, stripped).unwrap_or_else(|_| stripped.to_string());
    if matches!(setting.kind, Kind::Models) {
        crate::providers::agent::common::parse_model_list(Some(&normalized)).join(",")
    } else {
        normalized
    }
}

// ---------------------------------------------------------------------------
// Validation
// ---------------------------------------------------------------------------

/// Convert a JSON-decoded value to text: `null` becomes empty; other values
/// use string/repr coercion (`true`/`false` as `True`/`False`, containers as
/// bracketed literals).
fn stringify_json_value(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        other => stringify_non_null_json(other),
    }
}

fn stringify_non_null_json(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(flag) => if *flag { "True" } else { "False" }.to_string(),
        Value::Number(number) => stringify_json_number(number),
        Value::String(text) => text.clone(),
        Value::Array(_) | Value::Object(_) => repr_json_value(value),
    }
}

fn repr_json_value(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(flag) => if *flag { "True" } else { "False" }.to_string(),
        Value::Number(number) => stringify_json_number(number),
        Value::String(text) => settings::quote_repr(text),
        Value::Array(items) => format!(
            "[{}]",
            items
                .iter()
                .map(repr_json_value)
                .collect::<Vec<_>>()
                .join(", ")
        ),
        Value::Object(object) => format!(
            "{{{}}}",
            object
                .iter()
                .map(|(key, value)| {
                    format!("{}: {}", settings::quote_repr(key), repr_json_value(value))
                })
                .collect::<Vec<_>>()
                .join(", ")
        ),
    }
}

fn stringify_json_number(number: &serde_json::Number) -> String {
    if let Some(value) = number.as_i64() {
        return value.to_string();
    }
    if let Some(value) = number.as_u64() {
        return value.to_string();
    }
    match number.as_f64() {
        Some(value) => settings::float_text(value),
        None => number.to_string(),
    }
}

pub(crate) fn validate_setting_value(setting: &Setting, sval: &str) -> Result<String, String> {
    let key = setting.key;

    // Blank text/path/url restores a non-empty schema default.
    if matches!(setting.kind, Kind::Text | Kind::Path | Kind::Url)
        && sval.is_empty()
        && !setting.default.is_empty()
    {
        return Ok(setting.default.to_string());
    }

    match setting.kind {
        Kind::Select => {
            let lowered = sval.to_lowercase();
            if !setting.choices.iter().any(|choice| *choice == lowered) {
                let shown: Vec<String> = setting
                    .choices
                    .iter()
                    .filter(|choice| !choice.is_empty())
                    .map(|choice| settings::quote_repr(choice))
                    .collect();
                let suffix = if setting.choices.contains(&"") {
                    " (or empty)"
                } else {
                    ""
                };
                return Err(format!(
                    "{key} must be one of [{}]{suffix}",
                    shown.join(", ")
                ));
            }
            Ok(lowered)
        }
        Kind::Bool => {
            let lowered = sval.to_lowercase();
            if TRUE_VALUES.contains(&lowered.as_str()) {
                return Ok("1".to_string());
            }
            // An empty (whitespace-only is already stripped) value is one of
            // the falsy spellings, alongside `0`/`false`/`no`/`off`.
            if lowered.is_empty() || FALSE_VALUES.contains(&lowered.as_str()) {
                return Ok("0".to_string());
            }
            Err(format!(
                "{key} must be a boolean (1/0, true/false, yes/no, on/off)"
            ))
        }
        Kind::Int | Kind::Float => {
            if sval.is_empty() {
                if setting.default.is_empty() {
                    return Ok(String::new());
                }
                return Err(format!("{key} is required"));
            }
            let number = if setting.kind == Kind::Int {
                let parsed =
                    parse_decimal_int(sval).ok_or_else(|| format!("{key} must be an integer"))?;
                let compare = parsed.as_f64();
                if let Some(minimum) = setting.minimum
                    && compare < minimum
                {
                    return Err(format!("{key} must be at least {}", format_bound(minimum)));
                }
                if let Some(maximum) = setting.maximum
                    && compare > maximum
                {
                    return Err(format!("{key} must be at most {}", format_bound(maximum)));
                }
                return Ok(parsed.normalized());
            } else {
                let parsed =
                    parse_decimal_float(sval).ok_or_else(|| format!("{key} must be a number"))?;
                if !parsed.is_finite() {
                    return Err(format!("{key} must be a finite number"));
                }
                if let Some(minimum) = setting.minimum
                    && parsed < minimum
                {
                    return Err(format!("{key} must be at least {}", format_bound(minimum)));
                }
                if let Some(maximum) = setting.maximum
                    && parsed > maximum
                {
                    return Err(format!("{key} must be at most {}", format_bound(maximum)));
                }
                parsed
            };
            Ok(settings::float_str(number))
        }
        Kind::Url => {
            if sval.is_empty() {
                return Ok(String::new());
            }
            if !valid_http_url(sval) {
                return Err(format!("{key} must be an http:// or https:// URL"));
            }
            Ok(sval.to_string())
        }
        Kind::Path => {
            if sval.contains('\0') {
                return Err(format!("{key} must not contain null bytes"));
            }
            Ok(sval.to_string())
        }
        Kind::List => {
            if key == "BELPHEGOR_REPOS" {
                let entries: Vec<String> = sval
                    .split(',')
                    .map(crate::repository::db::trim_whitespace)
                    .filter(|entry| !entry.is_empty())
                    .map(str::to_string)
                    .collect();
                for entry in &entries {
                    let Some((name, path)) = entry.split_once('=') else {
                        return Err("BELPHEGOR_REPOS entries must be name=path".to_string());
                    };
                    if crate::repository::db::trim_whitespace(name).is_empty()
                        || crate::repository::db::trim_whitespace(path).is_empty()
                    {
                        return Err("BELPHEGOR_REPOS entries must be name=path".to_string());
                    }
                }
                return Ok(entries.join(","));
            }
            Ok(sval.to_string())
        }
        Kind::Json => {
            if sval.is_empty() {
                return Ok(String::new());
            }
            let _: Value =
                serde_json::from_str(sval).map_err(|_| format!("{key} must be valid JSON"))?;
            Ok(sval.to_string())
        }
        Kind::Model => {
            if sval.is_empty() {
                if setting.default.is_empty() {
                    return Ok(String::new());
                }
                return Err(format!("{key} must be a single non-empty model id"));
            }
            if sval.contains(',') {
                return Err(format!("{key} accepts a single model id, not a list"));
            }
            Ok(sval.to_string())
        }
        Kind::Models => Ok(sval.to_string()),
        // Text (and the blank-default path above): single-line text passes.
        Kind::Text => Ok(sval.to_string()),
    }
}

/// Parse a decimal integer literal for validation, preserving normalized
/// decimal spelling (leading zeros and `+` dropped, `-0` becomes `0`).
/// Non-ASCII digits are rejected; magnitudes beyond `i128` keep sign and digits
/// so bounds comparisons saturate to infinity.
enum ParsedInt {
    Fits(i128),
    Huge { negative: bool, digits: String },
}

impl ParsedInt {
    fn as_f64(&self) -> f64 {
        match self {
            ParsedInt::Fits(number) => *number as f64,
            ParsedInt::Huge { negative, .. } => {
                if *negative {
                    f64::NEG_INFINITY
                } else {
                    f64::INFINITY
                }
            }
        }
    }

    fn normalized(&self) -> String {
        match self {
            ParsedInt::Fits(number) => number.to_string(),
            ParsedInt::Huge { negative, digits } => {
                if *negative {
                    format!("-{digits}")
                } else {
                    digits.clone()
                }
            }
        }
    }
}

fn parse_decimal_int(text: &str) -> Option<ParsedInt> {
    let chars: Vec<char> = text.chars().collect();
    let mut index = 0;
    let mut negative = false;
    if index < chars.len() && (chars[index] == '+' || chars[index] == '-') {
        negative = chars[index] == '-';
        index += 1;
    }
    if index >= chars.len() || !chars[index].is_ascii_digit() {
        return None;
    }
    let mut digits = String::new();
    let mut previous_digit = false;
    while index < chars.len() {
        let ch = chars[index];
        if ch.is_ascii_digit() {
            digits.push(ch);
            previous_digit = true;
            index += 1;
        } else if ch == '_' {
            // An underscore must sit between digits.
            if !previous_digit || index + 1 >= chars.len() || !chars[index + 1].is_ascii_digit() {
                return None;
            }
            previous_digit = false;
            index += 1;
        } else {
            return None;
        }
    }
    let trimmed = digits.trim_start_matches('0');
    let normalized_digits = if trimmed.is_empty() { "0" } else { trimmed };
    let negative = negative && normalized_digits != "0";
    let signed = if negative {
        format!("-{normalized_digits}")
    } else {
        normalized_digits.to_string()
    };
    match signed.parse::<i128>() {
        Ok(number) => Some(ParsedInt::Fits(number)),
        Err(_) => Some(ParsedInt::Huge {
            negative,
            digits: normalized_digits.to_string(),
        }),
    }
}

fn parse_decimal_float(text: &str) -> Option<f64> {
    let stripped = crate::repository::db::trim_whitespace(text);
    if stripped.is_empty() {
        return None;
    }
    let lowered = stripped.to_lowercase();
    let (negative, body) = match lowered.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, lowered.strip_prefix('+').unwrap_or(&lowered)),
    };
    match body {
        "inf" | "infinity" => {
            return Some(if negative {
                f64::NEG_INFINITY
            } else {
                f64::INFINITY
            });
        }
        "nan" => return Some(f64::NAN),
        _ => {}
    }
    // shortcut: underscores are stripped without validating their placement
    // (`1__0` passes here); tighten if stricter number syntax is needed.
    let cleaned: String = stripped.chars().filter(|ch| *ch != '_').collect();
    cleaned.parse::<f64>().ok()
}

/// Format a schema bound in compact general notation (all bounds are small
/// integers).
fn format_bound(number: f64) -> String {
    if number == 0.0 {
        return "0".to_string();
    }
    let formatted = format!("{number:.5e}");
    let Some((mantissa, exponent)) = formatted.split_once('e') else {
        return formatted;
    };
    let exponent: i32 = exponent.parse().unwrap_or(0);
    let mantissa = mantissa.trim_end_matches('0').trim_end_matches('.');
    if (-4..6).contains(&exponent) {
        let negative = mantissa.starts_with('-');
        let digits: String = mantissa.chars().filter(|ch| ch.is_ascii_digit()).collect();
        let point = 1 + exponent;
        let mut out = String::new();
        if negative {
            out.push('-');
        }
        if point <= 0 {
            out.push_str("0.");
            out.push_str(&"0".repeat((-point) as usize));
            out.push_str(&digits);
        } else if point as usize >= digits.len() {
            out.push_str(&digits);
            out.push_str(&"0".repeat(point as usize - digits.len()));
        } else {
            out.push_str(&digits[..point as usize]);
            out.push('.');
            out.push_str(&digits[point as usize..]);
        }
        out
    } else {
        let sign = if exponent < 0 { '-' } else { '+' };
        format!("{mantissa}e{sign}{:02}", exponent.abs())
    }
}

/// HTTP URL check: `http` or `https` scheme with a non-empty authority.
fn valid_http_url(text: &str) -> bool {
    let Some((scheme, rest)) = text.split_once(':') else {
        return false;
    };
    if scheme.is_empty() {
        return false;
    }
    let mut scheme_chars = scheme.chars();
    let Some(first) = scheme_chars.next() else {
        return false;
    };
    if !first.is_ascii_alphabetic() {
        return false;
    }
    if !scheme_chars.all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '+' | '-' | '.')) {
        return false;
    }
    let scheme = scheme.to_ascii_lowercase();
    if scheme != "http" && scheme != "https" {
        return false;
    }
    let Some(after_slashes) = rest.strip_prefix("//") else {
        return false;
    };
    let authority = after_slashes.split(['/', '?', '#']).next().unwrap_or("");
    !authority.is_empty()
}

// ---------------------------------------------------------------------------
// TOML encoding / decoding
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq)]
enum Native {
    Bool(bool),
    Int(i128),
    Float(f64),
    Str(String),
    Array(Vec<String>),
}

fn encode_setting_value(setting: &Setting, raw: &str) -> Result<Native, String> {
    match setting.kind {
        Kind::Int => {
            let text = crate::repository::db::trim_whitespace(raw);
            let parsed = parse_decimal_int(text)
                .ok_or_else(|| format!("{}: expected an integer", setting.key))?;
            match parsed {
                ParsedInt::Fits(number) => Ok(Native::Int(number)),
                ParsedInt::Huge { .. } => Err(format!("{}: expected an integer", setting.key)),
            }
        }
        Kind::Float => {
            let text = crate::repository::db::trim_whitespace(raw);
            let number = parse_decimal_float(text)
                .ok_or_else(|| format!("{}: expected a number", setting.key))?;
            Ok(Native::Float(number))
        }
        Kind::Bool => {
            let lowered = crate::repository::db::trim_whitespace(raw).to_lowercase();
            if TRUE_VALUES.contains(&lowered.as_str()) {
                Ok(Native::Bool(true))
            } else if FALSE_VALUES.contains(&lowered.as_str()) {
                Ok(Native::Bool(false))
            } else {
                Err(format!("{}: expected a boolean", setting.key))
            }
        }
        Kind::List | Kind::Models => Ok(Native::Array(
            raw.split(',')
                .map(crate::repository::db::trim_whitespace)
                .filter(|part| !part.is_empty())
                .map(str::to_string)
                .collect(),
        )),
        // JSON blobs stay byte-for-byte TOML strings.
        Kind::Json => Ok(Native::Str(raw.to_string())),
        Kind::Select | Kind::Model | Kind::Path | Kind::Url | Kind::Text => {
            Ok(Native::Str(raw.to_string()))
        }
    }
}

// ---------------------------------------------------------------------------
// Config update
// ---------------------------------------------------------------------------

/// Ordered `data` mapping used by `render_config`; first-insertion order
/// matters for `[extra]` and unknown TOML keys.
struct ConfigData {
    version: i64,
    sections: Vec<(String, Vec<(String, Native)>)>,
}

impl ConfigData {
    fn new() -> Self {
        Self {
            version: CONFIG_VERSION,
            sections: Vec::new(),
        }
    }

    fn set(&mut self, section: &str, key: &str, value: Native) {
        if let Some((_, rows)) = self.sections.iter_mut().find(|(name, _)| name == section) {
            if let Some((_, existing)) = rows.iter_mut().find(|(name, _)| name == key) {
                *existing = value;
            } else {
                rows.push((key.to_string(), value));
            }
            return;
        }
        self.sections
            .push((section.to_string(), vec![(key.to_string(), value)]));
    }

    fn section(&self, section: &str) -> Option<&[(String, Native)]> {
        self.sections
            .iter()
            .find(|(name, _)| name == section)
            .map(|(_, rows)| rows.as_slice())
    }
}

fn default_config_data() -> ConfigData {
    let mut data = ConfigData::new();
    for setting in SETTINGS.iter() {
        let (Some(section), Some(key)) = (setting.section, setting.toml_key) else {
            continue;
        };
        let native = encode_setting_value(setting, setting.default)
            .unwrap_or_else(|_| Native::Str(setting.default.to_string()));
        data.set(section, key, native);
    }
    data
}

fn seed_from_legacy_env(data: &mut ConfigData, env_path: &Path) {
    if !env_path.is_file() {
        return;
    }
    for (raw_key, raw) in load_env_file(env_path) {
        if RETIRED_ENV_PREFIXES
            .iter()
            .any(|prefix| raw_key.to_uppercase().starts_with(prefix))
        {
            continue;
        }
        let Some(setting) = settings::setting_by_key(&raw_key) else {
            data.set("extra", &raw_key, Native::Str(raw));
            continue;
        };
        let (Some(section), Some(key)) = (setting.section, setting.toml_key) else {
            continue;
        };
        let Ok(native) = encode_setting_value(setting, &raw) else {
            continue;
        };
        data.set(section, key, native);
    }
}

fn comment_text(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn toml_string(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    out.push('"');
    for ch in text.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            '\u{08}' => out.push_str("\\b"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\u{0c}' => out.push_str("\\f"),
            '\r' => out.push_str("\\r"),
            other if (other as u32) < 0x20 || other == '\u{7f}' => {
                out.push_str(&format!("\\u{:04X}", other as u32));
            }
            other => out.push(other),
        }
    }
    out.push('"');
    out
}

fn toml_key(key: &str) -> String {
    if !key.is_empty()
        && key
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
    {
        key.to_string()
    } else {
        toml_string(key)
    }
}

fn toml_value(value: &Native) -> String {
    match value {
        Native::Bool(flag) => if *flag { "true" } else { "false" }.to_string(),
        Native::Int(number) => number.to_string(),
        Native::Float(number) => settings::float_text(*number),
        Native::Array(items) => format!(
            "[{}]",
            items
                .iter()
                .map(|item| toml_string(item))
                .collect::<Vec<_>>()
                .join(", ")
        ),
        Native::Str(text) => toml_string(text),
    }
}

fn ordered_items(section: &str, rows: &[(String, Native)]) -> Vec<(String, Native)> {
    let mut items = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    if section != "extra" {
        for setting in SETTINGS.iter() {
            if setting.section != Some(section) {
                continue;
            }
            let Some(key) = setting.toml_key else {
                continue;
            };
            if let Some((_, value)) = rows.iter().find(|(name, _)| name == key) {
                items.push((key.to_string(), value.clone()));
                seen.insert(key.to_string());
            }
        }
    }
    for (key, value) in rows {
        if !seen.contains(key) {
            items.push((key.clone(), value.clone()));
        }
    }
    items
}

fn render_config(data: &ConfigData) -> String {
    let mut lines: Vec<String> = vec![format!("config_version = {}", data.version), String::new()];
    for section in SECTION_ORDER {
        let Some(rows) = data.section(section) else {
            continue;
        };
        if rows.is_empty() {
            continue;
        }
        lines.push(format!("[{section}]"));
        for (key, value) in ordered_items(section, rows) {
            if let Some(setting) = settings::setting_by_toml(section, &key)
                && !setting.help.is_empty()
            {
                lines.push(format!("# {}", comment_text(setting.help)));
            }
            lines.push(format!("{} = {}", toml_key(&key), toml_value(&value)));
        }
        lines.push(String::new());
    }
    while lines.last().is_some_and(|line| line.is_empty()) {
        lines.pop();
    }
    lines.join("\n") + "\n"
}

/// Fallback config when `config.example.toml` is missing.
pub(crate) fn render_empty_config() -> String {
    render_config(&ConfigData::new())
}

/// Bootstrap config update: validate env-style updates, then create or update
/// the TOML file atomically.
pub(crate) fn update_config_with_secret(
    config_file: &Path,
    env_file: &Path,
    updates: &[(String, String)],
) -> Result<(), String> {
    let mut parsed: Vec<(&'static Setting, Native)> = Vec::with_capacity(updates.len());
    for (key, raw) in updates {
        let setting = settings::setting_by_key(key)
            .ok_or_else(|| format!("unknown setting {}", settings::quote_repr(key)))?;
        if setting.section.is_none() || setting.toml_key.is_none() {
            return Err(format!(
                "setting {} is derived and cannot be persisted",
                settings::quote_repr(key)
            ));
        }
        if raw.contains('\n') || raw.contains('\r') {
            return Err(format!(
                "setting {} must be single-line",
                settings::quote_repr(key)
            ));
        }
        parsed.push((setting, encode_setting_value(setting, raw)?));
    }
    apply_config_update(config_file, env_file, &parsed)
}

fn apply_config_update(
    config_file: &Path,
    env_file: &Path,
    parsed: &[(&'static Setting, Native)],
) -> Result<(), String> {
    if !config_file.is_file() {
        let mut data = default_config_data();
        seed_from_legacy_env(&mut data, env_file);
        for (setting, native) in parsed {
            let (Some(section), Some(key)) = (setting.section, setting.toml_key) else {
                continue;
            };
            data.set(section, key, native.clone());
        }
        let rendered = render_config(&data);
        write_config_atomic(config_file, &rendered).map_err(|err| err.to_string())?;
        return Ok(());
    }

    // Universal newlines: CRLF/CR become LF before updating TOML text, while
    // invalid UTF-8 bytes become U+FFFD.
    let bytes = fs::read(config_file).map_err(|err| err.to_string())?;
    let decoded = String::from_utf8_lossy(&bytes);
    let text = normalize_newlines(&decoded);

    if let Err(err) = toml::from_str::<toml::Value>(&text) {
        return Err(format!(
            "invalid TOML in {}: {}",
            config_file.display(),
            err
        ));
    }

    let mut updated_text = text.clone();
    for (setting, native) in parsed {
        let (Some(section), Some(key)) = (setting.section, setting.toml_key) else {
            continue;
        };
        updated_text = update_toml_text(&updated_text, section, key, &toml_value(native));
    }

    if let Err(err) = toml::from_str::<toml::Value>(&updated_text) {
        return Err(format!(
            "internal TOML update produced invalid output: {err}"
        ));
    }

    if updated_text != text {
        write_config_atomic(config_file, &updated_text).map_err(|err| err.to_string())?;
    }
    Ok(())
}

pub(crate) fn normalize_newlines(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\r' {
            if chars.peek() == Some(&'\n') {
                chars.next();
            }
            out.push('\n');
        } else {
            out.push(ch);
        }
    }
    out
}

pub(crate) fn splitlines_keepends(text: &str) -> Vec<String> {
    let mut lines = Vec::new();
    let mut start = 0usize;
    let bytes = text.as_bytes();
    let mut index = 0usize;
    while index < text.len() {
        let ch = text[index..].chars().next().unwrap();
        let ch_len = ch.len_utf8();
        let is_break = matches!(
            ch,
            '\n' | '\r'
                | '\u{0b}'
                | '\u{0c}'
                | '\u{1c}'
                | '\u{1d}'
                | '\u{1e}'
                | '\u{85}'
                | '\u{2028}'
                | '\u{2029}'
        );
        if !is_break {
            index += ch_len;
            continue;
        }
        let mut end = index + ch_len;
        if ch == '\r' && end < text.len() && bytes[end] == b'\n' {
            end += 1;
        }
        lines.push(text[start..end].to_string());
        start = end;
        index = end;
    }
    if start < text.len() {
        lines.push(text[start..].to_string());
    }
    lines
}

pub(crate) fn strip_line_ending(line: &str) -> &str {
    if let Some(stripped) = line.strip_suffix("\r\n") {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\n') {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\r') {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\u{0b}') {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\u{0c}') {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\u{1c}') {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\u{1d}') {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\u{1e}') {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\u{85}') {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\u{2028}') {
        return stripped;
    }
    if let Some(stripped) = line.strip_suffix('\u{2029}') {
        return stripped;
    }
    line
}

/// Space definition: Unicode whitespace plus `U+001C`–`U+001F` and `U+0085`.
fn is_extended_space(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\u{1c}'..='\u{1f}' | '\u{85}')
}

/// Parse an env-file value: strip whitespace, honor double/single quotes
/// (double quotes support `\"`/`\\`), and for unquoted values cut at a `#`
/// preceded by whitespace.
fn strip_env_value(value: &str) -> String {
    let text = crate::repository::db::trim_whitespace(value);
    if text.is_empty() {
        return String::new();
    }
    if let Some(rest) = text.strip_prefix('"') {
        let mut out = String::new();
        let chars: Vec<char> = rest.chars().collect();
        let mut index = 0usize;
        while index < chars.len() {
            let ch = chars[index];
            if ch == '\\' && index + 1 < chars.len() {
                let next = chars[index + 1];
                if next == '"' || next == '\\' {
                    out.push(next);
                    index += 2;
                    continue;
                }
                out.push(ch);
                index += 1;
                continue;
            }
            if ch == '"' {
                return out;
            }
            out.push(ch);
            index += 1;
        }
        return out;
    }
    if let Some(rest) = text.strip_prefix('\'') {
        return match rest.find('\'') {
            Some(end) => rest[..end].to_string(),
            None => rest.to_string(),
        };
    }
    // Unquoted values may end at ` # comment`.
    let chars: Vec<char> = text.chars().collect();
    for (index, ch) in chars.iter().enumerate() {
        if *ch != '#' || index == 0 || !is_extended_space(chars[index - 1]) {
            continue;
        }
        let mut run_start = index;
        while run_start > 0 && is_extended_space(chars[run_start - 1]) {
            run_start -= 1;
        }
        let before: String = chars[..run_start].iter().collect();
        return crate::repository::db::trim_whitespace(&before).to_string();
    }
    text.to_string()
}

/// Parse an env-file line: optional leading `export` + whitespace, a
/// `[A-Za-z_][A-Za-z0-9_]*` key, surrounding whitespace, `=`, then the raw
/// value. A bare `export=1` falls back to treating `export` as the key.
pub(crate) fn parse_env_line(line: &str) -> Option<(String, String)> {
    let chars: Vec<char> = line.chars().collect();
    let len = chars.len();
    let mut start = 0usize;
    while start < len && is_extended_space(chars[start]) {
        start += 1;
    }
    let parse_at = |mut pos: usize| -> Option<(String, String)> {
        if pos >= len {
            return None;
        }
        let first = chars[pos];
        if !(first.is_ascii_alphabetic() || first == '_') {
            return None;
        }
        let key_start = pos;
        pos += 1;
        while pos < len && (chars[pos].is_ascii_alphanumeric() || chars[pos] == '_') {
            pos += 1;
        }
        let key: String = chars[key_start..pos].iter().collect();
        while pos < len && is_extended_space(chars[pos]) {
            pos += 1;
        }
        if pos >= len || chars[pos] != '=' {
            return None;
        }
        pos += 1;
        while pos < len && is_extended_space(chars[pos]) {
            pos += 1;
        }
        let raw: String = chars[pos..].iter().collect();
        Some((key, raw))
    };
    if start + 6 <= len {
        let export: String = chars[start..start + 6].iter().collect();
        if export == "export" && start + 6 < len && is_extended_space(chars[start + 6]) {
            let mut pos = start + 6;
            while pos < len && is_extended_space(chars[pos]) {
                pos += 1;
            }
            if let Some(result) = parse_at(pos) {
                return Some(result);
            }
        }
    }
    parse_at(start)
}

/// Read an env file, preserving first-seen key order and letting later entries
/// overwrite values. Missing/unreadable files yield an empty list.
pub(crate) fn load_env_file(path: &Path) -> Vec<(String, String)> {
    let metadata = match fs::metadata(path) {
        Ok(metadata) => metadata,
        Err(_) => return Vec::new(),
    };
    if !metadata.is_file() {
        return Vec::new();
    }
    let bytes = match fs::read(path) {
        Ok(bytes) => bytes,
        Err(_) => return Vec::new(),
    };
    let text = String::from_utf8_lossy(&bytes).into_owned();
    let mut values: Vec<(String, String)> = Vec::new();
    for raw_line in splitlines_keepends(&text) {
        let line = strip_line_ending(&raw_line);
        let stripped = crate::repository::db::trim_whitespace(line);
        if stripped.is_empty() || stripped.starts_with('#') {
            continue;
        }
        let Some((key, raw_value)) = parse_env_line(line) else {
            continue;
        };
        let value = strip_env_value(&raw_value);
        if let Some((_, existing)) = values.iter_mut().find(|(name, _)| *name == key) {
            *existing = value;
        } else {
            values.push((key, value));
        }
    }
    values
}

// ---------------------------------------------------------------------------
// Existing-text update
// ---------------------------------------------------------------------------

fn rstrip_crlf(line: &str) -> &str {
    line.trim_end_matches(['\r', '\n'])
}

fn section_name(line: &str) -> Option<String> {
    let content = rstrip_crlf(line);
    let chars: Vec<char> = content.chars().collect();
    let mut index = 0usize;
    while index < chars.len() && is_extended_space(chars[index]) {
        index += 1;
    }
    if index >= chars.len() || chars[index] != '[' {
        return None;
    }
    let inner_start = index + 1;
    let mut close = None;
    for (offset, ch) in chars[inner_start..].iter().enumerate() {
        if *ch == ']' {
            close = Some(inner_start + offset);
            break;
        }
    }
    let close = close?;
    if close == inner_start {
        return None;
    }
    let inner: String = chars[inner_start..close].iter().collect();
    let mut rest = close + 1;
    while rest < chars.len() && is_extended_space(chars[rest]) {
        rest += 1;
    }
    if rest < chars.len() && chars[rest] != '#' {
        return None;
    }
    Some(inner)
}

fn section_span(lines: &[String], section: &str) -> Option<(usize, usize)> {
    let mut start = None;
    for (index, line) in lines.iter().enumerate() {
        if let Some(name) = section_name(line)
            && crate::repository::db::trim_whitespace(&name) == section
        {
            start = Some(index);
            break;
        }
    }
    let start = start?;
    let mut end = lines.len();
    for (index, line) in lines.iter().enumerate().skip(start + 1) {
        if section_name(line).is_some() {
            end = index;
            break;
        }
    }
    Some((start, end))
}

/// First `#` comment outside quoted strings, with trailing spaces trimmed.
fn trailing_comment(line: &str) -> Option<&str> {
    let mut in_double = false;
    let mut in_single = false;
    let mut escaped = false;
    for (index, ch) in line.char_indices() {
        if in_double {
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_double = false;
            }
            continue;
        }
        if in_single {
            if ch == '\'' {
                in_single = false;
            }
            continue;
        }
        if ch == '"' {
            in_double = true;
        } else if ch == '\'' {
            in_single = true;
        } else if ch == '#' {
            return Some(line[index..].trim_end_matches(is_extended_space));
        }
    }
    None
}

fn key_line_matches(content: &str, key: &str) -> bool {
    let chars: Vec<char> = content.chars().collect();
    let mut index = 0usize;
    while index < chars.len() && is_extended_space(chars[index]) {
        index += 1;
    }
    let key_chars: Vec<char> = key.chars().collect();
    let quoted_chars: Vec<char> = format!("\"{key}\"").chars().collect();
    let after_key = if chars[index..].starts_with(&key_chars) {
        key_chars.len()
    } else if chars[index..].starts_with(&quoted_chars) {
        quoted_chars.len()
    } else {
        return false;
    };
    let mut pos = index + after_key;
    while pos < chars.len() && is_extended_space(chars[pos]) {
        pos += 1;
    }
    pos < chars.len() && chars[pos] == '='
}

fn update_toml_text(text: &str, section: &str, key: &str, value_text: &str) -> String {
    let mut lines = splitlines_keepends(text);
    let newline = if lines.first().is_some_and(|line| line.ends_with("\r\n")) {
        "\r\n"
    } else {
        "\n"
    };
    let Some((start, end)) = section_span(&lines, section) else {
        if let Some(last) = lines.last_mut()
            && !last.ends_with('\n')
            && !last.ends_with('\r')
        {
            last.push_str(newline);
        }
        if lines
            .last()
            .is_some_and(|line| !crate::repository::db::trim_whitespace(line).is_empty())
        {
            lines.push(newline.to_string());
        }
        lines.push(format!("[{section}]{newline}"));
        lines.push(format!("{key} = {value_text}{newline}"));
        return lines.concat();
    };

    for index in (start + 1)..end {
        let content = rstrip_crlf(&lines[index]);
        if !key_line_matches(content, key) {
            continue;
        }
        let suffix = match trailing_comment(content) {
            Some(comment) => {
                // The first occurrence of the comment text controls the
                // spacing kept before it, even if an identical substring sits
                // earlier inside a quoted value.
                let offset = content.find(comment).unwrap_or(0);
                let before = &content[..offset];
                let trimmed = before.trim_end_matches(is_extended_space);
                let spacing = &before[trimmed.len()..];
                format!("{spacing}{comment}")
            }
            None => String::new(),
        };
        lines[index] = format!("{key} = {value_text}{suffix}{newline}");
        return lines.concat();
    }

    let mut insert_at = end;
    while insert_at > start + 1
        && crate::repository::db::trim_whitespace(&lines[insert_at - 1]).is_empty()
    {
        insert_at -= 1;
    }
    if insert_at > 0
        && !lines[insert_at - 1].ends_with('\n')
        && !lines[insert_at - 1].ends_with('\r')
    {
        lines[insert_at - 1].push_str(newline);
    }
    lines.insert(insert_at, format!("{key} = {value_text}{newline}"));
    lines.concat()
}

// ---------------------------------------------------------------------------
// Atomic write
// ---------------------------------------------------------------------------

fn expand_path(path: &Path, env: &HashMap<String, String>) -> PathBuf {
    let text = path.to_string_lossy();
    if text == "~" || text.starts_with("~/") {
        return settings::expand_home(&text, env);
    }
    path.to_path_buf()
}

fn resolve_target(path: &Path) -> PathBuf {
    let mut current = path.to_path_buf();
    for _ in 0..40 {
        match fs::symlink_metadata(&current) {
            Ok(metadata) if metadata.file_type().is_symlink() => {
                let Ok(link) = fs::read_link(&current) else {
                    break;
                };
                current = if link.is_absolute() {
                    link
                } else {
                    current.parent().unwrap_or(Path::new(".")).join(link)
                };
            }
            _ => break,
        }
    }
    if let Ok(real) = fs::canonicalize(&current) {
        return real;
    }
    if let (Some(parent), Some(name)) = (current.parent(), current.file_name()) {
        let parent = if parent.as_os_str().is_empty() {
            Path::new(".")
        } else {
            parent
        };
        if let Ok(real_parent) = fs::canonicalize(parent) {
            return real_parent.join(name);
        }
    }
    current
}

fn set_mode(path: &Path, mode: u32) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;

        fs::set_permissions(path, fs::Permissions::from_mode(mode))
    }
    #[cfg(not(unix))]
    {
        let _ = (path, mode);
        Ok(())
    }
}

fn private_dir(target: &Path) -> std::io::Result<()> {
    let parent = match target.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => parent,
        _ => Path::new("."),
    };
    fs::create_dir_all(parent)?;
    // Best effort; ignore permission errors.
    let _ = set_mode(parent, 0o700);
    Ok(())
}

fn create_temp_file(parent: &Path, name: &std::ffi::OsStr) -> std::io::Result<(PathBuf, fs::File)> {
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    let pid = std::process::id();
    for _ in 0..1000 {
        let nonce = COUNTER.fetch_add(1, Ordering::Relaxed);
        let mut file_name = std::ffi::OsString::from(".");
        file_name.push(name);
        file_name.push(format!(".{pid}.{nonce}.{stamp}"));
        let candidate = parent.join(file_name);
        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        match options.open(&candidate) {
            Ok(file) => return Ok((candidate, file)),
            Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err),
        }
    }
    Err(std::io::Error::new(
        std::io::ErrorKind::AlreadyExists,
        "could not create a config temp file",
    ))
}

/// Resolve symlinks, ensure the parent is private (best effort), write + fsync
/// a temp file in the target dir, chmod 0600, replace, then chmod the target
/// 0600 (best effort).
pub(crate) fn write_config_atomic(path: &Path, text: &str) -> std::io::Result<PathBuf> {
    let target = resolve_target(path);
    private_dir(&target)?;
    let parent = match target.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => parent,
        _ => Path::new("."),
    };
    let name = target
        .file_name()
        .map(std::ffi::OsStr::to_os_string)
        .unwrap_or_else(|| std::ffi::OsString::from("config.toml"));
    let (tmp_path, mut file) = create_temp_file(parent, &name)?;
    let result = (|| -> std::io::Result<()> {
        file.write_all(text.as_bytes())?;
        file.flush()?;
        file.sync_all()?;
        drop(file);
        set_mode(&tmp_path, 0o600)?;
        fs::rename(&tmp_path, &target)?;
        let _ = set_mode(&target, 0o600);
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(&tmp_path);
    }
    result.map(|()| target)
}

fn read_editable_settings(
    config_file: &Path,
    env: &HashMap<String, String>,
) -> HashMap<String, String> {
    read_editable_settings_with_legacy(config_file, env, &HashMap::new())
}

fn read_editable_settings_with_legacy(
    config_file: &Path,
    env: &HashMap<String, String>,
    legacy: &HashMap<String, String>,
) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for setting in SETTINGS
        .iter()
        .filter(|setting| !setting.secret && !setting.read_only)
    {
        let raw = setting.key.to_string();
        let from_env = if env.contains_key(setting.key) {
            env.get(setting.key).map_or("", String::as_str)
        } else {
            legacy.get(setting.key).map_or("", String::as_str)
        };
        out.insert(
            raw,
            crate::repository::db::trim_whitespace(from_env).to_string(),
        );
    }
    for (key, value) in settings::read_config_values(config_file) {
        if out.contains_key(&key) {
            out.insert(key, value);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn map(value: Value) -> serde_json::Map<String, Value> {
        value.as_object().unwrap().clone()
    }

    // Rendered output for schema defaults (no legacy env).
    #[test]
    fn render_default_config_uses_schema_defaults() {
        let dir = tempfile::tempdir().unwrap();
        let config = dir.path().join("config.toml");
        let env_file = dir.path().join("env");
        let env = HashMap::from([("HOME".to_string(), dir.path().display().to_string())]);
        let response = update_settings(&config, &env_file, &env, &map(json!({})), false).unwrap();
        assert!(response.ok);
        assert!(response.updated.is_empty());
        assert!(!response.restarting);
        assert!(!response.restart_required);
        assert!(response.restart_keys.is_empty());
        let text = fs::read_to_string(&config).unwrap();
        assert!(text.starts_with("config_version = 1\n\n[runtime]\n# Headless agent runtime"));
        assert!(text.contains("agent_provider = \"opencode\"\n"));
        assert!(text.contains("require_intake = true\n"));
        assert!(text.contains("opencode = []\n"));
        assert!(text.contains("extra_repos = []\n"));
        assert!(text.contains("[pricing]\n# Catalog refresh timeout when the Settings page loads (1-60s).\ncatalog_timeout = 10.0\n"));
        assert!(text.contains(
            "[secrets]\n# Signs report, approval, and setup links.\nwebhook_secret = \"\"\n"
        ));
        assert!(text.ends_with("opencode_config_content = \"\"\n"));
        assert!(!text.contains("BELPHEGOR_CONFIG_FILE"));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(&config).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }
    }

    #[test]
    fn empty_bool_normalizes_to_false() {
        let dir = tempfile::tempdir().unwrap();
        let config = dir.path().join("config.toml");
        let env_file = dir.path().join("env");
        let env = HashMap::from([("HOME".to_string(), dir.path().display().to_string())]);
        for raw in ["", "   "] {
            let response = update_settings(
                &config,
                &env_file,
                &env,
                &map(json!({"BELPHEGOR_REQUIRE_INTAKE": raw})),
                false,
            )
            .unwrap();
            assert_eq!(response.updated["BELPHEGOR_REQUIRE_INTAKE"], "0");
            let text = fs::read_to_string(&config).unwrap();
            assert!(text.contains("require_intake = false\n"), "{text}");
        }
        let err = update_settings(
            &config,
            &env_file,
            &env,
            &map(json!({"BELPHEGOR_REQUIRE_INTAKE": "2"})),
            false,
        )
        .unwrap_err();
        assert_eq!(
            err,
            "BELPHEGOR_REQUIRE_INTAKE must be a boolean (1/0, true/false, yes/no, on/off)"
        );
    }

    #[test]
    fn validation_uses_expected_errors_and_normalization() {
        let dir = tempfile::tempdir().unwrap();
        let config = dir.path().join("config.toml");
        let env_file = dir.path().join("env");
        let env = HashMap::from([("HOME".to_string(), dir.path().display().to_string())]);
        let response = update_settings(
            &config,
            &env_file,
            &env,
            &map(json!({
                "BELPHEGOR_AGENT_PROVIDER": " Claude ",
                "BELPHEGOR_MAX_CONCURRENT": "4",
                "BELPHEGOR_REQUIRE_INTAKE": "yes",
                "BELPHEGOR_MODEL_CATALOG_TIMEOUT": "3.5",
                "BELPHEGOR_REPOS": " a=/one , b=/two ",
                "BELPHEGOR_NOTIFY": "AUTO",
            })),
            true,
        )
        .unwrap();
        let updated: serde_json::Map<String, Value> = response.updated;
        assert_eq!(updated["BELPHEGOR_AGENT_PROVIDER"], "claude");
        assert_eq!(updated["BELPHEGOR_MAX_CONCURRENT"], "4");
        assert_eq!(updated["BELPHEGOR_REQUIRE_INTAKE"], "1");
        assert_eq!(updated["BELPHEGOR_MODEL_CATALOG_TIMEOUT"], "3.5");
        assert_eq!(updated["BELPHEGOR_REPOS"], "a=/one,b=/two");
        assert_eq!(updated["BELPHEGOR_NOTIFY"], "auto");
        assert!(response.restarting);
        assert!(response.restart_required);
        assert!(
            !response
                .restart_keys
                .contains(&"BELPHEGOR_MODEL_CATALOG_TIMEOUT".to_string())
        );

        let cases = [
            (
                json!({"NOPE": "1"}),
                "Setting 'NOPE' is not editable via UI",
            ),
            (
                json!({"WEBHOOK_SECRET": "x"}),
                "Setting 'WEBHOOK_SECRET' is not editable via UI",
            ),
            (
                json!({"BELPHEGOR_PORT": "1"}),
                "Setting 'BELPHEGOR_PORT' is not editable via UI",
            ),
            (
                json!({"BELPHEGOR_NOTIFY": "a\nb"}),
                "Setting 'BELPHEGOR_NOTIFY' must be single-line",
            ),
            (
                json!({"BELPHEGOR_NOTIFY": "yes"}),
                "BELPHEGOR_NOTIFY must be one of ['auto', 'off']",
            ),
            (
                json!({"BELPHEGOR_REQUIRE_INTAKE": "maybe"}),
                "BELPHEGOR_REQUIRE_INTAKE must be a boolean (1/0, true/false, yes/no, on/off)",
            ),
            (
                json!({"BELPHEGOR_MAX_CONCURRENT": "x"}),
                "BELPHEGOR_MAX_CONCURRENT must be an integer",
            ),
            (
                json!({"BELPHEGOR_MAX_CONCURRENT": "17"}),
                "BELPHEGOR_MAX_CONCURRENT must be at most 16",
            ),
            (
                json!({"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "nan"}),
                "BELPHEGOR_MODEL_CATALOG_TIMEOUT must be a finite number",
            ),
            (
                json!({"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "0"}),
                "BELPHEGOR_MODEL_CATALOG_TIMEOUT must be at least 1",
            ),
            (
                json!({"BELPHEGOR_REPOS": "bad"}),
                "BELPHEGOR_REPOS entries must be name=path",
            ),
            (
                json!({"BELPHEGOR_REVIEWER_MODEL": "a,b"}),
                "BELPHEGOR_REVIEWER_MODEL accepts a single model id, not a list",
            ),
        ];
        for (raw, expected) in cases {
            let err = update_settings(&config, &env_file, &env, &map(raw), false).unwrap_err();
            assert_eq!(err, expected);
        }
    }

    #[test]
    fn update_preserves_layout_and_trailing_comments() {
        let dir = tempfile::tempdir().unwrap();
        let config = dir.path().join("config.toml");
        let env_file = dir.path().join("env");
        let original = "# top\n[models]\n\"opencode\" = \"old\"   # keep me  \n\n[extra]\nKEEP = \"yes\"\n\n[tools]\nfoo = 1\n";
        fs::write(&config, original).unwrap();
        let env = HashMap::from([("HOME".to_string(), dir.path().display().to_string())]);
        let response = update_settings(
            &config,
            &env_file,
            &env,
            &map(json!({"BELPHEGOR_OPENCODE_MODEL": " a , b ", "BELPHEGOR_RUN_TIMEOUT": "120"})),
            false,
        )
        .unwrap();
        assert_eq!(response.updated["BELPHEGOR_OPENCODE_MODEL"], "a , b");
        let text = fs::read_to_string(&config).unwrap();
        assert!(text.starts_with("# top\n[models]\n"));
        // The live model key is not written into config.toml defaults.
        assert!(text.contains("\"opencode\" = \"old\"   # keep me  \n"));
        assert!(text.contains("\n[extra]\nKEEP = \"yes\"\n\n[tools]\nfoo = 1\n"));
        assert!(text.ends_with("[runtime]\nrun_timeout = 120\n"));
        assert_eq!(
            response.restart_keys,
            vec!["BELPHEGOR_RUN_TIMEOUT".to_string()]
        );
    }

    #[test]
    fn missing_config_seeds_legacy_env_known_and_extra_and_drops_planka() {
        let dir = tempfile::tempdir().unwrap();
        let config = dir.path().join("config.toml");
        let env_file = dir.path().join("env");
        fs::write(
            &env_file,
            "export BELPHEGOR_MAX_CONCURRENT=5\n\
             WEBHOOK_SECRET=\"s3cret\"\n\
             PLANKA_TOKEN=drop-me\n\
             UNKNOWN_KEY=value # note\n\
             BELPHEGOR_REPOS=\"a=/x, b=/y\"\n\
             BELPHEGOR_MODEL_CATALOG_TIMEOUT=abc\n",
        )
        .unwrap();
        let env = HashMap::from([("HOME".to_string(), dir.path().display().to_string())]);
        let response = update_settings(
            &config,
            &env_file,
            &env,
            &map(json!({"BELPHEGOR_MAX_CONCURRENT": "7"})),
            false,
        )
        .unwrap();
        assert_eq!(response.updated["BELPHEGOR_MAX_CONCURRENT"], "7");
        let text = fs::read_to_string(&config).unwrap();
        assert!(text.contains("max_concurrent = 7\n"));
        assert!(text.contains("extra_repos = [\"a=/x\", \"b=/y\"]\n"));
        assert!(text.contains("[secrets]\n"));
        assert!(text.contains("webhook_secret = \"s3cret\"\n"));
        assert!(text.contains("[extra]\nUNKNOWN_KEY = \"value\"\n"));
        assert!(!text.contains("PLANKA_TOKEN"));
        assert!(!text.contains("BELPHEGOR_MODEL_CATALOG_TIMEOUT"));
        assert!(text.contains("catalog_timeout = 10.0\n"));
    }

    #[test]
    fn atomic_write_follows_symlink_and_sets_modes() {
        let dir = tempfile::tempdir().unwrap();
        let real_dir = dir.path().join("state");
        fs::create_dir_all(&real_dir).unwrap();
        let target = real_dir.join("config.toml");
        let link = dir.path().join("link.toml");
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(&target, &link).unwrap();
        }
        let env_file = dir.path().join("env");
        let env = HashMap::from([("HOME".to_string(), dir.path().display().to_string())]);
        update_settings(
            &link,
            &env_file,
            &env,
            &map(json!({"BELPHEGOR_RUN_TIMEOUT": "99"})),
            false,
        )
        .unwrap();
        assert!(
            fs::symlink_metadata(&link)
                .unwrap()
                .file_type()
                .is_symlink()
        );
        let text = fs::read_to_string(&target).unwrap();
        assert!(text.contains("run_timeout = 99\n"));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                fs::metadata(&target).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }
    }

    #[test]
    fn env_parser_handles_quotes_comments_and_crlf() {
        let dir = tempfile::tempdir().unwrap();
        let env_file = dir.path().join("env");
        fs::write(
            &env_file,
            "A=1 # note\r\nB='single # kept'\r\nC=\"double \\\"q\\\"\"\r\nD=first\r\nD=second\r\n# skip\r\nE=a#b\r\n",
        )
        .unwrap();
        let values = load_env_file(&env_file);
        assert_eq!(
            values,
            vec![
                ("A".to_string(), "1".to_string()),
                ("B".to_string(), "single # kept".to_string()),
                ("C".to_string(), "double \"q\"".to_string()),
                ("D".to_string(), "second".to_string()),
                ("E".to_string(), "a#b".to_string()),
            ]
        );
    }
}
