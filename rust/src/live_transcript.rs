//! In-memory live transcript store, mirroring `belphegor/live_transcript.py`.
//!
//! Live sequence numbers start at [`SEQ_BASE`] so they sort after persisted
//! provider rowids. Subscribers get bounded drop-oldest queues of
//! `{"type":"entry","entry":...}` / `{"type":"done"}` values.

use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::mpsc::{RecvTimeoutError, TryRecvError};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value, json};

/// `live_transcript.SEQ_BASE`: persistent rowids stay below live rows.
pub const SEQ_BASE: i64 = 1_000_000_000_000;

/// `live_transcript.SUBSCRIBER_QUEUE_MAX`: bounded subscriber backpressure.
pub const SUBSCRIBER_QUEUE_MAX: usize = 256;

fn unix_now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// Format epoch milliseconds as UTC ISO-8601 with millisecond precision (`Z`).
pub fn iso_from_epoch_millis(ms: i64) -> String {
    let total_secs = ms.div_euclid(1000);
    let millis = ms.rem_euclid(1000);
    let days = total_secs.div_euclid(86_400);
    let secs_of_day = total_secs.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    let hour = secs_of_day / 3600;
    let minute = (secs_of_day % 3600) / 60;
    let second = secs_of_day % 60;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{millis:03}Z")
}

fn civil_from_days(days: i64) -> (i64, i64, i64) {
    // Howard Hinnant's civil_from_days.
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    (y, m, d)
}

pub fn now_iso() -> String {
    iso_from_epoch_millis(unix_now_ms())
}

/// `opencode_live._iso_from_created`: milliseconds since epoch (seconds tolerated).
pub fn iso_from_created(created: Option<&Value>) -> Option<String> {
    let value = created?;
    let raw = match value {
        Value::Number(number) => number.as_f64()?,
        Value::String(text) => text.trim().parse::<f64>().ok()?,
        Value::Bool(flag) => {
            if *flag {
                1.0
            } else {
                0.0
            }
        }
        _ => return None,
    };
    if !raw.is_finite() || raw <= 0.0 {
        return None;
    }
    let seconds = if raw > 10_000_000_000.0 {
        raw / 1000.0
    } else {
        raw
    };
    if !seconds.is_finite() || seconds <= 0.0 {
        return None;
    }
    let millis = (seconds * 1000.0).floor();
    // datetime.fromtimestamp rejects dates past year 9999.
    if !millis.is_finite() || millis > 253_402_300_799_999.0 {
        return None;
    }
    Some(iso_from_epoch_millis(millis as i64))
}

#[derive(Clone, Debug)]
struct LiveEntry {
    key: String,
    seq: i64,
    kind: String,
    role: String,
    text: String,
    summary: Option<String>,
    tool: Option<String>,
    status: Option<String>,
    ts: Option<String>,
    done: bool,
}

impl LiveEntry {
    fn as_value(&self) -> Value {
        let mut map = Map::new();
        map.insert("seq".into(), json!(self.seq));
        map.insert("key".into(), json!(self.key));
        map.insert("ts".into(), json!(self.ts));
        map.insert("role".into(), json!(self.role));
        map.insert("kind".into(), json!(self.kind));
        map.insert("text".into(), json!(self.text));
        map.insert("summary".into(), json!(self.summary));
        map.insert("tool".into(), json!(self.tool));
        map.insert("status".into(), json!(self.status));
        map.insert("done".into(), json!(self.done));
        map.insert("live".into(), json!(true));
        Value::Object(map)
    }
}

struct SubscriberQueue {
    items: Mutex<VecDeque<Value>>,
    cv: Condvar,
}

impl SubscriberQueue {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            items: Mutex::new(VecDeque::new()),
            cv: Condvar::new(),
        })
    }

    fn push(&self, message: Value) {
        let mut items = self.items.lock().unwrap();
        if items.len() >= SUBSCRIBER_QUEUE_MAX {
            items.pop_front();
        }
        items.push_back(message);
        self.cv.notify_one();
    }

    fn pop_timeout(&self, timeout: Duration) -> Result<Value, RecvTimeoutError> {
        let mut items = self.items.lock().unwrap();
        if let Some(value) = items.pop_front() {
            return Ok(value);
        }
        if timeout.is_zero() {
            return Err(RecvTimeoutError::Timeout);
        }
        let deadline = Instant::now() + timeout;
        loop {
            let now = Instant::now();
            if now >= deadline {
                return Err(RecvTimeoutError::Timeout);
            }
            let (guard, wait) = self.cv.wait_timeout(items, deadline - now).unwrap();
            items = guard;
            if let Some(value) = items.pop_front() {
                return Ok(value);
            }
            if wait.timed_out() && Instant::now() >= deadline {
                return Err(RecvTimeoutError::Timeout);
            }
        }
    }

    fn pop_now(&self) -> Result<Value, TryRecvError> {
        match self.items.lock().unwrap().pop_front() {
            Some(value) => Ok(value),
            None => Err(TryRecvError::Empty),
        }
    }

    fn len(&self) -> usize {
        self.items.lock().unwrap().len()
    }
}

/// One subscriber's bounded queue of live transcript messages.
#[derive(Clone)]
pub struct LiveSubscription {
    queue: Arc<SubscriberQueue>,
}

impl LiveSubscription {
    pub fn recv_timeout(&self, timeout: Duration) -> Result<Value, RecvTimeoutError> {
        self.queue.pop_timeout(timeout)
    }

    pub fn try_recv(&self) -> Result<Value, TryRecvError> {
        self.queue.pop_now()
    }

    pub fn len(&self) -> usize {
        self.queue.len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

struct SessionInner {
    session_id: String,
    node_id: String,
    card_id: Option<String>,
    agent: String,
    entries: HashMap<String, LiveEntry>,
    subscribers: Vec<Arc<SubscriberQueue>>,
    closed: bool,
}

/// Thread-safe in-memory transcript for one provider session.
pub struct LiveSession {
    seq_counter: Arc<AtomicI64>,
    inner: Mutex<SessionInner>,
}

impl LiveSession {
    fn new(
        seq_counter: Arc<AtomicI64>,
        session_id: String,
        node_id: String,
        card_id: Option<String>,
        agent: String,
    ) -> Self {
        Self {
            seq_counter,
            inner: Mutex::new(SessionInner {
                session_id,
                node_id,
                card_id,
                agent,
                entries: HashMap::new(),
                subscribers: Vec::new(),
                closed: false,
            }),
        }
    }

    /// Refresh metadata (idempotent, mirrors `LiveSession.begin`).
    pub fn begin(
        &self,
        session_id: &str,
        node_id: Option<&str>,
        card_id: Option<&str>,
        agent: &str,
    ) {
        let mut inner = self.inner.lock().unwrap();
        if !session_id.is_empty() {
            inner.session_id = session_id.to_string();
        }
        if let Some(node_id) = node_id.filter(|id| !id.is_empty()) {
            inner.node_id = node_id.to_string();
        }
        if let Some(card_id) = card_id {
            inner.card_id = Some(card_id.to_string());
        }
        if !agent.is_empty() {
            inner.agent = agent.to_string();
        }
    }

    pub fn session_id(&self) -> String {
        self.inner.lock().unwrap().session_id.clone()
    }

    pub fn node_id(&self) -> String {
        self.inner.lock().unwrap().node_id.clone()
    }

    pub fn card_id(&self) -> Option<String> {
        self.inner.lock().unwrap().card_id.clone()
    }

    pub fn agent(&self) -> String {
        self.inner.lock().unwrap().agent.clone()
    }

    /// Upsert one entry by `key` and broadcast it to subscribers.
    #[allow(clippy::too_many_arguments)]
    pub fn append(
        &self,
        _session_id: &str,
        key: &str,
        kind: &str,
        delta: &str,
        text: Option<&str>,
        role: &str,
        summary: Option<&str>,
        tool: Option<&str>,
        status: Option<&str>,
        ts: Option<&str>,
        done: Option<bool>,
        replace: bool,
    ) -> Value {
        let mut inner = self.inner.lock().unwrap();
        if !inner.entries.contains_key(key) {
            let seq = self.seq_counter.fetch_add(1, Ordering::SeqCst);
            let initial_kind = if kind.is_empty() { "text" } else { kind };
            inner.entries.insert(
                key.to_string(),
                LiveEntry {
                    key: key.to_string(),
                    seq,
                    kind: initial_kind.to_string(),
                    role: "assistant".to_string(),
                    text: String::new(),
                    summary: None,
                    tool: None,
                    status: None,
                    ts: None,
                    done: false,
                },
            );
        }
        let closed = inner.closed;
        let entry_value = {
            let entry = inner.entries.get_mut(key).unwrap();
            let base = if replace {
                String::new()
            } else {
                entry.text.clone()
            };
            entry.text = match text {
                Some(value) => value.to_string(),
                None => base + delta,
            };
            if !kind.is_empty() {
                entry.kind = kind.to_string();
            }
            if !role.is_empty() {
                entry.role = role.to_string();
            }
            if let Some(value) = summary {
                entry.summary = Some(value.to_string());
            }
            if let Some(value) = tool {
                entry.tool = Some(value.to_string());
            }
            if let Some(value) = status {
                entry.status = Some(value.to_string());
            }
            if let Some(value) = ts {
                entry.ts = Some(value.to_string());
            } else if entry.ts.is_none() {
                entry.ts = Some(now_iso());
            }
            // A late event must not resurrect an already-finished row.
            entry.done = done.unwrap_or(closed);
            entry.as_value()
        };
        let message = json!({"type": "entry", "entry": entry_value.clone()});
        for subscriber in &inner.subscribers {
            subscriber.push(message.clone());
        }
        entry_value
    }

    /// Mark the session done and notify subscribers exactly once.
    pub fn finish(&self) {
        let mut inner = self.inner.lock().unwrap();
        if inner.closed {
            return;
        }
        inner.closed = true;
        for entry in inner.entries.values_mut() {
            entry.done = true;
        }
        let message = json!({"type": "done"});
        for subscriber in &inner.subscribers {
            subscriber.push(message.clone());
        }
    }

    pub fn is_live(&self) -> bool {
        !self.inner.lock().unwrap().closed
    }

    pub fn snapshot(&self) -> Vec<Value> {
        let inner = self.inner.lock().unwrap();
        let mut entries: Vec<&LiveEntry> = inner.entries.values().collect();
        entries.sort_by_key(|entry| entry.seq);
        entries.into_iter().map(LiveEntry::as_value).collect()
    }

    pub fn subscribe(&self) -> LiveSubscription {
        let queue = SubscriberQueue::new();
        let closed = {
            let mut inner = self.inner.lock().unwrap();
            let existing = inner
                .subscribers
                .iter()
                .any(|current| Arc::ptr_eq(current, &queue));
            if !existing {
                inner.subscribers.push(Arc::clone(&queue));
            }
            inner.closed
        };
        if closed {
            queue.push(json!({"type": "done"}));
        }
        LiveSubscription { queue }
    }

    pub fn unsubscribe(&self, subscription: &LiveSubscription) {
        let mut inner = self.inner.lock().unwrap();
        inner
            .subscribers
            .retain(|current| !Arc::ptr_eq(current, &subscription.queue));
    }

    pub fn clear_subscribers(&self) {
        self.inner.lock().unwrap().subscribers.clear();
    }

    pub fn subscriber_count(&self) -> usize {
        self.inner.lock().unwrap().subscribers.len()
    }
}

struct StoreInner {
    sessions: HashMap<String, Arc<LiveSession>>,
    timers: HashMap<String, u64>,
    next_timer: u64,
}

/// Registry of live sessions plus their subscriber queues and linger timers.
#[derive(Clone)]
pub struct LiveTranscriptStore {
    inner: Arc<Mutex<StoreInner>>,
    seq: Arc<AtomicI64>,
}

impl Default for LiveTranscriptStore {
    fn default() -> Self {
        Self::new()
    }
}

impl LiveTranscriptStore {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(StoreInner {
                sessions: HashMap::new(),
                timers: HashMap::new(),
                next_timer: 0,
            })),
            seq: Arc::new(AtomicI64::new(SEQ_BASE)),
        }
    }

    pub fn begin(
        &self,
        session_id: &str,
        node_id: Option<&str>,
        card_id: Option<&str>,
        agent: &str,
    ) -> Arc<LiveSession> {
        let sid = session_id.to_string();
        let node = node_id
            .filter(|value| !value.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| sid.clone());
        let session = Arc::new(LiveSession::new(
            Arc::clone(&self.seq),
            sid.clone(),
            node,
            card_id.map(str::to_string),
            agent.to_string(),
        ));
        let previous = {
            let mut inner = self.inner.lock().unwrap();
            let previous = inner.sessions.insert(sid.clone(), Arc::clone(&session));
            // Superseding cancels any pending linger removal.
            inner.timers.remove(&sid);
            previous
        };
        if let Some(previous) = previous
            && !Arc::ptr_eq(&previous, &session)
        {
            previous.finish();
            previous.clear_subscribers();
        }
        session
    }

    pub fn get(&self, session_id: &str) -> Option<Arc<LiveSession>> {
        self.inner.lock().unwrap().sessions.get(session_id).cloned()
    }

    #[allow(clippy::too_many_arguments)]
    pub fn append(
        &self,
        session_id: &str,
        key: &str,
        kind: &str,
        delta: &str,
        text: Option<&str>,
        role: &str,
        summary: Option<&str>,
        tool: Option<&str>,
        status: Option<&str>,
        ts: Option<&str>,
        done: Option<bool>,
        replace: bool,
    ) -> Value {
        let session = match self.get(session_id) {
            Some(session) => session,
            None => self.begin(session_id, None, None, "opencode"),
        };
        session.append(
            session_id, key, kind, delta, text, role, summary, tool, status, ts, done, replace,
        )
    }

    pub fn finish(&self, session_id: &str) {
        if let Some(session) = self.get(session_id) {
            session.finish();
        }
    }

    /// Finish a session, then drop it after `linger_secs` seconds.
    pub fn end(&self, session_id: &str, linger_secs: f64) {
        let Some(session) = self.get(session_id) else {
            return;
        };
        session.finish();
        let delay = if linger_secs.is_finite() {
            linger_secs
        } else {
            0.0
        };
        if delay <= 0.0 {
            self.remove(session_id, &session);
            return;
        }
        let timer_id = {
            let mut inner = self.inner.lock().unwrap();
            inner.next_timer += 1;
            let id = inner.next_timer;
            inner.timers.insert(session_id.to_string(), id);
            id
        };
        let inner = Arc::clone(&self.inner);
        let sid = session_id.to_string();
        thread::spawn(move || {
            thread::sleep(Duration::from_secs_f64(delay));
            let mut state = inner.lock().unwrap();
            if state.timers.get(&sid).copied() == Some(timer_id) {
                let same = state
                    .sessions
                    .get(&sid)
                    .map(|current| Arc::ptr_eq(current, &session))
                    .unwrap_or(false);
                if same {
                    state.sessions.remove(&sid);
                }
                state.timers.remove(&sid);
            }
        });
    }

    fn remove(&self, session_id: &str, session: &Arc<LiveSession>) {
        let mut inner = self.inner.lock().unwrap();
        let same = inner
            .sessions
            .get(session_id)
            .map(|current| Arc::ptr_eq(current, session))
            .unwrap_or(false);
        if same {
            inner.sessions.remove(session_id);
            inner.timers.remove(session_id);
        }
    }

    pub fn snapshot(&self, session_id: &str) -> Vec<Value> {
        match self.get(session_id) {
            Some(session) => session.snapshot(),
            None => Vec::new(),
        }
    }

    pub fn subscribe(&self, session_id: &str) -> Option<LiveSubscription> {
        self.get(session_id).map(|session| session.subscribe())
    }

    pub fn unsubscribe(&self, session_id: &str, subscription: &LiveSubscription) {
        if let Some(session) = self.get(session_id) {
            session.unsubscribe(subscription);
        }
    }

    pub fn subscriber_count(&self, session_id: &str) -> usize {
        self.get(session_id)
            .map(|session| session.subscriber_count())
            .unwrap_or(0)
    }

    pub fn is_live(&self, session_id: &str) -> bool {
        self.get(session_id)
            .map(|session| session.is_live())
            .unwrap_or(false)
    }
}

static GLOBAL: OnceLock<Arc<LiveTranscriptStore>> = OnceLock::new();

/// Process-wide live transcript store (`STORE` in the Python bridge).
pub fn global() -> &'static Arc<LiveTranscriptStore> {
    GLOBAL.get_or_init(|| Arc::new(LiveTranscriptStore::new()))
}

pub fn global_store() -> Arc<LiveTranscriptStore> {
    Arc::clone(global())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    fn drain(subscription: &LiveSubscription) -> Vec<Value> {
        let mut out = Vec::new();
        while let Ok(value) = subscription.try_recv() {
            out.push(value);
        }
        out
    }

    fn entry_keys(entry: &Value) -> HashSet<String> {
        entry
            .as_object()
            .unwrap()
            .keys()
            .cloned()
            .collect::<HashSet<_>>()
    }

    #[test]
    fn global_singleton_exists() {
        let store: &Arc<LiveTranscriptStore> = global();
        assert!(Arc::strong_count(store) >= 1);
        assert!(std::ptr::eq(
            Arc::as_ptr(global()),
            Arc::as_ptr(&global_store())
        ));
    }

    #[test]
    fn append_and_upsert_by_key() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", Some("ses_1"), Some("card-1"), "opencode");
        let first = session.append(
            "ses_1",
            "m1:0",
            "text",
            "Hel",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        let second = session.append(
            "ses_1",
            "m1:0",
            "text",
            "lo",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        let entries = store.snapshot("ses_1");
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0]["text"], "Hello");
        assert_eq!(entries[0]["key"], "m1:0");
        assert_eq!(first["seq"], second["seq"]);
        assert_eq!(entries[0]["done"], false);
        assert_eq!(entries[0]["live"], true);
        assert_eq!(session.card_id().as_deref(), Some("card-1"));
    }

    #[test]
    fn entry_dict_contract() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", None, None, "opencode");
        session.append(
            "ses_1",
            "m1:0",
            "reasoning",
            "think",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        let entry = &store.snapshot("ses_1")[0];
        let expected: HashSet<String> = [
            "seq", "key", "ts", "role", "kind", "text", "summary", "tool", "status", "done", "live",
        ]
        .into_iter()
        .map(str::to_string)
        .collect();
        assert_eq!(entry_keys(entry), expected);
        assert_eq!(entry["kind"], "reasoning");
        assert_eq!(entry["role"], "assistant");
        assert!(entry["ts"].as_str().unwrap().ends_with('Z'));
    }

    #[test]
    fn distinct_keys_are_ordered_and_seq_above_persisted_rowids() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", None, None, "opencode");
        let a = session.append(
            "ses_1",
            "m1:0",
            "text",
            "first",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        let b = session.append(
            "ses_1",
            "m1:1",
            "text",
            "second",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        let c = session.append(
            "ses_1",
            "tool:call_1",
            "tool",
            "",
            None,
            "assistant",
            None,
            Some("bash"),
            None,
            None,
            None,
            false,
        );
        let entries = store.snapshot("ses_1");
        let keys: Vec<&str> = entries
            .iter()
            .map(|entry| entry["key"].as_str().unwrap())
            .collect();
        assert_eq!(keys, vec!["m1:0", "m1:1", "tool:call_1"]);
        let seq_a = a["seq"].as_i64().unwrap();
        let seq_b = b["seq"].as_i64().unwrap();
        let seq_c = c["seq"].as_i64().unwrap();
        assert!(seq_a >= SEQ_BASE);
        assert!(seq_a < seq_b);
        assert!(seq_b < seq_c);
    }

    #[test]
    fn explicit_text_and_replace() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", None, None, "opencode");
        session.append(
            "ses_1",
            "m1:0",
            "text",
            "partial",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        session.append(
            "ses_1",
            "m1:0",
            "text",
            "",
            Some("complete"),
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        assert_eq!(store.snapshot("ses_1")[0]["text"], "complete");
        session.append(
            "ses_1",
            "m1:0",
            "text",
            "new",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            true,
        );
        assert_eq!(store.snapshot("ses_1")[0]["text"], "new");
    }

    #[test]
    fn snapshot_is_immutable_and_unknown_is_empty() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", None, None, "opencode");
        session.append(
            "ses_1",
            "m1:0",
            "text",
            "safe",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        let mut snap = store.snapshot("ses_1");
        snap[0]["text"] = json!("tampered");
        assert_eq!(store.snapshot("ses_1")[0]["text"], "safe");
        assert!(store.snapshot("ses_missing").is_empty());
        assert!(store.subscribe("ses_missing").is_none());
        assert!(!store.is_live("ses_missing"));
    }

    #[test]
    fn subscribe_receives_entries_and_done() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", None, None, "opencode");
        let q = store.subscribe("ses_1").unwrap();
        session.append(
            "ses_1",
            "m1:0",
            "text",
            "Hi",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        session.finish();
        let messages = drain(&q);
        assert_eq!(messages[0]["type"], "entry");
        assert_eq!(messages[0]["entry"]["text"], "Hi");
        assert_eq!(messages.last().unwrap(), &json!({"type": "done"}));
    }

    #[test]
    fn unsubscribe_stops_delivery() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", None, None, "opencode");
        let q = store.subscribe("ses_1").unwrap();
        store.unsubscribe("ses_1", &q);
        session.append(
            "ses_1",
            "m1:0",
            "text",
            "ignored",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        assert!(drain(&q).is_empty());
    }

    #[test]
    fn end_marks_done_and_keeps_snapshot_during_linger() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", None, None, "opencode");
        let q = store.subscribe("ses_1").unwrap();
        session.append(
            "ses_1",
            "m1:0",
            "text",
            "bye",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        assert!(store.is_live("ses_1"));
        store.end("ses_1", 0.2);
        assert!(!store.is_live("ses_1"));
        assert_eq!(store.snapshot("ses_1")[0]["done"], true);
        assert_eq!(drain(&q).last().unwrap(), &json!({"type": "done"}));

        let deadline = Instant::now() + Duration::from_secs(2);
        while store.get("ses_1").is_some() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }
        assert!(store.get("ses_1").is_none());
        assert!(store.snapshot("ses_1").is_empty());
        assert!(!store.is_live("ses_1"));
    }

    #[test]
    fn end_immediately_removes_with_zero_linger() {
        let store = LiveTranscriptStore::new();
        store.begin("ses_1", None, None, "opencode");
        store.end("ses_1", 0.0);
        assert!(store.snapshot("ses_1").is_empty());
    }

    #[test]
    fn subscribe_after_end_during_linger_gets_done() {
        let store = LiveTranscriptStore::new();
        store.begin("ses_1", None, None, "opencode");
        store.end("ses_1", 1.0);
        let q = store.subscribe("ses_1").unwrap();
        assert_eq!(drain(&q)[0], json!({"type": "done"}));
        store.end("ses_1", 0.0);
    }

    #[test]
    fn finish_is_idempotent_for_done_message() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", None, None, "opencode");
        let q = store.subscribe("ses_1").unwrap();
        session.finish();
        session.finish();
        let done = drain(&q)
            .into_iter()
            .filter(|message| message["type"] == "done")
            .count();
        assert_eq!(done, 1);
    }

    #[test]
    fn begin_replaces_previous_session() {
        let store = LiveTranscriptStore::new();
        let old = store.begin("ses_1", None, None, "opencode");
        old.append(
            "ses_1",
            "m1:0",
            "text",
            "old",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        let new = store.begin("ses_1", None, None, "opencode");
        assert!(!Arc::ptr_eq(&old, &new));
        assert!(store.snapshot("ses_1").is_empty());
        assert!(store.is_live("ses_1"));
    }

    #[test]
    fn begin_finishes_superseded_session_and_notifies_subscribers() {
        let store = LiveTranscriptStore::new();
        let old = store.begin("ses_1", None, None, "opencode");
        let q = store.subscribe("ses_1").unwrap();
        old.append(
            "ses_1",
            "m1:0",
            "text",
            "old",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        let _ = drain(&q);
        let new = store.begin("ses_1", None, None, "opencode");
        assert!(!Arc::ptr_eq(&old, &new));
        assert!(!old.is_live());
        assert_eq!(drain(&q), vec![json!({"type": "done"})]);
        assert_eq!(old.subscriber_count(), 0);
        let q_new = store.subscribe("ses_1").unwrap();
        store.unsubscribe("ses_1", &q);
        new.append(
            "ses_1",
            "m2:0",
            "text",
            "new",
            None,
            "assistant",
            None,
            None,
            None,
            None,
            None,
            false,
        );
        assert_eq!(drain(&q_new)[0]["type"], "entry");
    }

    #[test]
    fn subscriber_queue_is_bounded_and_drops_oldest() {
        let store = LiveTranscriptStore::new();
        let session = store.begin("ses_1", None, None, "opencode");
        let q = store.subscribe("ses_1").unwrap();
        let total = SUBSCRIBER_QUEUE_MAX + 20;
        for index in 0..total {
            session.append(
                "ses_1",
                &format!("m:{index}"),
                "text",
                &index.to_string(),
                None,
                "assistant",
                None,
                None,
                None,
                None,
                None,
                false,
            );
        }
        assert!(q.len() <= SUBSCRIBER_QUEUE_MAX);
        let messages = drain(&q);
        assert_eq!(messages.len(), SUBSCRIBER_QUEUE_MAX);
        assert_eq!(
            messages.last().unwrap()["entry"]["key"],
            json!(format!("m:{}", total - 1))
        );
        assert_ne!(messages[0]["entry"]["key"], json!("m:0"));
    }

    #[test]
    fn iso_from_created_matches_python_shape() {
        assert_eq!(
            iso_from_created(Some(&json!(1_700_000_000_000i64))).as_deref(),
            Some("2023-11-14T22:13:20.000Z")
        );
        assert_eq!(
            iso_from_created(Some(&json!(1_700_000_000i64))).as_deref(),
            Some("2023-11-14T22:13:20.000Z")
        );
        assert!(iso_from_created(Some(&json!(0))).is_none());
        assert!(iso_from_created(Some(&json!("bad"))).is_none());
        assert!(iso_from_created(None).is_none());
    }
}
