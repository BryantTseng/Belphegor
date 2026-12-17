//! Phase 3 runner tests: journal/transcript fixture replay, process-group
//! kills, and the interrupt/stop/delete service matrix.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use rusqlite::{Connection, OptionalExtension};
use serde_json::{Value, json};

use belphegord::config::Config;
use belphegord::journal::{Journal, RunStart};
use belphegord::live_transcript::LiveTranscriptStore;
use belphegord::process::ProcRegistry;
use belphegord::runner::{InterruptError, Runner};

const NOW: &str = "2026-01-01T00:00:00Z";
const MASKED: [&str; 8] = [
    "created_at",
    "ended_at",
    "ended_ts",
    "run_id",
    "started_at",
    "started_ts",
    "ts",
    "updated_at",
];

fn mask(value: &Value, key: &str) -> Value {
    match value {
        Value::Object(map) => Value::Object(
            map.iter()
                .map(|(name, item)| (name.clone(), mask(item, name)))
                .collect(),
        ),
        Value::Array(items) => Value::Array(items.iter().map(|item| mask(item, "")).collect()),
        _ if key == "run_id" => json!("<run_id>"),
        _ if MASKED.contains(&key) || key.starts_with("ended_") => json!("<ts>"),
        _ => value.clone(),
    }
}

fn masked(value: &Value) -> Value {
    mask(value, "")
}

fn mode_of(path: &Path) -> String {
    use std::os::unix::fs::PermissionsExt;
    format!(
        "{:04o}",
        path.metadata().unwrap().permissions().mode() & 0o777
    )
}

fn fixture(name: &str) -> Value {
    let text = std::fs::read_to_string(
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures")
            .join(name),
    )
    .unwrap();
    serde_json::from_str(&text).unwrap()
}

fn running(pid: i32) -> bool {
    match std::fs::read_to_string(format!("/proc/{pid}/stat")) {
        Ok(stat) => stat
            .rsplit_once(')')
            .and_then(|(_, rest)| rest.split_whitespace().next())
            .map(|state| state != "Z" && state != "X")
            .unwrap_or(false),
        Err(_) => false,
    }
}

/// The Python journal scenario replayed through the Rust journal.
#[test]
fn journal_fixture_replay_matches_python_contract() {
    let fixture = fixture("journal_parity.json");
    let task_id = fixture["task_id"].as_str().unwrap();
    let root = tempfile::tempdir().unwrap();
    let journal = Journal::new(root.path(), 3600.0);

    let run1 = journal.start_run(&RunStart {
        task_id,
        agent: "opencode",
        session_id: Some("sess-journal-1"),
        model: Some("parity/model"),
        cwd: Some("/work/project"),
        label: Some("Plan: **journal parity**"),
        kind: Some("implement"),
        trigger: Some("label"),
        comment_id: Some("comment-42"),
    });
    assert!(journal.append(&run1, "run.interrupt", json!({"reason": "steer"})));
    assert!(journal.append(
        &run1,
        "branch.renamed",
        json!({"old": "wip-1a2b3c4d", "new": "journal-parity", "repos": ["repo-alpha"]})
    ));
    assert!(journal.append(
        &run1,
        "report_warning",
        json!({"message": "Report has 1 unresolved question"})
    ));
    assert!(journal.finish_run(
        &run1,
        "DONE",
        Some("parity/model-final"),
        Some("commit abc1234"),
        Some("Journal parity fixture finished."),
    ));
    std::thread::sleep(Duration::from_millis(2));
    let run2 = journal.start_run(&RunStart {
        task_id,
        agent: "opencode",
        session_id: Some("sess-journal-2"),
        model: Some("parity/model"),
        cwd: Some("/work/project"),
        label: Some("Orphan run"),
        kind: Some("plan"),
        trigger: Some("comment"),
        comment_id: None,
    });

    // run1: events, key order, types, meta, read_events and file modes.
    let run1_dir = journal.runs_root().join(task_id).join("sess-journal-1");
    let events_text = std::fs::read_to_string(run1_dir.join("events.jsonl")).unwrap();
    let events: Vec<Value> = events_text
        .lines()
        .filter(|line| !line.trim().is_empty())
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let expected: Vec<Value> = fixture["runs"]["run1"]["events_jsonl"]
        .as_array()
        .unwrap()
        .iter()
        .map(|line| serde_json::from_str(line.as_str().unwrap()).unwrap())
        .collect();
    assert_eq!(
        events.iter().map(masked).collect::<Vec<_>>(),
        expected.iter().map(masked).collect::<Vec<_>>()
    );
    let key_order: Vec<Vec<String>> = events
        .iter()
        .map(|event| event.as_object().unwrap().keys().cloned().collect())
        .collect();
    let expected_order: Vec<Vec<String>> = fixture["runs"]["run1"]["event_key_order"]
        .as_array()
        .unwrap()
        .iter()
        .map(|keys| {
            keys.as_array()
                .unwrap()
                .iter()
                .map(|key| key.as_str().unwrap().to_string())
                .collect()
        })
        .collect();
    assert_eq!(key_order, expected_order);
    let types: Vec<&str> = events
        .iter()
        .map(|event| event["type"].as_str().unwrap())
        .collect();
    assert_eq!(
        types,
        [
            "run.started",
            "run.interrupt",
            "branch.renamed",
            "report_warning",
            "run.finished"
        ]
    );

    let meta: Value =
        serde_json::from_str(&std::fs::read_to_string(run1_dir.join("meta.json")).unwrap())
            .unwrap();
    assert_eq!(masked(&meta), masked(&fixture["runs"]["run1"]["meta_json"]));
    assert_eq!(
        journal
            .read_events(&run1, 0)
            .iter()
            .map(masked)
            .collect::<Vec<_>>(),
        fixture["runs"]["run1"]["read_events_after_0"]
            .as_array()
            .unwrap()
            .iter()
            .map(masked)
            .collect::<Vec<_>>()
    );

    // run2 is unfinished until the orphan sweep closes it.
    let before = journal
        .list_runs(task_id)
        .iter()
        .map(masked)
        .collect::<Vec<_>>();
    assert_eq!(before, shape_list(&fixture["list_runs_before_orphan"]));
    assert_eq!(
        journal
            .unfinished_runs()
            .iter()
            .map(masked)
            .collect::<Vec<_>>(),
        shape_list(&fixture["unfinished_runs_before_orphan"])
    );
    let closed = journal.finish_orphan_runs(
        &std::collections::HashSet::new(),
        "interrupted",
        Some("Bridge restarted before this run finished."),
    );
    assert_eq!(
        closed,
        fixture["finish_orphan_runs_count"].as_u64().unwrap() as usize
    );
    assert_eq!(
        journal.finish_orphan_runs(
            &std::collections::HashSet::new(),
            "interrupted",
            Some("Bridge restarted before this run finished."),
        ),
        fixture["finish_orphan_runs_count_second_sweep"]
            .as_u64()
            .unwrap() as usize
    );
    assert_eq!(
        journal
            .list_runs(task_id)
            .iter()
            .map(masked)
            .collect::<Vec<_>>(),
        shape_list(&fixture["list_runs_after_orphan"])
    );
    assert!(journal.unfinished_runs().is_empty());
    assert!(journal.read_events(&run2, 0).len() == 2);

    let modes = &fixture["runs"]["run1"]["file_modes"];
    assert_eq!(mode_of(&run1_dir.join("events.jsonl")), modes["events"]);
    assert_eq!(mode_of(&run1_dir.join("meta.json")), modes["meta"]);
    assert_eq!(mode_of(&run1_dir), modes["session_dir"]);
}

fn shape_list(value: &Value) -> Vec<Value> {
    value.as_array().unwrap().iter().map(masked).collect()
}

/// The transcript store contract: one seq per key from 10**12, deltas append,
/// finishing flips `done` and late appends stay marked done.
#[test]
fn transcript_fixture_store_contract() {
    let fixture = fixture("transcript_parity.json");
    let contract = &fixture["store_contract"];
    let begin = &contract["begin"];
    let session_id = begin["session_id"].as_str().unwrap();
    let store = LiveTranscriptStore::new();
    let session = store.begin(
        session_id,
        begin["node_id"].as_str(),
        begin["card_id"].as_str(),
        begin["agent"].as_str().unwrap(),
    );
    let snapshot = || {
        session
            .snapshot()
            .into_iter()
            .map(|entry| {
                let mut entry = entry;
                entry["ts"] = json!("<ts>");
                masked(&entry)
            })
            .collect::<Vec<_>>()
    };

    for step in contract["steps"].as_array().unwrap() {
        let args = &step["args"];
        match step["op"].as_str().unwrap() {
            "append" => {
                session.append(
                    session_id,
                    args["key"].as_str().unwrap(),
                    args["kind"].as_str().unwrap_or("text"),
                    args["delta"].as_str().unwrap_or(""),
                    args.get("text").and_then(Value::as_str),
                    args.get("role")
                        .and_then(Value::as_str)
                        .unwrap_or("assistant"),
                    args.get("summary").and_then(Value::as_str),
                    args.get("tool").and_then(Value::as_str),
                    args.get("status").and_then(Value::as_str),
                    args.get("ts").and_then(Value::as_str),
                    args.get("done").and_then(Value::as_bool),
                    args.get("replace")
                        .and_then(Value::as_bool)
                        .unwrap_or(false),
                );
                if let Some(expected) = step.get("expected_entry") {
                    let key = args["key"].as_str().unwrap();
                    let entry = session
                        .snapshot()
                        .into_iter()
                        .find(|entry| entry["key"] == key)
                        .unwrap();
                    let mut got = entry.clone();
                    got["ts"] = json!("<ts>");
                    let mut want = expected.clone();
                    want["ts"] = json!("<ts>");
                    assert_eq!(masked(&got), masked(&want), "step {}", step["name"]);
                }
            }
            "finish" => session.finish(),
            _ => {}
        }
    }
    assert!(!store.is_live(session_id));
    assert_eq!(
        snapshot(),
        contract["snapshot_final"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| {
                let mut want = entry.clone();
                want["ts"] = json!("<ts>");
                masked(&want)
            })
            .collect::<Vec<_>>()
    );

    // `unknown_session` is the no-live case: not live, empty snapshot list.
    let unknown = &fixture["stream_cases"][1];
    assert_eq!(unknown["name"], "unknown_session");
    let store = LiveTranscriptStore::new();
    assert!(!store.is_live(unknown["node_id"].as_str().unwrap()));
}

/// A real child ignoring SIGTERM with a grandchild in its process group dies on
/// the SIGKILL escalation, and another card's child stays untouched.
#[test]
fn kill_card_escalates_and_spares_other_cards() {
    use std::os::unix::process::CommandExt;
    use std::process::{Command, Stdio};

    let dir = tempfile::tempdir().unwrap();
    let spawn = |card: &str| {
        let pid_file = dir.path().join(format!("{card}.pid"));
        let script = format!(
            "trap '' TERM; sleep 30 & echo $! > {}; wait",
            pid_file.display()
        );
        let child = Command::new("sh")
            .arg("-c")
            .arg(&script)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .process_group(0)
            .spawn()
            .unwrap();
        let pid = child.id() as i32;
        (pid, Arc::new(Mutex::new(child)), card.to_string(), pid_file)
    };
    let registry = ProcRegistry::new();
    let (victim, child_a, card_a, pid_file_a) = spawn("card-a");
    let (_other, child_b, card_b, _pid_file_b) = spawn("card-b");
    registry.add(Arc::clone(&child_a), Some(card_a.clone()), None);
    registry.add(Arc::clone(&child_b), Some(card_b.clone()), None);
    std::thread::sleep(Duration::from_millis(100));
    let grandchild: i32 = std::fs::read_to_string(&pid_file_a)
        .unwrap()
        .trim()
        .parse()
        .unwrap();

    let killed = registry.kill_card(Some(&card_a), 0.1);
    assert!(killed >= 1);
    let deadline = Instant::now() + Duration::from_secs(2);
    while Instant::now() < deadline {
        let victim_done = child_a.lock().unwrap().try_wait().unwrap().is_some();
        let grandchild_done = !running(grandchild);
        if victim_done && grandchild_done {
            break;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(child_a.lock().unwrap().try_wait().unwrap().is_some());
    assert!(!running(grandchild));
    assert!(registry.contains(victim));
    assert!(registry.has_card(Some(&card_b)), "other card untouched");
    assert!(child_b.lock().unwrap().try_wait().unwrap().is_none());
    assert!(!running(victim));
    let _ = child_b.lock().unwrap().kill();
    let _ = child_b.lock().unwrap().wait();
}

// ---------------------------------------------------------------------------
// Interrupt / stop / delete matrix
// ---------------------------------------------------------------------------

const SCHEMA: &str = r#"
CREATE TABLE boards (id TEXT PRIMARY KEY, name TEXT NOT NULL, position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE lists (id TEXT PRIMARY KEY, board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    name TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'active', position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE cards (id TEXT PRIMARY KEY, board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    list_id TEXT NOT NULL REFERENCES lists(id) ON DELETE CASCADE, title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '', position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE labels (id TEXT PRIMARY KEY, board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    title TEXT NOT NULL, color TEXT NOT NULL DEFAULT '', position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE card_labels (card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    label_id TEXT NOT NULL REFERENCES labels(id) ON DELETE CASCADE, created_at TEXT NOT NULL,
    PRIMARY KEY (card_id, label_id));
CREATE TABLE comments (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE, body_text TEXT NOT NULL DEFAULT '',
    body_raw TEXT NOT NULL DEFAULT '', author_kind TEXT NOT NULL DEFAULT 'bot',
    author_username TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE checklists (id TEXT PRIMARY KEY, card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    name TEXT NOT NULL, position REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE checklist_items (id TEXT PRIMARY KEY,
    checklist_id TEXT NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
    text TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE attachments (id TEXT PRIMARY KEY, card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'file', url TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT '', size_bytes INTEGER NOT NULL DEFAULT 0,
    storage_path TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE card_links (blocker_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    blocked_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE, created_at TEXT NOT NULL,
    PRIMARY KEY (blocker_id, blocked_id));
CREATE TABLE board_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '');
"#;

fn seed(dir: &Path) -> PathBuf {
    let path = dir.join("board.sqlite3");
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch(SCHEMA).unwrap();
    conn.execute_batch(&format!(
        r#"
INSERT INTO boards VALUES ('b1', 'General', 0, '{NOW}', '{NOW}');
INSERT INTO lists VALUES
    ('l1', 'b1', 'Doing', 'active', 1, '{NOW}', '{NOW}'),
    ('l2', 'b1', 'Need Action', 'active', 2, '{NOW}', '{NOW}');
INSERT INTO cards VALUES
    ('c1', 'b1', 'l1', 'First', '', 1, '{NOW}', '{NOW}');
INSERT INTO board_meta VALUES ('schema_version', '1');
"#
    ))
    .unwrap();
    path
}

fn test_config(db: &Path) -> Config {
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
        share_cargo_target: true,
        sandbox_enabled: true,
        sandbox_extra_paths: Vec::new(),
    }
}

fn seeded_runner(dir: &Path) -> (Arc<Runner>, Arc<Mutex<HashMap<String, String>>>) {
    let db = seed(dir);
    let config = test_config(&db);
    let active = Arc::new(Mutex::new(HashMap::new()));
    let runner = Runner::new(config, HashMap::new(), Arc::clone(&active));
    (runner, active)
}

fn comment_count(db: &Path, card_id: &str) -> i64 {
    Connection::open(db)
        .unwrap()
        .query_row(
            "SELECT COUNT(*) FROM comments WHERE card_id = ?1",
            [card_id],
            |row| row.get(0),
        )
        .unwrap()
}

#[test]
fn interrupt_validates_card_id_text_and_liveness() {
    let dir = tempfile::tempdir().unwrap();
    let (runner, active) = seeded_runner(dir.path());

    assert_eq!(
        runner.interrupt("", Some("go")).unwrap_err(),
        InterruptError::InvalidCardId
    );
    assert_eq!(
        runner.interrupt("bad id", None).unwrap_err(),
        InterruptError::InvalidCardId
    );
    assert_eq!(
        runner.interrupt("c1", Some("   ")).unwrap_err(),
        InterruptError::InvalidText("text cannot be empty".to_string())
    );
    let long = "x".repeat(20_001);
    assert!(matches!(
        runner.interrupt("c1", Some(&long)).unwrap_err(),
        InterruptError::InvalidText(_)
    ));
    // No live run and nothing queued: stop refuses, steer queues a run.
    assert_eq!(
        runner.interrupt("c1", None).unwrap_err(),
        InterruptError::NoLiveRun
    );
    assert_eq!(InterruptError::NoLiveRun.status_code(), 409);
    assert_eq!(InterruptError::InvalidCardId.status_code(), 400);

    // Audit turns never accept a stop.
    active
        .lock()
        .unwrap()
        .insert("c1".to_string(), "audit".to_string());
    assert_eq!(
        runner.interrupt("c1", None).unwrap_err(),
        InterruptError::AuditCannotInterrupt
    );
    active.lock().unwrap().remove("c1");

    // A missing card propagates the board error and queues nothing.
    let err = runner.interrupt("c404", Some("go")).unwrap_err();
    assert!(matches!(err, InterruptError::Board(_)), "{err:?}");
    assert_eq!(err.status_code(), 400);
    assert_eq!(err.message(), "card c404 not found");
    assert!(runner.runtime().peek_steer("c404").is_empty());
    assert!(!runner.is_busy("c404"));
}

#[test]
fn queued_stop_drains_and_moves_to_need_action() {
    let dir = tempfile::tempdir().unwrap();
    let (runner, _active) = seeded_runner(dir.path());
    let db = dir.path().join("board.sqlite3");

    runner.enqueue("c1");
    assert!(runner.has_pending("c1"));
    let result = runner.interrupt("c1", None).unwrap();
    assert_eq!(result.delivery, "stopped");
    assert_eq!(result.comment_id, None);
    assert!(!runner.has_pending("c1"));
    assert_eq!(comment_count(&db, "c1"), 1, "stop note posted");
    let list: String = Connection::open(&db)
        .unwrap()
        .query_row(
            "SELECT l.name FROM cards c JOIN lists l ON l.id = c.list_id WHERE c.id='c1'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(list, "Need Action");
}

#[test]
fn live_steer_kills_the_turn_and_queues_the_message() {
    use std::os::unix::process::CommandExt;
    use std::process::{Command, Stdio};

    let dir = tempfile::tempdir().unwrap();
    let (runner, active) = seeded_runner(dir.path());
    let db = dir.path().join("board.sqlite3");

    let child = Command::new("sh")
        .arg("-c")
        .arg("sleep 30")
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(0)
        .spawn()
        .unwrap();
    let pid = child.id() as i32;
    let child = Arc::new(Mutex::new(child));
    runner
        .procs()
        .add(Arc::clone(&child), Some("c1".to_string()), None);
    active
        .lock()
        .unwrap()
        .insert("c1".to_string(), "plan".to_string());

    let result = runner
        .interrupt("c1", Some("please fix the tests"))
        .unwrap();
    assert_eq!(result.delivery, "interrupted");
    assert!(result.comment_id.is_some());
    assert!(comment_count(&db, "c1") == 1, "user steer comment");
    let steer = runner.runtime().peek_steer("c1");
    assert_eq!(steer.len(), 1);
    assert_eq!(steer[0].text, "please fix the tests");
    assert!(runner.runtime().is_cancelled("c1"));

    let deadline = Instant::now() + Duration::from_secs(2);
    while Instant::now() < deadline && running(pid) {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(!running(pid), "process killed");
    let _ = child.lock().unwrap().wait();
    let _ = runner.runtime().take_steer("c1", None);
    active.lock().unwrap().remove("c1");
}

#[test]
fn delete_busy_reason_reports_audit_and_live_turns() {
    let dir = tempfile::tempdir().unwrap();
    let (runner, active) = seeded_runner(dir.path());
    assert_eq!(runner.delete_busy_reason("c1"), None);
    active
        .lock()
        .unwrap()
        .insert("c1".to_string(), "audit".to_string());
    assert_eq!(
        runner.delete_busy_reason("c1").as_deref(),
        Some("an audit is running; wait for it to finish")
    );
    active
        .lock()
        .unwrap()
        .insert("c1".to_string(), "run".to_string());
    assert_eq!(
        runner.delete_busy_reason("c1").as_deref(),
        Some("stop the running turn before deleting this card")
    );
    active.lock().unwrap().remove("c1");
    runner.before_delete_drain("c1");
    assert_eq!(runner.delete_busy_reason("c1"), None);
    assert!(!runner.has_pending("c1"));
    let _ = AtomicBool::new(true);
}

#[test]
fn plan_turn_on_protected_branch_lands_needs_input_without_proceed_link() {
    use std::os::unix::fs::PermissionsExt;
    use std::process::Command;

    let dir = tempfile::tempdir().unwrap();
    let db = seed(dir.path());
    let repo = dir.path().join("incident");
    std::fs::create_dir_all(&repo).unwrap();
    let git = |args: &[&str]| {
        assert!(
            Command::new("git")
                .args(args)
                .current_dir(&repo)
                .status()
                .unwrap()
                .success()
        );
    };
    git(&["init", "-q", "-b", "main"]);
    git(&[
        "-c",
        "user.email=t@e.test",
        "-c",
        "user.name=T",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "start",
    ]);
    // The board name picks the explicit repo (workspace_mode_of).
    Connection::open(&db).unwrap().execute_batch(
        "UPDATE boards SET name='incident';
         INSERT INTO labels VALUES ('lbl-ai','b1','ai','',10,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z');
         INSERT INTO card_labels VALUES ('c1','lbl-ai','2026-01-01T00:00:00Z');",
    ).unwrap();

    let script = dir.path().join("fake-opencode");
    std::fs::write(
        &script,
        "#!/bin/sh\nprintf '%s\\n' '{\"type\":\"text\",\"sessionID\":\"ses_guard\",\"part\":{\"type\":\"text\",\"text\":\"Plan ready.\\n\\nSTATUS: NEEDS_INPUT\"}}'\nexit 0\n",
    ).unwrap();
    std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();

    let mut config = test_config(&db);
    config.extra_repos = vec![("incident".to_string(), repo.clone())];
    config.tasks_root = dir.path().join("tasks");
    config.repos_root = dir.path().join("repos");
    // Seed an existing task workspace checked out on the protected branch.
    let placeholder = belphegord::task_model::branch_placeholder("c1");
    let wt = config
        .tasks_root
        .join(format!("incident-task-c1-{placeholder}"));
    std::fs::create_dir_all(&config.tasks_root).unwrap();
    assert!(
        Command::new("git")
            .args(["clone", "-q"])
            .arg(&repo)
            .arg(&wt)
            .status()
            .unwrap()
            .success()
    );
    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            script.display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
    ]);
    let runner = Runner::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    runner.enqueue_now("c1");

    let deadline = Instant::now() + Duration::from_secs(10);
    let mut comment = String::new();
    while Instant::now() < deadline {
        let conn = Connection::open(&db).unwrap();
        let text: Option<String> = conn
            .query_row(
                "SELECT body_text FROM comments WHERE card_id='c1' ORDER BY seq DESC LIMIT 1",
                [],
                |r| r.get(0),
            )
            .optional()
            .unwrap();
        if let Some(text) = text {
            comment = text;
            if comment.contains("refusing to publish") {
                break;
            }
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    let list: String = Connection::open(&db)
        .unwrap()
        .query_row(
            "SELECT l.name FROM cards c JOIN lists l ON l.id=c.list_id WHERE c.id='c1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(list, "Need Action", "{comment}");
    assert!(
        comment.contains("🚧 Worktree is on protected branch `main`; refusing to publish."),
        "{comment}"
    );
    assert!(!comment.contains("/proceed?"), "no proceed link: {comment}");
    let status = runner
        .journal()
        .list_runs("c1")
        .first()
        .and_then(|r| r["status"].as_str().map(str::to_string));
    assert_eq!(status.as_deref(), Some("NEEDS_INPUT"));
    runner.shutdown();
}

fn enable_trigger(db: &Path) {
    Connection::open(db)
        .unwrap()
        .execute_batch(&format!(
            "INSERT INTO labels(id, board_id, title, color, position, created_at, updated_at)
             VALUES ('lbl-ai', 'b1', 'ai', '', 10, '{NOW}', '{NOW}');
             INSERT INTO card_labels(card_id, label_id, created_at)
             VALUES ('c1', 'lbl-ai', '{NOW}');"
        ))
        .unwrap();
}

fn seed_session_and_comment(db: &Path, session_id: &str) {
    let tag = format!("Body\n\n<!-- opencode-session:{session_id} -->");
    Connection::open(db)
        .unwrap()
        .execute("UPDATE cards SET description = ?1 WHERE id = 'c1'", [tag])
        .unwrap();
    Connection::open(db)
        .unwrap()
        .execute(
            "INSERT INTO comments(id, card_id, body_text, body_raw, author_kind, author_username, created_at, updated_at)
             VALUES ('m1', 'c1', 'continue', '', 'human', 'tester', '2026-01-01T00:00:01Z', '2026-01-01T00:00:01Z')",
            [],
        )
        .unwrap();
}

fn fake_script(dir: &Path, name: &str, body: &str) -> PathBuf {
    use std::os::unix::fs::PermissionsExt;
    let path = dir.join(name);
    std::fs::write(&path, body).unwrap();
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
    path
}

fn journal_event_types(runner: &Runner, card_id: &str) -> Vec<String> {
    let mut types = Vec::new();
    for run in runner.journal().list_runs(card_id) {
        let Some(run_id) = run["run_id"].as_str() else {
            continue;
        };
        for event in runner.journal().read_events(run_id, 0) {
            if let Some(kind) = event["type"].as_str() {
                types.push(kind.to_string());
            }
        }
    }
    types
}

#[test]
fn completed_over_threshold_turn_records_handoff_clears_footer_and_journals_rotation() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed(dir.path());
    enable_trigger(&db);
    seed_session_and_comment(&db, "ses_existing");
    let script = fake_script(
        dir.path(),
        "fake-opencode-rotate",
        r#"#!/bin/sh
printf '%s\n' '{"type":"text","sessionID":"ses_existing","part":{"type":"text","text":"Done.\n\nSTATUS: DONE"}}'
printf '%s\n' '{"type":"step_finish","sessionID":"ses_existing","part":{"tokens":{"input":200000,"output":10}}}'
exit 0
"#,
    );
    let config = test_config(&db);
    let state_root = config.state_root.clone();
    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            script.display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
    ]);
    let runner = Runner::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    runner.handle("c1");

    let handoff =
        belphegord::session_rotation::load_handoff(&state_root, "c1").expect("rotation handoff");
    assert_eq!(handoff["old_session_id"], "ses_existing");
    assert_eq!(handoff["context_tokens"], 200000);
    let task = runner.board().load_task("c1").unwrap();
    assert!(
        task.session_id.is_none(),
        "session footer should be cleared"
    );
    let events = journal_event_types(&runner, "c1");
    assert!(
        events.iter().any(|kind| kind == "session.rotated"),
        "missing session.rotated in {events:?}"
    );
    runner.shutdown();
}

#[test]
fn error_turn_over_threshold_does_not_rotate_session() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed(dir.path());
    enable_trigger(&db);
    seed_session_and_comment(&db, "ses_existing");
    let script = fake_script(
        dir.path(),
        "fake-opencode-error",
        r#"#!/bin/sh
printf '%s\n' '{"type":"step_finish","sessionID":"ses_existing","part":{"tokens":{"input":200000}}}'
printf '%s\n' '{"type":"error","sessionID":"ses_existing","error":{"data":{"message":"boom"}}}'
exit 0
"#,
    );
    let config = test_config(&db);
    let state_root = config.state_root.clone();
    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            script.display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
    ]);
    let runner = Runner::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    runner.handle("c1");

    assert!(
        belphegord::session_rotation::load_handoff(&state_root, "c1").is_none(),
        "error turn must not record a handoff"
    );
    let task = runner.board().load_task("c1").unwrap();
    assert_eq!(task.session_id.as_deref(), Some("ses_existing"));
    let events = journal_event_types(&runner, "c1");
    assert!(
        !events.iter().any(|kind| kind == "session.rotated"),
        "error turn must not journal rotation: {events:?}"
    );
    runner.shutdown();
}

#[test]
fn timed_out_turn_over_threshold_does_not_rotate_session() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed(dir.path());
    enable_trigger(&db);
    seed_session_and_comment(&db, "ses_existing");
    let script = fake_script(
        dir.path(),
        "fake-opencode-timeout",
        r#"#!/bin/sh
printf '%s\n' '{"type":"step_finish","sessionID":"ses_existing","part":{"tokens":{"input":200000}}}'
sleep 5
"#,
    );
    let mut config = test_config(&db);
    config.run_timeout = 1;
    let state_root = config.state_root.clone();
    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            script.display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
    ]);
    let runner = Runner::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    runner.handle("c1");

    assert!(
        belphegord::session_rotation::load_handoff(&state_root, "c1").is_none(),
        "timed-out turn must not record a handoff"
    );
    let task = runner.board().load_task("c1").unwrap();
    assert_eq!(task.session_id.as_deref(), Some("ses_existing"));
    let events = journal_event_types(&runner, "c1");
    assert!(
        !events.iter().any(|kind| kind == "session.rotated"),
        "timed-out turn must not journal rotation: {events:?}"
    );
    runner.shutdown();
}

#[test]
fn access_request_over_threshold_saves_receipt_and_defers_rotation() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed(dir.path());
    enable_trigger(&db);
    seed_session_and_comment(&db, "ses_existing");
    std::fs::write(
        dir.path().join("config.toml"),
        "[tools.gh]\ndescription = \"GitHub CLI\"\nopens_pr = true\n",
    )
    .unwrap();
    let script = fake_script(
        dir.path(),
        "fake-opencode-access",
        r#"#!/bin/sh
printf '%s\n' '{"type":"text","sessionID":"ses_existing","part":{"type":"text","text":"Fixed.\n\nVERIFICATION: [[\"cargo test\",\"12 passed\"]]\nACCESS_REQUEST: gh\nNeed to push.\nSTATUS: NEEDS_INPUT"}}'
printf '%s\n' '{"type":"step_finish","sessionID":"ses_existing","part":{"tokens":{"input":200000,"output":10}}}'
exit 0
"#,
    );
    let config = test_config(&db);
    let state_root = config.state_root.clone();
    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            script.display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
        ("WEBHOOK_SECRET".to_string(), "test-secret".to_string()),
    ]);
    let runner = Runner::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    runner.handle("c1");

    assert!(
        belphegord::session_rotation::load_handoff(&state_root, "c1").is_none(),
        "access-request turn must not record a rotation handoff"
    );
    let task = runner.board().load_task("c1").unwrap();
    assert_eq!(task.session_id.as_deref(), Some("ses_existing"));
    let events = journal_event_types(&runner, "c1");
    assert!(
        !events.iter().any(|kind| kind == "session.rotated"),
        "access-request turn must not rotate: {events:?}"
    );
    let receipt_path = state_root
        .join("verification")
        .join(belphegord::verification::receipt_filename("c1"));
    assert!(
        receipt_path.is_file(),
        "verification receipt should persist on NEEDS_INPUT"
    );
    let stored = std::fs::read_to_string(&receipt_path).unwrap();
    assert!(stored.contains("12 passed"), "{stored}");
    runner.shutdown();
}

#[test]
fn approve_pr_access_on_verified_committed_tree_uses_publish_only_prompt() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed(dir.path());
    let repo = dir.path().join("incident");
    std::fs::create_dir_all(&repo).unwrap();
    let git = |cwd: &Path, args: &[&str]| {
        assert!(
            std::process::Command::new("git")
                .args([
                    "-c",
                    "user.name=T",
                    "-c",
                    "user.email=t@e.test",
                    "-c",
                    "commit.gpgsign=false",
                ])
                .args(args)
                .current_dir(cwd)
                .status()
                .unwrap()
                .success()
        );
    };
    git(&repo, &["init", "-q", "-b", "main"]);
    std::fs::write(repo.join("README.md"), "hello\n").unwrap();
    git(&repo, &["add", "README.md"]);
    git(&repo, &["commit", "-qm", "init"]);

    Connection::open(&db)
        .unwrap()
        .execute_batch(&format!(
            "UPDATE boards SET name='incident';
             INSERT INTO labels VALUES ('lbl-ai','b1','ai','',10,'{NOW}','{NOW}');
             INSERT INTO card_labels VALUES ('c1','lbl-ai','{NOW}');
             UPDATE cards SET description='Body\n\n<!-- opencode-session:ses_existing -->' WHERE id='c1';"
        ))
        .unwrap();
    Connection::open(&db)
        .unwrap()
        .execute_batch(&format!(
            "INSERT INTO comments(id, card_id, body_text, body_raw, author_kind, author_username, created_at, updated_at) VALUES
             ('b1','c1','Fixed.\n\n---\n### 🔐 Access requested: gh\n','', 'bot','bridge','{NOW}','{NOW}'),
             ('b2','c1','approve gh','', 'human','tester','2026-01-01T00:00:01Z','2026-01-01T00:00:01Z');"
        ))
        .unwrap();
    std::fs::write(
        dir.path().join("config.toml"),
        "[tools.gh]\ndescription = \"GitHub CLI\"\nopens_pr = true\n",
    )
    .unwrap();

    let mut config = test_config(&db);
    config.extra_repos = vec![("incident".to_string(), repo.clone())];
    let journal = belphegord::journal::Journal::new(config.state_root.clone(), 3600.0);
    let prior_run = journal.start_run(&belphegord::journal::RunStart {
        task_id: "c1",
        agent: "opencode",
        session_id: Some("ses_existing"),
        kind: Some("implement"),
        ..Default::default()
    });
    journal.finish_run(
        &prior_run,
        "NEEDS_INPUT",
        None,
        None,
        Some("Waiting for access"),
    );
    let row = belphegord::preview_support::TaskRow {
        id: "c1".to_string(),
        title: "First".to_string(),
        description: "Body".to_string(),
        board_name: "incident".to_string(),
        labels: vec!["ai".to_string(), "session:ses_existing".to_string()],
    };
    let prepared = belphegord::workspace_ops::prepare_workspace(&config, &row, false);
    let cwd = prepared.cwd.clone();
    std::fs::write(cwd.join("fix.txt"), "fixed\n").unwrap();
    git(&cwd, &["add", "fix.txt"]);
    git(&cwd, &["commit", "-qm", "fix"]);
    let receipt = belphegord::verification::Receipt {
        tree: belphegord::verification::tree_hash(&cwd).unwrap(),
        checks: vec![("cargo test".to_string(), "1 passed".to_string())],
        at: "2026-01-01T00:00:00+00:00".to_string(),
        clean: true,
    };
    belphegord::verification::save(
        &config.state_root.join("verification"),
        "c1",
        &receipt,
        Some("test-secret"),
    )
    .unwrap();

    let prompt_file = dir.path().join("prompt.txt");
    let script = fake_script(
        dir.path(),
        "fake-opencode-publish",
        &format!(
            r#"#!/bin/sh
for last; do :; done
printf '%s' "$last" > '{}'
printf '%s\n' '{{"type":"text","sessionID":"ses_existing","part":{{"type":"text","text":"Pushed and opened PR.\n\nPR_URL: https://example.test/pr/1\nSTATUS: DONE"}}}}'
exit 0
"#,
            prompt_file.display()
        ),
    );
    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            script.display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
        ("WEBHOOK_SECRET".to_string(), "test-secret".to_string()),
    ]);
    let runner = Runner::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    runner.handle("c1");
    let prompt = std::fs::read_to_string(&prompt_file).unwrap();
    assert!(prompt.contains("## Publish-only turn"), "{prompt}");
    assert!(
        prompt.contains("do NOT implement changes, re-run tests or verification"),
        "{prompt}"
    );
    assert!(
        !prompt.contains("`BRANCH: <kebab-slug>`"),
        "implement turn prompt must not carry plan-turn directives: {prompt}"
    );
    runner.shutdown();
}

#[test]
fn failed_new_session_start_preserves_handoff_until_success() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed(dir.path());
    enable_trigger(&db);
    let mut config = test_config(&db);
    config.agent = "claude".to_string();
    let state_root = config.state_root.clone();
    belphegord::session_rotation::record_handoff(
        &state_root,
        "c1",
        Some("claude"),
        Some("cl-old"),
        Some(160000),
    );

    let failed_env = HashMap::from([
        (
            "CLAUDE_BIN".to_string(),
            dir.path().join("missing-claude").display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
    ]);
    let failed = Runner::new(
        config.clone(),
        failed_env,
        Arc::new(Mutex::new(HashMap::new())),
    );
    failed.handle("c1");
    let handoff =
        belphegord::session_rotation::load_handoff(&state_root, "c1").expect("handoff preserved");
    assert_eq!(handoff["old_session_id"], "cl-old");
    let task = failed.board().load_task("c1").unwrap();
    assert!(
        task.session_id.is_none(),
        "failed new session must not attach a session label"
    );
    failed.shutdown();

    let script = fake_script(
        dir.path(),
        "fake-claude-ok",
        r#"#!/bin/sh
printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"result":"Done.\n\nSTATUS: DONE"}'
exit 0
"#,
    );
    let ok_env = HashMap::from([
        ("CLAUDE_BIN".to_string(), script.display().to_string()),
        ("HOME".to_string(), dir.path().display().to_string()),
    ]);
    let ok = Runner::new(config, ok_env, Arc::new(Mutex::new(HashMap::new())));
    ok.handle("c1");
    assert!(
        belphegord::session_rotation::load_handoff(&state_root, "c1").is_none(),
        "successful new session should clear the handoff"
    );
    let task = ok.board().load_task("c1").unwrap();
    assert!(
        task.session_id
            .as_deref()
            .is_some_and(|sid| !sid.is_empty()),
        "successful new session should attach its session id"
    );
    ok.shutdown();
}

#[test]
fn live_provider_model_snapshot_switches_next_run_and_keeps_inflight_old() {
    let dir = tempfile::tempdir().unwrap();
    let db = seed(dir.path());
    enable_trigger(&db);
    Connection::open(&db)
        .unwrap()
        .execute(
            "INSERT INTO comments(id, card_id, body_text, body_raw, author_kind, author_username, created_at, updated_at)
             VALUES ('m1', 'c1', 'start', '', 'human', 'tester', '2026-01-01T00:00:01Z', '2026-01-01T00:00:01Z')",
            [],
        )
        .unwrap();
    let log = dir.path().join("launch.log");
    let started = dir.path().join("started");
    let release = dir.path().join("release");
    let opencode = fake_script(
        dir.path(),
        "fake-opencode-snapshot",
        &format!(
            r#"#!/bin/sh
if [ "$1" != "run" ]; then exit 1; fi
model=
prev=
for arg in "$@"; do
  if [ "$prev" = "--model" ]; then model="$arg"; fi
  prev="$arg"
done
printf 'opencode:%s\n' "$model" >> '{}'
if [ ! -f '{}' ]; then
  touch '{}'
  while [ ! -f '{}' ]; do sleep 0.05; done
fi
printf '%s\n' '{{"type":"text","sessionID":"ses_open","part":{{"type":"text","text":"Done.\n\nSTATUS: DONE"}}}}'
exit 0
"#,
            log.display(),
            started.display(),
            started.display(),
            release.display()
        ),
    );
    let claude_script = fake_script(
        dir.path(),
        "fake-claude-snapshot",
        &format!(
            r#"#!/bin/sh
model=
prev=
for arg in "$@"; do
  if [ "$prev" = "--model" ]; then model="$arg"; fi
  prev="$arg"
done
printf 'claude:%s\n' "$model" >> '{}'
printf '%s\n' '{{"type":"result","subtype":"success","is_error":false,"result":"Done.\n\nSTATUS: DONE"}}'
exit 0
"#,
            log.display()
        ),
    );
    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            opencode.display().to_string(),
        ),
        (
            "BELPHEGOR_OPENCODE_MODEL".to_string(),
            "old/model".to_string(),
        ),
        (
            "CLAUDE_BIN".to_string(),
            claude_script.display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
    ]);
    let config = test_config(&db);
    let runner = Runner::new(config, env, Arc::new(Mutex::new(HashMap::new())));

    let worker = Arc::clone(&runner);
    let handle = std::thread::spawn(move || worker.handle("c1"));
    let deadline = Instant::now() + Duration::from_secs(10);
    while !started.exists() {
        assert!(
            Instant::now() < deadline,
            "first fake opencode never started"
        );
        std::thread::sleep(Duration::from_millis(20));
    }

    let defaults = HashMap::from([
        (
            "BELPHEGOR_AGENT_PROVIDER".to_string(),
            "opencode".to_string(),
        ),
        ("BELPHEGOR_CLAUDE_MODEL".to_string(), String::new()),
    ]);
    belphegord::repository::runtime_settings::apply_overrides(
        &db,
        &[
            ("BELPHEGOR_AGENT_PROVIDER".to_string(), "claude".to_string()),
            (
                "BELPHEGOR_CLAUDE_MODEL".to_string(),
                "new-claude".to_string(),
            ),
        ],
        &defaults,
    )
    .unwrap();
    runner.runtime().refresh_live_settings();
    let live = runner.runtime().live_snapshot();
    assert_eq!(live.agent, "claude");
    assert_eq!(
        live.env.get("BELPHEGOR_CLAUDE_MODEL").map(String::as_str),
        Some("new-claude")
    );

    std::fs::write(&release, "go").unwrap();
    handle.join().unwrap();
    let launches = std::fs::read_to_string(&log).unwrap();
    assert_eq!(
        launches.lines().collect::<Vec<_>>(),
        vec!["opencode:old/model"]
    );

    // The next turn resolves the updated provider/model snapshot.
    Connection::open(&db)
        .unwrap()
        .execute(
            "INSERT INTO comments(id, card_id, body_text, body_raw, author_kind, author_username, created_at, updated_at)
             VALUES ('m2', 'c1', 'continue', '', 'human', 'tester', '2026-01-01T00:00:02Z', '2026-01-01T00:00:02Z')",
            [],
        )
        .unwrap();
    runner.handle("c1");
    let launches = std::fs::read_to_string(&log).unwrap();
    assert_eq!(
        launches.lines().collect::<Vec<_>>(),
        vec!["opencode:old/model", "claude:new-claude"]
    );
    runner.shutdown();
}
