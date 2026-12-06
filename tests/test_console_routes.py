"""HTTP-level tests for the console entry points.

The native Board is the app entry point: ``/`` and the legacy ``/ui`` alias both
redirect to ``/kanban``, which serves the Board console page. The old Overview
page is gone, so ``/overview`` must not resolve.
"""

from __future__ import annotations

import io
import os
import sys
import unittest
from email.message import Message
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor.web.server import Handler  # noqa: E402


class _Harness(Handler):
    """Drive handler methods directly with in-memory request/response streams."""

    def __init__(self, path: str, *, method: str = "GET", headers=None):
        self.command = method
        self.path = path
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = str(value)
        self.rfile = io.BytesIO()
        self.wfile = io.BytesIO()
        self.status: int | None = None
        self.response_headers: dict[str, str] = {}

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def raw_body(self) -> bytes:
        return self.wfile.getvalue()

    def body(self) -> str:
        return self.raw_body().decode("utf-8")


def _get(path: str) -> _Harness:
    handler = _Harness(path)
    handler.do_GET()
    return handler


class TestConsoleEntryPoints(unittest.TestCase):
    def test_root_redirects_to_kanban(self):
        handler = _get("/")
        self.assertEqual(handler.status, 302)
        self.assertEqual(handler.response_headers.get("Location"), "/kanban")

    def test_ui_alias_redirects_to_kanban(self):
        handler = _get("/ui")
        self.assertEqual(handler.status, 302)
        self.assertEqual(handler.response_headers.get("Location"), "/kanban")

    def test_kanban_serves_the_board_page(self):
        handler = _get("/kanban")
        self.assertEqual(handler.status, 200)
        self.assertIn('id="board-root"', handler.body())

    def test_overview_is_gone(self):
        handler = _get("/overview")
        self.assertEqual(handler.status, 404)

    def test_board_alias_still_redirects(self):
        handler = _get("/board")
        self.assertEqual(handler.status, 302)
        self.assertEqual(handler.response_headers.get("Location"), "/kanban")


if __name__ == "__main__":
    unittest.main()
