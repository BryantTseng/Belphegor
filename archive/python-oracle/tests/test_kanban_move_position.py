"""HTTP-level tests for position passthrough on ``POST /api/kanban/move``.

The native board sends the exact drop position when a card is dragged between
lists. The endpoint must forward a validated float and reject anything that is
not a finite, non-negative real number.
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


def _move_request(payload: dict, *, headers=None) -> _Harness:
    body = json.dumps(payload).encode("utf-8")
    base_headers = {
        "Host": "127.0.0.1:8787",
        "Content-Length": str(len(body)),
        "Content-Type": "application/json",
    }
    base_headers.update(headers or {})
    return _Harness("/api/kanban/move", body=body, headers=base_headers)


class TestKanbanMovePosition(unittest.TestCase):
    def setUp(self):
        kanban.invalidate()

    def tearDown(self):
        kanban.invalidate()

    def test_position_is_forwarded_as_float(self):
        handler = _move_request(
            {"card_id": "c1", "list_id": "l2", "position": 1234.5}
        )
        with mock.patch.object(kanban, "move_card", return_value=None) as move_card:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.json_body(), {"ok": True})
        move_card.assert_called_once_with("c1", "l2", 1234.5)
        self.assertIsInstance(move_card.call_args.args[2], float)

    def test_integer_position_is_normalised_to_float(self):
        handler = _move_request({"card_id": "c1", "list_id": "l2", "position": 65536})
        with mock.patch.object(kanban, "move_card", return_value=None) as move_card:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        move_card.assert_called_once_with("c1", "l2", 65536.0)
        self.assertIsInstance(move_card.call_args.args[2], float)

    def test_missing_position_uses_legacy_two_argument_call(self):
        handler = _move_request({"card_id": "c1", "list_id": "l2"})
        with mock.patch.object(kanban, "move_card", return_value=None) as move_card:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        move_card.assert_called_once_with("c1", "l2")

    def test_null_position_uses_legacy_two_argument_call(self):
        handler = _move_request(
            {"card_id": "c1", "list_id": "l2", "position": None}
        )
        with mock.patch.object(kanban, "move_card", return_value=None) as move_card:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        move_card.assert_called_once_with("c1", "l2")

    def test_invalid_positions_are_rejected_with_400(self):
        invalid = {
            "string": "abc",
            "bool": True,
            "negative": -1,
            "nan": float("nan"),
            "infinity": float("infinity"),
            # Beyond IEEE-754 range: JSON keeps the int exact, float() overflows.
            "overflow": 10**400,
        }
        for name, value in invalid.items():
            with self.subTest(name=name):
                handler = _move_request(
                    {"card_id": "c1", "list_id": "l2", "position": value}
                )
                with mock.patch.object(
                    kanban, "move_card", return_value=None
                ) as move_card:
                    handler.do_POST()

                self.assertEqual(handler.status, 400)
                self.assertIn("position", handler.json_body()["error"])
                move_card.assert_not_called()

    def test_cross_origin_move_is_rejected(self):
        handler = _move_request(
            {"card_id": "c1", "list_id": "l2", "position": 10.0},
            headers={"Origin": "http://evil.example"},
        )
        with mock.patch.object(kanban, "move_card", return_value=None) as move_card:
            handler.do_POST()

        self.assertEqual(handler.status, 403)
        self.assertIn("cross-origin", handler.json_body()["error"])
        move_card.assert_not_called()


if __name__ == "__main__":
    unittest.main()
