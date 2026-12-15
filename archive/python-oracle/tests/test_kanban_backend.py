"""Tests for the provider-agnostic board API used by the /kanban frontend."""

from __future__ import annotations

import io
import json
import os
import queue
import subprocess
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

from providers import Task  # noqa: E402
from belphegor import activity, audit, jobs, kanban, liveness, runtime, workspace  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402


class _FakeBoard:
    def __init__(self):
        self.list_count = 0
        self.snapshot_count = 0
        self.created = []
        self.moved = []
        self.bucket_moves = []
        self.comments = []
        self.added_labels = []
        self.uploads = []
        self.edited = []
        self.card_list_name = "Doing"

    def list_boards(self):
        self.list_count += 1
        return [{"id": "b1", "name": "KB"}]

    def board_snapshot(self, board_id):
        self.snapshot_count += 1
        return {
            "id": board_id,
            "name": "KB",
            "columns": [],
            "cards": [{"id": "c1", "title": "Card"}],
            "labels": [{"id": "lb1", "title": runtime.TRIGGER_LABEL, "color": "lagoon-blue"}],
        }

    def create_card(self, board_id, list_id, title, description=""):
        self.created.append((board_id, list_id, title, description))
        # The built-in board create response always reports an empty label list.
        return {"id": "c9", "title": title, "labels": []}

    def edit_card(self, card_id, *, title=None, description=None):
        self.edited.append((card_id, title, description))
        return {"id": card_id}

    def add_label(self, task_id, title, color):
        self.added_labels.append((task_id, title, color))

    def card_detail(self, task_id):
        return {
            "card": {"id": task_id, "title": "Card", "list_name": self.card_list_name},
            "session_id": "s1",
        }

    def move_card(self, task_id, list_id, position=None):
        self.moved.append((task_id, list_id, position))
        return True

    def move_to(self, task, bucket):
        self.bucket_moves.append((task, bucket))
        return True

    def post_user_comment(self, task_id, text):
        self.comments.append((task_id, text))

    def upload_attachment(self, task_id, file_path, name=None, *, as_user=False):
        raw = file_path.read_bytes()
        self.uploads.append((task_id, file_path, name, as_user, raw))
        return types.SimpleNamespace(
            id="att1",
            name=name or file_path.name,
            is_image=True,
            size_bytes=len(raw),
        )


class TestKanbanService(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeBoard()
        self.patches = [
            mock.patch.object(runtime, "BOARD", self.fake),
            mock.patch.object(jobs, "enqueue"),
            # Hermetic liveness: never scan the real runs tree; tests drive the
            # process-local map via runtime.active_jobs patches.
            mock.patch.object(liveness, "_journal_kinds", return_value={}),
        ]
        self.enqueue = self.patches[1].start()
        self.patches[0].start()
        self.patches[2].start()
        kanban.invalidate()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        kanban.invalidate()

    def test_boards_and_board_cache_invalidate(self):
        a = kanban.boards()
        b = kanban.boards()
        self.assertEqual(a, {"boards": [{"id": "b1", "name": "KB"}]})
        self.assertEqual(a, b)
        self.assertEqual(self.fake.list_count, 1)

        kanban.board("b1")
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 1)
        kanban.invalidate()
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 2)

    def test_create_card_invalidates_and_enqueues_trigger(self):
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 1)

        created = kanban.create_card(
            "b1", "l1", "New", "desc", labels=[{"title": runtime.TRIGGER_LABEL, "color": "4f7cff"}]
        )

        self.assertEqual(created["id"], "c9")
        self.assertEqual(self.fake.created, [("b1", "l1", "New", "desc")])
        self.assertEqual(self.fake.added_labels, [("c9", runtime.TRIGGER_LABEL, "4f7cff")])
        self.enqueue.assert_called_once_with("c9")

        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 2)

    def test_create_card_with_non_trigger_label_does_not_enqueue(self):
        created = kanban.create_card(
            "b1", "l1", "New", labels=[{"title": "bug", "color": "red"}]
        )

        self.assertEqual(created["id"], "c9")
        self.assertEqual(self.fake.added_labels, [("c9", "bug", "red")])
        self.enqueue.assert_not_called()

    def test_edit_card_forwards_invalidates_and_does_not_enqueue(self):
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 1)

        out = kanban.edit_card("c1", title="  New title  ", description="Body")

        self.assertEqual(out["card"]["id"], "c1")
        self.assertEqual(self.fake.edited, [("c1", "New title", "Body")])
        self.enqueue.assert_not_called()

        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 2)

    def test_edit_card_title_only_forwards_none_description(self):
        kanban.edit_card("c1", title="Renamed")

        self.assertEqual(self.fake.edited, [("c1", "Renamed", None)])
        self.enqueue.assert_not_called()

    def test_edit_card_validates_input(self):
        for bad in ("", "../x", "a/b", "x" * 129):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    kanban.edit_card(bad, title="ok")
        with self.assertRaises(ValueError):
            kanban.edit_card("c1", title="   ")
        with self.assertRaises(ValueError):
            kanban.edit_card("c1", title="ok", description="x" * 20001)
        with self.assertRaises(ValueError):
            kanban.edit_card("c1")

        self.assertEqual(self.fake.edited, [])
        self.enqueue.assert_not_called()

    def test_edit_card_accepts_max_length_description(self):
        kanban.edit_card("c1", description="x" * 20000)

        self.assertEqual(self.fake.edited, [("c1", None, "x" * 20000)])

    def test_board_includes_labels_and_trigger_label(self):
        snap = kanban.board("b1")

        self.assertEqual(
            snap["labels"],
            [{"id": "lb1", "title": runtime.TRIGGER_LABEL, "color": "lagoon-blue"}],
        )
        self.assertEqual(snap["trigger_label"], runtime.TRIGGER_LABEL)

    def test_move_to_action_list_enqueues_and_comment_enqueues(self):
        self.assertTrue(kanban.move_card("c1", "l2"))
        self.assertEqual(self.fake.moved, [("c1", "l2", None)])
        self.enqueue.assert_called_once_with("c1")

        self.enqueue.reset_mock()
        kanban.comment("c1", "please continue")
        self.assertEqual(self.fake.comments, [("c1", "please continue")])
        self.enqueue.assert_called_once_with("c1")

    def test_move_card_to_planning_list_enqueues_a_run(self):
        self.fake.card_list_name = "Planning"

        self.assertTrue(kanban.move_card("c1", "l4"))

        self.assertEqual(self.fake.moved, [("c1", "l4", None)])
        self.enqueue.assert_called_once_with("c1")

    def test_request_audit_attaches_label_enqueues_and_does_not_move(self):
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 1)

        out = kanban.request_audit("c1")

        self.assertEqual(out, {"card_id": "c1", "queued": True})
        self.assertEqual(
            self.fake.added_labels,
            [("c1", audit.AUDIT_REQUEST_LABEL, audit.AUDIT_REQUEST_COLOR)],
        )
        self.enqueue.assert_called_once_with("c1")
        self.assertEqual(self.fake.moved, [])
        self.assertEqual(self.fake.bucket_moves, [])

        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 2)

    def test_request_audit_is_idempotent_when_label_already_attached(self):
        with mock.patch.object(self.fake, "add_label", side_effect=RuntimeError("409")):
            with mock.patch.object(
                self.fake,
                "card_detail",
                return_value={
                    "card": {
                        "id": "c1",
                        "labels": [{"id": "lb9", "title": audit.AUDIT_REQUEST_LABEL}],
                    }
                },
            ):
                out = kanban.request_audit("c1")

        self.assertEqual(out, {"card_id": "c1", "queued": True})
        self.enqueue.assert_called_once_with("c1")
        self.assertEqual(self.fake.moved, [])

    def test_request_audit_surfaces_a_real_label_failure(self):
        with mock.patch.object(self.fake, "add_label", side_effect=RuntimeError("offline")):
            with mock.patch.object(
                self.fake, "card_detail", return_value={"card": {"id": "c1", "labels": []}}
            ):
                with self.assertRaises(RuntimeError):
                    kanban.request_audit("c1")
        self.enqueue.assert_not_called()

    def test_request_audit_rejects_invalid_card_id(self):
        for bad in ("", "../x", "a/b", "x" * 129):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    kanban.request_audit(bad)
        self.enqueue.assert_not_called()

    def test_auditing_is_not_an_enqueue_column(self):
        self.assertNotIn("auditing", kanban._ENQUEUE_LISTS)

    def test_move_card_to_todo_list_enqueues_once(self):
        # Native board drags use the Planka bot key, so the cardUpdate webhook
        # is self-filtered. The move itself must still start the card.
        for list_name in ("To-Do", "todo"):
            with self.subTest(list_name=list_name):
                self.fake.card_list_name = list_name
                self.fake.moved.clear()
                self.enqueue.reset_mock()

                self.assertTrue(kanban.move_card("c1", "l1"))

                self.assertEqual(self.fake.moved, [("c1", "l1", None)])
                self.enqueue.assert_called_once_with("c1")

    def test_move_card_to_backlog_does_not_enqueue(self):
        self.fake.card_list_name = "Backlog"

        self.assertTrue(kanban.move_card("c1", "l0"))

        self.assertEqual(self.fake.moved, [("c1", "l0", None)])
        self.enqueue.assert_not_called()

    def test_move_to_invokes_provider_and_invalidates_task_board_cache(self):
        task = Task(id="c1", title="Card", project_id="b1")
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 1)

        self.assertTrue(kanban.move_to(task, "doing"))

        self.assertEqual(self.fake.bucket_moves, [(task, "doing")])
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 2)

    def test_move_to_invalidates_cache_when_provider_returns_false(self):
        task = Task(id="c1", title="Card", project_id="b1")
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 1)

        with mock.patch.object(self.fake, "move_to", return_value=False):
            self.assertFalse(kanban.move_to(task, "doing"))

        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 2)

    def test_move_to_invalidates_cache_when_provider_raises(self):
        task = Task(id="c1", title="Card", project_id="b1")
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 1)

        with mock.patch.object(
            self.fake, "move_to", side_effect=RuntimeError("network down")
        ):
            with self.assertRaises(RuntimeError):
                kanban.move_to(task, "doing")

        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 2)

    def test_upload_attachment_writes_temp_calls_provider_and_invalidates(self):
        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 1)

        shape = kanban.upload_attachment(
            "c1", "../../Badge.PNG", b"\x89PNGDATA", "image/png"
        )

        self.assertEqual(
            shape,
            {
                "id": "att1",
                "name": "Badge.PNG",
                "is_image": True,
                "size_bytes": 8,
                "url": "/api/kanban/attachment?id=att1",
            },
        )
        self.assertEqual(len(self.fake.uploads), 1)
        card_id, tmp_path, name, as_user, raw = self.fake.uploads[0]
        self.assertEqual(card_id, "c1")
        self.assertEqual(name, "Badge.PNG")
        self.assertTrue(as_user)
        self.assertEqual(raw, b"\x89PNGDATA")
        self.assertEqual(tmp_path.suffix, ".PNG")
        self.assertFalse(tmp_path.exists())

        kanban.board("b1")
        self.assertEqual(self.fake.snapshot_count, 2)

    def test_upload_attachment_extensionless_image_gets_a_suffix(self):
        shape = kanban.upload_attachment(
            "c1", "clipboard", b"\x89PNGDATA", "image/png"
        )

        self.assertTrue(shape["is_image"])
        self.assertEqual(shape["name"], "clipboard.png")
        card_id, tmp_path, name, as_user, raw = self.fake.uploads[0]
        self.assertEqual(card_id, "c1")
        self.assertEqual(name, "clipboard.png")
        self.assertTrue(as_user)
        self.assertEqual(tmp_path.suffix, ".png")
        self.assertEqual(raw, b"\x89PNGDATA")

    def test_upload_attachment_svg_content_type_is_not_an_inline_image(self):
        class _NoHintBoard:
            def upload_attachment(self, task_id, file_path, name=None, *, as_user=False):
                return types.SimpleNamespace(
                    id="att2", name=name or file_path.name, size_bytes=file_path.stat().st_size
                )

        with mock.patch.object(runtime, "BOARD", _NoHintBoard()):
            svg = kanban.upload_attachment("c1", "diagram.svg", b"<svg/>", "image/svg+xml")
            png = kanban.upload_attachment("c1", "pic.png", b"\x89PNG", "image/png")
            html = kanban.upload_attachment("c1", "page.html", b"<h1/>", "text/html")

        self.assertFalse(svg["is_image"])
        self.assertTrue(png["is_image"])
        self.assertFalse(html["is_image"])

    def test_upload_attachment_rejects_empty_over_cap_and_bad_id(self):
        with self.assertRaises(ValueError):
            kanban.upload_attachment("c1", "empty.txt", b"")
        with mock.patch.object(runtime, "MAX_ATTACHMENT_BYTES", 4):
            with self.assertRaises(ValueError):
                kanban.upload_attachment("c1", "big.txt", b"12345")
        for bad in ("", "../x", "a/b", "x" * 129):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    kanban.upload_attachment(bad, "ok.txt", b"ok")
        self.assertEqual(self.fake.uploads, [])

    def test_card_returns_runs_and_workspace_shape(self):
        out = kanban.card("c1")
        self.assertEqual(out["card"]["id"], "c1")
        self.assertEqual([r["session_id"] for r in out["runs"] if r["kind"] == "session"], ["s1"])
        self.assertIn("workspace", out)

    def test_card_workspace_reports_a_dirty_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "task-c1-dirty"
            repo.mkdir()
            (repo / "a.txt").write_text("a\n")
            git = [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@kanban.local",
                "-c",
                "commit.gpgsign=false",
            ]
            subprocess.run([*git, "init", "-q"], cwd=repo, check=True, capture_output=True)
            subprocess.run([*git, "add", "-A"], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                [*git, "commit", "-q", "-m", "init"], cwd=repo, check=True, capture_output=True
            )
            (repo / "a.txt").write_text("b\n")
            with mock.patch.object(runtime, "TASKS_ROOT", Path(tmp)), mock.patch.object(
                workspace, "workspace_mode_of", return_value="scratch"
            ):
                out = kanban.card("c1")

        ws = out["workspace"]
        self.assertEqual(ws["mode"], "scratch")
        self.assertEqual(ws["path"], str(repo))
        self.assertTrue(ws["dirty"])
        self.assertEqual(ws["dirty_count"], 1)
        self.assertEqual(ws["dirty_files"], ["a.txt"])
        self.assertEqual(
            ws["dirty_summary"],
            {"modified": 1, "added": 0, "deleted": 0, "untracked": 0},
        )

    def test_board_and_card_stamp_live_active_state(self):
        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "audit"}):
            kanban.invalidate()
            self.assertEqual(kanban.board("b1")["cards"][0]["active"], "audit")
            self.assertEqual(kanban.card("c1")["card"]["active"], "audit")

        with mock.patch.object(runtime, "active_jobs", return_value={}):
            kanban.invalidate()
            self.assertIsNone(kanban.board("b1")["cards"][0]["active"])
            self.assertIsNone(kanban.card("c1")["card"]["active"])

    @staticmethod
    def _overlay_snapshot(list_name, list_id="l1"):
        return {
            "columns": [
                {"id": "l1", "name": "To-Do"},
                {"id": "l2", "name": "Doing"},
                {"id": "l3", "name": "Auditing"},
                {"id": "l4", "name": "Planning"},
                {"id": "l5", "name": "Done"},
            ],
            "cards": [{"id": "c1", "list_id": list_id, "list_name": list_name}],
        }

    def test_apply_active_run_card_cached_in_todo_renders_in_doing(self):
        snapshot = self._overlay_snapshot("To-Do")

        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "run"}):
            card = kanban._apply_active(snapshot)["cards"][0]

        self.assertEqual(card["active"], "run")
        self.assertEqual(card["list_id"], "l2")
        self.assertEqual(card["list_name"], "Doing")

    def test_apply_active_audit_card_stays_in_its_current_column(self):
        # Audits are read-only and have no target column: the active flag still
        # drives the spinner, but the card must not jump anywhere.
        for cached, list_id in (("To-Do", "l1"), ("Done", "l5")):
            with self.subTest(cached=cached):
                snapshot = self._overlay_snapshot(cached, list_id)

                with mock.patch.object(runtime, "active_jobs", return_value={"c1": "audit"}):
                    card = kanban._apply_active(snapshot)["cards"][0]

                self.assertEqual(card["active"], "audit")
                self.assertEqual(card["list_id"], list_id)
                self.assertEqual(card["list_name"], cached)

    def test_apply_active_keeps_queued_card_in_todo(self):
        snapshot = self._overlay_snapshot("To-Do")

        with mock.patch.object(runtime, "active_jobs", return_value={}):
            card = kanban._apply_active(snapshot)["cards"][0]

        self.assertIsNone(card["active"])
        self.assertEqual(card["list_id"], "l1")
        self.assertEqual(card["list_name"], "To-Do")

    def test_apply_active_marks_queued_without_moving_the_column(self):
        # A queued card is waiting for a slot, not executing: its column must
        # stay exactly where it is, but the flag lets the UI show "Queued".
        for list_name, list_id in (("To-Do", "l1"), ("Planning", "l4"), ("Need Action", "l6")):
            with self.subTest(list_name=list_name):
                snapshot = {
                    "columns": [
                        {"id": "l1", "name": "To-Do"},
                        {"id": "l2", "name": "Doing"},
                        {"id": "l4", "name": "Planning"},
                        {"id": "l6", "name": "Need Action"},
                    ],
                    "cards": [{"id": "c1", "list_id": list_id, "list_name": list_name}],
                }

                with mock.patch.object(runtime, "active_jobs", return_value={}), mock.patch.object(
                    jobs, "queued_ids", return_value={"c1"}
                ):
                    card = kanban._apply_active(snapshot)["cards"][0]

                self.assertEqual(card["active"], "queued")
                self.assertEqual(card["list_id"], list_id)
                self.assertEqual(card["list_name"], list_name)

    def test_apply_active_queued_only_marks_cards_actually_queued(self):
        snapshot = {
            "columns": [{"id": "l1", "name": "To-Do"}],
            "cards": [
                {"id": "c1", "list_id": "l1", "list_name": "To-Do"},
                {"id": "c2", "list_id": "l1", "list_name": "To-Do"},
            ],
        }

        with mock.patch.object(runtime, "active_jobs", return_value={}), mock.patch.object(
            jobs, "queued_ids", return_value={"c1"}
        ):
            cards = kanban._apply_active(snapshot)["cards"]

        self.assertEqual([card["active"] for card in cards], ["queued", None])

    def test_card_marks_queued_active_and_reports_a_queued_run(self):
        self.fake.card_list_name = "To-Do"

        with mock.patch.object(runtime, "active_jobs", return_value={}), mock.patch.object(
            jobs, "queued_ids", return_value={"c1"}
        ):
            out = kanban.card("c1")

        # card() mirrors _apply_active: queued flag, column untouched.
        self.assertEqual(out["card"]["active"], "queued")
        self.assertEqual(out["card"]["list_name"], "To-Do")
        self.assertEqual(
            [run["kind"] for run in out["runs"]],
            ["queued", "session"],
        )
        self.assertTrue(out["runs"][0]["active"])

    def test_runs_for_reports_queued_from_a_busy_state(self):
        # `_runs_for` reads the precise queue set (not the coarser is_busy,
        # which also stays true while a task is running).
        with mock.patch.object(runtime, "active_jobs", return_value={}), mock.patch.object(
            jobs, "queued_ids", return_value={"c1"}
        ):
            runs = kanban._runs_for("c1", None)

        self.assertEqual(
            runs,
            [{"id": "c1", "kind": "queued", "status": "queued", "active": True}],
        )

    def test_card_exposes_newest_journaled_run_status(self):
        # The drawer resolves status on every tab from the card payload, so the
        # newest journaled run status rides along with the detail (``_runs_for``
        # only knows pseudo-runs; the real journal is the source of truth).
        newest = {"run_id": "c1/s2", "status": "NEEDS_INPUT", "started_ts": 20}
        older = {"run_id": "c1/s1", "status": "DONE", "started_ts": 10}
        cases = (
            ("no runs", [], None),
            ("newest wins", [newest, older], "NEEDS_INPUT"),
        )
        for label, runs, expected in cases:
            with self.subTest(label=label):
                with mock.patch.object(runtime, "active_jobs", return_value={}), mock.patch.object(
                    jobs, "queued_ids", return_value=set()
                ), mock.patch(
                    "belphegor.kanban.run_events.list_runs", return_value=runs
                ) as list_runs:
                    out = kanban.card("c1")

                self.assertEqual(out["card"]["last_run_status"], expected)
                list_runs.assert_called_once_with("c1")

    def test_card_degrades_when_journal_read_fails(self):
        # The journal is a side channel: a read error must leave the payload
        # usable (``None``) and only log a warning, never raise.
        with mock.patch.object(runtime, "active_jobs", return_value={}), mock.patch.object(
            jobs, "queued_ids", return_value=set()
        ), mock.patch(
            "belphegor.kanban.run_events.list_runs", side_effect=OSError("boom")
        ), self.assertLogs("bridge.kanban", level="WARNING") as logs:
            out = kanban.card("c1")

        self.assertIsNone(out["card"]["last_run_status"])
        self.assertTrue(any("run journal status lookup failed" in line for line in logs.output))

    def test_board_api_payload_carries_a_build_id(self):
        # The live board response is how a long-running tab notices a rebuilt
        # bundle, so the JSON (not just the internal dict) must carry the id.
        self.fake.board_snapshot = lambda board_id: {
            "id": board_id,
            "name": "KB",
            "columns": [],
            "cards": [],
            "labels": [],
        }  # type: ignore[assignment]

        harness = _SseHarness("/api/kanban/board?board_id=b1")
        with mock.patch.object(runtime, "BOARD", self.fake), mock.patch.object(
            jobs, "queued_ids", return_value=set()
        ):
            harness.do_GET()

        self.assertEqual(harness.status, 200)
        payload = json.loads(harness.body())
        self.assertEqual(payload["id"], "b1")
        self.assertRegex(payload.get("build_id") or "", r"^[0-9a-f]{12}$")

    def test_apply_active_never_pulls_cards_out_of_done(self):
        snapshot = self._overlay_snapshot("Done", "l5")

        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "run"}):
            card = kanban._apply_active(snapshot)["cards"][0]

        self.assertEqual(card["active"], "run")
        self.assertEqual(card["list_id"], "l5")
        self.assertEqual(card["list_name"], "Done")

    def test_apply_active_plan_card_cached_in_todo_renders_in_planning(self):
        snapshot = self._overlay_snapshot("To-Do")

        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "plan"}):
            card = kanban._apply_active(snapshot)["cards"][0]

        self.assertEqual(card["active"], "plan")
        self.assertEqual(card["list_id"], "l4")
        self.assertEqual(card["list_name"], "Planning")

    def test_apply_active_plan_card_cached_in_planning_stays_planning(self):
        snapshot = self._overlay_snapshot("Planning", "l4")

        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "plan"}):
            card = kanban._apply_active(snapshot)["cards"][0]

        self.assertEqual(card["active"], "plan")
        self.assertEqual(card["list_id"], "l4")
        self.assertEqual(card["list_name"], "Planning")

    def test_apply_active_run_card_cached_in_planning_moves_to_doing(self):
        snapshot = self._overlay_snapshot("Planning", "l4")

        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "run"}):
            card = kanban._apply_active(snapshot)["cards"][0]

        self.assertEqual(card["active"], "run")
        self.assertEqual(card["list_id"], "l2")
        self.assertEqual(card["list_name"], "Doing")

    def test_apply_active_leaves_column_when_target_is_missing(self):
        snapshot = {
            "columns": [{"id": "l1", "name": "To-Do"}],
            "cards": [{"id": "c1", "list_id": "l1", "list_name": "To-Do"}],
        }

        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "run"}):
            card = kanban._apply_active(snapshot)["cards"][0]

        self.assertEqual(card["list_id"], "l1")
        self.assertEqual(card["list_name"], "To-Do")


class TestBoardCacheTTL(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeBoard()
        self.patch = mock.patch.object(runtime, "BOARD", self.fake)
        self.patch.start()
        kanban.invalidate()

    def tearDown(self):
        self.patch.stop()
        kanban.invalidate()

    def test_cache_ttl_is_short(self):
        self.assertLessEqual(kanban.CACHE_TTL_SECONDS, 5.0)

    def test_board_cache_expires_after_ttl_window(self):
        ttl = kanban.CACHE_TTL_SECONDS
        start = 1000.0
        # board() stores on the first call, then reads on the next. A read at
        # half the TTL stays cached; a read just past it must refetch.
        clock = types.SimpleNamespace(
            monotonic=mock.Mock(
                side_effect=[
                    start,
                    start + ttl / 2,
                    start + ttl + 0.1,
                    start + ttl + 0.1,
                ]
            )
        )
        with mock.patch.object(kanban, "time", clock):
            kanban.board("b1")  # store at `start`
            kanban.board("b1")  # read at start + ttl/2 -> cache hit
            self.assertEqual(self.fake.snapshot_count, 1)

            kanban.board("b1")  # read past TTL -> refetch + restamp

        self.assertEqual(self.fake.snapshot_count, 2)


class _SseStore:
    """Minimal live transcript store double for the SSE endpoint."""

    def __init__(self, events=(), *, available=True):
        self.queue = queue.Queue()
        for event in events:
            self.queue.put(event)
        self.available = available
        self.subscribed: list[str] = []
        self.unsubscribed: list[tuple[str, object]] = []

    def subscribe(self, session_id):
        self.subscribed.append(session_id)
        return self.queue if self.available else None

    def unsubscribe(self, session_id, q):
        self.unsubscribed.append((session_id, q))


class _SseHarness(web_server.Handler):
    """Drive ``_stream_transcript`` directly with in-memory streams."""

    def __init__(self, path: str):
        self.command = "GET"
        self.path = path
        self.headers = {}
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.status: int | None = None
        self.response_headers: dict[str, str] = {}

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = str(value)

    def end_headers(self):
        pass

    def header(self, name: str) -> str:
        for key, value in self.response_headers.items():
            if key.lower() == name.lower():
                return value
        return ""

    def body(self) -> bytes:
        return self.wfile.getvalue()


def _parse_sse(raw: bytes) -> list[tuple[str, dict | None]]:
    frames: list[tuple[str, dict | None]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        block = block.strip("\n")
        if not block:
            continue
        if block.startswith(":"):
            frames.append(("comment", None))
            continue
        event = None
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data_lines.append(line[len("data: "):])
        payload = json.loads("\n".join(data_lines)) if data_lines else None
        frames.append((event or "", payload))
    return frames


def _snapshot() -> dict:
    return {
        "node_id": "ses_1",
        "entries": [{"seq": 1, "key": "msg_1:0", "text": "hello"}],
        "next_cursor": 1,
        "next_updated_at": None,
        "done": False,
        "available": True,
        "live": True,
    }


class TestTranscriptStreamGenerator(unittest.TestCase):
    def test_emits_snapshot_entry_and_done_then_unsubscribes(self):
        store = _SseStore(
            [
                {"type": "entry", "entry": {"seq": 2, "key": "msg_1:0", "text": "hello world"}},
                {"type": "done"},
            ]
        )
        frames = list(
            web_server.transcript_stream_events(store, "ses_1", _snapshot())
        )
        parsed = _parse_sse(b"".join(frames))
        self.assertEqual([event for event, _ in parsed], ["snapshot", "entry", "done"])
        self.assertEqual(parsed[0][1], _snapshot())
        self.assertEqual(parsed[1][1], {"entry": {"seq": 2, "key": "msg_1:0", "text": "hello world"}})
        self.assertEqual(parsed[2][1], {"done": True})
        self.assertEqual(store.subscribed, ["ses_1"])
        self.assertEqual(len(store.unsubscribed), 1)
        self.assertEqual(store.unsubscribed[0][0], "ses_1")

    def test_no_live_session_sends_snapshot_then_done(self):
        for store in (None, _SseStore(available=False)):
            with self.subTest(store=store):
                parsed = _parse_sse(
                    b"".join(
                        web_server.transcript_stream_events(store, "ses_1", _snapshot())
                    )
                )
                self.assertEqual([event for event, _ in parsed], ["snapshot", "done"])

    def test_pings_while_idle_and_unsubscribes_on_close(self):
        store = _SseStore()
        generator = web_server.transcript_stream_events(
            store, "ses_1", _snapshot(), ping_interval=0.01
        )
        self.assertEqual(_parse_sse(next(generator))[0][0], "snapshot")
        # Resuming subscribes, then the empty queue yields a keep-alive comment.
        self.assertEqual(_parse_sse(next(generator))[0][0], "comment")
        self.assertEqual(store.subscribed, ["ses_1"])
        generator.close()
        self.assertEqual(len(store.unsubscribed), 1)

    def test_ignores_malformed_events(self):
        store = _SseStore(
            ["not-a-dict", {"type": "unknown"}, {"type": "entry", "entry": "nope"}, {"type": "done"}]
        )
        parsed = _parse_sse(
            b"".join(web_server.transcript_stream_events(store, "ses_1", _snapshot()))
        )
        self.assertEqual([event for event, _ in parsed], ["snapshot", "done"])


class TestTranscriptStreamHandler(unittest.TestCase):
    def _run(self, path: str, store, snapshot):
        harness = _SseHarness(path)
        with mock.patch.object(activity, "STORE", store), mock.patch.object(
            activity, "read_transcript", return_value=snapshot
        ), mock.patch.object(kanban, "card", return_value={"session_id": "ses_1"}), mock.patch.object(
            runtime, "AGENT", types.SimpleNamespace(name="opencode")
        ):
            harness._stream_transcript()
        return harness

    def test_streams_sse_headers_and_frames(self):
        store = _SseStore(
            [
                {"type": "entry", "entry": {"seq": 2, "key": "msg_1:0", "text": "hello world"}},
                {"type": "done"},
            ]
        )
        harness = self._run(
            "/api/kanban/transcript/stream?card_id=c1&node_id=ses_1&after=0&limit=2",
            store,
            _snapshot(),
        )

        self.assertEqual(harness.status, 200)
        self.assertEqual(harness.header("Content-Type"), "text/event-stream")
        self.assertEqual(harness.header("Cache-Control"), "no-cache")
        self.assertEqual(harness.header("Connection"), "close")
        self.assertEqual(harness.header("X-Accel-Buffering"), "no")
        self.assertEqual(harness.header("Content-Length"), "")
        self.assertEqual(harness.protocol_version, "HTTP/1.1")
        self.assertTrue(harness.close_connection)
        parsed = _parse_sse(harness.body())
        self.assertEqual([event for event, _ in parsed], ["snapshot", "entry", "done"])
        self.assertEqual(store.unsubscribed[0][0], "ses_1")

    def test_no_live_session_falls_back_to_polling(self):
        harness = self._run(
            "/api/kanban/transcript/stream?card_id=c1&node_id=ses_1",
            _SseStore(available=False),
            _snapshot(),
        )
        parsed = _parse_sse(harness.body())
        self.assertEqual([event for event, _ in parsed], ["snapshot", "done"])

    def test_client_disconnect_is_quiet(self):
        class _BrokenWFile(io.BytesIO):
            def write(self, _data):
                raise BrokenPipeError("client went away")

            def flush(self):
                pass

        harness = _SseHarness("/api/kanban/transcript/stream?card_id=c1&node_id=ses_1")
        harness.wfile = _BrokenWFile()
        with mock.patch.object(activity, "STORE", _SseStore()), mock.patch.object(
            activity, "read_transcript", return_value=_snapshot()
        ), mock.patch.object(kanban, "card", return_value={"session_id": "ses_1"}), mock.patch.object(
            runtime, "AGENT", types.SimpleNamespace(name="opencode")
        ):
            harness._stream_transcript()  # must not raise
        self.assertEqual(harness.status, 200)
        self.assertTrue(harness.close_connection)

    def test_get_route_dispatches_to_stream(self):
        harness = _SseHarness("/api/kanban/transcript/stream?card_id=c1&node_id=ses_1")
        with mock.patch.object(activity, "STORE", _SseStore(available=False)), mock.patch.object(
            activity, "read_transcript", return_value=_snapshot()
        ), mock.patch.object(kanban, "card", return_value={"session_id": "ses_1"}), mock.patch.object(
            runtime, "AGENT", types.SimpleNamespace(name="opencode")
        ):
            harness.do_GET()
        self.assertEqual(harness.status, 200)
        self.assertEqual(harness.header("Content-Type"), "text/event-stream")
        self.assertEqual([event for event, _ in _parse_sse(harness.body())], ["snapshot", "done"])

    def test_requires_card_and_node(self):
        harness = self._run("/api/kanban/transcript/stream?card_id=c1", None, _snapshot())
        self.assertEqual(harness.status, 400)
        self.assertEqual(json.loads(harness.body())["error"], "card_id and node_id are required")
        self.assertEqual(harness.header("Content-Type"), "application/json; charset=utf-8")


if __name__ == "__main__":
    unittest.main()
