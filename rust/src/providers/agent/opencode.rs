//! Host-mode OpenCode CLI provider, mirroring `providers/opencode.py`
//! (command/config construction, JSONL task streaming, complete-event live
//! transcript, tool-call extraction). Audits/usage extraction are
//! intentionally out of scope.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{Map, Value, json};

use crate::live_transcript::{LiveSession, LiveTranscriptStore, global_store};
use crate::process::{ProcRegistry, StreamSpec, spawn_stream};
use crate::providers::common::{
    AgentError, AgentResult, AuditProvider, ModelUsage, OPENCODE_SECRET_KEYS, ProgressCallback,
    REVIEWER_INSTRUCTIONS, RunTaskRequest, SUBTASK_LIST, SessionIdCallback, SubagentAudit,
    SubtaskCallback, UsageSummary, collapse_whitespace, describe_tool, estimate_model_cost_usd,
    exit_code, filter_secret_keys, first_truthy, is_model_fallback_error, is_truthy, iter_jsonl,
    json_int, parse_json_line, parse_model_list, py_str, resolve_model_candidates,
    spawn_progress_ticker, subagent_label as common_subagent_label, tail_chars, truncate_chars,
    truthy_str, which,
};

pub const DEFAULT_TASK_PERMISSION_KEY: &str = "*";

pub const TASK_PERMISSION_CONFIG: &str = r#"{"$schema":"https://opencode.ai/config.json","permission":{"*":"allow","webfetch":"allow","websearch":"allow"},"providers":{"openrouter":{"models":{"deepseek/deepseek-v4.1-flash":{"body":{"provider":{"zdr":true}}}}}}}"#;

pub const AUDIT_PERMISSION_CONFIG: &str = r#"{"$schema":"https://opencode.ai/config.json","permission":{"*":"deny","read":"allow","glob":"allow","grep":"allow","list":"allow"}}"#;

pub const REVIEWER_PERMISSION: &[(&str, &str)] = &[
    ("*", "deny"),
    ("read", "allow"),
    ("glob", "allow"),
    ("grep", "allow"),
    ("list", "allow"),
];

pub const WORKER_AGENTS: &[&str] = &["general", "explore"];
pub const SUBAGENT_TOOL_NAMES: &[&str] = &["task", "subagent"];

fn default_task_permission() -> Map<String, Value> {
    let mut map = Map::new();
    map.insert("*".into(), json!("allow"));
    map.insert("webfetch".into(), json!("allow"));
    map.insert("websearch".into(), json!("allow"));
    map
}

fn reviewer_permission() -> Map<String, Value> {
    let mut map = Map::new();
    for (key, value) in REVIEWER_PERMISSION {
        map.insert((*key).into(), json!(value));
    }
    map
}

pub fn is_subagent_tool(tool_name: &str) -> bool {
    let lowered = tool_name.trim().to_lowercase();
    SUBAGENT_TOOL_NAMES.contains(&lowered.as_str())
}

fn map_string(map: &Map<String, Value>, key: &str) -> String {
    map.get(key)
        .filter(|value| is_truthy(value))
        .map(py_str)
        .unwrap_or_default()
}

/// OpenCode `_subagent_label(inp)` for a JSON object input.
pub fn subagent_label(inp: &Value) -> String {
    let empty = Map::new();
    let map = inp.as_object().unwrap_or(&empty);
    let stype = first_truthy(map, &["subagent_type", "agent"])
        .unwrap_or_default()
        .trim()
        .to_string();
    let desc = map_string(map, "description").trim().to_string();
    let role = if !stype.is_empty() {
        stype
    } else if !desc.is_empty() {
        desc.clone()
    } else {
        "subagent".to_string()
    };
    common_subagent_label(&role, &desc)
}

/// Strip OpenCode's `openrouter/` routing prefix.
pub fn normalize_model_label(model: Option<&str>) -> Option<String> {
    let model = model?.trim();
    let lower = model.to_lowercase();
    let stripped = if lower.starts_with("openrouter/") {
        &model["openrouter/".len()..]
    } else {
        model
    };
    if stripped.is_empty() {
        None
    } else {
        Some(stripped.to_string())
    }
}

fn describe_opencode_tool(tool_name: &str, state: &Map<String, Value>) -> String {
    let title = map_string(state, "title").trim().to_string();
    if !title.is_empty() {
        return truncate_chars(&collapse_whitespace(&title), 80);
    }
    let detail = state
        .get("input")
        .and_then(Value::as_object)
        .and_then(|input| {
            first_truthy(
                input,
                &[
                    "description",
                    "command",
                    "filePath",
                    "file_path",
                    "path",
                    "pattern",
                    "url",
                ],
            )
        })
        .unwrap_or_default();
    describe_tool(tool_name, Some(&detail))
}

/// Map complete `opencode run --format json` parts onto `LiveTranscriptStore`.
struct OpenCodeStreamTracker {
    store: Option<Arc<LiveTranscriptStore>>,
    card_id: Option<String>,
    session_id: Option<String>,
    session: Option<Arc<LiveSession>>,
    anon: usize,
}

impl OpenCodeStreamTracker {
    fn new(store: Option<Arc<LiveTranscriptStore>>, card_id: Option<&str>) -> Self {
        Self {
            store,
            card_id: card_id.map(str::to_string),
            session_id: None,
            session: None,
            anon: 0,
        }
    }

    fn begin(&mut self, session_id: &str) {
        let sid = session_id.trim();
        if sid.is_empty() || self.session_id.as_deref() == Some(sid) {
            return;
        }
        self.session_id = Some(sid.to_string());
        self.session = self
            .store
            .as_ref()
            .map(|store| store.begin(sid, Some(sid), self.card_id.as_deref(), "opencode"));
    }

    #[allow(clippy::too_many_arguments)]
    fn append(
        &mut self,
        key_prefix: &str,
        part: &Map<String, Value>,
        id_keys: &[&str],
        kind: &str,
        text: &str,
        summary: Option<&str>,
        tool: Option<&str>,
        status: &str,
        done: bool,
    ) {
        let (Some(session), Some(session_id)) = (&self.session, &self.session_id) else {
            return;
        };
        let mut id = String::new();
        for key in id_keys {
            id = map_string(part, key);
            if !id.is_empty() {
                break;
            }
        }
        let key = if id.is_empty() {
            self.anon += 1;
            format!("{key_prefix}:anon:{}", self.anon)
        } else {
            format!("{key_prefix}:{id}")
        };
        session.append(
            session_id,
            &key,
            kind,
            "",
            Some(text),
            if kind == "tool" { "tool" } else { "assistant" },
            summary,
            tool,
            Some(status),
            None,
            Some(done),
            true,
        );
    }
}

fn find_ascii_case_insensitive(haystack: &str, needle: &str) -> Option<usize> {
    let hay = haystack.as_bytes();
    let target = needle.as_bytes();
    if target.is_empty() || hay.len() < target.len() {
        return None;
    }
    hay.windows(target.len())
        .position(|window| window.eq_ignore_ascii_case(target))
}

/// Format an OpenCode error detail (including headless permission guidance).
pub fn format_error_message(detail: &str) -> String {
    const PREFIX: &str = "Cancelled a request for input this run cannot answer:";
    if let Some(index) = find_ascii_case_insensitive(detail, PREFIX) {
        let after = &detail[index + PREFIX.len()..];
        let mut chars = after.chars().peekable();
        while let Some(ch) = chars.peek() {
            if ch.is_whitespace() {
                chars.next();
            } else {
                break;
            }
        }
        let rest: String = chars.take_while(|ch| *ch != '\n').collect();
        let tool = rest.trim();
        if !tool.is_empty() {
            return format!(
                "⚠️ Blocked: the agent asked for interactive permission for `{tool}`. Headless runs cannot answer permission prompts. Allow it in the OpenCode config (for example `permission.webfetch`/`permission.websearch` = allow) or continue without that tool."
            );
        }
    }
    format!("⚠️ OpenCode ended with error:\n\n{detail}")
}

fn extract_error_text(ev: &Value) -> String {
    if let Some(err) = ev.get("error") {
        if let Value::Object(map) = err {
            if let Some(data) = map.get("data").and_then(Value::as_object)
                && let Some(message) = data.get("message").filter(|v| is_truthy(v))
            {
                return py_str(message);
            }
            if let Some(found) = first_truthy(map, &["message", "name", "detail"]) {
                return found;
            }
            return serde_json::to_string(err).unwrap_or_else(|_| py_str(err));
        }
        if let Value::String(text) = err
            && !text.trim().is_empty()
        {
            return text.trim().to_string();
        }
    }
    for key in ["message", "detail"] {
        if let Some(found) = ev.get(key).filter(|v| is_truthy(v)) {
            return py_str(found);
        }
    }
    "OpenCode returned an error event".to_string()
}

/// `_STATUS_LINE_RE`: a `STATUS:` control line at the start of any line.
pub fn status_line_matches(text: &str) -> bool {
    for line in text.lines() {
        let trimmed = line.trim_start();
        let mut chars = trimmed.chars().peekable();
        while matches!(chars.peek(), Some('*' | '_' | '`' | '"' | '\'' | '>' | '#')) {
            chars.next();
        }
        while chars.peek().is_some_and(|ch| ch.is_whitespace()) {
            chars.next();
        }
        let rest: String = chars.collect();
        if rest.len() < 6 || !rest.as_bytes()[..6].eq_ignore_ascii_case(b"STATUS") {
            continue;
        }
        let after = &rest[6..];
        let after = after.trim_start();
        if after.starts_with(':') {
            return true;
        }
    }
    false
}

/// Request for [`OpenCodeAgent::run_streaming`].
pub struct OpenCodeStreamRequest {
    pub cmd: Vec<String>,
    pub cwd: PathBuf,
    pub source_roots: Vec<PathBuf>,
    pub readonly_roots: Vec<PathBuf>,
    pub env: HashMap<String, String>,
    pub timeout: Duration,
    pub procs: Option<Arc<ProcRegistry>>,
    pub on_progress: Option<ProgressCallback>,
    pub on_session_id: Option<SessionIdCallback>,
    pub on_subtask: Option<SubtaskCallback>,
    pub log_dir: Option<PathBuf>,
    pub known_session_id: Option<String>,
    pub default_model: Option<String>,
    pub card_id: Option<String>,
    pub live_store: Option<Arc<LiveTranscriptStore>>,
}

impl OpenCodeStreamRequest {
    pub fn new(
        cmd: Vec<String>,
        cwd: impl Into<PathBuf>,
        env: HashMap<String, String>,
        timeout: Duration,
    ) -> Self {
        Self {
            cmd,
            cwd: cwd.into(),
            source_roots: Vec::new(),
            readonly_roots: Vec::new(),
            env,
            timeout,
            procs: None,
            on_progress: None,
            on_session_id: None,
            on_subtask: None,
            log_dir: None,
            known_session_id: None,
            default_model: None,
            card_id: None,
            live_store: None,
        }
    }
}

/// Host-mode OpenCode provider.
#[derive(Clone, Debug)]
pub struct OpenCodeAgent {
    pub opencode_bin: String,
    pub models: Vec<String>,
    pub model: Option<String>,
    pub agent_name: Option<String>,
    pub auditor_models: Vec<String>,
    pub auditor_model: Option<String>,
    pub worker_model: Option<String>,
    pub researcher_model: Option<String>,
    pub integrator_model: Option<String>,
    pub reviewer_model: Option<String>,
    pub base_env: HashMap<String, String>,
    pub config_env: HashMap<String, String>,
}

impl OpenCodeAgent {
    pub fn new(opencode_bin: impl Into<String>, base_env: HashMap<String, String>) -> Self {
        let config_env = base_env.clone();
        let base_env = filter_secret_keys(&base_env, OPENCODE_SECRET_KEYS);
        Self {
            opencode_bin: opencode_bin.into(),
            models: Vec::new(),
            model: None,
            agent_name: None,
            auditor_models: Vec::new(),
            auditor_model: None,
            worker_model: None,
            researcher_model: None,
            integrator_model: None,
            reviewer_model: None,
            base_env,
            config_env,
        }
    }

    pub fn from_env(env: &HashMap<String, String>) -> Self {
        let mut base: HashMap<String, String> = std::env::vars().collect();
        // Runtime env carries TOML-derived sandbox settings plus test HOME/temp
        // overrides; keep this list narrow so config secrets stay out of the CLI.
        for key in [
            "OPENCODE_CONFIG",
            "OPENCODE_CONFIG_CONTENT",
            "BELPHEGOR_SANDBOX_ENABLED",
            "BELPHEGOR_SANDBOX_EXTRA_PATHS",
            "BELPHEGOR_REPOS_ROOT",
            "HOME",
            "PATH",
            "TMPDIR",
            "TMP",
            "TEMP",
            "CARGO_HOME",
            "CARGO_TARGET_DIR",
            "NPM_CONFIG_CACHE",
            "UV_CACHE_DIR",
            "XDG_CACHE_HOME",
        ] {
            if let Some(value) = env.get(key).filter(|value| !value.is_empty()) {
                base.insert(key.to_string(), value.clone());
            }
        }
        let base = filter_secret_keys(&base, OPENCODE_SECRET_KEYS);
        let opencode_bin = env
            .get("BELPHEGOR_OPENCODE_BIN")
            .filter(|value| !value.is_empty())
            .cloned()
            .or_else(|| which("opencode"))
            .unwrap_or_else(|| "opencode".to_string());
        let models = parse_model_list(env.get("BELPHEGOR_OPENCODE_MODEL").map(String::as_str));
        let model = models.first().cloned();
        let auditor_models = {
            let explicit = parse_model_list(env.get("BELPHEGOR_AUDITOR_MODEL").map(String::as_str));
            if explicit.is_empty() {
                models.clone()
            } else {
                explicit
            }
        };
        let auditor_model = auditor_models.first().cloned();
        let single = |key: &str| {
            parse_model_list(env.get(key).map(String::as_str))
                .into_iter()
                .next()
        };
        let worker_model = single("BELPHEGOR_WORKER_MODEL");
        let researcher_model =
            single("BELPHEGOR_RESEARCHER_MODEL").or_else(|| worker_model.clone());
        let integrator_model =
            single("BELPHEGOR_INTEGRATOR_MODEL").or_else(|| worker_model.clone());
        let reviewer_model = single("BELPHEGOR_REVIEWER_MODEL").or_else(|| worker_model.clone());
        let mut agent = Self::new(opencode_bin, base);
        agent.model = model;
        agent.models = models;
        agent.agent_name = env
            .get("BELPHEGOR_OPENCODE_AGENT")
            .filter(|value| !value.is_empty())
            .cloned();
        agent.auditor_models = auditor_models;
        agent.auditor_model = auditor_model;
        agent.worker_model = worker_model;
        agent.researcher_model = researcher_model;
        agent.integrator_model = integrator_model;
        agent.reviewer_model = reviewer_model;
        agent.config_env = env.clone();
        agent
    }

    pub fn executables(&self) -> Vec<String> {
        vec![self.opencode_bin.clone()]
    }

    /// Merge model pins and the role subagents into a config object.
    pub fn config_content(&self, base: &Value) -> String {
        let mut cfg = base.as_object().cloned().unwrap_or_default();
        let mut agents = cfg
            .get("agents")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let merge_agent =
            |agents: &mut Map<String, Value>, name: &str, updates: Map<String, Value>| {
                let mut merged = agents
                    .get(name)
                    .and_then(Value::as_object)
                    .cloned()
                    .unwrap_or_default();
                merged.extend(updates);
                agents.insert(name.to_string(), Value::Object(merged));
            };
        let researcher_model = self
            .researcher_model
            .as_ref()
            .or(self.worker_model.as_ref());
        let integrator_model = self
            .integrator_model
            .as_ref()
            .or(self.worker_model.as_ref());
        let reviewer_model = self.reviewer_model.as_ref().or(self.worker_model.as_ref());
        let read_only_permission = Value::Object(reviewer_permission());
        for (name, description, prompt, permission, model) in [
            (
                "researcher",
                "Read-only codebase researcher for exploration and investigation",
                "Explore the codebase using only read-only tools and report findings.",
                Some(read_only_permission.clone()),
                researcher_model,
            ),
            (
                "worker",
                "Worker subagent for scoped implementation tasks",
                "Complete the assigned implementation task using all available tools. Do not commit or push.",
                None,
                self.worker_model.as_ref(),
            ),
            (
                "integrator",
                "Integrator subagent for applying combined changes and running final checks",
                "Integrate the workstream results, resolve shared files, run the relevant checks, and make the single commit. Do not push.",
                None,
                integrator_model,
            ),
        ] {
            let mut updates = Map::new();
            updates.insert("description".into(), json!(description));
            updates.insert("mode".into(), json!("subagent"));
            updates.insert("prompt".into(), json!(prompt));
            if let Some(permission) = permission {
                updates.insert("permission".into(), permission);
            }
            if let Some(model) = model {
                updates.insert("model".into(), json!(model));
            }
            merge_agent(&mut agents, name, updates);
        }
        let mut reviewer = Map::new();
        reviewer.insert(
            "description".into(),
            json!("Independent read-only reviewer for diffs and test results"),
        );
        reviewer.insert("mode".into(), json!("subagent"));
        reviewer.insert("prompt".into(), json!(REVIEWER_INSTRUCTIONS.trim()));
        reviewer.insert("permission".into(), read_only_permission);
        if let Some(reviewer_model) = reviewer_model {
            reviewer.insert("model".into(), json!(reviewer_model));
        }
        merge_agent(&mut agents, "reviewer", reviewer);
        if let Some(worker_model) = self.worker_model.as_ref() {
            let mut updates = Map::new();
            updates.insert("model".into(), json!(worker_model));
            merge_agent(&mut agents, "general", updates);
        }
        if let Some(researcher_model) = researcher_model {
            let mut updates = Map::new();
            updates.insert("model".into(), json!(researcher_model));
            merge_agent(&mut agents, "explore", updates);
        }
        cfg.insert("agents".into(), Value::Object(agents));
        serde_json::to_string(&Value::Object(cfg)).unwrap_or_else(|_| "{}".to_string())
    }

    pub fn config_content_str(&self, base: &str) -> String {
        let value = parse_json_line(base).unwrap_or_else(|| json!({}));
        self.config_content(&value)
    }

    /// `_task_config_content`: merge task permissions + agent pins safely.
    pub fn task_config_content(&self, existing: Option<&str>) -> String {
        if let Some(existing) = existing.filter(|value| !value.is_empty())
            && let Ok(Value::Object(mut cfg)) = serde_json::from_str::<Value>(existing)
        {
            match cfg.get("permission") {
                None | Some(Value::Null) => {
                    cfg.insert(
                        "permission".into(),
                        Value::Object(default_task_permission()),
                    );
                }
                Some(Value::Object(permission)) => {
                    let mut permission = permission.clone();
                    if permission.get("*").and_then(Value::as_str) != Some("deny") {
                        for (tool, value) in default_task_permission() {
                            permission.entry(tool).or_insert(value);
                        }
                    }
                    cfg.insert("permission".into(), Value::Object(permission));
                }
                Some(_) => {}
            }
            return self.config_content(&Value::Object(cfg));
        }
        let base = parse_json_line(TASK_PERMISSION_CONFIG).unwrap_or_else(|| json!({}));
        self.config_content(&base)
    }

    pub fn build_cmd(
        &self,
        prompt: &str,
        session_id: Option<&str>,
        resume: bool,
        model: Option<&str>,
        agent_name: Option<&str>,
    ) -> Vec<String> {
        let mut cmd = vec![self.opencode_bin.clone(), "run".into()];
        cmd.push("--standalone".into());
        cmd.push("--format".into());
        cmd.push("json".into());
        if resume && let Some(session_id) = session_id.filter(|id| !id.is_empty()) {
            cmd.push("--session".into());
            cmd.push(session_id.to_string());
        }
        if let Some(model) = model.filter(|model| !model.is_empty()) {
            cmd.push("--model".into());
            cmd.push(model.to_string());
        }
        if let Some(agent_name) = agent_name.filter(|name| !name.is_empty()) {
            cmd.push("--agent".into());
            cmd.push(agent_name.to_string());
        }
        cmd.push(prompt.to_string());
        cmd
    }

    fn open_log(log_dir: Option<&Path>, sid: &str) -> Option<File> {
        if sid.is_empty() {
            return None;
        }
        let dir = log_dir?;
        let _ = fs::create_dir_all(dir);
        OpenOptions::new()
            .create(true)
            .append(true)
            .open(dir.join(format!("{sid}.jsonl")))
            .ok()
    }

    pub fn run_streaming(&self, req: OpenCodeStreamRequest) -> Result<AgentResult, AgentError> {
        let mut session_id = req
            .known_session_id
            .clone()
            .filter(|value| !value.is_empty());
        let mut log_file = session_id
            .as_deref()
            .and_then(|sid| Self::open_log(req.log_dir.as_deref(), sid));
        let mut tracker =
            OpenCodeStreamTracker::new(req.live_store.clone(), req.card_id.as_deref());
        if let Some(sid) = session_id.as_deref() {
            tracker.begin(sid);
        }

        let spec = StreamSpec {
            cmd: req.cmd.clone(),
            cwd: req.cwd.clone(),
            env: req.env.clone(),
            timeout: req.timeout,
            card_id: req.card_id.clone(),
            container: None,
            stdin_text: None,
            source_roots: req.source_roots.clone(),
            readonly_roots: req.readonly_roots.clone(),
        };
        let mut sp =
            spawn_stream(spec, req.procs.clone()).map_err(|e| AgentError::Other(e.to_string()))?;

        let steps = Arc::new(AtomicU64::new(0));
        let last_step = Arc::new(Mutex::new(None::<String>));
        let ticker = req.on_progress.clone().map(|callback| {
            spawn_progress_ticker(
                move |elapsed, current_steps, last| callback(elapsed, current_steps, last),
                Arc::clone(&steps),
                Arc::clone(&last_step),
                "working…",
            )
        });

        let mut step_idx: i64 = 0;
        let mut step_texts: BTreeMap<i64, Vec<String>> = BTreeMap::new();
        let mut last_text_step: Option<i64> = None;
        let mut all_texts: Vec<String> = Vec::new();
        let mut errors: Vec<String> = Vec::new();
        let mut detected_model: Option<String> = None;
        let mut saw_event = false;

        let read_result: std::io::Result<()> = (|| {
            let Some(stdout) = sp.stdout() else {
                return Ok(());
            };
            let mut reader = BufReader::new(stdout);
            let mut buffer = Vec::new();
            loop {
                buffer.clear();
                let read = reader.read_until(b'\n', &mut buffer)?;
                if read == 0 {
                    break;
                }
                let raw = String::from_utf8_lossy(&buffer);
                let line = raw.trim();
                if line.is_empty() {
                    continue;
                }
                let Some(ev) = parse_json_line(line) else {
                    continue;
                };
                saw_event = true;

                let sid_value = ev
                    .get("sessionID")
                    .filter(|v| is_truthy(v))
                    .or_else(|| ev.get("session_id").filter(|v| is_truthy(v)));
                if let Some(sid_value) = sid_value {
                    let sid = py_str(sid_value);
                    if !sid.is_empty() {
                        tracker.begin(&sid);
                    }
                    if !sid.is_empty() && session_id.is_none() {
                        session_id = Some(sid.clone());
                        if log_file.is_none() {
                            log_file = Self::open_log(req.log_dir.as_deref(), &sid);
                        }
                        if let Some(callback) = &req.on_session_id {
                            callback(&sid);
                        }
                    } else if log_file.is_none() {
                        log_file = Self::open_log(req.log_dir.as_deref(), &sid);
                    }
                }
                if let Some(file) = log_file.as_mut() {
                    let _ = writeln!(file, "{line}");
                    let _ = file.flush();
                }

                let ev_type = ev
                    .get("type")
                    .map(py_str)
                    .unwrap_or_default()
                    .trim()
                    .to_lowercase();
                let empty = Map::new();
                let part = ev.get("part").and_then(Value::as_object).unwrap_or(&empty);

                for candidate in [
                    part.get("modelID"),
                    part.get("model"),
                    ev.get("modelID"),
                    ev.get("model"),
                ] {
                    if let Some(text) = candidate.and_then(Value::as_str) {
                        let trimmed = text.trim();
                        if !trimmed.is_empty() {
                            detected_model = Some(trimmed.to_string());
                            break;
                        }
                    }
                }

                match ev_type.as_str() {
                    "step_start" => {
                        step_idx += 1;
                    }
                    "text" => {
                        if let Some(text) = part.get("text").and_then(Value::as_str)
                            && !text.is_empty()
                        {
                            step_texts
                                .entry(step_idx)
                                .or_default()
                                .push(text.to_string());
                            all_texts.push(text.to_string());
                            if !text.trim().is_empty() {
                                last_text_step = Some(step_idx);
                            }
                            tracker.append(
                                "text",
                                part,
                                &["id"],
                                "text",
                                text,
                                None,
                                None,
                                "completed",
                                true,
                            );
                        }
                    }
                    "tool_use" => {
                        steps.fetch_add(1, Ordering::SeqCst);
                        let tool_name = first_truthy(part, &["tool", "name"])
                            .unwrap_or_else(|| "tool".to_string())
                            .trim()
                            .to_string();
                        let empty_state = Map::new();
                        let state = part
                            .get("state")
                            .and_then(Value::as_object)
                            .unwrap_or(&empty_state);
                        let described = describe_opencode_tool(&tool_name, state);
                        *last_step.lock().unwrap() = Some(described.clone());
                        let status = map_string(state, "status").trim().to_lowercase();
                        let status = if status.is_empty() {
                            "completed".to_string()
                        } else {
                            status
                        };
                        let done = status == "completed" || status == "done";
                        let output_text = match state.get("output") {
                            Some(Value::String(text)) => text.clone(),
                            Some(Value::Null) | None => String::new(),
                            Some(other) => serde_json::to_string(other).unwrap_or_default(),
                        };
                        let summary = if described.is_empty() {
                            None
                        } else {
                            Some(format!("{tool_name}: {described}"))
                        };
                        tracker.append(
                            "tool",
                            part,
                            &["callID", "id"],
                            "tool",
                            &output_text,
                            summary.as_deref(),
                            Some(&tool_name),
                            &status,
                            done,
                        );
                        let empty_input = Map::new();
                        let inp = state
                            .get("input")
                            .and_then(Value::as_object)
                            .unwrap_or(&empty_input);
                        let tlow = tool_name.to_lowercase();
                        if SUBAGENT_TOOL_NAMES.contains(&tlow.as_str()) {
                            let label = subagent_label(&Value::Object(inp.clone()));
                            let emit = |done_flag: bool| {
                                if !label.is_empty()
                                    && let Some(callback) = &req.on_subtask
                                {
                                    callback(SUBTASK_LIST, &label, done_flag);
                                }
                            };
                            emit(false);
                            if done {
                                emit(true);
                            }
                        } else if tlow == "todowrite"
                            && let Some(Value::Array(todos)) = inp.get("todos")
                        {
                            for todo in todos {
                                let Some(todo) = todo.as_object() else {
                                    continue;
                                };
                                let content = map_string(todo, "content").trim().to_string();
                                if content.is_empty() {
                                    continue;
                                }
                                let istatus = map_string(todo, "status").to_lowercase();
                                let completed = istatus == "completed" || istatus == "done";
                                let label = truncate_chars(&content, 160);
                                if let Some(callback) = &req.on_subtask {
                                    callback(SUBTASK_LIST, &label, completed);
                                }
                            }
                        }
                    }
                    "error" => {
                        errors.push(extract_error_text(&ev));
                    }
                    _ => {}
                }
            }
            Ok(())
        })();
        drop(ticker);
        drop(log_file);
        let wait_result = sp.wait();
        if let Err(error) = read_result {
            return Err(AgentError::Other(error.to_string()));
        }
        let status = wait_result.map_err(|e| AgentError::Other(e.to_string()))?;

        if sp.timed_out() {
            return Err(AgentError::Timeout {
                timeout: req.timeout,
            });
        }

        let exit = exit_code(&status);
        let model_label = normalize_model_label(
            detected_model
                .as_deref()
                .or(req.default_model.as_deref())
                .or(self.model.as_deref()),
        );

        if !saw_event && exit != 0 {
            let stderr = sp.read_stderr();
            let stderr_tail = tail_chars(&stderr, 2000).trim().to_string();
            return Ok(AgentResult::error(
                format!("⚠️ OpenCode failed (exit {exit}):\n\n```\n{stderr_tail}\n```"),
                session_id,
                model_label,
            ));
        }

        let final_step_text = match last_text_step {
            Some(index) => step_texts
                .get(&index)
                .map(|parts| parts.concat().trim().to_string())
                .unwrap_or_default(),
            None => String::new(),
        };
        let status_steps: Vec<String> = step_texts
            .values()
            .map(|parts| parts.concat().trim().to_string())
            .filter(|text| !text.is_empty() && status_line_matches(text))
            .collect();
        let text = if final_step_text.is_empty() {
            all_texts.concat().trim().to_string()
        } else if status_line_matches(&final_step_text) {
            status_steps
                .into_iter()
                .max_by_key(|text| text.len())
                .unwrap_or_else(|| final_step_text.clone())
        } else {
            final_step_text
        };

        if !errors.is_empty() {
            let detail = errors.join("\n");
            return Ok(AgentResult::error(
                format_error_message(&detail),
                session_id,
                model_label,
            ));
        }
        if exit != 0 && text.is_empty() {
            let stderr = sp.read_stderr();
            let stderr_tail = tail_chars(&stderr, 2000).trim().to_string();
            return Ok(AgentResult::error(
                format!("⚠️ OpenCode failed (exit {exit}):\n\n```\n{stderr_tail}\n```"),
                session_id,
                model_label,
            ));
        }
        Ok(AgentResult::new(
            if text.is_empty() {
                "(no output)"
            } else {
                &text
            },
            session_id,
            model_label,
        ))
    }

    /// OpenCode task prompt framing: static instructions only on a fresh
    /// session; resumed sessions already hold them in history.
    fn framed_task_prompt(resume: bool, system_instructions: &str, prompt: &str) -> String {
        if resume {
            prompt.to_string()
        } else {
            format!(
                "<bridge_instructions>\n{system_instructions}\n</bridge_instructions>\n\n{prompt}"
            )
        }
    }

    pub fn run_task(&self, request: RunTaskRequest<'_>) -> Result<AgentResult, AgentError> {
        let req = &request;
        let full_prompt = Self::framed_task_prompt(req.resume, req.system_instructions, req.prompt);
        let mut env = self.base_env.clone();
        env.insert("GIT_TERMINAL_PROMPT".into(), "0".into());
        if let Some(extra) = req.env_extra {
            env.extend(extra.iter().map(|(k, v)| (k.clone(), v.clone())));
        }
        let content =
            self.task_config_content(env.get("OPENCODE_CONFIG_CONTENT").map(String::as_str));
        env.insert("OPENCODE_CONFIG_CONTENT".into(), content);
        let candidates = resolve_model_candidates(req.model_override, &self.models, false);
        let mut attempt_session_id = req
            .session_id
            .filter(|value| !value.is_empty())
            .map(str::to_string);
        let mut attempt_resume = req.resume;
        let live_store = req.live_store.clone().unwrap_or_else(global_store);
        let mut touched_sessions: HashSet<String> = HashSet::new();
        if let Some(sid) = attempt_session_id.as_deref() {
            touched_sessions.insert(sid.to_string());
        }

        let outcome = (|| -> Result<AgentResult, AgentError> {
            let mut last_res: Option<AgentResult> = None;
            for (idx, effective_model) in candidates.iter().enumerate() {
                if idx > 0
                    && let Some(cancelled) = &req.hooks.cancelled
                    && cancelled()
                {
                    return Ok(last_res.unwrap());
                }
                let cmd = self.build_cmd(
                    &full_prompt,
                    attempt_session_id.as_deref(),
                    attempt_resume,
                    effective_model.as_deref(),
                    self.agent_name.as_deref(),
                );
                let stream_req = OpenCodeStreamRequest {
                    cmd,
                    cwd: req.cwd.to_path_buf(),
                    source_roots: req.source_roots.to_vec(),
                    readonly_roots: req.readonly_roots.to_vec(),
                    env: env.clone(),
                    timeout: req.timeout,
                    procs: req.procs.clone(),
                    on_progress: req.hooks.on_progress.clone(),
                    on_session_id: req.hooks.on_session_id.clone(),
                    on_subtask: req.hooks.on_subtask.clone(),
                    log_dir: Some(req.log_dir.to_path_buf()),
                    known_session_id: if attempt_resume {
                        attempt_session_id.clone()
                    } else {
                        None
                    },
                    default_model: effective_model.clone(),
                    card_id: Some(req.task_id.to_string()),
                    live_store: Some(Arc::clone(&live_store)),
                };
                let res = self.run_streaming(stream_req)?;
                if let Some(sid) = res.session_id.as_deref().filter(|sid| !sid.is_empty()) {
                    touched_sessions.insert(sid.to_string());
                }
                let should_fallback = res.is_error
                    && idx + 1 < candidates.len()
                    && is_model_fallback_error(Some(&res.text));
                last_res = Some(res);
                if should_fallback {
                    if let Some(sid) = last_res.as_ref().and_then(|r| r.session_id.clone())
                        && !self.extract_tool_calls(&sid, req.log_dir).is_empty()
                    {
                        attempt_session_id = Some(sid);
                        attempt_resume = true;
                    }
                    continue;
                }
                return Ok(last_res.unwrap());
            }
            Ok(last_res.unwrap())
        })();

        for sid in &touched_sessions {
            live_store.end(sid, 30.0);
        }
        outcome
    }

    pub fn run_audit(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: Duration,
        procs: Option<Arc<ProcRegistry>>,
    ) -> Result<String, AgentError> {
        self.run_audit_with_source_roots(
            task_id,
            auditor_prompt,
            dossier,
            cwd,
            timeout,
            procs,
            &[],
            &[],
        )
    }

    #[allow(clippy::too_many_arguments)]
    pub fn run_audit_with_roots(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: Duration,
        procs: Option<Arc<ProcRegistry>>,
        repo_roots: &[PathBuf],
    ) -> Result<String, AgentError> {
        self.run_audit_with_source_roots(
            task_id,
            auditor_prompt,
            dossier,
            cwd,
            timeout,
            procs,
            repo_roots,
            &[],
        )
    }

    #[allow(clippy::too_many_arguments)]
    pub fn run_audit_with_source_roots(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: Duration,
        procs: Option<Arc<ProcRegistry>>,
        repo_roots: &[PathBuf],
        readonly_roots: &[PathBuf],
    ) -> Result<String, AgentError> {
        let full_prompt = format!(
            "<auditor_instructions>\n{auditor_prompt}\n</auditor_instructions>\n\n{dossier}"
        );
        let mut env = self.base_env.clone();
        env.insert("GIT_TERMINAL_PROMPT".to_string(), "0".to_string());
        env.insert(
            "OPENCODE_CONFIG_CONTENT".to_string(),
            self.config_content_str(AUDIT_PERMISSION_CONFIG),
        );
        let candidates: Vec<Option<String>> = if self.auditor_models.is_empty() {
            vec![None]
        } else {
            self.auditor_models.iter().cloned().map(Some).collect()
        };
        let mut last: Option<AgentResult> = None;
        for (idx, audit_model) in candidates.iter().enumerate() {
            let cmd = self.build_cmd(&full_prompt, None, false, audit_model.as_deref(), None);
            let req = OpenCodeStreamRequest {
                cmd,
                cwd: cwd.to_path_buf(),
                source_roots: repo_roots.to_vec(),
                readonly_roots: readonly_roots.to_vec(),
                env: env.clone(),
                timeout,
                procs: procs.clone(),
                on_progress: None,
                on_session_id: None,
                on_subtask: None,
                log_dir: None,
                known_session_id: None,
                default_model: audit_model.clone(),
                card_id: None,
                live_store: None,
            };
            let res = self.run_streaming(req)?;
            let fallback = res.is_error
                && idx + 1 < candidates.len()
                && is_model_fallback_error(Some(&res.text));
            if fallback {
                let next_model = candidates[idx + 1].as_deref().unwrap_or("default");
                tracing::warn!(
                    task = task_id,
                    model = audit_model.as_deref().unwrap_or("default"),
                    next = next_model,
                    "opencode auditor model failed; retrying"
                );
                last = Some(res);
                continue;
            }
            return Ok(res.text);
        }
        Ok(last.map(|res| res.text).unwrap_or_default())
    }

    pub fn extract_subagent_audits(
        &self,
        session_id: &str,
        log_dir: &Path,
        _task_id: Option<&str>,
    ) -> Vec<SubagentAudit> {
        let path = log_dir.join(format!("{session_id}.jsonl"));
        if !path.is_file() {
            return Vec::new();
        }
        let mut audits = Vec::new();
        for ev in iter_jsonl(&path) {
            if ev
                .get("type")
                .map(py_str)
                .unwrap_or_default()
                .trim()
                .to_lowercase()
                != "tool_use"
            {
                continue;
            }
            let empty = Map::new();
            let part = ev.get("part").and_then(Value::as_object).unwrap_or(&empty);
            let tool_name = first_truthy(part, &["tool", "name"])
                .unwrap_or_default()
                .trim()
                .to_lowercase();
            if !is_subagent_tool(&tool_name) {
                continue;
            }
            let empty_state = Map::new();
            let state = part
                .get("state")
                .and_then(Value::as_object)
                .unwrap_or(&empty_state);
            let empty_input = Map::new();
            let inp = state
                .get("input")
                .and_then(Value::as_object)
                .unwrap_or(&empty_input);
            let mut call_id = truthy_str(part.get("callID"));
            if call_id.is_empty() {
                call_id = truthy_str(part.get("id"));
            }
            if call_id.is_empty() {
                call_id = format!("sub-{}", audits.len() + 1);
            }
            let desc = first_truthy(inp, &["description", "subagent_type", "agent"])
                .unwrap_or_else(|| "subagent".to_string())
                .trim()
                .to_string();
            let stype = first_truthy(inp, &["subagent_type", "agent"])
                .unwrap_or_default()
                .trim()
                .to_string();
            let name = if !stype.is_empty() && !desc.to_lowercase().contains(&stype.to_lowercase())
            {
                format!("{desc} ({stype})")
            } else {
                desc
            };
            let prompt = truncate_chars(truthy_str(inp.get("prompt")).trim(), 800);
            let output = truncate_chars(truthy_str(state.get("output")).trim(), 1500);
            audits.push(SubagentAudit {
                id: call_id,
                name,
                prompt,
                tool_calls: Vec::new(),
                final_report: output,
            });
        }
        audits
    }

    pub fn extract_usage_summary(
        &self,
        session_id: &str,
        log_dir: &Path,
        _task_id: Option<&str>,
    ) -> UsageSummary {
        let path = log_dir.join(format!("{session_id}.jsonl"));
        if !path.is_file() {
            return UsageSummary::default();
        }
        let mut by_model: Vec<ModelUsage> = Vec::new();
        let mut reported_cost = 0.0_f64;
        let mut has_reported_cost = false;
        let default_m =
            normalize_model_label(self.model.as_deref()).unwrap_or_else(|| "opencode".to_string());
        let token_value = |tokens: &Map<String, Value>, keys: &[&str]| -> i64 {
            for key in keys {
                if let Some(value) = tokens.get(*key).filter(|value| is_truthy(value)) {
                    return json_int(Some(value));
                }
            }
            0
        };
        for ev in iter_jsonl(&path) {
            if ev
                .get("type")
                .map(py_str)
                .unwrap_or_default()
                .trim()
                .to_lowercase()
                != "step_finish"
            {
                continue;
            }
            let empty = Map::new();
            let part = ev.get("part").and_then(Value::as_object).unwrap_or(&empty);
            let raw_m = part
                .get("modelID")
                .filter(|v| is_truthy(v))
                .or_else(|| part.get("model").filter(|v| is_truthy(v)))
                .or_else(|| ev.get("modelID").filter(|v| is_truthy(v)))
                .or_else(|| ev.get("model").filter(|v| is_truthy(v)));
            let m = match raw_m {
                Some(value) => {
                    normalize_model_label(Some(&py_str(value))).unwrap_or_else(|| default_m.clone())
                }
                None => default_m.clone(),
            };
            let empty_tokens = Map::new();
            let tokens = part
                .get("tokens")
                .and_then(Value::as_object)
                .unwrap_or(&empty_tokens);
            let empty_cache = Map::new();
            let cache = tokens
                .get("cache")
                .and_then(Value::as_object)
                .unwrap_or(&empty_cache);
            let inp_tok = token_value(tokens, &["input", "prompt"]);
            let out_tok = token_value(tokens, &["output", "completion"]);
            let cr_tok = {
                let value = token_value(cache, &["read"]);
                if value != 0 {
                    value
                } else {
                    token_value(tokens, &["cache_read"])
                }
            };
            let cw_tok = {
                let value = token_value(cache, &["write"]);
                if value != 0 {
                    value
                } else {
                    token_value(tokens, &["cache_write"])
                }
            };
            let index = match by_model.iter().position(|usage| usage.model == m) {
                Some(index) => index,
                None => {
                    by_model.push(ModelUsage {
                        model: m.clone(),
                        ..ModelUsage::default()
                    });
                    by_model.len() - 1
                }
            };
            let usage = &mut by_model[index];
            usage.input_tokens += inp_tok;
            usage.output_tokens += out_tok;
            usage.cache_read_tokens += cr_tok;
            usage.cache_write_tokens += cw_tok;
            if let Some(cost) = part.get("cost").and_then(Value::as_f64)
                && cost >= 0.0
            {
                has_reported_cost = true;
                reported_cost += cost;
                usage.reported_cost_usd = Some(usage.reported_cost_usd.unwrap_or(0.0) + cost);
            }
        }
        let models = by_model;
        let mut known: Vec<f64> = Vec::new();
        for usage in &models {
            if let Some(cost) = estimate_model_cost_usd(usage, &self.base_env) {
                known.push(cost);
            }
        }
        let estimated = if known.is_empty() {
            None
        } else {
            let sum: f64 = known.iter().sum();
            Some((sum * 1_000_000.0).round() / 1_000_000.0)
        };
        UsageSummary {
            models,
            subagent_models: Vec::new(),
            reported_cost_usd: if has_reported_cost {
                Some((reported_cost * 1_000_000.0).round() / 1_000_000.0)
            } else {
                None
            },
            estimated_cost_usd: estimated,
            cost_note: if has_reported_cost {
                "reported by OpenCode".to_string()
            } else {
                "estimated via OpenRouter pricing".to_string()
            },
        }
    }

    /// `OpenCodeAgent.last_context_tokens` (`providers/opencode.py`): context
    /// tokens reported by the last `step_finish` event in the session log.
    pub fn last_context_tokens(&self, session_id: &str, log_dir: Option<&Path>) -> Option<i64> {
        let log_dir = log_dir?;
        let path = log_dir.join(format!("{session_id}.jsonl"));
        if !path.is_file() {
            return None;
        }
        let bytes = fs::read(&path).ok()?;
        let text = String::from_utf8_lossy(&bytes);
        let mut last: Option<i64> = None;
        for raw in text.lines() {
            let Ok(ev) = serde_json::from_str::<Value>(raw) else {
                continue;
            };
            let Some(object) = ev.as_object() else {
                continue;
            };
            let event_type = object
                .get("type")
                .map(py_str)
                .unwrap_or_default()
                .trim()
                .to_lowercase();
            if event_type != "step_finish" {
                continue;
            }
            let part = object.get("part").and_then(Value::as_object);
            let tokens = part
                .and_then(|part| part.get("tokens"))
                .and_then(Value::as_object)
                .or_else(|| object.get("tokens").and_then(Value::as_object));
            let Some(tokens) = tokens else {
                last = None;
                continue;
            };
            let empty = Map::new();
            let cache = tokens
                .get("cache")
                .and_then(Value::as_object)
                .unwrap_or(&empty);
            let pick = |a: Option<&Value>, b: Option<&Value>| -> i64 {
                if a.is_some_and(is_truthy) {
                    json_int(a)
                } else if b.is_some_and(is_truthy) {
                    json_int(b)
                } else {
                    0
                }
            };
            let input = pick(tokens.get("input"), tokens.get("prompt"));
            let cache_read = pick(cache.get("read"), tokens.get("cache_read"));
            let cache_write = pick(cache.get("write"), tokens.get("cache_write"));
            last = Some(input + cache_read + cache_write);
        }
        last
    }

    pub fn extract_tool_calls(&self, session_id: &str, log_dir: &Path) -> Vec<String> {
        let path = log_dir.join(format!("{session_id}.jsonl"));
        if !path.is_file() {
            return Vec::new();
        }
        let mut calls = Vec::new();
        for ev in iter_jsonl(&path) {
            if ev
                .get("type")
                .map(py_str)
                .unwrap_or_default()
                .to_lowercase()
                != "tool_use"
            {
                continue;
            }
            let empty = Map::new();
            let part = ev.get("part").and_then(Value::as_object).unwrap_or(&empty);
            let tool_name = first_truthy(part, &["tool", "name"])
                .unwrap_or_else(|| "?".to_string())
                .trim()
                .to_string();
            let empty_state = Map::new();
            let state = part
                .get("state")
                .and_then(Value::as_object)
                .unwrap_or(&empty_state);
            let status = map_string(state, "status").to_lowercase();
            let suffix = if !status.is_empty() && status != "completed" && status != "done" {
                format!(" [{status}]")
            } else {
                String::new()
            };
            calls.push(format!(
                "{}{}",
                describe_opencode_tool(&tool_name, state),
                suffix
            ));
        }
        calls
    }
}

/// Module-level factory used by the runner (`opencode::from_env`).
pub fn from_env(env: &HashMap<String, String>) -> OpenCodeAgent {
    OpenCodeAgent::from_env(env)
}

impl AuditProvider for OpenCodeAgent {
    fn run_audit(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: Duration,
        procs: Option<Arc<ProcRegistry>>,
    ) -> Result<String, AgentError> {
        OpenCodeAgent::run_audit(self, task_id, auditor_prompt, dossier, cwd, timeout, procs)
    }

    fn run_audit_with_roots(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: Duration,
        procs: Option<Arc<ProcRegistry>>,
        repo_roots: &[PathBuf],
    ) -> Result<String, AgentError> {
        OpenCodeAgent::run_audit_with_roots(
            self,
            task_id,
            auditor_prompt,
            dossier,
            cwd,
            timeout,
            procs,
            repo_roots,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn run_audit_with_source_roots(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: Duration,
        procs: Option<Arc<ProcRegistry>>,
        repo_roots: &[PathBuf],
        readonly_roots: &[PathBuf],
    ) -> Result<String, AgentError> {
        OpenCodeAgent::run_audit_with_source_roots(
            self,
            task_id,
            auditor_prompt,
            dossier,
            cwd,
            timeout,
            procs,
            repo_roots,
            readonly_roots,
        )
    }

    fn extract_tool_calls(&self, session_id: &str, log_dir: &Path) -> Vec<String> {
        OpenCodeAgent::extract_tool_calls(self, session_id, log_dir)
    }

    fn extract_subagent_audits(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> Vec<SubagentAudit> {
        OpenCodeAgent::extract_subagent_audits(self, session_id, log_dir, task_id)
    }

    fn extract_usage_summary(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> UsageSummary {
        OpenCodeAgent::extract_usage_summary(self, session_id, log_dir, task_id)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::live_transcript::LiveTranscriptStore;
    use crate::providers::common::{REVIEWER_INSTRUCTIONS, parse_json_line};
    use serde_json::json;
    use std::os::unix::fs::PermissionsExt;

    fn temp_script(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        fs::write(&path, body).unwrap();
        let mut perms = fs::metadata(&path).unwrap().permissions();
        perms.set_mode(0o755);
        fs::set_permissions(&path, perms).unwrap();
        path
    }

    #[test]
    fn config_content_merges_worker_reviewer_and_existing_agents() {
        let mut agent = OpenCodeAgent::new("opencode", HashMap::new());
        agent.worker_model = Some("openrouter/mistralai/devstral-2512".into());
        let base = parse_json_line(TASK_PERMISSION_CONFIG).unwrap();
        let cfg: Value = serde_json::from_str(&agent.config_content(&base)).unwrap();
        assert_eq!(cfg["permission"]["*"], "allow");
        for name in ["general", "explore"] {
            assert_eq!(
                cfg["agents"][name]["model"],
                "openrouter/mistralai/devstral-2512"
            );
        }
        assert_eq!(cfg["agents"]["reviewer"]["mode"], "subagent");
        assert_eq!(
            cfg["agents"]["reviewer"]["prompt"],
            REVIEWER_INSTRUCTIONS.trim()
        );
        assert_eq!(
            cfg["agents"]["reviewer"]["permission"],
            json!({"*":"deny","read":"allow","glob":"allow","grep":"allow","list":"allow"})
        );
        let plain = OpenCodeAgent::new("opencode", HashMap::new());
        let plain_cfg: Value = serde_json::from_str(&plain.config_content(&base)).unwrap();
        assert!(plain_cfg["agents"]["reviewer"].get("model").is_none());
        assert_eq!(plain_cfg["agents"]["reviewer"]["permission"]["*"], "deny");
        assert!(
            plain_cfg["agents"]["reviewer"]["permission"]
                .get("bash")
                .is_none()
        );
    }

    #[test]
    fn config_content_pins_each_subagent_role_independently() {
        let mut agent = OpenCodeAgent::new("opencode", HashMap::new());
        agent.researcher_model = Some("openrouter/researcher".into());
        agent.worker_model = Some("openrouter/worker".into());
        agent.integrator_model = Some("openrouter/integrator".into());
        agent.reviewer_model = Some("openrouter/reviewer".into());
        let cfg: Value = serde_json::from_str(&agent.config_content(&json!({}))).unwrap();
        assert_eq!(
            cfg["agents"]["researcher"]["model"],
            "openrouter/researcher"
        );
        assert_eq!(cfg["agents"]["worker"]["model"], "openrouter/worker");
        assert_eq!(
            cfg["agents"]["integrator"]["model"],
            "openrouter/integrator"
        );
        assert_eq!(cfg["agents"]["reviewer"]["model"], "openrouter/reviewer");
        assert_eq!(cfg["agents"]["explore"]["model"], "openrouter/researcher");
        assert_eq!(cfg["agents"]["general"]["model"], "openrouter/worker");
        assert_eq!(cfg["agents"]["researcher"]["mode"], "subagent");
        assert_eq!(cfg["agents"]["researcher"]["permission"]["*"], "deny");
        assert!(cfg["agents"]["worker"].get("permission").is_none());
        assert!(cfg["agents"]["integrator"].get("permission").is_none());
    }

    #[test]
    fn config_content_merges_existing_agents_and_preserves_other_keys() {
        let mut agent = OpenCodeAgent::new("opencode", HashMap::new());
        agent.worker_model = Some("openrouter/worker".into());
        agent.reviewer_model = Some("openrouter/reviewer".into());
        let base = json!({
            "$schema":"https://opencode.ai/config.json",
            "skills":{"paths":["/home/me/my-skills"]},
            "agents":{
                "custom":{"model":"openrouter/custom","description":"keep me"},
                "general":{"description":"existing general"}
            }
        });
        let cfg: Value = serde_json::from_str(&agent.config_content(&base)).unwrap();
        assert_eq!(cfg["skills"]["paths"], json!(["/home/me/my-skills"]));
        assert_eq!(cfg["agents"]["custom"]["description"], "keep me");
        assert_eq!(cfg["agents"]["general"]["description"], "existing general");
        assert_eq!(cfg["agents"]["general"]["model"], "openrouter/worker");
        assert_eq!(cfg["agents"]["reviewer"]["model"], "openrouter/reviewer");
    }

    #[test]
    fn task_config_content_merges_existing_and_falls_back_safely() {
        let mut agent = OpenCodeAgent::new("opencode", HashMap::new());
        agent.worker_model = Some("openrouter/worker".into());
        agent.reviewer_model = Some("openrouter/reviewer".into());
        let existing = json!({
            "permission": "allow",
            "agents": {"custom": {"model": "openrouter/custom"}}
        })
        .to_string();
        let cfg: Value = serde_json::from_str(&agent.task_config_content(Some(&existing))).unwrap();
        assert_eq!(cfg["agents"]["custom"]["model"], "openrouter/custom");
        assert_eq!(cfg["agents"]["reviewer"]["model"], "openrouter/reviewer");
        assert_eq!(cfg["agents"]["general"]["model"], "openrouter/worker");

        for bad in ["not-json", "[]"] {
            let cfg: Value = serde_json::from_str(&agent.task_config_content(Some(bad))).unwrap();
            assert_eq!(
                cfg["permission"],
                json!({"*":"allow","webfetch":"allow","websearch":"allow"})
            );
            assert_eq!(cfg["agents"]["general"]["model"], "openrouter/worker");
        }
        let deny_all = json!({"permission":{"*":"deny"}}).to_string();
        let cfg: Value = serde_json::from_str(&agent.task_config_content(Some(&deny_all))).unwrap();
        assert_eq!(cfg["permission"], json!({"*":"deny"}));
    }

    #[test]
    fn framed_task_prompt_omits_static_instructions_on_resume() {
        assert_eq!(
            OpenCodeAgent::framed_task_prompt(false, "SYSTEM", "task"),
            "<bridge_instructions>\nSYSTEM\n</bridge_instructions>\n\ntask"
        );
        assert_eq!(
            OpenCodeAgent::framed_task_prompt(true, "SYSTEM", "follow up"),
            "follow up"
        );
    }

    #[test]
    fn build_cmd_is_always_standalone() {
        let agent = OpenCodeAgent::new("opencode", HashMap::new());
        let cmd = agent.build_cmd("prompt", None, false, None, None);
        assert!(cmd.contains(&"--standalone".to_string()));
        assert!(!cmd.contains(&"--server".to_string()));
        let cmd = agent.build_cmd(
            "hello",
            Some("ses_or_123"),
            true,
            Some("openrouter/google/gemini-2.5-pro"),
            Some("build"),
        );
        assert_eq!(
            cmd,
            vec![
                "opencode",
                "run",
                "--standalone",
                "--format",
                "json",
                "--session",
                "ses_or_123",
                "--model",
                "openrouter/google/gemini-2.5-pro",
                "--agent",
                "build",
                "hello",
            ]
        );
    }

    #[test]
    fn model_variant_suffix_is_passed_through_to_cmd_and_agent_config() {
        let mut agent = OpenCodeAgent::new("opencode", HashMap::new());
        agent.worker_model = Some("openrouter/anthropic/claude-sonnet-4.6#high".into());
        agent.reviewer_model = Some("openrouter/anthropic/claude-opus-4#low".into());
        let cmd = agent.build_cmd(
            "prompt",
            None,
            false,
            Some("openrouter/anthropic/claude-sonnet-4.6#high"),
            None,
        );
        let pos = cmd.iter().position(|arg| arg == "--model").unwrap();
        assert_eq!(cmd[pos + 1], "openrouter/anthropic/claude-sonnet-4.6#high");
        let cfg: Value = serde_json::from_str(&agent.config_content(&json!({}))).unwrap();
        assert_eq!(
            cfg["agents"]["general"]["model"],
            "openrouter/anthropic/claude-sonnet-4.6#high"
        );
        assert_eq!(
            cfg["agents"]["explore"]["model"],
            "openrouter/anthropic/claude-sonnet-4.6#high"
        );
        assert_eq!(
            cfg["agents"]["reviewer"]["model"],
            "openrouter/anthropic/claude-opus-4#low"
        );
    }

    #[test]
    fn subagent_label_status_line_and_model_normalization() {
        assert_eq!(
            subagent_label(&json!({"description":"Explore repo","agent":"explore"})),
            "[subagent] explore · Explore repo"
        );
        assert_eq!(
            subagent_label(&json!({"description":"Review diff","subagent_type":"reviewer"})),
            "[subagent] reviewer · Review diff"
        );
        for variant in [
            "STATUS: DONE",
            "**STATUS:** DONE",
            "> STATUS: DONE",
            "## STATUS: DONE",
            "_STATUS:_ DONE",
            "STATUS : DONE",
        ] {
            assert!(status_line_matches(variant), "variant={variant}");
        }
        assert!(!status_line_matches(
            "The run ended with STATUS: DONE after all."
        ));
        // A multibyte char straddling byte 6 must not panic on str slicing.
        assert!(!status_line_matches("**STAT—US** not a status line"));
        assert_eq!(
            normalize_model_label(Some("openrouter/anthropic/claude-sonnet-4.6")).as_deref(),
            Some("anthropic/claude-sonnet-4.6")
        );
        assert_eq!(
            format_error_message("Cancelled a request for input this run cannot answer: webfetch"),
            "⚠️ Blocked: the agent asked for interactive permission for `webfetch`. Headless runs cannot answer permission prompts. Allow it in the OpenCode config (for example `permission.webfetch`/`permission.websearch` = allow) or continue without that tool."
        );
    }

    #[test]
    fn streaming_parses_text_subtasks_and_report_over_postscript() {
        let tmp = tempfile::tempdir().unwrap();
        let events = vec![
            json!({"type":"step_start","sessionID":"ses_or_123","part":{"type":"step-start"}}),
            json!({"type":"text","sessionID":"ses_or_123","part":{"type":"text","text":"Checking tests..."}}),
            json!({"type":"tool_use","sessionID":"ses_or_123","part":{"id":"prt_2","callID":"call_sub_1","tool":"task","state":{"status":"completed","input":{"description":"Audit dependencies","subagent_type":"research","prompt":"Check Cargo.toml"},"output":"Found 2 unused crates."}}}),
            json!({"type":"tool_use","sessionID":"ses_or_123","part":{"id":"prt_3","callID":"call_todo_1","tool":"todowrite","state":{"status":"completed","input":{"todos":[{"content":"Patch provider","status":"completed"},{"content":"Write tests","status":"in_progress"}]}}}}),
            json!({"type":"step_start","sessionID":"ses_or_123","part":{"type":"step-start"}}),
            json!({"type":"text","sessionID":"ses_or_123","part":{"type":"text","text":"Implemented OpenCode provider.\nSTATUS: DONE\n"}}),
        ];
        let mut body = String::from("#!/bin/sh\ncat <<'EOF'\n");
        for event in &events {
            body.push_str(&serde_json::to_string(event).unwrap());
            body.push('\n');
        }
        body.push_str("EOF\n");
        let script = temp_script(tmp.path(), "fake-opencode", &body);
        let mut agent = OpenCodeAgent::new(script.display().to_string(), HashMap::new());
        agent.model = Some("openrouter/anthropic/claude-sonnet-4.6".into());
        let sessions = Arc::new(Mutex::new(Vec::<String>::new()));
        let session_sink = Arc::clone(&sessions);
        let subtasks = Arc::new(Mutex::new(Vec::<(String, String, bool)>::new()));
        let subtask_sink = Arc::clone(&subtasks);
        let mut req = OpenCodeStreamRequest::new(
            vec![script.display().to_string()],
            tmp.path(),
            HashMap::new(),
            Duration::from_secs(30),
        );
        req.log_dir = Some(tmp.path().to_path_buf());
        req.default_model = Some("openrouter/anthropic/claude-sonnet-4.6".into());
        req.on_session_id = Some(Arc::new(move |sid| {
            session_sink.lock().unwrap().push(sid.to_string());
        }));
        req.on_subtask = Some(Arc::new(move |list, text, done| {
            subtask_sink
                .lock()
                .unwrap()
                .push((list.to_string(), text.to_string(), done));
        }));
        let res = agent.run_streaming(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.session_id.as_deref(), Some("ses_or_123"));
        assert_eq!(sessions.lock().unwrap().clone(), vec!["ses_or_123"]);
        assert_eq!(res.model.as_deref(), Some("anthropic/claude-sonnet-4.6"));
        assert_eq!(res.text, "Implemented OpenCode provider.\nSTATUS: DONE");
        let subtasks = subtasks.lock().unwrap().clone();
        assert!(subtasks.contains(&(
            SUBTASK_LIST.into(),
            "[subagent] research · Audit dependencies".into(),
            true
        )));
        assert!(subtasks.contains(&(SUBTASK_LIST.into(), "Patch provider".into(), true)));
        assert!(subtasks.contains(&(SUBTASK_LIST.into(), "Write tests".into(), false)));
        let tools = agent.extract_tool_calls("ses_or_123", tmp.path());
        assert!(tools.iter().any(|tool| tool.contains("Audit dependencies")));
        assert!(Path::new(&tmp.path().join("ses_or_123.jsonl")).is_file());
    }

    #[test]
    fn streaming_keeps_longer_status_report_and_error_envelope() {
        let tmp = tempfile::tempdir().unwrap();
        let report = "## Findings\n\nGathered 5 recommendations.\n\nSTATUS: NEEDS_INPUT";
        let postscript = "Frontend child returned nothing usable.\n\nSTATUS: NEEDS_INPUT";
        let events = vec![
            json!({"type":"step_start","sessionID":"ses_post","part":{"type":"step-start"}}),
            json!({"type":"text","sessionID":"ses_post","part":{"type":"text","text":format!("{report}\n")}}),
            json!({"type":"step_start","sessionID":"ses_post","part":{"type":"step-start"}}),
            json!({"type":"text","sessionID":"ses_post","part":{"type":"text","text":format!("{postscript}\n")}}),
        ];
        let mut body = String::from("#!/bin/sh\ncat <<'EOF'\n");
        for event in &events {
            body.push_str(&serde_json::to_string(event).unwrap());
            body.push('\n');
        }
        body.push_str("EOF\n");
        let script = temp_script(tmp.path(), "fake-opencode-post", &body);
        let agent = OpenCodeAgent::new(script.display().to_string(), HashMap::new());
        let mut req = OpenCodeStreamRequest::new(
            vec![script.display().to_string()],
            tmp.path(),
            HashMap::new(),
            Duration::from_secs(30),
        );
        req.log_dir = Some(tmp.path().to_path_buf());
        let res = agent.run_streaming(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.text, report);

        let events =
            vec![json!({"type":"error","sessionID":"ses_err","error":{"data":{"message":"boom"}}})];
        let mut body = String::from("#!/bin/sh\ncat <<'EOF'\n");
        for event in &events {
            body.push_str(&serde_json::to_string(event).unwrap());
            body.push('\n');
        }
        body.push_str("EOF\n");
        let script = temp_script(tmp.path(), "fake-opencode-err", &body);
        let agent = OpenCodeAgent::new(script.display().to_string(), HashMap::new());
        let mut req = OpenCodeStreamRequest::new(
            vec![script.display().to_string()],
            tmp.path(),
            HashMap::new(),
            Duration::from_secs(30),
        );
        req.log_dir = Some(tmp.path().to_path_buf());
        let res = agent.run_streaming(req).unwrap();
        assert!(res.is_error);
        assert!(res.text.contains("OpenCode ended with error"));
    }

    #[test]
    fn run_task_streams_complete_events_to_live_store() {
        let tmp = tempfile::tempdir().unwrap();
        let code = r#"#!/bin/sh
if [ "$1" = "serve" ]; then
  exit 1
fi
if [ "$1" = "run" ]; then
  printf '%s\n' \
    '{"type":"step_start","sessionID":"ses_fb","part":{"type":"step-start"}}' \
    '{"type":"text","sessionID":"ses_fb","part":{"id":"prt_t1","type":"text","text":"Fallback done.\nSTATUS: DONE"}}' \
    '{"type":"tool_use","sessionID":"ses_fb","part":{"id":"prt_u1","callID":"call_1","tool":"bash","state":{"status":"completed","title":"List files","input":{"command":"ls"},"output":"Cargo.toml"}}}'
  exit 0
fi
exit 0
"#;
        let script = temp_script(tmp.path(), "fake-opencode-fb", code);
        let agent = OpenCodeAgent::new(script.display().to_string(), HashMap::new());
        let store = Arc::new(LiveTranscriptStore::new());
        let mut req = RunTaskRequest::new(
            "card-fb",
            "hi",
            "sys",
            tmp.path(),
            tmp.path(),
            Duration::from_secs(30),
        );
        req.live_store = Some(Arc::clone(&store));
        let res = agent.run_task(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.session_id.as_deref(), Some("ses_fb"));
        assert_eq!(res.text, "Fallback done.\nSTATUS: DONE");
        let entries = store.snapshot("ses_fb");
        assert_eq!(entries.len(), 2, "entries={entries:?}");
        assert_eq!(entries[0]["kind"], "text");
        assert_eq!(entries[0]["text"], "Fallback done.\nSTATUS: DONE");
        assert_eq!(entries[0]["done"], true);
        assert_eq!(entries[1]["kind"], "tool");
        assert_eq!(entries[1]["tool"], "bash");
        assert_eq!(entries[1]["text"], "Cargo.toml");
        assert_eq!(entries[1]["done"], true);
        assert!(store.get("ses_fb").is_some());
        assert!(!store.is_live("ses_fb"));
    }

    #[test]
    fn run_task_sandboxes_cli_process_and_honors_disable_switch() {
        let tmp = crate::sandbox::tempdir_outside_tmp();
        let work = tmp.path().join("work");
        fs::create_dir_all(&work).unwrap();
        let secret = tmp.path().join("secret.txt");
        fs::write(&secret, "top-secret\n").unwrap();
        let code = r#"#!/bin/sh
if [ "$1" = "serve" ]; then
  exit 1
fi
if [ "$1" = "run" ]; then
  if /bin/cat 'SECRET_PATH' >/dev/null 2>&1; then msg=leaked; else msg=denied; fi
  printf '%s\n' '{"type":"text","sessionID":"ses_sb","part":{"type":"text","text":"'"$msg"'\nSTATUS: DONE"}}'
  exit 0
fi
exit 1
"#
        .replace("SECRET_PATH", &secret.display().to_string());
        let script = temp_script(tmp.path(), "fake-opencode-sandbox", &code);

        let agent = OpenCodeAgent::new(script.display().to_string(), HashMap::new());
        let req = RunTaskRequest::new(
            "card-sb",
            "hi",
            "sys",
            &work,
            tmp.path(),
            Duration::from_secs(30),
        );
        let res = agent.run_task(req).unwrap();
        assert!(!res.is_error);
        assert!(res.text.contains("denied"), "text={}", res.text);

        let env = HashMap::from([("BELPHEGOR_SANDBOX_ENABLED".to_string(), "0".to_string())]);
        let agent = OpenCodeAgent::new(script.display().to_string(), env);
        let req = RunTaskRequest::new(
            "card-sb",
            "hi",
            "sys",
            &work,
            tmp.path(),
            Duration::from_secs(30),
        );
        let res = agent.run_task(req).unwrap();
        assert!(!res.is_error);
        assert!(res.text.contains("leaked"), "text={}", res.text);
    }

    #[test]
    fn last_context_tokens_reads_the_last_step_finish_event() {
        let tmp = tempfile::tempdir().unwrap();
        let log_dir = tmp.path();
        let events = [
            json!({"type":"step_start","part":{"type":"step-start"}}),
            json!({"type":"step_finish","part":{"cost":0.01,"tokens":{
                "input":5000,"output":800,"cache":{"read":2000,"write":500}
            }}}),
            json!({"type":"step_finish","part":{"cost":0.02,"tokens":{
                "prompt":3000,"completion":400
            }}}),
        ];
        let text = events
            .iter()
            .map(|event| event.to_string())
            .collect::<Vec<_>>()
            .join("\n");
        fs::write(log_dir.join("ses_ctx.jsonl"), text).unwrap();
        let agent = OpenCodeAgent::new("opencode", HashMap::new());
        assert_eq!(
            agent.last_context_tokens("ses_ctx", Some(log_dir)),
            Some(3000)
        );
        let alt = json!({"type":"step_finish","part":{"tokens":{
            "input":100,"cache_read":20,"cache_write":10
        }}});
        fs::write(log_dir.join("ses_alt.jsonl"), format!("not json\n{alt}\n")).unwrap();
        assert_eq!(
            agent.last_context_tokens("ses_alt", Some(log_dir)),
            Some(130)
        );
        assert_eq!(agent.last_context_tokens("missing", Some(log_dir)), None);
        assert_eq!(agent.last_context_tokens("missing", None), None);
        fs::write(log_dir.join("other.jsonl"), r#"{"type":"text"}"#).unwrap();
        assert_eq!(agent.last_context_tokens("other", Some(log_dir)), None);
    }

    #[test]
    fn from_env_strips_secrets_and_loads_models() {
        let mut env = HashMap::new();
        env.insert(
            "BELPHEGOR_OPENCODE_MODEL".into(),
            "openrouter/anthropic/claude-sonnet-4.6".into(),
        );
        env.insert(
            "BELPHEGOR_OPENCODE_BIN".into(),
            "/usr/local/bin/opencode".into(),
        );
        env.insert("OPENROUTER_API_KEY".into(), "secret".into());
        env.insert("PLANKA_DB_PASSWORD".into(), "secret".into());
        env.insert("OPENCODE_CONFIG_CONTENT".into(), "{}".into());
        env.insert("BELPHEGOR_SANDBOX_ENABLED".into(), "0".into());
        env.insert("HOME".into(), "/fake/opencode-home".into());
        let agent = OpenCodeAgent::from_env(&env);
        assert_eq!(agent.opencode_bin, "/usr/local/bin/opencode");
        assert_eq!(
            agent.model.as_deref(),
            Some("openrouter/anthropic/claude-sonnet-4.6")
        );
        assert!(!agent.base_env.contains_key("OPENROUTER_API_KEY"));
        assert!(!agent.base_env.contains_key("PLANKA_DB_PASSWORD"));
        assert_eq!(
            agent
                .base_env
                .get("OPENCODE_CONFIG_CONTENT")
                .map(String::as_str),
            Some("{}")
        );
        assert_eq!(
            agent
                .config_env
                .get("OPENROUTER_API_KEY")
                .map(String::as_str),
            Some("secret")
        );
        assert_eq!(
            agent
                .base_env
                .get("BELPHEGOR_SANDBOX_ENABLED")
                .map(String::as_str),
            Some("0")
        );
        assert_eq!(
            agent.base_env.get("HOME").map(String::as_str),
            Some("/fake/opencode-home")
        );

        let mut roles = env.clone();
        roles.insert("BELPHEGOR_WORKER_MODEL".into(), "w".into());
        let agent = OpenCodeAgent::from_env(&roles);
        assert_eq!(agent.worker_model.as_deref(), Some("w"));
        assert_eq!(agent.researcher_model.as_deref(), Some("w"));
        assert_eq!(agent.integrator_model.as_deref(), Some("w"));
        assert_eq!(agent.reviewer_model.as_deref(), Some("w"));
        roles.insert("BELPHEGOR_RESEARCHER_MODEL".into(), "r".into());
        roles.insert("BELPHEGOR_INTEGRATOR_MODEL".into(), "i".into());
        roles.insert("BELPHEGOR_REVIEWER_MODEL".into(), "v".into());
        let agent = OpenCodeAgent::from_env(&roles);
        assert_eq!(agent.researcher_model.as_deref(), Some("r"));
        assert_eq!(agent.integrator_model.as_deref(), Some("i"));
        assert_eq!(agent.reviewer_model.as_deref(), Some("v"));
    }
}
