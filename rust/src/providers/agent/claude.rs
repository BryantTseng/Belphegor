//! Claude Code (`claude`) host agent provider, mirroring `providers/claude.py`
//! (task streaming, live transcript deltas, command construction, tool-call
//! extraction). Audits/usage extraction are intentionally out of scope.

#![allow(clippy::too_many_arguments)]

use std::collections::HashMap;
use std::fs::{self, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{Map, Value, json};

use crate::live_transcript::{LiveSession, LiveTranscriptStore, global_store};
use crate::process::{ProcRegistry, StreamSpec, spawn_stream};
use crate::providers::common::{
    AgentError, AgentResult, AuditProvider, CLAUDE_SECRET_KEYS, ModelUsage, ProgressCallback,
    REVIEWER_INSTRUCTIONS, RunTaskRequest, SUBTASK_LIST, SubagentAudit, SubtaskCallback,
    UsageSummary, describe_tool, estimate_model_cost_usd, exit_code, expand_tilde,
    extract_result_text, filter_secret_keys, first_truthy, format_tool_call,
    is_model_fallback_error, is_truthy, iter_jsonl, json_float, json_int, message_content,
    parse_json_line, parse_model_list, python_json_dumps, resolve_model_candidates,
    spawn_progress_ticker, subagent_label, tail_chars, truncate_chars, truthy_str, uuid4, which,
};

#[derive(Clone, Debug)]
struct PendingAppend {
    key: String,
    kind: String,
    delta: String,
    text: Option<String>,
    tool: Option<String>,
    status: Option<String>,
    done: Option<bool>,
    replace: bool,
}

/// Map Claude Code `stream_event` partial deltas onto the live store.
pub struct ClaudeStreamTracker {
    store: Option<Arc<LiveTranscriptStore>>,
    agent: String,
    card_id: Option<String>,
    session_id: Option<String>,
    session: Option<Arc<LiveSession>>,
    message_id: Option<String>,
    pending: Vec<PendingAppend>,
    blocks: HashMap<i64, (String, String, Option<String>)>,
    fallback_keys: HashMap<i64, String>,
    fallback_counter: usize,
}

impl ClaudeStreamTracker {
    pub fn new(
        store: Option<Arc<LiveTranscriptStore>>,
        session_id: Option<&str>,
        card_id: Option<&str>,
        agent: &str,
    ) -> Self {
        let mut tracker = Self {
            store,
            agent: agent.to_string(),
            card_id: card_id.map(str::to_string),
            session_id: None,
            session: None,
            message_id: None,
            pending: Vec::new(),
            blocks: HashMap::new(),
            fallback_keys: HashMap::new(),
            fallback_counter: 0,
        };
        if let Some(session_id) = session_id {
            tracker.begin(Some(session_id));
        }
        tracker
    }

    pub fn begin(&mut self, session_id: Option<&str>) {
        let Some(session_id) = session_id.filter(|value| !value.is_empty()) else {
            return;
        };
        if self.session_id.as_deref() == Some(session_id) {
            return;
        }
        self.session_id = Some(session_id.to_string());
        if let Some(store) = &self.store {
            let session = store.begin(
                session_id,
                Some(session_id),
                self.card_id.as_deref(),
                &self.agent,
            );
            self.session = Some(session);
        } else {
            self.pending.clear();
            return;
        }
        let pending = std::mem::take(&mut self.pending);
        for args in pending {
            self.append(args);
        }
    }

    pub fn handle(&mut self, ev: &Value) {
        if self.store.is_none() {
            return;
        }
        let Some(event) = ev.get("event").and_then(Value::as_object) else {
            return;
        };
        let cid = ev.get("session_id").and_then(Value::as_str).unwrap_or("");
        if !cid.is_empty() && self.session_id.is_none() {
            self.begin(Some(cid));
        }
        let etype = event.get("type").and_then(Value::as_str).unwrap_or("");
        match etype {
            "message_start" => {
                let mid = event
                    .get("message")
                    .and_then(|m| m.get("id"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                self.message_id = if mid.is_empty() {
                    None
                } else {
                    Some(mid.to_string())
                };
                self.fallback_keys.clear();
            }
            "content_block_start" => self.on_start(event),
            "content_block_delta" => self.on_delta(event),
            "content_block_stop" => {
                let index = event.get("index").and_then(Value::as_i64).unwrap_or(-1);
                self.on_stop(index);
            }
            _ => {}
        }
    }

    pub fn close(&mut self) {
        let mut indices: Vec<i64> = self.blocks.keys().copied().collect();
        indices.sort_unstable();
        for index in indices {
            self.on_stop(index);
        }
    }

    fn block_index(event: &Map<String, Value>) -> i64 {
        event.get("index").and_then(Value::as_i64).unwrap_or(-1)
    }

    fn block_key(&mut self, index: i64) -> String {
        if let Some(message_id) = &self.message_id {
            format!("{message_id}:{index}")
        } else {
            self.fallback_key(index)
        }
    }

    fn fallback_key(&mut self, index: i64) -> String {
        if let Some(key) = self.fallback_keys.get(&index) {
            return key.clone();
        }
        self.fallback_counter += 1;
        let key = format!("{}:{}", self.agent, self.fallback_counter);
        self.fallback_keys.insert(index, key.clone());
        key
    }

    fn on_start(&mut self, event: &Map<String, Value>) {
        let index = Self::block_index(event);
        let Some(block) = event.get("content_block").and_then(Value::as_object) else {
            return;
        };
        let btype = block.get("type").and_then(Value::as_str).unwrap_or("");
        let (key, kind, tool) = match btype {
            "tool_use" => {
                let tid = block.get("id").and_then(Value::as_str).unwrap_or("").trim();
                let key = if tid.is_empty() {
                    self.fallback_key(index)
                } else {
                    format!("tool:{tid}")
                };
                let tool = block
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                let tool = if tool.is_empty() {
                    None
                } else {
                    Some(tool.to_string())
                };
                (key, "tool".to_string(), tool)
            }
            "thinking" => (self.block_key(index), "reasoning".to_string(), None),
            "text" => (self.block_key(index), "text".to_string(), None),
            _ => return,
        };
        self.blocks
            .insert(index, (key.clone(), kind.clone(), tool.clone()));
        self.emit(key, kind, "", None, tool, Some("streaming"), None, false);
    }

    fn on_delta(&mut self, event: &Map<String, Value>) {
        let index = Self::block_index(event);
        let Some(delta) = event.get("delta").and_then(Value::as_object) else {
            return;
        };
        let (kind, field) = match delta.get("type").and_then(Value::as_str).unwrap_or("") {
            "thinking_delta" => ("reasoning", "thinking"),
            "text_delta" => ("text", "text"),
            "input_json_delta" => ("tool", "partial_json"),
            _ => return,
        };
        let Some(piece) = delta.get(field).and_then(Value::as_str) else {
            return;
        };
        if piece.is_empty() {
            return;
        }
        if !self.blocks.contains_key(&index) {
            let key = self.block_key(index);
            let block = (key.clone(), kind.to_string(), None);
            self.blocks.insert(index, block);
            self.emit(
                key,
                kind.to_string(),
                "",
                None,
                None,
                Some("streaming"),
                None,
                false,
            );
        }
        let (key, block_kind, tool) = self.blocks.get(&index).unwrap().clone();
        self.emit(key, block_kind, piece, None, tool, None, None, false);
    }

    fn on_stop(&mut self, index: i64) {
        let Some((key, kind, tool)) = self.blocks.remove(&index) else {
            return;
        };
        self.emit(key, kind, "", None, tool, None, Some(true), false);
    }

    #[allow(clippy::too_many_arguments)]
    fn emit(
        &mut self,
        key: String,
        kind: String,
        delta: &str,
        text: Option<&str>,
        tool: Option<String>,
        status: Option<&str>,
        done: Option<bool>,
        replace: bool,
    ) {
        if self.store.is_none() {
            return;
        }
        let args = PendingAppend {
            key,
            kind,
            delta: delta.to_string(),
            text: text.map(str::to_string),
            tool,
            status: status.map(str::to_string),
            done,
            replace,
        };
        if self.session_id.is_some() {
            self.append(args);
        } else {
            self.pending.push(args);
        }
    }

    fn append(&self, args: PendingAppend) {
        let Some(session) = &self.session else {
            return;
        };
        let session_id = self.session_id.clone().unwrap_or_default();
        session.append(
            &session_id,
            &args.key,
            &args.kind,
            &args.delta,
            args.text.as_deref(),
            "assistant",
            None,
            args.tool.as_deref(),
            args.status.as_deref(),
            None,
            args.done,
            args.replace,
        );
    }
}

fn describe_claude_tool(item: &Value) -> String {
    let input = item.get("input").and_then(Value::as_object);
    let detail = input
        .and_then(|map| {
            first_truthy(
                map,
                &["description", "file_path", "pattern", "command", "url"],
            )
        })
        .unwrap_or_default();
    let name = item
        .get("name")
        .and_then(Value::as_str)
        .filter(|name| !name.is_empty())
        .unwrap_or("?");
    describe_tool(name, Some(&detail))
}

/// Split a trailing `#variant` from a model id (only when the suffix is non-empty).
fn split_model_variant(model: &str) -> (&str, Option<&str>) {
    match model.rsplit_once('#') {
        Some((base, variant)) if !variant.is_empty() => (base, Some(variant)),
        _ => (model, None),
    }
}

fn insert_claude_agent(
    agents: &mut Map<String, Value>,
    name: &str,
    description: &str,
    prompt: &str,
    tools: Option<&[&str]>,
    model: Option<&str>,
) {
    let mut spec = Map::new();
    spec.insert("description".into(), json!(description));
    spec.insert("prompt".into(), json!(prompt));
    if let Some(tools) = tools {
        spec.insert("tools".into(), json!(tools));
    }
    if let Some(model) = model {
        spec.insert("model".into(), json!(split_model_variant(model).0));
    }
    agents.insert(name.to_string(), Value::Object(spec));
}

fn push_model_args(cmd: &mut Vec<String>, model: &str) {
    let (base, effort) = split_model_variant(model);
    cmd.push("--model".into());
    cmd.push(base.into());
    if let Some(effort) = effort {
        cmd.push("--effort".into());
        cmd.push(effort.into());
    }
}

fn track_subtask(
    state: &mut HashMap<String, bool>,
    on_subtask: Option<&SubtaskCallback>,
    label: &str,
    done: bool,
) {
    if label.is_empty() {
        return;
    }
    if state.get(label).copied() == Some(done) {
        return;
    }
    state.insert(label.to_string(), done);
    if let Some(callback) = on_subtask {
        callback(SUBTASK_LIST, label, done);
    }
}

fn read_claude_event(
    ev: &Value,
    detected_model: &mut Option<String>,
    steps: &AtomicU64,
    last_step: &Mutex<Option<String>>,
    subagent_by_id: &mut HashMap<String, String>,
    subtask_state: &mut HashMap<String, bool>,
    on_subtask: Option<&SubtaskCallback>,
    tracker: &mut Option<ClaudeStreamTracker>,
    result_ev: &mut Option<Value>,
) {
    let ev_type = ev.get("type").and_then(Value::as_str).unwrap_or("");
    match ev_type {
        "assistant" => {
            let parent = ev.get("parent_tool_use_id").filter(|v| is_truthy(v));
            if let Some(message) = ev.get("message").and_then(Value::as_object) {
                if parent.is_none()
                    && let Some(model) = message
                        .get("model")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|model| !model.is_empty() && *model != "<synthetic>")
                {
                    *detected_model = Some(model.to_string());
                }
                let content: &[Value] = message
                    .get("content")
                    .and_then(Value::as_array)
                    .map(Vec::as_slice)
                    .unwrap_or(&[]);
                for item in content {
                    if item.get("type").and_then(Value::as_str) != Some("tool_use") {
                        continue;
                    }
                    steps.fetch_add(1, Ordering::SeqCst);
                    let described = describe_claude_tool(item);
                    *last_step.lock().unwrap() = Some(described);
                    let tname = item.get("name").and_then(Value::as_str).unwrap_or("");
                    let inp = item.get("input").and_then(Value::as_object);
                    let tid = item.get("id").and_then(Value::as_str).unwrap_or("");
                    if tname == "Agent" || tname == "Task" {
                        let desc = inp
                            .and_then(|map| map.get("description"))
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim()
                            .to_string();
                        let stype = inp
                            .and_then(|map| map.get("subagent_type"))
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim()
                            .to_string();
                        let role = if !stype.is_empty() {
                            stype.as_str()
                        } else if !desc.is_empty() {
                            desc.as_str()
                        } else {
                            "subagent"
                        };
                        let label = subagent_label(role, &truncate_chars(&desc, 120));
                        if !tid.is_empty() {
                            subagent_by_id.insert(tid.to_string(), label.clone());
                        }
                        track_subtask(subtask_state, on_subtask, &label, false);
                    } else if tname == "TodoWrite" {
                        let todos = inp
                            .and_then(|map| map.get("todos"))
                            .and_then(Value::as_array)
                            .map(Vec::as_slice)
                            .unwrap_or(&[]);
                        for todo in todos {
                            let Some(todo) = todo.as_object() else {
                                continue;
                            };
                            let content = todo
                                .get("content")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .trim();
                            if content.is_empty() {
                                continue;
                            }
                            let completed = todo
                                .get("status")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_lowercase()
                                == "completed";
                            let label = truncate_chars(content, 160);
                            track_subtask(subtask_state, on_subtask, &label, completed);
                        }
                    }
                }
            }
        }
        "user" => {
            for item in message_content(ev) {
                if item.get("type").and_then(Value::as_str) != Some("tool_result") {
                    continue;
                }
                let tid = item
                    .get("tool_use_id")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let is_error = item.get("is_error").map(is_truthy).unwrap_or(false);
                if let Some(label) = subagent_by_id.get(tid).cloned()
                    && !is_error
                {
                    subagent_by_id.remove(tid);
                    track_subtask(subtask_state, on_subtask, &label, true);
                }
            }
        }
        "stream_event" => {
            let parent = ev.get("parent_tool_use_id").map(is_truthy).unwrap_or(false);
            if let Some(tracker) = tracker.as_mut()
                && !parent
            {
                tracker.handle(ev);
            }
        }
        "system" => {
            let cid = ev.get("session_id").and_then(Value::as_str).unwrap_or("");
            if let Some(tracker) = tracker.as_mut()
                && !cid.is_empty()
            {
                tracker.begin(Some(cid));
            }
        }
        "result" => {
            *result_ev = Some(ev.clone());
        }
        _ => {}
    }
}

/// Request for [`ClaudeAgent::run_streaming`].
pub struct ClaudeStreamRequest {
    pub cmd: Vec<String>,
    pub cwd: PathBuf,
    pub source_roots: Vec<PathBuf>,
    pub readonly_roots: Vec<PathBuf>,
    pub env: HashMap<String, String>,
    pub timeout: Duration,
    pub procs: Option<Arc<ProcRegistry>>,
    pub stdin_text: Option<String>,
    pub on_progress: Option<ProgressCallback>,
    pub on_subtask: Option<SubtaskCallback>,
    pub log_path: Option<PathBuf>,
    pub session_id: Option<String>,
    pub default_model: Option<String>,
    pub card_id: Option<String>,
    pub live_store: Option<Arc<LiveTranscriptStore>>,
}

impl ClaudeStreamRequest {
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
            stdin_text: None,
            on_progress: None,
            on_subtask: None,
            log_path: None,
            session_id: None,
            default_model: None,
            card_id: None,
            live_store: None,
        }
    }
}

fn sandbox_enabled(env: &HashMap<String, String>) -> bool {
    env.get("BELPHEGOR_SANDBOX_ENABLED")
        .map(|value| {
            !matches!(
                value.trim().to_ascii_lowercase().as_str(),
                "0" | "false" | "no" | "off"
            )
        })
        .unwrap_or(true)
}

/// Host-mode Claude Code provider.
#[derive(Clone, Debug)]
pub struct ClaudeAgent {
    pub claude_bin: String,
    pub state_root: PathBuf,
    pub max_turns: usize,
    pub models: Vec<String>,
    pub model: Option<String>,
    pub auditor_models: Vec<String>,
    pub auditor_model: Option<String>,
    pub worker_model: Option<String>,
    pub researcher_model: Option<String>,
    pub integrator_model: Option<String>,
    pub reviewer_model: Option<String>,
    pub base_env: HashMap<String, String>,
    pub config_env: HashMap<String, String>,
}

impl ClaudeAgent {
    pub fn new(claude_bin: impl Into<String>, base_env: HashMap<String, String>) -> Self {
        let config_env = base_env.clone();
        let base_env = filter_secret_keys(&base_env, CLAUDE_SECRET_KEYS);
        Self {
            claude_bin: claude_bin.into(),
            state_root: expand_tilde("~/.local/share/belphegor"),
            max_turns: 100,
            models: Vec::new(),
            model: None,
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
        let claude_bin = env
            .get("CLAUDE_BIN")
            .filter(|value| !value.is_empty())
            .cloned()
            .or_else(|| which("claude"))
            .unwrap_or_else(|| expand_tilde("~/.local/bin/claude").display().to_string());
        let state_root = expand_tilde(
            env.get("BELPHEGOR_STATE_ROOT")
                .map(String::as_str)
                .unwrap_or("~/.local/share/belphegor"),
        );
        let models = parse_model_list(env.get("BELPHEGOR_CLAUDE_MODEL").map(String::as_str));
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
        let mut agent = Self::new(claude_bin, env.clone());
        agent.state_root = state_root;
        agent.models = models;
        agent.model = model;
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
        vec![self.claude_bin.clone()]
    }

    pub fn agents_json(&self) -> String {
        let researcher_model = self
            .researcher_model
            .as_deref()
            .or(self.worker_model.as_deref());
        let integrator_model = self
            .integrator_model
            .as_deref()
            .or(self.worker_model.as_deref());
        let reviewer_model = self
            .reviewer_model
            .as_deref()
            .or(self.worker_model.as_deref());
        let mut agents = Map::new();
        insert_claude_agent(
            &mut agents,
            "researcher",
            "Read-only codebase researcher for exploration and investigation",
            "Explore the codebase using only read-only tools and report findings.",
            Some(&["Read", "Grep", "Glob"]),
            researcher_model,
        );
        insert_claude_agent(
            &mut agents,
            "worker",
            "Worker subagent for scoped implementation tasks",
            "Complete the assigned implementation task using all available tools. Do not commit or push.",
            None,
            self.worker_model.as_deref(),
        );
        insert_claude_agent(
            &mut agents,
            "integrator",
            "Integrator subagent for applying combined changes and running final checks",
            "Integrate the workstream results, resolve shared files, run the relevant checks, and make the single commit. Do not push.",
            None,
            integrator_model,
        );
        insert_claude_agent(
            &mut agents,
            "reviewer",
            "Independent read-only reviewer for diffs and test results",
            REVIEWER_INSTRUCTIONS.trim(),
            Some(&["Read", "Grep", "Glob"]),
            reviewer_model,
        );
        insert_claude_agent(
            &mut agents,
            "Explore",
            "Read-only explorer for locating and summarizing code",
            "Explore the codebase using only read-only tools and report findings.",
            Some(&["Read", "Grep", "Glob"]),
            researcher_model,
        );
        insert_claude_agent(
            &mut agents,
            "general-purpose",
            "Worker subagent for implementation and exploration tasks",
            "Complete the assigned task using all available tools.",
            None,
            self.worker_model.as_deref(),
        );
        serde_json::to_string(&Value::Object(agents)).unwrap_or_else(|_| "{}".to_string())
    }

    pub fn reviewer_agents_json(&self) -> String {
        self.agents_json()
    }

    pub fn build_host_cmd(
        &self,
        session_id: &str,
        prompt: &str,
        system_instructions: &str,
        resume: bool,
        model_override: Option<&str>,
    ) -> Vec<String> {
        let mut cmd = vec![
            self.claude_bin.clone(),
            "-p".into(),
            prompt.into(),
            "--output-format".into(),
            "stream-json".into(),
            "--verbose".into(),
            "--include-partial-messages".into(),
            "--max-turns".into(),
            self.max_turns.to_string(),
            // Headless runs have no one to answer prompts. Claude Code no
            // longer honors `--dangerously-skip-permissions` (runs silently
            // fall back to `default` and every Bash call is refused), so use
            // auto mode: its classifier approves routine actions while the
            // daemon's OS sandbox stays the confinement boundary.
            "--permission-mode".into(),
            "auto".into(),
            "--append-system-prompt".into(),
            system_instructions.into(),
            "--agents".into(),
            self.agents_json(),
        ];
        let effective_model = model_override.or(self.model.as_deref());
        if let Some(model) = effective_model.filter(|model| !model.is_empty()) {
            push_model_args(&mut cmd, model);
        }
        if resume {
            cmd.push("--resume".into());
        } else {
            cmd.push("--session-id".into());
        }
        cmd.push(session_id.into());
        cmd
    }

    pub fn run_streaming(&self, req: ClaudeStreamRequest) -> Result<AgentResult, AgentError> {
        let store = req.live_store.clone().or_else(|| Some(global_store()));
        let mut tracker = if req.session_id.is_some() {
            Some(ClaudeStreamTracker::new(
                store,
                None,
                req.card_id.as_deref(),
                "claude",
            ))
        } else {
            None
        };
        // Seed the tracker with the caller's session id when present.
        if let (Some(tracker), Some(session_id)) = (tracker.as_mut(), req.session_id.as_deref()) {
            tracker.begin(Some(session_id));
        }

        let mut log_file = match req.log_path.as_ref() {
            Some(path) => {
                if let Some(parent) = path.parent()
                    && !parent.as_os_str().is_empty()
                {
                    fs::create_dir_all(parent).map_err(|e| AgentError::Other(e.to_string()))?;
                }
                let file = OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(path)
                    .map_err(|e| AgentError::Other(e.to_string()))?;
                Some(file)
            }
            None => None,
        };

        let spec = StreamSpec {
            cmd: req.cmd.clone(),
            cwd: req.cwd.clone(),
            env: req.env.clone(),
            timeout: req.timeout,
            card_id: req.card_id.clone(),
            container: None,
            stdin_text: req.stdin_text.clone(),
            source_roots: req.source_roots.clone(),
            readonly_roots: req.readonly_roots.clone(),
        };
        let mut sp =
            spawn_stream(spec, req.procs.clone()).map_err(|e| AgentError::Other(e.to_string()))?;

        let steps = Arc::new(AtomicU64::new(0));
        let last_step = Arc::new(Mutex::new(None::<String>));
        let _ticker = req.on_progress.clone().map(|callback| {
            spawn_progress_ticker(
                move |elapsed, current_steps, last| callback(elapsed, current_steps, last),
                Arc::clone(&steps),
                Arc::clone(&last_step),
                "starting",
            )
        });

        let mut result_ev: Option<Value> = None;
        let mut detected_model: Option<String> =
            req.default_model.clone().or_else(|| self.model.clone());
        let mut subagent_by_id: HashMap<String, String> = HashMap::new();
        let mut subtask_state: HashMap<String, bool> = HashMap::new();

        let read_result: io::Result<()> = (|| {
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
                let line = raw.trim_end_matches(['\r', '\n']);
                if let Some(file) = log_file.as_mut() {
                    let _ = writeln!(file, "{line}");
                    let _ = file.flush();
                }
                let Some(ev) = parse_json_line(line) else {
                    continue;
                };
                read_claude_event(
                    &ev,
                    &mut detected_model,
                    &steps,
                    &last_step,
                    &mut subagent_by_id,
                    &mut subtask_state,
                    req.on_subtask.as_ref(),
                    &mut tracker,
                    &mut result_ev,
                );
            }
            Ok(())
        })();
        drop(_ticker);
        if let Some(tracker) = tracker.as_mut() {
            tracker.close();
        }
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
        let Some(result_ev) = result_ev else {
            let stderr = sp.read_stderr();
            let stderr_tail = tail_chars(&stderr, 2000).trim().to_string();
            return Ok(AgentResult::error(
                format!("⚠️ Claude failed (exit {exit}):\n\n```\n{stderr_tail}\n```"),
                req.session_id.clone(),
                detected_model,
            ));
        };

        if detected_model.is_none()
            && let Some(usage) = result_ev.get("modelUsage").and_then(Value::as_object)
        {
            let mut keys: Vec<String> = usage
                .keys()
                .map(|key| key.trim().to_string())
                .filter(|key| !key.is_empty())
                .collect();
            if let Some(first) = keys.drain(..).next() {
                detected_model = Some(first);
            }
        }

        let text = result_ev
            .get("result")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let subtype = result_ev
            .get("subtype")
            .and_then(Value::as_str)
            .unwrap_or("success");
        let is_err = result_ev.get("is_error").map(is_truthy).unwrap_or(false);
        if subtype != "success" {
            return Ok(AgentResult::error(
                format!("⚠️ Claude stopped early ({subtype}).\n\n{text}").trim(),
                req.session_id.clone(),
                detected_model,
            ));
        }
        if is_err {
            return Ok(AgentResult::error(
                format!("⚠️ Claude ended with an error:\n\n{text}"),
                req.session_id.clone(),
                detected_model,
            ));
        }
        Ok(AgentResult::new(
            if text.is_empty() {
                "(no output)"
            } else {
                &text
            },
            req.session_id.clone(),
            detected_model,
        ))
    }

    pub fn run_task(&self, request: RunTaskRequest<'_>) -> Result<AgentResult, AgentError> {
        let req = &request;
        let sid = req
            .session_id
            .filter(|value| !value.is_empty())
            .map(str::to_string)
            .unwrap_or_else(uuid4);
        if !req.resume
            && let Some(callback) = &req.hooks.on_session_id
        {
            callback(&sid);
        }
        let log_path = req.log_dir.join(format!("{sid}.jsonl"));
        let candidates = resolve_model_candidates(req.model_override, &self.models, false);
        let store = req.live_store.clone().unwrap_or_else(global_store);
        let outcome = (|| -> Result<AgentResult, AgentError> {
            let mut last_res: Option<AgentResult> = None;
            for (idx, effective_model) in candidates.iter().enumerate() {
                if idx > 0
                    && let Some(cancelled) = &req.hooks.cancelled
                    && cancelled()
                {
                    return Ok(last_res.unwrap());
                }
                let cmd = self.build_host_cmd(
                    &sid,
                    req.prompt,
                    req.system_instructions,
                    req.resume,
                    effective_model.as_deref(),
                );
                let mut env = self.base_env.clone();
                env.insert("GIT_TERMINAL_PROMPT".into(), "0".into());
                if let Some(extra) = req.env_extra {
                    env.extend(extra.iter().map(|(k, v)| (k.clone(), v.clone())));
                }
                if let Some(worker) = &self.worker_model {
                    env.insert(
                        "CLAUDE_CODE_SUBAGENT_MODEL".into(),
                        split_model_variant(worker).0.into(),
                    );
                }
                if sandbox_enabled(&env) {
                    env.insert("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB".into(), "0".into());
                }
                let stream_req = ClaudeStreamRequest {
                    cmd,
                    cwd: req.cwd.to_path_buf(),
                    source_roots: req.source_roots.to_vec(),
                    readonly_roots: req.readonly_roots.to_vec(),
                    env,
                    timeout: req.timeout,
                    procs: req.procs.clone(),
                    stdin_text: None,
                    on_progress: req.hooks.on_progress.clone(),
                    on_subtask: req.hooks.on_subtask.clone(),
                    log_path: Some(log_path.clone()),
                    session_id: Some(sid.clone()),
                    default_model: effective_model.clone(),
                    card_id: Some(req.task_id.to_string()),
                    live_store: Some(Arc::clone(&store)),
                };
                let res = self.run_streaming(stream_req)?;
                let should_fallback = res.is_error
                    && idx + 1 < candidates.len()
                    && is_model_fallback_error(Some(&res.text));
                last_res = Some(res);
                if should_fallback {
                    continue;
                }
                return Ok(last_res.unwrap());
            }
            Ok(last_res.unwrap())
        })();
        store.end(&sid, 30.0);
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
        let base_cmd = vec![
            self.claude_bin.clone(),
            "-p".to_string(),
            "--output-format".to_string(),
            "stream-json".to_string(),
            "--verbose".to_string(),
            "--allowedTools".to_string(),
            "Read,Grep,Glob".to_string(),
            "--append-system-prompt".to_string(),
            auditor_prompt.to_string(),
        ];
        let candidates: Vec<Option<String>> = if self.auditor_models.is_empty() {
            vec![None]
        } else {
            self.auditor_models.iter().cloned().map(Some).collect()
        };
        let mut last: Option<AgentResult> = None;
        for (idx, audit_model) in candidates.iter().enumerate() {
            let mut cmd = base_cmd.clone();
            if let Some(model) = audit_model.as_deref().filter(|model| !model.is_empty()) {
                push_model_args(&mut cmd, model);
            }
            let mut env = self.base_env.clone();
            env.insert("GIT_TERMINAL_PROMPT".to_string(), "0".to_string());
            if sandbox_enabled(&env) {
                env.insert("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB".into(), "0".into());
            }
            let res = self.run_streaming(ClaudeStreamRequest {
                cmd,
                cwd: cwd.to_path_buf(),
                source_roots: repo_roots.to_vec(),
                readonly_roots: readonly_roots.to_vec(),
                env,
                timeout,
                procs: procs.clone(),
                stdin_text: Some(dossier.to_string()),
                on_progress: None,
                on_subtask: None,
                log_path: None,
                session_id: None,
                default_model: None,
                card_id: None,
                live_store: None,
            })?;
            let fallback = res.is_error
                && idx + 1 < candidates.len()
                && is_model_fallback_error(Some(&res.text));
            if fallback {
                let next_model = candidates[idx + 1].as_deref().unwrap_or("default");
                tracing::warn!(
                    task = task_id,
                    model = audit_model.as_deref().unwrap_or("default"),
                    next = next_model,
                    "claude auditor model failed; retrying"
                );
                last = Some(res);
                continue;
            }
            return Ok(res.text);
        }
        Ok(last.map(|res| res.text).unwrap_or_default())
    }

    fn transcript_files_for(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> Vec<PathBuf> {
        let mut files = Vec::new();
        let primary = log_dir.join(format!("{session_id}.jsonl"));
        if primary.is_file() {
            files.push(primary);
        }
        let glob_children = |base: &Path, out: &mut Vec<PathBuf>| {
            if let Ok(entries) = fs::read_dir(base) {
                for entry in entries.flatten() {
                    let candidate = entry.path().join(format!("{session_id}.jsonl"));
                    if candidate.is_file() {
                        out.push(candidate);
                    }
                }
            }
        };
        let host_projects = expand_tilde("~/.claude/projects");
        if host_projects.is_dir() {
            glob_children(&host_projects, &mut files);
        }
        if let Some(task_id) = task_id.filter(|id| !id.is_empty())
            && self.state_root.is_dir()
        {
            let task_proj = self
                .state_root
                .join(format!("task-{task_id}"))
                .join("projects");
            if task_proj.is_dir() {
                glob_children(&task_proj, &mut files);
            }
        }
        files
    }

    fn project_roots(&self, task_id: Option<&str>) -> Vec<PathBuf> {
        let mut roots = Vec::new();
        let host = expand_tilde("~/.claude/projects");
        if host.is_dir() {
            roots.push(host);
        }
        if let Some(task_id) = task_id.filter(|id| !id.is_empty()) {
            for root in [
                self.state_root
                    .join("state")
                    .join(format!("task-{task_id}"))
                    .join("projects"),
                self.state_root
                    .join(format!("task-{task_id}"))
                    .join("projects"),
            ] {
                if root.is_dir() {
                    roots.push(root);
                }
            }
        }
        roots
    }

    fn subagent_transcript_files(&self, session_id: &str, task_id: Option<&str>) -> Vec<PathBuf> {
        let mut files = Vec::new();
        let mut seen: std::collections::HashSet<PathBuf> = std::collections::HashSet::new();
        for base in self.project_roots(task_id) {
            let Ok(projects) = fs::read_dir(&base) else {
                continue;
            };
            for project in projects.flatten() {
                let sub = project.path().join(session_id).join("subagents");
                let Ok(entries) = fs::read_dir(&sub) else {
                    continue;
                };
                let mut candidates: Vec<PathBuf> =
                    entries
                        .flatten()
                        .map(|entry| entry.path())
                        .filter(|path| {
                            path.is_file()
                                && path.file_name().and_then(|name| name.to_str()).is_some_and(
                                    |name| name.starts_with("agent-") && name.ends_with(".jsonl"),
                                )
                        })
                        .collect();
                candidates.sort();
                for candidate in candidates {
                    let resolved =
                        fs::canonicalize(&candidate).unwrap_or_else(|_| candidate.clone());
                    if seen.insert(resolved) {
                        files.push(candidate);
                    }
                }
            }
        }
        files
    }

    fn transcript_files(&self, session_id: &str, log_dir: &Path) -> Vec<PathBuf> {
        self.transcript_files_for(session_id, log_dir, None)
    }

    fn claude_input_json(item: &Value) -> String {
        let input = item
            .get("input")
            .filter(|value| is_truthy(value))
            .cloned()
            .unwrap_or_else(|| json!({}));
        truncate_chars(&python_json_dumps(&input), 800)
    }

    pub fn extract_tool_calls(&self, session_id: &str, log_dir: &Path) -> Vec<String> {
        let files = self.transcript_files(session_id, log_dir);
        if files.is_empty() {
            return vec!["(session transcript not found)".to_string()];
        }
        let mut calls: Vec<(String, String, String)> = Vec::new();
        let mut errors: std::collections::HashSet<String> = std::collections::HashSet::new();
        for file in files {
            for entry in iter_jsonl(&file) {
                if entry
                    .get("parent_tool_use_id")
                    .map(is_truthy)
                    .unwrap_or(false)
                {
                    continue;
                }
                for item in message_content(&entry) {
                    match item.get("type").and_then(Value::as_str).unwrap_or("") {
                        "tool_use" => {
                            let id = truthy_str(item.get("id"));
                            let name = {
                                let name = truthy_str(item.get("name"));
                                if name.is_empty() {
                                    "?".to_string()
                                } else {
                                    name
                                }
                            };
                            calls.push((id, name, Self::claude_input_json(item)));
                        }
                        "tool_result" if item.get("is_error").map(is_truthy).unwrap_or(false) => {
                            errors.insert(truthy_str(item.get("tool_use_id")));
                        }
                        _ => {}
                    }
                }
            }
        }
        let mut unique: HashMap<String, (String, String)> = HashMap::new();
        let mut order: Vec<String> = Vec::new();
        for (id, name, input) in calls {
            if !unique.contains_key(&id) {
                order.push(id.clone());
            }
            unique.insert(id, (name, input));
        }
        if order.is_empty() {
            return vec!["(no tool calls recorded)".to_string()];
        }
        order
            .into_iter()
            .map(|id| {
                let (name, input) = &unique[&id];
                format_tool_call(name, input, errors.contains(&id))
            })
            .collect()
    }

    pub fn extract_subagent_audits(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> Vec<SubagentAudit> {
        let files = self.transcript_files_for(session_id, log_dir, task_id);
        if files.is_empty() {
            return Vec::new();
        }
        let mut order: Vec<String> = Vec::new();
        let mut meta: HashMap<String, (String, String)> = HashMap::new();
        let mut reports: HashMap<String, String> = HashMap::new();
        let mut child_calls: HashMap<String, Vec<(String, String, String)>> = HashMap::new();
        let mut child_errors: HashMap<String, std::collections::HashSet<String>> = HashMap::new();

        for file in files {
            for entry in iter_jsonl(&file) {
                let content = entry
                    .get("message")
                    .and_then(Value::as_object)
                    .and_then(|message| message.get("content"));
                let Some(Value::Array(content)) = content else {
                    continue;
                };
                let parent_tid = truthy_str(entry.get("parent_tool_use_id"));
                if !parent_tid.is_empty() {
                    for item in content {
                        match item.get("type").and_then(Value::as_str).unwrap_or("") {
                            "tool_use" => {
                                let id = truthy_str(item.get("id"));
                                let name = {
                                    let name = truthy_str(item.get("name"));
                                    if name.is_empty() {
                                        "?".to_string()
                                    } else {
                                        name
                                    }
                                };
                                child_calls.entry(parent_tid.clone()).or_default().push((
                                    id,
                                    name,
                                    Self::claude_input_json(item),
                                ));
                            }
                            "tool_result"
                                if item.get("is_error").map(is_truthy).unwrap_or(false) =>
                            {
                                child_errors
                                    .entry(parent_tid.clone())
                                    .or_default()
                                    .insert(truthy_str(item.get("tool_use_id")));
                            }
                            _ => {}
                        }
                    }
                } else {
                    for item in content {
                        match item.get("type").and_then(Value::as_str).unwrap_or("") {
                            "tool_use"
                                if matches!(
                                    item.get("name").and_then(Value::as_str),
                                    Some("Agent" | "Task")
                                ) =>
                            {
                                let tid = truthy_str(item.get("id"));
                                if tid.is_empty() {
                                    continue;
                                }
                                let empty = Map::new();
                                let inp = item
                                    .get("input")
                                    .and_then(Value::as_object)
                                    .unwrap_or(&empty);
                                let desc_raw = {
                                    let value = truthy_str(inp.get("description"));
                                    if value.is_empty() {
                                        let stype = truthy_str(inp.get("subagent_type"));
                                        if stype.is_empty() {
                                            "subagent".to_string()
                                        } else {
                                            stype
                                        }
                                    } else {
                                        value
                                    }
                                };
                                let desc = desc_raw.trim().to_string();
                                let stype = truthy_str(inp.get("subagent_type")).trim().to_string();
                                let label = if !stype.is_empty()
                                    && !desc.to_lowercase().contains(&stype.to_lowercase())
                                {
                                    format!("{desc} ({stype})")
                                } else {
                                    desc.clone()
                                };
                                let prompt_source = truthy_str(inp.get("prompt"));
                                let prompt_raw = if prompt_source.is_empty() {
                                    desc.clone()
                                } else {
                                    prompt_source
                                };
                                let prompt = truncate_chars(prompt_raw.trim(), 2000);
                                if !meta.contains_key(&tid) {
                                    order.push(tid.clone());
                                }
                                meta.insert(tid, (truncate_chars(&label, 160), prompt));
                            }
                            "tool_result" => {
                                let tid = truthy_str(item.get("tool_use_id"));
                                if meta.contains_key(&tid) {
                                    let txt = extract_result_text(
                                        item.get("content").unwrap_or(&Value::Null),
                                    );
                                    if !txt.is_empty() {
                                        reports.insert(tid, truncate_chars(&txt, 2500));
                                    }
                                }
                            }
                            _ => {}
                        }
                    }
                }
            }
        }

        // On-disk Claude subagent JSONL files (legacy state_root or host ~/.claude).
        let mut sub_dirs: Vec<PathBuf> = self
            .subagent_transcript_files(session_id, task_id)
            .into_iter()
            .filter_map(|path| path.parent().map(Path::to_path_buf))
            .collect();
        for base in self.project_roots(task_id) {
            if let Ok(entries) = fs::read_dir(&base) {
                for project in entries.flatten() {
                    let candidate = project.path().join("subagents");
                    if candidate.is_dir() {
                        sub_dirs.push(candidate);
                    }
                }
            }
        }
        let mut seen_subfiles: std::collections::HashSet<PathBuf> =
            std::collections::HashSet::new();
        for sdir in sub_dirs {
            let Ok(entries) = fs::read_dir(&sdir) else {
                continue;
            };
            let mut subfiles: Vec<PathBuf> = entries
                .flatten()
                .map(|entry| entry.path())
                .filter(|path| {
                    path.is_file()
                        && path
                            .file_name()
                            .and_then(|name| name.to_str())
                            .is_some_and(|name| {
                                name.starts_with("agent-") && name.ends_with(".jsonl")
                            })
                })
                .collect();
            subfiles.sort();
            for sf in subfiles {
                let resolved = fs::canonicalize(&sf).unwrap_or_else(|_| sf.clone());
                if !seen_subfiles.insert(resolved) {
                    continue;
                }
                let stem = sf
                    .file_stem()
                    .map(|name| name.to_string_lossy().into_owned())
                    .unwrap_or_default();
                let sid_key = format!("file:{stem}");
                let mut s_calls: Vec<(String, String, String)> = Vec::new();
                let mut s_errs: std::collections::HashSet<String> =
                    std::collections::HashSet::new();
                let mut s_prompt = String::new();
                let mut s_report = String::new();
                for entry in iter_jsonl(&sf) {
                    let empty = Map::new();
                    let msg = entry
                        .get("message")
                        .and_then(Value::as_object)
                        .unwrap_or(&empty);
                    let role = {
                        let role = truthy_str(msg.get("role"));
                        if role.is_empty() {
                            truthy_str(entry.get("type"))
                        } else {
                            role
                        }
                    };
                    let content = msg.get("content");
                    if role == "user" && s_prompt.is_empty() {
                        s_prompt = truncate_chars(
                            &extract_result_text(content.unwrap_or(&Value::Null)),
                            2000,
                        );
                    }
                    if let Some(Value::Array(items)) = content {
                        for item in items {
                            match item.get("type").and_then(Value::as_str).unwrap_or("") {
                                "tool_use" => {
                                    let id = truthy_str(item.get("id"));
                                    let name = {
                                        let name = truthy_str(item.get("name"));
                                        if name.is_empty() {
                                            "?".to_string()
                                        } else {
                                            name
                                        }
                                    };
                                    s_calls.push((id, name, Self::claude_input_json(item)));
                                }
                                "tool_result"
                                    if item.get("is_error").map(is_truthy).unwrap_or(false) =>
                                {
                                    s_errs.insert(truthy_str(item.get("tool_use_id")));
                                }
                                "text" if role == "assistant" => {
                                    let text = truthy_str(item.get("text"));
                                    if !text.is_empty() {
                                        s_report = truncate_chars(text.trim(), 2500);
                                    }
                                }
                                _ => {}
                            }
                        }
                    } else if role == "assistant"
                        && let Some(Value::String(text)) = content
                        && !text.trim().is_empty()
                    {
                        s_report = truncate_chars(text.trim(), 2500);
                    }
                }
                let mut matched_tid: Option<String> = None;
                for tid in &order {
                    let has_calls = child_calls.get(tid).is_some_and(|calls| !calls.is_empty());
                    let (_, meta_prompt) = &meta[tid];
                    if has_calls || s_prompt.is_empty() || meta_prompt.is_empty() {
                        continue;
                    }
                    let s_head = truncate_chars(&s_prompt, 120);
                    let m_head = truncate_chars(meta_prompt, 120);
                    if meta_prompt.contains(&s_head) || s_prompt.contains(&m_head) {
                        matched_tid = Some(tid.clone());
                        break;
                    }
                }
                if let Some(tid) = matched_tid {
                    child_calls.insert(tid.clone(), s_calls);
                    child_errors.insert(tid.clone(), s_errs);
                    if !s_report.is_empty()
                        && reports.get(&tid).map(|r| r.is_empty()).unwrap_or(true)
                    {
                        reports.insert(tid, s_report);
                    }
                } else if !s_calls.is_empty() || !s_report.is_empty() {
                    order.push(sid_key.clone());
                    meta.insert(sid_key.clone(), (stem, s_prompt));
                    child_calls.insert(sid_key.clone(), s_calls);
                    child_errors.insert(sid_key.clone(), s_errs);
                    if !s_report.is_empty() {
                        reports.insert(sid_key, s_report);
                    }
                }
            }
        }

        let mut audits = Vec::new();
        for tid in order {
            let Some((name, prompt)) = meta.get(&tid).cloned() else {
                continue;
            };
            let errs = child_errors.get(&tid).cloned().unwrap_or_default();
            let mut unique: HashMap<String, (String, String)> = HashMap::new();
            let mut c_order: Vec<String> = Vec::new();
            if let Some(calls) = child_calls.get(&tid) {
                for (id, name, input) in calls {
                    if !unique.contains_key(id) {
                        c_order.push(id.clone());
                    }
                    unique.insert(id.clone(), (name.clone(), input.clone()));
                }
            }
            let formatted_calls: Vec<String> = c_order
                .into_iter()
                .map(|id| {
                    let (name, input) = &unique[&id];
                    format_tool_call(name, input, errs.contains(&id))
                })
                .collect();
            audits.push(SubagentAudit {
                id: tid.clone(),
                name,
                prompt,
                tool_calls: formatted_calls,
                final_report: reports.get(&tid).cloned().unwrap_or_default(),
            });
        }
        audits
    }

    fn line_context_tokens(raw: &[u8]) -> Option<i64> {
        let text = String::from_utf8_lossy(raw);
        let ev: Value = serde_json::from_str(&text).ok()?;
        let object = ev.as_object()?;
        if object.get("type").and_then(Value::as_str) != Some("assistant") {
            return None;
        }
        if object.get("parent_tool_use_id").is_some_and(is_truthy) {
            return None;
        }
        let message = object.get("message")?.as_object()?;
        let usage = message.get("usage")?.as_object()?;
        Some(
            json_int(usage.get("input_tokens"))
                + json_int(usage.get("cache_read_input_tokens"))
                + json_int(usage.get("cache_creation_input_tokens")),
        )
    }

    /// `ClaudeAgent.last_context_tokens` (`providers/claude.py`): input +
    /// cache tokens of the last main-session assistant message, read from the
    /// end of the transcript in 256 KiB chunks.
    pub fn last_context_tokens(
        &self,
        session_id: &str,
        log_dir: Option<&Path>,
        task_id: Option<&str>,
    ) -> Option<i64> {
        let primary = log_dir.map(|dir| dir.join(format!("{session_id}.jsonl")));
        let files = match primary {
            Some(path) if path.is_file() => vec![path],
            _ => self.transcript_files_for(
                session_id,
                log_dir.unwrap_or_else(|| Path::new(".")),
                task_id,
            ),
        };
        for path in files {
            let Ok(metadata) = fs::metadata(&path) else {
                continue;
            };
            let size = metadata.len();
            if size == 0 {
                continue;
            }
            let Ok(mut file) = fs::File::open(&path) else {
                continue;
            };
            let mut pos = size;
            let mut partial: Vec<u8> = Vec::new();
            while pos > 0 {
                let step = (256 * 1024).min(pos);
                pos -= step;
                if file.seek(SeekFrom::Start(pos)).is_err() {
                    break;
                }
                let mut block = vec![0u8; step as usize];
                if file.read_exact(&mut block).is_err() {
                    break;
                }
                block.extend_from_slice(&partial);
                let mut lines: Vec<&[u8]> = block.split(|&byte| byte == b'\n').collect();
                if pos > 0 {
                    partial = lines.first().map(|line| line.to_vec()).unwrap_or_default();
                    if !lines.is_empty() {
                        lines.remove(0);
                    }
                }
                for raw in lines.iter().rev() {
                    if let Some(tokens) = Self::line_context_tokens(raw) {
                        return Some(tokens);
                    }
                }
            }
        }
        None
    }

    pub fn extract_usage_summary(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> UsageSummary {
        let primary = log_dir.join(format!("{session_id}.jsonl"));
        let files = if primary.is_file() {
            vec![primary]
        } else {
            self.transcript_files_for(session_id, log_dir, task_id)
        };
        if files.is_empty() {
            return UsageSummary::default();
        }
        let mut reported_total = 0.0_f64;
        let mut has_reported = false;
        let mut result_by_model: Vec<ModelUsage> = Vec::new();
        let mut msg_order: Vec<String> = Vec::new();
        let mut latest_by_msg_id: HashMap<String, (bool, String, Map<String, Value>)> =
            HashMap::new();
        let mut anon_msgs: Vec<(bool, String, Map<String, Value>)> = Vec::new();

        for file in files {
            for ev in iter_jsonl(&file) {
                match ev.get("type").and_then(Value::as_str).unwrap_or("") {
                    "result" => {
                        if let Some(value) = ev.get("total_cost_usd").filter(|v| !v.is_null())
                            && let Some(cost) = json_float(value)
                        {
                            reported_total += cost;
                            has_reported = true;
                        }
                        if let Some(model_usage) = ev.get("modelUsage").and_then(Value::as_object) {
                            for (mname, info) in model_usage {
                                let Some(info) = info.as_object() else {
                                    continue;
                                };
                                let m = {
                                    let trimmed = mname.trim();
                                    if trimmed.is_empty() {
                                        "claude".to_string()
                                    } else {
                                        trimmed.to_string()
                                    }
                                };
                                let index =
                                    match result_by_model.iter().position(|usage| usage.model == m)
                                    {
                                        Some(index) => index,
                                        None => {
                                            result_by_model.push(ModelUsage {
                                                model: m.clone(),
                                                ..ModelUsage::default()
                                            });
                                            result_by_model.len() - 1
                                        }
                                    };
                                let usage = &mut result_by_model[index];
                                usage.input_tokens += json_int(info.get("inputTokens"));
                                usage.output_tokens += json_int(info.get("outputTokens"));
                                usage.cache_read_tokens +=
                                    json_int(info.get("cacheReadInputTokens"));
                                usage.cache_write_tokens +=
                                    json_int(info.get("cacheCreationInputTokens"));
                                if let Some(cost) =
                                    info.get("costUSD").filter(|value| !value.is_null())
                                    && let Some(cost) = json_float(cost)
                                {
                                    usage.reported_cost_usd =
                                        Some(usage.reported_cost_usd.unwrap_or(0.0) + cost);
                                }
                            }
                        }
                    }
                    "assistant" => {
                        let empty = Map::new();
                        let msg = ev
                            .get("message")
                            .and_then(Value::as_object)
                            .unwrap_or(&empty);
                        let Some(usage) = msg.get("usage").and_then(Value::as_object) else {
                            continue;
                        };
                        let is_sub = ev.get("parent_tool_use_id").map(is_truthy).unwrap_or(false);
                        let raw_model = truthy_str(msg.get("model"));
                        let raw_model = if raw_model.is_empty() {
                            self.model.clone().unwrap_or_else(|| "claude".to_string())
                        } else {
                            raw_model
                        };
                        let m = {
                            let trimmed = raw_model.trim();
                            if trimmed.is_empty() {
                                "claude".to_string()
                            } else {
                                trimmed.to_string()
                            }
                        };
                        let mid = truthy_str(msg.get("id"));
                        if mid.is_empty() {
                            anon_msgs.push((is_sub, m, usage.clone()));
                        } else {
                            if !latest_by_msg_id.contains_key(&mid) {
                                msg_order.push(mid.clone());
                            }
                            latest_by_msg_id.insert(mid, (is_sub, m, usage.clone()));
                        }
                    }
                    _ => {}
                }
            }
        }

        let mut parent_by_model: Vec<ModelUsage> = Vec::new();
        let mut sub_by_model: Vec<ModelUsage> = Vec::new();
        let ordered: Vec<(bool, String, Map<String, Value>)> = msg_order
            .iter()
            .filter_map(|mid| latest_by_msg_id.get(mid).cloned())
            .chain(anon_msgs)
            .collect();
        for (is_sub, model, usage) in ordered {
            let bucket = if is_sub {
                &mut sub_by_model
            } else {
                &mut parent_by_model
            };
            let index = match bucket.iter().position(|item| item.model == model) {
                Some(index) => index,
                None => {
                    bucket.push(ModelUsage {
                        model: model.clone(),
                        ..ModelUsage::default()
                    });
                    bucket.len() - 1
                }
            };
            let item = &mut bucket[index];
            item.input_tokens += json_int(usage.get("input_tokens"));
            item.output_tokens += json_int(usage.get("output_tokens"));
            item.cache_read_tokens += json_int(usage.get("cache_read_input_tokens"));
            item.cache_write_tokens += json_int(usage.get("cache_creation_input_tokens"));
        }

        let (models, sub_models) = if !result_by_model.is_empty() {
            (result_by_model, Vec::new())
        } else {
            (parent_by_model, sub_by_model)
        };
        if has_reported {
            return UsageSummary {
                models,
                subagent_models: sub_models,
                reported_cost_usd: Some(reported_total),
                estimated_cost_usd: None,
                cost_note: "(reported by Claude Code)".to_string(),
            };
        }
        let mut known: Vec<f64> = Vec::new();
        for usage in models.iter().chain(sub_models.iter()) {
            if let Some(cost) = estimate_model_cost_usd(usage, &self.base_env) {
                known.push(cost);
            }
        }
        let est_total = if known.is_empty() {
            None
        } else {
            Some(known.iter().sum())
        };
        UsageSummary {
            models,
            subagent_models: sub_models,
            reported_cost_usd: None,
            estimated_cost_usd: est_total,
            cost_note: if est_total.is_some() {
                "(estimated via OpenRouter pricing)".to_string()
            } else {
                String::new()
            },
        }
    }
}

/// Module-level factory used by the runner (`claude::from_env`).
pub fn from_env(env: &HashMap<String, String>) -> ClaudeAgent {
    ClaudeAgent::from_env(env)
}

impl AuditProvider for ClaudeAgent {
    fn run_audit(
        &self,
        task_id: &str,
        auditor_prompt: &str,
        dossier: &str,
        cwd: &Path,
        timeout: Duration,
        procs: Option<Arc<ProcRegistry>>,
    ) -> Result<String, AgentError> {
        ClaudeAgent::run_audit(self, task_id, auditor_prompt, dossier, cwd, timeout, procs)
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
        ClaudeAgent::run_audit_with_roots(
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
        ClaudeAgent::run_audit_with_source_roots(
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
        ClaudeAgent::extract_tool_calls(self, session_id, log_dir)
    }

    fn extract_subagent_audits(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> Vec<SubagentAudit> {
        ClaudeAgent::extract_subagent_audits(self, session_id, log_dir, task_id)
    }

    fn extract_usage_summary(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> UsageSummary {
        ClaudeAgent::extract_usage_summary(self, session_id, log_dir, task_id)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::process::ProcRegistry;
    use crate::providers::common::REVIEWER_INSTRUCTIONS;
    use serde_json::json;
    use std::os::unix::fs::PermissionsExt;

    fn stream_event(event: Value, session_id: Option<&str>) -> Value {
        let mut map = Map::new();
        map.insert("type".into(), json!("stream_event"));
        map.insert("session_id".into(), json!(session_id));
        map.insert("parent_tool_use_id".into(), json!(null));
        map.insert("event".into(), event);
        Value::Object(map)
    }

    fn temp_script(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        fs::write(&path, body).unwrap();
        let mut perms = fs::metadata(&path).unwrap().permissions();
        perms.set_mode(0o755);
        fs::set_permissions(&path, perms).unwrap();
        path
    }

    fn script_printing(dir: &Path, events: &[Value]) -> PathBuf {
        let mut body = String::from("#!/bin/sh\ncat <<'EOF'\n");
        for event in events {
            body.push_str(&serde_json::to_string(event).unwrap());
            body.push('\n');
        }
        body.push_str("EOF\n");
        temp_script(dir, "fake-claude", &body)
    }

    #[test]
    fn stream_json_parsing_and_tool_call_extraction() {
        let tmp = tempfile::tempdir().unwrap();
        let log_path = tmp.path().join("sess-1.jsonl");
        let events = vec![
            json!({"type":"assistant","message":{"content":[
                {"type":"tool_use","id":"tu_1","name":"Read","input":{"file_path":"/work/a.py"}},
                {"type":"tool_use","id":"tu_2","name":"Bash","input":{"command":"false"}}
            ]}}),
            json!({"type":"user","message":{"content":[
                {"type":"tool_result","tool_use_id":"tu_2","is_error":true}
            ]}}),
            json!({"type":"result","subtype":"success","is_error":false,"result":"All done.\nSTATUS: DONE"}),
        ];
        let script = script_printing(tmp.path(), &events);
        let agent = ClaudeAgent::new(script.display().to_string(), HashMap::new());
        let mut req = ClaudeStreamRequest::new(
            vec![script.display().to_string()],
            tmp.path(),
            HashMap::new(),
            Duration::from_secs(30),
        );
        req.log_path = Some(log_path);
        req.session_id = Some("sess-1".into());
        let res = agent.run_streaming(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.text, "All done.\nSTATUS: DONE");
        let calls = agent.extract_tool_calls("sess-1", tmp.path());
        assert_eq!(calls.len(), 2);
        assert!(calls[0].contains("- Read:"));
        assert!(calls[1].contains("- Bash [ERROR/DENIED]:"));
    }

    #[test]
    fn live_subtask_sync_for_agents_and_todowrite() {
        let tmp = tempfile::tempdir().unwrap();
        let events = vec![
            json!({"type":"assistant","message":{"content":[
                {"type":"tool_use","id":"tu_agent_ok","name":"Agent","input":{"description":"Check auth flow","subagent_type":"Explore"}},
                {"type":"tool_use","id":"tu_agent_err","name":"Task","input":{"description":"Explore flaky check","subagent_type":"Explore"}},
                {"type":"tool_use","id":"tu_todo_1","name":"TodoWrite","input":{"todos":[
                    {"content":"Write tests","status":"in_progress"},
                    {"content":"Update docs","status":"pending"}
                ]}}
            ]}}),
            json!({"type":"user","message":{"content":[
                {"type":"tool_result","tool_use_id":"tu_agent_ok","is_error":false},
                {"type":"tool_result","tool_use_id":"tu_agent_err","is_error":true}
            ]}}),
            json!({"type":"assistant","message":{"content":[
                {"type":"tool_use","id":"tu_todo_2","name":"TodoWrite","input":{"todos":[
                    {"content":"Write tests","status":"completed"},
                    {"content":"Update docs","status":"pending"}
                ]}}
            ]}}),
            json!({"type":"result","subtype":"success","is_error":false,"result":"Done.\nSTATUS: DONE"}),
        ];
        let script = script_printing(tmp.path(), &events);
        let captured = Arc::new(Mutex::new(Vec::<(String, String, bool)>::new()));
        let sink = Arc::clone(&captured);
        let agent = ClaudeAgent::new(script.display().to_string(), HashMap::new());
        let mut req = ClaudeStreamRequest::new(
            vec![script.display().to_string()],
            tmp.path(),
            HashMap::new(),
            Duration::from_secs(30),
        );
        req.log_path = Some(tmp.path().join("s.jsonl"));
        req.session_id = Some("s".into());
        req.on_subtask = Some(Arc::new(move |cl, text, done| {
            sink.lock()
                .unwrap()
                .push((cl.to_string(), text.to_string(), done));
        }));
        let res = agent.run_streaming(req).unwrap();
        assert!(!res.is_error);
        let captured = captured.lock().unwrap().clone();
        assert_eq!(
            captured,
            vec![
                (
                    SUBTASK_LIST.into(),
                    "[subagent] Explore · Check auth flow".into(),
                    false
                ),
                (
                    SUBTASK_LIST.into(),
                    "[subagent] Explore · Explore flaky check".into(),
                    false
                ),
                (SUBTASK_LIST.into(), "Write tests".into(), false),
                (SUBTASK_LIST.into(), "Update docs".into(), false),
                (
                    SUBTASK_LIST.into(),
                    "[subagent] Explore · Check auth flow".into(),
                    true
                ),
                (SUBTASK_LIST.into(), "Write tests".into(), true),
            ]
        );
    }

    #[test]
    fn host_command_has_reviewer_agents_and_partial_messages() {
        let mut agent = ClaudeAgent::new("claude", HashMap::new());
        agent.reviewer_model = Some("sonnet".into());
        let cmd = agent.build_host_cmd(
            "11111111-2222-3333-4444-555555555555",
            "Review the diff",
            "Be coordinator.",
            false,
            None,
        );
        assert!(!cmd.iter().any(|arg| arg == "-v"));
        assert!(cmd.iter().any(|arg| arg == "--include-partial-messages"));
        let mode_pos = cmd
            .iter()
            .position(|arg| arg == "--permission-mode")
            .unwrap();
        assert_eq!(cmd[mode_pos + 1], "auto");
        assert!(
            !cmd.iter()
                .any(|arg| arg == "--dangerously-skip-permissions")
        );
        let agents_pos = cmd.iter().position(|arg| arg == "--agents").unwrap();
        let spec: Value = serde_json::from_str(&cmd[agents_pos + 1]).unwrap();
        for name in ["researcher", "worker", "integrator", "reviewer"] {
            assert!(spec.get(name).is_some(), "missing agent {name}");
        }
        assert_eq!(spec["reviewer"]["model"], "sonnet");
        assert_eq!(spec["reviewer"]["prompt"], REVIEWER_INSTRUCTIONS.trim());
        assert_eq!(spec["reviewer"]["tools"], json!(["Read", "Grep", "Glob"]));
        let expected_tail = vec!["--session-id", "11111111-2222-3333-4444-555555555555"];
        assert_eq!(&cmd[cmd.len() - 2..], expected_tail.as_slice());
    }

    #[test]
    fn model_variant_splits_into_model_and_effort_flags() {
        assert_eq!(split_model_variant("sonnet"), ("sonnet", None));
        assert_eq!(split_model_variant("sonnet#high"), ("sonnet", Some("high")));
        assert_eq!(split_model_variant("sonnet#"), ("sonnet#", None));
        assert_eq!(
            split_model_variant("provider/model#low"),
            ("provider/model", Some("low"))
        );
        assert_eq!(split_model_variant("a#b#medium"), ("a#b", Some("medium")));

        let mut agent = ClaudeAgent::new("claude", HashMap::new());
        agent.model = Some("sonnet#high".into());
        let cmd = agent.build_host_cmd(
            "11111111-2222-3333-4444-555555555555",
            "prompt",
            "system",
            false,
            None,
        );
        let model_pos = cmd.iter().position(|arg| arg == "--model").unwrap();
        assert_eq!(cmd[model_pos + 1], "sonnet");
        let effort_pos = cmd.iter().position(|arg| arg == "--effort").unwrap();
        assert_eq!(cmd[effort_pos + 1], "high");
        assert!(!cmd.iter().any(|arg| arg == "sonnet#high"));

        let mut audit_cmd = Vec::new();
        push_model_args(&mut audit_cmd, "opus#medium");
        assert_eq!(audit_cmd, vec!["--model", "opus", "--effort", "medium"]);
    }

    #[test]
    fn reviewer_agents_json_strips_model_variant() {
        let mut agent = ClaudeAgent::new("claude", HashMap::new());
        agent.reviewer_model = Some("sonnet#low".into());
        let spec: Value = serde_json::from_str(&agent.agents_json()).unwrap();
        assert_eq!(spec["reviewer"]["model"], "sonnet");
        agent.reviewer_model = Some("sonnet".into());
        let spec: Value = serde_json::from_str(&agent.agents_json()).unwrap();
        assert_eq!(spec["reviewer"]["model"], "sonnet");
        agent.reviewer_model = None;
        let spec: Value = serde_json::from_str(&agent.agents_json()).unwrap();
        assert!(spec["reviewer"].get("model").is_none());
    }

    fn deltas(store_entries: &[Value], kind: &str) -> Vec<Value> {
        store_entries
            .iter()
            .filter(|entry| entry["kind"] == kind)
            .cloned()
            .collect()
    }

    #[test]
    fn stream_events_map_thinking_text_and_tool() {
        let store = Arc::new(LiveTranscriptStore::new());
        let mut tracker = ClaudeStreamTracker::new(
            Some(Arc::clone(&store)),
            Some("sess-live"),
            Some("42"),
            "claude",
        );
        assert_eq!(
            store.get("sess-live").unwrap().card_id().as_deref(),
            Some("42")
        );

        tracker.handle(&stream_event(
            json!({"type":"message_start","message":{"id":"msg_1"}}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Let me "}}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"think."}}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_stop","index":0}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Hello"}}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_stop","index":1}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"toolu_1","name":"Read"}}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\"file_path\":"}}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"\"/work/a.py\"}"}}),
            Some("sess-live"),
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_stop","index":2}),
            Some("sess-live"),
        ));
        let entries = store.snapshot("sess-live");
        let reasoning = deltas(&entries, "reasoning");
        assert_eq!(reasoning.len(), 1);
        assert_eq!(reasoning[0]["text"], "Let me think.");
        assert_eq!(reasoning[0]["key"], "msg_1:0");
        let text = deltas(&entries, "text");
        assert_eq!(text[0]["text"], "Hello");
        assert_eq!(text[0]["key"], "msg_1:1");
        let tool = deltas(&entries, "tool");
        assert_eq!(tool[0]["text"], "{\"file_path\":\"/work/a.py\"}");
        assert_eq!(tool[0]["key"], "tool:toolu_1");
        assert_eq!(tool[0]["tool"], "Read");
        assert_eq!(tool[0]["done"], true);
    }

    #[test]
    fn buffering_until_session_bound() {
        let store = Arc::new(LiveTranscriptStore::new());
        let mut tracker = ClaudeStreamTracker::new(Some(Arc::clone(&store)), None, None, "claude");
        tracker.handle(&stream_event(
            json!({"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}),
            None,
        ));
        tracker.handle(&stream_event(
            json!({"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"early"}}),
            None,
        ));
        assert!(store.get("late-session").is_none());
        tracker.begin(Some("late-session"));
        let entries = store.snapshot("late-session");
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0]["text"], "early");
        assert_eq!(entries[0]["kind"], "reasoning");
    }

    #[test]
    fn run_streaming_feeds_live_store_from_stream_events() {
        let tmp = tempfile::tempdir().unwrap();
        let events = vec![
            json!({"type":"system","subtype":"init","session_id":"sess-live"}),
            stream_event(
                json!({"type":"message_start","message":{"id":"msg_x"}}),
                Some("sess-live"),
            ),
            stream_event(
                json!({"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}),
                Some("sess-live"),
            ),
            stream_event(
                json!({"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"hmm"}}),
                Some("sess-live"),
            ),
            stream_event(
                json!({"type":"content_block_stop","index":0}),
                Some("sess-live"),
            ),
            stream_event(
                json!({"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}),
                Some("sess-live"),
            ),
            stream_event(
                json!({"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"done"}}),
                Some("sess-live"),
            ),
            stream_event(
                json!({"type":"content_block_stop","index":1}),
                Some("sess-live"),
            ),
            json!({"type":"result","subtype":"success","is_error":false,"result":"done"}),
        ];
        let script = script_printing(tmp.path(), &events);
        let store = Arc::new(LiveTranscriptStore::new());
        let agent = ClaudeAgent::new(script.display().to_string(), HashMap::new());
        let mut req = ClaudeStreamRequest::new(
            vec![script.display().to_string()],
            tmp.path(),
            HashMap::new(),
            Duration::from_secs(30),
        );
        req.log_path = Some(tmp.path().join("s.jsonl"));
        req.session_id = Some("sess-live".into());
        req.card_id = Some("42".into());
        req.live_store = Some(Arc::clone(&store));
        let res = agent.run_streaming(req).unwrap();
        assert!(!res.is_error);
        let entries = store.snapshot("sess-live");
        assert_eq!(deltas(&entries, "reasoning")[0]["text"], "hmm");
        assert_eq!(deltas(&entries, "text")[0]["text"], "done");
    }

    #[test]
    fn run_task_ends_live_session() {
        let tmp = tempfile::tempdir().unwrap();
        let events = vec![
            json!({"type":"system","subtype":"init","session_id":"sid-live"}),
            json!({"type":"result","subtype":"success","is_error":false,"result":"ok"}),
        ];
        let script = script_printing(tmp.path(), &events);
        let store = Arc::new(LiveTranscriptStore::new());
        let agent = ClaudeAgent::new(script.display().to_string(), HashMap::new());
        let mut req = RunTaskRequest::new(
            "42",
            "prompt",
            "system",
            tmp.path(),
            tmp.path(),
            Duration::from_secs(30),
        );
        req.session_id = Some("sid-live");
        req.resume = false;
        req.live_store = Some(Arc::clone(&store));
        let res = agent.run_task(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.session_id.as_deref(), Some("sid-live"));
        assert!(!store.is_live("sid-live"));
        assert!(store.get("sid-live").is_some());
        store.end("sid-live", 0.0);
    }

    #[test]
    fn last_context_tokens_reads_the_last_parent_assistant_usage() {
        let tmp = tempfile::tempdir().unwrap();
        let log_dir = tmp.path();
        let events = [
            json!({"type":"assistant","message":{"id":"m1","usage":{
                "input_tokens":1000,"output_tokens":200,
                "cache_read_input_tokens":4000,"cache_creation_input_tokens":500
            }}}),
            json!({"type":"assistant","parent_tool_use_id":"tu_sub","message":{
                "id":"m2","usage":{"input_tokens":99999,"cache_read_input_tokens":99999}
            }}),
            json!({"type":"assistant","message":{"id":"m3","usage":{
                "input_tokens":2000,"output_tokens":300,
                "cache_read_input_tokens":3000,"cache_creation_input_tokens":100
            }}}),
            json!({"type":"result","result":"done"}),
        ];
        let text = events
            .iter()
            .map(|event| event.to_string())
            .collect::<Vec<_>>()
            .join("\n");
        fs::write(log_dir.join("sess-claude.jsonl"), format!("null\n{text}\n")).unwrap();
        let agent = ClaudeAgent::new("claude", HashMap::new());
        assert_eq!(
            agent.last_context_tokens("sess-claude", Some(log_dir), None),
            Some(5100)
        );
        assert_eq!(
            agent.last_context_tokens("missing", Some(log_dir), None),
            None
        );

        let old = json!({"type":"assistant","message":{"usage":{"input_tokens":99999}}});
        let padding = json!({"type":"user","message":{"content":"x".repeat(300 * 1024)}});
        let last = json!({"type":"assistant","message":{"usage":{
            "input_tokens":123,"cache_read_input_tokens":7
        }}});
        let text = [old, padding, last]
            .iter()
            .map(|event| event.to_string())
            .collect::<Vec<_>>()
            .join("\n");
        fs::write(log_dir.join("sess-big.jsonl"), text).unwrap();
        assert_eq!(
            agent.last_context_tokens("sess-big", Some(log_dir), None),
            Some(130)
        );
    }

    #[test]
    fn from_env_reads_worker_and_reviewer_fallback() {
        let env = HashMap::from([
            ("CLAUDE_BIN".to_string(), "claude".to_string()),
            (
                "BELPHEGOR_WORKER_MODEL".to_string(),
                "sonnet#high".to_string(),
            ),
        ]);
        let agent = ClaudeAgent::from_env(&env);
        assert_eq!(agent.worker_model.as_deref(), Some("sonnet#high"));
        assert_eq!(agent.reviewer_model.as_deref(), Some("sonnet#high"));

        let mut with_reviewer = env.clone();
        with_reviewer.insert(
            "BELPHEGOR_REVIEWER_MODEL".to_string(),
            "opus#low".to_string(),
        );
        let agent = ClaudeAgent::from_env(&with_reviewer);
        assert_eq!(agent.reviewer_model.as_deref(), Some("opus#low"));
        assert_eq!(agent.worker_model.as_deref(), Some("sonnet#high"));
        assert_eq!(agent.researcher_model.as_deref(), Some("sonnet#high"));
        assert_eq!(agent.integrator_model.as_deref(), Some("sonnet#high"));

        let mut with_roles = env.clone();
        with_roles.insert(
            "BELPHEGOR_RESEARCHER_MODEL".to_string(),
            "haiku#low".to_string(),
        );
        with_roles.insert(
            "BELPHEGOR_INTEGRATOR_MODEL".to_string(),
            "opus#low".to_string(),
        );
        let agent = ClaudeAgent::from_env(&with_roles);
        assert_eq!(agent.researcher_model.as_deref(), Some("haiku#low"));
        assert_eq!(agent.worker_model.as_deref(), Some("sonnet#high"));
        assert_eq!(agent.integrator_model.as_deref(), Some("opus#low"));

        let agent = ClaudeAgent::from_env(&HashMap::new());
        assert!(agent.worker_model.is_none());
        assert!(agent.researcher_model.is_none());
        assert!(agent.integrator_model.is_none());
        assert!(agent.reviewer_model.is_none());
    }

    #[test]
    fn agents_json_pins_all_roles_and_strips_variant() {
        let mut agent = ClaudeAgent::new("claude", HashMap::new());
        agent.researcher_model = Some("opus#low".into());
        agent.worker_model = Some("sonnet#high".into());
        agent.integrator_model = Some("haiku#medium".into());
        agent.reviewer_model = Some("opus#high".into());
        let spec: Value = serde_json::from_str(&agent.agents_json()).unwrap();
        assert_eq!(spec["researcher"]["model"], "opus");
        assert_eq!(spec["worker"]["model"], "sonnet");
        assert_eq!(spec["integrator"]["model"], "haiku");
        assert_eq!(spec["reviewer"]["model"], "opus");
        assert_eq!(spec["Explore"]["model"], "opus");
        assert_eq!(spec["general-purpose"]["model"], "sonnet");
        assert_eq!(spec["researcher"]["tools"], json!(["Read", "Grep", "Glob"]));
        assert_eq!(spec["Explore"]["tools"], json!(["Read", "Grep", "Glob"]));
        assert!(spec["worker"].get("tools").is_none());
        assert!(spec["integrator"].get("tools").is_none());
        assert!(spec["general-purpose"].get("tools").is_none());

        agent.researcher_model = None;
        agent.worker_model = None;
        agent.integrator_model = None;
        agent.reviewer_model = None;
        let spec: Value = serde_json::from_str(&agent.agents_json()).unwrap();
        for name in ["researcher", "worker", "integrator", "reviewer"] {
            assert!(spec.get(name).is_some());
            assert!(spec[name].get("model").is_none());
        }
    }

    #[test]
    fn run_task_env_sets_subagent_model_from_worker() {
        let tmp = tempfile::tempdir().unwrap();
        let script = temp_script(
            tmp.path(),
            "fake-claude",
            "#!/bin/sh\necho '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"result\":\"'\"$CLAUDE_CODE_SUBAGENT_MODEL\"'\"}'\n",
        );
        let mut agent = ClaudeAgent::new(script.display().to_string(), HashMap::new());
        agent.worker_model = Some("haiku#medium".into());
        let req = RunTaskRequest::new(
            "42",
            "prompt",
            "system",
            tmp.path(),
            tmp.path(),
            Duration::from_secs(30),
        );
        let res = agent.run_task(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.text, "haiku");

        agent.worker_model = None;
        let req = RunTaskRequest::new(
            "43",
            "prompt",
            "system",
            tmp.path(),
            tmp.path(),
            Duration::from_secs(30),
        );
        let res = agent.run_task(req).unwrap();
        assert!(!res.text.contains("haiku"));
    }

    #[test]
    fn run_task_sets_subprocess_env_scrub_when_sandbox_enabled() {
        let tmp = tempfile::tempdir().unwrap();
        let script = temp_script(
            tmp.path(),
            "fake-claude-env",
            "#!/bin/sh\nprintf '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"result\":\"%s\"}\\n' \"$CLAUDE_CODE_SUBPROCESS_ENV_SCRUB\"\n",
        );
        let agent = ClaudeAgent::new(script.display().to_string(), HashMap::new());
        let req = RunTaskRequest::new(
            "42",
            "prompt",
            "system",
            tmp.path(),
            tmp.path(),
            Duration::from_secs(30),
        );
        let res = agent.run_task(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.text, "0");

        let mut env = HashMap::new();
        env.insert("BELPHEGOR_SANDBOX_ENABLED".to_string(), "0".to_string());
        let agent = ClaudeAgent::new(script.display().to_string(), env);
        let req = RunTaskRequest::new(
            "43",
            "prompt",
            "system",
            tmp.path(),
            tmp.path(),
            Duration::from_secs(30),
        );
        let res = agent.run_task(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.text, "(no output)");
    }

    #[test]
    fn run_task_sandboxes_agent_process_and_honors_disable_switch() {
        let tmp = crate::sandbox::tempdir_outside_tmp();
        let work = tmp.path().join("work");
        fs::create_dir_all(&work).unwrap();
        let secret = tmp.path().join("secret.txt");
        fs::write(&secret, "top-secret\n").unwrap();
        let body = format!(
            "#!/bin/sh\nif /bin/cat '{}' >/dev/null 2>&1; then result=leaked; else result=denied; fi\nprintf '{{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"result\":\"%s\"}}\\n' \"$result\"\n",
            secret.display()
        );
        let script = temp_script(tmp.path(), "fake-claude-sandbox", &body);

        let agent = ClaudeAgent::new(script.display().to_string(), HashMap::new());
        let req = RunTaskRequest::new(
            "42",
            "prompt",
            "system",
            &work,
            tmp.path(),
            Duration::from_secs(30),
        );
        let res = agent.run_task(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.text, "denied");

        let env = HashMap::from([("BELPHEGOR_SANDBOX_ENABLED".to_string(), "0".to_string())]);
        let agent = ClaudeAgent::new(script.display().to_string(), env);
        let req = RunTaskRequest::new(
            "42",
            "prompt",
            "system",
            &work,
            tmp.path(),
            Duration::from_secs(30),
        );
        let res = agent.run_task(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.text, "leaked");
    }

    #[test]
    fn audit_keeps_allowed_tools_and_scrubs_env_when_sandbox_enabled() {
        let tmp = tempfile::tempdir().unwrap();
        let script = temp_script(
            tmp.path(),
            "fake-claude-audit",
            "#!/bin/sh\n/bin/cat >/dev/null\nprintf '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"result\":\"%s|%s\"}\\n' \"$*\" \"$CLAUDE_CODE_SUBPROCESS_ENV_SCRUB\"\n",
        );
        let agent = ClaudeAgent::new(script.display().to_string(), HashMap::new());
        let text = agent
            .run_audit(
                "42",
                "Audit instructions",
                "dossier",
                tmp.path(),
                Duration::from_secs(30),
                None,
            )
            .unwrap();
        assert!(text.contains("--allowedTools Read,Grep,Glob"));
        assert!(!text.contains("--dangerously-skip-permissions"));
        assert!(text.ends_with("|0"), "text={text}");
    }

    #[test]
    fn timeout_returns_timeout_error_and_kills_process() {
        let tmp = tempfile::tempdir().unwrap();
        let script = temp_script(tmp.path(), "slow-claude", "#!/bin/sh\nsleep 30\n");
        let agent = ClaudeAgent::new(script.display().to_string(), HashMap::new());
        let mut req = ClaudeStreamRequest::new(
            vec![script.display().to_string()],
            tmp.path(),
            HashMap::new(),
            Duration::from_millis(150),
        );
        req.session_id = Some("slow".into());
        let registry = Arc::new(ProcRegistry::new());
        req.procs = Some(Arc::clone(&registry));
        let started = std::time::Instant::now();
        let err = agent.run_streaming(req).unwrap_err();
        assert!(matches!(err, AgentError::Timeout { .. }));
        assert!(started.elapsed() < Duration::from_secs(3));
    }
}
