//! Intake prompt/reply parity with `belphegor/intake.py`.

use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Mutex};

use rusqlite::Connection;

use belphegord::board_ops::{Comment, Task};
use belphegord::config::Config;
use belphegord::intake;
use belphegord::runtime::Runtime;

const SCHEMA: &str = "
CREATE TABLE boards (id TEXT PRIMARY KEY, name TEXT NOT NULL, position REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE lists (id TEXT PRIMARY KEY, board_id TEXT NOT NULL, name TEXT NOT NULL, type TEXT DEFAULT 'active', position REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE cards (id TEXT PRIMARY KEY, board_id TEXT NOT NULL, list_id TEXT NOT NULL, title TEXT NOT NULL, description TEXT DEFAULT '', position REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE labels (id TEXT PRIMARY KEY, board_id TEXT NOT NULL, title TEXT NOT NULL, color TEXT DEFAULT '', position REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE card_labels (card_id TEXT NOT NULL, label_id TEXT NOT NULL, created_at TEXT, PRIMARY KEY (card_id, label_id));
CREATE TABLE comments (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, card_id TEXT NOT NULL, body_text TEXT DEFAULT '', body_raw TEXT DEFAULT '', author_kind TEXT DEFAULT 'bot', author_username TEXT DEFAULT '', created_at TEXT, updated_at TEXT);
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
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(SCHEMA).unwrap();
        conn.execute_batch(
            "INSERT INTO boards VALUES ('b1','General',0,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z');
             INSERT INTO lists VALUES ('l1','b1','To-Do','active',1,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z');
             INSERT INTO cards VALUES ('c1','b1','l1','Card','',1,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z');",
        )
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
        (
            "BELPHEGOR_PROMPTS_FILE".to_string(),
            state.join("prompts.json").display().to_string(),
        ),
        ("WEBHOOK_SECRET".to_string(), "test-secret".to_string()),
        (
            "BELPHEGOR_PUBLIC_URL".to_string(),
            "http://example.test".to_string(),
        ),
        ("BELPHEGOR_TRIGGER_LABEL".to_string(), "ai".to_string()),
        ("BELPHEGOR_REQUIRE_INTAKE".to_string(), "1".to_string()),
        ("BELPHEGOR_NOTIFY".to_string(), "off".to_string()),
    ]);
    for (key, value) in extra {
        env.insert((*key).to_string(), (*value).to_string());
    }
    let config = Config::resolve(&env, &root.join("absent.toml"));
    Runtime::new(config, env, Arc::new(Mutex::new(HashMap::new())))
}

fn fake_repos(root: &Path) {
    for path in [
        root.join("repos/clerk"),
        root.join("repos/beta"),
        root.join("repos/suite/api"),
        root.join("repos/suite/web"),
    ] {
        std::fs::create_dir_all(path.join(".git")).unwrap();
    }
}

fn task(id: &str, title: &str, board: &str, labels: &[&str]) -> Task {
    Task {
        id: id.to_string(),
        title: title.to_string(),
        description: String::new(),
        board_id: "b1".to_string(),
        board_name: board.to_string(),
        list_id: "l1".to_string(),
        list_name: "To-Do".to_string(),
        done: false,
        labels: labels
            .iter()
            .map(|label| belphegord::board_ops::Label {
                id: format!("id-{label}"),
                title: (*label).to_string(),
                color: String::new(),
            })
            .collect(),
        session_id: None,
        comments: Vec::new(),
    }
}

#[test]
fn needs_intake_distinguishes_inferred_and_unknown_workspaces() {
    let dir = tempfile::tempdir().unwrap();
    fake_repos(dir.path());
    let rt = runtime_for(dir.path(), &[]);
    assert!(!intake::needs_intake(
        &rt,
        &task("c1", "T", "clerk", &["ai"])
    ));
    assert!(!intake::needs_intake(
        &rt,
        &task("c1", "T", "suite", &["ai"])
    ));
    assert!(intake::needs_intake(&rt, &task("c1", "T", "", &["ai"])));
    assert!(!intake::needs_intake(
        &rt,
        &task("c1", "T", "General", &["ai"])
    ));
    // Boardless tasks have no board mode; card mode labels never supply one.
    assert!(intake::needs_intake(
        &rt,
        &task("c1", "T", "", &["repo:clerk"])
    ));
    assert!(!intake::needs_intake(
        &rt,
        &task("c1", "T", "clerk", &["scratch"])
    ));
    assert!(!intake::needs_intake(
        &rt,
        &task("c1", "T", "General", &["worktree"])
    ));
    // Session or done cards never need intake.
    assert!(!intake::needs_intake(
        &rt,
        &task("c1", "T", "", &["ai", "session:ses_abc"])
    ));
    let mut done = task("c1", "T", "", &["ai"]);
    done.done = true;
    assert!(!intake::needs_intake(&rt, &done));

    let rt_off = runtime_for(dir.path(), &[("BELPHEGOR_REQUIRE_INTAKE", "0")]);
    assert!(!intake::needs_intake(
        &rt_off,
        &task("c1", "T", "", &["ai"])
    ));
}

#[test]
fn intake_comment_renders_hints_repo_list_override_and_setup_link() {
    let dir = tempfile::tempdir().unwrap();
    fake_repos(dir.path());
    let rt = runtime_for(dir.path(), &[]);
    let text = intake::intake_comment_text(&rt, &task("c1", "New", "clerk", &["ai"]));
    assert!(text.starts_with("### ⚙️ Configure this run\n\n"));
    assert!(text.contains("- **Board Target:** `clerk` → repo `clerk` (`worktree`)"));
    assert!(text.contains("available repos: `beta`, `clerk`"));
    assert!(text.contains("http://example.test/setup?t=c1&s="));

    let suite = intake::intake_comment_text(&rt, &task("c1", "New", "suite", &["ai"]));
    assert!(suite.contains("workdir `suite` (`api`, `web`, `worktree`)"));

    let unknown = intake::intake_comment_text(&rt, &task("c1", "New", "", &["ai"]));
    assert!(unknown.contains("available repos: `beta`, `clerk`"));
    assert!(!unknown.contains("Board Target"));

    belphegord::prompts::save_override(
        &rt.config.prompts_file,
        "intake.body",
        "CUSTOM INTAKE for {{agent}}: {{setup_link}}",
    )
    .unwrap();
    let custom = intake::intake_comment_text(&rt, &task("c1", "New", "", &["ai"]));
    assert!(custom.starts_with(
        "### ⚙️ Configure this run\n\nCUSTOM INTAKE for opencode: http://example.test/setup?"
    ));
}

#[test]
fn apply_intake_reply_parses_repo_tokens_and_attaches_only_repo_label() {
    let dir = tempfile::tempdir().unwrap();
    fake_repos(dir.path());
    let rt = runtime_for(dir.path(), &[]);
    let t = task("c1", "New", "", &["ai"]);

    // Entire line is a repo token -> consumed.
    let remaining = intake::apply_intake_reply(&rt, &t, &["`clerk`".to_string()]);
    assert!(remaining.is_empty());
    let loaded = rt.board.load_task("c1").unwrap();
    let titles: Vec<&str> = loaded.labels.iter().map(|l| l.title.as_str()).collect();
    assert!(titles.contains(&"repo:clerk"));
    assert!(!titles.contains(&"worktree"));
    assert!(!titles.contains(&"direct"));

    // Prose with a repo token keeps the text and still attaches the label.
    let fresh = rt.board.load_task("c1").unwrap();
    let remaining = intake::apply_intake_reply(&rt, &fresh, &["direct beta worktree".to_string()]);
    assert_eq!(remaining, vec!["direct beta worktree".to_string()]);
    let loaded = rt.board.load_task("c1").unwrap();
    let titles: Vec<&str> = loaded.labels.iter().map(|l| l.title.as_str()).collect();
    assert!(titles.contains(&"repo:beta"));
    assert!(!titles.contains(&"repo:clerk"));
    assert!(!titles.contains(&"worktree"));

    // Non-repo comments pass through untouched.
    let fresh = rt.board.load_task("c1").unwrap();
    let remaining = intake::apply_intake_reply(&rt, &fresh, &["please implement".to_string()]);
    assert_eq!(remaining, vec!["please implement".to_string()]);

    // `_guess_repo_from_text`: sorted, word-bounded, case-insensitive.
    let mut guess = task("c1", "Fix CLERK bug", "", &["ai"]);
    guess.description = "touches suite too".to_string();
    assert_eq!(
        intake::guess_repo_from_text_for(&rt, &guess).as_deref(),
        Some("clerk")
    );
    guess.title = "clerkish".to_string();
    guess.description.clear();
    assert_eq!(intake::guess_repo_from_text_for(&rt, &guess), None);
}

#[test]
fn should_post_intake_prompt_detects_existing_bot_prompt() {
    let dir = tempfile::tempdir().unwrap();
    fake_repos(dir.path());
    let rt = runtime_for(dir.path(), &[]);
    let t = task("c1", "T", "", &["ai"]);
    assert!(intake::should_post_intake_prompt(&rt, &t, &[]));
    let bot = Comment {
        id: "m1".to_string(),
        body_text: format!("### {}", intake::INTAKE_HEAD),
        is_bot: true,
    };
    assert!(!intake::should_post_intake_prompt(&rt, &t, &[bot]));
    let human = Comment {
        id: "m2".to_string(),
        body_text: format!("### {}", intake::INTAKE_HEAD),
        is_bot: false,
    };
    assert!(intake::should_post_intake_prompt(&rt, &t, &[human]));
}
