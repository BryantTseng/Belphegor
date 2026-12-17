//! Phase 5 runner-completion parity: pure fixture replay plus a fake-provider
//! integration run covering receipts, auto PR access, report payload, DONE
//! gates, and one-run access cleanup.

use std::collections::HashMap;
use std::path::Path;
use std::process::Command;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use rusqlite::{Connection, OptionalExtension};
use serde_json::{Value, json};

use belphegord::agent_output;
use belphegord::approvals_format;
use belphegord::config::Config;
use belphegord::git_gates;
use belphegord::runner::Runner;
use belphegord::verification;

const NOW: &str = "2026-01-01T00:00:00Z";

fn fixture() -> Value {
    let text = std::fs::read_to_string(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/runner_completion.json"),
    )
    .unwrap();
    serde_json::from_str(&text).unwrap()
}

#[test]
fn access_reason_cases_match_python_fixture() {
    let data = fixture();
    for case in data["access_reasons"].as_array().unwrap() {
        let reply = case["reply"].as_str().unwrap();
        let marker = agent_output::find_access_request_span(reply);
        assert_eq!(
            marker.is_some(),
            case["has_marker"].as_bool().unwrap(),
            "marker presence for {reply:?}"
        );
        let reason = agent_output::access_reason(reply, marker.as_ref());
        assert_eq!(reason, case["reason"].as_str().unwrap(), "reply {reply:?}");
    }
}

#[test]
fn tool_credentials_fence_and_flags_match_fixture() {
    let data = fixture();
    let tools = &data["tools"];
    let dir = tempfile::tempdir().unwrap();
    let config = dir.path().join("config.toml");
    std::fs::write(&config, tools["config_toml"].as_str().unwrap()).unwrap();

    let declared = belphegord::tools::declared_tool_specs(&config);
    let declared_order: Vec<String> = declared.iter().map(|t| t.kind.clone()).collect();
    let expected_order: Vec<String> = tools["declared_order"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    assert_eq!(declared_order, expected_order);
    for (kind, expected) in tools["declared_flags"].as_object().unwrap() {
        let tool = declared.iter().find(|t| &t.kind == kind).unwrap();
        assert_eq!(tool.opens_pr, expected["opens_pr"].as_bool().unwrap());
        assert_eq!(tool.one_run, expected["one_run"].as_bool().unwrap());
        assert_eq!(tool.available(), expected["available"].as_bool().unwrap());
    }
    let available: Vec<String> = belphegord::tools::available_tool_specs(&config)
        .into_iter()
        .map(|t| t.kind)
        .collect();
    let expected_available: Vec<String> = tools["available_order"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    assert_eq!(available, expected_available);
    assert_eq!(
        approvals_format::pr_access_tool(&config),
        tools["pr_tool"].as_str().map(str::to_string)
    );

    let deploy = declared.iter().find(|t| t.kind == "deploy").unwrap();
    let creds: HashMap<String, String> = deploy
        .credentials(Path::new("/tmp/run"))
        .unwrap()
        .into_iter()
        .collect();
    for (key, value) in tools["deploy_credentials"].as_object().unwrap() {
        if key == "HOME_CFG" {
            let expected = value.as_str().unwrap();
            let suffix = expected.strip_prefix("/home/tester").unwrap_or(expected);
            assert!(creds[key].ends_with(suffix), "{key} = {:?}", creds[key]);
        } else {
            assert_eq!(creds[key], value.as_str().unwrap());
        }
    }

    let gh = declared.iter().find(|t| t.kind == "gh").unwrap();
    let err = gh.credentials(Path::new("/tmp/run")).unwrap_err();
    assert_eq!(err, tools["gh_error"].as_str().unwrap());

    let (env, errors) = approvals_format::credentials_for(
        &["deploy".into(), "missing".into()],
        Path::new("/tmp/run"),
        &config,
    );
    assert!(env.is_empty());
    assert_eq!(
        errors,
        tools["credentials_errors"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect::<Vec<_>>()
    );

    let grant = |items: &[&str]| -> Vec<String> { items.iter().map(|s| s.to_string()).collect() };
    let check_fence = |case: &Value, granted: Vec<String>| {
        let got = approvals_format::gh_fence_env(&granted, Path::new("/tmp/run"), &config);
        let want: HashMap<String, String> = case
            .as_object()
            .unwrap()
            .iter()
            .map(|(k, v)| (k.clone(), v.as_str().unwrap().to_string()))
            .collect();
        assert_eq!(got, want);
    };
    check_fence(&tools["fence_none"], vec![]);
    check_fence(&tools["fence_gh"], grant(&["gh"]));
    check_fence(&tools["fence_other_pr"], grant(&["gitlab"]));
    check_fence(&tools["fence_deploy"], grant(&["deploy"]));
}

fn git(repo: &Path, args: &[&str]) {
    assert!(
        Command::new("git")
            .args(["-c", "user.name=T", "-c", "user.email=t@e.test"])
            .args(args)
            .current_dir(repo)
            .status()
            .unwrap()
            .success(),
        "git {args:?}"
    );
}

#[test]
fn git_gate_counts_match_python_fixture() {
    let data = fixture();
    let dir = tempfile::tempdir().unwrap();
    let repo = dir.path().join("repo");
    let remote = dir.path().join("remote.git");
    std::fs::create_dir_all(&repo).unwrap();
    std::fs::create_dir_all(&remote).unwrap();
    git(&repo, &["init", "-q", "-b", "main"]);
    git(&repo, &["commit", "-q", "--allow-empty", "-m", "base"]);
    let base = {
        let out = Command::new("git")
            .args(["rev-parse", "HEAD"])
            .current_dir(&repo)
            .output()
            .unwrap();
        String::from_utf8_lossy(&out.stdout).trim().to_string()
    };
    git(&repo, &["checkout", "-q", "-b", "feature"]);
    git(&repo, &["commit", "-q", "--allow-empty", "-m", "one"]);
    git(&repo, &["commit", "-q", "--allow-empty", "-m", "two"]);
    let never = &data["git_gates"]["never_pushed"];
    assert_eq!(
        git_gates::commits_ahead(&repo, Some(&base)),
        never["commits_ahead_base"].as_i64()
    );
    assert_eq!(
        git_gates::commits_ahead(&repo, Some("HEAD")),
        never["commits_ahead_head"].as_i64()
    );
    assert_eq!(
        git_gates::commits_ahead(&repo, Some("no-such-ref")),
        never["commits_ahead_missing"].as_i64()
    );
    assert_eq!(
        git_gates::commits_ahead(&repo, Some("")),
        never["commits_ahead_blank"].as_i64()
    );
    assert_eq!(
        git_gates::unpushed_commits(&repo, Some("feature")),
        never["unpushed_never_pushed"].as_i64()
    );
    git(&remote, &["init", "-q", "--bare"]);
    git(
        &repo,
        &["remote", "add", "origin", remote.to_str().unwrap()],
    );
    git(&repo, &["push", "-q", "-u", "origin", "feature"]);
    git(
        &repo,
        &["commit", "-q", "--allow-empty", "-m", "local-only"],
    );
    assert_eq!(
        git_gates::unpushed_commits(&repo, Some("feature")),
        data["git_gates"]["pushed"]["unpushed_after_local_commit"].as_i64()
    );
}

#[test]
fn attachable_path_enforces_workspace_boundaries() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().canonicalize().unwrap();
    let cwd = root.join("task");
    std::fs::create_dir_all(cwd.join("out")).unwrap();
    std::fs::create_dir_all(cwd.join(".git")).unwrap();
    let ok = cwd.join("out/diagram.png");
    std::fs::write(&ok, b"\x89PNG\r\n\x1a\nfake").unwrap();
    std::fs::write(cwd.join(".env"), "SECRET=1").unwrap();
    std::fs::write(cwd.join("private.pem"), "key").unwrap();
    std::fs::write(cwd.join(".git/config"), "git").unwrap();
    std::fs::write(root.join("outside.txt"), "nope").unwrap();

    let resolve =
        |raw: &str| agent_output::resolve_attachable_path(raw, &cwd, None, None, 1024 * 1024);
    assert_eq!(resolve("out/diagram.png").0, Some(ok.clone()));
    assert_eq!(resolve(&format!("file://{}", ok.display())).0, Some(ok));
    for bad in [
        "../outside.txt",
        ".env",
        "private.pem",
        ".git/config",
        "missing.png",
    ] {
        let (path, err) = resolve(bad);
        assert!(path.is_none(), "should reject {bad}");
        assert!(err.is_some(), "should explain {bad}");
    }
    let formatted = agent_output::format_inbound_attachments(
        &[agent_output::InboundAttachment {
            id: "1234567890abcdef".into(),
            name: "diagram.png".into(),
            kind: "file".into(),
            url: "/api/kanban/attachment?id=1234567890abcdef".into(),
            mime_type: "image/png".into(),
            size_bytes: 2048,
            is_image: true,
            local_path: Some(cwd.join(".kanban-attachments/abcdef-diagram.png")),
        }],
        Some(&cwd),
        Some(&cwd),
        "## Card Attachments",
    );
    assert!(formatted.starts_with("## Card Attachments\n- `"));
    assert!(formatted.contains("diagram.png; image, 2 KB"));
}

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
        public_url: "http://localhost:8788".to_string(),
        trigger_label: "ai".to_string(),
        agent: "opencode".to_string(),
        max_attachment_bytes: 100 * 1024 * 1024,
        config_file: db.parent().unwrap().join("config.toml"),
        env_file: db.parent().unwrap().join("env"),
        pricing_url: "off".to_string(),
        pricing_cache_ttl: 21_600,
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

#[test]
fn runner_completion_done_gates_receipt_auto_access_and_one_run_cleanup() {
    use std::os::unix::fs::PermissionsExt;

    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("board.sqlite3");
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(SCHEMA).unwrap();
    conn.execute_batch(&format!(
        "INSERT INTO boards VALUES ('b1','incident',0,'{NOW}','{NOW}');
         INSERT INTO lists VALUES
           ('l1','b1','Doing','active',1,'{NOW}','{NOW}'),
           ('l2','b1','Need Action','active',2,'{NOW}','{NOW}'),
           ('l3','b1','Planning','active',3,'{NOW}','{NOW}'),
           ('l4','b1','Done','closed',4,'{NOW}','{NOW}');
         INSERT INTO cards VALUES ('c1','b1','l1','Complete card','','1','{NOW}','{NOW}');
         INSERT INTO labels VALUES
           ('lbl-ai','b1','ai','',1,'{NOW}','{NOW}'),
           ('lbl-deploy','b1','access:deploy','',2,'{NOW}','{NOW}');
         INSERT INTO card_labels VALUES
           ('c1','lbl-ai','{NOW}'),('c1','lbl-deploy','{NOW}');
         INSERT INTO board_meta VALUES ('schema_version','1');"
    ))
    .unwrap();
    drop(conn);

    let repo = dir.path().join("repo");
    std::fs::create_dir_all(&repo).unwrap();
    git(&repo, &["init", "-q", "-b", "main"]);
    git(&repo, &["commit", "-q", "--allow-empty", "-m", "base"]);
    git(&repo, &["checkout", "-q", "-b", "feature"]);
    git(&repo, &["commit", "-q", "--allow-empty", "-m", "change"]);
    // Seed the card's board-mode worktree checked out on `feature`.
    git(&repo, &["checkout", "-q", "main"]);
    let tasks_root = dir.path().join("tasks");
    std::fs::create_dir_all(&tasks_root).unwrap();
    let placeholder = belphegord::task_model::branch_placeholder("c1");
    let wt = tasks_root.join(format!("incident-task-c1-{placeholder}"));
    git(
        &repo,
        &["worktree", "add", "-q", wt.to_str().unwrap(), "feature"],
    );

    let tool_config = dir.path().join("config.toml");
    std::fs::write(
        &tool_config,
        "[tools.gh]\ncheck = \"true\"\nopens_pr = true\n[tools.deploy]\ncheck = \"false\"\none_run = true\n",
    )
    .unwrap();

    let approved = dir.path().join("state/runs/c1/seed/events.jsonl");
    std::fs::create_dir_all(approved.parent().unwrap()).unwrap();
    std::fs::write(
        &approved,
        "{\"run_id\":\"seed\",\"type\":\"run.started\",\"kind\":\"implement\"}\n",
    )
    .unwrap();

    let log_path = dir.path().join("prompts.log");
    let script = dir.path().join("fake-opencode");
    std::fs::write(
        &script,
        format!(
            "#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{}'\nprintf '%s\\n' '{{\"type\":\"text\",\"sessionID\":\"ses_complete\",\"part\":{{\"type\":\"text\",\"text\":\"Implemented.\\nVERIFICATION: [[\\\"cargo test\\\",\\\"ok\\\"]]\\n\\nSTATUS: DONE\"}}}}'\nexit 0\n",
            log_path.display()
        ),
    )
    .unwrap();
    std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();

    let mut config = test_config(&db);
    config.extra_repos = vec![("incident".to_string(), repo.clone())];
    config.config_file = tool_config;
    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            script.display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
        ("WEBHOOK_SECRET".to_string(), "test-secret".to_string()),
    ]);
    let runner = Runner::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    runner.enqueue_now("c1");

    let deadline = Instant::now() + Duration::from_secs(10);
    let mut latest = String::new();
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
            latest = text;
            if latest.contains("Access requested") {
                break;
            }
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(
        latest.contains("🔐 Access requested: `gh`"),
        "published: {latest}"
    );
    assert!(latest.contains("1 commit"), "published: {latest}");
    assert!(!latest.contains("commit(s) not pushed and no PR"));

    // Report payload: followups/pr_links/pr_sync/attachments/access fields.
    let report: Value = serde_json::from_str(
        &std::fs::read_to_string(dir.path().join("state/reports/c1_latest.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(report["status"], "NEEDS_INPUT");
    assert_eq!(report["requested_access"], json!(["gh"]));
    assert_eq!(
        report["access_reason"],
        "Push `feature` and open the PR for 1 commit."
    );
    assert!(report["attachments"].as_array().unwrap().is_empty());
    assert!(report["pr_sync"].get("last_checked_at").is_some());
    assert!(!report.as_object().unwrap().contains_key("access_errors"));

    // Verification receipt was captured and signed with WEBHOOK_SECRET.
    let receipt_root = dir.path().join("state/verification");
    let receipt = verification::load(&receipt_root, "c1", &repo, Some("test-secret"));
    assert!(
        receipt.is_some(),
        "receipt must be saved for a trustworthy DONE"
    );
    assert_eq!(receipt.unwrap().checks[0].0, "cargo test");

    // One-run label dropped even though its `check` now fails.
    let labels: Vec<String> = Connection::open(&db)
        .unwrap()
        .prepare("SELECT l.title FROM labels l JOIN card_labels cl ON cl.label_id=l.id WHERE cl.card_id='c1'")
        .unwrap()
        .query_map([], |r| r.get(0))
        .unwrap()
        .map(Result::unwrap)
        .collect();
    assert!(
        !labels.iter().any(|title| title == "access:deploy"),
        "{labels:?}"
    );

    // Second run: receipt is injected into the prompt before the recap.
    let log1 = std::fs::read_to_string(&log_path).unwrap();
    assert!(log1.contains("Reply contract recap:"));
    assert!(!log1.contains("Verification receipt"));
    runner.board().post_user_comment("c1", "run again").unwrap();
    runner.enqueue_now("c1");
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        let log = std::fs::read_to_string(&log_path).unwrap_or_default();
        if log.matches("Reply contract recap:").count() >= 2 {
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    let log2 = std::fs::read_to_string(&log_path).unwrap();
    assert!(log2.matches("Reply contract recap:").count() >= 2, "{log2}");
    let prompt_section = log2.split("Reply contract recap:").collect::<Vec<_>>();
    let before_second_recap = prompt_section[prompt_section.len() - 2];
    assert!(
        before_second_recap.contains("### Verification receipt (tree"),
        "prompt missing receipt: {before_second_recap}"
    );
    runner.shutdown();
}

#[test]
fn plan_title_directive_renames_card_only_after_plan_approval() {
    use std::os::unix::fs::PermissionsExt;

    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("board.sqlite3");
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(SCHEMA).unwrap();
    conn.execute_batch(&format!(
        "INSERT INTO boards VALUES ('b1','General',0,'{NOW}','{NOW}');
         INSERT INTO lists VALUES
           ('l1','b1','Need Action','active',1,'{NOW}','{NOW}'),
           ('l2','b1','Planning','active',2,'{NOW}','{NOW}'),
           ('l3','b1','Doing','active',3,'{NOW}','{NOW}'),
           ('l4','b1','Done','closed',4,'{NOW}','{NOW}');
         INSERT INTO cards VALUES ('c1','b1','l1','Old card title','','1','{NOW}','{NOW}');
         INSERT INTO labels VALUES ('lbl-ai','b1','ai','',1,'{NOW}','{NOW}');
         INSERT INTO card_labels VALUES ('c1','lbl-ai','{NOW}');"
    ))
    .unwrap();
    drop(conn);

    let log_path = dir.path().join("prompts.log");
    let count_path = dir.path().join("calls.txt");
    let script = dir.path().join("fake-opencode");
    std::fs::write(
        &script,
        format!(
            "#!/bin/sh\nif [ \"$1\" != \"run\" ]; then exit 1; fi\nprintf '%s\\n' \"$@\" >> '{}'\nn=$(cat '{}' 2>/dev/null || echo 0)\nn=$((n+1))\necho \"$n\" > '{}'\nif [ \"$n\" -eq 1 ]; then\n  printf '%s\\n' '{{\"type\":\"text\",\"sessionID\":\"ses_rename\",\"part\":{{\"type\":\"text\",\"text\":\"# Plan\\nTITLE: Add card rename after plan\\n\\nSTATUS: NEEDS_INPUT\"}}}}'\nelse\n  printf '%s\\n' '{{\"type\":\"text\",\"sessionID\":\"ses_rename\",\"part\":{{\"type\":\"text\",\"text\":\"Implemented.\\n\\nSTATUS: DONE\"}}}}'\nfi\nexit 0\n",
            log_path.display(),
            count_path.display(),
            count_path.display()
        ),
    )
    .unwrap();
    std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();

    let mut config = test_config(&db);
    config.config_file = dir.path().join("config.toml");
    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            script.display().to_string(),
        ),
        ("HOME".to_string(), dir.path().display().to_string()),
        ("WEBHOOK_SECRET".to_string(), "test-secret".to_string()),
    ]);
    let runner = Runner::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    runner.enqueue_now("c1");

    let latest_comment_body = || -> String {
        let conn = Connection::open(&db).unwrap();
        conn.query_row(
            "SELECT body_text FROM comments WHERE card_id='c1' AND author_kind='bot' \
             ORDER BY seq DESC LIMIT 1",
            [],
            |r| r.get::<_, String>(0),
        )
        .optional()
        .unwrap()
        .unwrap_or_default()
    };
    let report_latest = || -> Option<Value> {
        std::fs::read_to_string(dir.path().join("state/reports/c1_latest.json"))
            .ok()
            .and_then(|text| serde_json::from_str(&text).ok())
    };
    let card_title = || -> String {
        Connection::open(&db)
            .unwrap()
            .query_row("SELECT title FROM cards WHERE id='c1'", [], |r| r.get(0))
            .unwrap()
    };

    // Plan turn: proposal is stored and stripped, but the card title is untouched.
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let report = report_latest();
        let comment = latest_comment_body();
        if report.as_ref().is_some_and(|r| r["phase"] == "plan") && comment.contains("Plan") {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "plan run did not finish: {comment}"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
    let comment = latest_comment_body();
    assert!(!comment.contains("TITLE:"), "plan comment: {comment}");
    let report = report_latest().unwrap();
    assert_eq!(report["proposed_title"], "Add card rename after plan");
    assert_eq!(report["title"], "Old card title");
    assert_eq!(card_title(), "Old card title");

    // Approve the plan: the implementation turn applies the rename.
    runner.board().post_user_comment("c1", "do it").unwrap();
    runner.enqueue_now("c1");
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let report = report_latest();
        if report.as_ref().is_some_and(|r| r["phase"] == "implement")
            && card_title() == "Add card rename after plan"
        {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "implement run did not finish: title={} comment={}",
            card_title(),
            latest_comment_body()
        );
        std::thread::sleep(Duration::from_millis(50));
    }
    assert_eq!(card_title(), "Add card rename after plan");
    let report = report_latest().unwrap();
    assert_eq!(report["phase"], "implement");
    assert_eq!(report["title"], "Add card rename after plan");
    assert!(report.get("proposed_title").is_none(), "{report}");
    let comment = latest_comment_body();
    assert!(comment.contains("Implemented."), "comment: {comment}");
    assert!(
        comment.contains("🏷️ Card renamed to `Add card rename after plan`."),
        "comment: {comment}"
    );
    runner.shutdown();
}

#[test]
fn board_attachment_sync_and_upload_helpers() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("board.sqlite3");
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(SCHEMA).unwrap();
    conn.execute_batch(&format!(
        "INSERT INTO boards VALUES ('b1','General',0,'{NOW}','{NOW}');
         INSERT INTO lists VALUES ('l1','b1','Doing','active',1,'{NOW}','{NOW}');
         INSERT INTO cards VALUES ('c1','b1','l1','Attach card','','1','{NOW}','{NOW}');"
    ))
    .unwrap();
    let config = test_config(&db);
    let source = dir.path().join("source-pic.png");
    let bytes = b"\x89PNG\r\n\x1a\npayload";
    std::fs::write(&source, bytes).unwrap();
    conn.execute(
        "INSERT INTO attachments (id, card_id, name, kind, url, mime_type, size_bytes, storage_path, created_at) \
         VALUES ('1234567890abcdef','c1','pic.png','file','','image/png',?1,?2,?3)",
        rusqlite::params![bytes.len() as i64, source.to_string_lossy(), NOW],
    )
    .unwrap();
    drop(conn);

    let board = belphegord::board_ops::Board::new(&config);
    let dest = dir.path().join(".kanban-attachments");
    let synced = board
        .sync_attachments_in("c1", &dest, &config.attachments_dir, 1024 * 1024)
        .unwrap();
    assert_eq!(synced.len(), 1);
    assert_eq!(synced[0].name, "pic.png");
    assert!(synced[0].is_image);
    let local = synced[0].local_path.as_ref().unwrap();
    assert!(
        local
            .file_name()
            .unwrap()
            .to_string_lossy()
            .starts_with("abcdef-")
    );
    assert_eq!(std::fs::read(local).unwrap(), bytes);

    let outbound = dir.path().join("chart.png");
    std::fs::write(&outbound, bytes).unwrap();
    let (att, mime) = board
        .upload_attachment_file(
            "c1",
            &config.attachments_dir,
            &outbound,
            Some("Chart.png"),
            1024 * 1024,
        )
        .unwrap()
        .unwrap();
    assert_eq!(att.name, "Chart.png");
    assert!(att.is_image);
    assert_eq!(mime, "image/png");
    let count: i64 = Connection::open(&db)
        .unwrap()
        .query_row(
            "SELECT COUNT(*) FROM attachments WHERE card_id='c1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(count, 2);
    // Oversize upload is silently skipped (`upload_attachment` returns None).
    assert!(
        board
            .upload_attachment_file("c1", &config.attachments_dir, &outbound, None, 3,)
            .unwrap()
            .is_none()
    );
}
