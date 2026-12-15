//! Pure, deterministic post-run routing decisions, mirroring
//! `belphegor/routing.py`.
//!
//! The runner collects the facts about a finished run and asks for a target
//! column. This module performs no board IO and holds no state, so the policy
//! stays unit-testable in isolation.

/// Logical destination: the runtime's "need action" bucket.
pub const COLUMN_NEED_ACTION: &str = "need action";
/// Logical destination: a clean finish (the runner maps it to its pending bucket).
pub const COLUMN_PENDING: &str = "pending";
/// Interrupt-with-message: the next turn is queued, so the card keeps its column.
pub const COLUMN_UNCHANGED: &str = "unchanged";

/// How confidently the trailing `STATUS:` line was parsed
/// (`agent_output.StatusQuality`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StatusQuality {
    Ok,
    Missing,
    Malformed,
}

impl StatusQuality {
    /// `routing._quality`: unknown strings degrade to `Malformed`.
    pub fn parse(value: &str) -> Self {
        match value {
            "ok" => Self::Ok,
            "missing" => Self::Missing,
            "malformed" => Self::Malformed,
            _ => Self::Malformed,
        }
    }
}

/// Facts about one finished run that influence routing (`routing.RunSignals`).
#[derive(Clone, Debug)]
pub struct RunSignals {
    pub status: String,
    pub status_quality: StatusQuality,
    pub raw_status: String,
    pub provider_error: bool,
    pub timed_out: bool,
    pub forced_stop: bool,
    pub access_requested: bool,
    pub questions_parsed: bool,
    pub checklist_unreadable: bool,
    pub open_checklist_items: Vec<String>,
    pub followup_items: Vec<String>,
    pub pr_present: bool,
    /// `""` (not cancelled), `"steer"` (interrupt with a message) or `"stop"`.
    pub cancel_reason: String,
    /// Commits on HEAD not on the upstream/remote ref; `None` means unknown.
    pub unpushed_commits: Option<i64>,
    /// Tracked files modified but not committed.
    pub dirty_worktree: bool,
}

impl Default for RunSignals {
    fn default() -> Self {
        Self {
            status: "NEEDS_INPUT".to_string(),
            status_quality: StatusQuality::Missing,
            raw_status: String::new(),
            provider_error: false,
            timed_out: false,
            forced_stop: false,
            access_requested: false,
            questions_parsed: false,
            checklist_unreadable: false,
            open_checklist_items: Vec::new(),
            followup_items: Vec::new(),
            pr_present: false,
            cancel_reason: String::new(),
            unpushed_commits: None,
            dirty_worktree: false,
        }
    }
}

/// Destination plus a human-readable reason and manual follow-ups.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RoutingDecision {
    pub column: &'static str,
    pub reason: String,
    pub manual_followups: Vec<String>,
}

fn clean_items(items: &[String]) -> Vec<String> {
    let mut seen: Vec<&str> = Vec::new();
    let mut cleaned = Vec::new();
    for raw in items {
        let item = raw.trim();
        if !item.is_empty() && !seen.contains(&item) {
            seen.push(item);
            cleaned.push(item.to_string());
        }
    }
    cleaned
}

/// Deterministic target column for `signals` (`decide_target_column`).
pub fn decide_target_column(signals: &RunSignals) -> RoutingDecision {
    let quality = signals.status_quality;
    let status = signals.status.trim().to_uppercase();
    let mut raw_status = signals.raw_status.trim().to_uppercase();
    let status = if status == "BLOCKED" {
        if raw_status.is_empty() {
            raw_status = "BLOCKED".to_string();
        }
        "NEEDS_INPUT".to_string()
    } else {
        status
    };
    let open_items = clean_items(&signals.open_checklist_items);
    let manual_followups = clean_items(&signals.followup_items);

    let need_action = |reason: String| RoutingDecision {
        column: COLUMN_NEED_ACTION,
        reason,
        manual_followups: manual_followups.clone(),
    };

    // A user interrupt outranks every other signal.
    let cancel = signals.cancel_reason.trim().to_lowercase();
    if cancel == "steer" {
        return RoutingDecision {
            column: COLUMN_UNCHANGED,
            reason: "interrupted by user; follow-up turn queued".to_string(),
            manual_followups: Vec::new(),
        };
    }
    if !cancel.is_empty() {
        return need_action(format!("stopped by user ({cancel})"));
    }

    // Hard failures first: always visible, never inferred as DONE.
    if signals.forced_stop {
        return need_action("forced stop interrupted the run".to_string());
    }
    if signals.timed_out {
        return need_action("run timed out".to_string());
    }
    if signals.provider_error {
        return need_action("provider error".to_string());
    }
    if signals.checklist_unreadable {
        return need_action("checklist items could not be read".to_string());
    }
    if quality == StatusQuality::Missing {
        return need_action("missing STATUS line".to_string());
    }
    if quality == StatusQuality::Malformed {
        return need_action("malformed STATUS line".to_string());
    }

    if signals.access_requested {
        return need_action("access request pending".to_string());
    }
    if signals.questions_parsed {
        return need_action("questions need answers".to_string());
    }
    if status != "DONE" {
        if raw_status == "NEEDS_INPUT" || raw_status == "BLOCKED" {
            return need_action(format!("STATUS: {raw_status}"));
        }
        let shown = if status.is_empty() {
            "unknown"
        } else {
            &status
        };
        return need_action(format!("STATUS: {shown} is not DONE"));
    }

    if !open_items.is_empty() {
        return need_action(format!(
            "{} open checklist item(s) remaining",
            open_items.len()
        ));
    }

    // Bridge-side DONE gate: local-only merges, fixups or uncommitted tracked
    // files mean the work is not actually delivered.
    let unpushed = signals.unpushed_commits.unwrap_or(0);
    if unpushed > 0 {
        return need_action(format!(
            "{unpushed} unpushed commit(s); push before finishing"
        ));
    }
    if signals.dirty_worktree {
        return need_action(
            "uncommitted changes present; commit and push before finishing".to_string(),
        );
    }

    RoutingDecision {
        column: COLUMN_PENDING,
        reason: "clean DONE".to_string(),
        manual_followups: Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn signals() -> RunSignals {
        RunSignals {
            status: "DONE".to_string(),
            status_quality: StatusQuality::Ok,
            ..RunSignals::default()
        }
    }

    #[test]
    fn clean_done_goes_to_pending() {
        let decision = decide_target_column(&signals());
        assert_eq!(decision.column, COLUMN_PENDING);
        assert!(decision.reason.contains("clean DONE"));
        assert!(decision.manual_followups.is_empty());
    }

    #[test]
    fn done_gate_blocks_unpushed_and_dirty_work() {
        let decision = decide_target_column(&RunSignals {
            unpushed_commits: Some(3),
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_NEED_ACTION);
        assert!(decision.reason.contains("3 unpushed commit(s)"));
        assert!(decision.reason.contains("push before finishing"));

        let decision = decide_target_column(&RunSignals {
            dirty_worktree: true,
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_NEED_ACTION);
        assert!(decision.reason.contains("uncommitted changes"));

        // None means "no upstream / never pushed": unknown, not unpushed.
        assert_eq!(
            decide_target_column(&RunSignals {
                unpushed_commits: None,
                ..signals()
            })
            .column,
            COLUMN_PENDING
        );
    }

    #[test]
    fn gate_signals_do_not_affect_a_non_done_status() {
        let decision = decide_target_column(&RunSignals {
            status: "NEEDS_INPUT".to_string(),
            unpushed_commits: Some(3),
            dirty_worktree: true,
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_NEED_ACTION);
        assert!(decision.reason.contains("NEEDS_INPUT"));
        assert!(!decision.reason.contains("unpushed"));
        assert!(!decision.reason.contains("uncommitted"));
    }

    #[test]
    fn open_checklist_items_and_followups_route_to_need_action() {
        let decision = decide_target_column(&RunSignals {
            open_checklist_items: vec!["Deploy to staging".to_string()],
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_NEED_ACTION);
        assert!(decision.reason.contains("checklist"));

        let decision = decide_target_column(&RunSignals {
            open_checklist_items: vec!["Merge the PR".to_string(), "Deploy".to_string()],
            followup_items: vec![
                "Merge the PR".to_string(),
                "Deploy".to_string(),
                "Merge the PR".to_string(),
            ],
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_NEED_ACTION);
        assert_eq!(decision.manual_followups, vec!["Merge the PR", "Deploy"]);

        let decision = decide_target_column(&RunSignals {
            open_checklist_items: vec![String::new(), "  ".to_string()],
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_PENDING);
    }

    #[test]
    fn status_and_quality_matrix() {
        let decision = decide_target_column(&RunSignals {
            status: "NEEDS_INPUT".to_string(),
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_NEED_ACTION);
        assert!(decision.reason.contains("NEEDS_INPUT"));

        // Normalized status keeps the original BLOCKED token in the reason.
        let decision = decide_target_column(&RunSignals {
            status: "NEEDS_INPUT".to_string(),
            raw_status: "BLOCKED".to_string(),
            ..signals()
        });
        assert!(decision.reason.contains("BLOCKED"));

        // Unnormalized BLOCKED still maps defensively.
        let decision = decide_target_column(&RunSignals {
            status: "BLOCKED".to_string(),
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_NEED_ACTION);
        assert!(decision.reason.contains("BLOCKED"));

        let decision = decide_target_column(&RunSignals {
            status: "NEEDS_INPUT".to_string(),
            status_quality: StatusQuality::Missing,
            ..signals()
        });
        assert!(decision.reason.contains("missing STATUS"));

        let decision = decide_target_column(&RunSignals {
            status: "NEEDS_INPUT".to_string(),
            status_quality: StatusQuality::Malformed,
            ..signals()
        });
        assert!(decision.reason.contains("malformed STATUS"));

        // Deserialized plain strings are accepted.
        let decision = decide_target_column(&RunSignals {
            status: "NEEDS_INPUT".to_string(),
            status_quality: StatusQuality::parse("missing"),
            ..signals()
        });
        assert!(decision.reason.contains("missing STATUS"));
        assert_eq!(StatusQuality::parse("junk"), StatusQuality::Malformed);

        let decision = decide_target_column(&RunSignals {
            status: "MAYBE".to_string(),
            ..signals()
        });
        assert!(decision.reason.contains("MAYBE"));
    }

    #[test]
    fn failure_and_review_signals() {
        for (signals, needle) in [
            (
                RunSignals {
                    provider_error: true,
                    ..signals()
                },
                "provider error",
            ),
            (
                RunSignals {
                    timed_out: true,
                    ..signals()
                },
                "timed out",
            ),
            (
                RunSignals {
                    forced_stop: true,
                    ..signals()
                },
                "forced stop",
            ),
            (
                RunSignals {
                    checklist_unreadable: true,
                    ..signals()
                },
                "checklist",
            ),
            (
                RunSignals {
                    access_requested: true,
                    status: "NEEDS_INPUT".to_string(),
                    ..signals()
                },
                "access request",
            ),
            (
                RunSignals {
                    questions_parsed: true,
                    status: "NEEDS_INPUT".to_string(),
                    ..signals()
                },
                "question",
            ),
            (
                RunSignals {
                    checklist_unreadable: true,
                    pr_present: true,
                    ..signals()
                },
                "checklist",
            ),
            (
                RunSignals {
                    forced_stop: true,
                    pr_present: true,
                    ..signals()
                },
                "forced stop",
            ),
        ] {
            let decision = decide_target_column(&signals);
            assert_eq!(decision.column, COLUMN_NEED_ACTION);
            assert!(
                decision.reason.contains(needle),
                "{} missing {needle}",
                decision.reason
            );
        }
    }

    #[test]
    fn pr_presence_never_changes_a_clean_done() {
        let decision = decide_target_column(&RunSignals {
            pr_present: true,
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_PENDING);

        let decision = decide_target_column(&RunSignals {
            pr_present: true,
            open_checklist_items: vec!["Merge the PR".to_string()],
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_NEED_ACTION);
    }

    #[test]
    fn user_interrupts_outrank_failures() {
        let decision = decide_target_column(&RunSignals {
            cancel_reason: "steer".to_string(),
            provider_error: true,
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_UNCHANGED);
        assert!(decision.reason.contains("follow-up turn queued"));

        let decision = decide_target_column(&RunSignals {
            cancel_reason: "stop".to_string(),
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_NEED_ACTION);
        assert_eq!(decision.reason, "stopped by user (stop)");

        let decision = decide_target_column(&RunSignals {
            cancel_reason: "  ".to_string(),
            ..signals()
        });
        assert_eq!(decision.column, COLUMN_PENDING);
    }

    #[test]
    fn followups_are_attached_to_need_action_only() {
        let decision = decide_target_column(&RunSignals {
            followup_items: vec!["Deploy".to_string()],
            provider_error: true,
            ..signals()
        });
        assert_eq!(decision.manual_followups, vec!["Deploy"]);
    }
}
