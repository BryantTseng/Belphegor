"""HTTP-level tests for ``POST /api/kanban/audit``.

The card-detail Audit button posts ``{card_id}`` here; the bridge attaches the
``audit-request`` label and enqueues the auditor without moving the card.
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


def _audit_request(payload, *, headers=None) -> _Harness:
    body = json.dumps(payload).encode("utf-8")
    base_headers = {
        "Host": "127.0.0.1:8787",
        "Content-Length": str(len(body)),
        "Content-Type": "application/json",
    }
    base_headers.update(headers or {})
    return _Harness("/api/kanban/audit", body=body, headers=base_headers)


class TestKanbanAuditEndpoint(unittest.TestCase):
    def test_request_audit_is_forwarded_and_returns_queued(self):
        handler = _audit_request({"card_id": "c1"})
        with mock.patch.object(
            kanban,
            "request_audit",
            return_value={"card_id": "c1", "queued": True},
        ) as request_audit:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(
            handler.json_body(), {"ok": True, "card_id": "c1", "queued": True}
        )
        request_audit.assert_called_once_with("c1")

    def test_missing_card_id_is_rejected_with_400(self):
        handler = _audit_request({})
        with mock.patch.object(kanban, "request_audit") as request_audit:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("card_id", handler.json_body()["error"])
        request_audit.assert_not_called()

    def test_cross_origin_audit_is_rejected(self):
        handler = _audit_request(
            {"card_id": "c1"}, headers={"Origin": "http://evil.example"}
        )
        with mock.patch.object(kanban, "request_audit") as request_audit:
            handler.do_POST()

        self.assertEqual(handler.status, 403)
        self.assertIn("cross-origin", handler.json_body()["error"])
        request_audit.assert_not_called()

    def test_invalid_card_id_from_provider_is_a_400(self):
        handler = _audit_request({"card_id": "../x"})
        with mock.patch.object(
            kanban, "request_audit", side_effect=ValueError("invalid card_id")
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.json_body()["error"], "invalid card_id")

    def test_board_failure_is_reported_as_500(self):
        handler = _audit_request({"card_id": "c1"})
        with mock.patch.object(
            kanban, "request_audit", side_effect=RuntimeError("planka offline")
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 500)
        self.assertEqual(handler.json_body()["error"], "planka offline")


if __name__ == "__main__":
    unittest.main()
