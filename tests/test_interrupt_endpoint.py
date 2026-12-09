"""HTTP-level tests for ``POST /api/kanban/interrupt`` and ``/api/kanban/stop``.

The card drawer posts ``{card_id, text}`` to interrupt a live turn and restart
it with the user's message; ``text`` is omitted for a plain stop. The legacy
``/stop`` endpoint must delegate to the same service call.
"""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor import kanban  # noqa: E402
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


class TestKanbanInterruptEndpoint(unittest.TestCase):
    def test_interrupt_with_text_returns_interrupted_shape(self):
        handler = _request(
            "/api/kanban/interrupt", {"card_id": "c1", "text": "  change approach  "}
        )
        with mock.patch.object(
            kanban,
            "interrupt",
            return_value={
                "card_id": "c1",
                "delivery": "interrupted",
                "comment_id": "m9",
            },
        ) as interrupt:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(
            handler.json_body(),
            {"ok": True, "card_id": "c1", "delivery": "interrupted", "comment_id": "m9"},
        )
        interrupt.assert_called_once_with("c1", "  change approach  ")

    def test_interrupt_text_for_queued_card_returns_queued_shape(self):
        handler = _request("/api/kanban/interrupt", {"card_id": "c1", "text": "go"})
        with mock.patch.object(
            kanban,
            "interrupt",
            return_value={"card_id": "c1", "delivery": "queued", "comment_id": "m1"},
        ) as interrupt:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(
            handler.json_body(),
            {"ok": True, "card_id": "c1", "delivery": "queued", "comment_id": "m1"},
        )
        interrupt.assert_called_once_with("c1", "go")

    def test_interrupt_without_text_passes_none(self):
        handler = _request("/api/kanban/interrupt", {"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "interrupt",
            return_value={"card_id": "c1", "delivery": "queued", "comment_id": None},
        ) as interrupt:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertTrue(handler.json_body()["ok"])
        interrupt.assert_called_once_with("c1", None)

    def test_stop_endpoint_delegates_to_interrupt(self):
        handler = _request("/api/kanban/stop", {"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "interrupt",
            return_value={"card_id": "c1", "delivery": "stopped", "comment_id": None},
        ) as interrupt:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(
            handler.json_body(),
            {"ok": True, "card_id": "c1", "delivery": "stopped", "comment_id": None},
        )
        interrupt.assert_called_once_with("c1", None)

    def test_stop_endpoint_ignores_a_supplied_text(self):
        handler = _request("/api/kanban/stop", {"card_id": "c1", "text": "steer me"})
        with mock.patch.object(
            kanban,
            "interrupt",
            return_value={"card_id": "c1", "delivery": "stopped", "comment_id": None},
        ) as interrupt:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        interrupt.assert_called_once_with("c1", None)

    def test_audit_stop_reports_the_audit_message(self):
        handler = _request("/api/kanban/stop", {"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "interrupt",
            side_effect=kanban.NoLiveRun("an audit cannot be interrupted"),
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 409)
        self.assertEqual(
            handler.json_body(), {"error": "an audit cannot be interrupted"}
        )

    def test_cross_origin_interrupt_is_rejected(self):
        for path in ("/api/kanban/interrupt", "/api/kanban/stop"):
            with self.subTest(path=path):
                handler = _request(
                    path,
                    {"card_id": "c1", "text": "hi"},
                    headers={"Origin": "http://evil.example"},
                )
                with mock.patch.object(kanban, "interrupt") as interrupt:
                    handler.do_POST()

                self.assertEqual(handler.status, 403)
                self.assertIn("cross-origin", handler.json_body()["error"])
                interrupt.assert_not_called()

    def test_missing_card_id_is_rejected_with_400(self):
        handler = _request("/api/kanban/interrupt", {"text": "hi"})
        with mock.patch.object(kanban, "interrupt") as interrupt:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("card_id", handler.json_body()["error"])
        interrupt.assert_not_called()

    def test_blank_card_id_is_rejected_with_400(self):
        handler = _request("/api/kanban/stop", {"card_id": "   "})
        with mock.patch.object(kanban, "interrupt") as interrupt:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("card_id", handler.json_body()["error"])
        interrupt.assert_not_called()

    def test_non_string_text_is_rejected_with_400(self):
        handler = _request("/api/kanban/interrupt", {"card_id": "c1", "text": 5})
        with mock.patch.object(kanban, "interrupt") as interrupt:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("text", handler.json_body()["error"])
        interrupt.assert_not_called()

    def test_unknown_card_is_reported_as_404(self):
        handler = _request("/api/kanban/interrupt", {"card_id": "c1"})
        with mock.patch.object(
            kanban, "interrupt", side_effect=KeyError("card not found")
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 404)
        self.assertIn("card not found", handler.json_body()["error"])

    def test_stop_with_nothing_live_is_a_409(self):
        handler = _request("/api/kanban/stop", {"card_id": "c1"})
        with mock.patch.object(
            kanban, "interrupt", side_effect=kanban.NoLiveRun("no live run for this card")
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.json_body(), {"error": "no live run for this card"})

    def test_invalid_card_id_from_service_is_a_400(self):
        handler = _request("/api/kanban/interrupt", {"card_id": "../x", "text": "hi"})
        with mock.patch.object(
            kanban, "interrupt", side_effect=ValueError("invalid card_id")
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.json_body()["error"], "invalid card_id")

    def test_board_failure_is_reported_as_500(self):
        handler = _request("/api/kanban/interrupt", {"card_id": "c1"})
        with mock.patch.object(
            kanban, "interrupt", side_effect=RuntimeError("planka offline")
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 500)
        self.assertEqual(handler.json_body()["error"], "planka offline")

    def test_non_dict_json_body_is_rejected_with_400(self):
        handler = _request("/api/kanban/interrupt", ["c1"])
        with mock.patch.object(kanban, "interrupt") as interrupt:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("JSON object", handler.json_body()["error"])
        interrupt.assert_not_called()


if __name__ == "__main__":
    unittest.main()
