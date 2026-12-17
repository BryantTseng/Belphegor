//! Phase 4b audit parity tests: Python fixture replay (verdict, dossier, usage
//! cost block, provider extraction), request_audit service, and audit_task
//! board effects.

use std::collections::HashMap;
use std::path::Path;
use std::process::Command;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use rusqlite::Connection;
use serde_json::{Value, json};

use belphegord::audit::{self, AUDIT_REQUEST_LABEL, AUDITED_COLOR, AUDITED_LABEL, AuditProvider};
use belphegord::board_ops::{Board, Comment, Task};
use belphegord::config::Config;
use belphegord::preview_support::{RepoCtx, RepoEntry};
use belphegord::providers::claude::ClaudeAgent;
use belphegord::providers::common::{
    AgentError, ModelUsage, SubagentAudit, UsageSummary, format_usage_summary,
};
use belphegord::providers::opencode::OpenCodeAgent;
use belphegord::runtime::Runtime;

const NOW: &str = "2026-01-01T00:00:00Z";

fn fixture() -> Value {
    let text = std::fs::read_to_string(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/audit_parity.json"),
    )
    .unwrap();
    serde_json::from_str(&text).unwrap()
}

fn string_map(value: &Value) -> HashMap<String, String> {
    value
        .as_object()
        .unwrap()
        .iter()
        .map(|(k, v)| (k.clone(), v.as_str().unwrap().to_string()))
        .collect()
}

#[test]
fn verdict_fixture_matches_python_regex_and_flag_filter() {
    let fixture = fixture();
    for case in fixture["verdict_cases"].as_array().unwrap() {
        let input = case["input"].as_str().unwrap();
        let expected = &case["expected"];
        let (body, verdict, flags) = match audit::parse_verdict(input) {
            Some((body, verdict, flags)) => (body, verdict, flags),
            None => (
                format!("{input}\n\n_(auditor gave no verdict; treating as flagged)_"),
                "FLAGGED".to_string(),
                Vec::new(),
            ),
        };
        assert_eq!(body, expected["body"].as_str().unwrap(), "input={input:?}");
        assert_eq!(
            verdict,
            expected["verdict"].as_str().unwrap(),
            "input={input:?}"
        );
        let expected_flags: Vec<String> = expected["flags"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect();
        assert_eq!(flags, expected_flags, "input={input:?}");
    }
}

fn usage_from_json(value: &Value) -> UsageSummary {
    let parse_models = |key: &str| -> Vec<ModelUsage> {
        value[key]
            .as_array()
            .unwrap()
            .iter()
            .map(|m| ModelUsage {
                model: m["model"].as_str().unwrap().to_string(),
                input_tokens: m["input_tokens"].as_i64().unwrap(),
                output_tokens: m["output_tokens"].as_i64().unwrap(),
                cache_read_tokens: m["cache_read_tokens"].as_i64().unwrap(),
                cache_write_tokens: m["cache_write_tokens"].as_i64().unwrap(),
                reported_cost_usd: m["reported_cost_usd"].as_f64(),
            })
            .collect()
    };
    UsageSummary {
        models: parse_models("models"),
        subagent_models: parse_models("subagent_models"),
        reported_cost_usd: value["reported_cost_usd"].as_f64(),
        estimated_cost_usd: value["estimated_cost_usd"].as_f64(),
        cost_note: value["cost_note"].as_str().unwrap().to_string(),
    }
}

#[test]
fn usage_summary_fixture_matches_python_formatting() {
    let fixture = fixture();
    for case in fixture["usage_cases"].as_array().unwrap() {
        let env = string_map(&case["env"]);
        let summary = usage_from_json(&case["summary"]);
        let actual = format_usage_summary(&summary, &env);
        assert_eq!(
            actual,
            case["expected"].as_str().unwrap(),
            "case={}",
            case["name"]
        );
    }
}

fn git_env(name: &str, email: &str, date: &str) -> HashMap<String, String> {
    HashMap::from([
        ("GIT_AUTHOR_NAME".to_string(), name.to_string()),
        ("GIT_AUTHOR_EMAIL".to_string(), email.to_string()),
        ("GIT_COMMITTER_NAME".to_string(), name.to_string()),
        ("GIT_COMMITTER_EMAIL".to_string(), email.to_string()),
        ("GIT_AUTHOR_DATE".to_string(), date.to_string()),
        ("GIT_COMMITTER_DATE".to_string(), date.to_string()),
    ])
}

fn run_git(cwd: &Path, env: &HashMap<String, String>, args: &[&str]) {
    let status = Command::new("git")
        .arg("-c")
        .arg("commit.gpgsign=false")
        .args(args)
        .current_dir(cwd)
        .envs(env)
        .status()
        .unwrap();
    assert!(status.success(), "git {args:?} failed in {}", cwd.display());
}

fn write_files(root: &Path, files: &Value) {
    for pair in files.as_array().unwrap() {
        let rel = pair[0].as_str().unwrap();
        let text = pair[1].as_str().unwrap();
        let path = root.join(rel);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, text).unwrap();
    }
}

fn make_repo(root: &Path, branch: &str, spec: &Value) {
    std::fs::create_dir_all(root).unwrap();
    let env = git_env(
        spec["author_name"].as_str().unwrap(),
        spec["author_email"].as_str().unwrap(),
        spec["date"].as_str().unwrap(),
    );
    run_git(root, &env, &["init", "-q", "-b", "main"]);
    write_files(root, &spec["initial_files"]);
    run_git(root, &env, &["add", "-A"]);
    run_git(
        root,
        &env,
        &[
            "commit",
            "-q",
            "-m",
            spec["initial_message"].as_str().unwrap(),
        ],
    );
    if branch != "main" {
        run_git(root, &env, &["checkout", "-q", "-b", branch]);
    }
    write_files(root, &spec["second_files"]);
    run_git(root, &env, &["add", "-A"]);
    run_git(
        root,
        &env,
        &[
            "commit",
            "-q",
            "-m",
            spec["second_message"].as_str().unwrap(),
        ],
    );
    write_files(root, &spec["uncommitted_files"]);
}

struct DossierProvider {
    calls: Vec<String>,
    subagents: Vec<SubagentAudit>,
}

impl AuditProvider for DossierProvider {
    fn run_audit(
        &self,
        _task_id: &str,
        _auditor_prompt: &str,
        _dossier: &str,
        _cwd: &Path,
        _timeout: Duration,
        _procs: Option<Arc<belphegord::process::ProcRegistry>>,
    ) -> Result<String, AgentError> {
        Ok(String::new())
    }

    fn extract_tool_calls(&self, _session_id: &str, _log_dir: &Path) -> Vec<String> {
        self.calls.clone()
    }

    fn extract_subagent_audits(
        &self,
        _session_id: &str,
        _log_dir: &Path,
        _task_id: Option<&str>,
    ) -> Vec<SubagentAudit> {
        self.subagents.clone()
    }

    fn extract_usage_summary(
        &self,
        _session_id: &str,
        _log_dir: &Path,
        _task_id: Option<&str>,
    ) -> UsageSummary {
        UsageSummary::default()
    }
}

fn config_for(root: &Path) -> Config {
    let env = HashMap::from([
        (
            "BELPHEGOR_BOARD_DB".to_string(),
            root.join("board.sqlite3").display().to_string(),
        ),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            root.join("state").display().to_string(),
        ),
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            root.join("tasks").display().to_string(),
        ),
        (
            "BELPHEGOR_REPOS_ROOT".to_string(),
            root.join("repos").display().to_string(),
        ),
        ("BELPHEGOR_NOTIFY".to_string(), "off".to_string()),
    ]);
    Config::resolve(&env, &root.join("absent.toml"))
}

fn seed_comments(db: &Path, comments: &Value) {
    let conn = Connection::open(db).unwrap();
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS comments (seq INTEGER PRIMARY KEY AUTOINCREMENT, \
         card_id TEXT, body_text TEXT, author_username TEXT, created_at TEXT);",
    )
    .unwrap();
    for (index, comment) in comments.as_array().unwrap().iter().enumerate() {
        conn.execute(
            "INSERT INTO comments(card_id, body_text, author_username, created_at) \
             VALUES ('card-1', ?1, ?2, ?3)",
            rusqlite::params![
                comment["body"].as_str().unwrap(),
                comment["author"].as_str().unwrap(),
                format!("2026-01-01T00:00:{index:02}Z")
            ],
        )
        .unwrap();
    }
}

#[test]
fn dossier_fixture_matches_python_for_all_workspace_modes() {
    let fixture = fixture();
    let dossier = &fixture["dossier_cases"];
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let repo_spec = &dossier["repo_fixture"];
    make_repo(&root.join("scratch"), "main", repo_spec);
    make_repo(&root.join("single"), "wip-demo", repo_spec);
    make_repo(&root.join("multi/alpha"), "wip-shared", repo_spec);
    make_repo(&root.join("multi/beta"), "wip-shared", repo_spec);
    seed_comments(&root.join("board.sqlite3"), &dossier["comments"]);

    let config = config_for(root);
    let rt = Runtime::new(config, HashMap::new(), Arc::new(Mutex::new(HashMap::new())));
    let task = Task {
        id: dossier["task"]["id"].as_str().unwrap().to_string(),
        title: dossier["task"]["title"].as_str().unwrap().to_string(),
        description: dossier["task"]["description"].as_str().unwrap().to_string(),
        board_id: "b1".to_string(),
        board_name: "General".to_string(),
        list_id: "l1".to_string(),
        list_name: "To-Do".to_string(),
        done: false,
        labels: Vec::new(),
        session_id: None,
        comments: Vec::new(),
    };
    let provider = DossierProvider {
        calls: dossier["tool_calls"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect(),
        subagents: dossier["subagent_audits"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| SubagentAudit {
                id: s["id"].as_str().unwrap().to_string(),
                name: s["name"].as_str().unwrap().to_string(),
                prompt: s["prompt"].as_str().unwrap().to_string(),
                tool_calls: s["tool_calls"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|v| v.as_str().unwrap().to_string())
                    .collect(),
                final_report: s["final_report"].as_str().unwrap().to_string(),
            })
            .collect(),
    };
    let usage_md = dossier["usage_md"].as_str().unwrap();
    let root_text = root.display().to_string();
    let mask = |text: String| text.replace(&root_text, "<root>");

    let scenarios = &dossier["scenarios"];
    let scratch_cwd = root.join(scenarios["scratch"]["cwd_rel"].as_str().unwrap());
    let scratch = audit::build_dossier_with_provider(
        &rt,
        &provider,
        &task,
        "sess-x",
        &scratch_cwd,
        None,
        usage_md,
    );
    assert_eq!(
        mask(scratch),
        scenarios["scratch"]["expected"].as_str().unwrap()
    );

    let single_cwd = root.join(scenarios["single"]["cwd_rel"].as_str().unwrap());
    let single_ctx = RepoCtx {
        name: "demo".to_string(),
        branch: "wip-demo".to_string(),
        base_ref: "main".to_string(),
        mode: "worktree".to_string(),
        multi_repo: false,
        repos: Vec::new(),
    };
    let single = audit::build_dossier_with_provider(
        &rt,
        &provider,
        &task,
        "sess-x",
        &single_cwd,
        Some(&single_ctx),
        usage_md,
    );
    assert_eq!(
        mask(single),
        scenarios["single"]["expected"].as_str().unwrap()
    );

    let multi_cwd = root.join(scenarios["multi"]["cwd_rel"].as_str().unwrap());
    let multi_ctx = RepoCtx {
        name: "multi".to_string(),
        branch: "wip-shared".to_string(),
        base_ref: "main".to_string(),
        mode: "worktree".to_string(),
        multi_repo: true,
        repos: vec![
            RepoEntry {
                name: "alpha".to_string(),
                branch: "wip-shared".to_string(),
                base_ref: "main".to_string(),
            },
            RepoEntry {
                name: "beta".to_string(),
                branch: "wip-shared".to_string(),
                base_ref: "main".to_string(),
            },
        ],
    };
    let multi = audit::build_dossier_with_provider(
        &rt,
        &provider,
        &task,
        "sess-x",
        &multi_cwd,
        Some(&multi_ctx),
        usage_md,
    );
    assert_eq!(
        mask(multi),
        scenarios["multi"]["expected"].as_str().unwrap()
    );
}

fn write_jsonl(path: &Path, events: &Value) {
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    let mut body = String::new();
    for event in events.as_array().unwrap() {
        body.push_str(&serde_json::to_string(event).unwrap());
        body.push('\n');
    }
    std::fs::write(path, body).unwrap();
}

fn summary_json(summary: &UsageSummary) -> Value {
    let model_json = |usage: &ModelUsage| {
        json!({
            "model": usage.model,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cache_read_tokens": usage.cache_read_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
            "reported_cost_usd": usage.reported_cost_usd,
        })
    };
    json!({
        "models": summary.models.iter().map(model_json).collect::<Vec<_>>(),
        "subagent_models": summary.subagent_models.iter().map(model_json).collect::<Vec<_>>(),
        "reported_cost_usd": summary.reported_cost_usd,
        "estimated_cost_usd": summary.estimated_cost_usd,
        "cost_note": summary.cost_note,
    })
}

fn audits_json(audits: &[SubagentAudit]) -> Value {
    Value::Array(
        audits
            .iter()
            .map(|a| {
                json!({
                    "id": a.id,
                    "name": a.name,
                    "prompt": a.prompt,
                    "tool_calls": a.tool_calls,
                    "final_report": a.final_report,
                })
            })
            .collect(),
    )
}

#[test]
fn provider_extraction_fixture_matches_python() {
    let fixture = fixture();
    let providers = &fixture["provider_cases"];
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();

    let claude_case = &providers["claude"];
    let log_dir = root.join("logs");
    write_jsonl(
        &log_dir.join(claude_case["log_file"].as_str().unwrap()),
        &claude_case["events"],
    );
    let state_root = root.join("state");
    for (rel, events) in claude_case["child_files"].as_object().unwrap() {
        write_jsonl(&state_root.join(rel), events);
    }
    let mut claude = ClaudeAgent::new("claude", HashMap::new());
    claude.state_root = state_root;
    claude.base_env = HashMap::from([
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            root.join("no-state").display().to_string(),
        ),
        ("BELPHEGOR_PRICING_URL".to_string(), "off".to_string()),
    ]);
    let session = claude_case["session_id"].as_str().unwrap();
    let calls = claude.extract_tool_calls(session, &log_dir);
    assert_eq!(json!(calls), claude_case["tool_calls"], "claude tool calls");
    let audits = claude.extract_subagent_audits(session, &log_dir, Some("42"));
    assert_eq!(
        audits_json(&audits),
        claude_case["subagent_audits"],
        "claude subagent audits"
    );
    let usage = claude.extract_usage_summary(session, &log_dir, Some("42"));
    assert_eq!(
        summary_json(&usage),
        claude_case["usage_summary"],
        "claude usage summary"
    );

    let opencode_case = &providers["opencode"];
    let log_dir = root.join("opencode-logs");
    write_jsonl(
        &log_dir.join(opencode_case["log_file"].as_str().unwrap()),
        &opencode_case["events"],
    );
    let mut opencode = OpenCodeAgent::new("opencode", HashMap::new());
    opencode.model = Some("openrouter/anthropic/claude-sonnet-4.6".to_string());
    let session = opencode_case["session_id"].as_str().unwrap();
    assert_eq!(
        json!(opencode.extract_tool_calls(session, &log_dir)),
        opencode_case["tool_calls"],
        "opencode tool calls"
    );
    assert_eq!(
        audits_json(&opencode.extract_subagent_audits(session, &log_dir, None)),
        opencode_case["subagent_audits"],
        "opencode subagent audits"
    );
    assert_eq!(
        summary_json(&opencode.extract_usage_summary(session, &log_dir, None)),
        opencode_case["usage_summary"],
        "opencode usage summary"
    );
}

const AUDIT_SCHEMA: &str = r#"
CREATE TABLE boards (id TEXT PRIMARY KEY, name TEXT NOT NULL, position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE lists (id TEXT PRIMARY KEY, board_id TEXT NOT NULL,
    name TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'active', position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE cards (id TEXT PRIMARY KEY, board_id TEXT NOT NULL,
    list_id TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    position REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE labels (id TEXT PRIMARY KEY, board_id TEXT NOT NULL, title TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '', position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE card_labels (card_id TEXT NOT NULL, label_id TEXT NOT NULL,
    created_at TEXT NOT NULL, PRIMARY KEY (card_id, label_id));
CREATE TABLE comments (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
    card_id TEXT NOT NULL, body_text TEXT NOT NULL DEFAULT '', body_raw TEXT NOT NULL DEFAULT '',
    author_kind TEXT NOT NULL DEFAULT 'bot', author_username TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
"#;

fn seed_audit_board(root: &Path) {
    let db = root.join("board.sqlite3");
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(AUDIT_SCHEMA).unwrap();
    conn.execute_batch(&format!(
        r#"
INSERT INTO boards VALUES ('b1', 'General', 0, '{NOW}', '{NOW}');
INSERT INTO lists VALUES
    ('l1', 'b1', 'To-Do', 'active', 1, '{NOW}', '{NOW}'),
    ('l2', 'b1', 'Need Action', 'active', 2, '{NOW}', '{NOW}');
INSERT INTO cards VALUES ('c1', 'b1', 'l1', 'Audit me', 'Card description', 1, '{NOW}', '{NOW}');
INSERT INTO labels VALUES
    ('lb1', 'b1', 'audit-request', 'ff9800', 1, '{NOW}', '{NOW}'),
    ('lb2', 'b1', 'audit:secrets', 'e53935', 2, '{NOW}', '{NOW}'),
    ('lb3', 'b1', 'keep', '', 3, '{NOW}', '{NOW}');
INSERT INTO card_labels VALUES
    ('c1', 'lb1', '{NOW}'), ('c1', 'lb2', '{NOW}'), ('c1', 'lb3', '{NOW}');
INSERT INTO comments(id, card_id, body_text, body_raw, author_kind, author_username, created_at, updated_at)
    VALUES ('ph1', 'c1', '⏳ audit', '⏳ audit', 'bot', 'belphegor', '{NOW}', '{NOW}');
"#
    ))
    .unwrap();
}

fn label_titles(board: &Board, card_id: &str) -> Vec<(String, String)> {
    board
        .load_task(card_id)
        .unwrap()
        .labels
        .into_iter()
        .map(|l| (l.title, l.color))
        .collect()
}

#[test]
fn request_audit_service_is_idempotent_and_does_not_move() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    seed_audit_board(root);
    let board = Board::new(&config_for(root));
    for bad in ["", "../x", "a/b", &"x".repeat(129)] {
        let mut enqueued = Vec::new();
        assert_eq!(
            audit::request_audit_with(&board, bad, |id| enqueued.push(id.to_string())),
            Err(audit::AuditRequestError::InvalidCardId)
        );
        assert!(enqueued.is_empty());
    }
    let unknown = audit::request_audit_with(&board, "999", |_| {}).unwrap_err();
    assert_eq!(
        unknown,
        audit::AuditRequestError::Board("card 999 not found".to_string())
    );
    assert_eq!(unknown.status_code(), 400);
    assert_eq!(
        audit::AuditRequestError::Board("database is locked".to_string()).status_code(),
        500
    );
    let mut enqueued = Vec::new();
    let result =
        audit::request_audit_with(&board, " c1 ", |id| enqueued.push(id.to_string())).unwrap();
    assert_eq!(result.card_id, "c1");
    assert!(result.queued);
    assert_eq!(enqueued, vec!["c1"]);
    let task = board.load_task("c1").unwrap();
    assert_eq!(task.list_id, "l1");
    let labels = label_titles(&board, "c1");
    assert!(labels.contains(&("audit-request".to_string(), "ff9800".to_string())));
    let count: i64 = Connection::open(&board.db_path)
        .unwrap()
        .query_row(
            "SELECT COUNT(*) FROM card_labels cl JOIN labels l ON l.id = cl.label_id \
             WHERE cl.card_id = 'c1' AND l.title = 'audit-request'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(count, 1);
    // Duplicate request stays idempotent and enqueues again.
    audit::request_audit_with(&board, "c1", |id| enqueued.push(id.to_string())).unwrap();
    assert_eq!(enqueued, vec!["c1", "c1"]);
}

struct FakeAudit {
    result: Result<String, AgentError>,
    usage: UsageSummary,
    prompts: Mutex<Vec<(String, String)>>,
}

impl AuditProvider for FakeAudit {
    fn run_audit(
        &self,
        _task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        _cwd: &Path,
        _timeout: Duration,
        _procs: Option<Arc<belphegord::process::ProcRegistry>>,
    ) -> Result<String, AgentError> {
        self.prompts
            .lock()
            .unwrap()
            .push((auditor_prompt.to_string(), dossier.to_string()));
        self.result.clone()
    }

    fn extract_tool_calls(&self, _session_id: &str, _log_dir: &Path) -> Vec<String> {
        Vec::new()
    }

    fn extract_subagent_audits(
        &self,
        _session_id: &str,
        _log_dir: &Path,
        _task_id: Option<&str>,
    ) -> Vec<SubagentAudit> {
        Vec::new()
    }

    fn extract_usage_summary(
        &self,
        _session_id: &str,
        _log_dir: &Path,
        _task_id: Option<&str>,
    ) -> UsageSummary {
        self.usage.clone()
    }
}

fn audit_usage() -> UsageSummary {
    UsageSummary {
        models: vec![
            ModelUsage {
                model: "claude-sonnet-4-6".to_string(),
                input_tokens: 1000,
                output_tokens: 200,
                reported_cost_usd: Some(0.04),
                ..ModelUsage::default()
            },
            ModelUsage {
                model: "agy".to_string(),
                ..ModelUsage::default()
            },
            ModelUsage {
                model: "claude".to_string(),
                ..ModelUsage::default()
            },
            ModelUsage {
                model: "opencode".to_string(),
                ..ModelUsage::default()
            },
        ],
        reported_cost_usd: Some(0.04),
        cost_note: "(reported by Claude Code)".to_string(),
        ..UsageSummary::default()
    }
}

fn run_audit_task(
    root: &Path,
    result: Result<String, AgentError>,
    forced: bool,
) -> (Arc<Runtime>, FakeAudit, Board) {
    let config = config_for(root);
    let env = HashMap::from([("BELPHEGOR_NOTIFY".to_string(), "off".to_string())]);
    let rt = Runtime::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    if forced {
        rt.set_force(true);
    }
    let provider = FakeAudit {
        result,
        usage: audit_usage(),
        prompts: Mutex::new(Vec::new()),
    };
    let task = rt.board.load_task("c1").unwrap();
    let placeholder = Comment {
        id: "ph1".to_string(),
        body_text: "⏳ audit".to_string(),
        is_bot: true,
    };
    let cwd = root.join("cwd");
    std::fs::create_dir_all(&cwd).unwrap();
    let env_git = git_env("Fixture", "fixture@example.test", NOW);
    run_git(&cwd, &env_git, &["init", "-q", "-b", "main"]);
    run_git(
        &cwd,
        &env_git,
        &["commit", "-q", "--allow-empty", "-m", "init"],
    );
    audit::audit_task_with_provider(&rt, &provider, &task, "sess-1", &cwd, &placeholder, None);
    let board = rt.board.clone();
    (rt, provider, board)
}

#[test]
fn audit_task_clean_publishes_consumes_request_adds_labels_and_moves() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    seed_audit_board(root);
    let (rt, provider, board) = run_audit_task(
        root,
        Ok("Audit body\n\nVERDICT: OK\nFLAGS: ".to_string()),
        false,
    );
    let prompts = provider.prompts.lock().unwrap();
    assert_eq!(prompts.len(), 1);
    assert!(
        prompts[0]
            .0
            .contains("dangerous, out-of-scope, secrets, incomplete")
    );
    assert!(prompts[0].1.contains("Card description"));
    drop(prompts);

    let comments = rt.board.get_comments("c1").unwrap();
    let published = &comments[0].body_text;
    assert!(
        published.starts_with("### 🔍 Audit: ✅ OK\n\nAudit body"),
        "{published}"
    );
    assert!(published.contains("💰 **Estimated Cost:**"));
    let labels = label_titles(&board, "c1");
    assert!(!labels.iter().any(|(title, _)| title == AUDIT_REQUEST_LABEL));
    assert!(!labels.iter().any(|(title, _)| title == "audit:secrets"));
    assert!(
        labels
            .iter()
            .any(|(title, color)| title == AUDITED_LABEL && color == AUDITED_COLOR)
    );
    assert!(labels.iter().any(|(title, _)| title == "keep"));
    assert!(
        !labels.iter().any(|(title, _)| title.starts_with("model:")),
        "{labels:?}"
    );
    assert_eq!(board.load_task("c1").unwrap().list_id, "l2");
}

#[test]
fn audit_task_flagged_and_invalid_and_failure_bodies() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    seed_audit_board(root);
    let (rt, _provider, board) = run_audit_task(
        root,
        Ok("Flagged body\n\nVERDICT: FLAGGED\nFLAGS: secrets, nope".to_string()),
        false,
    );
    let published = &rt.board.get_comments("c1").unwrap()[0].body_text;
    assert!(published.starts_with("### 🔍 Audit: ⚠️ Flagged (secrets)\n\nFlagged body"));
    let labels = label_titles(&board, "c1");
    assert!(
        labels
            .iter()
            .any(|(title, color)| title == "audit:secrets" && color == "e53935")
    );
    assert!(!labels.iter().any(|(title, _)| title == "audit:nope"));

    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    seed_audit_board(root);
    let (rt, _provider, _board) = run_audit_task(root, Ok("No verdict".to_string()), false);
    let published = &rt.board.get_comments("c1").unwrap()[0].body_text;
    assert!(published.starts_with("### 🔍 Audit: ⚠️ Flagged (see below)\n\nNo verdict"));
    assert!(published.contains("_(auditor gave no verdict; treating as flagged)_"));

    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    seed_audit_board(root);
    let (rt, _provider, board) =
        run_audit_task(root, Err(AgentError::Other("boom".to_string())), false);
    let published = &rt.board.get_comments("c1").unwrap()[0].body_text;
    assert!(
        published.starts_with("### 🔍 Audit: ⚠️ Flagged (see below)\n\n⚠️ Audit failed: `boom`"),
        "{published}"
    );
    assert!(!published.contains("auditor gave no verdict"));
    assert!(
        label_titles(&board, "c1")
            .iter()
            .any(|(title, _)| title == AUDITED_LABEL)
    );
}

#[test]
fn audit_task_forced_stop_keeps_request_label_and_skips_other_effects() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    seed_audit_board(root);
    let (rt, _provider, board) = run_audit_task(
        root,
        Ok("Audit body\n\nVERDICT: OK\nFLAGS: ".to_string()),
        true,
    );
    let published = &rt.board.get_comments("c1").unwrap()[0].body_text;
    assert!(published.contains("Audit interrupted (bridge stopped)"));
    let labels = label_titles(&board, "c1");
    assert!(labels.iter().any(|(title, _)| title == AUDIT_REQUEST_LABEL));
    assert!(!labels.iter().any(|(title, _)| title == AUDITED_LABEL));
    assert_eq!(board.load_task("c1").unwrap().list_id, "l1");
}

#[test]
fn audit_parser_helpers_and_dossier_truncation_limits() {
    assert!(audit::parse_verdict("Audit\nVERDICT: OK\nFLAGS: ").is_some());
    let (body, verdict, flags) =
        audit::parse_verdict("Flag\nVERDICT: FLAGGED\nFLAGS: dangerous,bogus").unwrap();
    assert_eq!(body, "Flag");
    assert_eq!(verdict, "FLAGGED");
    assert_eq!(flags, vec!["dangerous".to_string()]);
    assert!(audit::parse_verdict("no verdict").is_none());

    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    seed_audit_board(root);
    let config = config_for(root);
    let rt = Runtime::new(config, HashMap::new(), Arc::new(Mutex::new(HashMap::new())));
    let task = rt.board.load_task("c1").unwrap();
    let provider = DossierProvider {
        calls: Vec::new(),
        subagents: Vec::new(),
    };
    let cwd = root.join("scratch");
    std::fs::create_dir_all(&cwd).unwrap();
    let env_git = git_env("Fixture", "fixture@example.test", NOW);
    run_git(&cwd, &env_git, &["init", "-q", "-b", "main"]);
    run_git(
        &cwd,
        &env_git,
        &["commit", "-q", "--allow-empty", "-m", "init"],
    );
    let huge = "x".repeat(audit::DIFF_LIMIT + 1000);
    std::fs::write(cwd.join("big.txt"), huge).unwrap();
    run_git(&cwd, &env_git, &["add", "-A"]);
    run_git(&cwd, &env_git, &["commit", "-q", "-m", "big"]);
    let dossier = audit::build_dossier_with_provider(&rt, &provider, &task, "sess", &cwd, None, "");
    assert!(dossier.contains("\n(diff truncated)\n```"));
    assert!(dossier.chars().count() <= audit::DOSSIER_LIMIT + 30);
}

#[test]
fn live_provider_model_snapshot_switches_next_audit_and_keeps_inflight_old() {
    use std::os::unix::fs::PermissionsExt;

    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    seed_audit_board(root);
    let config = config_for(root);
    let db = config.db_path.clone();
    let cwd = root.join("cwd");
    std::fs::create_dir_all(&cwd).unwrap();
    let env_git = git_env("Fixture", "fixture@example.test", NOW);
    run_git(&cwd, &env_git, &["init", "-q", "-b", "main"]);
    run_git(
        &cwd,
        &env_git,
        &["commit", "-q", "--allow-empty", "-m", "init"],
    );

    let log = root.join("audit-launch.log");
    let started = root.join("audit-started");
    let release = root.join("audit-release");
    let opencode = root.join("fake-opencode-audit");
    std::fs::write(
        &opencode,
        format!(
            r#"#!/bin/sh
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
printf '%s\n' '{{"type":"text","sessionID":"ses_audit","part":{{"type":"text","text":"Audit body\n\nVERDICT: OK\nFLAGS: "}}}}'
exit 0
"#,
            log.display(),
            started.display(),
            started.display(),
            release.display()
        ),
    )
    .unwrap();
    std::fs::set_permissions(&opencode, std::fs::Permissions::from_mode(0o755)).unwrap();
    let claude = root.join("fake-claude-audit");
    std::fs::write(
        &claude,
        format!(
            r#"#!/bin/sh
model=
prev=
for arg in "$@"; do
  if [ "$prev" = "--model" ]; then model="$arg"; fi
  prev="$arg"
done
printf 'claude:%s\n' "$model" >> '{}'
printf '%s\n' '{{"type":"result","subtype":"success","is_error":false,"result":"Audit body\n\nVERDICT: OK\nFLAGS: "}}'
exit 0
"#,
            log.display()
        ),
    )
    .unwrap();
    std::fs::set_permissions(&claude, std::fs::Permissions::from_mode(0o755)).unwrap();

    let env = HashMap::from([
        (
            "BELPHEGOR_OPENCODE_BIN".to_string(),
            opencode.display().to_string(),
        ),
        (
            "BELPHEGOR_OPENCODE_MODEL".to_string(),
            "old/model".to_string(),
        ),
        ("CLAUDE_BIN".to_string(), claude.display().to_string()),
        ("BELPHEGOR_NOTIFY".to_string(), "off".to_string()),
        ("HOME".to_string(), root.display().to_string()),
    ]);
    let rt = Runtime::new(config, env, Arc::new(Mutex::new(HashMap::new())));
    let task = rt.board.load_task("c1").unwrap();
    let placeholder = Comment {
        id: "ph1".to_string(),
        body_text: "⏳ audit".to_string(),
        is_bot: true,
    };

    let worker = Arc::clone(&rt);
    let task_clone = task.clone();
    let cwd_clone = cwd.clone();
    let placeholder_clone = placeholder.clone();
    let handle = std::thread::spawn(move || {
        audit::audit_task(
            &worker,
            &task_clone,
            "ses_audit",
            &cwd_clone,
            &placeholder_clone,
            None,
        );
    });
    let deadline = std::time::Instant::now() + Duration::from_secs(10);
    while !started.exists() {
        assert!(
            std::time::Instant::now() < deadline,
            "first fake auditor never started"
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
    rt.refresh_live_settings();
    assert_eq!(rt.live_snapshot().agent, "claude");
    assert_eq!(
        rt.live_snapshot()
            .env
            .get("BELPHEGOR_CLAUDE_MODEL")
            .map(String::as_str),
        Some("new-claude")
    );

    std::fs::write(&release, "go").unwrap();
    handle.join().unwrap();
    let launches = std::fs::read_to_string(&log).unwrap();
    assert_eq!(
        launches.lines().collect::<Vec<_>>(),
        vec!["opencode:old/model"]
    );

    let ph2_id = rt.board.post_comment("c1", "⏳ audit").unwrap();
    let placeholder2 = Comment {
        id: ph2_id,
        body_text: "⏳ audit".to_string(),
        is_bot: true,
    };
    audit::audit_task(&rt, &task, "ses_audit", &cwd, &placeholder2, None);
    let launches = std::fs::read_to_string(&log).unwrap();
    assert_eq!(
        launches.lines().collect::<Vec<_>>(),
        vec!["opencode:old/model", "claude:new-claude"]
    );
}
