"""HTTP-level tests for ``POST /api/kanban/pr-sync``."""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from providers import Task  # noqa: E402

from belphegor import pr_links, runtime, workspace  # noqa: E402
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

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def json_body(self) -> dict:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _request(payload) -> _Harness:
    body = json.dumps(payload).encode("utf-8")
    return _Harness(
        "/api/kanban/pr-sync",
        body=body,
        headers={
            "Host": "127.0.0.1:8787",
            "Content-Length": str(len(body)),
            "Content-Type": "application/json",
        },
    )


class TestKanbanPrSyncRoute(unittest.TestCase):
    def test_rejects_path_like_card_ids_before_touching_the_sidecar(self):
        handler = _request({"card_id": "../../etc/passwd"})

        with mock.patch.object(pr_links, "sync_pr_links") as sync:
            handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("card_id", handler.json_body()["error"])
        sync.assert_not_called()

    def test_unknown_card_returns_404_instead_of_500(self):
        board = SimpleNamespace(
            get_task=mock.Mock(side_effect=RuntimeError("card not found"))
        )
        handler = _request({"card_id": "does-not-exist"})

        with mock.patch.object(runtime, "BOARD", board, create=True):
            handler.do_POST()

        self.assertEqual(handler.status, 404)
        self.assertEqual(handler.json_body()["error"], "card not found")

    def test_success_returns_normalized_links_and_sync_metadata(self):
        board = SimpleNamespace(get_task=lambda card_id: Task(id=card_id, title="Card"))
        links = [
            {
                "url": "https://github.com/acme/widget/pull/42",
                "repo": "acme/widget",
                "branch": "kanban/x",
                "state": "open",
                "source": "gh",
            }
        ]
        state = {
            "links": links,
            "last_checked_at": "2026-01-01T00:00:00+00:00",
            "last_error": None,
        }
        handler = _request({"card_id": "c1"})

        with mock.patch.object(runtime, "BOARD", board, create=True), mock.patch.object(
            workspace, "preview_workspace", return_value=(Path("/tmp/ws"), None, None)
        ), mock.patch.object(
            pr_links, "sync_pr_links", return_value=links
        ) as sync, mock.patch.object(
            pr_links, "load_pr_link_state", return_value=state
        ):
            handler.do_POST()

        self.assertEqual(handler.status, 200)
        payload = handler.json_body()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["links"], links)
        self.assertEqual(payload["pr_sync"]["last_checked_at"], "2026-01-01T00:00:00+00:00")
        sync.assert_called_once()
        self.assertTrue(sync.call_args.kwargs["force"])


if __name__ == "__main__":
    unittest.main()
