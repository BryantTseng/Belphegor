//! Config resolution mirroring `config.py` / `providers/sqlite.py::from_env`.
//!
//! `config.toml` is authoritative; process env only fills keys the file does
//! not define (`config.py:218-246`). Only the keys this skeleton needs are read.

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use crate::version_format;

/// Runtime version baked by `build.rs`: the repo `VERSION` base plus
/// `+build.<count>.<short-sha>[.dirty]`, matching `version.py:65-80`.
///
/// Git is queried at build time, so serving a request never spawns a process.
/// The `VERSION` file is the fallback for tools that skip `build.rs`.
pub const VERSION: &str = match option_env!("BELPHEGOR_VERSION") {
    Some(version) => version,
    None => include_str!("../../VERSION"),
};

/// `providers/pricing.py::OPENROUTER_MODELS_URL`.
pub const DEFAULT_PRICING_URL: &str = "https://openrouter.ai/api/v1/models";
/// `providers/pricing.py::PRICING_CACHE_TTL`.
pub const DEFAULT_PRICING_CACHE_TTL: u64 = 21_600;
/// `ui_backend/catalog.py::MODEL_CATALOG_TIMEOUT_DEFAULT`.
pub const DEFAULT_MODEL_CATALOG_TIMEOUT: f64 = 10.0;
pub const MODEL_CATALOG_TIMEOUT_MIN: f64 = 1.0;
pub const MODEL_CATALOG_TIMEOUT_MAX: f64 = 60.0;

/// Version served by `/health`: the baked value, or just its base when the
/// runtime `BELPHEGOR_VERSION_BUILD` env var is off (`version.py:125-137`).
pub fn version() -> String {
    let baked = VERSION.trim();
    if version_format::metadata_enabled(std::env::var("BELPHEGOR_VERSION_BUILD").ok().as_deref()) {
        baked.to_string()
    } else {
        version_format::strip_build_metadata(baked).to_string()
    }
}

#[derive(Debug, Clone)]
pub struct Config {
    pub bind: String,
    pub port: u16,
    pub db_path: PathBuf,
    pub attachments_dir: PathBuf,
    /// `runtime.TASKS_ROOT` (`runtime.py:40`): `GET /api/tasks` walks this.
    pub tasks_root: PathBuf,
    /// `runtime.STATE_ROOT` (`runtime.py:41`); session logs live in its `logs/`.
    pub state_root: PathBuf,
    /// `runtime.REPOS_ROOT` (`runtime.py:39`): `POST /api/boards` puts a repo
    /// board's worktree here.
    pub repos_root: PathBuf,
    /// `prompts.store_path`: `[paths] prompts_file` / `BELPHEGOR_PROMPTS_FILE`,
    /// else `<state_root>/prompt-overrides.json`.
    pub prompts_file: PathBuf,
    pub public_url: String,
    pub trigger_label: String,
    pub agent: String,
    /// `runtime.MAX_ATTACHMENT_BYTES` (`runtime.py:286`): env only, no TOML key.
    pub max_attachment_bytes: i64,
    /// The TOML path actually resolved (`tools/__init__.py` re-reads it).
    pub config_file: PathBuf,
    /// `runtime.ENV_FILE_PATH` (`config.legacy_env_path`): `BELPHEGOR_ENV_FILE`
    /// else `~/.config/belphegor/env`, home-expanded.
    pub env_file: PathBuf,
    /// `[pricing] url` / `BELPHEGOR_PRICING_URL` (`providers/pricing.py:97-98`).
    pub pricing_url: String,
    /// `[pricing] cache_ttl` / `BELPHEGOR_PRICING_CACHE_TTL`, seconds.
    pub pricing_cache_ttl: u64,
    /// `[pricing] catalog_timeout` / `BELPHEGOR_MODEL_CATALOG_TIMEOUT`, 1..60s.
    pub catalog_timeout: f64,
    /// `[models] opencode_bin` / `BELPHEGOR_OPENCODE_BIN`; empty is `None`.
    pub opencode_bin: Option<String>,
    /// `[models] agy_bin` / `BELPHEGOR_AGY_BIN`; empty is `None`.
    pub agy_bin: Option<String>,
    /// The `PATH` used for binary lookups (`shutil.which`).
    pub path_env: String,
    /// `[runtime] ssl_cert_file` / `SSL_CERT_FILE`: optional CA bundle path
    /// for outbound TLS requests; empty is `None`.
    pub ssl_cert_file: Option<String>,
    /// `runtime.RUN_TIMEOUT`: `[runtime] run_timeout` / `BELPHEGOR_RUN_TIMEOUT`, seconds.
    pub run_timeout: i64,
    /// `runtime.CONTEXT_ROTATE_TOKENS`: rotate the session at this context-token
    /// threshold (0 disables; invalid/negative falls back to 150000).
    pub context_rotate_tokens: i64,
    /// `runtime.MAX_CONCURRENT`: `[runtime] max_concurrent` / `BELPHEGOR_MAX_CONCURRENT`.
    pub max_concurrent: i64,
    /// `runtime.EXPLICIT_REPOS`: `BELPHEGOR_REPOS` / `[paths] extra_repos`,
    /// `name = resolved path` in declaration order (duplicates replace in place).
    pub extra_repos: Vec<(String, PathBuf)>,
    /// `runtime.SHARE_CARGO_TARGET`: `[paths] share_cargo_target` /
    /// `BELPHEGOR_SHARE_CARGO_TARGET`; true only for the string `"1"`.
    pub share_cargo_target: bool,
    /// `[sandbox] enabled` / `BELPHEGOR_SANDBOX_ENABLED`; default true.
    pub sandbox_enabled: bool,
    /// `[sandbox] extra_paths`: extra writable paths inside the OS sandbox.
    pub sandbox_extra_paths: Vec<PathBuf>,
}

impl Config {
    pub fn from_process() -> Self {
        Self::resolve(&process_env(), &config_path(&process_env()))
    }

    /// Resolve a config snapshot from an env-style map and a TOML path.
    ///
    /// Precedence per key: TOML value -> env value -> default, and an empty
    /// value falls through to the default (`env.get(k) or default`).
    pub fn resolve(env: &HashMap<String, String>, config_file: &Path) -> Self {
        let table = std::fs::read_to_string(config_file)
            .ok()
            .and_then(|text| match toml::from_str::<toml::Value>(&text) {
                Ok(value) => Some(value),
                Err(err) => {
                    // Python aborts startup on invalid TOML (config.py:176-177);
                    // the skeleton ignores the file and keeps serving reads.
                    tracing::warn!(path = %config_file.display(), %err, "ignoring invalid config.toml");
                    None
                }
            });

        let port = setting(&table, env, "runtime", "port", "BELPHEGOR_PORT")
            .and_then(|value| value.parse::<u16>().ok())
            .unwrap_or(8787);
        let bind = setting(&table, env, "runtime", "bind", "BELPHEGOR_BIND")
            .unwrap_or_else(|| "127.0.0.1".to_string());
        let public_url = setting(&table, env, "runtime", "public_url", "BELPHEGOR_PUBLIC_URL")
            .unwrap_or_else(|| format!("http://localhost:{port}"));
        let trigger_label = setting(
            &table,
            env,
            "board",
            "trigger_label",
            "BELPHEGOR_TRIGGER_LABEL",
        )
        .unwrap_or_else(|| "ai".to_string());
        let agent = setting(
            &table,
            env,
            "runtime",
            "agent_provider",
            "BELPHEGOR_AGENT_PROVIDER",
        )
        .unwrap_or_else(|| "opencode".to_string());
        let run_timeout = setting(
            &table,
            env,
            "runtime",
            "run_timeout",
            "BELPHEGOR_RUN_TIMEOUT",
        )
        .and_then(|raw| raw.parse::<i64>().ok())
        .unwrap_or(3600);
        let context_rotate_tokens = setting(
            &table,
            env,
            "runtime",
            "context_rotate_tokens",
            "BELPHEGOR_CONTEXT_ROTATE_TOKENS",
        )
        .and_then(|raw| raw.parse::<i64>().ok())
        .filter(|tokens| *tokens >= 0)
        .unwrap_or(150_000);
        let max_concurrent = setting(
            &table,
            env,
            "runtime",
            "max_concurrent",
            "BELPHEGOR_MAX_CONCURRENT",
        )
        .and_then(|raw| raw.parse::<i64>().ok())
        .unwrap_or(2);
        let share_cargo_target = setting(
            &table,
            env,
            "paths",
            "share_cargo_target",
            "BELPHEGOR_SHARE_CARGO_TARGET",
        )
        .map(|raw| raw == "1")
        .unwrap_or(true);

        let db_path = expand_home(
            &setting(&table, env, "paths", "board_db", "BELPHEGOR_BOARD_DB")
                .unwrap_or_else(|| "~/.local/share/belphegor/board/board.sqlite3".to_string()),
        );
        let attachments_dir = match setting(
            &table,
            env,
            "paths",
            "board_attachments",
            "BELPHEGOR_BOARD_ATTACHMENTS",
        ) {
            Some(raw) => expand_home(&raw),
            None => db_path
                .parent()
                .unwrap_or(Path::new("."))
                .join("attachments"),
        };
        let state_root = expand_home(
            &setting(&table, env, "paths", "state_root", "BELPHEGOR_STATE_ROOT")
                .unwrap_or_else(|| "~/.local/share/belphegor".to_string()),
        );
        let tasks_root = expand_home(
            &setting(&table, env, "paths", "tasks_root", "BELPHEGOR_TASKS_ROOT")
                .unwrap_or_else(|| "~/workspace/kanban-tasks".to_string()),
        );
        let repos_root = expand_home(
            &setting(&table, env, "paths", "repos_root", "BELPHEGOR_REPOS_ROOT")
                .unwrap_or_else(|| "~/workspace/belphegor/repos".to_string()),
        );
        let extra_repos = parse_extra_repos(&setting_extra_repos(&table, env).unwrap_or_default());
        let prompts_file = match setting(
            &table,
            env,
            "paths",
            "prompts_file",
            "BELPHEGOR_PROMPTS_FILE",
        ) {
            Some(raw) => expand_home(&raw),
            None => state_root.join("prompt-overrides.json"),
        };

        // `int(ENV.get("BELPHEGOR_MAX_ATTACHMENT_MB", "100")) * 1024 * 1024`
        // (`runtime.py:286`): an unparseable value aborts Python at import; a
        // negative one makes every non-empty upload a 413.
        let max_attachment_bytes = env
            .get("BELPHEGOR_MAX_ATTACHMENT_MB")
            .and_then(|raw| raw.trim().parse::<i64>().ok())
            .unwrap_or(100)
            .saturating_mul(1024 * 1024);

        let pricing_url = setting(&table, env, "pricing", "url", "BELPHEGOR_PRICING_URL")
            .unwrap_or_else(|| DEFAULT_PRICING_URL.to_string());
        let pricing_cache_ttl = setting(
            &table,
            env,
            "pricing",
            "cache_ttl",
            "BELPHEGOR_PRICING_CACHE_TTL",
        )
        .and_then(|raw| raw.parse::<i64>().ok())
        .filter(|ttl| *ttl >= 0)
        .map(|ttl| ttl as u64)
        .unwrap_or(DEFAULT_PRICING_CACHE_TTL);
        let catalog_timeout = setting(
            &table,
            env,
            "pricing",
            "catalog_timeout",
            "BELPHEGOR_MODEL_CATALOG_TIMEOUT",
        )
        .and_then(|raw| raw.parse::<f64>().ok())
        .filter(|value| value.is_finite())
        .map(|value| value.clamp(MODEL_CATALOG_TIMEOUT_MIN, MODEL_CATALOG_TIMEOUT_MAX))
        .unwrap_or(DEFAULT_MODEL_CATALOG_TIMEOUT);
        let opencode_bin = setting(
            &table,
            env,
            "models",
            "opencode_bin",
            "BELPHEGOR_OPENCODE_BIN",
        );
        let agy_bin = setting(&table, env, "models", "agy_bin", "BELPHEGOR_AGY_BIN");
        let path_env = env
            .get("PATH")
            .cloned()
            .unwrap_or_else(|| std::env::var("PATH").unwrap_or_default());
        let ssl_cert_file = setting(&table, env, "runtime", "ssl_cert_file", "SSL_CERT_FILE")
            .map(|raw| expand_home(&raw).to_string_lossy().into_owned());
        let sandbox_table = table.as_ref().and_then(|t| t.get("sandbox"));
        let sandbox_enabled = match sandbox_table.and_then(|s| s.get("enabled")) {
            Some(value) => parse_sandbox_enabled(value),
            None => env
                .get("BELPHEGOR_SANDBOX_ENABLED")
                .map(|raw| parse_sandbox_enabled(&toml::Value::String(raw.clone())))
                .unwrap_or(true),
        };
        let sandbox_extra_paths =
            parse_sandbox_extra_paths(sandbox_table.and_then(|s| s.get("extra_paths")));

        Self {
            bind,
            port,
            db_path,
            attachments_dir,
            tasks_root,
            state_root,
            repos_root,
            prompts_file,
            public_url,
            trigger_label,
            agent,
            max_attachment_bytes,
            config_file: config_file.to_path_buf(),
            env_file: crate::settings::env_path(env),
            pricing_url,
            pricing_cache_ttl,
            catalog_timeout,
            opencode_bin,
            agy_bin,
            path_env,
            ssl_cert_file,
            run_timeout,
            context_rotate_tokens,
            max_concurrent,
            extra_repos,
            share_cargo_target,
            sandbox_enabled,
            sandbox_extra_paths,
        }
    }

    /// `runtime.LOGS_DIR` (`runtime.py:42`): session JSONL logs under the state root.
    pub fn logs_dir(&self) -> PathBuf {
        self.state_root.join("logs")
    }

    /// Mirror resolved TOML/env config values into an env-style snapshot so
    /// env-driven helpers (provider cost estimation) see TOML overrides.
    pub fn apply_runtime_env(&self, env: &mut HashMap<String, String>) {
        env.insert(
            "BELPHEGOR_STATE_ROOT".to_string(),
            self.state_root.to_string_lossy().into_owned(),
        );
        env.insert(
            "BELPHEGOR_PRICING_URL".to_string(),
            self.pricing_url.clone(),
        );
        env.insert(
            "BELPHEGOR_PRICING_CACHE_TTL".to_string(),
            self.pricing_cache_ttl.to_string(),
        );
        if let Some(bin) = &self.opencode_bin {
            env.insert("BELPHEGOR_OPENCODE_BIN".to_string(), bin.clone());
        }
        if let Some(bin) = &self.agy_bin {
            env.insert("BELPHEGOR_AGY_BIN".to_string(), bin.clone());
        }
        env.insert(
            "BELPHEGOR_SANDBOX_ENABLED".to_string(),
            if self.sandbox_enabled { "1" } else { "0" }.to_string(),
        );
        let extra_paths: Vec<String> = self
            .sandbox_extra_paths
            .iter()
            .map(|path| path.to_string_lossy().into_owned())
            .collect();
        env.insert(
            "BELPHEGOR_SANDBOX_EXTRA_PATHS".to_string(),
            serde_json::to_string(&extra_paths).unwrap_or_else(|_| "[]".to_string()),
        );
        env.insert(
            "BELPHEGOR_REPOS_ROOT".to_string(),
            self.repos_root.to_string_lossy().into_owned(),
        );
        match &self.ssl_cert_file {
            Some(value) => {
                env.insert("SSL_CERT_FILE".to_string(), value.clone());
            }
            None => {
                env.remove("SSL_CERT_FILE");
            }
        }
    }
}

fn process_env() -> HashMap<String, String> {
    std::env::vars().collect()
}

fn config_path(env: &HashMap<String, String>) -> PathBuf {
    match env.get("BELPHEGOR_CONFIG_FILE").map(|v| v.trim()) {
        Some(raw) if !raw.is_empty() => expand_home(raw),
        _ => expand_home("~/.config/belphegor/config.toml"),
    }
}

/// Return the raw setting: a TOML value when the file defines it, else the env
/// value, else `None`. Empty values are returned as `Some("")` so callers can
/// fall back to the default exactly like Python's `or default`.
fn setting(
    table: &Option<toml::Value>,
    env: &HashMap<String, String>,
    section: &str,
    key: &str,
    env_key: &str,
) -> Option<String> {
    let from_toml = table
        .as_ref()
        .and_then(|t| t.get(section))
        .and_then(|s| s.get(key))
        .map(|value| match value {
            toml::Value::String(text) => text.trim().to_string(),
            toml::Value::Integer(number) => number.to_string(),
            toml::Value::Boolean(flag) => if *flag { "1" } else { "0" }.to_string(),
            other => other.to_string(),
        });
    let raw = from_toml.or_else(|| env.get(env_key).map(|value| value.trim().to_string()))?;
    if raw.is_empty() { None } else { Some(raw) }
}

fn parse_sandbox_enabled(value: &toml::Value) -> bool {
    match value {
        toml::Value::Boolean(flag) => *flag,
        toml::Value::String(text) => match text.trim().to_ascii_lowercase().as_str() {
            "0" | "false" | "no" | "off" => false,
            "1" | "true" | "yes" | "on" => true,
            _ => true,
        },
        toml::Value::Integer(number) => *number != 0,
        _ => true,
    }
}

fn parse_sandbox_extra_paths(value: Option<&toml::Value>) -> Vec<PathBuf> {
    match value {
        Some(toml::Value::Array(items)) => items
            .iter()
            .filter_map(|item| match item {
                toml::Value::String(text) if !text.trim().is_empty() => Some(expand_home(text)),
                _ => None,
            })
            .collect(),
        Some(toml::Value::String(text)) if !text.trim().is_empty() => vec![expand_home(text)],
        _ => Vec::new(),
    }
}

/// `[paths] extra_repos` is a list setting: TOML arrays join their `str()`
/// forms with `,` (`settings_schema.py:464-467`) before `_parse_repos` splits.
fn setting_extra_repos(
    table: &Option<toml::Value>,
    env: &HashMap<String, String>,
) -> Option<String> {
    let from_toml = table
        .as_ref()
        .and_then(|t| t.get("paths"))
        .and_then(|s| s.get("extra_repos"))
        .map(|value| match value {
            toml::Value::Array(items) => items
                .iter()
                .map(|item| match item {
                    toml::Value::String(text) => text.clone(),
                    toml::Value::Integer(number) => number.to_string(),
                    toml::Value::Float(number) => number.to_string(),
                    toml::Value::Boolean(flag) => if *flag { "True" } else { "False" }.to_string(),
                    other => other.to_string(),
                })
                .collect::<Vec<_>>()
                .join(","),
            toml::Value::String(text) => text.trim().to_string(),
            other => other.to_string(),
        });
    let raw = match from_toml {
        Some(value) => value,
        None => env.get("BELPHEGOR_REPOS")?.trim().to_string(),
    };
    if raw.is_empty() { None } else { Some(raw) }
}

/// `runtime._parse_repos` (`runtime.py:79-89`): comma-separated `name=path`
/// entries, lowercased names, expanded and resolved paths; later duplicates
/// replace the path at their first position like Python's `dict`.
fn parse_extra_repos(raw: &str) -> Vec<(String, PathBuf)> {
    let mut out: Vec<(String, PathBuf)> = Vec::new();
    for entry in raw.split(',') {
        let entry = entry.trim();
        if entry.is_empty() {
            continue;
        }
        let Some((name, path_text)) = entry.split_once('=') else {
            continue;
        };
        let name = name.trim().to_lowercase();
        if name.is_empty() {
            continue;
        }
        let path = python_resolve_path(path_text.trim());
        if let Some(existing) = out.iter_mut().find(|(key, _)| *key == name) {
            existing.1 = path;
        } else {
            out.push((name, path));
        }
    }
    out
}

/// `Path(raw).expanduser().resolve()` for the common cases: canonicalize when
/// the path exists, else return a lexically normalized absolute path.
pub(crate) fn python_resolve_path(raw: &str) -> PathBuf {
    let expanded = expand_home(raw);
    let candidate = if expanded.as_os_str().is_empty() {
        PathBuf::from(".")
    } else {
        expanded
    };
    if let Ok(path) = std::fs::canonicalize(&candidate) {
        return path;
    }
    let absolute = if candidate.is_absolute() {
        candidate
    } else {
        std::env::current_dir().unwrap_or_default().join(candidate)
    };
    lexical_normalize(&absolute)
}

fn lexical_normalize(path: &Path) -> PathBuf {
    use std::path::Component;
    let mut out = PathBuf::new();
    for component in path.components() {
        match component {
            Component::Prefix(prefix) => out.push(prefix.as_os_str()),
            Component::RootDir => out.push(Component::RootDir.as_os_str()),
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            Component::Normal(part) => out.push(part),
        }
    }
    out
}

pub fn expand_home(raw: &str) -> PathBuf {
    let text = raw.trim();
    if text == "~" {
        return home_dir();
    }
    if let Some(rest) = text.strip_prefix("~/") {
        return home_dir().join(rest);
    }
    PathBuf::from(text)
}

fn home_dir() -> PathBuf {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_default()
}

/// Startup runtime env (`config.load_config_env`): when `config.toml` exists,
/// flattened TOML values (settings, secrets, `[extra]`) override process env;
/// otherwise the legacy env file fills first and process env overlays it.
/// `BELPHEGOR_CONFIG_FILE` / `BELPHEGOR_ENV_FILE` always carry resolved paths.
pub fn load_config_env(process_env: &HashMap<String, String>) -> HashMap<String, String> {
    let config_file = crate::settings::config_path(process_env);
    let env_file = crate::settings::env_path(process_env);
    let mut env = if config_file.is_file() {
        let mut env = process_env.clone();
        env.extend(crate::settings::read_config_values(&config_file));
        env
    } else {
        let mut env: HashMap<String, String> = crate::settings_write::load_env_file(&env_file)
            .into_iter()
            .collect();
        env.extend(process_env.clone());
        env
    };
    env.insert(
        "BELPHEGOR_CONFIG_FILE".to_string(),
        config_file.to_string_lossy().into_owned(),
    );
    env.insert(
        "BELPHEGOR_ENV_FILE".to_string(),
        env_file.to_string_lossy().into_owned(),
    );
    env
}

/// Merge `[secrets]` (and secret `[extra]` keys) from `config_file` into the
/// runtime env map. A non-empty process env value wins; config fills missing
/// or empty keys; empty values are never inserted.
pub fn merge_secret_env(env: &mut HashMap<String, String>, config_file: &Path) {
    let values = crate::settings::read_config_values(config_file);
    for setting in crate::settings::SETTINGS
        .iter()
        .filter(|setting| setting.secret)
    {
        if env.get(setting.key).is_some_and(|value| !value.is_empty()) {
            continue;
        }
        if let Some(value) = values.get(setting.key).filter(|value| !value.is_empty()) {
            env.insert(setting.key.to_string(), value.clone());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn toml_wins_over_env_and_defaults_fill_gaps() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        std::fs::write(
            &path,
            "[runtime]\nport = 9911\n\n[board]\ntrigger_label = \"triage\"\n\n[paths]\nboard_db = \"~/db/board.sqlite3\"\nrepos_root = \"/srv/repos\"\n",
        )
        .unwrap();
        let mut env = HashMap::new();
        env.insert("BELPHEGOR_PORT".to_string(), "8787".to_string());
        env.insert("BELPHEGOR_AGENT_PROVIDER".to_string(), "claude".to_string());
        env.insert(
            "BELPHEGOR_PUBLIC_URL".to_string(),
            "http://example.test".to_string(),
        );

        let cfg = Config::resolve(&env, &path);
        assert_eq!(cfg.port, 9911);
        assert_eq!(cfg.trigger_label, "triage");
        assert_eq!(cfg.agent, "claude");
        assert_eq!(cfg.public_url, "http://example.test");
        assert!(cfg.db_path.ends_with("db/board.sqlite3"));
        assert!(cfg.db_path.is_absolute());
        assert!(cfg.attachments_dir.ends_with("db/attachments"));
        assert_eq!(cfg.repos_root, PathBuf::from("/srv/repos"));
    }

    #[test]
    fn missing_file_falls_back_to_env_then_defaults() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = HashMap::new();
        env.insert(
            "BELPHEGOR_BOARD_DB".to_string(),
            "/tmp/some-board.sqlite3".to_string(),
        );
        let cfg = Config::resolve(&env, &dir.path().join("absent.toml"));
        assert_eq!(cfg.port, 8787);
        assert_eq!(cfg.bind, "127.0.0.1");
        assert_eq!(cfg.trigger_label, "ai");
        assert_eq!(cfg.public_url, "http://localhost:8787");
        assert_eq!(cfg.db_path, PathBuf::from("/tmp/some-board.sqlite3"));
        assert_eq!(cfg.attachments_dir, PathBuf::from("/tmp/attachments"));
        assert_eq!(cfg.max_attachment_bytes, 100 * 1024 * 1024);
        assert!(cfg.repos_root.ends_with("workspace/belphegor/repos"));
    }

    /// `runtime.MAX_ATTACHMENT_BYTES`: env only, in megabytes.
    #[test]
    fn attachment_cap_comes_from_the_env_in_megabytes() {
        let dir = tempfile::tempdir().unwrap();
        let config_file = dir.path().join("absent.toml");
        let mut env = HashMap::new();
        env.insert("BELPHEGOR_MAX_ATTACHMENT_MB".to_string(), "4".to_string());
        assert_eq!(
            Config::resolve(&env, &config_file).max_attachment_bytes,
            4 * 1024 * 1024
        );
        // Python aborts on a non-integer; the skeleton keeps its default.
        env.insert(
            "BELPHEGOR_MAX_ATTACHMENT_MB".to_string(),
            "nope".to_string(),
        );
        assert_eq!(
            Config::resolve(&env, &config_file).max_attachment_bytes,
            100 * 1024 * 1024
        );
    }

    /// `runtime.TASKS_ROOT` / `STATE_ROOT` (`runtime.py:40-42`): `[paths]` wins
    /// over the env, and an empty value falls through to the default.
    #[test]
    fn tasks_root_and_state_root_resolve_like_the_runtime() {
        let dir = tempfile::tempdir().unwrap();
        let config_file = dir.path().join("config.toml");
        std::fs::write(
            &config_file,
            "[paths]\ntasks_root = \"~/tm/tasks\"\nstate_root = \"/srv/state\"\n",
        )
        .unwrap();
        let mut env = HashMap::new();
        env.insert(
            "BELPHEGOR_TASKS_ROOT".to_string(),
            "/tmp/from-env".to_string(),
        );
        env.insert(
            "BELPHEGOR_STATE_ROOT".to_string(),
            "/tmp/from-env".to_string(),
        );
        let cfg = Config::resolve(&env, &config_file);
        assert!(cfg.tasks_root.ends_with("tm/tasks"));
        assert!(cfg.tasks_root.is_absolute());
        assert_eq!(cfg.state_root, PathBuf::from("/srv/state"));
        assert_eq!(cfg.logs_dir(), PathBuf::from("/srv/state/logs"));
        // `prompts.store_path`: defaults under the state root, then env/TOML.
        assert_eq!(
            cfg.prompts_file,
            PathBuf::from("/srv/state/prompt-overrides.json")
        );
        env.insert(
            "BELPHEGOR_PROMPTS_FILE".to_string(),
            "~/prompts/custom.json".to_string(),
        );
        let cfg = Config::resolve(&env, &config_file);
        assert!(cfg.prompts_file.ends_with("prompts/custom.json"));
        assert!(cfg.prompts_file.is_absolute());
        std::fs::write(
            &config_file,
            "[paths]\nstate_root = \"/srv/state\"\nprompts_file = \"/toml/prompts.json\"\n",
        )
        .unwrap();
        let cfg = Config::resolve(&env, &config_file);
        assert_eq!(cfg.prompts_file, PathBuf::from("/toml/prompts.json"));
        // An empty file value falls through to the state-root default.
        std::fs::write(
            &config_file,
            "[paths]\nstate_root = \"/srv/state\"\nprompts_file = \"\"\n",
        )
        .unwrap();
        let cfg = Config::resolve(&env, &config_file);
        assert_eq!(
            cfg.prompts_file,
            PathBuf::from("/srv/state/prompt-overrides.json")
        );

        // No file: env, then the defaults.
        let absent = dir.path().join("absent.toml");
        let cfg = Config::resolve(&HashMap::new(), &absent);
        assert!(cfg.tasks_root.ends_with("workspace/kanban-tasks"));
        assert!(cfg.state_root.ends_with(".local/share/belphegor"));
        let cfg = Config::resolve(&env, &absent);
        assert_eq!(cfg.tasks_root, PathBuf::from("/tmp/from-env"));
        assert_eq!(cfg.state_root, PathBuf::from("/tmp/from-env"));
    }

    #[test]
    fn pricing_catalog_and_model_settings_resolve() {
        let dir = tempfile::tempdir().unwrap();
        let config_file = dir.path().join("config.toml");
        std::fs::write(
            &config_file,
            "[pricing]\nurl = \"https://pricing.test/models\"\ncache_ttl = 120\ncatalog_timeout = 2.5\n\n[models]\nopencode_bin = \"/opt/opencode\"\n",
        )
        .unwrap();
        let mut env = HashMap::new();
        env.insert("BELPHEGOR_PRICING_URL".to_string(), "off".to_string());
        env.insert("BELPHEGOR_PRICING_CACHE_TTL".to_string(), "9".to_string());
        env.insert(
            "BELPHEGOR_MODEL_CATALOG_TIMEOUT".to_string(),
            "9".to_string(),
        );
        env.insert(
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            "/usr/bin/opencode".to_string(),
        );
        env.insert("PATH".to_string(), "/bin:/usr/bin".to_string());
        env.insert(
            "SSL_CERT_FILE".to_string(),
            "/etc/ssl/env-ca.pem".to_string(),
        );

        let cfg = Config::resolve(&env, &config_file);
        assert_eq!(cfg.config_file, config_file);
        assert_eq!(cfg.pricing_url, "https://pricing.test/models");
        assert_eq!(cfg.pricing_cache_ttl, 120);
        assert_eq!(cfg.catalog_timeout, 2.5);
        assert_eq!(cfg.opencode_bin.as_deref(), Some("/opt/opencode"));
        assert_eq!(cfg.path_env, "/bin:/usr/bin");
        assert_eq!(cfg.ssl_cert_file.as_deref(), Some("/etc/ssl/env-ca.pem"));

        // Missing file: env fills, empty falls to defaults.
        let absent = dir.path().join("absent.toml");
        let cfg = Config::resolve(&env, &absent);
        assert_eq!(cfg.pricing_url, "off");
        assert_eq!(cfg.pricing_cache_ttl, 9);
        assert_eq!(cfg.catalog_timeout, 9.0);
        assert_eq!(cfg.opencode_bin.as_deref(), Some("/usr/bin/opencode"));

        let empty_env = HashMap::from([
            ("BELPHEGOR_PRICING_URL".to_string(), "  ".to_string()),
            ("BELPHEGOR_OPENCODE_BIN".to_string(), "  ".to_string()),
            ("PATH".to_string(), String::new()),
        ]);
        let cfg = Config::resolve(&empty_env, &absent);
        assert_eq!(cfg.pricing_url, DEFAULT_PRICING_URL);
        assert_eq!(cfg.pricing_cache_ttl, DEFAULT_PRICING_CACHE_TTL);
        assert_eq!(cfg.catalog_timeout, DEFAULT_MODEL_CATALOG_TIMEOUT);
        assert_eq!(cfg.opencode_bin, None);
        assert_eq!(cfg.path_env, "");
        assert_eq!(cfg.ssl_cert_file, None);

        let bad_env = HashMap::from([
            ("BELPHEGOR_PRICING_CACHE_TTL".to_string(), "-5".to_string()),
            (
                "BELPHEGOR_MODEL_CATALOG_TIMEOUT".to_string(),
                "nope".to_string(),
            ),
        ]);
        let cfg = Config::resolve(&bad_env, &absent);
        assert_eq!(cfg.pricing_cache_ttl, DEFAULT_PRICING_CACHE_TTL);
        assert_eq!(cfg.catalog_timeout, DEFAULT_MODEL_CATALOG_TIMEOUT);

        for (raw, expected) in [("0.5", 1.0), ("99", 60.0), ("3.5", 3.5)] {
            let env = HashMap::from([(
                "BELPHEGOR_MODEL_CATALOG_TIMEOUT".to_string(),
                raw.to_string(),
            )]);
            assert_eq!(Config::resolve(&env, &absent).catalog_timeout, expected);
        }
        let env = HashMap::from([("BELPHEGOR_PRICING_CACHE_TTL".to_string(), "0".to_string())]);
        assert_eq!(Config::resolve(&env, &absent).pricing_cache_ttl, 0);
    }

    #[test]
    fn runtime_env_exposes_resolved_opencode_bin() {
        let dir = tempfile::tempdir().unwrap();
        let config_file = dir.path().join("config.toml");
        std::fs::write(&config_file, "[models]\nopencode_bin = \"/opt/opencode\"\n").unwrap();
        let cfg = Config::resolve(&HashMap::new(), &config_file);
        let mut env = HashMap::new();
        cfg.apply_runtime_env(&mut env);
        assert_eq!(
            env.get("BELPHEGOR_OPENCODE_BIN").map(String::as_str),
            Some("/opt/opencode")
        );
    }

    #[test]
    fn max_concurrent_and_env_file_resolve_like_runtime() {
        let dir = tempfile::tempdir().unwrap();
        let config_file = dir.path().join("config.toml");
        std::fs::write(&config_file, "[runtime]\nmax_concurrent = 7\n").unwrap();
        let env = HashMap::from([
            ("BELPHEGOR_MAX_CONCURRENT".to_string(), "3".to_string()),
            (
                "BELPHEGOR_ENV_FILE".to_string(),
                "  /tmp/custom-bell.env  ".to_string(),
            ),
        ]);
        let cfg = Config::resolve(&env, &config_file);
        assert_eq!(cfg.max_concurrent, 7);
        assert_eq!(cfg.env_file, PathBuf::from("/tmp/custom-bell.env"));

        let absent = dir.path().join("absent.toml");
        let cfg = Config::resolve(&env, &absent);
        assert_eq!(cfg.max_concurrent, 3);
        assert_eq!(cfg.env_file, PathBuf::from("/tmp/custom-bell.env"));

        let home = dir.path().join("home");
        let env = HashMap::from([("HOME".to_string(), home.display().to_string())]);
        let cfg = Config::resolve(&env, &absent);
        assert_eq!(cfg.max_concurrent, 2);
        assert_eq!(cfg.env_file, home.join(".config/belphegor/env"));

        let env = HashMap::from([
            ("BELPHEGOR_MAX_CONCURRENT".to_string(), "  ".to_string()),
            ("BELPHEGOR_ENV_FILE".to_string(), "  ".to_string()),
            ("HOME".to_string(), home.display().to_string()),
        ]);
        let cfg = Config::resolve(&env, &absent);
        assert_eq!(cfg.max_concurrent, 2);
        assert_eq!(cfg.env_file, home.join(".config/belphegor/env"));

        let env = HashMap::from([("BELPHEGOR_MAX_CONCURRENT".to_string(), "nope".to_string())]);
        assert_eq!(Config::resolve(&env, &absent).max_concurrent, 2);
    }

    #[test]
    fn preview_runtime_paths_and_repo_settings_resolve() {
        let dir = tempfile::tempdir().unwrap();
        let config_file = dir.path().join("config.toml");
        let one = dir.path().join("one");
        let two = dir.path().join("two");
        std::fs::create_dir_all(&one).unwrap();
        std::fs::create_dir_all(&two).unwrap();
        std::fs::write(
            &config_file,
            format!(
                "[runtime]\nrun_timeout = 120\n\n[paths]\nrepos_root = \"~/repos-here\"\nextra_repos = [\"One={}\", \"two={}\"]\n",
                one.display(),
                two.display()
            ),
        )
        .unwrap();
        let env = HashMap::from([
            ("BELPHEGOR_RUN_TIMEOUT".to_string(), "9".to_string()),
            (
                "BELPHEGOR_REPOS_ROOT".to_string(),
                "/tmp/from-env".to_string(),
            ),
            ("BELPHEGOR_REPOS".to_string(), "env=/tmp/env".to_string()),
        ]);
        let cfg = Config::resolve(&env, &config_file);
        assert_eq!(cfg.run_timeout, 120);
        assert!(cfg.repos_root.ends_with("repos-here"));
        assert!(cfg.repos_root.is_absolute());
        assert_eq!(
            cfg.extra_repos,
            vec![
                ("one".to_string(), std::fs::canonicalize(&one).unwrap()),
                ("two".to_string(), std::fs::canonicalize(&two).unwrap()),
            ]
        );

        let absent = dir.path().join("absent.toml");
        let cfg = Config::resolve(&HashMap::new(), &absent);
        assert_eq!(cfg.run_timeout, 3600);
        assert!(cfg.repos_root.ends_with("workspace/belphegor/repos"));
        assert!(cfg.repos_root.is_absolute());
        assert!(cfg.extra_repos.is_empty());

        let env = HashMap::from([
            ("BELPHEGOR_RUN_TIMEOUT".to_string(), "nope".to_string()),
            (
                "BELPHEGOR_REPOS".to_string(),
                format!(
                    " A = {} , bad, B={}, a={}",
                    one.display(),
                    two.display(),
                    one.display()
                ),
            ),
        ]);
        let cfg = Config::resolve(&env, &absent);
        assert_eq!(cfg.run_timeout, 3600);
        assert_eq!(
            cfg.extra_repos,
            vec![
                ("a".to_string(), std::fs::canonicalize(&one).unwrap()),
                ("b".to_string(), std::fs::canonicalize(&two).unwrap()),
            ]
        );

        let env = HashMap::from([("BELPHEGOR_RUN_TIMEOUT".to_string(), "-5".to_string())]);
        assert_eq!(Config::resolve(&env, &absent).run_timeout, -5);
    }

    #[test]
    fn context_rotate_tokens_resolves_and_falls_back_safely() {
        let dir = tempfile::tempdir().unwrap();
        let absent = dir.path().join("absent.toml");
        assert_eq!(
            Config::resolve(&HashMap::new(), &absent).context_rotate_tokens,
            150_000
        );
        for (raw, expected) in [
            ("0", 0),
            ("5000", 5000),
            ("-5", 150_000),
            ("bogus", 150_000),
        ] {
            let env = HashMap::from([(
                "BELPHEGOR_CONTEXT_ROTATE_TOKENS".to_string(),
                raw.to_string(),
            )]);
            assert_eq!(
                Config::resolve(&env, &absent).context_rotate_tokens,
                expected,
                "{raw}"
            );
        }
        let config_file = dir.path().join("config.toml");
        std::fs::write(&config_file, "[runtime]\ncontext_rotate_tokens = 75000\n").unwrap();
        let env = HashMap::from([(
            "BELPHEGOR_CONTEXT_ROTATE_TOKENS".to_string(),
            "10".to_string(),
        )]);
        assert_eq!(
            Config::resolve(&env, &config_file).context_rotate_tokens,
            75_000
        );
    }

    #[test]
    fn sandbox_settings_parse_and_mirror_to_runtime_env() {
        let dir = tempfile::tempdir().unwrap();
        let config_file = dir.path().join("config.toml");
        let absent = dir.path().join("absent.toml");

        // Defaults: enabled, no extra paths.
        let cfg = Config::resolve(&HashMap::new(), &absent);
        assert!(cfg.sandbox_enabled);
        assert!(cfg.sandbox_extra_paths.is_empty());

        // Disabled plus tilde-expanded extra paths; non-strings are ignored.
        std::fs::write(
            &config_file,
            "[sandbox]\nenabled = false\nextra_paths = [\"~/extra-one\", 42, \"  \"]\n",
        )
        .unwrap();
        let cfg = Config::resolve(&HashMap::new(), &config_file);
        assert!(!cfg.sandbox_enabled);
        assert_eq!(cfg.sandbox_extra_paths.len(), 1);
        assert!(cfg.sandbox_extra_paths[0].ends_with("extra-one"));
        assert!(cfg.sandbox_extra_paths[0].is_absolute());

        // String booleans and a single string path.
        std::fs::write(
            &config_file,
            "[sandbox]\nenabled = \"off\"\nextra_paths = \"/srv/extra\"\n",
        )
        .unwrap();
        let cfg = Config::resolve(&HashMap::new(), &config_file);
        assert!(!cfg.sandbox_enabled);
        assert_eq!(cfg.sandbox_extra_paths, vec![PathBuf::from("/srv/extra")]);

        std::fs::write(
            &config_file,
            "[sandbox]\nenabled = \"yes\"\nextra_paths = [\"/srv/a\", \"/srv/b\"]\n",
        )
        .unwrap();
        let cfg = Config::resolve(&HashMap::new(), &config_file);
        assert!(cfg.sandbox_enabled);
        assert_eq!(
            cfg.sandbox_extra_paths,
            vec![PathBuf::from("/srv/a"), PathBuf::from("/srv/b")]
        );

        // Invalid enabled falls back to true; env override fills when TOML omits it.
        std::fs::write(&config_file, "[sandbox]\nenabled = \"maybe\"\n").unwrap();
        assert!(Config::resolve(&HashMap::new(), &config_file).sandbox_enabled);
        let env = HashMap::from([("BELPHEGOR_SANDBOX_ENABLED".to_string(), "0".to_string())]);
        assert!(!Config::resolve(&env, &absent).sandbox_enabled);

        // apply_runtime_env mirrors sandbox settings and repos root.
        let mut env = HashMap::new();
        cfg.apply_runtime_env(&mut env);
        assert_eq!(
            env.get("BELPHEGOR_SANDBOX_ENABLED").map(String::as_str),
            Some("1")
        );
        assert_eq!(
            env.get("BELPHEGOR_SANDBOX_EXTRA_PATHS").map(String::as_str),
            Some(r#"["/srv/a","/srv/b"]"#)
        );
        assert_eq!(
            env.get("BELPHEGOR_REPOS_ROOT").map(String::as_str),
            Some(cfg.repos_root.to_string_lossy().as_ref())
        );
        let mut disabled = cfg.clone();
        disabled.sandbox_enabled = false;
        let mut env = HashMap::new();
        disabled.apply_runtime_env(&mut env);
        assert_eq!(
            env.get("BELPHEGOR_SANDBOX_ENABLED").map(String::as_str),
            Some("0")
        );
    }

    #[test]
    fn merge_secret_env_fills_only_missing_or_empty_secrets() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        std::fs::write(
            &path,
            "[secrets]\nwebhook_secret = \"from-config\"\nopencode_config_content = \"{}\"\n",
        )
        .unwrap();

        let mut env = HashMap::new();
        merge_secret_env(&mut env, &path);
        assert_eq!(
            env.get("WEBHOOK_SECRET").map(String::as_str),
            Some("from-config")
        );
        assert_eq!(
            env.get("OPENCODE_CONFIG_CONTENT").map(String::as_str),
            Some("{}")
        );

        let mut env = HashMap::from([
            ("WEBHOOK_SECRET".to_string(), "from-env".to_string()),
            ("OPENCODE_CONFIG_CONTENT".to_string(), String::new()),
        ]);
        merge_secret_env(&mut env, &path);
        assert_eq!(
            env.get("WEBHOOK_SECRET").map(String::as_str),
            Some("from-env")
        );
        assert_eq!(
            env.get("OPENCODE_CONFIG_CONTENT").map(String::as_str),
            Some("{}")
        );

        let mut env = HashMap::from([("WEBHOOK_SECRET".to_string(), String::new())]);
        merge_secret_env(&mut env, &dir.path().join("absent.toml"));
        assert_eq!(env.get("WEBHOOK_SECRET").map(String::as_str), Some(""));
        assert!(!env.contains_key("OPENCODE_CONFIG_CONTENT"));

        let empty = dir.path().join("empty.toml");
        std::fs::write(&empty, "[secrets]\nwebhook_secret = \"\"\n").unwrap();
        let mut env = HashMap::new();
        merge_secret_env(&mut env, &empty);
        assert!(env.is_empty());
    }

    #[test]
    fn load_config_env_precedence_and_derived_paths() {
        let dir = tempfile::tempdir().unwrap();
        let home = dir.path().join("home");
        std::fs::create_dir_all(&home).unwrap();
        let config_file = dir.path().join("config.toml");
        let env_file = home.join("legacy.env");
        std::fs::write(
            &config_file,
            "[models]\norchestrator = \"toml-model\"\nworker = \"toml-worker\"\n\n[extra]\nCUSTOM_KEY = \"from-toml\"\n",
        )
        .unwrap();
        let process_env = HashMap::from([
            ("HOME".to_string(), home.display().to_string()),
            (
                "BELPHEGOR_CONFIG_FILE".to_string(),
                format!(" {}", config_file.display()),
            ),
            (
                "BELPHEGOR_ENV_FILE".to_string(),
                env_file.display().to_string(),
            ),
            (
                "BELPHEGOR_ORCHESTRATOR_MODEL".to_string(),
                "env-model".to_string(),
            ),
            ("CUSTOM_KEY".to_string(), "from-env".to_string()),
            ("ENV_ONLY_KEY".to_string(), "kept".to_string()),
        ]);
        let env = load_config_env(&process_env);
        assert_eq!(
            env.get("BELPHEGOR_ORCHESTRATOR_MODEL").map(String::as_str),
            Some("toml-model")
        );
        assert_eq!(
            env.get("BELPHEGOR_WORKER_MODEL").map(String::as_str),
            Some("toml-worker")
        );
        assert_eq!(env.get("CUSTOM_KEY").map(String::as_str), Some("from-toml"));
        assert_eq!(env.get("ENV_ONLY_KEY").map(String::as_str), Some("kept"));
        assert_eq!(
            env.get("BELPHEGOR_CONFIG_FILE").map(String::as_str),
            Some(config_file.display().to_string().as_str())
        );
        assert_eq!(
            env.get("BELPHEGOR_ENV_FILE").map(String::as_str),
            Some(env_file.display().to_string().as_str())
        );

        // Absent config.toml: legacy env file fills first, process env overlays.
        std::fs::remove_file(&config_file).unwrap();
        std::fs::write(
            &env_file,
            "BELPHEGOR_ORCHESTRATOR_MODEL=legacy-model\nLEGACY_ONLY=legacy\nOVERLAY=legacy\n",
        )
        .unwrap();
        let process_env = HashMap::from([
            ("HOME".to_string(), home.display().to_string()),
            (
                "BELPHEGOR_CONFIG_FILE".to_string(),
                config_file.display().to_string(),
            ),
            ("BELPHEGOR_ENV_FILE".to_string(), "~/legacy.env".to_string()),
            ("OVERLAY".to_string(), "process".to_string()),
        ]);
        let env = load_config_env(&process_env);
        assert_eq!(
            env.get("BELPHEGOR_ORCHESTRATOR_MODEL").map(String::as_str),
            Some("legacy-model")
        );
        assert_eq!(env.get("LEGACY_ONLY").map(String::as_str), Some("legacy"));
        assert_eq!(env.get("OVERLAY").map(String::as_str), Some("process"));
        assert_eq!(
            env.get("BELPHEGOR_CONFIG_FILE").map(String::as_str),
            Some(config_file.display().to_string().as_str())
        );
        assert_eq!(
            env.get("BELPHEGOR_ENV_FILE").map(String::as_str),
            Some(home.join("legacy.env").to_string_lossy().as_ref())
        );
    }
}
