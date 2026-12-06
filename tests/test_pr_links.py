"""Tests for announcing PRs opened on a run's branches as card comments."""

from __future__ import annotations

import json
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

import bridge  # noqa: E402
import report_ui  # noqa: E402
from belphegor import pr_links, runtime, workspace  # noqa: E402


def comment(body):
    return SimpleNamespace(body_text=body, body_raw=body)


def link(url):
    return {"url": url, "repo": "o/r", "branch": "kanban/x", "state": "open", "source": "gh"}


class TestBranchPrUrls(unittest.TestCase):
    def test_parses_urls_from_gh_output(self):
        res = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                [
                    {"url": "https://github.com/o/r/pull/55", "headRefName": "kanban/x", "state": "OPEN"},
                    {"url": "https://github.com/o/r/pull/54", "headRefName": "kanban/x", "state": "MERGED"},
                ]
            ),
            stderr="",
        )
        with mock.patch.object(pr_links.subprocess, "run", return_value=res) as run:
            urls = bridge.branch_pr_urls(Path("/tmp"), "kanban/x", repo="o/r")
        self.assertEqual(urls, ["https://github.com/o/r/pull/55", "https://github.com/o/r/pull/54"])
        cmd = run.call_args.args[0]
        self.assertIn("--repo", cmd)
        self.assertIn("o/r", cmd)
        self.assertIn("--limit", cmd)
        self.assertIn("100", cmd)

    def test_gh_failure_returns_empty(self):
        res = SimpleNamespace(returncode=1, stdout="", stderr="not logged in")
        with mock.patch.object(pr_links, "RETRY_DELAY_SECONDS", 0), mock.patch.object(
            pr_links.subprocess, "run", return_value=res
        ):
            self.assertEqual(bridge.branch_pr_urls(Path("/tmp"), "kanban/x", repo="o/r"), [])

    def test_no_branch_skips_gh(self):
        with mock.patch.object(pr_links.subprocess, "run") as run:
            self.assertEqual(bridge.branch_pr_urls(Path("/tmp"), "", repo="o/r"), [])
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
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.reports = Path(self._tmp.name)
        self._reports_patch = mock.patch.object(runtime, "REPORTS_DIR", self.reports)
        self._reports_patch.start()
        self.addCleanup(self._reports_patch.stop)

    def test_posts_only_new_prs(self):
        board = SimpleNamespace(
            get_comments=mock.Mock(return_value=[comment("🔗 Pull request: https://github.com/o/r/pull/5")]),
            post_comment=mock.Mock(),
        )
        links = [link("https://github.com/o/r/pull/5"), link("https://github.com/o/r/pull/55")]
        with mock.patch.object(runtime, "BOARD", board, create=True), mock.patch.object(
            workspace, "branch_pr_links", return_value=links
        ):
            posted = bridge.announce_pr_links("t1", [(Path("/tmp"), "kanban/x")])
        self.assertEqual(posted, ["https://github.com/o/r/pull/55"])
        board.post_comment.assert_called_once_with("t1", "🔗 Pull request: https://github.com/o/r/pull/55")
        persisted = {item["url"] for item in pr_links.load_pr_links("t1")}
        self.assertEqual(persisted, {"https://github.com/o/r/pull/5", "https://github.com/o/r/pull/55"})

    def test_no_prs_posts_nothing(self):
        board = SimpleNamespace(get_comments=mock.Mock(return_value=[]), post_comment=mock.Mock())
        with mock.patch.object(runtime, "BOARD", board, create=True), mock.patch.object(
            workspace, "branch_pr_links", return_value=[]
        ):
            self.assertEqual(bridge.announce_pr_links("t1", [(Path("/tmp"), "kanban/x")]), [])
        board.post_comment.assert_not_called()

    def test_prose_mention_does_not_suppress_announcement(self):
        board = SimpleNamespace(
            get_comments=mock.Mock(return_value=[comment("I opened https://github.com/o/r/pull/5 earlier.")]),
            post_comment=mock.Mock(),
        )
        with mock.patch.object(runtime, "BOARD", board, create=True), mock.patch.object(
            workspace, "branch_pr_links", return_value=[link("https://github.com/o/r/pull/5")]
        ):
            posted = bridge.announce_pr_links("t1", [(Path("/tmp"), "kanban/x")])
        self.assertEqual(posted, ["https://github.com/o/r/pull/5"])


if __name__ == "__main__":
    unittest.main()
