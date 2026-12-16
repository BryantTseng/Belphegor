"""Tests for manually resetting a card's session.

Two layers are covered:

* ``POST /api/kanban/reset-session`` — request validation, cross-origin
  protection and status mapping (400 invalid, 404 missing, 409 busy, 500).
* ``kanban.reset_session`` — live/claimed refusal, idempotence without a
  session, handoff recording, footer clearing, queue/steer cleanup and the
  board cache invalidation.
"""

from __future__ import annotations

import io
import json
import os
import sys
import types
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

import belphegor  # noqa: E402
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


def _request(path: str, payload, *, headers=None) -> _Harness:
    body = json.dumps(payload).encode("utf-8")
    base_headers = {
        "Host": "127.0.0.1:8787",
        "Content-Length": str(len(body)),
        "Content-Type": "application/json",
    }
    base_headers.update(headers or {})
    return _Harness(path, body=body, headers=base_headers)


class TestResetSessionRoute(unittest.TestCase):
    def test_success_returns_envelope_and_forwards_the_card_id(self):
        handler = _request("/api/kanban/reset-session", {"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "reset_session",
            return_value={"ok": True, "card_id": "c1"},
            create=True,
        ) as reset_session:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.json_body(), {"ok": True, "card_id": "c1"})
        reset_session.assert_called_once_with("c1")

    def test_missing_card_id_is_rejected(self):
        handler = _request("/api/kanban/reset-session", {})
        with mock.patch.object(kanban, "reset_session", create=True) as reset_session:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("card_id", handler.json_body()["error"])
        reset_session.assert_not_called()

    def test_blank_card_id_is_rejected(self):
        handler = _request("/api/kanban/reset-session", {"card_id": "   "})
        with mock.patch.object(kanban, "reset_session", create=True) as reset_session:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("card_id", handler.json_body()["error"])
        reset_session.assert_not_called()

    def test_non_object_json_is_rejected(self):
        handler = _request("/api/kanban/reset-session", ["c1"])
        with mock.patch.object(kanban, "reset_session", create=True) as reset_session:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("JSON object", handler.json_body()["error"])
        reset_session.assert_not_called()

    def test_cross_origin_reset_is_rejected(self):
        handler = _request(
            "/api/kanban/reset-session",
            {"card_id": "c1"},
            headers={"Origin": "http://evil.example"},
        )
        with mock.patch.object(kanban, "reset_session", create=True) as reset_session:
            handler.do_POST()

        self.assertEqual(handler.status, 403)
        self.assertIn("cross-origin", handler.json_body()["error"])
        reset_session.assert_not_called()

    def test_busy_card_is_a_409(self):
        handler = _request("/api/kanban/reset-session", {"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "reset_session",
            side_effect=kanban.CardBusy("stop the running turn before resetting the session"),
            create=True,
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 409)
        self.assertIn("running turn", handler.json_body()["error"])

    def test_missing_card_is_a_404(self):
        handler = _request("/api/kanban/reset-session", {"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "reset_session",
            side_effect=KeyError("card c1 not found"),
            create=True,
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 404)
        self.assertIn("not found", handler.json_body()["error"])

    def test_invalid_card_id_from_service_is_a_400(self):
        handler = _request("/api/kanban/reset-session", {"card_id": "../x"})
        with mock.patch.object(
            kanban,
            "reset_session",
            side_effect=ValueError("invalid card_id"),
            create=True,
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.json_body()["error"], "invalid card_id")

    def test_unexpected_failure_is_a_500(self):
        handler = _request("/api/kanban/reset-session", {"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "reset_session",
            side_effect=RuntimeError("boom"),
            create=True,
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 500)
        self.assertEqual(handler.json_body()["error"], "boom")


class _FakeBoard:
    """Board provider exposing card detail and session-footer clearing."""

    def __init__(self, session_id: str | None = "s1"):
        self.session_id = session_id
        self.missing = False
        self.missing_error = "value"
        self.cleared: list[tuple[str, str | None]] = []

    def card_detail(self, task_id: str) -> dict:
        if self.missing:
            if self.missing_error == "key":
                raise KeyError(f"card {task_id} not found")
            raise ValueError(f"card {task_id} not found")
        card = {"id": task_id, "title": "Card", "list_name": "Doing"}
        if self.session_id is not None:
            card["session_id"] = self.session_id
            card["has_session"] = True
        return {"card": card, "session_id": self.session_id}

    def clear_session_label(self, task_id: str, provider: str | None = None) -> None:
        self.session_id = None
        self.cleared.append((task_id, provider))


class TestKanbanResetSessionService(unittest.TestCase):
    def setUp(self):
        self.board = _FakeBoard()
        self.session_rotation = types.ModuleType("belphegor.session_rotation")
        self.session_rotation.record_handoff = mock.Mock()
        self.patches = [
            mock.patch.object(runtime, "BOARD", self.board),
            mock.patch.object(
                runtime, "AGENT", types.SimpleNamespace(name="opencode")
            ),
            mock.patch.object(belphegor, "session_rotation", self.session_rotation, create=True),
            mock.patch.object(liveness, "active_kind", return_value=None),
            mock.patch.object(jobs, "has_claimed", return_value=False),
            mock.patch.object(jobs, "cancel_queued", return_value=False),
            mock.patch.object(jobs, "enqueue"),
            mock.patch.object(runtime, "has_procs", return_value=False),
            mock.patch.object(runtime, "take_steer"),
            mock.patch.object(runtime, "clear_cancel"),
            mock.patch.object(kanban, "invalidate"),
        ]
        (
            _board,
            _agent,
            _rotation,
            self.active_kind,
            self.has_claimed,
            self.cancel_queued,
            self.enqueue,
            self.has_procs,
            self.take_steer,
            self.clear_cancel,
            self.invalidate,
        ) = [patch.start() for patch in self.patches]
        self.record_handoff = self.session_rotation.record_handoff

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        kanban.invalidate()

    def test_invalid_card_id_is_rejected_before_the_provider(self):
        for card_id in ("", "   ", "../etc/passwd", "a" * 129):
            with self.subTest(card_id=card_id):
                with self.assertRaises(ValueError):
                    kanban.reset_session(card_id)

        self.assertEqual(self.board.cleared, [])

    def test_success_records_handoff_clears_footer_and_cache(self):
        result = kanban.reset_session("c1")

        self.assertEqual(result, {"ok": True, "card_id": "c1"})
        self.assertEqual(self.board.cleared, [("c1", "opencode")])
        self.assertIsNone(self.board.session_id)
        self.record_handoff.assert_called_once_with(
            "c1",
            provider="opencode",
            old_session_id="s1",
            context_tokens=None,
        )
        self.cancel_queued.assert_called_once_with("c1")
        self.take_steer.assert_called_once_with("c1")
        self.clear_cancel.assert_called_once_with("c1")
        self.invalidate.assert_called_once_with()
        self.enqueue.assert_not_called()

    def test_no_session_is_idempotent_without_handoff_or_clear(self):
        self.board.session_id = None

        result = kanban.reset_session("c1")

        self.assertEqual(result, {"ok": True, "card_id": "c1"})
        self.assertEqual(self.board.cleared, [])
        self.record_handoff.assert_not_called()
        self.cancel_queued.assert_not_called()
        self.take_steer.assert_not_called()
        self.clear_cancel.assert_not_called()
        self.invalidate.assert_not_called()

    def test_live_plan_and_audit_runs_are_refused(self):
        for kind in ("run", "plan", "audit"):
            with self.subTest(kind=kind):
                self.active_kind.return_value = kind
                with self.assertRaises(kanban.CardBusy):
                    kanban.reset_session("c1")

        self.assertEqual(self.board.cleared, [])
        self.record_handoff.assert_not_called()
        self.cancel_queued.assert_not_called()
        self.invalidate.assert_not_called()

    def test_claimed_turn_is_refused(self):
        self.has_claimed.return_value = True
        with self.assertRaises(kanban.CardBusy):
            kanban.reset_session("c1")

        self.assertEqual(self.board.cleared, [])
        self.record_handoff.assert_not_called()

    def test_registered_processes_are_refused(self):
        self.has_procs.return_value = True
        with self.assertRaises(kanban.CardBusy):
            kanban.reset_session("c1")

        self.assertEqual(self.board.cleared, [])
        self.record_handoff.assert_not_called()

    def test_a_turn_that_starts_while_draining_is_refused(self):
        self.active_kind.side_effect = [None, "run"]
        with self.assertRaises(kanban.CardBusy):
            kanban.reset_session("c1")

        self.cancel_queued.assert_called_once_with("c1")
        self.assertEqual(self.board.cleared, [])
        self.record_handoff.assert_not_called()

    def test_missing_card_raises_key_error(self):
        for error_kind in ("value", "key"):
            with self.subTest(error_kind=error_kind):
                self.board.missing = True
                self.board.missing_error = error_kind
                with self.assertRaises(KeyError):
                    kanban.reset_session("c1")
                self.board.missing = False

        self.assertEqual(self.board.cleared, [])
        self.record_handoff.assert_not_called()

    def test_missing_agent_guards_provider_as_none(self):
        with mock.patch.object(runtime, "AGENT", None):
            result = kanban.reset_session("c1")

        self.assertEqual(result, {"ok": True, "card_id": "c1"})
        self.record_handoff.assert_called_once_with(
            "c1",
            provider=None,
            old_session_id="s1",
            context_tokens=None,
        )
        self.assertEqual(self.board.cleared, [("c1", None)])


if __name__ == "__main__":
    unittest.main()
