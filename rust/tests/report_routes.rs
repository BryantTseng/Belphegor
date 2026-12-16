//! Standalone `/report` page rendering through the real route handler.

use std::collections::HashMap;
use std::sync::{Arc, Mutex, RwLock};

use axum::Router;
use axum::body::Body;
use axum::http::{Request, StatusCode};
use rusqlite::Connection;
use serde_json::{Value, json};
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

async fn get_report_api(app: Router, task: &str, comment: &str) -> (StatusCode, Value) {
    let req = Request::builder()
        .method("GET")
        .uri(format!(
            "/api/kanban/report?card_id={task}&comment_id={comment}"
        ))
        .body(Body::empty())
        .unwrap();
    let resp = app.oneshot(req).await.unwrap();
    let status = resp.status();
    let bytes = axum::body::to_bytes(resp.into_body(), 4 * 1024 * 1024)
        .await
        .unwrap();
    let value = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    (status, value)
}

async fn detail_for_report(payload: Value) -> Value {
    let dir = tempfile::tempdir().unwrap();
    let (app, config) = app_for(dir.path());
    insert_comment(dir.path(), "c1", "Report ready.", "2026-01-01T00:00:01Z");
    let mut report = payload;
    if let Some(map) = report.as_object_mut() {
        map.entry("task_id").or_insert_with(|| json!("t1"));
        map.entry("comment_id").or_insert_with(|| json!("c1"));
        map.entry("title").or_insert_with(|| json!("Card"));
        map.entry("report_format").or_insert_with(|| json!(2));
        map.entry("raw_markdown")
            .or_insert_with(|| json!("## TL;DR\nDone."));
    }
    save_report(&belphegord::reports::reports_dir(&config), &report).unwrap();
    let (status, body) = get_report_api(app, "t1", "c1").await;
    assert_eq!(status, StatusCode::OK);
    body["report"].clone()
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

#[tokio::test]
async fn historical_report_keeps_legacy_detail_and_body() {
    let dir = tempfile::tempdir().unwrap();
    let (app, config) = app_for(dir.path());
    insert_comment(dir.path(), "c1", "Report ready.", "2026-01-01T00:00:01Z");
    let raw = "## TL;DR\nLegacy **summary**.\n\n## Details\nOld detail.";
    save_report(
        &belphegord::reports::reports_dir(&config),
        &json!({
            "task_id": "t1",
            "comment_id": "c1",
            "title": "Legacy",
            "status": "DONE",
            "raw_markdown": raw
        }),
    )
    .unwrap();

    let (status, body) = get_report_api(app, "t1", "c1").await;
    assert_eq!(status, StatusCode::OK);
    let report = &body["report"];
    assert_eq!(report["reader_first"], false);
    assert!(report["glance"].is_null());
    let html = report["body_html"].as_str().unwrap();
    assert_eq!(html, belphegord::markdown::markdown_to_html(raw));
    assert!(!html.contains("kb-report-details"));
}

#[tokio::test]
async fn reader_first_report_exposes_glance_and_collapses_details() {
    let dir = tempfile::tempdir().unwrap();
    let (app, config) = app_for(dir.path());
    insert_comment(dir.path(), "c1", "Report ready.", "2026-01-01T00:00:01Z");
    let raw = "## TL;DR\n**Shipped the fix.** All checks pass.\nNext: Merge PR #12\n\n## Details\nInternal notes.\n\n## Notes\nKeep readable.";
    save_report(
        &belphegord::reports::reports_dir(&config),
        &json!({
            "task_id": "t1",
            "comment_id": "c1",
            "title": "New",
            "status": "DONE",
            "report_format": 2,
            "raw_markdown": raw
        }),
    )
    .unwrap();

    let (status, body) = get_report_api(app, "t1", "c1").await;
    assert_eq!(status, StatusCode::OK);
    let report = &body["report"];
    assert_eq!(report["reader_first"], true);
    assert_eq!(
        report["glance"]["outcome"],
        "Shipped the fix. All checks pass."
    );
    assert_eq!(report["glance"]["next_action"], "Merge PR #12");
    assert!(
        !report["glance"]["outcome"]
            .as_str()
            .unwrap()
            .contains("Next:")
    );
    let html = report["body_html"].as_str().unwrap();
    assert!(html.contains("<h2>Details</h2>"));
    assert!(html.contains("<details class=\"kb-report-details\"><summary>Show details</summary>"));
    let details_pos = html.find("kb-report-details").unwrap();
    let internal_pos = html.find("Internal notes.").unwrap();
    let close_pos = html.find("</details>").unwrap();
    let notes_pos = html.find("<h2>Notes</h2>").unwrap();
    assert!(details_pos < internal_pos && internal_pos < close_pos && close_pos < notes_pos);
}

#[tokio::test]
async fn reader_first_report_derives_next_action_without_explicit_next() {
    let access = detail_for_report(json!({
        "status": "NEEDS_INPUT",
        "raw_markdown": "## TL;DR\nNeed access.",
        "questions": [],
        "requested_access": ["gh", "repo"],
        "access_reason": "Need tools."
    }))
    .await;
    assert_eq!(access["reader_first"], true);
    assert_eq!(access["glance"]["next_action"], "Approve access: gh, repo");

    let questions = detail_for_report(json!({
        "status": "NEEDS_INPUT",
        "raw_markdown": "## TL;DR\nTwo decisions.",
        "questions": [
            {"id": "q1", "prompt": "One", "options": [], "multi": false},
            {"id": "q2", "prompt": "Two", "options": [], "multi": false}
        ]
    }))
    .await;
    assert_eq!(questions["glance"]["next_action"], "Answer 2 questions");

    let followup = detail_for_report(json!({
        "status": "DONE",
        "raw_markdown": "## TL;DR\nShipped.",
        "followups": ["Merge PR #4", "Rotate the key"]
    }))
    .await;
    assert_eq!(followup["glance"]["next_action"], "Merge PR #4 (+1 more)");

    let no_action = detail_for_report(json!({
        "status": "DONE",
        "raw_markdown": "## TL;DR\nShipped.",
        "followups": []
    }))
    .await;
    assert_eq!(no_action["glance"]["next_action"], "No action needed");

    let other = detail_for_report(json!({
        "status": "BLOCKED",
        "raw_markdown": "## TL;DR\nWaiting."
    }))
    .await;
    assert_eq!(other["glance"]["next_action"], "Review the report");
}

#[tokio::test]
async fn standalone_report_shows_glance_only_for_reader_first_reports() {
    let dir = tempfile::tempdir().unwrap();
    let (app, config) = app_for(dir.path());
    insert_comment(dir.path(), "c1", "Legacy report.", "2026-01-01T00:00:01Z");
    insert_comment(dir.path(), "c2", "New report.", "2026-01-01T00:00:02Z");
    let reports_dir = belphegord::reports::reports_dir(&config);
    save_report(
        &reports_dir,
        &json!({
            "task_id": "t1",
            "comment_id": "c1",
            "title": "Legacy",
            "status": "DONE",
            "raw_markdown": "## TL;DR\nLegacy **summary**.\n\n## Details\nLegacy detail."
        }),
    )
    .unwrap();
    save_report(
        &reports_dir,
        &json!({
            "task_id": "t1",
            "comment_id": "c2",
            "title": "New",
            "status": "NEEDS_INPUT",
            "report_format": 2,
            "raw_markdown": "## TL;DR\n**Use <b>bold</b> & \"quotes\".**\nNext: Approve & continue\n\n## Details\nInternal detail."
        }),
    )
    .unwrap();

    let (status, legacy) = get_report(app.clone(), "t1", "c1").await;
    assert_eq!(status, StatusCode::OK);
    assert!(!legacy.contains("class=\"glance\""));
    assert!(!legacy.contains("<details class=\"kb-report-details\""));
    assert!(!legacy.contains("Next action"));
    assert!(legacy.contains("<h2>Details</h2>"));
    assert!(legacy.contains("Legacy detail."));

    let (status, new_page) = get_report(app, "t1", "c2").await;
    assert_eq!(status, StatusCode::OK);
    assert!(new_page.contains("class=\"glance\""));
    assert!(new_page.contains(">Outcome<"));
    assert!(new_page.contains(">Next action<"));
    assert!(new_page.contains("Use bold &amp; &quot;quotes&quot;."));
    assert!(new_page.contains("Approve &amp; continue"));
    assert!(
        new_page.contains("<div class=\"glance-value\">Use bold &amp; &quot;quotes&quot;.</div>")
    );
    assert!(new_page.contains("<div class=\"glance-value\">Approve &amp; continue</div>"));
    assert!(!new_page.contains("<b>bold</b>"));
    assert!(
        new_page.contains("<details class=\"kb-report-details\"><summary>Show details</summary>")
    );
    let glance_pos = new_page.find("class=\"glance\"").unwrap();
    let details_pos = new_page
        .find("<details class=\"kb-report-details\">")
        .unwrap();
    assert!(glance_pos < details_pos);
}
