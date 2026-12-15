"""Automatic `gh` access request for DONE runs with unpushed commits and no PR."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

import tools  # noqa: E402
from providers import Comment  # noqa: E402

from belphegor import approvals, runner, runtime, workspace  # noqa: E402
from test_routing_run_integration import Harness, pr_link  # noqa: E402


class _FakeTool:
    def __init__(self, kind: str, opens_pr: bool = False):
        self.kind = kind
        self.opens_pr = opens_pr


FAKE_TOOLS = {
    "gh": _FakeTool("gh", opens_pr=True),
    "deploy": _FakeTool("deploy"),
}


def _tool_patch():
    return mock.patch.object(approvals, "load_access_tools", return_value=FAKE_TOOLS)


def reason(**overrides) -> str | None:
    kwargs = dict(
        item="gh",
        status="DONE",
        plan_only=False,
        has_repo=True,
        commits_ahead=2,
        pr_present=False,
        granted=[],
        available=True,
        prior_request=False,
        branch="kanban/t1-fix",
    )
    kwargs.update(overrides)
    return approvals.auto_pr_access_reason(**kwargs)


class AutoPrAccessReasonTests(unittest.TestCase):
    def test_done_with_unpushed_commits_and_no_pr_requests_gh(self):
        self.assertEqual(
            reason(),
            "Push `kanban/t1-fix` and open the PR for 2 commits.",
        )

    def test_singular_commit_wording(self):
        self.assertEqual(
            reason(commits_ahead=1),
            "Push `kanban/t1-fix` and open the PR for 1 commit.",
        )

    def test_status_is_case_insensitive_and_padded(self):
        self.assertIsNotNone(reason(status=" done "))

    def test_not_done_does_not_request(self):
        for status in ("NEEDS_INPUT", "BLOCKED", "", None):
            with self.subTest(status=status):
                self.assertIsNone(reason(status=status))

    def test_plan_only_does_not_request(self):
        self.assertIsNone(reason(plan_only=True))

    def test_no_repo_does_not_request(self):
        self.assertIsNone(reason(has_repo=False))

    def test_unknown_or_zero_commits_do_not_request(self):
        for commits in (None, 0, -1):
            with self.subTest(commits=commits):
                self.assertIsNone(reason(commits_ahead=commits))

    def test_existing_pr_does_not_request(self):
        self.assertIsNone(reason(pr_present=True))

    def test_granted_pr_tool_does_not_request(self):
        self.assertIsNone(reason(granted=["gh"]))
        self.assertIsNone(reason(granted=["deploy", "gh"]))

    def test_unavailable_gh_does_not_request(self):
        self.assertIsNone(reason(available=False))

    def test_prior_request_does_not_request(self):
        self.assertIsNone(reason(prior_request=True))

    def test_reason_is_bounded_to_three_hundred_chars(self):
        block = approvals.access_request_block("t", "c", ["gh"], reason="r" * 400)
        self.assertIn("r" * 300, block)
        self.assertNotIn("r" * 301, block)


def bot(comment: Comment) -> bool:
    return comment.id.startswith("bot")


def gh_request(item: str = "gh") -> Comment:
    return Comment(
        id="bot1",
        body_text=approvals.access_request_block(
            "t1", "bot1", [item], reason="push the branch"
        ),
    )


class PriorAccessRequestTests(unittest.TestCase):
    def setUp(self):
        p = _tool_patch()
        p.start()
        self.addCleanup(p.stop)

    def test_prior_bot_request_for_gh_is_found(self):
        self.assertTrue(approvals.has_prior_access_request([gh_request()], "gh", is_from_bot=bot))

    def test_prior_request_for_another_item_is_not_a_match(self):
        self.assertFalse(
            approvals.has_prior_access_request([gh_request()], "deploy", is_from_bot=bot)
        )

    def test_user_comment_is_ignored(self):
        user = Comment(id="user1", body_text="### 🔐 Access requested: `gh`")
        self.assertFalse(
            approvals.has_prior_access_request([user], "gh", is_from_bot=bot)
        )

    def test_any_prior_request_matches_even_when_latest_differs(self):
        comments = [
            gh_request(),
            Comment(id="bot2", body_text="### 🔐 Access requested: `deploy`\n"),
        ]
        self.assertTrue(
            approvals.has_prior_access_request(comments, "gh", is_from_bot=bot)
        )

    def test_multiple_request_markers_in_one_comment(self):
        comment = Comment(
            id="bot1",
            body_text="### 🔐 Access requested: `deploy`\n\n### 🔐 Access requested: `gh`\n",
        )
        self.assertTrue(
            approvals.has_prior_access_request([comment], "gh", is_from_bot=bot)
        )

    def test_unrelated_comments_and_blank_items(self):
        comments = [Comment(id="bot9", body_text="just a report")]
        self.assertFalse(
            approvals.has_prior_access_request(comments, "gh", is_from_bot=bot)
        )
        self.assertFalse(
            approvals.has_prior_access_request([gh_request()], "", is_from_bot=bot)
        )


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


class CommitsAheadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "a.txt").write_text("a\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def test_commits_ahead_counts_new_commits(self):
        (self.repo / "b.txt").write_text("b\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "next")
        self.assertEqual(workspace.commits_ahead(self.repo, self.base), 1)

    def test_zero_when_head_is_the_base(self):
        self.assertEqual(workspace.commits_ahead(self.repo, "HEAD"), 0)

    def test_none_for_missing_or_blank_base_ref(self):
        self.assertIsNone(workspace.commits_ahead(self.repo, "no-such-ref"))
        self.assertIsNone(workspace.commits_ahead(self.repo, None))
        self.assertIsNone(workspace.commits_ahead(self.repo, ""))


REPO_CTX = {
    "name": "widget",
    "branch": "kanban/t1-fix",
    "base_ref": "origin/main",
    "repo_path": Path("/tmp/widget"),
    "worktree": Path("/tmp/widget-wt"),
}


class RunnerAutoAccessRequestTests(unittest.TestCase):
    def setUp(self):
        p = _tool_patch()
        p.start()
        self.addCleanup(p.stop)

    def test_done_run_with_unpushed_commits_posts_access_block(self):
        result = Harness(
            text="Everything is implemented but not pushed.\n\nSTATUS: DONE",
            repo_ctx=dict(REPO_CTX),
            commits_ahead=2,
        ).run()

        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn(approvals.ACCESS_REQUEST_HEAD, result.published)
        self.assertIn("`gh`", result.published)
        self.assertIn("Approve", result.published)
        self.assertIn("2 commits", result.published)

        report = result.latest_report()
        self.assertEqual(report["status"], "NEEDS_INPUT")
        self.assertEqual(report["requested_access"], ["gh"])
        self.assertIn("2 commits", report["access_reason"])
        self.assertFalse(any(label.startswith("access:") for label in result.board.labels))

    def test_granted_gh_does_not_request_again(self):
        result = Harness(
            text="Done.\n\nSTATUS: DONE",
            repo_ctx=dict(REPO_CTX),
            granted=("gh",),
            # Zero commits ahead isolates "no duplicate request" from the
            # never-pushed DONE gate (covered in test_routing_run_integration).
            commits_ahead=0,
        ).run()

        self.assertNotIn(approvals.ACCESS_REQUEST_HEAD, result.published)
        self.assertEqual(result.latest_report()["status"], "DONE")
        self.assertEqual(result.latest_report()["requested_access"], [])

    def test_reason_follows_the_marker_line_not_the_intro_prose(self):
        result = Harness(
            text=(
                "Intro prose that is not the reason.\n\n"
                "ACCESS_REQUEST: gh\n"
                "Push the branch and open the PR.\n\n"
                "STATUS: NEEDS_INPUT"
            ),
            repo_ctx=dict(REPO_CTX),
            commits_ahead=0,
        ).run()

        self.assertIn(approvals.ACCESS_REQUEST_HEAD, result.published)
        self.assertEqual(
            result.latest_report()["access_reason"], "Push the branch and open the PR."
        )

    def test_existing_pr_suppresses_the_request(self):
        result = Harness(
            text="Done.\n\nSTATUS: DONE",
            repo_ctx=dict(REPO_CTX),
            links=(pr_link(),),
        ).run()

        self.assertNotIn(approvals.ACCESS_REQUEST_HEAD, result.published)
        self.assertEqual(result.latest_report()["requested_access"], [])

    def test_prior_bot_request_suppresses_the_request(self):
        result = Harness(
            text="Done.\n\nSTATUS: DONE",
            repo_ctx=dict(REPO_CTX),
            bot_comments=(gh_request(),),
        ).run()

        self.assertNotIn(approvals.ACCESS_REQUEST_HEAD, result.published)
        self.assertEqual(result.latest_report()["requested_access"], [])

    def test_zero_commits_ahead_suppresses_the_request(self):
        result = Harness(
            text="Done.\n\nSTATUS: DONE",
            repo_ctx=dict(REPO_CTX),
            commits_ahead=0,
        ).run()

        self.assertNotIn(approvals.ACCESS_REQUEST_HEAD, result.published)
        self.assertEqual(result.latest_report()["requested_access"], [])

    def test_unavailable_gh_suppresses_the_request(self):
        result = Harness(
            text="Done.\n\nSTATUS: DONE",
            repo_ctx=dict(REPO_CTX),
            gh_available=False,
        ).run()

        self.assertNotIn(approvals.ACCESS_REQUEST_HEAD, result.published)
        self.assertEqual(result.latest_report()["requested_access"], [])

    def test_agent_emitted_request_is_not_duplicated(self):
        result = Harness(
            text="Need gh to push.\n\nACCESS_REQUEST: gh — push the branch\n\nSTATUS: DONE",
            repo_ctx=dict(REPO_CTX),
            commits_ahead=2,
        ).run()

        self.assertEqual(result.published.count(approvals.ACCESS_REQUEST_HEAD), 1)
        self.assertEqual(result.latest_report()["requested_access"], ["gh"])

    def test_multi_repo_run_sums_commits_ahead(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "a"
            second = Path(tmp) / "b"
            first.mkdir()
            second.mkdir()
            multi = {
                "name": "workdir",
                "branch": "shared-branch",
                "base_ref": "origin/main",
                "multi_repo": True,
                "repos": [
                    {"name": "a", "branch": "kanban/a", "worktree": first, "base_ref": "origin/main"},
                    {"name": "b", "branch": "kanban/b", "worktree": second, "base_ref": "origin/main"},
                ],
            }
            result = Harness(
                text="Done.\n\nSTATUS: DONE",
                repo_ctx=multi,
                commits_ahead=2,
            ).run()

        self.assertIn(approvals.ACCESS_REQUEST_HEAD, result.published)
        self.assertIn("4 commits", result.published)

    def test_plan_only_run_never_requests(self):
        result = Harness(
            text="Here is the plan.\n\nSTATUS: DONE",
            repo_ctx=dict(REPO_CTX),
        ).run(plan_only=True)

        self.assertNotIn(approvals.ACCESS_REQUEST_HEAD, result.published)


NO_PR_TOOL_TOML = """
[tools.deploy]
description = "Deploy CLI"
check = "true"
"""


class _RealToolsHarness(Harness):
    """Harness reading access tools from the real config instead of the gh stub."""

    def _install(self, stack, workspace_dir):
        super()._install(stack, workspace_dir)
        stack.enter_context(
            mock.patch.object(runner.approvals, "load_access_tools", tools.load_access_tools)
        )


class NoOpensPrToolTests(unittest.TestCase):
    """Without an `opens_pr = true` tool nothing is auto-requested."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.toml"
        path.write_text(NO_PR_TOOL_TOML, encoding="utf-8")
        self.env = {"BELPHEGOR_CONFIG_FILE": str(path)}

    def test_pr_access_tool_is_none(self):
        self.assertIsNone(approvals.pr_access_tool(self.env))

    def test_runner_posts_no_automatic_request(self):
        with mock.patch.dict(runtime.ENV, self.env):
            result = _RealToolsHarness(
                text="Implemented but not pushed.\n\nSTATUS: DONE",
                repo_ctx=dict(REPO_CTX),
                commits_ahead=2,
            ).run()

        self.assertNotIn(approvals.ACCESS_REQUEST_HEAD, result.published)
        self.assertEqual(result.latest_report()["requested_access"], [])


if __name__ == "__main__":
    unittest.main()
