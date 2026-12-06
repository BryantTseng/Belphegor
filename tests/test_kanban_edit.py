"""HTTP-level tests for ``POST /api/kanban/edit``.

The native board edits a card's title and/or description through this route.
The handler owns request validation and cross-origin protection; the
``kb_agent.kanban.edit_card`` service owns board interaction and field-length
validation. The service is mocked here so these tests exercise the route only.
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

from kb_agent import kanban, runtime  # noqa: E402
from kb_agent.web.server import Handler  # noqa: E402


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


def _edit_request(payload: dict | bytes, *, headers=None) -> _Harness:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    base_headers = {
        "Host": "127.0.0.1:8787",
        "Content-Length": str(len(body)),
        "Content-Type": "application/json",
    }
    base_headers.update(headers or {})
    return _Harness("/api/kanban/edit", body=body, headers=base_headers)


_EDIT_RESULT = {
    "card": {"id": "c1", "title": "New title", "description": "New body"},
    "runs": [{"run_id": "r1"}],
    "workspace": {"path": "/tmp/ws"},
}


class TestKanbanEdit(unittest.TestCase):
    def setUp(self):
        kanban.invalidate()

    def tearDown(self):
        kanban.invalidate()

    def test_success_returns_card_envelope_and_forwards_fields(self):
        handler = _edit_request({"card_id": "c1", "title": "New title", "description": "New body"})
        with mock.patch.object(
            kanban, "edit_card", return_value=dict(_EDIT_RESULT), create=True
        ) as edit_card:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.json_body(), {"ok": True, **_EDIT_RESULT})
        edit_card.assert_called_once_with("c1", title="New title", description="New body")

    def test_only_provided_fields_are_forwarded(self):
        handler = _edit_request({"card_id": "c1", "description": "Body only"})
        with mock.patch.object(
            kanban, "edit_card", return_value=dict(_EDIT_RESULT), create=True
        ) as edit_card:
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        edit_card.assert_called_once_with("c1", description="Body only")

    def test_missing_card_id_is_rejected(self):
        handler = _edit_request({"title": "New title"})
        with mock.patch.object(kanban, "edit_card", create=True) as edit_card:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("card_id", handler.json_body()["error"])
        edit_card.assert_not_called()

    def test_non_string_title_is_rejected(self):
        for value in (True, 42, {"nested": "x"}, None):
            with self.subTest(value=value):
                handler = _edit_request({"card_id": "c1", "title": value})
                with mock.patch.object(kanban, "edit_card", create=True) as edit_card:
                    handler.do_POST()

                self.assertEqual(handler.status, 400)
                self.assertIn("title", handler.json_body()["error"])
                edit_card.assert_not_called()

    def test_non_string_description_is_rejected(self):
        for value in (False, 0, ["list"], None):
            with self.subTest(value=value):
                handler = _edit_request({"card_id": "c1", "description": value})
                with mock.patch.object(kanban, "edit_card", create=True) as edit_card:
                    handler.do_POST()

                self.assertEqual(handler.status, 400)
                self.assertIn("description", handler.json_body()["error"])
                edit_card.assert_not_called()

    def test_neither_field_is_rejected(self):
        handler = _edit_request({"card_id": "c1"})
        with mock.patch.object(kanban, "edit_card", create=True) as edit_card:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("title or description", handler.json_body()["error"])
        edit_card.assert_not_called()

    def test_oversized_description_surfaces_service_validation_as_400(self):
        # The route forwards the field verbatim; length limits live in the
        # service, whose ValueError must map to a 400 response.
        long_description = "x" * 100_000
        handler = _edit_request({"card_id": "c1", "description": long_description})
        error = ValueError("description exceeds maximum length (20000 characters)")
        with mock.patch.object(
            kanban, "edit_card", side_effect=error, create=True
        ) as edit_card:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("description exceeds", handler.json_body()["error"])
        edit_card.assert_called_once_with("c1", description=long_description)

    def test_cross_origin_edit_is_rejected(self):
        handler = _edit_request(
            {"card_id": "c1", "title": "New title"},
            headers={"Origin": "http://evil.example"},
        )
        with mock.patch.object(kanban, "edit_card", create=True) as edit_card:
            handler.do_POST()

        self.assertEqual(handler.status, 403)
        self.assertIn("cross-origin", handler.json_body()["error"])
        edit_card.assert_not_called()

    def test_invalid_json_is_rejected(self):
        handler = _edit_request(b"{not valid json")
        with mock.patch.object(kanban, "edit_card", create=True) as edit_card:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("Invalid JSON", handler.json_body()["error"])
        edit_card.assert_not_called()

    def test_provider_without_edit_card_returns_400(self):
        class _NoEditBoard:
            """Board provider that does not implement ``edit_card``."""

        def _edit_via_service(card_id, *, title=None, description=None):
            # Mirrors the service contract: capability check via ``_require``.
            kanban._require("edit_card")

        handler = _edit_request({"card_id": "c1", "title": "New title"})
        with mock.patch.object(runtime, "BOARD", _NoEditBoard()), mock.patch.object(
            kanban, "edit_card", side_effect=_edit_via_service, create=True
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("does not support edit_card", handler.json_body()["error"])


if __name__ == "__main__":
    unittest.main()
