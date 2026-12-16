//! SSE framing and the transcript stream iterator, mirroring
//! `belphegor/web/server.py::_sse_frame` / `transcript_stream_events`.
//!
//! [`TranscriptStream`] is synchronous: callers in async handlers can run it
//! in `spawn_blocking` and forward each yielded frame, or use
//! [`spawn_transcript_stream`] to get a bounded channel fed by a background
//! thread.

use std::sync::Arc;
use std::sync::mpsc::{self, RecvTimeoutError};
use std::time::Duration;

use serde_json::{Value, json};

use crate::live_transcript::LiveTranscriptStore;

/// Default SSE keep-alive interval (`SSE_PING_SECONDS`).
pub const SSE_PING_SECONDS: f64 = 15.0;

/// Byte-for-byte SSE ping comment.
pub const SSE_PING_FRAME: &[u8] = b": ping\n\n";

/// Compact JSON matching Python `json.dumps(..., separators=(",", ":"))`
/// (with `ensure_ascii=True`'s `\uXXXX` escaping for non-ASCII characters).
pub fn compact_json(data: &Value) -> String {
    let text = serde_json::to_string(data).unwrap_or_else(|_| "null".to_string());
    if text.is_ascii() {
        text
    } else {
        escape_non_ascii(&text)
    }
}

fn escape_non_ascii(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        if ch.is_ascii() {
            out.push(ch);
        } else {
            let code = ch as u32;
            if code <= 0xFFFF {
                out.push_str(&format!("\\u{code:04x}"));
            } else {
                let adjusted = code - 0x10000;
                let high = 0xD800 + (adjusted >> 10);
                let low = 0xDC00 + (adjusted & 0x3FF);
                out.push_str(&format!("\\u{high:04x}\\u{low:04x}"));
            }
        }
    }
    out
}

/// Serialize one Server-Sent Event frame.
pub fn sse_frame(event: &str, data: &Value) -> Vec<u8> {
    format!("event: {event}\ndata: {}\n\n", compact_json(data)).into_bytes()
}

/// Stateful synchronous stream of SSE frames for one transcript node.
///
/// Usage: `let mut stream = transcript_stream_events(...); while let Some(frame) = stream.next() { ... }`.
/// The iterator yields `snapshot` eagerly, then subscribes on the first poll
/// after the snapshot, forwards `entry` frames, emits `: ping` on idle
/// timeouts, and terminates after `done`. Dropping it unsubscribes.
pub struct TranscriptStream {
    store: Option<Arc<LiveTranscriptStore>>,
    node_id: String,
    snapshot: Option<Vec<u8>>,
    subscription: Option<crate::live_transcript::LiveSubscription>,
    ping_interval: Duration,
    finished: bool,
}

impl TranscriptStream {
    pub fn next_frame(&mut self) -> Option<Vec<u8>> {
        if self.finished {
            return None;
        }
        if let Some(snapshot) = self.snapshot.take() {
            return Some(snapshot);
        }
        if self.subscription.is_none() {
            let subscription = self
                .store
                .as_ref()
                .and_then(|store| store.subscribe(&self.node_id));
            match subscription {
                Some(subscription) => self.subscription = Some(subscription),
                None => {
                    self.finished = true;
                    return Some(sse_frame("done", &json!({"done": true})));
                }
            }
        }
        let subscription = self.subscription.as_ref().unwrap();
        loop {
            match subscription.recv_timeout(self.ping_interval) {
                Ok(event) => {
                    let Some(object) = event.as_object() else {
                        continue;
                    };
                    let kind = object.get("type").and_then(Value::as_str).unwrap_or("");
                    if kind == "done" {
                        self.cleanup();
                        self.finished = true;
                        return Some(sse_frame("done", &json!({"done": true})));
                    }
                    if kind == "entry"
                        && let Some(entry) = object.get("entry").filter(|v| v.is_object())
                    {
                        return Some(sse_frame("entry", &json!({"entry": entry})));
                    }
                }
                Err(RecvTimeoutError::Timeout) => {
                    return Some(SSE_PING_FRAME.to_vec());
                }
                Err(RecvTimeoutError::Disconnected) => {
                    self.cleanup();
                    self.finished = true;
                    return None;
                }
            }
        }
    }

    fn cleanup(&mut self) {
        if let (Some(store), Some(subscription)) = (&self.store, self.subscription.take()) {
            store.unsubscribe(&self.node_id, &subscription);
        }
    }
}

impl Iterator for TranscriptStream {
    type Item = Vec<u8>;

    fn next(&mut self) -> Option<Self::Item> {
        self.next_frame()
    }
}

impl Drop for TranscriptStream {
    fn drop(&mut self) {
        self.cleanup();
    }
}

/// Build the SSE frame iterator for one transcript node.
pub fn transcript_stream_events(
    store: Option<Arc<LiveTranscriptStore>>,
    node_id: &str,
    snapshot: &Value,
    ping_interval: f64,
) -> TranscriptStream {
    let ping = if ping_interval.is_finite() && ping_interval > 0.0 {
        Duration::from_secs_f64(ping_interval)
    } else {
        Duration::from_secs_f64(SSE_PING_SECONDS)
    };
    TranscriptStream {
        store,
        node_id: node_id.to_string(),
        snapshot: Some(sse_frame("snapshot", snapshot)),
        subscription: None,
        ping_interval: ping,
        finished: false,
    }
}

/// Spawn a background thread feeding frames over a bounded channel; the
/// thread stops when the receiver is dropped.
pub fn spawn_transcript_stream(
    store: Option<Arc<LiveTranscriptStore>>,
    node_id: impl Into<String>,
    snapshot: Value,
    ping_interval: f64,
) -> mpsc::Receiver<Vec<u8>> {
    let (sender, receiver) = mpsc::sync_channel(64);
    let node_id = node_id.into();
    std::thread::spawn(move || {
        let stream = transcript_stream_events(store, &node_id, &snapshot, ping_interval);
        for frame in stream {
            if sender.send(frame).is_err() {
                break;
            }
        }
    });
    receiver
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::live_transcript::LiveTranscriptStore;
    use serde_json::json;

    fn snapshot() -> Value {
        json!({
            "node_id": "ses_1",
            "entries": [{"seq": 1, "key": "msg_1:0", "text": "hello"}],
            "next_cursor": 1,
            "next_updated_at": null,
            "done": false,
            "available": true,
            "live": true
        })
    }

    #[test]
    fn sse_frame_is_exact_compact_bytes() {
        let frame = sse_frame("done", &json!({"done": true}));
        assert_eq!(frame, b"event: done\ndata: {\"done\":true}\n\n");
        let frame = sse_frame("snapshot", &json!({"text": "héllo"}));
        assert_eq!(
            frame,
            b"event: snapshot\ndata: {\"text\":\"h\\u00e9llo\"}\n\n"
        );
    }

    #[test]
    fn emits_snapshot_entry_and_done_then_unsubscribes() {
        let store = Arc::new(LiveTranscriptStore::new());
        let session = store.begin("ses_1", None, None, "opencode");
        let mut stream = transcript_stream_events(
            Some(Arc::clone(&store)),
            "ses_1",
            &snapshot(),
            SSE_PING_SECONDS,
        );
        let first = stream.next().unwrap();
        assert_eq!(first, sse_frame("snapshot", &snapshot()));
        assert_eq!(store.subscriber_count("ses_1"), 0);

        let writer = {
            let session = Arc::clone(&session);
            std::thread::spawn(move || {
                std::thread::sleep(std::time::Duration::from_millis(20));
                session.append(
                    "ses_1",
                    "msg_1:0",
                    "text",
                    "hello world",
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
            })
        };
        let entry = stream.next().unwrap();
        let done = stream.next().unwrap();
        writer.join().unwrap();
        assert!(stream.next().is_none());
        let text = String::from_utf8(entry).unwrap();
        assert!(text.starts_with("event: entry\ndata: {"));
        assert!(text.contains("\"key\":\"msg_1:0\""));
        assert!(text.contains("\"text\":\"hello world\""));
        assert_eq!(done, b"event: done\ndata: {\"done\":true}\n\n");
        assert_eq!(store.subscriber_count("ses_1"), 0);
    }

    #[test]
    fn no_live_session_sends_snapshot_then_done() {
        let store = Arc::new(LiveTranscriptStore::new());
        let frames: Vec<Vec<u8>> =
            transcript_stream_events(Some(Arc::clone(&store)), "ses_1", &snapshot(), 15.0)
                .collect();
        assert_eq!(frames.len(), 2);
        assert_eq!(frames[0], sse_frame("snapshot", &snapshot()));
        assert_eq!(frames[1], b"event: done\ndata: {\"done\":true}\n\n");

        let frames: Vec<Vec<u8>> =
            transcript_stream_events(None, "ses_1", &snapshot(), 15.0).collect();
        assert_eq!(frames.len(), 2);
        assert_eq!(frames[1], b"event: done\ndata: {\"done\":true}\n\n");
    }

    #[test]
    fn pings_while_idle_and_unsubscribes_on_drop() {
        let store = Arc::new(LiveTranscriptStore::new());
        store.begin("ses_1", None, None, "opencode");
        let mut stream =
            transcript_stream_events(Some(Arc::clone(&store)), "ses_1", &snapshot(), 0.01);
        let first = stream.next().unwrap();
        assert!(String::from_utf8_lossy(&first).starts_with("event: snapshot"));
        assert_eq!(store.subscriber_count("ses_1"), 0);
        let second = stream.next().unwrap();
        assert_eq!(second, b": ping\n\n");
        assert_eq!(store.subscriber_count("ses_1"), 1);
        drop(stream);
        assert_eq!(store.subscriber_count("ses_1"), 0);
    }

    #[test]
    fn spawn_channel_feeds_frames() {
        let store = Arc::new(LiveTranscriptStore::new());
        store.begin("ses_1", None, None, "opencode");
        store.end("ses_1", 0.0);
        let rx = spawn_transcript_stream(Some(store), "ses_1", snapshot(), 15.0);
        let frames: Vec<Vec<u8>> = rx.iter().collect();
        assert_eq!(frames.len(), 2);
        assert!(String::from_utf8_lossy(&frames[0]).starts_with("event: snapshot"));
        assert_eq!(frames[1], b"event: done\ndata: {\"done\":true}\n\n");
    }
}
