//! Append-only run journal, mirroring `belphegor/run_events.py`.
//!
//! Each run writes a JSONL journal plus a small `meta.json` snapshot under
//! `STATE_ROOT/runs/<task>/<session>/`. The journal is the source of truth; the
//! metadata file is a convenience snapshot. Dirs are `0700`, files `0600`.
//!
//! Every public function is defensive: IO/JSON failures degrade to a safe
//! default instead of breaking a run.

use std::collections::{HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value};

/// `run_events.MAX_META_RUNS`: newest entries kept in `meta.json`.
pub const MAX_META_RUNS: usize = 50;
/// `run_events.STALE_GRACE_SECONDS`: grace on top of the run timeout.
pub const STALE_GRACE_SECONDS: f64 = 300.0;
/// Fallback run timeout when the caller has no config (`run_events._run_timeout`).
pub const DEFAULT_RUN_TIMEOUT: f64 = 3600.0;

const SAFE_SLUG_LEN: usize = 120;
const LAST_SEQ_WINDOW: u64 = 64 * 1024;

/// Process-global sequence cursor, keyed by journal path (Python `_SEQ_CACHE`).
fn seq_cache() -> &'static Mutex<HashMap<PathBuf, i64>> {
    static CACHE: OnceLock<Mutex<HashMap<PathBuf, i64>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

/// The journal for one state root plus the configured run timeout.
#[derive(Clone, Debug)]
pub struct Journal {
    state_root: PathBuf,
    run_timeout: f64,
}

/// Optional identity fields for [`Journal::start_run`] (`run_events.start_run`).
#[derive(Clone, Copy, Debug, Default)]
pub struct RunStart<'a> {
    pub task_id: &'a str,
    pub agent: &'a str,
    pub session_id: Option<&'a str>,
    pub model: Option<&'a str>,
    pub cwd: Option<&'a str>,
    pub label: Option<&'a str>,
    pub kind: Option<&'a str>,
    pub trigger: Option<&'a str>,
    pub comment_id: Option<&'a str>,
}

impl Journal {
    pub fn new(state_root: impl Into<PathBuf>, run_timeout: f64) -> Self {
        Self {
            state_root: state_root.into(),
            run_timeout,
        }
    }

    pub fn state_root(&self) -> &Path {
        &self.state_root
    }

    pub fn run_timeout(&self) -> f64 {
        self.run_timeout
    }

    pub fn runs_root(&self) -> PathBuf {
        self.state_root.join("runs")
    }

    /// Start a journal entry and return its opaque `run_id` (`run_events.start_run`).
    pub fn start_run(&self, spec: &RunStart<'_>) -> String {
        let safe_task = slug(spec.task_id, "task");
        let safe_session = match spec.session_id {
            Some(session) if !session.is_empty() => slug(session, "session"),
            _ => slug(&format!("task-{}", spec.task_id), "session"),
        };
        let stamp = utc_stamp(now_ts());
        let run_id = format!("{safe_task}/{safe_session}/{stamp}-{}", random_hex8());
        if let Err(err) = self.write_start(&run_id, &safe_task, &safe_session, spec) {
            tracing::warn!(%err, task = spec.task_id, "run journal: start_run failed");
        }
        run_id
    }

    fn write_start(
        &self,
        run_id: &str,
        safe_task: &str,
        safe_session: &str,
        spec: &RunStart<'_>,
    ) -> io::Result<()> {
        let directory = self.runs_root().join(safe_task).join(safe_session);
        ensure_dir(&directory)?;
        let events = directory.join("events.jsonl");
        open_private(&events)?;
        let now = now_ts();
        let mut record = Map::new();
        record.insert("seq".into(), Value::from(self.next_seq(&events)));
        record.insert("ts".into(), Value::from(now));
        record.insert("run_id".into(), Value::from(run_id));
        record.insert("type".into(), Value::from("run.started"));
        record.insert("task_id".into(), Value::from(spec.task_id));
        record.insert(
            "session_id".into(),
            Value::from(spec.session_id.unwrap_or("")),
        );
        record.insert("agent".into(), Value::from(spec.agent));
        record.insert("model".into(), opt_str(spec.model));
        record.insert("cwd".into(), opt_str(spec.cwd));
        record.insert("label".into(), opt_str(spec.label));
        record.insert("kind".into(), opt_str(spec.kind));
        record.insert("trigger".into(), opt_str(spec.trigger));
        record.insert("comment_id".into(), opt_str(spec.comment_id));
        append_line(&events, &Value::Object(record))?;

        let mut entry = Map::new();
        entry.insert("run_id".into(), Value::from(run_id));
        entry.insert("task_id".into(), Value::from(spec.task_id));
        entry.insert(
            "session_id".into(),
            Value::from(spec.session_id.unwrap_or("")),
        );
        entry.insert("agent".into(), Value::from(spec.agent));
        entry.insert("model".into(), opt_str(spec.model));
        entry.insert("status".into(), Value::from("running"));
        entry.insert("started_at".into(), opt_str(iso_ts(Some(now)).as_deref()));
        entry.insert("started_ts".into(), Value::from(now));
        entry.insert("ended_at".into(), Value::Null);
        entry.insert("ended_ts".into(), Value::Null);
        entry.insert("cwd".into(), opt_str(spec.cwd));
        entry.insert("git_footer".into(), Value::Null);
        entry.insert("label".into(), opt_str(spec.label));
        entry.insert("kind".into(), opt_str(spec.kind));
        entry.insert("trigger".into(), opt_str(spec.trigger));
        entry.insert("comment_id".into(), opt_str(spec.comment_id));
        entry.insert("summary".into(), Value::Null);
        self.update_meta_start(run_id, entry)
    }

    /// Append one event; envelope keys always win (`run_events.append`).
    pub fn append(&self, run_id: &str, kind: &str, fields: Value) -> bool {
        match self.try_append(run_id, kind, fields) {
            Ok(()) => true,
            Err(err) => {
                tracing::warn!(%err, run_id, "run journal: append failed");
                false
            }
        }
    }

    fn try_append(&self, run_id: &str, kind: &str, fields: Value) -> io::Result<()> {
        let Some(events) = self.events_path(run_id) else {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "bad run id"));
        };
        if !events.parent().is_some_and(Path::is_dir) {
            return Err(io::Error::new(io::ErrorKind::NotFound, "no run dir"));
        }
        ensure_dir(events.parent().unwrap_or(Path::new(".")))?;
        open_private(&events)?;
        let mut record = Map::new();
        record.insert("seq".into(), Value::from(self.next_seq(&events)));
        record.insert("ts".into(), Value::from(now_ts()));
        record.insert("run_id".into(), Value::from(run_id));
        record.insert(
            "type".into(),
            Value::from(if kind.is_empty() { "event" } else { kind }),
        );
        if let Value::Object(extra) = fields {
            for (key, value) in extra {
                record.entry(key).or_insert(value);
            }
        }
        append_line(&events, &Value::Object(record))
    }

    /// Record the terminal status for a run (`run_events.finish_run`).
    pub fn finish_run(
        &self,
        run_id: &str,
        status: &str,
        model: Option<&str>,
        git_footer: Option<&str>,
        summary: Option<&str>,
    ) -> bool {
        let status = if status.is_empty() { "unknown" } else { status };
        let mut fields = Map::new();
        fields.insert("status".into(), Value::from(status));
        fields.insert("model".into(), opt_str(model));
        fields.insert("git_footer".into(), opt_str(git_footer));
        fields.insert("summary".into(), opt_str(summary));
        fields.insert("ended_at".into(), Value::from(now_ts()));
        let _ = self.append(run_id, "run.finished", Value::Object(fields));
        match self.update_meta_finish(run_id, status, model, git_footer, summary) {
            Ok(()) => true,
            Err(err) => {
                tracing::warn!(%err, run_id, "run journal: finish_run failed");
                false
            }
        }
    }

    /// Journal events with `seq > after`, ordered by sequence (`read_events`).
    pub fn read_events(&self, run_id: &str, after: i64) -> Vec<Value> {
        let Some(events) = self.events_path(run_id) else {
            return Vec::new();
        };
        let mut out = Vec::new();
        for event in read_json_lines(&events) {
            let Some(object) = event.as_object() else {
                continue;
            };
            if value_str(object.get("run_id")) != run_id {
                continue;
            }
            let Some(seq) = value_int(object.get("seq")) else {
                continue;
            };
            if seq > after {
                out.push(event);
            }
        }
        out.sort_by_key(|event| {
            event
                .as_object()
                .and_then(|object| value_int(object.get("seq")))
                .unwrap_or(0)
        });
        out
    }

    /// Run summaries for a card, newest first, with `index`/`total` (`list_runs`).
    pub fn list_runs(&self, task_id: &str) -> Vec<Value> {
        let root = self.runs_root().join(slug(task_id, "task"));
        if !root.is_dir() {
            return Vec::new();
        }
        let mut summaries: Vec<Value> = Vec::new();
        for session in dirs_in(&root) {
            let events = read_json_lines(&session.join("events.jsonl"));
            summaries.extend(self.summaries_from_events(&events));
        }
        summaries.sort_by(|a, b| {
            let key = |value: &Value| {
                value
                    .as_object()
                    .and_then(|object| object.get("started_ts"))
                    .and_then(value_f64)
                    .unwrap_or(0.0)
            };
            key(b)
                .partial_cmp(&key(a))
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        let total = summaries.len();
        for (position, item) in summaries.iter_mut().enumerate() {
            if let Some(object) = item.as_object_mut() {
                object.insert("index".into(), Value::from(total - position));
                object.insert("total".into(), Value::from(total));
            }
        }
        summaries
    }

    fn summaries_from_events(&self, events: &[Value]) -> Vec<Value> {
        let mut runs: Vec<(String, Map<String, Value>)> = Vec::new();
        for event in events {
            let Some(object) = event.as_object() else {
                continue;
            };
            let rid = value_str(object.get("run_id"));
            if rid.is_empty() {
                continue;
            }
            let kind = value_str(object.get("type"));
            let index = match runs.iter().position(|(id, _)| *id == rid) {
                Some(index) => {
                    if kind == "run.started" {
                        runs[index].1 = started_summary(object);
                    }
                    index
                }
                None => {
                    let fresh = if kind == "run.started" {
                        started_summary(object)
                    } else {
                        unknown_summary(&rid)
                    };
                    runs.push((rid.clone(), fresh));
                    runs.len() - 1
                }
            };
            let summary = &mut runs[index].1;
            let count = summary
                .get("event_count")
                .and_then(|value| value_int(Some(value)))
                .unwrap_or(0);
            summary.insert("event_count".into(), Value::from(count + 1));
            if kind == "run.interrupt" {
                summary.insert("interrupted".into(), Value::Bool(true));
                let reason = value_str(object.get("reason")).trim().to_string();
                if !reason.is_empty() {
                    summary.insert("interrupt_reason".into(), Value::from(reason));
                }
            }
            if kind == "run.finished" {
                let status = value_str(object.get("status"));
                summary.insert(
                    "status".into(),
                    Value::from(if status.is_empty() {
                        "unknown".to_string()
                    } else {
                        status
                    }),
                );
                if let Some(model) = object
                    .get("model")
                    .filter(|value| value_truthy(Some(*value)))
                {
                    summary.insert("model".into(), model.clone());
                }
                if let Some(footer) = object
                    .get("git_footer")
                    .filter(|value| value_truthy(Some(*value)))
                {
                    summary.insert("git_footer".into(), footer.clone());
                }
                if let Some(Value::Null) = object.get("summary") {
                } else if let Some(value) = object.get("summary") {
                    summary.insert("summary".into(), value.clone());
                }
                let ended = object
                    .get("ended_at")
                    .filter(|value| value_truthy(Some(*value)))
                    .or_else(|| object.get("ts"))
                    .cloned()
                    .unwrap_or(Value::Null);
                summary.insert("ended_at".into(), opt_str(iso_value(&ended).as_deref()));
                summary.insert("ended_ts".into(), ended);
            }
        }
        let now = now_ts();
        runs.into_iter()
            .map(|(_, mut summary)| {
                let ended = summary.get("ended_ts").is_some_and(|v| !v.is_null())
                    || summary.get("ended_at").is_some_and(|v| !v.is_null());
                let stalled = !ended
                    && summary
                        .get("started_ts")
                        .and_then(value_f64)
                        .is_some_and(|started| {
                            started < now - (self.run_timeout + STALE_GRACE_SECONDS)
                        });
                summary.insert("stalled".into(), Value::Bool(stalled));
                Value::Object(summary)
            })
            .collect()
    }

    /// Runs with a `run.started` and no `run.finished` (`unfinished_runs`).
    pub fn unfinished_runs(&self) -> Vec<Value> {
        self.unfinished_runs_at(&self.runs_root())
    }

    pub fn unfinished_runs_at(&self, root: &Path) -> Vec<Value> {
        if !root.is_dir() {
            return Vec::new();
        }
        let mut found = Vec::new();
        for task_dir in dirs_in(root) {
            let hint = task_dir
                .file_name()
                .map(|name| name.to_string_lossy().to_string())
                .unwrap_or_default();
            for session_dir in dirs_in(&task_dir) {
                found.extend(self.session_unfinished(&session_dir, &hint));
            }
        }
        found
    }

    fn session_unfinished(&self, session_dir: &Path, task_hint: &str) -> Vec<Value> {
        if let Some((unfinished, run_count)) = meta_unfinished(session_dir, task_hint) {
            let stale = match (
                fs::metadata(session_dir.join("events.jsonl")).and_then(|m| m.modified()),
                fs::metadata(session_dir.join("meta.json")).and_then(|m| m.modified()),
            ) {
                (Ok(events), Ok(meta)) => events > meta,
                _ => false,
            };
            if !stale && run_count < MAX_META_RUNS {
                return unfinished;
            }
        }
        events_unfinished(session_dir, task_hint)
    }

    /// Close orphaned runs left by a previous process (`finish_orphan_runs`).
    pub fn finish_orphan_runs(
        &self,
        active_cards: &HashSet<String>,
        status: &str,
        summary: Option<&str>,
    ) -> usize {
        let mut closed = 0;
        for run in self.unfinished_runs() {
            let Some(object) = run.as_object() else {
                continue;
            };
            let run_id = value_str(object.get("run_id")).trim().to_string();
            if run_id.is_empty() {
                continue;
            }
            if active_cards.contains(&value_str(object.get("task_id"))) {
                continue;
            }
            if self.read_events(&run_id, 0).iter().any(|event| {
                event
                    .as_object()
                    .is_some_and(|object| value_str(object.get("type")) == "run.finished")
            }) {
                continue;
            }
            if let Some(events) = self.events_path(&run_id) {
                seq_cache().lock().unwrap().remove(&events);
            }
            if self.finish_run(&run_id, status, None, None, summary) {
                closed += 1;
            }
        }
        closed
    }

    /// Recursively remove a card's journal tree (`delete_card_journal`).
    pub fn delete_card_journal(&self, task_id: &str) -> bool {
        let raw = task_id.trim();
        if raw.is_empty() {
            return false;
        }
        let target = self.runs_root().join(slug(raw, "task"));
        let Ok(metadata) = fs::symlink_metadata(&target) else {
            return false;
        };
        if metadata.file_type().is_symlink() || !metadata.is_dir() {
            return false;
        }
        match fs::remove_dir_all(&target) {
            Ok(()) => true,
            Err(err) => {
                tracing::warn!(%err, task = task_id, "run journal: delete failed");
                false
            }
        }
    }

    /// True when any run for the card was an `implement` turn (`has_approved_plan`).
    pub fn has_approved_plan(&self, task_id: &str) -> bool {
        self.list_runs(task_id).iter().any(|run| {
            run.as_object()
                .is_some_and(|object| value_str(object.get("kind")) == "implement")
        })
    }

    fn run_dir(&self, run_id: &str) -> Option<PathBuf> {
        let mut parts = run_id.split('/');
        let task = parts.next().filter(|part| !part.is_empty())?;
        let session = parts.next().filter(|part| !part.is_empty())?;
        Some(self.runs_root().join(task).join(session))
    }

    fn events_path(&self, run_id: &str) -> Option<PathBuf> {
        self.run_dir(run_id).map(|dir| dir.join("events.jsonl"))
    }

    fn next_seq(&self, path: &Path) -> i64 {
        let mut cache = seq_cache().lock().unwrap();
        let sequence = cache.get(path).copied().unwrap_or(0).max(last_seq(path)) + 1;
        cache.insert(path.to_path_buf(), sequence);
        sequence
    }

    fn update_meta_start(&self, run_id: &str, entry: Map<String, Value>) -> io::Result<()> {
        let Some(directory) = self.run_dir(run_id) else {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "bad run id"));
        };
        let path = directory.join("meta.json");
        let now = now_ts();
        let meta = read_json_object(&path).unwrap_or_default();
        let mut runs: Vec<Value> = match meta.get("runs") {
            Some(Value::Array(items)) => items.clone(),
            _ => Vec::new(),
        };
        let run_id_value = Value::from(run_id);
        runs.retain(|item| {
            item.as_object()
                .is_some_and(|object| object.get("run_id") != Some(&run_id_value))
        });
        runs.insert(0, Value::Object(entry.clone()));
        self.write_meta(&path, run_id, &meta, &entry, runs, now)
    }

    fn update_meta_finish(
        &self,
        run_id: &str,
        status: &str,
        model: Option<&str>,
        git_footer: Option<&str>,
        summary: Option<&str>,
    ) -> io::Result<()> {
        let Some(directory) = self.run_dir(run_id) else {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "bad run id"));
        };
        let path = directory.join("meta.json");
        let now = now_ts();
        let meta = read_json_object(&path).unwrap_or_default();
        let mut runs: Vec<Value> = match meta.get("runs") {
            Some(Value::Array(items)) => items.clone(),
            _ => Vec::new(),
        };
        let parts: Vec<&str> = run_id.split('/').collect();
        let found = runs.iter().position(|item| {
            item.as_object()
                .is_some_and(|object| value_str(object.get("run_id")) == run_id)
        });
        let index = match found {
            Some(index) => index,
            None => {
                let mut fresh = Map::new();
                fresh.insert("run_id".into(), Value::from(run_id));
                fresh.insert(
                    "task_id".into(),
                    Value::from(parts.first().copied().unwrap_or("")),
                );
                fresh.insert(
                    "session_id".into(),
                    Value::from(parts.get(1).copied().unwrap_or("")),
                );
                runs.insert(0, Value::Object(fresh));
                0
            }
        };
        if let Some(object) = runs[index].as_object_mut() {
            object.insert("status".into(), Value::from(status));
            if let Some(model) = model {
                object.insert("model".into(), Value::from(model));
            }
            if let Some(footer) = git_footer {
                object.insert("git_footer".into(), Value::from(footer));
            }
            if let Some(summary) = summary {
                object.insert("summary".into(), Value::from(summary));
            }
            object.insert("ended_at".into(), opt_str(iso_ts(Some(now)).as_deref()));
            object.insert("ended_ts".into(), Value::from(now));
        }
        let entry = Map::new();
        self.write_meta(&path, run_id, &meta, &entry, runs, now)
    }

    fn write_meta(
        &self,
        path: &Path,
        run_id: &str,
        meta: &Map<String, Value>,
        run_entry: &Map<String, Value>,
        runs: Vec<Value>,
        now: f64,
    ) -> io::Result<()> {
        let run_parts: Vec<&str> = run_id.split('/').collect();
        let fallback_task = run_parts.first().copied().unwrap_or("");
        let fallback_session = run_parts.get(1).copied().unwrap_or("");
        let mut payload = Map::new();
        payload.insert(
            "task_id".into(),
            meta.get("task_id")
                .filter(|value| value_truthy(Some(*value)))
                .cloned()
                .or_else(|| run_entry.get("task_id").cloned())
                .unwrap_or_else(|| Value::from(fallback_task)),
        );
        payload.insert(
            "session_id".into(),
            meta.get("session_id")
                .filter(|value| value_truthy(Some(*value)))
                .cloned()
                .or_else(|| run_entry.get("session_id").cloned())
                .unwrap_or_else(|| Value::from(fallback_session)),
        );
        payload.insert(
            "created_at".into(),
            meta.get("created_at")
                .filter(|value| value_truthy(Some(*value)))
                .cloned()
                .unwrap_or(Value::from(now)),
        );
        payload.insert("updated_at".into(), Value::from(now));
        payload.insert(
            "runs".into(),
            Value::Array(runs.into_iter().take(MAX_META_RUNS).collect()),
        );
        let mut value = Value::Object(payload);
        sort_json_keys(&mut value);
        write_json_atomic(path, &value)
    }
}

/// `run_events.clean_run_label`: short, single-line, human-readable label.
pub fn clean_run_label(text: &str, limit: usize) -> String {
    if limit == 0 {
        return String::new();
    }
    let line = match text.lines().find(|line| !line.trim().is_empty()) {
        Some(line) => line.trim().to_string(),
        None => return String::new(),
    };
    let line = replace_markdown(&line, true);
    let line = replace_markdown(&line, false);
    let line = strip_html_tags(&line);
    let line = strip_heading(&line);
    let line: String = line
        .chars()
        .filter(|ch| !matches!(ch, '`' | '*' | '_' | '~'))
        .collect();
    let line = collapse_whitespace(&line);
    let line = line.trim_matches(SURROUNDING_QUOTES).trim();
    if line.is_empty() {
        return String::new();
    }
    let mut line = line.to_string();
    if line.chars().count() > limit {
        let head: String = line.chars().take(limit - 1).collect();
        line = format!("{}…", head.trim_end());
    }
    line.chars().take(limit).collect()
}

const SURROUNDING_QUOTES: &[char] = &['"', '\'', '“', '”', '‘', '’'];

fn replace_markdown(text: &str, image: bool) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::new();
    let mut index = 0;
    while index < chars.len() {
        let open = if image {
            if chars[index] == '!' && chars.get(index + 1) == Some(&'[') {
                index + 1
            } else {
                out.push(chars[index]);
                index += 1;
                continue;
            }
        } else if chars[index] == '[' {
            index
        } else {
            out.push(chars[index]);
            index += 1;
            continue;
        };
        let close = chars
            .iter()
            .enumerate()
            .skip(open + 1)
            .find(|(_, ch)| **ch == ']')
            .map(|(position, _)| position);
        let Some(close) = close else {
            out.push(chars[index]);
            index += 1;
            continue;
        };
        if chars.get(close + 1) != Some(&'(') {
            out.push(chars[index]);
            index += 1;
            continue;
        }
        let paren = chars
            .iter()
            .enumerate()
            .skip(close + 2)
            .find(|(_, ch)| **ch == ')')
            .map(|(position, _)| position);
        let Some(paren) = paren else {
            out.push(chars[index]);
            index += 1;
            continue;
        };
        out.extend(&chars[open + 1..close]);
        index = paren + 1;
    }
    out
}

fn strip_html_tags(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::new();
    let mut index = 0;
    while index < chars.len() {
        if chars[index] == '<'
            && let Some(close) = chars.iter().skip(index + 1).position(|ch| *ch == '>')
        {
            index += close + 2;
            continue;
        }
        out.push(chars[index]);
        index += 1;
    }
    out
}

fn strip_heading(text: &str) -> String {
    let spaces = text.chars().take_while(|ch| *ch == ' ').count();
    if spaces > 3 {
        return text.to_string();
    }
    let rest: String = text.chars().skip(spaces).collect();
    let hashes = rest.chars().take_while(|ch| *ch == '#').count();
    if hashes == 0 || hashes > 6 {
        return text.to_string();
    }
    rest.chars()
        .skip(hashes)
        .skip_while(|ch| ch.is_whitespace())
        .collect()
}

fn collapse_whitespace(text: &str) -> String {
    let mut out = String::new();
    let mut in_space = false;
    for ch in text.chars() {
        if ch.is_whitespace() {
            if !in_space {
                out.push(' ');
                in_space = true;
            }
        } else {
            out.push(ch);
            in_space = false;
        }
    }
    out.trim().to_string()
}

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

fn now_ts() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs_f64())
        .unwrap_or(0.0)
}

fn opt_str(value: Option<&str>) -> Value {
    value.map(Value::from).unwrap_or(Value::Null)
}

fn slug(value: &str, default: &str) -> String {
    let raw = value.trim();
    let mut cleaned = String::new();
    let mut in_unsafe = false;
    for ch in raw.chars() {
        if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
            cleaned.push(ch);
            in_unsafe = false;
        } else if !in_unsafe {
            cleaned.push('_');
            in_unsafe = true;
        }
    }
    let truncated: String = cleaned.chars().take(SAFE_SLUG_LEN).collect();
    let trimmed = truncated.trim_matches(|ch| ch == '.' || ch == '_');
    if trimmed.is_empty() {
        default.to_string()
    } else {
        trimmed.to_string()
    }
}

fn ensure_dir(path: &Path) -> io::Result<()> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(path)?;
    let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o700));
    Ok(())
}

fn open_private(path: &Path) -> io::Result<File> {
    let file = OpenOptions::new()
        .create(true)
        .append(true)
        .mode(0o600)
        .open(path)?;
    let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
    Ok(file)
}

fn append_line(path: &Path, value: &Value) -> io::Result<()> {
    let mut file = open_private(path)?;
    let mut line = to_python_json(value)?;
    line.push('\n');
    file.write_all(line.as_bytes())?;
    file.flush()
}

/// `json.dumps` default separators are `", "` and `": "`; serde_json is compact.
fn to_python_json(value: &Value) -> io::Result<String> {
    let compact = serde_json::to_string(value)
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    Ok(python_separators(&compact))
}

fn python_separators(compact: &str) -> String {
    let mut out = String::with_capacity(compact.len() + compact.len() / 4 + 2);
    let mut in_string = false;
    let mut escaped = false;
    for ch in compact.chars() {
        out.push(ch);
        if in_string {
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_string = false;
            }
        } else if ch == '"' {
            in_string = true;
        } else if ch == ',' || ch == ':' {
            out.push(' ');
        }
    }
    out
}

fn read_json_lines(path: &Path) -> Vec<Value> {
    let Ok(bytes) = fs::read(path) else {
        return Vec::new();
    };
    String::from_utf8_lossy(&bytes)
        .lines()
        .filter(|line| !line.trim().is_empty())
        .filter_map(|line| serde_json::from_str(line).ok())
        .collect()
}

fn read_json_object(path: &Path) -> Option<Map<String, Value>> {
    let text = fs::read_to_string(path).ok()?;
    match serde_json::from_str::<Value>(&text).ok()? {
        Value::Object(map) => Some(map),
        _ => None,
    }
}

fn write_json_atomic(path: &Path, payload: &Value) -> io::Result<()> {
    let name = path
        .file_name()
        .map(|name| name.to_string_lossy().to_string())
        .unwrap_or_else(|| "meta.json".to_string());
    let tmp = path.with_file_name(format!(".{}.{}.tmp", name, random_hex8()));
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)?;
    let body = to_python_json(payload)?;
    file.write_all(body.as_bytes())?;
    file.write_all(b"\n")?;
    file.flush()?;
    drop(file);
    if let Err(err) = fs::rename(&tmp, path) {
        let _ = fs::remove_file(&tmp);
        return Err(err);
    }
    let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
    Ok(())
}

fn last_seq(path: &Path) -> i64 {
    let Ok(mut file) = File::open(path) else {
        return 0;
    };
    let Ok(size) = file.metadata().map(|meta| meta.len()) else {
        return 0;
    };
    if size == 0 {
        return 0;
    }
    let start = size.saturating_sub(LAST_SEQ_WINDOW);
    if file.seek(SeekFrom::Start(start)).is_err() {
        return 0;
    }
    let mut data = Vec::new();
    if file.read_to_end(&mut data).is_err() {
        return 0;
    }
    let text = String::from_utf8_lossy(&data);
    for raw in text.lines().rev() {
        if raw.trim().is_empty() {
            continue;
        }
        let Ok(Value::Object(object)) = serde_json::from_str::<Value>(raw) else {
            continue;
        };
        return value_int(object.get("seq")).unwrap_or(0);
    }
    0
}

fn dirs_in(path: &Path) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(path) else {
        return Vec::new();
    };
    let mut dirs: Vec<PathBuf> = entries
        .flatten()
        .map(|entry| entry.path())
        .filter(|path| path.is_dir())
        .collect();
    dirs.sort();
    dirs
}

fn started_summary(event: &Map<String, Value>) -> Map<String, Value> {
    let mut summary = Map::new();
    summary.insert("run_id".into(), field(event, "run_id"));
    for key in ["task_id", "session_id", "agent", "model"] {
        summary.insert(key.into(), field(event, key));
    }
    summary.insert("status".into(), Value::from("running"));
    summary.insert("started_at".into(), opt_str(iso_event(event).as_deref()));
    summary.insert("started_ts".into(), field(event, "ts"));
    summary.insert("ended_at".into(), Value::Null);
    summary.insert("ended_ts".into(), Value::Null);
    summary.insert("cwd".into(), field(event, "cwd"));
    summary.insert("git_footer".into(), Value::Null);
    for key in ["label", "kind", "trigger", "comment_id"] {
        summary.insert(key.into(), field(event, key));
    }
    summary.insert("summary".into(), Value::Null);
    summary.insert("interrupted".into(), Value::Bool(false));
    summary.insert("interrupt_reason".into(), Value::Null);
    summary.insert("stalled".into(), Value::Bool(false));
    summary.insert("event_count".into(), Value::from(0));
    summary
}

fn unknown_summary(run_id: &str) -> Map<String, Value> {
    let parts: Vec<&str> = run_id.split('/').collect();
    let mut summary = Map::new();
    summary.insert("run_id".into(), Value::from(run_id));
    summary.insert(
        "task_id".into(),
        Value::from(parts.first().copied().unwrap_or("")),
    );
    summary.insert(
        "session_id".into(),
        parts
            .get(1)
            .map(|part| Value::from(*part))
            .unwrap_or(Value::Null),
    );
    summary.insert("agent".into(), Value::Null);
    summary.insert("model".into(), Value::Null);
    summary.insert("status".into(), Value::from("unknown"));
    summary.insert("started_at".into(), Value::Null);
    summary.insert("started_ts".into(), Value::Null);
    summary.insert("ended_at".into(), Value::Null);
    summary.insert("ended_ts".into(), Value::Null);
    summary.insert("cwd".into(), Value::Null);
    summary.insert("git_footer".into(), Value::Null);
    summary.insert("label".into(), Value::Null);
    summary.insert("kind".into(), Value::Null);
    summary.insert("trigger".into(), Value::Null);
    summary.insert("comment_id".into(), Value::Null);
    summary.insert("summary".into(), Value::Null);
    summary.insert("interrupted".into(), Value::Bool(false));
    summary.insert("interrupt_reason".into(), Value::Null);
    summary.insert("stalled".into(), Value::Bool(false));
    summary.insert("event_count".into(), Value::from(0));
    summary
}

fn field(event: &Map<String, Value>, key: &str) -> Value {
    event.get(key).cloned().unwrap_or(Value::Null)
}

fn iso_event(event: &Map<String, Value>) -> Option<String> {
    match event.get("ts") {
        Some(Value::Null) | None | Some(Value::Bool(_)) => None,
        Some(other) => iso_ts(value_f64(other)),
    }
}

fn meta_unfinished(session_dir: &Path, task_hint: &str) -> Option<(Vec<Value>, usize)> {
    let meta = read_json_object(&session_dir.join("meta.json"))?;
    let Value::Array(items) = meta.get("runs")? else {
        return None;
    };
    let runs: Vec<&Map<String, Value>> = items.iter().filter_map(Value::as_object).collect();
    let unfinished = runs
        .iter()
        .filter_map(|entry| unfinished_entry(entry, task_hint))
        .collect();
    Some((unfinished, items.len()))
}

fn unfinished_entry(entry: &Map<String, Value>, task_hint: &str) -> Option<Value> {
    let run_id = value_str(entry.get("run_id")).trim().to_string();
    if run_id.is_empty() {
        return None;
    }
    if !entry.get("ended_ts").is_none_or(Value::is_null)
        || !entry.get("ended_at").is_none_or(Value::is_null)
    {
        return None;
    }
    let status = value_str(entry.get("status")).trim().to_lowercase();
    if !matches!(status.as_str(), "" | "running" | "active") {
        return None;
    }
    let mut record = Map::new();
    record.insert("run_id".into(), Value::from(run_id));
    let task_id = value_str(entry.get("task_id"));
    record.insert(
        "task_id".into(),
        Value::from(if task_id.is_empty() {
            task_hint.to_string()
        } else {
            task_id
        }),
    );
    record.insert(
        "session_id".into(),
        entry.get("session_id").cloned().unwrap_or(Value::Null),
    );
    record.insert(
        "kind".into(),
        entry.get("kind").cloned().unwrap_or(Value::Null),
    );
    record.insert(
        "started_ts".into(),
        entry.get("started_ts").cloned().unwrap_or(Value::Null),
    );
    record.insert("status".into(), Value::from("running"));
    Some(Value::Object(record))
}

fn events_unfinished(session_dir: &Path, task_hint: &str) -> Vec<Value> {
    let events = session_dir.join("events.jsonl");
    if !events.is_file() {
        return Vec::new();
    }
    let mut started: Vec<(String, Map<String, Value>)> = Vec::new();
    let mut finished: HashSet<String> = HashSet::new();
    for event in read_json_lines(&events) {
        let Some(object) = event.as_object() else {
            continue;
        };
        let run_id = value_str(object.get("run_id")).trim().to_string();
        if run_id.is_empty() {
            continue;
        }
        match value_str(object.get("type")).as_str() {
            "run.started" => match started.iter_mut().find(|(id, _)| *id == run_id) {
                Some(slot) => slot.1 = object.clone(),
                None => started.push((run_id, object.clone())),
            },
            "run.finished" => {
                finished.insert(run_id);
            }
            _ => {}
        }
    }
    started
        .into_iter()
        .filter(|(run_id, _)| !finished.contains(run_id))
        .map(|(run_id, event)| {
            let mut record = Map::new();
            record.insert("run_id".into(), Value::from(run_id));
            let task_id = value_str(event.get("task_id"));
            record.insert(
                "task_id".into(),
                Value::from(if task_id.is_empty() {
                    task_hint.to_string()
                } else {
                    task_id
                }),
            );
            record.insert(
                "session_id".into(),
                event.get("session_id").cloned().unwrap_or(Value::Null),
            );
            record.insert(
                "kind".into(),
                event.get("kind").cloned().unwrap_or(Value::Null),
            );
            record.insert(
                "started_ts".into(),
                event.get("ts").cloned().unwrap_or(Value::Null),
            );
            record.insert("status".into(), Value::from("running"));
            Value::Object(record)
        })
        .collect()
}

fn value_str(value: Option<&Value>) -> String {
    match value {
        None | Some(Value::Null) => String::new(),
        Some(Value::Bool(flag)) => {
            if *flag {
                "True".to_string()
            } else {
                "False".to_string()
            }
        }
        Some(Value::String(text)) => text.clone(),
        Some(Value::Number(number)) => number.to_string(),
        Some(other) => other.to_string(),
    }
}

fn value_truthy(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) => false,
        Some(Value::Bool(flag)) => *flag,
        Some(Value::Number(number)) => number.as_f64().is_some_and(|n| n != 0.0),
        Some(Value::String(text)) => !text.is_empty(),
        Some(Value::Array(items)) => !items.is_empty(),
        Some(Value::Object(map)) => !map.is_empty(),
    }
}

fn value_int(value: Option<&Value>) -> Option<i64> {
    match value {
        Some(Value::Bool(flag)) => Some(i64::from(*flag)),
        Some(Value::Number(number)) => number
            .as_i64()
            .or_else(|| number.as_f64().map(|n| n as i64)),
        Some(Value::String(text)) => text.trim().parse().ok(),
        _ => None,
    }
}

fn value_f64(value: &Value) -> Option<f64> {
    match value {
        Value::Bool(_) => None,
        Value::Number(number) => number.as_f64(),
        Value::String(text) => text.trim().parse().ok(),
        _ => None,
    }
}

fn iso_value(value: &Value) -> Option<String> {
    match value {
        Value::Null => None,
        Value::Bool(_) => None,
        other => iso_ts(value_f64(other)),
    }
}

fn iso_ts(ts: Option<f64>) -> Option<String> {
    let ts = ts?;
    if ts == 0.0 || !ts.is_finite() {
        return None;
    }
    let total_ms = (ts * 1000.0).floor() as i64;
    let seconds = total_ms.div_euclid(1000);
    let millis = total_ms.rem_euclid(1000);
    let days = seconds.div_euclid(86_400);
    let seconds_of_day = seconds.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    Some(format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{millis:03}Z",
        seconds_of_day / 3600,
        (seconds_of_day % 3600) / 60,
        seconds_of_day % 60,
    ))
}

fn utc_stamp(ts: f64) -> String {
    let seconds = ts.floor() as i64;
    let days = seconds.div_euclid(86_400);
    let seconds_of_day = seconds.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    format!(
        "{year:04}{month:02}{day:02}T{:02}{:02}{:02}Z",
        seconds_of_day / 3600,
        (seconds_of_day % 3600) / 60,
        seconds_of_day % 60,
    )
}

/// Howard Hinnant's days-to-civil conversion, for UTC timestamps without chrono.
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    if month <= 2 {
        year += 1;
    }
    (year, month as u32, day as u32)
}

fn random_hex8() -> String {
    let mut bytes = [0u8; 4];
    if let Ok(mut file) = File::open("/dev/urandom")
        && file.read_exact(&mut bytes).is_ok()
    {
        return format!(
            "{:02x}{:02x}{:02x}{:02x}",
            bytes[0], bytes[1], bytes[2], bytes[3]
        );
    }
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.subsec_nanos())
        .unwrap_or(0);
    format!("{:08x}", nanos ^ (std::process::id() & 0xffff))
}

fn sort_json_keys(value: &mut Value) {
    match value {
        Value::Object(map) => {
            for nested in map.values_mut() {
                sort_json_keys(nested);
            }
            map.sort_keys();
        }
        Value::Array(items) => {
            for nested in items.iter_mut() {
                sort_json_keys(nested);
            }
        }
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::MetadataExt;

    fn journal(root: &Path) -> Journal {
        Journal::new(root, 3600.0)
    }

    fn read_meta(root: &Path, task: &str, session: &str) -> Value {
        let path = root.join("runs").join(task).join(session).join("meta.json");
        serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap()
    }

    #[test]
    fn append_read_cursor_and_finish_round_trip() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let run_id = journal.start_run(&RunStart {
            task_id: "card-1",
            agent: "opencode",
            session_id: Some("ses_abc"),
            model: Some("m"),
            cwd: Some("/tmp/w"),
            ..RunStart::default()
        });
        assert!(run_id.starts_with("card-1/ses_abc/"));

        assert!(journal.append(&run_id, "step", serde_json::json!({"text": "hello"})));
        assert!(journal.append(&run_id, "step", serde_json::json!({"text": "world"})));
        let events = journal.read_events(&run_id, 0);
        let types: Vec<String> = events
            .iter()
            .map(|event| value_str(event.as_object().unwrap().get("type")))
            .collect();
        assert_eq!(types, ["run.started", "step", "step"]);
        let seqs: Vec<i64> = events
            .iter()
            .map(|event| value_int(event.as_object().unwrap().get("seq")).unwrap())
            .collect();
        assert_eq!(seqs, [1, 2, 3]);

        let after = journal.read_events(&run_id, 1);
        assert_eq!(after.len(), 2);
        assert_eq!(after[0]["text"], "hello");

        assert!(journal.finish_run(&run_id, "DONE", Some("m2"), Some("commit abc"), None));
        let last = journal.read_events(&run_id, 3);
        assert_eq!(last.len(), 1);
        assert_eq!(last[0]["status"], "DONE");
        assert_eq!(last[0]["git_footer"], "commit abc");

        let runs = journal.list_runs("card-1");
        assert_eq!(runs.len(), 1);
        assert_eq!(runs[0]["run_id"], run_id);
        assert_eq!(runs[0]["status"], "DONE");
        assert_eq!(runs[0]["model"], "m2");
        assert_eq!(runs[0]["index"], 1);
        assert_eq!(runs[0]["total"], 1);
    }

    #[test]
    fn identity_fields_round_trip_through_events_and_meta() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let run_id = journal.start_run(&RunStart {
            task_id: "card-id",
            agent: "opencode",
            session_id: Some("ses_id"),
            model: Some("m"),
            cwd: Some("/tmp/w"),
            label: Some("Plan — Improve card"),
            kind: Some("plan"),
            trigger: Some("Please plan this"),
            comment_id: Some("cmt-1"),
        });
        let started = journal.read_events(&run_id, 0).remove(0);
        assert_eq!(started["label"], "Plan — Improve card");
        assert_eq!(started["kind"], "plan");
        assert_eq!(started["trigger"], "Please plan this");
        assert_eq!(started["comment_id"], "cmt-1");

        assert!(journal.finish_run(&run_id, "DONE", None, None, Some("Planned the card.")));
        let runs = journal.list_runs("card-id");
        assert_eq!(runs[0]["summary"], "Planned the card.");
        assert_eq!(runs[0]["interrupted"], false);
        assert!(runs[0]["interrupt_reason"].is_null());

        let meta = read_meta(dir.path(), "card-id", "ses_id");
        let entry = &meta["runs"][0];
        assert_eq!(entry["label"], "Plan — Improve card");
        assert_eq!(entry["kind"], "plan");
        assert_eq!(entry["comment_id"], "cmt-1");
        assert_eq!(entry["summary"], "Planned the card.");
        assert_eq!(meta["task_id"], "card-id");
        assert_eq!(meta["session_id"], "ses_id");
    }

    #[test]
    fn multiple_runs_are_newest_first_with_chronological_index() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let mut ids = Vec::new();
        for session in ["ses_a", "ses_b", "ses_c"] {
            ids.push(journal.start_run(&RunStart {
                task_id: "card-2",
                agent: "claude",
                session_id: Some(session),
                ..RunStart::default()
            }));
            std::thread::sleep(std::time::Duration::from_millis(2));
        }
        let runs = journal.list_runs("card-2");
        assert_eq!(
            runs.iter()
                .map(|run| run["run_id"].clone())
                .collect::<Vec<_>>(),
            vec![
                Value::from(ids[2].clone()),
                Value::from(ids[1].clone()),
                Value::from(ids[0].clone())
            ]
        );
        assert_eq!(
            runs.iter()
                .map(|run| run["index"].clone())
                .collect::<Vec<_>>(),
            vec![Value::from(3), Value::from(2), Value::from(1)]
        );
        assert!(runs.iter().all(|run| run["total"] == 3));
    }

    #[test]
    fn event_envelope_wins_over_colliding_fields() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let run_id = journal.start_run(&RunStart {
            task_id: "card-env",
            agent: "opencode",
            ..RunStart::default()
        });
        journal.append(
            &run_id,
            "step",
            serde_json::json!({"seq": 99, "type": "nope", "run_id": "other"}),
        );
        let event = journal.read_events(&run_id, 1).remove(0);
        assert_eq!(event["seq"], 2);
        assert_eq!(event["type"], "step");
        assert_eq!(event["run_id"], run_id);
    }

    #[test]
    fn event_lines_use_python_json_separators() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let run_id = journal.start_run(&RunStart {
            task_id: "card-fmt",
            agent: "opencode",
            session_id: Some("ses"),
            ..RunStart::default()
        });
        let session = dir.path().join("runs").join("card-fmt").join("ses");
        let raw = fs::read_to_string(session.join("events.jsonl")).unwrap();
        let line = raw.lines().next().unwrap();
        assert!(line.contains("\"seq\": 1, \"ts\": "), "{line}");
        assert!(line.contains(", \"run_id\": \"card-fmt/ses/"), "{line}");
        assert!(!line.contains("\",\""), "{line}");

        let meta = fs::read_to_string(session.join("meta.json")).unwrap();
        assert!(meta.contains("\"created_at\": "), "{meta}");
        assert!(meta.contains("\"updated_at\": "), "{meta}");
        assert!(meta.contains("\"run_id\": \"card-fmt/ses/"), "{meta}");

        // Separators inside escaped strings are left exactly as serialized.
        journal.append(&run_id, "note", serde_json::json!({"text": "a,b:c \"q\""}));
        let raw = fs::read_to_string(session.join("events.jsonl")).unwrap();
        assert!(raw.contains("\"text\": \"a,b:c \\\"q\\\"\""), "{raw}");
    }

    #[test]
    fn five_event_type_shapes_round_trip() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let run_id = journal.start_run(&RunStart {
            task_id: "card-shapes",
            agent: "opencode",
            kind: Some("implement"),
            ..RunStart::default()
        });
        journal.append(
            &run_id,
            "run.interrupt",
            serde_json::json!({"reason": "steer"}),
        );
        journal.append(
            &run_id,
            "branch.renamed",
            serde_json::json!({"old": "wip-442b83bd", "new": "port-phase3-runner", "repos": ["belphegor"]}),
        );
        journal.append(
            &run_id,
            "report_warning",
            serde_json::json!({"message": "missing receipt", "code": "stale"}),
        );
        journal.finish_run(&run_id, "NEEDS_INPUT", None, None, None);

        let events = journal.read_events(&run_id, 0);
        let types: Vec<String> = events
            .iter()
            .map(|event| value_str(event.as_object().unwrap().get("type")))
            .collect();
        assert_eq!(
            types,
            [
                "run.started",
                "run.interrupt",
                "branch.renamed",
                "report_warning",
                "run.finished"
            ]
        );
        assert_eq!(events[1]["reason"], "steer");
        assert_eq!(events[2]["old"], "wip-442b83bd");
        assert_eq!(events[2]["repos"][0], "belphegor");
        assert_eq!(events[3]["message"], "missing receipt");

        let run = &journal.list_runs("card-shapes")[0];
        assert_eq!(run["interrupted"], true);
        assert_eq!(run["interrupt_reason"], "steer");
        assert_eq!(run["status"], "NEEDS_INPUT");
    }

    #[test]
    fn files_are_private_and_inputs_are_safe() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let run_id = journal.start_run(&RunStart {
            task_id: "../../card",
            agent: "opencode",
            session_id: Some("../ses"),
            ..RunStart::default()
        });
        assert!(!run_id.contains(".."));
        let session = dir.path().join("runs").join("card").join("ses");
        let events = fs::metadata(session.join("events.jsonl")).unwrap();
        let meta = fs::metadata(session.join("meta.json")).unwrap();
        assert_eq!(events.mode() & 0o777, 0o600);
        assert_eq!(meta.mode() & 0o777, 0o600);
        assert_eq!(fs::metadata(&session).unwrap().mode() & 0o777, 0o700);
        let meta = read_meta(dir.path(), "card", "ses");
        assert_eq!(meta["task_id"], "../../card");
        assert_eq!(meta["session_id"], "../ses");
    }

    #[test]
    fn meta_keeps_the_newest_fifty_runs() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let mut last = String::new();
        for _ in 0..55 {
            last = journal.start_run(&RunStart {
                task_id: "card-many",
                agent: "opencode",
                session_id: Some("ses"),
                ..RunStart::default()
            });
        }
        let meta = read_meta(dir.path(), "card-many", "ses");
        assert_eq!(meta["runs"].as_array().unwrap().len(), 50);
        assert_eq!(meta["runs"][0]["run_id"], last);
        assert_eq!(journal.list_runs("card-many").len(), 55);
    }

    #[test]
    fn legacy_events_without_identity_keys_list_cleanly() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let session = dir
            .path()
            .join("runs")
            .join("legacy-card")
            .join("legacy-session");
        fs::create_dir_all(&session).unwrap();
        let records = serde_json::json!([
            {"seq": 1, "ts": 1000.0, "run_id": "legacy-card/legacy-session/r1",
             "type": "run.started", "task_id": "legacy-card", "session_id": "legacy-session",
             "agent": "claude", "model": "m", "cwd": "/tmp/w"},
            {"seq": 2, "ts": 1001.0, "run_id": "legacy-card/legacy-session/r1",
             "type": "run.finished", "status": "DONE", "model": "m",
             "git_footer": null, "ended_at": 1001.0}
        ]);
        let lines: Vec<String> = records
            .as_array()
            .unwrap()
            .iter()
            .map(|record| serde_json::to_string(record).unwrap())
            .collect();
        fs::write(session.join("events.jsonl"), lines.join("\n") + "\n").unwrap();

        let runs = journal.list_runs("legacy-card");
        assert_eq!(runs.len(), 1);
        assert_eq!(runs[0]["status"], "DONE");
        assert!(runs[0]["label"].is_null());
        assert!(runs[0]["kind"].is_null());
        assert!(runs[0]["trigger"].is_null());
        assert!(runs[0]["comment_id"].is_null());
        assert!(runs[0]["summary"].is_null());
        assert!(!runs[0]["stalled"].as_bool().unwrap());
    }

    #[test]
    fn unknown_run_is_safe() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        assert!(journal.read_events("missing/run", 0).is_empty());
        assert!(journal.list_runs("missing").is_empty());
        assert!(!journal.append("missing/run", "x", Value::Null));
    }

    #[test]
    fn stale_unfinished_run_is_stalled_until_finished() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let old = now_ts() - (DEFAULT_RUN_TIMEOUT + STALE_GRACE_SECONDS + 60.0);
        let session = dir.path().join("runs").join("card-stale").join("ses_s");
        fs::create_dir_all(&session).unwrap();
        let record = serde_json::json!({
            "seq": 1, "ts": old, "run_id": "card-stale/ses_s/r1",
            "type": "run.started", "task_id": "card-stale", "session_id": "ses_s",
            "agent": "opencode"
        });
        fs::write(
            session.join("events.jsonl"),
            serde_json::to_string(&record).unwrap() + "\n",
        )
        .unwrap();

        let run = &journal.list_runs("card-stale")[0];
        assert_eq!(run["stalled"], true);
        assert_eq!(run["status"], "running");
        assert!(run["ended_ts"].is_null());

        assert!(journal.finish_run("card-stale/ses_s/r1", "interrupted", None, None, None));
        assert_eq!(journal.list_runs("card-stale")[0]["stalled"], false);
    }

    #[test]
    fn unfinished_prefers_meta_and_falls_back_to_events() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let started = journal.start_run(&RunStart {
            task_id: "card-meta",
            agent: "opencode",
            session_id: Some("ses-m"),
            kind: Some("plan"),
            ..RunStart::default()
        });
        let finished = journal.start_run(&RunStart {
            task_id: "card-meta",
            agent: "opencode",
            session_id: Some("ses-m"),
            ..RunStart::default()
        });
        journal.finish_run(&finished, "DONE", None, None, None);

        let runs = journal.unfinished_runs();
        assert_eq!(runs.len(), 1);
        assert_eq!(runs[0]["run_id"], started);
        assert_eq!(runs[0]["kind"], "plan");
        assert_eq!(runs[0]["status"], "running");

        // No meta at all: the journal is the only source.
        let session = dir.path().join("runs").join("legacy").join("ses");
        fs::create_dir_all(&session).unwrap();
        let record = serde_json::json!({
            "seq": 1, "ts": 1000.0, "run_id": "legacy/ses/r1",
            "type": "run.started", "task_id": "legacy", "session_id": "ses",
            "kind": "implement"
        });
        fs::write(
            session.join("events.jsonl"),
            serde_json::to_string(&record).unwrap() + "\n",
        )
        .unwrap();
        let runs = journal.unfinished_runs();
        assert_eq!(runs.len(), 2);
        assert!(runs.iter().any(|run| run["run_id"] == "legacy/ses/r1"
            && run["kind"] == "implement"
            && run["started_ts"] == 1000.0));
    }

    #[test]
    fn finish_orphans_closes_them_once_and_skips_active_cards() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let plan_run = journal.start_run(&RunStart {
            task_id: "card-1",
            agent: "opencode",
            session_id: Some("ses-1"),
            kind: Some("plan"),
            ..RunStart::default()
        });
        let run_run = journal.start_run(&RunStart {
            task_id: "card-2",
            agent: "opencode",
            session_id: Some("ses-2"),
            ..RunStart::default()
        });
        let live = journal.start_run(&RunStart {
            task_id: "card-live",
            agent: "opencode",
            session_id: Some("ses-live"),
            ..RunStart::default()
        });
        let active: HashSet<String> = ["card-live".to_string()].into_iter().collect();

        assert_eq!(
            journal.finish_orphan_runs(
                &active,
                "interrupted",
                Some("Bridge restarted before this run finished.")
            ),
            2
        );
        let statuses: Vec<String> = [plan_run.clone(), run_run.clone(), live.clone()]
            .iter()
            .map(|run_id| {
                value_str(
                    journal.list_runs(run_id.split('/').next().unwrap())[0]
                        .as_object()
                        .unwrap()
                        .get("status"),
                )
            })
            .collect();
        assert_eq!(statuses, ["interrupted", "interrupted", "running"]);
        for run_id in [&plan_run, &run_run] {
            let events = journal.read_events(run_id, 0);
            let seqs: Vec<i64> = events
                .iter()
                .map(|event| value_int(event.as_object().unwrap().get("seq")).unwrap())
                .collect();
            assert_eq!(seqs, [1, 2]);
            assert_eq!(events[1]["type"], "run.finished");
            assert_eq!(events[1]["status"], "interrupted");
        }
        assert_eq!(journal.unfinished_runs().len(), 1);
        assert_eq!(
            journal.finish_orphan_runs(&HashSet::new(), "interrupted", None),
            1
        );
    }

    #[test]
    fn finish_orphans_never_double_finishes() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let run_id = journal.start_run(&RunStart {
            task_id: "card-race",
            agent: "opencode",
            ..RunStart::default()
        });
        journal.finish_run(&run_id, "DONE", None, None, None);
        assert_eq!(
            journal.finish_orphan_runs(&HashSet::new(), "interrupted", None),
            0
        );
        let finished: Vec<String> = journal
            .read_events(&run_id, 0)
            .iter()
            .filter(|event| event["type"] == "run.finished")
            .map(|event| value_str(event.as_object().unwrap().get("status")))
            .collect();
        assert_eq!(finished, ["DONE"]);
    }

    #[test]
    fn delete_journal_and_approved_plan() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        assert!(!journal.delete_card_journal("missing"));
        assert!(!journal.has_approved_plan("missing"));

        let plan = journal.start_run(&RunStart {
            task_id: "card-j",
            agent: "opencode",
            session_id: Some("ses"),
            kind: Some("plan"),
            ..RunStart::default()
        });
        journal.finish_run(&plan, "NEEDS_INPUT", None, None, Some("Planned."));
        assert!(!journal.has_approved_plan("card-j"));

        let implement = journal.start_run(&RunStart {
            task_id: "card-j",
            agent: "opencode",
            session_id: Some("ses"),
            kind: Some("implement"),
            ..RunStart::default()
        });
        journal.finish_run(&implement, "DONE", None, None, Some("Implemented."));
        assert!(journal.has_approved_plan("card-j"));
        assert!(journal.delete_card_journal("card-j"));
        assert!(!journal.has_approved_plan("card-j"));
        assert!(!journal.delete_card_journal("card-j"));
    }

    #[test]
    fn clean_run_label_matches_python_contract() {
        assert_eq!(
            clean_run_label("Plan — Improve card", 64),
            "Plan — Improve card"
        );
        assert_eq!(
            clean_run_label("## **Fix** the [broken link](http://x) now", 64),
            "Fix the broken link now"
        );
        assert_eq!(
            clean_run_label("![shot](a.png) <b>bold</b> tail", 64),
            "shot bold tail"
        );
        assert_eq!(clean_run_label("\n\n   \n", 64), "");
        assert_eq!(
            clean_run_label("`quoted` and ~struck~", 64),
            "quoted and struck"
        );
        assert_eq!(clean_run_label("\"quoted text\"", 64), "quoted text");
        let truncated = clean_run_label("abcdefghij", 5);
        assert_eq!(truncated, "abcd…");
        assert!(truncated.chars().count() <= 5);
        assert_eq!(clean_run_label("text", 0), "");
        assert_eq!(clean_run_label("one\ntwo", 64), "one");
    }

    #[test]
    fn unparseable_timestamps_are_safe() {
        let dir = tempfile::tempdir().unwrap();
        let journal = journal(dir.path());
        let session = dir.path().join("runs").join("card-nots").join("ses");
        fs::create_dir_all(&session).unwrap();
        let record = serde_json::json!({
            "seq": 1, "run_id": "card-nots/ses/r1", "type": "run.started",
            "task_id": "card-nots", "session_id": "ses", "agent": "claude"
        });
        fs::write(
            session.join("events.jsonl"),
            serde_json::to_string(&record).unwrap() + "\n",
        )
        .unwrap();
        let runs = journal.list_runs("card-nots");
        assert_eq!(runs.len(), 1);
        assert!(runs[0]["started_ts"].is_null());
        assert_eq!(runs[0]["index"], 1);
        assert_eq!(runs[0]["total"], 1);
    }
}
