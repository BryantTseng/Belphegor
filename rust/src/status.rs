//! `GET /api/status` (`belphegor/web/server.py:508-529`).

use std::collections::BTreeMap;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Instant;

use axum::extract::State;
use axum::http::{Method, StatusCode};
use axum::response::{IntoResponse, Response};
use serde::Serialize;

use crate::api::{ApiError, AppState, JsonBody};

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
/// catch-all's `503`. `POST /api/service` and `main.rs::shutdown_signal` set it
/// before draining.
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

    JsonBody(
        StatusCode::OK,
        StatusResponse {
            ok: true,
            board: "builtin",
            agent: state.runner.runtime().live_agent(),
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
        },
    )
    .into_response()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::path::{Path, PathBuf};

    use std::sync::{Arc, Mutex, RwLock};

    use axum::http::header;
    use serde_json::Value;

    use crate::catalog::CatalogState;
    use crate::config::Config;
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
            &[],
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
    }

    fn fake_repo(path: &Path) {
        std::fs::create_dir_all(path.join(".git")).unwrap();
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
