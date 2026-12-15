//! Verification receipt signing/stamping for the reviewer subagent.

use serde_json::{Map, Value};

use crate::report_store::{constant_time_eq, hmac_sha256_hex_bytes};

/// Encode a JSON string the way Python's `json.dumps(..., ensure_ascii=False)` does.
fn push_json_string(out: &mut String, text: &str) {
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                use std::fmt::Write as _;
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn push_canonical(out: &mut String, value: &Value) {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(number) => out.push_str(&number.to_string()),
        Value::String(text) => push_json_string(out, text),
        Value::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                push_canonical(out, item);
            }
            out.push(']');
        }
        Value::Object(map) => {
            let mut entries: Vec<(&String, &Value)> = map.iter().collect();
            entries.sort_by(|a, b| a.0.cmp(b.0));
            out.push('{');
            for (index, (key, item)) in entries.into_iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                push_json_string(out, key);
                out.push(':');
                push_canonical(out, item);
            }
            out.push('}');
        }
    }
}

/// Python parity for `json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
pub fn canonical_bytes(payload: &Value) -> Vec<u8> {
    let mut out = String::new();
    push_canonical(&mut out, payload);
    out.into_bytes()
}

/// Full 64-hex HMAC-SHA256 over the canonical payload bytes.
pub fn sign_payload(secret: &str, payload: &Value) -> String {
    hmac_sha256_hex_bytes(secret, &canonical_bytes(payload))
}

/// Constant-time verification of a signed receipt payload.
pub fn verify_payload(secret: &str, payload: &Value, sig: &str) -> bool {
    constant_time_eq(sig.as_bytes(), sign_payload(secret, payload).as_bytes())
}

/// Build the `{"payload": ..., "sig": ...}` signed envelope (payload first).
pub fn signed_document(secret: &str, payload: &Value) -> Value {
    let sig = sign_payload(secret, payload);
    let mut map = Map::new();
    map.insert("payload".to_string(), payload.clone());
    map.insert("sig".to_string(), Value::String(sig));
    Value::Object(map)
}

/// Return the payload only when `document` is a correctly signed envelope.
pub fn verified_payload(secret: &str, document: &Value) -> Option<Value> {
    let map = document.as_object()?;
    let payload = map.get("payload")?;
    if !payload.is_object() {
        return None;
    }
    let sig = map.get("sig")?.as_str()?;
    if !verify_payload(secret, payload, sig) {
        return None;
    }
    Some(payload.clone())
}

/// Sanitized receipt filename matching Python `_receipt_filename`.
pub fn receipt_filename(task_id: &str) -> String {
    let mut safe: String = task_id
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
                ch
            } else {
                '_'
            }
        })
        .collect();
    if safe.is_empty() || safe == "." || safe == ".." {
        safe = "task".to_string();
    }
    safe = safe.chars().take(128).collect();
    format!("{safe}.json")
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const PAYLOAD_SIG: &str = "9d9a859eea9b71963f1762b5fbd0c4aa6974dca9b248fdd11901f811b1cd16e1";

    fn receipt_payload() -> Value {
        json!({
            "tree": "abc123",
            "checks": [["cargo test", "ok"], ["lint", "0 warnings"]],
            "at": "2026-01-02T03:04:05+00:00",
            "clean": false,
        })
    }

    #[test]
    fn canonical_json_matches_python_sorted_compact_utf8() {
        let payload = receipt_payload();
        assert_eq!(
            String::from_utf8(canonical_bytes(&payload)).unwrap(),
            r#"{"at":"2026-01-02T03:04:05+00:00","checks":[["cargo test","ok"],["lint","0 warnings"]],"clean":false,"tree":"abc123"}"#
        );

        let nested = json!({
            "z": "é😀工具",
            "a": "line\n\t\"quote\"\\back\u{0001}\u{001f}",
            "arr": [3, {"b": true, "a": null}],
            "nested": {"y": "", "x": "ok"},
        });
        assert_eq!(
            String::from_utf8(canonical_bytes(&nested)).unwrap(),
            "{\"a\":\"line\\n\\t\\\"quote\\\"\\\\back\\u0001\\u001f\",\"arr\":[3,{\"a\":null,\"b\":true}],\"nested\":{\"x\":\"ok\",\"y\":\"\"},\"z\":\"é😀工具\"}"
        );
    }

    #[test]
    fn signs_full_hex_and_verifies_strictly() {
        let payload = receipt_payload();
        let sig = sign_payload("s3cr3t", &payload);
        assert_eq!(sig.len(), 64);
        assert_eq!(sig, PAYLOAD_SIG);
        assert!(verify_payload("s3cr3t", &payload, &sig));

        let mut tampered = payload.clone();
        tampered["clean"] = json!(true);
        assert!(!verify_payload("s3cr3t", &tampered, &sig));
        assert!(!verify_payload("wrong", &payload, &sig));
        assert!(!verify_payload("s3cr3t", &payload, &sig[..32]));
        assert!(!verify_payload("s3cr3t", &payload, &sig.to_uppercase()));
    }

    #[test]
    fn signed_document_round_trips_and_rejects_unsigned_or_bad() {
        let payload = receipt_payload();
        let doc = signed_document("s3cr3t", &payload);
        let keys: Vec<&str> = doc
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(keys, vec!["payload", "sig"]);
        assert_eq!(verified_payload("s3cr3t", &doc), Some(payload.clone()));
        assert_eq!(verified_payload("wrong", &doc), None);
        assert_eq!(verified_payload("s3cr3t", &payload), None);

        let mut bad = doc.clone();
        bad["sig"] = json!(PAYLOAD_SIG[..32].to_string());
        assert_eq!(verified_payload("s3cr3t", &bad), None);

        let mut missing = doc.clone();
        missing.as_object_mut().unwrap().remove("sig");
        assert_eq!(verified_payload("s3cr3t", &missing), None);
    }

    #[test]
    fn receipt_filename_sanitizes_and_caps() {
        assert_eq!(receipt_filename("task-1.a_b"), "task-1.a_b.json");
        assert_eq!(receipt_filename("a/b\\c d"), "a_b_c_d.json");
        assert_eq!(receipt_filename(""), "task.json");
        assert_eq!(receipt_filename("."), "task.json");
        assert_eq!(receipt_filename(".."), "task.json");
        assert_eq!(receipt_filename(&"x".repeat(200)).len(), 128 + 5);
    }
}
