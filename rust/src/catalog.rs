//! Model-catalog discovery for `GET /api/models`.

use std::collections::{HashMap, HashSet};
use std::fs::OpenOptions;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::Command;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use serde_json::Value;

use crate::config::Config;
use crate::repository::db::py_strip;
use crate::tools::run_with_timeout;

/// `ui_backend/catalog.py::MODEL_CATALOG_TTL`.
const MODEL_CATALOG_TTL: f64 = 3600.0;
/// `ui_backend/catalog.py::MODEL_CATALOG_FAILURE_BACKOFF`.
const MODEL_CATALOG_FAILURE_BACKOFF: f64 = 30.0;
/// Anthropic Models API default base URL.
const DEFAULT_ANTHROPIC_BASE_URL: &str = "https://api.anthropic.com";

/// One `opencode models` entry (also the `{id, label}` shape of Claude and agy models).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct OpenCodeModel {
    pub id: String,
    pub label: String,
}

/// One Anthropic Models API entry in `claude_models`.
pub type ClaudeModel = OpenCodeModel;

/// One `agy models` entry in `agy_models`.
pub type AgyModel = OpenCodeModel;

/// `_catalog_info` (`ui_backend/catalog.py:135-156`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct CatalogInfo {
    pub source: &'static str,
    pub refreshing: bool,
    pub available: bool,
    pub fetched_at: Option<i64>,
    pub count: usize,
}

/// `model_catalog_info` (`ui_backend/catalog.py:159-174`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct CatalogsInfo {
    pub opencode: CatalogInfo,
    pub claude: CatalogInfo,
    pub agy: CatalogInfo,
}

/// `GET /api/models` body.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ModelsResponse {
    pub opencode_models: Vec<OpenCodeModel>,
    pub claude_models: Vec<ClaudeModel>,
    pub agy_models: Vec<AgyModel>,
    pub catalogs: CatalogsInfo,
}

/// Per-`AppState` cache state (no process-global mutable state).
pub struct CatalogState {
    opencode: Arc<Mutex<OpenCodeState>>,
    claude: Mutex<ClaudeState>,
    agy: Arc<Mutex<AgyState>>,
}

impl CatalogState {
    pub fn new() -> Self {
        Self {
            opencode: Arc::new(Mutex::new(OpenCodeState {
                cache: None,
                refreshing: false,
                retry_after: 0.0,
            })),
            claude: Mutex::new(ClaudeState {
                cache: None,
                retry_after: 0.0,
            }),
            agy: Arc::new(Mutex::new(AgyState {
                cache: None,
                refreshing: false,
                retry_after: 0.0,
            })),
        }
    }
}

impl Default for CatalogState {
    fn default() -> Self {
        Self::new()
    }
}

struct BinaryCatalogState {
    cache: Option<(f64, Vec<OpenCodeModel>)>,
    refreshing: bool,
    retry_after: f64,
}

type OpenCodeState = BinaryCatalogState;
type AgyState = BinaryCatalogState;

/// Clears the shared `refreshing` flag when a refresh task exits, including on
/// panic, so a failed or cancelled caller can never wedge the catalog.
struct RefreshFlagGuard {
    shared: Arc<Mutex<BinaryCatalogState>>,
}

impl Drop for RefreshFlagGuard {
    fn drop(&mut self) {
        lock(&self.shared).refreshing = false;
    }
}

struct ClaudeState {
    cache: Option<(f64, Vec<ClaudeModel>)>,
    retry_after: f64,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|poison| poison.into_inner())
}

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs_f64())
        .unwrap_or(0.0)
}

/// Async `GET /api/models` payload.
pub async fn models_response(
    state: &CatalogState,
    config: &Config,
    env: &HashMap<String, String>,
) -> ModelsResponse {
    let opencode_models = list_opencode_models_for_env(state, config, Some(env)).await;
    let claude_models = list_claude_models(state, config, env).await;
    let agy_models = list_agy_models_for_env(state, config, Some(env)).await;
    let catalogs = model_catalog_info_for_env(state, config, env);
    ModelsResponse {
        opencode_models,
        claude_models,
        agy_models,
        catalogs,
    }
}

fn url_scheme_allowed(url: &str) -> bool {
    let lower = url.trim().to_ascii_lowercase();
    lower.starts_with("http://") || lower.starts_with("https://")
}

/// Empty fallback list when opencode model discovery has not populated the cache.
pub fn default_opencode_models() -> Vec<OpenCodeModel> {
    Vec::new()
}

/// `list_opencode_models` (`ui_backend/catalog.py:97-132`).
pub async fn list_opencode_models(state: &CatalogState, config: &Config) -> Vec<OpenCodeModel> {
    list_opencode_models_for_env(state, config, None).await
}

async fn list_opencode_models_for_env(
    state: &CatalogState,
    config: &Config,
    env: Option<&HashMap<String, String>>,
) -> Vec<OpenCodeModel> {
    list_binary_models(
        &state.opencode,
        resolve_opencode_bin_with_env(config, env),
        Duration::from_secs_f64(config.catalog_timeout),
        parse_opencode_models,
        default_opencode_models,
    )
    .await
}

/// Discover `agy` models via `<agy_bin> models` with per-state caching and
/// background refresh on cold failure.
pub async fn list_agy_models(state: &CatalogState, config: &Config) -> Vec<AgyModel> {
    list_agy_models_for_env(state, config, None).await
}

async fn list_agy_models_for_env(
    state: &CatalogState,
    config: &Config,
    env: Option<&HashMap<String, String>>,
) -> Vec<AgyModel> {
    list_binary_models(
        &state.agy,
        resolve_agy_bin_with_env(config, env),
        Duration::from_secs_f64(config.catalog_timeout),
        parse_agy_models_output,
        Vec::new,
    )
    .await
}

async fn list_binary_models(
    shared: &Arc<Mutex<BinaryCatalogState>>,
    resolved_bin: Option<String>,
    timeout: Duration,
    parse: fn(&str) -> Vec<OpenCodeModel>,
    fallback: fn() -> Vec<OpenCodeModel>,
) -> Vec<OpenCodeModel> {
    let now = now_secs();
    let bin = {
        let mut guard = lock(shared);
        if let Some((timestamp, models)) = guard.cache.as_ref()
            && (now - *timestamp) < MODEL_CATALOG_TTL
        {
            return models.clone();
        }
        let cached = guard.cache.as_ref().map(|(_, models)| models.clone());
        let Some(bin) = resolved_bin else {
            return cached.unwrap_or_else(fallback);
        };
        if guard.refreshing || now < guard.retry_after {
            return cached.unwrap_or_else(fallback);
        }
        guard.refreshing = true;
        bin
    };

    let task_shared = Arc::clone(shared);
    let handle = tokio::spawn(async move {
        let _refresh_guard = RefreshFlagGuard {
            shared: Arc::clone(&task_shared),
        };
        let parsed =
            tokio::task::spawn_blocking(move || fetch_models_sync_with(&bin, timeout, parse))
                .await
                .ok()
                .flatten();

        let mut guard = lock(&task_shared);
        if let Some(parsed) = parsed {
            guard.cache = Some((now_secs(), parsed.clone()));
            guard.retry_after = 0.0;
            return parsed;
        }

        // Refresh failed: keep the last-known-good catalog; only fall back to
        // the defaults when nothing has ever loaded successfully.
        let finished = now_secs();
        guard.retry_after = finished + MODEL_CATALOG_FAILURE_BACKOFF;
        if let Some((_, models)) = guard.cache.as_ref() {
            return models.clone();
        }
        drop(guard);
        fallback()
    });

    match handle.await {
        Ok(models) => models,
        Err(_) => {
            let guard = lock(shared);
            guard
                .cache
                .as_ref()
                .map(|(_, models)| models.clone())
                .unwrap_or_else(fallback)
        }
    }
}

fn resolve_opencode_bin_with_env(
    config: &Config,
    env: Option<&HashMap<String, String>>,
) -> Option<String> {
    if let Some(bin) = env
        .and_then(|map| map.get("BELPHEGOR_OPENCODE_BIN"))
        .map(|value| value.trim())
        .filter(|value| !value.is_empty())
    {
        return Some(bin.to_string());
    }
    if let Some(bin) = config.opencode_bin.as_ref() {
        let trimmed = bin.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }
    which("opencode", &config.path_env)
}

#[cfg(test)]
fn resolve_agy_bin(config: &Config) -> Option<String> {
    resolve_agy_bin_with_env(config, None)
}

fn resolve_agy_bin_with_env(
    config: &Config,
    env: Option<&HashMap<String, String>>,
) -> Option<String> {
    if let Some(bin) = env
        .and_then(|map| map.get("BELPHEGOR_AGY_BIN"))
        .map(|value| value.trim())
        .filter(|value| !value.is_empty())
    {
        return Some(bin.to_string());
    }
    if let Some(bin) = config.agy_bin.as_ref() {
        let trimmed = bin.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }
    if let Some(found) = which("agy", &config.path_env) {
        return Some(found);
    }
    let local_bin = env
        .and_then(|map| map.get("HOME"))
        .map(String::as_str)
        .map(str::trim)
        .filter(|home| !home.is_empty())
        .map(|home| Path::new(home).join(".local/bin/agy"))
        .unwrap_or_else(|| crate::providers::common::expand_tilde("~/.local/bin/agy"));
    is_executable_file(&local_bin).then(|| local_bin.to_string_lossy().into_owned())
}

fn which(name: &str, path_env: &str) -> Option<String> {
    if name.is_empty() {
        return None;
    }
    if name.contains('/') {
        return is_executable_file(Path::new(name)).then(|| name.to_string());
    }
    for entry in path_env.split(':') {
        let dir = if entry.is_empty() { "." } else { entry };
        let candidate = Path::new(dir).join(name);
        if is_executable_file(&candidate) {
            return Some(candidate.to_string_lossy().into_owned());
        }
    }
    None
}

fn is_executable_file(path: &Path) -> bool {
    match std::fs::metadata(path) {
        Ok(meta) => meta.is_file() && (meta.permissions().mode() & 0o111) != 0,
        Err(_) => false,
    }
}

/// `_parse_opencode_models` (`ui_backend/catalog.py:30-37`).
pub fn parse_opencode_models(stdout: &str) -> Vec<OpenCodeModel> {
    let mut parsed = Vec::new();
    for raw in py_splitlines(stdout) {
        let line = clean_opencode_line(raw);
        if line.is_empty() || !line.contains('/') {
            continue;
        }
        parsed.push(OpenCodeModel {
            id: line.clone(),
            label: line,
        });
    }
    parsed
}

/// `re.sub(r"\r.*?\r", "", raw).strip()`.
fn clean_opencode_line(raw: &str) -> String {
    let mut cleaned = String::new();
    let mut rest = raw;
    while let Some(start) = rest.find('\r') {
        let after = &rest[start + 1..];
        let Some(end) = after.find('\r') else {
            cleaned.push_str(rest);
            return py_strip(&cleaned).to_string();
        };
        cleaned.push_str(&rest[..start]);
        rest = &after[end + 1..];
    }
    cleaned.push_str(rest);
    py_strip(&cleaned).to_string()
}

/// Parse `agy models` stdout into `{ id, label }` entries, stripping `\r` spinner
/// frames and deduplicating by `id` while preserving order.
pub fn parse_agy_models_output(raw: &str) -> Vec<AgyModel> {
    let mut parsed = Vec::new();
    let mut seen = HashSet::new();
    for line in raw.split('\n') {
        let Some(segment) = line.split('\r').rfind(|part| !part.is_empty()) else {
            continue;
        };
        let trimmed = segment.trim();
        if trimmed.is_empty()
            || trimmed.contains("Fetching available models")
            || trimmed.starts_with("ERROR:")
            || trimmed.starts_with("Failed")
            || trimmed.chars().next().is_some_and(is_spinner_char)
        {
            continue;
        }
        let (id, label) = match trimmed.find(char::is_whitespace) {
            Some(idx) => {
                let id = &trimmed[..idx];
                let rest = trimmed[idx..].trim();
                let label = if rest.is_empty() { id } else { rest };
                (id, label)
            }
            None => (trimmed, trimmed),
        };
        if !is_valid_agy_model_id(id) {
            continue;
        }
        if seen.insert(id.to_string()) {
            parsed.push(AgyModel {
                id: id.to_string(),
                label: label.to_string(),
            });
        }
    }
    parsed
}

fn is_spinner_char(ch: char) -> bool {
    ('\u{2800}'..='\u{28FF}').contains(&ch) || matches!(ch, '◐' | '◓' | '◑' | '◒')
}

fn is_valid_agy_model_id(id: &str) -> bool {
    !id.is_empty()
        && id.chars().all(|ch| {
            ch.is_ascii_lowercase() || ch.is_ascii_digit() || matches!(ch, '-' | '_' | '.' | '/')
        })
}

/// `_fetch_models_sync` (`ui_backend/catalog.py:40-60`): run `<bin> models`
/// with a bounded timeout; return the parsed catalog or `None` on failure.
#[cfg(test)]
fn fetch_models_sync(bin: &str, timeout: Duration) -> Option<Vec<OpenCodeModel>> {
    fetch_models_sync_with(bin, timeout, parse_opencode_models)
}

fn fetch_models_sync_with(
    bin: &str,
    timeout: Duration,
    parse: fn(&str) -> Vec<OpenCodeModel>,
) -> Option<Vec<OpenCodeModel>> {
    let mut command = Command::new(bin);
    command.arg("models");
    let (status, stdout) = run_with_timeout(command, timeout)?;
    if !status.success() || stdout.is_empty() {
        return None;
    }
    let text = String::from_utf8(stdout).ok()?;
    let parsed = parse(&text);
    if parsed.is_empty() {
        None
    } else {
        Some(parsed)
    }
}

/// Anthropic credentials resolved from the request env snapshot.
#[derive(Clone)]
enum AnthropicAuth {
    Bearer(String),
    ApiKey(String),
}

impl AnthropicAuth {
    fn header_line(&self) -> String {
        match self {
            Self::Bearer(token) => format!("Authorization: Bearer {token}"),
            Self::ApiKey(key) => format!("x-api-key: {key}"),
        }
    }
}

fn env_trimmed<'a>(env: &'a HashMap<String, String>, key: &str) -> Option<&'a str> {
    env.get(key)
        .map(|value| value.trim())
        .filter(|value| !value.is_empty() && !value.contains(['\r', '\n']))
}

/// Precedence: auth token -> API key -> Claude Code OAuth -> Claude OAuth.
fn resolve_anthropic_auth(env: &HashMap<String, String>) -> Option<AnthropicAuth> {
    if let Some(token) = env_trimmed(env, "ANTHROPIC_AUTH_TOKEN") {
        return Some(AnthropicAuth::Bearer(token.to_string()));
    }
    if let Some(key) = env_trimmed(env, "ANTHROPIC_API_KEY") {
        return Some(AnthropicAuth::ApiKey(key.to_string()));
    }
    if let Some(token) = env_trimmed(env, "CLAUDE_CODE_OAUTH_TOKEN") {
        return Some(AnthropicAuth::Bearer(token.to_string()));
    }
    if let Some(token) = env_trimmed(env, "CLAUDE_OAUTH_TOKEN") {
        return Some(AnthropicAuth::Bearer(token.to_string()));
    }
    None
}

fn anthropic_models_endpoint(env: &HashMap<String, String>) -> Option<String> {
    let raw = env_trimmed(env, "ANTHROPIC_BASE_URL").unwrap_or(DEFAULT_ANTHROPIC_BASE_URL);
    let base = raw.trim_end_matches('/');
    if !url_scheme_allowed(base) {
        return None;
    }
    if base.ends_with("/v1") {
        Some(format!("{base}/models?limit=1000"))
    } else {
        Some(format!("{base}/v1/models?limit=1000"))
    }
}

/// Parse Anthropic `GET /v1/models` payload; an empty or malformed list fails.
fn parse_claude_models(payload: &Value) -> Option<Vec<ClaudeModel>> {
    let data = payload.get("data")?.as_array()?;
    let mut models = Vec::new();
    for item in data {
        let Some(object) = item.as_object() else {
            continue;
        };
        let Some(id) = object
            .get("id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|id| !id.is_empty())
        else {
            continue;
        };
        let label = object
            .get("display_name")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|label| !label.is_empty())
            .unwrap_or(id);
        models.push(ClaudeModel {
            id: id.to_string(),
            label: label.to_string(),
        });
    }
    (!models.is_empty()).then_some(models)
}

struct TempHeaderFile(std::path::PathBuf);

impl Drop for TempHeaderFile {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn write_header_file(state_root: &Path, header: &str) -> Option<TempHeaderFile> {
    use std::os::unix::fs::OpenOptionsExt;
    use std::sync::atomic::{AtomicU64, Ordering};
    if std::fs::create_dir_all(state_root).is_err() {
        return None;
    }
    static SEQ: AtomicU64 = AtomicU64::new(0);
    for _ in 0..100 {
        let seq = SEQ.fetch_add(1, Ordering::Relaxed);
        let path = state_root.join(format!(".claude-auth-{}-{seq}.hdr", std::process::id()));
        let mut options = OpenOptions::new();
        options.write(true).create_new(true).mode(0o600);
        match options.open(&path) {
            Ok(mut file) => {
                let written = file.write_all(format!("{header}\n").as_bytes());
                if written.is_err() {
                    let _ = std::fs::remove_file(&path);
                    return None;
                }
                return Some(TempHeaderFile(path));
            }
            Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(_) => return None,
        }
    }
    None
}

fn fetch_claude_models_sync(
    endpoint: &str,
    auth: &AnthropicAuth,
    timeout_secs: f64,
    path_env: &str,
    ssl_cert_file: Option<&str>,
    state_root: &Path,
) -> Option<Vec<ClaudeModel>> {
    let header_file = write_header_file(state_root, &auth.header_line())?;
    let mut command = Command::new("curl");
    if !path_env.is_empty() {
        command.env("PATH", path_env);
    }
    let timeout_text = timeout_secs.to_string();
    command.args([
        "--silent",
        "--show-error",
        "--fail",
        "--max-time",
        &timeout_text,
        "--connect-timeout",
        &timeout_text,
        "--header",
        "User-Agent: belphegor/1.0",
        "--header",
        "Accept: application/json",
        "--header",
        "anthropic-version: 2023-06-01",
    ]);
    command
        .arg("--header")
        .arg(format!("@{}", header_file.0.display()));
    if let Some(cert) = ssl_cert_file.map(str::trim).filter(|cert| !cert.is_empty()) {
        command.arg("--cacert").arg(cert);
    }
    command.arg("--").arg(endpoint);
    let timeout = Duration::from_secs_f64(timeout_secs.max(0.001));
    let (status, stdout) = run_with_timeout(command, timeout)?;
    if !status.success() {
        return None;
    }
    let payload: Value = serde_json::from_slice(&stdout).ok()?;
    parse_claude_models(&payload)
}

/// Discover Claude models from the Anthropic Models API with a per-state cache.
pub async fn list_claude_models(
    state: &CatalogState,
    config: &Config,
    env: &HashMap<String, String>,
) -> Vec<ClaudeModel> {
    let now = now_secs();
    let auth = {
        let guard = lock(&state.claude);
        if let Some((timestamp, models)) = guard.cache.as_ref()
            && (now - *timestamp) < MODEL_CATALOG_TTL
        {
            return models.clone();
        }
        let cached = || {
            guard
                .cache
                .as_ref()
                .map(|(_, models)| models.clone())
                .unwrap_or_default()
        };
        if now < guard.retry_after {
            return cached();
        }
        let Some(auth) = resolve_anthropic_auth(env) else {
            return cached();
        };
        auth
    };

    let fetched = match anthropic_models_endpoint(env) {
        Some(endpoint) => {
            let timeout_secs = config.catalog_timeout;
            let path_env = config.path_env.clone();
            let ssl_cert_file = config.ssl_cert_file.clone();
            let state_root = config.state_root.clone();
            tokio::task::spawn_blocking(move || {
                fetch_claude_models_sync(
                    &endpoint,
                    &auth,
                    timeout_secs,
                    &path_env,
                    ssl_cert_file.as_deref(),
                    &state_root,
                )
            })
            .await
            .ok()
            .flatten()
        }
        None => None,
    };

    let mut guard = lock(&state.claude);
    if let Some(models) = fetched {
        guard.cache = Some((now_secs(), models.clone()));
        guard.retry_after = 0.0;
        return models;
    }
    guard.retry_after = now_secs() + MODEL_CATALOG_FAILURE_BACKOFF;
    guard
        .cache
        .as_ref()
        .map(|(_, models)| models.clone())
        .unwrap_or_default()
}

/// `model_catalog_info` (`ui_backend/catalog.py:159-174`): describe catalog
/// provenance without triggering a refresh.
pub fn model_catalog_info(state: &CatalogState, config: &Config) -> CatalogsInfo {
    model_catalog_info_for_env(state, config, &HashMap::new())
}

/// Catalog provenance with the request env snapshot for Anthropic availability.
pub fn model_catalog_info_for_env(
    state: &CatalogState,
    config: &Config,
    env: &HashMap<String, String>,
) -> CatalogsInfo {
    let now = now_secs();
    let available = resolve_opencode_bin_with_env(config, Some(env)).is_some();
    let opencode = {
        let guard = lock(&state.opencode);
        catalog_entry(guard.cache.as_ref(), available, guard.refreshing, now)
    };
    let claude = claude_catalog_info(state, env, now);
    let agy_available = resolve_agy_bin_with_env(config, Some(env)).is_some();
    let agy = {
        let guard = lock(&state.agy);
        binary_catalog_info(
            guard.cache.as_ref(),
            0,
            agy_available,
            guard.refreshing,
            now,
        )
    };
    CatalogsInfo {
        opencode,
        claude,
        agy,
    }
}

fn claude_catalog_info(
    state: &CatalogState,
    env: &HashMap<String, String>,
    now: f64,
) -> CatalogInfo {
    let available = resolve_anthropic_auth(env).is_some();
    let guard = lock(&state.claude);
    let (source, count, fetched_at) = match &guard.cache {
        Some((timestamp, models)) => {
            let source = if (now - *timestamp) < MODEL_CATALOG_TTL {
                "api"
            } else {
                "cache"
            };
            (source, models.len(), Some(*timestamp as i64))
        }
        None => ("default", 0, None),
    };
    CatalogInfo {
        source,
        refreshing: false,
        available,
        fetched_at,
        count,
    }
}

fn catalog_entry(
    cache: Option<&(f64, Vec<OpenCodeModel>)>,
    available: bool,
    refreshing: bool,
    now: f64,
) -> CatalogInfo {
    binary_catalog_info(
        cache,
        default_opencode_models().len(),
        available,
        refreshing,
        now,
    )
}

fn binary_catalog_info(
    cache: Option<&(f64, Vec<OpenCodeModel>)>,
    default_count: usize,
    available: bool,
    refreshing: bool,
    now: f64,
) -> CatalogInfo {
    let (source, count, fetched_at) = match cache {
        Some((timestamp, models)) => {
            let source = if (now - *timestamp) < MODEL_CATALOG_TTL {
                "binary"
            } else {
                "cache"
            };
            (source, models.len(), Some(*timestamp as i64))
        }
        None => ("default", default_count, None),
    };
    CatalogInfo {
        source,
        refreshing,
        available,
        fetched_at,
        count,
    }
}

fn py_splitlines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    while start < text.len() {
        let boundary = text[start..]
            .char_indices()
            .find(|(_, ch)| is_line_boundary(*ch));
        let Some((offset, ch)) = boundary else {
            lines.push(&text[start..]);
            break;
        };
        let index = start + offset;
        lines.push(&text[start..index]);
        start = index + ch.len_utf8();
        if ch == '\r' && text[start..].starts_with('\n') {
            start += 1;
        }
    }
    lines
}

fn is_line_boundary(ch: char) -> bool {
    matches!(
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
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::time::Instant;

    fn test_config(state_root: &Path, pairs: &[(&str, &str)]) -> Config {
        let mut env = HashMap::new();
        env.insert(
            "BELPHEGOR_STATE_ROOT".to_string(),
            state_root.display().to_string(),
        );
        env.insert("PATH".to_string(), String::new());
        for (key, value) in pairs {
            env.insert((*key).to_string(), (*value).to_string());
        }
        Config::resolve(&env, &state_root.join("absent.toml"))
    }

    fn write_script(state_root: &Path, name: &str, body: &str) -> PathBuf {
        let path = state_root.join(name);
        std::fs::write(&path, body).unwrap();
        let mut perms = std::fs::metadata(&path).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&path, perms).unwrap();
        path
    }

    #[test]
    fn opencode_parser_cleans_lines_and_keeps_only_slash_ids() {
        let parsed = parse_opencode_models(
            "provider/model-a\n\nnot-a-model\n  provider/model-b  \rprogress\r\nopencode-go/x\n",
        );
        let ids: Vec<&str> = parsed.iter().map(|model| model.id.as_str()).collect();
        assert_eq!(
            ids,
            ["provider/model-a", "provider/model-b", "opencode-go/x"]
        );
        assert_eq!(parsed[0].label, "provider/model-a");
        assert_eq!(clean_opencode_line("  a\rprogress\rb/c  "), "ab/c");
        assert_eq!(clean_opencode_line("  a\rb/c  "), "a\rb/c");
    }

    fn sample_opencode_models() -> Vec<OpenCodeModel> {
        vec![
            OpenCodeModel {
                id: "provider/model-a".to_string(),
                label: "provider/model-a".to_string(),
            },
            OpenCodeModel {
                id: "provider/model-b".to_string(),
                label: "provider/model-b".to_string(),
            },
        ]
    }

    #[test]
    fn catalog_entry_sources_and_defaults() {
        let now = 1000.0;
        let cached = (now - 10.0, sample_opencode_models());
        let info = catalog_entry(Some(&cached), true, false, now);
        assert_eq!(info.source, "binary");
        assert_eq!(info.fetched_at, Some(990));
        assert_eq!(info.count, 2);

        let stale = (now - MODEL_CATALOG_TTL, sample_opencode_models());
        assert_eq!(
            catalog_entry(Some(&stale), true, false, now).source,
            "cache"
        );

        let empty = catalog_entry(None, false, false, now);
        assert_eq!(empty.source, "default");
        assert_eq!(empty.fetched_at, None);
        assert_eq!(empty.count, 0);
        assert!(!empty.available);
    }

    #[tokio::test]
    async fn opencode_models_use_binary_then_cache_then_defaults_on_failure() {
        let dir = tempfile::tempdir().unwrap();
        let script = write_script(
            dir.path(),
            "opencode-ok",
            "#!/bin/sh\nprintf 'provider/model-a\\nprovider/model-b\\nnot-a-model\\n'\n",
        );
        let config = test_config(
            dir.path(),
            &[("BELPHEGOR_OPENCODE_BIN", script.to_str().unwrap())],
        );
        let state = CatalogState::new();
        let models = list_opencode_models(&state, &config).await;
        assert_eq!(
            models,
            vec![
                OpenCodeModel {
                    id: "provider/model-a".into(),
                    label: "provider/model-a".into(),
                },
                OpenCodeModel {
                    id: "provider/model-b".into(),
                    label: "provider/model-b".into(),
                },
            ]
        );
        let info = model_catalog_info(&state, &config);
        assert_eq!(info.opencode.source, "binary");
        assert!(info.opencode.available);
        assert!(!info.opencode.refreshing);
        assert!(info.opencode.fetched_at.is_some());
        assert_eq!(info.opencode.count, 2);

        // Fresh cache is reused without rerunning the binary.
        write_script(
            dir.path(),
            "opencode-ok",
            "#!/bin/sh\nprintf 'provider/model-c\\n'\n",
        );
        let cached = list_opencode_models(&state, &config).await;
        assert_eq!(cached[0].id, "provider/model-a");

        // Top-level response shape and field order.
        let env = HashMap::from([("HOME".to_string(), dir.path().display().to_string())]);
        let response = models_response(&state, &config, &env).await;
        assert_eq!(
            serde_json::to_string(&response).unwrap(),
            format!(
                r#"{{"opencode_models":[{{"id":"provider/model-a","label":"provider/model-a"}},{{"id":"provider/model-b","label":"provider/model-b"}}],"claude_models":[],"agy_models":[],"catalogs":{{"opencode":{{"source":"binary","refreshing":false,"available":true,"fetched_at":{},"count":2}},"claude":{{"source":"default","refreshing":false,"available":false,"fetched_at":null,"count":0}},"agy":{{"source":"default","refreshing":false,"available":false,"fetched_at":null,"count":0}}}}}}"#,
                info.opencode.fetched_at.unwrap()
            )
        );

        // Failure with no cache returns defaults and sets a retry backoff.
        let failing = write_script(dir.path(), "opencode-fail", "#!/bin/sh\nexit 1\n");
        let fail_config = test_config(
            dir.path(),
            &[("BELPHEGOR_OPENCODE_BIN", failing.to_str().unwrap())],
        );
        let fail_state = CatalogState::new();
        let fallback = list_opencode_models(&fail_state, &fail_config).await;
        assert!(fallback.is_empty());
        let fail_info = model_catalog_info(&fail_state, &fail_config);
        assert_eq!(fail_info.opencode.source, "default");
        assert_eq!(fail_info.opencode.count, 0);
        // The cold failure clears `refreshing` and sets a retry backoff.
        let deadline = Instant::now() + Duration::from_secs(2);
        while lock(&fail_state.opencode).refreshing && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(!lock(&fail_state.opencode).refreshing);
        assert!(lock(&fail_state.opencode).retry_after > now_secs());
    }

    #[tokio::test]
    async fn missing_opencode_binary_returns_defaults_without_spawning() {
        let dir = tempfile::tempdir().unwrap();
        let config = test_config(dir.path(), &[]);
        let state = CatalogState::new();
        assert!(list_opencode_models(&state, &config).await.is_empty());
        let info = model_catalog_info(&state, &config);
        assert_eq!(info.opencode.source, "default");
        assert!(!info.opencode.available);
        assert!(!info.opencode.refreshing);
        assert_eq!(info.opencode.fetched_at, None);
        assert_eq!(info.opencode.count, 0);
    }

    #[tokio::test]
    async fn cancelled_in_flight_refresh_still_populates_catalog() {
        let dir = tempfile::tempdir().unwrap();
        let started = dir.path().join("started");
        let release = dir.path().join("release");
        let script = write_script(
            dir.path(),
            "opencode-gated",
            &format!(
                "#!/bin/sh\n: > '{}'\nwhile [ ! -e '{}' ]; do sleep 0.01; done\nprintf 'provider/model-a\\n'\n",
                started.display(),
                release.display()
            ),
        );
        let config = test_config(
            dir.path(),
            &[
                ("BELPHEGOR_OPENCODE_BIN", script.to_str().unwrap()),
                ("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "5"),
            ],
        );
        let state = CatalogState::new();

        let timed = tokio::time::timeout(
            Duration::from_millis(50),
            list_opencode_models(&state, &config),
        )
        .await;
        assert!(timed.is_err(), "gated fetch should still be in flight");
        assert!(lock(&state.opencode).refreshing);

        let deadline = Instant::now() + Duration::from_secs(5);
        while !started.exists() && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        assert!(started.exists(), "fake binary did not start");
        assert!(lock(&state.opencode).refreshing);
        std::fs::write(&release, "go").unwrap();

        let deadline = Instant::now() + Duration::from_secs(5);
        while lock(&state.opencode).refreshing && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        assert!(!lock(&state.opencode).refreshing);
        let info = model_catalog_info(&state, &config);
        assert_eq!(info.opencode.source, "binary");
        assert_eq!(info.opencode.count, 1);
        let models = list_opencode_models(&state, &config).await;
        assert_eq!(models[0].id, "provider/model-a");
    }

    #[tokio::test]
    async fn panicking_parser_clears_refreshing_flag() {
        fn panicking_parse(_: &str) -> Vec<OpenCodeModel> {
            panic!("parser panic");
        }
        let dir = tempfile::tempdir().unwrap();
        let script = write_script(
            dir.path(),
            "opencode-panic",
            "#!/bin/sh\nprintf 'provider/model-a\\n'\n",
        );
        let state = CatalogState::new();
        let models = list_binary_models(
            &state.opencode,
            Some(script.to_string_lossy().into_owned()),
            Duration::from_secs(2),
            panicking_parse,
            default_opencode_models,
        )
        .await;
        assert!(models.is_empty());
        let guard = lock(&state.opencode);
        assert!(!guard.refreshing);
        assert!(guard.retry_after > now_secs());
    }

    #[test]
    fn fetch_timeout_kills_the_binary() {
        let dir = tempfile::tempdir().unwrap();
        let script = write_script(dir.path(), "opencode-slow", "#!/bin/sh\nexec sleep 5\n");
        let start = Instant::now();
        let result = fetch_models_sync(script.to_str().unwrap(), Duration::from_millis(50));
        assert!(result.is_none());
        assert!(start.elapsed() < Duration::from_secs(2));
    }

    #[test]
    fn fetch_timeout_kills_background_process_holding_pipes() {
        let dir = tempfile::tempdir().unwrap();
        let script = write_script(
            dir.path(),
            "opencode-bg",
            "#!/bin/sh\nprintf 'provider/model-a\\n'\nsleep 5 &\n",
        );
        let start = Instant::now();
        let result = fetch_models_sync(script.to_str().unwrap(), Duration::from_millis(50));
        assert!(result.is_none());
        assert!(start.elapsed() < Duration::from_secs(2));
    }

    fn write_fake_curl(dir: &Path, payload: &str) -> (PathBuf, PathBuf) {
        let bin = dir.join("bin");
        let log = dir.join("curl.log");
        let fail = dir.join("fail-curl");
        let payload_file = dir.join("claude-payload.json");
        std::fs::create_dir_all(&bin).unwrap();
        std::fs::write(&payload_file, payload).unwrap();
        write_script(
            &bin,
            "curl",
            &format!(
                "#!/bin/sh\nprintf '%s' \"$*\" >> '{}'\nfor a in \"$@\"; do case \"$a\" in @*) h=$(/bin/cat \"${{a#@}}\"); printf ' %s' \"$h\" >> '{}';; esac; done\nprintf '\\n' >> '{}'\nif [ -f '{}' ]; then exit 22; fi\n/bin/cat '{}'\n",
                log.display(),
                log.display(),
                log.display(),
                fail.display(),
                payload_file.display()
            ),
        );
        (bin, log)
    }

    fn claude_env(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs
            .iter()
            .map(|(key, value)| ((*key).to_string(), (*value).to_string()))
            .collect()
    }

    const CLAUDE_PAYLOAD: &str = r#"{"data":[
        {"id":" claude-sonnet-4-5 ","display_name":" Claude Sonnet 4.5 "},
        {"id":"claude-haiku-4-5","display_name":"   "},
        {"id":"claude-opus-4-1"},
        {"id":"   "},
        {"display_name":"missing-id"},
        "not-an-object"
    ]}"#;

    fn claude_sample_models() -> Vec<ClaudeModel> {
        vec![
            ClaudeModel {
                id: "claude-sonnet-4-5".into(),
                label: "Claude Sonnet 4.5".into(),
            },
            ClaudeModel {
                id: "claude-haiku-4-5".into(),
                label: "claude-haiku-4-5".into(),
            },
            ClaudeModel {
                id: "claude-opus-4-1".into(),
                label: "claude-opus-4-1".into(),
            },
        ]
    }

    #[test]
    fn anthropic_auth_precedence_trims_and_formats_headers() {
        let mut env = HashMap::new();
        assert!(resolve_anthropic_auth(&env).is_none());

        env.insert("ANTHROPIC_AUTH_TOKEN".into(), "   ".into());
        env.insert("ANTHROPIC_API_KEY".into(), " sk-key ".into());
        assert_eq!(
            resolve_anthropic_auth(&env).unwrap().header_line(),
            "x-api-key: sk-key"
        );

        env.insert("ANTHROPIC_AUTH_TOKEN".into(), " bearer-a ".into());
        env.insert("CLAUDE_CODE_OAUTH_TOKEN".into(), " code-oauth ".into());
        env.insert("CLAUDE_OAUTH_TOKEN".into(), " plain-oauth ".into());
        assert_eq!(
            resolve_anthropic_auth(&env).unwrap().header_line(),
            "Authorization: Bearer bearer-a"
        );

        env.remove("ANTHROPIC_AUTH_TOKEN");
        assert_eq!(
            resolve_anthropic_auth(&env).unwrap().header_line(),
            "x-api-key: sk-key"
        );

        env.remove("ANTHROPIC_API_KEY");
        assert_eq!(
            resolve_anthropic_auth(&env).unwrap().header_line(),
            "Authorization: Bearer code-oauth"
        );

        env.remove("CLAUDE_CODE_OAUTH_TOKEN");
        assert_eq!(
            resolve_anthropic_auth(&env).unwrap().header_line(),
            "Authorization: Bearer plain-oauth"
        );

        env.insert("CLAUDE_OAUTH_TOKEN".into(), "   ".into());
        assert!(resolve_anthropic_auth(&env).is_none());
    }

    #[test]
    fn anthropic_models_endpoint_defaults_validates_and_joins_v1() {
        let empty = HashMap::new();
        assert_eq!(
            anthropic_models_endpoint(&empty).as_deref(),
            Some("https://api.anthropic.com/v1/models?limit=1000")
        );
        for (base, expected) in [
            (
                " https://anthropic.test/ ",
                Some("https://anthropic.test/v1/models?limit=1000"),
            ),
            (
                "https://anthropic.test/v1/",
                Some("https://anthropic.test/v1/models?limit=1000"),
            ),
            (
                "http://localhost:8080",
                Some("http://localhost:8080/v1/models?limit=1000"),
            ),
            ("ftp://anthropic.test", None),
            ("not-a-url", None),
        ] {
            let env = claude_env(&[("ANTHROPIC_BASE_URL", base)]);
            assert_eq!(
                anthropic_models_endpoint(&env).as_deref(),
                expected,
                "{base}"
            );
        }
    }

    #[test]
    fn claude_parser_reads_ids_labels_and_rejects_empty_or_bad_payloads() {
        let payload: Value = serde_json::from_str(CLAUDE_PAYLOAD).unwrap();
        assert_eq!(parse_claude_models(&payload), Some(claude_sample_models()));

        for bad in [
            serde_json::json!({}),
            serde_json::json!({"data": {}}),
            serde_json::json!({"data": []}),
            serde_json::json!({"data": [{"id": 1}, {}, "text"]}),
            serde_json::json!({"data": [{"id": "   "}]}),
            serde_json::json!([]),
        ] {
            assert_eq!(parse_claude_models(&bad), None, "{bad}");
        }
    }

    #[tokio::test]
    async fn claude_models_fetch_cache_reuse_and_headers() {
        let dir = tempfile::tempdir().unwrap();
        let (bin, log) = write_fake_curl(dir.path(), CLAUDE_PAYLOAD);
        let config = test_config(
            dir.path(),
            &[
                ("PATH", bin.to_str().unwrap()),
                ("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "7"),
            ],
        );
        let env = claude_env(&[
            ("ANTHROPIC_API_KEY", " sk-test "),
            ("ANTHROPIC_BASE_URL", " https://anthropic.test/ "),
        ]);
        let state = CatalogState::new();

        let models = list_claude_models(&state, &config, &env).await;
        assert_eq!(models, claude_sample_models());

        let calls = std::fs::read_to_string(&log).unwrap();
        let line = calls.lines().next().unwrap();
        assert!(
            line.contains(" -- https://anthropic.test/v1/models?limit=1000"),
            "{line}"
        );
        assert!(line.contains("x-api-key: sk-test"), "{line}");
        assert_eq!(line.matches("sk-test").count(), 1, "{line}");
        assert!(line.contains("anthropic-version: 2023-06-01"), "{line}");
        assert!(line.contains("User-Agent: belphegor/1.0"), "{line}");
        assert!(line.contains("--max-time 7"), "{line}");
        assert!(line.contains("--connect-timeout 7"), "{line}");

        let info = model_catalog_info_for_env(&state, &config, &env);
        assert_eq!(info.claude.source, "api");
        assert!(!info.claude.refreshing);
        assert!(info.claude.available);
        assert_eq!(info.claude.count, 3);
        assert!(info.claude.fetched_at.is_some_and(|ts| ts > 0));

        // A second call inside the TTL is served from memory without another curl.
        let again = list_claude_models(&state, &config, &env).await;
        assert_eq!(again, models);
        assert_eq!(std::fs::read_to_string(&log).unwrap().lines().count(), 1);
        let again_info = model_catalog_info_for_env(&state, &config, &env);
        assert_eq!(again_info.claude.source, "api");
        assert_eq!(again_info.claude.fetched_at, info.claude.fetched_at);
        assert_eq!(again_info.claude.count, 3);
    }

    #[tokio::test]
    async fn claude_models_without_credentials_are_empty_and_never_call_curl() {
        let dir = tempfile::tempdir().unwrap();
        let (bin, log) = write_fake_curl(dir.path(), CLAUDE_PAYLOAD);
        let config = test_config(dir.path(), &[("PATH", bin.to_str().unwrap())]);
        let env = HashMap::new();
        let state = CatalogState::new();

        assert!(list_claude_models(&state, &config, &env).await.is_empty());
        assert!(!log.exists());

        let info = model_catalog_info_for_env(&state, &config, &env);
        assert_eq!(info.claude.source, "default");
        assert!(!info.claude.refreshing);
        assert!(!info.claude.available);
        assert_eq!(info.claude.fetched_at, None);
        assert_eq!(info.claude.count, 0);

        // Blank credential values are ignored as well.
        let blank = claude_env(&[("ANTHROPIC_AUTH_TOKEN", "  "), ("ANTHROPIC_API_KEY", "\t")]);
        assert!(list_claude_models(&state, &config, &blank).await.is_empty());
        assert!(!log.exists());
    }

    #[tokio::test]
    async fn claude_models_failed_refresh_keeps_stale_cache_and_backs_off() {
        let dir = tempfile::tempdir().unwrap();
        let (bin, log) = write_fake_curl(dir.path(), "{}");
        std::fs::write(dir.path().join("fail-curl"), "fail").unwrap();
        let config = test_config(dir.path(), &[("PATH", bin.to_str().unwrap())]);
        let env = claude_env(&[("ANTHROPIC_API_KEY", "sk-test")]);
        let state = CatalogState::new();
        let stale = claude_sample_models();
        lock(&state.claude).cache = Some((1.0, stale.clone()));

        let models = list_claude_models(&state, &config, &env).await;
        assert_eq!(models, stale);
        let calls = std::fs::read_to_string(&log).unwrap();
        assert_eq!(calls.lines().count(), 1);

        let info = model_catalog_info_for_env(&state, &config, &env);
        assert_eq!(info.claude.source, "cache");
        assert!(!info.claude.refreshing);
        assert!(info.claude.available);
        assert_eq!(info.claude.fetched_at, Some(1));
        assert_eq!(info.claude.count, 3);
        assert!(lock(&state.claude).retry_after > now_secs());

        // During the failure backoff the stale cache is returned without curl.
        assert_eq!(list_claude_models(&state, &config, &env).await, stale);
        assert_eq!(std::fs::read_to_string(&log).unwrap().lines().count(), 1);
    }

    #[tokio::test]
    async fn claude_models_failed_cold_fetch_is_empty_default_and_backs_off() {
        let dir = tempfile::tempdir().unwrap();
        let (bin, log) = write_fake_curl(dir.path(), CLAUDE_PAYLOAD);
        std::fs::write(dir.path().join("fail-curl"), "fail").unwrap();
        let config = test_config(dir.path(), &[("PATH", bin.to_str().unwrap())]);
        let env = claude_env(&[("ANTHROPIC_AUTH_TOKEN", "tok")]);
        let state = CatalogState::new();

        assert!(list_claude_models(&state, &config, &env).await.is_empty());
        let info = model_catalog_info_for_env(&state, &config, &env);
        assert_eq!(info.claude.source, "default");
        assert!(!info.claude.refreshing);
        assert!(info.claude.available);
        assert_eq!(info.claude.fetched_at, None);
        assert_eq!(info.claude.count, 0);
        assert!(lock(&state.claude).retry_after > now_secs());
        let calls = std::fs::read_to_string(&log).unwrap();
        assert_eq!(calls.lines().count(), 1);

        // A retry inside the failure backoff does not call curl again.
        assert!(list_claude_models(&state, &config, &env).await.is_empty());
        assert_eq!(std::fs::read_to_string(&log).unwrap().lines().count(), 1);
    }

    #[tokio::test]
    async fn claude_models_fetch_creates_missing_state_root_and_cleans_header_file() {
        let dir = tempfile::tempdir().unwrap();
        let (bin, log) = write_fake_curl(dir.path(), CLAUDE_PAYLOAD);
        let state_root = dir.path().join("missing/state");
        assert!(!state_root.exists());
        let config = test_config(
            &state_root,
            &[
                ("PATH", bin.to_str().unwrap()),
                ("HOME", dir.path().to_str().unwrap()),
            ],
        );
        let env = claude_env(&[("ANTHROPIC_API_KEY", "sk-test")]);
        let state = CatalogState::new();

        let models = list_claude_models(&state, &config, &env).await;
        assert_eq!(models, claude_sample_models());
        assert!(state_root.is_dir());
        let calls = std::fs::read_to_string(&log).unwrap();
        assert_eq!(calls.lines().count(), 1);
        assert!(calls.contains("x-api-key: sk-test"), "{calls}");
        assert!(
            std::fs::read_dir(&state_root).unwrap().all(|entry| !entry
                .unwrap()
                .file_name()
                .to_string_lossy()
                .starts_with(".claude-auth-")),
            "temp header file was left behind"
        );

        // The temp header file exists only during the fetch and is mode 0600.
        let handle = write_header_file(&state_root, "x-api-key: sk-test").unwrap();
        use std::os::unix::fs::PermissionsExt;
        let path = handle.0.clone();
        assert_eq!(
            std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        drop(handle);
        assert!(!path.exists());
    }

    #[test]
    fn agy_parser_strips_spinners_parses_labels_and_deduplicates() {
        let raw = "\
\r⠋ Fetching available models...\r⠙ Fetching available models...\rgemini-4-neon-high             Gemini 4 Neon (High)\n\
gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\r\n\
\r⠹ Fetching available models...\r\n\
ERROR: temporary warning\n\
Failed to query endpoint\n\
Available models:\n\
gemini-4-hydrogen-medium       Gemini 4 Hydrogen (Medium)\n\
claude-opus-5-5-high           Claude Opus 5.5 (High)\n\
gemini-4-neon-high             Duplicate Should Be Ignored\n\
provider/model_1.0\n\
InvalidUpperCase               Should Skip\n\
";
        let parsed = parse_agy_models_output(raw);
        assert_eq!(
            parsed,
            vec![
                AgyModel {
                    id: "gemini-4-neon-high".into(),
                    label: "Gemini 4 Neon (High)".into(),
                },
                AgyModel {
                    id: "gemini-4-neon-xhigh".into(),
                    label: "Gemini 4 Neon (XHigh)".into(),
                },
                AgyModel {
                    id: "gemini-4-hydrogen-medium".into(),
                    label: "Gemini 4 Hydrogen (Medium)".into(),
                },
                AgyModel {
                    id: "claude-opus-5-5-high".into(),
                    label: "Claude Opus 5.5 (High)".into(),
                },
                AgyModel {
                    id: "provider/model_1.0".into(),
                    label: "provider/model_1.0".into(),
                },
            ]
        );
    }

    #[test]
    fn agy_binary_resolution_prefers_config_then_path_then_local_bin() {
        let dir = tempfile::tempdir().unwrap();
        let path_dir = dir.path().join("path-bin");
        let home_dir = dir.path().join("home");
        let local_bin_dir = home_dir.join(".local/bin");
        std::fs::create_dir_all(&path_dir).unwrap();
        std::fs::create_dir_all(&local_bin_dir).unwrap();

        let local_agy = write_script(&local_bin_dir, "agy", "#!/bin/sh\nexit 0\n");
        let path_agy = write_script(&path_dir, "agy", "#!/bin/sh\nexit 0\n");
        let env = HashMap::from([("HOME".to_string(), home_dir.display().to_string())]);

        let mut cfg_explicit = test_config(dir.path(), &[("PATH", path_dir.to_str().unwrap())]);
        cfg_explicit.agy_bin = Some(" /custom/agy ".to_string());
        assert_eq!(
            resolve_agy_bin_with_env(&cfg_explicit, Some(&env)).as_deref(),
            Some("/custom/agy")
        );

        let mut cfg_path = test_config(dir.path(), &[("PATH", path_dir.to_str().unwrap())]);
        cfg_path.agy_bin = Some("   ".to_string());
        assert_eq!(
            resolve_agy_bin_with_env(&cfg_path, Some(&env)).as_deref(),
            Some(path_agy.to_str().unwrap())
        );

        let cfg_local = test_config(dir.path(), &[]);
        assert_eq!(
            resolve_agy_bin_with_env(&cfg_local, Some(&env)).as_deref(),
            Some(local_agy.to_str().unwrap())
        );

        // Non-executable ~/.local/bin/agy is ignored.
        let mut perms = std::fs::metadata(&local_agy).unwrap().permissions();
        perms.set_mode(0o644);
        std::fs::set_permissions(&local_agy, perms).unwrap();
        assert_eq!(resolve_agy_bin_with_env(&cfg_local, Some(&env)), None);
        let _ = resolve_agy_bin(&cfg_local);
    }

    #[tokio::test]
    async fn agy_models_use_binary_then_cache_and_fallback_empty_on_failure() {
        let dir = tempfile::tempdir().unwrap();
        let script = write_script(
            dir.path(),
            "agy-ok",
            "#!/bin/sh\nprintf '\\r⠋ Fetching available models...\\rgemini-4-neon-high   Gemini 4 Neon (High)\\n'\n",
        );
        let mut config = test_config(dir.path(), &[]);
        config.agy_bin = Some(script.to_string_lossy().into_owned());
        let env = HashMap::from([("HOME".to_string(), dir.path().display().to_string())]);
        let state = CatalogState::new();

        let models = list_agy_models(&state, &config).await;
        assert_eq!(
            models,
            vec![AgyModel {
                id: "gemini-4-neon-high".into(),
                label: "Gemini 4 Neon (High)".into(),
            }]
        );
        let info = model_catalog_info_for_env(&state, &config, &env);
        assert_eq!(info.agy.source, "binary");
        assert!(info.agy.available);
        assert!(!info.agy.refreshing);
        assert!(info.agy.fetched_at.is_some());
        assert_eq!(info.agy.count, 1);

        // Fresh cache is reused without rerunning the binary.
        write_script(
            dir.path(),
            "agy-ok",
            "#!/bin/sh\nprintf 'gemini-4-neon-xhigh   Gemini 4 Neon (XHigh)\\n'\n",
        );
        let cached = list_agy_models(&state, &config).await;
        assert_eq!(cached[0].id, "gemini-4-neon-high");

        // Top-level models_response includes agy_models and catalogs.agy.
        let response = models_response(&state, &config, &env).await;
        assert_eq!(response.agy_models, models);
        assert_eq!(response.catalogs.agy.source, "binary");
        assert_eq!(response.catalogs.agy.count, 1);

        // Cold failure returns empty and schedules background retry.
        let failing = write_script(dir.path(), "agy-fail", "#!/bin/sh\nexit 1\n");
        let mut fail_config = test_config(dir.path(), &[]);
        fail_config.agy_bin = Some(failing.to_string_lossy().into_owned());
        let fail_state = CatalogState::new();
        assert!(list_agy_models(&fail_state, &fail_config).await.is_empty());
        let fail_info = model_catalog_info_for_env(&fail_state, &fail_config, &env);
        assert_eq!(fail_info.agy.source, "default");
        assert!(fail_info.agy.available);
        assert_eq!(fail_info.agy.count, 0);
        let deadline = Instant::now() + Duration::from_secs(2);
        while lock(&fail_state.agy).refreshing && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(!lock(&fail_state.agy).refreshing);
        assert!(lock(&fail_state.agy).retry_after > now_secs());

        // Stale cache is preserved on failed refresh.
        lock(&fail_state.agy).cache = Some((1.0, models.clone()));
        lock(&fail_state.agy).retry_after = 0.0;
        assert_eq!(list_agy_models(&fail_state, &fail_config).await, models);
        let stale_info = model_catalog_info_for_env(&fail_state, &fail_config, &env);
        assert_eq!(stale_info.agy.source, "cache");
        assert_eq!(stale_info.agy.count, 1);
    }

    #[tokio::test]
    async fn missing_agy_binary_returns_empty_without_spawning() {
        let dir = tempfile::tempdir().unwrap();
        let config = test_config(dir.path(), &[]);
        let env = HashMap::from([("HOME".to_string(), dir.path().display().to_string())]);
        let state = CatalogState::new();
        assert!(
            list_agy_models_for_env(&state, &config, Some(&env))
                .await
                .is_empty()
        );
        let info = model_catalog_info_for_env(&state, &config, &env);
        assert_eq!(info.agy.source, "default");
        assert!(!info.agy.available);
        assert!(!info.agy.refreshing);
        assert_eq!(info.agy.fetched_at, None);
        assert_eq!(info.agy.count, 0);
    }
}
