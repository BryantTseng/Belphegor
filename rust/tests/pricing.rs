//! Pricing fetch/cache and opencode catalog parity tests.

use std::collections::HashMap;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant};

use axum::Router;
use axum::body::Body;
use axum::http::{Method, Request, StatusCode, header};
use serde_json::Value;
use tower::ServiceExt;

use belphegord::api::{AppState, router};
use belphegord::catalog::{
    CatalogState, list_opencode_models, list_pricing_models, load_pricing_for_env,
    model_catalog_info, models_response,
};
use belphegord::config::{Config, DEFAULT_PRICING_URL};
use belphegord::providers::common::{ModelUsage, estimate_model_cost_usd};
use belphegord::settings::Settings;

const PAYLOAD: &str = include_str!("fixtures/pricing_parity.json");

/// `catalog::PRICING_MEM_CACHE` is process-global; serialize tests that touch
/// the env-keyed pricing path so parallel fetches cannot leak into URL-off or
/// stale-cache assertions.
static PRICING_GLOBAL_LOCK: Mutex<()> = Mutex::new(());

fn write_exe(path: &Path, body: &str) {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).unwrap();
    }
    std::fs::write(path, body).unwrap();
    let mut perms = std::fs::metadata(path).unwrap().permissions();
    perms.set_mode(0o755);
    std::fs::set_permissions(path, perms).unwrap();
}

fn install_fake_curl(dir: &Path, payload: &str) -> (PathBuf, PathBuf) {
    let bin = dir.join("bin");
    let log = dir.join("curl.log");
    let payload_path = dir.join("payload.json");
    std::fs::write(&payload_path, payload).unwrap();
    let script = bin.join("curl");
    write_exe(
        &script,
        &format!(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{}'\nif [ -f '{}' ]; then exit 22; fi\n/bin/cat '{}'\n",
            log.display(),
            dir.join("fail-curl").display(),
            payload_path.display()
        ),
    );
    (bin, log)
}

fn env_for(dir: &Path, extra: &[(&str, &str)]) -> HashMap<String, String> {
    let state = dir.join("state");
    let bin = dir.join("bin");
    let repos = dir.join("repos");
    for path in [&state, &bin, &repos] {
        std::fs::create_dir_all(path).unwrap();
    }
    let mut env = HashMap::from([
        ("HOME".to_string(), dir.display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            dir.join("config.toml").display().to_string(),
        ),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            state.display().to_string(),
        ),
        (
            "BELPHEGOR_REPOS_ROOT".to_string(),
            repos.display().to_string(),
        ),
        (
            "BELPHEGOR_ENV_FILE".to_string(),
            dir.join("env").display().to_string(),
        ),
        ("BELPHEGOR_PRICING_URL".to_string(), "off".to_string()),
        ("PATH".to_string(), bin.display().to_string()),
    ]);
    for (key, value) in extra {
        env.insert((*key).to_string(), (*value).to_string());
    }
    env
}

fn config_for(dir: &Path, env: &HashMap<String, String>) -> Config {
    Config::resolve(env, &dir.join("config.toml"))
}

#[test]
fn live_fetch_writes_atomic_cache_and_reuses_memory_cache() {
    let dir = tempfile::tempdir().unwrap();
    let (bin, log) = install_fake_curl(dir.path(), PAYLOAD);
    let env = env_for(
        dir.path(),
        &[
            ("BELPHEGOR_PRICING_URL", "https://pricing.test/models"),
            ("PATH", bin.to_str().unwrap()),
            ("BELPHEGOR_PRICING_CACHE_TTL", "3600"),
        ],
    );
    let config = config_for(dir.path(), &env);
    let state = CatalogState::new();

    let rows = list_pricing_models(&state, &config, "", 2000);
    let ids: Vec<&str> = rows.iter().map(|row| row.id.as_str()).collect();
    assert_eq!(ids, ["openai/gpt-5"]);
    assert_eq!(rows[0].input_per_m, 1.25);
    assert_eq!(rows[0].output_per_m, 10.0);

    let cache_file = dir.path().join("state/openrouter-pricing-cache.json");
    let bytes = std::fs::read_to_string(&cache_file).unwrap();
    let parsed: Value = serde_json::from_str(&bytes).unwrap();
    assert_eq!(parsed["models"]["openai/gpt-5"][0], 0.00000125);
    assert_eq!(parsed["models"]["openai/gpt-5"][1], 0.00001);
    assert_eq!(parsed["models"]["openai/gpt-5"][2], 0.000000125);
    assert_eq!(parsed["models"]["openai/gpt-5"][3], 0.0);
    assert_eq!(
        parsed["models"]["gpt-5"],
        serde_json::json!([0.00000125, 0.00001, 0.000000125, 0.0])
    );
    assert_eq!(
        parsed["models"]["bare-model"],
        serde_json::json!([0.000003, 0.000015, 0.0, 0.0])
    );
    assert!(parsed["models"].get("openai/skip:batch").is_none());
    assert!(parsed["models"].get("negative/model").is_none());
    assert!(parsed["models"].get("bad/float").is_none());
    // serde_json without `float_roundtrip` can reparse a long f64 1 ULP off, so
    // comparing reparsed Display output against production Debug output is flaky.
    assert!(
        bytes.starts_with(r#"{"fetched_at": "#),
        "unexpected cache prefix: {bytes}"
    );
    assert!(
        bytes.ends_with(
            r#", "models": {"openai/gpt-5": [1.25e-06, 1e-05, 1.25e-07, 0.0], "gpt-5": [1.25e-06, 1e-05, 1.25e-07, 0.0], "bare-model": [3e-06, 1.5e-05, 0.0, 0.0]}}"#
        ),
        "unexpected cache suffix: {bytes}"
    );
    let fetched_at = parsed["fetched_at"].as_f64().unwrap();
    assert!(fetched_at.is_finite() && fetched_at > 1_700_000_000.0);
    assert_eq!(
        std::fs::metadata(&cache_file).unwrap().permissions().mode() & 0o777,
        0o644
    );
    assert!(!cache_file.with_extension("json.tmp").exists());

    let calls = std::fs::read_to_string(&log).unwrap();
    let line = calls.lines().next().unwrap();
    assert!(line.contains("--max-time 15"), "{line}");
    assert!(line.contains("--connect-timeout 15"), "{line}");
    assert!(line.contains("--fail"), "{line}");
    assert!(line.contains("User-Agent: belphegor/1.0"), "{line}");
    assert!(
        line.contains(" -- https://pricing.test/models"),
        "URL must follow --: {line}"
    );
    assert!(line.ends_with("-- https://pricing.test/models"), "{line}");

    // A second request inside the TTL is served from memory without another curl.
    let again = list_pricing_models(&state, &config, "gpt", 2000);
    assert_eq!(again.len(), 1);
    assert_eq!(std::fs::read_to_string(&log).unwrap().lines().count(), 1);
}

#[test]
fn ssl_cert_file_from_toml_and_env_reaches_curl_args() {
    // TOML wins over env and is passed as --cacert.
    let dir = tempfile::tempdir().unwrap();
    let (bin, log) = install_fake_curl(dir.path(), PAYLOAD);
    let config_path = dir.path().join("config.toml");
    std::fs::write(
        &config_path,
        "[runtime]\nssl_cert_file = \"/etc/ssl/toml-ca.pem\"\n",
    )
    .unwrap();
    let env = env_for(
        dir.path(),
        &[
            ("BELPHEGOR_PRICING_URL", "https://pricing.test/models"),
            ("PATH", bin.to_str().unwrap()),
            ("SSL_CERT_FILE", "/etc/ssl/env-ca.pem"),
        ],
    );
    let config = config_for(dir.path(), &env);
    let rows = list_pricing_models(&CatalogState::new(), &config, "", 2000);
    assert_eq!(rows.len(), 1);
    let calls = std::fs::read_to_string(&log).unwrap();
    assert!(
        calls.contains("--cacert /etc/ssl/toml-ca.pem"),
        "TOML cert missing: {calls}"
    );
    assert!(!calls.contains("env-ca.pem"), "{calls}");

    // Env-only SSL_CERT_FILE is still passed when TOML leaves it blank.
    let dir = tempfile::tempdir().unwrap();
    let (bin, log) = install_fake_curl(dir.path(), PAYLOAD);
    let env = env_for(
        dir.path(),
        &[
            ("BELPHEGOR_PRICING_URL", "https://pricing.test/models"),
            ("PATH", bin.to_str().unwrap()),
            ("SSL_CERT_FILE", "/etc/ssl/env-ca.pem"),
        ],
    );
    let config = config_for(dir.path(), &env);
    let rows = list_pricing_models(&CatalogState::new(), &config, "", 2000);
    assert_eq!(rows.len(), 1);
    let calls = std::fs::read_to_string(&log).unwrap();
    assert!(
        calls.contains("--cacert /etc/ssl/env-ca.pem"),
        "env cert missing: {calls}"
    );
}

#[test]
fn runtime_env_propagates_toml_pricing_and_ssl_cert_for_cost_estimation() {
    let _guard = PRICING_GLOBAL_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let usage = ModelUsage {
        model: "openai/gpt-5".to_string(),
        input_tokens: 1_000_000,
        output_tokens: 1_000_000,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        reported_cost_usd: None,
    };

    // TOML `url = "off"` beats a process env URL and must not spawn curl.
    let dir = tempfile::tempdir().unwrap();
    let (bin, log) = install_fake_curl(dir.path(), PAYLOAD);
    let config_path = dir.path().join("config.toml");
    std::fs::write(
        &config_path,
        "[pricing]\nurl = \"off\"\ncache_ttl = 0\n[runtime]\nssl_cert_file = \"/etc/ssl/toml-ca.pem\"\n",
    )
    .unwrap();
    let env = env_for(
        dir.path(),
        &[
            ("BELPHEGOR_PRICING_URL", "https://process.test/models"),
            ("PATH", bin.to_str().unwrap()),
        ],
    );
    let config = Config::resolve(&env, &config_path);
    let runtime =
        belphegord::runtime::Runtime::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    assert_eq!(
        runtime.env.get("BELPHEGOR_PRICING_URL").map(String::as_str),
        Some("off")
    );
    assert_eq!(
        runtime.env.get("SSL_CERT_FILE").map(String::as_str),
        Some("/etc/ssl/toml-ca.pem")
    );
    assert_eq!(
        runtime.env.get("BELPHEGOR_STATE_ROOT").map(String::as_str),
        Some(dir.path().join("state").to_str().unwrap())
    );
    assert!(estimate_model_cost_usd(&usage, &runtime.env).is_none());
    assert!(!log.exists(), "curl must not be invoked when TOML sets off");

    // TOML enabled URL + CA cert override process env and reach cost estimation.
    let dir = tempfile::tempdir().unwrap();
    let (bin, log) = install_fake_curl(dir.path(), PAYLOAD);
    let config_path = dir.path().join("config.toml");
    std::fs::write(
        &config_path,
        "[pricing]\nurl = \"https://pricing.test/models\"\ncache_ttl = 0\n[runtime]\nssl_cert_file = \"/etc/ssl/toml-ca.pem\"\n",
    )
    .unwrap();
    let env = env_for(
        dir.path(),
        &[
            ("BELPHEGOR_PRICING_URL", "off"),
            ("SSL_CERT_FILE", "/etc/ssl/process-ca.pem"),
            ("PATH", bin.to_str().unwrap()),
        ],
    );
    let config = Config::resolve(&env, &config_path);
    let runtime =
        belphegord::runtime::Runtime::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    let cost = estimate_model_cost_usd(&usage, &runtime.env).unwrap();
    assert!((cost - 11.25).abs() < 1e-9, "unexpected cost {cost}");
    let calls = std::fs::read_to_string(&log).unwrap();
    assert!(
        calls.contains("--cacert /etc/ssl/toml-ca.pem"),
        "TOML CA cert missing: {calls}"
    );
    assert!(!calls.contains("process-ca.pem"), "{calls}");
}

#[test]
fn invalid_or_option_like_pricing_urls_do_not_spawn_curl() {
    for url in [
        "-https://evil.test/models",
        "--config",
        "file:///etc/passwd",
        "ftp://pricing.test/models",
        "not-a-url",
    ] {
        let dir = tempfile::tempdir().unwrap();
        let (bin, log) = install_fake_curl(dir.path(), PAYLOAD);
        let env = env_for(
            dir.path(),
            &[
                ("BELPHEGOR_PRICING_URL", url),
                ("PATH", bin.to_str().unwrap()),
            ],
        );
        let config = config_for(dir.path(), &env);
        let rows = list_pricing_models(&CatalogState::new(), &config, "", 2000);
        assert!(rows.is_empty(), "unexpected rows for {url}");
        assert!(!log.exists(), "curl spawned for rejected URL {url}");
    }
}

#[test]
fn fetch_failure_falls_back_to_stale_cache_and_keeps_it() {
    let dir = tempfile::tempdir().unwrap();
    let (bin, log) = install_fake_curl(dir.path(), PAYLOAD);
    std::fs::write(dir.path().join("fail-curl"), "1").unwrap();
    std::fs::create_dir_all(dir.path().join("state")).unwrap();
    let cache_file = dir.path().join("state/openrouter-pricing-cache.json");
    let stale = r#"{"fetched_at": 1, "models": {"stale/model": [0.000001, 0.000002, 0, 0]}}"#;
    std::fs::write(&cache_file, stale).unwrap();
    let env = env_for(
        dir.path(),
        &[
            ("BELPHEGOR_PRICING_URL", "https://pricing.test/models"),
            ("PATH", bin.to_str().unwrap()),
            ("BELPHEGOR_PRICING_CACHE_TTL", "10"),
        ],
    );
    let config = config_for(dir.path(), &env);
    let state = CatalogState::new();
    let rows = list_pricing_models(&state, &config, "", 10);
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].id, "stale/model");
    assert_eq!(std::fs::read_to_string(&cache_file).unwrap(), stale);
    assert_eq!(std::fs::read_to_string(&log).unwrap().lines().count(), 1);
}

#[test]
fn url_off_and_empty_disables_fetch_and_keeps_stale_cache() {
    let _guard = PRICING_GLOBAL_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let dir = tempfile::tempdir().unwrap();
    let (bin, log) = install_fake_curl(dir.path(), PAYLOAD);
    std::fs::create_dir_all(dir.path().join("state")).unwrap();
    let cache_file = dir.path().join("state/openrouter-pricing-cache.json");
    let stale = r#"{"fetched_at": 1, "models": {"stale/model": [0.000001, 0.000002, 0, 0]}}"#;
    std::fs::write(&cache_file, stale).unwrap();
    for url in ["off", "OFF", "none", "disabled"] {
        let env = env_for(
            dir.path(),
            &[
                ("BELPHEGOR_PRICING_URL", url),
                ("PATH", bin.to_str().unwrap()),
            ],
        );
        let config = config_for(dir.path(), &env);
        let rows = list_pricing_models(&CatalogState::new(), &config, "", 10);
        assert_eq!(rows[0].id, "stale/model");
    }
    // The env-level provider loader uses the exact Python blank->default and
    // off->disabled rules: whitespace trims to disabled, off disables.
    let mut env = HashMap::from([
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.path().join("state").display().to_string(),
        ),
        ("BELPHEGOR_PRICING_URL".to_string(), "off".to_string()),
        // TTL 0 bypasses any entry left in the global memory cache by other tests.
        ("BELPHEGOR_PRICING_CACHE_TTL".to_string(), "0".to_string()),
        ("PATH".to_string(), bin.to_str().unwrap().to_string()),
    ]);
    assert_eq!(load_pricing_for_env(&env).len(), 1);
    env.insert("BELPHEGOR_PRICING_URL".to_string(), "   ".to_string());
    assert_eq!(load_pricing_for_env(&env).len(), 1);
    assert!(!log.exists(), "curl must not be invoked when disabled");
    assert_eq!(DEFAULT_PRICING_URL, "https://openrouter.ai/api/v1/models");
}

#[test]
fn model_pricing_overrides_and_cost_estimation_stay_parity() {
    let _guard = PRICING_GLOBAL_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let dir = tempfile::tempdir().unwrap();
    let env = HashMap::from([
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.path().join("state").display().to_string(),
        ),
        ("BELPHEGOR_PRICING_URL".to_string(), "off".to_string()),
        (
            "BELPHEGOR_MODEL_PRICING".to_string(),
            r#"{"gemini-4-hydrogen-medium":[1.5,7.5,0.075,0.5]}"#.to_string(),
        ),
    ]);
    let usage = ModelUsage {
        model: "gemini-4-hydrogen-medium".to_string(),
        input_tokens: 1_000_000,
        output_tokens: 1_000_000,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        reported_cost_usd: None,
    };
    let cost = estimate_model_cost_usd(&usage, &env).unwrap();
    assert!((cost - 9.0).abs() < 1e-9);
}

#[tokio::test]
async fn cold_catalog_failure_reports_refreshing_and_retries_in_background() {
    let dir = tempfile::tempdir().unwrap();
    let counter = dir.path().join("opencode.count");
    let script = dir.path().join("bin/opencode");
    write_exe(
        &script,
        &format!(
            "#!/bin/sh\nif [ -e '{}' ]; then printf 'provider/retry-ok\\n'; else : > '{}'; exit 1; fi\n",
            counter.display(),
            counter.display()
        ),
    );
    let env = env_for(
        dir.path(),
        &[("BELPHEGOR_OPENCODE_BIN", script.to_str().unwrap())],
    );
    let config = config_for(dir.path(), &env);
    let state = CatalogState::new();
    let first = list_opencode_models(&state, &config).await;
    assert_eq!(first[0].id, "opencode-go/deepseek-v4.1-flash");
    // The cold failure keeps the refreshing flag set while the bg retry runs.
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        let info = model_catalog_info(&state, &config);
        if !info.opencode.refreshing && info.opencode.source == "binary" {
            assert_eq!(info.opencode.count, 1);
            break;
        }
        assert!(
            Instant::now() < deadline,
            "background catalog retry did not complete"
        );
        std::thread::sleep(Duration::from_millis(10));
    }
    let map = format!(
        "{{\"fetched_at\": {}, \"models\": {{\"stale/model\": [1e-6, 2e-6, 0.0, 0.0]}}}}",
        1
    );
    let catalog_file = dir.path().join("state/openrouter-pricing-cache.json");
    std::fs::write(&catalog_file, &map).unwrap();
    let state2 = CatalogState::new();
    std::fs::write(
        &catalog_file,
        r#"{"fetched_at": 1, "models": {"stale/model": [0.000001, 0.000002, 0, 0]}}"#,
    )
    .unwrap();
    let response = models_response(&state2, &config, "", 10).await;
    assert_eq!(response.models.len(), 1);
    assert_eq!(response.models[0].id, "stale/model");
}

async fn request_json(app: Router, uri: &str) -> (StatusCode, Value) {
    let request = Request::builder()
        .method(Method::GET)
        .uri(uri)
        .body(Body::empty())
        .unwrap();
    let response = app.oneshot(request).await.unwrap();
    let status = response.status();
    assert_eq!(
        response.headers().get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .unwrap();
    (status, serde_json::from_slice(&bytes).unwrap())
}

fn app_for(dir: &Path, env: HashMap<String, String>) -> Router {
    let config = config_for(dir, &env);
    let active_jobs = Arc::new(Mutex::new(HashMap::new()));
    let runner = belphegord::runner::Runner::new(config.clone(), env.clone(), active_jobs.clone());
    router(AppState {
        config: Arc::new(config),
        settings: Arc::new(RwLock::new(Settings::load(&env))),
        env: Arc::new(Mutex::new(env)),
        active_jobs,
        runner,
        version: Arc::from("1.2.3+test"),
        build_id: Arc::from("build"),
        static_dir: dir.join("static"),
        catalog: Arc::new(CatalogState::new()),
    })
}

#[tokio::test]
async fn status_and_models_routes_share_fetched_pricing_fields() {
    let dir = tempfile::tempdir().unwrap();
    let (bin, log) = install_fake_curl(dir.path(), PAYLOAD);
    let env = env_for(
        dir.path(),
        &[
            ("BELPHEGOR_PRICING_URL", "https://pricing.test/models"),
            ("PATH", bin.to_str().unwrap()),
            ("BELPHEGOR_PRICING_CACHE_TTL", "3600"),
            (
                "BELPHEGOR_OPENCODE_MODEL",
                "openrouter/openai/gpt-5, openrouter/missing",
            ),
        ],
    );
    let app = app_for(dir.path(), env);
    let (status, body) = request_json(app.clone(), "/api/status").await;
    assert_eq!(status, StatusCode::OK);
    let pricing = &body["pricing"];
    assert_eq!(pricing["cached_models_count"], 2);
    assert_eq!(pricing["cache_stale"], false);
    assert!(pricing["cache_fetched_at"].as_i64().unwrap() > 1_700_000_000);
    assert!(pricing["cache_age_sec"].as_i64().unwrap() >= 0);
    let configured = pricing["configured"]["BELPHEGOR_OPENCODE_MODEL"]
        .as_array()
        .unwrap();
    assert_eq!(configured[0]["input_per_m"], 1.25);
    assert_eq!(configured[0]["output_per_m"], 10.0);
    assert_eq!(configured[0]["cache_read_per_m"], 0.125);
    assert!(configured[1]["input_per_m"].is_null());

    let (status, body) = request_json(app, "/api/models").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["models"].as_array().unwrap().len(), 1);
    assert_eq!(body["models"][0]["id"], "openai/gpt-5");
    let catalog = &body["catalogs"]["opencode"];
    assert_eq!(catalog["source"], "default");
    assert_eq!(catalog["available"], false);
    assert_eq!(catalog["refreshing"], false);
    assert_eq!(catalog["fetched_at"], Value::Null);
    assert_eq!(catalog["count"], 2);
    // Status and /api/models share the in-process pricing memory cache.
    assert_eq!(std::fs::read_to_string(&log).unwrap().lines().count(), 1);
}
