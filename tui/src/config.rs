use anyhow::{bail, Context, Result};
use std::{collections::HashMap, fs, path::PathBuf};

#[derive(Clone, Debug)]
pub struct Config {
    pub base_url: String,
    pub api_key: String,
    pub trigger_label: String,
}

impl Config {
    pub fn load() -> Result<Self> {
        let home = std::env::var_os("HOME").map(PathBuf::from).unwrap_or_default();
        let config_path = std::env::var_os("KB_CONFIG_FILE")
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(".config/kb-agent/config.toml"));
        let legacy_path = home.join(".config/kb-agent/env");

        // The legacy env file is only a fallback; TOML values win.
        let mut vars = HashMap::new();
        if legacy_path.exists() {
            let text = fs::read_to_string(&legacy_path)
                .with_context(|| format!("reading {}", legacy_path.display()))?;
            vars.extend(parse_env(&text));
        }
        if config_path.exists() {
            let text = fs::read_to_string(&config_path)
                .with_context(|| format!("reading {}", config_path.display()))?;
            vars.extend(parse_toml(&text));
        }
        if vars.is_empty() {
            bail!(
                "no config found at {} (legacy fallback: {})",
                config_path.display(),
                legacy_path.display()
            );
        }

        let api_key = vars.get("PLANKA_API_KEY").cloned().unwrap_or_default();
        if api_key.is_empty() {
            bail!("PLANKA_API_KEY is missing in {}", config_path.display());
        }

        let base_url = vars
            .get("PLANKA_URL")
            .cloned()
            .or_else(|| {
                vars.get("KB_PUBLIC_URL").map(|public| {
                    format!("{}/board", public.trim_end_matches('/'))
                })
            })
            .unwrap_or_else(|| "http://localhost:8787/board".into());

        Ok(Self {
            base_url: base_url.trim_end_matches('/').to_string(),
            api_key,
            trigger_label: vars
                .get("KB_TRIGGER_LABEL")
                .cloned()
                .unwrap_or_else(|| "agy".into()),
        })
    }
}

fn parse_env(text: &str) -> HashMap<String, String> {
    text.lines()
        .filter_map(|line| {
            let line = line.trim();
            if line.is_empty() || line.starts_with('#') {
                return None;
            }
            let (key, value) = line.split_once('=')?;
            let value = value.trim().trim_matches(|c| c == '"' || c == '\'');
            Some((key.trim().to_string(), value.to_string()))
        })
        .collect()
}

/// Minimal section-aware TOML scalar reader (no external crate, offline-friendly).
/// Only the keys the TUI needs are mapped into the flat KEY=value view.
fn parse_toml(text: &str) -> HashMap<String, String> {
    let mut out = HashMap::new();
    let mut section = String::new();
    for raw in text.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some(rest) = line.strip_prefix('[') {
            if let Some(name) = rest.strip_suffix(']') {
                section = name.trim().to_string();
            }
            continue;
        }
        let Some((key, value)) = line.split_once('=') else {
            continue;
        };
        let key = key.trim().trim_matches('"');
        let value = parse_scalar(value);
        let env_key = match (section.as_str(), key) {
            ("runtime", "port") => Some("KB_PORT"),
            ("runtime", "public_url") => Some("KB_PUBLIC_URL"),
            ("runtime", "planka_url") => Some("PLANKA_URL"),
            ("derived", "planka_url") => Some("PLANKA_URL"),
            ("board", "trigger_label") => Some("KB_TRIGGER_LABEL"),
            ("secrets", "planka_api_key") => Some("PLANKA_API_KEY"),
            _ => None,
        };
        if let (Some(env_key), Some(value)) = (env_key, value) {
            out.insert(env_key.to_string(), value);
        }
    }
    out
}

/// Strip an inline comment (respecting quotes) and unquote a scalar value.
fn parse_scalar(raw: &str) -> Option<String> {
    let raw = raw.trim();
    if raw.is_empty() {
        return None;
    }
    let mut quote: Option<char> = None;
    let mut escaped = false;
    let mut end = raw.len();
    for (idx, ch) in raw.char_indices() {
        if escaped {
            escaped = false;
            continue;
        }
        match quote {
            Some(q) => {
                if ch == '\\' && q == '"' {
                    escaped = true;
                } else if ch == q {
                    quote = None;
                }
            }
            None => {
                if ch == '"' || ch == '\'' {
                    quote = Some(ch);
                } else if ch == '#' {
                    end = idx;
                    break;
                }
            }
        }
    }
    let mut value = raw[..end].trim();
    if value.len() >= 2 && value.starts_with('"') && value.ends_with('"') {
        value = &value[1..value.len() - 1];
        return Some(value.replace("\\\"", "\"").replace("\\\\", "\\"));
    }
    if value.len() >= 2 && value.starts_with('\'') && value.ends_with('\'') {
        return Some(value[1..value.len() - 1].to_string());
    }
    Some(value.to_string())
}
