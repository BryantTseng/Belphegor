//! `GET /api/boards` and card-detail workspace parity tests.

use std::collections::HashMap;
use std::path::Path;
use std::process::Command;
use std::sync::{Arc, Mutex};

use axum::Router;
use axum::body::Body;
use axum::http::{HeaderMap, Method, Request, StatusCode, header};
use rusqlite::Connection;
use serde_json::{Value, json};
use tower::ServiceExt;

use belphegord::api::{AppState, router};
use belphegord::config::Config;
use belphegord::overview::boards_overview;
use belphegord::settings::Settings;
use belphegord::workspace_ops::workspace_for;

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

const NOW: &str = "2026-01-01T00:00:00Z";

fn git(cwd: &Path, args: &[&str]) {
    let output = Command::new("git")
        .args([
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
        ])
        .args(args)
        .current_dir(cwd)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "git {:?} failed: {}",
        args,
        String::from_utf8_lossy(&output.stderr)
    );
}

fn init_repo(path: &Path, files: &[(&str, &str)]) {
    std::fs::create_dir_all(path).unwrap();
    git(path, &["init", "-q", "-b", "main"]);
    if files.is_empty() {
        git(path, &["commit", "-q", "--allow-empty", "-m", "init"]);
        return;
    }
    for (name, body) in files {
        let file = path.join(name);
        if let Some(parent) = file.parent() {
            std::fs::create_dir_all(parent).unwrap();
        }
        std::fs::write(file, body).unwrap();
    }
    git(path, &["add", "-A"]);
    git(path, &["commit", "-q", "-m", "init"]);
}

fn fake_repo(path: &Path) {
    std::fs::create_dir_all(path.join(".git")).unwrap();
}

fn config_for(tree: &Path, env_extra: &[(&str, &str)]) -> Config {
    let tasks = tree.join("tasks");
    let repos = tree.join("repos");
    let state = tree.join("state");
    std::fs::create_dir_all(&tasks).unwrap();
    std::fs::create_dir_all(&repos).unwrap();
    std::fs::create_dir_all(&state).unwrap();
    let mut env = HashMap::from([
        ("HOME".to_string(), tree.display().to_string()),
        (
            "BELPHEGOR_BOARD_DB".to_string(),
            tree.join("board.sqlite3").display().to_string(),
        ),
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            tasks.display().to_string(),
        ),
        (
            "BELPHEGOR_REPOS_ROOT".to_string(),
            repos.display().to_string(),
        ),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            state.display().to_string(),
        ),
        (
            "BELPHEGOR_PUBLIC_URL".to_string(),
            "http://localhost:8787".to_string(),
        ),
    ]);
    for (key, value) in env_extra {
        env.insert((*key).to_string(), (*value).to_string());
    }
    Config::resolve(&env, &tree.join("absent.toml"))
}

fn app_for(config: Config) -> Router {
    let dir = config.db_path.parent().unwrap().to_path_buf();
    let env = HashMap::from([
        ("HOME".to_string(), dir.display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            dir.join("config.toml").display().to_string(),
        ),
    ]);
    let active_jobs = Arc::new(Mutex::new(HashMap::new()));
    let runner =
        belphegord::runner::Runner::new(config.clone(), env.clone(), Arc::clone(&active_jobs));
    router(AppState {
        config: Arc::new(config),
        settings: Arc::new(std::sync::RwLock::new(Settings::load(&env))),
        env: Arc::new(Mutex::new(env)),
        active_jobs,
        runner,
        version: Arc::from("test"),
        build_id: Arc::from("testbuild"),
        static_dir: belphegord::routes::static_dir(),
        catalog: Arc::new(belphegord::catalog::CatalogState::new()),
    })
}

fn keys_in_order(value: &Value) -> Vec<&str> {
    value
        .as_object()
        .unwrap_or_else(|| panic!("expected object, got {value:?}"))
        .keys()
        .map(String::as_str)
        .collect()
}

async fn send(app: &Router, method: Method, uri: &str) -> (StatusCode, HeaderMap, Vec<u8>) {
    let request = Request::builder()
        .method(method)
        .uri(uri)
        .body(Body::empty())
        .unwrap();
    let response = app.clone().oneshot(request).await.unwrap();
    let status = response.status();
    let headers = response.headers().clone();
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .unwrap();
    (status, headers, bytes.to_vec())
}

async fn get_json(app: &Router, uri: &str) -> (StatusCode, Value) {
    let (status, _, bytes) = send(app, Method::GET, uri).await;
    let body = serde_json::from_slice(&bytes).unwrap_or_else(|err| {
        panic!(
            "{uri} returned non-JSON: {err}: {:?}",
            String::from_utf8_lossy(&bytes)
        )
    });
    (status, body)
}

async fn post_json(app: &Router, uri: &str, body: &str) -> (StatusCode, Value) {
    let request = Request::builder()
        .method(Method::POST)
        .uri(uri)
        .header(header::CONTENT_TYPE, "application/json")
        .header(header::CONTENT_LENGTH, body.len().to_string())
        .body(Body::from(body.to_string()))
        .unwrap();
    let response = app.clone().oneshot(request).await.unwrap();
    let status = response.status();
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .unwrap();
    let body = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    (status, body)
}

fn seed_overview_db(db: &Path) {
    let conn = Connection::open(db).unwrap();
    conn.execute_batch(SCHEMA).unwrap();
    let insert_list = |id: &str, board: &str, name: &str, kind: &str, pos: i64| {
        conn.execute(
            "INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
            rusqlite::params![id, board, name, kind, pos as f64, NOW],
        )
        .unwrap();
    };
    conn.execute_batch(&format!(
        r#"
INSERT INTO boards(id, name, position, created_at, updated_at) VALUES
    ('b1', 'General', 0, '{NOW}', '{NOW}'),
    ('b2', ' CLERK ', 1, '{NOW}', '{NOW}'),
    ('b3', 'suite', 2, '{NOW}', '{NOW}'),
    ('b4', 'CASEREPO', 3, '{NOW}', '{NOW}'),
    ('b5', 'extra', 4, '{NOW}', '{NOW}');
"#
    ))
    .unwrap();
    insert_list("l1", "b1", "To-Do", "active", 1);
    insert_list("l2", "b1", "Doing", "active", 2);
    insert_list("l3", "b1", "Done", "active", 3);
    insert_list("l4", "b1", "Auditing", "active", 4);
    for (index, name) in [
        "backlog",
        "To-Do",
        "queue",
        "need action",
        "planning",
        "Doing",
        "done",
    ]
    .iter()
    .enumerate()
    {
        insert_list(&format!("c{index}"), "b2", name, "active", index as i64);
    }
    for (index, name) in ["Backlog", "To-Do", "Doing", "Done"].iter().enumerate() {
        insert_list(&format!("s{index}"), "b3", name, "active", index as i64);
    }
    for (board, prefix) in [("b4", "r"), ("b5", "e")] {
        for (index, name) in [
            "Backlog",
            "To-Do",
            "Queue",
            "Need Action",
            "Planning",
            "Doing",
            "Done",
        ]
        .iter()
        .enumerate()
        {
            insert_list(
                &format!("{prefix}{index}"),
                board,
                name,
                "active",
                index as i64,
            );
        }
    }
    conn.execute_batch(&format!(
        r#"
INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at) VALUES
    ('card1', 'b1', 'l1', 'One', '', 1, '{NOW}', '{NOW}'),
    ('card2', 'b1', 'l2', 'Two', '', 1, '{NOW}', '{NOW}'),
    ('card3', 'b1', 'l4', 'Retired', '', 1, '{NOW}', '{NOW}');
"#
    ))
    .unwrap();
}

#[test]
fn boards_overview_maps_workdirs_columns_unlinked_and_errors() {
    let dir = tempfile::tempdir().unwrap();
    let tree = dir.path();
    fake_repo(&tree.join("repos/clerk"));
    fake_repo(&tree.join("repos/suite/api"));
    fake_repo(&tree.join("repos/suite/web"));
    fake_repo(&tree.join("repos/orphan"));
    fake_repo(&tree.join("repos/CaseRepo"));
    fake_repo(&tree.join("repos/.hidden"));
    fake_repo(&tree.join("extra"));
    let extra = tree.join("extra");
    let extra_env = format!("extra={}", extra.display());
    let config = config_for(tree, &[("BELPHEGOR_REPOS", &extra_env)]);
    seed_overview_db(&config.db_path);

    let overview = boards_overview(&config);
    let body = serde_json::to_value(&overview).unwrap();
    assert_eq!(
        keys_in_order(&body),
        [
            "boards",
            "unlinked_repos",
            "repos_root",
            "tasks_root",
            "standard_columns",
            "error"
        ]
    );
    assert_eq!(body["error"], Value::Null);
    assert_eq!(
        body["standard_columns"],
        json!([
            "Backlog",
            "To-Do",
            "Queue",
            "Need Action",
            "Planning",
            "Doing",
            "Done"
        ])
    );
    assert_eq!(body["repos_root"], config.repos_root.display().to_string());
    assert_eq!(body["tasks_root"], config.tasks_root.display().to_string());

    let boards = body["boards"].as_array().unwrap();
    assert_eq!(boards.len(), 5);
    for row in boards {
        assert_eq!(
            keys_in_order(row),
            [
                "id",
                "name",
                "url",
                "mode",
                "repo_name",
                "repos",
                "target_path",
                "columns",
                "missing_columns",
                "card_count"
            ]
        );
    }
    let general = &boards[0];
    assert_eq!(general["id"], "b1");
    assert_eq!(general["name"], "General");
    assert_eq!(general["url"], "http://localhost:8787/kanban#board=b1");
    assert_eq!(general["mode"], "scratch");
    assert_eq!(general["repo_name"], Value::Null);
    assert_eq!(general["repos"], json!([]));
    assert_eq!(
        general["target_path"],
        config.tasks_root.display().to_string()
    );
    assert_eq!(general["columns"], json!(["To-Do", "Doing", "Done"]));
    assert_eq!(
        general["missing_columns"],
        json!(["Backlog", "Queue", "Need Action", "Planning"])
    );
    assert_eq!(general["card_count"], 2);

    let clerk = &boards[1];
    assert_eq!(clerk["name"], " CLERK ");
    assert_eq!(clerk["mode"], "worktree");
    assert_eq!(clerk["repo_name"], "clerk");
    assert_eq!(clerk["repos"], json!(["clerk"]));
    assert_eq!(
        clerk["target_path"],
        std::fs::canonicalize(tree.join("repos/clerk"))
            .unwrap()
            .display()
            .to_string()
    );
    assert_eq!(
        clerk["columns"],
        json!([
            "backlog",
            "To-Do",
            "queue",
            "need action",
            "planning",
            "Doing",
            "done"
        ])
    );
    assert_eq!(clerk["missing_columns"], json!([]));

    let suite = &boards[2];
    assert_eq!(suite["repos"], json!(["api", "web"]));
    assert_eq!(
        suite["target_path"],
        std::fs::canonicalize(tree.join("repos/suite"))
            .unwrap()
            .display()
            .to_string()
    );

    let cased = &boards[3];
    assert_eq!(cased["mode"], "worktree");
    assert_eq!(cased["repo_name"], "caserepo");
    assert_eq!(cased["repos"], json!(["caserepo"]));
    assert_eq!(cased["missing_columns"], json!([]));

    let explicit = &boards[4];
    assert_eq!(explicit["mode"], "worktree");
    assert_eq!(explicit["repo_name"], "extra");
    assert_eq!(explicit["repos"], json!(["extra"]));
    assert_eq!(
        explicit["target_path"],
        std::fs::canonicalize(&extra).unwrap().display().to_string()
    );

    let unlinked = body["unlinked_repos"].as_array().unwrap();
    assert_eq!(unlinked.len(), 1);
    assert_eq!(keys_in_order(&unlinked[0]), ["name", "path", "repos"]);
    assert_eq!(unlinked[0]["name"], "orphan");
    assert_eq!(
        unlinked[0]["path"],
        std::fs::canonicalize(tree.join("repos/orphan"))
            .unwrap()
            .display()
            .to_string()
    );
    assert_eq!(unlinked[0]["repos"], json!(["orphan"]));

    // A corrupt board database answers an error string and no boards, while
    // workdir discovery still runs.
    let bad_tree = tempfile::tempdir().unwrap();
    fake_repo(&bad_tree.path().join("repos/orphan"));
    let bad_config = config_for(bad_tree.path(), &[]);
    std::fs::write(&bad_config.db_path, "not a database").unwrap();
    let failed = boards_overview(&bad_config);
    assert!(failed.boards.is_empty());
    assert!(failed.unlinked_repos.len() == 1);
    assert!(
        failed
            .error
            .as_deref()
            .is_some_and(|message| message.contains("not a database")),
        "{:?}",
        failed.error
    );
}

#[tokio::test]
async fn boards_route_get_and_method_gates() {
    let dir = tempfile::tempdir().unwrap();
    let tree = dir.path();
    fake_repo(&tree.join("repos/orphan"));
    let config = config_for(tree, &[]);
    seed_overview_db(&config.db_path);
    let expected = serde_json::to_value(boards_overview(&config)).unwrap();
    let app = app_for(config);

    for uri in ["/api/boards", "/api/boards?force=1"] {
        let (status, headers, bytes) = send(&app, Method::GET, uri).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            headers.get(header::CONTENT_TYPE).unwrap(),
            "application/json; charset=utf-8"
        );
        assert_eq!(headers.get(header::CACHE_CONTROL).unwrap(), "no-store");
        let body: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(body, expected);
        assert_eq!(
            keys_in_order(&body),
            [
                "boards",
                "unlinked_repos",
                "repos_root",
                "tasks_root",
                "standard_columns",
                "error"
            ]
        );
    }

    for method in [Method::PUT, Method::DELETE, Method::HEAD] {
        let (status, headers, body) = send(&app, method.clone(), "/api/boards").await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{method}");
        assert!(body.is_empty(), "{method}");
        assert!(!headers.contains_key(header::CONTENT_TYPE), "{method}");
    }

    // Existing POST behavior is still wired through the same route.
    let (status, body) = post_json(&app, "/api/boards", "{}").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(
        body["error"],
        "Board name must be lowercase letters, digits, '.', '_' or '-' (max 64 chars)"
    );
}

#[test]
fn workspace_for_matches_python_dirty_and_selection_semantics() {
    let dir = tempfile::tempdir().unwrap();
    let tree = dir.path();
    let config = config_for(tree, &[]);
    let tasks = config.tasks_root.clone();

    // Scratch repo: modified, added, deleted, untracked; bridge dirs ignored.
    let dirty_repo = tasks.join("task-card1-dirty");
    init_repo(
        &dirty_repo,
        &[("tracked.txt", "one\n"), ("removed.txt", "gone\n")],
    );
    std::fs::write(dirty_repo.join("tracked.txt"), "two\n").unwrap();
    std::fs::remove_file(dirty_repo.join("removed.txt")).unwrap();
    std::fs::write(dirty_repo.join("new.txt"), "new\n").unwrap();
    std::fs::write(dirty_repo.join("staged.txt"), "staged\n").unwrap();
    git(&dirty_repo, &["add", "staged.txt"]);
    std::fs::create_dir_all(dirty_repo.join(".agents")).unwrap();
    std::fs::write(dirty_repo.join(".agents/SKILL.md"), "skill\n").unwrap();
    std::fs::create_dir_all(dirty_repo.join(".kanban-attachments")).unwrap();
    std::fs::write(dirty_repo.join(".kanban-attachments/attachment.bin"), "x").unwrap();

    let view = workspace_for(&config, "card1", "Dirty card", "General", &[]).unwrap();
    assert_eq!(view.mode.as_deref(), Some("scratch"));
    assert_eq!(view.path.as_deref(), Some(dirty_repo.to_str().unwrap()));
    assert_eq!(view.branch.as_deref(), Some("main"));
    assert_eq!(
        view.head.as_deref(),
        Some(
            String::from_utf8_lossy(
                &Command::new("git")
                    .args(["rev-parse", "--short", "HEAD"])
                    .current_dir(&dirty_repo)
                    .output()
                    .unwrap()
                    .stdout
            )
            .trim()
        )
    );
    assert_eq!(view.dirty, Some(true));
    assert_eq!(view.dirty_count, 4);
    assert_eq!(view.dirty_summary.modified, 1);
    assert_eq!(view.dirty_summary.added, 1);
    assert_eq!(view.dirty_summary.deleted, 1);
    assert_eq!(view.dirty_summary.untracked, 1);
    let mut files = view.dirty_files.clone();
    files.sort();
    assert_eq!(
        files,
        ["new.txt", "removed.txt", "staged.txt", "tracked.txt"]
    );

    // Eight-file cap.
    let many_repo = tasks.join("task-card2-many");
    init_repo(&many_repo, &[("base.txt", "x\n")]);
    for index in 0..12 {
        std::fs::write(many_repo.join(format!("untracked-{index:02}.txt")), "x\n").unwrap();
    }
    let capped = workspace_for(&config, "card2", "Many", "General", &[]).unwrap();
    assert_eq!(capped.dirty, Some(true));
    assert_eq!(capped.dirty_count, 12);
    assert_eq!(capped.dirty_files.len(), 8);
    assert_eq!(capped.dirty_summary.untracked, 12);

    // Non-git directory: unknown dirty, no branch/head.
    std::fs::create_dir_all(tasks.join("task-card3-plain")).unwrap();
    let plain = workspace_for(&config, "card3", "Plain", "General", &[]).unwrap();
    assert_eq!(plain.mode.as_deref(), Some("scratch"));
    assert_eq!(plain.dirty, None);
    assert_eq!(plain.dirty_count, 0);
    assert_eq!(plain.branch, None);
    assert_eq!(plain.head, None);
    assert!(plain.dirty_files.is_empty());
    assert_eq!(plain.dirty_summary, Default::default());

    // Missing workspace still reports the board mode; labels never supply one.
    let missing = workspace_for(&config, "card4", "Missing", "General", &[]).unwrap();
    assert_eq!(missing.mode.as_deref(), Some("scratch"));
    assert_eq!(missing.path, None);
    assert_eq!(missing.dirty, None);
    assert_eq!(missing.dirty_count, 0);
    assert_eq!(
        workspace_for(&config, "card4", "Missing", "", &["worktree".to_string()]),
        None
    );
    assert_eq!(
        workspace_for(&config, "../bad", "Bad", "General", &[]),
        None
    );

    // Multi-repo umbrella aggregates and prefixes dirty paths.
    fake_repo(&config.repos_root.join("clerk"));
    let umbrella = tasks.join("belphegor-task-card5-multi");
    let alpha = umbrella.join("alpha");
    let beta = umbrella.join("beta");
    init_repo(&alpha, &[("a.txt", "a\n")]);
    init_repo(&beta, &[("b.txt", "b\n")]);
    std::fs::write(alpha.join("a.txt"), "changed\n").unwrap();
    std::fs::write(beta.join("new.txt"), "new\n").unwrap();
    let multi = workspace_for(&config, "card5", "Multi", "clerk", &[]).unwrap();
    assert_eq!(multi.mode.as_deref(), Some("worktree"));
    assert_eq!(multi.path.as_deref(), Some(umbrella.to_str().unwrap()));
    assert_eq!(multi.branch.as_deref(), Some("main"));
    assert_eq!(multi.dirty, Some(true));
    assert_eq!(multi.dirty_count, 2);
    assert_eq!(multi.dirty_files, ["alpha/a.txt", "beta/new.txt"]);
    assert_eq!(multi.dirty_summary.modified, 1);
    assert_eq!(multi.dirty_summary.untracked, 1);

    // Worktree mode prefers the real worktree over a stale scratch dir.
    init_repo(&tasks.join("task-card6-stale"), &[("stale.txt", "a\n")]);
    std::fs::write(tasks.join("task-card6-stale/stale.txt"), "changed\n").unwrap();
    let real = tasks.join("belphegor-task-card6-real");
    init_repo(&real, &[("real.txt", "a\n")]);
    std::fs::write(real.join("real.txt"), "changed\n").unwrap();
    let selected = workspace_for(
        &config,
        "card6",
        "Selection",
        "clerk",
        &["scratch".to_string()],
    )
    .unwrap();
    assert_eq!(selected.mode.as_deref(), Some("worktree"));
    assert_eq!(selected.path.as_deref(), Some(real.to_str().unwrap()));
    assert_eq!(selected.dirty_files, ["real.txt"]);

    // Resolved workdir prefix wins over an alphabetically earlier stale repo.
    let config = config_for(tree, &[]);
    fake_repo(&config.repos_root.join("clerk"));
    let stale = tasks.join("aaa-task-card7-stale");
    init_repo(&stale, &[("stale.txt", "a\n")]);
    std::fs::write(stale.join("stale.txt"), "changed\n").unwrap();
    let clerk_real = tasks.join("clerk-task-card7-real");
    init_repo(&clerk_real, &[("real.txt", "a\n")]);
    std::fs::write(clerk_real.join("real.txt"), "changed\n").unwrap();
    let resolved = workspace_for(
        &config,
        "card7",
        "Resolved",
        "clerk",
        &["repo:clerk".to_string()],
    )
    .unwrap();
    assert_eq!(resolved.mode.as_deref(), Some("worktree"));
    assert_eq!(resolved.path.as_deref(), Some(clerk_real.to_str().unwrap()));
    assert_eq!(resolved.dirty_files, ["real.txt"]);
}

#[tokio::test]
async fn card_detail_edit_and_label_responses_include_workspace() {
    let dir = tempfile::tempdir().unwrap();
    let tree = dir.path();
    let config = config_for(tree, &[]);
    {
        let conn = Connection::open(&config.db_path).unwrap();
        conn.execute_batch(SCHEMA).unwrap();
        conn.execute_batch(&format!(
            r#"
INSERT INTO boards(id, name, position, created_at, updated_at)
    VALUES ('b1', 'General', 0, '{NOW}', '{NOW}');
INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at)
    VALUES ('l1', 'b1', 'To-Do', 'active', 1, '{NOW}', '{NOW}');
INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at)
    VALUES ('cardhttp', 'b1', 'l1', 'HTTP card', '', 1, '{NOW}', '{NOW}');
INSERT INTO labels(id, board_id, title, color, position, created_at, updated_at)
    VALUES ('lb1', 'b1', 'scratch', '4f7cff', 1, '{NOW}', '{NOW}');
INSERT INTO card_labels(card_id, label_id, created_at)
    VALUES ('cardhttp', 'lb1', '{NOW}');
"#
        ))
        .unwrap();
    }
    let task_repo = config.tasks_root.join("task-cardhttp-ws");
    init_repo(&task_repo, &[("file.txt", "one\n")]);
    std::fs::write(task_repo.join("file.txt"), "two\n").unwrap();
    let app = app_for(config);

    let (status, body) = get_json(&app, "/api/kanban/card?card_id=cardhttp").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(keys_in_order(&body), ["card", "runs", "workspace"]);
    let workspace = &body["workspace"];
    assert_eq!(
        keys_in_order(workspace),
        [
            "mode",
            "path",
            "branch",
            "head",
            "dirty",
            "dirty_count",
            "dirty_files",
            "dirty_summary"
        ]
    );
    assert_eq!(
        keys_in_order(&workspace["dirty_summary"]),
        ["modified", "added", "deleted", "untracked"]
    );
    assert_eq!(workspace["mode"], "scratch");
    assert_eq!(workspace["path"], task_repo.display().to_string());
    assert_eq!(workspace["dirty"], true);
    assert_eq!(workspace["dirty_count"], 1);
    assert_eq!(workspace["dirty_files"], json!(["file.txt"]));
    assert_eq!(
        workspace["dirty_summary"],
        json!({"modified": 1, "added": 0, "deleted": 0, "untracked": 0})
    );

    let (status, edited) = post_json(
        &app,
        "/api/kanban/edit",
        r#"{"card_id":"cardhttp","title":"Renamed"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(keys_in_order(&edited), ["ok", "card", "runs", "workspace"]);
    assert_eq!(edited["workspace"], body["workspace"]);

    let (status, labelled) = post_json(
        &app,
        "/api/kanban/labels",
        r#"{"action":"add","card_id":"cardhttp","title":"bug"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        keys_in_order(&labelled),
        ["ok", "card", "runs", "workspace"]
    );
    assert_eq!(labelled["workspace"], body["workspace"]);

    // Card detail with no workspace directory still reports the board mode.
    let empty = tempfile::tempdir().unwrap();
    let empty_config = config_for(empty.path(), &[]);
    {
        let conn = Connection::open(&empty_config.db_path).unwrap();
        conn.execute_batch(SCHEMA).unwrap();
        conn.execute_batch(&format!(
            r#"
INSERT INTO boards(id, name, position, created_at, updated_at)
    VALUES ('b1', 'General', 0, '{NOW}', '{NOW}');
INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at)
    VALUES ('l1', 'b1', 'To-Do', 'active', 1, '{NOW}', '{NOW}');
INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at)
    VALUES ('emptycard', 'b1', 'l1', 'Empty', '', 1, '{NOW}', '{NOW}');
"#
        ))
        .unwrap();
    }
    let empty_app = app_for(empty_config);
    let (status, body) = get_json(&empty_app, "/api/kanban/card?card_id=emptycard").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["workspace"]["mode"], "scratch");
    assert_eq!(body["workspace"]["path"], Value::Null);
}
