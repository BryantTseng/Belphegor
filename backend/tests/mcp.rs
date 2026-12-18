//! Contract tests for the stateless Streamable HTTP MCP endpoint (`POST /mcp`).

use std::collections::HashMap;
use std::path::Path;
use std::sync::Arc;

use axum::Router;
use axum::body::Body;
use axum::http::{HeaderMap, Method, Request, StatusCode, header};
use rusqlite::Connection;
use serde_json::{Value, json};
use tower::ServiceExt;

use belphegord::api::{AppState, router};
use belphegord::config::{Config, VERSION};
use belphegord::settings::Settings;

const NOW: &str = "2026-01-01T00:00:00Z";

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
CREATE TABLE card_labels (
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    label_id TEXT NOT NULL REFERENCES labels(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (card_id, label_id)
);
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
CREATE TABLE checklists (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE checklist_items (
    id TEXT PRIMARY KEY,
    checklist_id TEXT NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0 CHECK (done IN (0, 1)),
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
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
CREATE TABLE card_links (
    blocker_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    blocked_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (blocker_id, blocked_id)
);
CREATE TABLE board_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"#;

fn seed_db(dir: &Path) -> std::path::PathBuf {
    let path = dir.join("board.sqlite3");
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch(SCHEMA).unwrap();
    conn.execute_batch(&format!(
        r#"
INSERT INTO boards(id, name, position, created_at, updated_at)
    VALUES ('b1', 'General', 0, '{NOW}', '{NOW}');
INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) VALUES
    ('l1', 'b1', 'To-Do', 'active', 1, '{NOW}', '{NOW}'),
    ('l2', 'b1', 'Done', 'closed', 2, '{NOW}', '{NOW}');
INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at)
    VALUES ('1797000000000000001', 'b1', 'l1', 'First', '', 1, '{NOW}', '{NOW}');
INSERT INTO board_meta(key, value) VALUES ('schema_version', '1'), ('created_at', '{NOW}');
"#
    ))
    .unwrap();
    let _mode: String = conn
        .query_row("PRAGMA journal_mode=WAL", [], |row| row.get(0))
        .unwrap();
    drop(conn);
    path
}

fn base_config(db: &Path) -> Config {
    let state_root = db.parent().unwrap().join("state");
    Config {
        bind: "127.0.0.1".to_string(),
        port: 8788,
        db_path: db.to_path_buf(),
        attachments_dir: db.parent().unwrap().join("attachments"),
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

fn app_for(db: &Path) -> Router {
    let config = base_config(db);
    let dir = db.parent().unwrap().to_path_buf();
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
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    })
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

async fn post_mcp(app: &Router, body: &str) -> (StatusCode, HeaderMap, Vec<u8>) {
    let request = Request::builder()
        .method(Method::POST)
        .uri("/mcp")
        .header(header::CONTENT_TYPE, "application/json")
        .header(header::CONTENT_LENGTH, body.len().to_string())
        .body(Body::from(body.to_string()))
        .unwrap();
    send_request(app, request).await
}

async fn rpc(app: &Router, request: Value) -> Value {
    let (status, headers, bytes) = post_mcp(app, &request.to_string()).await;
    assert_eq!(
        status,
        StatusCode::OK,
        "{}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        headers.get(header::CONTENT_TYPE).unwrap(),
        "application/json"
    );
    serde_json::from_slice(&bytes).unwrap()
}

async fn call_tool(app: &Router, name: &str, arguments: Value) -> Value {
    let response = rpc(
        app,
        json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": { "name": name, "arguments": arguments },
        }),
    )
    .await;
    response["result"].clone()
}

#[tokio::test]
async fn initialize_ping_and_notifications() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let response = rpc(
        &app,
        json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": { "name": "test", "version": "1" },
            },
        }),
    )
    .await;
    assert_eq!(response["result"]["protocolVersion"], "2025-03-26");
    assert_eq!(
        response["result"]["capabilities"]["tools"]["listChanged"],
        false
    );
    assert_eq!(response["result"]["serverInfo"]["name"], "belphegor");
    assert_eq!(response["result"]["serverInfo"]["version"], VERSION.trim());

    let response = rpc(
        &app,
        json!({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": { "protocolVersion": "1999-01-01" },
        }),
    )
    .await;
    assert_eq!(response["result"]["protocolVersion"], "2025-06-18");

    let (status, _, bytes) = post_mcp(
        &app,
        r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::ACCEPTED);
    assert!(bytes.is_empty());

    let response = rpc(&app, json!({ "jsonrpc": "2.0", "id": 3, "method": "ping" })).await;
    assert_eq!(response["result"], json!({}));
}

#[tokio::test]
async fn tools_list_includes_all_thirteen_with_schemas() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let response = rpc(
        &app,
        json!({ "jsonrpc": "2.0", "id": 1, "method": "tools/list" }),
    )
    .await;
    let tools = response["result"]["tools"].as_array().unwrap();
    let mut names: Vec<&str> = tools
        .iter()
        .map(|tool| tool["name"].as_str().unwrap())
        .collect();
    names.sort();
    assert_eq!(
        names,
        [
            "audit_card",
            "comment_card",
            "create_card",
            "delete_card",
            "edit_card",
            "get_board",
            "get_card",
            "interrupt_card",
            "list_boards",
            "move_card",
            "stop_card",
            "update_labels",
            "update_links",
        ]
    );
    for tool in tools {
        assert!(!tool["description"].as_str().unwrap().is_empty());
        assert_eq!(tool["inputSchema"]["type"], "object");
        assert!(tool["inputSchema"]["properties"].is_object());
        assert!(tool["inputSchema"]["required"].is_array());
        assert!(tool["annotations"].is_object());
    }
    let list_boards = tools
        .iter()
        .find(|tool| tool["name"] == "list_boards")
        .unwrap();
    assert_eq!(list_boards["annotations"]["readOnlyHint"], true);
    let delete_card = tools
        .iter()
        .find(|tool| tool["name"] == "delete_card")
        .unwrap();
    assert_eq!(delete_card["annotations"]["destructiveHint"], true);
    let create_card = tools
        .iter()
        .find(|tool| tool["name"] == "create_card")
        .unwrap();
    assert!(create_card["inputSchema"]["properties"]["blocked_by"].is_object());
}

#[tokio::test]
async fn card_dependencies_mcp() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    // 1. create_card with blocked_by
    let result = call_tool(
        &app,
        "create_card",
        json!({
            "board_id": "b1",
            "list_id": "l1",
            "title": "Blocker Card",
        }),
    )
    .await;
    assert!(result.get("isError").is_none(), "{result}");
    let blocker_created: Value =
        serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
    let blocker_id = blocker_created["card"]["id"].as_str().unwrap().to_string();

    let result = call_tool(
        &app,
        "create_card",
        json!({
            "board_id": "b1",
            "list_id": "l1",
            "title": "Blocked Card",
            "blocked_by": [blocker_id.clone()],
        }),
    )
    .await;
    assert!(result.get("isError").is_none(), "{result}");
    let blocked_created: Value =
        serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
    let blocked_id = blocked_created["card"]["id"].as_str().unwrap().to_string();
    assert_eq!(
        blocked_created["card"]["blocked_by"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    assert_eq!(blocked_created["card"]["blocked_by"][0]["id"], blocker_id);

    // verify get_card on blocked and blocker cards
    let res_blocked = call_tool(&app, "get_card", json!({ "card_id": blocked_id })).await;
    let detail_blocked: Value =
        serde_json::from_str(res_blocked["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(detail_blocked["card"]["blocked_by"][0]["id"], blocker_id);

    let res_blocker = call_tool(&app, "get_card", json!({ "card_id": blocker_id })).await;
    let detail_blocker: Value =
        serde_json::from_str(res_blocker["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(detail_blocker["card"]["blocks"][0]["id"], blocked_id);

    // verify get_board reflects the link
    let res_board = call_tool(&app, "get_board", json!({ "board_id": "b1" })).await;
    let board_snapshot: Value =
        serde_json::from_str(res_board["content"][0]["text"].as_str().unwrap()).unwrap();
    let bc = board_snapshot["cards"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["id"] == blocked_id)
        .unwrap();
    assert_eq!(bc["blocked_by"][0]["id"], blocker_id);

    // 2. create_card with invalid blocked_by (non-array -> -32602)
    let response = rpc(
        &app,
        json!({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "create_card",
                "arguments": {
                    "board_id": "b1",
                    "list_id": "l1",
                    "title": "Bad 1",
                    "blocked_by": "not-an-array"
                }
            }
        }),
    )
    .await;
    assert_eq!(response["error"]["code"], -32602);

    // non-string item -> -32602
    let response = rpc(
        &app,
        json!({
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "create_card",
                "arguments": {
                    "board_id": "b1",
                    "list_id": "l1",
                    "title": "Bad 2",
                    "blocked_by": [123]
                }
            }
        }),
    )
    .await;
    assert_eq!(response["error"]["code"], -32602);

    // blank string item -> -32602
    let response = rpc(
        &app,
        json!({
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "create_card",
                "arguments": {
                    "board_id": "b1",
                    "list_id": "l1",
                    "title": "Bad 3",
                    "blocked_by": ["   "]
                }
            }
        }),
    )
    .await;
    assert_eq!(response["error"]["code"], -32602);

    // unknown blocker card ID -> MCP isError: true and no partial card created
    let result = call_tool(
        &app,
        "create_card",
        json!({
            "board_id": "b1",
            "list_id": "l1",
            "title": "Unknown Blocker Test",
            "blocked_by": ["9999999999999999999"]
        }),
    )
    .await;
    assert_eq!(result["isError"], true);

    let res_board = call_tool(&app, "get_board", json!({ "board_id": "b1" })).await;
    let board_snapshot: Value =
        serde_json::from_str(res_board["content"][0]["text"].as_str().unwrap()).unwrap();
    assert!(
        board_snapshot["cards"]
            .as_array()
            .unwrap()
            .iter()
            .all(|c| c["title"] != "Unknown Blocker Test")
    );

    // 3. update_links add and remove on existing cards
    let res_c3 = call_tool(
        &app,
        "create_card",
        json!({ "board_id": "b1", "list_id": "l1", "title": "Card C3" }),
    )
    .await;
    let c3_id = serde_json::from_str::<Value>(res_c3["content"][0]["text"].as_str().unwrap())
        .unwrap()["card"]["id"]
        .as_str()
        .unwrap()
        .to_string();
    let res_c4 = call_tool(
        &app,
        "create_card",
        json!({ "board_id": "b1", "list_id": "l1", "title": "Card C4" }),
    )
    .await;
    let c4_id = serde_json::from_str::<Value>(res_c4["content"][0]["text"].as_str().unwrap())
        .unwrap()["card"]["id"]
        .as_str()
        .unwrap()
        .to_string();

    let result = call_tool(
        &app,
        "update_links",
        json!({
            "card_id": c4_id,
            "blocker_id": c3_id,
            "action": "add",
        }),
    )
    .await;
    assert!(result.get("isError").is_none(), "{result}");

    let res_c4_get = call_tool(&app, "get_card", json!({ "card_id": c4_id })).await;
    let detail_c4: Value =
        serde_json::from_str(res_c4_get["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(detail_c4["card"]["blocked_by"][0]["id"], c3_id);

    // remove link
    let result = call_tool(
        &app,
        "update_links",
        json!({
            "card_id": c4_id,
            "blocker_id": c3_id,
            "action": "remove",
        }),
    )
    .await;
    assert!(result.get("isError").is_none(), "{result}");

    let res_c4_get2 = call_tool(&app, "get_card", json!({ "card_id": c4_id })).await;
    let detail_c4_2: Value =
        serde_json::from_str(res_c4_get2["content"][0]["text"].as_str().unwrap()).unwrap();
    assert!(
        detail_c4_2["card"]["blocked_by"]
            .as_array()
            .unwrap()
            .is_empty()
    );

    // 4. update_links error cases
    // self-link
    let result = call_tool(
        &app,
        "update_links",
        json!({
            "card_id": c3_id,
            "blocker_id": c3_id,
            "action": "add",
        }),
    )
    .await;
    assert_eq!(result["isError"], true);
    assert!(
        result["content"][0]["text"]
            .as_str()
            .unwrap()
            .contains("self link")
    );

    // cycle (c3 blocks c4, then c4 blocks c3)
    call_tool(
        &app,
        "update_links",
        json!({ "card_id": c4_id, "blocker_id": c3_id, "action": "add" }),
    )
    .await;
    let result = call_tool(
        &app,
        "update_links",
        json!({
            "card_id": c3_id,
            "blocker_id": c4_id,
            "action": "add",
        }),
    )
    .await;
    assert_eq!(result["isError"], true);
    assert!(
        result["content"][0]["text"]
            .as_str()
            .unwrap()
            .contains("cycle")
    );
    // cleanup link
    call_tool(
        &app,
        "update_links",
        json!({ "card_id": c4_id, "blocker_id": c3_id, "action": "remove" }),
    )
    .await;

    // cross-board link
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(
        r#"
        INSERT INTO boards(id, name, position, created_at, updated_at) VALUES ('b2', 'Other Board', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) VALUES ('l2_list', 'b2', 'To-Do', 'active', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at) VALUES ('1797000000000000999', 'b2', 'l2_list', 'Foreign', '', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
    "#,
    )
    .unwrap();
    drop(conn);

    let result = call_tool(
        &app,
        "update_links",
        json!({
            "card_id": c3_id,
            "blocker_id": "1797000000000000999",
            "action": "add",
        }),
    )
    .await;
    assert_eq!(result["isError"], true);
    assert!(
        result["content"][0]["text"]
            .as_str()
            .unwrap()
            .contains("cross board")
    );

    // unknown card
    let result = call_tool(
        &app,
        "update_links",
        json!({
            "card_id": "9999999999999999999",
            "blocker_id": c3_id,
            "action": "add",
        }),
    )
    .await;
    assert_eq!(result["isError"], true);
    assert!(
        result["content"][0]["text"]
            .as_str()
            .unwrap()
            .contains("unknown card")
    );

    // invalid action (-32602)
    let response = rpc(
        &app,
        json!({
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {
                "name": "update_links",
                "arguments": {
                    "card_id": c3_id,
                    "blocker_id": c4_id,
                    "action": "invalid"
                }
            }
        }),
    )
    .await;
    assert_eq!(response["error"]["code"], -32602);
}

#[tokio::test]
async fn tools_call_board_lifecycle() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let result = call_tool(&app, "list_boards", json!({})).await;
    assert!(result.get("isError").is_none());
    let boards: Value =
        serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(boards["boards"][0]["id"], "b1");

    let result = call_tool(
        &app,
        "create_card",
        json!({
            "board_id": "b1",
            "list_id": "l1",
            "title": "MCP card",
            "description": "Created via MCP",
            "labels": ["feature"],
        }),
    )
    .await;
    assert!(result.get("isError").is_none(), "{result}");
    let created: Value =
        serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(created["ok"], true);
    assert_eq!(created["card"]["title"], "MCP card");
    assert_eq!(created["card"]["labels"][0]["title"], "feature");
    let card_id = created["card"]["id"].as_str().unwrap().to_string();

    let result = call_tool(&app, "get_card", json!({ "card_id": card_id })).await;
    assert!(result.get("isError").is_none());
    let detail: Value =
        serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(detail["card"]["id"], card_id);
    assert_eq!(detail["card"]["title"], "MCP card");

    let result = call_tool(
        &app,
        "comment_card",
        json!({ "card_id": card_id, "text": "hello from mcp" }),
    )
    .await;
    assert!(result.get("isError").is_none(), "{result}");
    let comment: Value =
        serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(comment["ok"], true);

    let result = call_tool(&app, "get_card", json!({ "card_id": card_id })).await;
    let detail: Value =
        serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap();
    assert_eq!(detail["card"]["comments"][0]["body_text"], "hello from mcp");
}

#[tokio::test]
async fn tool_and_protocol_errors() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    // Managed/access labels are rejected by the existing API handler as an
    // MCP tool error (`isError`), never an HTTP 500.
    let result = call_tool(
        &app,
        "update_labels",
        json!({
            "card_id": "1797000000000000001",
            "action": "add",
            "title": "access:pr",
        }),
    )
    .await;
    assert_eq!(result["isError"], true);
    assert!(
        result["content"][0]["text"]
            .as_str()
            .unwrap()
            .contains("bridge-managed labels")
    );

    // Missing required params and unknown tools are JSON-RPC -32602.
    let response = rpc(
        &app,
        json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": { "name": "get_card", "arguments": {} },
        }),
    )
    .await;
    assert_eq!(response["error"]["code"], -32602);

    let response = rpc(
        &app,
        json!({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": { "name": "no_such_tool", "arguments": {} },
        }),
    )
    .await;
    assert_eq!(response["error"]["code"], -32602);

    // Unknown methods are -32601.
    let response = rpc(
        &app,
        json!({ "jsonrpc": "2.0", "id": 3, "method": "no/such/method" }),
    )
    .await;
    assert_eq!(response["error"]["code"], -32601);

    // Malformed JSON is -32700.
    let (status, _, bytes) = post_mcp(&app, "{not json").await;
    assert_eq!(status, StatusCode::OK);
    let response: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(response["error"]["code"], -32700);
    assert!(response["id"].is_null());

    // Invalid JSON-RPC and batch arrays are -32600.
    let response = rpc(&app, json!({ "jsonrpc": "1.0", "id": 4, "method": "ping" })).await;
    assert_eq!(response["error"]["code"], -32600);

    let response = rpc(
        &app,
        json!([
            { "jsonrpc": "2.0", "id": 5, "method": "ping" },
            { "jsonrpc": "2.0", "id": 6, "method": "ping" },
        ]),
    )
    .await;
    assert_eq!(response["error"]["code"], -32600);
}

#[tokio::test]
async fn cross_origin_post_is_forbidden_before_dispatch() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    let delete_body = json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "delete_card",
            "arguments": { "card_id": "1797000000000000001" },
        },
    })
    .to_string();
    let request = Request::builder()
        .method(Method::POST)
        .uri("/mcp")
        .header(header::CONTENT_TYPE, "text/plain")
        .header(header::ORIGIN, "http://evil.example")
        .header(header::HOST, "localhost:8788")
        .header(header::CONTENT_LENGTH, delete_body.len().to_string())
        .body(Body::from(delete_body))
        .unwrap();
    let (status, _, bytes) = send_request(&app, request).await;
    assert_eq!(status, StatusCode::FORBIDDEN);
    assert_eq!(
        String::from_utf8(bytes).unwrap(),
        r#"{"error": "cross-origin writes are not allowed"}"#
    );

    // The rejected call must not have executed the tool.
    let result = call_tool(
        &app,
        "get_card",
        json!({ "card_id": "1797000000000000001" }),
    )
    .await;
    assert!(result.get("isError").is_none(), "{result}");
}

#[tokio::test]
async fn get_mcp_is_method_not_allowed() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed_db(dir.path());
    let app = app_for(&db);

    for method in [Method::GET, Method::PUT, Method::DELETE] {
        let request = Request::builder()
            .method(method)
            .uri("/mcp")
            .body(Body::empty())
            .unwrap();
        let (status, headers, _) = send_request(&app, request).await;
        assert_eq!(status, StatusCode::METHOD_NOT_ALLOWED);
        assert_eq!(headers.get(header::ALLOW).unwrap(), "POST");
    }
}
