//! Standalone `/report` page rendering through the real route handler.

use std::collections::HashMap;
use std::sync::{Arc, Mutex, RwLock};

use axum::Router;
use axum::body::Body;
use axum::http::{Request, StatusCode};
use rusqlite::Connection;
use serde_json::json;
use tower::ServiceExt;

use belphegord::api::{AppState, router};
use belphegord::config::{Config, VERSION};
use belphegord::report_store::{save_report, sign_report};
use belphegord::settings::Settings;

const SECRET: &str = "test-secret";

fn app_for(root: &std::path::Path) -> (Router, Config) {
    let state_root = root.join("state");
    let reports_dir = state_root.join("reports");
    std::fs::create_dir_all(&reports_dir).unwrap();
    let db = root.join("board.sqlite3");
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(
        "CREATE TABLE comments (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
            card_id TEXT NOT NULL, body_text TEXT NOT NULL DEFAULT '',
            author_kind TEXT NOT NULL DEFAULT 'bot',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );",
    )
    .unwrap();
    drop(conn);
    let env = HashMap::from([
        ("HOME".to_string(), root.display().to_string()),
        ("BELPHEGOR_BOARD_DB".to_string(), db.display().to_string()),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            state_root.display().to_string(),
        ),
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            root.join("tasks").display().to_string(),
        ),
        (
            "BELPHEGOR_PUBLIC_URL".to_string(),
            "http://localhost:8787".to_string(),
        ),
        ("WEBHOOK_SECRET".to_string(), SECRET.to_string()),
    ]);
    let config = Config::resolve(&env, &root.join("absent.toml"));
    let settings = Settings::load(&env);
    let active_jobs = Arc::new(Mutex::new(HashMap::new()));
    let runner =
        belphegord::runner::Runner::new(config.clone(), env.clone(), Arc::clone(&active_jobs));
    let state = AppState {
        config: Arc::new(config.clone()),
        settings: Arc::new(RwLock::new(settings)),
        env: Arc::new(Mutex::new(env)),
        active_jobs,
        runner,
        version: Arc::from(VERSION.trim()),
        build_id: Arc::from("testbuild"),
        static_dir: root.join("static"),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    };
    (router(state), config)
}

async fn get_report(app: Router, task: &str, comment: &str) -> (StatusCode, String) {
    let sig = sign_report(SECRET, task, comment);
    let req = Request::builder()
        .method("GET")
        .uri(format!("/report?t={task}&c={comment}&s={sig}"))
        .body(Body::empty())
        .unwrap();
    let resp = app.oneshot(req).await.unwrap();
    let status = resp.status();
    let bytes = axum::body::to_bytes(resp.into_body(), 4 * 1024 * 1024)
        .await
        .unwrap();
    (status, String::from_utf8_lossy(&bytes).into_owned())
}

fn insert_comment(root: &std::path::Path, id: &str, body: &str, created_at: &str) {
    let conn = Connection::open(root.join("board.sqlite3")).unwrap();
    conn.execute(
        "INSERT INTO comments (id, card_id, body_text, author_kind, created_at, updated_at) \
         VALUES (?1, 't1', ?2, 'bot', ?3, ?3)",
        rusqlite::params![id, body, created_at],
    )
    .unwrap();
}

#[tokio::test]
async fn standalone_report_renders_pending_access_and_normalized_attachments() {
    let dir = tempfile::tempdir().unwrap();
    let (app, config) = app_for(dir.path());
    insert_comment(dir.path(), "c1", "Report ready.", "2026-01-01T00:00:01Z");
    save_report(
        &belphegord::reports::reports_dir(&config),
        &json!({
            "task_id": "t1",
            "comment_id": "c1",
            "title": "Card one",
            "status": "NEEDS_INPUT",
            "raw_markdown": "Need access.",
            "questions": [],
            "requested_access": ["gh"],
            "access_reason": "Need repo access.",
            "attachments": [
                {"name": "pic.png", "url": "/attachments/1700000000000000015/download/pic.png"}
            ]
        }),
    )
    .unwrap();

    let (status, body) = get_report(app.clone(), "t1", "c1").await;
    assert_eq!(status, StatusCode::OK);
    assert!(body.contains("Access requested"));
    assert!(body.contains("<code>gh</code>"));
    assert!(body.contains("Why: Need repo access."));
    assert!(body.contains("Approve gh"));
    assert!(body.contains(">Deny</button>"));
    assert!(body.contains("/access?t=t1&amp;c=c1&amp;a=approve&amp;i=gh&amp;s="));
    assert!(body.contains("/access?t=t1&amp;c=c1&amp;a=deny&amp;i=gh&amp;s="));
    assert!(body.contains("src=\"/api/kanban/attachment?id=1700000000000000015&amp;inline=1\""));
    assert!(!body.contains("/attachments/"));

    insert_comment(
        dir.path(),
        "c2",
        "Later human follow-up.",
        "2026-01-01T00:00:02Z",
    );
    let conn = Connection::open(dir.path().join("board.sqlite3")).unwrap();
    conn.execute(
        "UPDATE comments SET author_kind = 'human' WHERE id = 'c2'",
        [],
    )
    .unwrap();
    drop(conn);
    let (status, body) = get_report(app, "t1", "c1").await;
    assert_eq!(status, StatusCode::OK);
    assert!(body.contains("already been answered or superseded"));
    assert!(!body.contains("Access requested"));
    assert!(!body.contains("Why: Need repo access."));
}
