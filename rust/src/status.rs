//! `GET /api/status` (`belphegor/web/server.py:508-529`) and the cached
//! pricing overview (`ui_backend/pricing.py:19-82`, `providers/pricing.py`).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use axum::extract::State;
use axum::http::{Method, StatusCode};
use axum::response::{IntoResponse, Response};
use serde::Serialize;
use serde_json::{Map, Value};

use crate::api::{ApiError, AppState, JsonBody};
use crate::config::Config;
use crate::db::py_strip;

/// Equivalent of `runtime.START_TIME` (`runtime.py:33`), process-wide so
/// `AppState` keeps its shape. Initialized by `api::router` and lazily at the
/// first status request.
static START_TIME: OnceLock<Instant> = OnceLock::new();
static SHUTTING_DOWN: AtomicBool = AtomicBool::new(false);

/// Start the uptime clock once per process (called from `api::router`).
pub fn init_start_time() {
    let _ = START_TIME.get_or_init(Instant::now);
}

/// Marks the process as shutting down for `GET /api/status` and the webhook
/// catch-all's `503`. `main.rs::shutdown_signal` sets it before axum drains.
///
/// Known divergence: `POST /api/service` does not set this flag yet, matching
/// the skeleton's maintenance routes, which only return the service message.
pub fn set_shutting_down(value: bool) {
    SHUTTING_DOWN.store(value, Ordering::SeqCst);
}

/// Whether [`set_shutting_down`] has been called (Python `runtime.SHUTDOWN`).
pub fn is_shutting_down() -> bool {
    SHUTTING_DOWN.load(Ordering::SeqCst)
}

fn uptime_sec() -> i64 {
    let start = START_TIME.get_or_init(Instant::now);
    start.elapsed().as_secs().min(i64::MAX as u64) as i64
}

#[derive(Debug, Serialize)]
pub struct StatusResponse {
    pub ok: bool,
    pub board: &'static str,
    pub agent: String,
    pub version: String,
    pub trigger_label: String,
    pub max_concurrent: i64,
    pub run_timeout: i64,
    pub shutting_down: bool,
    pub uptime_sec: i64,
    pub active_jobs: BTreeMap<String, String>,
    pub repos: Vec<String>,
    pub board_url: &'static str,
    pub config_path: String,
    pub env_path: String,
    pub pricing: PricingOverview,
}

#[derive(Debug, Serialize)]
pub struct PricingOverview {
    pub cached_models_count: usize,
    pub cache_age_sec: Option<i64>,
    pub cache_fetched_at: Option<i64>,
    pub cache_stale: bool,
    pub configured: ConfiguredModels,
}

/// `ui_backend/pricing.py::get_pricing_overview`'s `configured` mapping: the
/// six model fields in Python's `model_fields` order.
#[derive(Debug, Serialize)]
pub struct ConfiguredModels {
    #[serde(rename = "BELPHEGOR_OPENCODE_MODEL")]
    pub opencode_model: Vec<ConfiguredModel>,
    #[serde(rename = "BELPHEGOR_WORKER_MODEL")]
    pub worker_model: Vec<ConfiguredModel>,
    #[serde(rename = "BELPHEGOR_REVIEWER_MODEL")]
    pub reviewer_model: Vec<ConfiguredModel>,
    #[serde(rename = "BELPHEGOR_ORCHESTRATOR_MODEL")]
    pub orchestrator_model: Vec<ConfiguredModel>,
    #[serde(rename = "BELPHEGOR_AUDITOR_MODEL")]
    pub auditor_model: Vec<ConfiguredModel>,
    #[serde(rename = "BELPHEGOR_CLAUDE_MODEL")]
    pub claude_model: Vec<ConfiguredModel>,
}

#[derive(Debug, Serialize)]
pub struct ConfiguredModel {
    pub model: String,
    pub input_per_m: Option<f64>,
    pub output_per_m: Option<f64>,
    pub cache_read_per_m: Option<f64>,
}

/// `GET /api/status`: GET only; every other method answers the bare 404 (the
/// same webhook-fallthrough convention as `/api/tasks` and `/api/models`).
pub async fn status_route(State(state): State<AppState>, method: Method) -> Response {
    if method != Method::GET {
        return StatusCode::NOT_FOUND.into_response();
    }
    init_start_time();
    let config = &state.config;

    let mut repos: Vec<String> = match crate::preview_support::discover_repos(config) {
        Ok(found) => found.into_keys().collect(),
        Err(err) => {
            return ApiError::internal(format!("repo discovery failed: {err}")).into_response();
        }
    };
    repos.sort();

    let active_jobs: BTreeMap<String, String> = {
        let active = state
            .active_jobs
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        active
            .iter()
            .map(|(id, kind)| (id.clone(), kind.clone()))
            .collect()
    };

    let pricing = {
        let settings = state
            .settings
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        pricing_overview(config, &settings.editable, now_secs())
    };

    JsonBody(
        StatusCode::OK,
        StatusResponse {
            ok: true,
            board: "builtin",
            agent: config.agent.clone(),
            version: state.version.to_string(),
            trigger_label: config.trigger_label.clone(),
            max_concurrent: config.max_concurrent,
            run_timeout: config.run_timeout,
            shutting_down: is_shutting_down(),
            uptime_sec: uptime_sec(),
            active_jobs,
            repos,
            board_url: "/kanban",
            config_path: config.config_file.display().to_string(),
            env_path: config.env_file.display().to_string(),
            pricing,
        },
    )
    .into_response()
}

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs_f64())
        .unwrap_or(0.0)
}

const MODEL_FIELDS: [&str; 6] = [
    "BELPHEGOR_OPENCODE_MODEL",
    "BELPHEGOR_WORKER_MODEL",
    "BELPHEGOR_REVIEWER_MODEL",
    "BELPHEGOR_ORCHESTRATOR_MODEL",
    "BELPHEGOR_AUDITOR_MODEL",
    "BELPHEGOR_CLAUDE_MODEL",
];

/// `get_pricing_overview(env, settings)` (`ui_backend/pricing.py:19-82`).
///
/// shortcut: pricing is cache-only (no live OpenRouter refresh or cache write),
/// matching the `/api/models` port; upgrade when a refresh task is ported.
fn pricing_overview(config: &Config, settings: &Map<String, Value>, now: f64) -> PricingOverview {
    let cache_file = config.state_root.join("openrouter-pricing-cache.json");
    let table = load_pricing_table(&cache_file);
    let meta = pricing_cache_meta(&cache_file, now);
    let (cache_age_sec, cache_fetched_at) = match meta {
        Some((age, fetched)) => (Some(age), Some(fetched)),
        None => (None, None),
    };
    let cache_stale = match (cache_age_sec, config.pricing_cache_ttl) {
        (Some(age), ttl) => (age as i128) >= (ttl as i128),
        (None, _) => false,
    };

    let items_for = |field: &str| -> Vec<ConfiguredModel> {
        let raw = settings
            .get(field)
            .and_then(Value::as_str)
            .unwrap_or_default();
        parse_model_list(raw)
            .into_iter()
            .map(|model_name| {
                let rates = lookup_model_rates(&model_name, &table);
                match rates {
                    Some(rates) => ConfiguredModel {
                        model: model_name,
                        input_per_m: Some(round_per_million(rates[0])),
                        output_per_m: Some(round_per_million(rates[1])),
                        cache_read_per_m: Some(round_per_million(rates[2])),
                    },
                    None => ConfiguredModel {
                        model: model_name,
                        input_per_m: None,
                        output_per_m: None,
                        cache_read_per_m: None,
                    },
                }
            })
            .collect()
    };

    debug_assert_eq!(MODEL_FIELDS.len(), 6);
    let configured = ConfiguredModels {
        opencode_model: items_for(MODEL_FIELDS[0]),
        worker_model: items_for(MODEL_FIELDS[1]),
        reviewer_model: items_for(MODEL_FIELDS[2]),
        orchestrator_model: items_for(MODEL_FIELDS[3]),
        auditor_model: items_for(MODEL_FIELDS[4]),
        claude_model: items_for(MODEL_FIELDS[5]),
    };

    PricingOverview {
        cached_models_count: count_pricing_models(&table),
        cache_age_sec,
        cache_fetched_at,
        cache_stale,
        configured,
    }
}

/// `providers/__init__.py::parse_model_list` (`parse_model_list:163-172`).
fn parse_model_list(value: &str) -> Vec<String> {
    if value.is_empty() {
        return Vec::new();
    }
    let mut out = Vec::new();
    for part in value.split(',') {
        let model = py_strip(part);
        if !model.is_empty() && !out.iter().any(|existing| existing == model) {
            out.push(model.to_string());
        }
    }
    out
}

fn count_pricing_models(table: &HashMap<String, [f64; 4]>) -> usize {
    let canonical: Vec<&String> = table.keys().filter(|key| key.contains('/')).collect();
    let aliases: HashSet<&str> = canonical
        .iter()
        .filter_map(|key| key.split_once('/').map(|(_, slug)| slug))
        .collect();
    canonical.len()
        + table
            .keys()
            .filter(|key| !key.contains('/') && !aliases.contains(key.as_str()))
            .count()
}

fn lookup_model_rates(model_name: &str, table: &HashMap<String, [f64; 4]>) -> Option<[f64; 4]> {
    if model_name.is_empty() || table.is_empty() {
        return None;
    }
    let m = py_strip(model_name).to_lowercase();
    let mut norm_index: HashMap<String, [f64; 4]> = HashMap::new();
    for (key, value) in table {
        norm_index.insert(key.clone(), *value);
        norm_index.entry(key.replace('.', "-")).or_insert(*value);
    }

    let mut candidates = vec![m.clone()];
    if let Some((_, slug)) = m.split_once('/') {
        candidates.push(slug.to_string());
    }
    let initial = candidates.clone();
    for base in initial {
        let stripped_date = strip_date_suffix(&base);
        let stripped_effort = strip_effort_suffix(&stripped_date);
        for candidate in [stripped_date, stripped_effort] {
            if !candidate.is_empty() && !candidates.contains(&candidate) {
                candidates.push(candidate);
            }
        }
    }

    for candidate in &candidates {
        for variant in [candidate.clone(), candidate.replace('.', "-")] {
            if let Some(rates) = norm_index.get(&variant) {
                return Some(*rates);
            }
        }
    }

    for candidate in &candidates {
        let cn = candidate.replace('.', "-");
        let mut keys: Vec<&String> = norm_index.keys().collect();
        keys.sort_by_key(|key| std::cmp::Reverse(key.len()));
        for key in keys {
            if cn.starts_with(&format!("{key}-")) {
                return norm_index.get(key).copied();
            }
        }
    }
    None
}

/// `_DATE_SUFFIX_RE = re.compile(r"-20\d{6}$")`.
fn strip_date_suffix(text: &str) -> String {
    if text.len() >= 9 {
        let tail = &text.as_bytes()[text.len() - 9..];
        if tail[0] == b'-'
            && tail[1] == b'2'
            && tail[2] == b'0'
            && tail[3..].iter().all(u8::is_ascii_digit)
        {
            return text[..text.len() - 9].to_string();
        }
    }
    text.to_string()
}

/// `_EFFORT_SUFFIX_RE = re.compile(r"-(?:minimal|low|medium|high|max)$")`.
fn strip_effort_suffix(text: &str) -> String {
    for suffix in ["-minimal", "-low", "-medium", "-high", "-max"] {
        if let Some(prefix) = text.strip_suffix(suffix) {
            return prefix.to_string();
        }
    }
    text.to_string()
}

fn round_per_million(rate: f64) -> f64 {
    let scaled = rate * 1_000_000.0;
    if !scaled.is_finite() {
        return scaled;
    }
    // Python's round(x, 4) rounds the exact binary value half-to-even.
    format!("{scaled:.4}").parse::<f64>().unwrap_or(scaled)
}

/// Cache-only `_load_openrouter_pricing` (`providers/pricing.py:87-159`): any
/// parse error drops the whole table to `{}` like Python's broad `except`.
fn load_pricing_table(path: &Path) -> HashMap<String, [f64; 4]> {
    let Ok(text) = std::fs::read_to_string(path) else {
        return HashMap::new();
    };
    let Ok(value) = serde_json::from_str::<Value>(&text) else {
        return HashMap::new();
    };
    let Some(object) = value.as_object() else {
        return HashMap::new();
    };
    if let Some(value) = object.get("fetched_at").filter(|value| !json_falsy(value))
        && py_float(value).is_err()
    {
        return HashMap::new();
    }
    let Some(raw_models) = object.get("models").filter(|value| !json_falsy(value)) else {
        return HashMap::new();
    };
    let Some(models) = raw_models.as_object() else {
        return HashMap::new();
    };
    let mut parsed = HashMap::new();
    for (id, raw) in models {
        let Some(values) = raw.as_array() else {
            continue;
        };
        if values.len() != 4 {
            continue;
        }
        let Ok(input) = py_float(&values[0]) else {
            return HashMap::new();
        };
        let Ok(output) = py_float(&values[1]) else {
            return HashMap::new();
        };
        let Ok(cache_read) = py_float(&values[2]) else {
            return HashMap::new();
        };
        let Ok(cache_write) = py_float(&values[3]) else {
            return HashMap::new();
        };
        parsed.insert(id.clone(), [input, output, cache_read, cache_write]);
    }
    parsed
}

/// `get_pricing_overview`'s cache age block (`ui_backend/pricing.py:27-47`).
fn pricing_cache_meta(path: &Path, now: f64) -> Option<(i64, i64)> {
    if !path.is_file() {
        return None;
    }
    let mut fetched_at: Option<f64> = None;
    if let Ok(text) = std::fs::read_to_string(path)
        && let Ok(value) = serde_json::from_str::<Value>(&text)
        && let Some(object) = value.as_object()
    {
        let raw = match object.get("fetched_at") {
            Some(value) if !json_falsy(value) => py_float(value).ok(),
            _ => Some(0.0),
        };
        if let Some(raw) = raw
            && raw > 0.0
        {
            fetched_at = Some(raw);
        }
    }
    if fetched_at.is_none() {
        fetched_at = std::fs::metadata(path)
            .ok()
            .and_then(|meta| meta.modified().ok())
            .and_then(systemtime_secs);
    }
    let fetched_at = fetched_at?;
    let fetched_int = trunc_i64(fetched_at);
    let age = trunc_i64(now - fetched_at).max(0);
    Some((age, fetched_int))
}

fn trunc_i64(value: f64) -> i64 {
    if !value.is_finite() {
        return 0;
    }
    value.trunc() as i64
}

fn systemtime_secs(time: SystemTime) -> Option<f64> {
    match time.duration_since(UNIX_EPOCH) {
        Ok(elapsed) => Some(elapsed.as_secs_f64()),
        Err(before) => Some(-before.duration().as_secs_f64()),
    }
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

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::{Path, PathBuf};

    use std::sync::{Arc, Mutex, RwLock};

    use axum::http::header;

    use crate::catalog::CatalogState;
    use crate::settings::Settings;

    fn state_for(dir: &Path, config_text: &str, extra_env: &[(&str, &str)]) -> (AppState, PathBuf) {
        let config_file = dir.join("config.toml");
        std::fs::write(&config_file, config_text).unwrap();
        let repos_root = dir.join("repos");
        std::fs::create_dir_all(&repos_root).unwrap();
        let state_root = dir.join("state");
        std::fs::create_dir_all(&state_root).unwrap();
        let mut env = HashMap::from([
            ("HOME".to_string(), dir.display().to_string()),
            (
                "BELPHEGOR_CONFIG_FILE".to_string(),
                config_file.display().to_string(),
            ),
            (
                "BELPHEGOR_STATE_ROOT".to_string(),
                state_root.display().to_string(),
            ),
            (
                "BELPHEGOR_REPOS_ROOT".to_string(),
                repos_root.display().to_string(),
            ),
            (
                "BELPHEGOR_ENV_FILE".to_string(),
                dir.join("custom.env").display().to_string(),
            ),
            ("BELPHEGOR_PRICING_URL".to_string(), "off".to_string()),
        ]);
        for (key, value) in extra_env {
            env.insert((*key).to_string(), (*value).to_string());
        }
        let config = Config::resolve(&env, &config_file);
        let settings = Settings::load(&env);
        let active_jobs = Arc::new(Mutex::new(HashMap::new()));
        let runner = crate::runner::Runner::new(config.clone(), env.clone(), active_jobs.clone());
        let state = AppState {
            config: Arc::new(config),
            settings: Arc::new(RwLock::new(settings)),
            env: Arc::new(Mutex::new(env)),
            active_jobs,
            runner,
            version: Arc::from("1.2.3+test"),
            build_id: Arc::from("build"),
            static_dir: PathBuf::new(),
            catalog: Arc::new(CatalogState::new()),
        };
        (state, config_file)
    }

    fn keys_in_order(value: &Value) -> Vec<&str> {
        value
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect()
    }

    async fn response_json(response: Response) -> Value {
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
            .await
            .unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    #[tokio::test]
    async fn status_response_has_full_python_shape_and_key_order() {
        let dir = tempfile::tempdir().unwrap();
        let (mut state, config_file) = state_for(
            dir.path(),
            "[runtime]\nmax_concurrent = 5\nrun_timeout = 120\nagent_provider = \"claude\"\n\n[board]\ntrigger_label = \"triage\"\n",
            &[
                ("BELPHEGOR_PRICING_CACHE_TTL", "9999999999999"),
                (
                    "BELPHEGOR_OPENCODE_MODEL",
                    "openrouter/google/gemini-2.5-flash, openrouter/missing-model",
                ),
                (
                    "BELPHEGOR_REVIEWER_MODEL",
                    "openrouter/anthropic/claude-haiku-5.5",
                ),
            ],
        );
        fake_repo(&dir.path().join("repos/Charlie"));
        fake_repo(&dir.path().join("repos/alpha"));
        fake_repo(&dir.path().join("repos/.hidden"));
        let extra_one = dir.path().join("extra-one");
        std::fs::create_dir_all(&extra_one).unwrap();
        {
            let mut env = state.env.lock().unwrap();
            env.insert(
                "BELPHEGOR_REPOS".to_string(),
                format!("Zeta={}", extra_one.display()),
            );
        }
        // Rebuild settings/config so the extra repo is part of the snapshot.
        {
            let env = state.env.lock().unwrap().clone();
            state.config = Arc::new(Config::resolve(&env, &config_file));
            state.settings = Arc::new(RwLock::new(Settings::load(&env)));
        }
        state.active_jobs.lock().unwrap().extend([
            ("b".to_string(), "run".to_string()),
            ("a".to_string(), "audit".to_string()),
        ]);
        std::fs::write(
            dir.path().join("state/openrouter-pricing-cache.json"),
            r#"{"fetched_at": 1700000000, "models": {
                "google/gemini-2.5-flash": [0.3e-6, 2.5e-6, 0.075e-6, 0.0],
                "gemini-2.5-flash": [0.3e-6, 2.5e-6, 0.075e-6, 0.0],
                "anthropic/claude-haiku-5.5": [0.1e-6, 0.5e-6, 0.0, 0.0],
                "bare-unique": [1e-6, 2e-6, 3e-6, 0.0]
            }}"#,
        )
        .unwrap();

        let response = status_route(State(state.clone()), Method::GET).await;
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            response.headers().get(header::CONTENT_TYPE).unwrap(),
            "application/json; charset=utf-8"
        );
        assert_eq!(
            response.headers().get(header::CACHE_CONTROL).unwrap(),
            "no-store"
        );
        let body = response_json(response).await;
        assert_eq!(
            keys_in_order(&body),
            [
                "ok",
                "board",
                "agent",
                "version",
                "trigger_label",
                "max_concurrent",
                "run_timeout",
                "shutting_down",
                "uptime_sec",
                "active_jobs",
                "repos",
                "board_url",
                "config_path",
                "env_path",
                "pricing"
            ]
        );
        assert_eq!(body["ok"], true);
        assert_eq!(body["board"], "builtin");
        assert_eq!(body["agent"], "claude");
        assert_eq!(body["version"], "1.2.3+test");
        assert_eq!(body["trigger_label"], "triage");
        assert_eq!(body["max_concurrent"], 5);
        assert_eq!(body["run_timeout"], 120);
        assert_eq!(body["shutting_down"], false);
        assert!(body["uptime_sec"].as_i64().unwrap() >= 0);
        assert_eq!(keys_in_order(&body["active_jobs"]), ["a", "b"]);
        assert_eq!(body["active_jobs"]["a"], "audit");
        assert_eq!(body["active_jobs"]["b"], "run");
        assert_eq!(
            body["repos"],
            serde_json::json!(["alpha", "charlie", "zeta"])
        );
        assert_eq!(body["board_url"], "/kanban");
        assert_eq!(body["config_path"], config_file.display().to_string());
        assert_eq!(
            body["env_path"],
            dir.path().join("custom.env").display().to_string()
        );

        let pricing = &body["pricing"];
        assert_eq!(
            keys_in_order(pricing),
            [
                "cached_models_count",
                "cache_age_sec",
                "cache_fetched_at",
                "cache_stale",
                "configured"
            ]
        );
        assert_eq!(pricing["cached_models_count"], 3);
        assert!(pricing["cache_age_sec"].as_i64().unwrap() >= 0);
        assert_eq!(pricing["cache_fetched_at"], 1_700_000_000);
        assert_eq!(pricing["cache_stale"], false);
        let configured = &pricing["configured"];
        assert_eq!(
            keys_in_order(configured),
            [
                "BELPHEGOR_OPENCODE_MODEL",
                "BELPHEGOR_WORKER_MODEL",
                "BELPHEGOR_REVIEWER_MODEL",
                "BELPHEGOR_ORCHESTRATOR_MODEL",
                "BELPHEGOR_AUDITOR_MODEL",
                "BELPHEGOR_CLAUDE_MODEL"
            ]
        );
        let opencode = configured["BELPHEGOR_OPENCODE_MODEL"].as_array().unwrap();
        assert_eq!(opencode.len(), 2);
        assert_eq!(
            keys_in_order(&opencode[0]),
            ["model", "input_per_m", "output_per_m", "cache_read_per_m"]
        );
        assert_eq!(
            opencode[0],
            serde_json::json!({
                "model": "openrouter/google/gemini-2.5-flash",
                "input_per_m": 0.3,
                "output_per_m": 2.5,
                "cache_read_per_m": 0.075
            })
        );
        assert_eq!(
            opencode[1],
            serde_json::json!({
                "model": "openrouter/missing-model",
                "input_per_m": null,
                "output_per_m": null,
                "cache_read_per_m": null
            })
        );
        assert_eq!(configured["BELPHEGOR_WORKER_MODEL"], serde_json::json!([]));
        assert_eq!(
            configured["BELPHEGOR_REVIEWER_MODEL"],
            serde_json::json!([{
                "model": "openrouter/anthropic/claude-haiku-5.5",
                "input_per_m": 0.1,
                "output_per_m": 0.5,
                "cache_read_per_m": 0.0
            }])
        );
        assert_eq!(configured["BELPHEGOR_CLAUDE_MODEL"], serde_json::json!([]));
    }

    fn fake_repo(path: &Path) {
        std::fs::create_dir_all(path.join(".git")).unwrap();
    }

    #[test]
    fn pricing_overview_matches_cache_age_stale_and_corrupt_rules() {
        let dir = tempfile::tempdir().unwrap();
        let absent = dir.path().join("absent.toml");
        let state_root = dir.path().join("state");
        std::fs::create_dir_all(&state_root).unwrap();
        let env = HashMap::from([
            (
                "BELPHEGOR_STATE_ROOT".to_string(),
                state_root.display().to_string(),
            ),
            ("BELPHEGOR_PRICING_CACHE_TTL".to_string(), "100".to_string()),
            ("BELPHEGOR_PRICING_URL".to_string(), "off".to_string()),
        ]);
        let config = Config::resolve(&env, &absent);
        let settings = Map::new();

        let missing = pricing_overview(&config, &settings, 1000.0);
        assert_eq!(missing.cached_models_count, 0);
        assert_eq!(missing.cache_age_sec, None);
        assert_eq!(missing.cache_fetched_at, None);
        assert!(!missing.cache_stale);

        let cache_file = state_root.join("openrouter-pricing-cache.json");
        std::fs::write(
            &cache_file,
            r#"{"fetched_at": 900, "models": {"a/x": [0.1e-6, 0.2e-6, 0.0, 0.0]}}"#,
        )
        .unwrap();
        let stale = pricing_overview(&config, &settings, 1000.0);
        assert_eq!(stale.cache_age_sec, Some(100));
        assert_eq!(stale.cache_fetched_at, Some(900));
        assert!(stale.cache_stale);
        assert_eq!(stale.cached_models_count, 1);

        std::fs::write(&cache_file, "not json").unwrap();
        let corrupt = pricing_overview(&config, &settings, now_secs());
        assert_eq!(corrupt.cached_models_count, 0);
        assert!(corrupt.cache_fetched_at.is_some());
        assert!(corrupt.cache_age_sec.is_some());
    }

    #[test]
    fn model_list_and_lookup_follow_python_aliases_and_suffixes() {
        assert_eq!(parse_model_list(" a, b ,a, , c "), vec!["a", "b", "c"]);
        assert!(parse_model_list("").is_empty());

        let table = HashMap::from([
            (
                "google/gemini-2.5-flash".to_string(),
                [0.3e-6, 2.5e-6, 0.0, 0.0],
            ),
            ("gpt-5".to_string(), [1.0e-6, 2.0e-6, 0.5e-6, 0.0]),
            ("claude-x".to_string(), [3.0e-6, 4.0e-6, 0.0, 0.0]),
        ]);
        assert_eq!(
            lookup_model_rates("openrouter/google/gemini-2.5-flash", &table),
            Some([0.3e-6, 2.5e-6, 0.0, 0.0])
        );
        assert_eq!(
            lookup_model_rates("gpt-5-20260101", &table),
            Some([1.0e-6, 2.0e-6, 0.5e-6, 0.0])
        );
        assert_eq!(
            lookup_model_rates("claude-x-high", &table),
            Some([3.0e-6, 4.0e-6, 0.0, 0.0])
        );
        assert_eq!(lookup_model_rates("missing", &table), None);
    }

    #[tokio::test]
    async fn status_route_is_get_only() {
        let dir = tempfile::tempdir().unwrap();
        let (state, _) = state_for(dir.path(), "# empty\n", &[]);
        let ok = status_route(State(state.clone()), Method::GET).await;
        assert_eq!(ok.status(), StatusCode::OK);
        let _ = axum::body::to_bytes(ok.into_body(), usize::MAX)
            .await
            .unwrap();

        for method in [
            Method::POST,
            Method::PUT,
            Method::PATCH,
            Method::DELETE,
            Method::HEAD,
            Method::OPTIONS,
        ] {
            let response = status_route(State(state.clone()), method.clone()).await;
            assert_eq!(response.status(), StatusCode::NOT_FOUND, "{method}");
            assert!(response.headers().get(header::CONTENT_TYPE).is_none());
            let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
                .await
                .unwrap();
            assert!(bytes.is_empty(), "{method} body");
        }
    }
}
