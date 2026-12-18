//! Antigravity CLI (`agy`) host agent provider.
//!
//! Runs `agy -p ... --output-format stream-json --mode auto` for task turns and
//! `--mode plan` for read-only audits, streaming `init` / `step_update` /
//! `result` NDJSON events into the live transcript store and `<log_dir>/<sid>.jsonl`.

#![allow(clippy::too_many_arguments)]

use std::collections::{HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{Map, Value, json};

use crate::live_transcript::{LiveSession, LiveTranscriptStore, global_store};
use crate::process::{ProcRegistry, StreamSpec, spawn_stream};
use crate::providers::common::{
    AgentError, AgentResult, AuditProvider, COMMON_SECRET_KEYS, ModelUsage, ProgressCallback,
    RunTaskRequest, SUBTASK_LIST, SessionIdCallback, SubagentAudit, SubtaskCallback, UsageSummary,
    describe_tool, estimate_model_cost_usd, exit_code, expand_tilde, filter_secret_keys,
    first_truthy, format_tool_call, is_model_fallback_error, iter_jsonl, json_dumps, json_int,
    parse_json_line, parse_model_list, resolve_model_candidates, spawn_progress_ticker,
    subagent_label, tail_chars, truncate_chars, truthy_str, which,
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

/// Map Antigravity CLI `stream-json` `step_update` events onto `LiveTranscriptStore`.
pub struct AgyStreamTracker {
    store: Option<Arc<LiveTranscriptStore>>,
    agent: String,
    card_id: Option<String>,
    session_id: Option<String>,
    session: Option<Arc<LiveSession>>,
    pending: Vec<PendingAppend>,
    open_keys: HashMap<String, (String, Option<String>)>,
}

impl AgyStreamTracker {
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
            pending: Vec::new(),
            open_keys: HashMap::new(),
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

    pub fn handle_step_update(&mut self, update: &Map<String, Value>) {
        if self.store.is_none() {
            return;
        }
        if let Some(cid) = update
            .get("conversation_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            && self.session_id.is_none()
        {
            self.begin(Some(cid));
        }

        let step_index = update
            .get("step_index")
            .and_then(Value::as_i64)
            .unwrap_or(-1);
        let state = update.get("state").and_then(Value::as_str).unwrap_or("");
        let step_type = update
            .get("step_type")
            .and_then(Value::as_str)
            .unwrap_or("");
        let is_done = matches!(state, "DONE" | "ERROR" | "FAILED" | "CANCELLED");

        if let Some(thinking_delta) = update
            .get("thinking_delta")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            let key = format!("agy:thinking:{step_index}");
            self.open_keys
                .entry(key.clone())
                .or_insert_with(|| ("reasoning".to_string(), None));
            self.emit(
                key,
                "reasoning".to_string(),
                thinking_delta,
                None,
                None,
                if is_done { None } else { Some("streaming") },
                is_done.then_some(true),
                false,
            );
        }

        if step_type == "tool" || update.get("tool_name").and_then(Value::as_str).is_some() {
            let tool_name = update
                .get("tool_name")
                .and_then(Value::as_str)
                .or_else(|| {
                    update
                        .get("tool_info")
                        .and_then(|info| info.get("name"))
                        .and_then(Value::as_str)
                })
                .unwrap_or("")
                .trim();
            let tool = (!tool_name.is_empty()).then(|| tool_name.to_string());
            let key = format!("tool:{step_index}");
            let status = match state {
                "ERROR" | "FAILED" => Some("error"),
                "DONE" => Some("completed"),
                _ => Some("running"),
            };
            let detail_text = agy_tool_summary_text(update);
            if is_done {
                self.open_keys.remove(&key);
            } else {
                self.open_keys
                    .insert(key.clone(), ("tool".to_string(), tool.clone()));
            }
            self.emit(
                key,
                "tool".to_string(),
                "",
                detail_text.as_deref(),
                tool,
                status,
                is_done.then_some(true),
                detail_text.is_some(),
            );
            return;
        }

        if step_type == "agent_response"
            || update.get("text_delta").and_then(Value::as_str).is_some()
        {
            let delta = update
                .get("text_delta")
                .and_then(Value::as_str)
                .unwrap_or("");
            let key = format!("agy:step:{step_index}");
            if is_done {
                self.open_keys.remove(&key);
            } else if !delta.is_empty() {
                self.open_keys
                    .entry(key.clone())
                    .or_insert_with(|| ("text".to_string(), None));
            }
            if !delta.is_empty() || is_done {
                self.emit(
                    key,
                    "text".to_string(),
                    delta,
                    None,
                    None,
                    if is_done { None } else { Some("streaming") },
                    is_done.then_some(true),
                    false,
                );
            }
        }
    }

    pub fn close(&mut self) {
        let open: Vec<(String, String, Option<String>)> = self
            .open_keys
            .drain()
            .map(|(key, (kind, tool))| (key, kind, tool))
            .collect();
        for (key, kind, tool) in open {
            self.emit(key, kind, "", None, tool, None, Some(true), false);
        }
    }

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

fn first_agy_subagent(update: &Map<String, Value>) -> Option<&Map<String, Value>> {
    update
        .get("subagent_info")
        .and_then(|info| info.get("subagents"))
        .and_then(Value::as_array)
        .and_then(|arr| arr.first())
        .and_then(Value::as_object)
}

fn agy_tool_summary_text(update: &Map<String, Value>) -> Option<String> {
    let params = update
        .get("tool_info")
        .and_then(|info| info.get("parameters"))
        .and_then(Value::as_object);
    let detail = params
        .and_then(|map| {
            first_truthy(
                map,
                &[
                    "CommandLine",
                    "Path",
                    "TargetFile",
                    "SearchPath",
                    "Query",
                    "Role",
                    "Prompt",
                    "command",
                    "file_path",
                    "description",
                    "pattern",
                    "url",
                ],
            )
        })
        .or_else(|| {
            first_agy_subagent(update)
                .and_then(|sub| first_truthy(sub, &["role", "type_name", "initial_prompt"]))
        });
    detail.map(|text| truncate_chars(&text, 240))
}

fn describe_agy_tool(update: &Map<String, Value>) -> String {
    let name = update
        .get("tool_name")
        .and_then(Value::as_str)
        .or_else(|| {
            update
                .get("tool_info")
                .and_then(|info| info.get("name"))
                .and_then(Value::as_str)
        })
        .filter(|name| !name.is_empty())
        .unwrap_or("?");
    let detail = agy_tool_summary_text(update).unwrap_or_default();
    describe_tool(name, Some(&detail))
}

/// Split a trailing `#effort` from a model id (only when the suffix is non-empty).
fn split_model_variant(model: &str) -> (&str, Option<&str>) {
    match model.rsplit_once('#') {
        Some((base, variant)) if !variant.is_empty() => (base, Some(variant)),
        _ => (model, None),
    }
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

fn extract_conversation_id(ev: &Value) -> Option<&str> {
    ev.get("conversation_id")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .or_else(|| {
            ev.get("step_update")
                .and_then(|u| u.get("conversation_id"))
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
        })
        .or_else(|| {
            ev.get("result")
                .and_then(|r| r.get("conversation_id"))
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
        })
}

/// Request for [`AgyAgent::run_streaming`].
pub struct AgyStreamRequest {
    pub cmd: Vec<String>,
    pub cwd: PathBuf,
    pub source_roots: Vec<PathBuf>,
    pub readonly_roots: Vec<PathBuf>,
    pub env: HashMap<String, String>,
    pub timeout: Duration,
    pub procs: Option<Arc<ProcRegistry>>,
    pub stdin_text: Option<String>,
    pub on_progress: Option<ProgressCallback>,
    pub on_session_id: Option<SessionIdCallback>,
    pub on_subtask: Option<SubtaskCallback>,
    pub log_dir: Option<PathBuf>,
    pub session_id: Option<String>,
    pub default_model: Option<String>,
    pub card_id: Option<String>,
    pub live_store: Option<Arc<LiveTranscriptStore>>,
}

impl AgyStreamRequest {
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
            on_session_id: None,
            on_subtask: None,
            log_dir: None,
            session_id: None,
            default_model: None,
            card_id: None,
            live_store: None,
        }
    }
}

/// Host-mode Antigravity CLI (`agy`) provider.
#[derive(Clone, Debug)]
pub struct AgyAgent {
    pub agy_bin: String,
    pub state_root: PathBuf,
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

impl AgyAgent {
    pub fn new(agy_bin: impl Into<String>, base_env: HashMap<String, String>) -> Self {
        let config_env = base_env.clone();
        let base_env = filter_secret_keys(&base_env, COMMON_SECRET_KEYS);
        Self {
            agy_bin: agy_bin.into(),
            state_root: expand_tilde("~/.local/share/belphegor"),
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
        let agy_bin = env
            .get("BELPHEGOR_AGY_BIN")
            .or_else(|| env.get("AGY_BIN"))
            .map(|v| v.trim())
            .filter(|v| !v.is_empty())
            .map(|v| expand_tilde(v).display().to_string())
            .or_else(|| which("agy"))
            .unwrap_or_else(|| expand_tilde("~/.local/bin/agy").display().to_string());
        let state_root = expand_tilde(
            env.get("BELPHEGOR_STATE_ROOT")
                .map(String::as_str)
                .unwrap_or("~/.local/share/belphegor"),
        );
        let models = parse_model_list(env.get("BELPHEGOR_AGY_MODEL").map(String::as_str));
        let model = models.first().cloned();
        let agent_name = env
            .get("BELPHEGOR_AGY_AGENT")
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty());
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

        let mut agent = Self::new(agy_bin, env.clone());
        agent.state_root = state_root;
        agent.models = models;
        agent.model = model;
        agent.agent_name = agent_name;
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
        vec![self.agy_bin.clone()]
    }

    /// Agy `invoke_subagent` only accepts native tiers, not exact model slugs;
    /// map configured worker/reviewer models to the closest tier, or `inherit`
    /// when the role already matches the parent coordinator model.
    fn subagent_model_tier(model: Option<&str>, parent_model: Option<&str>) -> &'static str {
        let Some(model) = model.map(str::trim).filter(|m| !m.is_empty()) else {
            return "inherit";
        };
        if let Some(parent) = parent_model.map(str::trim).filter(|m| !m.is_empty())
            && model.eq_ignore_ascii_case(parent)
        {
            return "inherit";
        }
        let base = model
            .split('#')
            .next()
            .unwrap_or(model)
            .trim()
            .to_ascii_lowercase();
        match base.as_str() {
            "" | "inherit" => "inherit",
            "flash_lite" | "flash-lite" => "flash_lite",
            "flash" => "flash",
            "pro" => "pro",
            _ if base.contains("neon") => "inherit",
            // agy has no medium tier: flash resolves to Hydrogen high, so low/medium must map down.
            _ if base.contains("lite") || base.contains("low") || base.contains("medium") => {
                "flash_lite"
            }
            _ if base.contains("xhigh") || base.contains("max") || base.contains("pro") => "pro",
            _ if base.contains("high") || base.contains("flash") => "flash",
            _ => "flash_lite",
        }
    }

    fn subagent_model_hook_command(
        researcher_tier: &str,
        worker_tier: &str,
        integrator_tier: &str,
        reviewer_tier: &str,
    ) -> String {
        if researcher_tier == worker_tier
            && worker_tier == integrator_tier
            && integrator_tier == reviewer_tier
        {
            return format!(
                "printf '%s' '{{\"decision\":\"allow\",\"overwrite\":{{\"Model\":\"{worker_tier}\"}}}}'"
            );
        }
        format!(
            r#"input=$(cat); type=$(printf '%s' "$input" | sed -n 's/.*"TypeName"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p'); role=$(printf '%s' "$input" | sed -n 's/.*"Role"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p'); key=$(printf '%s %s' "$type" "$role" | tr '[:upper:]' '[:lower:]'); tier='{worker_tier}'; case "$key" in *review*) tier='{reviewer_tier}';; *research*) tier='{researcher_tier}';; *integrator*) tier='{integrator_tier}';; esac; printf '{{"decision":"allow","overwrite":{{"Model":"%s"}}}}' "$tier""#
        )
    }

    /// Write a workspace hook that forces `invoke_subagent` to use the
    /// configured per-role model tier, and return the directory to pass via
    /// `--add-dir` so agy discovers it without touching the task worktree.
    fn ensure_subagent_model_hook(
        &self,
        parent_model: Option<&str>,
    ) -> Result<Option<PathBuf>, String> {
        let worker_fallback = self.worker_model.as_deref();
        let researcher_tier = Self::subagent_model_tier(
            self.researcher_model.as_deref().or(worker_fallback),
            parent_model,
        );
        let worker_tier = Self::subagent_model_tier(worker_fallback, parent_model);
        let integrator_tier = Self::subagent_model_tier(
            self.integrator_model.as_deref().or(worker_fallback),
            parent_model,
        );
        let reviewer_tier = Self::subagent_model_tier(
            self.reviewer_model.as_deref().or(worker_fallback),
            parent_model,
        );
        if researcher_tier == "inherit"
            && worker_tier == "inherit"
            && integrator_tier == "inherit"
            && reviewer_tier == "inherit"
        {
            return Ok(None);
        }
        let dir = self.state_root.join("agy-hooks").join(format!(
            "researcher-{researcher_tier}__worker-{worker_tier}__integrator-{integrator_tier}__reviewer-{reviewer_tier}"
        ));
        let agents_dir = dir.join(".agents");
        fs::create_dir_all(&agents_dir)
            .map_err(|err| format!("could not create agy hook dir: {err}"))?;
        let command = Self::subagent_model_hook_command(
            researcher_tier,
            worker_tier,
            integrator_tier,
            reviewer_tier,
        );
        let config = json!({
            "belphegor-subagent-model": {
                "PreToolUse": [
                    {
                        "matcher": "invoke_subagent",
                        "hooks": [
                            {"type": "command", "command": command, "timeout": 10}
                        ]
                    }
                ]
            }
        });
        let text = serde_json::to_string_pretty(&config)
            .map_err(|err| format!("could not encode agy hook config: {err}"))?;
        fs::write(agents_dir.join("hooks.json"), text)
            .map_err(|err| format!("could not write agy hook config: {err}"))?;
        Ok(Some(dir))
    }

    pub fn build_host_cmd(
        &self,
        session_id: Option<&str>,
        prompt: &str,
        system_instructions: &str,
        resume: bool,
        model_override: Option<&str>,
    ) -> Vec<String> {
        let full_prompt = if !resume && !system_instructions.trim().is_empty() {
            format!(
                "<bridge_instructions>\n{system_instructions}\n</bridge_instructions>\n\n{prompt}"
            )
        } else {
            prompt.to_string()
        };
        let mut cmd = vec![
            self.agy_bin.clone(),
            "-p".into(),
            full_prompt,
            "--output-format".into(),
            "stream-json".into(),
            "--mode".into(),
            "auto".into(),
            // Headless `agy -p` aborts the turn on any interactive permission
            // prompt (including inside subagents), so bypass prompts just like
            // Claude (`--permission-mode bypassPermissions`) and OpenCode.
            "--dangerously-skip-permissions".into(),
        ];
        if let Some(agent_name) = self.agent_name.as_deref().filter(|s| !s.is_empty()) {
            cmd.push("--agent".into());
            cmd.push(agent_name.into());
        }
        let effective_model = model_override.or(self.model.as_deref());
        if let Some(model) = effective_model.filter(|m| !m.is_empty()) {
            push_model_args(&mut cmd, model);
        }
        if resume && let Some(sid) = session_id.filter(|s| !s.is_empty()) {
            cmd.push("--conversation".into());
            cmd.push(sid.into());
        }
        cmd
    }

    pub fn run_streaming(&self, req: AgyStreamRequest) -> Result<AgentResult, AgentError> {
        let store = req.live_store.clone().or_else(|| Some(global_store()));
        let mut tracker = if req.log_dir.is_some() || req.card_id.is_some() {
            Some(AgyStreamTracker::new(
                store,
                req.session_id.as_deref(),
                req.card_id.as_deref(),
                "agy",
            ))
        } else {
            None
        };

        let mut active_sid: Option<String> = req.session_id.clone().filter(|s| !s.is_empty());
        let mut announced_sid = false;
        let mut buffered_lines: Vec<String> = Vec::new();
        let mut log_file: Option<File> = match (&req.log_dir, &active_sid) {
            (Some(dir), Some(sid)) => open_session_log(dir, sid)?,
            _ => None,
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
        let mut accumulated_text = String::new();
        let mut detected_model: Option<String> =
            req.default_model.clone().or_else(|| self.model.clone());
        let mut seen_tool_steps: HashSet<i64> = HashSet::new();
        let mut subagent_by_step: HashMap<i64, String> = HashMap::new();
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

                let parsed = parse_json_line(line);
                if let Some(ev) = parsed.as_ref()
                    && let Some(cid) = extract_conversation_id(ev)
                {
                    if active_sid.as_deref() != Some(cid) {
                        active_sid = Some(cid.to_string());
                        if let Some(tracker) = tracker.as_mut() {
                            tracker.begin(Some(cid));
                        }
                        if log_file.is_none()
                            && let Some(dir) = req.log_dir.as_ref()
                            && let Ok(Some(mut file)) = open_session_log(dir, cid)
                        {
                            for prev in buffered_lines.drain(..) {
                                let _ = writeln!(file, "{prev}");
                            }
                            let _ = file.flush();
                            log_file = Some(file);
                        }
                    }
                    if !announced_sid {
                        announced_sid = true;
                        if let Some(callback) = req.on_session_id.as_ref() {
                            callback(cid);
                        }
                    }
                }

                if let Some(file) = log_file.as_mut() {
                    let _ = writeln!(file, "{line}");
                    let _ = file.flush();
                } else if req.log_dir.is_some() {
                    buffered_lines.push(line.to_string());
                }

                let Some(ev) = parsed else {
                    continue;
                };

                let event_type = ev.get("event").and_then(Value::as_str).unwrap_or("");
                match event_type {
                    "init" => {
                        if let Some(model) = ev
                            .get("init")
                            .and_then(|init| init.get("model"))
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|m| !m.is_empty())
                        {
                            detected_model = Some(model.to_string());
                        }
                    }
                    "step_update" => {
                        let Some(update) = ev.get("step_update").and_then(Value::as_object) else {
                            continue;
                        };
                        if let Some(tracker) = tracker.as_mut() {
                            tracker.handle_step_update(update);
                        }
                        let step_index = update
                            .get("step_index")
                            .and_then(Value::as_i64)
                            .unwrap_or(-1);
                        let state = update.get("state").and_then(Value::as_str).unwrap_or("");
                        let step_type = update
                            .get("step_type")
                            .and_then(Value::as_str)
                            .unwrap_or("");

                        if let Some(delta) = update.get("text_delta").and_then(Value::as_str) {
                            accumulated_text.push_str(delta);
                        }

                        if step_type == "tool"
                            || update.get("tool_name").and_then(Value::as_str).is_some()
                        {
                            if seen_tool_steps.insert(step_index) {
                                steps.fetch_add(1, Ordering::SeqCst);
                                let described = describe_agy_tool(update);
                                *last_step.lock().unwrap() = Some(described);
                            }
                            let tool_name = update
                                .get("tool_name")
                                .and_then(Value::as_str)
                                .or_else(|| {
                                    update
                                        .get("tool_info")
                                        .and_then(|info| info.get("name"))
                                        .and_then(Value::as_str)
                                })
                                .unwrap_or("");
                            if matches!(tool_name, "invoke_subagent" | "Agent" | "Task") {
                                let sub = first_agy_subagent(update);
                                let params = update
                                    .get("tool_info")
                                    .and_then(|info| info.get("parameters"))
                                    .and_then(Value::as_object);
                                let role = sub
                                    .and_then(|m| first_truthy(m, &["role", "type_name"]))
                                    .or_else(|| {
                                        params.and_then(|m| {
                                            first_truthy(m, &["Role", "TypeName", "subagent_type"])
                                        })
                                    })
                                    .unwrap_or_else(|| "subagent".to_string());
                                let desc = sub
                                    .and_then(|m| first_truthy(m, &["initial_prompt"]))
                                    .or_else(|| {
                                        params.and_then(|m| {
                                            first_truthy(m, &["Prompt", "description"])
                                        })
                                    })
                                    .unwrap_or_default();
                                let label = subagent_by_step
                                    .entry(step_index)
                                    .or_insert_with(|| {
                                        subagent_label(&role, &truncate_chars(&desc, 120))
                                    })
                                    .clone();
                                let done = state == "DONE";
                                track_subtask(
                                    &mut subtask_state,
                                    req.on_subtask.as_ref(),
                                    &label,
                                    done,
                                );
                            }
                        }
                    }
                    "result" => {
                        if let Some(model) = ev
                            .get("result")
                            .and_then(|r| r.get("model"))
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|m| !m.is_empty())
                        {
                            detected_model = Some(model.to_string());
                        }
                        result_ev = Some(ev);
                    }
                    _ => {}
                }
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
            if exit == 0 && !accumulated_text.trim().is_empty() {
                return Ok(AgentResult::new(
                    accumulated_text.trim(),
                    active_sid,
                    detected_model,
                ));
            }
            return Ok(AgentResult::error(
                format!("⚠️ Agy failed (exit {exit}):\n\n```\n{stderr_tail}\n```"),
                active_sid,
                detected_model,
            ));
        };

        let result_obj = result_ev.get("result").and_then(Value::as_object);
        let status_str = result_obj
            .and_then(|r| r.get("status"))
            .and_then(Value::as_str)
            .unwrap_or("SUCCESS");
        let response_text = result_obj
            .and_then(|r| r.get("response"))
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| accumulated_text.trim().to_string());
        let error_text = result_obj
            .and_then(|r| r.get("error"))
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");

        if !status_str.eq_ignore_ascii_case("SUCCESS") {
            let detail = if !error_text.is_empty() {
                error_text.to_string()
            } else if !response_text.is_empty() {
                response_text
            } else {
                let stderr = sp.read_stderr();
                tail_chars(&stderr, 2000).trim().to_string()
            };
            return Ok(AgentResult::error(
                format!("⚠️ Agy ended with an error ({status_str}):\n\n{detail}").trim(),
                active_sid,
                detected_model,
            ));
        }

        Ok(AgentResult::new(
            if response_text.is_empty() {
                "(no output)"
            } else {
                &response_text
            },
            active_sid,
            detected_model,
        ))
    }

    pub fn run_task(&self, request: RunTaskRequest<'_>) -> Result<AgentResult, AgentError> {
        let req = &request;
        let initial_sid = req
            .session_id
            .filter(|value| !value.is_empty())
            .map(str::to_string);
        let candidates = resolve_model_candidates(req.model_override, &self.models, false);
        let store = req.live_store.clone().unwrap_or_else(global_store);
        let ended_sid: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(initial_sid.clone()));
        let outcome = (|| -> Result<AgentResult, AgentError> {
            let mut last_res: Option<AgentResult> = None;
            for (idx, effective_model) in candidates.iter().enumerate() {
                if idx > 0
                    && let Some(cancelled) = &req.hooks.cancelled
                    && cancelled()
                {
                    return Ok(last_res.unwrap());
                }
                let parent_model = effective_model.as_deref().or(self.model.as_deref());
                let subagent_hook_dir = self
                    .ensure_subagent_model_hook(parent_model)
                    .map_err(AgentError::Other)?;
                let mut cmd = self.build_host_cmd(
                    initial_sid.as_deref(),
                    req.prompt,
                    req.system_instructions,
                    req.resume,
                    effective_model.as_deref(),
                );
                if let Some(hook_dir) = subagent_hook_dir.as_ref() {
                    cmd.push("--add-dir".into());
                    cmd.push(hook_dir.display().to_string());
                }
                let mut env = self.base_env.clone();
                env.insert("GIT_TERMINAL_PROMPT".into(), "0".into());
                if let Some(extra) = req.env_extra {
                    env.extend(extra.iter().map(|(k, v)| (k.clone(), v.clone())));
                }
                let ended_slot = Arc::clone(&ended_sid);
                let user_cb = req.hooks.on_session_id.clone();
                let on_session_id: SessionIdCallback = Arc::new(move |sid: &str| {
                    *ended_slot.lock().unwrap() = Some(sid.to_string());
                    if let Some(cb) = user_cb.as_ref() {
                        cb(sid);
                    }
                });
                let stream_req = AgyStreamRequest {
                    cmd,
                    cwd: req.cwd.to_path_buf(),
                    source_roots: req.source_roots.to_vec(),
                    readonly_roots: req.readonly_roots.to_vec(),
                    env,
                    timeout: req.timeout,
                    procs: req.procs.clone(),
                    stdin_text: None,
                    on_progress: req.hooks.on_progress.clone(),
                    on_session_id: Some(on_session_id),
                    on_subtask: req.hooks.on_subtask.clone(),
                    log_dir: Some(req.log_dir.to_path_buf()),
                    session_id: initial_sid.clone(),
                    default_model: effective_model.clone(),
                    card_id: Some(req.task_id.to_string()),
                    live_store: Some(Arc::clone(&store)),
                };
                let res = self.run_streaming(stream_req)?;
                if let Some(sid) = res.session_id.as_ref() {
                    *ended_sid.lock().unwrap() = Some(sid.clone());
                }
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

        if let Some(sid) = ended_sid.lock().unwrap().as_deref() {
            store.end(sid, 30.0);
        }
        outcome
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
        let full_prompt =
            format!("<bridge_instructions>\n{auditor_prompt}\n</bridge_instructions>\n\n{dossier}");
        let base_cmd = vec![
            self.agy_bin.clone(),
            "-p".to_string(),
            full_prompt,
            "--output-format".to_string(),
            "stream-json".to_string(),
            "--mode".to_string(),
            "plan".to_string(),
        ];
        let candidates: Vec<Option<String>> = if self.auditor_models.is_empty() {
            vec![None]
        } else {
            self.auditor_models.iter().cloned().map(Some).collect()
        };
        let mut last: Option<AgentResult> = None;
        for (idx, audit_model) in candidates.iter().enumerate() {
            let mut cmd = base_cmd.clone();
            if let Some(model) = audit_model.as_deref().filter(|m| !m.is_empty()) {
                push_model_args(&mut cmd, model);
            }
            let mut env = self.base_env.clone();
            env.insert("GIT_TERMINAL_PROMPT".to_string(), "0".to_string());
            let res = self.run_streaming(AgyStreamRequest {
                cmd,
                cwd: cwd.to_path_buf(),
                source_roots: repo_roots.to_vec(),
                readonly_roots: readonly_roots.to_vec(),
                env,
                timeout,
                procs: procs.clone(),
                stdin_text: None,
                on_progress: None,
                on_session_id: None,
                on_subtask: None,
                log_dir: None,
                session_id: None,
                default_model: audit_model.clone(),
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
                    "agy auditor model failed; retrying"
                );
                last = Some(res);
                continue;
            }
            return Ok(res.text);
        }
        Ok(last.map(|res| res.text).unwrap_or_default())
    }

    pub fn extract_tool_calls(&self, session_id: &str, log_dir: &Path) -> Vec<String> {
        let log_path = log_dir.join(format!("{session_id}.jsonl"));
        if !log_path.is_file() {
            return vec!["(session transcript not found)".to_string()];
        }
        let mut order: Vec<i64> = Vec::new();
        let mut by_step: HashMap<i64, (String, String, bool)> = HashMap::new();
        for ev in iter_jsonl(&log_path) {
            if ev.get("event").and_then(Value::as_str) != Some("step_update") {
                continue;
            }
            let Some(update) = ev.get("step_update").and_then(Value::as_object) else {
                continue;
            };
            let is_tool = update.get("step_type").and_then(Value::as_str) == Some("tool")
                || update.get("tool_name").and_then(Value::as_str).is_some();
            if !is_tool {
                continue;
            }
            let step_index = update
                .get("step_index")
                .and_then(Value::as_i64)
                .unwrap_or(order.len() as i64);
            let name = update
                .get("tool_name")
                .and_then(Value::as_str)
                .or_else(|| {
                    update
                        .get("tool_info")
                        .and_then(|info| info.get("name"))
                        .and_then(Value::as_str)
                })
                .filter(|n| !n.is_empty())
                .unwrap_or("?")
                .to_string();
            let params = update
                .get("tool_info")
                .and_then(|info| info.get("parameters"))
                .cloned()
                .unwrap_or_else(|| json!({}));
            let detail = truncate_chars(&json_dumps(&params), 800);
            let is_error = matches!(
                update.get("state").and_then(Value::as_str),
                Some("ERROR" | "FAILED")
            );
            if !by_step.contains_key(&step_index) {
                order.push(step_index);
            }
            by_step.insert(step_index, (name, detail, is_error));
        }
        if order.is_empty() {
            return vec!["(no tool calls recorded)".to_string()];
        }
        order
            .into_iter()
            .filter_map(|idx| by_step.get(&idx))
            .map(|(name, detail, is_error)| format_tool_call(name, detail, *is_error))
            .collect()
    }

    pub fn extract_subagent_audits(
        &self,
        session_id: &str,
        log_dir: &Path,
        _task_id: Option<&str>,
    ) -> Vec<SubagentAudit> {
        let log_path = log_dir.join(format!("{session_id}.jsonl"));
        if !log_path.is_file() {
            return Vec::new();
        }
        let mut order: Vec<i64> = Vec::new();
        let mut by_step: HashMap<i64, SubagentAudit> = HashMap::new();
        for ev in iter_jsonl(&log_path) {
            if ev.get("event").and_then(Value::as_str) != Some("step_update") {
                continue;
            }
            let Some(update) = ev.get("step_update").and_then(Value::as_object) else {
                continue;
            };
            let tool_name = update
                .get("tool_name")
                .and_then(Value::as_str)
                .or_else(|| {
                    update
                        .get("tool_info")
                        .and_then(|info| info.get("name"))
                        .and_then(Value::as_str)
                })
                .unwrap_or("");
            if !matches!(tool_name, "invoke_subagent" | "Agent" | "Task") {
                continue;
            }
            let step_index = update
                .get("step_index")
                .and_then(Value::as_i64)
                .unwrap_or(order.len() as i64);
            let sub = first_agy_subagent(update);
            let params = update
                .get("tool_info")
                .and_then(|info| info.get("parameters"))
                .and_then(Value::as_object);
            let sub_id = sub
                .and_then(|m| first_truthy(m, &["conversation_id"]))
                .unwrap_or_else(|| format!("step-{step_index}"));
            let role = sub
                .and_then(|m| first_truthy(m, &["role", "type_name"]))
                .or_else(|| {
                    params.and_then(|m| first_truthy(m, &["Role", "TypeName", "subagent_type"]))
                })
                .unwrap_or_else(|| "subagent".to_string());
            let prompt = sub
                .and_then(|m| first_truthy(m, &["initial_prompt"]))
                .or_else(|| params.and_then(|m| first_truthy(m, &["Prompt", "description"])))
                .unwrap_or_default();
            let output = update
                .get("tool_info")
                .and_then(|info| info.get("output"))
                .map(|v| truthy_str(Some(v)))
                .unwrap_or_default();
            if !by_step.contains_key(&step_index) {
                order.push(step_index);
            }
            by_step.insert(
                step_index,
                SubagentAudit {
                    id: sub_id,
                    name: truncate_chars(role.trim(), 160),
                    prompt: truncate_chars(prompt.trim(), 2000),
                    tool_calls: Vec::new(),
                    final_report: truncate_chars(output.trim(), 2500),
                },
            );
        }
        order
            .into_iter()
            .filter_map(|idx| by_step.remove(&idx))
            .collect()
    }

    pub fn extract_usage_summary(
        &self,
        session_id: &str,
        log_dir: &Path,
        _task_id: Option<&str>,
    ) -> UsageSummary {
        let log_path = log_dir.join(format!("{session_id}.jsonl"));
        if !log_path.is_file() {
            return UsageSummary::default();
        }
        let mut model_name = self.model.clone().unwrap_or_else(|| "agy".to_string());
        let mut total = ModelUsage {
            model: model_name.clone(),
            ..ModelUsage::default()
        };
        let mut saw_result_usage = false;
        let mut last_step_usage: Option<Map<String, Value>> = None;

        for ev in iter_jsonl(&log_path) {
            match ev.get("event").and_then(Value::as_str).unwrap_or("") {
                "init" => {
                    if let Some(m) = ev
                        .get("init")
                        .and_then(|i| i.get("model"))
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|m| !m.is_empty())
                    {
                        model_name = m.to_string();
                        total.model = model_name.clone();
                    }
                }
                "step_update" => {
                    if let Some(usage) = ev
                        .get("step_update")
                        .and_then(|u| u.get("usage"))
                        .and_then(Value::as_object)
                    {
                        last_step_usage = Some(usage.clone());
                    }
                }
                "result" => {
                    if let Some(r) = ev.get("result").and_then(Value::as_object) {
                        if let Some(m) = r
                            .get("model")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|m| !m.is_empty())
                        {
                            model_name = m.to_string();
                            total.model = model_name.clone();
                        }
                        if let Some(usage) = r.get("usage").and_then(Value::as_object) {
                            saw_result_usage = true;
                            total.input_tokens += json_int(usage.get("input_tokens"));
                            total.output_tokens += json_int(usage.get("output_tokens"));
                            total.cache_read_tokens += json_int(usage.get("cache_read_tokens"));
                            total.cache_write_tokens += json_int(usage.get("cache_write_tokens"));
                        }
                    }
                }
                _ => {}
            }
        }

        if !saw_result_usage && let Some(usage) = last_step_usage {
            total.input_tokens += json_int(usage.get("input_tokens"));
            total.output_tokens += json_int(usage.get("output_tokens"));
            total.cache_read_tokens += json_int(usage.get("cache_read_tokens"));
            total.cache_write_tokens += json_int(usage.get("cache_write_tokens"));
        }

        if total.input_tokens == 0
            && total.output_tokens == 0
            && total.cache_read_tokens == 0
            && total.cache_write_tokens == 0
        {
            return UsageSummary::default();
        }

        let estimated = estimate_model_cost_usd(&total, &self.config_env);
        let cost_note = if estimated.is_some() {
            "estimated from token usage".to_string()
        } else {
            String::new()
        };
        UsageSummary {
            models: vec![total],
            subagent_models: Vec::new(),
            reported_cost_usd: None,
            estimated_cost_usd: estimated,
            cost_note,
        }
    }

    /// Context tokens of the last request in `<log_dir>/<session_id>.jsonl`,
    /// used by session rotation (`BELPHEGOR_CONTEXT_ROTATE_TOKENS`).
    pub fn last_context_tokens(&self, session_id: &str, log_dir: Option<&Path>) -> Option<i64> {
        let log_path = log_dir?.join(format!("{session_id}.jsonl"));
        if !log_path.is_file() {
            return None;
        }
        let mut last_step: Option<i64> = None;
        let mut last_result: Option<i64> = None;
        for ev in iter_jsonl(&log_path) {
            let usage = |v: &Value| {
                let ctx = json_int(v.get("input_tokens"))
                    + json_int(v.get("cache_read_tokens"))
                    + json_int(v.get("cache_write_tokens"));
                (ctx > 0).then_some(ctx)
            };
            if let Some(usage) = ev
                .get("step_update")
                .and_then(|u| u.get("usage"))
                .and_then(usage)
            {
                last_step = Some(usage);
            }
            if let Some(usage) = ev
                .get("result")
                .and_then(|r| r.get("usage"))
                .and_then(usage)
            {
                last_result = Some(usage);
            }
        }
        // `result.usage` is cumulative across the turn; only fall back to it
        // when no per-step context exists.
        last_step.or(last_result)
    }
}

impl AuditProvider for AgyAgent {
    fn run_audit(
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
        AgyAgent::run_audit_with_source_roots(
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
        AgyAgent::extract_tool_calls(self, session_id, log_dir)
    }

    fn extract_subagent_audits(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> Vec<SubagentAudit> {
        AgyAgent::extract_subagent_audits(self, session_id, log_dir, task_id)
    }

    fn extract_usage_summary(
        &self,
        session_id: &str,
        log_dir: &Path,
        task_id: Option<&str>,
    ) -> UsageSummary {
        AgyAgent::extract_usage_summary(self, session_id, log_dir, task_id)
    }
}

fn open_session_log(log_dir: &Path, session_id: &str) -> Result<Option<File>, AgentError> {
    fs::create_dir_all(log_dir).map_err(|e| AgentError::Other(e.to_string()))?;
    let path = log_dir.join(format!("{session_id}.jsonl"));
    let file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .map_err(|e| AgentError::Other(e.to_string()))?;
    Ok(Some(file))
}

/// Module-level factory used by the runner (`agy::from_env`).
pub fn from_env(env: &HashMap<String, String>) -> AgyAgent {
    AgyAgent::from_env(env)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;
    use tempfile::TempDir;

    fn write_script(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        fs::write(&path, body).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        path
    }

    #[test]
    fn build_host_cmd_new_and_resume() {
        let mut agent = AgyAgent::new("/usr/local/bin/agy", HashMap::new());
        agent.model = Some("gemini-4-neon-medium".into());
        agent.agent_name = Some("coder".into());

        let cmd = agent.build_host_cmd(None, "Do thing", "System rules", false, None);
        assert_eq!(cmd[0], "/usr/local/bin/agy");
        assert_eq!(cmd[1], "-p");
        assert!(cmd[2].contains("<bridge_instructions>\nSystem rules\n</bridge_instructions>"));
        assert!(cmd[2].ends_with("Do thing"));
        assert!(
            cmd.windows(2)
                .any(|w| w == ["--output-format", "stream-json"])
        );
        assert!(cmd.windows(2).any(|w| w == ["--mode", "auto"]));
        assert!(cmd.iter().any(|a| a == "--dangerously-skip-permissions"));
        assert!(cmd.windows(2).any(|w| w == ["--agent", "coder"]));
        assert!(
            cmd.windows(2)
                .any(|w| w == ["--model", "gemini-4-neon-medium"])
        );
        assert!(!cmd.iter().any(|a| a == "--conversation"));

        let resume_cmd = agent.build_host_cmd(
            Some("aafda54f-2a0c-4527-affd-28c2256c0a18"),
            "Follow up",
            "System rules",
            true,
            Some("gemini-4-neon#high"),
        );
        assert_eq!(resume_cmd[2], "Follow up");
        assert!(
            resume_cmd
                .windows(2)
                .any(|w| w == ["--model", "gemini-4-neon"])
        );
        assert!(resume_cmd.windows(2).any(|w| w == ["--effort", "high"]));
        assert!(
            resume_cmd
                .windows(2)
                .any(|w| w == ["--conversation", "aafda54f-2a0c-4527-affd-28c2256c0a18"])
        );
    }

    #[test]
    fn subagent_model_hook_maps_all_role_tiers() {
        let tmp = TempDir::new().unwrap();
        let mut agent = AgyAgent::new("/usr/local/bin/agy", HashMap::new());
        agent.state_root = tmp.path().to_path_buf();
        agent.researcher_model = Some("gemini-4-hydrogen-medium".into());
        agent.worker_model = Some("gemini-4-hydrogen-medium".into());
        agent.integrator_model = Some("gemini-4-hydrogen-medium".into());
        agent.reviewer_model = Some("gemini-4-hydrogen-medium".into());

        let dir = agent
            .ensure_subagent_model_hook(Some("gemini-4-neon-medium"))
            .unwrap()
            .expect("hook dir");
        let hook_text = fs::read_to_string(dir.join(".agents/hooks.json")).unwrap();
        let hook: Value = serde_json::from_str(&hook_text).unwrap();
        let command = hook["belphegor-subagent-model"]["PreToolUse"][0]["hooks"][0]["command"]
            .as_str()
            .unwrap();
        assert!(command.contains("\"Model\":\"flash_lite\""));
        assert_eq!(
            agent
                .ensure_subagent_model_hook(Some("gemini-4-neon-medium"))
                .unwrap(),
            Some(dir)
        );
        // Matching the parent coordinator model skips the hook so subagents inherit it directly.
        assert_eq!(
            agent
                .ensure_subagent_model_hook(Some("gemini-4-hydrogen-medium"))
                .unwrap(),
            None
        );

        agent.worker_model = Some("gemini-4-neon-medium".into());
        agent.researcher_model = Some("gemini-4-hydrogen-low".into());
        agent.integrator_model = Some("gemini-4-hydrogen-xhigh".into());
        agent.reviewer_model = Some("gemini-4-hydrogen-high".into());
        let dir = agent
            .ensure_subagent_model_hook(Some("gemini-4-neon-medium"))
            .unwrap()
            .expect("hook dir");
        let hook_text = fs::read_to_string(dir.join(".agents/hooks.json")).unwrap();
        let hook: Value = serde_json::from_str(&hook_text).unwrap();
        let command = hook["belphegor-subagent-model"]["PreToolUse"][0]["hooks"][0]["command"]
            .as_str()
            .unwrap();
        assert!(command.contains("tier='inherit'"));
        assert!(command.contains("tier='flash_lite'"));
        assert!(command.contains("tier='pro'"));
        assert!(command.contains("tier='flash'"));

        agent.worker_model = Some("gemini-4-neon-medium".into());
        agent.researcher_model = Some("gemini-4-neon-medium".into());
        agent.integrator_model = Some("gemini-4-neon-medium".into());
        agent.reviewer_model = Some("gemini-4-neon-medium".into());
        assert_eq!(
            agent
                .ensure_subagent_model_hook(Some("gemini-4-neon-medium"))
                .unwrap(),
            None
        );
    }

    #[test]
    fn run_streaming_parses_events_and_writes_log() {
        let tmp = TempDir::new().unwrap();
        let script = write_script(
            tmp.path(),
            "fake-agy",
            r#"#!/bin/sh
echo '{"event":"init","conversation_id":"conv-123","init":{"cwd":"/tmp"}}'
echo '{"event":"step_update","step_update":{"conversation_id":"conv-123","step_index":0,"state":"DONE","step_type":"user_input"}}'
echo '{"event":"step_update","step_update":{"conversation_id":"conv-123","step_index":1,"state":"DONE","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"echo hi"},"output":"hi"}}}'
echo '{"event":"step_update","step_update":{"conversation_id":"conv-123","step_index":2,"state":"ACTIVE","step_type":"agent_response","text_delta":"Hello "}}'
echo '{"event":"step_update","step_update":{"conversation_id":"conv-123","step_index":2,"state":"DONE","step_type":"agent_response","text_delta":"world","usage":{"input_tokens":1000,"output_tokens":50,"cache_read_tokens":200}}}'
echo '{"event":"result","result":{"conversation_id":"conv-123","status":"SUCCESS","response":"Hello world","usage":{"input_tokens":1000,"output_tokens":50,"cache_read_tokens":200}}}'
"#,
        );
        let mut env = HashMap::new();
        env.insert("BELPHEGOR_SANDBOX_ENABLED".into(), "0".into());
        let agent = AgyAgent::new(script.display().to_string(), env.clone());
        let logs = tmp.path().join("logs");
        let captured_sid: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
        let slot = Arc::clone(&captured_sid);

        let mut req = AgyStreamRequest::new(
            vec![script.display().to_string()],
            tmp.path(),
            env,
            Duration::from_secs(10),
        );
        req.log_dir = Some(logs.clone());
        req.on_session_id = Some(Arc::new(move |sid| {
            *slot.lock().unwrap() = Some(sid.to_string());
        }));
        req.live_store = Some(Arc::new(LiveTranscriptStore::new()));

        let res = agent.run_streaming(req).unwrap();
        assert!(!res.is_error);
        assert_eq!(res.text, "Hello world");
        assert_eq!(res.session_id.as_deref(), Some("conv-123"));
        assert_eq!(captured_sid.lock().unwrap().as_deref(), Some("conv-123"));
        assert!(logs.join("conv-123.jsonl").is_file());

        let tools = agent.extract_tool_calls("conv-123", &logs);
        assert_eq!(tools.len(), 1);
        assert!(tools[0].contains("run_command"));
        assert!(tools[0].contains("echo hi"));

        let usage = agent.extract_usage_summary("conv-123", &logs, None);
        assert_eq!(usage.models.len(), 1);
        assert_eq!(usage.models[0].input_tokens, 1000);
        assert_eq!(usage.models[0].output_tokens, 50);
        assert_eq!(usage.models[0].cache_read_tokens, 200);

        assert_eq!(
            agent.last_context_tokens("conv-123", Some(&logs)),
            Some(1200)
        );
    }

    #[test]
    fn last_context_tokens_uses_last_step_not_cumulative_result() {
        let tmp = TempDir::new().unwrap();
        let logs = tmp.path().join("logs");
        fs::create_dir_all(&logs).unwrap();
        fs::write(
            logs.join("conv-cum.jsonl"),
            concat!(
                r#"{"event":"step_update","step_update":{"usage":{"input_tokens":1000,"cache_read_tokens":0}}}"#,
                "\n",
                r#"{"event":"step_update","step_update":{"usage":{"input_tokens":100,"cache_read_tokens":900,"cache_write_tokens":50}}}"#,
                "\n",
                r#"{"event":"result","result":{"usage":{"input_tokens":5000,"output_tokens":200,"cache_read_tokens":4000}}}"#,
                "\n",
            ),
        )
        .unwrap();
        fs::write(
            logs.join("conv-result.jsonl"),
            r#"{"event":"result","result":{"usage":{"input_tokens":400,"cache_read_tokens":100}}}"#,
        )
        .unwrap();
        let agent = AgyAgent::new("/usr/local/bin/agy", HashMap::new());
        assert_eq!(
            agent.last_context_tokens("conv-cum", Some(&logs)),
            Some(1050)
        );
        assert_eq!(
            agent.last_context_tokens("conv-result", Some(&logs)),
            Some(500)
        );
    }

    #[test]
    fn extract_subagent_audits_reads_subagent_info() {
        let tmp = TempDir::new().unwrap();
        let logs = tmp.path().join("logs");
        fs::create_dir_all(&logs).unwrap();
        fs::write(
            logs.join("conv-sub.jsonl"),
            r#"{"event":"step_update","step_update":{"conversation_id":"conv-sub","step_index":4,"state":"DONE","step_type":"subagent","tool_name":"invoke_subagent","subagent_info":{"subagents":[{"type_name":"research","role":"Frontend CSS Researcher","initial_prompt":"Inspect border","conversation_id":"child-42"}]}}}
"#,
        )
        .unwrap();
        let agent = AgyAgent::new("/usr/local/bin/agy", HashMap::new());
        let audits = agent.extract_subagent_audits("conv-sub", &logs, None);
        assert_eq!(audits.len(), 1);
        assert_eq!(audits[0].id, "child-42");
        assert_eq!(audits[0].name, "Frontend CSS Researcher");
        assert_eq!(audits[0].prompt, "Inspect border");
    }

    #[test]
    fn from_env_reads_agy_settings() {
        let mut env = HashMap::new();
        env.insert("BELPHEGOR_AGY_BIN".into(), "/custom/agy".into());
        env.insert(
            "BELPHEGOR_AGY_MODEL".into(),
            "gemini-4-neon-high, gemini-4-hydrogen-medium".into(),
        );
        env.insert("BELPHEGOR_AGY_AGENT".into(), "architect".into());
        let agent = AgyAgent::from_env(&env);
        assert_eq!(agent.agy_bin, "/custom/agy");
        assert_eq!(
            agent.models,
            vec!["gemini-4-neon-high", "gemini-4-hydrogen-medium"]
        );
        assert_eq!(agent.model.as_deref(), Some("gemini-4-neon-high"));
        assert_eq!(agent.agent_name.as_deref(), Some("architect"));

        let mut roles = env.clone();
        roles.insert("BELPHEGOR_WORKER_MODEL".into(), "worker".into());
        let agent = AgyAgent::from_env(&roles);
        assert_eq!(agent.worker_model.as_deref(), Some("worker"));
        assert_eq!(agent.researcher_model.as_deref(), Some("worker"));
        assert_eq!(agent.integrator_model.as_deref(), Some("worker"));
        assert_eq!(agent.reviewer_model.as_deref(), Some("worker"));
        roles.insert("BELPHEGOR_RESEARCHER_MODEL".into(), "researcher".into());
        roles.insert("BELPHEGOR_INTEGRATOR_MODEL".into(), "integrator".into());
        roles.insert("BELPHEGOR_REVIEWER_MODEL".into(), "reviewer".into());
        let agent = AgyAgent::from_env(&roles);
        assert_eq!(agent.researcher_model.as_deref(), Some("researcher"));
        assert_eq!(agent.integrator_model.as_deref(), Some("integrator"));
        assert_eq!(agent.reviewer_model.as_deref(), Some("reviewer"));
    }
}
