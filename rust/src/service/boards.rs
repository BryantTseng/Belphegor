//! Maintenance routes: `POST /api/boards`, `POST /api/service` and the
//! helpers behind them.
//!
//! Mirrors `belphegor/web/server.py:903-926`, `overview.create_board_workspace`
//! (`overview.py:122-178`) and `runtime.request_service_action`
//! (`runtime.py:123-133`). Both handlers return `(status, ordered JSON body)`
//! so the integrator only has to parse the request body and wrap the response.
//! `handle_service_with_runtime` records the shutdown reason and drain flag;
//! `handle_service` remains the pure message-only variant.

use std::io::Read;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{Map, Value};

use crate::repository::db::{self, DbError, py_repr_str, py_strip};

/// `overview.STANDARD_COLUMNS` (`overview.py:15-23`).
pub const STANDARD_COLUMNS: [&str; 7] = [
    "Backlog",
    "To-Do",
    "Queue",
    "Need Action",
    "Planning",
    "Doing",
    "Done",
];

pub const RESTART_MESSAGE: &str = "Restarting Belphegor after active runs finish...";
pub const STOP_MESSAGE: &str = "Stopping Belphegor after active runs finish...";

/// One failed route call: the HTTP status Python answers plus the `error` text.
#[derive(Debug, Clone)]
pub struct RouteError {
    pub status: u16,
    pub message: String,
}

impl RouteError {
    pub fn bad_request(message: impl Into<String>) -> Self {
        Self {
            status: 400,
            message: message.into(),
        }
    }

    pub fn internal(message: impl Into<String>) -> Self {
        Self {
            status: 500,
            message: message.into(),
        }
    }
}

fn error_body(message: &str) -> Value {
    let mut body = Map::new();
    body.insert("error".to_string(), Value::String(message.to_string()));
    Value::Object(body)
}

fn py_type_name(value: &Value) -> &'static str {
    match value {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Number(number) => {
            if number.is_i64() || number.is_u64() {
                "int"
            } else {
                "float"
            }
        }
        Value::String(_) => "str",
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

/// Python truthiness for a JSON value: `null`, `false`, `0`, `""`, `[]`, `{}`.
fn py_falsy(value: &Value) -> bool {
    match value {
        Value::Null | Value::Bool(false) => true,
        Value::Bool(true) => false,
        Value::Number(number) => number.as_f64() == Some(0.0),
        Value::String(text) => text.is_empty(),
        Value::Array(items) => items.is_empty(),
        Value::Object(map) => map.is_empty(),
    }
}

/// `str(value)`: strings verbatim, numbers/bools like Python's `str()`.
fn py_str_value(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(number) => number.to_string(),
        Value::String(text) => text.clone(),
        other => other.to_string(),
    }
}

/// `str(value or "")`.
fn py_or_empty_str(value: Option<&Value>) -> String {
    match value {
        None => String::new(),
        Some(value) if py_falsy(value) => String::new(),
        Some(value) => py_str_value(value),
    }
}

/// `BOARD_NAME_RE = ^[a-z0-9][a-z0-9._-]{0,63}$` (`overview.py:119`).
fn is_valid_board_name(name: &str) -> bool {
    let bytes = name.as_bytes();
    if bytes.is_empty() || bytes.len() > 64 {
        return false;
    }
    let first = bytes[0];
    if !(first.is_ascii_lowercase() || first.is_ascii_digit()) {
        return false;
    }
    bytes[1..].iter().all(|byte| {
        byte.is_ascii_lowercase() || byte.is_ascii_digit() || matches!(byte, b'.' | b'_' | b'-')
    })
}

fn path_text(path: &Path) -> String {
    let text = path.to_string_lossy();
    if text.len() > 1 {
        text.trim_end_matches('/').to_string()
    } else {
        text.into_owned()
    }
}

enum GitStepError {
    /// `subprocess.CalledProcessError`: cleanup and answer 400 `git failed: ...`.
    CalledProcess(String),
    /// Timeout or spawn failure: answer 500 and leave the directory alone.
    Other(String),
}

struct CommandOutput {
    stdout: String,
    stderr: String,
}

fn command_repr(args: &[String]) -> String {
    let quoted: Vec<String> = args.iter().map(|arg| py_repr_str(arg)).collect();
    format!("[{}]", quoted.join(", "))
}

fn run_command(args: &[String], timeout: Duration) -> Result<CommandOutput, CommandFailure> {
    let Some((program, rest)) = args.split_first() else {
        return Err(CommandFailure::Spawn("empty command".to_string()));
    };
    let mut child = match Command::new(program)
        .args(rest)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(child) => child,
        Err(err) => return Err(CommandFailure::Spawn(err.to_string())),
    };
    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();
    let stdout_reader = std::thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = stdout_pipe {
            let _ = pipe.read_to_end(&mut bytes);
        }
        bytes
    });
    let stderr_reader = std::thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = stderr_pipe {
            let _ = pipe.read_to_end(&mut bytes);
        }
        bytes
    });
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let stdout = stdout_reader.join().unwrap_or_default();
                let stderr = stderr_reader.join().unwrap_or_default();
                let output = CommandOutput {
                    stdout: String::from_utf8_lossy(&stdout).into_owned(),
                    stderr: String::from_utf8_lossy(&stderr).into_owned(),
                };
                if status.success() {
                    return Ok(output);
                }
                return Err(CommandFailure::Exit {
                    stdout: output.stdout,
                    stderr: output.stderr,
                    status: status.code(),
                    args: args.to_vec(),
                });
            }
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                // The reader threads are detached: a killed clone can leave a
                // grandchild holding the pipe open, and a timeout must return.
                return Err(CommandFailure::Timeout {
                    args: args.to_vec(),
                    seconds: timeout.as_secs(),
                });
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(10)),
            Err(err) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(CommandFailure::Spawn(err.to_string()));
            }
        }
    }
}

enum CommandFailure {
    Exit {
        stdout: String,
        stderr: String,
        status: Option<i32>,
        args: Vec<String>,
    },
    Timeout {
        args: Vec<String>,
        seconds: u64,
    },
    Spawn(String),
}

fn run_git_checked(args: &[String], timeout: Duration) -> Result<(), GitStepError> {
    match run_command(args, timeout) {
        Ok(_) => Ok(()),
        Err(CommandFailure::Exit {
            stdout,
            stderr,
            status,
            args,
        }) => {
            // `(e.stderr or e.stdout or str(e)).strip()` (`overview.py:168`).
            let detail = if !stderr.is_empty() {
                py_strip(&stderr).to_string()
            } else if !stdout.is_empty() {
                py_strip(&stdout).to_string()
            } else {
                let code = status
                    .map(|code| code.to_string())
                    .unwrap_or_else(|| "unknown".to_string());
                format!(
                    "Command '{}' returned non-zero exit status {code}.",
                    command_repr(&args)
                )
            };
            Err(GitStepError::CalledProcess(detail))
        }
        Err(CommandFailure::Timeout { args, seconds }) => Err(GitStepError::Other(format!(
            "Command '{}' timed out after {seconds} seconds",
            command_repr(&args)
        ))),
        Err(CommandFailure::Spawn(message)) => Err(GitStepError::Other(message)),
    }
}

fn db_error_message(err: DbError) -> String {
    match err {
        DbError::Value(message) | DbError::Key(message) => message,
        DbError::Db(err) => err.to_string(),
        DbError::Io(err) => err.to_string(),
    }
}

fn board_exists(db_path: &Path, name: &str) -> Result<bool, RouteError> {
    let conn = db::open(db_path).map_err(|err| RouteError::internal(err.to_string()))?;
    let mut stmt = conn
        .prepare("SELECT name FROM boards")
        .map_err(|err| RouteError::internal(err.to_string()))?;
    let names = stmt
        .query_map([], |row| row.get::<_, Option<String>>(0))
        .map_err(|err| RouteError::internal(err.to_string()))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|err| RouteError::internal(err.to_string()))?;
    Ok(names.into_iter().any(|candidate| {
        candidate
            .map(|value| py_strip(&value).to_lowercase() == name)
            .unwrap_or(false)
    }))
}

fn board_result(board: crate::api::BoardSummary, path: String, mode: &str) -> Value {
    let mut result = Map::new();
    result.insert(
        "board".to_string(),
        serde_json::to_value(board).unwrap_or(Value::Null),
    );
    result.insert("path".to_string(), Value::String(path));
    result.insert("mode".to_string(), Value::String(mode.to_string()));
    Value::Object(result)
}

/// `overview.create_board_workspace` (`overview.py:122-178`) over explicit
/// roots and an already-extracted `git_url` JSON value.
///
/// Returns the inner result object `{board, path, mode}` (without the route's
/// leading `ok`). `RouteError.status` is 400 for `ValueError` cases and 500 for
/// unexpected failures (including a truthy non-string `git_url`, whose Python
/// `AttributeError` becomes `500 {"error": "'int' object has no attribute 'strip'"}`).
#[allow(clippy::too_many_arguments)]
pub fn create_board_workspace(
    name: &str,
    git_url: &Value,
    mode: &str,
    repos_root: &Path,
    tasks_root: &Path,
    db_path: &Path,
    public_url: &str,
    trigger_label: &str,
) -> Result<Value, RouteError> {
    let raw_mode = if mode.is_empty() { "worktree" } else { mode };
    let mode = py_strip(raw_mode).to_lowercase();
    if mode != "worktree" && mode != "scratch" {
        return Err(RouteError::bad_request(
            "mode must be 'worktree' or 'scratch'",
        ));
    }
    let name = py_strip(name).to_lowercase();
    if !is_valid_board_name(&name) {
        return Err(RouteError::bad_request(
            "Board name must be lowercase letters, digits, '.', '_' or '-' (max 64 chars)",
        ));
    }
    let git_url = match git_url {
        value if py_falsy(value) => None,
        Value::String(text) => {
            let trimmed = py_strip(text);
            if trimmed.is_empty() {
                None
            } else {
                Some(trimmed.to_string())
            }
        }
        other => {
            return Err(RouteError::internal(format!(
                "'{}' object has no attribute 'strip'",
                py_type_name(other)
            )));
        }
    };

    let repo_dir = repos_root.join(&name);
    if board_exists(db_path, &name)? {
        return Err(RouteError::bad_request(format!(
            "A board named {} already exists",
            py_repr_str(&name)
        )));
    }

    if mode == "scratch" {
        if repo_dir.exists() {
            return Err(RouteError::bad_request(format!(
                "Directory exists under the repos root: {} — pick another name or create a repo board",
                path_text(&repo_dir)
            )));
        }
        let conn = db::open_rw(db_path).map_err(|err| RouteError::internal(err.to_string()))?;
        db::secure_db_files(db_path);
        let board =
            match db::create_board(&conn, &name, &STANDARD_COLUMNS, trigger_label, public_url) {
                Ok(board) => board,
                Err(DbError::Value(message)) => return Err(RouteError::bad_request(message)),
                Err(err) => return Err(RouteError::internal(db_error_message(err))),
            };
        db::secure_db_files(db_path);
        return Ok(board_result(board, path_text(tasks_root), "scratch"));
    }

    if repo_dir.exists() {
        return Err(RouteError::bad_request(format!(
            "Directory already exists: {}",
            path_text(&repo_dir)
        )));
    }
    std::fs::create_dir_all(repos_root).map_err(|err| RouteError::internal(err.to_string()))?;
    let repo_dir_text = path_text(&repo_dir);
    let git_result = if let Some(url) = git_url {
        let args = vec![
            "git".to_string(),
            "clone".to_string(),
            url,
            repo_dir_text.clone(),
        ];
        run_git_checked(&args, Duration::from_secs(600))
    } else {
        let init_args = vec![
            "git".to_string(),
            "init".to_string(),
            "-b".to_string(),
            "main".to_string(),
            repo_dir_text.clone(),
        ];
        match run_git_checked(&init_args, Duration::from_secs(60)) {
            Ok(()) => {
                let commit_args = vec![
                    "git".to_string(),
                    "-c".to_string(),
                    "user.name=belphegor".to_string(),
                    "-c".to_string(),
                    "user.email=belphegor@localhost".to_string(),
                    "-C".to_string(),
                    repo_dir_text.clone(),
                    "commit".to_string(),
                    "--allow-empty".to_string(),
                    "-m".to_string(),
                    "Initial commit".to_string(),
                ];
                run_git_checked(&commit_args, Duration::from_secs(60))
            }
            Err(err) => Err(err),
        }
    };
    if let Err(err) = git_result {
        match err {
            GitStepError::CalledProcess(detail) => {
                let _ = std::fs::remove_dir_all(&repo_dir);
                return Err(RouteError::bad_request(format!("git failed: {detail}")));
            }
            GitStepError::Other(message) => return Err(RouteError::internal(message)),
        }
    }

    let conn = match db::open_rw(db_path) {
        Ok(conn) => conn,
        Err(err) => {
            let _ = std::fs::remove_dir_all(&repo_dir);
            return Err(RouteError::internal(err.to_string()));
        }
    };
    db::secure_db_files(db_path);
    let board = match db::create_board(&conn, &name, &STANDARD_COLUMNS, trigger_label, public_url) {
        Ok(board) => board,
        Err(DbError::Value(message)) => {
            let _ = std::fs::remove_dir_all(&repo_dir);
            return Err(RouteError::bad_request(message));
        }
        Err(err) => {
            let _ = std::fs::remove_dir_all(&repo_dir);
            return Err(RouteError::internal(db_error_message(err)));
        }
    };
    db::secure_db_files(db_path);
    Ok(board_result(board, repo_dir_text, "worktree"))
}

/// `POST /api/boards` (`server.py:903-917`) over an already-parsed JSON body.
///
/// Response: `200 {"ok": true, "board": {id,name,url,columns,card_count},
/// "path": ..., "mode": ...}`; failures `400/500 {"error": ...}`. A non-object
/// body mirrors Python's `data.get(...)` `AttributeError` as 500.
pub fn handle_create_board(
    data: &Value,
    repos_root: &Path,
    tasks_root: &Path,
    db_path: &Path,
    public_url: &str,
    trigger_label: &str,
) -> (u16, Value) {
    let Value::Object(map) = data else {
        return (
            500,
            error_body(&format!(
                "'{}' object has no attribute 'get'",
                py_type_name(data)
            )),
        );
    };
    let name = py_or_empty_str(map.get("name"));
    let git_url = map.get("git_url").cloned().unwrap_or(Value::Null);
    let mode = py_or_empty_str(map.get("mode"));
    match create_board_workspace(
        &name,
        &git_url,
        &mode,
        repos_root,
        tasks_root,
        db_path,
        public_url,
        trigger_label,
    ) {
        Ok(result) => {
            let mut body = Map::new();
            body.insert("ok".to_string(), Value::Bool(true));
            if let Value::Object(result) = result {
                for (key, value) in result {
                    body.insert(key, value);
                }
            }
            (200, Value::Object(body))
        }
        Err(err) => (err.status, error_body(&err.message)),
    }
}

/// `runtime.request_service_action` (`runtime.py:123-133`): exact message for
/// `restart`/`stop`, `ValueError` text otherwise, without runtime side effects.
pub fn request_service_action(action: &str) -> Result<&'static str, String> {
    match action {
        "restart" => Ok(RESTART_MESSAGE),
        "stop" => Ok(STOP_MESSAGE),
        _ => Err(format!(
            "Unsupported service action: {}",
            py_repr_str(action)
        )),
    }
}

/// Parse and normalize the `/api/service` `action`, returning `(400 body)`
/// early for a truthy non-object JSON body like Python's `data.get`.
fn service_action(data: &Value) -> Result<String, (u16, Value)> {
    match data {
        value if py_falsy(value) => Ok(String::new()),
        Value::Object(map) => match map.get("action") {
            None => Ok(String::new()),
            Some(value) if py_falsy(value) => Ok(String::new()),
            Some(value) => Ok(py_strip(&py_str_value(value)).to_lowercase()),
        },
        other => Err((
            400,
            error_body(&format!(
                "'{}' object has no attribute 'get'",
                py_type_name(other)
            )),
        )),
    }
}

fn service_response(result: Result<&'static str, String>) -> (u16, Value) {
    match result {
        Ok(message) => {
            let mut body = Map::new();
            body.insert("ok".to_string(), Value::Bool(true));
            body.insert("message".to_string(), Value::String(message.to_string()));
            (200, Value::Object(body))
        }
        Err(message) => (400, error_body(&message)),
    }
}

/// `POST /api/service` (`server.py:918-926`) over an already-parsed JSON body.
///
/// Pure message-only variant (kept for callers/tests without a runtime).
pub fn handle_service(data: &Value) -> (u16, Value) {
    let action = match service_action(data) {
        Ok(action) => action,
        Err(err) => return err,
    };
    service_response(request_service_action(&action))
}

/// `POST /api/service` with a live runtime: performs the graceful drain and
/// records the restart/stop shutdown reason.
pub fn handle_service_with_runtime(rt: &crate::runtime::Runtime, data: &Value) -> (u16, Value) {
    let action = match service_action(data) {
        Ok(action) => action,
        Err(err) => return err,
    };
    service_response(rt.request_service_action(&action))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::PathBuf;

    fn setup_db(root: &Path) -> PathBuf {
        let db_path = root.join("board.sqlite3");
        let conn = rusqlite::Connection::open(&db_path).unwrap();
        conn.execute_batch(
            "CREATE TABLE boards (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                position REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE lists (
                id TEXT PRIMARY KEY, board_id TEXT NOT NULL,
                name TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'active',
                position REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE labels (
                id TEXT PRIMARY KEY, board_id TEXT NOT NULL,
                title TEXT NOT NULL, color TEXT NOT NULL DEFAULT '',
                position REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             INSERT INTO boards VALUES ('1700000000000000001', 'General', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');",
        )
        .unwrap();
        db_path
    }

    #[test]
    fn board_name_validation_follows_overview_regex() {
        assert!(is_valid_board_name("ideas"));
        assert!(is_valid_board_name("a.b_c-9"));
        assert!(is_valid_board_name(&format!("a{}", "b".repeat(63))));
        assert!(!is_valid_board_name(&format!("a{}", "b".repeat(64))));
        assert!(!is_valid_board_name(""));
        assert!(!is_valid_board_name(".ideas"));
        assert!(!is_valid_board_name("Ideas"));
        assert!(!is_valid_board_name("bad name"));
    }

    #[test]
    fn scratch_and_worktree_creation_mirror_python() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let db_path = setup_db(root);
        let repos = root.join("repos");
        let tasks = root.join("tasks");
        fs::create_dir_all(&tasks).unwrap();

        let (status, body) = handle_create_board(
            &serde_json::json!({"name": "  Ideas  ", "mode": "scratch"}),
            &repos,
            &tasks,
            &db_path,
            "http://localhost:8787/kanban",
            "ai",
        );
        assert_eq!(status, 200);
        assert_eq!(body["ok"], true);
        assert_eq!(body["board"]["name"], "ideas");
        assert!(
            body["board"]["url"]
                .as_str()
                .unwrap()
                .starts_with("http://localhost:8787/kanban#board=")
        );
        assert_eq!(body["board"]["card_count"], 0);
        assert_eq!(body["mode"], "scratch");
        assert_eq!(body["path"], tasks.to_string_lossy().as_ref());
        assert!(!repos.exists());
        let keys: Vec<&str> = body
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(keys, ["ok", "board", "path", "mode"]);
        let board_keys: Vec<&str> = body["board"]
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(board_keys, ["id", "name", "url", "columns", "card_count"]);

        let (status, body) = handle_create_board(
            &serde_json::json!({"name": "IDEAS", "mode": "scratch"}),
            &repos,
            &tasks,
            &db_path,
            "http://localhost:8787/kanban",
            "ai",
        );
        assert_eq!(status, 400);
        assert_eq!(body["error"], "A board named 'ideas' already exists");

        let (status, body) = handle_create_board(
            &serde_json::json!({"name": "worktree-one"}),
            &repos,
            &tasks,
            &db_path,
            "http://localhost:8787/kanban",
            "ai",
        );
        assert_eq!(status, 200);
        assert_eq!(body["mode"], "worktree");
        assert_eq!(
            body["path"],
            repos.join("worktree-one").to_string_lossy().as_ref()
        );
        assert!(repos.join("worktree-one/.git").exists());
        let head = Command::new("git")
            .arg("-C")
            .arg(repos.join("worktree-one"))
            .args(["rev-parse", "--abbrev-ref", "HEAD"])
            .output()
            .unwrap();
        assert_eq!(String::from_utf8_lossy(&head.stdout).trim(), "main");
        let message = Command::new("git")
            .arg("-C")
            .arg(repos.join("worktree-one"))
            .args(["log", "-1", "--pretty=%s"])
            .output()
            .unwrap();
        assert_eq!(
            String::from_utf8_lossy(&message.stdout).trim(),
            "Initial commit"
        );

        for (payload, expected) in [
            (
                serde_json::json!({"name": "x", "mode": "bogus"}),
                "mode must be 'worktree' or 'scratch'",
            ),
            (
                serde_json::json!({"name": "Bad Name", "mode": "scratch"}),
                "Board name must be lowercase letters, digits, '.', '_' or '-' (max 64 chars)",
            ),
        ] {
            let (status, body) = handle_create_board(&payload, &repos, &tasks, &db_path, "", "ai");
            assert_eq!(status, 400, "{payload}");
            assert_eq!(body["error"], expected);
        }

        let (status, body) = handle_create_board(
            &serde_json::json!({"name": "badurl", "git_url": 7}),
            &repos,
            &tasks,
            &db_path,
            "",
            "ai",
        );
        assert_eq!(status, 500);
        assert_eq!(body["error"], "'int' object has no attribute 'strip'");
        assert!(!repos.join("badurl").exists());
    }

    #[test]
    fn git_failure_cleans_up_and_answers_400() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let db_path = setup_db(root);
        let repos = root.join("repos");
        let tasks = root.join("tasks");
        let missing = root.join("missing-origin");
        let (status, body) = handle_create_board(
            &serde_json::json!({"name": "badclone", "git_url": missing.to_string_lossy()}),
            &repos,
            &tasks,
            &db_path,
            "",
            "ai",
        );
        assert_eq!(status, 400);
        assert!(body["error"].as_str().unwrap().starts_with("git failed: "));
        assert!(!repos.join("badclone").exists());
    }

    #[test]
    fn service_actions_return_messages_without_side_effects() {
        for (payload, status, message) in [
            (
                serde_json::json!({"action": " RESTART "}),
                200,
                RESTART_MESSAGE,
            ),
            (serde_json::json!({"action": "stop"}), 200, STOP_MESSAGE),
        ] {
            let (actual_status, body) = handle_service(&payload);
            assert_eq!(actual_status, status);
            assert_eq!(body["ok"], true);
            assert_eq!(body["message"], message);
            let keys: Vec<&str> = body
                .as_object()
                .unwrap()
                .keys()
                .map(String::as_str)
                .collect();
            assert_eq!(keys, ["ok", "message"]);
        }
        let (status, body) = handle_service(&serde_json::json!({"action": "Bogus"}));
        assert_eq!(status, 400);
        assert_eq!(body["error"], "Unsupported service action: 'bogus'");
        let (status, body) = handle_service(&Value::Null);
        assert_eq!(status, 400);
        assert_eq!(body["error"], "Unsupported service action: ''");
        let (status, body) = handle_service(&serde_json::json!(["x"]));
        assert_eq!(status, 400);
        assert_eq!(body["error"], "'list' object has no attribute 'get'");
    }
}
