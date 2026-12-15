//! Phase 4b webhook catch-all contract tests.
//!
//! Python's `do_POST` falls through to the provider's `parse_webhook` for every
//! unmatched path (`belphegor/web/server.py:1314-1345`). The fixture branches
//! drive the injectable [`WebhookParser`] seam; the router tests prove the
//! built-in provider path, GET-only route fallbacks, method gates, and that
//! valid POST routes still win over the catch-all.

#![allow(clippy::await_holding_lock)]

use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant};

use axum::Router;
use axum::body::Body;
use axum::http::{HeaderMap, Method, Request, StatusCode, header};
use serde_json::Value;
use tower::ServiceExt;

use belphegord::api::{AppState, router};
use belphegord::catalog::CatalogState;
use belphegord::config::Config;
use belphegord::runner::Runner;
use belphegord::settings::Settings;
use belphegord::webhook::{self, WebhookComment, WebhookError, WebhookEvent, WebhookParser};

const CASES: &str = include_str!("fixtures/webhook_cases.json");

/// `SHUTTING_DOWN` and the global parser slot are process-wide; serialize the
/// tests in this binary that touch either.
static TEST_LOCK: Mutex<()> = Mutex::new(());

fn lock_tests() -> std::sync::MutexGuard<'static, ()> {
    TEST_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

struct ShutdownReset(bool);

impl Drop for ShutdownReset {
    fn drop(&mut self) {
        belphegord::status::set_shutting_down(self.0);
    }
}

fn set_shutdown(value: bool) -> ShutdownReset {
    let previous = belphegord::status::is_shutting_down();
    belphegord::status::set_shutting_down(value);
    ShutdownReset(previous)
}

struct ParserReset;

impl Drop for ParserReset {
    fn drop(&mut self) {
        webhook::set_webhook_parser(None);
    }
}

fn state_for(dir: &Path) -> AppState {
    let config_file = dir.join("config.toml");
    std::fs::write(&config_file, "# empty\n").unwrap();
    for sub in ["state", "tasks", "repos"] {
        std::fs::create_dir_all(dir.join(sub)).unwrap();
    }
    let env = HashMap::from([
        ("HOME".to_string(), dir.display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            config_file.display().to_string(),
        ),
        (
            "BELPHEGOR_ENV_FILE".to_string(),
            dir.join("env").display().to_string(),
        ),
        (
            "BELPHEGOR_BOARD_DB".to_string(),
            dir.join("board.sqlite3").display().to_string(),
        ),
        (
            "BELPHEGOR_BOARD_ATTACHMENTS".to_string(),
            dir.join("attachments").display().to_string(),
        ),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.join("state").display().to_string(),
        ),
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            dir.join("tasks").display().to_string(),
        ),
        (
            "BELPHEGOR_REPOS_ROOT".to_string(),
            dir.join("repos").display().to_string(),
        ),
        ("BELPHEGOR_PRICING_URL".to_string(), "off".to_string()),
    ]);
    let config = Config::resolve(&env, &config_file);
    let settings = Settings::load(&env);
    let active_jobs = Arc::new(Mutex::new(HashMap::new()));
    let runner = Runner::new(config.clone(), env.clone(), active_jobs.clone());
    AppState {
        config: Arc::new(config),
        settings: Arc::new(RwLock::new(settings)),
        env: Arc::new(Mutex::new(env)),
        active_jobs,
        runner,
        version: Arc::from("1.2.3+test"),
        build_id: Arc::from("build"),
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(CatalogState::new()),
    }
}

/// Replace the runner's dispatch handler with a recorder so enqueues are
/// observable without touching a board database.
fn record_enqueues(state: &AppState) -> Arc<Mutex<Vec<String>>> {
    let seen = Arc::new(Mutex::new(Vec::new()));
    let sink = Arc::clone(&seen);
    state
        .runner
        .runtime()
        .jobs
        .configure(move |task_id| sink.lock().unwrap().push(task_id.to_string()));
    seen
}

fn assert_enqueued(seen: &Arc<Mutex<Vec<String>>>, expected: &[String]) {
    if expected.is_empty() {
        std::thread::sleep(Duration::from_millis(50));
        assert_eq!(*seen.lock().unwrap(), Vec::<String>::new());
        return;
    }
    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        let got = seen.lock().unwrap().clone();
        if got == expected {
            std::thread::sleep(Duration::from_millis(20));
            assert_eq!(*seen.lock().unwrap(), expected);
            return;
        }
        if Instant::now() >= deadline {
            panic!("expected enqueues {expected:?}, got {got:?}");
        }
        std::thread::sleep(Duration::from_millis(5));
    }
}

struct FakeParser {
    kind: String,
    event: Option<WebhookEvent>,
    seen_headers: Arc<Mutex<Option<HashMap<String, String>>>>,
    seen_body: Arc<Mutex<Option<Vec<u8>>>>,
}

impl FakeParser {
    fn from_case(case: &Value) -> Self {
        let kind = case["parse"].as_str().unwrap().to_string();
        let event = if kind == "event" {
            let comment = match case.get("comment") {
                Some(Value::Object(comment)) => Some(WebhookComment {
                    id: comment["id"].as_str().unwrap().to_string(),
                    is_bot: comment["author_kind"].as_str() == Some("bot"),
                }),
                _ => None,
            };
            Some(WebhookEvent {
                event_type: case["event_type"].as_str().unwrap().to_string(),
                task_id: case["task_id"].as_str().unwrap().to_string(),
                comment,
                doer_username: case["doer_username"].as_str().map(str::to_string),
            })
        } else {
            None
        };
        Self {
            kind,
            event,
            seen_headers: Arc::new(Mutex::new(None)),
            seen_body: Arc::new(Mutex::new(None)),
        }
    }
}

impl WebhookParser for FakeParser {
    fn parse_webhook(
        &self,
        headers: &HashMap<String, String>,
        body: &[u8],
    ) -> Result<Option<WebhookEvent>, WebhookError> {
        *self.seen_headers.lock().unwrap() = Some(headers.clone());
        *self.seen_body.lock().unwrap() = Some(body.to_vec());
        match self.kind.as_str() {
            "permission" => Err(WebhookError::PermissionDenied),
            "error" => Err(WebhookError::Other("parse failed".to_string())),
            "none" => Ok(None),
            "event" => Ok(self.event.clone()),
            other => panic!("unknown fixture parse kind: {other}"),
        }
    }
}

fn fixture_cases() -> Vec<Value> {
    let parsed: Value = serde_json::from_str(CASES).unwrap();
    parsed["cases"].as_array().unwrap().clone()
}

async fn send(app: &Router, method: Method, uri: &str) -> (StatusCode, HeaderMap, Vec<u8>) {
    let request = Request::builder()
        .method(method)
        .uri(uri)
        .body(Body::empty())
        .unwrap();
    send_request(app, request).await
}

async fn send_request(app: &Router, request: Request<Body>) -> (StatusCode, HeaderMap, Vec<u8>) {
    let response = app.clone().oneshot(request).await.unwrap();
    let status = response.status();
    let headers = response.headers().clone();
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .unwrap();
    (status, headers, bytes.to_vec())
}

fn post_request(uri: &str, body: &str) -> Request<Body> {
    Request::builder()
        .method(Method::POST)
        .uri(uri)
        .header(header::CONTENT_LENGTH, body.len().to_string())
        .body(Body::from(body.to_string()))
        .unwrap()
}

fn assert_empty_response(status: StatusCode, headers: &HeaderMap, body: &[u8], label: &str) {
    assert!(
        matches!(status.as_u16(), 200 | 401 | 400 | 503),
        "{label}: {status}"
    );
    assert!(
        headers.get(header::CONTENT_TYPE).is_none(),
        "{label}: content-type"
    );
    assert!(body.is_empty(), "{label}: body {body:?}");
}

#[tokio::test]
async fn fixture_branches_match_python_contract() {
    let _lock = lock_tests();
    let _parser_reset = ParserReset;
    for case in fixture_cases() {
        let name = case["name"].as_str().unwrap();
        let dir = tempfile::tempdir().unwrap();
        let state = state_for(dir.path());
        let seen = record_enqueues(&state);
        let parser = FakeParser::from_case(&case);
        let body_text = case["body"].as_str().unwrap();
        let expected_headers = case["headers"].as_object().unwrap();

        let mut builder = Request::builder()
            .method(Method::POST)
            .uri("/webhook")
            .header(header::CONTENT_LENGTH, body_text.len().to_string());
        for (key, value) in expected_headers {
            builder = builder.header(key.as_str(), value.as_str().unwrap());
        }
        let request = builder.body(Body::from(body_text.to_string())).unwrap();

        let _shutdown = set_shutdown(case["shutting_down"].as_bool().unwrap());
        let response = webhook::handle_with(&parser, &state, request).await;
        let status = response.status();
        let headers = response.headers().clone();
        let body = axum::body::to_bytes(response.into_body(), usize::MAX)
            .await
            .unwrap();
        let expected_status = case["status"].as_u64().unwrap() as u16;
        assert_eq!(status.as_u16(), expected_status, "{name}");
        assert_empty_response(status, &headers, &body, name);

        let received_headers = parser.seen_headers.lock().unwrap().clone().unwrap();
        assert!(
            received_headers
                .keys()
                .all(|key| key == &key.to_ascii_lowercase()),
            "{name}: headers must be lowercased: {received_headers:?}"
        );
        for (key, value) in expected_headers {
            assert_eq!(
                received_headers.get(&key.to_ascii_lowercase()),
                Some(&value.as_str().unwrap().to_string()),
                "{name}: header {key}"
            );
        }
        assert_eq!(
            parser.seen_body.lock().unwrap().as_deref(),
            Some(body_text.as_bytes()),
            "{name}: declared body"
        );

        let expected_enqueued: Vec<String> = case["enqueued"]
            .as_array()
            .unwrap()
            .iter()
            .map(|value| value.as_str().unwrap().to_string())
            .collect();
        assert_enqueued(&seen, &expected_enqueued);
    }
}

#[tokio::test]
async fn missing_content_length_reads_an_empty_body() {
    let _lock = lock_tests();
    let dir = tempfile::tempdir().unwrap();
    let state = state_for(dir.path());
    let parser = FakeParser {
        kind: "none".to_string(),
        event: None,
        seen_headers: Arc::new(Mutex::new(None)),
        seen_body: Arc::new(Mutex::new(None)),
    };
    let request = Request::builder()
        .method(Method::POST)
        .uri("/webhook")
        .body(Body::from("ignored-without-content-length"))
        .unwrap();
    let response = webhook::handle_with(&parser, &state, request).await;
    assert_eq!(response.status(), StatusCode::OK);
    assert_eq!(parser.seen_body.lock().unwrap().as_deref(), Some(&b""[..]));
}

#[tokio::test]
async fn router_builtin_provider_answers_unmatched_posts() {
    let _lock = lock_tests();
    let _parser_reset = ParserReset;
    let _shutdown = set_shutdown(false);
    let dir = tempfile::tempdir().unwrap();
    let state = state_for(dir.path());
    let app = router(state);

    const PATHS: &[&str] = &[
        "/webhook",
        "/anything/else",
        "/health",
        "/api/status",
        "/api/tasks",
        "/api/logs",
        "/api/settings/meta",
        "/api/tools",
        "/api/models",
        "/api/prompts/preview",
        "/api/kanban/boards",
        "/api/kanban/board",
        "/api/kanban/card",
        "/api/kanban/activity",
        "/api/kanban/transcript",
        "/api/kanban/transcript/stream",
        "/api/kanban/attachment",
        "/access",
        "/proceed",
        "/setup",
        "/report",
        "/static/console.css",
        "/favicon.ico",
        "/kanban",
        "/",
        "/ui",
        "/api/does-not-exist",
    ];
    for path in PATHS {
        let (status, headers, body) =
            send_request(&app, post_request(path, "{\"event\":\"ignored\"}")).await;
        assert_eq!(status, StatusCode::OK, "POST {path}");
        assert_empty_response(status, &headers, &body, &format!("POST {path}"));
    }

    // Legacy board URLs redirect before the webhook catch-all.
    for path in ["/board", "/board/deep"] {
        let (status, headers, body) = send_request(&app, post_request(path, "{}")).await;
        assert_eq!(status, StatusCode::FOUND, "POST {path}");
        assert_eq!(headers.get(header::LOCATION).unwrap(), "/kanban");
        assert_eq!(headers.get(header::CONTENT_LENGTH).unwrap(), "0");
        assert!(body.is_empty(), "POST {path}");
    }

    // A claimed POST route still reaches its handler, not the webhook.
    let (status, headers, body) = send_request(&app, post_request("/api/kanban/cards", "{}")).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    let body: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(
        body,
        serde_json::json!({"error": "board_id, list_id and title are required"})
    );
}

#[tokio::test]
async fn router_get_and_other_methods_keep_python_gates() {
    let _lock = lock_tests();
    let _parser_reset = ParserReset;
    let _shutdown = set_shutdown(false);
    let dir = tempfile::tempdir().unwrap();
    let state = state_for(dir.path());
    let app = router(state);

    let (status, headers, body) = send(&app, Method::GET, "/health").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    let health: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(health["ok"], true);
    assert_eq!(health["board"], "builtin");

    let (status, headers, body) = send(&app, Method::GET, "/").await;
    assert_eq!(status, StatusCode::FOUND);
    assert_eq!(headers.get(header::LOCATION).unwrap(), "/kanban");
    assert!(body.is_empty());

    let (status, headers, body) = send(&app, Method::GET, "/api/does-not-exist").await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert!(headers.get(header::CONTENT_TYPE).is_none());
    assert!(body.is_empty());

    // Signed routes require a query string (Python `startswith("/access?")`).
    for path in ["/access", "/proceed", "/setup", "/report"] {
        let (status, headers, body) = send(&app, Method::GET, path).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "GET {path}");
        assert!(headers.get(header::CONTENT_TYPE).is_none());
        assert!(body.is_empty());
    }

    const PATHS: &[&str] = &[
        "/health",
        "/api/status",
        "/api/kanban/boards",
        "/api/tasks",
        "/api/kanban/cards",
        "/unknown",
        "/static/console.css",
        "/",
    ];
    for method in [
        Method::HEAD,
        Method::PUT,
        Method::PATCH,
        Method::DELETE,
        Method::OPTIONS,
    ] {
        for path in PATHS {
            let (status, headers, body) = send(&app, method.clone(), path).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{method} {path}");
            assert!(
                headers.get(header::CONTENT_TYPE).is_none(),
                "{method} {path}"
            );
            assert!(body.is_empty(), "{method} {path} body");
        }
    }
}

#[tokio::test]
async fn router_uses_the_registered_parser_seam_and_shutdown_gate() {
    let _lock = lock_tests();
    let _parser_reset = ParserReset;
    let _shutdown = set_shutdown(false);
    let dir = tempfile::tempdir().unwrap();
    let state = state_for(dir.path());
    let seen = record_enqueues(&state);
    let app = router(state);

    let denied = FakeParser {
        kind: "permission".to_string(),
        event: None,
        seen_headers: Arc::new(Mutex::new(None)),
        seen_body: Arc::new(Mutex::new(None)),
    };
    webhook::set_webhook_parser(Some(Arc::new(denied)));
    let (status, headers, body) = send_request(&app, post_request("/webhook", "{}")).await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);
    assert_empty_response(status, &headers, &body, "permission");

    let parser = FakeParser {
        kind: "event".to_string(),
        event: Some(WebhookEvent {
            event_type: "task.updated".to_string(),
            task_id: "card-router".to_string(),
            comment: None,
            doer_username: Some("alice".to_string()),
        }),
        seen_headers: Arc::new(Mutex::new(None)),
        seen_body: Arc::new(Mutex::new(None)),
    };
    webhook::set_webhook_parser(Some(Arc::new(parser)));
    let (status, headers, body) = send_request(&app, post_request("/webhook", "{}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_empty_response(status, &headers, &body, "event");
    assert_enqueued(&seen, &["card-router".to_string()]);
}
