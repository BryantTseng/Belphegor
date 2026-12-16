"""Tests for deleting a card from the native board.

Two layers are covered:

* ``POST /api/kanban/delete`` — request validation, cross-origin protection and
  the status mapping (400 invalid, 404 absent, 409 busy, 500 unexpected). The
  ``belphegor.kanban.delete_card`` service is mocked, so the route is isolated.
* ``kanban.delete_card`` — id validation, live/claimed refusal, queued drain,
  missing/unsupported provider handling, and the best-effort artifact purge
  (reports, verification receipt, prompt extra, run journal, task workspace).

The service's purge is exercised against temporary directories, so nothing
touches the host's state root or task workspaces.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

import prompts  # noqa: E402
from belphegor import jobs, kanban, liveness, runtime  # noqa: E402
from belphegor.web.server import Handler  # noqa: E402


class _Harness(Handler):
    """Drive handler methods directly with in-memory request/response streams."""

    def __init__(self, path: str, *, method: str = "POST", body: bytes = b"", headers=None):
        self.command = method
        self.path = path
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = str(value)
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status: int | None = None
        self.response_headers: dict[str, str] = {}

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def json_body(self) -> dict:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _delete_request(payload: dict | bytes, *, headers=None) -> _Harness:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    base_headers = {
        "Host": "127.0.0.1:8787",
        "Content-Length": str(len(body)),
        "Content-Type": "application/json",
    }
    base_headers.update(headers or {})
    return _Harness("/api/kanban/delete", body=body, headers=base_headers)


class TestKanbanDeleteRoute(unittest.TestCase):
    def setUp(self):
        kanban.invalidate()

    def tearDown(self):
        kanban.invalidate()

    def test_success_returns_envelope_and_forwards_the_card_id(self):
        handler = _delete_request({"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "delete_card",
            return_value={"card_id": "c1", "deleted": True},
            create=True,
        ) as delete_card:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(
            handler.json_body(), {"ok": True, "card_id": "c1", "deleted": True}
        )
        delete_card.assert_called_once_with("c1")

    def test_missing_card_id_is_rejected(self):
        handler = _delete_request({})
        with mock.patch.object(kanban, "delete_card", create=True) as delete_card:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("card_id", handler.json_body()["error"])
        delete_card.assert_not_called()

    def test_non_object_json_is_rejected(self):
        handler = _delete_request(b"[]")
        with mock.patch.object(kanban, "delete_card", create=True) as delete_card:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("Expected JSON object", handler.json_body()["error"])
        delete_card.assert_not_called()

    def test_invalid_json_is_rejected(self):
        handler = _delete_request(b"{not valid json")
        with mock.patch.object(kanban, "delete_card", create=True) as delete_card:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("Invalid JSON", handler.json_body()["error"])
        delete_card.assert_not_called()

    def test_cross_origin_delete_is_rejected(self):
        handler = _delete_request(
            {"card_id": "c1"}, headers={"Origin": "http://evil.example"}
        )
        with mock.patch.object(kanban, "delete_card", create=True) as delete_card:
            handler.do_POST()

        self.assertEqual(handler.status, 403)
        self.assertIn("cross-origin", handler.json_body()["error"])
        delete_card.assert_not_called()

    def test_busy_card_is_a_409(self):
        handler = _delete_request({"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "delete_card",
            side_effect=kanban.CardBusy("stop the running turn before deleting this card"),
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 409)
        self.assertIn("running turn", handler.json_body()["error"])

    def test_missing_card_is_a_404(self):
        handler = _delete_request({"card_id": "c1"})
        with mock.patch.object(
            kanban, "delete_card", side_effect=KeyError("card c1 not found")
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 404)
        self.assertIn("not found", handler.json_body()["error"])

    def test_unexpected_failure_is_a_500(self):
        handler = _delete_request({"card_id": "c1"})
        with mock.patch.object(
            kanban, "delete_card", side_effect=RuntimeError("boom")
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 500)
        self.assertIn("boom", handler.json_body()["error"])


class _FakeBoard:
    """Duck-typed board provider recording the delete call."""

    def __init__(self, result: bool = True):
        self.result = result
        self.deleted: list[str] = []

    def delete_card(self, task_id: str) -> bool:
        self.deleted.append(task_id)
        return self.result


class _NoDeleteBoard:
    """Provider that predates card deletion."""


class _NotImplementedBoard(_FakeBoard):
    def delete_card(self, task_id: str) -> bool:  # type: ignore[override]
        raise NotImplementedError


class TestKanbanDeleteService(unittest.TestCase):
    def setUp(self):
        self.board = _FakeBoard()
        self.patches = [
            mock.patch.object(runtime, "BOARD", self.board),
            mock.patch.object(liveness, "active_kind", return_value=None),
            mock.patch.object(liveness, "reset_cache"),
            mock.patch.object(jobs, "has_claimed", return_value=False),
            mock.patch.object(jobs, "cancel_queued", return_value=False),
            mock.patch.object(runtime, "has_procs", return_value=False),
            mock.patch.object(runtime, "take_steer"),
            mock.patch.object(runtime, "clear_cancel"),
            mock.patch.object(kanban, "invalidate"),
        ]
        (
            _board,
            self.active_kind,
            self.reset_cache,
            self.has_claimed,
            self.cancel_queued,
            self.has_procs,
            self.take_steer,
            self.clear_cancel,
            self.invalidate,
        ) = [patch.start() for patch in self.patches]

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        kanban.invalidate()

    def test_invalid_card_id_is_rejected_before_the_provider(self):
        for card_id in ("", "   ", "../etc/passwd", "a" * 129):
            with self.subTest(card_id=card_id):
                with self.assertRaises(ValueError):
                    kanban.delete_card(card_id)

        self.assertEqual(self.board.deleted, [])

    def test_delete_returns_the_envelope_and_drains_queued_state(self):
        result = kanban.delete_card("c1")

        self.assertEqual(result, {"card_id": "c1", "deleted": True})
        self.assertEqual(self.board.deleted, ["c1"])
        self.cancel_queued.assert_called_once_with("c1")
        self.take_steer.assert_called_once_with("c1")
        self.clear_cancel.assert_called_once_with("c1")
        self.invalidate.assert_called_once_with()

    def test_live_plan_and_audit_runs_are_refused(self):
        for kind in ("run", "plan", "audit"):
            with self.subTest(kind=kind):
                self.active_kind.return_value = kind
                with self.assertRaises(kanban.CardBusy):
                    kanban.delete_card("c1")

        self.assertEqual(self.board.deleted, [])
        self.cancel_queued.assert_not_called()

    def test_claimed_turn_is_refused(self):
        self.has_claimed.return_value = True
        with self.assertRaises(kanban.CardBusy):
            kanban.delete_card("c1")
        self.assertEqual(self.board.deleted, [])

    def test_registered_processes_are_refused(self):
        self.has_procs.return_value = True
        with self.assertRaises(kanban.CardBusy):
            kanban.delete_card("c1")
        self.assertEqual(self.board.deleted, [])

    def test_a_turn_that_starts_while_draining_is_refused(self):
        # The first liveness read is idle, the post-drain re-check is not.
        self.active_kind.side_effect = [None, "run"]
        with self.assertRaises(kanban.CardBusy):
            kanban.delete_card("c1")

        self.cancel_queued.assert_called_once_with("c1")
        self.assertEqual(self.board.deleted, [])

    def test_missing_card_raises_key_error(self):
        self.board.result = False
        with self.assertRaises(KeyError):
            kanban.delete_card("c1")
        self.assertEqual(self.board.deleted, ["c1"])
        self.invalidate.assert_not_called()

    def test_provider_without_delete_card_raises_value_error(self):
        with mock.patch.object(runtime, "BOARD", _NoDeleteBoard()):
            with self.assertRaises(ValueError) as ctx:
                kanban.delete_card("c1")
        self.assertIn("delete_card", str(ctx.exception))

    def test_provider_not_implemented_raises_value_error(self):
        with mock.patch.object(runtime, "BOARD", _NotImplementedBoard()):
            with self.assertRaises(ValueError) as ctx:
                kanban.delete_card("c1")
        self.assertIn("does not support deleting cards", str(ctx.exception))

    def test_purges_reports_receipts_prompt_run_journal_and_workspace(self):
        cid = "c1"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports = root / "reports"
            reports.mkdir()
            receipts = root / "verification"
            receipts.mkdir()
            state = root / "state"
            tasks = root / "tasks"
            for directory in (tasks, state):
                directory.mkdir()
            prompts_file = root / "prompts.json"

            report = reports / f"{cid}_report.json"
            prs = reports / f"{cid}.prs.json"
            other_report = reports / "c10_report.json"
            for path in (report, prs, other_report):
                path.write_text("{}", encoding="utf-8")

            receipt = receipts / f"{cid}.json"
            lookalike_receipt = receipts / f"{cid}x.json"
            receipt.write_text("{}", encoding="utf-8")
            lookalike_receipt.write_text("{}", encoding="utf-8")

            journal = state / "runs" / cid / "session"
            journal.mkdir(parents=True)
            (journal / "events.jsonl").write_text("{}\n", encoding="utf-8")
            sibling_journal = state / "runs" / "c2"
            sibling_journal.mkdir(parents=True)

            handoffs = state / "handoffs"
            handoffs.mkdir()
            handoff = handoffs / f"{cid}.json"
            sibling_handoff = handoffs / "c2.json"
            for path in (handoff, sibling_handoff):
                path.write_text("{}", encoding="utf-8")

            owned_dirs = [
                tasks / f"task-{cid}-slug",
                tasks / f"repo-task-{cid}-wt",
            ]
            kept_dirs = [
                tasks / f"task-{cid}x-slug",
                tasks / f"task-c10-slug",
            ]
            for directory in [*owned_dirs, *kept_dirs]:
                directory.mkdir()

            prompts.set_card_extra(
                cid, "extra instructions", env={"BELPHEGOR_PROMPTS_FILE": str(prompts_file)}
            )
            self.assertEqual(
                prompts.get_card_extra(
                    cid, env={"BELPHEGOR_PROMPTS_FILE": str(prompts_file)}
                ),
                "extra instructions",
            )

            env = {"BELPHEGOR_PROMPTS_FILE": str(prompts_file)}
            with (
                mock.patch.object(runtime, "REPORTS_DIR", reports),
                mock.patch.object(runtime, "VERIFICATION_DIR", receipts),
                mock.patch.object(runtime, "STATE_ROOT", state),
                mock.patch.object(runtime, "TASKS_ROOT", tasks),
                mock.patch.dict(os.environ, env, clear=False),
            ):
                result = kanban.delete_card(cid)

            self.assertEqual(result, {"card_id": cid, "deleted": True})
            self.assertFalse(report.exists())
            self.assertFalse(prs.exists())
            self.assertTrue(other_report.exists())
            self.assertFalse(receipt.exists())
            self.assertTrue(lookalike_receipt.exists())
            self.assertFalse((state / "runs" / cid).exists())
            self.assertTrue(sibling_journal.is_dir())
            self.assertFalse(handoff.exists())
            self.assertTrue(sibling_handoff.exists())
            for directory in owned_dirs:
                self.assertFalse(directory.exists(), directory.name)
            for directory in kept_dirs:
                self.assertTrue(directory.is_dir(), directory.name)
            self.assertEqual(
                prompts.get_card_extra(
                    cid, env={"BELPHEGOR_PROMPTS_FILE": str(prompts_file)}
                ),
                "",
            )
            self.reset_cache.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
