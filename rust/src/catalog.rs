//! Pricing cache read and model-catalog discovery for `GET /api/models`.
//!
//! Mirrors `ui_backend/pricing.py:78-99`, `providers/pricing.py:38-160`
//! (cache read only: the network refresh is intentionally not implemented),
//! and `ui_backend/catalog.py:30-174`.

use std::collections::HashMap;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::Command;
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use serde_json::Value;

use crate::config::Config;
use crate::db::py_strip;
use crate::tools::run_with_timeout;

/// `ui_backend/catalog.py::MODEL_CATALOG_TTL`.
const MODEL_CATALOG_TTL: f64 = 3600.0;
/// `ui_backend/catalog.py::MODEL_CATALOG_FAILURE_BACKOFF`.
const MODEL_CATALOG_FAILURE_BACKOFF: f64 = 30.0;

/// One searchable OpenRouter model with per-1M USD rates.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PricingModel {
    pub id: String,
    pub openrouter_id: String,
    pub input_per_m: f64,
    pub output_per_m: f64,
}

/// One `opencode models` entry.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct OpenCodeModel {
    pub id: String,
    pub label: String,
}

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
}

/// `GET /api/models` body (`belphegor/web/server.py:551-558`).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ModelsResponse {
    pub models: Vec<PricingModel>,
    pub opencode_models: Vec<OpenCodeModel>,
    pub catalogs: CatalogsInfo,
}

/// Per-`AppState` cache state (no process-global mutable state).
pub struct CatalogState {
    pricing: Mutex<Option<PricingCache>>,
    opencode: Mutex<OpenCodeState>,
}

impl CatalogState {
    pub fn new() -> Self {
        Self {
            pricing: Mutex::new(None),
            opencode: Mutex::new(OpenCodeState {
                cache: None,
                refreshing: false,
                retry_after: 0.0,
            }),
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

struct OpenCodeState {
    cache: Option<(f64, Vec<OpenCodeModel>)>,
    refreshing: bool,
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
    query: &str,
    limit: usize,
) -> ModelsResponse {
    let models = list_pricing_models(state, config, query, limit);
    let opencode_models = list_opencode_models(state, config).await;
    let catalogs = model_catalog_info(state, config);
    ModelsResponse {
        models,
        opencode_models,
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

/// Cache-only `_load_openrouter_pricing` (`providers/pricing.py:87-159`):
/// in-memory cache first, then the disk cache; never performs HTTP.
fn load_pricing(state: &CatalogState, config: &Config, now: f64) -> HashMap<String, [f64; 4]> {
    let ttl = config.pricing_cache_ttl as f64;
    let mut guard = lock(&state.pricing);
    if let Some(cache) = guard.as_ref()
        && (now - cache.fetched_at) < ttl
    {
        return cache.models.clone();
    }

    let cache_file = config.state_root.join("openrouter-pricing-cache.json");
    let mut stale: Option<HashMap<String, [f64; 4]>> = None;
    if cache_file.is_file() {
        match read_pricing_cache(&cache_file) {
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

    // Network refresh is not implemented; enabled or disabled, serve stale/empty.
    if !pricing_url_enabled(&config.pricing_url) {
        tracing::debug!("pricing URL disabled; serving cached pricing only");
    }
    stale.unwrap_or_default()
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

/// `DEFAULT_OPENCODE_MODELS` (`ui_backend/catalog.py:63-66`).
pub fn default_opencode_models() -> Vec<OpenCodeModel> {
    vec![
        OpenCodeModel {
            id: "opencode-go/deepseek-v4.1-flash".to_string(),
            label: "opencode-go/deepseek-v4.1-flash".to_string(),
        },
        OpenCodeModel {
            id: "opencode/deepseek-v4.1-flash".to_string(),
            label: "opencode/deepseek-v4.1-flash".to_string(),
        },
    ]
}

/// `list_opencode_models` (`ui_backend/catalog.py:97-132`).
pub async fn list_opencode_models(state: &CatalogState, config: &Config) -> Vec<OpenCodeModel> {
    let now = now_secs();
    let (bin, cached) = {
        let mut guard = lock(&state.opencode);
        if let Some((timestamp, models)) = guard.cache.as_ref()
            && (now - *timestamp) < MODEL_CATALOG_TTL
        {
            return models.clone();
        }
        let cached = guard.cache.as_ref().map(|(_, models)| models.clone());
        let Some(bin) = resolve_opencode_bin(config) else {
            return cached.clone().unwrap_or_else(default_opencode_models);
        };
        if guard.refreshing || now < guard.retry_after {
            return cached.clone().unwrap_or_else(default_opencode_models);
        }
        guard.refreshing = true;
        (bin, cached)
    };

    let timeout = Duration::from_secs_f64(config.catalog_timeout);
    let parsed = tokio::task::spawn_blocking(move || fetch_models_sync(&bin, timeout))
        .await
        .ok()
        .flatten();

    let mut guard = lock(&state.opencode);
    if let Some(parsed) = parsed {
        guard.cache = Some((now_secs(), parsed.clone()));
        guard.refreshing = false;
        guard.retry_after = 0.0;
        return parsed;
    }

    // Refresh failed: keep the last-known-good catalog; only fall back to the
    // hardcoded defaults when nothing has ever loaded successfully.
    let finished = now_secs();
    guard.retry_after = finished + MODEL_CATALOG_FAILURE_BACKOFF;
    guard.refreshing = false;
    guard
        .cache
        .as_ref()
        .map(|(_, models)| models.clone())
        .or(cached)
        .unwrap_or_else(default_opencode_models)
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

/// `_fetch_models_sync` (`ui_backend/catalog.py:40-60`): run `<bin> models`
/// with a bounded timeout; return the parsed catalog or `None` on failure.
fn fetch_models_sync(bin: &str, timeout: Duration) -> Option<Vec<OpenCodeModel>> {
    let mut command = Command::new(bin);
    command.arg("models");
    let (status, stdout) = run_with_timeout(command, timeout)?;
    if !status.success() || stdout.is_empty() {
        return None;
    }
    let text = String::from_utf8(stdout).ok()?;
    let parsed = parse_opencode_models(&text);
    if parsed.is_empty() {
        None
    } else {
        Some(parsed)
    }
}

/// `model_catalog_info` (`ui_backend/catalog.py:159-174`): describe catalog
/// provenance without triggering a refresh.
pub fn model_catalog_info(state: &CatalogState, config: &Config) -> CatalogsInfo {
    let now = now_secs();
    let available = resolve_opencode_bin(config).is_some();
    let guard = lock(&state.opencode);
    let opencode = catalog_entry(guard.cache.as_ref(), available, guard.refreshing, now);
    CatalogsInfo { opencode }
}

fn catalog_entry(
    cache: Option<&(f64, Vec<OpenCodeModel>)>,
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
        None => ("default", default_opencode_models().len(), None),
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

    #[test]
    fn catalog_entry_sources_and_defaults() {
        let now = 1000.0;
        let cached = (now - 10.0, default_opencode_models());
        let info = catalog_entry(Some(&cached), true, false, now);
        assert_eq!(info.source, "binary");
        assert_eq!(info.fetched_at, Some(990));
        assert_eq!(info.count, 2);

        let stale = (now - MODEL_CATALOG_TTL, default_opencode_models());
        assert_eq!(
            catalog_entry(Some(&stale), true, false, now).source,
            "cache"
        );

        let empty = catalog_entry(None, false, false, now);
        assert_eq!(empty.source, "default");
        assert_eq!(empty.fetched_at, None);
        assert_eq!(empty.count, 2);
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
        let response = models_response(&state, &config, "nope", 10).await;
        assert_eq!(
            serde_json::to_string(&response).unwrap(),
            format!(
                r#"{{"models":[],"opencode_models":[{{"id":"provider/model-a","label":"provider/model-a"}},{{"id":"provider/model-b","label":"provider/model-b"}}],"catalogs":{{"opencode":{{"source":"binary","refreshing":false,"available":true,"fetched_at":{},"count":2}}}}}}"#,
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
        assert_eq!(fallback, default_opencode_models());
        let fail_info = model_catalog_info(&fail_state, &fail_config);
        assert_eq!(fail_info.opencode.source, "default");
        assert!(!fail_info.opencode.refreshing);
        assert!(lock(&fail_state.opencode).retry_after > now_secs());
    }

    #[tokio::test]
    async fn missing_opencode_binary_returns_defaults_without_spawning() {
        let dir = tempfile::tempdir().unwrap();
        let config = test_config(dir.path(), &[]);
        let state = CatalogState::new();
        assert_eq!(
            list_opencode_models(&state, &config).await,
            default_opencode_models()
        );
        let info = model_catalog_info(&state, &config);
        assert_eq!(info.opencode.source, "default");
        assert!(!info.opencode.available);
        assert!(!info.opencode.refreshing);
        assert_eq!(info.opencode.fetched_at, None);
        assert_eq!(info.opencode.count, 2);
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
}
