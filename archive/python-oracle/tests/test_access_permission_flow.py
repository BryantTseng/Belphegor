"""Access-request parsing, decide API, native report access, and gh credential fence."""

from __future__ import annotations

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

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor import approvals, reports, runner, runtime, task_model  # noqa: E402
from providers import Comment  # noqa: E402
import report  # noqa: E402


class _FakeTool:
    def __init__(self, kind: str, opens_pr: bool = False):
        self.kind = kind
        self.description = kind
        self.opens_pr = opens_pr


FAKE_TOOLS = {
    "gh": _FakeTool("gh", opens_pr=True),
    "gitlab": _FakeTool("gitlab", opens_pr=True),
    "deploy": _FakeTool("deploy"),
    "azure": _FakeTool("azure"),
}


def _tool_patch():
    return mock.patch.object(approvals, "load_access_tools", return_value=FAKE_TOOLS)


class AccessParseTests(unittest.TestCase):
    def setUp(self):
        p = _tool_patch()
        p.start()
        self.addCleanup(p.stop)

    def test_real_failing_string_em_dash_and_backticked_branch(self):
        items, errors = approvals.parse_access_items(
            "gh — to push `kanban/x` and open the fix pr."
        )
        self.assertEqual(items, ["gh"])
        self.assertEqual(errors, [])

    def test_multi_item_list_with_trailing_prose(self):
        items, errors = approvals.parse_access_items("gh, deploy — deploy the stack")
        self.assertEqual(items, ["gh", "deploy"])
        self.assertEqual(errors, [])

    def test_parenthetical_prose_is_ignored(self):
        self.assertEqual(
            approvals.parse_access_items("`gh` (to open a PR)"), (["gh"], [])
        )

    def test_backticked_multi_item_list(self):
        self.assertEqual(
            approvals.parse_access_items("`gh`, `deploy`"), (["gh", "deploy"], [])
        )

    def test_stored_block_remainder_with_bold_marker(self):
        # Legacy stored comment: `**🔐 Access requested:** \`gh\``. The raw
        # remainder starts with the closing bold `**`, so the fallback scan
        # must still recover the item.
        self.assertEqual(approvals.parse_access_items("** `gh`"), (["gh"], []))

    def test_legacy_bold_block_still_parses_and_recovers_reason(self):
        body = "**🔐 Access requested:** `gh`\n\n_Why:_ push the branch"
        raw = body.split(approvals.ACCESS_REQUEST_HEAD, 1)[1]
        self.assertEqual(approvals.parse_access_items(raw), (["gh"], []))
        self.assertEqual(reports._access_reason_from_body(body), "push the branch")

    def test_latest_access_request_returns_clean_items_for_new_block(self):
        block = approvals.access_request_block(
            "t1", "c1", ["gh", "deploy"], reason="Need to ship."
        )
        comments = [Comment(id="c1", body_text=block)]
        self.assertEqual(
            task_model.latest_access_request(
                comments,
                is_from_bot=lambda c: True,
                marker=approvals.ACCESS_REQUEST_HEAD,
            ),
            ["gh", "deploy"],
        )

    def test_bare_approve_grants_new_block_items(self):
        block = approvals.access_request_block(
            "t1", "c1", ["gh", "deploy"], reason="Need to ship."
        )
        board = SimpleNamespace(
            get_comments=lambda task_id: [Comment(id="c1", body_text=block)],
            add_label=mock.Mock(),
            is_from_bot=lambda c: True,
        )
        task = SimpleNamespace(id="t1")
        with mock.patch.object(runtime, "BOARD", board, create=True):
            notes = approvals.apply_access_decisions(task, board.get_comments("t1"), ["approve"])
        self.assertIn("The user APPROVED access: gh, deploy", notes[0])
        board.add_label.assert_any_call("t1", "access:gh", approvals.ACCESS_COLOR)
        board.add_label.assert_any_call("t1", "access:deploy", approvals.ACCESS_COLOR)

    def test_parse_from_real_access_request_block(self):
        block = approvals.access_request_block(
            "t1", "c1", ["gh", "deploy"], reason="Need to ship."
        )
        raw = block.split(approvals.ACCESS_REQUEST_HEAD, 1)[1]
        self.assertEqual(approvals.parse_access_items(raw), (["gh", "deploy"], []))

    def test_unknown_tool_is_an_error_not_an_item(self):
        items, errors = approvals.parse_access_items("foo")
        self.assertEqual(items, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("foo", errors[0])

    def test_mixed_known_and_unknown(self):
        items, errors = approvals.parse_access_items("gh, nope — do it")
        self.assertEqual(items, ["gh"])
        self.assertEqual(len(errors), 1)
        self.assertIn("nope", errors[0])

    def test_variant_form_is_an_error_not_an_item(self):
        items, errors = approvals.parse_access_items("aws:prod")
        self.assertEqual(items, [])
        self.assertTrue(errors)
        self.assertIn("bare tool kinds", errors[0])

    def test_fallback_scans_whole_text_for_known_tools(self):
        self.assertEqual(
            approvals.parse_access_items("please grant me gh access"), (["gh"], [])
        )

    def test_fallback_does_not_match_gh_inside_through(self):
        self.assertEqual(
            approvals.parse_access_items("push through the build"), ([], [])
        )


class _FakeBoard:
    def __init__(self, comments: list[Comment] | None = None):
        self.comments = list(comments or [])
        self.user_comments: list[tuple[str, str]] = []

    def get_comments(self, task_id: str) -> list[Comment]:
        return self.comments

    def post_user_comment(self, task_id: str, text: str) -> None:
        self.user_comments.append((task_id, text))

    def task_url(self, task_id: str) -> str:
        return f"http://board/{task_id}"


class DecideAccessTests(unittest.TestCase):
    def setUp(self):
        p = _tool_patch()
        p.start()
        self.addCleanup(p.stop)

    def _board(self, *comments: Comment) -> _FakeBoard:
        return _FakeBoard(comments)

    def _request(self, items: list[str], reason: str = "") -> str:
        return approvals.access_request_block("t1", "c1", items, reason=reason)

    def _call(self, board, action, items=None):
        with (
            mock.patch.object(runtime, "BOARD", board, create=True),
            mock.patch.object(approvals.jobs, "enqueue") as enqueue,
        ):
            status, msg = approvals.decide_access("t1", "c1", action, items)
        return status, msg, enqueue

    def test_approve_uses_pending_items(self):
        body = self._request(["gh"])
        board = self._board(Comment(id="c1", body_text=body))
        status, msg, enqueue = self._call(board, "approve")
        self.assertEqual(status, 200)
        self.assertEqual(board.user_comments, [("t1", "approve gh")])
        enqueue.assert_called_once_with("t1")
        self.assertEqual(msg, "Access approved: gh. The agent will resume shortly.")

    def test_deny_uses_pending_items(self):
        body = self._request(["gh"])
        board = self._board(Comment(id="c1", body_text=body))
        status, msg, enqueue = self._call(board, "deny")
        self.assertEqual(status, 200)
        self.assertEqual(board.user_comments, [("t1", "deny gh")])
        enqueue.assert_called_once_with("t1")
        self.assertEqual(msg, "Access denied: gh. The agent will continue shortly.")

    def test_multi_item_request_approves_all_by_default(self):
        body = self._request(["gh", "deploy"])
        board = self._board(Comment(id="c1", body_text=body))
        status, _msg, _enqueue = self._call(board, "approve")
        self.assertEqual(status, 200)
        self.assertEqual(board.user_comments, [("t1", "approve gh deploy")])

    def test_explicit_subset_is_allowed(self):
        body = self._request(["gh", "deploy"])
        board = self._board(Comment(id="c1", body_text=body))
        status, _msg, _enqueue = self._call(board, "approve", ["gh"])
        self.assertEqual(status, 200)
        self.assertEqual(board.user_comments, [("t1", "approve gh")])

    def test_stale_request_is_rejected(self):
        body = self._request(["gh"])
        board = self._board(
            Comment(id="c1", body_text=body),
            Comment(id="c2", body_text="user reply"),
        )
        status, msg, enqueue = self._call(board, "approve")
        self.assertEqual(status, 409)
        self.assertEqual(msg, "This request was already answered or superseded.")
        self.assertEqual(board.user_comments, [])
        enqueue.assert_not_called()

    def test_item_not_in_request_is_rejected(self):
        body = self._request(["gh"])
        board = self._board(Comment(id="c1", body_text=body))
        status, msg, _enqueue = self._call(board, "approve", ["deploy"])
        self.assertEqual(status, 400)
        self.assertIn("deploy", msg)
        self.assertEqual(board.user_comments, [])

    def test_bad_action_is_rejected(self):
        body = self._request(["gh"])
        board = self._board(Comment(id="c1", body_text=body))
        status, _msg, enqueue = self._call(board, "maybe")
        self.assertEqual(status, 400)
        self.assertEqual(board.user_comments, [])
        enqueue.assert_not_called()


class GhFenceTests(unittest.TestCase):
    def setUp(self):
        p = _tool_patch()
        p.start()
        self.addCleanup(p.stop)

    def test_fence_on_when_gh_not_granted(self):
        self.assertEqual(
            approvals.gh_fence_env(["deploy"], "/tmp/run"),
            {
                "GH_CONFIG_DIR": "/tmp/run",
                "GH_TOKEN": "",
                "GITHUB_TOKEN": "",
                "GH_ENTERPRISE_TOKEN": "",
            },
        )

    def test_fence_off_when_gh_granted(self):
        self.assertEqual(approvals.gh_fence_env(["gh"], "/tmp/run"), {})

    def test_fence_off_when_another_declared_pr_tool_is_granted(self):
        # A granted tool with `opens_pr = true` must never sit behind the fence.
        self.assertEqual(approvals.gh_fence_env(["gitlab"], "/tmp/run"), {})

    def test_fence_on_with_no_grants(self):
        env = approvals.gh_fence_env([], "/tmp/run")
        self.assertEqual(env["GH_CONFIG_DIR"], "/tmp/run")
        self.assertEqual(env["GH_TOKEN"], "")


class ReportAccessTests(unittest.TestCase):
    def setUp(self):
        p = _tool_patch()
        p.start()
        self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.reports_dir = Path(tmp.name) / "reports"
        self.board = _FakeBoard()
        p1 = mock.patch.object(runtime, "REPORTS_DIR", self.reports_dir)
        p2 = mock.patch.object(runtime, "BOARD", self.board)
        p1.start()
        p2.start()
        self.addCleanup(p2.stop)
        self.addCleanup(p1.stop)

    def _save(self, **overrides) -> None:
        payload = {
            "task_id": "t1",
            "comment_id": "c1",
            "title": "Card one",
            "status": "NEEDS_INPUT",
            "raw_markdown": "Need access.",
        }
        payload.update(overrides)
        report.save_report(self.reports_dir, payload)

    def test_access_from_stored_metadata(self):
        self.board.comments = [Comment(id="c1", body_text="report")]
        self._save(requested_access=["gh"], access_reason="Need gh to push.")
        access = reports.report_detail("t1", "c1")["access"]
        self.assertEqual(
            access,
            {"items": ["gh"], "reason": "Need gh to push.", "still_open": True},
        )

    def test_access_from_legacy_comment_block(self):
        body = approvals.access_request_block(
            "t1", "c1", ["gh"], reason="Need to push the branch."
        )
        self.board.comments = [Comment(id="c1", body_text=body)]
        self._save()
        access = reports.report_detail("t1", "c1")["access"]
        self.assertEqual(access["items"], ["gh"])
        self.assertEqual(access["reason"], "Need to push the branch.")
        self.assertTrue(access["still_open"])

    def test_access_is_none_without_request(self):
        self.board.comments = [Comment(id="c1", body_text="just a report")]
        self._save()
        self.assertIsNone(reports.report_detail("t1", "c1")["access"])


class RunnerFenceWiringTests(unittest.TestCase):
    def _run(
        self, granted: list[str], env: dict[str, str] | None = None
    ) -> tuple[dict[str, str], mock.Mock]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        task = SimpleNamespace(id="c1", title="Card")
        board = mock.Mock()
        board.sync_attachments_in.return_value = []
        board.move_to.return_value = True
        board.get_task.return_value = task
        board.open_checklist_items.return_value = []
        agent = SimpleNamespace(
            name="opencode",
            agent_workdir=lambda c: c,
            run_task=mock.Mock(
                return_value=SimpleNamespace(
                    text="Done.\n\nSTATUS: DONE", session_id=None, is_error=False, model=""
                )
            ),
            extract_skills_used=lambda *a, **k: [],
        )
        placeholder = SimpleNamespace(id="ph1")
        patches = [
            mock.patch.object(runtime, "BOARD", board, create=True),
            mock.patch.object(runtime, "AGENT", agent, create=True),
            mock.patch.object(runtime, "FORCE", mock.Mock(is_set=lambda: False), create=True),
            mock.patch.object(
                runtime, "RUN_SLOTS", SimpleNamespace(release=mock.Mock()), create=True
            ),
            mock.patch.object(
                runner.workspace, "ensure_task_workspace", return_value=(cwd, None)
            ),
            mock.patch.object(runner.workspace, "_ensure_git_exclude"),
            mock.patch.object(runner.workspace, "commit_run", return_value=None),
            mock.patch.object(runner.workspace, "announce_pr_links"),
            mock.patch.object(runner.prompt_build, "system_prompt", return_value=""),
            mock.patch.object(runner, "is_orchestrator", return_value=False),
            mock.patch.object(runner.approvals, "credentials_for", return_value=({}, [])),
            mock.patch.object(runner.approvals, "load_access_tools", return_value=FAKE_TOOLS),
            mock.patch.object(runner.notifications, "notify"),
            mock.patch.object(runner, "save_report"),
            mock.patch.object(runner, "report_link", return_value=""),
            mock.patch.object(runner.run_events, "start_run", return_value="run1"),
            mock.patch.object(runner.run_events, "finish_run"),
            mock.patch.object(runner.kanban, "move_to", return_value=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.dict(runtime.ENV, env or {}):
            runner.run_task(task, "c1", None, True, "prompt", False, granted, placeholder)
        return agent.run_task.call_args.kwargs["env_extra"], board

    def test_fence_env_passed_when_gh_absent(self):
        env, _board = self._run(["deploy"])
        self.assertIn("GH_CONFIG_DIR", env)
        self.assertEqual(env["GH_TOKEN"], "")
        self.assertEqual(env["GITHUB_TOKEN"], "")

    def test_no_fence_env_when_gh_granted(self):
        env, _board = self._run(["gh"])
        self.assertNotIn("GH_CONFIG_DIR", env)

    def test_one_run_grant_is_purged_even_when_check_now_fails(self):
        # The purge set comes from declared tools, never from the availability
        # `check`: a tool that broke since the grant must still lose its label.
        tomled = (
            '[tools.deploy]\ndescription = "Deploy CLI"\ncheck = "false"\none_run = true\n'
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config_path = Path(tmp.name) / "config.toml"
        config_path.write_text(tomled, encoding="utf-8")
        _env, board = self._run(
            ["deploy"], env={"BELPHEGOR_CONFIG_FILE": str(config_path)}
        )
        predicates = [call.args[1] for call in board.remove_labels.call_args_list]
        self.assertTrue(any(p("access:deploy") for p in predicates))
        self.assertFalse(any(p("access:gh") for p in predicates))


class AccessReasonTests(unittest.TestCase):
    """The ACCESS_REQUEST "why" is real prose, never a diagram, table or marker."""

    def _reason(self, reply: str) -> str:
        marker = runner.ACCESS_REQUEST_RE.search(reply)
        return runner._access_reason(reply, marker)

    def test_fused_tldr_and_prose(self):
        reply = "## TL;DR\nWe need gh to push the fix.\n\nSTATUS: NEEDS_INPUT"
        self.assertEqual(runner._access_reason(reply), "We need gh to push the fix.")

    def test_explicit_reason_after_the_marker_wins(self):
        reply = (
            "Intro prose that is not the reason.\n\n"
            "ACCESS_REQUEST: gh\n"
            "Push the branch and open the PR.\n\n"
            "STATUS: NEEDS_INPUT"
        )
        self.assertEqual(self._reason(reply), "Push the branch and open the PR.")

    def test_fenced_svg_around_the_reason_is_skipped(self):
        reply = (
            "ACCESS_REQUEST: gh\n\n"
            "```svg\n<svg><rect/></svg>\n```\n\n"
            "Need gh after the diagram.\n\n"
            "STATUS: NEEDS_INPUT"
        )
        self.assertEqual(self._reason(reply), "Need gh after the diagram.")

    def test_table_only_reply_has_no_reason(self):
        reply = (
            "ACCESS_REQUEST: gh\n\n"
            "| a | b |\n| - | - |\n\n"
            "STATUS: NEEDS_INPUT"
        )
        self.assertEqual(self._reason(reply), "")

    def test_inline_reason_after_the_item_list(self):
        reply = "ACCESS_REQUEST: gh — push the branch\n\nSTATUS: NEEDS_INPUT"
        self.assertEqual(self._reason(reply), "push the branch")

    def test_control_line_is_never_the_reason(self):
        reply = "ACCESS_REQUEST: gh\n\nSTATUS: NEEDS_INPUT"
        self.assertEqual(self._reason(reply), "")

    def test_fenced_code_block_before_prose(self):
        reply = "## TL;DR\n```python\ndef foo():\n    return 1\n```\nNeed gh to run it."
        self.assertEqual(runner._access_reason(reply), "Need gh to run it.")

    def test_fenced_only_reply_has_no_reason(self):
        reply = "```\ndef foo():\n    return 1\n```\n\nSTATUS: NEEDS_INPUT"
        self.assertEqual(runner._access_reason(reply), "")


if __name__ == "__main__":
    unittest.main()
