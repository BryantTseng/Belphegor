"""Tests for the native-board JSON report API (summary/detail/actions)."""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from providers import Comment  # noqa: E402
from belphegor import audit, jobs, reports, runtime  # noqa: E402
import report  # noqa: E402


class _FakeBoard:
    def __init__(self, comments: list[Comment] | None = None):
        self.comments = list(comments or [])
        self.moved: list[tuple[str, str]] = []
        self.posted: list[tuple[str, str]] = []
        self.user_comments: list[tuple[str, str]] = []
        self.added_labels: list[tuple[str, str, str]] = []
        # Attachment ids the fake board considers inline-renderable images.
        self.image_attachment_ids: set[str] = set()

    def attachment_is_image(self, attachment_id: str) -> bool:
        return attachment_id in self.image_attachment_ids

    def get_comments(self, task_id: str) -> list[Comment]:
        return self.comments

    def get_task(self, task_id: str):
        return types.SimpleNamespace(id=task_id)

    def move_to(self, task, bucket: str) -> bool:
        self.moved.append((task.id, bucket))
        return True

    def add_label(self, task_id: str, title: str, color: str) -> None:
        self.added_labels.append((task_id, title, color))

    def post_comment(self, task_id: str, text: str) -> None:
        self.posted.append((task_id, text))

    def post_user_comment(self, task_id: str, text: str) -> None:
        self.user_comments.append((task_id, text))

    def task_url(self, task_id: str) -> str:
        return f"http://board/cards/{task_id}"


class TestReportApi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.reports_dir = Path(self._tmp.name) / "reports"
        self.board = _FakeBoard([Comment(id="c1", body_text="report")])
        self._patches = [
            mock.patch.object(runtime, "REPORTS_DIR", self.reports_dir),
            mock.patch.object(runtime, "BOARD", self.board),
            mock.patch.object(jobs, "enqueue"),
        ]
        self.enqueue = self._patches[2].start()
        self._patches[0].start()
        self._patches[1].start()

    def tearDown(self):
        for patch in reversed(self._patches):
            patch.stop()

    def _save(self, **overrides) -> dict:
        payload = {
            "task_id": "t1",
            "comment_id": "c1",
            "title": "Card one",
            "status": "NEEDS_INPUT",
            "mode": "direct",
            "agent_name": "opencode",
            "model": "gpt-test",
            "git_footer": "branch `main`",
            "raw_markdown": "## TL;DR\nHello **world**",
            "questions": [
                {
                    "id": "q1",
                    "prompt": "Pick one",
                    "options": [
                        {"label": "Alpha", "recommended": True},
                        {"label": "Beta", "recommended": False},
                    ],
                    "multi": False,
                }
            ],
            "attachments": [
                {
                    "name": "pic.png",
                    "url": "http://planka:3000/attachments/a1/download/pic.png",
                    "is_image": True,
                },
                {
                    "name": "notes.txt",
                    "url": "http://planka:3000/attachments/a2/download/notes.txt",
                    "is_image": False,
                },
                {
                    "name": "external.txt",
                    "url": "https://example.com/files/external.txt",
                    "is_image": False,
                },
            ],
        }
        payload.update(overrides)
        report.save_report(self.reports_dir, payload)
        return payload

    # ---- summary ---------------------------------------------------------

    def test_summary_returns_none_without_a_report(self):
        self.assertIsNone(reports.report_summary("t1"))

    def test_summary_returns_latest_report(self):
        self._save(comment_id="c1", title="Old", status="NEEDS_INPUT")
        self._save(comment_id="c2", title="New", status="DONE")

        summary = reports.report_summary("t1")

        self.assertEqual(set(summary), {"comment_id", "title", "status", "saved_at"})
        self.assertEqual(summary["comment_id"], "c2")
        self.assertEqual(summary["title"], "New")
        self.assertEqual(summary["status"], "DONE")
        self.assertTrue(summary["saved_at"])

    # ---- detail ----------------------------------------------------------

    def test_detail_renders_body_questions_attachments_and_still_open(self):
        self._save()

        detail = reports.report_detail("t1", "c1")

        self.assertEqual(detail["task_id"], "t1")
        self.assertEqual(detail["comment_id"], "c1")
        self.assertEqual(detail["title"], "Card one")
        self.assertEqual(detail["mode"], "direct")
        self.assertEqual(detail["phase"], "")
        self.assertEqual(detail["agent_name"], "opencode")
        self.assertEqual(detail["model"], "gpt-test")
        self.assertEqual(detail["git_footer"], "branch `main`")
        self.assertIn("<strong>world</strong>", detail["body_html"])
        self.assertNotIn("<script>", detail["body_html"])
        self.assertEqual(
            detail["questions"],
            [
                {
                    "id": "q1",
                    "prompt": "Pick one",
                    "options": [
                        {"label": "Alpha", "recommended": True},
                        {"label": "Beta", "recommended": False},
                    ],
                    "multi": False,
                }
            ],
        )
        self.assertEqual(
            detail["attachments"],
            [
                {
                    "name": "pic.png",
                    "url": "/api/kanban/attachment?id=a1&inline=1",
                    "is_image": True,
                },
                {
                    "name": "notes.txt",
                    "url": "/api/kanban/attachment?id=a2",
                    "is_image": False,
                },
                {
                    "name": "external.txt",
                    "url": "https://example.com/files/external.txt",
                    "is_image": False,
                },
            ],
        )
        self.assertTrue(detail["still_open"])

    def test_detail_adds_inline_to_native_image_urls(self):
        self._save(
            attachments=[
                {
                    "name": "shot",
                    "url": "/api/kanban/attachment?id=a3",
                    "is_image": True,
                },
                {
                    "name": "diagram",
                    "url": "/api/kanban/attachment?id=a4&download=1#frag",
                    "is_image": True,
                },
            ]
        )

        attachments = reports.report_detail("t1", "c1")["attachments"]

        self.assertEqual(
            attachments[0]["url"], "/api/kanban/attachment?id=a3&inline=1"
        )
        self.assertTrue(attachments[0]["is_image"])
        # Other query params and the fragment survive the inline rewrite.
        self.assertEqual(
            attachments[1]["url"],
            "/api/kanban/attachment?id=a4&download=1&inline=1#frag",
        )

    def test_detail_recovers_extensionless_legacy_attachment_from_board(self):
        self.board.image_attachment_ids.add("a5")
        self._save(
            attachments=[
                {
                    "name": "Belphegor icon - dark demon red (512px)",
                    "url": "/api/kanban/attachment?id=a5",
                    "is_image": False,
                }
            ]
        )

        attachment = reports.report_detail("t1", "c1")["attachments"][0]

        self.assertTrue(attachment["is_image"])
        self.assertEqual(
            attachment["url"], "/api/kanban/attachment?id=a5&inline=1"
        )
        self.assertNotIn("mime", attachment)

    def test_detail_keeps_native_non_image_without_inline(self):
        self._save(
            attachments=[
                {
                    "name": "notes",
                    "url": "/api/kanban/attachment?id=a6",
                    "is_image": False,
                }
            ]
        )

        attachment = reports.report_detail("t1", "c1")["attachments"][0]

        self.assertFalse(attachment["is_image"])
        self.assertEqual(attachment["url"], "/api/kanban/attachment?id=a6")
        self.assertNotIn("inline", attachment["url"])

    def test_detail_treats_generic_mime_as_no_evidence(self):
        self.board.image_attachment_ids.add("a9")
        self._save(
            attachments=[
                {
                    "name": "screenshot",
                    "url": "/api/kanban/attachment?id=a9",
                    "is_image": False,
                    "mime": "application/octet-stream",
                },
                {
                    "name": "pic.png",
                    "url": "/api/kanban/attachment?id=a10",
                    "is_image": False,
                    "mime": "application/octet-stream",
                },
            ]
        )

        attachments = reports.report_detail("t1", "c1")["attachments"]

        # A generic MIME must not block the board probe for extensionless names.
        self.assertTrue(attachments[0]["is_image"])
        self.assertEqual(
            attachments[0]["url"], "/api/kanban/attachment?id=a9&inline=1"
        )
        self.assertEqual(attachments[0]["mime"], "application/octet-stream")
        # ... nor the display-name fallback.
        self.assertTrue(attachments[1]["is_image"])
        self.assertEqual(
            attachments[1]["url"], "/api/kanban/attachment?id=a10&inline=1"
        )

    def test_detail_uses_raster_mime_and_never_inlines_external_urls(self):
        self._save(
            attachments=[
                {
                    "name": "screenshot",
                    "url": "/api/kanban/attachment?id=a7",
                    "mime": "image/png",
                },
                {
                    "name": "external.png",
                    "url": "https://example.com/files/external.png",
                    "is_image": True,
                },
            ]
        )

        attachments = reports.report_detail("t1", "c1")["attachments"]

        self.assertTrue(attachments[0]["is_image"])
        self.assertEqual(attachments[0]["mime"], "image/png")
        self.assertEqual(
            attachments[0]["url"], "/api/kanban/attachment?id=a7&inline=1"
        )
        # External image URLs keep their exact value (no bridge inline param).
        self.assertEqual(
            attachments[1]["url"], "https://example.com/files/external.png"
        )

    def test_handle_report_click_normalizes_native_image_attachments(self):
        self._save(
            raw_markdown="## TL;DR\nDone.",
            attachments=[
                {
                    "name": "Belphegor icon - dark demon red (512px)",
                    "url": "/api/kanban/attachment?id=a8",
                    "is_image": True,
                }
            ],
        )
        url = report.report_link("http://board", runtime.SECRET, "t1", "c1")
        query = url.split("?", 1)[1]

        status, page = reports.handle_report_click("GET", query)

        self.assertEqual(status, 200)
        self.assertIn("<img", page)
        self.assertIn("inline=1", page)
        self.assertNotIn("📎", page)

    def test_detail_marks_report_closed_when_a_newer_comment_exists(self):
        self._save()
        self.board.comments.append(Comment(id="c2", body_text="user reply"))

        detail = reports.report_detail("t1", "c1")

        self.assertFalse(detail["still_open"])

    def test_detail_phase_defaults_to_empty_and_round_trips(self):
        # Older stored reports have no `phase` key: report_detail must still
        # expose the field as an empty string.
        self._save(comment_id="c1")
        self.assertEqual(reports.report_detail("t1", "c1")["phase"], "")

        self._save(comment_id="c2", phase="implement")
        self.assertEqual(reports.report_detail("t1", "c2")["phase"], "implement")

    def test_detail_defaults_pr_fields_for_old_reports(self):
        self._save(comment_id="c1")

        detail = reports.report_detail("t1", "c1")

        self.assertEqual(detail["pr_links"], [])
        self.assertEqual(detail["pr_sync"], {})
        self.assertEqual(detail["followups"], [])

    def test_detail_normalizes_pr_links_sync_and_followups(self):
        pr = "https://github.com/o/r/pull/55"
        self._save(
            comment_id="c1",
            pr_links=[
                {"url": pr, "repo": "o/r", "branch": "kanban/x", "number": 55},
                pr,  # duplicate bare string is dropped
                {"url": "javascript:alert(1)"},  # unsafe URL is dropped
            ],
            pr_sync={"ok": True, "error": None},
            followups=["Fix the flaky test", {"text": "  Update docs  "}],
        )

        detail = reports.report_detail("t1", "c1")

        self.assertEqual(
            detail["pr_links"],
            [{"url": pr, "repo": "o/r", "branch": "kanban/x", "number": 55}],
        )
        self.assertEqual(detail["pr_sync"], {"ok": True, "error": None})
        self.assertEqual(detail["followups"], ["Fix the flaky test", "Update docs"])

    def test_detail_exact_miss_raises_not_found(self):
        self._save(comment_id="c1")

        with self.assertRaises(LookupError) as ctx:
            reports.report_detail("t1", "missing")

        self.assertEqual(str(ctx.exception), "report not found")

    # ---- id validation ---------------------------------------------------

    def test_invalid_ids_are_rejected(self):
        for bad in ("", "../x", "a/b", "x" * 129):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    reports.report_summary(bad)
                with self.assertRaises(ValueError):
                    reports.report_detail("t1", bad)
                with self.assertRaises(ValueError):
                    reports.report_detail(bad, "c1")

    # ---- form building ---------------------------------------------------

    def test_build_qa_form_normalizes_answers_and_free_reply(self):
        form = reports.build_qa_form(
            "submit", {"q1": ["Beta"], "q1_note": "custom", "q2": None}
        )
        self.assertEqual(form["action"], ["submit"])
        self.assertEqual(form["q1"], ["Beta"])
        self.assertEqual(form["q1_note"], ["custom"])
        self.assertEqual(form["q2"], [])

        richer = reports.build_qa_form(
            "submit", {"q1": {"selected": ["Beta"], "note": "custom"}}
        )
        self.assertEqual(richer["q1"], ["Beta"])
        self.assertEqual(richer["q1_note"], ["custom"])

        free = reports.build_qa_form("free_reply", reply_text="ping")
        self.assertEqual(free["action"], ["free_reply"])
        self.assertEqual(free["free_reply_text"], ["ping"])

        with self.assertRaises(ValueError):
            reports.build_qa_form("bogus")
        with self.assertRaises(ValueError):
            reports.build_qa_form("submit", {"q1": 3})
        with self.assertRaises(ValueError):
            reports.build_qa_form("submit", {"q1": {"selected": [3]}})

    # ---- actions ---------------------------------------------------------

    def test_submit_posts_user_comment_and_enqueues(self):
        raw = self._save()
        form = reports.build_qa_form("submit", {"q1": ["Beta"], "q1_note": ["custom"]})

        status, flash = reports.apply_report_action(raw, "submit", form)

        self.assertEqual(status, 200)
        self.assertEqual(flash, "Reply posted to the board — agent will resume shortly.")
        self.assertEqual(
            self.board.user_comments, [("t1", "[bridge:answers]\n1. Beta — custom")]
        )
        self.enqueue.assert_called_once_with("t1")
        self.assertEqual(self.board.moved, [])

    def test_submit_accepts_the_native_board_answer_shape(self):
        raw = self._save()
        form = reports.build_qa_form(
            "submit", {"q1": {"selected": ["Beta"], "note": "custom"}}
        )

        status, _flash = reports.apply_report_action(raw, "submit", form)

        self.assertEqual(status, 200)
        self.assertEqual(
            self.board.user_comments, [("t1", "[bridge:answers]\n1. Beta — custom")]
        )
        self.enqueue.assert_called_once_with("t1")

    def test_proceed_posts_do_it_and_answers(self):
        raw = self._save()
        form = reports.build_qa_form("proceed", {"q1": {"selected": ["Beta"]}})

        status, _flash = reports.apply_report_action(raw, "proceed", form)

        self.assertEqual(status, 200)
        self.assertEqual(
            self.board.user_comments, [("t1", "do it\n\n1. Beta")]
        )
        self.enqueue.assert_called_once_with("t1")

    def test_proceed_defaults_uses_recommended_and_flips_plan_first(self):
        raw = self._save()
        form = reports.build_qa_form("proceed_defaults")

        status, _flash = reports.apply_report_action(raw, "proceed_defaults", form)

        self.assertEqual(status, 200)
        posted = self.board.user_comments[0][1]
        self.assertTrue(posted.startswith("do it\n\n"))
        self.assertIn("Use defaults:", posted)
        self.assertIn("1. Alpha", posted)
        self.enqueue.assert_called_once_with("t1")

    def test_mark_done_moves_card_and_comments(self):
        raw = self._save()

        status, flash = reports.apply_report_action(
            raw, "mark_done", {"action": ["mark_done"]}
        )

        self.assertEqual(status, 200)
        self.assertEqual(flash, "Card moved to Done.")
        self.assertEqual(self.board.moved, [("t1", "done")])
        self.assertEqual(self.board.posted, [("t1", "✅ _Moved to Done._")])
        self.enqueue.assert_not_called()

    def test_audit_requests_via_label_and_enqueues_without_moving(self):
        raw = self._save()

        status, flash = reports.apply_report_action(
            raw, "audit", {"action": ["audit"]}
        )

        self.assertEqual(status, 200)
        self.assertEqual(flash, "Audit requested.")
        self.assertEqual(
            self.board.added_labels,
            [("t1", audit.AUDIT_REQUEST_LABEL, audit.AUDIT_REQUEST_COLOR)],
        )
        self.enqueue.assert_called_once_with("t1")
        self.assertEqual(self.board.moved, [])
        self.assertEqual(self.board.user_comments, [])

    def test_closed_report_rejects_action(self):
        raw = self._save()

        status, message = reports.apply_report_action(
            raw, "submit", {"action": ["submit"]}, still_open=False
        )

        self.assertEqual(status, 409)
        self.assertEqual(
            message, "This report has already been answered or superseded."
        )
        self.assertEqual(self.board.user_comments, [])
        self.enqueue.assert_not_called()

    def test_handle_report_click_reuses_shared_flash(self):
        self._save()
        url = report.report_link("http://board", runtime.SECRET, "t1", "c1")
        query = url.split("?", 1)[1]

        status, page = reports.handle_report_click(
            "POST", query, b"action=submit&q1=Beta"
        )

        self.assertEqual(status, 200)
        self.assertIn("Reply posted to the board", page)
        self.assertEqual(self.board.user_comments, [("t1", "[bridge:answers]\n1. Beta")])
        self.enqueue.assert_called_once_with("t1")

    def test_handle_report_click_audit_uses_the_label_trigger(self):
        self._save()
        url = report.report_link("http://board", runtime.SECRET, "t1", "c1")
        query = url.split("?", 1)[1]

        status, page = reports.handle_report_click("POST", query, b"action=audit")

        self.assertEqual(status, 200)
        self.assertIn("Audit requested.", page)
        self.assertEqual(
            self.board.added_labels,
            [("t1", audit.AUDIT_REQUEST_LABEL, audit.AUDIT_REQUEST_COLOR)],
        )
        self.assertEqual(self.board.moved, [])
        self.enqueue.assert_called_once_with("t1")


if __name__ == "__main__":
    unittest.main()
