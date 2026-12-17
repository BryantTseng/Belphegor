//! Config-only `[secrets]` must reach the runtime env map so the runner signs
//! links with the same `WEBHOOK_SECRET` that routes verify against.

use std::collections::HashMap;

use belphegord::config::merge_secret_env;
use belphegord::report_store::{report_link, sign_report, verify_report_sig};

#[test]
fn config_secret_signs_reports_that_verify() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("config.toml");
    std::fs::write(&path, "[secrets]\nwebhook_secret = \"s3cr3t\"\n").unwrap();

    let mut env = HashMap::new();
    merge_secret_env(&mut env, &path);
    let secret = env.get("WEBHOOK_SECRET").cloned().unwrap_or_default();
    assert_eq!(secret, "s3cr3t");

    let sig = sign_report(&secret, "task 1", "comment-2");
    assert!(verify_report_sig(&secret, "task 1", "comment-2", &sig));
    assert!(!verify_report_sig("", "task 1", "comment-2", &sig));
    assert_eq!(
        report_link("http://b", &secret, "task 1", "comment-2"),
        format!("http://b/report?t=task+1&c=comment-2&s={sig}")
    );
}
