"""Tests for run labels and the pure run-intent classifier."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from belphegor.run_events import clean_run_label  # noqa: E402
from belphegor.task_model import describe_run_intent  # noqa: E402


class TestCleanRunLabel(unittest.TestCase):
    def test_markdown_link_keeps_link_text(self):
        self.assertEqual(
            clean_run_label("See [the docs](https://example.com/a?b=1) now"),
            "See the docs now",
        )

    def test_markdown_image_keeps_alt_text(self):
        self.assertEqual(clean_run_label("![diagram](https://x/y.png) attached"), "diagram attached")

    def test_html_tags_are_removed(self):
        self.assertEqual(clean_run_label("<b>Hello</b> <em>world</em>"), "Hello world")

    def test_first_non_empty_line_and_whitespace_collapse(self):
        text = "\n\n  **First**   line\twith   spaces\nsecond line"
        self.assertEqual(clean_run_label(text), "First line with spaces")
        self.assertNotIn("\n", clean_run_label(text))

    def test_heading_and_emphasis_markers_are_removed(self):
        self.assertEqual(clean_run_label("## **Ship** it `now`"), "Ship it now")

    def test_surrounding_quotes_are_stripped(self):
        self.assertEqual(clean_run_label('"Ship it"'), "Ship it")
        self.assertEqual(clean_run_label("“Ship it”"), "Ship it")

    def test_truncation_uses_single_ellipsis_and_respects_limit(self):
        label = clean_run_label("abcdefghijklmnopqrstuvwxyz", 10)
        self.assertEqual(len(label), 10)
        self.assertTrue(label.endswith("…"))
        self.assertFalse(label.endswith("……"))

    def test_limit_one_is_safe(self):
        self.assertEqual(clean_run_label("abcdef", 1), "…")

    def test_empty_inputs_return_empty_string(self):
        for value in ("", "   ", "\n\n", None):
            self.assertEqual(clean_run_label(value), "")

    def test_never_returns_newlines(self):
        label = clean_run_label("line one\nline two\nline three", 64)
        self.assertNotIn("\n", label)
        self.assertNotIn("\r", label)


class TestDescribeRunIntent(unittest.TestCase):
    def test_plan_approved_wins(self):
        kind, label = describe_run_intent(
            card_title="Ship the feature",
            pending=["do it"],
            new_session=False,
            plan_only=False,
            plan_approved=True,
            resume=True,
        )
        self.assertEqual((kind, label), ("implement", "Implement approved plan"))

    def test_new_plan_first_run(self):
        kind, label = describe_run_intent(
            card_title="Build the thing",
            pending=["please plan"],
            new_session=True,
            plan_only=True,
            plan_approved=False,
            resume=False,
        )
        self.assertEqual((kind, label), ("plan", "Plan — Build the thing"))

    def test_new_session_run(self):
        kind, label = describe_run_intent(
            card_title="Build the thing",
            pending=["go"],
            new_session=True,
            plan_only=False,
            plan_approved=False,
            resume=False,
        )
        self.assertEqual((kind, label), ("new", "Build the thing"))

    def test_new_session_without_title_uses_default(self):
        kind, label = describe_run_intent(
            card_title="",
            pending=[],
            new_session=True,
            plan_only=False,
            plan_approved=False,
            resume=False,
        )
        self.assertEqual((kind, label), ("new", "New session"))

    def test_follow_up_uses_latest_pending_note(self):
        kind, label = describe_run_intent(
            card_title="Build the thing",
            pending=["first ask", "second, newer ask"],
            new_session=False,
            plan_only=False,
            plan_approved=False,
            resume=True,
        )
        self.assertEqual((kind, label), ("follow-up", "second, newer ask"))

    def test_bridge_notes_are_skipped(self):
        kind, label = describe_run_intent(
            card_title="Build the thing",
            pending=["real ask", "[bridge] internal bridge note"],
            new_session=False,
            plan_only=False,
            plan_approved=False,
            resume=True,
        )
        self.assertEqual((kind, label), ("follow-up", "real ask"))

    def test_only_bridge_notes_resume(self):
        kind, label = describe_run_intent(
            card_title="Build the thing",
            pending=["[bridge] internal bridge note"],
            new_session=False,
            plan_only=False,
            plan_approved=False,
            resume=True,
        )
        self.assertEqual((kind, label), ("resume", "Continue — Build the thing"))

    def test_access_only_resumes(self):
        kind, label = describe_run_intent(
            card_title="Build the thing",
            pending=["approve gh"],
            new_session=False,
            plan_only=False,
            plan_approved=False,
            resume=True,
            access_only=True,
        )
        self.assertEqual((kind, label), ("resume", "Continue — Build the thing"))

    def test_access_commands_are_skipped_even_without_access_only(self):
        kind, label = describe_run_intent(
            card_title="Build the thing",
            pending=["approve gh", "deny aws"],
            new_session=False,
            plan_only=False,
            plan_approved=False,
            resume=True,
        )
        self.assertEqual((kind, label), ("resume", "Continue — Build the thing"))

    def test_resume_without_pending(self):
        kind, label = describe_run_intent(
            card_title="Build the thing",
            pending=[],
            new_session=False,
            plan_only=False,
            plan_approved=False,
            resume=True,
        )
        self.assertEqual((kind, label), ("resume", "Continue — Build the thing"))

    def test_labels_are_single_line_and_clipped(self):
        kind, label = describe_run_intent(
            card_title="Title\nwith newline",
            pending=["a" * 200],
            new_session=False,
            plan_only=False,
            plan_approved=False,
            resume=True,
            max_len=20,
        )
        self.assertEqual(kind, "follow-up")
        self.assertLessEqual(len(label), 20)
        self.assertNotIn("\n", label)


if __name__ == "__main__":
    unittest.main()
