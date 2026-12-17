//! Access-decision application, label grants, prompt notes, and gh fence wiring.

use std::collections::HashMap;
use std::path::Path;

use belphegord::approvals_format::{
    self, ACCESS_COLOR, ACCESS_REQUEST_HEAD, apply_access_decisions, credentials_for, gh_fence_env,
    latest_access_request, parse_access_command,
};
use belphegord::preview_support::CommentRow;

fn known() -> Vec<String> {
    ["gh", "deploy", "azure"]
        .iter()
        .map(|item| item.to_string())
        .collect()
}

fn strings(items: &[&str]) -> Vec<String> {
    items.iter().map(|item| item.to_string()).collect()
}

fn comment(body: &str, is_bot: bool) -> CommentRow {
    CommentRow {
        body_text: body.to_string(),
        is_bot,
    }
}

fn request_row(items: &[&str]) -> CommentRow {
    let display = items
        .iter()
        .map(|item| format!("`{item}`"))
        .collect::<Vec<_>>()
        .join(", ");
    comment(
        &format!("report\n{ACCESS_REQUEST_HEAD} {display}\n\n*or reply*"),
        true,
    )
}

#[test]
fn bare_approve_grants_latest_request_items_and_note() {
    let comments = vec![request_row(&["gh", "deploy"])];
    assert_eq!(
        latest_access_request(&comments, ACCESS_REQUEST_HEAD),
        strings(&["gh", "deploy"])
    );
    let decisions = apply_access_decisions(&comments, &["approve".to_string()], &known());
    assert_eq!(decisions.granted, strings(&["gh", "deploy"]));
    assert!(
        decisions.notes[0].contains("The user APPROVED access: gh, deploy"),
        "{:?}",
        decisions.notes
    );
    assert_eq!(ACCESS_COLOR, "7e57c2");
}

#[test]
fn explicit_subset_approves_only_requested_item() {
    let comments = vec![request_row(&["gh", "deploy"])];
    let decisions = apply_access_decisions(&comments, &["approve gh".to_string()], &known());
    assert_eq!(decisions.granted, strings(&["gh"]));
    assert!(decisions.notes[0].contains("The user APPROVED access: gh"));
}

#[test]
fn deny_grants_nothing() {
    let comments = vec![request_row(&["gh", "deploy"])];
    for command in ["deny", "deny gh"] {
        let decisions = apply_access_decisions(&comments, &[command.to_string()], &known());
        assert!(decisions.granted.is_empty(), "{command}");
        assert!(
            decisions
                .notes
                .iter()
                .any(|note| note.contains("The user DENIED access")),
            "{command}: {:?}",
            decisions.notes
        );
    }
}

#[test]
fn stale_and_unknown_requests_are_rejected() {
    let known = known();
    let unknown = apply_access_decisions(
        &[request_row(&["gh"])],
        &["approve deploy".to_string()],
        &known,
    );
    assert!(unknown.granted.is_empty());
    assert!(
        unknown
            .notes
            .iter()
            .any(|note| note.contains("not part of the latest access request"))
    );

    let superseded = vec![
        request_row(&["gh"]),
        comment("approve gh", false),
        comment("never mind", false),
    ];
    let stale = apply_access_decisions(&superseded, &["approve gh".to_string()], &known);
    assert!(stale.granted.is_empty());
    assert!(stale.notes.iter().any(|note| note.contains("superseded")));
}

#[test]
fn duplicate_commands_are_idempotent() {
    let comments = vec![request_row(&["gh"])];
    let decisions = apply_access_decisions(
        &comments,
        &["approve gh".to_string(), "approve gh".to_string()],
        &known(),
    );
    assert_eq!(decisions.granted, strings(&["gh"]));
    assert_eq!(decisions.notes.len(), 1);
    assert_eq!(
        parse_access_command("approve gh"),
        Some(("approve".to_string(), strings(&["gh"])))
    );
    assert!(parse_access_command("approved").is_none());
}

#[test]
fn granted_gh_turns_fence_off_while_ungranted_stays_fenced() {
    let dir = tempfile::tempdir().unwrap();
    let config = dir.path().join("config.toml");
    std::fs::write(
        &config,
        "[tools.gh]\ncheck = \"true\"\nopens_pr = true\n[tools.deploy]\ncheck = \"true\"\nenv = { GH_TOKEN = \"deploy-token\" }\n",
    )
    .unwrap();
    let tmpdir = dir.path().join("run");
    assert!(gh_fence_env(&strings(&["gh"]), &tmpdir, &config).is_empty());
    assert!(gh_fence_env(&strings(&["deploy"]), &tmpdir, &config).contains_key("GH_CONFIG_DIR"));

    let (creds, errors) = credentials_for(&strings(&["deploy"]), &tmpdir, &config);
    assert!(errors.is_empty(), "{errors:?}");
    assert_eq!(creds["GH_TOKEN"], "deploy-token");

    // Fence fails closed when gh is not granted, but tool-provided credentials win.
    let fence = gh_fence_env(&strings(&["deploy"]), &tmpdir, &config);
    let mut extra_env = fence;
    extra_env.extend(creds);
    assert_eq!(extra_env["GH_TOKEN"], "deploy-token");
    assert_eq!(
        extra_env["GH_CONFIG_DIR"],
        tmpdir.to_string_lossy().to_string()
    );
    assert_eq!(
        approvals_format::available_access_kinds_for(Path::new(&config)),
        strings(&["gh", "deploy"])
    );

    let (granted_env, granted_errors) = credentials_for(&strings(&["gh"]), &tmpdir, &config);
    assert!(granted_errors.is_empty());
    assert!(granted_env.is_empty());
    assert!(!extra_env.is_empty());
    let mut map: HashMap<String, String> = HashMap::new();
    map.extend(gh_fence_env(&strings(&["gh"]), &tmpdir, &config));
    assert!(map.is_empty());
}
