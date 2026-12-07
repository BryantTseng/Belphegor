"""Consistency tests for plan approval, signed links, access context and notifications."""

from __future__ import annotations

import inspect
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

from belphegor import agent_output, approvals, runtime  # noqa: E402
from belphegor import runner  # noqa: E402
from belphegor.runner import PLAN_APPROVE_RE  # noqa: E402
from providers import Comment, Label, Task  # noqa: E402
from report import format_qa_reply  # noqa: E402


def comment(cid: str, body: str = "") -> Comment:
    return Comment(id=cid, body_text=body, body_raw=body)


def pr_link(cid: str, number: int = 1) -> Comment:
    return comment(cid, f"🔗 Pull request: https://github.com/acme/repo/pull/{number}")


class PlanApproveRegexTests(unittest.TestCase):
    def test_existing_phrases_still_match(self):
        for phrase in (
            "do it",
            "Do it now",
            "proceed",
            "go ahead",
            "implement this",
            "start implementing",
            "approved to implement",
            "approve to implement",
            "LGTM — implement it",
        ):
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(PLAN_APPROVE_RE.match(phrase))

    def test_do_all_variants_match(self):
        for phrase in ("do all", "Do everything", "do all of it"):
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(PLAN_APPROVE_RE.match(phrase))

    def test_ambiguous_standalone_approvals_do_not_match(self):
        # Explicit implementation commands only: a bare acknowledgement must not
        # silently flip a plan-first card to direct mode.
        for phrase in (
            "yes",
            "Yes.",
            "ok",
            "OK!",
            "okay",
            "sounds good",
            "ship it",
            "approved",
            "lgtm",
        ):
            with self.subTest(phrase=phrase):
                self.assertIsNone(PLAN_APPROVE_RE.match(phrase))

    def test_qa_proceed_reply_still_matches(self):
        reply = format_qa_reply(
            [{"id": "q1", "prompt": "Pick", "options": [], "multi": False}],
            {"action": ["proceed"], "q1": ["Beta"]},
        )
        self.assertEqual(reply.splitlines()[0], "do it")
        self.assertIsNotNone(PLAN_APPROVE_RE.match(reply))
        self.assertIsNotNone(PLAN_APPROVE_RE.match("do it"))

    def test_numbered_and_bridge_lines_do_not_match(self):
        for phrase in (
            "1. Yes, please",
            "1. yes",
            "  2. ok",
            "[bridge:answers]\nyes",
            "yes please",
        ):
            with self.subTest(phrase=phrase):
                self.assertIsNone(PLAN_APPROVE_RE.match(phrase))

    def test_plan_approve_re_is_anchored(self):
        self.assertIsNone(PLAN_APPROVE_RE.match("please do it"))
        self.assertIsNone(PLAN_APPROVE_RE.match("some prose\nyes"))

    def test_bare_approve_is_not_a_plan_approval(self):
        # Bare `approve` is an access-decision command. Matching it here would
        # also flip a plan-first card to direct mode while the access request
        # stays pending.
        for phrase in ("approve", "Approve", "approve gh", "approved"):
            with self.subTest(phrase=phrase):
                self.assertIsNone(PLAN_APPROVE_RE.match(phrase))

    def test_blank_free_reply_resume_is_not_an_approval(self):
        # A blank free-reply resumes the plan-first flow with "continue"; it is
        # not a plan approval, so it must never flip the card to direct mode.
        reply = format_qa_reply([], {"action": ["free_reply"], "free_reply_text": ["  "]})
        self.assertEqual(reply, "continue")
        self.assertIsNone(PLAN_APPROVE_RE.match(reply))


class PlanApprovalGateTests(unittest.TestCase):
    def test_latest_genuine_note_decides(self):
        self.assertFalse(
            runner._plan_approval_pending(["do it", "wait, one more question"])
        )
        self.assertTrue(runner._plan_approval_pending(["wait", "do it"]))
        self.assertTrue(runner._plan_approval_pending(["do it"]))
        self.assertFalse(runner._plan_approval_pending([]))
        self.assertFalse(runner._plan_approval_pending(["ok"]))
        self.assertFalse(runner._plan_approval_pending(["yes"]))

    def test_bridge_notes_are_ignored_when_finding_latest_note(self):
        self.assertTrue(
            runner._plan_approval_pending(["do it", "[bridge] started run"])
        )
        self.assertFalse(
            runner._plan_approval_pending(["wait", "[bridge] started run"])
        )
        self.assertFalse(
            runner._plan_approval_pending(["[bridge] only bridge notes"])
        )


class PlanApprovalNoLabelMutationTests(unittest.TestCase):
    """Plan approval is a run-phase decision, never a label rewrite."""

    def _approved_task(self) -> Task:
        return Task(
            id="c1",
            title="Approved plan",
            labels=[
                Label(id="1", title=runtime.TRIGGER_LABEL),
                Label(id="2", title="session:abc-123"),
                Label(id="3", title=runtime.PLAN_FIRST_LABEL),
                Label(id="4", title=runtime.ORCHESTRATOR_LABEL),
            ],
        )

    def test_handle_approval_starts_implement_run_without_touching_labels(self):
        task = self._approved_task()
        comments = [comment("m1", "do it")]
        board = SimpleNamespace(
            get_task=mock.Mock(return_value=task),
            get_comments=mock.Mock(return_value=comments),
            current_bucket=lambda t: "to-do",
            is_from_bot=lambda c: False,
            add_label=mock.Mock(),
            remove_labels=mock.Mock(),
        )
        placeholder = SimpleNamespace(id="ph1")
        with (
            mock.patch.object(runtime, "BOARD", board, create=True),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy"), create=True),
            mock.patch.object(
                runner.run_events, "has_approved_plan", return_value=False
            ),
            mock.patch.object(runner.jobs, "acquire_slot", return_value=placeholder),
            mock.patch.object(runner, "run_task") as run_task,
        ):
            runner.handle("c1")

        # The approval must not add `direct`, drop `plan-first`, or make any
        # other label mutation.
        board.add_label.assert_not_called()
        board.remove_labels.assert_not_called()
        self.assertIn(runtime.PLAN_FIRST_LABEL, task.label_titles)
        self.assertNotIn(runtime.DIRECT_LABEL, task.label_titles)

        run_task.assert_called_once()
        args = run_task.call_args.args
        kwargs = run_task.call_args.kwargs
        # plan_only is positional in the current signature; accept a keyword
        # form too so a harmless refactor does not break the invariant.
        plan_only = kwargs.get("plan_only", args[8] if len(args) > 8 else None)
        self.assertFalse(plan_only)
        self.assertEqual(kwargs.get("run_kind"), "implement")
        self.assertEqual(kwargs.get("run_label"), "Implement approved plan")

    def test_already_approved_card_runs_non_plan_without_touching_labels(self):
        # A card whose journal already shows an approved plan must not re-enter
        # the plan phase, and the decision must not rewrite any labels.
        task = self._approved_task()
        comments = [comment("m1", "continue")]
        board = SimpleNamespace(
            get_task=mock.Mock(return_value=task),
            get_comments=mock.Mock(return_value=comments),
            current_bucket=lambda t: "to-do",
            is_from_bot=lambda c: False,
            add_label=mock.Mock(),
            remove_labels=mock.Mock(),
        )
        placeholder = SimpleNamespace(id="ph1")
        with (
            mock.patch.object(runtime, "BOARD", board, create=True),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy"), create=True),
            mock.patch.object(runner.run_events, "has_approved_plan", return_value=True),
            mock.patch.object(runner.jobs, "acquire_slot", return_value=placeholder),
            mock.patch.object(runner, "run_task") as run_task,
        ):
            runner.handle("c1")

        board.add_label.assert_not_called()
        board.remove_labels.assert_not_called()
        self.assertIn(runtime.PLAN_FIRST_LABEL, task.label_titles)
        self.assertNotIn(runtime.DIRECT_LABEL, task.label_titles)

        run_task.assert_called_once()
        args = run_task.call_args.args
        kwargs = run_task.call_args.kwargs
        plan_only = kwargs.get("plan_only", args[8] if len(args) > 8 else None)
        self.assertFalse(plan_only)
        self.assertFalse(kwargs.get("plan_approved"))
        self.assertNotEqual(kwargs.get("run_kind"), "plan")


class LegacyModeReconcileTests(unittest.TestCase):
    def test_mode_less_legacy_task_is_reconciled(self):
        task = SimpleNamespace(id="c1", label_titles=["agy", "worktree"])
        reconciled = SimpleNamespace(
            id="c1", label_titles=["agy", "worktree", "plan-first", "orchestrator"]
        )
        with mock.patch.object(
            runner.intake, "reconcile_default_labels", return_value=reconciled
        ) as rec:
            self.assertIs(runner._reconcile_legacy_mode(task), reconciled)
        rec.assert_called_once_with(task)

    def test_direct_legacy_task_is_not_reconciled(self):
        task = SimpleNamespace(id="c1", label_titles=["agy", "direct"])
        with mock.patch.object(runner.intake, "reconcile_default_labels") as rec:
            self.assertIs(runner._reconcile_legacy_mode(task), task)
        rec.assert_not_called()

    def test_just_do_it_legacy_task_is_not_reconciled(self):
        task = SimpleNamespace(id="c1", label_titles=["just-do-it"])
        with mock.patch.object(runner.intake, "reconcile_default_labels") as rec:
            self.assertIs(runner._reconcile_legacy_mode(task), task)
        rec.assert_not_called()

    def test_mode_label_match_is_case_insensitive(self):
        for title in ("Plan-First", "DIRECT", "Just-Do-It"):
            with self.subTest(title=title):
                task = SimpleNamespace(id="c1", label_titles=[title])
                with mock.patch.object(runner.intake, "reconcile_default_labels") as rec:
                    self.assertIs(runner._reconcile_legacy_mode(task), task)
                rec.assert_not_called()


class LegacyModeHandleWiringTests(unittest.TestCase):
    def test_handle_reconciles_mode_less_session_card_without_dispatching(self):
        task = Task(
            id="c1",
            title="Legacy card",
            labels=[
                Label(id="1", title=runtime.TRIGGER_LABEL),
                Label(id="2", title="session:abc-123"),
            ],
        )
        reconciled = Task(
            id="c1",
            title="Legacy card",
            labels=[
                Label(id="1", title=runtime.TRIGGER_LABEL),
                Label(id="2", title="session:abc-123"),
                Label(id="3", title=runtime.PLAN_FIRST_LABEL),
                Label(id="4", title=runtime.ORCHESTRATOR_LABEL),
            ],
        )
        board = SimpleNamespace(
            get_task=mock.Mock(return_value=task),
            get_comments=mock.Mock(return_value=[]),
            current_bucket=lambda t: "to-do",
            is_from_bot=lambda c: False,
        )
        with (
            mock.patch.object(runtime, "BOARD", board, create=True),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy"), create=True),
            mock.patch.object(
                runner.intake, "reconcile_default_labels", return_value=reconciled
            ) as rec,
            mock.patch.object(runner.jobs, "acquire_slot") as acquire,
            mock.patch.object(runner, "run_task") as run_task,
        ):
            runner.handle("c1")
        rec.assert_called_once_with(task)
        acquire.assert_not_called()
        run_task.assert_not_called()


class PlanKindSlotAcquireTests(unittest.TestCase):
    def test_handle_acquires_plan_kind_for_plan_only_new_session(self):
        for plan_only, expected in ((True, "plan"), (False, "run")):
            with self.subTest(plan_only=plan_only):
                task = Task(
                    id="c1",
                    title="Card",
                    labels=[
                        Label(id="1", title=runtime.TRIGGER_LABEL),
                        Label(id="2", title=runtime.PLAN_FIRST_LABEL),
                    ],
                )
                board = SimpleNamespace(
                    get_task=mock.Mock(return_value=task),
                    get_comments=mock.Mock(return_value=[]),
                    current_bucket=lambda t: "to-do",
                    is_from_bot=lambda c: False,
                )
                placeholder = SimpleNamespace(id="ph1")
                with (
                    mock.patch.object(runtime, "BOARD", board, create=True),
                    mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy"), create=True),
                    mock.patch.object(runner, "needs_intake", return_value=False),
                    mock.patch.object(runner, "is_plan_first", return_value=plan_only),
                    mock.patch.object(runner.intake, "reconcile_default_labels", return_value=task),
                    mock.patch.object(
                        runner.prompt_build, "build_task_prompt", return_value="prompt"
                    ),
                    mock.patch.object(runner.jobs, "acquire_slot", return_value=placeholder) as acquire,
                    mock.patch.object(runner.jobs, "finish_job"),
                    mock.patch.object(runner, "run_task") as run_task,
                ):
                    runner.handle("c1")
                self.assertEqual(acquire.call_args.args[2], expected)
                run_task.assert_called_once()


class LinkStillOpenTests(unittest.TestCase):
    def test_empty_comments_closed(self):
        self.assertFalse(agent_output.link_still_open([], "c1"))

    def test_empty_comment_id_preserves_open(self):
        self.assertTrue(agent_output.link_still_open([comment("c1")], ""))

    def test_missing_target_closed(self):
        self.assertFalse(agent_output.link_still_open([comment("c1")], "missing"))

    def test_newest_target_open(self):
        self.assertTrue(agent_output.link_still_open([comment("c1")], "c1"))

    def test_trailing_pr_links_keep_link_open(self):
        comments = [comment("report"), pr_link("pr1", 1), pr_link("pr2", 2)]
        self.assertTrue(agent_output.link_still_open(comments, "report"))

    def test_non_pr_trailing_comment_closes_link(self):
        comments = [comment("report"), comment("answer", "1. yes")]
        self.assertFalse(agent_output.link_still_open(comments, "report"))

    def test_allow_pr_links_false_requires_newest(self):
        comments = [comment("report"), pr_link("pr1")]
        self.assertFalse(
            agent_output.link_still_open(comments, "report", allow_pr_links=False)
        )
        self.assertTrue(
            agent_output.link_still_open([pr_link("pr1")], "pr1", allow_pr_links=False)
        )

    def test_report_still_open_delegates(self):
        comments = [comment("report"), pr_link("pr1")]
        self.assertEqual(
            agent_output._report_still_open(comments, "report"),
            agent_output.link_still_open(comments, "report"),
        )
        self.assertTrue(agent_output._report_still_open(comments, "report"))


class SplitStatusTests(unittest.TestCase):
    def test_trailing_blank_lines(self):
        body, status = agent_output.split_status("Body\n\nSTATUS: DONE\n\n")
        self.assertEqual((body, status), ("Body", "DONE"))

    def test_optional_trailing_period(self):
        body, status = agent_output.split_status("Body\n\nSTATUS: DONE.\n")
        self.assertEqual((body, status), ("Body", "DONE"))

    def test_blocked_maps_to_needs_input(self):
        body, status = agent_output.split_status("Body\nSTATUS: BLOCKED")
        self.assertEqual((body, status), ("Body", "NEEDS_INPUT"))

    def test_missing_status_needs_input(self):
        body, status = agent_output.split_status("Body only")
        self.assertEqual((body, status), ("Body only", "NEEDS_INPUT"))

    def test_status_line_is_stripped_from_body(self):
        body, status = agent_output.split_status("Line one\n\nLine two\n\nSTATUS: NEEDS_INPUT")
        self.assertEqual(status, "NEEDS_INPUT")
        self.assertEqual(body, "Line one\n\nLine two")


class StatusParseQualityTests(unittest.TestCase):
    """parse_status reports why a status was (or was not) understood."""

    def test_ok_status(self):
        parsed = agent_output.parse_status_detail("Body\n\nSTATUS: DONE")
        self.assertEqual(parsed.body, "Body")
        self.assertEqual(parsed.status, "DONE")
        self.assertEqual(parsed.raw_status, "DONE")
        self.assertEqual(parsed.quality, agent_output.StatusQuality.OK)

    def test_tuple_wrapper_returns_body_status_quality(self):
        self.assertEqual(
            agent_output.parse_status("Body\n\nSTATUS: DONE"),
            ("Body", "DONE", agent_output.StatusQuality.OK),
        )

    def test_missing_status_is_explicit(self):
        parsed = agent_output.parse_status_detail("Body only")
        self.assertEqual(parsed.body, "Body only")
        self.assertEqual(parsed.status, "NEEDS_INPUT")
        self.assertEqual(parsed.raw_status, "")
        self.assertEqual(parsed.quality, agent_output.StatusQuality.MISSING)

    def test_malformed_token_is_explicit(self):
        parsed = agent_output.parse_status_detail("Body\n\nSTATUS: MAYBE")
        self.assertEqual((parsed.body, parsed.status), ("Body", "NEEDS_INPUT"))
        self.assertEqual(parsed.quality, agent_output.StatusQuality.MALFORMED)

    def test_empty_status_token_is_malformed(self):
        parsed = agent_output.parse_status_detail("Body\n\nSTATUS:")
        self.assertEqual(parsed.status, "NEEDS_INPUT")
        self.assertEqual(parsed.quality, agent_output.StatusQuality.MALFORMED)

    def test_blocked_maps_to_needs_input_but_keeps_original(self):
        parsed = agent_output.parse_status_detail("Body\nSTATUS: BLOCKED")
        self.assertEqual(parsed.status, "NEEDS_INPUT")
        self.assertEqual(parsed.raw_status, "BLOCKED")
        self.assertEqual(parsed.quality, agent_output.StatusQuality.OK)

    def test_markdown_wrappers_are_tolerated(self):
        for line in (
            "**STATUS: DONE**",
            "`STATUS: DONE`",
            '"STATUS: DONE"',
            "> STATUS: DONE",
            "STATUS: DONE.",
            "**STATUS: NEEDS_INPUT**",
        ):
            with self.subTest(line=line):
                parsed = agent_output.parse_status_detail(f"Body\n\n{line}")
                self.assertEqual(parsed.body, "Body")
                self.assertEqual(parsed.quality, agent_output.StatusQuality.OK)
                self.assertNotIn("STATUS:", parsed.body)

    def test_trailing_fence_after_status_is_tolerated(self):
        parsed = agent_output.parse_status_detail("Body\n\nSTATUS: DONE\n```\n")
        self.assertEqual((parsed.body, parsed.status), ("Body", "DONE"))
        self.assertEqual(parsed.quality, agent_output.StatusQuality.OK)

    def test_status_wrapped_in_a_fence_is_tolerated(self):
        parsed = agent_output.parse_status_detail("Body\n\n```text\nSTATUS: DONE\n```\n")
        self.assertEqual((parsed.body, parsed.status), ("Body", "DONE"))
        self.assertEqual(parsed.quality, agent_output.StatusQuality.OK)

    def test_last_status_line_wins(self):
        parsed = agent_output.parse_status_detail(
            "Body\n\nSTATUS: NEEDS_INPUT\n\nSTATUS: DONE"
        )
        self.assertEqual(parsed.status, "DONE")
        self.assertEqual(parsed.quality, agent_output.StatusQuality.OK)

    def test_prose_after_status_is_malformed(self):
        parsed = agent_output.parse_status_detail("Body\n\nSTATUS: DONE\n\nThanks!")
        self.assertEqual(parsed.status, "NEEDS_INPUT")
        self.assertEqual(parsed.quality, agent_output.StatusQuality.MALFORMED)

    def test_split_status_stays_missing_status_needs_input(self):
        # Backwards-compatible wrapper: existing callers keep the old default.
        self.assertEqual(
            agent_output.split_status("Body only"), ("Body only", "NEEDS_INPUT")
        )


class ReservedChecklistTests(unittest.TestCase):
    def test_followups_is_reserved_and_append_only(self):
        for name in ("Follow-ups", "follow-ups", "  FOLLOW-UPS  "):
            with self.subTest(name=name):
                self.assertTrue(agent_output._is_reserved_checklist(name))

    def test_subagents_list_stays_reserved(self):
        self.assertTrue(agent_output._is_reserved_checklist("Subagents & Tasks"))

    def test_ordinary_checklists_are_not_reserved(self):
        self.assertFalse(agent_output._is_reserved_checklist("Implementation"))


class PrUrlRegexTests(unittest.TestCase):
    def test_github_com_url_still_matches(self):
        self.assertTrue(
            agent_output.PR_URL_RE.fullmatch("https://github.com/acme/repo/pull/12")
        )

    def test_github_enterprise_host_matches(self):
        for url in (
            "https://github.acme.internal/acme/repo/pull/12",
            "https://git.acme.io:8443/acme/repo/pull/12",
        ):
            with self.subTest(url=url):
                self.assertTrue(agent_output.PR_URL_RE.fullmatch(url))

    def test_trailing_punctuation_is_not_part_of_the_match(self):
        match = agent_output.PR_URL_RE.search(
            "See https://github.acme.internal/acme/repo/pull/12."
        )
        self.assertIsNotNone(match)
        self.assertEqual(
            match.group(0), "https://github.acme.internal/acme/repo/pull/12"
        )


class AccessRequestBlockTests(unittest.TestCase):
    def test_no_reason_adds_no_why_line(self):
        block = approvals.access_request_block("t1", "c1", ["aws:prod"])
        self.assertIn(approvals.ACCESS_REQUEST_HEAD, block)
        self.assertNotIn("_Why:_", block)

    def test_header_is_h3_with_items_on_the_marker_line(self):
        block = approvals.access_request_block(
            "t1", "c1", ["gh", "aws:prod"], reason="Need it."
        )
        head = next(line for line in block.splitlines() if approvals.ACCESS_REQUEST_HEAD in line)
        self.assertEqual(head, "### 🔐 Access requested: `gh`, `aws:prod`")
        # Items lead the marker line; the old bold wrapper is gone.
        self.assertNotIn(f"**{approvals.ACCESS_REQUEST_HEAD}**", block)
        self.assertEqual(block.count(approvals.ACCESS_REQUEST_HEAD), 1)

    def test_reason_rendered_after_header(self):
        block = approvals.access_request_block(
            "t1", "c1", ["aws:prod"], reason="Need to deploy the stack."
        )
        self.assertIn("\n\n_Why:_ Need to deploy the stack.", block)
        self.assertLess(
            block.index(approvals.ACCESS_REQUEST_HEAD), block.index("_Why:_")
        )

    def test_reason_whitespace_is_normalized(self):
        block = approvals.access_request_block(
            "t1", "c1", ["gh"], reason="  Push\n\t the   branch  "
        )
        self.assertIn("\n\n_Why:_ Push the branch\n", block)
        self.assertNotIn("\t", block)
        self.assertNotIn("  ", block)

    def test_reason_is_truncated(self):
        long_reason = "x" * 400
        block = approvals.access_request_block("t1", "c1", ["aws:prod"], reason=long_reason)
        self.assertIn("x" * 300, block)
        self.assertNotIn("x" * 301, block)

    def test_reason_truncation_happens_after_normalization(self):
        block = approvals.access_request_block(
            "t1", "c1", ["gh"], reason=("word " * 100).strip()
        )
        why = next(line for line in block.splitlines() if line.startswith("_Why:_"))
        self.assertLessEqual(len(why[len("_Why:_ "):]), 300)


def fake_board(comments):
    return SimpleNamespace(
        get_comments=mock.Mock(return_value=comments),
        post_user_comment=mock.Mock(),
        task_url=lambda task_id: f"http://board/{task_id}",
    )


class ProceedClickTests(unittest.TestCase):
    def test_trailing_pr_link_does_not_invalidate_do_it_link(self):
        comments = [comment("m9"), pr_link("pr1")]
        board = fake_board(comments)
        sig = approvals.sign_proceed("c1", "m9")
        with mock.patch.object(runtime, "BOARD", board, create=True), mock.patch.object(
            runner.jobs, "enqueue"
        ) as enq:
            status, _ = approvals.handle_proceed_click("POST", f"t=c1&c=m9&s={sig}")
        self.assertEqual(status, 200)
        board.post_user_comment.assert_called_once_with("c1", "do it")
        enq.assert_called_once_with("c1")

    def test_user_answer_still_closes_do_it_link(self):
        comments = [comment("m9"), comment("m10", "1. yes")]
        board = fake_board(comments)
        sig = approvals.sign_proceed("c1", "m9")
        with mock.patch.object(runtime, "BOARD", board, create=True):
            status, _ = approvals.handle_proceed_click("POST", f"t=c1&c=m9&s={sig}")
        self.assertEqual(status, 409)


class RequestStillOpenTests(unittest.TestCase):
    def test_trailing_pr_link_keeps_request_open_and_targets_by_id(self):
        comments = [
            comment(
                "request",
                approvals.access_request_block("c1", "request", ["aws:prod"]),
            ),
            pr_link("pr1"),
        ]
        board = fake_board(comments)
        with mock.patch.object(runtime, "BOARD", board, create=True):
            self.assertTrue(approvals.request_still_open("c1", "request"))

    def test_target_without_access_header_closed(self):
        comments = [comment("request", "just a report"), pr_link("pr1")]
        board = fake_board(comments)
        with mock.patch.object(runtime, "BOARD", board, create=True):
            self.assertFalse(approvals.request_still_open("c1", "request"))

    def test_newer_user_comment_closes_request(self):
        comments = [
            comment("request", f"{approvals.ACCESS_REQUEST_HEAD} `aws:prod`"),
            comment("answer", "1. yes"),
        ]
        board = fake_board(comments)
        with mock.patch.object(runtime, "BOARD", board, create=True):
            self.assertFalse(approvals.request_still_open("c1", "request"))


class RunTaskConsistencyTests(unittest.TestCase):
    """Integration-style tests around run_task publication and notifications."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(
        self,
        reply: str,
        *,
        plan_only: bool = False,
        access_items=None,
        order: list[str] | None = None,
        run_kind: str | None = None,
        run_label: str | None = None,
        plan_approved: bool = False,
    ):
        task = Task(id="c1", title="Card")
        board = mock.Mock()
        board.sync_attachments_in.return_value = []
        board.move_to.return_value = True
        board.get_task.return_value = task
        board.open_checklist_items.return_value = []
        board.publish = mock.Mock()
        agent = SimpleNamespace(
            name="agy",
            agent_workdir=lambda c: c,
            run_task=mock.Mock(
                return_value=SimpleNamespace(
                    text=reply, session_id=None, is_error=False, model=""
                )
            ),
            extract_skills_used=lambda *a, **k: [],
        )
        placeholder = SimpleNamespace(id="ph1")
        notify = mock.Mock()
        save_report = mock.Mock()
        access_block = mock.Mock(return_value="\n\nACCESS_BLOCK")
        proceed_block = mock.Mock(return_value="\n\nPROCEED_BLOCK")
        parse_items = (
            mock.Mock(return_value=(list(access_items), [])) if access_items else mock.Mock()
        )

        if order is None:
            ensure_workspace = mock.patch.object(
                runner.workspace, "ensure_task_workspace", return_value=(self.cwd, None)
            )
        else:
            def _ensure_workspace(*_a, **_k):
                order.append("ensure_task_workspace")
                return self.cwd, None

            ensure_workspace = mock.patch.object(
                runner.workspace, "ensure_task_workspace", side_effect=_ensure_workspace
            )

        patches = [
            mock.patch.object(runtime, "BOARD", board, create=True),
            mock.patch.object(runtime, "AGENT", agent, create=True),
            mock.patch.object(runtime, "FORCE", mock.Mock(is_set=lambda: False), create=True),
            mock.patch.object(runtime, "RUN_SLOTS", SimpleNamespace(release=mock.Mock()), create=True),
            mock.patch.object(runtime, "REPORTS_DIR", Path(self.tmp.name) / "reports", create=True),
            mock.patch.object(runner.skills_pack, "enabled", return_value=False),
            ensure_workspace,
            mock.patch.object(runner.workspace, "_ensure_git_exclude"),
            mock.patch.object(runner.workspace, "commit_run", return_value=None),
            mock.patch.object(runner.pr_links, "collect_pr_links", return_value=([], [])),
            mock.patch.object(runner.prompt_build, "system_prompt", return_value=""),
            mock.patch.object(runner, "is_orchestrator", return_value=True),
            mock.patch.object(runner.approvals, "credentials_for", return_value=({}, [])),
            mock.patch.object(runner.approvals, "access_request_block", access_block),
            mock.patch.object(runner.approvals, "proceed_block", proceed_block),
            mock.patch.object(runner.notifications, "notify", notify),
            mock.patch.object(runner, "save_report", save_report),
            mock.patch.object(runner, "report_link", return_value="http://report/1"),
            mock.patch.object(runner.run_events, "start_run", return_value="run1"),
            mock.patch.object(runner.run_events, "finish_run"),
        ]
        if access_items:
            patches.append(mock.patch.object(runner.approvals, "parse_access_items", parse_items))
        if order is not None:
            def _move_to(_task, bucket):
                order.append(f"move_to:{bucket}")
                return True

            patches.append(mock.patch.object(runner.kanban, "move_to", side_effect=_move_to))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        run_kwargs = {"run_kind": run_kind, "run_label": run_label}
        # The approval signal may travel as an explicit `plan_approved` flag or
        # be derived from `run_kind`; pass it only when run_task accepts it so
        # the report-phase contract is tested either way.
        if "plan_approved" in inspect.signature(runner.run_task).parameters:
            run_kwargs["plan_approved"] = plan_approved
        runner.run_task(
            task,
            "c1",
            None,
            True,
            "prompt",
            False,
            [],
            placeholder,
            plan_only=plan_only,
            **run_kwargs,
        )
        return SimpleNamespace(
            board=board,
            notify=notify,
            access_block=access_block,
            proceed_block=proceed_block,
            save_report=save_report,
        )

    def test_notification_uses_reply_summary_not_report_link(self):
        ctx = self._run(
            "Short summary text.\n\nMore detail here.\n\nSTATUS: NEEDS_INPUT"
        )
        ctx.notify.assert_called()
        detail = ctx.notify.call_args.args[2]
        self.assertEqual(detail, "Short summary text.")
        self.assertNotIn("http://report/1", detail)

    def test_notification_strips_leading_tldr_label(self):
        ctx = self._run("TL;DR: Ship the fix.\n\nMore detail.\n\nSTATUS: NEEDS_INPUT")
        detail = ctx.notify.call_args.args[2]
        self.assertEqual(detail, "Ship the fix.")
        self.assertNotIn("TL;DR", detail)

    def test_access_request_block_receives_reply_reason(self):
        ctx = self._run(
            "Need AWS to deploy.\n\nACCESS_REQUEST: aws:prod\n\nSTATUS: NEEDS_INPUT",
            access_items=["aws:prod"],
        )
        ctx.access_block.assert_called_once()
        self.assertEqual(ctx.access_block.call_args.kwargs.get("reason"), "Need AWS to deploy.")

    def test_proceed_block_is_not_suppressed_by_access_footer(self):
        ctx = self._run(
            "Need AWS to deploy.\n\nACCESS_REQUEST: aws:prod\n\nSTATUS: NEEDS_INPUT",
            plan_only=True,
            access_items=["aws:prod"],
        )
        published = ctx.board.publish.call_args.args[2]
        self.assertIn("ACCESS_BLOCK", published)
        self.assertIn("PROCEED_BLOCK", published)
        ctx.proceed_block.assert_called_once_with("c1", "ph1")

    def test_plan_only_missing_questions_warns(self):
        with self.assertLogs("bridge", level="WARNING") as logs:
            self._run("Just a plan.\n\nSTATUS: NEEDS_INPUT", plan_only=True)
        self.assertTrue(
            any("no parsed QUESTIONS block" in line for line in logs.output),
            logs.output,
        )

    def _report_payload(self, ctx) -> dict:
        self.assertTrue(ctx.save_report.called, "save_report was not called")
        return ctx.save_report.call_args.args[1]

    def test_report_metadata_mode_is_always_plan_first(self):
        ctx = self._run(
            "Implemented.\n\nSTATUS: DONE",
            plan_only=False,
            run_kind="implement",
            plan_approved=True,
        )
        payload = self._report_payload(ctx)
        self.assertEqual(payload["mode"], "plan-first")

    def test_report_metadata_phase_plan(self):
        ctx = self._run("Planned.\n\nSTATUS: NEEDS_INPUT", plan_only=True, run_kind="plan")
        payload = self._report_payload(ctx)
        self.assertEqual(payload["phase"], "plan")
        self.assertEqual(payload["mode"], "plan-first")

    def test_report_metadata_phase_implement(self):
        ctx = self._run(
            "Implemented.\n\nSTATUS: DONE",
            plan_only=False,
            run_kind="implement",
            plan_approved=True,
        )
        payload = self._report_payload(ctx)
        self.assertEqual(payload["phase"], "implement")
        self.assertEqual(payload["mode"], "plan-first")

    def test_report_metadata_phase_follow_up(self):
        ctx = self._run(
            "Answered.\n\nSTATUS: NEEDS_INPUT",
            plan_only=False,
            run_kind="follow-up",
        )
        payload = self._report_payload(ctx)
        self.assertEqual(payload["phase"], "follow-up")
        self.assertEqual(payload["mode"], "plan-first")

    def test_doing_move_happens_before_workspace_setup(self):
        order: list[str] = []
        self._run("Done.\n\nSTATUS: NEEDS_INPUT", order=order)
        doing = f"move_to:{runtime.BUCKET_DOING}"
        self.assertIn(doing, order)
        self.assertIn("ensure_task_workspace", order)
        self.assertLess(
            order.index(doing),
            order.index("ensure_task_workspace"),
            order,
        )

    def test_planning_move_happens_before_workspace_setup(self):
        order: list[str] = []
        self._run("Plan ready.\n\nSTATUS: NEEDS_INPUT", plan_only=True, order=order)
        planning = f"move_to:{runtime.BUCKET_PLANNING}"
        doing = f"move_to:{runtime.BUCKET_DOING}"
        self.assertIn(planning, order)
        self.assertNotIn(doing, order)
        self.assertIn("ensure_task_workspace", order)
        self.assertLess(
            order.index(planning),
            order.index("ensure_task_workspace"),
            order,
        )

    def test_status_done_run_moves_to_need_action_never_done(self):
        ctx = self._run("Implemented.\n\nSTATUS: DONE", plan_only=False)
        buckets = [call.args[1] for call in ctx.board.move_to.call_args_list]
        self.assertIn(runtime.BUCKET_NEEDS_ACTION, buckets)
        self.assertNotIn("done", buckets)


if __name__ == "__main__":
    unittest.main()
