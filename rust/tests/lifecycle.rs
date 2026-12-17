//! Lifecycle recovery/reconcile/service parity with `belphegor/lifecycle.py`
//! and `runtime.request_service_action`.

use std::collections::{BTreeMap, HashMap};
use std::path::Path;
use std::sync::{Arc, Mutex, mpsc};
use std::time::Duration;

use rusqlite::Connection;

use belphegord::board_ops;
use belphegord::boards;
use belphegord::config::Config;
use belphegord::lifecycle;
use belphegord::runtime::Runtime;

const SCHEMA: &str = "
CREATE TABLE boards (id TEXT PRIMARY KEY, name TEXT NOT NULL, position REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE lists (id TEXT PRIMARY KEY, board_id TEXT NOT NULL, name TEXT NOT NULL, type TEXT DEFAULT 'active', position REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE cards (id TEXT PRIMARY KEY, board_id TEXT NOT NULL, list_id TEXT NOT NULL, title TEXT NOT NULL, description TEXT DEFAULT '', position REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE labels (id TEXT PRIMARY KEY, board_id TEXT NOT NULL, title TEXT NOT NULL, color TEXT DEFAULT '', position REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE card_labels (card_id TEXT NOT NULL, label_id TEXT NOT NULL, created_at TEXT, PRIMARY KEY (card_id, label_id));
CREATE TABLE comments (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, card_id TEXT NOT NULL, body_text TEXT DEFAULT '', body_raw TEXT DEFAULT '', author_kind TEXT DEFAULT 'bot', author_username TEXT DEFAULT '', created_at TEXT, updated_at TEXT);
CREATE TABLE card_links (blocker_id TEXT NOT NULL, blocked_id TEXT NOT NULL, created_at TEXT, PRIMARY KEY (blocker_id, blocked_id));
";

fn runtime_for(root: &Path, extra: &[(&str, &str)]) -> Arc<Runtime> {
    let tasks = root.join("tasks");
    let repos = root.join("repos");
    let state = root.join("state");
    std::fs::create_dir_all(&tasks).unwrap();
    std::fs::create_dir_all(&repos).unwrap();
    std::fs::create_dir_all(&state).unwrap();
    let db = root.join("board.sqlite3");
    if !db.exists() {
        Connection::open(&db)
            .unwrap()
            .execute_batch(SCHEMA)
            .unwrap();
    }
    let mut env: HashMap<String, String> = HashMap::from([
        ("HOME".to_string(), root.display().to_string()),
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
            "BELPHEGOR_STATE_ROOT".to_string(),
            state.display().to_string(),
        ),
        ("BELPHEGOR_TRIGGER_LABEL".to_string(), "ai".to_string()),
        ("BELPHEGOR_NOTIFY".to_string(), "off".to_string()),
    ]);
    for (key, value) in extra {
        env.insert((*key).to_string(), (*value).to_string());
    }
    let config = Config::resolve(&env, &root.join("absent.toml"));
    Runtime::new(config, env, Arc::new(Mutex::new(HashMap::new())))
}

fn list_id(rt: &Runtime, name: &str) -> String {
    let conn = Connection::open(&rt.board.db_path).unwrap();
    conn.query_row(
        "SELECT id FROM lists WHERE lower(name)=lower(?1) LIMIT 1",
        [name],
        |row| row.get(0),
    )
    .unwrap()
}

fn insert_card(rt: &Runtime, id: &str, list: &str, labels: &[&str]) -> board_ops::Task {
    let conn = Connection::open(&rt.board.db_path).unwrap();
    let board_id: String = conn
        .query_row(
            "SELECT id FROM boards WHERE name='General' LIMIT 1",
            [],
            |row| row.get(0),
        )
        .unwrap();
    let lid = list_id(rt, list);
    conn.execute(
        "INSERT INTO cards VALUES (?1, ?2, ?3, ?4, '', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        rusqlite::params![id, board_id, lid, format!("Card {id}")],
    )
    .unwrap();
    for title in labels {
        rt.board.add_label(id, title, "000000").unwrap();
    }
    rt.board.load_task(id).unwrap()
}

fn bucket(rt: &Runtime, id: &str) -> Option<String> {
    let task = rt.board.load_task(id).unwrap();
    rt.board.current_bucket(&task).unwrap()
}

fn comments(rt: &Runtime, id: &str) -> Vec<String> {
    rt.board
        .get_comments(id)
        .unwrap()
        .into_iter()
        .map(|comment| comment.body_text)
        .collect()
}

#[test]
fn ensure_setup_seeds_converges_and_is_idempotent() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();
    lifecycle::ensure_setup(&rt).unwrap();

    let conn = Connection::open(&rt.board.db_path).unwrap();
    let boards: Vec<(String, String)> = conn
        .prepare("SELECT id, name FROM boards")
        .unwrap()
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(boards.len(), 1);
    assert_eq!(boards[0].1, "General");
    let columns: Vec<(String, String)> = conn
        .prepare("SELECT name, type FROM lists WHERE board_id = ?1 ORDER BY position, id")
        .unwrap()
        .query_map([&boards[0].0], |row| Ok((row.get(0)?, row.get(1)?)))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    let names: Vec<&str> = columns.iter().map(|(name, _)| name.as_str()).collect();
    assert_eq!(
        names,
        vec![
            "Backlog",
            "To-Do",
            "Queue",
            "Need Action",
            "Planning",
            "Doing",
            "Done"
        ]
    );
    assert_eq!(columns[6].1, "closed");
    let labels: Vec<String> = conn
        .prepare("SELECT title FROM labels WHERE board_id = ?1 ORDER BY position, id")
        .unwrap()
        .query_map([&boards[0].0], |row| row.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(labels, vec!["ai"]);

    // Retired labels added after setup are purged; a trigger named like one
    // of them survives on a separate board.
    let task = insert_card(
        &rt,
        "c-ret",
        "To-Do",
        &[
            "ai",
            "plan-first",
            "worktree",
            "scratch",
            "in-place",
            "just-do-it",
        ],
    );
    assert!(task.labels.iter().any(|l| l.title == "plan-first"));
    lifecycle::ensure_setup(&rt).unwrap();
    let conn = Connection::open(&rt.board.db_path).unwrap();
    let retired: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM labels WHERE lower(title) IN ('plan-first','worktree','scratch','in-place','just-do-it','direct','orchestrator')",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(retired, 0);
    assert!(lifecycle::ensure_setup(&rt).is_ok());
}

#[test]
fn ensure_setup_purges_legacy_model_and_repo_labels() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();
    insert_card(
        &rt,
        "c-model",
        "To-Do",
        &[
            "ai",
            "model:claude-sonnet-4-6",
            "repo:clerk",
            "Repo:Team",
            "keep",
        ],
    );
    lifecycle::ensure_setup(&rt).unwrap();
    let conn = Connection::open(&rt.board.db_path).unwrap();
    let retired_rows: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM labels \
             WHERE lower(trim(title)) LIKE 'model:%' OR lower(trim(title)) LIKE 'repo:%'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(retired_rows, 0);
    let mut stmt = conn
        .prepare(
            "SELECT l.title FROM card_labels cl \
             LEFT JOIN labels l ON l.id = cl.label_id WHERE cl.card_id = 'c-model'",
        )
        .unwrap();
    let titles: Vec<Option<String>> = stmt
        .query_map([], |row| row.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    assert!(titles.iter().all(|title| title.is_some()), "{titles:?}");
    let mut titles: Vec<String> = titles.into_iter().flatten().collect();
    titles.sort();
    assert_eq!(titles, vec!["ai", "keep"]);
}

#[test]
fn ensure_setup_keeps_trigger_label_named_like_retired_prefix() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[("BELPHEGOR_TRIGGER_LABEL", "repo:keep")]);
    lifecycle::ensure_setup(&rt).unwrap();
    insert_card(&rt, "c-keep", "To-Do", &["repo:keep", "repo:old"]);
    lifecycle::ensure_setup(&rt).unwrap();
    let task = rt.board.load_task("c-keep").unwrap();
    let titles: Vec<&str> = task.labels.iter().map(|l| l.title.as_str()).collect();
    assert_eq!(titles, vec!["repo:keep"]);
}

#[test]
fn recover_handles_queued_audit_interrupted_and_markers() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();

    // Queued run -> To-Do, marker deleted.
    insert_card(&rt, "c-run", "Queue", &["ai"]);
    rt.board
        .post_comment("c-run", &board_ops::queued_text("run", 2))
        .unwrap();
    // Queued audit -> Need Action, restores audit-request, marker deleted.
    insert_card(&rt, "c-audit", "Queue", &["ai"]);
    rt.board
        .post_comment("c-audit", &board_ops::queued_text("audit", 2))
        .unwrap();
    // Interrupted audit in place -> comment rewritten, stays put.
    insert_card(&rt, "c-int-audit", "Need Action", &["ai", "audit-request"]);
    rt.board
        .post_comment("c-int-audit", board_ops::PH_AUDIT)
        .unwrap();
    // Interrupted run -> comment rewritten, moved to Need Action.
    insert_card(&rt, "c-int-run", "Doing", &["ai"]);
    rt.board
        .post_comment("c-int-run", board_ops::PH_WORKING)
        .unwrap();

    lifecycle::recover_interrupted(&rt, false);

    assert_eq!(bucket(&rt, "c-run").as_deref(), Some("to-do"));
    assert!(comments(&rt, "c-run").is_empty());

    assert_eq!(bucket(&rt, "c-audit").as_deref(), Some("need action"));
    assert!(comments(&rt, "c-audit").is_empty());
    let audit_task = rt.board.load_task("c-audit").unwrap();
    assert!(audit_task.labels.iter().any(|l| l.title == "audit-request"));

    let int_audit = rt.board.load_task("c-int-audit").unwrap();
    assert!(int_audit.labels.iter().any(|l| l.title == "audit-request"));
    assert_eq!(bucket(&rt, "c-int-audit").as_deref(), Some("need action"));
    assert_eq!(
        comments(&rt, "c-int-audit"),
        vec!["⚠️ _Audit interrupted (bridge restarted)._"]
    );

    assert_eq!(bucket(&rt, "c-int-run").as_deref(), Some("need action"));
    assert_eq!(
        comments(&rt, "c-int-run"),
        vec!["⚠️ _Interrupted: the bridge restarted during this run. Comment to continue._"]
    );
    rt.shutdown();
}

#[test]
fn needs_work_covers_stopped_blocked_intake_and_audit_cases() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();

    let todo = insert_card(&rt, "c-todo", "To-Do", &["ai"]);
    assert!(lifecycle::needs_work(&rt, &todo));

    let stopped = insert_card(&rt, "c-stop", "Need Action", &["ai"]);
    assert!(!lifecycle::needs_work(&rt, &stopped));

    let done = insert_card(&rt, "c-done", "Done", &["ai"]);
    assert!(!lifecycle::needs_work(&rt, &done));

    let backlog = insert_card(&rt, "c-back", "Backlog", &["ai"]);
    assert!(!lifecycle::needs_work(&rt, &backlog));

    let with_session = insert_card(&rt, "c-ses", "To-Do", &["ai", "session:ses_abc"]);
    assert!(!lifecycle::needs_work(&rt, &with_session));
    rt.board.post_user_comment("c-ses", "continue").unwrap();
    let with_session = rt.board.load_task("c-ses").unwrap();
    assert!(lifecycle::needs_work(&rt, &with_session));

    let audit = insert_card(&rt, "c-audit", "To-Do", &["ai", "audit-request"]);
    assert!(lifecycle::needs_work(&rt, &audit));

    // Dependency gate: an unfinished blocker stops background pickup, even
    // when a user comment or audit request is pending.
    let blocker = insert_card(&rt, "c-blocker", "To-Do", &["ai"]);
    let blocked = insert_card(&rt, "c-blocked", "To-Do", &["ai"]);
    Connection::open(&rt.board.db_path)
        .unwrap()
        .execute(
            "INSERT INTO card_links VALUES (?1, ?2, '2026-01-01T00:00:00Z')",
            rusqlite::params![blocker.id, blocked.id],
        )
        .unwrap();
    assert!(!lifecycle::needs_work(&rt, &blocked));
    rt.board
        .post_user_comment("c-blocked", "please start")
        .unwrap();
    let blocked = rt.board.load_task("c-blocked").unwrap();
    assert!(!lifecycle::needs_work(&rt, &blocked));
    rt.board
        .add_label("c-blocked", "audit-request", "000000")
        .unwrap();
    let blocked = rt.board.load_task("c-blocked").unwrap();
    assert!(!lifecycle::needs_work(&rt, &blocked));
    rt.board.move_to(&blocker, "Done").unwrap();
    let blocked = rt.board.load_task("c-blocked").unwrap();
    assert!(lifecycle::needs_work(&rt, &blocked));

    rt.shutdown();
}

#[test]
fn reconcile_once_ensures_setup_and_enqueues_work() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();
    insert_card(&rt, "c-work", "To-Do", &["ai"]);
    insert_card(&rt, "c-park", "Need Action", &["ai"]);
    let (tx, rx) = mpsc::channel();
    rt.jobs.configure(move |task_id| {
        let _ = tx.send(task_id.to_string());
    });
    lifecycle::reconcile_once(&rt);
    let got = rx.recv_timeout(Duration::from_secs(2)).unwrap();
    assert_eq!(got, "c-work");
    // Parked Need Action sessionless card is not picked up.
    assert!(rx.recv_timeout(Duration::from_millis(200)).is_err());
    rt.shutdown();
}

#[test]
fn reconcile_parks_blocked_cards_in_queue_and_enqueues_when_unblocked() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();

    let blocker = insert_card(&rt, "c-blocker", "To-Do", &[]);
    let blocked = insert_card(&rt, "c-blocked", "To-Do", &["ai"]);
    Connection::open(&rt.board.db_path)
        .unwrap()
        .execute(
            "INSERT INTO card_links VALUES (?1, ?2, '2026-01-01T00:00:00Z')",
            rusqlite::params![blocker.id, blocked.id],
        )
        .unwrap();

    let (tx, rx) = mpsc::channel();
    rt.jobs.configure(move |task_id| {
        let _ = tx.send(task_id.to_string());
    });
    lifecycle::reconcile_once(&rt);
    assert_eq!(bucket(&rt, "c-blocked").as_deref(), Some("queue"));
    assert!(
        rx.recv_timeout(Duration::from_millis(200)).is_err(),
        "blocked card must not be enqueued"
    );

    let blocker = rt.board.load_task(&blocker.id).unwrap();
    rt.board.move_to(&blocker, "Done").unwrap();
    lifecycle::reconcile_once(&rt);
    let got = rx.recv_timeout(Duration::from_secs(2)).unwrap();
    assert_eq!(got, "c-blocked");
    rt.shutdown();
}

#[test]
fn reconcile_parks_blocked_card_with_pending_comment_until_blocker_done() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();

    let blocker = insert_card(&rt, "c-blocker", "To-Do", &[]);
    let blocked = insert_card(&rt, "c-blocked", "To-Do", &["ai"]);
    Connection::open(&rt.board.db_path)
        .unwrap()
        .execute(
            "INSERT INTO card_links VALUES (?1, ?2, '2026-01-01T00:00:00Z')",
            rusqlite::params![blocker.id, blocked.id],
        )
        .unwrap();
    rt.board
        .post_user_comment("c-blocked", "please start")
        .unwrap();

    let (tx, rx) = mpsc::channel();
    rt.jobs.configure(move |task_id| {
        let _ = tx.send(task_id.to_string());
    });
    lifecycle::reconcile_once(&rt);
    assert_eq!(bucket(&rt, "c-blocked").as_deref(), Some("queue"));
    assert!(
        rx.recv_timeout(Duration::from_millis(200)).is_err(),
        "blocked card with pending comment must not be enqueued"
    );

    rt.board.move_to(&blocker, "Done").unwrap();
    lifecycle::reconcile_once(&rt);
    assert_eq!(
        rx.recv_timeout(Duration::from_secs(2)).unwrap(),
        "c-blocked"
    );
    rt.shutdown();
}

#[test]
fn recover_interrupted_keeps_blocked_queue_cards_and_routes_unblocked_ones() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();

    let blocker = insert_card(&rt, "c-blocker", "To-Do", &[]);
    let blocked = insert_card(&rt, "c-blocked-q", "Queue", &["ai"]);
    insert_card(&rt, "c-free-q", "Queue", &["ai"]);
    let queued_marker = insert_card(&rt, "c-blocked-marker", "Queue", &["ai"]);
    let blocked_audit = insert_card(&rt, "c-blocked-audit", "Need Action", &["ai"]);
    rt.board
        .add_label("c-blocked-audit", "audit-request", "000000")
        .unwrap();
    let conn = Connection::open(&rt.board.db_path).unwrap();
    for id in [&blocked.id, &queued_marker.id, &blocked_audit.id] {
        conn.execute(
            "INSERT INTO card_links VALUES (?1, ?2, '2026-01-01T00:00:00Z')",
            rusqlite::params![blocker.id, id],
        )
        .unwrap();
    }
    conn.execute(
        "INSERT INTO comments(id, card_id, body_text, body_raw, author_kind, author_username, created_at, updated_at) \
         VALUES ('q1', 'c-blocked-marker', '⏳ _Queued: waiting for a free slot (1 runs at a time)…_', '', 'bot', 'belphegor', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        [],
    )
    .unwrap();
    let (tx, rx) = mpsc::channel();
    rt.jobs.configure(move |task_id| {
        let _ = tx.send(task_id.to_string());
    });

    lifecycle::recover_interrupted(&rt, false);
    assert_eq!(bucket(&rt, "c-blocked-q").as_deref(), Some("queue"));
    assert!(comments(&rt, "c-blocked-q").is_empty());
    assert_eq!(bucket(&rt, "c-blocked-marker").as_deref(), Some("queue"));
    assert!(comments(&rt, "c-blocked-marker").is_empty());
    assert_eq!(bucket(&rt, "c-free-q").as_deref(), Some("need action"));
    assert!(
        rx.recv_timeout(Duration::from_millis(200)).is_err(),
        "blocked audit must not be enqueued on recovery"
    );
    rt.shutdown();
}

#[test]
fn runner_enqueue_once_parks_blocked_card_without_enqueueing() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();

    let blocker = insert_card(&rt, "c-blocker", "To-Do", &[]);
    let blocked = insert_card(&rt, "c-blocked", "To-Do", &["ai"]);
    Connection::open(&rt.board.db_path)
        .unwrap()
        .execute(
            "INSERT INTO card_links VALUES (?1, ?2, '2026-01-01T00:00:00Z')",
            rusqlite::params![blocker.id, blocked.id],
        )
        .unwrap();

    let runner =
        belphegord::runner::Runner::new(rt.config.clone(), rt.env.clone(), rt.active_jobs.clone());
    runner.enqueue_once("c-blocked");
    assert_eq!(bucket(&rt, "c-blocked").as_deref(), Some("queue"));
    assert!(!runner.jobs().is_busy("c-blocked"));
    assert!(!runner.jobs().has_pending("c-blocked"));
    runner.runtime().shutdown();
    rt.shutdown();
}

#[test]
fn service_actions_set_reason_shutdown_and_exit_code() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    let (status, body) =
        boards::handle_service_with_runtime(&rt, &serde_json::json!({"action": " RESTART "}));
    assert_eq!(status, 200);
    assert_eq!(
        body["message"],
        "Restarting Belphegor after active runs finish..."
    );
    assert_eq!(rt.shutdown_reason(), "reload");
    assert!(rt.is_shutdown());
    assert!(rt.jobs.is_shutdown());
    assert!(belphegord::status::is_shutting_down());
    assert_eq!(rt.exit_code(), 3);
    belphegord::status::set_shutting_down(false);

    let dir2 = tempfile::tempdir().unwrap();
    let rt2 = runtime_for(dir2.path(), &[]);
    let (status, body) =
        boards::handle_service_with_runtime(&rt2, &serde_json::json!({"action": "stop"}));
    assert_eq!(status, 200);
    assert_eq!(
        body["message"],
        "Stopping Belphegor after active runs finish..."
    );
    assert_eq!(rt2.shutdown_reason(), "stop");
    assert_eq!(rt2.exit_code(), 0);
    assert!(rt2.is_shutdown());
    belphegord::status::set_shutting_down(false);

    let err = rt2.request_service_action("bogus").unwrap_err();
    assert_eq!(err, "Unsupported service action: 'bogus'");
}

#[test]
fn describe_jobs_and_force_stop_are_safe_when_idle() {
    let empty = BTreeMap::new();
    assert_eq!(lifecycle::describe_jobs(&empty), "none");
    let running = BTreeMap::from([
        ("1".to_string(), "run".to_string()),
        ("2".to_string(), "plan".to_string()),
    ]);
    assert_eq!(
        lifecycle::describe_jobs(&running),
        "task 1 (run), task 2 (plan)"
    );
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::force_stop(&rt);
    assert!(rt.force());
}

#[test]
fn runner_handle_never_starts_blocked_card_even_with_pending_comment() {
    let dir = tempfile::tempdir().unwrap();
    let rt = runtime_for(dir.path(), &[]);
    lifecycle::ensure_setup(&rt).unwrap();

    let blocker = insert_card(&rt, "c-blocker", "To-Do", &["ai"]);
    let blocked = insert_card(&rt, "c-blocked", "To-Do", &["ai"]);
    Connection::open(&rt.board.db_path)
        .unwrap()
        .execute(
            "INSERT INTO card_links VALUES (?1, ?2, '2026-01-01T00:00:00Z')",
            rusqlite::params![blocker.id, blocked.id],
        )
        .unwrap();
    rt.board
        .post_user_comment("c-blocked", "please start")
        .unwrap();

    let runner =
        belphegord::runner::Runner::new(rt.config.clone(), rt.env.clone(), rt.active_jobs.clone());
    runner.handle("c-blocked");
    assert_eq!(bucket(&rt, "c-blocked").as_deref(), Some("queue"));
    assert_eq!(comments(&rt, "c-blocked"), vec!["please start"]);
    assert!(runner.runtime().active_kinds().is_empty());

    // A direct enqueue (webhook/report/interrupt path) reaches the same gate.
    runner.enqueue("c-blocked");
    let deadline = std::time::Instant::now() + Duration::from_secs(2);
    while runner.jobs().is_busy("c-blocked") && std::time::Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(10));
    }
    assert_eq!(bucket(&rt, "c-blocked").as_deref(), Some("queue"));
    assert_eq!(comments(&rt, "c-blocked"), vec!["please start"]);
    assert!(runner.runtime().active_kinds().is_empty());
    runner.runtime().shutdown();
    rt.shutdown();
}
