//! Live OpenCode transcript streaming over the server's SSE event bus,
//! mirroring `providers/opencode_live.py`. Best-effort: any server or SSE
//! failure leaves the normal stdio run working.

use std::collections::{HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream, ToSocketAddrs};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Stdio};
use std::sync::{Arc, Condvar, Mutex, mpsc};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde_json::{Map, Value};

use crate::live_transcript::{LiveSession, LiveTranscriptStore, global_store, iso_from_created};
use crate::process::{cwd_env, kill_proc_group};
use crate::providers::common::{
    base64_encode, collapse_whitespace, first_truthy, is_truthy, py_str, token_urlsafe,
    truncate_chars,
};

pub const BASIC_AUTH_USER: &str = "opencode";

/// Event types the live transcript consumes (server-side filtered).
pub const SSE_EVENT_TYPES: &[&str] = &[
    "session.reasoning.started",
    "session.reasoning.delta",
    "session.reasoning.ended",
    "session.text.started",
    "session.text.delta",
    "session.text.ended",
    "session.tool.input.started",
    "session.tool.input.delta",
    "session.tool.input.ended",
    "session.tool.called",
    "session.tool.progress",
    "session.tool.success",
    "session.tool.failed",
    "session.idle",
];

pub fn basic_auth_header(password: &str) -> String {
    let token = base64_encode(format!("{BASIC_AUTH_USER}:{password}").as_bytes());
    format!("Basic {token}")
}

pub fn free_loopback_port() -> io::Result<u16> {
    let listener = TcpListener::bind(("127.0.0.1", 0))?;
    Ok(listener.local_addr()?.port())
}

/// Parse one SSE `data:` line into a JSON object, or `None`.
pub fn parse_sse_line(line: impl AsRef<[u8]>) -> Option<Value> {
    let bytes = line.as_ref();
    let text = String::from_utf8_lossy(bytes);
    let raw = text.trim();
    if raw.is_empty() || raw.starts_with(':') {
        return None;
    }
    let payload = raw.strip_prefix("data:")?;
    let payload = payload.trim();
    if payload.is_empty() || payload == "[DONE]" {
        return None;
    }
    let value: Value = serde_json::from_str(payload).ok()?;
    value.is_object().then_some(value)
}

fn input_hint(value: Option<&Value>) -> String {
    let Some(value) = value else {
        return String::new();
    };
    if value.is_null() {
        return String::new();
    }
    if let Value::Object(map) = value {
        let keys = [
            "description",
            "command",
            "filePath",
            "file_path",
            "path",
            "pattern",
            "url",
            "prompt",
        ];
        if let Some(found) = first_truthy(map, &keys) {
            return truncate_chars(&collapse_whitespace(&found), 120);
        }
        return truncate_chars(
            &serde_json::to_string(value).unwrap_or_else(|_| py_str(value)),
            120,
        );
    }
    truncate_chars(&collapse_whitespace(&py_str(value)), 120)
}

fn error_text(error: Option<&Value>) -> String {
    let Some(error) = error else {
        return String::new();
    };
    if let Value::Object(map) = error {
        if let Some(data) = map.get("data").and_then(Value::as_object)
            && let Some(message) = data.get("message").filter(|v| is_truthy(v))
        {
            return py_str(message);
        }
        if let Some(found) = first_truthy(map, &["message", "name", "detail"]) {
            return found;
        }
        return serde_json::to_string(error).unwrap_or_else(|_| py_str(error));
    }
    if !is_truthy(error) {
        return String::new();
    }
    py_str(error)
}

fn tool_output_text(data: &Map<String, Value>) -> Option<String> {
    if let Some(output) = data.get("output") {
        match output {
            Value::String(text) if !text.is_empty() => return Some(text.clone()),
            Value::Object(_) | Value::Array(_) => {
                return Some(serde_json::to_string(output).unwrap_or_else(|_| py_str(output)));
            }
            _ => {}
        }
    }
    if let Some(Value::Array(content)) = data.get("content") {
        let mut parts = Vec::new();
        for item in content {
            match item {
                Value::Object(map) => {
                    if let Some(text) = map.get("text").filter(|v| is_truthy(v)) {
                        parts.push(py_str(text));
                    }
                }
                Value::String(text) => parts.push(text.clone()),
                _ => {}
            }
        }
        if !parts.is_empty() {
            return Some(parts.join("\n"));
        }
    }
    if let Some(error) = data.get("error")
        && (error.is_object() || error.is_string())
    {
        return Some(error_text(Some(error)));
    }
    None
}

/// Per-stream dispatch state (store, tool-name cache, touched session ids).
pub struct LiveDispatchState {
    pub store: Arc<LiveTranscriptStore>,
    pub tool_names: HashMap<String, String>,
    pub sessions: HashSet<String>,
}

impl LiveDispatchState {
    pub fn new(store: Arc<LiveTranscriptStore>) -> Self {
        Self {
            store,
            tool_names: HashMap::new(),
            sessions: HashSet::new(),
        }
    }
}

pub fn ensure_session(
    store: &Arc<LiveTranscriptStore>,
    session_id: &str,
    task_id: Option<&str>,
    state: &mut LiveDispatchState,
) -> Arc<LiveSession> {
    let session = match store.get(session_id) {
        Some(session) if session.is_live() => session,
        _ => {
            let card_id = task_id.filter(|value| !value.is_empty());
            store.begin(session_id, Some(session_id), card_id, "opencode")
        }
    };
    state.sessions.insert(session_id.to_string());
    session
}

fn parse_ordinal(value: Option<&Value>) -> i64 {
    match value {
        Some(Value::Number(number)) => number
            .as_i64()
            .or_else(|| number.as_f64().map(|f| f as i64))
            .unwrap_or(0),
        Some(Value::String(text)) => text
            .trim()
            .parse::<i64>()
            .or_else(|_| text.trim().parse::<f64>().map(|f| f as i64))
            .unwrap_or(0),
        Some(Value::Bool(flag)) => i64::from(*flag),
        _ => 0,
    }
}

fn first_trimmed(map: &Map<String, Value>, keys: &[&str]) -> String {
    first_truthy(map, keys)
        .unwrap_or_default()
        .trim()
        .to_string()
}

/// Map one OpenCode SSE event into the live transcript store.
pub fn dispatch_event(event: &Value, task_id: Option<&str>, state: &mut LiveDispatchState) {
    if !event.is_object() {
        return;
    }
    let etype = event
        .get("type")
        .map(py_str)
        .unwrap_or_default()
        .trim()
        .to_string();
    let empty = Map::new();
    let data = event
        .get("data")
        .and_then(Value::as_object)
        .unwrap_or(&empty);
    let store = Arc::clone(&state.store);
    let session_id = first_trimmed(data, &["sessionID", "session_id"]);
    if session_id.is_empty() {
        return;
    }

    if etype == "session.idle" {
        store.end(&session_id, 30.0);
        return;
    }

    let is_reasoning = etype.starts_with("session.reasoning.");
    let is_text = etype.starts_with("session.text.");
    let is_tool = etype.starts_with("session.tool.");
    if !(is_reasoning || is_text || is_tool) {
        return;
    }

    let session = ensure_session(&store, &session_id, task_id, state);
    let ts = iso_from_created(event.get("created"));

    if is_reasoning || is_text {
        let phase = etype.rsplit('.').next().unwrap_or("");
        let kind = if is_reasoning { "reasoning" } else { "text" };
        let message_id = first_truthy(data, &["assistantMessageID", "messageID", "messageId"])
            .unwrap_or_else(|| "unknown".to_string());
        let ordinal = parse_ordinal(data.get("ordinal"));
        let key = format!("{message_id}:{ordinal}");
        let mut delta = crate::providers::common::truthy_str(data.get("delta"));
        let mut full_text: Option<String> =
            data.get("text").and_then(Value::as_str).and_then(|text| {
                if text.is_empty() {
                    None
                } else {
                    Some(text.to_string())
                }
            });
        let (done, status) = if phase == "started" {
            delta.clear();
            full_text = None;
            (false, "running")
        } else if phase == "delta" {
            full_text = None;
            (false, "running")
        } else {
            (true, "completed")
        };
        session.append(
            &session_id,
            &key,
            kind,
            &delta,
            full_text.as_deref(),
            "assistant",
            None,
            None,
            Some(status),
            ts.as_deref(),
            Some(done),
            false,
        );
        return;
    }

    let call_id = first_trimmed(data, &["id", "callID", "callId", "partID"]);
    if call_id.is_empty() {
        return;
    }
    let supplied_name = first_trimmed(data, &["name", "tool"]);
    let previous_name = state.tool_names.get(&call_id).cloned();
    if !supplied_name.is_empty() {
        state
            .tool_names
            .insert(call_id.clone(), supplied_name.clone());
    }
    let name = if !supplied_name.is_empty() {
        supplied_name.clone()
    } else {
        previous_name.clone().unwrap_or_default()
    };
    let status = match etype.as_str() {
        "session.tool.success" => "completed",
        "session.tool.failed" => "error",
        _ => "running",
    };
    let done = etype == "session.tool.success" || etype == "session.tool.failed";

    let hint = if etype == "session.tool.called" {
        input_hint(data.get("input"))
    } else if etype == "session.tool.input.ended" {
        input_hint(data.get("text"))
    } else {
        String::new()
    };
    let label = if name.is_empty() {
        "tool"
    } else {
        name.as_str()
    };
    let summary = if !hint.is_empty() {
        Some(format!("{label}: {hint}"))
    } else if !supplied_name.is_empty() && previous_name.is_none() {
        Some(label.to_string())
    } else {
        None
    };
    let output_text = if done { tool_output_text(data) } else { None };
    let tool_opt = if name.is_empty() {
        None
    } else {
        Some(name.as_str())
    };
    session.append(
        &session_id,
        &format!("tool:{call_id}"),
        "tool",
        "",
        output_text.as_deref(),
        "tool",
        summary.as_deref(),
        tool_opt,
        Some(status),
        ts.as_deref(),
        Some(done),
        false,
    );
}

/// Finish every touched session, tolerating unknown/duplicate/empty ids.
pub fn end_live_sessions<I, S>(session_ids: I, store: Option<&LiveTranscriptStore>, linger: f64)
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    for session_id in session_ids {
        let sid = session_id.as_ref().trim();
        if sid.is_empty() {
            continue;
        }
        match store {
            Some(store) => store.end(sid, linger),
            None => global_store().end(sid, linger),
        }
    }
}

// --- minimal loopback HTTP client -----------------------------------------

fn split_http_url(url: &str) -> io::Result<(String, u16, String)> {
    let rest = url.strip_prefix("http://").ok_or_else(|| {
        io::Error::new(io::ErrorKind::InvalidInput, "only http:// URLs supported")
    })?;
    let (authority, path) = match rest.find('/') {
        Some(index) => (&rest[..index], rest[index..].to_string()),
        None => (rest, "/".to_string()),
    };
    let (host, port) = match authority.rsplit_once(':') {
        Some((host, port)) => (
            host.to_string(),
            port.parse::<u16>()
                .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "bad port"))?,
        ),
        None => (authority.to_string(), 80),
    };
    Ok((host, port, path))
}

fn connect_url(url: &str, timeout: Duration) -> io::Result<(TcpStream, String, u16, String)> {
    let (host, port, path) = split_http_url(url)?;
    let address = format!("{host}:{port}")
        .to_socket_addrs()?
        .next()
        .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "no address"))?;
    let stream = TcpStream::connect_timeout(&address, timeout)?;
    stream.set_read_timeout(Some(timeout))?;
    stream.set_write_timeout(Some(timeout))?;
    Ok((stream, host, port, path))
}

fn send_get(
    stream: &mut TcpStream,
    host: &str,
    port: u16,
    path: &str,
    password: &str,
    sse: bool,
) -> io::Result<()> {
    let mut request = format!(
        "GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nAuthorization: {}\r\nConnection: close\r\n",
        basic_auth_header(password)
    );
    if sse {
        request.push_str("Accept: text/event-stream\r\nCache-Control: no-cache\r\n");
    }
    request.push_str("\r\n");
    stream.write_all(request.as_bytes())?;
    stream.flush()
}

fn parse_status_line(line: &str) -> io::Result<u16> {
    line.split_whitespace()
        .nth(1)
        .and_then(|status| status.parse::<u16>().ok())
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "bad HTTP status line"))
}

fn http_get_status(url: &str, password: &str, timeout: Duration) -> io::Result<u16> {
    let (mut stream, host, port, path) = connect_url(url, timeout)?;
    send_get(&mut stream, &host, port, &path, password, false)?;
    let mut reader = BufReader::new(stream);
    let mut line = String::new();
    if reader.read_line(&mut line)? == 0 {
        return Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "empty response",
        ));
    }
    parse_status_line(&line)
}

enum BodyMode {
    Eof,
    Length { remaining: usize },
    Chunked { chunk_left: usize, done: bool },
}

struct HttpBodyReader {
    reader: BufReader<TcpStream>,
    mode: BodyMode,
}

impl HttpBodyReader {
    fn open(url: &str, password: &str, sse: bool, timeout: Duration) -> io::Result<Self> {
        let (mut stream, host, port, path) = connect_url(url, timeout)?;
        send_get(&mut stream, &host, port, &path, password, sse)?;
        let mut reader = BufReader::new(stream);
        let mut status_line = String::new();
        if reader.read_line(&mut status_line)? == 0 {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "empty response",
            ));
        }
        let status = parse_status_line(&status_line)?;
        if status != 200 {
            return Err(io::Error::other(format!("HTTP {status}")));
        }
        let mut chunked = false;
        let mut length: Option<usize> = None;
        loop {
            let mut line = String::new();
            let read = reader.read_line(&mut line)?;
            if read == 0 {
                break;
            }
            let line = line.trim_end_matches(['\r', '\n']);
            if line.is_empty() {
                break;
            }
            if let Some((key, value)) = line.split_once(':') {
                let key = key.trim().to_ascii_lowercase();
                let value = value.trim();
                if key == "transfer-encoding"
                    && value
                        .to_ascii_lowercase()
                        .split(',')
                        .any(|part| part.trim() == "chunked")
                {
                    chunked = true;
                } else if key == "content-length" {
                    length = value.parse::<usize>().ok();
                }
            }
        }
        let mode = if chunked {
            BodyMode::Chunked {
                chunk_left: 0,
                done: false,
            }
        } else if let Some(remaining) = length {
            BodyMode::Length { remaining }
        } else {
            BodyMode::Eof
        };
        Ok(Self { reader, mode })
    }

    fn read_byte(&mut self) -> io::Result<Option<u8>> {
        match &mut self.mode {
            BodyMode::Eof => {
                let mut byte = [0u8; 1];
                match self.reader.read(&mut byte)? {
                    0 => Ok(None),
                    _ => Ok(Some(byte[0])),
                }
            }
            BodyMode::Length { remaining } => {
                if *remaining == 0 {
                    return Ok(None);
                }
                let mut byte = [0u8; 1];
                if self.reader.read(&mut byte)? == 0 {
                    return Ok(None);
                }
                *remaining -= 1;
                Ok(Some(byte[0]))
            }
            BodyMode::Chunked { chunk_left, done } => {
                if *done {
                    return Ok(None);
                }
                if *chunk_left == 0 {
                    loop {
                        let mut line = String::new();
                        if self.reader.read_line(&mut line)? == 0 {
                            *done = true;
                            return Ok(None);
                        }
                        let trimmed = line.trim();
                        if trimmed.is_empty() {
                            continue;
                        }
                        let size_part = trimmed.split(';').next().unwrap_or("").trim();
                        let size = usize::from_str_radix(size_part, 16).map_err(|_| {
                            io::Error::new(io::ErrorKind::InvalidData, "bad chunk size")
                        })?;
                        if size == 0 {
                            loop {
                                let mut trailer = String::new();
                                if self.reader.read_line(&mut trailer)? == 0
                                    || trailer.trim().is_empty()
                                {
                                    break;
                                }
                            }
                            *done = true;
                            return Ok(None);
                        }
                        *chunk_left = size;
                        break;
                    }
                }
                let mut byte = [0u8; 1];
                if self.reader.read(&mut byte)? == 0 {
                    *done = true;
                    return Ok(None);
                }
                *chunk_left -= 1;
                if *chunk_left == 0 {
                    let mut crlf = String::new();
                    let _ = self.reader.read_line(&mut crlf)?;
                }
                Ok(Some(byte[0]))
            }
        }
    }

    fn read_body_line(&mut self, buffer: &mut Vec<u8>) -> io::Result<usize> {
        buffer.clear();
        loop {
            match self.read_byte()? {
                Some(byte) => {
                    buffer.push(byte);
                    if byte == b'\n' {
                        return Ok(buffer.len());
                    }
                }
                None => return Ok(buffer.len()),
            }
        }
    }
}

// --- live server -----------------------------------------------------------

/// One loopback `opencode serve` process plus its run credentials.
pub struct OpenCodeLiveServer {
    opencode_bin: String,
    cwd: PathBuf,
    source_roots: Vec<PathBuf>,
    readonly_roots: Vec<PathBuf>,
    base_env: HashMap<String, String>,
    pub env: HashMap<String, String>,
    log_dir: Option<PathBuf>,
    pub ready_timeout: f64,
    pub url: Option<String>,
    pub password: Option<String>,
    proc: Option<Arc<Mutex<Child>>>,
    log_file: Option<File>,
}

impl OpenCodeLiveServer {
    pub fn new(
        opencode_bin: impl Into<String>,
        cwd: impl Into<PathBuf>,
        env: HashMap<String, String>,
        log_dir: Option<PathBuf>,
    ) -> Self {
        Self {
            opencode_bin: opencode_bin.into(),
            cwd: cwd.into(),
            source_roots: Vec::new(),
            readonly_roots: Vec::new(),
            base_env: env.clone(),
            env,
            log_dir,
            ready_timeout: 10.0,
            url: None,
            password: None,
            proc: None,
            log_file: None,
        }
    }

    pub fn with_ready_timeout(mut self, seconds: f64) -> Self {
        self.ready_timeout = seconds;
        self
    }

    pub fn with_source_roots(mut self, source_roots: Vec<PathBuf>) -> Self {
        self.source_roots = source_roots;
        self
    }

    pub fn with_readonly_roots(mut self, readonly_roots: Vec<PathBuf>) -> Self {
        self.readonly_roots = readonly_roots;
        self
    }

    pub fn proc_handle(&self) -> Option<Arc<Mutex<Child>>> {
        self.proc.clone()
    }

    pub fn pid(&self) -> Option<i32> {
        self.proc
            .as_ref()
            .map(|proc| proc.lock().unwrap().id() as i32)
    }

    pub fn running(&self) -> bool {
        match &self.proc {
            Some(proc) => matches!(proc.lock().unwrap().try_wait(), Ok(None)),
            None => false,
        }
    }

    pub fn start(&mut self) -> bool {
        if self.running() {
            return true;
        }
        self.proc = None;
        self.log_file = None;
        let port = match free_loopback_port() {
            Ok(port) => port,
            Err(error) => {
                tracing::warn!("OpenCode live: could not reserve a loopback port: {error}");
                return false;
            }
        };
        let password = token_urlsafe(24);
        let url = format!("http://127.0.0.1:{port}");
        let mut env = self.base_env.clone();
        env.insert("OPENCODE_PASSWORD".into(), password.clone());
        let cmd = vec![
            self.opencode_bin.clone(),
            "serve".into(),
            "--hostname".into(),
            "127.0.0.1".into(),
            "--port".into(),
            port.to_string(),
        ];
        let mut command = match crate::sandbox::build_command(&crate::sandbox::SandboxSpec {
            cmd: &cmd,
            cwd: &self.cwd,
            env: &env,
            source_roots: &self.source_roots,
            readonly_roots: &self.readonly_roots,
        }) {
            Ok(command) => command,
            Err(error) => {
                tracing::warn!(
                    "OpenCode live: sandbox setup failed ({error}); refusing to spawn live server"
                );
                return false;
            }
        };
        command
            .current_dir(&self.cwd)
            .env_clear()
            .envs(&cwd_env(&env, &self.cwd))
            .stdin(Stdio::null())
            .process_group(0);

        let mut log_file: Option<File> = None;
        let mut stdout_file: Option<File> = None;
        let mut stderr_file: Option<File> = None;
        if let Some(dir) = &self.log_dir {
            let _ = fs::create_dir_all(dir);
            if let Ok(file) = OpenOptions::new()
                .create(true)
                .append(true)
                .open(dir.join("opencode-serve.log"))
                && let (Ok(out), Ok(err)) = (file.try_clone(), file.try_clone())
            {
                log_file = Some(file);
                stdout_file = Some(out);
                stderr_file = Some(err);
            }
        }
        command.stdout(stdout_file.map(Stdio::from).unwrap_or_else(Stdio::null));
        command.stderr(stderr_file.map(Stdio::from).unwrap_or_else(Stdio::null));
        let child = match command.spawn() {
            Ok(child) => child,
            Err(error) => {
                tracing::warn!(
                    "OpenCode live: server failed to start ({error}); falling back to --standalone"
                );
                return false;
            }
        };
        self.proc = Some(Arc::new(Mutex::new(child)));
        self.password = Some(password);
        self.env = env;
        self.url = Some(url.clone());
        self.log_file = log_file;
        if self.wait_ready() {
            tracing::info!("OpenCode live: server ready at {url}");
            return true;
        }
        tracing::warn!("OpenCode live: server did not become ready; falling back to --standalone");
        self.stop();
        false
    }

    fn wait_ready(&self) -> bool {
        let (Some(password), Some(url)) = (self.password.as_deref(), self.url.as_deref()) else {
            return false;
        };
        if password.is_empty() || url.is_empty() {
            return false;
        }
        let deadline = Instant::now() + Duration::from_secs_f64(self.ready_timeout.max(0.0));
        while Instant::now() < deadline {
            if let Some(proc) = &self.proc
                && !matches!(proc.lock().unwrap().try_wait(), Ok(None))
            {
                return false;
            }
            if let Ok(status) =
                http_get_status(&format!("{url}/api/info"), password, Duration::from_secs(1))
                && status == 200
            {
                return true;
            }
            thread::sleep(Duration::from_millis(150));
        }
        false
    }

    pub fn stop(&mut self) {
        let proc = self.proc.take();
        self.password = None;
        self.url = None;
        self.env = self.base_env.clone();
        if let Some(proc) = proc {
            let alive = matches!(proc.lock().unwrap().try_wait(), Ok(None));
            if alive {
                let pid = proc.lock().unwrap().id() as i32;
                kill_proc_group(pid, None);
            }
            let deadline = Instant::now() + Duration::from_secs(5);
            loop {
                let exited = match proc.lock().unwrap().try_wait() {
                    Ok(Some(_)) => true,
                    Ok(None) => false,
                    Err(_) => true,
                };
                if exited {
                    break;
                }
                if Instant::now() >= deadline {
                    let _ = proc.lock().unwrap().kill();
                    break;
                }
                thread::sleep(Duration::from_millis(20));
            }
            let _ = proc.lock().unwrap().wait();
        }
        self.log_file = None;
    }

    pub fn log_dir(&self) -> Option<&Path> {
        self.log_dir.as_deref()
    }
}

// --- live SSE stream -------------------------------------------------------

struct StopSignal {
    flag: Mutex<bool>,
    cv: Condvar,
}

impl StopSignal {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            flag: Mutex::new(false),
            cv: Condvar::new(),
        })
    }

    fn set(&self) {
        let mut flag = self.flag.lock().unwrap();
        *flag = true;
        self.cv.notify_all();
    }

    fn is_set(&self) -> bool {
        *self.flag.lock().unwrap()
    }

    /// Wait up to `duration`; returns true when stopped.
    fn wait(&self, duration: Duration) -> bool {
        let mut flag = self.flag.lock().unwrap();
        if *flag {
            return true;
        }
        let (guard, _) = self.cv.wait_timeout(flag, duration).unwrap();
        flag = guard;
        *flag
    }
}

fn read_sse_once(
    url: &str,
    password: &str,
    task_id: Option<&str>,
    state: &Arc<Mutex<LiveDispatchState>>,
    read_timeout: Duration,
    stop: &StopSignal,
) -> io::Result<()> {
    let event_url = format!("{}/api/event?types={}", url, SSE_EVENT_TYPES.join(","));
    let mut reader = HttpBodyReader::open(&event_url, password, true, read_timeout)?;
    let mut buffer = Vec::new();
    loop {
        if stop.is_set() {
            return Ok(());
        }
        let read = reader.read_body_line(&mut buffer)?;
        if read == 0 {
            return Ok(());
        }
        if stop.is_set() {
            return Ok(());
        }
        let text = String::from_utf8_lossy(&buffer);
        if let Some(event) = parse_sse_line(text.as_ref())
            && let Ok(mut guard) = state.lock()
        {
            dispatch_event(&event, task_id, &mut guard);
        }
    }
}

fn sse_loop(
    url: String,
    password: String,
    task_id: Option<String>,
    state: Arc<Mutex<LiveDispatchState>>,
    read_timeout: Duration,
    retry_delay: Duration,
    stop: Arc<StopSignal>,
) {
    while !stop.is_set() {
        let _ = read_sse_once(
            &url,
            &password,
            task_id.as_deref(),
            &state,
            read_timeout,
            &stop,
        );
        if stop.wait(retry_delay) {
            break;
        }
    }
}

/// Background SSE reader that feeds [`dispatch_event`].
pub struct OpenCodeLiveStream {
    url: String,
    password: String,
    task_id: Option<String>,
    read_timeout: Duration,
    retry_delay: Duration,
    state: Arc<Mutex<LiveDispatchState>>,
    stop: Arc<StopSignal>,
    thread: Option<JoinHandle<()>>,
    done_rx: Option<mpsc::Receiver<()>>,
}

impl OpenCodeLiveStream {
    pub fn new(
        url: Option<&str>,
        password: Option<&str>,
        task_id: Option<&str>,
        store: Option<Arc<LiveTranscriptStore>>,
    ) -> Self {
        Self::with_timings(url, password, task_id, store, 15.0, 0.5)
    }

    pub fn with_timings(
        url: Option<&str>,
        password: Option<&str>,
        task_id: Option<&str>,
        store: Option<Arc<LiveTranscriptStore>>,
        read_timeout: f64,
        retry_delay: f64,
    ) -> Self {
        let store = store.unwrap_or_else(global_store);
        Self {
            url: url.unwrap_or("").trim_end_matches('/').to_string(),
            password: password.unwrap_or("").to_string(),
            task_id: task_id.map(str::to_string),
            read_timeout: Duration::from_secs_f64(read_timeout.max(0.001)),
            retry_delay: Duration::from_secs_f64(retry_delay.max(0.0)),
            state: Arc::new(Mutex::new(LiveDispatchState::new(store))),
            stop: StopSignal::new(),
            thread: None,
            done_rx: None,
        }
    }

    pub fn sessions(&self) -> HashSet<String> {
        self.state.lock().unwrap().sessions.clone()
    }

    pub fn session_list(&self) -> Vec<String> {
        self.sessions().into_iter().collect()
    }

    pub fn track(&self, session_id: Option<&str>) {
        let Some(sid) = session_id.map(str::trim).filter(|sid| !sid.is_empty()) else {
            return;
        };
        self.state.lock().unwrap().sessions.insert(sid.to_string());
    }

    pub fn event_url(&self) -> String {
        format!("{}/api/event?types={}", self.url, SSE_EVENT_TYPES.join(","))
    }

    pub fn start(&mut self) {
        if self.url.is_empty() || self.password.is_empty() {
            return;
        }
        if self
            .thread
            .as_ref()
            .is_some_and(|thread| !thread.is_finished())
        {
            return;
        }
        self.thread = None;
        let (done_tx, done_rx) = mpsc::channel::<()>();
        let url = self.url.clone();
        let password = self.password.clone();
        let task_id = self.task_id.clone();
        let state = Arc::clone(&self.state);
        let stop = Arc::clone(&self.stop);
        let read_timeout = self.read_timeout;
        let retry_delay = self.retry_delay;
        let handle = thread::Builder::new()
            .name("opencode-live-sse".into())
            .spawn(move || {
                sse_loop(
                    url,
                    password,
                    task_id,
                    state,
                    read_timeout,
                    retry_delay,
                    stop,
                );
                let _ = done_tx.send(());
            })
            .ok();
        self.thread = handle;
        self.done_rx = Some(done_rx);
    }

    pub fn stop(&mut self) {
        self.stop.set();
        let finished = match self.done_rx.take() {
            Some(rx) => rx.recv_timeout(Duration::from_secs(2)).is_ok(),
            None => self
                .thread
                .as_ref()
                .is_none_or(|thread| thread.is_finished()),
        };
        if finished {
            if let Some(thread) = self.thread.take() {
                let _ = thread.join();
            }
        } else {
            // Daemon-like: detach; the reader exits on its next timeout.
            self.thread.take();
        }
    }

    pub fn read_stream(&self) -> io::Result<()> {
        read_sse_once(
            &self.url,
            &self.password,
            self.task_id.as_deref(),
            &self.state,
            self.read_timeout,
            &self.stop,
        )
    }

    pub fn handle_event(&self, event: &Value) {
        let mut guard = self.state.lock().unwrap();
        dispatch_event(event, self.task_id.as_deref(), &mut guard);
    }

    pub fn is_running(&self) -> bool {
        self.thread
            .as_ref()
            .is_some_and(|thread| !thread.is_finished())
    }
}

impl Drop for OpenCodeLiveStream {
    fn drop(&mut self) {
        self.stop.set();
        self.thread.take();
        self.done_rx.take();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::live_transcript::LiveTranscriptStore;
    use serde_json::json;
    use std::os::unix::fs::PermissionsExt;

    fn state_with_store() -> (Arc<LiveTranscriptStore>, LiveDispatchState) {
        let store = Arc::new(LiveTranscriptStore::new());
        let state = LiveDispatchState::new(Arc::clone(&store));
        (store, state)
    }

    fn event(etype: &str, data: Value) -> Value {
        json!({"id": "evt", "created": 1_700_000_000_000i64, "type": etype, "data": data})
    }

    #[test]
    fn sse_line_parsing_and_auth_header() {
        let event = json!({"type": "session.text.delta", "data": {"delta": "hi"}});
        let line = format!("data: {}", serde_json::to_string(&event).unwrap());
        assert_eq!(parse_sse_line(line), Some(event));
        for line in [
            "",
            ": keepalive",
            "event: message",
            "id: 42",
            "retry: 100",
            "data: [DONE]",
            "data: not-json",
            "data: [1, 2]",
        ] {
            assert!(parse_sse_line(line).is_none(), "line={line}");
        }
        assert!(parse_sse_line(b"data: {bad").is_none());
        let header = basic_auth_header("pw");
        assert_eq!(header, "Basic b3BlbmNvZGU6cHc=");
    }

    #[test]
    fn reasoning_deltas_accumulate_under_one_key() {
        let (store, mut state) = state_with_store();
        let base = json!({"sessionID":"ses_a","assistantMessageID":"msg_1","ordinal":0});
        dispatch_event(
            &event("session.reasoning.started", base.clone()),
            Some("card-7"),
            &mut state,
        );
        let mut delta = base.clone();
        delta["delta"] = json!("Think");
        dispatch_event(
            &event("session.reasoning.delta", delta),
            Some("card-7"),
            &mut state,
        );
        let mut delta2 = base.clone();
        delta2["delta"] = json!("ing");
        dispatch_event(
            &event("session.reasoning.delta", delta2),
            Some("card-7"),
            &mut state,
        );
        let entries = store.snapshot("ses_a");
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0]["key"], "msg_1:0");
        assert_eq!(entries[0]["kind"], "reasoning");
        assert_eq!(entries[0]["text"], "Thinking");
        assert_eq!(entries[0]["status"], "running");
        assert_eq!(entries[0]["done"], false);
        let session = store.get("ses_a").unwrap();
        assert_eq!(session.card_id().as_deref(), Some("card-7"));
        assert_eq!(session.node_id(), "ses_a");
        assert_eq!(state.sessions, HashSet::from(["ses_a".to_string()]));
    }

    #[test]
    fn text_ended_replaces_with_full_text_and_marks_done() {
        let (store, mut state) = state_with_store();
        let base = json!({"sessionID":"ses_a","assistantMessageID":"msg_1","ordinal":2});
        let mut d1 = base.clone();
        d1["delta"] = json!("Hel");
        dispatch_event(&event("session.text.delta", d1), Some("card-7"), &mut state);
        let mut d2 = base.clone();
        d2["delta"] = json!("lo");
        dispatch_event(&event("session.text.delta", d2), Some("card-7"), &mut state);
        let mut ended = base.clone();
        ended["text"] = json!("Hello world");
        dispatch_event(
            &event("session.text.ended", ended),
            Some("card-7"),
            &mut state,
        );
        let entries = store.snapshot("ses_a");
        assert_eq!(entries[0]["kind"], "text");
        assert_eq!(entries[0]["text"], "Hello world");
        assert_eq!(entries[0]["done"], true);
        assert_eq!(entries[0]["status"], "completed");
        assert!(entries[0]["ts"].as_str().unwrap().ends_with('Z'));
    }

    #[test]
    fn tool_lifecycle_and_failure_and_progress() {
        let (store, mut state) = state_with_store();
        let call = json!({"sessionID":"ses_a","assistantMessageID":"msg_1","id":"call_9"});
        let mut started = call.clone();
        started["name"] = json!("bash");
        dispatch_event(
            &event("session.tool.input.started", started),
            Some("card-7"),
            &mut state,
        );
        let mut called = call.clone();
        called["input"] = json!({"command":"cargo test"});
        dispatch_event(
            &event("session.tool.called", called),
            Some("card-7"),
            &mut state,
        );
        let mut success = call.clone();
        success["content"] = json!([{"type":"text","text":"ok"}]);
        success["executed"] = json!(true);
        dispatch_event(
            &event("session.tool.success", success),
            Some("card-7"),
            &mut state,
        );
        let entries = store.snapshot("ses_a");
        assert_eq!(entries.len(), 1);
        let entry = &entries[0];
        assert_eq!(entry["key"], "tool:call_9");
        assert_eq!(entry["kind"], "tool");
        assert_eq!(entry["tool"], "bash");
        assert_eq!(entry["role"], "tool");
        assert_eq!(entry["text"], "ok");
        assert_eq!(entry["done"], true);
        assert_eq!(entry["status"], "completed");
        let summary = entry["summary"].as_str().unwrap();
        assert!(summary.contains("bash"));
        assert!(summary.contains("cargo test"));

        // Failure and progress.
        let fail_call = json!({"sessionID":"ses_b","assistantMessageID":"msg_1","id":"call_x"});
        let mut f = fail_call.clone();
        f["name"] = json!("read");
        dispatch_event(
            &event("session.tool.input.started", f),
            Some("card-7"),
            &mut state,
        );
        let mut failed = fail_call.clone();
        failed["error"] = json!({"message":"not found"});
        failed["executed"] = json!(true);
        dispatch_event(
            &event("session.tool.failed", failed),
            Some("card-7"),
            &mut state,
        );
        let failed_entry = &store.snapshot("ses_b")[0];
        assert_eq!(failed_entry["status"], "error");
        assert_eq!(failed_entry["done"], true);
        assert_eq!(failed_entry["text"], "not found");

        let progress_call = json!({"sessionID":"ses_c","assistantMessageID":"msg_1","id":"c1"});
        let mut progress = progress_call.clone();
        progress["metadata"] = json!({"pct": 10});
        dispatch_event(
            &event("session.tool.progress", progress),
            Some("card-7"),
            &mut state,
        );
        let progress_entry = &store.snapshot("ses_c")[0];
        assert_eq!(progress_entry["status"], "running");
        assert_eq!(progress_entry["done"], false);
    }

    #[test]
    fn idle_new_turn_child_sessions_and_ignored_events() {
        let (store, mut state) = state_with_store();
        let base = json!({"sessionID":"ses_a","assistantMessageID":"m","ordinal":0});
        let mut first = base.clone();
        first["delta"] = json!("first");
        dispatch_event(
            &event("session.text.delta", first),
            Some("card-7"),
            &mut state,
        );
        assert!(store.is_live("ses_a"));
        dispatch_event(
            &event("session.idle", json!({"sessionID":"ses_a"})),
            Some("card-7"),
            &mut state,
        );
        assert!(!store.is_live("ses_a"));
        assert_eq!(store.snapshot("ses_a")[0]["done"], true);

        let mut second = base.clone();
        second["delta"] = json!("second");
        dispatch_event(
            &event("session.text.delta", second),
            Some("card-7"),
            &mut state,
        );
        assert!(store.is_live("ses_a"));
        let texts: Vec<Value> = store
            .snapshot("ses_a")
            .iter()
            .map(|entry| entry["text"].clone())
            .collect();
        assert_eq!(texts, vec![json!("second")]);

        for sid in ["ses_parent", "ses_child"] {
            let mut data = json!({
                "sessionID": sid,
                "assistantMessageID": format!("m-{sid}"),
                "ordinal": 0,
                "delta": sid,
            });
            let _ = &mut data;
            dispatch_event(
                &event("session.text.delta", data),
                Some("card-7"),
                &mut state,
            );
        }
        assert_eq!(store.snapshot("ses_parent").len(), 1);
        assert_eq!(store.snapshot("ses_child").len(), 1);
        assert_eq!(
            state.sessions,
            HashSet::from([
                "ses_a".to_string(),
                "ses_parent".to_string(),
                "ses_child".to_string()
            ])
        );

        dispatch_event(
            &event("session.text.delta", json!({"delta":"orphan"})),
            Some("card-7"),
            &mut state,
        );
        assert!(store.snapshot("").is_empty());
        dispatch_event(
            &event("session.usage.updated", json!({"sessionID":"ses_unknown"})),
            Some("card-7"),
            &mut state,
        );
        assert!(store.get("ses_unknown").is_none());

        end_live_sessions(["ses_a", "ses_a", "", "ses_missing"], Some(&store), 0.0);
        assert!(store.get("ses_a").is_none());
    }

    #[test]
    fn stream_reads_chunked_sse_and_dispatches() {
        let store = Arc::new(LiveTranscriptStore::new());
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            let mut request = [0u8; 1024];
            let _ = socket.read(&mut request);
            let lines = concat!(
                ": keepalive\n",
                "event: message\n",
                "data: {\"type\":\"session.text.delta\",\"data\":{\"sessionID\":\"ses_sse\",\"assistantMessageID\":\"m1\",\"ordinal\":0,\"delta\":\"streamed\"}}\n",
                "\n",
                "data: {\"type\":\"session.idle\",\"data\":{\"sessionID\":\"ses_sse\"}}\n"
            );
            let mut response = String::from(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n",
            );
            for chunk in lines.as_bytes().chunks(17) {
                response.push_str(&format!("{:x}\r\n", chunk.len()));
                response.push_str(std::str::from_utf8(chunk).unwrap());
                response.push_str("\r\n");
            }
            response.push_str("0\r\n\r\n");
            let _ = socket.write_all(response.as_bytes());
        });
        let stream = OpenCodeLiveStream::with_timings(
            Some(&format!("http://127.0.0.1:{port}")),
            Some("pw"),
            Some("card-1"),
            Some(Arc::clone(&store)),
            1.0,
            0.05,
        );
        stream.read_stream().unwrap();
        server.join().unwrap();
        let entries = store.snapshot("ses_sse");
        assert_eq!(entries[0]["text"], "streamed");
        assert_eq!(entries[0]["done"], true);
        assert!(!store.is_live("ses_sse"));
        assert_eq!(
            store.get("ses_sse").unwrap().card_id().as_deref(),
            Some("card-1")
        );
        assert!(stream.event_url().contains("http://127.0.0.1:"));
        assert!(stream.event_url().contains("/api/event"));
        assert_eq!(stream.sessions(), HashSet::from(["ses_sse".to_string()]));
    }

    #[test]
    fn stream_start_requires_url_and_password_and_sessions_are_copies() {
        let mut stream = OpenCodeLiveStream::new(Some(""), Some("pw"), None, None);
        stream.start();
        assert!(!stream.is_running());
        let stream = OpenCodeLiveStream::new(Some(""), None, None, None);
        for index in 0..100 {
            stream.track(Some(&format!("ses_{index}")));
        }
        let mut snapshot = stream.sessions();
        assert_eq!(snapshot.len(), 100);
        snapshot.clear();
        assert_eq!(stream.sessions().len(), 100);
    }

    const FAKE_SERVER_ENV: &str = "BELPHEGOR_TEST_FAKE_OPENCODE_SERVE";
    const FAKE_SERVER_PORT_ENV: &str = "BELPHEGOR_TEST_FAKE_OPENCODE_PORT";

    /// Helper mode re-invoked from the fake `opencode serve` script; a no-op in
    /// normal test runs.
    #[test]
    fn opencode_live_fake_server_helper() {
        if std::env::var_os(FAKE_SERVER_ENV).is_none() {
            return;
        }
        let port: u16 = std::env::var(FAKE_SERVER_PORT_ENV)
            .expect("fake server port")
            .parse()
            .expect("numeric fake server port");
        let listener = TcpListener::bind(("127.0.0.1", port)).expect("bind fake server");
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else {
                continue;
            };
            let mut request = Vec::new();
            let mut chunk = [0u8; 512];
            while request.len() < 4096 && !request.windows(4).any(|window| window == b"\r\n\r\n") {
                match stream.read(&mut chunk) {
                    Ok(0) | Err(_) => break,
                    Ok(read) => request.extend_from_slice(&chunk[..read]),
                }
            }
            let head = String::from_utf8_lossy(&request);
            let response: &[u8] = if head.starts_with("GET /api/info ") {
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
            } else {
                b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            };
            let _ = stream.write_all(response);
            let _ = stream.flush();
        }
    }

    #[test]
    fn live_server_spawns_with_password_and_stops() {
        let tmp = tempfile::tempdir().unwrap();
        let outside =
            tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
        let secret = outside.path().join("secret.txt");
        fs::write(&secret, "top-secret\n").unwrap();
        let quoted_secret = secret.display().to_string().replace('\'', "'\\''");
        let script = tmp.path().join("fake-opencode-serve");
        let exe = std::env::current_exe().unwrap();
        let quoted_exe = format!("'{}'", exe.display().to_string().replace('\'', "'\\''"));
        let extra_paths = serde_json::to_string(&[exe
            .parent()
            .expect("test binary parent")
            .display()
            .to_string()])
        .unwrap();
        let body = format!(
            r#"#!/bin/sh
port="$5"
if /bin/cat '{quoted_secret}' >/dev/null 2>&1; then echo leaked > sandbox-probe; else echo denied > sandbox-probe; fi
export {FAKE_SERVER_ENV}=1
export {FAKE_SERVER_PORT_ENV}="$port"
exec {quoted_exe} providers::opencode_live::tests::opencode_live_fake_server_helper --exact --nocapture
"#
        );
        fs::write(&script, body).unwrap();
        let mut perms = fs::metadata(&script).unwrap().permissions();
        perms.set_mode(0o755);
        fs::set_permissions(&script, perms).unwrap();
        let mut server = OpenCodeLiveServer::new(
            script.display().to_string(),
            tmp.path(),
            HashMap::from([
                (
                    "PATH".to_string(),
                    std::env::var("PATH").unwrap_or_default(),
                ),
                ("BELPHEGOR_SANDBOX_EXTRA_PATHS".to_string(), extra_paths),
            ]),
            Some(tmp.path().to_path_buf()),
        )
        .with_source_roots(vec![tmp.path().to_path_buf()]);
        assert!(server.start());
        assert_eq!(
            fs::read_to_string(tmp.path().join("sandbox-probe"))
                .unwrap()
                .trim(),
            "denied"
        );
        assert!(
            server
                .url
                .as_deref()
                .unwrap()
                .starts_with("http://127.0.0.1:")
        );
        assert!(server.password.is_some());
        assert_eq!(
            server.env.get("OPENCODE_PASSWORD").map(String::as_str),
            server.password.as_deref()
        );
        assert!(server.running());
        server.stop();
        assert!(server.url.is_none());
        assert!(server.password.is_none());
        assert!(!server.env.contains_key("OPENCODE_PASSWORD"));
        assert!(!server.running());
    }

    #[test]
    fn live_server_falls_back_when_spawn_fails_or_not_ready() {
        let tmp = tempfile::tempdir().unwrap();
        let mut server = OpenCodeLiveServer::new(
            "/nonexistent/opencode-for-test",
            tmp.path(),
            HashMap::from([("A".to_string(), "1".to_string())]),
            None,
        );
        assert!(!server.start());
        assert!(server.url.is_none());
        assert!(server.password.is_none());
        assert_eq!(
            server.env,
            HashMap::from([("A".to_string(), "1".to_string())])
        );

        let script = tmp.path().join("slow-opencode");
        fs::write(&script, "#!/bin/sh\nsleep 30\n").unwrap();
        let mut perms = fs::metadata(&script).unwrap().permissions();
        perms.set_mode(0o755);
        fs::set_permissions(&script, perms).unwrap();
        let mut server = OpenCodeLiveServer::new(
            script.display().to_string(),
            tmp.path(),
            HashMap::new(),
            None,
        );
        server.ready_timeout = 0.2;
        assert!(!server.start());
        assert!(server.url.is_none());
    }

    #[test]
    fn live_server_refuses_when_sandbox_policy_fails() {
        let tmp = tempfile::tempdir().unwrap();
        let missing = tmp.path().join("missing-cwd");
        let mut server = OpenCodeLiveServer::new("/bin/true", &missing, HashMap::new(), None);
        assert!(!server.start());
        assert!(server.url.is_none());
        assert!(!server.running());
    }
}
