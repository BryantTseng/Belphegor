//! Pure task/session classification helpers, ported from `belphegor/task_model.py`.

use crate::journal::clean_run_label;
use crate::preview_support::CommentRow;

pub const SESSION_PREFIX: &str = "session:";
pub const ACCESS_PREFIX: &str = "access:";
pub const BRIDGE_NOTE_PREFIX: &str = "[bridge]";
pub const AUDIT_REQUEST_LABEL: &str = "audit-request";

/// Session IDs belong to the provider that created them.
pub fn session_id_is_compatible(provider: &str, session_id: &str) -> bool {
    match provider.trim().to_lowercase().as_str() {
        "opencode" => session_id.starts_with("ses"),
        "claude" => !session_id.starts_with("ses"),
        _ => true,
    }
}

/// First compatible `session:<id>` label, in label order.
pub fn session_of<'a>(labels: &'a [String], agent_name: &str) -> Option<&'a str> {
    labels.iter().find_map(|title| {
        let sid = title.strip_prefix(SESSION_PREFIX)?;
        session_id_is_compatible(agent_name, sid).then_some(sid)
    })
}

/// User comments posted after the bot's last comment, oldest first.
pub fn pending_user_comments(comments: &[CommentRow]) -> Vec<String> {
    let mut pending: Vec<String> = Vec::new();
    for comment in comments.iter().rev() {
        if comment.is_bot {
            break;
        }
        let text = comment.body_text.trim();
        if !text.is_empty() {
            pending.push(text.to_string());
        }
    }
    pending.reverse();
    pending
}

fn is_access_command(text: &str) -> bool {
    for keyword in ["approve", "deny"] {
        if text
            .get(..keyword.len())
            .is_some_and(|head| head.eq_ignore_ascii_case(keyword))
        {
            return match text[keyword.len()..].chars().next() {
                None => true,
                Some(ch) => !(ch.is_alphanumeric() || ch == '_'),
            };
        }
    }
    false
}

fn latest_actionable_pending(pending: &[String]) -> String {
    for raw in pending.iter().rev() {
        let text = raw.trim();
        if text.is_empty() || text.starts_with(BRIDGE_NOTE_PREFIX) || is_access_command(text) {
            continue;
        }
        return text.to_string();
    }
    String::new()
}

/// Return `(kind, label)` describing why this run is starting.
///
/// `kind` is one of `implement`, `plan`, `new`, `follow-up` or `resume`.
/// `_resume` is accepted for signature parity; the decision does not need it.
#[allow(clippy::too_many_arguments)]
pub fn describe_run_intent(
    card_title: &str,
    pending: &[String],
    new_session: bool,
    plan_only: bool,
    plan_approved: bool,
    _resume: bool,
    access_only: bool,
    max_len: usize,
) -> (String, String) {
    let title = clean_run_label(card_title, max_len);
    if plan_approved {
        return (
            "implement".to_string(),
            "Implement approved plan".to_string(),
        );
    }
    if new_session && plan_only {
        let label = clean_run_label(&format!("Plan — {title}"), max_len);
        return (
            "plan".to_string(),
            if label.is_empty() {
                "Plan".to_string()
            } else {
                label
            },
        );
    }
    if new_session {
        return (
            "new".to_string(),
            if title.is_empty() {
                "New session".to_string()
            } else {
                title
            },
        );
    }
    let text = if access_only {
        String::new()
    } else {
        latest_actionable_pending(pending)
    };
    if text.is_empty() {
        let label = clean_run_label(&format!("Continue — {title}"), max_len);
        return (
            "resume".to_string(),
            if label.is_empty() {
                "Continue".to_string()
            } else {
                label
            },
        );
    }
    ("follow-up".to_string(), clean_run_label(&text, max_len))
}

/// Deterministic, title-free branch name for a fresh worktree.
///
/// shortcut: local SHA-1 duplicate of `preview_support`'s private helper;
/// dedupe when that helper becomes `pub(crate)`.
pub fn branch_placeholder(task_id: &str) -> String {
    let digest = sha1_hex(task_id.as_bytes());
    format!("wip-{}", &digest[..8])
}

fn sha1_hex(data: &[u8]) -> String {
    let mut h: [u32; 5] = [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0];
    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut message = data.to_vec();
    message.push(0x80);
    while message.len() % 64 != 56 {
        message.push(0);
    }
    message.extend_from_slice(&bit_len.to_be_bytes());
    for chunk in message.as_chunks::<64>().0 {
        let mut words = [0u32; 80];
        for (index, word) in words.iter_mut().take(16).enumerate() {
            *word = u32::from_be_bytes([
                chunk[index * 4],
                chunk[index * 4 + 1],
                chunk[index * 4 + 2],
                chunk[index * 4 + 3],
            ]);
        }
        for index in 16..80 {
            words[index] =
                (words[index - 3] ^ words[index - 8] ^ words[index - 14] ^ words[index - 16])
                    .rotate_left(1);
        }
        let (mut a, mut b, mut c, mut d, mut e) = (h[0], h[1], h[2], h[3], h[4]);
        for (index, &word) in words.iter().enumerate() {
            let (f, k) = match index {
                0..=19 => ((b & c) | ((!b) & d), 0x5A827999),
                20..=39 => (b ^ c ^ d, 0x6ED9EBA1),
                40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1BBCDC),
                _ => (b ^ c ^ d, 0xCA62C1D6),
            };
            let temp = a
                .rotate_left(5)
                .wrapping_add(f)
                .wrapping_add(e)
                .wrapping_add(k)
                .wrapping_add(word);
            e = d;
            d = c;
            c = b.rotate_left(30);
            b = a;
            a = temp;
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
    }
    let mut digest = String::with_capacity(40);
    for word in h {
        digest.push_str(&format!("{word:08x}"));
    }
    digest
}

/// True when `branch` is this card's placeholder, with or without `-<n>`.
pub fn is_placeholder_branch(branch: Option<&str>, task_id: &str) -> bool {
    let Some(name) = branch.map(str::trim).filter(|name| !name.is_empty()) else {
        return false;
    };
    let placeholder = branch_placeholder(task_id);
    if name == placeholder {
        return true;
    }
    let Some(suffix) = name.strip_prefix(&format!("{placeholder}-")) else {
        return false;
    };
    !suffix.is_empty() && suffix.chars().all(|ch| ch.is_ascii_digit())
}

/// Return `scratch`, `worktree`, `in-place`, or `None`.
///
/// `has_workdir` is the membership test for the board key (Python's
/// `board_key not in workdirs()`).
#[allow(clippy::too_many_arguments)]
pub fn workspace_mode_of<F: Fn(&str) -> bool>(
    labels: &[String],
    board_name: &str,
    has_workdir: F,
    scratch_label: &str,
    worktree_label: &str,
    inplace_label: &str,
    just_do_it_label: &str,
    repo_label_prefix: &str,
) -> Option<String> {
    let low: Vec<String> = labels
        .iter()
        .map(|label| label.trim().to_lowercase())
        .collect();
    let board_key = board_name.trim().to_lowercase();
    if !board_key.is_empty() && !has_workdir(&board_key) {
        return Some(scratch_label.to_string());
    }
    if low.iter().any(|label| label == scratch_label) {
        return Some(scratch_label.to_string());
    }
    if low
        .iter()
        .any(|label| *label == just_do_it_label.to_lowercase())
    {
        return Some(worktree_label.to_string());
    }
    if low.iter().any(|label| label == inplace_label) {
        return Some(inplace_label.to_string());
    }
    if low.iter().any(|label| label == worktree_label) {
        return Some(worktree_label.to_string());
    }
    if low.iter().any(|label| label.starts_with(repo_label_prefix)) {
        return Some(worktree_label.to_string());
    }
    if !board_key.is_empty() {
        return Some(worktree_label.to_string());
    }
    None
}

/// Plan-first is mandatory; the historical `direct`/`just-do-it` labels are ignored.
pub fn execution_mode_of() -> &'static str {
    "plan-first"
}

/// True while a run must stay plan-only (no `implement` journal run yet).
pub fn is_plan_first(approved: bool) -> bool {
    !approved
}

pub fn is_orchestrator() -> bool {
    true
}

pub fn granted_access(labels: &[String]) -> Vec<String> {
    labels
        .iter()
        .filter_map(|title| title.strip_prefix(ACCESS_PREFIX).map(str::to_string))
        .collect()
}

pub fn wants_audit(labels: &[String]) -> bool {
    labels.iter().any(|title| title == AUDIT_REQUEST_LABEL)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn comment(body: &str, is_bot: bool) -> CommentRow {
        CommentRow {
            body_text: body.to_string(),
            is_bot,
        }
    }

    #[test]
    fn branch_placeholder_is_sha1_based_and_recognized() {
        assert_eq!(branch_placeholder("abc"), "wip-a9993e36");
        let placeholder = branch_placeholder("card-1");
        assert!(is_placeholder_branch(Some(&placeholder), "card-1"));
        assert!(is_placeholder_branch(
            Some(&format!("{placeholder}-2")),
            "card-1"
        ));
        assert!(!is_placeholder_branch(
            Some(&format!("{placeholder}-x")),
            "card-1"
        ));
        assert!(!is_placeholder_branch(Some("feature-x"), "card-1"));
        assert!(!is_placeholder_branch(Some(""), "card-1"));
        assert!(!is_placeholder_branch(None, "card-1"));
    }

    #[test]
    fn session_compatibility_matches_provider() {
        assert!(session_id_is_compatible("opencode", "ses_abc"));
        assert!(!session_id_is_compatible("opencode", "550e8400-e29b"));
        assert!(session_id_is_compatible("claude", "550e8400-e29b"));
        assert!(!session_id_is_compatible("claude", "ses_abc"));
        assert!(session_id_is_compatible("other", "anything"));
        assert!(session_id_is_compatible(" OpenCode ", "ses_abc"));
    }

    #[test]
    fn session_of_skips_incompatible_markers() {
        let labels = vec![
            "ai".to_string(),
            "session:550e8400-e29b".to_string(),
            "session:ses_good".to_string(),
        ];
        assert_eq!(session_of(&labels, "opencode"), Some("ses_good"));
        assert_eq!(session_of(&labels, "claude"), Some("550e8400-e29b"));
        let none = vec!["session:550e8400-e29b".to_string()];
        assert_eq!(session_of(&none, "opencode"), None);
    }

    #[test]
    fn pending_comments_stop_at_bot_and_keep_order() {
        let comments = vec![
            comment("old", false),
            comment("bot", true),
            comment("  first  ", false),
            comment("   ", false),
            comment("second", false),
        ];
        assert_eq!(pending_user_comments(&comments), vec!["first", "second"]);
    }

    #[test]
    fn describe_run_intent_kinds_and_labels() {
        let run = |pending: &[String],
                   new_session: bool,
                   plan_only: bool,
                   plan_approved: bool,
                   access_only: bool| {
            describe_run_intent(
                "Improve card",
                pending,
                new_session,
                plan_only,
                plan_approved,
                false,
                access_only,
                64,
            )
        };

        assert_eq!(
            run(&[], true, true, true, false),
            (
                "implement".to_string(),
                "Implement approved plan".to_string()
            )
        );
        assert_eq!(
            run(&[], true, true, false, false),
            ("plan".to_string(), "Plan — Improve card".to_string())
        );
        assert_eq!(
            run(&[], true, false, false, false),
            ("new".to_string(), "Improve card".to_string())
        );
        assert_eq!(
            describe_run_intent("", &[], true, false, false, false, false, 64),
            ("new".to_string(), "New session".to_string())
        );
        assert_eq!(
            run(&[], false, false, false, false),
            ("resume".to_string(), "Continue — Improve card".to_string())
        );

        let pending = vec![
            "[bridge] note".to_string(),
            "approve gh".to_string(),
            "  please fix the bug  ".to_string(),
        ];
        assert_eq!(
            run(&pending, false, false, false, false),
            ("follow-up".to_string(), "please fix the bug".to_string())
        );
        assert_eq!(
            run(&pending, false, false, false, true),
            ("resume".to_string(), "Continue — Improve card".to_string())
        );

        let (_, label) = describe_run_intent(
            "A very long title that should be shortened",
            &[],
            true,
            true,
            false,
            false,
            false,
            12,
        );
        assert!(label.chars().count() <= 12);
    }

    #[test]
    fn access_labels_and_audit_request() {
        let labels = vec![
            "repo:x".to_string(),
            "access:gh".to_string(),
            "ai".to_string(),
            "access:deploy".to_string(),
        ];
        assert_eq!(granted_access(&labels), vec!["gh", "deploy"]);
        assert!(!wants_audit(&labels));
        assert!(wants_audit(&[
            "ai".to_string(),
            "audit-request".to_string()
        ]));
    }

    #[test]
    fn workspace_modes_match_python_precedence() {
        let mode = |labels: &[String], board: &str, has_workdir: bool| {
            let allow: std::collections::HashSet<String> = if has_workdir {
                ["app"].iter().map(|s| s.to_string()).collect()
            } else {
                Default::default()
            };
            workspace_mode_of(
                labels,
                board,
                |key| allow.contains(key),
                "scratch",
                "worktree",
                "in-place",
                "just-do-it",
                "repo:",
            )
        };

        assert_eq!(mode(&[], "", false), None);
        assert_eq!(mode(&[], "app", false).as_deref(), Some("scratch"));
        assert_eq!(mode(&[], "app", true).as_deref(), Some("worktree"));
        assert_eq!(
            mode(&["scratch".to_string()], "app", true).as_deref(),
            Some("scratch")
        );
        assert_eq!(
            mode(&["just-do-it".to_string()], "", false).as_deref(),
            Some("worktree")
        );
        assert_eq!(
            mode(&["in-place".to_string()], "app", true).as_deref(),
            Some("in-place")
        );
        assert_eq!(
            mode(&["repo:app".to_string()], "", false).as_deref(),
            Some("worktree")
        );
        assert_eq!(
            mode(&["worktree".to_string()], "app", true).as_deref(),
            Some("worktree")
        );
        assert_eq!(
            mode(&["scratch".to_string()], "general", false).as_deref(),
            Some("scratch")
        );
    }

    #[test]
    fn plan_first_and_execution_mode_are_mandatory() {
        assert!(is_plan_first(false));
        assert!(!is_plan_first(true));
        assert_eq!(execution_mode_of(), "plan-first");
        assert!(is_orchestrator());
    }
}
