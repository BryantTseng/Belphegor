//! `GET /api/settings` and `GET /api/settings/meta` payloads.
//!
//! Mirrors `ui_backend/settings.py:27-84` (`read_editable_settings`,
//! `read_settings_values`, `secret_status`, `get_settings_meta`), the 47-row
//! schema at `settings_schema.py:54-315`, the TOML/env mapping and value
//! decoding at `settings_schema.py:324-470`, and `config.py:189-215`
//! (`flatten_config` / `read_config_values`).
//!
//! The snapshot merges the TOML/env defaults with validated live SQLite
//! overrides; `POST /api/settings` refreshes it after a successful write.

use std::collections::HashMap;
use std::path::Path;

use serde_json::Value;

/// `settings_schema.Setting.kind`; validation picks the branch, while decode
/// folds `select`/`path`/`url`/`model`/`text` to `str(value)`
/// (`settings_schema.py:450-470`).
#[derive(Clone, Copy, PartialEq)]
pub(crate) enum Kind {
    Select,
    Int,
    Float,
    Bool,
    List,
    Models,
    Model,
    Json,
    Path,
    Url,
    Text,
}

/// One `settings_schema.Setting` row, in schema order.
pub(crate) struct Setting {
    pub(crate) key: &'static str,
    /// `toml_section_for(key)`; `None` for the derived settings.
    pub(crate) section: Option<&'static str>,
    /// `toml_key_for(key)`; `None` for the derived settings.
    pub(crate) toml_key: Option<&'static str>,
    pub(crate) kind: Kind,
    pub(crate) secret: bool,
    pub(crate) read_only: bool,
    pub(crate) restart: bool,
    pub(crate) default: &'static str,
    pub(crate) choices: &'static [&'static str],
    pub(crate) minimum: Option<f64>,
    pub(crate) maximum: Option<f64>,
    pub(crate) help: &'static str,
}

/// Every `settings_schema.SETTINGS` row in schema order (`settings_schema.py:54-298`).
#[rustfmt::skip]
pub(crate) const SETTINGS: [Setting; 47] = [
    Setting { key: "BELPHEGOR_AGENT_PROVIDER", section: Some("runtime"), toml_key: Some("agent_provider"), kind: Kind::Select, secret: false, read_only: false, restart: true, default: "opencode", choices: &["opencode", "claude", "agy"], minimum: None, maximum: None, help: "Headless agent runtime used to run cards." },
    Setting { key: "BELPHEGOR_MAX_CONCURRENT", section: Some("runtime"), toml_key: Some("max_concurrent"), kind: Kind::Int, secret: false, read_only: false, restart: true, default: "2", choices: &[], minimum: Some(1.0), maximum: Some(16.0), help: "Maximum number of task directories running at once (1-16)." },
    Setting { key: "BELPHEGOR_RUN_TIMEOUT", section: Some("runtime"), toml_key: Some("run_timeout"), kind: Kind::Int, secret: false, read_only: false, restart: true, default: "3600", choices: &[], minimum: Some(30.0), maximum: Some(86400.0), help: "Per-run wall-clock timeout (30-86400 seconds)." },
    Setting { key: "BELPHEGOR_CONTEXT_ROTATE_TOKENS", section: Some("runtime"), toml_key: Some("context_rotate_tokens"), kind: Kind::Int, secret: false, read_only: false, restart: true, default: "150000", choices: &[], minimum: Some(0.0), maximum: Some(50000000.0), help: "Rotate the agent session when the last request's context reaches this many tokens (0 disables)." },
    Setting { key: "BELPHEGOR_REQUIRE_INTAKE", section: Some("runtime"), toml_key: Some("require_intake"), kind: Kind::Bool, secret: false, read_only: false, restart: true, default: "1", choices: &[], minimum: None, maximum: None, help: "Park cards in Need Action when a run's workspace cannot be inferred." },
    Setting { key: "BELPHEGOR_NOTIFY", section: Some("runtime"), toml_key: Some("notify"), kind: Kind::Select, secret: false, read_only: false, restart: true, default: "auto", choices: &["auto", "off"], minimum: None, maximum: None, help: "auto uses notify-send when available; off disables desktop popups." },
    Setting { key: "BELPHEGOR_MAX_ATTACHMENT_MB", section: Some("runtime"), toml_key: Some("max_attachment_mb"), kind: Kind::Int, secret: false, read_only: false, restart: true, default: "100", choices: &[], minimum: Some(1.0), maximum: Some(1024.0), help: "Largest inbound/outbound card attachment accepted (1-1024 MB)." },
    Setting { key: "BELPHEGOR_RECONCILE_EVERY", section: Some("runtime"), toml_key: Some("reconcile_every"), kind: Kind::Int, secret: false, read_only: false, restart: true, default: "60", choices: &[], minimum: Some(5.0), maximum: Some(3600.0), help: "How often the bridge reconciles board cards (5-3600 seconds)." },
    Setting { key: "SSL_CERT_FILE", section: Some("runtime"), toml_key: Some("ssl_cert_file"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Optional CA bundle path used for outbound TLS requests." },
    Setting { key: "BELPHEGOR_PORT", section: Some("runtime"), toml_key: Some("port"), kind: Kind::Int, secret: false, read_only: true, restart: true, default: "8787", choices: &[], minimum: Some(1.0), maximum: Some(65535.0), help: "Lockout-risk: edit config.toml and restart the bridge." },
    Setting { key: "BELPHEGOR_BIND", section: Some("runtime"), toml_key: Some("bind"), kind: Kind::Text, secret: false, read_only: true, restart: true, default: "127.0.0.1", choices: &[], minimum: None, maximum: None, help: "Lockout-risk: edit config.toml and restart the bridge." },
    Setting { key: "BELPHEGOR_PUBLIC_URL", section: Some("runtime"), toml_key: Some("public_url"), kind: Kind::Url, secret: false, read_only: true, restart: true, default: "http://localhost:8787", choices: &[], minimum: None, maximum: None, help: "Lockout-risk: edit config.toml and restart the bridge." },
    Setting { key: "BELPHEGOR_OPENCODE_MODEL", section: Some("models"), toml_key: Some("opencode"), kind: Kind::Models, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Comma-separated fallback list, tried in order." },
    Setting { key: "BELPHEGOR_OPENCODE_AGENT", section: Some("models"), toml_key: Some("opencode_agent"), kind: Kind::Text, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Optional --agent name passed to opencode." },
    Setting { key: "BELPHEGOR_OPENCODE_BIN", section: Some("models"), toml_key: Some("opencode_bin"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "opencode", choices: &[], minimum: None, maximum: None, help: "Path or command name for the opencode binary." },
    Setting { key: "BELPHEGOR_RESEARCHER_MODEL", section: Some("models"), toml_key: Some("researcher"), kind: Kind::Model, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Model for read-only researcher subagents; falls back to worker when blank." },
    Setting { key: "BELPHEGOR_WORKER_MODEL", section: Some("models"), toml_key: Some("worker"), kind: Kind::Model, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Model for scoped implementation worker subagents; also the fallback for researcher, integrator, and reviewer when unset." },
    Setting { key: "BELPHEGOR_INTEGRATOR_MODEL", section: Some("models"), toml_key: Some("integrator"), kind: Kind::Model, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Model for integrator subagents that combine work and commit; falls back to worker when blank." },
    Setting { key: "BELPHEGOR_REVIEWER_MODEL", section: Some("models"), toml_key: Some("reviewer"), kind: Kind::Model, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Model for read-only reviewer subagents; falls back to worker when blank." },
    Setting { key: "BELPHEGOR_ORCHESTRATOR_MODEL", section: Some("models"), toml_key: Some("orchestrator"), kind: Kind::Models, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Model used by the orchestrator/coordinator; blank uses the provider default." },
    Setting { key: "BELPHEGOR_AUDITOR_MODEL", section: Some("models"), toml_key: Some("auditor"), kind: Kind::Models, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Model used by the read-only auditor; comma-separated fallbacks." },
    Setting { key: "BELPHEGOR_CLAUDE_MODEL", section: Some("models"), toml_key: Some("claude"), kind: Kind::Models, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Comma-separated fallback list for Claude Code runs." },
    Setting { key: "CLAUDE_BIN", section: Some("models"), toml_key: Some("claude_bin"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Blank auto-detects claude on PATH or ~/.local/bin/claude." },
    Setting { key: "BELPHEGOR_AGY_MODEL", section: Some("models"), toml_key: Some("agy"), kind: Kind::Models, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Comma-separated fallback list for Antigravity (agy) runs." },
    Setting { key: "BELPHEGOR_AGY_AGENT", section: Some("models"), toml_key: Some("agy_agent"), kind: Kind::Text, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Optional --agent name passed to agy." },
    Setting { key: "BELPHEGOR_AGY_BIN", section: Some("models"), toml_key: Some("agy_bin"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Blank auto-detects agy on PATH or ~/.local/bin/agy." },
    Setting { key: "OPENCODE_CONFIG", section: Some("models"), toml_key: Some("opencode_config"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Optional opencode.json config file path." },
    Setting { key: "BELPHEGOR_TRIGGER_LABEL", section: Some("board"), toml_key: Some("trigger_label"), kind: Kind::Text, secret: false, read_only: true, restart: true, default: "ai", choices: &[], minimum: None, maximum: None, help: "Label that starts a run; edit config.toml and restart." },
    Setting { key: "BOT_USERNAME", section: Some("board"), toml_key: Some("bot_username"), kind: Kind::Text, secret: false, read_only: true, restart: true, default: "belphegor", choices: &[], minimum: None, maximum: None, help: "Author name used for bot comments; edit config.toml and restart." },
    Setting { key: "BELPHEGOR_BACKLOG_BUCKET", section: Some("board"), toml_key: Some("backlog_bucket"), kind: Kind::Text, secret: false, read_only: true, restart: true, default: "backlog", choices: &[], minimum: None, maximum: None, help: "Cards here stay parked; edit config.toml and restart." },
    Setting { key: "BELPHEGOR_QUEUE_BUCKET", section: Some("board"), toml_key: Some("queue_bucket"), kind: Kind::Text, secret: false, read_only: true, restart: true, default: "queue", choices: &[], minimum: None, maximum: None, help: "Column shown while a run waits for a free slot; edit config.toml and restart." },
    Setting { key: "BELPHEGOR_PLANNING_BUCKET", section: Some("board"), toml_key: Some("planning_bucket"), kind: Kind::Text, secret: false, read_only: true, restart: true, default: "planning", choices: &[], minimum: None, maximum: None, help: "Plan-first runs park here while the orchestrator gathers info and plans." },
    Setting { key: "BELPHEGOR_DEFAULT_BOARD_NAME", section: Some("board"), toml_key: Some("default_board_name"), kind: Kind::Text, secret: false, read_only: true, restart: true, default: "General", choices: &[], minimum: None, maximum: None, help: "Board created by the built-in backend on first start; edit config.toml and restart." },
    Setting { key: "BELPHEGOR_TASKS_ROOT", section: Some("paths"), toml_key: Some("tasks_root"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "~/workspace/kanban-tasks", choices: &[], minimum: None, maximum: None, help: "Root directory for per-card task directories." },
    Setting { key: "BELPHEGOR_STATE_ROOT", section: Some("paths"), toml_key: Some("state_root"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "~/.local/share/belphegor", choices: &[], minimum: None, maximum: None, help: "Directory for logs, reports, and runtime state." },
    Setting { key: "BELPHEGOR_REPOS_ROOT", section: Some("paths"), toml_key: Some("repos_root"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "~/workspace/belphegor/repos", choices: &[], minimum: None, maximum: None, help: "Directory scanned for repos (BELPHEGOR_REPOS_ROOT/*/.git)." },
    Setting { key: "BELPHEGOR_REPOS", section: Some("paths"), toml_key: Some("extra_repos"), kind: Kind::List, secret: false, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Comma-separated name=path entries for extra repositories." },
    Setting { key: "BELPHEGOR_SHARE_CARGO_TARGET", section: Some("paths"), toml_key: Some("share_cargo_target"), kind: Kind::Bool, secret: false, read_only: false, restart: true, default: "1", choices: &[], minimum: None, maximum: None, help: "Share CARGO_TARGET_DIR across worktrees to speed up Rust builds." },
    Setting { key: "BELPHEGOR_PROMPTS_FILE", section: Some("paths"), toml_key: Some("prompts_file"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "~/.local/share/belphegor/prompt-overrides.json", choices: &[], minimum: None, maximum: None, help: "Where console prompt overrides are stored." },
    Setting { key: "BELPHEGOR_BOARD_DB", section: Some("paths"), toml_key: Some("board_db"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "~/.local/share/belphegor/board/board.sqlite3", choices: &[], minimum: None, maximum: None, help: "SQLite database used by the built-in board." },
    Setting { key: "BELPHEGOR_BOARD_ATTACHMENTS", section: Some("paths"), toml_key: Some("board_attachments"), kind: Kind::Path, secret: false, read_only: false, restart: true, default: "~/.local/share/belphegor/board/attachments", choices: &[], minimum: None, maximum: None, help: "Directory for files attached to built-in board cards." },
    Setting { key: "BELPHEGOR_MODEL_CATALOG_TIMEOUT", section: Some("pricing"), toml_key: Some("catalog_timeout"), kind: Kind::Float, secret: false, read_only: false, restart: false, default: "10", choices: &[], minimum: Some(1.0), maximum: Some(60.0), help: "Catalog refresh timeout when the Settings page loads (1-60s)." },
    Setting { key: "WEBHOOK_SECRET", section: Some("secrets"), toml_key: Some("webhook_secret"), kind: Kind::Text, secret: true, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Signs report, approval, and setup links." },
    Setting { key: "OPENCODE_CONFIG_CONTENT", section: Some("secrets"), toml_key: Some("opencode_config_content"), kind: Kind::Json, secret: true, read_only: false, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Inline JSON merged into opencode's headless config; may contain provider API keys, so it is status-only here." },
    Setting { key: "BELPHEGOR_CONFIG_FILE", section: None, toml_key: None, kind: Kind::Path, secret: false, read_only: true, restart: true, default: "~/.config/belphegor/config.toml", choices: &[], minimum: None, maximum: None, help: "Active TOML configuration file." },
    Setting { key: "BELPHEGOR_VERSION", section: None, toml_key: None, kind: Kind::Text, secret: false, read_only: true, restart: true, default: "", choices: &[], minimum: None, maximum: None, help: "Belphegor application version: VERSION base plus git build metadata." },
    Setting { key: "BELPHEGOR_ENV_FILE", section: None, toml_key: None, kind: Kind::Path, secret: false, read_only: true, restart: true, default: "~/.config/belphegor/env", choices: &[], minimum: None, maximum: None, help: "KEY=VALUE fallback; only read when config.toml is absent." },
];

/// The startup settings snapshot served by both routes.
pub struct Settings {
    pub config_path: String,
    pub env_path: String,
    pub editable: serde_json::Map<String, Value>,
    pub values: serde_json::Map<String, Value>,
    /// `{secret_key: is_set}`: status only, never a secret value.
    pub secrets: serde_json::Map<String, Value>,
    pub restart_keys: Vec<String>,
}

impl Settings {
    /// Rebuild the snapshot after a successful settings write: mirrors Python's
    /// `runtime.ENV.update(updated)` + fresh `read_editable_settings` reads.
    /// Callers must also merge non-live `updated` values into their env map
    /// (see `merge_updates_into_env`) before calling this.
    pub fn refresh(&mut self, env: &HashMap<String, String>) {
        *self = Settings::load(env);
    }

    /// [`Settings::refresh`] reading live overrides from the daemon's resolved
    /// board SQLite path.
    pub fn refresh_with_db(&mut self, env: &HashMap<String, String>, db_path: &Path) {
        *self = Settings::load_with_db(env, db_path);
    }

    /// Resolve the board DB path from env/TOML and build both payloads.
    pub fn load(env: &HashMap<String, String>) -> Settings {
        let config_file = config_path(env);
        let toml = read_config_values(&config_file);
        let db_path = board_db_path(env, &toml);
        Settings::load_with_db_at(env, &db_path, &toml)
    }

    /// Build both payloads with the board SQLite path supplied explicitly.
    pub fn load_with_db(env: &HashMap<String, String>, db_path: &Path) -> Settings {
        let config_file = config_path(env);
        let toml = read_config_values(&config_file);
        Settings::load_with_db_at(env, db_path, &toml)
    }

    fn load_with_db_at(
        env: &HashMap<String, String>,
        db_path: &Path,
        toml: &HashMap<String, String>,
    ) -> Settings {
        let config_file = config_path(env);
        let env_file = env_path(env);
        // A missing, unreadable or undecodable file yields no overrides at all
        // (`ui_backend/settings.py:27-32`).
        let overrides = crate::repository::runtime_settings::load_overrides(db_path);

        let mut values = serde_json::Map::new();
        for setting in SETTINGS.iter().filter(|setting| !setting.secret) {
            values.insert(
                setting.key.to_string(),
                Value::String(resolve_effective(setting, env, toml, &overrides)),
            );
        }
        let config_text = config_file.display().to_string();
        let env_text = env_file.display().to_string();
        // Derived keys overwrite their schema slots, keeping schema order.
        values.insert(
            "BELPHEGOR_CONFIG_FILE".to_string(),
            Value::String(config_text.clone()),
        );
        values.insert(
            "BELPHEGOR_VERSION".to_string(),
            Value::String(crate::config::version()),
        );
        values.insert(
            "BELPHEGOR_ENV_FILE".to_string(),
            Value::String(env_text.clone()),
        );

        let mut editable = serde_json::Map::new();
        for setting in SETTINGS
            .iter()
            .filter(|setting| !setting.secret && !setting.read_only)
        {
            editable.insert(
                setting.key.to_string(),
                Value::String(resolve_effective(setting, env, toml, &overrides)),
            );
        }

        let mut secrets = serde_json::Map::new();
        for setting in SETTINGS.iter().filter(|setting| setting.secret) {
            let raw = resolve(setting, env, toml);
            secrets.insert(
                setting.key.to_string(),
                Value::Bool(!crate::repository::db::py_strip(&raw).is_empty()),
            );
        }

        let mut restart_keys: Vec<String> = SETTINGS
            .iter()
            .filter(|setting| {
                setting.restart
                    && !setting.secret
                    && !setting.read_only
                    && !crate::repository::runtime_settings::is_live_key(setting.key)
            })
            .map(|setting| setting.key.to_string())
            .collect();
        restart_keys.sort();

        Settings {
            config_path: config_text,
            env_path: env_text,
            editable,
            values,
            secrets,
            restart_keys,
        }
    }
}

pub(crate) fn setting_by_key(key: &str) -> Option<&'static Setting> {
    SETTINGS.iter().find(|setting| setting.key == key)
}

pub(crate) fn setting_by_toml(section: &str, key: &str) -> Option<&'static Setting> {
    SETTINGS
        .iter()
        .find(|setting| setting.section == Some(section) && setting.toml_key == Some(key))
}

/// `runtime.ENV.update(updated)`: merge non-live POST values into the base env.
/// Live keys belong in SQLite overrides so deleting one falls back to the
/// TOML/env default instead of leaving a stale merged value behind.
pub fn merge_updates_into_env(
    env: &mut HashMap<String, String>,
    updated: &serde_json::Map<String, Value>,
) {
    for (key, value) in updated {
        if crate::repository::runtime_settings::is_live_key(key) {
            continue;
        }
        if let Some(text) = value.as_str() {
            env.insert(key.clone(), text.to_string());
        }
    }
}

/// One key's env value (stripped, missing -> `""`) overridden by the TOML file.
fn resolve(
    setting: &Setting,
    env: &HashMap<String, String>,
    toml: &HashMap<String, String>,
) -> String {
    let from_env = crate::repository::db::py_strip(env.get(setting.key).map_or("", String::as_str));
    match toml.get(setting.key) {
        Some(value) => value.clone(),
        None => from_env.to_string(),
    }
}

fn resolve_effective(
    setting: &Setting,
    env: &HashMap<String, String>,
    toml: &HashMap<String, String>,
    overrides: &HashMap<String, String>,
) -> String {
    if crate::repository::runtime_settings::is_live_key(setting.key)
        && let Some(value) = overrides.get(setting.key)
    {
        return value.clone();
    }
    resolve(setting, env, toml)
}

/// Resolved board SQLite path from env/TOML values, matching `Config::resolve`.
pub(crate) fn board_db_path(
    env: &HashMap<String, String>,
    toml: &HashMap<String, String>,
) -> std::path::PathBuf {
    let raw = toml
        .get("BELPHEGOR_BOARD_DB")
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .or_else(|| {
            env.get("BELPHEGOR_BOARD_DB")
                .map(|value| crate::repository::db::py_strip(value).to_string())
                .filter(|value| !value.is_empty())
        })
        .unwrap_or_else(|| "~/.local/share/belphegor/board/board.sqlite3".to_string());
    expand_home(&raw, env)
}

/// `config.config_path` (`config.py:76-86`): `BELPHEGOR_CONFIG_FILE` else
/// `~/.config/belphegor/config.toml`, home-expanded.
pub(crate) fn config_path(env: &HashMap<String, String>) -> std::path::PathBuf {
    match env
        .get("BELPHEGOR_CONFIG_FILE")
        .map(|raw| crate::repository::db::py_strip(raw))
    {
        Some(raw) if !raw.is_empty() => expand_home(raw, env),
        _ => expand_home("~/.config/belphegor/config.toml", env),
    }
}

/// `config.legacy_env_path` (`config.py:89-99`): `BELPHEGOR_ENV_FILE` else
/// `~/.config/belphegor/env`, home-expanded.
pub(crate) fn env_path(env: &HashMap<String, String>) -> std::path::PathBuf {
    match env
        .get("BELPHEGOR_ENV_FILE")
        .map(|raw| crate::repository::db::py_strip(raw))
    {
        Some(raw) if !raw.is_empty() => expand_home(raw, env),
        _ => expand_home("~/.config/belphegor/env", env),
    }
}

/// `os.path.expanduser` for `~` / `~/...`. The env snapshot supplies `HOME`
/// (it *is* `os.environ` in production); the process value is the fallback.
pub(crate) fn expand_home(raw: &str, env: &HashMap<String, String>) -> std::path::PathBuf {
    let home = || {
        env.get("HOME")
            .filter(|value| !value.is_empty())
            .cloned()
            .or_else(|| std::env::var("HOME").ok())
            .unwrap_or_default()
    };
    if raw == "~" {
        return std::path::PathBuf::from(home());
    }
    match raw.strip_prefix("~/") {
        Some(rest) => Path::new(&home()).join(rest),
        None => std::path::PathBuf::from(raw),
    }
}

/// `config.read_config_values` (`config.py:212-215`): the flat `KEY=value` view
/// of the file, or `{}` for a missing, unreadable, invalid or undecodable one.
pub(crate) fn read_config_values(path: &Path) -> HashMap<String, String> {
    let Ok(text) = std::fs::read_to_string(path) else {
        return HashMap::new();
    };
    let Ok(value) = toml::from_str::<toml::Value>(&text) else {
        return HashMap::new();
    };
    let Some(table) = value.as_table() else {
        return HashMap::new();
    };
    flatten(table).unwrap_or_default()
}

/// `config.flatten_config` (`config.py:189-209`): map `(section, key)` to its
/// setting and decode it; `[extra]` copies each key verbatim. `None` means a
/// value Python would raise on, which empties the whole map.
pub(crate) fn flatten(
    table: &toml::map::Map<String, toml::Value>,
) -> Option<HashMap<String, String>> {
    let mut flat = HashMap::new();
    for (section, value) in table {
        if section == "config_version" {
            continue;
        }
        let Some(section_table) = value.as_table() else {
            continue;
        };
        if section == "extra" {
            for (key, value) in section_table {
                flat.insert(key.clone(), py_str(value));
            }
            continue;
        }
        for (key, value) in section_table {
            let Some(setting) = SETTINGS.iter().find(|setting| {
                setting.section == Some(section.as_str()) && setting.toml_key == Some(key.as_str())
            }) else {
                continue;
            };
            // shortcut: `[extra]` wins over a real section only when it sorts
            // after it here; Python keeps document order.
            flat.insert(
                setting.key.to_string(),
                decode_setting_value(setting, value)?,
            );
        }
    }
    Some(flat)
}

/// `settings_schema.decode_setting_value` (`settings_schema.py:450-470`).
/// `None` is the `TypeError`/`ValueError` Python turns into an empty map.
pub(crate) fn decode_setting_value(setting: &Setting, value: &toml::Value) -> Option<String> {
    match setting.kind {
        Kind::Int => py_int_value(value),
        Kind::Float => py_float_value(value),
        Kind::Bool => Some(py_bool_value(value)),
        Kind::List | Kind::Models => Some(match value {
            // `",".join(str(part) for part in value)`: `str()`, not `repr()`.
            toml::Value::Array(items) => items.iter().map(py_str).collect::<Vec<_>>().join(","),
            other => py_str(other),
        }),
        // `json` and every text-ish kind are `str(value)`.
        Kind::Json | Kind::Text | Kind::Select | Kind::Model | Kind::Path | Kind::Url => {
            Some(py_str(value))
        }
    }
}

/// `str(int(value))`: truncation toward zero, and the exact digits of a float.
fn py_int_value(value: &toml::Value) -> Option<String> {
    match value {
        toml::Value::Boolean(flag) => Some(if *flag { "1" } else { "0" }.to_string()),
        toml::Value::Integer(number) => Some(number.to_string()),
        toml::Value::Float(number) => {
            if !number.is_finite() {
                return None;
            }
            let truncated = number.trunc();
            if truncated == 0.0 {
                return Some("0".to_string());
            }
            // `{:.0}` prints the exact integer `int(float)` gives, past `i64` too.
            Some(format!("{truncated:.0}"))
        }
        // shortcut: Python's `int(str)` also accepts `_` separators, non-ASCII
        // digits and any magnitude; this parses plain `i64` digits only.
        toml::Value::String(text) => crate::repository::db::py_strip(text)
            .parse::<i64>()
            .ok()
            .map(|number| number.to_string()),
        // `int(list)` / `int(table)` is a `TypeError`.
        _ => None,
    }
}

/// `decode_setting_value`'s float branch: `str(int(n))` when integral, else
/// `repr(n)`.
fn py_float_value(value: &toml::Value) -> Option<String> {
    match value {
        toml::Value::Boolean(flag) => Some(if *flag { "1" } else { "0" }.to_string()),
        toml::Value::Integer(number) => Some(py_float_str(*number as f64)),
        toml::Value::Float(number) => Some(py_float_str(*number)),
        // shortcut: Python's `float(str)` also accepts `_` separators.
        toml::Value::String(text) => crate::repository::db::py_strip(text)
            .parse::<f64>()
            .ok()
            .map(py_float_str),
        _ => None,
    }
}

/// Python's `str(float)` for the integral case and Rust's shortest round-trip
/// decimal otherwise.
pub(crate) fn py_float_str(number: f64) -> String {
    if number.is_nan() {
        return "nan".to_string();
    }
    if number.is_infinite() {
        return if number.is_sign_negative() {
            "-inf"
        } else {
            "inf"
        }
        .to_string();
    }
    if number == 0.0 {
        return "0".to_string();
    }
    if number.fract() == 0.0 {
        return format!("{number:.0}");
    }
    // shortcut: Python's `repr` switches to exponent form below 1e-4 (`1e-07`);
    // Rust prints the positional digits (`0.0000001`).
    format!("{number}")
}

/// Python's `str(float)` — and its `repr`, which agrees in Python 3 — where a
/// finite integral value keeps its `.0`.
pub(crate) fn py_float_text(number: f64) -> String {
    if number.is_nan() {
        return "nan".to_string();
    }
    if number.is_infinite() {
        return if number.is_sign_negative() {
            "-inf"
        } else {
            "inf"
        }
        .to_string();
    }
    let text = format!("{number}");
    // shortcut: Python prints `1e+16`/`1e-07` where Rust prints the full digits.
    if text.contains('.') {
        text
    } else {
        format!("{text}.0")
    }
}

/// `decode_setting_value`'s bool branch (`settings_schema.py:460-463`).
fn py_bool_value(value: &toml::Value) -> String {
    let truthy = match value {
        toml::Value::String(text) => TRUE_VALUES.contains(
            &crate::repository::db::py_strip(text)
                .to_lowercase()
                .as_str(),
        ),
        toml::Value::Boolean(flag) => *flag,
        toml::Value::Integer(number) => *number != 0,
        toml::Value::Float(number) => *number != 0.0,
        toml::Value::Array(items) => !items.is_empty(),
        toml::Value::Table(table) => !table.is_empty(),
        toml::Value::Datetime(_) => true,
    };
    if truthy { "1" } else { "0" }.to_string()
}

const TRUE_VALUES: [&str; 4] = ["1", "true", "yes", "on"];

/// Python's `str(value)` for a TOML value.
pub(crate) fn py_str(value: &toml::Value) -> String {
    match value {
        toml::Value::String(text) => text.clone(),
        toml::Value::Integer(number) => number.to_string(),
        toml::Value::Float(number) => py_float_text(*number),
        toml::Value::Boolean(flag) => if *flag { "True" } else { "False" }.to_string(),
        // shortcut: Python prints a datetime as `2024-01-01 00:00:00`; this
        // keeps the TOML spelling.
        toml::Value::Datetime(stamp) => stamp.to_string(),
        other => py_repr(other),
    }
}

/// Python's `repr(value)` for containers and their elements.
pub(crate) fn py_repr(value: &toml::Value) -> String {
    match value {
        toml::Value::String(text) => py_quote(text),
        toml::Value::Array(items) => format!(
            "[{}]",
            items.iter().map(py_repr).collect::<Vec<_>>().join(", ")
        ),
        toml::Value::Table(table) => format!(
            "{{{}}}",
            table
                .iter()
                .map(|(key, value)| format!("{}: {}", py_quote(key), py_repr(value)))
                .collect::<Vec<_>>()
                .join(", ")
        ),
        other => py_str(other),
    }
}

/// `repr(str)`: single quotes unless the text itself contains one.
pub(crate) fn py_quote(text: &str) -> String {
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
            // shortcut: other control characters keep their raw form; Python
            // repr escapes them as `\xNN`/`\uNNNN`.
            other => out.push(other),
        }
    }
    out.push(quote);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Decode one TOML literal the way `flatten_config` does.
    fn decode(key: &str, literal: &str) -> Option<String> {
        let setting = SETTINGS.iter().find(|setting| setting.key == key).unwrap();
        let value: toml::Value = toml::from_str(&format!("value = {literal}")).unwrap();
        decode_setting_value(setting, value.get("value").unwrap())
    }

    #[test]
    fn decoder_matches_python_string_forms() {
        // int: `str(int(value))`, truncated toward zero.
        assert_eq!(
            decode("BELPHEGOR_MAX_CONCURRENT", "5").as_deref(),
            Some("5")
        );
        assert_eq!(
            decode("BELPHEGOR_MAX_CONCURRENT", "5.9").as_deref(),
            Some("5")
        );
        assert_eq!(
            decode("BELPHEGOR_MAX_CONCURRENT", "-5.9").as_deref(),
            Some("-5")
        );
        assert_eq!(
            decode("BELPHEGOR_MAX_CONCURRENT", "true").as_deref(),
            Some("1")
        );
        assert_eq!(
            decode("BELPHEGOR_MAX_CONCURRENT", "\" 42 \"").as_deref(),
            Some("42")
        );
        // `int("abc")` and `int([1])` raise, which empties the whole map.
        assert_eq!(decode("BELPHEGOR_MAX_CONCURRENT", "\"abc\""), None);
        assert_eq!(decode("BELPHEGOR_MAX_CONCURRENT", "[1]"), None);

        // float: integral values print as integers, others keep the decimal.
        assert_eq!(
            decode("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "10.0").as_deref(),
            Some("10")
        );
        assert_eq!(
            decode("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "3.5").as_deref(),
            Some("3.5")
        );
        assert_eq!(
            decode("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "3").as_deref(),
            Some("3")
        );

        // bool: TOML bools, the true/false word lists, and everything else 0.
        assert_eq!(
            decode("BELPHEGOR_REQUIRE_INTAKE", "true").as_deref(),
            Some("1")
        );
        assert_eq!(
            decode("BELPHEGOR_REQUIRE_INTAKE", "\" YES \"").as_deref(),
            Some("1")
        );
        assert_eq!(
            decode("BELPHEGOR_REQUIRE_INTAKE", "\"nonsense\"").as_deref(),
            Some("0")
        );
        assert_eq!(
            decode("BELPHEGOR_REQUIRE_INTAKE", "0").as_deref(),
            Some("0")
        );
        assert_eq!(
            decode("BELPHEGOR_REQUIRE_INTAKE", "2").as_deref(),
            Some("1")
        );
        assert_eq!(
            decode("BELPHEGOR_REQUIRE_INTAKE", "[]").as_deref(),
            Some("0")
        );
        assert_eq!(
            decode("BELPHEGOR_REQUIRE_INTAKE", "[1]").as_deref(),
            Some("1")
        );

        // list/models join with `,` and Python's element spelling.
        assert_eq!(
            decode("BELPHEGOR_OPENCODE_MODEL", "[\"a\", \"b\"]").as_deref(),
            Some("a,b")
        );
        assert_eq!(
            decode("BELPHEGOR_OPENCODE_MODEL", "[1, true]").as_deref(),
            Some("1,True")
        );
        // A non-array value is `str(value)`, not a join.
        assert_eq!(
            decode("BELPHEGOR_OPENCODE_MODEL", "\"a,b\"").as_deref(),
            Some("a,b")
        );

        // json/text keep the string verbatim; other TOML types use `str()`.
        assert_eq!(
            decode("OPENCODE_CONFIG_CONTENT", "\"{\\\"x\\\": 1}\"").as_deref(),
            Some("{\"x\": 1}")
        );
        assert_eq!(
            decode("BELPHEGOR_NOTIFY", "false").as_deref(),
            Some("False")
        );
        assert_eq!(decode("BELPHEGOR_NOTIFY", "7").as_deref(), Some("7"));
        // `str(float)` keeps the `.0`, unlike the float kind's `str(int(n))`.
        assert_eq!(decode("BELPHEGOR_NOTIFY", "1.0").as_deref(), Some("1.0"));
        assert_eq!(
            decode("BELPHEGOR_OPENCODE_MODEL", "[1.0, \"a\"]").as_deref(),
            Some("1.0,a")
        );
    }

    #[test]
    fn flatten_skips_config_version_and_copies_extra_verbatim() {
        let table: toml::Table = toml::from_str(
            "config_version = 1\n\
             top_level = \"ignored\"\n\
             [runtime]\n\
             max_concurrent = 4\n\
             unknown_key = 1\n\
             [extra]\n\
             CUSTOM_KEY = [\"a\", 1]\n",
        )
        .unwrap();
        let flat = flatten(&table).unwrap();
        assert_eq!(flat.get("BELPHEGOR_MAX_CONCURRENT").unwrap(), "4");
        assert_eq!(flat.get("CUSTOM_KEY").unwrap(), "['a', 1]");
        assert_eq!(flat.len(), 2, "no config_version, top-level or unknown key");
    }

    #[test]
    fn a_wrong_typed_value_empties_the_whole_map() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        std::fs::write(&path, "[runtime]\nmax_concurrent = 4\nport = \"abc\"\n").unwrap();
        assert!(
            read_config_values(&path).is_empty(),
            "one bad value drops the good ones too"
        );
        std::fs::write(&path, "not toml [").unwrap();
        assert!(read_config_values(&path).is_empty());
        assert!(read_config_values(&dir.path().join("absent.toml")).is_empty());
    }
}
