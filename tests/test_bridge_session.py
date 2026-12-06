"""Tests for provider-aware session marker handling in bridge.py."""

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

# bridge.py reads WEBHOOK_SECRET at import time; tests never use the webhook.
os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

import bridge  # noqa: E402
from belphegor import runtime
from providers import Comment, Label, Task  # noqa: E402

AGY_SID = "e4ccc07f-dd84-44dd-997a-9dd9436b935d"
OPENCODE_SID = "ses_or_123"


def task_with_session(sid: str) -> Task:
    return Task(
        id="c1",
        title="Card",
        labels=[Label(id="__desc_session__", title=f"session:{sid}")],
    )


class TestSessionIdCompatibility(unittest.TestCase):
    def test_opencode_accepts_only_ses_ids(self):
        self.assertTrue(bridge.session_id_is_compatible("opencode", OPENCODE_SID))
        self.assertFalse(bridge.session_id_is_compatible("opencode", AGY_SID))

    def test_agy_and_claude_reject_opencode_ids(self):
        for provider in ("agy", "claude"):
            with self.subTest(provider=provider):
                self.assertTrue(bridge.session_id_is_compatible(provider, AGY_SID))
                self.assertFalse(bridge.session_id_is_compatible(provider, OPENCODE_SID))

    def test_unknown_provider_is_left_alone(self):
        self.assertTrue(bridge.session_id_is_compatible("kanban", AGY_SID))
        self.assertTrue(bridge.session_id_is_compatible("kanban", OPENCODE_SID))


class TestSessionOf(unittest.TestCase):
    def test_ignores_stale_agy_marker_when_running_opencode(self):
        with mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode"), create=True):
            self.assertIsNone(bridge.session_of(task_with_session(AGY_SID)))

    def test_returns_opencode_marker_when_running_opencode(self):
        with mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode"), create=True):
            self.assertEqual(bridge.session_of(task_with_session(OPENCODE_SID)), OPENCODE_SID)

    def test_ignores_stale_opencode_marker_when_running_agy(self):
        with mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy"), create=True):
            self.assertIsNone(bridge.session_of(task_with_session(OPENCODE_SID)))

    def test_returns_agy_marker_when_running_agy(self):
        with mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy"), create=True):
            self.assertEqual(bridge.session_of(task_with_session(AGY_SID)), AGY_SID)


class TestReportStillOpen(unittest.TestCase):
    @staticmethod
    def comment(cid: str, body: str = "") -> Comment:
        return Comment(id=cid, body_text=body, body_raw=body)

    def test_newest_report_is_open(self):
        comments = [self.comment("c1"), self.comment("report")]
        self.assertTrue(bridge._report_still_open(comments, "report"))

    def test_trailing_pr_link_announcements_keep_report_open(self):
        comments = [
            self.comment("report"),
            self.comment("pr1", "🔗 Pull request: https://github.com/acme/repo/pull/1"),
            self.comment(
                "pr2",
                "**🤖 Bridge**\n\n"
                "🔗 Pull request: https://github.com/acme/repo/pull/2",
            ),
        ]
        self.assertTrue(bridge._report_still_open(comments, "report"))

    def test_pr_announcement_shape_only(self):
        self.assertTrue(
            bridge._is_pr_link_comment(
                self.comment("pr", "🔗 Pull request: https://github.com/acme/repo/pull/1")
            )
        )
        self.assertTrue(
            bridge._is_pr_link_comment(
                self.comment(
                    "pr-marker",
                    "**🤖 Bridge**\n\n"
                    "🔗 Pull request: https://github.com/acme/repo/pull/1",
                )
            )
        )
        self.assertFalse(
            bridge._is_pr_link_comment(
                self.comment(
                    "report",
                    "PR URL: https://github.com/acme/repo/pull/1\n\nThis pull request fixes it.",
                )
            )
        )
        self.assertFalse(
            bridge._is_pr_link_comment(
                self.comment("bare", "https://github.com/acme/repo/pull/1")
            )
        )

    def test_user_answer_or_newer_report_closes_report(self):
        cases = {
            "user answer": self.comment("answer", "1. Alpha"),
            "newer report": self.comment("newer", "QUESTIONS:\n1. Next?"),
            "agent status": self.comment("status", "STATUS: DONE"),
            "bare PR URL": self.comment("bare", "https://github.com/acme/repo/pull/3"),
            "report with PR URL and prose": self.comment(
                "report-pr",
                "PR URL: https://github.com/acme/repo/pull/3\n\nThis pull request fixes it.",
            ),
        }
        for name, newer in cases.items():
            with self.subTest(name=name):
                comments = [self.comment("report"), newer]
                self.assertFalse(bridge._report_still_open(comments, "report"))

    def test_missing_comment_id_closes_report(self):
        comments = [self.comment("c1"), self.comment("c2")]
        self.assertFalse(bridge._report_still_open(comments, "report"))

    def test_empty_comment_id_preserves_old_behaviour(self):
        self.assertTrue(bridge._report_still_open([self.comment("c1")], ""))
        self.assertFalse(bridge._report_still_open([], ""))


if __name__ == "__main__":
    unittest.main()
