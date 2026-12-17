//! Pricing cache read and model-catalog discovery for `GET /api/models`.
//!
//! Mirrors the former Python `ui_backend/pricing.py:78-99`,
//! `providers/pricing.py:38-160` (cache plus live OpenRouter refresh via `curl`),
//! and `ui_backend/catalog.py:30-174`.

use std::collections::{HashMap, HashSet};
use std::fs::OpenOptions;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::Command;
use std::sync::{Arc, Mutex, MutexGuard, OnceLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use serde_json::Value;

use crate::config::{Config, DEFAULT_PRICING_URL};
use crate::db::py_strip;
use crate::providers::common::{is_truthy, python_json_dumps};
use crate::tools::run_with_timeout;

/// `ui_backend/catalog.py::MODEL_CATALOG_TTL`.
const MODEL_CATALOG_TTL: f64 = 3600.0;
/// `ui_backend/catalog.py::MODEL_CATALOG_FAILURE_BACKOFF`.
const MODEL_CATALOG_FAILURE_BACKOFF: f64 = 30.0;
/// `ui_backend/catalog.py::_refresh_opencode_models_bg` timeout.
const MODEL_CATALOG_BG_TIMEOUT: u64 = 60;
/// `providers/pricing.py::_load_openrouter_pricing` urlopen timeout.
const PRICING_FETCH_TIMEOUT: u64 = 15;
/// Anthropic Models API default base URL.
const DEFAULT_ANTHROPIC_BASE_URL: &str = "https://api.anthropic.com";

/// One searchable OpenRouter model with per-1M USD rates.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PricingModel {
    pub id: String,
    pub openrouter_id: String,
    pub input_per_m: f64,
    pub output_per_m: f64,
}

/// One `opencode models` entry (also the `{id, label}` shape of Claude models).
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

/// `GET /api/models` body (`belphegor/web/server.py:551-558`).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ModelsResponse {
    pub models: Vec<PricingModel>,
    pub opencode_models: Vec<OpenCodeModel>,
    pub claude_models: Vec<ClaudeModel>,
    pub agy_models: Vec<AgyModel>,
    pub catalogs: CatalogsInfo,
}

/// Per-`AppState` cache state (no process-global mutable state).
pub struct CatalogState {
    pricing: Mutex<Option<PricingCache>>,
    opencode: Arc<Mutex<OpenCodeState>>,
    claude: Mutex<ClaudeState>,
    agy: Arc<Mutex<AgyState>>,
}

impl CatalogState {
    pub fn new() -> Self {
        Self {
            pricing: Mutex::new(None),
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

#[derive(Clone)]
struct PricingCache {
    fetched_at: f64,
    models: HashMap<String, [f64; 4]>,
}

struct BinaryCatalogState {
    cache: Option<(f64, Vec<OpenCodeModel>)>,
    refreshing: bool,
    retry_after: f64,
}

type OpenCodeState = BinaryCatalogState;
type AgyState = BinaryCatalogState;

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

/// `BELPHEGOR_PRICING_URL`: `off`/`none`/`disabled` (case-insensitive,
/// trimmed) disables network refresh; the cache is still readable.
pub fn pricing_url_enabled(url: &str) -> bool {
    let raw = url.trim();
    if raw.is_empty() {
        return false;
    }
    !matches!(
        raw.to_ascii_lowercase().as_str(),
        "off" | "none" | "disabled"
    )
}

/// Async `GET /api/models` payload, in Python's field evaluation order.
pub async fn models_response(
    state: &CatalogState,
    config: &Config,
    env: &HashMap<String, String>,
    query: &str,
    limit: usize,
) -> ModelsResponse {
    let models = list_pricing_models(state, config, query, limit);
    let opencode_models = list_opencode_models(state, config).await;
    let claude_models = list_claude_models(state, config, env).await;
    let agy_models = list_agy_models_for_env(state, config, Some(env)).await;
    let catalogs = model_catalog_info_for_env(state, config, env);
    ModelsResponse {
        models,
        opencode_models,
        claude_models,
        agy_models,
        catalogs,
    }
}

/// `list_pricing_models` (`ui_backend/pricing.py:78-99`).
pub fn list_pricing_models(
    state: &CatalogState,
    config: &Config,
    query: &str,
    limit: usize,
) -> Vec<PricingModel> {
    let table = load_pricing(state, config, now_secs());
    let q = py_strip(query).to_lowercase();
    let mut ids: Vec<&String> = table.keys().filter(|id| id.contains('/')).collect();
    ids.sort();
    let mut out = Vec::new();
    for id in ids {
        if !q.is_empty() && !id.contains(&q) {
            continue;
        }
        let rates = table[id];
        out.push(PricingModel {
            id: id.clone(),
            openrouter_id: format!("openrouter/{id}"),
            input_per_m: round_per_million(rates[0]),
            output_per_m: round_per_million(rates[1]),
        });
        if out.len() >= limit {
            break;
        }
    }
    out
}

fn round_per_million(rate: f64) -> f64 {
    let scaled = rate * 1_000_000.0;
    if !scaled.is_finite() {
        return scaled;
    }
    // Python's round(x, 4) rounds the exact binary value half-to-even without a
    // second multiplication, so format directly and parse the 4-decimal text.
    format!("{scaled:.4}").parse::<f64>().unwrap_or(scaled)
}

/// Cache + optional live OpenRouter refresh (`providers/pricing.py:87-159`).
pub(crate) fn load_pricing_rates(
    state: &CatalogState,
    config: &Config,
    now: f64,
) -> HashMap<String, [f64; 4]> {
    let cache_file = config.state_root.join("openrouter-pricing-cache.json");
    load_pricing_core(
        &state.pricing,
        &cache_file,
        &config.pricing_url,
        config.pricing_cache_ttl as f64,
        Some(&config.path_env),
        config.ssl_cert_file.as_deref(),
        now,
    )
}

fn load_pricing(state: &CatalogState, config: &Config, now: f64) -> HashMap<String, [f64; 4]> {
    load_pricing_rates(state, config, now)
}

/// `providers/pricing.py::_load_openrouter_pricing` keyed by an env map.
pub fn load_pricing_for_env(env: &HashMap<String, String>) -> HashMap<String, [f64; 4]> {
    let state_root = env
        .get("BELPHEGOR_STATE_ROOT")
        .filter(|value| !value.is_empty())
        .map(|value| crate::providers::common::expand_tilde(value))
        .unwrap_or_else(|| crate::providers::common::expand_tilde("~/.local/share/belphegor"));
    let raw_url = env
        .get("BELPHEGOR_PRICING_URL")
        .filter(|value| !value.is_empty())
        .map(String::as_str)
        .unwrap_or(DEFAULT_PRICING_URL)
        .trim();
    let url = if matches!(
        raw_url.to_ascii_lowercase().as_str(),
        "off" | "none" | "disabled"
    ) {
        ""
    } else {
        raw_url
    };
    let ttl = env
        .get("BELPHEGOR_PRICING_CACHE_TTL")
        .map(|value| value.trim())
        .and_then(|value| value.parse::<i64>().ok())
        .filter(|value| *value >= 0)
        .map(|value| value as f64)
        .unwrap_or(crate::config::DEFAULT_PRICING_CACHE_TTL as f64);
    let cache = PRICING_MEM_CACHE.get_or_init(|| Mutex::new(None));
    load_pricing_core(
        cache,
        &state_root.join("openrouter-pricing-cache.json"),
        url,
        ttl,
        env.get("PATH").map(String::as_str),
        env.get("SSL_CERT_FILE").map(String::as_str),
        now_secs(),
    )
}

static PRICING_MEM_CACHE: OnceLock<Mutex<Option<PricingCache>>> = OnceLock::new();

#[allow(clippy::too_many_arguments)]
fn load_pricing_core(
    cache_mutex: &Mutex<Option<PricingCache>>,
    cache_file: &Path,
    url: &str,
    ttl: f64,
    path_env: Option<&str>,
    ssl_cert_file: Option<&str>,
    now: f64,
) -> HashMap<String, [f64; 4]> {
    let mut guard = lock(cache_mutex);
    if let Some(cache) = guard.as_ref()
        && (now - cache.fetched_at) < ttl
    {
        return cache.models.clone();
    }

    let mut stale: Option<HashMap<String, [f64; 4]>> = None;
    if cache_file.is_file() {
        match read_pricing_cache(cache_file) {
            Ok((fetched_at, parsed)) => {
                if !parsed.is_empty() {
                    if (now - fetched_at) < ttl {
                        *guard = Some(PricingCache {
                            fetched_at,
                            models: parsed.clone(),
                        });
                        return parsed;
                    }
                    stale = Some(parsed);
                }
            }
            Err(err) => {
                tracing::warn!(path = %cache_file.display(), %err, "could not read pricing cache");
            }
        }
    }

    if !pricing_url_enabled(url) {
        tracing::debug!("pricing URL disabled; serving cached pricing only");
        return stale.unwrap_or_default();
    }

    // shortcut: uses curl when available; upgrade to native TLS client
    let Some(payload) = fetch_pricing_payload(url, path_env, ssl_cert_file) else {
        tracing::warn!(
            "fetching OpenRouter pricing failed ({}); using cached data if available",
            url
        );
        return stale.unwrap_or_default();
    };
    let fresh = match parse_openrouter_payload(&payload) {
        Ok(entries) if !entries.is_empty() => entries,
        Ok(_) => return stale.unwrap_or_default(),
        Err(err) => {
            tracing::warn!(
                "fetching OpenRouter pricing failed ({}); using cached data if available",
                err
            );
            return stale.unwrap_or_default();
        }
    };
    let table: HashMap<String, [f64; 4]> = fresh.iter().cloned().collect();
    if let Err(err) = write_pricing_cache(cache_file, now, &fresh) {
        tracing::warn!(path = %cache_file.display(), %err, "could not write pricing cache");
    }
    *guard = Some(PricingCache {
        fetched_at: now,
        models: table.clone(),
    });
    table
}

fn url_scheme_allowed(url: &str) -> bool {
    let trimmed = url.trim();
    let Some((scheme, rest)) = trimmed.split_once("://") else {
        return false;
    };
    matches!(scheme.to_ascii_lowercase().as_str(), "http" | "https") && !rest.is_empty()
}

fn fetch_pricing_payload(
    url: &str,
    path_env: Option<&str>,
    ssl_cert_file: Option<&str>,
) -> Option<Value> {
    if !url_scheme_allowed(url) {
        return None;
    }
    let mut command = Command::new("curl");
    if let Some(path) = path_env.filter(|path| !path.is_empty()) {
        command.env("PATH", path);
    }
    command.args([
        "--silent",
        "--show-error",
        "--fail",
        "--location",
        "--max-time",
        &PRICING_FETCH_TIMEOUT.to_string(),
        "--connect-timeout",
        &PRICING_FETCH_TIMEOUT.to_string(),
        "--header",
        "User-Agent: belphegor/1.0",
        "--header",
        "Accept: application/json",
    ]);
    if let Some(cert) = ssl_cert_file.filter(|path| !path.trim().is_empty()) {
        command.arg("--cacert").arg(cert);
    }
    command.arg("--").arg(url);
    let (status, stdout) = run_with_timeout(command, Duration::from_secs(PRICING_FETCH_TIMEOUT))?;
    if !status.success() {
        return None;
    }
    serde_json::from_slice(&stdout).ok()
}

fn parse_openrouter_payload(payload: &Value) -> Result<Vec<(String, [f64; 4])>, String> {
    let object = payload
        .as_object()
        .ok_or_else(|| "pricing payload is not an object".to_string())?;
    let data = match object.get("data") {
        Some(value) if is_truthy(value) => value
            .as_array()
            .ok_or_else(|| "pricing payload data is not a list".to_string())?,
        _ => return Ok(Vec::new()),
    };
    let mut entries: Vec<(String, [f64; 4])> = Vec::new();
    let mut index: HashMap<String, usize> = HashMap::new();
    for item in data {
        let model = item
            .as_object()
            .ok_or_else(|| "pricing model is not an object".to_string())?;
        let id = match model.get("id") {
            Some(value) if is_truthy(value) => match value {
                Value::String(text) => text.clone(),
                Value::Number(number) => number.to_string(),
                Value::Bool(_) => "True".to_string(),
                other => python_json_dumps(other),
            },
            _ => String::new(),
        };
        let mid = py_strip(&id).to_lowercase();
        if mid.is_empty() || mid.contains(':') {
            continue;
        }
        let pricing = match model.get("pricing") {
            Some(value) if is_truthy(value) => Some(
                value
                    .as_object()
                    .ok_or_else(|| "pricing is not an object".to_string())?,
            ),
            _ => None,
        };
        let parse_rate = |key: &str| -> Result<f64, ()> {
            match pricing.and_then(|pricing| pricing.get(key)) {
                Some(value) => pricing_float(value),
                None => Ok(0.0),
            }
        };
        let (Ok(r_in), Ok(r_out), Ok(r_cr), Ok(r_cw)) = (
            parse_rate("prompt"),
            parse_rate("completion"),
            parse_rate("input_cache_read"),
            parse_rate("input_cache_write"),
        ) else {
            continue;
        };
        if r_in < 0.0 || r_out < 0.0 {
            continue;
        }
        let rates = [r_in, r_out, r_cr, r_cw];
        upsert_pricing_entry(&mut entries, &mut index, &mid, rates);
        if let Some((_, slug)) = mid.split_once('/')
            && !slug.is_empty()
            && !index.contains_key(slug)
        {
            insert_pricing_entry(&mut entries, &mut index, slug, rates);
        }
    }
    Ok(entries)
}

fn pricing_float(value: &Value) -> Result<f64, ()> {
    if !is_truthy(value) {
        return Ok(0.0);
    }
    match value {
        Value::Number(number) => number.as_f64().ok_or(()),
        Value::String(text) => text.trim().parse::<f64>().map_err(|_| ()),
        Value::Bool(_) => Ok(1.0),
        _ => Err(()),
    }
}

fn upsert_pricing_entry(
    entries: &mut Vec<(String, [f64; 4])>,
    index: &mut HashMap<String, usize>,
    key: &str,
    rates: [f64; 4],
) {
    if let Some(position) = index.get(key) {
        entries[*position].1 = rates;
    } else {
        insert_pricing_entry(entries, index, key, rates);
    }
}

fn insert_pricing_entry(
    entries: &mut Vec<(String, [f64; 4])>,
    index: &mut HashMap<String, usize>,
    key: &str,
    rates: [f64; 4],
) {
    index.insert(key.to_string(), entries.len());
    entries.push((key.to_string(), rates));
}

fn write_pricing_cache(
    cache_file: &Path,
    fetched_at: f64,
    entries: &[(String, [f64; 4])],
) -> Result<(), String> {
    let mut models = serde_json::Map::new();
    for (key, rates) in entries {
        let values = rates
            .iter()
            .map(|rate| {
                serde_json::Number::from_f64(*rate)
                    .map(Value::Number)
                    .unwrap_or(Value::Null)
            })
            .collect();
        models.insert(key.clone(), Value::Array(values));
    }
    let mut root = serde_json::Map::new();
    root.insert("fetched_at".to_string(), json_number(fetched_at));
    root.insert("models".to_string(), Value::Object(models));
    let text = python_json_dumps(&Value::Object(root));
    if let Some(parent) = cache_file.parent() {
        std::fs::create_dir_all(parent).map_err(|err| err.to_string())?;
    }
    let tmp = cache_file.with_extension("json.tmp");
    let write = || -> std::io::Result<()> {
        let mut file = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .open(&tmp)?;
        file.write_all(text.as_bytes())?;
        file.set_permissions(std::fs::Permissions::from_mode(0o644))?;
        std::fs::rename(&tmp, cache_file)
    };
    if let Err(err) = write() {
        let _ = std::fs::remove_file(&tmp);
        return Err(err.to_string());
    }
    Ok(())
}

fn json_number(value: f64) -> Value {
    serde_json::Number::from_f64(value)
        .map(Value::Number)
        .unwrap_or(Value::Null)
}

fn read_pricing_cache(path: &Path) -> Result<(f64, HashMap<String, [f64; 4]>), String> {
    let text = std::fs::read_to_string(path).map_err(|err| err.to_string())?;
    let value: Value = serde_json::from_str(&text).map_err(|err| err.to_string())?;
    let object = value
        .as_object()
        .ok_or_else(|| "pricing cache is not an object".to_string())?;

    let fetched_at = match object.get("fetched_at") {
        Some(value) if !json_falsy(value) => py_float(value)?,
        _ => 0.0,
    };

    let raw_models = match object.get("models") {
        None => return Ok((fetched_at, HashMap::new())),
        Some(value) if json_falsy(value) => return Ok((fetched_at, HashMap::new())),
        Some(Value::Object(map)) => map,
        Some(_) => return Err("models is not an object".to_string()),
    };

    let mut parsed = HashMap::new();
    for (id, raw) in raw_models {
        let Some(values) = raw.as_array() else {
            continue;
        };
        if values.len() != 4 {
            continue;
        }
        let rates = [
            py_float(&values[0])?,
            py_float(&values[1])?,
            py_float(&values[2])?,
            py_float(&values[3])?,
        ];
        parsed.insert(id.clone(), rates);
    }
    Ok((fetched_at, parsed))
}

fn json_falsy(value: &Value) -> bool {
    match value {
        Value::Null => true,
        Value::Bool(flag) => !*flag,
        Value::Number(number) => number.as_f64() == Some(0.0),
        Value::String(text) => text.is_empty(),
        Value::Array(items) => items.is_empty(),
        Value::Object(map) => map.is_empty(),
    }
}

fn py_float(value: &Value) -> Result<f64, String> {
    match value {
        Value::Number(number) => number
            .as_f64()
            .ok_or_else(|| "number is not representable as float".to_string()),
        Value::Bool(flag) => Ok(if *flag { 1.0 } else { 0.0 }),
        Value::String(text) => text.trim().parse::<f64>().map_err(|err| err.to_string()),
        _ => Err("value is not convertible to float".to_string()),
    }
}

/// Empty fallback list when opencode model discovery has not populated the cache.
pub fn default_opencode_models() -> Vec<OpenCodeModel> {
    Vec::new()
}

/// `list_opencode_models` (`ui_backend/catalog.py:97-132`).
pub async fn list_opencode_models(state: &CatalogState, config: &Config) -> Vec<OpenCodeModel> {
    list_binary_models(
        &state.opencode,
        resolve_opencode_bin(config),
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

    let bg_bin = bin.clone();
    let parsed = tokio::task::spawn_blocking(move || fetch_models_sync_with(&bin, timeout, parse))
        .await
        .ok()
        .flatten();

    let mut guard = lock(shared);
    if let Some(parsed) = parsed {
        guard.cache = Some((now_secs(), parsed.clone()));
        guard.refreshing = false;
        guard.retry_after = 0.0;
        return parsed;
    }

    // Refresh failed: keep the last-known-good catalog; only fall back to the
    // defaults when nothing has ever loaded successfully. On a cold failure keep
    // `refreshing` set and retry in the background.
    let finished = now_secs();
    guard.retry_after = finished + MODEL_CATALOG_FAILURE_BACKOFF;
    if let Some((_, models)) = guard.cache.as_ref() {
        let models = models.clone();
        guard.refreshing = false;
        return models;
    }
    drop(guard);
    let shared = Arc::clone(shared);
    std::thread::spawn(move || {
        let parsed = fetch_models_sync_with(
            &bg_bin,
            Duration::from_secs(MODEL_CATALOG_BG_TIMEOUT),
            parse,
        );
        let mut guard = lock(&shared);
        if let Some(parsed) = parsed {
            guard.cache = Some((now_secs(), parsed));
        }
        guard.refreshing = false;
    });
    fallback()
}

fn resolve_opencode_bin(config: &Config) -> Option<String> {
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
    let available = resolve_opencode_bin(config).is_some();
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
        env.entry("BELPHEGOR_PRICING_URL".to_string())
            .or_insert_with(|| "off".to_string());
        Config::resolve(&env, &state_root.join("absent.toml"))
    }

    fn write_cache(state_root: &Path, body: &str) {
        std::fs::write(state_root.join("openrouter-pricing-cache.json"), body).unwrap();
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
    fn round_per_million_matches_python_round_4() {
        assert_eq!(round_per_million(1.66185e-6), 1.6619);
        assert_eq!(round_per_million(0.3e-6), 0.3);
        assert_eq!(round_per_million(2.5e-6), 2.5);
        assert_eq!(round_per_million(0.000000123456), 0.1235);
        assert_eq!(round_per_million(0.00000123456), 1.2346);
        assert_eq!(round_per_million(0.000002), 2.0);
        assert_eq!(round_per_million(1.5e-6), 1.5);
    }

    #[test]
    fn pricing_url_disable_values_are_case_insensitive() {
        assert!(pricing_url_enabled("https://openrouter.ai/api/v1/models"));
        assert!(!pricing_url_enabled(" off "));
        assert!(!pricing_url_enabled("NONE"));
        assert!(!pricing_url_enabled("Disabled"));
        assert!(!pricing_url_enabled(""));
    }

    #[test]
    fn pricing_cache_sorts_filters_limits_and_rounds() {
        let dir = tempfile::tempdir().unwrap();
        write_cache(
            dir.path(),
            r#"{"fetched_at": 1000.0, "models": {
                "openai/gpt-b": [0.000000123456, 0.000002, 0, 0],
                "anthropic/claude-a": [0.000003, 0.000004, 0, 0],
                "bare-model": [0.000001, 0.000001, 0, 0],
                "openai/wrong-len": [0.1, 0.2, 0.3]
            }}"#,
        );
        let config = test_config(dir.path(), &[]);
        let state = CatalogState::new();

        let rows = list_pricing_models(&state, &config, "", 2000);
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].id, "anthropic/claude-a");
        assert_eq!(rows[0].openrouter_id, "openrouter/anthropic/claude-a");
        assert_eq!(rows[0].input_per_m, 3.0);
        assert_eq!(rows[0].output_per_m, 4.0);
        assert_eq!(rows[1].id, "openai/gpt-b");
        assert_eq!(rows[1].input_per_m, 0.1235);
        assert_eq!(rows[1].output_per_m, 2.0);
        assert_eq!(
            serde_json::to_string(&rows[0]).unwrap(),
            r#"{"id":"anthropic/claude-a","openrouter_id":"openrouter/anthropic/claude-a","input_per_m":3.0,"output_per_m":4.0}"#
        );

        let filtered = list_pricing_models(&state, &config, "  GPT ", 2000);
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0].id, "openai/gpt-b");

        let limited = list_pricing_models(&state, &config, "", 1);
        assert_eq!(limited.len(), 1);
        assert_eq!(limited[0].id, "anthropic/claude-a");

        let missing = list_pricing_models(&state, &config, "", 2000);
        assert_eq!(missing.len(), 2);
    }

    #[test]
    fn pricing_cache_bad_entries_and_bad_files_do_not_panic() {
        let dir = tempfile::tempdir().unwrap();
        let config = test_config(dir.path(), &[]);
        let state = CatalogState::new();
        assert!(list_pricing_models(&state, &config, "", 10).is_empty());

        write_cache(dir.path(), "not json");
        assert!(list_pricing_models(&state, &config, "", 10).is_empty());

        // A len-4 non-numeric entry aborts the whole cache like Python's float().
        write_cache(
            dir.path(),
            r#"{"fetched_at": 1, "models": {
                "good/model": [0.000001, 0.000001, 0, 0],
                "bad/model": ["nope", 1, 2, 3]
            }}"#,
        );
        let state = CatalogState::new();
        assert!(list_pricing_models(&state, &config, "", 10).is_empty());
    }

    #[test]
    fn pricing_memory_cache_honors_ttl_and_timestamp_key() {
        let dir = tempfile::tempdir().unwrap();
        let now = now_secs();
        let config = test_config(dir.path(), &[]);
        read_missing(&config);
        write_cache(
            dir.path(),
            &format!(
                r#"{{"fetched_at": {now}, "models": {{"old/model": [0.000001, 0.000001, 0, 0]}}}}"#
            ),
        );
        let state = CatalogState::new();
        let rows = list_pricing_models(&state, &config, "", 10);
        assert_eq!(rows[0].id, "old/model");

        // Memory cache keyed on the fresh fetched_at keeps serving the old table.
        write_cache(
            dir.path(),
            &format!(
                r#"{{"fetched_at": {now}, "models": {{"new/model": [0.000001, 0.000001, 0, 0]}}}}"#
            ),
        );
        let rows = list_pricing_models(&state, &config, "", 10);
        assert_eq!(rows[0].id, "old/model");

        // TTL=0 disables memory-cache reuse, so the reread sees the new file.
        let zero = test_config(dir.path(), &[("BELPHEGOR_PRICING_CACHE_TTL", "0")]);
        let state = CatalogState::new();
        let rows = list_pricing_models(&state, &zero, "", 10);
        assert_eq!(rows[0].id, "new/model");
        write_cache(
            dir.path(),
            &format!(
                r#"{{"fetched_at": {now}, "models": {{"third/model": [0.000001, 0.000001, 0, 0]}}}}"#
            ),
        );
        let rows = list_pricing_models(&state, &zero, "", 10);
        assert_eq!(rows[0].id, "third/model");
    }

    fn read_missing(config: &Config) {
        assert!(config.state_root.is_dir());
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
        let response = models_response(&state, &config, &env, "nope", 10).await;
        assert_eq!(
            serde_json::to_string(&response).unwrap(),
            format!(
                r#"{{"models":[],"opencode_models":[{{"id":"provider/model-a","label":"provider/model-a"}},{{"id":"provider/model-b","label":"provider/model-b"}}],"claude_models":[],"agy_models":[],"catalogs":{{"opencode":{{"source":"binary","refreshing":false,"available":true,"fetched_at":{},"count":2}},"claude":{{"source":"default","refreshing":false,"available":false,"fetched_at":null,"count":0}},"agy":{{"source":"default","refreshing":false,"available":false,"fetched_at":null,"count":0}}}}}}"#,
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
        // The cold failure schedules a background retry (it may finish within
        // the assertion window, either way it must not permanently cache defaults).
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
        let response = models_response(&state, &config, &env, "nope", 10).await;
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
