//! HTTP contract tests for the board API.
//!
//! The fixture DB uses the board schema (boards, lists, cards, labels,
//! card_labels, comments, checklists, checklist_items, attachments, card_links,
//! board_meta).

use std::collections::HashMap;
use std::path::Path;
use std::process::Command;
use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::Router;
use axum::body::Body;
use axum::http::{HeaderMap, Method, Request, StatusCode, header};
use rusqlite::Connection;
use serde_json::Value;
use tower::ServiceExt;

use belphegord::api::{AppState, router};
use belphegord::config::{Config, VERSION};
use belphegord::settings::Settings;

const SCHEMA: &str = r#"
CREATE TABLE boards (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE lists (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'active'
        CHECK (type IN ('active', 'closed', 'archive', 'trash')),
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_lists_board ON lists(board_id, position, id);
CREATE TABLE cards (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    list_id TEXT NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_cards_list ON cards(list_id, position, id);
CREATE INDEX idx_cards_board ON cards(board_id, position, id);
CREATE TABLE labels (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '',
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_labels_board_title ON labels(board_id, lower(title));
CREATE INDEX idx_labels_board ON labels(board_id, position, id);
CREATE TABLE card_labels (
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    label_id TEXT NOT NULL REFERENCES labels(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (card_id, label_id)
);
CREATE INDEX idx_card_labels_label ON card_labels(label_id);
CREATE TABLE comments (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    body_text TEXT NOT NULL DEFAULT '',
    body_raw TEXT NOT NULL DEFAULT '',
    author_kind TEXT NOT NULL DEFAULT 'bot' CHECK (author_kind IN ('bot', 'human')),
    author_username TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_comments_card ON comments(card_id, created_at, seq);
CREATE TABLE checklists (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_checklists_card_name ON checklists(card_id, lower(name));
CREATE INDEX idx_checklists_card ON checklists(card_id, position, id);
CREATE TABLE checklist_items (
    id TEXT PRIMARY KEY,
    checklist_id TEXT NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0 CHECK (done IN (0, 1)),
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_checklist_items_list ON checklist_items(checklist_id, position, id);
CREATE TABLE attachments (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'file' CHECK (kind IN ('file', 'link')),
    url TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    storage_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX idx_attachments_card ON attachments(card_id, created_at, id);
CREATE TABLE card_links (
    blocker_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    blocked_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (blocker_id, blocked_id)
);
CREATE INDEX idx_card_links_blocked ON card_links(blocked_id);
CREATE TABLE board_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"#;

const NOW: &str = "2026-01-01T00:00:00Z";

fn seed_db(dir: &Path) -> std::path::PathBuf {
    let path = dir.join("board.sqlite3");
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch(SCHEMA).unwrap();
    conn.execute_batch(&format!(
        r#"
INSERT INTO boards(id, name, position, created_at, updated_at)
    VALUES ('b1', 'General', 0, '{NOW}', '{NOW}');
-- l3 is a retired list hidden from every snapshot.
INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) VALUES
    ('l1', 'b1', 'To-Do', 'active', 1, '{NOW}', '{NOW}'),
    ('l2', 'b1', 'Done', 'closed', 2, '{NOW}', '{NOW}'),
    ('l3', 'b1', 'Auditing', 'active', 3, '{NOW}', '{NOW}');
INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at) VALUES
    ('1797000000000000001', 'b1', 'l1', 'First', '', 1, '{NOW}', '{NOW}'),
    ('1797000000000000002', 'b1', 'l1', 'Second é',
        'Body text

<!-- opencode-session:ses_abc -->', 2, '{NOW}', '{NOW}'),
    ('1797000000000000003', 'b1', 'l2', 'Third', '', 1, '{NOW}', '{NOW}');
INSERT INTO labels(id, board_id, title, color, position, created_at, updated_at)
    VALUES ('1797000000000000010', 'b1', 'ai', '4f7cff', 1, '{NOW}', '{NOW}');
INSERT INTO card_labels(card_id, label_id, created_at)
    VALUES ('1797000000000000002', '1797000000000000010', '{NOW}');
INSERT INTO comments(id, card_id, body_text, body_raw, author_kind, author_username, created_at, updated_at)
    VALUES ('1797000000000000020', '1797000000000000002', 'Hello **there**', '',
        'human', 'btsg', '2026-01-01T00:00:01Z', '2026-01-01T00:00:01Z');
INSERT INTO checklists(id, card_id, name, position, created_at, updated_at)
    VALUES ('1797000000000000030', '1797000000000000002', 'Tasks', 1, '{NOW}', '{NOW}');
INSERT INTO checklist_items(id, checklist_id, text, done, position, created_at, updated_at)
    VALUES ('1797000000000000031', '1797000000000000030', 'one', 1, 1, '{NOW}', '{NOW}');
INSERT INTO attachments(id, card_id, name, kind, url, mime_type, size_bytes, storage_path, created_at)
    VALUES ('1797000000000000040', '1797000000000000002', 'shot.png', 'file', '',
        '', 3, '/nonexistent/shot.png', '{NOW}');
INSERT INTO card_links(blocker_id, blocked_id, created_at)
    VALUES ('1797000000000000001', '1797000000000000002', '{NOW}');
INSERT INTO board_meta(key, value) VALUES ('schema_version', '1'), ('created_at', '{NOW}');
"#
    ))
    .unwrap();
    // Use WAL journal mode.
    let mode: String = conn
        .query_row("PRAGMA journal_mode=WAL", [], |row| row.get(0))
        .unwrap();
    assert_eq!(mode, "wal");
    drop(conn);
    path
}

fn app_for(db: &Path) -> Router {
    app_for_static(db, &belphegord::routes::static_dir())
}

fn app_for_static(db: &Path, static_dir: &Path) -> Router {
    app_with_cap(db, static_dir, 100 * 1024 * 1024)
}

fn app_with_cap(db: &Path, static_dir: &Path, max_attachment_bytes: i64) -> Router {
    let mut config = base_config(db);
    config.max_attachment_bytes = max_attachment_bytes;
    app_with_config(config, static_dir)
}

/// The config a seeded board gets: no task or state tree unless a test sets one.
fn base_config(db: &Path) -> Config {
    let state_root = db.parent().unwrap().join("state");
    Config {
        bind: "127.0.0.1".to_string(),
        port: 8788,
        db_path: db.to_path_buf(),
        attachments_dir: attachments_root(db),
        tasks_root: db.parent().unwrap().join("tasks"),
        prompts_file: state_root.join("prompt-overrides.json"),
        state_root,
        repos_root: db.parent().unwrap().join("repos"),
        public_url: String::new(),
        trigger_label: "ai".to_string(),
        agent: "opencode".to_string(),
        max_attachment_bytes: 100 * 1024 * 1024,
        config_file: db.parent().unwrap().join("config.toml"),
        env_file: db.parent().unwrap().join("env"),
        catalog_timeout: 10.0,
        opencode_bin: None,
        agy_bin: None,
        path_env: String::new(),
        ssl_cert_file: None,
        run_timeout: 3600,
        context_rotate_tokens: 150000,
        max_concurrent: 2,
        extra_repos: Vec::new(),
        sandbox_enabled: true,
        sandbox_extra_paths: Vec::new(),
    }
}

fn app_with_config(config: Config, static_dir: &Path) -> Router {
    // Isolated settings snapshot: the config path lives beside the board and is
    // never created, so no test reads the host's config.toml.
    let dir = config.db_path.parent().unwrap().to_path_buf();
    let env = HashMap::from([
        ("HOME".to_string(), dir.display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            dir.join("config.toml").display().to_string(),
        ),
    ]);
    let settings = Settings::load(&env);
    let active_jobs = Arc::new(std::sync::Mutex::new(HashMap::new()));
    let runner =
        belphegord::runner::Runner::new(config.clone(), env.clone(), Arc::clone(&active_jobs));
    router(AppState {
        config: Arc::new(config),
        settings: Arc::new(std::sync::RwLock::new(settings)),
        env: Arc::new(std::sync::Mutex::new(env)),
        active_jobs,
        runner,
        version: Arc::from(VERSION.trim()),
        build_id: Arc::from("testbuild"),
        static_dir: static_dir.to_path_buf(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    })
}

/// A router whose settings snapshot comes from `config_file` + `env`.
fn settings_app_for(config_file: &Path, env: HashMap<String, String>) -> Router {
    app_with_env_active(config_file, env, HashMap::new())
}

/// A router built from an explicit config path + env snapshot, with a seeded
/// `runtime.active_jobs()` map so the delete refusals can be exercised.
fn app_with_env_active(
    config_file: &Path,
    mut env: HashMap<String, String>,
    active: HashMap<String, String>,
) -> Router {
    env.entry("BELPHEGOR_CONFIG_FILE".to_string())
        .or_insert_with(|| config_file.display().to_string());
    let config = Config::resolve(&env, config_file);
    let active_jobs = Arc::new(std::sync::Mutex::new(active));
    let runner =
        belphegord::runner::Runner::new(config.clone(), env.clone(), Arc::clone(&active_jobs));
    router(AppState {
        config: Arc::new(config),
        settings: Arc::new(std::sync::RwLock::new(Settings::load(&env))),
        env: Arc::new(std::sync::Mutex::new(env)),
        active_jobs,
        runner,
        version: Arc::from(VERSION.trim()),
        build_id: Arc::from("testbuild"),
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    })
}

/// An isolated env for `/api/tools` and `/api/models`: temp config, state,
/// HOME and PATH with an empty bin dir, and pricing refresh disabled.
fn models_env(dir: &Path, pairs: &[(&str, &str)]) -> HashMap<String, String> {
    let state = dir.join("state");
    let bin = dir.join("bin");
    std::fs::create_dir_all(&state).unwrap();
    std::fs::create_dir_all(&bin).unwrap();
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
        ("BELPHEGOR_PRICING_URL".to_string(), "off".to_string()),
        (
            "BELPHEGOR_PRICING_CACHE_TTL".to_string(),
            "1000000000000".to_string(),
        ),
        (
            "BELPHEGOR_MODEL_CATALOG_TIMEOUT".to_string(),
            "5".to_string(),
        ),
        ("PATH".to_string(), bin.display().to_string()),
    ]);
    for (key, value) in pairs {
        env.insert((*key).to_string(), (*value).to_string());
    }
    env
}

/// A router for `/api/tools` and `/api/models` over a temp config/env only.
fn models_app_for(config_file: &Path, env: HashMap<String, String>) -> Router {
    let config = Config::resolve(&env, config_file);
    let active_jobs = Arc::new(std::sync::Mutex::new(HashMap::new()));
    let runner =
        belphegord::runner::Runner::new(config.clone(), env.clone(), Arc::clone(&active_jobs));
    router(AppState {
        config: Arc::new(config),
        settings: Arc::new(std::sync::RwLock::new(Settings::load(&env))),
        env: Arc::new(std::sync::Mutex::new(env)),
        active_jobs,
        runner,
        version: Arc::from(VERSION.trim()),
        build_id: Arc::from("testbuild"),
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    })
}

/// `GET /api/tasks` and `GET /api/logs` roots pointed at their temp trees.
fn app_for_ui(db: &Path, tasks_root: &Path, state_root: &Path) -> Router {
    let mut config = base_config(db);
    config.tasks_root = tasks_root.to_path_buf();
    config.state_root = state_root.to_path_buf();
    app_with_config(config, &belphegord::routes::static_dir())
}

fn attachments_root(db: &Path) -> std::path::PathBuf {
    db.parent().unwrap().join("attachments")
}

/// Status, headers and raw body, so tests can assert the exact response bytes.
async fn send(app: &Router, method: Method, uri: &str) -> (StatusCode, HeaderMap, Vec<u8>) {
    send_request(
        app,
        Request::builder()
            .method(method)
            .uri(uri)
            .body(Body::empty())
            .unwrap(),
    )
    .await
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

/// POST with a JSON body, optionally carrying `Origin` and a `Host` header.
async fn post_json(
    app: &Router,
    uri: &str,
    body: &str,
    origin: Option<&str>,
    host: Option<&str>,
) -> (StatusCode, HeaderMap, Vec<u8>) {
    let mut builder = Request::builder()
        .method(Method::POST)
        .uri(uri)
        .header(header::CONTENT_TYPE, "application/json")
        .header(header::CONTENT_LENGTH, body.len().to_string());
    if let Some(origin) = origin {
        builder = builder.header(header::ORIGIN, origin);
    }
    if let Some(host) = host {
        builder = builder.header(header::HOST, host);
    }
    send_request(app, builder.body(Body::from(body.to_string())).unwrap()).await
}

/// POST a raw body (attachments take bytes, not JSON), optionally carrying
/// `Content-Type`, `Origin` and a `Host` header.
async fn post_raw(
    app: &Router,
    uri: &str,
    body: &[u8],
    content_type: Option<&str>,
    origin: Option<&str>,
    host: Option<&str>,
) -> (StatusCode, HeaderMap, Vec<u8>) {
    let mut builder = Request::builder()
        .method(Method::POST)
        .uri(uri)
        .header(header::CONTENT_LENGTH, body.len().to_string());
    if let Some(value) = content_type {
        builder = builder.header(header::CONTENT_TYPE, value);
    }
    if let Some(value) = origin {
        builder = builder.header(header::ORIGIN, value);
    }
    if let Some(value) = host {
        builder = builder.header(header::HOST, value);
    }
    send_request(app, builder.body(Body::from(body.to_vec())).unwrap()).await
}

async fn get(app: &Router, uri: &str) -> (StatusCode, String) {
    let response = app
        .clone()
        .oneshot(Request::builder().uri(uri).body(Body::empty()).unwrap())
        .await
        .unwrap();
    let status = response.status();
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .unwrap();
    (status, String::from_utf8(bytes.to_vec()).unwrap())
}

async fn get_json(app: &Router, uri: &str) -> (StatusCode, Value) {
    let (status, body) = get(app, uri).await;
    let value = serde_json::from_str(&body)
        .unwrap_or_else(|err| panic!("{uri} returned non-JSON {body:?}: {err}"));
    (status, value)
}

/// Object keys in serialized order (`serde_json` runs with `preserve_order`), so a
/// missing or reordered key fails the key-order assertions.
fn keys_in_order(value: &Value) -> Vec<&str> {
    value
        .as_object()
        .unwrap_or_else(|| panic!("expected a JSON object, got {value:?}"))
        .keys()
        .map(String::as_str)
        .collect()
}

#[tokio::test]
async fn health_reports_the_expected_key_set() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, body) = get_json(&app, "/health").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["ok"], true);
    assert_eq!(body["board"], "builtin");
    assert_eq!(body["agent"], "opencode");
    assert_eq!(body["version"], VERSION.trim());
    let mut keys: Vec<&String> = body.as_object().unwrap().keys().collect();
    keys.sort();
    assert_eq!(keys, ["agent", "board", "ok", "version"]);
}

fn status_app(dir: &Path) -> (Router, std::path::PathBuf, std::path::PathBuf) {
    let config_file = dir.join("config.toml");
    let env_file = dir.join("custom.env");
    let state_root = dir.join("state");
    let repos_root = dir.join("repos");
    let extra_repo = dir.join("elsewhere/beta");
    for path in [
        state_root.clone(),
        repos_root.join("alpha/.git"),
        repos_root.join("charlie/.git"),
        repos_root.join("zeta/.git"),
        repos_root.join(".hidden/.git"),
        repos_root.join("plain"),
        extra_repo.clone(),
    ] {
        std::fs::create_dir_all(path).unwrap();
    }
    std::fs::write(
        &config_file,
        "[runtime]\nmax_concurrent = 4\nrun_timeout = 90\n\
         [board]\ntrigger_label = \"triage\"\n",
    )
    .unwrap();
    let env = HashMap::from([
        ("HOME".to_string(), dir.display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            config_file.display().to_string(),
        ),
        (
            "BELPHEGOR_ENV_FILE".to_string(),
            env_file.display().to_string(),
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
            "BELPHEGOR_REPOS".to_string(),
            format!("beta={}", extra_repo.display()),
        ),
        (
            "BELPHEGOR_OPENCODE_MODEL".to_string(),
            "openrouter/google/gemini-2.5-flash, openrouter/missing".to_string(),
        ),
        (
            "BELPHEGOR_REVIEWER_MODEL".to_string(),
            "openrouter/anthropic/claude-haiku-5.5".to_string(),
        ),
    ]);
    let active = HashMap::from([
        ("b".to_string(), "run".to_string()),
        ("a".to_string(), "audit".to_string()),
    ]);
    let app = app_with_env_active(&config_file, env, active);
    (app, config_file, env_file)
}

static SHUTDOWN_STATUS_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

struct ShutdownFlagReset;

impl Drop for ShutdownFlagReset {
    fn drop(&mut self) {
        belphegord::status::set_shutting_down(false);
    }
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn status_route_matches_contract() {
    let _guard = SHUTDOWN_STATUS_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let dir = tempfile::tempdir().unwrap();
    let (app, config_file, env_file) = status_app(dir.path());
    let (status, headers, bytes) = send(&app, Method::GET, "/api/status").await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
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
            "env_path"
        ]
    );
    assert_eq!(body["ok"], true);
    assert_eq!(body["board"], "builtin");
    assert_eq!(body["agent"], "opencode");
    assert_eq!(body["version"], VERSION.trim());
    assert_eq!(body["trigger_label"], "triage");
    assert_eq!(body["max_concurrent"], 4);
    assert_eq!(body["run_timeout"], 90);
    assert_eq!(body["shutting_down"], false);
    assert!(body["uptime_sec"].as_i64().unwrap() >= 0);
    assert_eq!(keys_in_order(&body["active_jobs"]), ["a", "b"]);
    assert_eq!(
        body["active_jobs"],
        serde_json::json!({"a": "audit", "b": "run"})
    );
    assert_eq!(
        body["repos"],
        serde_json::json!(["alpha", "beta", "charlie", "zeta"])
    );
    assert_eq!(body["board_url"], "/kanban");
    assert_eq!(body["config_path"], config_file.display().to_string());
    assert_eq!(body["env_path"], env_file.display().to_string());
}

#[tokio::test]
async fn status_route_is_get_only() {
    let dir = tempfile::tempdir().unwrap();
    let (app, _, _) = status_app(dir.path());
    for method in [
        Method::POST,
        Method::PUT,
        Method::PATCH,
        Method::DELETE,
        Method::HEAD,
        Method::OPTIONS,
    ] {
        let (status, headers, body) = send(&app, method.clone(), "/api/status").await;
        assert_bare_404(status, &headers, &body, &format!("{method} /api/status"));
    }
}

#[tokio::test]
async fn boards_listing_matches_expected_shape() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, body) = get_json(&app, "/api/kanban/boards").await;
    assert_eq!(status, StatusCode::OK);
    let boards = body["boards"].as_array().unwrap();
    assert_eq!(keys_in_order(&body), ["boards"]);
    assert_eq!(boards.len(), 1);
    let board = &boards[0];
    assert_eq!(
        keys_in_order(board),
        ["id", "name", "url", "columns", "card_count"]
    );
    assert_eq!(board["id"], "b1");
    assert_eq!(board["name"], "General");
    assert_eq!(board["url"], "/kanban#board=b1");
    assert_eq!(board["columns"], serde_json::json!(["To-Do", "Done"]));
    assert_eq!(board["card_count"], 3);
}

#[tokio::test]
async fn board_snapshot_returns_lists_cards_and_labels() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, body) = get_json(&app, "/api/kanban/board?board_id=b1").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        keys_in_order(&body),
        [
            "id",
            "name",
            "mode",
            "columns",
            "labels",
            "cards",
            "trigger_label",
            "build_id"
        ]
    );
    assert_eq!(body["id"], "b1");
    assert_eq!(body["name"], "General");
    assert_eq!(body["mode"], "scratch");
    assert_eq!(body["trigger_label"], "ai");
    assert_eq!(body["build_id"], "testbuild");

    let columns = body["columns"].as_array().unwrap();
    assert_eq!(columns.len(), 2);
    assert_eq!(keys_in_order(&columns[0]), ["id", "name", "type"]);
    assert_eq!(columns[0]["id"], "l1");
    assert_eq!(columns[0]["type"], "active");
    assert_eq!(columns[1]["id"], "l2");
    assert_eq!(columns[1]["type"], "closed");

    assert_eq!(body["labels"][0]["title"], "ai");
    assert_eq!(body["labels"][0]["color"], "4f7cff");
    assert_eq!(keys_in_order(&body["labels"][0]), ["id", "title", "color"]);

    let cards = body["cards"].as_array().unwrap();
    // Card detail keys, then the two link maps, then `active`.
    for card in cards {
        assert_eq!(
            keys_in_order(card),
            [
                "id",
                "title",
                "description",
                "comment_count",
                "list_id",
                "list_name",
                "position",
                "index",
                "done",
                "has_session",
                "session_id",
                "labels",
                "blocked_by",
                "blocks",
                "active"
            ]
        );
        assert_eq!(card["active"], Value::Null);
    }
    let ids: Vec<&str> = cards
        .iter()
        .map(|card| card["id"].as_str().unwrap())
        .collect();
    assert_eq!(
        ids,
        [
            "1797000000000000001",
            "1797000000000000002",
            "1797000000000000003"
        ]
    );

    let second = &cards[1];
    assert_eq!(second["title"], "Second é");
    assert_eq!(second["description"], "Body text");
    assert_eq!(second["has_session"], true);
    assert_eq!(second["session_id"], "ses_abc");
    assert_eq!(second["comment_count"], 1);
    assert_eq!(second["labels"][0]["id"], "1797000000000000010");
    assert_eq!(second["index"], "0002");
    assert_eq!(second["done"], false);
    assert_eq!(second["blocked_by"][0]["id"], "1797000000000000001");
    assert_eq!(second["blocks"], serde_json::json!([]));

    let first = &cards[0];
    assert_eq!(first["blocks"][0]["id"], "1797000000000000002");
    assert_eq!(first["blocked_by"], serde_json::json!([]));

    let third = &cards[2];
    assert_eq!(third["done"], true);
    assert_eq!(third["list_name"], "Done");

    // The é in the "Second é" title is escaped as a JSON unicode sequence.
    let (_, raw) = get(&app, "/api/kanban/board?board_id=b1").await;
    assert!(raw.contains("Second \\u00e9"), "raw body: {raw}");
}

#[tokio::test]
async fn board_snapshot_reports_errors() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, body) = get_json(&app, "/api/kanban/board").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "board_id is required");

    let (status, body) = get_json(&app, "/api/kanban/board?board_id=%20").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "board_id is required");

    // An unknown board is a 400 error.
    let (status, body) = get_json(&app, "/api/kanban/board?board_id=nope").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "board nope not found");
}

#[tokio::test]
async fn card_detail_matches_expected_shape() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, body) = get_json(&app, "/api/kanban/card?card_id=1797000000000000002").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(keys_in_order(&body), ["card", "runs", "workspace"]);
    let card = &body["card"];
    assert_eq!(
        keys_in_order(card),
        [
            "id",
            "title",
            "description",
            "comment_count",
            "list_id",
            "list_name",
            "position",
            "index",
            "done",
            "has_session",
            "session_id",
            "labels",
            "body_html",
            "comments",
            "checklists",
            "attachments",
            "blocked_by",
            "blocks",
            "active",
            "last_run_status"
        ]
    );
    assert_eq!(card["id"], "1797000000000000002");
    assert_eq!(card["body_html"], "<p>Body text</p>");
    assert_eq!(card["active"], Value::Null);
    assert_eq!(card["last_run_status"], Value::Null);

    let comment = &card["comments"][0];
    assert_eq!(comment["author"], "btsg");
    assert_eq!(comment["is_bot"], false);
    assert_eq!(comment["is_self"], true);
    assert_eq!(comment["body_text"], "Hello **there**");
    assert_eq!(comment["body_html"], "<p>Hello <strong>there</strong></p>");

    assert_eq!(card["checklists"][0]["name"], "Tasks");
    assert_eq!(card["checklists"][0]["items"][0]["done"], true);
    assert_eq!(
        card["attachments"][0]["url"],
        "/api/kanban/attachment?id=1797000000000000040"
    );
    assert_eq!(card["attachments"][0]["is_image"], true);

    assert_eq!(body["runs"][0]["session_id"], "ses_abc");
    assert_eq!(body["runs"][0]["kind"], "session");
    assert_eq!(body["runs"][0]["status"], "attached");
    assert_eq!(body["workspace"]["mode"], "scratch");
    assert_eq!(body["workspace"]["path"], Value::Null);
}

#[tokio::test]
async fn card_detail_reports_errors() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, body) = get_json(&app, "/api/kanban/card").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "card_id is required");

    let (status, body) = get_json(&app, "/api/kanban/card?card_id=999").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "card 999 not found");
}

#[tokio::test]
async fn unknown_routes_are_404() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/kanban/nope")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn reads_never_touch_the_database_file() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let before = std::fs::read(&db).unwrap();
    let app = app_for(&db);

    for uri in [
        "/health",
        "/api/kanban/boards",
        "/api/kanban/board?board_id=b1",
        "/api/kanban/card?card_id=1797000000000000002",
    ] {
        let (status, body) = get(&app, uri).await;
        assert!(status.is_success(), "{uri} -> {status} {body}");
    }

    assert_eq!(std::fs::read(&db).unwrap(), before);
    // A read-only open of a WAL database makes SQLite create the -wal/-shm
    // sidecars; the WAL itself stays empty, so no frame was ever written.
    let wal = dir.path().join("board.sqlite3-wal");
    if let Ok(meta) = std::fs::metadata(&wal) {
        assert_eq!(meta.len(), 0, "read-only reads must not append WAL frames");
    }
}

/// One comment row, in the order `post_user_comment` + `_insert_comment` write it.
struct CommentRow {
    id: String,
    body_text: String,
    body_raw: String,
    author_kind: String,
    author_username: String,
    created_at: String,
    updated_at: String,
}

fn comment_rows(db: &Path, card_id: &str) -> Vec<CommentRow> {
    let conn = Connection::open(db).unwrap();
    let mut stmt = conn
        .prepare(
            "SELECT id, body_text, body_raw, author_kind, author_username, created_at, \
                    updated_at FROM comments WHERE card_id = ?1 ORDER BY seq",
        )
        .unwrap();
    stmt.query_map([card_id], |row| {
        Ok(CommentRow {
            id: row.get(0)?,
            body_text: row.get(1)?,
            body_raw: row.get(2)?,
            author_kind: row.get(3)?,
            author_username: row.get(4)?,
            created_at: row.get(5)?,
            updated_at: row.get(6)?,
        })
    })
    .unwrap()
    .collect::<Result<Vec<_>, _>>()
    .unwrap()
}

#[tokio::test]
async fn comment_post_inserts_one_human_row_and_returns_ok() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";

    let (status, headers, body) = post_json(
        &app,
        "/api/kanban/comments",
        &format!(r#"{{"card_id":"{card}","text":"  Hello **board**  "}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    // Compact JSON with `{"ok": true}` only.
    assert_eq!(String::from_utf8(body).unwrap(), r#"{"ok": true}"#);

    let rows = comment_rows(&db, card);
    assert_eq!(rows.len(), 1, "exactly one comment row");
    let row = &rows[0];
    // The handler strips before writing, so both columns carry the trimmed text.
    assert_eq!(row.body_text, "Hello **board**");
    assert_eq!(row.body_raw, "Hello **board**");
    assert_eq!(row.author_kind, "human");
    assert_eq!(row.author_username, "you");
    assert_eq!(row.created_at, row.updated_at);
    assert_eq!(row.id.len(), 19, "19-digit numeric id: {}", row.id);
    assert!(row.id.chars().all(|c| c.is_ascii_digit()));
    assert_eq!(row.created_at.len(), 20, "{}", row.created_at);
    assert!(row.created_at.ends_with('Z'), "{}", row.created_at);

    // The read side surfaces it as a human comment by the default user.
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={card}")).await;
    assert_eq!(status, StatusCode::OK);
    let comment = &detail["card"]["comments"][0];
    assert_eq!(comment["body_text"], "Hello **board**");
    assert_eq!(comment["author"], "you");
    assert_eq!(comment["is_bot"], false);
    assert_eq!(comment["is_self"], true);

    // The board and its WAL sidecars are written 0600.
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        for suffix in ["", "-wal"] {
            let path = dir.path().join(format!("board.sqlite3{suffix}"));
            let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600, "{path:?} mode");
        }
    }
}

#[tokio::test]
async fn comment_post_coerces_non_string_fields_to_strings() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";

    // Numeric and boolean scalars are coerced to their string forms.
    for (body, expected) in [
        (format!(r#"{{"card_id":"{card}","text":12}}"#), "12"),
        (format!(r#"{{"card_id":"{card}","text":true}}"#), "True"),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/comments", &body, None, None).await;
        assert_eq!(
            status,
            StatusCode::OK,
            "{}",
            String::from_utf8_lossy(&bytes)
        );
        let rows = comment_rows(&db, card);
        let row = rows.last().unwrap();
        assert_eq!(row.body_text, expected);
    }
    assert_eq!(comment_rows(&db, card).len(), 2);
}

#[tokio::test]
async fn comment_post_reports_errors() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";

    let cases = [
        // Missing card_id, then missing text, then whitespace-only text.
        (r#"{"text": "hi"}"#, "card_id and text are required"),
        (r#"{"card_id": "c1"}"#, "card_id and text are required"),
        (
            r#"{"card_id": "1797000000000000001", "text": "   "}"#,
            "card_id and text are required",
        ),
        // Falsy values (`null`, `false`, `[]`) are treated as empty text.
        (
            r#"{"card_id": null, "text": "hi"}"#,
            "card_id and text are required",
        ),
        (
            r#"{"card_id": "c1", "text": []}"#,
            "card_id and text are required",
        ),
        // Empty body is read as `{}`.
        ("", "card_id and text are required"),
        // Unknown card -> 400.
        (r#"{"card_id": "999", "text": "hi"}"#, "card 999 not found"),
        // A non-object body is rejected before any field is read.
        ("[]", "Expected JSON object"),
        // Containers are coerced using their formatted spelling ([1, 2]) and then
        // fail the card lookup (`card [1, 2] not found`).
        (
            r#"{"card_id": [1, 2], "text": "hi"}"#,
            "card [1, 2] not found",
        ),
    ];
    for (body, message) in cases {
        let (status, _, bytes) = post_json(&app, "/api/kanban/comments", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "body {body:?}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            format!(r#"{{"error": "{message}"}}"#),
            "body {body:?}"
        );
    }
    assert!(
        comment_rows(&db, card).is_empty(),
        "rejected requests must not write"
    );

    // Malformed JSON keeps the exact wrapper, wording and position in the error.
    for (body, expected) in [
        (
            "{not json",
            "Invalid JSON body: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
        (
            r#"{"card_id": "#,
            "Invalid JSON body: Expecting value: line 1 column 13 (char 12)",
        ),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/comments", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            format!(r#"{{"error": "{expected}"}}"#),
            "body {body:?}"
        );
    }

    // Only POST reaches the handler: every other method keeps the bare 404.
    for method in [Method::GET, Method::PUT, Method::DELETE] {
        let (status, _, body) = send(&app, method, "/api/kanban/comments").await;
        assert_eq!(status, StatusCode::NOT_FOUND);
        assert!(body.is_empty());
    }
}

#[tokio::test]
async fn comment_post_without_content_length_reads_an_empty_body() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";

    // A chunked POST declares no length, so the handler reads an empty body: 400,
    // and nothing is written.
    let (status, _, bytes) = send_request(
        &app,
        Request::builder()
            .method(Method::POST)
            .uri("/api/kanban/comments")
            .header(header::CONTENT_TYPE, "application/json")
            .header(header::TRANSFER_ENCODING, "chunked")
            .body(Body::from(format!(r#"{{"card_id":"{card}","text":"hi"}}"#)))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "card_id and text are required"}"#
    );
    assert!(
        comment_rows(&db, card).is_empty(),
        "an undeclared body must not be read or written"
    );
}

#[tokio::test]
async fn rejected_write_still_secures_the_board_files() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    // A board left group/world-readable by an older write.
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&db, std::fs::Permissions::from_mode(0o644)).unwrap();
    }
    let app = app_for(&db);

    let (status, _, _) = post_json(
        &app,
        "/api/kanban/comments",
        r#"{"card_id": "999", "text": "hi"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(&db).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "a rejected write still secures the board");
    }
}

#[tokio::test]
async fn comment_post_rejects_cross_origin_and_writes_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    let payload = format!(r#"{{"card_id":"{card}","text":"hi"}}"#);
    let rejection = r#"{"error": "cross-origin writes are not allowed"}"#;

    for (origin, host) in [
        // Foreign host and foreign port both count as cross-origin.
        (Some("http://evil.test"), Some("localhost:8788")),
        (Some("http://localhost:9999"), Some("localhost:8788")),
        // An `Origin` without a matching `Host` header fails closed.
        (Some("http://localhost:8788"), None),
    ] {
        let (status, _, bytes) =
            post_json(&app, "/api/kanban/comments", &payload, origin, host).await;
        assert_eq!(status, StatusCode::FORBIDDEN, "origin {origin:?}");
        assert_eq!(String::from_utf8(bytes).unwrap(), rejection);
    }
    assert!(comment_rows(&db, card).is_empty(), "403 must not write");

    // A same-origin write passes the gate.
    let (status, _, body) = post_json(
        &app,
        "/api/kanban/comments",
        &payload,
        Some("http://localhost:8788"),
        Some("localhost:8788"),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{}", String::from_utf8_lossy(&body));
    assert_eq!(comment_rows(&db, card).len(), 1);
}

/// The three `cards` columns a move writes.
struct CardMoveRow {
    list_id: String,
    position: f64,
    updated_at: String,
}

fn card_move_row(db: &Path, card_id: &str) -> CardMoveRow {
    let conn = Connection::open(db).unwrap();
    conn.query_row(
        "SELECT list_id, position, updated_at FROM cards WHERE id = ?1",
        [card_id],
        |row| {
            Ok(CardMoveRow {
                list_id: row.get(0)?,
                position: row.get(1)?,
                updated_at: row.get(2)?,
            })
        },
    )
    .unwrap()
}

#[tokio::test]
async fn move_post_writes_the_default_position_and_a_fresh_timestamp() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";

    // A missing or `null` position writes the default 65536.
    for body in [
        format!(r#"{{"card_id":"{card}","list_id":"l2"}}"#),
        format!(r#"{{"card_id":"{card}","list_id":"l2","position":null}}"#),
    ] {
        let (status, headers, bytes) = post_json(&app, "/api/kanban/move", &body, None, None).await;
        assert_eq!(
            status,
            StatusCode::OK,
            "{}",
            String::from_utf8_lossy(&bytes)
        );
        assert_eq!(
            headers.get(header::CONTENT_TYPE).unwrap(),
            "application/json; charset=utf-8"
        );
        assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
        // A successful move returns `true` under `result`.
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"ok": true, "result": true}"#
        );

        let row = card_move_row(&db, card);
        assert_eq!(row.list_id, "l2");
        assert_eq!(row.position, 65536.0);
        // Timestamp: UTC ISO-8601, seconds precision, `Z` suffix.
        assert_eq!(row.updated_at.len(), 20, "{}", row.updated_at);
        assert!(row.updated_at.ends_with('Z'), "{}", row.updated_at);
        assert_eq!(row.updated_at.as_bytes()[10], b'T', "{}", row.updated_at);
        assert_ne!(row.updated_at, NOW, "the move must refresh updated_at");
    }

    // The read side serves the moved card from its new column.
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={card}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(detail["card"]["list_id"], "l2");
    assert_eq!(detail["card"]["list_name"], "Done");
    assert_eq!(detail["card"]["position"], 65536.0);
    assert_eq!(detail["card"]["done"], true);
}

#[tokio::test]
async fn move_post_forwards_a_finite_position() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";

    // An integer literal and a float both arrive as f64.
    for (literal, expected) in [("1234.5", 1234.5), ("42", 42.0), ("0", 0.0)] {
        let body = format!(r#"{{"card_id":"{card}","list_id":"l2","position":{literal}}}"#);
        let (status, _, bytes) = post_json(&app, "/api/kanban/move", &body, None, None).await;
        assert_eq!(
            status,
            StatusCode::OK,
            "position {literal}: {}",
            String::from_utf8_lossy(&bytes)
        );
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"ok": true, "result": true}"#
        );
        assert_eq!(
            card_move_row(&db, card).position,
            expected,
            "position {literal}"
        );
    }
}

#[tokio::test]
async fn move_post_rejects_an_invalid_position_without_writing() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    let before = card_move_row(&db, card);

    // `bool` is rejected before the numeric check.
    for literal in ["-1", r#""x""#, "true", "[]", "{}"] {
        let body = format!(r#"{{"card_id":"{card}","list_id":"l2","position":{literal}}}"#);
        let (status, _, bytes) = post_json(&app, "/api/kanban/move", &body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "position {literal}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "position must be a finite non-negative number"}"#,
            "position {literal}"
        );
    }

    // Bare `Infinity` is rejected as malformed JSON rather than parsed as a
    // number.
    let body = format!(r#"{{"card_id":"{card}","list_id":"l2","position":Infinity}}"#);
    let (status, _, bytes) = post_json(&app, "/api/kanban/move", &body, None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert!(
        String::from_utf8(bytes)
            .unwrap()
            .contains("Invalid JSON body"),
        "Infinity is malformed JSON for serde"
    );

    let after = card_move_row(&db, card);
    assert_eq!(after.list_id, before.list_id);
    assert_eq!(after.position, before.position);
    assert_eq!(after.updated_at, before.updated_at);
}

#[tokio::test]
async fn move_post_reports_false_for_an_unknown_card_list_or_board() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    // A list on another board: a cross-board move is refused instead of raising.
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(&format!(
        r#"
INSERT INTO boards(id, name, position, created_at, updated_at)
    VALUES ('b2', 'Other', 1, '{NOW}', '{NOW}');
INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at)
    VALUES ('l9', 'b2', 'To-Do', 'active', 1, '{NOW}', '{NOW}');
"#
    ))
    .unwrap();
    drop(conn);
    let before = card_move_row(&db, card);

    for (body, label) in [
        (
            format!(r#"{{"card_id":"{card}","list_id":"nope"}}"#),
            "unknown list",
        ),
        (
            r#"{"card_id":"999","list_id":"l2"}"#.to_string(),
            "unknown card",
        ),
        (
            format!(r#"{{"card_id":"{card}","list_id":"l9"}}"#),
            "cross board",
        ),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/move", &body, None, None).await;
        assert_eq!(status, StatusCode::OK, "{label}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"ok": true, "result": false}"#,
            "{label}"
        );
    }

    let after = card_move_row(&db, card);
    assert_eq!(after.list_id, before.list_id);
    assert_eq!(after.position, before.position);
    assert_eq!(after.updated_at, before.updated_at);
}

#[tokio::test]
async fn move_post_enforces_field_origin_and_method_contracts() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    let before = card_move_row(&db, card);

    for (body, message) in [
        // Both fields are required, and falsy values are treated as empty.
        (r#"{"list_id":"l2"}"#, "card_id and list_id are required"),
        (
            r#"{"card_id":"1797000000000000001"}"#,
            "card_id and list_id are required",
        ),
        (
            r#"{"card_id":null,"list_id":"l2"}"#,
            "card_id and list_id are required",
        ),
        (
            r#"{"card_id":"1797000000000000001","list_id":"  "}"#,
            "card_id and list_id are required",
        ),
        ("[]", "Expected JSON object"),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/move", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "body {body:?}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            format!(r#"{{"error": "{message}"}}"#),
            "body {body:?}"
        );
    }

    // The origin gate runs before the body is parsed: a foreign Origin gets the
    // 403 even when the body is malformed.
    let rejection = r#"{"error": "cross-origin writes are not allowed"}"#;
    for (origin, host) in [
        (Some("http://evil.test"), Some("localhost:8788")),
        (Some("http://localhost:9999"), Some("localhost:8788")),
        (Some("http://localhost:8788"), None),
    ] {
        let (status, _, bytes) =
            post_json(&app, "/api/kanban/move", "{not json", origin, host).await;
        assert_eq!(status, StatusCode::FORBIDDEN, "origin {origin:?}");
        assert_eq!(String::from_utf8(bytes).unwrap(), rejection);
    }

    // A same-origin write passes the gate.
    let payload = format!(r#"{{"card_id":"{card}","list_id":"l2"}}"#);
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/move",
        &payload,
        Some("http://localhost:8788"),
        Some("localhost:8788"),
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );

    // Only POST reaches the handler; every other method keeps the bare 404.
    for method in [Method::GET, Method::PUT, Method::DELETE] {
        let (status, _, body) = send(&app, method, "/api/kanban/move").await;
        assert_eq!(status, StatusCode::NOT_FOUND);
        assert!(body.is_empty());
    }

    // Every rejected attempt above left the row alone; only the same-origin
    // move changed it.
    let after = card_move_row(&db, card);
    assert_eq!(after.list_id, "l2");
    assert_ne!(after.updated_at, before.updated_at);
}

/// The `cards` row a create writes.
struct NewCardRow {
    id: String,
    board_id: String,
    list_id: String,
    title: String,
    description: String,
    position: f64,
    created_at: String,
    updated_at: String,
}

fn new_card_row(db: &Path, card_id: &str) -> NewCardRow {
    let conn = Connection::open(db).unwrap();
    conn.query_row(
        "SELECT id, board_id, list_id, title, description, position, created_at, updated_at \
         FROM cards WHERE id = ?1",
        [card_id],
        |row| {
            Ok(NewCardRow {
                id: row.get(0)?,
                board_id: row.get(1)?,
                list_id: row.get(2)?,
                title: row.get(3)?,
                description: row.get(4)?,
                position: row.get(5)?,
                created_at: row.get(6)?,
                updated_at: row.get(7)?,
            })
        },
    )
    .unwrap()
}

/// `(id, title, color, position)` for one board's labels, oldest first.
fn board_label_rows(db: &Path, board_id: &str) -> Vec<(String, String, String, f64)> {
    let conn = Connection::open(db).unwrap();
    let mut stmt = conn
        .prepare(
            "SELECT id, title, color, position FROM labels WHERE board_id = ?1 \
             ORDER BY position, id",
        )
        .unwrap();
    stmt.query_map([board_id], |row| {
        Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
    })
    .unwrap()
    .collect::<Result<Vec<_>, _>>()
    .unwrap()
}

fn card_label_ids(db: &Path, card_id: &str) -> Vec<String> {
    let conn = Connection::open(db).unwrap();
    let mut stmt = conn
        .prepare("SELECT label_id FROM card_labels WHERE card_id = ?1 ORDER BY label_id")
        .unwrap();
    stmt.query_map([card_id], |row| row.get(0))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap()
}

fn cards_count(db: &Path) -> i64 {
    let conn = Connection::open(db).unwrap();
    conn.query_row("SELECT COUNT(*) FROM cards", [], |row| row.get(0))
        .unwrap()
}

/// An empty list, so the first-card position (`65536`) is reachable without
/// disturbing the seeded cards.
fn seed_empty_list(db: &Path, board_id: &str, list_id: &str, name: &str, position: f64) {
    let conn = Connection::open(db).unwrap();
    conn.execute(
        "INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) \
         VALUES (?1, ?2, ?3, 'active', ?4, ?5, ?5)",
        rusqlite::params![list_id, board_id, name, position, NOW],
    )
    .unwrap();
}

#[tokio::test]
async fn create_card_post_writes_the_row_labels_and_returns_the_detail_card() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let payload = r#"{"board_id":"b1","list_id":"l1","title":"  New card  ",
        "description":"Hello **x**","labels":["bug"]}"#;
    let (status, headers, body) = post_json(&app, "/api/kanban/cards", payload, None, None).await;
    assert_eq!(status, StatusCode::OK, "{}", String::from_utf8_lossy(&body));
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");

    let response: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(keys_in_order(&response), ["ok", "card"]);
    assert_eq!(response["ok"], true);

    // Create returns the re-read detail card, so the keys are the full detail
    // set, not the snapshot set.
    let card = &response["card"];
    assert_eq!(
        keys_in_order(card),
        [
            "id",
            "title",
            "description",
            "comment_count",
            "list_id",
            "list_name",
            "position",
            "index",
            "done",
            "has_session",
            "session_id",
            "labels",
            "body_html",
            "comments",
            "checklists",
            "attachments",
            "blocked_by",
            "blocks",
            "active",
            "last_run_status"
        ]
    );
    let card_id = card["id"].as_str().unwrap().to_string();
    assert_eq!(card_id.len(), 19, "19-digit numeric id: {card_id}");
    assert!(card_id.chars().all(|c| c.is_ascii_digit()));
    assert_eq!(card["title"], "New card", "the title is stripped");
    assert_eq!(card["description"], "Hello **x**");
    assert_eq!(card["comment_count"], 0);
    assert_eq!(card["list_id"], "l1");
    assert_eq!(card["list_name"], "To-Do");
    // l1 already holds positions 1 and 2, so the new card is MAX+1.
    assert_eq!(card["position"], 3.0);
    assert_eq!(card["index"], &card_id[card_id.len() - 4..]);
    assert_eq!(card["done"], false);
    assert_eq!(card["has_session"], false);
    assert_eq!(card["session_id"], Value::Null);
    assert_eq!(card["body_html"], "<p>Hello <strong>x</strong></p>");
    assert_eq!(card["comments"], serde_json::json!([]));
    assert_eq!(card["checklists"], serde_json::json!([]));
    assert_eq!(card["attachments"], serde_json::json!([]));
    assert_eq!(card["blocked_by"], serde_json::json!([]));
    assert_eq!(card["blocks"], serde_json::json!([]));
    assert_eq!(card["active"], Value::Null);
    assert_eq!(card["last_run_status"], Value::Null);

    // The new label is created a 65536 step past the board's existing one; the
    // card labels read back in position order.
    let labels = card["labels"].as_array().unwrap();
    assert_eq!(labels.len(), 1);
    assert_eq!(keys_in_order(&labels[0]), ["id", "title", "color"]);
    assert_eq!(labels[0]["title"], "bug");
    assert_eq!(labels[0]["color"], "4f7cff");

    let label_rows = board_label_rows(&db, "b1");
    assert_eq!(label_rows.len(), 2);
    assert_eq!(
        (label_rows[1].1.as_str(), label_rows[1].2.as_str()),
        ("bug", "4f7cff")
    );
    assert_eq!(label_rows[1].3, 65537.0, "MAX(position) + 65536");
    assert_eq!(label_rows[1].0, labels[0]["id"].as_str().unwrap());

    let attached = card_label_ids(&db, &card_id);
    assert_eq!(
        attached,
        vec![labels[0]["id"].as_str().unwrap().to_string()]
    );

    let row = new_card_row(&db, &card_id);
    assert_eq!(row.id, card_id);
    assert_eq!(row.board_id, "b1");
    assert_eq!(row.list_id, "l1");
    assert_eq!(row.title, "New card");
    assert_eq!(row.description, "Hello **x**");
    assert_eq!(row.position, 3.0);
    assert_eq!(row.created_at, row.updated_at);
    // Timestamp: UTC ISO-8601, seconds precision, `Z` suffix.
    assert_eq!(row.created_at.len(), 20, "{}", row.created_at);
    assert!(row.created_at.ends_with('Z'), "{}", row.created_at);
    assert_eq!(row.created_at.as_bytes()[10], b'T', "{}", row.created_at);

    // Both read routes serve the new card immediately.
    let (status, snapshot) = get_json(&app, "/api/kanban/board?board_id=b1").await;
    assert_eq!(status, StatusCode::OK);
    let created = snapshot["cards"]
        .as_array()
        .unwrap()
        .iter()
        .find(|card| card["id"] == card_id.as_str())
        .expect("the new card is in the snapshot");
    assert_eq!(created["title"], "New card");
    assert_eq!(created["labels"][0]["title"], "bug");

    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={card_id}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        detail["card"]["body_html"],
        "<p>Hello <strong>x</strong></p>"
    );
    assert_eq!(detail["runs"], serde_json::json!([]));
}

#[tokio::test]
async fn create_card_post_uses_the_empty_list_position_and_keeps_description_raw() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    seed_empty_list(&db, "b1", "l4", "Queue", 4.0);
    let app = app_for(&db);

    // A missing description and no labels default to an empty string and an empty
    // list.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/cards",
        r#"{"board_id":"b1","list_id":"l4","title":"Fresh"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let first: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        first["card"]["position"], 65536.0,
        "an empty list starts here"
    );
    assert_eq!(first["card"]["description"], "");
    assert_eq!(first["card"]["labels"], serde_json::json!([]));
    assert_eq!(first["card"]["body_html"], "");
    let first_id = first["card"]["id"].as_str().unwrap().to_string();
    assert!(card_label_ids(&db, &first_id).is_empty());
    assert_eq!(board_label_rows(&db, "b1").len(), 1, "no label was created");

    // The description reaches the row verbatim (no strip), and the detail card
    // trims it on the way back.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/cards",
        r#"{"board_id":"b1","list_id":"l4","title":"Second","description":"  spaced  "}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let second: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(second["card"]["position"], 65537.0, "MAX(position) + 1");
    assert_eq!(second["card"]["description"], "spaced");
    let second_id = second["card"]["id"].as_str().unwrap();
    assert_eq!(new_card_row(&db, second_id).description, "  spaced  ");
    assert_ne!(first_id, second_id);
}

#[tokio::test]
async fn create_card_post_reuses_a_board_label_case_insensitively() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/cards",
        r#"{"board_id":"b1","list_id":"l1","title":"Tagged","labels":["AI"]}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    // Case-insensitive title matching finds the seeded `ai` label instead of
    // creating a second one.
    let labels = response["card"]["labels"].as_array().unwrap();
    assert_eq!(labels.len(), 1);
    assert_eq!(labels[0]["id"], "1797000000000000010");
    assert_eq!(labels[0]["title"], "ai", "the stored title is unchanged");
    assert_eq!(board_label_rows(&db, "b1").len(), 1);
}

#[tokio::test]
async fn create_card_post_reports_errors_and_writes_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    // A list on another board, to separate "unknown list" from "foreign list".
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(&format!(
        r#"
INSERT INTO boards(id, name, position, created_at, updated_at)
    VALUES ('b2', 'Other', 1, '{NOW}', '{NOW}');
INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at)
    VALUES ('l9', 'b2', 'To-Do', 'active', 1, '{NOW}', '{NOW}');
"#
    ))
    .unwrap();
    drop(conn);
    let app = app_for(&db);
    let before = cards_count(&db);

    for (body, message) in [
        (
            r#"{"list_id":"l1","title":"x"}"#,
            "board_id, list_id and title are required",
        ),
        (
            r#"{"board_id":"b1","title":"x"}"#,
            "board_id, list_id and title are required",
        ),
        (
            r#"{"board_id":"b1","list_id":"l1"}"#,
            "board_id, list_id and title are required",
        ),
        (
            r#"{"board_id":"b1","list_id":"l1","title":"   "}"#,
            "board_id, list_id and title are required",
        ),
        (
            r#"{"board_id":null,"list_id":"l1","title":"x"}"#,
            "board_id, list_id and title are required",
        ),
        // A non-null labels value must be a list.
        (
            r#"{"board_id":"b1","list_id":"l1","title":"x","labels":"ai"}"#,
            "labels must be a list",
        ),
        (
            r#"{"board_id":"b1","list_id":"l1","title":"x","labels":{"title":"ai"}}"#,
            "labels must be a list",
        ),
        (
            r#"{"board_id":"b1","list_id":"l1","title":"x","labels":true}"#,
            "labels must be a list",
        ),
        (
            r#"{"board_id":"b1","list_id":"l1","title":"x","labels":0}"#,
            "labels must be a list",
        ),
        // Unknown list and foreign list share the same error; the board itself is
        // never looked up.
        (
            r#"{"board_id":"b1","list_id":"nope","title":"x"}"#,
            "list does not belong to the requested board",
        ),
        (
            r#"{"board_id":"b1","list_id":"l9","title":"x"}"#,
            "list does not belong to the requested board",
        ),
        (
            r#"{"board_id":"nope","list_id":"l1","title":"x"}"#,
            "list does not belong to the requested board",
        ),
        ("[]", "Expected JSON object"),
        ("", "board_id, list_id and title are required"),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/cards", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "body {body:?}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            format!(r#"{{"error": "{message}"}}"#),
            "body {body:?}"
        );
    }

    // The origin gate runs before the body is parsed.
    let rejection = r#"{"error": "cross-origin writes are not allowed"}"#;
    for (origin, host) in [
        (Some("http://evil.test"), Some("localhost:8788")),
        (Some("http://localhost:9999"), Some("localhost:8788")),
        (Some("http://localhost:8788"), None),
    ] {
        let (status, _, bytes) = post_json(
            &app,
            "/api/kanban/cards",
            r#"{"board_id":"b1","list_id":"l1","title":"x"}"#,
            origin,
            host,
        )
        .await;
        assert_eq!(status, StatusCode::FORBIDDEN, "origin {origin:?}");
        assert_eq!(String::from_utf8(bytes).unwrap(), rejection);
    }

    // Only POST reaches the handler; every other method keeps the bare 404.
    for method in [Method::GET, Method::PUT, Method::DELETE] {
        let (status, _, body) = send(&app, method, "/api/kanban/cards").await;
        assert_eq!(status, StatusCode::NOT_FOUND);
        assert!(body.is_empty());
    }

    assert_eq!(cards_count(&db), before, "rejected requests must not write");
    assert_eq!(board_label_rows(&db, "b1").len(), 1);
}

#[tokio::test]
async fn create_card_post_with_blockers_writes_links_and_returns_blocked_by() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";
    let third = "1797000000000000003";
    let seeded_cards = cards_count(&db);
    let seeded_links = link_rows(&db);

    // `null` and `[]` mean no links.
    for blockers in ["null", "[]"] {
        let payload = format!(
            r#"{{"board_id":"b1","list_id":"l1","title":"No blockers","blocker_ids":{blockers}}}"#
        );
        let (status, body) = post(&app, "/api/kanban/cards", &payload).await;
        assert_eq!(status, StatusCode::OK, "blocker_ids {blockers}: {body}");
        assert_eq!(body["card"]["blocked_by"], serde_json::json!([]));
    }
    assert_eq!(cards_count(&db), seeded_cards + 2);
    assert_eq!(link_rows(&db), seeded_links);

    // Duplicates collapse and whitespace is stripped; labels and links are
    // written in the same create transaction.
    let payload = format!(
        r#"{{"board_id":"b1","list_id":"l1","title":"Blocked","labels":["bug"],
            "blocker_ids":[" {third} ","{first}","{third}"]}}"#
    );
    let (status, _, bytes) = post_json(&app, "/api/kanban/cards", &payload, None, None).await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&response), ["ok", "card"]);
    assert_eq!(response["ok"], true);
    let card = &response["card"];
    let card_id = card["id"].as_str().unwrap().to_string();
    assert_eq!(card["labels"][0]["title"], "bug");
    let blocked_by = card["blocked_by"].as_array().unwrap();
    let ids: Vec<&str> = blocked_by
        .iter()
        .map(|link| link["id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, [first, third]);
    assert_eq!(blocked_by[0]["title"], "First");
    assert_eq!(blocked_by[1]["title"], "Third");

    assert_eq!(cards_count(&db), seeded_cards + 3);
    let new_links: Vec<(String, String)> = link_rows(&db)
        .into_iter()
        .filter(|(_, blocked_id, _)| blocked_id == &card_id)
        .map(|(blocker_id, _, _)| (blocker_id, card_id.clone()))
        .collect();
    assert_eq!(
        new_links,
        vec![
            (first.to_string(), card_id.clone()),
            (third.to_string(), card_id.clone())
        ]
    );
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={card_id}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(response["card"], detail["card"]);
}

#[tokio::test]
async fn create_card_post_rejects_malformed_blocker_ids_and_writes_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";
    let before_cards = cards_count(&db);
    let before_links = link_rows(&db);
    let before_labels = board_label_rows(&db, "b1");

    for blockers in [
        r#""1797000000000000001""#.to_string(),
        r#"{"id":"1797000000000000001"}"#.to_string(),
        "true".to_string(),
        "0".to_string(),
        format!(r#"[{first}]"#),
        r#"[null]"#.to_string(),
        format!(r#"[["{first}"]]"#),
        r#"[""]"#.to_string(),
        r#"["   "]"#.to_string(),
        format!(r#"["{first}",""]"#),
        format!(r#"["{first}",12]"#),
        format!(r#"["{first}",null]"#),
    ] {
        let payload = format!(
            r#"{{"board_id":"b1","list_id":"l1","title":"Bad","labels":["brandnew"],"blocker_ids":{blockers}}}"#
        );
        let (status, _, bytes) = post_json(&app, "/api/kanban/cards", &payload, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "blocker_ids {blockers}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "blocker_ids must be a list of non-empty strings"}"#,
            "blocker_ids {blockers}"
        );
    }
    assert_eq!(cards_count(&db), before_cards);
    assert_eq!(link_rows(&db), before_links);
    assert_eq!(board_label_rows(&db, "b1"), before_labels);
}

#[tokio::test]
async fn create_card_post_blocker_errors_map_links_and_roll_back() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let foreign = seed_foreign_card(&db);
    let app = app_for(&db);
    let first = "1797000000000000001";
    let before_cards = cards_count(&db);
    let before_links = link_rows(&db);
    let before_labels = board_label_rows(&db, "b1");

    for (blockers, status, error) in [
        (
            r#"["nope2"]"#.to_string(),
            StatusCode::NOT_FOUND,
            r#"{"error": "unknown card"}"#,
        ),
        (
            r#"["1.5"]"#.to_string(),
            StatusCode::NOT_FOUND,
            r#"{"error": "unknown card"}"#,
        ),
        (
            format!(r#"["{first}","nope2"]"#),
            StatusCode::NOT_FOUND,
            r#"{"error": "unknown card"}"#,
        ),
        (
            format!(r#"["{foreign}"]"#),
            StatusCode::CONFLICT,
            r#"{"error": "cross board"}"#,
        ),
        (
            format!(r#"["{first}","{foreign}"]"#),
            StatusCode::CONFLICT,
            r#"{"error": "cross board"}"#,
        ),
    ] {
        let payload = format!(
            r#"{{"board_id":"b1","list_id":"l1","title":"Rollback","labels":["brandnew"],"blocker_ids":{blockers}}}"#
        );
        let (got, _, bytes) = post_json(&app, "/api/kanban/cards", &payload, None, None).await;
        assert_eq!(got, status, "blocker_ids {blockers}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            error,
            "blocker_ids {blockers}"
        );
    }
    assert_eq!(cards_count(&db), before_cards);
    assert_eq!(link_rows(&db), before_links);
    assert_eq!(board_label_rows(&db, "b1"), before_labels);

    // A bad list keeps the existing 400 even when blocker_ids is present.
    let payload =
        format!(r#"{{"board_id":"b1","list_id":"nope","title":"X","blocker_ids":["{first}"]}}"#);
    let (status, _, bytes) = post_json(&app, "/api/kanban/cards", &payload, None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "list does not belong to the requested board"}"#
    );
    assert_eq!(cards_count(&db), before_cards);
    assert_eq!(link_rows(&db), before_links);
}

/// The `cards` columns an edit may touch, so a rejected request proving it wrote
/// nothing and a real one proving it left the rest alone see the same row.
fn edited_card_row(db: &Path, card_id: &str) -> (String, String, String, f64) {
    let conn = Connection::open(db).unwrap();
    conn.query_row(
        "SELECT title, description, updated_at, position FROM cards WHERE id = ?1",
        [card_id],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
    )
    .unwrap()
}

fn assert_fresh_timestamp(stamp: &str) {
    assert_ne!(stamp, NOW, "updated_at must be bumped");
    assert_eq!(stamp.len(), 20, "{stamp}");
    assert!(stamp.ends_with('Z'), "{stamp}");
}

#[tokio::test]
async fn edit_card_post_updates_only_the_given_fields() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";
    let second = "1797000000000000002";

    // Title only: stripped, and the description (footer included) is untouched.
    let (status, headers, bytes) = post_json(
        &app,
        "/api/kanban/edit",
        &format!(r#"{{"card_id":"{first}","title":"  Renamed  "}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    // `{"ok": true}` followed by the card detail fields.
    assert_eq!(
        keys_in_order(&response),
        ["ok", "card", "runs", "workspace"]
    );
    assert_eq!(response["ok"], true);
    assert_eq!(response["card"]["title"], "Renamed");
    assert_eq!(response["card"]["description"], "");
    assert_eq!(response["runs"], Value::Array(Vec::new()));
    assert_eq!(response["workspace"]["mode"], "scratch");
    assert_eq!(response["workspace"]["path"], Value::Null);
    // The response is the same detail body the read route returns.
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={first}")).await;
    assert_eq!(status, StatusCode::OK);
    for key in ["card", "runs", "workspace"] {
        assert_eq!(response[key], detail[key], "{key}");
    }
    let (title, description, updated_at, position) = edited_card_row(&db, first);
    assert_eq!(title, "Renamed");
    assert_eq!(description, "", "title-only must not touch the description");
    assert_fresh_timestamp(&updated_at);
    assert_eq!(position, 1.0);

    // Description only: the row's footer is re-attached exactly as written, so
    // the detail card still carries the session, and the title is untouched.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/edit",
        &format!(r#"{{"card_id":"{second}","description":"  new body  "}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    // Trailing whitespace is stripped from the new description text.
    assert_eq!(response["card"]["description"], "  new body");
    assert_eq!(response["card"]["has_session"], true);
    assert_eq!(response["card"]["session_id"], "ses_abc");
    assert_eq!(
        response["runs"],
        serde_json::json!([{
            "session_id": "ses_abc",
            "kind": "session",
            "status": "attached",
            "active": false,
        }])
    );
    let (title, description, updated_at, _) = edited_card_row(&db, second);
    assert_eq!(title, "Second é", "description-only keeps the title");
    assert_eq!(
        description,
        "  new body\n\n<!-- opencode-session:ses_abc -->"
    );
    assert_fresh_timestamp(&updated_at);

    // Both fields in one write.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/edit",
        &format!(r#"{{"card_id":"{second}","title":"Both","description":"D"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(response["card"]["title"], "Both");
    assert_eq!(response["card"]["description"], "D");
    assert_eq!(
        edited_card_row(&db, second).1,
        "D\n\n<!-- opencode-session:ses_abc -->"
    );

    // An empty description leaves just the tag; a tag in the new text on a card
    // without a footer is dropped, and no footer is invented.
    for (card, body, stored, has_session) in [
        (
            second,
            r#""description":"""#,
            "<!-- opencode-session:ses_abc -->",
            true,
        ),
        (
            first,
            r#""description":"with tag\n\n<!-- claude-session:ses_xyz -->""#,
            "with tag",
            false,
        ),
    ] {
        let (status, _, bytes) = post_json(
            &app,
            "/api/kanban/edit",
            &format!(r#"{{"card_id":"{card}",{body}}}"#),
            None,
            None,
        )
        .await;
        assert_eq!(
            status,
            StatusCode::OK,
            "{}",
            String::from_utf8_lossy(&bytes)
        );
        let response: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(response["card"]["has_session"], has_session);
        assert_eq!(edited_card_row(&db, card).1, stored);
    }
}

#[tokio::test]
async fn edit_card_post_accepts_the_description_cap_and_reports_oversize() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";

    // The 20000-character description cap counts code points.
    let at_cap = "é".repeat(20_000);
    let payload = serde_json::json!({"card_id": card, "description": at_cap}).to_string();
    let (status, _, bytes) = post_json(&app, "/api/kanban/edit", &payload, None, None).await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(edited_card_row(&db, card).1, at_cap);

    for description in ["x".repeat(20_001), "é".repeat(20_000) + "x"] {
        let payload = serde_json::json!({"card_id": card, "description": description}).to_string();
        let (status, _, bytes) = post_json(&app, "/api/kanban/edit", &payload, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "description is too long"}"#
        );
    }
    assert_eq!(
        edited_card_row(&db, card).1,
        at_cap,
        "rejections must not write"
    );
}

#[tokio::test]
async fn edit_card_post_reports_errors_and_writes_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";
    let second = "1797000000000000002";
    let before = (
        edited_card_row(&db, first),
        edited_card_row(&db, second),
        cards_count(&db),
    );

    for (body, message) in [
        (r#"{"title":"x"}"#, "card_id is required"),
        (r#"{"card_id":"  ","title":"x"}"#, "card_id is required"),
        (r#"{"card_id":null,"title":"x"}"#, "card_id is required"),
        (
            r#"{"card_id":"1797000000000000001"}"#,
            "title or description is required",
        ),
        // Config field checks run in title-then-description order, before the
        // missing-field error and before the id check.
        (
            r#"{"card_id":"1797000000000000001","title":1}"#,
            "title must be a string",
        ),
        (
            r#"{"card_id":"1797000000000000001","title":null}"#,
            "title must be a string",
        ),
        (
            r#"{"card_id":"1797000000000000001","title":true}"#,
            "title must be a string",
        ),
        (
            r#"{"card_id":"1797000000000000001","title":["x"]}"#,
            "title must be a string",
        ),
        (r#"{"card_id":"a/b","title":1}"#, "title must be a string"),
        (
            r#"{"card_id":"1797000000000000001","description":{}}"#,
            "description must be a string",
        ),
        (
            r#"{"card_id":"1797000000000000001","title":" ","description":3}"#,
            "description must be a string",
        ),
        // Validation order: the id pattern, then the stripped title, then the
        // description cap, all before touching storage.
        (r#"{"card_id":"a/b","title":"x"}"#, "invalid card_id"),
        (
            r#"{"card_id":"1797000000000000999","title":"x"}"#,
            "card 1797000000000000999 not found",
        ),
        (
            r#"{"card_id":"1797000000000000001","title":"   "}"#,
            "card title cannot be empty",
        ),
        (
            r#"{"card_id":"1797000000000000999","title":""}"#,
            "card title cannot be empty",
        ),
        (r#"[]"#, "Expected JSON object"),
        ("", "card_id is required"),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/edit", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "body {body:?}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            format!(r#"{{"error": "{message}"}}"#),
            "body {body:?}"
        );
    }

    // A 129-character id fails the regex; a 128-character one reaches storage
    // and only then comes back as missing.
    let long = "a".repeat(129);
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/edit",
        &format!(r#"{{"card_id":"{long}","title":"x"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "invalid card_id"}"#
    );

    // The origin gate runs before the body is read.
    let rejection = r#"{"error": "cross-origin writes are not allowed"}"#;
    for (origin, host) in [
        (Some("http://evil.test"), Some("localhost:8788")),
        (Some("http://localhost:9999"), Some("localhost:8788")),
        (Some("http://localhost:8788"), None),
    ] {
        let (status, _, bytes) = post_json(
            &app,
            "/api/kanban/edit",
            &format!(r#"{{"card_id":"{first}","title":"cross"}}"#),
            origin,
            host,
        )
        .await;
        assert_eq!(status, StatusCode::FORBIDDEN, "origin {origin:?}");
        assert_eq!(String::from_utf8(bytes).unwrap(), rejection);
    }

    // Only POST reaches the handler; every other method keeps the bare 404.
    for method in [Method::GET, Method::PUT, Method::DELETE] {
        let (status, _, body) = send(&app, method, "/api/kanban/edit").await;
        assert_eq!(status, StatusCode::NOT_FOUND);
        assert!(body.is_empty());
    }

    assert_eq!(
        (
            edited_card_row(&db, first),
            edited_card_row(&db, second),
            cards_count(&db),
        ),
        before,
        "rejected requests must not write"
    );
}

#[tokio::test]
async fn edit_card_post_treats_unicode_whitespace_as_blank() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";
    let before = (edited_card_row(&db, first), cards_count(&db));

    // U+001C is trimmed as whitespace: an all-separator title/card_id is blank,
    // not text.
    for (body, message) in [
        (
            format!(r#"{{"card_id":"{first}","title":"\u001c"}}"#),
            "card title cannot be empty",
        ),
        (
            r#"{"card_id":"\u001c","title":"x"}"#.to_string(),
            "card_id is required",
        ),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/edit", &body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "body {body:?}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            format!(r#"{{"error": "{message}"}}"#),
            "body {body:?}"
        );
    }
    assert_eq!(
        (edited_card_row(&db, first), cards_count(&db)),
        before,
        "rejected requests must not write"
    );

    // Trailing U+001C is stripped from the description too.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/edit",
        &format!(r#"{{"card_id":"{first}","description":"body\u001c"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(edited_card_row(&db, first).1, "body");
}

#[tokio::test]
async fn edit_card_post_secures_the_board_files() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    // A board left group/world-readable by an older write.
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&db, std::fs::Permissions::from_mode(0o644)).unwrap();
    }
    let app = app_for(&db);
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/edit",
        r#"{"card_id":"1797000000000000001","title":"x"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(&db).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "the edited board stays private");
    }
}

/// A label row's own timestamps: only editing a label may bump `updated_at`, an
/// attach or detach never touches the board label.
fn label_stamps(db: &Path, label_id: &str) -> (String, String) {
    let conn = Connection::open(db).unwrap();
    conn.query_row(
        "SELECT created_at, updated_at FROM labels WHERE id = ?1",
        [label_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )
    .unwrap()
}

/// Seed a board-level label the routes did not create (the bridge-managed ones
/// `add` refuses to attach by hand).
fn insert_label(db: &Path, id: &str, title: &str, color: &str) {
    let conn = Connection::open(db).unwrap();
    conn.execute(
        "INSERT INTO labels(id, board_id, title, color, position, created_at, updated_at) \
         VALUES (?1, 'b1', ?2, ?3, 100, ?4, ?4)",
        rusqlite::params![id, title, color, NOW],
    )
    .unwrap();
}

/// The `AI` seed label id (`seed_db`).
const AI_LABEL: &str = "1797000000000000010";

#[tokio::test]
async fn labels_add_creates_reuses_and_attaches_labels() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";
    let second = "1797000000000000002";

    // `add` creates the board label (trimmed title, given color) a `65536` step
    // past the last one and links it, answering the refreshed card detail.
    let (status, headers, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r##"{{"action":"add","card_id":"{first}","title":"  Bug  ","color":"#00ff00"}}"##),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    // `{"ok": true}` followed by the card detail fields.
    assert_eq!(
        keys_in_order(&response),
        ["ok", "card", "runs", "workspace"]
    );
    assert_eq!(response["ok"], true);
    let labels = response["card"]["labels"].as_array().unwrap();
    assert_eq!(labels.len(), 1);
    assert_eq!(keys_in_order(&labels[0]), ["id", "title", "color"]);
    assert_eq!(labels[0]["title"], "Bug");
    assert_eq!(labels[0]["color"], "#00ff00");
    let created_id = labels[0]["id"].as_str().unwrap().to_string();
    // The response is the same detail body the read route returns.
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={first}")).await;
    assert_eq!(status, StatusCode::OK);
    for key in ["card", "runs", "workspace"] {
        assert_eq!(response[key], detail[key], "{key}");
    }
    // Read back both tables.
    assert_eq!(
        board_label_rows(&db, "b1"),
        vec![
            (
                AI_LABEL.to_string(),
                "ai".to_string(),
                "4f7cff".to_string(),
                1.0
            ),
            (
                created_id.clone(),
                "Bug".to_string(),
                "#00ff00".to_string(),
                65537.0
            ),
        ]
    );
    assert_eq!(card_label_ids(&db, first), vec![created_id.clone()]);
    assert_eq!(card_label_ids(&db, second), vec![AI_LABEL.to_string()]);
    let (created_at, updated_at) = label_stamps(&db, &created_id);
    assert_fresh_timestamp(&created_at);
    assert_fresh_timestamp(&updated_at);
    // Attaching never touches the card's own timestamps.
    assert_eq!(edited_card_row(&db, first).2, NOW);

    // Re-adding with different casing/whitespace reuses the label, keeps its
    // color and ignores the duplicate link (`INSERT OR IGNORE`).
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r##"{{"action":"add","card_id":"{first}","title":"  bUg ","color":"#ff0000"}}"##),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(response["card"]["labels"][0]["id"], created_id.as_str());
    assert_eq!(response["card"]["labels"][0]["color"], "#00ff00");
    assert_eq!(board_label_rows(&db, "b1").len(), 2);
    assert_eq!(card_label_ids(&db, first), vec![created_id.clone()]);
    assert_eq!(label_stamps(&db, &created_id).1, updated_at);

    // Attaching an existing board label keeps the board's color, not the asked one.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r#"{{"action":"add","card_id":"{first}","title":"AI","color":"ff0000"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    let titles: Vec<&str> = response["card"]["labels"]
        .as_array()
        .unwrap()
        .iter()
        .map(|label| label["title"].as_str().unwrap())
        .collect();
    // Board position order: the seed label first, the created one second.
    assert_eq!(titles, ["ai", "Bug"]);
    assert_eq!(response["card"]["labels"][0]["color"], "4f7cff");
    let mut expected = vec![AI_LABEL.to_string(), created_id.clone()];
    expected.sort();
    assert_eq!(card_label_ids(&db, first), expected);
    assert_eq!(board_label_rows(&db, "b1").len(), 2);
    assert_eq!(edited_card_row(&db, first).2, NOW);

    // No color means the `4f7cff` default.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r#"{{"action":"add","card_id":"{second}","title":"ops"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(response["card"]["labels"][1]["title"], "ops");
    assert_eq!(response["card"]["labels"][1]["color"], "4f7cff");
    let rows = board_label_rows(&db, "b1");
    assert_eq!(rows.len(), 3);
    assert_eq!(rows[2].1, "ops");
    assert_eq!(rows[2].2, "4f7cff");
    assert_eq!(rows[2].3, 131073.0, "MAX(position) + 65536");
    assert_eq!(edited_card_row(&db, second).2, NOW);
}

#[tokio::test]
async fn labels_remove_detaches_case_insensitively_and_keeps_the_board_label() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let second = "1797000000000000002";

    // The seeded card carries `ai`; detaching matches case- and space-insensitively.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r#"{{"action":"remove","card_id":"{second}","title":"  AI "}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        keys_in_order(&response),
        ["ok", "card", "runs", "workspace"]
    );
    assert_eq!(response["ok"], true);
    assert_eq!(response["card"]["labels"], serde_json::json!([]));
    // The card's session footer still supplies its run entry.
    assert_eq!(response["runs"][0]["session_id"], "ses_abc");
    // The link goes; the board label and every timestamp stay.
    assert!(card_label_ids(&db, second).is_empty());
    assert_eq!(
        board_label_rows(&db, "b1"),
        vec![(
            AI_LABEL.to_string(),
            "ai".to_string(),
            "4f7cff".to_string(),
            1.0
        )]
    );
    assert_eq!(
        label_stamps(&db, AI_LABEL),
        (NOW.to_string(), NOW.to_string())
    );
    assert_eq!(edited_card_row(&db, second).2, NOW);

    // Detaching a label the card does not carry is still a success.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r#"{{"action":"remove","card_id":"{second}","title":"gone"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(board_label_rows(&db, "b1").len(), 1);
    assert!(card_label_ids(&db, second).is_empty());
}

#[tokio::test]
async fn labels_edit_updates_the_row_and_bumps_only_its_timestamp() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    insert_label(&db, "1797000000000000011", "bug", "ff0000");
    insert_label(&db, "1797000000000000012", "feature", "#112233");
    let app = app_for(&db);

    // The board's trigger label is bridge-managed: recoloring it is refused
    // after validation, before any write.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r##"{{"action":"edit","label_id":"{AI_LABEL}","color":"#00ff00"}}"##),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "bridge-managed labels cannot be edited from the board"}"#
    );
    assert_eq!(
        label_stamps(&db, AI_LABEL),
        (NOW.to_string(), NOW.to_string())
    );

    // Title and color are stripped/validated and stored; `updated_at` bumps.
    let (status, headers, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        r##"{"action":"edit","label_id":"1797000000000000011","title":"  Defect  ","color":"#ABCDEF"}"##,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    // `{"ok": true, "label": <row>}`.
    assert_eq!(keys_in_order(&response), ["ok", "label"]);
    assert_eq!(response["ok"], true);
    assert_eq!(keys_in_order(&response["label"]), ["id", "title", "color"]);
    assert_eq!(response["label"]["id"], "1797000000000000011");
    assert_eq!(response["label"]["title"], "Defect");
    assert_eq!(response["label"]["color"], "#ABCDEF");
    let (created_at, updated_at) = label_stamps(&db, "1797000000000000011");
    assert_eq!(created_at, NOW, "created_at never moves");
    assert_fresh_timestamp(&updated_at);
    let rows = board_label_rows(&db, "b1");
    let edited = rows
        .iter()
        .find(|row| row.0 == "1797000000000000011")
        .unwrap();
    assert_eq!(
        (edited.1.as_str(), edited.2.as_str()),
        ("Defect", "#ABCDEF")
    );
    assert_eq!(edited.3, 100.0, "position is untouched");
    // Editing a board label never touches a card row.
    assert_eq!(edited_card_row(&db, "1797000000000000001").2, NOW);

    // A case-only rename is legal even though the index is case-insensitive.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        r#"{"action":"edit","label_id":"1797000000000000011","title":"DEFECT"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(response["label"]["title"], "DEFECT");
    assert_eq!(response["label"]["color"], "#ABCDEF");
    let renamed_stamp = label_stamps(&db, "1797000000000000011").1;
    assert_fresh_timestamp(&renamed_stamp);

    // Any other collision is a clear 400 and writes nothing.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        r#"{"action":"edit","label_id":"1797000000000000011","title":" Feature "}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "a label with that name already exists"}"#
    );
    assert_eq!(
        board_label_rows(&db, "b1")
            .into_iter()
            .find(|row| row.0 == "1797000000000000011")
            .unwrap()
            .1,
        "DEFECT"
    );
    assert_eq!(label_stamps(&db, "1797000000000000011").1, renamed_stamp);

    // An empty color clears it and keeps the label attached to its cards.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        r#"{"action":"edit","label_id":"1797000000000000011","color":""}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(response["label"]["color"], "");
    assert_eq!(response["label"]["title"], "DEFECT");

    // `action` is stripped and lowercased before it is matched.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        r##"{"action":" EDIT ","label_id":"1797000000000000011","color":"#abc"}"##,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        serde_json::from_slice::<Value>(&bytes).unwrap()["label"]["color"],
        "#abc"
    );
}

#[tokio::test]
async fn labels_edit_and_delete_refuse_bridge_managed_labels() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    insert_label(&db, "1797000000000000011", "bug", "ff0000");
    for (id, title) in [
        ("1797000000000000012", "audited"),
        ("1797000000000000013", "audit-request"),
        ("1797000000000000014", "model:gpt"),
        ("1797000000000000015", "repo:foo"),
    ] {
        insert_label(&db, id, title, "ff0000");
    }
    let app = app_for(&db);
    let bridge = r#"{"error": "bridge-managed labels cannot be edited from the board"}"#;

    // Editing/deleting a bridge label, and renaming into one, is refused.
    for (label_id, body) in [
        (
            "1797000000000000012",
            r##"{"action":"edit","label_id":"1797000000000000012","color":"#123456"}"##,
        ),
        (
            "1797000000000000013",
            r#"{"action":"edit","label_id":"1797000000000000013","title":"x"}"#,
        ),
        (
            "1797000000000000014",
            r#"{"action":"delete","label_id":"1797000000000000014"}"#,
        ),
        (
            "1797000000000000011",
            r#"{"action":"edit","label_id":"1797000000000000011","title":"audited"}"#,
        ),
        (
            "1797000000000000011",
            r#"{"action":"edit","label_id":"1797000000000000011","title":"ai"}"#,
        ),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/labels", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        assert_eq!(String::from_utf8(bytes).unwrap(), bridge, "{body}");
        assert_eq!(
            label_stamps(&db, label_id),
            (NOW.to_string(), NOW.to_string()),
            "{body} must not write"
        );
    }
    assert_eq!(board_label_rows(&db, "b1").len(), 6);

    // `repo:*` labels are ordinary user labels: rename into one and delete one.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        r#"{"action":"edit","label_id":"1797000000000000011","title":"repo:x"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        serde_json::from_slice::<Value>(&bytes).unwrap()["label"]["title"],
        "repo:x"
    );
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        r#"{"action":"delete","label_id":"1797000000000000015"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );

    // The same guard rejects attaching or detaching bridge-managed labels.
    let first = "1797000000000000001";
    for title in [
        "audited",
        "audit-request",
        "model:gpt",
        "session:ses_1",
        "access:pr",
        "audit:flag",
        "AUDITED",
    ] {
        for action in ["add", "remove"] {
            let body = format!(r#"{{"action":"{action}","card_id":"{first}","title":"{title}"}}"#);
            let (status, _, bytes) = post_json(&app, "/api/kanban/labels", &body, None, None).await;
            assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
            assert_eq!(String::from_utf8(bytes).unwrap(), bridge, "{body}");
        }
    }
    assert!(card_label_ids(&db, first).is_empty());

    // Ordinary `repo:*` titles still attach and detach through the generic API.
    for action in ["add", "remove"] {
        let body = format!(r#"{{"action":"{action}","card_id":"{first}","title":"repo:legacy"}}"#);
        let (status, _, bytes) = post_json(&app, "/api/kanban/labels", &body, None, None).await;
        assert_eq!(
            status,
            StatusCode::OK,
            "{body}: {}",
            String::from_utf8_lossy(&bytes)
        );
    }
    assert!(card_label_ids(&db, first).is_empty());
}

#[tokio::test]
async fn labels_delete_detaches_links_and_returns_deleted_id() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";

    // Make a label through the route, then delete it: the response echoes the id.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r##"{{"action":"add","card_id":"{first}","title":"bug","color":"#ff0000"}}"##),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    let label_id = response["card"]["labels"][0]["id"]
        .as_str()
        .unwrap()
        .to_string();

    let (status, headers, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r#"{{"action":"delete","label_id":"{label_id}"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    // The delete response echoes the deleted id, not a bool.
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        format!(r#"{{"ok": true, "deleted": "{label_id}"}}"#)
    );
    // The row and its links are gone; the seed label and the card stay untouched.
    assert_eq!(
        board_label_rows(&db, "b1"),
        vec![(
            AI_LABEL.to_string(),
            "ai".to_string(),
            "4f7cff".to_string(),
            1.0
        )]
    );
    assert!(card_label_ids(&db, first).is_empty());
    assert_eq!(edited_card_row(&db, first).2, NOW);

    // An unknown id is a 404 with quoted error text.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        r#"{"action":"delete","label_id":"nope"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "'label nope not found'"}"#
    );

    // The trigger label cannot be deleted either.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r#"{{"action":"delete","label_id":"{AI_LABEL}"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "bridge-managed labels cannot be edited from the board"}"#
    );
    assert_eq!(board_label_rows(&db, "b1").len(), 1);
}

#[tokio::test]
async fn labels_post_reports_errors_and_writes_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    insert_label(&db, "1797000000000000011", "bug", "ff0000");
    let app = app_for(&db);
    let first = "1797000000000000001";
    let label_id = "1797000000000000011";
    let unknown_card = "1797000000000000999";

    for (body, error) in [
        // Ids are opaque strings: one that breaks the id pattern is invalid, a
        // numeric-looking one is a valid id for a card that does not exist.
        (
            r#"{"action":"add","card_id":"1.5","title":"x"}"#.to_string(),
            r#"{"error": "invalid card_id"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"add","card_id":"{unknown_card}","title":"x"}}"#),
            format!(r#"{{"error": "card {unknown_card} not found"}}"#),
        ),
        (
            r#"{"action":"add","card_id":-5,"title":"x"}"#.to_string(),
            r#"{"error": "card -5 not found"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"remove","card_id":"{unknown_card}","title":"x"}}"#),
            format!(r#"{{"error": "card {unknown_card} not found"}}"#),
        ),
        (
            format!(r#"{{"action":"remove","card_id":"{first}"}}"#),
            r#"{"error": "label title is required"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"add","card_id":"{first}","title":"   "}}"#),
            r#"{"error": "label title is required"}"#.to_string(),
        ),
        (
            format!(
                r#"{{"action":"add","card_id":"{first}","title":"{}"}}"#,
                "x".repeat(129)
            ),
            r#"{"error": "label title is too long"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"add","card_id":"{first}","title":"x","color":12}}"#),
            r#"{"error": "color must be a string"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"add","card_id":"{first}","title":"x","color":true}}"#),
            r#"{"error": "color must be a string"}"#.to_string(),
        ),
        // `edit`/`delete` parse first and never look at the card fields.
        (
            r#"{"action":"edit"}"#.to_string(),
            r#"{"error": "label_id is required"}"#.to_string(),
        ),
        (
            r#"{"action":"delete","label_id":"  "}"#.to_string(),
            r#"{"error": "label_id is required"}"#.to_string(),
        ),
        (
            r#"{"action":"delete","label_id":0}"#.to_string(),
            r#"{"error": "label_id is required"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"edit","label_id":"{label_id}"}}"#),
            r#"{"error": "title or color is required"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"edit","label_id":"{label_id}","title":12}}"#),
            r#"{"error": "title must be a string"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"edit","label_id":"{label_id}","color":12}}"#),
            r#"{"error": "color must be a string"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"edit","label_id":"{label_id}","title":"   "}}"#),
            r#"{"error": "label title is required"}"#.to_string(),
        ),
        (
            format!(
                r#"{{"action":"edit","label_id":"{label_id}","title":"{}"}}"#,
                "x".repeat(129)
            ),
            r#"{"error": "label title is too long"}"#.to_string(),
        ),
        (
            format!(r#"{{"action":"frobnicate","card_id":"{first}","title":"x"}}"#),
            r##"{"error": "action must be 'add' or 'remove'"}"##.to_string(),
        ),
        (
            format!(r#"{{"action":5,"card_id":"{first}","title":"x"}}"#),
            r##"{"error": "action must be 'add' or 'remove'"}"##.to_string(),
        ),
        (
            // A non-empty container action is stringified, so it matches neither
            // branch (an empty one is falsy and defaults to `add`).
            r#"{"action":["x"],"card_id":"x","title":"y"}"#.to_string(),
            r##"{"error": "action must be 'add' or 'remove'"}"##.to_string(),
        ),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/labels", &body, None, None).await;
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            error,
            "body {body} status {status}"
        );
        assert_eq!(status, StatusCode::BAD_REQUEST, "body {body}");
    }
    // Invalid colors are only checked by an edit.
    for color in ["red", "12345", "#", "#12345", "zzzzzz", "#abcdefa"] {
        let body = format!(r#"{{"action":"edit","label_id":"{label_id}","color":"{color}"}}"#);
        let (status, _, bytes) = post_json(&app, "/api/kanban/labels", &body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "color {color}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "invalid label color"}"#,
            "color {color}"
        );
    }
    // Nothing above wrote: the label row and the card's links are as seeded.
    assert_eq!(
        label_stamps(&db, label_id),
        (NOW.to_string(), NOW.to_string())
    );
    assert_eq!(
        board_label_rows(&db, "b1")
            .into_iter()
            .find(|row| row.0 == label_id)
            .unwrap()
            .1,
        "bug"
    );
    assert!(card_label_ids(&db, first).is_empty());

    // An unknown label is a 404, before the color is checked.
    for (body, label) in [
        (
            r#"{"action":"edit","label_id":"nope","title":"x"}"#.to_string(),
            "nope",
        ),
        (
            r#"{"action":"edit","label_id":"nope","color":"red"}"#.to_string(),
            "nope",
        ),
        (
            r#"{"action":"edit","label_id":-5,"title":"x"}"#.to_string(),
            "-5",
        ),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/labels", &body, None, None).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            format!(r#"{{"error": "'label {label} not found'"}}"#),
            "{body}"
        );
    }

    // A 128-code-point title and a valid color are accepted; `action` defaults
    // when absent or falsy, and non-string fields are stringified.
    for body in [
        format!(
            r#"{{"action":"add","card_id":"{first}","title":"{}"}}"#,
            "é".repeat(128)
        ),
        format!(r#"{{"card_id":"{first}","title":"no-action"}}"#),
        format!(r#"{{"action":false,"card_id":"{first}","title":"false-action"}}"#),
        // The label was never attached, so detaching it is a no-op success.
        format!(r#"{{"action":"remove","card_id":"{first}","title":"never"}}"#),
        format!(r#"{{"action":"add","card_id":"{first}","title":7}}"#),
        format!(r##"{{"action":"add","card_id":"{first}","title":"colors","color":"#abcd"}}"##),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/labels", &body, None, None).await;
        assert_eq!(
            status,
            StatusCode::OK,
            "{body}: {}",
            String::from_utf8_lossy(&bytes)
        );
    }
    // The seed label, the `bug` fixture, and the five created here; only the
    // five created ones are attached.
    let rows = board_label_rows(&db, "b1");
    assert_eq!(rows.len(), 7);
    assert!(rows.iter().any(|row| row.1 == "no-action"));
    assert!(rows.iter().any(|row| row.1 == "false-action"));
    assert!(rows.iter().any(|row| row.1 == "7"));
    assert!(rows.iter().any(|row| row.1 == "é".repeat(128)));
    assert!(rows.iter().any(|row| row.1 == "colors" && row.2 == "#abcd"));
    assert_eq!(card_label_ids(&db, first).len(), 5);
    assert!(!card_label_ids(&db, first).contains(&label_id.to_string()));
}

#[tokio::test]
async fn labels_post_rejects_cross_origin_and_keeps_every_row() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";
    let rejection = r#"{"error": "cross-origin writes are not allowed"}"#;

    for body in [
        format!(r#"{{"action":"add","card_id":"{first}","title":"bug"}}"#),
        format!(r#"{{"action":"remove","card_id":"{first}","title":"ai"}}"#),
        format!(r#"{{"action":"edit","label_id":"{AI_LABEL}","title":"x"}}"#),
        format!(r#"{{"action":"delete","label_id":"{AI_LABEL}"}}"#),
        // The origin gate runs before the body is parsed.
        "{not json".to_string(),
    ] {
        for (origin, host) in [
            (Some("http://evil.test"), Some("localhost:8788")),
            (Some("http://localhost:9999"), Some("localhost:8788")),
            (Some("http://localhost:8788"), None),
        ] {
            let (status, _, bytes) =
                post_json(&app, "/api/kanban/labels", &body, origin, host).await;
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "origin {origin:?} body {body}"
            );
            assert_eq!(String::from_utf8(bytes).unwrap(), rejection);
        }
    }
    // Nothing was written by any rejected request.
    assert_eq!(
        board_label_rows(&db, "b1"),
        vec![(
            AI_LABEL.to_string(),
            "ai".to_string(),
            "4f7cff".to_string(),
            1.0
        )]
    );
    assert_eq!(card_label_ids(&db, "1797000000000000002").len(), 1);
    assert!(card_label_ids(&db, first).is_empty());
    assert_eq!(
        label_stamps(&db, AI_LABEL),
        (NOW.to_string(), NOW.to_string())
    );

    // A same-origin write passes the gate.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/labels",
        &format!(r#"{{"action":"add","card_id":"{first}","title":"bug"}}"#),
        Some("http://localhost:8788"),
        Some("localhost:8788"),
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );

    // Non-POST methods keep the bare 404 of the fallback.
    for method in [
        Method::GET,
        Method::PUT,
        Method::PATCH,
        Method::DELETE,
        Method::OPTIONS,
    ] {
        let (status, headers, body) = send(&app, method.clone(), "/api/kanban/labels").await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{method}");
        assert!(body.is_empty(), "{method} body");
        assert!(headers.get(header::CONTENT_TYPE).is_none(), "{method}");
    }

    // Non-object bodies and broken JSON take the shared body errors.
    let (status, _, bytes) = post_json(&app, "/api/kanban/labels", "[]", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "Expected JSON object"}"#
    );
    let (status, _, bytes) = post_json(&app, "/api/kanban/labels", "{", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "Invalid JSON body: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"}"#
    );
}

// ------------------------------------------------------------- card links

/// `(blocker_id, blocked_id, created_at)` for every link, oldest first.
fn link_rows(db: &Path) -> Vec<(String, String, String)> {
    let conn = Connection::open(db).unwrap();
    let mut stmt = conn
        .prepare(
            "SELECT blocker_id, blocked_id, created_at FROM card_links \
             ORDER BY created_at, blocker_id, blocked_id",
        )
        .unwrap();
    stmt.query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap()
}

/// A second board with one list and card, so "cross board" is reachable.
fn seed_foreign_card(db: &Path) -> &'static str {
    let conn = Connection::open(db).unwrap();
    conn.execute_batch(&format!(
        r#"
INSERT INTO boards(id, name, position, created_at, updated_at)
    VALUES ('b2', 'Other', 1, '{NOW}', '{NOW}');
INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at)
    VALUES ('l9', 'b2', 'To-Do', 'active', 1, '{NOW}', '{NOW}');
INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at)
    VALUES ('1797000000000000009', 'b2', 'l9', 'Foreign', '', 1, '{NOW}', '{NOW}');
"#
    ))
    .unwrap();
    "1797000000000000009"
}

#[tokio::test]
async fn links_add_and_remove_write_one_row_and_answer_the_refreshed_card() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";
    let second = "1797000000000000002";
    let third = "1797000000000000003";
    // The seed already has `first` blocking `second`.
    assert_eq!(
        link_rows(&db),
        vec![(first.to_string(), second.to_string(), NOW.to_string())]
    );

    // `add` records that `third` blocks `second` and answers the card of
    // `card_id`, the blocked side.
    let (status, headers, bytes) = post_json(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":"{second}","blocker_id":"{third}","action":"add"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    // Only `ok` and the detail card: `runs`/`workspace` are not echoed.
    assert_eq!(keys_in_order(&response), ["ok", "card"]);
    assert_eq!(response["ok"], true);
    let card = &response["card"];
    assert_eq!(
        keys_in_order(card),
        [
            "id",
            "title",
            "description",
            "comment_count",
            "list_id",
            "list_name",
            "position",
            "index",
            "done",
            "has_session",
            "session_id",
            "labels",
            "body_html",
            "comments",
            "checklists",
            "attachments",
            "blocked_by",
            "blocks",
            "active",
            "last_run_status"
        ]
    );
    // Both blockers, oldest link first, in the `LinkRef` shape.
    let links = card["blocked_by"].as_array().unwrap();
    let ids: Vec<&str> = links
        .iter()
        .map(|link| link["id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, [first, third]);
    assert_eq!(
        keys_in_order(&links[1]),
        ["id", "title", "list_name", "done"]
    );
    assert_eq!(links[1]["title"], "Third");
    assert_eq!(links[1]["list_name"], "Done");
    assert_eq!(links[1]["done"], true);
    assert_eq!(card["blocks"], serde_json::json!([]));
    // The response card is the one the read route returns.
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={second}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(response["card"], detail["card"]);

    // The row landed with a fresh `…Z` stamp; no card timestamp moved.
    let rows = link_rows(&db);
    assert_eq!(rows.len(), 2);
    assert_eq!((rows[1].0.as_str(), rows[1].1.as_str()), (third, second));
    assert_fresh_timestamp(&rows[1].2);
    assert_eq!(edited_card_row(&db, second).2, NOW);
    assert_eq!(edited_card_row(&db, third).2, NOW);

    // A repeated add is `INSERT OR IGNORE`: same row, same stamp.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":" {second} ","blocker_id":"{third}","action":" ADD "}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(link_rows(&db), rows);

    // `remove` drops exactly that edge and answers the card again.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":"{second}","blocker_id":"{third}","action":"remove"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(response["card"]["blocked_by"][0]["id"], first);
    assert_eq!(response["card"]["blocked_by"].as_array().unwrap().len(), 1);
    assert_eq!(
        link_rows(&db),
        vec![(first.to_string(), second.to_string(), NOW.to_string())]
    );

    // Removing an edge that is not there is still a 200, and writes nothing.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":"{second}","blocker_id":"{third}","action":"remove"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        link_rows(&db),
        vec![(first.to_string(), second.to_string(), NOW.to_string())]
    );
}

#[tokio::test]
async fn links_add_parks_blocked_triggered_card_in_queue() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    Connection::open(&db)
        .unwrap()
        .execute_batch(&format!(
            "INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) \
             VALUES ('l4', 'b1', 'Queue', 'active', 4, '{NOW}', '{NOW}');"
        ))
        .unwrap();
    let app = app_for(&db);
    let second = "1797000000000000002";
    let third = "1797000000000000003";

    // `second` is triggered and already blocked by `first`; adding `third` as a
    // blocker triggers the link route's parking move and returns the refreshed detail.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":"{second}","blocker_id":"{third}","action":"add"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(response["card"]["list_id"], "l4");
    assert_eq!(response["card"]["list_name"], "Queue");
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={second}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(response["card"], detail["card"]);
    assert_eq!(detail["card"]["list_id"], "l4");
    assert_eq!(detail["card"]["list_name"], "Queue");
}

#[tokio::test]
async fn links_post_reports_errors_and_writes_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let foreign = seed_foreign_card(&db);
    let app = app_for(&db);
    let first = "1797000000000000001";
    let second = "1797000000000000002";
    let third = "1797000000000000003";
    let seeded = link_rows(&db);

    // The three fields are type-checked strictly, so a number, bool or null, a
    // blank id and a bad action share one refusal.
    for body in [
        format!(r#"{{"card_id":"{second}","blocker_id":"{first}"}}"#),
        format!(r#"{{"card_id":"{second}","blocker_id":"{first}","action":"frobnicate"}}"#),
        format!(r#"{{"card_id":"{second}","blocker_id":"{first}","action":"adds"}}"#),
        format!(r#"{{"card_id":"{second}","blocker_id":"{first}","action":true}}"#),
        format!(r#"{{"card_id":"{second}","blocker_id":"{first}","action":[]}}"#),
        format!(r#"{{"card_id":12,"blocker_id":"{first}","action":"add"}}"#),
        format!(r#"{{"card_id":null,"blocker_id":"{first}","action":"add"}}"#),
        format!(r#"{{"blocker_id":"{first}","action":"add"}}"#),
        format!(r#"{{"card_id":"{second}","action":"add"}}"#),
        format!(r#"{{"card_id":"   ","blocker_id":"{first}","action":"add"}}"#),
        format!(r#"{{"card_id":"{second}","blocker_id":"","action":"add"}}"#),
        format!(r#"{{"card_id":"{second}","blocker_id":["x"],"action":"add"}}"#),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/links", &body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "body {body}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "invalid request"}"#,
            "body {body}"
        );
    }

    // An unknown or malformed id is `unknown card` on either side.
    for body in [
        format!(r#"{{"card_id":"nope2","blocker_id":"{first}","action":"add"}}"#),
        format!(r#"{{"card_id":"{second}","blocker_id":"nope2","action":"add"}}"#),
        format!(r#"{{"card_id":"{second}","blocker_id":"nope2","action":"remove"}}"#),
        // A dot or 129 characters breaks the id pattern.
        format!(r#"{{"card_id":"1.5","blocker_id":"{first}","action":"add"}}"#),
        format!(
            r#"{{"card_id":"{}","blocker_id":"{first}","action":"add"}}"#,
            "9".repeat(129)
        ),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/links", &body, None, None).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "body {body}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "unknown card"}"#,
            "body {body}"
        );
    }

    // A self link is refused before either card is resolved, so equal ids that
    // exist nowhere are still a 409.
    for card in [second, "nope2"] {
        let body = format!(r#"{{"card_id":"{card}","blocker_id":"{card}","action":"add"}}"#);
        let (status, _, bytes) = post_json(&app, "/api/kanban/links", &body, None, None).await;
        assert_eq!(status, StatusCode::CONFLICT, "body {body}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "self link"}"#,
            "body {body}"
        );
    }

    // Another board is refused on both actions.
    for action in ["add", "remove"] {
        let (status, _, bytes) = post_json(
            &app,
            "/api/kanban/links",
            &format!(r#"{{"card_id":"{first}","blocker_id":"{foreign}","action":"{action}"}}"#),
            None,
            None,
        )
        .await;
        assert_eq!(status, StatusCode::CONFLICT, "action {action}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "cross board"}"#,
            "action {action}"
        );
    }

    // `first` blocks `second` in the seed: the reverse edge is a cycle, and so
    // is closing a two-hop chain.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":"{first}","blocker_id":"{second}","action":"add"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(String::from_utf8(bytes).unwrap(), r#"{"error": "cycle"}"#);
    // `second` blocks `third`, then `third` blocking `first` would loop back.
    let (status, _, _) = post_json(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":"{third}","blocker_id":"{second}","action":"add"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":"{first}","blocker_id":"{third}","action":"add"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(String::from_utf8(bytes).unwrap(), r#"{"error": "cycle"}"#);
    // Only the accepted hop was written.
    let mut expected = seeded.clone();
    expected.push((second.to_string(), third.to_string(), String::new()));
    let rows = link_rows(&db);
    assert_eq!(rows.len(), expected.len());
    assert_eq!(rows[0], expected[0]);
    assert_eq!((rows[1].0.as_str(), rows[1].1.as_str()), (second, third));

    // Non-object bodies and broken JSON take the shared body errors.
    let (status, _, bytes) = post_json(&app, "/api/kanban/links", "[]", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "Expected JSON object"}"#
    );
    let (status, _, bytes) = post_json(&app, "/api/kanban/links", "{", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "Invalid JSON body: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"}"#
    );
}

#[tokio::test]
async fn links_post_rejects_cross_origin_and_keeps_the_table() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let first = "1797000000000000001";
    let second = "1797000000000000002";
    let third = "1797000000000000003";
    let seeded = link_rows(&db);
    let rejection = r#"{"error": "cross-origin writes are not allowed"}"#;

    for body in [
        format!(r#"{{"card_id":"{second}","blocker_id":"{third}","action":"add"}}"#),
        format!(r#"{{"card_id":"{second}","blocker_id":"{first}","action":"remove"}}"#),
        // The origin gate runs before the body is parsed.
        "{not json".to_string(),
    ] {
        for (origin, host) in [
            (Some("http://evil.test"), Some("localhost:8788")),
            (Some("http://localhost:9999"), Some("localhost:8788")),
            (Some("http://localhost:8788"), None),
        ] {
            let (status, _, bytes) =
                post_json(&app, "/api/kanban/links", &body, origin, host).await;
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "origin {origin:?} body {body}"
            );
            assert_eq!(String::from_utf8(bytes).unwrap(), rejection);
        }
    }
    assert_eq!(link_rows(&db), seeded);

    // A same-origin write passes the gate.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":"{second}","blocker_id":"{third}","action":"add"}}"#),
        Some("http://localhost:8788"),
        Some("localhost:8788"),
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(link_rows(&db).len(), 2);

    // Non-POST methods keep the bare 404 of the fallback.
    for method in [
        Method::GET,
        Method::PUT,
        Method::PATCH,
        Method::DELETE,
        Method::OPTIONS,
    ] {
        let (status, headers, body) = send(&app, method.clone(), "/api/kanban/links").await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{method}");
        assert!(body.is_empty(), "{method} body");
        assert!(headers.get(header::CONTENT_TYPE).is_none(), "{method}");
    }
}

/// `POST /api/kanban/attachments`: a PNG upload stores
/// `<attachments_dir>/<id[:2]>/<id>` at `0600` under a `0700` dir, writes the
/// attachment row, and answers the frontend shape.
#[tokio::test]
async fn attachments_upload_stores_a_png() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    let png = b"\x89PNG\r\n\x1a\nimage-bytes";

    let (status, headers, bytes) = post_raw(
        &app,
        &format!("/api/kanban/attachments?card_id={card}&name=pic.png"),
        png,
        Some("image/png"),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");

    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["ok", "attachment"]);
    let attachment = &body["attachment"];
    assert_eq!(
        keys_in_order(attachment),
        ["id", "name", "is_image", "size_bytes", "url", "mime"]
    );
    assert_eq!(attachment["mime"], "image/png");
    let id = attachment["id"].as_str().unwrap().to_string();
    assert_eq!(id.len(), 19, "{id}");
    assert!(id.chars().all(|ch| ch.is_ascii_digit()), "{id}");
    assert_eq!(attachment["name"], "pic.png");
    assert_eq!(attachment["is_image"], true);
    assert_eq!(attachment["size_bytes"], png.len());
    assert_eq!(attachment["url"], format!("/api/kanban/attachment?id={id}"));
    // Serialized JSON spacing and key order are preserved, with the generated id in place.
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        format!(
            "{{\"ok\": true, \"attachment\": {{\"id\": \"{id}\", \"name\": \"pic.png\", \
             \"is_image\": true, \"size_bytes\": {}, \
             \"url\": \"/api/kanban/attachment?id={id}\", \"mime\": \"image/png\"}}}}",
            png.len()
        )
    );

    // `<attachments_dir>/<id[:2]>/<id>`: no extension, 0600 in a 0700 dir.
    let stored = attachments_root(&db).join(&id[..2]).join(&id);
    assert_eq!(std::fs::read(&stored).unwrap(), png);
    #[cfg(unix)]
    {
        assert_eq!(file_mode(&stored), 0o600);
        assert_eq!(file_mode(stored.parent().unwrap()), 0o700);
        // The attachments root is secured too, which a fresh store only reaches
        // through this route.
        assert_eq!(file_mode(&attachments_root(&db)), 0o700);
    }

    // `kind='file'`, empty `url` column, absolute `storage_path`, second `Z` stamp.
    let row = attachment_row(&db, &id);
    assert_eq!(row.0, card);
    assert_eq!(row.1, "pic.png");
    assert_eq!(row.2, "file");
    assert_eq!(row.3, "");
    assert_eq!(row.4, "image/png");
    assert_eq!(row.5, png.len() as i64);
    assert_eq!(row.6, stored.to_str().unwrap());
    assert_eq!(row.7.len(), 20, "{}", row.7);
    assert!(row.7.ends_with('Z'), "{}", row.7);

    // The card detail lists it with the same shape the upload answered.
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={card}")).await;
    assert_eq!(status, StatusCode::OK);
    let listed = detail["card"]["attachments"].as_array().unwrap();
    let found = listed
        .iter()
        .find(|item| item["id"] == id.as_str())
        .expect("uploaded attachment is listed");
    assert_eq!(
        *found,
        serde_json::json!({
            "id": id,
            "name": "pic.png",
            "is_image": true,
            "size_bytes": png.len(),
            "url": format!("/api/kanban/attachment?id={id}"),
            "mime": "image/png",
        })
    );
}

/// The stored MIME type is resolved from the name suffix first, so an unknown
/// binary stays generic while a `.txt` upload is `text/plain` without sniffing.
#[tokio::test]
async fn attachments_upload_unknown_binary_is_not_inline() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";

    let (status, _, bytes) = post_raw(
        &app,
        &format!("/api/kanban/attachments?card_id={card}&name=blob.bin"),
        b"\x00\x01\x02\x03",
        None,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    let id = body["attachment"]["id"].as_str().unwrap().to_string();
    assert_eq!(body["attachment"]["name"], "blob.bin");
    assert_eq!(body["attachment"]["is_image"], false);
    assert_eq!(attachment_row(&db, &id).4, "application/octet-stream");

    let (status, _, bytes) = post_raw(
        &app,
        &format!("/api/kanban/attachments?card_id={card}&name=notes.txt"),
        b"# notes\n",
        None,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    let id = body["attachment"]["id"].as_str().unwrap().to_string();
    assert_eq!(body["attachment"]["name"], "notes.txt");
    assert_eq!(body["attachment"]["is_image"], false);
    assert_eq!(attachment_row(&db, &id).4, "text/plain");
}

/// An extensionless upload name gets the suffix its `Content-Type` implies;
/// without a header the magic bytes pick the type but the name keeps no suffix.
#[tokio::test]
async fn attachments_upload_extensionless_names_use_the_content_type_suffix() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    let png = b"\x89PNG\r\n\x1a\nclipboard";

    let (status, _, bytes) = post_raw(
        &app,
        &format!("/api/kanban/attachments?card_id={card}&name=clipboard"),
        png,
        Some("image/png"),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    let id = body["attachment"]["id"].as_str().unwrap().to_string();
    assert_eq!(body["attachment"]["name"], "clipboard.png");
    assert_eq!(body["attachment"]["is_image"], true);
    assert_eq!(attachment_row(&db, &id).4, "image/png");

    // No header at all: the suffix stays off, the sniff still finds a PNG.
    let (status, _, bytes) = post_raw(
        &app,
        &format!("/api/kanban/attachments?card_id={card}&name=clipboard"),
        png,
        None,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    let id = body["attachment"]["id"].as_str().unwrap().to_string();
    assert_eq!(body["attachment"]["name"], "clipboard");
    assert_eq!(body["attachment"]["is_image"], true);
    assert_eq!(attachment_row(&db, &id).4, "image/png");

    // A non-raster header type stays out of the inline set, SVG included.
    let (status, _, bytes) = post_raw(
        &app,
        &format!("/api/kanban/attachments?card_id={card}&name=diagram"),
        b"<svg/>",
        Some("image/svg+xml"),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    let id = body["attachment"]["id"].as_str().unwrap().to_string();
    assert_eq!(body["attachment"]["name"], "diagram.svg");
    assert_eq!(body["attachment"]["is_image"], false);
    assert_eq!(attachment_row(&db, &id).4, "image/svg+xml");
    // The stored name is capped at 128 code points even when the guessed suffix
    // pushes it past that, so the extension itself is cut.
    let long_name = "a".repeat(120);
    let (status, _, bytes) = post_raw(
        &app,
        &format!("/api/kanban/attachments?card_id={card}&name={long_name}"),
        b"manifest",
        Some("application/manifest+json"),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    let id = body["attachment"]["id"].as_str().unwrap().to_string();
    assert_eq!(
        body["attachment"]["name"],
        format!("{}.webmani", "a".repeat(120))
    );
    assert_eq!(attachment_row(&db, &id).4, "application/manifest+json");
}

/// Filename sanitization: basename, control characters dropped, dot/space
/// stripping, 16-char extension and 120-char name caps.
#[tokio::test]
async fn attachments_upload_sanitizes_names() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    let long_name = format!("{}.png", "a".repeat(200));
    let long_ext = format!("file.{}", "x".repeat(20));

    for (query, expected) in [
        ("..%2F..%2FBadge.PNG", "Badge.PNG"),
        ("dir%5Csub%5Cpic.png", "pic.png"),
        ("a%01b%7f.txt", "ab.txt"),
        ("report...", "report"),
        ("%2E%2E%2F", "attachment"),
        ("%FF.png", "\u{fffd}.png"),
        (long_name.as_str(), &format!("{}.png", "a".repeat(116))),
        // The 16-character cap counts the dot, so 15 characters survive.
        (long_ext.as_str(), &format!("file.{}", "x".repeat(15))),
    ] {
        let (status, _, bytes) = post_raw(
            &app,
            &format!("/api/kanban/attachments?card_id={card}&name={query}"),
            b"bytes",
            None,
            None,
            None,
        )
        .await;
        assert_eq!(
            status,
            StatusCode::OK,
            "{query}: {}",
            String::from_utf8_lossy(&bytes)
        );
        let body: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(body["attachment"]["name"], *expected, "query {query}");
        let id = body["attachment"]["id"].as_str().unwrap();
        assert_eq!(attachment_row(&db, id).1, *expected, "row name {query}");
    }
}

/// The validation gates applied before writing, in order.
#[tokio::test]
async fn attachments_upload_reports_errors_and_writes_no_file() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    let required = r#"{"error": "card_id, name and file data are required"}"#;

    for (uri, body) in [
        (
            "/api/kanban/attachments?name=pic.png".to_string(),
            b"png".as_slice(),
        ),
        (format!("/api/kanban/attachments?card_id={card}"), b"png"),
        (
            format!("/api/kanban/attachments?card_id={card}&name=pic.png"),
            b"",
        ),
        (
            "/api/kanban/attachments?card_id=+&name=pic.png".to_string(),
            b"png",
        ),
        (
            "/api/kanban/attachments?card_id=%20%20&name=pic.png".to_string(),
            b"png",
        ),
    ] {
        let (status, _, bytes) = post_raw(&app, &uri, body, None, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{uri}");
        assert_eq!(String::from_utf8(bytes).unwrap(), required, "{uri}");
    }

    // The id pattern accepts only `[A-Za-z0-9_-]{1,128}`.
    for bad in ["a.b", "a%2Fb", &"9".repeat(129)] {
        let (status, _, bytes) = post_raw(
            &app,
            &format!("/api/kanban/attachments?card_id={bad}&name=pic.png"),
            b"png",
            None,
            None,
            None,
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "card {bad}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "invalid card_id"}"#,
            "card {bad}"
        );
    }

    // An unknown card is a 400, not a 404.
    let (status, _, bytes) = post_raw(
        &app,
        "/api/kanban/attachments?card_id=nope&name=pic.png",
        b"png",
        None,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "card nope not found"}"#
    );

    // Content-Length: unparseable or negative is 400 before any read.
    for length in ["abc", "-1"] {
        let (status, _, bytes) = post_raw_with_length(
            &app,
            &format!("/api/kanban/attachments?card_id={card}&name=pic.png"),
            b"png",
            length,
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "length {length}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "Invalid Content-Length header"}"#,
            "length {length}"
        );
    }

    // A positive length above `i64::MAX` is parsed as over the cap and answers
    // the 413, not an unparseable 400.
    let (status, _, bytes) = post_raw_with_length(
        &app,
        &format!("/api/kanban/attachments?card_id={card}&name=pic.png"),
        b"",
        "9223372036854775808",
    )
    .await;
    assert_eq!(status, StatusCode::PAYLOAD_TOO_LARGE);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "attachment exceeds the maximum allowed size (104857600 bytes)"}"#
    );

    // 413 uses the configured cap and never creates a file.
    let tiny = app_with_cap(&db, &belphegord::routes::static_dir(), 4);
    let (status, _, bytes) = post_raw(
        &tiny,
        &format!("/api/kanban/attachments?card_id={card}&name=pic.png"),
        b"12345",
        Some("image/png"),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::PAYLOAD_TOO_LARGE);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "attachment exceeds the maximum allowed size (4 bytes)"}"#
    );

    // Only the seeded attachment row exists, and no file reached the store.
    assert_eq!(attachment_count(&db), 1);
    assert_eq!(files_under(&attachments_root(&db)).len(), 0);
}

/// A foreign `Origin` is refused before the body or the database is touched.
#[tokio::test]
async fn attachments_upload_rejects_cross_origin_and_keeps_the_store_empty() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    let uri = format!("/api/kanban/attachments?card_id={card}&name=pic.png");
    let rejection = r#"{"error": "cross-origin writes are not allowed"}"#;

    for (origin, host) in [
        (Some("http://evil.test"), Some("localhost:8788")),
        (Some("http://localhost:9999"), Some("localhost:8788")),
        (Some("http://localhost:8788"), None),
    ] {
        let (status, _, bytes) =
            post_raw(&app, &uri, b"\x89PNG", Some("image/png"), origin, host).await;
        assert_eq!(status, StatusCode::FORBIDDEN, "origin {origin:?}");
        assert_eq!(String::from_utf8(bytes).unwrap(), rejection);
    }
    assert_eq!(attachment_count(&db), 1);
    assert_eq!(files_under(&attachments_root(&db)).len(), 0);

    // A same-origin write passes the gate.
    let (status, _, bytes) = post_raw(
        &app,
        &uri,
        b"\x89PNG",
        Some("image/png"),
        Some("http://localhost:8788"),
        Some("localhost:8788"),
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(attachment_count(&db), 2);
    assert_eq!(files_under(&attachments_root(&db)).len(), 1);
}

/// Only POST is routed here; every other method keeps the bare fallback 404.
#[tokio::test]
async fn attachments_route_is_post_only() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    for method in [
        Method::GET,
        Method::HEAD,
        Method::PUT,
        Method::PATCH,
        Method::DELETE,
        Method::OPTIONS,
    ] {
        let (status, headers, body) = send(
            &app,
            method.clone(),
            "/api/kanban/attachments?card_id=1&name=a.png",
        )
        .await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{method}");
        assert!(body.is_empty(), "{method} body");
        assert!(headers.get(header::CONTENT_TYPE).is_none(), "{method}");
    }
}

/// Store one attachment: bytes at `<attachments>/<id[:2]>/<id>` plus its row.
/// `data=None` leaves the row dangling (a missing file).
fn seed_attachment(
    db: &Path,
    id: &str,
    name: &str,
    kind: &str,
    mime: &str,
    size_bytes: i64,
    data: Option<&[u8]>,
) {
    let parent = attachments_root(db).join(&id[..2]);
    std::fs::create_dir_all(&parent).unwrap();
    let path = parent.join(id);
    if let Some(data) = data {
        std::fs::write(&path, data).unwrap();
    }
    let conn = Connection::open(db).unwrap();
    conn.execute(
        "INSERT INTO attachments \
            (id, card_id, name, kind, url, mime_type, size_bytes, storage_path, created_at) \
         VALUES (?1, '1797000000000000001', ?2, ?3, '', ?4, ?5, ?6, ?7)",
        rusqlite::params![
            id,
            name,
            kind,
            mime,
            size_bytes,
            path.to_str().unwrap(),
            NOW
        ],
    )
    .unwrap();
}

/// A raster image is served inline with the stored type, the exact bytes and a
/// `Content-Disposition` that carries both the ASCII and the RFC 5987 name.
#[tokio::test]
async fn attachment_get_serves_a_raster_inline() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let id = "1798000000000000001";
    let png = b"\x89PNG\r\n\x1a\nraster";
    seed_attachment(&db, id, "shot.png", "file", "image/png", 14, Some(png));

    let (status, headers, body) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, png);
    assert_eq!(headers.get(header::CONTENT_TYPE).unwrap(), "image/png");
    assert_eq!(headers.get(header::CONTENT_LENGTH).unwrap(), "14");
    assert_eq!(
        headers.get(header::CONTENT_DISPOSITION).unwrap(),
        "inline; filename=\"shot.png\"; filename*=UTF-8''shot.png"
    );
    assert_eq!(
        headers.get(header::X_CONTENT_TYPE_OPTIONS).unwrap(),
        "nosniff"
    );
    assert!(headers.get(header::CONTENT_SECURITY_POLICY).is_none());
    assert!(headers.get(header::CACHE_CONTROL).is_none());
}

/// PDF and plain text are native inline types too, and the stored media type's
/// parameters survive untouched.
#[tokio::test]
async fn attachment_get_serves_pdf_and_text_inline() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let pdf_id = "1798000000000000011";
    let text_id = "1798000000000000012";
    seed_attachment(
        &db,
        pdf_id,
        "doc.pdf",
        "file",
        "application/pdf",
        9,
        Some(b"%PDF-1.7\n"),
    );
    seed_attachment(
        &db,
        text_id,
        "charset.txt",
        "file",
        "text/plain; charset=utf-8",
        6,
        Some(b"hello\n"),
    );

    let (status, headers, body) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={pdf_id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, b"%PDF-1.7\n");
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/pdf"
    );
    assert!(
        headers
            .get(header::CONTENT_DISPOSITION)
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with("inline; filename=\"doc.pdf\"")
    );

    let (status, headers, body) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={text_id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, b"hello\n");
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "text/plain; charset=utf-8"
    );
    assert!(
        headers
            .get(header::CONTENT_DISPOSITION)
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with("inline")
    );
}

/// A `.wav` upload resolves to `audio/x-wav` and is still served inline.
#[tokio::test]
async fn attachment_get_serves_wav_inline() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let card = "1797000000000000001";
    let wav = b"RIFF\x24\x00\x00\x00WAVEfmt ";

    let (status, _, bytes) = post_raw(
        &app,
        &format!("/api/kanban/attachments?card_id={card}&name=clip.wav"),
        wav,
        None,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    let id = body["attachment"]["id"].as_str().unwrap();
    assert_eq!(attachment_row(&db, id).4, "audio/x-wav");

    let (status, headers, body) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, wav);
    assert_eq!(headers.get(header::CONTENT_TYPE).unwrap(), "audio/x-wav");
    assert!(
        headers
            .get(header::CONTENT_DISPOSITION)
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with("inline; filename=\"clip.wav\"")
    );
}

/// HTML, XHTML and SVG are inline only under the sandbox CSP, with their real
/// type kept so the browser runs them in the opaque origin.
#[tokio::test]
async fn attachment_get_sandboxes_active_content() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    for (index, (name, mime)) in [
        ("page.html", "text/html"),
        ("page.xhtml", "application/xhtml+xml"),
        ("icon.svg", "image/svg+xml"),
    ]
    .into_iter()
    .enumerate()
    {
        let id = format!("179800000000000002{index}");
        seed_attachment(&db, &id, name, "file", mime, 7, Some(b"<h1>x</h1>"));
        let (status, headers, body) = send(
            &app,
            Method::GET,
            &format!("/api/kanban/attachment?id={id}"),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{mime}");
        assert_eq!(body, b"<h1>x</h1>", "{mime}");
        assert_eq!(headers.get(header::CONTENT_TYPE).unwrap(), mime, "{mime}");
        assert_eq!(
            headers.get(header::CONTENT_SECURITY_POLICY).unwrap(),
            "sandbox allow-scripts allow-popups",
            "{mime}"
        );
        assert!(
            headers
                .get(header::CONTENT_DISPOSITION)
                .unwrap()
                .to_str()
                .unwrap()
                .starts_with("inline;"),
            "{mime}"
        );
    }
}

/// `download=1` forces the classic download: active content is downgraded to
/// `application/octet-stream` and the CSP is dropped.
#[tokio::test]
async fn attachment_get_download_forces_a_download() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let id = "1798000000000000031";
    let png_id = "1798000000000000032";
    seed_attachment(
        &db,
        id,
        "page.html",
        "file",
        "text/html",
        7,
        Some(b"<h1>x</h1>"),
    );
    seed_attachment(
        &db,
        png_id,
        "shot.png",
        "file",
        "image/png",
        14,
        Some(b"\x89PNG\r\n\x1a\nraster"),
    );

    let (status, headers, body) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={id}&download=1"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, b"<h1>x</h1>");
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/octet-stream"
    );
    assert_eq!(
        headers.get(header::CONTENT_DISPOSITION).unwrap(),
        "attachment; filename=\"page.html\"; filename*=UTF-8''page.html"
    );
    assert!(headers.get(header::CONTENT_SECURITY_POLICY).is_none());

    let (status, headers, _body) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={png_id}&download=1"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(headers.get(header::CONTENT_TYPE).unwrap(), "image/png");
    assert!(
        headers
            .get(header::CONTENT_DISPOSITION)
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with("attachment;")
    );
}

/// A JSON attachment lands on the preview page: escaped `<pre>`, the forced
/// download link, `no-store` and `nosniff`, and no `Content-Disposition`.
#[tokio::test]
async fn attachment_get_previews_text_on_a_page() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let id = "1798000000000000041";
    let data = br#"{"a": "<hi>"}"#;
    seed_attachment(
        &db,
        id,
        "data.json",
        "file",
        "application/json",
        data.len() as i64,
        Some(data),
    );

    let (status, headers, body) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "text/html; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    assert_eq!(
        headers.get(header::X_CONTENT_TYPE_OPTIONS).unwrap(),
        "nosniff"
    );
    assert!(headers.get(header::CONTENT_DISPOSITION).is_none());
    let page = String::from_utf8(body).unwrap();
    assert!(
        page.contains("<pre>{&quot;a&quot;: &quot;&lt;hi&gt;&quot;}</pre>"),
        "{page}"
    );
    assert!(page.contains(&format!(
        "href=\"/api/kanban/attachment?id={id}&amp;download=1\""
    )));
    assert!(page.contains("<span class=\"pill\">application/json</span>"));
    assert!(!page.contains("Preview truncated"));
}

/// A binary without a preview gets the filename/MIME/size page and the
/// no-inline-preview note.
#[tokio::test]
async fn attachment_get_previews_a_binary_on_a_page() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let id = "1798000000000000051";
    seed_attachment(
        &db,
        id,
        "archive.zip",
        "file",
        "application/zip",
        3,
        Some(b"PK\x03"),
    );

    let (status, headers, body) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "text/html; charset=utf-8"
    );
    let page = String::from_utf8(body).unwrap();
    assert!(page.contains("<h1>archive.zip</h1>"));
    assert!(page.contains("<span class=\"pill\">application/zip</span>"));
    assert!(page.contains("<span class=\"pill\">3 B</span>"));
    assert!(page.contains("No inline preview is available for this file type."));
    assert!(!page.contains("<pre>"));
}

/// A text preview over 200_000 characters is cut and says so.
#[tokio::test]
async fn attachment_get_truncates_a_huge_text_preview() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let id = "1798000000000000061";
    let data = vec![b'x'; 200_005];
    seed_attachment(
        &db,
        id,
        "big.json",
        "file",
        "application/json",
        200_005,
        Some(&data),
    );

    let (status, _headers, body) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let page = String::from_utf8(body).unwrap();
    assert!(page.contains("Preview truncated — download the file to see all of it.</p>"));
    assert!(!page.contains(&"x".repeat(200_001)));
}

/// Truthy spellings force the download; false spellings and the legacy
/// `inline=1` alias do not.
#[tokio::test]
async fn attachment_get_reads_the_download_flag() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let id = "1798000000000000071";
    seed_attachment(
        &db,
        id,
        "shot.png",
        "file",
        "image/png",
        14,
        Some(b"\x89PNG\r\n\x1a\nraster"),
    );

    for (extra, inline) in [
        ("&download=true", false),
        ("&download=yes", false),
        ("&download=on", false),
        ("&download=1", false),
        ("&download=0", true),
        ("&download=false", true),
        ("&download=off", true),
        ("&download=no", true),
        ("&inline=1", true),
        ("&inline=1&download=1", false),
    ] {
        let (status, headers, _body) = send(
            &app,
            Method::GET,
            &format!("/api/kanban/attachment?id={id}{extra}"),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{extra}");
        let disposition = headers
            .get(header::CONTENT_DISPOSITION)
            .unwrap()
            .to_str()
            .unwrap();
        let expected = if inline { "inline;" } else { "attachment;" };
        assert!(disposition.starts_with(expected), "{extra}: {disposition}");
    }
}

/// The rejection set: empty and traversal ids, unknown ids, the wrong kind, a
/// missing file and both size caps.
#[tokio::test]
async fn attachment_get_rejects_invalid_requests() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    for (uri, status, error) in [
        (
            "/api/kanban/attachment?id=".to_string(),
            StatusCode::BAD_REQUEST,
            "id is required",
        ),
        (
            "/api/kanban/attachment?id=../../etc/passwd".to_string(),
            StatusCode::BAD_REQUEST,
            "invalid attachment id",
        ),
        (
            // The id pattern accepts a plain slug, so it is a lookup miss.
            "/api/kanban/attachment?id=not-an-id".to_string(),
            StatusCode::NOT_FOUND,
            "attachment not found",
        ),
        (
            "/api/kanban/attachment?id=1799999999999999999".to_string(),
            StatusCode::NOT_FOUND,
            "attachment not found",
        ),
    ] {
        let (actual, _, body) = send(&app, Method::GET, &uri).await;
        assert_eq!(actual, status, "{uri}");
        assert_eq!(
            String::from_utf8(body).unwrap(),
            format!("{{\"error\": \"{error}\"}}"),
            "{uri}"
        );
    }

    // `kind='link'` and a dangling `storage_path` are both a plain miss.
    seed_attachment(&db, "1798000000000000081", "link.md", "link", "", 0, None);
    seed_attachment(
        &db,
        "1798000000000000082",
        "missing.txt",
        "file",
        "text/plain",
        0,
        None,
    );
    for id in ["1798000000000000081", "1798000000000000082"] {
        let (status, _, body) = send(
            &app,
            Method::GET,
            &format!("/api/kanban/attachment?id={id}"),
        )
        .await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{id}");
        assert_eq!(
            String::from_utf8(body).unwrap(),
            r#"{"error": "attachment not found"}"#,
            "{id}"
        );
    }

    // Both caps answer as a 400: the row's stored size is checked before the
    // read, the file's real bytes after.
    let capped = app_with_cap(&db, &belphegord::routes::static_dir(), 4);
    seed_attachment(&db, "1798000000000000083", "row.bin", "file", "", 5, None);
    seed_attachment(
        &db,
        "1798000000000000084",
        "file.bin",
        "file",
        "",
        0,
        Some(b"12345"),
    );
    for id in ["1798000000000000083", "1798000000000000084"] {
        let (status, _, body) = send(
            &capped,
            Method::GET,
            &format!("/api/kanban/attachment?id={id}"),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{id}");
        assert_eq!(
            String::from_utf8(body).unwrap(),
            r#"{"error": "attachment exceeds the maximum allowed size"}"#,
            "{id}"
        );
    }

    // `?id=%20<id>%20` is stripped before the lookup.
    let id = "1798000000000000085";
    seed_attachment(&db, id, "pad.png", "file", "image/png", 3, Some(b"png"));
    let (status, _, _) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id=%20{id}%20"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
}

/// Non-ASCII and quoted filenames produce a header-safe disposition: an ASCII
/// fallback plus the percent-encoded UTF-8 name.
#[tokio::test]
async fn attachment_get_escapes_the_disposition_filename() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let unicode_id = "1798000000000000091";
    let quoted_id = "1798000000000000092";
    seed_attachment(
        &db,
        unicode_id,
        "Option A — compact dark 1440×950.png",
        "file",
        "image/png",
        3,
        Some(b"png"),
    );
    seed_attachment(
        &db,
        quoted_id,
        "say \"hi\".png",
        "file",
        "image/png",
        3,
        Some(b"png"),
    );

    let (status, headers, _) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={unicode_id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_DISPOSITION).unwrap(),
        "inline; filename=\"Option A  compact dark 1440950.png\"; \
         filename*=UTF-8''Option%20A%20%E2%80%94%20compact%20dark%201440%C3%97950.png"
    );

    let (status, headers, _) = send(
        &app,
        Method::GET,
        &format!("/api/kanban/attachment?id={quoted_id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_DISPOSITION).unwrap(),
        "inline; filename=\"say \\\"hi\\\".png\"; \
         filename*=UTF-8''say%20%22hi%22.png"
    );
}

/// A board that cannot be opened answers the same 500 JSON as the read routes.
#[tokio::test]
async fn attachment_get_reports_a_missing_database() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("absent.sqlite3");
    let app = app_for(&db);

    let (status, headers, body) = send(
        &app,
        Method::GET,
        "/api/kanban/attachment?id=1798000000000000999",
    )
    .await;
    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    let error: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(keys_in_order(&error), ["error"]);
    assert!(
        error["error"]
            .as_str()
            .unwrap()
            .contains("board database unavailable"),
        "{error}"
    );
}

/// Only GET is routed; every other verb keeps the bare fallback 404.
#[tokio::test]
async fn attachment_route_is_get_only() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let id = "1798000000000000101";
    seed_attachment(&db, id, "shot.png", "file", "image/png", 14, Some(b"png"));

    for method in [
        Method::POST,
        Method::HEAD,
        Method::PUT,
        Method::DELETE,
        Method::OPTIONS,
    ] {
        let (status, headers, body) = send(
            &app,
            method.clone(),
            &format!("/api/kanban/attachment?id={id}"),
        )
        .await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{method}");
        assert!(body.is_empty(), "{method} body");
        assert!(headers.get(header::CONTENT_TYPE).is_none(), "{method}");
    }
}

fn post_raw_with_length<'a>(
    app: &'a Router,
    uri: &str,
    body: &'a [u8],
    length: &str,
) -> impl std::future::Future<Output = (StatusCode, HeaderMap, Vec<u8>)> + 'a {
    let request = Request::builder()
        .method(Method::POST)
        .uri(uri)
        .header(header::CONTENT_LENGTH, length)
        .body(Body::from(body.to_vec()))
        .unwrap();
    send_request(app, request)
}

/// `(card_id, name, kind, url, mime_type, size_bytes, storage_path, created_at)`
fn attachment_row(
    db: &Path,
    id: &str,
) -> (String, String, String, String, String, i64, String, String) {
    let conn = Connection::open(db).unwrap();
    conn.query_row(
        "SELECT card_id, name, kind, url, mime_type, size_bytes, storage_path, created_at \
         FROM attachments WHERE id = ?1",
        [id],
        |row| {
            Ok((
                row.get(0)?,
                row.get(1)?,
                row.get(2)?,
                row.get(3)?,
                row.get(4)?,
                row.get(5)?,
                row.get(6)?,
                row.get(7)?,
            ))
        },
    )
    .unwrap()
}

fn attachment_count(db: &Path) -> i64 {
    let conn = Connection::open(db).unwrap();
    conn.query_row("SELECT COUNT(*) FROM attachments", [], |row| row.get(0))
        .unwrap()
}

fn files_under(root: &Path) -> Vec<std::path::PathBuf> {
    let mut files = Vec::new();
    let Ok(entries) = std::fs::read_dir(root) else {
        return files;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            files.extend(files_under(&path));
        } else {
            files.push(path);
        }
    }
    files
}

#[cfg(unix)]
fn file_mode(path: &Path) -> u32 {
    use std::os::unix::fs::PermissionsExt;

    std::fs::metadata(path).unwrap().permissions().mode() & 0o777
}

/// Seed every bridge-side artifact the delete purge owns for `cid`, plus an
/// unrelated counterpart and a session log that must survive.
fn seed_delete_artifacts(db: &Path, cid: &str) {
    let state = db.parent().unwrap().join("state");
    let tasks = db.parent().unwrap().join("tasks");
    for dir in [
        state.join("reports"),
        state.join("verification"),
        state.join("runs").join(cid).join("session"),
        state.join("runs").join("other"),
        state.join("logs"),
        tasks.join(format!("repo-task-{cid}-wip")),
        tasks.join(format!("task-{cid}-slug")),
        tasks.join("unrelated-dir"),
    ] {
        std::fs::create_dir_all(dir).unwrap();
    }
    std::fs::write(
        state.join("reports").join(format!("{cid}_latest.json")),
        b"{}",
    )
    .unwrap();
    std::fs::write(state.join("reports").join(format!("{cid}.prs.json")), b"{}").unwrap();
    std::fs::write(state.join("reports").join("other_latest.json"), b"{}").unwrap();
    std::fs::write(
        state.join("verification").join(format!("{cid}.json")),
        b"{}",
    )
    .unwrap();
    std::fs::write(state.join("verification").join("other.json"), b"{}").unwrap();
    std::fs::write(
        state.join("prompt-overrides.json"),
        format!(
            r#"{{"version":1,"overrides":{{"unit":"keep"}},"cards":{{"{cid}":"trash","other":"keep"}}}}"#
        ),
    )
    .unwrap();
    std::fs::write(
        state.join("runs").join(cid).join("session/events.jsonl"),
        b"{}\n",
    )
    .unwrap();
    std::fs::write(state.join("runs").join("other/events.jsonl"), b"{}\n").unwrap();
    std::fs::write(tasks.join(format!("repo-task-{cid}-wip/file")), b"x").unwrap();
    std::fs::write(tasks.join(format!("task-{cid}-slug/file")), b"x").unwrap();
    std::fs::write(tasks.join("unrelated-dir/keep"), b"x").unwrap();
    std::fs::write(state.join("logs/ses_keep.jsonl"), b"{\"kept\":true}\n").unwrap();
}

fn delete_artifacts_exist(db: &Path, cid: &str) -> bool {
    let state = db.parent().unwrap().join("state");
    let tasks = db.parent().unwrap().join("tasks");
    state
        .join("reports")
        .join(format!("{cid}_latest.json"))
        .exists()
        && state
            .join("reports")
            .join(format!("{cid}.prs.json"))
            .exists()
        && state
            .join("verification")
            .join(format!("{cid}.json"))
            .exists()
        && state.join("runs").join(cid).exists()
        && tasks.join(format!("repo-task-{cid}-wip")).exists()
}

#[tokio::test]
async fn delete_card_removes_rows_attachment_and_artifacts_and_keeps_session_log() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let target = "1797000000000000002";
    let attachments = attachments_root(&db);
    let attachment_id = "1797000000000000040";
    let attachment_dir = attachments.join(&attachment_id[..2]);
    std::fs::create_dir_all(&attachment_dir).unwrap();
    let attachment_path = attachment_dir.join(attachment_id);
    std::fs::write(&attachment_path, b"png").unwrap();
    let outside = dir.path().join("outside.bin");
    std::fs::write(&outside, b"keep").unwrap();
    let conn = Connection::open(&db).unwrap();
    conn.execute(
        "UPDATE attachments SET storage_path = ?1 WHERE id = ?2",
        rusqlite::params![attachment_path.to_string_lossy(), attachment_id],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO attachments \
            (id, card_id, name, kind, url, mime_type, size_bytes, storage_path, created_at) \
         VALUES ('1797000000000000041', ?1, 'outside.bin', 'file', '', '', 4, ?2, ?3)",
        rusqlite::params![target, outside.to_string_lossy(), NOW],
    )
    .unwrap();
    drop(conn);
    seed_delete_artifacts(&db, target);
    let app = app_for(&db);

    let body = format!(r#"{{"card_id":"  {target}  ","unknown":"ignored"}}"#);
    let (status, headers, bytes) = post_json(&app, "/api/kanban/delete", &body, None, None).await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        format!(r#"{{"ok": true, "card_id": "{target}", "deleted": true}}"#)
    );

    let conn = Connection::open(&db).unwrap();
    for (table, column) in [
        ("cards", "id"),
        ("card_labels", "card_id"),
        ("comments", "card_id"),
        ("checklists", "card_id"),
        ("attachments", "card_id"),
    ] {
        let count: i64 = conn
            .query_row(
                &format!("SELECT COUNT(*) FROM {table} WHERE {column} = ?1"),
                [target],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(count, 0, "{table} cascade for {target}");
    }
    let items: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM checklist_items WHERE checklist_id = '1797000000000000030'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(items, 0);
    let links: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM card_links WHERE blocker_id = ?1 OR blocked_id = ?1",
            [target],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(links, 0);
    let remaining: i64 = conn
        .query_row("SELECT COUNT(*) FROM cards", [], |row| row.get(0))
        .unwrap();
    assert_eq!(remaining, 2);
    let labels: i64 = conn
        .query_row("SELECT COUNT(*) FROM labels", [], |row| row.get(0))
        .unwrap();
    assert_eq!(labels, 1);
    drop(conn);

    assert!(!attachment_path.exists(), "owned attachment file removed");
    assert!(outside.exists(), "outside path must never be unlinked");
    assert!(!delete_artifacts_exist(&db, target));
    let state = dir.path().join("state");
    let tasks = dir.path().join("tasks");
    assert!(state.join("reports/other_latest.json").exists());
    assert!(state.join("verification/other.json").exists());
    assert!(state.join("runs/other/events.jsonl").exists());
    assert!(tasks.join("unrelated-dir/keep").exists());
    assert!(state.join("logs/ses_keep.jsonl").exists());
    let store: Value = serde_json::from_str(
        &std::fs::read_to_string(state.join("prompt-overrides.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(store["cards"], serde_json::json!({"other": "keep"}));
    assert_eq!(store["overrides"], serde_json::json!({"unit": "keep"}));
}

#[tokio::test]
async fn delete_card_missing_returns_404_without_purging_artifacts() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let missing = "1797000000000000999";
    seed_delete_artifacts(&db, missing);
    let prompt_before =
        std::fs::read(db.parent().unwrap().join("state/prompt-overrides.json")).unwrap();
    let app = app_for(&db);

    let body = format!(r#"{{"card_id":"{missing}"}}"#);
    let (status, _, bytes) = post_json(&app, "/api/kanban/delete", &body, None, None).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        format!(r#"{{"error": "card {missing} not found"}}"#)
    );
    assert_eq!(cards_count(&db), 3);
    assert!(delete_artifacts_exist(&db, missing));
    assert_eq!(
        std::fs::read(db.parent().unwrap().join("state/prompt-overrides.json")).unwrap(),
        prompt_before
    );
}

#[tokio::test]
async fn delete_card_enforces_field_body_origin_and_method_rules() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let target = "1797000000000000002";
    seed_delete_artifacts(&db, target);
    let app = app_for(&db);

    let mut cases = vec![
        (String::new(), StatusCode::BAD_REQUEST, "card_id is required".to_string()),
        ("{}".to_string(), StatusCode::BAD_REQUEST, "card_id is required".to_string()),
        (
            r#"{"card_id":"   "}"#.to_string(),
            StatusCode::BAD_REQUEST,
            "card_id is required".to_string(),
        ),
        (
            r#"{"card_id":null}"#.to_string(),
            StatusCode::BAD_REQUEST,
            "card_id is required".to_string(),
        ),
        (
            r#"{"card_id":false}"#.to_string(),
            StatusCode::BAD_REQUEST,
            "card_id is required".to_string(),
        ),
        (
            r#"{"card_id":[]}"#.to_string(),
            StatusCode::BAD_REQUEST,
            "card_id is required".to_string(),
        ),
        (
            "[]".to_string(),
            StatusCode::BAD_REQUEST,
            "Expected JSON object".to_string(),
        ),
        (
            r#"{"card_id":"bad/id"}"#.to_string(),
            StatusCode::BAD_REQUEST,
            "invalid card_id".to_string(),
        ),
        (
            format!(r#"{{"card_id":"{}"}}"#, "a".repeat(129)),
            StatusCode::BAD_REQUEST,
            "invalid card_id".to_string(),
        ),
        (
            r#"{"card_id":12}"#.to_string(),
            StatusCode::NOT_FOUND,
            "card 12 not found".to_string(),
        ),
        (
            r#"{"card_id":"1797000000000000999"}"#.to_string(),
            StatusCode::NOT_FOUND,
            "card 1797000000000000999 not found".to_string(),
        ),
        (
            "{not json".to_string(),
            StatusCode::BAD_REQUEST,
            "Invalid JSON body: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)".to_string(),
        ),
    ];
    for (body, expected_status, expected_error) in cases.drain(..) {
        let (status, _, bytes) = post_json(&app, "/api/kanban/delete", &body, None, None).await;
        assert_eq!(status, expected_status, "body {body:?}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            format!(r#"{{"error": "{expected_error}"}}"#),
            "body {body:?}"
        );
    }

    let payload = format!(r#"{{"card_id":"{target}"}}"#);
    let rejection = r#"{"error": "cross-origin writes are not allowed"}"#;
    for body in [payload.as_str(), "{not json"] {
        for (origin, host) in [
            (Some("http://evil.test"), Some("localhost:8788")),
            (Some("http://localhost:9999"), Some("localhost:8788")),
            (Some("http://localhost:8788"), None),
        ] {
            let (status, _, bytes) =
                post_json(&app, "/api/kanban/delete", body, origin, host).await;
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "origin {origin:?} body {body}"
            );
            assert_eq!(String::from_utf8(bytes).unwrap(), rejection);
        }
    }

    // Chunked framing declares no Content-Length, so the body reads as `{}`.
    let (status, _, bytes) = send_request(
        &app,
        Request::builder()
            .method(Method::POST)
            .uri("/api/kanban/delete")
            .header(header::CONTENT_TYPE, "application/json")
            .header(header::TRANSFER_ENCODING, "chunked")
            .body(Body::from(payload))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "card_id is required"}"#
    );

    for method in [
        Method::GET,
        Method::HEAD,
        Method::PUT,
        Method::PATCH,
        Method::DELETE,
        Method::OPTIONS,
    ] {
        let (status, headers, body) = send(&app, method.clone(), "/api/kanban/delete").await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{method}");
        assert!(body.is_empty(), "{method} body");
        assert!(headers.get(header::CONTENT_TYPE).is_none(), "{method}");
    }

    assert_eq!(cards_count(&db), 3);
    assert!(delete_artifacts_exist(&db, target));
    let store: Value = serde_json::from_str(
        &std::fs::read_to_string(db.parent().unwrap().join("state/prompt-overrides.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(store["cards"][target], "trash");
}

#[tokio::test]
async fn missing_database_is_a_500_json_error() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("absent.sqlite3");
    let app = app_for(&db);

    let (status, body) = get_json(&app, "/api/kanban/boards").await;
    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
    assert!(
        body["error"]
            .as_str()
            .unwrap()
            .contains("board database unavailable")
    );
    assert!(
        !db.exists(),
        "the read-only opener must not create the file"
    );

    // /health does not touch the DB at all.
    let (status, _) = get_json(&app, "/health").await;
    assert_eq!(status, StatusCode::OK);

    // The write route opens read-write without `CREATE`, so a missing board stays
    // missing: 500, and neither the file nor its directory is created.
    let missing_parent = dir.path().join("absent");
    let write_app = app_for(&missing_parent.join("board.sqlite3"));
    let (status, _, bytes) = post_json(
        &write_app,
        "/api/kanban/comments",
        r#"{"card_id": "1797000000000000001", "text": "hi"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
    assert!(
        String::from_utf8(bytes)
            .unwrap()
            .contains("board database unavailable"),
        "a missing board is the same 500 as the read routes"
    );
    assert!(
        !missing_parent.exists(),
        "a write must not create the directory"
    );
    let (status, _, bytes) = post_json(
        &write_app,
        "/api/kanban/delete",
        r#"{"card_id": "1797000000000000001"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
    assert!(
        String::from_utf8(bytes)
            .unwrap()
            .contains("board database unavailable")
    );
    assert!(!missing_parent.exists());
}

/// Hermetic static tree: one text asset, one binary asset, plus a file *outside*
/// the root that a traversal attempt must not reach.
fn static_fixture(dir: &Path) -> std::path::PathBuf {
    let root = dir.join("static");
    std::fs::create_dir_all(&root).unwrap();
    std::fs::write(root.join("console.css"), "body { color: red }\n").unwrap();
    std::fs::write(root.join("blob.bin"), [0u8, 1, 2]).unwrap();
    std::fs::write(dir.join("secret.txt"), "outside the root").unwrap();
    root
}

#[tokio::test]
async fn entry_and_legacy_board_paths_redirect_to_kanban() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    for uri in ["/", "/ui", "/board", "/board/deep"] {
        let (status, headers, body) = send(&app, Method::GET, uri).await;
        assert_eq!(status, StatusCode::FOUND, "{uri}");
        assert_eq!(headers.get(header::LOCATION).unwrap(), "/kanban", "{uri}");
        assert_eq!(headers.get(header::CONTENT_LENGTH).unwrap(), "0", "{uri}");
        assert!(
            headers.get(header::CONTENT_TYPE).is_none(),
            "{uri} must not send a content type"
        );
        assert!(body.is_empty(), "{uri} must not send a body");
    }
    for uri in ["/board", "/board/deep"] {
        let (status, headers, body) = send(&app, Method::POST, uri).await;
        assert_eq!(status, StatusCode::FOUND, "POST {uri}");
        assert_eq!(
            headers.get(header::LOCATION).unwrap(),
            "/kanban",
            "POST {uri}"
        );
        assert_eq!(
            headers.get(header::CONTENT_LENGTH).unwrap(),
            "0",
            "POST {uri}"
        );
        assert!(body.is_empty(), "POST {uri} must not send a body");
    }
}

#[tokio::test]
async fn static_files_are_served_with_expected_content_types() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let root = static_fixture(dir.path());
    let app = app_for_static(&db, &root);

    let expected = std::fs::read(root.join("console.css")).unwrap();
    let (status, headers, body) = send(&app, Method::GET, "/static/console.css").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "text/css; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-cache");
    assert_eq!(
        headers.get(header::CONTENT_LENGTH).unwrap(),
        expected.len().to_string().as_str()
    );
    assert_eq!(body, expected);

    // Unknown suffixes fall back to application/octet-stream.
    let (status, headers, body) = send(&app, Method::GET, "/static/blob.bin").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/octet-stream"
    );
    assert_eq!(body, [0u8, 1, 2]);
}

#[tokio::test]
async fn static_traversal_and_misses_are_plain_404s() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let root = static_fixture(dir.path());
    let app = app_for_static(&db, &root);

    for uri in [
        "/static/nope.css",
        "/static/../secret.txt",
        "/static/../Cargo.toml",
        "/static/%2e%2e/Cargo.toml",
        "/static/%2e%2e%2fsecret.txt",
        "/static//etc/passwd",
        "/static/a%00b",
        "/static/",
    ] {
        let (status, headers, body) = send(&app, Method::GET, uri).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{uri}");
        assert_eq!(
            headers.get(header::CONTENT_TYPE).unwrap(),
            "text/plain; charset=utf-8",
            "{uri}"
        );
        assert_eq!(body, b"not found", "{uri}");
    }
}

#[tokio::test]
async fn root_icon_aliases_serve_the_static_target() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    for alias in [
        "/favicon.ico",
        "/favicon.svg",
        "/apple-touch-icon.png",
        "/site.webmanifest",
    ] {
        let (alias_status, alias_headers, alias_body) = send(&app, Method::GET, alias).await;
        let (status, headers, body) = send(&app, Method::GET, &format!("/static{alias}")).await;
        assert_eq!(alias_status, StatusCode::OK, "{alias}");
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            alias_headers.get(header::CONTENT_TYPE),
            headers.get(header::CONTENT_TYPE),
            "{alias} content type"
        );
        assert_eq!(
            alias_headers.get(header::CACHE_CONTROL).unwrap(),
            "no-cache"
        );
        assert_eq!(alias_body, body, "{alias} bytes");
    }
}

#[tokio::test]
async fn non_get_methods_get_a_bare_404() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let root = static_fixture(dir.path());
    let app = app_for_static(&db, &root);

    for uri in [
        "/",
        "/static/console.css",
        "/kanban",
        "/boards",
        "/prompts",
        "/settings",
    ] {
        for method in [
            Method::POST,
            Method::HEAD,
            Method::PUT,
            Method::PATCH,
            Method::DELETE,
            Method::OPTIONS,
        ] {
            let (status, headers, body) = send(&app, method.clone(), uri).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{method} {uri}");
            assert!(body.is_empty(), "{method} {uri} body");
            assert!(
                headers.get(header::CONTENT_TYPE).is_none(),
                "{method} {uri} content type"
            );
        }
    }
}

#[tokio::test]
async fn unmatched_posts_and_queryless_signed_routes_are_bare_404() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    for method in [Method::GET, Method::POST] {
        for uri in [
            "/webhook",
            "/anything/else",
            "/api/does-not-exist",
            "/access",
            "/proceed",
            "/setup",
            "/report",
        ] {
            let (status, headers, body) = send(&app, method.clone(), uri).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{method} {uri}");
            assert!(body.is_empty(), "{method} {uri} body");
            assert!(
                headers.get(header::CONTENT_TYPE).is_none(),
                "{method} {uri} content type"
            );
        }
    }
}

/// Expected rendered console HTML. The pill carries a `__VERSION__` token because
/// the served version depends on git metadata.
const KANBAN_HTML: &str = include_str!("fixtures/console/kanban.html");
const BOARDS_HTML: &str = include_str!("fixtures/console/boards.html");
const TOOLS_HTML: &str = include_str!("fixtures/console/tools.html");
const TASKS_HTML: &str = include_str!("fixtures/console/tasks.html");
const PROMPTS_HTML: &str = include_str!("fixtures/console/prompts.html");
const LOGS_HTML: &str = include_str!("fixtures/console/logs.html");

fn expected_console(fixture: &str) -> String {
    fixture.replace("__VERSION__", &belphegord::config::version())
}

#[tokio::test]
async fn console_pages_match_fixtures_byte_for_byte() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    // The repo checkout ships the built board bundle, so the static root here
    // carries it too and `/kanban` links its stylesheet.
    let root = dir.path().join("static");
    std::fs::create_dir_all(root.join("kanban/assets")).unwrap();
    std::fs::write(root.join("kanban/assets/app.css"), "body{}\n").unwrap();
    let app = app_for_static(&db, &root);

    for (uri, fixture) in [
        ("/kanban", KANBAN_HTML),
        ("/boards", BOARDS_HTML),
        ("/tools", TOOLS_HTML),
        ("/tasks", TASKS_HTML),
        ("/prompts", PROMPTS_HTML),
        ("/logs", LOGS_HTML),
    ] {
        let (status, headers, body) = send(&app, Method::GET, uri).await;
        let expected = expected_console(fixture);
        assert_eq!(status, StatusCode::OK, "{uri}");
        assert_eq!(
            headers.get(header::CONTENT_TYPE).unwrap(),
            "text/html; charset=utf-8",
            "{uri} content type"
        );
        assert!(
            headers.get(header::CACHE_CONTROL).is_none(),
            "{uri} must not send Cache-Control (console pages send none)"
        );
        assert_eq!(
            headers.get(header::CONTENT_LENGTH).unwrap(),
            expected.len().to_string().as_str(),
            "{uri} content length"
        );
        assert_eq!(String::from_utf8(body).unwrap(), expected, "{uri} body");
    }
}

/// The `/settings` page body: the bytes between the shell's `<main>` and its
/// `\n  </main>`.
const SETTINGS_BODY: &str = include_str!("../assets/settings.html");

#[tokio::test]
async fn settings_page_renders_body_in_the_shared_shell() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, headers, body) = send(&app, Method::GET, "/settings").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "text/html; charset=utf-8"
    );
    assert!(
        headers.get(header::CACHE_CONTROL).is_none(),
        "/settings must not send Cache-Control (console pages send none)"
    );
    assert_eq!(
        headers.get(header::CONTENT_LENGTH).unwrap(),
        body.len().to_string().as_str()
    );

    let page = String::from_utf8(body).unwrap();
    assert!(page.starts_with("<!doctype html>\n<html lang=\"en\">\n"));
    assert!(page.contains("<title>Belphegor Console · Settings</title>"));
    assert!(page.contains("<body data-page=\"settings\">"));
    assert!(page.contains("<a href=\"/settings\" class=\"active\">Settings</a>"));
    // The page body and both script tags are exact: the body asset is spliced
    // between the shell's `<main>` lines, and only the settings script follows
    // the shared `common.js`.
    let tail = concat!(
        "  <main>\n",
        "{body}",
        "\n  </main>\n</div>\n",
        "<script src=\"/static/common.js\" defer></script>\n",
        "<script src=\"/static/pages/settings.js\" defer></script>\n",
        "</body>\n</html>\n",
    );
    let expected_tail = tail.replace("{body}", SETTINGS_BODY);
    assert!(
        page.ends_with(&expected_tail),
        "/settings body must be exact"
    );
    assert_eq!(page.matches(SETTINGS_BODY).count(), 1);
}

#[tokio::test]
async fn kanban_stylesheet_link_follows_the_built_asset() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let root = dir.path().join("static");
    std::fs::create_dir_all(root.join("kanban/assets")).unwrap();
    std::fs::write(root.join("kanban/assets/app.css"), "body{}\n").unwrap();
    let app = app_for_static(&db, &root);

    let link = "  <link rel=\"stylesheet\" href=\"/static/kanban/assets/app.css\">\n";
    let (_, _, body) = send(&app, Method::GET, "/kanban").await;
    let with_asset = String::from_utf8(body).unwrap();
    assert!(with_asset.contains(link), "a built bundle must be linked");

    // No bundle yet: the page still renders, just without the stylesheet.
    std::fs::remove_dir_all(root.join("kanban")).unwrap();
    let (status, _, body) = send(&app, Method::GET, "/kanban").await;
    assert_eq!(status, StatusCode::OK);
    let without_asset = String::from_utf8(body).unwrap();
    assert_eq!(without_asset, with_asset.replacen(link, "", 1));
    assert!(!without_asset.contains("/static/kanban/assets/app.css"));
}

/// Create `path` with `bytes` and pin its mtime, so listing order is fixed.
fn write_with_mtime(path: &Path, bytes: &[u8], secs: u64) {
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(path, bytes).unwrap();
    set_mtime(path, secs);
}

/// Pin a file's (or directory's) mtime to `secs` after the epoch.
fn set_mtime(path: &Path, secs: u64) {
    let file = std::fs::File::open(path).unwrap();
    file.set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(secs))
        .unwrap();
}

/// `GET /api/tasks`: per-child directory sizes and mtimes, root files in the
/// total only, symlinks never followed.
#[cfg(unix)]
#[tokio::test]
async fn tasks_overview_sizes_real_dirs_and_skips_symlinks() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let tasks_root = dir.path().join("tasks");
    std::fs::create_dir_all(&tasks_root).unwrap();

    // a-task-1: one file, one nested file, plus two links that must not count.
    let alpha = tasks_root.join("a-task-1");
    std::fs::create_dir_all(alpha.join("nested")).unwrap();
    std::fs::write(alpha.join("one.txt"), b"12345").unwrap();
    std::fs::write(alpha.join("nested/two.bin"), b"1234567").unwrap();
    std::os::unix::fs::symlink(alpha.join("one.txt"), alpha.join("file-link")).unwrap();
    std::os::unix::fs::symlink("..", alpha.join("loop")).unwrap();
    set_mtime(&alpha, 1_000);

    // b-task-2: hidden and other-suffix files are task files, so they count.
    let beta = tasks_root.join("b-task-2");
    std::fs::create_dir_all(&beta).unwrap();
    std::fs::write(beta.join(".hidden"), b"xyz").unwrap();
    std::fs::write(beta.join("notes.md"), b"hi").unwrap();
    set_mtime(&beta, 2_000);

    // A root file counts toward the total only; a symlinked child is skipped.
    std::fs::write(tasks_root.join("orphan.jsonl"), b"root").unwrap();
    std::os::unix::fs::symlink(&alpha, tasks_root.join("rootlink")).unwrap();

    let app = app_for_ui(&db, &tasks_root, dir.path());
    let (status, body) = get_json(&app, "/api/tasks?force=1").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        keys_in_order(&body),
        ["root", "exists", "total_bytes", "count", "dirs"]
    );
    assert_eq!(
        body["root"],
        std::fs::canonicalize(&tasks_root)
            .unwrap()
            .to_string_lossy()
            .as_ref()
    );
    assert_eq!(body["exists"], true);
    assert_eq!(body["count"], 2);
    let dirs = body["dirs"].as_array().unwrap();
    let names: Vec<&str> = dirs
        .iter()
        .map(|entry| entry["name"].as_str().unwrap())
        .collect();
    assert_eq!(names, ["a-task-1", "b-task-2"], "dirs sort by name");
    for entry in dirs {
        assert_eq!(keys_in_order(entry), ["name", "size_bytes", "mtime"]);
    }
    assert_eq!(dirs[0]["size_bytes"], 12, "5 + 7, links skipped");
    assert_eq!(dirs[0]["mtime"], 1_000);
    assert_eq!(dirs[1]["size_bytes"], 5);
    assert_eq!(dirs[1]["mtime"], 2_000);
    assert_eq!(body["total_bytes"], 12 + 5 + 4, "root files count");
}

#[tokio::test]
async fn tasks_overview_reports_a_missing_root() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let missing = std::fs::canonicalize(dir.path()).unwrap().join("no-tasks");
    let app = app_for_ui(&db, &missing, dir.path());

    let (status, body) = get_json(&app, "/api/tasks").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["root"], missing.to_string_lossy().as_ref());
    assert_eq!(body["exists"], false);
    assert_eq!(body["total_bytes"], 0);
    assert_eq!(body["count"], 0);
    assert_eq!(body["dirs"], serde_json::json!([]));
}

/// `GET /api/logs` without `id`: `*.jsonl` only, newest first, thirty at most.
#[tokio::test]
async fn logs_list_recent_jsonl_newest_first_and_stop_at_30() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let state = dir.path().join("state");
    let logs = state.join("logs");
    std::fs::create_dir_all(&logs).unwrap();
    for index in 0..32u64 {
        write_with_mtime(&logs.join(format!("s{index:02}.jsonl")), b"{}\n", index);
    }
    // Never listed: other suffix, hidden name and a directory with a `.jsonl` name.
    write_with_mtime(&logs.join("notes.txt"), b"x", 100);
    write_with_mtime(&logs.join(".hidden"), b"x", 100);
    std::fs::create_dir_all(logs.join("dir.jsonl")).unwrap();

    let app = app_for_ui(&db, &dir.path().join("tasks"), &state);
    let (status, body) = get_json(&app, "/api/logs").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(keys_in_order(&body), ["recent_logs"]);
    let recent = body["recent_logs"].as_array().unwrap();
    assert_eq!(recent.len(), 30);
    let ids: Vec<&str> = recent
        .iter()
        .map(|log| log["session_id"].as_str().unwrap())
        .collect();
    assert_eq!(ids[0], "s31", "newest mtime first");
    assert_eq!(ids[29], "s02", "the two oldest fall off the limit");
    assert_eq!(
        keys_in_order(&recent[0]),
        ["session_id", "size_bytes", "mtime"]
    );
    assert_eq!(recent[0]["size_bytes"], 3);
    assert_eq!(recent[0]["mtime"], 31);
}

/// `GET /api/logs?id=`: tail default, cap, unparseable tail -> 200, missing log
/// -> 404, bad id -> 400.
#[tokio::test]
async fn logs_tail_uses_defaults_caps_and_reports_errors() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let state = dir.path().join("state");
    let logs = state.join("logs");
    std::fs::create_dir_all(&logs).unwrap();
    // CRLF and U+2028 both end a line.
    std::fs::write(logs.join("ses_one.jsonl"), "a\r\nb\u{2028}c\n").unwrap();
    // 1200 lines so the 1000-line cap is observable.
    let big: String = (1..=1200).map(|line| format!("l{line}\n")).collect();
    std::fs::write(logs.join("big.jsonl"), big).unwrap();
    // Invalid UTF-8 is decoded with replacement, never rejected.
    std::fs::write(logs.join("bad.jsonl"), b"ok\n\xff\xfe\n").unwrap();

    let app = app_for_ui(&db, &dir.path().join("tasks"), &state);
    let (status, body) = get_json(&app, "/api/logs?id=ses_one").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(keys_in_order(&body), ["session_id", "total_lines", "lines"]);
    assert_eq!(body["session_id"], "ses_one");
    assert_eq!(body["total_lines"], 3);
    assert_eq!(body["lines"], serde_json::json!(["a", "b", "c"]));

    for (query, expected) in [
        ("?id=ses_one&tail=2", serde_json::json!(["b", "c"])),
        ("?id=ses_one&tail=0", serde_json::json!(["c"])),
        ("?id=ses_one&tail=-5", serde_json::json!(["c"])),
        ("?id=ses_one&tail=nope", serde_json::json!(["a", "b", "c"])),
        // The id is stripped before the path is built.
        ("?id=%20ses_one%20&tail=1", serde_json::json!(["c"])),
    ] {
        let (status, body) = get_json(&app, &format!("/api/logs{query}")).await;
        assert_eq!(status, StatusCode::OK, "{query}");
        assert_eq!(body["session_id"], "ses_one", "{query}");
        assert_eq!(body["lines"], expected, "{query}");
    }

    let (status, body) = get_json(&app, "/api/logs?id=big&tail=5000").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["total_lines"], 1200);
    let lines = body["lines"].as_array().unwrap();
    assert_eq!(lines.len(), 1000, "min(1000, tail)");
    assert_eq!(lines[0], "l201");

    let (status, body) = get_json(&app, "/api/logs?id=bad").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["total_lines"], 2);
    assert_eq!(body["lines"][0], "ok");
    assert!(body["lines"][1].as_str().unwrap().starts_with('\u{fffd}'));

    let (status, body) = get_json(&app, "/api/logs?id=missing").await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(keys_in_order(&body), ["error"]);
    assert_eq!(body["error"], "Log not found: missing");

    // Only `[A-Za-z0-9_.-]+` ids are accepted, so no id reaches a path segment.
    for query in [
        "?id=..%2F..%2Fetc%2Fpasswd",
        "?id=a%2Fb",
        "?id=a%20b",
        "?id=%20",
    ] {
        let (status, body) = get_json(&app, &format!("/api/logs{query}")).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{query}");
        assert_eq!(body["error"], "Invalid session_id", "{query}");
    }

    // Dots alone still match the id pattern; they just name no log file.
    let (status, body) = get_json(&app, "/api/logs?id=..").await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(body["error"], "Log not found: ..");
}

/// A log symlink that leaves the logs directory is refused.
#[cfg(unix)]
#[tokio::test]
async fn logs_tail_refuses_a_symlink_out_of_the_logs_dir() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let state = dir.path().join("state");
    let logs = state.join("logs");
    std::fs::create_dir_all(&logs).unwrap();
    let outside = dir.path().join("outside.jsonl");
    std::fs::write(&outside, b"secret\n").unwrap();
    std::os::unix::fs::symlink(&outside, logs.join("escape.jsonl")).unwrap();

    let app = app_for_ui(&db, &dir.path().join("tasks"), &state);
    let (status, body) = get_json(&app, "/api/logs?id=escape").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "Invalid log path");
}

/// A dangling symlink resolves to its missing target: outside the logs dir it is
/// the same 400.
#[cfg(unix)]
#[tokio::test]
async fn logs_tail_refuses_a_dangling_symlink() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let state = dir.path().join("state");
    let logs = state.join("logs");
    std::fs::create_dir_all(&logs).unwrap();
    std::os::unix::fs::symlink(dir.path().join("missing.jsonl"), logs.join("dl.jsonl")).unwrap();

    let app = app_for_ui(&db, &dir.path().join("tasks"), &state);
    let (status, body) = get_json(&app, "/api/logs?id=dl").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "Invalid log path");
}

/// Symlinks are followed for listing: a linked `*.jsonl` inside the logs dir is
/// listed (target's size) and readable, and the outside link is listed too even
/// though reading it is refused.
#[cfg(unix)]
#[tokio::test]
async fn logs_list_and_read_follow_symlinked_logs() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let state = dir.path().join("state");
    let logs = state.join("logs");
    std::fs::create_dir_all(&logs).unwrap();
    write_with_mtime(&logs.join("ses_alpha.jsonl"), b"a\nb\nc\n", 10);
    std::os::unix::fs::symlink("ses_alpha.jsonl", logs.join("link.jsonl")).unwrap();

    let app = app_for_ui(&db, &dir.path().join("tasks"), &state);
    let (status, body) = get_json(&app, "/api/logs").await;
    assert_eq!(status, StatusCode::OK);
    let recent = body["recent_logs"].as_array().unwrap();
    let link = recent
        .iter()
        .find(|log| log["session_id"] == "link")
        .expect("a symlinked log is listed");
    assert_eq!(link["size_bytes"], 6, "the target's size, not the link's");
    assert_eq!(link["mtime"], 10);

    let (status, body) = get_json(&app, "/api/logs?id=link").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["session_id"], "link");
    assert_eq!(body["lines"], serde_json::json!(["a", "b", "c"]));
}

/// Both routes are `GET`-only JSON with the standard headers; a missing tree is
/// an empty result, not an error.
#[tokio::test]
async fn tasks_and_logs_are_get_only_json_with_json_headers() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for_ui(&db, &dir.path().join("tasks"), &dir.path().join("state"));

    for uri in ["/api/tasks", "/api/logs"] {
        let (status, headers, body) = send(&app, Method::GET, uri).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            headers.get(header::CONTENT_TYPE).unwrap(),
            "application/json; charset=utf-8"
        );
        assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
        assert!(!body.is_empty(), "{uri} answers JSON");
    }

    let (status, body) = get_json(&app, "/api/logs").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, serde_json::json!({"recent_logs": []}));

    // Every non-GET method gets a bare 404 here.
    for method in [
        Method::POST,
        Method::PUT,
        Method::PATCH,
        Method::DELETE,
        Method::HEAD,
    ] {
        for uri in ["/api/tasks", "/api/logs"] {
            let (status, _, body) = send(&app, method.clone(), uri).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{method} {uri}");
            assert!(body.is_empty(), "{method} {uri}");
        }
    }
}

// ------------------------------------------------------------------ settings

const EDITABLE_KEYS: [&str; 31] = [
    "BELPHEGOR_AGENT_PROVIDER",
    "BELPHEGOR_MAX_CONCURRENT",
    "BELPHEGOR_RUN_TIMEOUT",
    "BELPHEGOR_CONTEXT_ROTATE_TOKENS",
    "BELPHEGOR_REQUIRE_INTAKE",
    "BELPHEGOR_NOTIFY",
    "BELPHEGOR_MAX_ATTACHMENT_MB",
    "SSL_CERT_FILE",
    "BELPHEGOR_OPENCODE_MODEL",
    "BELPHEGOR_OPENCODE_AGENT",
    "BELPHEGOR_OPENCODE_BIN",
    "BELPHEGOR_RESEARCHER_MODEL",
    "BELPHEGOR_WORKER_MODEL",
    "BELPHEGOR_INTEGRATOR_MODEL",
    "BELPHEGOR_REVIEWER_MODEL",
    "BELPHEGOR_ORCHESTRATOR_MODEL",
    "BELPHEGOR_AUDITOR_MODEL",
    "BELPHEGOR_CLAUDE_MODEL",
    "CLAUDE_BIN",
    "BELPHEGOR_AGY_MODEL",
    "BELPHEGOR_AGY_AGENT",
    "BELPHEGOR_AGY_BIN",
    "OPENCODE_CONFIG",
    "BELPHEGOR_TASKS_ROOT",
    "BELPHEGOR_STATE_ROOT",
    "BELPHEGOR_REPOS_ROOT",
    "BELPHEGOR_REPOS",
    "BELPHEGOR_PROMPTS_FILE",
    "BELPHEGOR_BOARD_DB",
    "BELPHEGOR_BOARD_ATTACHMENTS",
    "BELPHEGOR_MODEL_CATALOG_TIMEOUT",
];

const VALUES_KEYS: [&str; 43] = [
    "BELPHEGOR_AGENT_PROVIDER",
    "BELPHEGOR_MAX_CONCURRENT",
    "BELPHEGOR_RUN_TIMEOUT",
    "BELPHEGOR_CONTEXT_ROTATE_TOKENS",
    "BELPHEGOR_REQUIRE_INTAKE",
    "BELPHEGOR_NOTIFY",
    "BELPHEGOR_MAX_ATTACHMENT_MB",
    "SSL_CERT_FILE",
    "BELPHEGOR_PORT",
    "BELPHEGOR_BIND",
    "BELPHEGOR_PUBLIC_URL",
    "BELPHEGOR_OPENCODE_MODEL",
    "BELPHEGOR_OPENCODE_AGENT",
    "BELPHEGOR_OPENCODE_BIN",
    "BELPHEGOR_RESEARCHER_MODEL",
    "BELPHEGOR_WORKER_MODEL",
    "BELPHEGOR_INTEGRATOR_MODEL",
    "BELPHEGOR_REVIEWER_MODEL",
    "BELPHEGOR_ORCHESTRATOR_MODEL",
    "BELPHEGOR_AUDITOR_MODEL",
    "BELPHEGOR_CLAUDE_MODEL",
    "CLAUDE_BIN",
    "BELPHEGOR_AGY_MODEL",
    "BELPHEGOR_AGY_AGENT",
    "BELPHEGOR_AGY_BIN",
    "OPENCODE_CONFIG",
    "BELPHEGOR_TRIGGER_LABEL",
    "BOT_USERNAME",
    "BELPHEGOR_BACKLOG_BUCKET",
    "BELPHEGOR_QUEUE_BUCKET",
    "BELPHEGOR_PLANNING_BUCKET",
    "BELPHEGOR_DEFAULT_BOARD_NAME",
    "BELPHEGOR_TASKS_ROOT",
    "BELPHEGOR_STATE_ROOT",
    "BELPHEGOR_REPOS_ROOT",
    "BELPHEGOR_REPOS",
    "BELPHEGOR_PROMPTS_FILE",
    "BELPHEGOR_BOARD_DB",
    "BELPHEGOR_BOARD_ATTACHMENTS",
    "BELPHEGOR_MODEL_CATALOG_TIMEOUT",
    "BELPHEGOR_CONFIG_FILE",
    "BELPHEGOR_VERSION",
    "BELPHEGOR_ENV_FILE",
];

const RESTART_KEYS: [&str; 14] = [
    "BELPHEGOR_BOARD_ATTACHMENTS",
    "BELPHEGOR_BOARD_DB",
    "BELPHEGOR_CONTEXT_ROTATE_TOKENS",
    "BELPHEGOR_MAX_ATTACHMENT_MB",
    "BELPHEGOR_MAX_CONCURRENT",
    "BELPHEGOR_NOTIFY",
    "BELPHEGOR_PROMPTS_FILE",
    "BELPHEGOR_REPOS",
    "BELPHEGOR_REPOS_ROOT",
    "BELPHEGOR_REQUIRE_INTAKE",
    "BELPHEGOR_RUN_TIMEOUT",
    "BELPHEGOR_STATE_ROOT",
    "BELPHEGOR_TASKS_ROOT",
    "SSL_CERT_FILE",
];

fn settings_env(pairs: &[(&str, &str)]) -> HashMap<String, String> {
    pairs
        .iter()
        .map(|(key, value)| (key.to_string(), value.to_string()))
        .collect()
}

/// No config file and no setting in env: every editable key is `""` in schema
/// order, `values` carries the 40 non-secret keys (derived three filled), both
/// secrets are `false`, and the 14 non-live restart keys are sorted.
#[tokio::test]
async fn settings_defaults_are_empty_and_keep_schema_order() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path().to_path_buf();
    let env = settings_env(&[("HOME", &home.display().to_string())]);
    // No BELPHEGOR_CONFIG_FILE/BELPHEGOR_ENV_FILE: the defaults resolve under HOME.
    let app = settings_app_for(&home.join(".config/belphegor/config.toml"), env);

    let (status, headers, bytes) = send(&app, Method::GET, "/api/settings").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    let editable: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&editable), EDITABLE_KEYS);
    for key in EDITABLE_KEYS {
        assert_eq!(editable[key], "", "{key}");
    }

    let (status, meta) = get_json(&app, "/api/settings/meta").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        keys_in_order(&meta),
        [
            "env_path",
            "config_path",
            "values",
            "secrets",
            "restart_keys"
        ]
    );
    let config_path = home.join(".config/belphegor/config.toml");
    let env_path = home.join(".config/belphegor/env");
    assert_eq!(meta["config_path"], config_path.display().to_string());
    assert_eq!(meta["env_path"], env_path.display().to_string());

    let values = &meta["values"];
    assert_eq!(keys_in_order(values), VALUES_KEYS);
    for key in VALUES_KEYS {
        match key {
            "BELPHEGOR_CONFIG_FILE" => assert_eq!(values[key], config_path.display().to_string()),
            "BELPHEGOR_ENV_FILE" => assert_eq!(values[key], env_path.display().to_string()),
            "BELPHEGOR_VERSION" => {
                assert_eq!(values[key], belphegord::config::version());
            }
            _ => assert_eq!(values[key], "", "{key}"),
        }
    }

    assert_eq!(
        keys_in_order(&meta["secrets"]),
        ["WEBHOOK_SECRET", "OPENCODE_CONFIG_CONTENT"]
    );
    assert_eq!(meta["secrets"]["WEBHOOK_SECRET"], false);
    assert_eq!(meta["secrets"]["OPENCODE_CONFIG_CONTENT"], false);

    let restart: Vec<&str> = meta["restart_keys"]
        .as_array()
        .unwrap()
        .iter()
        .map(|key| key.as_str().unwrap())
        .collect();
    assert_eq!(restart, RESTART_KEYS);
}

/// TOML wins over env per key, every kind decodes to its env-style string, and
/// keys the file omits still read the stripped env value.
#[tokio::test]
async fn settings_toml_overrides_env_and_decodes_each_kind() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(
        &config_file,
        r#"config_version = 1

[runtime]
max_concurrent = 5
require_intake = false
notify = "off"

[models]
opencode = ["m1", "m2"]

[board]
trigger_label = "triage"

[paths]
tasks_root = "/srv/tasks"

[pricing]
catalog_timeout = 2.5

[secrets]
opencode_config_content = "{\"providers\": {}}"

[extra]
CUSTOM_KEY = "custom"
"#,
    )
    .unwrap();
    let env = settings_env(&[
        ("BELPHEGOR_CONFIG_FILE", &config_file.display().to_string()),
        ("HOME", &dir.path().display().to_string()),
        // Conflicts: the file wins.
        ("BELPHEGOR_MAX_CONCURRENT", "9"),
        ("BELPHEGOR_NOTIFY", "auto"),
        ("BELPHEGOR_OPENCODE_MODEL", "env/model"),
        ("OPENCODE_CONFIG_CONTENT", "{\"env\": true}"),
        // File omitted: the env value (stripped) is used.
        ("BELPHEGOR_RUN_TIMEOUT", " 120 "),
        ("BELPHEGOR_AGENT_PROVIDER", "  claude  "),
        // Blanks only: the secret stays unset.
        ("WEBHOOK_SECRET", "   "),
    ]);
    let app = settings_app_for(&config_file, env);

    let (status, editable) = get_json(&app, "/api/settings").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(keys_in_order(&editable), EDITABLE_KEYS);
    for (key, expected) in [
        ("BELPHEGOR_MAX_CONCURRENT", "5"),
        ("BELPHEGOR_REQUIRE_INTAKE", "0"),
        ("BELPHEGOR_NOTIFY", "off"),
        ("BELPHEGOR_OPENCODE_MODEL", "m1,m2"),
        ("BELPHEGOR_TASKS_ROOT", "/srv/tasks"),
        ("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "2.5"),
        ("BELPHEGOR_RUN_TIMEOUT", "120"),
        ("BELPHEGOR_AGENT_PROVIDER", "claude"),
        ("BELPHEGOR_REPOS", ""),
    ] {
        assert_eq!(editable[key], expected, "{key}");
    }

    let (_, meta) = get_json(&app, "/api/settings/meta").await;
    let values = &meta["values"];
    assert_eq!(keys_in_order(values), VALUES_KEYS);
    // Read-only keys are in `values` only.
    assert_eq!(values["BELPHEGOR_TRIGGER_LABEL"], "triage");
    assert!(
        !editable
            .as_object()
            .unwrap()
            .contains_key("BELPHEGOR_TRIGGER_LABEL")
    );
    for key in EDITABLE_KEYS {
        assert_eq!(editable[key], values[key], "{key} agrees with values");
    }
    assert_eq!(
        meta["secrets"],
        serde_json::json!({"WEBHOOK_SECRET": false, "OPENCODE_CONFIG_CONTENT": true})
    );
}

/// Secret keys are status booleans; neither secret value reaches either body.
#[tokio::test]
async fn settings_secrets_are_status_only() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(
        &config_file,
        "[secrets]\nopencode_config_content = \"toml-opencode-secret-value\"\n",
    )
    .unwrap();
    let env = settings_env(&[
        ("BELPHEGOR_CONFIG_FILE", &config_file.display().to_string()),
        ("HOME", &dir.path().display().to_string()),
        ("WEBHOOK_SECRET", "env-hook-secret-value"),
    ]);
    let app = settings_app_for(&config_file, env);

    let (_, meta) = get_json(&app, "/api/settings/meta").await;
    assert_eq!(
        meta["secrets"],
        serde_json::json!({"WEBHOOK_SECRET": true, "OPENCODE_CONFIG_CONTENT": true})
    );
    // No secret key appears among the values at all.
    let values = meta["values"].as_object().unwrap();
    assert!(!values.contains_key("WEBHOOK_SECRET"));
    assert!(!values.contains_key("OPENCODE_CONFIG_CONTENT"));

    for uri in ["/api/settings", "/api/settings/meta"] {
        let (status, raw) = get(&app, uri).await;
        assert_eq!(status, StatusCode::OK);
        for secret in ["env-hook-secret-value", "toml-opencode-secret-value"] {
            assert!(!raw.contains(secret), "{uri} leaked {secret}: {raw}");
        }
    }

    // Neither secret set anywhere: both statuses are false.
    let unset_env = settings_env(&[("HOME", &dir.path().display().to_string())]);
    let unset = settings_app_for(&dir.path().join("absent.toml"), unset_env);
    let (_, meta) = get_json(&unset, "/api/settings/meta").await;
    assert_eq!(
        meta["secrets"],
        serde_json::json!({"WEBHOOK_SECRET": false, "OPENCODE_CONFIG_CONTENT": false})
    );
}

/// A broken file, and one with an invalid value type, both drop the whole TOML
/// map: env only, still `200`.
#[tokio::test]
async fn settings_invalid_toml_falls_back_to_env() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    let env = settings_env(&[
        ("BELPHEGOR_CONFIG_FILE", &config_file.display().to_string()),
        ("BELPHEGOR_AGENT_PROVIDER", "claude"),
        ("HOME", &dir.path().display().to_string()),
    ]);
    for contents in [
        "not toml [",
        // `port` is an int setting: one bad value empties the good `max_concurrent`.
        "[runtime]\nmax_concurrent = 4\nport = \"abc\"\n",
    ] {
        std::fs::write(&config_file, contents).unwrap();
        let app = settings_app_for(&config_file, env.clone());

        let (status, editable) = get_json(&app, "/api/settings").await;
        assert_eq!(status, StatusCode::OK, "{contents:?}");
        assert_eq!(keys_in_order(&editable), EDITABLE_KEYS, "{contents:?}");
        assert_eq!(editable["BELPHEGOR_AGENT_PROVIDER"], "claude");
        assert_eq!(editable["BELPHEGOR_MAX_CONCURRENT"], "", "{contents:?}");

        let (status, meta) = get_json(&app, "/api/settings/meta").await;
        assert_eq!(status, StatusCode::OK, "{contents:?}");
        assert_eq!(meta["config_path"], config_file.display().to_string());
        assert_eq!(
            meta["env_path"],
            dir.path()
                .join(".config/belphegor/env")
                .display()
                .to_string()
        );
        assert_eq!(keys_in_order(&meta["values"]), VALUES_KEYS);
        assert_eq!(meta["values"]["BELPHEGOR_MAX_CONCURRENT"], "");
        assert_eq!(meta["values"]["BELPHEGOR_AGENT_PROVIDER"], "claude");
        assert_eq!(
            meta["secrets"],
            serde_json::json!({"WEBHOOK_SECRET": false, "OPENCODE_CONFIG_CONTENT": false})
        );
    }
}

/// `/api/settings/meta` is GET-only; `/api/settings` now also takes the POST
/// write (the save contract gets its own tests below).
#[tokio::test]
async fn settings_meta_is_get_only_and_settings_takes_the_post() {
    let dir = tempfile::tempdir().unwrap();
    let env = settings_env(&[("HOME", &dir.path().display().to_string())]);
    let app = settings_app_for(&dir.path().join("absent.toml"), env);

    let (status, _) = get_json(&app, "/api/settings").await;
    assert_eq!(status, StatusCode::OK, "GET /api/settings");
    for method in [Method::PUT, Method::DELETE, Method::HEAD] {
        let (status, headers, body) = send(&app, method.clone(), "/api/settings").await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{method} /api/settings");
        assert!(body.is_empty(), "{method} /api/settings body");
        assert!(
            headers.get(header::CONTENT_TYPE).is_none(),
            "{method} /api/settings"
        );
    }

    let uri = "/api/settings/meta";
    let (status, _) = get_json(&app, uri).await;
    assert_eq!(status, StatusCode::OK, "GET {uri}");
    for method in [Method::POST, Method::PUT, Method::DELETE, Method::HEAD] {
        let (status, headers, body) = send(&app, method.clone(), uri).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{method} {uri}");
        assert!(body.is_empty(), "{method} {uri} body");
        assert!(
            headers.get(header::CONTENT_TYPE).is_none(),
            "{method} {uri}"
        );
    }
}

// ------------------------------------------------- settings POST / prompts

fn assert_json_headers(headers: &HeaderMap) {
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
}

fn assert_bare_404(status: StatusCode, headers: &HeaderMap, body: &[u8], label: &str) {
    assert_eq!(status, StatusCode::NOT_FOUND, "{label}");
    assert!(body.is_empty(), "{label} body");
    assert!(headers.get(header::CONTENT_TYPE).is_none(), "{label}");
}

/// The config path + env a temp settings tree uses.
fn settings_tree(dir: &Path, config: &str) -> (std::path::PathBuf, HashMap<String, String>) {
    let config_file = dir.join("config.toml");
    std::fs::write(&config_file, config).unwrap();
    let env = HashMap::from([
        ("HOME".to_string(), dir.display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            config_file.display().to_string(),
        ),
    ]);
    (config_file, env)
}

#[tokio::test]
async fn settings_post_writes_and_refreshes_the_editable_snapshot() {
    let dir = tempfile::tempdir().unwrap();
    let (config_file, env) = settings_tree(dir.path(), "[runtime]\nmax_concurrent = 2\n");
    let app = settings_app_for(&config_file, env);

    let body = r#"{"settings":{"BELPHEGOR_MAX_CONCURRENT":"7","BELPHEGOR_NOTIFY":"off"}}"#;
    let (status, headers, bytes) = post_json(&app, "/api/settings", body, None, None).await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let text = String::from_utf8(bytes).unwrap();
    assert_eq!(
        text,
        "{\"ok\": true, \"updated\": {\"BELPHEGOR_MAX_CONCURRENT\": \"7\", \
         \"BELPHEGOR_NOTIFY\": \"off\"}, \"restarting\": false, \
         \"restart_required\": true, \"restart_keys\": \
         [\"BELPHEGOR_MAX_CONCURRENT\", \"BELPHEGOR_NOTIFY\"]}"
    );
    let contents = std::fs::read_to_string(&config_file).unwrap();
    assert!(contents.contains("max_concurrent = 7"), "{contents}");
    assert!(contents.contains("notify = \"off\""), "{contents}");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            std::fs::metadata(&config_file)
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
    }

    // The refreshed snapshot feeds both GET routes.
    let (status, editable) = get_json(&app, "/api/settings").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(editable["BELPHEGOR_MAX_CONCURRENT"], "7");
    assert_eq!(editable["BELPHEGOR_NOTIFY"], "off");
    let (_, meta) = get_json(&app, "/api/settings/meta").await;
    assert_eq!(meta["values"]["BELPHEGOR_MAX_CONCURRENT"], "7");
    assert_eq!(meta["values"]["BELPHEGOR_NOTIFY"], "off");

    // An empty bool is falsy, not a validation error.
    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_REQUIRE_INTAKE":""}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(value["updated"]["BELPHEGOR_REQUIRE_INTAKE"], "0");
    let contents = std::fs::read_to_string(&config_file).unwrap();
    assert!(contents.contains("require_intake = false\n"), "{contents}");
    let (_, editable) = get_json(&app, "/api/settings").await;
    assert_eq!(editable["BELPHEGOR_REQUIRE_INTAKE"], "0");

    // `restart` only echoes truthiness; no config change is required.
    let (status, headers, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"restart":1,"settings":{}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let text = String::from_utf8(bytes).unwrap();
    assert_eq!(
        text,
        "{\"ok\": true, \"updated\": {}, \"restarting\": true, \
         \"restart_required\": false, \"restart_keys\": []}"
    );
    // The process is still serving.
    assert_eq!(get_json(&app, "/api/settings").await.0, StatusCode::OK);
}

#[tokio::test]
async fn settings_post_rejections_keep_the_config_bytes() {
    let dir = tempfile::tempdir().unwrap();
    let original = "[runtime]\nmax_concurrent = 2\n";
    let (config_file, env) = settings_tree(dir.path(), original);
    let app = settings_app_for(&config_file, env);

    for (body, error) in [
        (
            r#"{"settings":{"WEBHOOK_SECRET":"x"}}"#,
            "Setting 'WEBHOOK_SECRET' is not editable via UI",
        ),
        (
            r#"{"settings":{"BELPHEGOR_PORT":"9999"}}"#,
            "Setting 'BELPHEGOR_PORT' is not editable via UI",
        ),
        (
            r#"{"settings":{"NOPE":"x"}}"#,
            "Setting 'NOPE' is not editable via UI",
        ),
        (
            r#"{"settings":{"BELPHEGOR_NOTIFY":"auto\nx"}}"#,
            "Setting 'BELPHEGOR_NOTIFY' must be single-line",
        ),
        (
            r#"{"settings":{"BELPHEGOR_MAX_CONCURRENT":"0"}}"#,
            "BELPHEGOR_MAX_CONCURRENT must be at least 1",
        ),
        (r#"[]"#, "Expected JSON object with 'settings'"),
        ("{}", "Expected JSON object with 'settings'"),
        (r#"{"settings":[]}"#, "Expected JSON object with 'settings'"),
    ] {
        let (status, headers, bytes) = post_json(&app, "/api/settings", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        assert_json_headers(&headers);
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(keys_in_order(&value), ["error"], "{body}");
        assert_eq!(value["error"], error, "{body}");
    }

    // Raw `json.loads` errors carry no `Invalid JSON body:` prefix here.
    for (body, error) in [
        (
            "{not json",
            "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
        ("", "Expecting value: line 1 column 1 (char 0)"),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/settings", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body:?}");
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["error"], error, "{body:?}");
    }

    assert_eq!(std::fs::read_to_string(&config_file).unwrap(), original);

    // A rejected write never creates a missing config file.
    let missing = dir.path().join("missing.toml");
    let env = HashMap::from([(
        "BELPHEGOR_CONFIG_FILE".to_string(),
        missing.display().to_string(),
    )]);
    let app = settings_app_for(&missing, env);
    let (status, _, _) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"WEBHOOK_SECRET":"x"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert!(!missing.exists());
}

#[tokio::test]
async fn settings_post_seeds_a_missing_config_from_the_legacy_env() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    let env_file = dir.path().join("env");
    std::fs::write(
        &env_file,
        "BELPHEGOR_MAX_CONCURRENT=5\nBELPHEGOR_RUN_TIMEOUT=1800\n",
    )
    .unwrap();
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            config_file.display().to_string(),
        ),
        (
            "BELPHEGOR_ENV_FILE".to_string(),
            env_file.display().to_string(),
        ),
    ]);
    let app = settings_app_for(&config_file, env);

    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_MAX_CONCURRENT":"7"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{:?}",
        String::from_utf8_lossy(&bytes)
    );
    assert!(config_file.is_file());
    let contents = std::fs::read_to_string(&config_file).unwrap();
    assert!(contents.contains("max_concurrent = 7"), "{contents}");
    assert!(contents.contains("run_timeout = 1800"), "{contents}");
    let (_, editable) = get_json(&app, "/api/settings").await;
    assert_eq!(editable["BELPHEGOR_MAX_CONCURRENT"], "7");
    assert_eq!(editable["BELPHEGOR_RUN_TIMEOUT"], "1800");
}

#[tokio::test]
async fn settings_post_is_uncapped_and_ignores_origin() {
    let dir = tempfile::tempdir().unwrap();
    let (config_file, env) = settings_tree(dir.path(), "[runtime]\nmax_concurrent = 2\n");
    let app = settings_app_for(&config_file, env);

    // `rfile.read(length)` with no 1 MiB cap: a larger body still parses.
    let body = format!(
        "{{\"settings\":{{}},\"pad\":\"{}\"}}",
        "x".repeat(1024 * 1024 + 64)
    );
    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        &body,
        Some("http://evil.test"),
        Some("localhost:8787"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        keys_in_order(&value),
        [
            "ok",
            "updated",
            "restarting",
            "restart_required",
            "restart_keys"
        ]
    );
    assert_eq!(value["updated"], serde_json::json!({}));
    assert_eq!(value["restarting"], false);
}

#[tokio::test]
async fn settings_live_overrides_persist_in_sqlite_and_reload_from_get() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(
        &config_file,
        "[runtime]\nagent_provider = \"opencode\"\n\n[models]\nopencode = [\"base/model\"]\n",
    )
    .unwrap();
    let db = dir.path().join("board.sqlite3");
    Connection::open(&db)
        .unwrap()
        .execute_batch("CREATE TABLE cards (id TEXT PRIMARY KEY);")
        .unwrap();
    let env = settings_env(&[
        ("HOME", &dir.path().display().to_string()),
        ("BELPHEGOR_CONFIG_FILE", &config_file.display().to_string()),
        ("BELPHEGOR_BOARD_DB", &db.display().to_string()),
    ]);
    let app = settings_app_for(&config_file, env.clone());
    let original_config = std::fs::read(&config_file).unwrap();

    let (status, headers, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_AGENT_PROVIDER":"claude","BELPHEGOR_OPENCODE_MODEL":"new/model","BELPHEGOR_CLAUDE_MODEL":"sonnet,haiku"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_json_headers(&headers);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        keys_in_order(&value),
        [
            "ok",
            "updated",
            "restarting",
            "restart_required",
            "restart_keys"
        ]
    );
    assert_eq!(value["updated"]["BELPHEGOR_AGENT_PROVIDER"], "claude");
    assert_eq!(value["updated"]["BELPHEGOR_OPENCODE_MODEL"], "new/model");
    assert_eq!(value["updated"]["BELPHEGOR_CLAUDE_MODEL"], "sonnet,haiku");
    assert_eq!(value["restarting"], false);
    assert_eq!(value["restart_required"], false);
    assert_eq!(value["restart_keys"], serde_json::json!([]));
    assert_eq!(
        std::fs::read(&config_file).unwrap(),
        original_config,
        "live-only save must not rewrite config.toml"
    );

    let rows = |db: &Path| -> HashMap<String, String> {
        let conn = Connection::open(db).unwrap();
        let mut stmt = conn
            .prepare("SELECT key, value FROM runtime_settings")
            .unwrap();
        let rows = stmt
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))
            .unwrap();
        rows.map(Result::unwrap).collect()
    };
    let stored = rows(&db);
    assert_eq!(stored["BELPHEGOR_AGENT_PROVIDER"], "claude");
    assert_eq!(stored["BELPHEGOR_OPENCODE_MODEL"], "new/model");
    assert_eq!(stored["BELPHEGOR_CLAUDE_MODEL"], "sonnet,haiku");

    let (_, editable) = get_json(&app, "/api/settings").await;
    assert_eq!(editable["BELPHEGOR_AGENT_PROVIDER"], "claude");
    assert_eq!(editable["BELPHEGOR_OPENCODE_MODEL"], "new/model");
    assert_eq!(editable["BELPHEGOR_CLAUDE_MODEL"], "sonnet,haiku");
    let (_, meta) = get_json(&app, "/api/settings/meta").await;
    assert_eq!(meta["values"]["BELPHEGOR_AGENT_PROVIDER"], "claude");
    assert_eq!(meta["values"]["BELPHEGOR_OPENCODE_MODEL"], "new/model");

    // A fresh app over the same DB/env sees the persisted overrides too.
    let fresh = settings_app_for(&config_file, env.clone());
    let (_, fresh_editable) = get_json(&fresh, "/api/settings").await;
    assert_eq!(fresh_editable["BELPHEGOR_AGENT_PROVIDER"], "claude");
    assert_eq!(fresh_editable["BELPHEGOR_OPENCODE_MODEL"], "new/model");

    // Saving values equal to the resolved TOML defaults deletes the rows.
    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_AGENT_PROVIDER":" opencode ","BELPHEGOR_OPENCODE_MODEL":"base/model"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let stored = rows(&db);
    assert!(!stored.contains_key("BELPHEGOR_AGENT_PROVIDER"));
    assert!(!stored.contains_key("BELPHEGOR_OPENCODE_MODEL"));
    assert_eq!(stored["BELPHEGOR_CLAUDE_MODEL"], "sonnet,haiku");
    let (_, editable) = get_json(&app, "/api/settings").await;
    assert_eq!(editable["BELPHEGOR_AGENT_PROVIDER"], "opencode");
    assert_eq!(editable["BELPHEGOR_OPENCODE_MODEL"], "base/model");
    assert_eq!(std::fs::read(&config_file).unwrap(), original_config);
}

#[tokio::test]
async fn settings_mixed_save_keeps_live_out_of_toml_and_rejections_atomic() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(
        &config_file,
        "[runtime]\nagent_provider = \"opencode\"\nmax_concurrent = 2\nrun_timeout = 3600\n",
    )
    .unwrap();
    let db = dir.path().join("board.sqlite3");
    Connection::open(&db)
        .unwrap()
        .execute_batch("CREATE TABLE cards (id TEXT PRIMARY KEY);")
        .unwrap();
    let env = settings_env(&[
        ("HOME", &dir.path().display().to_string()),
        ("BELPHEGOR_CONFIG_FILE", &config_file.display().to_string()),
        ("BELPHEGOR_BOARD_DB", &db.display().to_string()),
    ]);
    let app = settings_app_for(&config_file, env);

    // Mixed save: non-live key still writes config.toml, live key only SQLite.
    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_AGENT_PROVIDER":"claude","BELPHEGOR_RUN_TIMEOUT":"120"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(value["restart_required"], true);
    assert_eq!(
        value["restart_keys"],
        serde_json::json!(["BELPHEGOR_RUN_TIMEOUT"])
    );
    let text = std::fs::read_to_string(&config_file).unwrap();
    assert!(text.contains("run_timeout = 120"), "{text}");
    assert!(text.contains("agent_provider = \"opencode\""), "{text}");
    let stored_count = || -> HashMap<String, String> {
        let conn = Connection::open(&db).unwrap();
        let mut stmt = conn
            .prepare("SELECT key, value FROM runtime_settings")
            .unwrap();
        let rows = stmt
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))
            .unwrap();
        rows.map(Result::unwrap).collect()
    };
    assert_eq!(stored_count()["BELPHEGOR_AGENT_PROVIDER"], "claude");

    // A rejected mixed payload leaves both config.toml and SQLite untouched.
    let before_config = std::fs::read(&config_file).unwrap();
    let before_rows = stored_count();
    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_OPENCODE_MODEL":"new/model","BELPHEGOR_MAX_CONCURRENT":"0"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::BAD_REQUEST,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(std::fs::read(&config_file).unwrap(), before_config);
    assert_eq!(stored_count(), before_rows);

    // Non-live-only save still writes config.toml and never touches SQLite.
    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_MAX_CONCURRENT":"7"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(value["restart_required"], true);
    assert_eq!(
        value["restart_keys"],
        serde_json::json!(["BELPHEGOR_MAX_CONCURRENT"])
    );
    assert!(
        std::fs::read_to_string(&config_file)
            .unwrap()
            .contains("max_concurrent = 7")
    );
    assert_eq!(stored_count(), before_rows);
}

#[tokio::test]
async fn settings_live_multi_model_default_uses_canonical_list_comparison() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(&config_file, "[models]\nopencode = [\"a\", \"b\"]\n").unwrap();
    let db = dir.path().join("board.sqlite3");
    Connection::open(&db)
        .unwrap()
        .execute_batch("CREATE TABLE cards (id TEXT PRIMARY KEY);")
        .unwrap();
    let env = settings_env(&[
        ("HOME", &dir.path().display().to_string()),
        ("BELPHEGOR_CONFIG_FILE", &config_file.display().to_string()),
        ("BELPHEGOR_BOARD_DB", &db.display().to_string()),
    ]);
    let app = settings_app_for(&config_file, env);
    let original_config = std::fs::read(&config_file).unwrap();

    let override_rows = |db: &Path| -> i64 {
        Connection::open(db)
            .unwrap()
            .query_row("SELECT COUNT(*) FROM runtime_settings", [], |row| {
                row.get(0)
            })
            .unwrap_or(0)
    };

    // UI joins model stacks with ", ": saving the unchanged TOML default must
    // not leave an override row behind.
    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_OPENCODE_MODEL":"a, b"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(value["restart_required"], false);
    assert_eq!(value["restart_keys"], serde_json::json!([]));
    assert_eq!(override_rows(&db), 0);
    let (_, editable) = get_json(&app, "/api/settings").await;
    assert_eq!(editable["BELPHEGOR_OPENCODE_MODEL"], "a,b");
    assert_eq!(std::fs::read(&config_file).unwrap(), original_config);

    // A changed list stores an override; restoring the default deletes it.
    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_OPENCODE_MODEL":"c, d"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(override_rows(&db), 1);
    let (_, editable) = get_json(&app, "/api/settings").await;
    assert_eq!(editable["BELPHEGOR_OPENCODE_MODEL"], "c,d");

    let (status, _, bytes) = post_json(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_OPENCODE_MODEL":"a, b"}}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(override_rows(&db), 0);
    let (_, editable) = get_json(&app, "/api/settings").await;
    assert_eq!(editable["BELPHEGOR_OPENCODE_MODEL"], "a,b");
    assert_eq!(std::fs::read(&config_file).unwrap(), original_config);
}

#[tokio::test]
async fn prompts_get_lists_units_with_an_empty_store() {
    let dir = tempfile::tempdir().unwrap();
    let store = dir.path().join("state/prompt-overrides.json");
    let config_file = dir.path().join("absent.toml");
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            config_file.display().to_string(),
        ),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.path().join("state").display().to_string(),
        ),
    ]);
    let app = settings_app_for(&config_file, env);

    let (status, headers, bytes) = send(&app, Method::GET, "/api/prompts").await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["path", "units", "cards"]);
    assert_eq!(body["path"], store.display().to_string());
    assert_eq!(body["cards"], serde_json::json!({}));
    let units = body["units"].as_array().unwrap();
    assert_eq!(units.len(), 25);
    assert_eq!(units[0]["id"], "system.identity");
    assert_eq!(
        keys_in_order(&units[0]),
        [
            "id",
            "group",
            "title",
            "description",
            "placeholders",
            "default_text",
            "text",
            "is_overridden",
            "structural"
        ]
    );
    assert_eq!(units[0]["is_overridden"], false);
    assert_eq!(units[0]["text"], units[0]["default_text"]);
    assert!(!store.exists());
}

#[tokio::test]
async fn prompts_post_save_reset_and_card_write_the_store() {
    let dir = tempfile::tempdir().unwrap();
    let store = dir.path().join("state/prompt-overrides.json");
    let config_file = dir.path().join("absent.toml");
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            config_file.display().to_string(),
        ),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.path().join("state").display().to_string(),
        ),
    ]);
    let app = settings_app_for(&config_file, env);

    let (status, headers, bytes) = post_json(
        &app,
        "/api/prompts",
        r#"{"id":" task.header ","text":"custom header"}"#,
        Some("http://evil.test"),
        Some("localhost:8787"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["ok", "unit"]);
    assert_eq!(body["ok"], true);
    assert_eq!(body["unit"]["id"], "task.header");
    assert_eq!(body["unit"]["text"], "custom header");
    assert_eq!(body["unit"]["is_overridden"], true);
    assert_eq!(
        std::fs::read_to_string(&store).unwrap(),
        "{\n  \"cards\": {},\n  \"overrides\": {\n    \"task.header\": \"custom header\"\n  },\n  \"version\": 1\n}\n"
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            std::fs::metadata(&store).unwrap().permissions().mode() & 0o777,
            0o600
        );
    }

    // Reset one unit answers the whole refreshed state.
    let (status, _, bytes) = post_json(
        &app,
        "/api/prompts/reset",
        r#"{"id":"task.header"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["ok", "path", "units", "cards"]);
    assert_eq!(body["path"], store.display().to_string());
    assert_eq!(body["units"].as_array().unwrap().len(), 25);
    assert_eq!(body["cards"], serde_json::json!({}));

    // Card extras keep insertion order; a blank text deletes one.
    let (status, _, bytes) = post_json(
        &app,
        "/api/prompts/card",
        r#"{"card_id":" c1 ","text":"extra one"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["ok", "cards"]);
    assert_eq!(body["cards"], serde_json::json!({"c1": "extra one"}));
    let (_, _, bytes) = post_json(
        &app,
        "/api/prompts/card",
        r#"{"card_id":"c2","text":"extra two"}"#,
        None,
        None,
    )
    .await;
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body["cards"]), ["c1", "c2"]);
    let (status, _, bytes) = post_json(
        &app,
        "/api/prompts/card",
        r#"{"card_id":"c1","text":"   "}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(body["cards"], serde_json::json!({"c2": "extra two"}));

    // `all is true` only; a string "true" falls through to the id gate.
    let (status, _, bytes) =
        post_json(&app, "/api/prompts/reset", r#"{"all":"true"}"#, None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(body["error"], "id or all=true is required");
    let (status, _, _) = post_json(&app, "/api/prompts/reset", r#"{"all":true}"#, None, None).await;
    assert_eq!(status, StatusCode::OK);
}

#[tokio::test]
async fn prompts_post_validation_errors_and_caps() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("absent.toml");
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            config_file.display().to_string(),
        ),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.path().join("state").display().to_string(),
        ),
    ]);
    let app = settings_app_for(&config_file, env);

    for (uri, body, error) in [
        ("/api/prompts", r#"{"text":"x"}"#, "id is required"),
        (
            "/api/prompts",
            r#"{"id":"task.header"}"#,
            "text must be a string",
        ),
        ("/api/prompts", r#"{"id":"nope","text":"x"}"#, "'nope'"),
        (
            "/api/prompts",
            r#"{"id":"task.header","text":"{{zz}}"}"#,
            "unknown placeholder(s) for task.header: {{zz}}",
        ),
        (
            "/api/prompts/card",
            r#"{"text":"x"}"#,
            "card_id is required",
        ),
        (
            "/api/prompts/card",
            r#"{"card_id":"c1"}"#,
            "text must be a string",
        ),
    ] {
        let (status, headers, bytes) = post_json(&app, uri, body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{uri} {body}");
        assert_json_headers(&headers);
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["error"], error, "{uri} {body}");
    }

    // The JSON body reader keeps its prefix and 1 MiB cap for prompts.
    let (status, _, bytes) = post_json(&app, "/api/prompts", "{", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        value["error"],
        "Invalid JSON body: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
    );
    let (status, _, bytes) = post_json(&app, "/api/prompts", "[]", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(value["error"], "Expected JSON object");
    let big = format!(
        "{{\"id\":\"task.header\",\"text\":\"{}\"}}",
        "x".repeat(1024 * 1024 + 64)
    );
    let (status, _, bytes) = post_json(&app, "/api/prompts", &big, None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        value["error"],
        "Request body too large (limit 1048576 bytes)"
    );
}

#[tokio::test]
async fn prompts_routes_are_method_gated() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("absent.toml");
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.path().join("state").display().to_string(),
        ),
    ]);
    let app = settings_app_for(&config_file, env);

    for method in [Method::PUT, Method::DELETE, Method::HEAD] {
        let (status, headers, body) = send(&app, method.clone(), "/api/prompts").await;
        assert_bare_404(status, &headers, &body, &format!("{method} /api/prompts"));
    }
    for uri in ["/api/prompts/reset", "/api/prompts/card"] {
        for method in [Method::GET, Method::PUT, Method::DELETE, Method::HEAD] {
            let (status, headers, body) = send(&app, method.clone(), uri).await;
            assert_bare_404(status, &headers, &body, &format!("{method} {uri}"));
        }
    }
    // GET /api/boards serves the boards overview; POST creation shares the path.
    let (status, headers, body) = send(&app, Method::GET, "/api/boards").await;
    assert_eq!(status, StatusCode::OK, "GET /api/boards");
    assert_json_headers(&headers);
    let overview: Value = serde_json::from_slice(&body).unwrap();
    assert!(overview.get("boards").is_some(), "GET /api/boards body");
}

#[tokio::test]
async fn boards_scratch_creation_writes_expected_rows() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let tasks = dir.path().join("tasks");
    let repos = dir.path().join("repos");
    std::fs::create_dir_all(&tasks).unwrap();
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        ("BELPHEGOR_BOARD_DB".to_string(), db.display().to_string()),
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            tasks.display().to_string(),
        ),
        (
            "BELPHEGOR_REPOS_ROOT".to_string(),
            repos.display().to_string(),
        ),
        (
            "BELPHEGOR_PUBLIC_URL".to_string(),
            "http://localhost:8787/kanban".to_string(),
        ),
        ("BELPHEGOR_TRIGGER_LABEL".to_string(), "ai".to_string()),
    ]);
    let app = settings_app_for(&dir.path().join("absent.toml"), env);

    let (status, headers, bytes) = post_json(
        &app,
        "/api/boards",
        r#"{"name":"  Ideas  ","mode":"scratch"}"#,
        Some("http://evil.test"),
        Some("localhost:8787"),
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{:?}",
        String::from_utf8_lossy(&bytes)
    );
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["ok", "board", "path", "mode"]);
    assert_eq!(body["ok"], true);
    assert_eq!(body["mode"], "scratch");
    assert_eq!(body["path"], tasks.display().to_string());
    assert_eq!(
        keys_in_order(&body["board"]),
        ["id", "name", "url", "columns", "card_count"]
    );
    assert_eq!(body["board"]["name"], "ideas");
    assert_eq!(body["board"]["card_count"], 0);
    assert_eq!(
        body["board"]["columns"],
        serde_json::json!([
            "Backlog",
            "To-Do",
            "Queue",
            "Need Action",
            "Planning",
            "Doing",
            "Done"
        ])
    );
    assert!(
        body["board"]["url"]
            .as_str()
            .unwrap()
            .starts_with("http://localhost:8787/kanban#board=")
    );
    assert!(!repos.exists());

    let conn = Connection::open(&db).unwrap();
    let name: String = conn
        .query_row(
            "SELECT name FROM boards WHERE id = ?1",
            [body["board"]["id"].as_str().unwrap()],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(name, "ideas");
    let lists: Vec<String> = conn
        .prepare("SELECT name FROM lists WHERE board_id = ?1 ORDER BY position")
        .unwrap()
        .query_map([body["board"]["id"].as_str().unwrap()], |row| row.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(
        lists,
        [
            "Backlog",
            "To-Do",
            "Queue",
            "Need Action",
            "Planning",
            "Doing",
            "Done"
        ]
    );
    let labels: Vec<String> = conn
        .prepare("SELECT title FROM labels WHERE board_id = ?1 ORDER BY position")
        .unwrap()
        .query_map([body["board"]["id"].as_str().unwrap()], |row| row.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(labels, ["ai"]);
    drop(conn);

    let (status, _, bytes) = post_json(
        &app,
        "/api/boards",
        r#"{"name":"IDEAS","mode":"scratch"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(body["error"], "A board named 'ideas' already exists");
}

#[tokio::test]
async fn boards_worktree_creation_initializes_a_repo() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let repos = dir.path().join("repos");
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        ("BELPHEGOR_BOARD_DB".to_string(), db.display().to_string()),
        (
            "BELPHEGOR_REPOS_ROOT".to_string(),
            repos.display().to_string(),
        ),
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            dir.path().join("tasks").display().to_string(),
        ),
    ]);
    let app = settings_app_for(&dir.path().join("absent.toml"), env);

    let (status, _, bytes) = post_json(
        &app,
        "/api/boards",
        r#"{"name":"worktree-one"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{:?}",
        String::from_utf8_lossy(&bytes)
    );
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["ok", "board", "path", "mode"]);
    assert_eq!(body["mode"], "worktree");
    assert_eq!(
        body["path"],
        repos.join("worktree-one").display().to_string()
    );
    let repo = repos.join("worktree-one");
    assert!(repo.join(".git").exists());
    let branch = std::process::Command::new("git")
        .arg("-C")
        .arg(&repo)
        .args(["rev-parse", "--abbrev-ref", "HEAD"])
        .output()
        .unwrap();
    assert_eq!(String::from_utf8_lossy(&branch.stdout).trim(), "main");
    let commit = std::process::Command::new("git")
        .arg("-C")
        .arg(&repo)
        .args(["log", "-1", "--pretty=%s"])
        .output()
        .unwrap();
    assert_eq!(
        String::from_utf8_lossy(&commit.stdout).trim(),
        "Initial commit"
    );
    let conn = Connection::open(&db).unwrap();
    let count: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM boards WHERE name = 'worktree-one'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(count, 1);
    drop(conn);

    // An existing directory under the repos root refuses both modes.
    std::fs::create_dir_all(repos.join("occupied")).unwrap();
    for (mode, expected) in [
        ("worktree", "Directory already exists: "),
        ("scratch", "Directory exists under the repos root: "),
    ] {
        let body = format!(r#"{{"name":"occupied","mode":"{mode}"}}"#);
        let (status, _, bytes) = post_json(&app, "/api/boards", &body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{mode}");
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        let message = value["error"].as_str().unwrap();
        assert!(message.starts_with(expected), "{message}");
        assert!(
            message.contains(&repos.join("occupied").display().to_string()),
            "{message}"
        );
    }

    for (body, status_code, error) in [
        (
            r#"{"name":"other","mode":"bogus"}"#,
            400,
            "mode must be 'worktree' or 'scratch'".to_string(),
        ),
        (
            r#"{"name":"Bad Name","mode":"scratch"}"#,
            400,
            "Board name must be lowercase letters, digits, '.', '_' or '-' (max 64 chars)"
                .to_string(),
        ),
        (
            r#"{"name":"badurl","git_url":7}"#,
            500,
            "'int' object has no attribute 'strip'".to_string(),
        ),
        (
            r#"[]"#,
            500,
            "'list' object has no attribute 'get'".to_string(),
        ),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/boards", body, None, None).await;
        assert_eq!(status.as_u16(), status_code, "{body}");
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["error"], error, "{body}");
    }

    // Raw `json.loads` wording, no `Invalid JSON body:` prefix.
    let (status, _, bytes) = post_json(&app, "/api/boards", "{not json", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        value["error"],
        "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
    );
    // An empty body parses as `{}`, so the name gate answers.
    let (status, _, bytes) = post_json(&app, "/api/boards", "", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        value["error"],
        "Board name must be lowercase letters, digits, '.', '_' or '-' (max 64 chars)"
    );
    // git failures clean up and answer 400 with the `git failed:` prefix.
    let missing = dir.path().join("missing-origin");
    let body = format!(r#"{{"name":"badclone","git_url":"{}"}}"#, missing.display());
    let (status, _, bytes) = post_json(&app, "/api/boards", &body, None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert!(value["error"].as_str().unwrap().starts_with("git failed: "));
    assert!(!repos.join("badclone").exists());

    for method in [Method::PUT, Method::DELETE, Method::HEAD] {
        let (status, headers, body) = send(&app, method.clone(), "/api/boards").await;
        assert_bare_404(status, &headers, &body, &format!("{method} /api/boards"));
    }
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn service_actions_answer_shapes_without_stopping() {
    let _guard = SHUTDOWN_STATUS_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let _reset = ShutdownFlagReset;
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    for (body, expected) in [
        (
            r#"{"action":"restart"}"#,
            "Restarting Belphegor after active runs finish...",
        ),
        (
            r#"{"action":" STOP "}"#,
            "Stopping Belphegor after active runs finish...",
        ),
    ] {
        let (status, headers, bytes) = post_json(
            &app,
            "/api/service",
            body,
            Some("http://evil.test"),
            Some("localhost:8787"),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{body}");
        assert_json_headers(&headers);
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            format!("{{\"ok\": true, \"message\": \"{expected}\"}}")
        );
        assert!(belphegord::status::is_shutting_down());
    }
    // A service action only records shutdown state; /health still answers.
    assert_eq!(get_json(&app, "/health").await.0, StatusCode::OK);
    let (_, status_body) = get_json(&app, "/api/status").await;
    assert_eq!(status_body["shutting_down"], true);

    for (body, error) in [
        (
            r#"{"action":"bogus"}"#,
            "Unsupported service action: 'bogus'",
        ),
        ("{}", "Unsupported service action: ''"),
        ("null", "Unsupported service action: ''"),
        ("[]", "Unsupported service action: ''"),
        ("[\"x\"]", "'list' object has no attribute 'get'"),
        (
            "{",
            "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
        ("", "Expecting value: line 1 column 1 (char 0)"),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/service", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body:?}");
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["error"], error, "{body:?}");
    }

    for method in [Method::GET, Method::PUT, Method::DELETE, Method::HEAD] {
        let (status, headers, body) = send(&app, method.clone(), "/api/service").await;
        assert_bare_404(status, &headers, &body, &format!("{method} /api/service"));
    }
}

#[tokio::test]
async fn pr_sync_route_validates_and_reports_errors() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, headers, bytes) = post_json(
        &app,
        "/api/kanban/pr-sync",
        r#"{"card_id":"../../etc/passwd"}"#,
        Some("http://evil.test"),
        Some("localhost:8787"),
    )
    .await;
    assert_eq!(status, StatusCode::FORBIDDEN);
    assert_json_headers(&headers);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(value["error"], "cross-origin writes are not allowed");

    for (body, expected) in [
        (r#"{"card_id":"../../etc/passwd"}"#, "invalid card_id"),
        ("{}", "card_id is required"),
        ("[]", "Expected JSON object"),
        (
            "{not json",
            "Invalid JSON body: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
    ] {
        let (status, headers, bytes) =
            post_json(&app, "/api/kanban/pr-sync", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        assert_json_headers(&headers);
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["error"], expected, "{body}");
    }

    for body in [
        r#"{"card_id":"does-not-exist"}"#,
        r#"{"task_id":"does-not-exist"}"#,
        r#"{"card_id":false,"task_id":"does-not-exist"}"#,
    ] {
        let (status, headers, bytes) =
            post_json(&app, "/api/kanban/pr-sync", body, None, None).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
        assert_json_headers(&headers);
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["error"], "card not found", "{body}");
    }

    for method in [Method::GET, Method::PUT, Method::DELETE, Method::HEAD] {
        let (status, headers, body) = send(&app, method.clone(), "/api/kanban/pr-sync").await;
        assert_bare_404(
            status,
            &headers,
            &body,
            &format!("{method} /api/kanban/pr-sync"),
        );
    }
}

#[tokio::test]
async fn pr_sync_route_returns_links_and_sync_metadata() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let state_reports = dir.path().join("state/reports");
    std::fs::create_dir_all(&state_reports).unwrap();
    let card_id = "1797000000000000001";
    let sidecar = state_reports.join(format!("{card_id}.prs.json"));
    std::fs::write(
        &sidecar,
        serde_json::json!({
            "links": [{
                "url": "https://github.com/acme/widget/pull/42",
                "repo": "acme/widget",
                "branch": "kanban/x",
                "state": "open",
                "source": "gh"
            }],
            "last_checked_at": null,
            "last_error": null
        })
        .to_string(),
    )
    .unwrap();
    let app = app_for(&db);

    let (status, headers, bytes) = post_json(
        &app,
        "/api/kanban/pr-sync",
        &format!(r#"{{"task_id":"{card_id}"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["ok", "card_id", "links", "pr_sync"]);
    assert_eq!(body["ok"], true);
    assert_eq!(body["card_id"], card_id);
    assert_eq!(
        body["links"][0]["url"],
        "https://github.com/acme/widget/pull/42"
    );
    assert_eq!(
        keys_in_order(&body["pr_sync"]),
        ["last_checked_at", "last_error"]
    );
    assert!(body["pr_sync"]["last_checked_at"].is_string());
    assert!(
        body["pr_sync"]["last_error"]
            .as_str()
            .unwrap()
            .contains("no workspace/branch available")
    );
    let saved: Value = serde_json::from_slice(&std::fs::read(&sidecar).unwrap()).unwrap();
    assert_eq!(saved["last_checked_at"], body["pr_sync"]["last_checked_at"]);
}

#[tokio::test]
async fn tasks_delete_single_and_all_return_expected_shapes() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let tasks = dir.path().join("tasks");
    std::fs::create_dir_all(tasks.join("task-a")).unwrap();
    std::fs::write(tasks.join("task-a/a.txt"), b"aaaaa").unwrap();
    std::fs::create_dir_all(tasks.join("task-b")).unwrap();
    std::fs::write(tasks.join("task-b/b.txt"), b"bbbbbbb").unwrap();
    std::fs::write(tasks.join("plain.txt"), b"root").unwrap();
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        ("BELPHEGOR_BOARD_DB".to_string(), db.display().to_string()),
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            tasks.display().to_string(),
        ),
    ]);
    let app = settings_app_for(&dir.path().join("absent.toml"), env);
    let root = std::fs::canonicalize(&tasks).unwrap();

    let (status, headers, bytes) = post_json(
        &app,
        "/api/tasks/delete",
        r#"{"name":" task-a "}"#,
        Some("http://evil.test"),
        Some("localhost:8787"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        keys_in_order(&body),
        ["ok", "deleted", "path", "freed_bytes", "tasks_overview"]
    );
    assert_eq!(body["deleted"], "task-a");
    assert_eq!(body["freed_bytes"], 5);
    assert_eq!(body["path"], root.join("task-a").display().to_string());
    assert!(!tasks.join("task-a").exists());
    assert_eq!(body["tasks_overview"]["count"], 1);

    let (status, _, bytes) =
        post_json(&app, "/api/tasks/delete", r#"{"all":true}"#, None, None).await;
    assert_eq!(status, StatusCode::OK);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        keys_in_order(&body),
        ["ok", "deleted", "freed_bytes", "failed", "tasks_overview"]
    );
    assert_eq!(body["deleted"], serde_json::json!(["task-b"]));
    assert_eq!(body["freed_bytes"], 7);
    assert_eq!(body["failed"], serde_json::json!([]));
    assert_eq!(body["tasks_overview"]["count"], 0);
    // Files at the tasks root are never task dirs.
    assert!(tasks.join("plain.txt").exists());

    for (body, status_code, error) in [
        (r#"{"all":1}"#, 400, "Invalid task directory name"),
        (r#"{"name":"../evil"}"#, 400, "Invalid task directory name"),
        (r#"{"name":""}"#, 400, "Invalid task directory name"),
        (
            r#"{"name":"missing"}"#,
            404,
            "Task directory not found: missing",
        ),
        (
            r#"{"name":"plain.txt"}"#,
            404,
            "Task directory not found: plain.txt",
        ),
    ] {
        let (status, _, bytes) = post_json(&app, "/api/tasks/delete", body, None, None).await;
        assert_eq!(status.as_u16(), status_code, "{body}");
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["error"], error, "{body}");
    }

    // Malformed bodies use the literal message here, not the decoder text.
    let (status, _, bytes) = post_json(&app, "/api/tasks/delete", "{not json", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(value["error"], "Invalid JSON body");
    let (status, _, bytes) = post_json(&app, "/api/tasks/delete", "[]", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(value["error"], "Expected JSON object");
    let (status, _, bytes) = post_json(&app, "/api/tasks/delete", "", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(value["error"], "Invalid task directory name");

    for method in [Method::GET, Method::PUT, Method::DELETE, Method::HEAD] {
        let (status, headers, body) = send(&app, method.clone(), "/api/tasks/delete").await;
        assert_bare_404(
            status,
            &headers,
            &body,
            &format!("{method} /api/tasks/delete"),
        );
    }
}

#[tokio::test]
async fn tasks_delete_refuses_active_runs() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let tasks = dir.path().join("tasks");
    std::fs::create_dir_all(tasks.join("repo-task-55-wip")).unwrap();
    std::fs::create_dir_all(tasks.join("task-77")).unwrap();
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        ("BELPHEGOR_BOARD_DB".to_string(), db.display().to_string()),
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            tasks.display().to_string(),
        ),
    ]);
    let mut active = HashMap::new();
    active.insert("55".to_string(), "run".to_string());
    active.insert("77".to_string(), "plan".to_string());
    let app = app_with_env_active(&dir.path().join("absent.toml"), env, active);

    let (status, _, bytes) = post_json(
        &app,
        "/api/tasks/delete",
        r#"{"name":"repo-task-55-wip"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        body["error"],
        "Refusing to delete 'repo-task-55-wip': this task directory is owned by an active run"
    );
    assert!(tasks.join("repo-task-55-wip").exists());

    let (status, _, bytes) =
        post_json(&app, "/api/tasks/delete", r#"{"all":true}"#, None, None).await;
    assert_eq!(status, StatusCode::CONFLICT);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        body["error"],
        "Refusing to delete all task dirs while 2 run(s) are active: 55, 77"
    );
    assert!(tasks.join("task-77").exists());
}

// ---------------------------------------------------------------- tools/models

#[tokio::test]
async fn tools_route_lists_declared_tools_and_skips_bad_config() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    let env = models_env(dir.path(), &[]);

    // Missing config and invalid TOML both answer an empty list.
    for contents in [None, Some("not toml [")] {
        match contents {
            Some(text) => std::fs::write(&config_file, text).unwrap(),
            None => {
                let _ = std::fs::remove_file(&config_file);
            }
        }
        let app = models_app_for(&config_file, env.clone());
        let (status, body) = get_json(&app, "/api/tools").await;
        assert_eq!(status, StatusCode::OK, "{contents:?}");
        assert_eq!(body, serde_json::json!([]), "{contents:?}");
    }

    std::fs::write(
        &config_file,
        r#"[tools]
enabled = true
aws_readonly_profiles = "dev"
ap_bin = "gh"
scalar = "not a table"

[tools.zeta]
description = "last alphabetically"
check = "true"

[tools.alpha]
description = "first alphabetically"
check = "false"

[tools."Bad Kind"]
description = "invalid kind"
check = "true"
"#,
    )
    .unwrap();
    let app = models_app_for(&config_file, env);
    let (status, headers, bytes) = send(&app, Method::GET, "/api/tools").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"[{"kind": "zeta", "description": "last alphabetically", "state": "enabled"}, {"kind": "alpha", "description": "first alphabetically", "state": "unavailable"}]"#
    );
}

#[tokio::test]
async fn tools_route_preserves_inline_table_order_and_collection_description() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    let env = models_env(dir.path(), &[]);

    // Top-level inline table: declaration order (zeta, alpha), not alphabetical.
    std::fs::write(
        &config_file,
        r#"tools = { zeta = { description = "Zeta", check = "true" }, alpha = { description = "Alpha", check = "true" } }
"#,
    )
    .unwrap();
    let app = models_app_for(&config_file, env.clone());
    let (status, bytes) = {
        let (status, headers, bytes) = send(&app, Method::GET, "/api/tools").await;
        assert_eq!(
            headers.get(header::CONTENT_TYPE).unwrap(),
            "application/json; charset=utf-8"
        );
        (status, bytes)
    };
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"[{"kind": "zeta", "description": "Zeta", "state": "enabled"}, {"kind": "alpha", "description": "Alpha", "state": "enabled"}]"#
    );

    // A nonempty TOML array description renders as its string form "['x']".
    std::fs::write(
        &config_file,
        r#"[tools.array]
description = ["x"]
check = "true"
"#,
    )
    .unwrap();
    let app = models_app_for(&config_file, env);
    let (status, bytes) = {
        let (status, _headers, bytes) = send(&app, Method::GET, "/api/tools").await;
        (status, bytes)
    };
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"[{"kind": "array", "description": "['x']", "state": "enabled"}]"#
    );
}

#[tokio::test]
async fn models_route_with_empty_cache_uses_defaults() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(&config_file, "# empty\n").unwrap();
    let app = models_app_for(&config_file, models_env(dir.path(), &[]));

    let (status, headers, bytes) = send(&app, Method::GET, "/api/models").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        keys_in_order(&body),
        ["opencode_models", "claude_models", "agy_models", "catalogs"]
    );
    assert_eq!(body["opencode_models"], serde_json::json!([]));
    assert_eq!(body["claude_models"], serde_json::json!([]));
    assert_eq!(body["agy_models"], serde_json::json!([]));
    assert_eq!(
        keys_in_order(&body["catalogs"]),
        ["opencode", "claude", "agy"]
    );
    assert_eq!(
        keys_in_order(&body["catalogs"]["opencode"]),
        ["source", "refreshing", "available", "fetched_at", "count"]
    );
    assert_eq!(
        body["catalogs"]["opencode"],
        serde_json::json!({
            "source": "default",
            "refreshing": false,
            "available": false,
            "fetched_at": null,
            "count": 0
        })
    );
    assert_eq!(
        keys_in_order(&body["catalogs"]["claude"]),
        ["source", "refreshing", "available", "fetched_at", "count"]
    );
    assert_eq!(
        body["catalogs"]["claude"],
        serde_json::json!({
            "source": "default",
            "refreshing": false,
            "available": false,
            "fetched_at": null,
            "count": 0
        })
    );
}

#[tokio::test]
async fn models_route_catalog_timeout_bounds_background_child() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(&config_file, "# empty\n").unwrap();
    let pid_file = dir.path().join("sleep.pid");
    let script = dir.path().join("bin/opencode");
    std::fs::create_dir_all(script.parent().unwrap()).unwrap();
    std::fs::write(
        &script,
        format!("#!/bin/sh\nsleep 5 &\necho $! > '{}'\n", pid_file.display()),
    )
    .unwrap();
    let mut perms = std::fs::metadata(&script).unwrap().permissions();
    use std::os::unix::fs::PermissionsExt;
    perms.set_mode(0o755);
    std::fs::set_permissions(&script, perms).unwrap();

    let env = models_env(
        dir.path(),
        &[
            ("BELPHEGOR_OPENCODE_BIN", script.to_str().unwrap()),
            ("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "1"),
        ],
    );
    let app = models_app_for(&config_file, env);
    let started = Instant::now();
    let (status, body) = get_json(&app, "/api/models").await;
    let elapsed = started.elapsed();
    if let Ok(pid) = std::fs::read_to_string(&pid_file) {
        let _ = Command::new("kill")
            .args(["-9", pid.trim()])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status();
    }
    assert_eq!(status, StatusCode::OK);
    assert!(
        elapsed < Duration::from_secs(3),
        "catalog timeout took {elapsed:?}"
    );
    assert_eq!(body["opencode_models"], serde_json::json!([]));
    let catalog = &body["catalogs"]["opencode"];
    assert_eq!(catalog["source"], "default");
    assert_eq!(catalog["available"], true);
    assert_eq!(catalog["count"], 0);
}

#[tokio::test]
async fn models_route_uses_and_caches_the_opencode_binary_catalog() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(&config_file, "# empty\n").unwrap();
    let marker = dir.path().join("invoked");
    let script = dir.path().join("bin/opencode");
    std::fs::create_dir_all(script.parent().unwrap()).unwrap();
    std::fs::write(
        &script,
        format!(
            "#!/bin/sh\nif [ -e '{marker}' ]; then exit 1; fi\n: > '{marker}'\nprintf 'provider/model-a\\nprovider/model-b\\nnot-a-model\\n'\n",
            marker = marker.display()
        ),
    )
    .unwrap();
    let mut perms = std::fs::metadata(&script).unwrap().permissions();
    use std::os::unix::fs::PermissionsExt;
    perms.set_mode(0o755);
    std::fs::set_permissions(&script, perms).unwrap();

    let env = models_env(
        dir.path(),
        &[("BELPHEGOR_OPENCODE_BIN", script.to_str().unwrap())],
    );
    let app = models_app_for(&config_file, env);

    // The fake binary fails on a second invocation, so the repeat request must
    // reuse the per-AppState catalog cache.
    for attempt in 0..2 {
        let (status, body) = get_json(&app, "/api/models").await;
        assert_eq!(status, StatusCode::OK, "attempt {attempt}");
        assert_eq!(
            body["opencode_models"],
            serde_json::json!([
                {"id": "provider/model-a", "label": "provider/model-a"},
                {"id": "provider/model-b", "label": "provider/model-b"}
            ]),
            "attempt {attempt}"
        );
        let catalog = &body["catalogs"]["opencode"];
        assert_eq!(catalog["source"], "binary", "attempt {attempt}");
        assert_eq!(catalog["refreshing"], false, "attempt {attempt}");
        assert_eq!(catalog["available"], true, "attempt {attempt}");
        assert_eq!(catalog["count"], 2, "attempt {attempt}");
        assert!(catalog["fetched_at"].as_i64().is_some_and(|ts| ts > 0));
    }
    assert!(marker.is_file());
}

#[tokio::test]
async fn models_route_uses_live_sqlite_binary_override() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(&config_file, "# empty\n").unwrap();
    let db = dir.path().join("board.sqlite3");
    Connection::open(&db)
        .unwrap()
        .execute_batch("CREATE TABLE cards (id TEXT PRIMARY KEY);")
        .unwrap();
    let script = dir.path().join("live-opencode");
    std::fs::write(
        &script,
        "#!/bin/sh\nprintf 'live/model-a\\nlive/model-b\\n'\n",
    )
    .unwrap();
    let mut perms = std::fs::metadata(&script).unwrap().permissions();
    use std::os::unix::fs::PermissionsExt;
    perms.set_mode(0o755);
    std::fs::set_permissions(&script, perms).unwrap();

    let env = models_env(dir.path(), &[("BELPHEGOR_BOARD_DB", db.to_str().unwrap())]);
    let app = models_app_for(&config_file, env);

    let (status, body) = get_json(&app, "/api/models").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["catalogs"]["opencode"]["available"], false);

    let payload = serde_json::json!({
        "settings": {"BELPHEGOR_OPENCODE_BIN": script.to_str().unwrap()}
    });
    let (status, _, bytes) =
        post_json(&app, "/api/settings", &payload.to_string(), None, None).await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );

    let (status, body) = get_json(&app, "/api/models").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        body["opencode_models"],
        serde_json::json!([
            {"id": "live/model-a", "label": "live/model-a"},
            {"id": "live/model-b", "label": "live/model-b"}
        ])
    );
    let catalog = &body["catalogs"]["opencode"];
    assert_eq!(catalog["source"], "binary");
    assert_eq!(catalog["available"], true);
    assert_eq!(catalog["count"], 2);
}

#[tokio::test]
async fn models_route_discovers_and_caches_claude_models() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(&config_file, "# empty\n").unwrap();
    let log = dir.path().join("curl.log");
    let fail = dir.path().join("fail-curl");
    let payload = dir.path().join("claude-payload.json");
    std::fs::write(
        &payload,
        r#"{"data":[
            {"id":" claude-sonnet-4-5 ","display_name":" Claude Sonnet 4.5 "},
            {"id":"claude-haiku-4-5","display_name":"   "},
            {"id":"claude-opus-4-1"},
            {"id":"   "},
            {"display_name":"missing-id"},
            "bad-entry"
        ]}"#,
    )
    .unwrap();
    std::fs::create_dir_all(dir.path().join("bin")).unwrap();
    let script = dir.path().join("bin/curl");
    std::fs::write(
        &script,
        format!(
            "#!/bin/sh\nprintf '%s' \"$*\" >> '{}'\nfor a in \"$@\"; do case \"$a\" in @*) h=$(/bin/cat \"${{a#@}}\"); printf ' %s' \"$h\" >> '{}';; esac; done\nprintf '\\n' >> '{}'\nif [ -f '{}' ]; then exit 22; fi\n/bin/cat '{}'\n",
            log.display(),
            log.display(),
            log.display(),
            fail.display(),
            payload.display()
        ),
    )
    .unwrap();
    let mut perms = std::fs::metadata(&script).unwrap().permissions();
    use std::os::unix::fs::PermissionsExt;
    perms.set_mode(0o755);
    std::fs::set_permissions(&script, perms).unwrap();

    let env = models_env(
        dir.path(),
        &[
            ("ANTHROPIC_API_KEY", " sk-ant-http "),
            ("ANTHROPIC_BASE_URL", "https://anthropic.test/"),
        ],
    );
    let app = models_app_for(&config_file, env);

    for attempt in 0..2 {
        let (status, body) = get_json(&app, "/api/models").await;
        assert_eq!(status, StatusCode::OK, "attempt {attempt}");
        assert_eq!(
            keys_in_order(&body),
            ["opencode_models", "claude_models", "agy_models", "catalogs"],
            "attempt {attempt}"
        );
        assert_eq!(
            body["claude_models"],
            serde_json::json!([
                {"id": "claude-sonnet-4-5", "label": "Claude Sonnet 4.5"},
                {"id": "claude-haiku-4-5", "label": "claude-haiku-4-5"},
                {"id": "claude-opus-4-1", "label": "claude-opus-4-1"}
            ]),
            "attempt {attempt}"
        );
        assert_eq!(
            keys_in_order(&body["catalogs"]),
            ["opencode", "claude", "agy"],
            "attempt {attempt}"
        );
        let catalog = &body["catalogs"]["claude"];
        assert_eq!(
            keys_in_order(catalog),
            ["source", "refreshing", "available", "fetched_at", "count"],
            "attempt {attempt}"
        );
        assert_eq!(catalog["source"], "api", "attempt {attempt}");
        assert_eq!(catalog["refreshing"], false, "attempt {attempt}");
        assert_eq!(catalog["available"], true, "attempt {attempt}");
        assert_eq!(catalog["count"], 3, "attempt {attempt}");
        assert!(
            catalog["fetched_at"].as_i64().is_some_and(|ts| ts > 0),
            "attempt {attempt}"
        );
    }

    let calls = std::fs::read_to_string(&log).unwrap();
    assert_eq!(calls.lines().count(), 1);
    let line = calls.lines().next().unwrap();
    assert!(
        line.contains(" -- https://anthropic.test/v1/models?limit=1000"),
        "{line}"
    );
    assert!(line.contains("x-api-key: sk-ant-http"), "{line}");
    assert!(line.contains("anthropic-version: 2023-06-01"), "{line}");
}

#[tokio::test]
async fn tools_and_models_routes_are_get_only() {
    let dir = tempfile::tempdir().unwrap();
    let config_file = dir.path().join("config.toml");
    std::fs::write(&config_file, "# empty\n").unwrap();
    let app = models_app_for(&config_file, models_env(dir.path(), &[]));

    for uri in ["/api/tools", "/api/models"] {
        let (status, _) = get_json(&app, uri).await;
        assert_eq!(status, StatusCode::OK, "GET {uri}");
        for method in [
            Method::POST,
            Method::PUT,
            Method::PATCH,
            Method::DELETE,
            Method::HEAD,
            Method::OPTIONS,
        ] {
            let (status, headers, body) = send(&app, method.clone(), uri).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{method} {uri}");
            assert!(body.is_empty(), "{method} {uri} body");
            assert!(
                headers.get(header::CONTENT_TYPE).is_none(),
                "{method} {uri}"
            );
        }
    }
}

// -------------------------------------------------------------------- prompts
const PROMPTS_UNIT_IDS: [&str; 25] = [
    "system.identity",
    "system.workspace",
    "system.repo_summary",
    "system.plan_summary",
    "system.branch_naming",
    "system.standalone",
    "system.limits",
    "system.questions",
    "system.plan_first",
    "system.orchestrator",
    "system.skills",
    "system.access_granted",
    "system.access_request",
    "system.access_none",
    "system.checklist",
    "system.attachments",
    "system.report",
    "system.status",
    "system.card_extra",
    "task.header",
    "task.comments",
    "task.handoff",
    "task.attachments_intro",
    "auditor.prompt",
    "intake.body",
];

const PROMPTS_UNIT_KEYS: [&str; 9] = [
    "id",
    "group",
    "title",
    "description",
    "placeholders",
    "default_text",
    "text",
    "is_overridden",
    "structural",
];

const PROMPTS_PREVIEW_KEYS: [&str; 8] = [
    "system_prompt",
    "task_prompt",
    "card_extra",
    "provider",
    "wrapped_prompt",
    "card_id",
    "card_title",
    "warning",
];

/// Seed a "clerk" repo board card plus a fake `.git` repo so previews take the
/// repo workspace path without creating a real worktree.
fn seed_repo_preview_card(dir: &Path) -> (Router, Config) {
    let db = seed_db(dir);
    let config = base_config(&db);
    std::fs::create_dir_all(config.repos_root.join("clerk").join(".git")).unwrap();
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(&format!(
        r#"
INSERT INTO boards(id, name, position, created_at, updated_at)
    VALUES ('brepo', 'clerk', 1, '{NOW}', '{NOW}');
INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at)
    VALUES ('lrepo', 'brepo', 'Doing', 'active', 1, '{NOW}', '{NOW}');
INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at)
    VALUES ('1700000000000000008', 'brepo', 'lrepo', 'Third card', 'Doing', 1, '{NOW}', '{NOW}');
"#
    ))
    .unwrap();
    drop(conn);
    let app = app_with_config(config.clone(), &belphegord::routes::static_dir());
    (app, config)
}

fn write_implement_journal(dir: &Path, card_id: &str) {
    let session = dir
        .join("state")
        .join("runs")
        .join(card_id)
        .join("ses_test");
    std::fs::create_dir_all(&session).unwrap();
    std::fs::write(
        session.join("events.jsonl"),
        "{\"type\":\"run.started\",\"run_id\":\"r1\",\"kind\":\"implement\"}\n{\"type\":\"run.finished\",\"run_id\":\"r1\",\"status\":\"done\"}\n",
    )
    .unwrap();
}

#[tokio::test]
async fn prompts_route_serves_ordered_units_and_fresh_store_state() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let prompts_file = dir.path().join("state/prompt-overrides.json");

    // Missing store: defaults, no file created on the read path.
    let (status, headers, bytes) = send(&app, Method::GET, "/api/prompts").await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["path", "units", "cards"]);
    assert_eq!(body["path"], prompts_file.display().to_string());
    let units = body["units"].as_array().unwrap();
    assert_eq!(units.len(), 25);
    let ids: Vec<&str> = units
        .iter()
        .map(|unit| unit["id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, PROMPTS_UNIT_IDS);
    for unit in units {
        assert_eq!(keys_in_order(unit), PROMPTS_UNIT_KEYS);
        assert_eq!(unit["text"], unit["default_text"]);
        assert_eq!(unit["is_overridden"], false);
    }
    assert_eq!(body["cards"], serde_json::json!({}));
    assert!(!prompts_file.exists());

    // Corrupt store falls back to defaults without failing the request.
    std::fs::create_dir_all(prompts_file.parent().unwrap()).unwrap();
    std::fs::write(&prompts_file, "{not json").unwrap();
    let (status, body) = get_json(&app, "/api/prompts").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["cards"], serde_json::json!({}));
    let identity = &body["units"][0];
    assert_eq!(identity["text"], identity["default_text"]);
    assert_eq!(identity["is_overridden"], false);

    // Overrides and card extras are read fresh per request from the config path.
    std::fs::write(
        &prompts_file,
        r#"{"version": 1, "overrides": {"system.identity": "custom {{task_id}}", "system.report": 42}, "cards": {"zeta": "last", "alpha": "first", "num": 7}}"#,
    )
    .unwrap();
    let (status, headers, bytes) = send(&app, Method::GET, "/api/prompts").await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), ["path", "units", "cards"]);
    assert_eq!(body["path"], prompts_file.display().to_string());
    assert_eq!(keys_in_order(&body["cards"]), ["zeta", "alpha"]);
    assert_eq!(
        body["cards"],
        serde_json::json!({"zeta": "last", "alpha": "first"})
    );
    let identity = &body["units"][0];
    assert_eq!(identity["text"], "custom {{task_id}}");
    assert_eq!(identity["is_overridden"], true);
    let report = body["units"]
        .as_array()
        .unwrap()
        .iter()
        .find(|unit| unit["id"] == "system.report")
        .unwrap();
    assert_eq!(report["text"], report["default_text"]);
    assert_eq!(report["is_overridden"], false);
}

#[tokio::test]
async fn prompts_preview_synthetic_and_wrapper_variants() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    for uri in [
        "/api/prompts/preview",
        "/api/prompts/preview?card_id=",
        "/api/prompts/preview?card_id=%20%20",
    ] {
        let (status, headers, bytes) = send(&app, Method::GET, uri).await;
        assert_eq!(status, StatusCode::OK, "{uri}");
        assert_json_headers(&headers);
        let body: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(keys_in_order(&body), PROMPTS_PREVIEW_KEYS, "{uri}");
        assert_eq!(body["card_id"], "123", "{uri}");
        assert_eq!(body["card_title"], "Example task", "{uri}");
        assert_eq!(body["provider"], "opencode", "{uri}");
        assert_eq!(body["card_extra"], "", "{uri}");
        let warning = body["warning"].as_str().unwrap();
        assert!(warning.contains("Synthetic example task"), "{uri}");
        assert!(warning.contains("new-session"), "{uri}");
        let task_prompt = body["task_prompt"].as_str().unwrap();
        assert!(task_prompt.contains("Example task"), "{uri}");
        assert!(task_prompt.contains("Example description"), "{uri}");
        assert_eq!(
            body["wrapped_prompt"],
            format!(
                "<bridge_instructions>\n{}\n</bridge_instructions>\n\n{}",
                body["system_prompt"].as_str().unwrap(),
                task_prompt
            ),
            "{uri}"
        );
    }

    // Claude wrapper and turns note.
    let mut config = base_config(&db);
    config.agent = "claude".to_string();
    let claude = app_with_config(config, &belphegord::routes::static_dir());
    let (status, headers, bytes) = send(&claude, Method::GET, "/api/prompts/preview").await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(body["provider"], "claude");
    let system = body["system_prompt"].as_str().unwrap();
    assert!(system.contains("at most 100 agent turns"));
    assert!(system.contains("the `Agent` tool"));
    assert_eq!(
        body["wrapped_prompt"],
        format!(
            "[claude --append-system-prompt]\n{system}\n\n[claude -p prompt]\n{}",
            body["task_prompt"].as_str().unwrap()
        )
    );
}

#[tokio::test]
async fn prompts_preview_seeded_card_uses_pending_comments_and_plan_order() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let card_id = "1797000000000000002";
    {
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(&format!(
            r#"
INSERT INTO comments(id, card_id, body_text, body_raw, author_kind, author_username, created_at, updated_at)
    VALUES ('1797000000000000021', '{card_id}', 'Old user note', '', 'human', 'btsg', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
           ('1797000000000000022', '{card_id}', 'Bot reply', '', 'bot', 'bridge', '2026-01-01T00:00:02Z', '2026-01-01T00:00:02Z'),
           ('1797000000000000023', '{card_id}', 'Pending note', '', 'human', 'btsg', '2026-01-01T00:00:03Z', '2026-01-01T00:00:03Z');
"#
        ))
        .unwrap();
    }
    let prompts_file = dir.path().join("state/prompt-overrides.json");
    std::fs::create_dir_all(prompts_file.parent().unwrap()).unwrap();
    std::fs::write(
        &prompts_file,
        format!(r#"{{"cards": {{"{card_id}": "Extra rule."}}}}"#),
    )
    .unwrap();
    let app = app_for(&db);

    let (status, headers, bytes) = send(
        &app,
        Method::GET,
        &format!("/api/prompts/preview?card_id={card_id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), PROMPTS_PREVIEW_KEYS);
    assert_eq!(body["card_id"], card_id);
    assert_eq!(body["card_title"], "Second é");
    assert_eq!(body["card_extra"], "Extra rule.");
    let task_prompt = body["task_prompt"].as_str().unwrap();
    assert!(task_prompt.starts_with("# Second é\n\nBody text"));
    assert!(task_prompt.contains("Comments from the user:\nPending note"));
    for stale in ["Hello **there**", "Old user note", "Bot reply"] {
        assert!(!task_prompt.contains(stale), "leaked {stale}");
    }
    let system = body["system_prompt"].as_str().unwrap();
    let plan = system
        .find("PLAN-FIRST / SPEC-ONLY MODE IS ACTIVE")
        .expect("plan-first section");
    let orchestrator = system
        .find("ORCHESTRATOR / COORDINATOR MODE IS ACTIVE")
        .expect("orchestrator section");
    let report = system.find("Report formatting").expect("report section");
    let extra = system
        .find("## Card-specific instructions\n\nExtra rule.")
        .expect("card extra section");
    let status_text = belphegord::prompts::list_units(&prompts_file)
        .into_iter()
        .find(|unit| unit.id == "system.status")
        .unwrap()
        .text;
    assert!(plan < orchestrator);
    assert!(report < extra);
    assert!(extra < system.rfind(status_text.trim_end()).unwrap());
    assert!(system.trim_end().ends_with(status_text.trim_end()));
    assert!(system.contains("standalone task directory"));
    assert!(!system.contains("If you implemented changes"));
}

#[tokio::test]
async fn prompts_preview_switches_to_implement_after_approved_plan() {
    let dir = tempfile::tempdir().unwrap();
    let (app, _config) = seed_repo_preview_card(dir.path());
    let card_id = "1700000000000000008";

    let (status, body) = get_json(&app, &format!("/api/prompts/preview?card_id={card_id}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["card_title"], "Third card");
    let plan_system = body["system_prompt"].as_str().unwrap();
    assert!(plan_system.contains("PLAN-FIRST / SPEC-ONLY MODE IS ACTIVE"));
    assert!(plan_system.contains("isolated `git worktree` of repository `clerk`"));
    assert!(plan_system.contains("Plan turn:"));
    assert!(!plan_system.contains("If you implemented changes"));

    write_implement_journal(dir.path(), card_id);
    let (status, headers, bytes) = send(
        &app,
        Method::GET,
        &format!("/api/prompts/preview?card_id={card_id}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_json_headers(&headers);
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(keys_in_order(&body), PROMPTS_PREVIEW_KEYS);
    let implement_system = body["system_prompt"].as_str().unwrap();
    assert!(!implement_system.contains("PLAN-FIRST / SPEC-ONLY MODE IS ACTIVE"));
    assert!(implement_system.contains("If you implemented changes"));
    assert!(implement_system.contains("PR_URL"));
    assert!(implement_system.contains("isolated `git worktree` of repository `clerk`"));
    let warning = body["warning"].as_str().unwrap();
    assert!(warning.contains("new-session"));
    assert!(!warning.contains("Synthetic"));
}

#[tokio::test]
async fn prompts_preview_errors_and_get_only_gate() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let (status, headers, bytes) =
        send(&app, Method::GET, "/api/prompts/preview?card_id=bad%20id").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_json_headers(&headers);
    assert_eq!(bytes, br#"{"error": "invalid task id"}"#);

    let missing = "1700000000000000999";
    let (status, headers, bytes) = send(
        &app,
        Method::GET,
        &format!("/api/prompts/preview?card_id=%20{missing}%20"),
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_json_headers(&headers);
    assert_eq!(
        bytes,
        format!(r#"{{"error": "card {missing} not found"}}"#).into_bytes()
    );

    let uri = "/api/prompts/preview";
    let (status, _) = get_json(&app, uri).await;
    assert_eq!(status, StatusCode::OK, "GET {uri}");
    for method in [
        Method::POST,
        Method::PUT,
        Method::PATCH,
        Method::DELETE,
        Method::HEAD,
        Method::OPTIONS,
    ] {
        let (status, headers, body) = send(&app, method.clone(), uri).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{method} {uri}");
        assert!(body.is_empty(), "{method} {uri} body");
        assert!(
            headers.get(header::CONTENT_TYPE).is_none(),
            "{method} {uri}"
        );
    }
}

const MAX_SYSTEM_PROMPT_CHARS: usize = 16_000;

#[tokio::test]
async fn prompt_contract_keeps_status_last_and_both_phases_under_the_ceiling() {
    let dir = tempfile::tempdir().unwrap();
    let (app, config) = seed_repo_preview_card(dir.path());
    let card_id = "1700000000000000008";
    let status_text = belphegord::prompts::list_units(&config.prompts_file)
        .into_iter()
        .find(|unit| unit.id == "system.status")
        .unwrap()
        .text;

    let check = |text: &str, phase: &str| {
        assert!(
            text.trim_end().ends_with(status_text.trim_end()),
            "{phase}: status must be last"
        );
        assert!(
            text.rfind(status_text.trim_end()).unwrap() > text.find("Report formatting").unwrap(),
            "{phase}: status after report"
        );
        assert!(
            text.len() <= MAX_SYSTEM_PROMPT_CHARS,
            "{phase}: {}",
            text.len()
        );
        assert!(text.len() > 8_000, "{phase}: {}", text.len());
    };

    let (status, body) = get_json(&app, &format!("/api/prompts/preview?card_id={card_id}")).await;
    assert_eq!(status, StatusCode::OK);
    check(body["system_prompt"].as_str().unwrap(), "plan");

    write_implement_journal(dir.path(), card_id);
    let (status, body) = get_json(&app, &format!("/api/prompts/preview?card_id={card_id}")).await;
    assert_eq!(status, StatusCode::OK);
    check(body["system_prompt"].as_str().unwrap(), "implement");
}

#[tokio::test]
async fn prompt_report_contract_is_universal_and_content_conditional() {
    let dir = tempfile::tempdir().unwrap();
    let (app, _config) = seed_repo_preview_card(dir.path());

    let (status, body) = get_json(&app, "/api/prompts/preview").await;
    assert_eq!(status, StatusCode::OK);
    let system = body["system_prompt"].as_str().unwrap();

    for expected in [
        "## TL;DR",
        "Next: <who does what>",
        "Next: none",
        "No hashes, commands, file paths, branch names, or raw machine status",
        "## Summary",
        "## Changes",
        "## Verification",
        "## Limitations",
        "## Details",
        "never by card type",
        "`Check | Result`",
        "no paragraphs in cells",
        "Never repeat bridge-rendered metadata in prose",
        "PR_URL:`, `QUESTIONS:`, `CHECKLIST:`, `ATTACH:`, `STATUS:`",
        "no `<script>`, external assets, or CSS",
        "fenced ```mermaid block or a fenced ```svg block",
        "`QUESTIONS:` block, never numbered prose questions",
        "also `ACCESS_REQUEST:`",
        "MUST include exactly one concise fenced ```openui block at the top of the report",
        "Markdown is the concise supporting record",
        "include only non-empty sections",
        "put long content under `## Details` (collapsed)",
        "do not repeat OpenUI content in markdown prose",
        "falls back to raw/markdown rendering",
    ] {
        assert!(
            system.contains(expected),
            "missing report contract: {expected}"
        );
    }

    let units = belphegord::prompts::list_units(&_config.prompts_file);
    let unit = |id: &str| {
        units
            .iter()
            .find(|unit| unit.id == id)
            .unwrap()
            .text
            .clone()
    };
    assert!(
        unit("system.plan_first").contains("put file-level implementation tables in `## Details`"),
        "plan-first alignment"
    );
    let repo_summary = unit("system.repo_summary");
    assert!(
        repo_summary.contains("tests (exact commands + pass/fail counts) under `## Verification`"),
        "repo summary alignment"
    );
    assert!(
        repo_summary.contains("never restate branch, PR URL, or PR state in prose")
            && repo_summary.contains("put any required action in `Next:`")
            && !repo_summary.contains("**Branch**")
            && !repo_summary.contains("**PR URL**")
            && !repo_summary.contains("quote it in your report"),
        "repo summary avoids repeating bridge-rendered metadata"
    );
    assert!(
        unit("system.orchestrator")
            .contains("partition table (workstreams and owners) under `## Details`"),
        "orchestrator alignment"
    );
}

// ---------------------------------------------------------------------------
// Runner routes: interrupt / stop / transcript / activity
// ---------------------------------------------------------------------------

#[tokio::test]
async fn interrupt_route_gates_methods_origin_and_payload() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    // POST only: every other method is the bare fallback 404.
    let (status, _, _) = send(
        &app,
        Method::GET,
        "/api/kanban/interrupt?card_id=1797000000000000001",
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);

    // The origin gate runs before the body and the database.
    let (status, _, _) = post_json(
        &app,
        "/api/kanban/interrupt",
        "not json",
        Some("http://evil.test"),
        Some("localhost"),
    )
    .await;
    assert_eq!(status, StatusCode::FORBIDDEN);

    let (status, body) = post(&app, "/api/kanban/interrupt", r#"{"text":"x"}"#).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "card_id is required");

    let (status, body) = post(
        &app,
        "/api/kanban/interrupt",
        r#"{"card_id":"1797000000000000001","text":5}"#,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "text must be a string");

    // Nothing live: both routes refuse with the shared 409 message.
    let (status, body) = post(
        &app,
        "/api/kanban/interrupt",
        r#"{"card_id":"1797000000000000001"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(body["error"], "no live run for this card");
    let (status, body) = post(
        &app,
        "/api/kanban/stop",
        r#"{"card_id":"1797000000000000001","text":"ignored"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(body["error"], "no live run for this card");

    // An invalid id is the card_id gate, before the liveness probe.
    let (status, body) = post(
        &app,
        "/api/kanban/interrupt",
        r#"{"card_id":"bad id","text":"go"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "invalid card_id");
}

#[tokio::test]
async fn reset_session_route_clears_footer_records_handoff_and_gates_errors() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);
    let seeded = "1797000000000000002";

    // POST only, origin gate before body/database.
    let (status, _, _) = send(
        &app,
        Method::GET,
        "/api/kanban/reset-session?card_id=1797000000000000002",
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    let (status, _, _) = post_json(
        &app,
        "/api/kanban/reset-session",
        "not json",
        Some("http://evil.test"),
        Some("localhost"),
    )
    .await;
    assert_eq!(status, StatusCode::FORBIDDEN);

    let (status, body) = post(&app, "/api/kanban/reset-session", "{}").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "card_id is required");
    let (status, body) = post(&app, "/api/kanban/reset-session", r#"{"card_id":"bad/id"}"#).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "invalid card_id");
    let (status, body) = post(&app, "/api/kanban/reset-session", "[]").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "Expected JSON object");
    let (status, body) = post(
        &app,
        "/api/kanban/reset-session",
        r#"{"card_id":"1797000000000000003"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        body,
        serde_json::json!({"ok": true, "card_id": "1797000000000000003"})
    );

    let missing = "1797000000000000999";
    let (status, body) = post(
        &app,
        "/api/kanban/reset-session",
        &format!(r#"{{"card_id":"{missing}"}}"#),
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(body["error"], format!("card {missing} not found"));

    // Success clears the footer and records a handoff under state/handoffs.
    let (status, body) = post(
        &app,
        "/api/kanban/reset-session",
        &format!(r#"{{"card_id":" {seeded} "}}"#),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, serde_json::json!({"ok": true, "card_id": seeded}));
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={seeded}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(detail["card"]["description"], "Body text");
    assert_eq!(detail["card"]["has_session"], false);
    assert!(detail["card"]["session_id"].is_null());
    let handoff_path = dir
        .path()
        .join("state/handoffs")
        .join(format!("{seeded}.json"));
    let handoff: Value = serde_json::from_slice(&std::fs::read(&handoff_path).unwrap()).unwrap();
    assert_eq!(handoff["task_id"], seeded);
    assert_eq!(handoff["provider"], "opencode");
    assert_eq!(handoff["old_session_id"], "ses_abc");
    assert!(handoff["context_tokens"].is_null());

    // A card without a session is a no-op; an unfinished audit is a 409.
    let (status, body) = post(
        &app,
        "/api/kanban/reset-session",
        r#"{"card_id":"1797000000000000001"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(body["ok"].as_bool().unwrap());
    let journal = belphegord::journal::Journal::new(dir.path().join("state"), 3600.0);
    journal.start_run(&belphegord::journal::RunStart {
        task_id: "1797000000000000001",
        agent: "opencode",
        kind: Some("audit"),
        ..Default::default()
    });
    let fresh_app = app_for(&db);
    let (status, body) = post(
        &fresh_app,
        "/api/kanban/reset-session",
        r#"{"card_id":"1797000000000000001"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(body["error"], "an audit is running; wait for it to finish");
}

/// `post` returns the parsed JSON body for the route's exact bytes.
async fn post(app: &Router, uri: &str, payload: &str) -> (StatusCode, Value) {
    let (status, _, bytes) = post_json(app, uri, payload, None, None).await;
    let value = serde_json::from_slice(&bytes)
        .unwrap_or_else(|err| panic!("{uri} returned non-JSON {bytes:?}: {err}"));
    (status, value)
}

#[tokio::test]
async fn transcript_routes_validate_queries_and_stream_snapshot_then_done() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    for (uri, error) in [
        (
            "/api/kanban/transcript?card_id=1797000000000000001",
            "card_id and node_id are required",
        ),
        (
            "/api/kanban/transcript?card_id=1797000000000000001&node_id=n1&after=x",
            "after must be an integer",
        ),
        (
            "/api/kanban/transcript?card_id=1797000000000000001&node_id=n1&limit=x",
            "limit must be an integer",
        ),
        (
            "/api/kanban/transcript?card_id=1797000000000000001&node_id=n1&updated_after=-1",
            "updated_after must be a non-negative integer",
        ),
        (
            "/api/kanban/transcript/stream?card_id=1797000000000000001&node_id=n1&limit=x",
            "limit must be an integer",
        ),
        ("/api/kanban/activity", "card_id is required"),
    ] {
        let (status, body) = get_json(&app, uri).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{uri}");
        assert_eq!(body["error"], error, "{uri}");
    }

    // Missing card is a 400 detail error.
    let (status, body) = get_json(&app, "/api/kanban/transcript?card_id=missing&node_id=n1").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "card missing not found");

    // An unknown node on a real card is an empty page, not an error.
    let (status, body) = get_json(
        &app,
        "/api/kanban/transcript?card_id=1797000000000000001&node_id=ses_unknown&tail=1&updated_after=0",
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["node_id"], "ses_unknown");
    assert_eq!(body["entries"], serde_json::json!([]));
    assert_eq!(body["done"], true);
    assert_eq!(body["available"], false);

    // The stream answers the SSE headers and snapshot+done for a dead node.
    let (status, headers, bytes) = send(
        &app,
        Method::GET,
        "/api/kanban/transcript/stream?card_id=1797000000000000001&node_id=ses_unknown",
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "text/event-stream"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-cache");
    assert_eq!(headers.get(header::CONNECTION).unwrap(), "close");
    assert_eq!(headers.get("x-accel-buffering").unwrap(), "no");
    assert!(headers.get(header::CONTENT_LENGTH).is_none());
    let text = String::from_utf8(bytes).unwrap();
    assert!(text.starts_with("event: snapshot\ndata: {"), "{text}");
    assert!(
        text.ends_with("event: done\ndata: {\"done\":true}\n\n"),
        "{text}"
    );

    // Activity answers the run history/agent tree for the card.
    let (status, body) = get_json(&app, "/api/kanban/activity?card_id=1797000000000000001").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["card_id"], "1797000000000000001");
    assert!(body["runs"].is_array());
    assert!(body["nodes"].is_array());
}

#[tokio::test]
async fn live_provider_switch_updates_setup_guard_and_activity() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let card = "1797000000000000001";
    {
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(&format!(
            r#"
INSERT INTO labels(id, board_id, title, color, position, created_at, updated_at)
    VALUES ('1797000000000000016', 'b1', 'session:ses_live', '1e88e5', 2, '{NOW}', '{NOW}');
INSERT INTO card_labels(card_id, label_id, created_at)
    VALUES ('{card}', '1797000000000000016', '{NOW}');
"#
        ))
        .unwrap();
    }
    let config_file = dir.path().join("config.toml");
    std::fs::write(&config_file, "[runtime]\nagent_provider = \"opencode\"\n").unwrap();
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            config_file.display().to_string(),
        ),
        ("BELPHEGOR_BOARD_DB".to_string(), db.display().to_string()),
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            dir.path().join("tasks").display().to_string(),
        ),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.path().join("state").display().to_string(),
        ),
        (
            "BELPHEGOR_REPOS_ROOT".to_string(),
            dir.path().join("repos").display().to_string(),
        ),
    ]);
    let app = settings_app_for(&config_file, env);
    let signature = belphegord::approvals_format::sign_setup("", card);
    let uri = format!("/setup?t={card}&s={signature}");

    // Startup provider is opencode, so the ses_ session is already started.
    let (status, page) = get(&app, &uri).await;
    assert_eq!(status, StatusCode::CONFLICT, "{page}");
    assert!(page.contains("already has an active session"), "{page}");
    let (status, body) = get_json(&app, &format!("/api/kanban/activity?card_id={card}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["nodes"][0]["name"], "opencode main session");

    // Switching live provider to claude makes the ses_ session incompatible
    // with the active provider and updates the setup page + activity agent.
    let (status, body) = post(
        &app,
        "/api/settings",
        r#"{"settings":{"BELPHEGOR_AGENT_PROVIDER":"claude"}}"#,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["restart_required"], false);

    let (status, page) = get(&app, &uri).await;
    assert_eq!(status, StatusCode::OK, "{page}");
    assert!(page.contains("Start Claude"), "{page}");
    let (status, body) = get_json(&app, &format!("/api/kanban/activity?card_id={card}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["nodes"][0]["name"], "claude main session");
}

#[tokio::test]
async fn create_card_with_trigger_label_queues_behind_a_full_runner() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let mut config = base_config(&db);
    config.max_concurrent = 1;
    let env = HashMap::from([(
        "BELPHEGOR_CONFIG_FILE".to_string(),
        config.config_file.display().to_string(),
    )]);
    let settings = Settings::load(&env);
    let active_jobs = Arc::new(std::sync::Mutex::new(HashMap::new()));
    let runner =
        belphegord::runner::Runner::new(config.clone(), env.clone(), Arc::clone(&active_jobs));
    // Hold the only slot so the created card can only queue.
    let holder = "1797000000000000001";
    runner
        .jobs()
        .acquire_slot(runner.board(), holder, "hold", "run", None)
        .unwrap();
    let app = router(AppState {
        config: Arc::new(config),
        settings: Arc::new(std::sync::RwLock::new(settings)),
        env: Arc::new(std::sync::Mutex::new(env)),
        active_jobs,
        runner: Arc::clone(&runner),
        version: Arc::from(VERSION.trim()),
        build_id: Arc::from("testbuild"),
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    });

    let before_cards = cards_count(&db);
    let before_links = link_rows(&db);
    let (status, body) = post(
        &app,
        "/api/kanban/cards",
        r#"{"board_id":"b1","list_id":"l1","title":"Blocked trigger","labels":["ai"],"blocker_ids":["nope2"]}"#,
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    assert_eq!(body, serde_json::json!({"error": "unknown card"}));
    assert_eq!(cards_count(&db), before_cards);
    assert_eq!(link_rows(&db), before_links);
    assert!(runner.queued_ids().is_empty());

    let third = "1797000000000000003";
    let (status, body) = post(
        &app,
        "/api/kanban/cards",
        r#"{"board_id":"b1","list_id":"l1","title":"Triggered","labels":["ai"],"blocker_ids":["1797000000000000003"]}"#,
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let card_id = body["card"]["id"].as_str().unwrap().to_string();
    assert_eq!(body["card"]["blocked_by"][0]["id"], third);
    assert_eq!(body["card"]["active"], "queued");
    let (status, detail) = get_json(&app, &format!("/api/kanban/card?card_id={card_id}")).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(detail["card"]["active"], "queued");
    assert_eq!(
        detail["runs"][0],
        serde_json::json!({"id": card_id, "kind": "queued", "status": "queued", "active": true})
    );

    runner.cancel_queued(&card_id);
    runner.jobs().finish_job(holder);
    runner.jobs().release_slot();
    runner.shutdown();
}

#[tokio::test]
async fn audit_route_gates_and_enqueues_without_moving() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let mut config = base_config(&db);
    config.max_concurrent = 1;
    let env = HashMap::from([(
        "BELPHEGOR_CONFIG_FILE".to_string(),
        config.config_file.display().to_string(),
    )]);
    let settings = Settings::load(&env);
    let active_jobs = Arc::new(std::sync::Mutex::new(HashMap::new()));
    let runner =
        belphegord::runner::Runner::new(config.clone(), env.clone(), Arc::clone(&active_jobs));
    let holder = "1797000000000000001";
    runner
        .jobs()
        .acquire_slot(runner.board(), holder, "hold", "run", None)
        .unwrap();
    let app = router(AppState {
        config: Arc::new(config),
        settings: Arc::new(std::sync::RwLock::new(settings)),
        env: Arc::new(std::sync::Mutex::new(env)),
        active_jobs,
        runner: Arc::clone(&runner),
        version: Arc::from(VERSION.trim()),
        build_id: Arc::from("testbuild"),
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    });

    for method in [
        Method::GET,
        Method::HEAD,
        Method::PUT,
        Method::PATCH,
        Method::DELETE,
        Method::OPTIONS,
    ] {
        let (status, headers, body) = send(&app, method.clone(), "/api/kanban/audit").await;
        assert_bare_404(
            status,
            &headers,
            &body,
            &format!("{method} /api/kanban/audit"),
        );
    }

    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/audit",
        r#"{"card_id":"1797000000000000002"}"#,
        Some("http://evil.test"),
        Some("localhost:8787"),
    )
    .await;
    assert_eq!(status, StatusCode::FORBIDDEN);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "cross-origin writes are not allowed"}"#
    );

    let (status, _, bytes) = post_json(&app, "/api/kanban/audit", "{not json", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert!(
        String::from_utf8(bytes)
            .unwrap()
            .starts_with(r#"{"error": "Invalid JSON body"#)
    );

    let (status, _, bytes) = post_json(&app, "/api/kanban/audit", "[]", None, None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "Expected JSON object"}"#
    );

    for body in ["{}", r#"{"card_id":"   "}"#] {
        let (status, _, bytes) = post_json(&app, "/api/kanban/audit", body, None, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        assert_eq!(
            String::from_utf8(bytes).unwrap(),
            r#"{"error": "card_id is required"}"#,
            "{body}"
        );
    }

    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/audit",
        r#"{"card_id":"../bad"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "invalid card_id"}"#
    );

    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/audit",
        r#"{"card_id":"999"}"#,
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "card 999 not found"}"#
    );

    let target = "1797000000000000002";
    let (status, headers, bytes) = post_json(
        &app,
        "/api/kanban/audit",
        &format!(r#"{{"card_id":"  {target}  "}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json; charset=utf-8"
    );
    assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        format!(r#"{{"ok": true, "card_id": "{target}", "queued": true}}"#)
    );
    let conn = Connection::open(&db).unwrap();
    let list_id: String = conn
        .query_row("SELECT list_id FROM cards WHERE id = ?1", [target], |row| {
            row.get(0)
        })
        .unwrap();
    assert_eq!(list_id, "l1", "audit does not move the card");
    let labels: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM card_labels cl JOIN labels l ON l.id = cl.label_id \
             WHERE cl.card_id = ?1 AND l.title = 'audit-request'",
            [target],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(labels, 1);
    drop(conn);

    // Duplicate request stays idempotent and answers the same body.
    let (status, _, bytes) = post_json(
        &app,
        "/api/kanban/audit",
        &format!(r#"{{"card_id":"{target}"}}"#),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        format!(r#"{{"ok": true, "card_id": "{target}", "queued": true}}"#)
    );

    runner.cancel_queued(target);
    runner.jobs().finish_job(holder);
    runner.jobs().release_slot();
    runner.shutdown();
}

#[tokio::test]
async fn setup_route_shows_board_target_and_starts_without_repo_selector() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let card = "1797000000000000001";
    {
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(&format!(
            r#"
INSERT INTO labels(id, board_id, title, color, position, created_at, updated_at)
    VALUES ('1797000000000000015', 'b1', 'repo:stale', '1e88e5', 2, '{NOW}', '{NOW}');
INSERT INTO card_labels(card_id, label_id, created_at)
    VALUES ('{card}', '1797000000000000015', '{NOW}');
INSERT INTO comments(id, card_id, body_text, body_raw, author_kind, author_username, created_at, updated_at)
    VALUES ('1797000000000000021', '{card}', '### ⚙️ Configure this run

Pick a target', '', 'bot', '', '{NOW}', '{NOW}');
"#
        ))
        .unwrap();
    }
    let config = base_config(&db);
    let env = HashMap::from([
        ("HOME".to_string(), dir.path().display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            dir.path().join("config.toml").display().to_string(),
        ),
    ]);
    let settings = Settings::load(&env);
    let active_jobs = Arc::new(std::sync::Mutex::new(HashMap::new()));
    let runner =
        belphegord::runner::Runner::new(config.clone(), env.clone(), Arc::clone(&active_jobs));
    let seen = Arc::new(std::sync::Mutex::new(Vec::<String>::new()));
    let sink = Arc::clone(&seen);
    runner
        .runtime()
        .jobs
        .configure(move |task_id| sink.lock().unwrap().push(task_id.to_string()));
    let state = AppState {
        config: Arc::new(config),
        settings: Arc::new(std::sync::RwLock::new(settings)),
        env: Arc::new(std::sync::Mutex::new(env)),
        active_jobs,
        runner,
        version: Arc::from(VERSION.trim()),
        build_id: Arc::from("testbuild"),
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    };
    let app = router(state);
    let signature = belphegord::approvals_format::sign_setup("", card);
    let uri = format!("/setup?t={card}&s={signature}");

    let (status, page) = get(&app, &uri).await;
    assert_eq!(status, StatusCode::OK, "{page}");
    assert!(page.contains("Workspace target: scratch workspace on board `General`"));
    assert!(!page.contains("<select"));
    assert!(!page.contains("name=\"repo\""));
    assert!(!page.contains("custom_path"));

    // Stale legacy form fields are ignored instead of rejecting the setup click.
    let (status, _, bytes) = post_raw(
        &app,
        &uri,
        b"repo=missing&custom_path=/not/a/repo",
        Some("application/x-www-form-urlencoded"),
        None,
        None,
    )
    .await;
    let page = String::from_utf8_lossy(&bytes);
    assert_eq!(status, StatusCode::OK, "{page}");
    assert!(page.contains("Configured: scratch workspace on board `General`"));

    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        if seen.lock().unwrap().iter().any(|id| id == card) {
            break;
        }
        assert!(Instant::now() < deadline, "setup did not enqueue {card}");
        std::thread::sleep(Duration::from_millis(5));
    }
    let conn = Connection::open(&db).unwrap();
    let comment: String = conn
        .query_row(
            "SELECT body_text FROM comments WHERE id = '1797000000000000021'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert!(comment.contains("⚙️ _Configured:"), "{comment}");
    assert!(
        comment.contains("scratch workspace on board `General`"),
        "{comment}"
    );
    assert!(comment.contains("starting run"), "{comment}");
    // Legacy repo labels are left alone by setup (lifecycle purge owns removal).
    let label: String = conn
        .query_row(
            "SELECT title FROM labels WHERE id = '1797000000000000015'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(label, "repo:stale");
    let linked: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM card_labels WHERE card_id = ?1 AND label_id = '1797000000000000015'",
            [card],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(linked, 1);
}

fn held_runner_app(db: &Path, holder: &str) -> (axum::Router, Arc<belphegord::runner::Runner>) {
    Connection::open(db)
        .unwrap()
        .execute(
            "INSERT OR IGNORE INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at) \
             VALUES (?1, 'b1', 'l2', 'Holder', '', 99, ?2, ?2)",
            rusqlite::params![holder, NOW],
        )
        .unwrap();
    let mut config = base_config(db);
    config.max_concurrent = 1;
    let env = HashMap::from([(
        "BELPHEGOR_CONFIG_FILE".to_string(),
        config.config_file.display().to_string(),
    )]);
    let settings = Settings::load(&env);
    let active_jobs = Arc::new(std::sync::Mutex::new(HashMap::new()));
    let runner =
        belphegord::runner::Runner::new(config.clone(), env.clone(), Arc::clone(&active_jobs));
    runner
        .jobs()
        .acquire_slot(runner.board(), holder, "hold", "run", None)
        .unwrap();
    let app = router(AppState {
        config: Arc::new(config),
        settings: Arc::new(std::sync::RwLock::new(settings)),
        env: Arc::new(std::sync::Mutex::new(env)),
        active_jobs,
        runner: Arc::clone(&runner),
        version: Arc::from(VERSION.trim()),
        build_id: Arc::from("testbuild"),
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    });
    (app, runner)
}

fn wait_for_queued(runner: &belphegord::runner::Runner, card_id: &str) {
    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        if runner.queued_ids().iter().any(|id| id == card_id) {
            return;
        }
        assert!(Instant::now() < deadline, "did not enqueue {card_id}");
        std::thread::sleep(Duration::from_millis(5));
    }
}

#[tokio::test]
async fn move_card_to_done_enqueues_unblocked_dependents_and_keeps_still_blocked_un_enqueued() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    Connection::open(&db)
        .unwrap()
        .execute_batch(&format!(
            "INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) \
             VALUES ('l4', 'b1', 'Queue', 'active', 4, '{NOW}', '{NOW}');
             UPDATE cards SET list_id = 'l4' WHERE id = '1797000000000000002';
             INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at) VALUES
                ('1797000000000000004', 'b1', 'l4', 'Still Blocked', '', 2, '{NOW}', '{NOW}'),
                ('1797000000000000005', 'b1', 'l1', 'Other Blocker', '', 3, '{NOW}', '{NOW}');
             INSERT INTO card_labels(card_id, label_id, created_at)
                VALUES ('1797000000000000004', '1797000000000000010', '{NOW}');
             INSERT INTO card_links(blocker_id, blocked_id, created_at) VALUES
                ('1797000000000000001', '1797000000000000004', '{NOW}'),
                ('1797000000000000005', '1797000000000000004', '{NOW}');"
        ))
        .unwrap();

    let holder = "1797000000000000999";
    let (app, runner) = held_runner_app(&db, holder);
    let first = "1797000000000000001";
    let second = "1797000000000000002";
    let fourth = "1797000000000000004";

    let (status, body) = post(
        &app,
        "/api/kanban/move",
        &format!(r#"{{"card_id":"{first}","list_id":"l2"}}"#),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["result"], true);

    wait_for_queued(&runner, second);
    assert!(!runner.queued_ids().iter().any(|id| id == fourth));

    runner.cancel_queued(second);
    runner.jobs().finish_job(holder);
    runner.jobs().release_slot();
    runner.shutdown();
}

#[tokio::test]
async fn links_remove_enqueues_unblocked_triggered_card() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    Connection::open(&db)
        .unwrap()
        .execute_batch(&format!(
            "INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) \
             VALUES ('l4', 'b1', 'Queue', 'active', 4, '{NOW}', '{NOW}');
             UPDATE cards SET list_id = 'l4' WHERE id = '1797000000000000002';"
        ))
        .unwrap();

    let holder = "1797000000000000999";
    let (app, runner) = held_runner_app(&db, holder);
    let first = "1797000000000000001";
    let second = "1797000000000000002";

    let (status, body) = post(
        &app,
        "/api/kanban/links",
        &format!(r#"{{"card_id":"{second}","blocker_id":"{first}","action":"remove"}}"#),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body}");

    wait_for_queued(&runner, second);

    runner.cancel_queued(second);
    runner.jobs().finish_job(holder);
    runner.jobs().release_slot();
    runner.shutdown();
}

#[tokio::test]
async fn delete_card_enqueues_previously_blocked_triggered_card() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    Connection::open(&db)
        .unwrap()
        .execute_batch(&format!(
            "INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) \
             VALUES ('l4', 'b1', 'Queue', 'active', 4, '{NOW}', '{NOW}');
             UPDATE cards SET list_id = 'l4' WHERE id = '1797000000000000002';"
        ))
        .unwrap();

    let holder = "1797000000000000999";
    let (app, runner) = held_runner_app(&db, holder);
    let first = "1797000000000000001";
    let second = "1797000000000000002";

    let (status, body) = post(
        &app,
        "/api/kanban/delete",
        &format!(r#"{{"card_id":"{first}"}}"#),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["deleted"], true);

    wait_for_queued(&runner, second);

    runner.cancel_queued(second);
    runner.jobs().finish_job(holder);
    runner.jobs().release_slot();
    runner.shutdown();
}
