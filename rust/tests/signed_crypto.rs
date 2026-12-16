//! Fixed crypto parity vectors generated from the Python implementation.
//! These constants are embedded so the tests never invoke Python.

use belphegord::approvals_format::{
    access_link_with, parse_access_items_known, proceed_link_with, setup_link, setup_link_with,
    sign_access, sign_proceed, sign_setup, verify_access_sig, verify_proceed_sig, verify_setup_sig,
};
use belphegord::report_store::{hmac_sha256_hex, report_link, sign_report, verify_report_sig};
use belphegord::verification::{
    canonical_bytes, receipt_filename, sign_payload, signed_document, verified_payload,
    verify_payload,
};
use serde_json::json;

fn items(raw: &[&str]) -> Vec<String> {
    raw.iter().map(|item| item.to_string()).collect()
}

const REPORT_SIG: &str = "3a0fb48a14cbe176b8f1375b033a7161";
const ACCESS_SIG: &str = "87c378c222b2908d4220acc6975adcdd";
const ACCESS_UNICODE_SIG: &str = "7353d0177bd6686362810862bb27d045";
const ACCESS_EMPTY_SIG: &str = "cbb1c64f803ecd21d445ba24ff9b9608";
const ACCESS_COMMA_SIG: &str = "4c2d61e180e13368b61d512998a8a606";
const PROCEED_SIG: &str = "f3dc858b7cf3aa596d5eb7c5c2401c8a";
const SETUP_SIG: &str = "9f71bc6df523c98d622cef33deecfcfa";
const LONG_ACCESS_SIG: &str = "4294e4a3b39a97276ba21e5267a39f3a";
const LONG_REPORT_SIG: &str = "61bb46934d9116590358420cb8daebb3";
const PAYLOAD_SIG: &str = "9d9a859eea9b71963f1762b5fbd0c4aa6974dca9b248fdd11901f811b1cd16e1";
const UNICODE_PAYLOAD_SIG: &str =
    "a7b4de2cf336b2188e125d2201d9248ae1dc24e4c94d876e7b786bfa63f409d1";
const LONG_PAYLOAD_SIG: &str = "af1e2ddc8e0900a772747a2a517af9cf671fbe4547b385a6f04298bcd8eeb3f9";
const EMPTY_SECRET_PAYLOAD_SIG: &str =
    "8c23bab44dac2e9c730a6d0b39c74f6b41bf3283f7403f08c4eeb2ed338815de";

#[test]
fn report_sign_and_link_match_python() {
    assert_eq!(sign_report("s3cr3t", "t 1/ü", "c-2"), REPORT_SIG);
    assert!(verify_report_sig("s3cr3t", "t 1/ü", "c-2", REPORT_SIG));
    assert!(!verify_report_sig("s3cr3t", "t 1/ü", "c-2", "deadbeef"));
    assert!(!verify_report_sig("wrong", "t 1/ü", "c-2", REPORT_SIG));
    assert_eq!(
        report_link("http://b", "s3cr3t", "t 1/ü", "c-2"),
        format!("http://b/report?t=t+1%2F%C3%BC&c=c-2&s={REPORT_SIG}")
    );
    let long_secret = "k".repeat(65);
    assert_eq!(sign_report(&long_secret, "t1", "c1"), LONG_REPORT_SIG);
    assert_eq!(
        hmac_sha256_hex(&"k".repeat(65), "hello"),
        "edbbe32a95786f734ec02887a09a8814b83f71be6ed8ff8d5c6049bdc2d035cc"
    );
}

#[test]
fn access_signatures_links_and_verification_match_python() {
    let list = items(&["gh", "deploy"]);
    assert_eq!(
        sign_access("s3cr3t", "task 1", "comment-9", "approve", &list),
        ACCESS_SIG
    );
    assert!(verify_access_sig(
        "s3cr3t",
        "task 1",
        "comment-9",
        "approve",
        &list,
        ACCESS_SIG
    ));
    assert!(!verify_access_sig(
        "s3cr3t",
        "task 1",
        "comment-9",
        "deny",
        &list,
        ACCESS_SIG
    ));
    assert!(!verify_access_sig(
        "s3cr3t",
        "task 1",
        "comment-9",
        "approve",
        &items(&["gh"]),
        ACCESS_SIG
    ));
    assert_eq!(
        access_link_with(
            "http://b",
            "s3cr3t",
            "task 1",
            "comment-9",
            "approve",
            &list
        ),
        format!("http://b/access?t=task+1&c=comment-9&a=approve&i=gh%2Cdeploy&s={ACCESS_SIG}")
    );

    let unicode = items(&["gh", "工具", "émoji😀"]);
    assert_eq!(
        sign_access("s3cr3t", "tü", "ç", "deny", &unicode),
        ACCESS_UNICODE_SIG
    );
    assert!(verify_access_sig(
        "s3cr3t",
        "tü",
        "ç",
        "deny",
        &unicode,
        ACCESS_UNICODE_SIG
    ));

    assert_eq!(
        sign_access("s3cr3t", "t1", "c1", "approve", &[]),
        ACCESS_EMPTY_SIG
    );
    assert!(verify_access_sig(
        "s3cr3t",
        "t1",
        "c1",
        "approve",
        &[],
        ACCESS_EMPTY_SIG
    ));

    // Items are joined with "," (a comma inside an item adds another separator).
    let comma_items = items(&["a,b", "工具"]);
    assert_eq!(
        sign_access("s3cr3t", "t1", "c1", "approve", &comma_items),
        ACCESS_COMMA_SIG
    );
    assert_eq!(
        access_link_with("http://b", "s3cr3t", "t1", "c1", "approve", &comma_items),
        format!(
            "http://b/access?t=t1&c=c1&a=approve&i=a%2Cb%2C%E5%B7%A5%E5%85%B7&s={ACCESS_COMMA_SIG}"
        )
    );

    let long_secret = "k".repeat(130);
    assert_eq!(
        sign_access(&long_secret, "t1", "c1", "approve", &items(&["gh"])),
        LONG_ACCESS_SIG
    );

    let known = items(&["gh"]);
    assert_eq!(
        parse_access_items_known("gh — push", &known),
        (items(&["gh"]), Vec::new())
    );
}

#[test]
fn proceed_and_setup_match_python() {
    assert_eq!(sign_proceed("s3cr3t", "task 1", "plan-7"), PROCEED_SIG);
    assert!(verify_proceed_sig(
        "s3cr3t",
        "task 1",
        "plan-7",
        PROCEED_SIG
    ));
    assert!(!verify_proceed_sig(
        "s3cr3t",
        "task 1",
        "plan-8",
        PROCEED_SIG
    ));
    assert_eq!(
        proceed_link_with("http://b", "s3cr3t", "task 1", "plan-7"),
        format!("http://b/proceed?t=task+1&c=plan-7&s={PROCEED_SIG}")
    );

    assert_eq!(sign_setup("s3cr3t", "task 1"), SETUP_SIG);
    assert!(verify_setup_sig("s3cr3t", "task 1", SETUP_SIG));
    assert!(!verify_setup_sig("s3cr3t", "task 2", SETUP_SIG));
    let expected = format!("http://b/setup?t=task+1&s={SETUP_SIG}");
    assert_eq!(setup_link_with("http://b", "s3cr3t", "task 1"), expected);
    assert_eq!(setup_link("http://b", "s3cr3t", "task 1"), expected);
}

#[test]
fn verification_receipt_signing_matches_python() {
    let payload = json!({
        "tree": "abc123",
        "checks": [["cargo test", "ok"], ["lint", "0 warnings"]],
        "at": "2026-01-02T03:04:05+00:00",
        "clean": false,
    });
    assert_eq!(
        String::from_utf8(canonical_bytes(&payload)).unwrap(),
        r#"{"at":"2026-01-02T03:04:05+00:00","checks":[["cargo test","ok"],["lint","0 warnings"]],"clean":false,"tree":"abc123"}"#
    );
    assert_eq!(sign_payload("s3cr3t", &payload), PAYLOAD_SIG);
    assert_eq!(sign_payload("s3cr3t", &payload).len(), 64);
    assert!(verify_payload("s3cr3t", &payload, PAYLOAD_SIG));
    assert!(!verify_payload("s3cr3t", &payload, &PAYLOAD_SIG[..32]));
    assert!(!verify_payload(
        "s3cr3t",
        &payload,
        &PAYLOAD_SIG.to_uppercase()
    ));
    assert!(!verify_payload("wrong", &payload, PAYLOAD_SIG));
    let mut tampered = payload.clone();
    tampered["tree"] = json!("abcdef");
    assert!(!verify_payload("s3cr3t", &tampered, PAYLOAD_SIG));

    let doc = signed_document("s3cr3t", &payload);
    let keys: Vec<&str> = doc
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    assert_eq!(keys, vec!["payload", "sig"]);
    assert_eq!(doc["sig"], json!(PAYLOAD_SIG));
    assert_eq!(verified_payload("s3cr3t", &doc), Some(payload.clone()));
    assert_eq!(verified_payload("wrong", &doc), None);
    assert_eq!(verified_payload("s3cr3t", &payload), None);
    assert_eq!(verified_payload("s3cr3t", &json!([1, 2, 3])), None);

    let mut truncated_doc = doc.clone();
    truncated_doc["sig"] = json!(PAYLOAD_SIG[..32].to_string());
    assert_eq!(verified_payload("s3cr3t", &truncated_doc), None);
}

#[test]
fn verification_canonical_unicode_controls_and_long_secret() {
    let unicode = json!({
        "z": "é😀工具",
        "a": "line\n\t\"quote\"\\back\u{0001}\u{001f}",
        "arr": [3, {"b": true, "a": null}],
        "nested": {"y": "", "x": "ok"},
    });
    assert_eq!(
        String::from_utf8(canonical_bytes(&unicode)).unwrap(),
        "{\"a\":\"line\\n\\t\\\"quote\\\"\\\\back\\u0001\\u001f\",\"arr\":[3,{\"a\":null,\"b\":true}],\"nested\":{\"x\":\"ok\",\"y\":\"\"},\"z\":\"é😀工具\"}"
    );
    assert_eq!(sign_payload("s3cr3t", &unicode), UNICODE_PAYLOAD_SIG);
    assert!(verify_payload("s3cr3t", &unicode, UNICODE_PAYLOAD_SIG));

    let payload = json!({
        "tree": "abc123",
        "checks": [["cargo test", "ok"], ["lint", "0 warnings"]],
        "at": "2026-01-02T03:04:05+00:00",
        "clean": false,
    });
    let long_secret = "k".repeat(130);
    assert_eq!(sign_payload(&long_secret, &payload), LONG_PAYLOAD_SIG);
    assert_eq!(sign_payload("", &payload), EMPTY_SECRET_PAYLOAD_SIG);
}

#[test]
fn receipt_filename_matches_python() {
    assert_eq!(receipt_filename("task-1.a_b"), "task-1.a_b.json");
    assert_eq!(receipt_filename("a/b c"), "a_b_c.json");
    assert_eq!(receipt_filename(""), "task.json");
    assert_eq!(receipt_filename(".."), "task.json");
    assert_eq!(receipt_filename(&"x".repeat(200)).len(), 128 + 5);
}
