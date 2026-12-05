"""Tests for announcing PRs opened on a run's branches as card comments."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

import bridge  # noqa: E402
import report_ui  # noqa: E402
from kb_agent import runtime, workspace


def comment(body):
    return SimpleNamespace(body_text=body, body_raw=body)


class TestBranchPrUrls(unittest.TestCase):
    def test_parses_urls_from_gh_output(self):
        res = SimpleNamespace(
            returncode=0,
            stdout="https://github.com/o/r/pull/55\nhttps://github.com/o/r/pull/54\n",
            stderr="",
        )
        with mock.patch.object(workspace.subprocess, "run", return_value=res) as run:
            urls = bridge.branch_pr_urls(Path("/tmp"), "kanban/x")
        self.assertEqual(urls, ["https://github.com/o/r/pull/55", "https://github.com/o/r/pull/54"])
        self.assertIn("kanban/x", run.call_args.args[0])

    def test_gh_failure_returns_empty(self):
        res = SimpleNamespace(returncode=1, stdout="", stderr="not logged in")
        with mock.patch.object(workspace.subprocess, "run", return_value=res):
            self.assertEqual(bridge.branch_pr_urls(Path("/tmp"), "kanban/x"), [])

    def test_no_branch_skips_gh(self):
        with mock.patch.object(workspace.subprocess, "run") as run:
            self.assertEqual(bridge.branch_pr_urls(Path("/tmp"), ""), [])
        run.assert_not_called()


class TestPrLinkRendering(unittest.TestCase):
    def test_announced_pr_comment_renders_as_anchor(self):
        url = "https://github.com/o/r/pull/55"
        html = report_ui.markdown_to_html(f"🔗 Pull request: {url}")
        self.assertIn(
            f'<a href="{url}" target="_blank" rel="noopener">{url}</a>',
            html,
        )


class TestAnnouncePrLinks(unittest.TestCase):
    def test_posts_only_new_prs(self):
        board = SimpleNamespace(
            get_comments=mock.Mock(return_value=[comment("🔗 Pull request: https://github.com/o/r/pull/5")]),
            post_comment=mock.Mock(),
        )
        urls = ["https://github.com/o/r/pull/5", "https://github.com/o/r/pull/55"]
        with mock.patch.object(runtime, "BOARD", board, create=True), mock.patch.object(
            workspace, "branch_pr_urls", return_value=urls
        ):
            bridge.announce_pr_links("t1", [(Path("/tmp"), "kanban/x")])
        board.post_comment.assert_called_once_with("t1", "🔗 Pull request: https://github.com/o/r/pull/55")

    def test_no_prs_posts_nothing(self):
        board = SimpleNamespace(get_comments=mock.Mock(return_value=[]), post_comment=mock.Mock())
        with mock.patch.object(runtime, "BOARD", board, create=True), mock.patch.object(
            workspace, "branch_pr_urls", return_value=[]
        ):
            bridge.announce_pr_links("t1", [(Path("/tmp"), "kanban/x")])
        board.post_comment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
