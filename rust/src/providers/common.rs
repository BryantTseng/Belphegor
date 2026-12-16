//! Cross-provider constants and helpers shared by the agent runtimes.
//!
//! Mirrors `providers/common.py`, `providers/transcripts.py`,
//! `providers/__init__.py` (model helpers + step descriptions) and
//! `belphegor/agent_prompts.py`.

use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{self, BufRead, Read};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::ExitStatus;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value};

use crate::live_transcript::LiveTranscriptStore;
use crate::process::ProcRegistry;

/// `providers.ModelUsage`.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct ModelUsage {
    pub model: String,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cache_read_tokens: i64,
    pub cache_write_tokens: i64,
    pub reported_cost_usd: Option<f64>,
}

/// `providers.SubagentAudit`.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct SubagentAudit {
    pub id: String,
    pub name: String,
    pub prompt: String,
    pub tool_calls: Vec<String>,
    pub final_report: String,
}

/// `providers.UsageSummary`.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct UsageSummary {
    pub models: Vec<ModelUsage>,
    pub subagent_models: Vec<ModelUsage>,
    pub reported_cost_usd: Option<f64>,
    pub estimated_cost_usd: Option<f64>,
    pub cost_note: String,
}

impl UsageSummary {
    pub fn primary_cost_usd(&self) -> Option<f64> {
        self.reported_cost_usd.or(self.estimated_cost_usd)
    }
}

/// Provider surface used by audit dossier assembly and execution.
pub trait AuditProvider: Send + Sync {
    fn run_audit(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: std::time::Duration,
        procs: Option<Arc<ProcRegistry>>,
    ) -> Result<String, AgentError>;

    #[allow(clippy::too_many_arguments)]
    fn run_audit_with_roots(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: std::time::Duration,
        procs: Option<Arc<ProcRegistry>>,
        repo_roots: &[PathBuf],
    ) -> Result<String, AgentError> {
        let _ = repo_roots;
        self.run_audit(task_id, auditor_prompt, dossier, cwd, timeout, procs)
    }

    #[allow(clippy::too_many_arguments)]
    fn run_audit_with_source_roots(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: std::time::Duration,
        procs: Option<Arc<ProcRegistry>>,
        repo_roots: &[PathBuf],
        readonly_roots: &[PathBuf],
    ) -> Result<String, AgentError> {
        let _ = readonly_roots;
        self.run_audit_with_roots(
            task_id,
            auditor_prompt,
            dossier,
            cwd,
            timeout,
            procs,
            repo_roots,
        )
    }

    fn extract_tool_calls(&self, session_id: &str, log_dir: &Path) -> Vec<String>;
    fn extract_subagent_audits(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> Vec<SubagentAudit>;
    fn extract_usage_summary(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> UsageSummary;
}

/// `providers.common.PROGRESS_EVERY` (seconds).
pub const PROGRESS_EVERY: u64 = 30;
/// `providers.common.SUBTASK_LIST`.
pub const SUBTASK_LIST: &str = "Subagents & Tasks";

/// `providers.common.COMMON_SECRET_KEYS`.
pub const COMMON_SECRET_KEYS: &[&str] = &[
    "PLANKA_API_KEY",
    "PLANKA_BOT_API_KEY",
    "PLANKA_DB_PASSWORD",
    "PLANKA_SECRET_KEY",
    "PLANKA_ADMIN_PASSWORD",
    "VIKUNJA_TOKEN",
    "WEBHOOK_SECRET",
    "BOT_TOKEN",
    "BOT_PASSWORD",
    "CLAUDE_OAUTH_TOKEN",
    "TEAMS_WEBHOOK_URL",
    "OPENROUTER_API_KEY",
];

/// `providers.common.CLAUDE_SECRET_KEYS`.
pub const CLAUDE_SECRET_KEYS: &[&str] = &[
    "PLANKA_API_KEY",
    "PLANKA_BOT_API_KEY",
    "PLANKA_DB_PASSWORD",
    "PLANKA_SECRET_KEY",
    "PLANKA_ADMIN_PASSWORD",
    "VIKUNJA_TOKEN",
    "WEBHOOK_SECRET",
    "BOT_TOKEN",
    "BOT_PASSWORD",
    "CLAUDE_OAUTH_TOKEN",
    "TEAMS_WEBHOOK_URL",
    "OPENROUTER_API_KEY",
];

/// `providers.common.OPENCODE_SECRET_KEYS`.
pub const OPENCODE_SECRET_KEYS: &[&str] = &[
    "PLANKA_API_KEY",
    "PLANKA_BOT_API_KEY",
    "PLANKA_DB_PASSWORD",
    "PLANKA_SECRET_KEY",
    "PLANKA_ADMIN_PASSWORD",
    "VIKUNJA_TOKEN",
    "WEBHOOK_SECRET",
    "BOT_TOKEN",
    "BOT_PASSWORD",
    "CLAUDE_OAUTH_TOKEN",
    "TEAMS_WEBHOOK_URL",
    "OPENROUTER_API_KEY",
];

/// Shared read-only reviewer contract (`belphegor.agent_prompts.REVIEWER_INSTRUCTIONS`).
pub const REVIEWER_INSTRUCTIONS: &str = r#"You are a read-only reviewer. You have no shell: you cannot run tests, builds,
or lint, and you must never run tests, builds, lint, type-check, or any other
command. Judge only the diff, the child reports, and the verification receipt
you were given; do not execute anything, and do not ask for execution.

You are handed three things:
- the combined diff, whose header names the short tree sha it was produced from;
- the child reports;
- a verification receipt stamped by the bridge, not by an agent: a short tree
  sha, a clean/dirty marker, and one `Check | Result` row per check
  (command -> result).

Do not recompute the tree sha and do not run `git status`: the bridge already
stamped both. Your only job there is to compare the receipt with the diff
header you were given.

Then check, in this order:
1. The diff matches the stated task and touches only expected files.
2. Every test, build, lint, and type-check claim names the command behind it.
3. Errors and edge cases are handled, not swallowed.
4. No secrets, credentials, or debug logging were introduced.

Report a short verdict (PASS / FAIL) followed by concrete findings with
`path:line` references.

The verdict is FAIL whenever the evidence cannot be trusted, and it names the
missing command plus what must be re-run. This gate fails closed: when in
doubt, FAIL. The evidence cannot be trusted when:
- the receipt is absent;
- the receipt is marked dirty or provisional;
- a check row has a result but no command;
- the receipt's tree sha is stale, i.e. it names a different tree than the diff
  header.
"#;

/// `providers.AgentResult`.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct AgentResult {
    pub text: String,
    pub session_id: Option<String>,
    pub is_error: bool,
    pub model: Option<String>,
}

impl AgentResult {
    pub fn new(text: impl Into<String>, session_id: Option<String>, model: Option<String>) -> Self {
        Self {
            text: text.into(),
            session_id,
            is_error: false,
            model,
        }
    }

    pub fn error(
        text: impl Into<String>,
        session_id: Option<String>,
        model: Option<String>,
    ) -> Self {
        Self {
            text: text.into(),
            session_id,
            is_error: true,
            model,
        }
    }
}

/// Errors that map to Python exceptions in the provider run loop.
#[derive(Clone, Debug, PartialEq)]
pub enum AgentError {
    /// `subprocess.TimeoutExpired`.
    Timeout { timeout: Duration },
    /// Any other provider/bridge failure.
    Other(String),
}

impl std::fmt::Display for AgentError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            AgentError::Timeout { timeout } => {
                write!(f, " timed out after {:.1}s", timeout.as_secs_f64())
            }
            AgentError::Other(message) => write!(f, "{message}"),
        }
    }
}

impl std::error::Error for AgentError {}

impl From<io::Error> for AgentError {
    fn from(error: io::Error) -> Self {
        AgentError::Other(error.to_string())
    }
}

pub type ProgressCallback = Arc<dyn Fn(u64, u64, &str) + Send + Sync>;
pub type SessionIdCallback = Arc<dyn Fn(&str) + Send + Sync>;
pub type SubtaskCallback = Arc<dyn Fn(&str, &str, bool) + Send + Sync>;
pub type CancelledCallback = Arc<dyn Fn() -> bool + Send + Sync>;

/// Optional callbacks passed to `run_task`.
#[derive(Clone, Default)]
pub struct RunHooks {
    pub on_progress: Option<ProgressCallback>,
    pub on_session_id: Option<SessionIdCallback>,
    pub on_subtask: Option<SubtaskCallback>,
    pub cancelled: Option<CancelledCallback>,
}

impl std::fmt::Debug for RunHooks {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RunHooks")
            .field("on_progress", &self.on_progress.is_some())
            .field("on_session_id", &self.on_session_id.is_some())
            .field("on_subtask", &self.on_subtask.is_some())
            .field("cancelled", &self.cancelled.is_some())
            .finish()
    }
}

/// Everything needed to run one provider task turn.
///
/// The Python `Task.id` is passed as `task_id`; Python callbacks are owned
/// `Arc` closures so progress/ticker threads can invoke them.
pub struct RunTaskRequest<'a> {
    pub task_id: &'a str,
    pub session_id: Option<&'a str>,
    pub prompt: &'a str,
    pub system_instructions: &'a str,
    pub resume: bool,
    pub cwd: &'a Path,
    pub source_roots: &'a [PathBuf],
    pub readonly_roots: &'a [PathBuf],
    pub env_extra: Option<&'a HashMap<String, String>>,
    pub log_dir: &'a Path,
    pub timeout: Duration,
    pub model_override: Option<&'a str>,
    pub phase: Option<&'a str>,
    pub procs: Option<Arc<ProcRegistry>>,
    pub live_store: Option<Arc<LiveTranscriptStore>>,
    pub hooks: RunHooks,
}

impl<'a> RunTaskRequest<'a> {
    pub fn new(
        task_id: &'a str,
        prompt: &'a str,
        system_instructions: &'a str,
        cwd: &'a Path,
        log_dir: &'a Path,
        timeout: Duration,
    ) -> Self {
        Self {
            task_id,
            session_id: None,
            prompt,
            system_instructions,
            resume: false,
            cwd,
            source_roots: &[],
            readonly_roots: &[],
            env_extra: None,
            log_dir,
            timeout,
            model_override: None,
            phase: None,
            procs: None,
            live_store: None,
            hooks: RunHooks::default(),
        }
    }
}

/// Parse one JSONL line into a JSON object, or `None`.
pub fn parse_json_line(line: &str) -> Option<Value> {
    let value: Value = serde_json::from_str(line).ok()?;
    if value.is_object() { Some(value) } else { None }
}

/// Iterate JSON object values from JSONL lines, skipping malformed input.
pub fn iter_jsonl_lines<I, S>(lines: I) -> impl Iterator<Item = Value>
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    lines
        .into_iter()
        .filter_map(|line| parse_json_line(line.as_ref()))
}

/// Read a JSONL file tolerantly (UTF-8 lossy, malformed lines skipped).
pub fn iter_jsonl(path: &Path) -> std::vec::IntoIter<Value> {
    let bytes = fs::read(path).unwrap_or_default();
    let text = String::from_utf8_lossy(&bytes);
    let values: Vec<Value> = text.lines().filter_map(parse_json_line).collect();
    values.into_iter()
}

fn step_verb(tool: &str) -> Option<&'static str> {
    let lower = tool.to_lowercase();
    Some(match lower.as_str() {
        "bash" | "shell" | "run_command" => "Run",
        "command_status" => "Check",
        "read" | "read_file" | "view_file" => "Read",
        "write" | "write_file" => "Write",
        "edit" | "multiedit" => "Edit",
        "grep" => "Search",
        "glob" => "Find",
        "ls" | "list" => "List",
        "webfetch" => "Fetch",
        "websearch" => "Web search",
        "task" | "agent" | "invoke_subagent" => "Subagent",
        "todowrite" => "Plan",
        _ => return None,
    })
}

pub fn collapse_whitespace(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

pub fn truncate_chars(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}

pub fn tail_chars(text: &str, limit: usize) -> String {
    let chars: Vec<char> = text.chars().collect();
    if chars.len() <= limit {
        text.to_string()
    } else {
        chars[chars.len() - limit..].iter().collect()
    }
}

/// `providers.describe_step` with the default 80-character detail cap.
pub fn describe_step(tool: &str, detail: Option<&str>) -> String {
    describe_step_limit(tool, detail, 80)
}

pub fn describe_step_limit(tool: &str, detail: Option<&str>, limit: usize) -> String {
    let name = tool.trim();
    let verb = step_verb(name).unwrap_or(if name.is_empty() { "Step" } else { name });
    let text = truncate_chars(&collapse_whitespace(detail.unwrap_or("")), limit);
    if text.is_empty() {
        verb.to_string()
    } else {
        format!("{verb}: {text}")
    }
}

/// Render a tool call as a short `Verb: detail` label.
pub fn describe_tool(tool: &str, detail: Option<&str>) -> String {
    describe_step(tool, detail)
}

/// Render `[subagent] <role> · <description>`, capped at 160 characters.
pub fn subagent_label(role: &str, description: &str) -> String {
    let role = role.trim();
    let role = if role.is_empty() { "subagent" } else { role };
    let description = description.trim();
    let mut label = format!("[subagent] {role}");
    if !description.is_empty() && description.to_lowercase() != role.to_lowercase() {
        label.push_str(&format!(" · {description}"));
    }
    truncate_chars(&label, 160)
}

/// Format one tool call as it appears in an audit dossier.
pub fn format_tool_call(name: &str, detail: &str, is_error: bool) -> String {
    let flag = if is_error { " [ERROR/DENIED]" } else { "" };
    format!("- {name}{flag}: {detail}")
}

pub fn is_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64().map(|n| n != 0.0).unwrap_or(false),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

/// Approximate Python `str(value)` for scalar JSON values.
pub fn py_str(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Null => "None".to_string(),
        Value::Bool(flag) => {
            if *flag {
                "True".to_string()
            } else {
                "False".to_string()
            }
        }
        Value::Number(number) => number.to_string(),
        Value::Array(_) | Value::Object(_) => serde_json::to_string(value).unwrap_or_default(),
    }
}

/// Python `str(value or "")`.
pub fn truthy_str(value: Option<&Value>) -> String {
    match value {
        Some(value) if is_truthy(value) => py_str(value),
        _ => String::new(),
    }
}

/// First truthy field value rendered as text.
pub fn first_truthy(map: &Map<String, Value>, keys: &[&str]) -> Option<String> {
    for key in keys {
        if let Some(value) = map.get(*key)
            && is_truthy(value)
        {
            return Some(py_str(value));
        }
    }
    None
}

pub fn object_field<'a>(value: &'a Value, key: &str) -> Option<&'a Map<String, Value>> {
    value.get(key).and_then(Value::as_object)
}

pub fn array_field<'a>(value: &'a Value, key: &str) -> &'a [Value] {
    value
        .get(key)
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[])
}

/// Content items of an event's `message.content` array.
pub fn message_content(value: &Value) -> &[Value] {
    value
        .get("message")
        .and_then(|message| message.get("content"))
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[])
}

/// Claude `_extract_result_text`: plain string or text blocks joined by newline.
pub fn extract_result_text(raw_content: &Value) -> String {
    match raw_content {
        Value::String(text) => text.trim().to_string(),
        Value::Array(items) => {
            let mut parts = Vec::new();
            for item in items {
                if let Value::Object(map) = item {
                    if map.get("type").and_then(Value::as_str) == Some("text")
                        && let Some(text) = map.get("text").filter(|v| is_truthy(v))
                    {
                        parts.push(py_str(text));
                    }
                } else if let Value::String(text) = item {
                    parts.push(text.clone());
                }
            }
            parts.join("\n").trim().to_string()
        }
        _ => String::new(),
    }
}

/// Read lines from a stream lossily and without the trailing newline.
pub fn read_stream_lines<R: BufRead>(
    reader: &mut R,
    mut on_line: impl FnMut(&str),
) -> io::Result<()> {
    let mut buffer = Vec::new();
    loop {
        buffer.clear();
        let read = reader.read_until(b'\n', &mut buffer)?;
        if read == 0 {
            break;
        }
        let text = String::from_utf8_lossy(&buffer);
        on_line(text.trim_end_matches(['\r', '\n']));
    }
    Ok(())
}

/// Python `Popen.returncode` style exit code (negative signal on Unix).
pub fn exit_code(status: &ExitStatus) -> i32 {
    use std::os::unix::process::ExitStatusExt;
    if let Some(code) = status.code() {
        code
    } else if let Some(signal) = status.signal() {
        -signal
    } else {
        -1
    }
}

/// `providers.parse_model_list`.
pub fn parse_model_list(value: Option<&str>) -> Vec<String> {
    let Some(value) = value else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for part in value.split(',') {
        let model = part.trim();
        if !model.is_empty() && !out.iter().any(|existing| existing == model) {
            out.push(model.to_string());
        }
    }
    out
}

/// `providers.resolve_model_candidates`.
pub fn resolve_model_candidates(
    model_override: Option<&str>,
    default_models: &[String],
    include_none: bool,
) -> Vec<Option<String>> {
    let mut strings: Vec<String> = Vec::new();
    for model in parse_model_list(model_override)
        .into_iter()
        .chain(default_models.iter().cloned())
    {
        if !model.is_empty() && !strings.iter().any(|existing| existing == &model) {
            strings.push(model);
        }
    }
    let mut candidates: Vec<Option<String>> = strings.into_iter().map(Some).collect();
    if (candidates.is_empty() || include_none) && !candidates.iter().any(Option::is_none) {
        candidates.push(None);
    }
    candidates
}

/// `providers.is_model_fallback_error` (quota/rate-limit/provider/model failures).
pub fn is_model_fallback_error(text: Option<&str>) -> bool {
    let Some(text) = text else {
        return false;
    };
    if text.is_empty() {
        return false;
    }
    let lower = text.to_lowercase();
    let has_word_number = |number: &str| -> bool {
        lower.match_indices(number).any(|(index, matched)| {
            let before = lower[..index].chars().next_back();
            let after = lower[index + matched.len()..].chars().next();
            !before.map(char::is_alphanumeric).unwrap_or(false)
                && !after.map(char::is_alphanumeric).unwrap_or(false)
        })
    };
    if has_word_number("429")
        || has_word_number("402")
        || has_word_number("502")
        || has_word_number("503")
    {
        return true;
    }
    const NEEDLES: &[&str] = &[
        "too many requests",
        "quota",
        "insufficient credits",
        "insufficient credit",
        "out of credits",
        "out of credit",
        "credit balance",
        "billing",
        "payment required",
        "overloaded",
        "capacity",
        "service unavailable",
        "temporarily unavailable",
        "provider returned error",
        "no endpoints found",
        "no allowed providers",
        "invalid model",
        "model not found",
        "model_not_found",
        "not a valid model",
        "unsupported model",
        "exceeded your current quota",
    ];
    if NEEDLES.iter().any(|needle| lower.contains(needle)) {
        return true;
    }
    for prefix in ["rate", "resource"] {
        for suffix in ["limit", "exhausted"] {
            for separator in ["-", "_", " "] {
                let needle = format!("{prefix}{separator}{suffix}");
                if lower.contains(&needle) {
                    return true;
                }
            }
            let joined = format!("{prefix}{suffix}");
            if lower.contains(&joined) {
                return true;
            }
        }
    }
    false
}

pub fn filter_secret_keys(env: &HashMap<String, String>, keys: &[&str]) -> HashMap<String, String> {
    let secrets: HashSet<&str> = keys.iter().copied().collect();
    env.iter()
        .filter(|(key, _)| !secrets.contains(key.as_str()))
        .map(|(key, value)| (key.clone(), value.clone()))
        .collect()
}

pub fn home_dir() -> PathBuf {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}

pub fn expand_tilde(path: &str) -> PathBuf {
    if path == "~" {
        return home_dir();
    }
    if let Some(rest) = path.strip_prefix("~/") {
        return home_dir().join(rest);
    }
    PathBuf::from(path)
}

/// `shutil.which`: resolve a bare command on `PATH` (or check a path directly).
pub fn which(binary: &str) -> Option<String> {
    if binary.contains('/') {
        let path = Path::new(binary);
        return is_executable(path).then(|| binary.to_string());
    }
    let path_var = std::env::var_os("PATH")?;
    for directory in std::env::split_paths(&path_var) {
        let candidate = directory.join(binary);
        if is_executable(&candidate) {
            return Some(candidate.display().to_string());
        }
    }
    None
}

fn is_executable(path: &Path) -> bool {
    match fs::metadata(path) {
        Ok(metadata) => metadata.is_file() && (metadata.permissions().mode() & 0o111 != 0),
        Err(_) => false,
    }
}

/// Random bytes from `/dev/urandom` with a time/pid fallback.
pub fn random_bytes(count: usize) -> Vec<u8> {
    let mut bytes = vec![0u8; count];
    if let Ok(mut file) = File::open("/dev/urandom")
        && file.read_exact(&mut bytes).is_ok()
    {
        return bytes;
    }
    let seed = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0)
        ^ ((std::process::id() as u64) << 32);
    let mut state = seed | 1;
    for byte in &mut bytes {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        *byte = (state & 0xFF) as u8;
    }
    bytes
}

/// RFC 4122 version-4 UUID string.
pub fn uuid4() -> String {
    let mut bytes = random_bytes(16);
    bytes[6] = (bytes[6] & 0x0F) | 0x40;
    bytes[8] = (bytes[8] & 0x3F) | 0x80;
    format!(
        "{:02x}{:02x}{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}",
        bytes[0],
        bytes[1],
        bytes[2],
        bytes[3],
        bytes[4],
        bytes[5],
        bytes[6],
        bytes[7],
        bytes[8],
        bytes[9],
        bytes[10],
        bytes[11],
        bytes[12],
        bytes[13],
        bytes[14],
        bytes[15]
    )
}

/// Standard base64 with padding.
pub fn base64_encode(input: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = *chunk.get(1).unwrap_or(&0) as u32;
        let b2 = *chunk.get(2).unwrap_or(&0) as u32;
        let triple = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((triple >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((triple >> 12) & 0x3F) as usize] as char);
        if chunk.len() > 1 {
            out.push(TABLE[((triple >> 6) & 0x3F) as usize] as char);
        } else {
            out.push('=');
        }
        if chunk.len() > 2 {
            out.push(TABLE[(triple & 0x3F) as usize] as char);
        } else {
            out.push('=');
        }
    }
    out
}

/// URL-safe base64 without padding (`secrets.token_urlsafe`).
pub fn base64_urlsafe_nopad(input: &[u8]) -> String {
    base64_encode(input)
        .chars()
        .map(|ch| match ch {
            '+' => '-',
            '/' => '_',
            '=' => '\0',
            other => other,
        })
        .filter(|ch| *ch != '\0')
        .collect()
}

pub fn token_urlsafe(byte_count: usize) -> String {
    base64_urlsafe_nopad(&random_bytes(byte_count))
}

/// Progress ticker mirroring the Python daemon thread. Dropping the guard
/// stops the reporter immediately.
pub struct ProgressTicker {
    cancel: Option<mpsc::Sender<()>>,
}

impl Drop for ProgressTicker {
    fn drop(&mut self) {
        self.cancel.take();
    }
}

pub fn spawn_progress_ticker<F>(
    on_progress: F,
    steps: Arc<AtomicU64>,
    last_step: Arc<Mutex<Option<String>>>,
    fallback: &'static str,
) -> ProgressTicker
where
    F: Fn(u64, u64, &str) + Send + Sync + 'static,
{
    let (sender, receiver) = mpsc::channel::<()>();
    thread::spawn(move || {
        let started = Instant::now();
        while let Err(mpsc::RecvTimeoutError::Timeout) =
            receiver.recv_timeout(Duration::from_secs(PROGRESS_EVERY))
        {
            let elapsed = started.elapsed().as_secs();
            let current_steps = steps.load(Ordering::SeqCst);
            let current = last_step
                .lock()
                .unwrap()
                .clone()
                .unwrap_or_else(|| fallback.to_string());
            on_progress(elapsed, current_steps, &current);
        }
    });
    ProgressTicker {
        cancel: Some(sender),
    }
}

/// Python `repr(float)` / `json.dumps` float formatting.
fn python_float_repr(value: f64) -> String {
    if value.is_nan() {
        return "NaN".to_string();
    }
    if value.is_infinite() {
        return if value > 0.0 { "Infinity" } else { "-Infinity" }.to_string();
    }
    let text = format!("{value:?}");
    match text.split_once('e') {
        Some((mantissa, exponent)) => {
            let exp: i32 = exponent.parse().unwrap_or(0);
            format!(
                "{mantissa}e{}{:02}",
                if exp < 0 { '-' } else { '+' },
                exp.abs()
            )
        }
        None => text,
    }
}

/// Python `json.dumps(value, ensure_ascii=False)` (default `", "` / `": "`).
pub fn python_json_dumps(value: &Value) -> String {
    match value {
        Value::Null => "null".to_string(),
        Value::Bool(true) => "true".to_string(),
        Value::Bool(false) => "false".to_string(),
        Value::Number(number) if number.is_f64() => number
            .as_f64()
            .map(python_float_repr)
            .unwrap_or_else(|| number.to_string()),
        Value::Number(number) => number.to_string(),
        Value::String(text) => serde_json::to_string(text).unwrap_or_else(|_| "\"\"".to_string()),
        Value::Array(items) => {
            let parts: Vec<String> = items.iter().map(python_json_dumps).collect();
            format!("[{}]", parts.join(", "))
        }
        Value::Object(map) => {
            let parts: Vec<String> = map
                .iter()
                .map(|(key, item)| {
                    format!(
                        "{}: {}",
                        serde_json::to_string(key).unwrap_or_else(|_| "\"\"".to_string()),
                        python_json_dumps(item)
                    )
                })
                .collect();
            format!("{{{}}}", parts.join(", "))
        }
    }
}

/// Python `int(value or 0)` for JSON scalar tokens.
pub fn json_int(value: Option<&Value>) -> i64 {
    let Some(value) = value else {
        return 0;
    };
    if !is_truthy(value) {
        return 0;
    }
    match value {
        Value::Number(number) => number
            .as_i64()
            .or_else(|| number.as_f64().map(|n| n as i64))
            .unwrap_or(0),
        Value::String(text) => text
            .trim()
            .parse::<i64>()
            .unwrap_or_else(|_| text.trim().parse::<f64>().map(|n| n as i64).unwrap_or(0)),
        _ => 0,
    }
}

/// Python `float(value)` for JSON scalars; `None` when conversion fails.
pub fn json_float(value: &Value) -> Option<f64> {
    match value {
        Value::Number(number) => number.as_f64(),
        Value::String(text) => text.trim().parse::<f64>().ok(),
        _ => None,
    }
}

fn load_pricing_table(env: &HashMap<String, String>) -> Vec<(String, [f64; 4])> {
    let mut table: Vec<(String, [f64; 4])> = crate::catalog::load_pricing_for_env(env)
        .into_iter()
        .collect();
    let raw = env
        .get("BELPHEGOR_MODEL_PRICING")
        .map(|value| value.trim())
        .unwrap_or("");
    if raw.is_empty() {
        return table;
    }
    let Ok(Value::Object(overrides)) = serde_json::from_str::<Value>(raw) else {
        return table;
    };
    for (key, value) in overrides {
        let Some(items) = value.as_array() else {
            continue;
        };
        if items.len() < 2 {
            continue;
        }
        let (Some(input), Some(output)) = (
            items.first().and_then(json_float),
            items.get(1).and_then(json_float),
        ) else {
            continue;
        };
        let inp = input / 1_000_000.0;
        let out = output / 1_000_000.0;
        let cr = if items.len() >= 3 {
            items[2]
                .as_f64()
                .map(|v| v / 1_000_000.0)
                .unwrap_or(inp * 0.1)
        } else {
            inp * 0.1
        };
        let cw = if items.len() >= 4 {
            items[3].as_f64().map(|v| v / 1_000_000.0).unwrap_or(0.0)
        } else {
            0.0
        };
        let normalized = key.trim().to_lowercase();
        let rates = [inp, out, cr, cw];
        if let Some(existing) = table.iter_mut().find(|(name, _)| *name == normalized) {
            existing.1 = rates;
        } else {
            table.push((normalized, rates));
        }
    }
    table
}

fn strip_variant_suffix(value: &str) -> String {
    match value.rsplit_once('#') {
        Some((prefix, _)) if !prefix.is_empty() => prefix.to_string(),
        _ => value.to_string(),
    }
}

fn strip_date_suffix(value: &str) -> String {
    // `-20\d{6}$`
    let bytes = value.as_bytes();
    if bytes.len() >= 9 {
        let tail = &value[bytes.len() - 9..];
        if tail.starts_with("-20") && tail.as_bytes()[3..].iter().all(|ch| ch.is_ascii_digit()) {
            return value[..bytes.len() - 9].to_string();
        }
    }
    value.to_string()
}

fn strip_effort_suffix(value: &str) -> String {
    for suffix in ["-minimal", "-low", "-medium", "-high", "-max"] {
        if let Some(stripped) = value.strip_suffix(suffix) {
            return stripped.to_string();
        }
    }
    value.to_string()
}

fn lookup_model_rates(model_name: &str, table: &[(String, [f64; 4])]) -> Option<[f64; 4]> {
    if model_name.is_empty() || table.is_empty() {
        return None;
    }
    let mut norm: Vec<(String, [f64; 4])> = Vec::new();
    for (key, rates) in table {
        if !norm.iter().any(|(name, _)| name == key) {
            norm.push((key.clone(), *rates));
        }
        let dashed = key.replace('.', "-");
        if !norm.iter().any(|(name, _)| name == &dashed) {
            norm.push((dashed, *rates));
        }
    }
    let m = model_name.trim().to_lowercase();
    let mut candidates = vec![m.clone()];
    if let Some((_, slug)) = m.split_once('/') {
        candidates.push(slug.to_string());
    }
    let snapshot = candidates.clone();
    for base in snapshot {
        let stripped_variant = strip_variant_suffix(&base);
        let stripped_date = strip_date_suffix(&stripped_variant);
        let stripped_effort = strip_effort_suffix(&stripped_date);
        for item in [stripped_variant, stripped_date, stripped_effort] {
            if !item.is_empty() && !candidates.contains(&item) {
                candidates.push(item);
            }
        }
    }
    for candidate in &candidates {
        for variant in [candidate.clone(), candidate.replace('.', "-")] {
            if let Some((_, rates)) = norm.iter().find(|(key, _)| *key == variant) {
                return Some(*rates);
            }
        }
    }
    // Longest boundary-aligned prefix match.
    let mut keys: Vec<&(String, [f64; 4])> = norm.iter().collect();
    keys.sort_by_key(|(key, _)| std::cmp::Reverse(key.len()));
    for candidate in &candidates {
        let normalized = candidate.replace('.', "-");
        for (key, rates) in &keys {
            if normalized.starts_with(&format!("{key}-")) {
                return Some(*rates);
            }
        }
    }
    None
}

/// `providers.pricing.estimate_model_cost_usd` (cache + overrides, no network).
pub fn estimate_model_cost_usd(usage: &ModelUsage, env: &HashMap<String, String>) -> Option<f64> {
    if let Some(reported) = usage.reported_cost_usd {
        return Some(reported);
    }
    if usage.input_tokens == 0
        && usage.output_tokens == 0
        && usage.cache_read_tokens == 0
        && usage.cache_write_tokens == 0
    {
        return Some(0.0);
    }
    let table = load_pricing_table(env);
    let [r_in, r_out, r_cr, r_cw] = lookup_model_rates(&usage.model, &table)?;
    Some(
        usage.input_tokens as f64 * r_in
            + usage.output_tokens as f64 * r_out
            + usage.cache_read_tokens as f64 * r_cr
            + usage.cache_write_tokens as f64 * r_cw,
    )
}

fn format_int_commas(value: i64) -> String {
    let negative = value < 0;
    let digits = value.unsigned_abs().to_string();
    let mut out = String::new();
    for (index, ch) in digits.chars().enumerate() {
        if index > 0 && (digits.len() - index).is_multiple_of(3) {
            out.push(',');
        }
        out.push(ch);
    }
    if negative { format!("-{out}") } else { out }
}

/// `providers.pricing.format_usage_summary`.
pub fn format_usage_summary(summary: &UsageSummary, env: &HashMap<String, String>) -> String {
    let mut rows: Vec<(bool, &ModelUsage)> = Vec::new();
    for usage in &summary.models {
        rows.push((false, usage));
    }
    for usage in &summary.subagent_models {
        rows.push((true, usage));
    }
    if rows.is_empty() && summary.primary_cost_usd().is_none() {
        return String::new();
    }
    let cost_str = match summary.primary_cost_usd() {
        Some(cost) => {
            let prefix = if summary.reported_cost_usd.is_some() {
                ""
            } else {
                "~"
            };
            if cost < 0.10 {
                format!("**{prefix}${cost:.4}**")
            } else {
                format!("**{prefix}${cost:.2}**")
            }
        }
        None => "**unknown**".to_string(),
    };
    let note = if summary.cost_note.is_empty() {
        String::new()
    } else {
        format!(" _{}_", summary.cost_note)
    };
    let tot_in: i64 = rows.iter().map(|(_, u)| u.input_tokens).sum();
    let tot_cr: i64 = rows.iter().map(|(_, u)| u.cache_read_tokens).sum();
    let tot_cw: i64 = rows.iter().map(|(_, u)| u.cache_write_tokens).sum();
    let tot_out: i64 = rows.iter().map(|(_, u)| u.output_tokens).sum();
    let mut tok_parts = vec![format!("{} in", format_int_commas(tot_in))];
    if tot_cr != 0 {
        tok_parts.push(format!("{} cache-read", format_int_commas(tot_cr)));
    }
    if tot_cw != 0 {
        tok_parts.push(format!("{} cache-write", format_int_commas(tot_cw)));
    }
    tok_parts.push(format!("{} out", format_int_commas(tot_out)));
    let mut lines = vec![format!(
        "💰 **Estimated Cost:** {cost_str} ({}){note}",
        tok_parts.join(", ")
    )];
    for (is_sub, usage) in rows {
        let tag = if is_sub {
            format!("subagent `{}`", usage.model)
        } else {
            format!("`{}`", usage.model)
        };
        let mc_str = match estimate_model_cost_usd(usage, env) {
            Some(mc) => format!(" (~${mc:.4})"),
            None => String::new(),
        };
        let mut parts = vec![format!("{} in", format_int_commas(usage.input_tokens))];
        if usage.cache_read_tokens != 0 {
            parts.push(format!(
                "{} cache-read",
                format_int_commas(usage.cache_read_tokens)
            ));
        }
        if usage.cache_write_tokens != 0 {
            parts.push(format!(
                "{} cache-write",
                format_int_commas(usage.cache_write_tokens)
            ));
        }
        parts.push(format!("{} out", format_int_commas(usage.output_tokens)));
        lines.push(format!("- {tag}: {}{mc_str}", parts.join(", ")));
    }
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const EXPECTED_SHARED_KEYS: &[&str] = &[
        "PLANKA_API_KEY",
        "PLANKA_BOT_API_KEY",
        "PLANKA_DB_PASSWORD",
        "PLANKA_SECRET_KEY",
        "PLANKA_ADMIN_PASSWORD",
        "WEBHOOK_SECRET",
        "BOT_TOKEN",
        "BOT_PASSWORD",
        "CLAUDE_OAUTH_TOKEN",
        "TEAMS_WEBHOOK_URL",
        "OPENROUTER_API_KEY",
    ];

    #[test]
    fn secret_key_sets_match_expected() {
        for key in COMMON_SECRET_KEYS {
            assert!(EXPECTED_SHARED_KEYS.contains(key) || *key == "VIKUNJA_TOKEN");
        }
        assert!(CLAUDE_SECRET_KEYS.contains(&"VIKUNJA_TOKEN"));
        assert!(OPENCODE_SECRET_KEYS.contains(&"VIKUNJA_TOKEN"));
        assert_eq!(CLAUDE_SECRET_KEYS, COMMON_SECRET_KEYS);
        assert_eq!(OPENCODE_SECRET_KEYS, COMMON_SECRET_KEYS);
    }

    #[test]
    fn parse_json_line_behavior() {
        assert_eq!(parse_json_line("{\"a\": 1}"), Some(json!({"a": 1})));
        assert_eq!(
            parse_json_line("  {\"b\": [1, 2], \"c\": null}  "),
            Some(json!({"b": [1, 2], "c": null}))
        );
        assert_eq!(parse_json_line("{}"), Some(json!({})));
        for raw in [
            "not json", "{\"a\": ", "", "   ", "[1, 2]", "\"text\"", "42", "true", "null",
        ] {
            assert!(parse_json_line(raw).is_none(), "raw={raw}");
        }
    }

    #[test]
    fn format_tool_call_forms() {
        assert_eq!(format_tool_call("X", "y", false), "- X: y");
        assert_eq!(format_tool_call("X", "y", true), "- X [ERROR/DENIED]: y");
        assert_eq!(format_tool_call("Read", "", false), "- Read: ");
    }

    #[test]
    fn iter_jsonl_lines_skips_malformed_and_non_objects() {
        let lines = vec![
            "{\"a\": 1}",
            "not json",
            "[1, 2]",
            "",
            "\"text\"",
            "{\"b\": 2}",
            "42",
        ];
        let values: Vec<Value> = iter_jsonl_lines(lines).collect();
        assert_eq!(values, vec![json!({"a": 1}), json!({"b": 2})]);
        let empty: Vec<Value> = iter_jsonl_lines(Vec::<String>::new()).collect();
        assert!(empty.is_empty());
    }

    #[test]
    fn describe_step_and_tool() {
        assert_eq!(describe_step("bash", Some("cargo test")), "Run: cargo test");
        assert_eq!(describe_step("Read", None), "Read");
        assert_eq!(
            describe_step("", Some("  hello   world  ")),
            "Step: hello world"
        );
        assert_eq!(
            describe_step_limit("bash", Some(&"x".repeat(100)), 80),
            format!("Run: {}", "x".repeat(80))
        );
        assert_eq!(
            describe_tool("webfetch", Some("https://example.com")),
            "Fetch: https://example.com"
        );
    }

    #[test]
    fn subagent_label_role_desc_and_160_cap() {
        assert_eq!(
            subagent_label("explore", "Explore repo"),
            "[subagent] explore · Explore repo"
        );
        assert_eq!(subagent_label("", ""), "[subagent] subagent");
        assert_eq!(subagent_label("Explore", "explore"), "[subagent] Explore");
        let long = "z".repeat(300);
        let label = subagent_label("reviewer", &long);
        assert_eq!(label.chars().count(), 160);
        assert!(label.starts_with("[subagent] reviewer · "));
    }

    #[test]
    fn uuid_and_base64_and_token() {
        let id = uuid4();
        assert_eq!(id.len(), 36);
        assert_eq!(&id[14..15], "4");
        assert!(["8", "9", "a", "b"].contains(&&id[19..20]));
        assert_ne!(uuid4(), id);
        assert_eq!(base64_encode(b"opencode:pw"), "b3BlbmNvZGU6cHc=");
        assert_eq!(base64_encode(b"f"), "Zg==");
        assert_eq!(base64_encode(b"fo"), "Zm8=");
        assert_eq!(base64_urlsafe_nopad(&[0xfb, 0xff]), "-_8");
        let token = token_urlsafe(24);
        assert_eq!(token.len(), 32);
        assert!(!token.contains('='));
        assert!(
            token
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
        );
    }

    #[test]
    fn model_candidates_and_fallback_detection() {
        let defaults = vec!["m1".to_string(), "m2".to_string()];
        assert_eq!(
            resolve_model_candidates(Some("override,m1"), &defaults, false),
            vec![
                Some("override".to_string()),
                Some("m1".to_string()),
                Some("m2".to_string())
            ]
        );
        assert_eq!(resolve_model_candidates(None, &[], false), vec![None]);
        assert_eq!(
            resolve_model_candidates(Some("x"), &[], true),
            vec![Some("x".to_string()), None]
        );
        assert!(is_model_fallback_error(Some("HTTP 429 rate limit")));
        assert!(is_model_fallback_error(Some("model_not_found")));
        assert!(is_model_fallback_error(Some("payment required")));
        assert!(!is_model_fallback_error(Some("all good")));
        assert!(!is_model_fallback_error(None));
    }

    #[test]
    fn lookup_model_rates_strips_variant_suffix() {
        let table = vec![
            ("claude-x".to_string(), [3.0e-6, 4.0e-6, 0.0, 0.0]),
            (
                "anthropic/claude-sonnet-4.6".to_string(),
                [1.5e-6, 7.5e-6, 0.0, 0.0],
            ),
        ];
        assert_eq!(
            lookup_model_rates("claude-x#high", &table),
            Some([3.0e-6, 4.0e-6, 0.0, 0.0])
        );
        assert_eq!(
            lookup_model_rates("openrouter/anthropic/claude-sonnet-4.6#high", &table),
            Some([1.5e-6, 7.5e-6, 0.0, 0.0])
        );
    }

    #[test]
    fn extract_result_text_handles_strings_and_blocks() {
        assert_eq!(extract_result_text(&json!("  hello  ")), "hello");
        assert_eq!(
            extract_result_text(&json!([{"type": "text", "text": "a"}, "b", {"type": "image"}])),
            "a\nb"
        );
        assert_eq!(extract_result_text(&json!(null)), "");
    }
}
