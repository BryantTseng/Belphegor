//! Claude Code (`claude`) host agent provider, mirroring `providers/claude.py`
//! (task streaming, live transcript deltas, command construction, tool-call
//! extraction). Audits/usage/skills extraction are intentionally out of scope.

#![allow(clippy::too_many_arguments)]

use std::collections::HashMap;
use std::fs::{self, OpenOptions};
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{Map, Value, json};

use crate::live_transcript::{LiveSession, LiveTranscriptStore, global_store};
use crate::process::{ProcRegistry, StreamSpec, spawn_stream};
use crate::providers::common::{
    AgentError, AgentResult, CLAUDE_SECRET_KEYS, ProgressCallback, REVIEWER_INSTRUCTIONS,
    RunTaskRequest, SUBTASK_LIST, SubtaskCallback, describe_tool, exit_code, expand_tilde,
    filter_secret_keys, first_truthy, format_tool_call, is_model_fallback_error, is_truthy,
    iter_jsonl, message_content, parse_json_line, parse_model_list, resolve_model_candidates,
    spawn_progress_ticker, subagent_label, tail_chars, truncate_chars, uuid4, which,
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
                        .filter(|model| !model.is_empty())
                {
                    *detected_model = Some(model.trim().to_string());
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
        let reviewer_model =
            parse_model_list(env.get("BELPHEGOR_REVIEWER_MODEL").map(String::as_str))
                .into_iter()
                .next();
        let mut agent = Self::new(claude_bin, env.clone());
        agent.state_root = state_root;
        agent.models = models;
        agent.model = model;
        agent.auditor_models = auditor_models;
        agent.auditor_model = auditor_model;
        agent.reviewer_model = reviewer_model;
        agent.config_env = env.clone();
        agent
    }

    pub fn executables(&self) -> Vec<String> {
        vec![self.claude_bin.clone()]
    }

    pub fn agents_json(&self) -> String {
        let mut spec = Map::new();
        spec.insert(
            "description".into(),
            json!("Independent read-only reviewer for diffs and test results"),
        );
        spec.insert("prompt".into(), json!(REVIEWER_INSTRUCTIONS.trim()));
        spec.insert("tools".into(), json!(["Read", "Grep", "Glob"]));
        if let Some(model) = &self.reviewer_model {
            spec.insert("model".into(), json!(model));
        }
        let mut agents = Map::new();
        agents.insert("reviewer".into(), Value::Object(spec));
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
            "--permission-mode".into(),
            "bypassPermissions".into(),
            "--append-system-prompt".into(),
            system_instructions.into(),
            "--agents".into(),
            self.agents_json(),
        ];
        let effective_model = model_override.or(self.model.as_deref());
        if let Some(model) = effective_model.filter(|model| !model.is_empty()) {
            cmd.push("--model".into());
            cmd.push(model.into());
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
                let stream_req = ClaudeStreamRequest {
                    cmd,
                    cwd: req.cwd.to_path_buf(),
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

    fn transcript_files(&self, session_id: &str, log_dir: &Path) -> Vec<PathBuf> {
        let mut files = Vec::new();
        let primary = log_dir.join(format!("{session_id}.jsonl"));
        if primary.is_file() {
            files.push(primary);
        }
        let host_projects = expand_tilde("~/.claude/projects");
        if host_projects.is_dir()
            && let Ok(entries) = fs::read_dir(&host_projects)
        {
            for entry in entries.flatten() {
                let candidate = entry.path().join(format!("{session_id}.jsonl"));
                if candidate.is_file() {
                    files.push(candidate);
                }
            }
        }
        files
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
                            let id = item
                                .get("id")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string();
                            let name = item
                                .get("name")
                                .and_then(Value::as_str)
                                .unwrap_or("?")
                                .to_string();
                            let input = item.get("input").cloned().unwrap_or_else(|| json!({}));
                            let serialized =
                                serde_json::to_string(&input).unwrap_or_else(|_| "{}".to_string());
                            calls.push((id, name, truncate_chars(&serialized, 800)));
                        }
                        "tool_result" if item.get("is_error").map(is_truthy).unwrap_or(false) => {
                            let id = item
                                .get("tool_use_id")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string();
                            errors.insert(id);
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

    pub fn extract_skills_used(
        &self,
        _session_id: &str,
        _log_dir: &Path,
        _task_id: Option<&str>,
    ) -> Vec<String> {
        Vec::new()
    }
}

/// Module-level factory used by the runner (`claude::from_env`).
pub fn from_env(env: &HashMap<String, String>) -> ClaudeAgent {
    ClaudeAgent::from_env(env)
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
        assert!(cmd.iter().any(|arg| arg == "--permission-mode"));
        let agents_pos = cmd.iter().position(|arg| arg == "--agents").unwrap();
        let spec: Value = serde_json::from_str(&cmd[agents_pos + 1]).unwrap();
        let keys: Vec<&String> = spec.as_object().unwrap().keys().collect();
        assert_eq!(keys, vec!["reviewer"]);
        assert_eq!(spec["reviewer"]["model"], "sonnet");
        assert_eq!(spec["reviewer"]["prompt"], REVIEWER_INSTRUCTIONS.trim());
        assert_eq!(spec["reviewer"]["tools"], json!(["Read", "Grep", "Glob"]));
        let expected_tail = vec!["--session-id", "11111111-2222-3333-4444-555555555555"];
        assert_eq!(&cmd[cmd.len() - 2..], expected_tail.as_slice());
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
