"""Deterministic post-run routing decisions (pure, no board I/O)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import prompts  # noqa: E402
from belphegor.agent_output import StatusQuality  # noqa: E402
from belphegor.routing import (  # noqa: E402
    COLUMN_NEED_ACTION,
    COLUMN_PENDING,
    RunSignals,
    RoutingDecision,
    decide_target_column,
)


def signals(**overrides) -> RunSignals:
    """Build RunSignals with a clean DONE baseline, overriding only what a test needs."""
    base = {"status": "DONE", "status_quality": StatusQuality.OK}
    base.update(overrides)
    return RunSignals(**base)


class RoutingMatrixTests(unittest.TestCase):
    def test_clean_done_goes_to_pending(self):
        decision = decide_target_column(signals())
        self.assertEqual(decision.column, COLUMN_PENDING)
        self.assertIn("clean DONE", decision.reason)
        self.assertEqual(decision.manual_followups, ())

    def test_done_with_unpushed_commits_goes_to_need_action(self):
        decision = decide_target_column(signals(unpushed_commits=3))
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("3 unpushed commit(s)", decision.reason)
        self.assertIn("push before finishing", decision.reason)

    def test_done_with_a_dirty_worktree_goes_to_need_action(self):
        decision = decide_target_column(signals(dirty_worktree=True))
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("uncommitted changes", decision.reason)

    def test_unknown_unpushed_count_does_not_block_a_clean_done(self):
        # None means "no upstream / never pushed": unknown, never "unpushed".
        decision = decide_target_column(signals(unpushed_commits=None))
        self.assertEqual(decision.column, COLUMN_PENDING)
        self.assertIn("clean DONE", decision.reason)

    def test_gate_signals_do_not_affect_a_non_done_status(self):
        decision = decide_target_column(
            signals(
                status="NEEDS_INPUT",
                status_quality=StatusQuality.OK,
                unpushed_commits=3,
                dirty_worktree=True,
            )
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("NEEDS_INPUT", decision.reason)
        self.assertNotIn("unpushed", decision.reason)
        self.assertNotIn("uncommitted", decision.reason)

    def test_done_with_any_open_checklist_item_goes_to_need_action(self):
        decision = decide_target_column(
            signals(open_checklist_items=("Deploy to staging",))
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("checklist", decision.reason)
        self.assertEqual(decision.manual_followups, ())

    def test_done_with_followups_item_goes_to_need_action_and_attaches_items(self):
        decision = decide_target_column(
            signals(
                open_checklist_items=("Merge the PR", "Deploy"),
                followup_items=("Merge the PR", "Deploy"),
            )
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertEqual(decision.manual_followups, ("Merge the PR", "Deploy"))

    def test_followup_items_are_deduplicated(self):
        decision = decide_target_column(
            signals(
                open_checklist_items=("Merge the PR",),
                followup_items=("Merge the PR", "Merge the PR"),
            )
        )
        self.assertEqual(decision.manual_followups, ("Merge the PR",))

    def test_needs_input_goes_to_need_action(self):
        decision = decide_target_column(
            signals(status="NEEDS_INPUT", status_quality=StatusQuality.OK)
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("NEEDS_INPUT", decision.reason)

    def test_blocked_goes_to_need_action_and_keeps_original_token(self):
        decision = decide_target_column(
            signals(
                status="NEEDS_INPUT",
                raw_status="BLOCKED",
                status_quality=StatusQuality.OK,
            )
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("BLOCKED", decision.reason)

    def test_unnormalized_blocked_still_maps_to_need_action(self):
        decision = decide_target_column(
            signals(status="BLOCKED", status_quality=StatusQuality.OK)
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("BLOCKED", decision.reason)

    def test_missing_status_goes_to_need_action(self):
        decision = decide_target_column(
            signals(status="NEEDS_INPUT", status_quality=StatusQuality.MISSING)
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("missing STATUS", decision.reason)

    def test_malformed_status_goes_to_need_action(self):
        decision = decide_target_column(
            signals(status="NEEDS_INPUT", status_quality=StatusQuality.MALFORMED)
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("malformed STATUS", decision.reason)

    def test_unreadable_checklist_goes_to_need_action(self):
        decision = decide_target_column(signals(checklist_unreadable=True))
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("checklist", decision.reason)

    def test_unreadable_checklist_is_not_hidden_by_a_pr(self):
        decision = decide_target_column(
            signals(checklist_unreadable=True, pr_present=True)
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("checklist", decision.reason)

    def test_access_request_goes_to_need_action(self):
        decision = decide_target_column(
            signals(
                status="NEEDS_INPUT",
                status_quality=StatusQuality.OK,
                access_requested=True,
            )
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("access request", decision.reason)

    def test_parsed_questions_go_to_need_action(self):
        decision = decide_target_column(
            signals(
                status="NEEDS_INPUT",
                status_quality=StatusQuality.OK,
                questions_parsed=True,
            )
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("question", decision.reason)

    def test_provider_error_goes_to_need_action(self):
        decision = decide_target_column(signals(provider_error=True))
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("provider error", decision.reason)

    def test_timeout_goes_to_need_action(self):
        decision = decide_target_column(signals(timed_out=True))
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("timed out", decision.reason)

    def test_forced_stop_goes_to_need_action(self):
        decision = decide_target_column(signals(forced_stop=True))
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("forced stop", decision.reason)

    def test_forced_stop_wins_over_clean_done(self):
        decision = decide_target_column(signals(forced_stop=True, pr_present=True))
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("forced stop", decision.reason)

    def test_pr_present_does_not_change_clean_done_routing(self):
        decision = decide_target_column(signals(pr_present=True))
        self.assertEqual(decision.column, COLUMN_PENDING)

    def test_pr_present_does_not_rescue_open_items(self):
        decision = decide_target_column(
            signals(pr_present=True, open_checklist_items=("Merge the PR",))
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)

    def test_missing_status_is_not_hidden_by_pr_present(self):
        decision = decide_target_column(
            signals(status="NEEDS_INPUT", status_quality=StatusQuality.MISSING, pr_present=True)
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("missing STATUS", decision.reason)

    def test_quality_accepts_plain_string_values(self):
        # Callers that deserialize signals should not need the enum.
        decision = decide_target_column(signals(status_quality="missing"))
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("missing STATUS", decision.reason)

    def test_unknown_status_with_ok_quality_needs_action(self):
        decision = decide_target_column(
            signals(status="MAYBE", status_quality=StatusQuality.OK)
        )
        self.assertEqual(decision.column, COLUMN_NEED_ACTION)
        self.assertIn("MAYBE", decision.reason)

    def test_blank_open_items_are_ignored(self):
        decision = decide_target_column(signals(open_checklist_items=("", "  ")))
        self.assertEqual(decision.column, COLUMN_PENDING)

    def test_decision_is_immutable(self):
        decision = RoutingDecision(COLUMN_PENDING, "ok")
        with self.assertRaises(Exception):
            decision.column = COLUMN_NEED_ACTION  # type: ignore[misc]


class PromptRoutingContractTests(unittest.TestCase):
    """The prompt contract the router relies on stays explicit."""

    def test_checklist_prompt_defines_followups_as_human_only(self):
        text = prompts.get_unit("system.checklist").default
        self.assertIn("`CHECKLIST: Follow-ups`", text)
        self.assertIn("merge the PR", text)
        self.assertIn("deploy", text)
        self.assertIn("restart a service", text)
        self.assertIn("configure secrets", text)
        self.assertIn("Need Action", text)
        self.assertIn("`Subagents & Tasks`", text)

    def test_repo_summary_requires_pr_url_marker(self):
        text = prompts.get_unit("system.repo_summary").default
        self.assertIn("PR_URL: <url>", text)
        self.assertIn("one `PR_URL: <url>` line per PR", text)
        # Existing summary contract must stay intact.
        self.assertIn("If you implemented changes", text)
        self.assertIn("PR URL", text)

    def test_plan_first_does_not_tell_agent_to_merge(self):
        text = prompts.get_unit("system.plan_first").default
        self.assertNotIn("merged PR", text)
        self.assertNotIn("deployed stack", text)
        # Zero writes: plan turns never touch production files.
        self.assertIn("Zero writes", text)
        # Human-only follow-ups are delegated to the checklist contract, which
        # still defines `CHECKLIST: Follow-ups`; plan-first only points at it.
        self.assertIn("reconcile the checklist first", text)
        self.assertIn("rules in the checklist block", text)
        self.assertIn(
            "`CHECKLIST: Follow-ups`",
            prompts.get_unit("system.checklist").default,
        )
        self.assertIn("STATUS: DONE", text)

    def test_status_prompt_explains_open_items_keep_need_action(self):
        text = prompts.get_unit("system.status").default
        self.assertIn("STATUS: DONE", text)
        self.assertIn("never Done", text)
        self.assertIn("Need Action", text)


if __name__ == "__main__":
    unittest.main()
