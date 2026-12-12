"""HTTP-level tests for native /kanban attachment uploads and inline serving."""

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

from belphegor import jobs, kanban, runtime  # noqa: E402
from belphegor.web.server import Handler  # noqa: E402
from providers import BoardProvider, WebhookEvent  # noqa: E402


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

    def header(self, name: str) -> str:
        for key, value in self.response_headers.items():
            if key.lower() == name.lower():
                return value
        return ""


class _UploadBoard:
    def __init__(self):
        self.calls: list[tuple[str, str, bool, bytes]] = []

    def upload_attachment(self, task_id, file_path, name=None, *, as_user=False):
        raw = file_path.read_bytes()
        self.calls.append((task_id, name, as_user, raw))
        return types.SimpleNamespace(
            id="att1",
            name=name or file_path.name,
            is_image=True,
            size_bytes=len(raw),
        )


class _AttachmentBoard:
    def __init__(self, payload=(b"PNGDATA", "image/png", "pic.png")):
        self.payload = payload
        self.calls: list[tuple[str, int | None]] = []

    def attachment_bytes(self, attachment_id, max_bytes=None):
        self.calls.append((attachment_id, max_bytes))
        return self.payload


class _PositionalAttachmentBoard:
    """Provider whose ``attachment_bytes`` only accepts a positional cap."""

    def __init__(self):
        self.args: tuple = ()

    def attachment_bytes(self, attachment_id, *args):
        self.args = (attachment_id, *args)
        return b"PNGDATA", "image/png", "pic.png"


class _BaseAttachmentBoard:
    """Board that only inherits the interface's non-abstract stub."""

    attachment_bytes = BoardProvider.attachment_bytes


class _WebhookBoard:
    """Minimal board provider stub for webhook + snapshot-cache tests."""

    def __init__(self, event):
        self.event = event
        self.snapshot_calls: list[str] = []

    def parse_webhook(self, headers, body):
        return self.event

    def is_from_bot(self, comment, doer_username=None):
        return False

    def board_snapshot(self, board_id):
        self.snapshot_calls.append(str(board_id))
        return {"id": str(board_id), "cards": []}


class TestWebhookInvalidatesKanbanCache(unittest.TestCase):
    def setUp(self):
        kanban.invalidate()

    def tearDown(self):
        kanban.invalidate()

    def test_human_card_update_webhook_refreshes_board_cache(self):
        board = _WebhookBoard(
            WebhookEvent(
                event_type="task.updated", task_id="c1", doer_username="bryant"
            )
        )
        handler = _Harness(
            "/webhook",
            body=b"{}",
            headers={"Host": "127.0.0.1:8787", "Content-Length": "2"},
        )
        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(jobs, "enqueue") as enqueue,
        ):
            # Prime the native-board cache for one board.
            kanban.board("b1")
            self.assertEqual(board.snapshot_calls, ["b1"])

            handler.do_POST()

            self.assertEqual(handler.status, 200)
            # A second read must bypass the cache and re-fetch the snapshot.
            kanban.board("b1")

        self.assertEqual(board.snapshot_calls, ["b1", "b1"])
        enqueue.assert_called_once_with("c1")


class TestKanbanUploadRoute(unittest.TestCase):
    def setUp(self):
        self.board = _UploadBoard()
        self.patch = mock.patch.object(runtime, "BOARD", self.board)
        self.patch.start()
        kanban.invalidate()

    def tearDown(self):
        self.patch.stop()
        kanban.invalidate()

    def test_cross_origin_upload_is_rejected(self):
        handler = _Harness(
            "/api/kanban/attachments?card_id=c1&name=pic.png",
            body=b"pngdata",
            headers={
                "Host": "127.0.0.1:8787",
                "Origin": "http://evil.example",
                "Content-Length": "7",
                "Content-Type": "image/png",
            },
        )
        handler.do_POST()

        self.assertEqual(handler.status, 403)
        self.assertIn("cross-origin", handler.json_body()["error"])
        self.assertEqual(self.board.calls, [])

    def test_over_cap_upload_returns_413_without_reading(self):
        handler = _Harness(
            "/api/kanban/attachments?card_id=c1&name=pic.png",
            body=b"12345",
            headers={
                "Host": "127.0.0.1:8787",
                "Content-Length": "5",
                "Content-Type": "image/png",
            },
        )
        with mock.patch.object(runtime, "MAX_ATTACHMENT_BYTES", 4):
            handler.do_POST()

        self.assertEqual(handler.status, 413)
        self.assertIn("maximum allowed size", handler.json_body()["error"])
        self.assertEqual(self.board.calls, [])

    def test_empty_body_is_rejected(self):
        handler = _Harness(
            "/api/kanban/attachments?card_id=c1&name=pic.png",
            body=b"",
            headers={"Host": "127.0.0.1:8787", "Content-Length": "0"},
        )
        handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertEqual(self.board.calls, [])

    def test_success_returns_frontend_attachment_shape(self):
        handler = _Harness(
            "/api/kanban/attachments?card_id=c1&name=pic.png",
            body=b"\x89PNGDATA",
            headers={
                "Host": "127.0.0.1:8787",
                "Content-Length": "8",
                "Content-Type": "image/png",
            },
        )
        handler.do_POST()

        self.assertEqual(handler.status, 200)
        body = handler.json_body()
        self.assertTrue(body["ok"])
        self.assertEqual(
            body["attachment"],
            {
                "id": "att1",
                "name": "pic.png",
                "is_image": True,
                "size_bytes": 8,
                "url": "/api/kanban/attachment?id=att1",
            },
        )
        self.assertEqual(
            self.board.calls,
            [("c1", "pic.png", True, b"\x89PNGDATA")],
        )


class _CreateBoard:
    def __init__(self):
        self.labels: list[tuple[str, str, str]] = []

    def create_card(self, board_id, list_id, title, description=""):
        # The built-in board create response always reports an empty label list.
        return {"id": "c9", "title": title, "labels": []}

    def add_label(self, task_id, title, color):
        self.labels.append((task_id, title, color))


class TestKanbanCreateRoute(unittest.TestCase):
    def setUp(self):
        self.board = _CreateBoard()
        self.patch = mock.patch.object(runtime, "BOARD", self.board)
        self.patch.start()
        self.enqueue_patch = mock.patch.object(jobs, "enqueue")
        self.enqueue = self.enqueue_patch.start()
        kanban.invalidate()

    def tearDown(self):
        self.enqueue_patch.stop()
        self.patch.stop()
        kanban.invalidate()

    def test_create_returns_card_envelope(self):
        body = json.dumps(
            {"board_id": "b1", "list_id": "l1", "title": "New"}
        ).encode("utf-8")
        handler = _Harness(
            "/api/kanban/cards",
            body=body,
            headers={
                "Host": "127.0.0.1:8787",
                "Content-Length": str(len(body)),
                "Content-Type": "application/json",
            },
        )
        handler.do_POST()

        self.assertEqual(handler.status, 200)
        payload = handler.json_body()
        self.assertIs(payload["ok"], True)
        self.assertEqual(payload["card"]["id"], "c9")
        self.assertEqual(payload["card"]["title"], "New")
        self.assertNotIn("id", payload)
        self.assertEqual(self.board.labels, [])

    def test_create_forwards_labels_and_response(self):
        body = json.dumps(
            {
                "board_id": "b1",
                "list_id": "l1",
                "title": "New",
                "labels": [{"title": "bug", "color": "red"}, "docs"],
            }
        ).encode("utf-8")
        handler = _Harness(
            "/api/kanban/cards",
            body=body,
            headers={
                "Host": "127.0.0.1:8787",
                "Content-Length": str(len(body)),
                "Content-Type": "application/json",
            },
        )
        handler.do_POST()

        self.assertEqual(handler.status, 200)
        payload = handler.json_body()
        self.assertIs(payload["ok"], True)
        self.assertEqual(payload["card"]["id"], "c9")
        self.assertEqual(
            self.board.labels,
            [("c9", "bug", "red"), ("c9", "docs", "4f7cff")],
        )

    def test_create_rejects_non_list_labels(self):
        body = json.dumps(
            {"board_id": "b1", "list_id": "l1", "title": "New", "labels": "bug"}
        ).encode("utf-8")
        handler = _Harness(
            "/api/kanban/cards",
            body=body,
            headers={
                "Host": "127.0.0.1:8787",
                "Content-Length": str(len(body)),
                "Content-Type": "application/json",
            },
        )
        handler.do_POST()

        self.assertEqual(handler.status, 400)
        self.assertIn("labels", handler.json_body()["error"])
        self.assertEqual(self.board.labels, [])


class TestJsonCacheControl(unittest.TestCase):
    def test_send_json_is_non_cacheable(self):
        handler = _Harness("/api/kanban/boards", method="GET")
        handler._send_json(200, {"ok": True})

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.header("Cache-Control"), "no-store")
        self.assertEqual(handler.json_body(), {"ok": True})

    def test_live_boards_route_is_non_cacheable(self):
        class _ListBoard:
            def list_boards(self):
                return [{"id": "b1", "name": "KB"}]

        handler = _Harness("/api/kanban/boards", method="GET")
        with mock.patch.object(runtime, "BOARD", _ListBoard()):
            handler.do_GET()

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.header("Cache-Control"), "no-store")


class TestAttachmentDisposition(unittest.TestCase):
    def _send(
        self,
        content_type: str,
        *,
        inline: bool,
        name: str = "file.bin",
        sandbox: bool = False,
    ):
        handler = _Harness("/", method="GET")
        handler._send_attachment(
            b"payload", content_type, name, inline=inline, sandbox=sandbox
        )
        return handler

    def test_raster_images_are_inline_only_when_requested(self):
        for content_type in ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"):
            with self.subTest(content_type=content_type):
                self.assertTrue(self._send(content_type, inline=True).header("Content-Disposition").startswith("inline;"))
                self.assertTrue(self._send(content_type, inline=False).header("Content-Disposition").startswith("attachment;"))

    def test_natively_renderable_types_are_inline_when_requested(self):
        for content_type in ("application/pdf", "text/plain"):
            with self.subTest(content_type=content_type):
                handler = self._send(content_type, inline=True)
                self.assertEqual(handler.header("Content-Disposition")[:7], "inline;")
                self.assertEqual(handler.header("Content-Type"), content_type)
                self.assertEqual(handler.header("X-Content-Type-Options"), "nosniff")
                self.assertEqual(handler.header("Content-Security-Policy"), "")

    def test_active_content_inline_keeps_mime_under_sandbox_csp(self):
        for content_type in ("text/html", "application/xhtml+xml", "image/svg+xml"):
            with self.subTest(content_type=content_type):
                handler = self._send(content_type, inline=True, sandbox=True)
                self.assertEqual(handler.header("Content-Disposition")[:7], "inline;")
                self.assertEqual(handler.header("Content-Type"), content_type)
                self.assertEqual(
                    handler.header("Content-Security-Policy"),
                    "sandbox allow-scripts allow-popups",
                )
                self.assertEqual(handler.header("X-Content-Type-Options"), "nosniff")

    def test_download_path_downgrades_active_content(self):
        for content_type in ("text/html", "application/xhtml+xml", "image/svg+xml"):
            with self.subTest(content_type=content_type):
                handler = self._send(content_type, inline=False)
                self.assertEqual(
                    handler.header("Content-Disposition")[:11], "attachment;"
                )
                self.assertEqual(
                    handler.header("Content-Type"), "application/octet-stream"
                )
                self.assertEqual(handler.header("Content-Security-Policy"), "")
                self.assertEqual(handler.header("X-Content-Type-Options"), "nosniff")

    def test_legacy_inline_without_sandbox_stays_a_download(self):
        # Callers that ask for inline without opting into the sandbox must never
        # get executable markup served from the bridge origin.
        handler = self._send("text/html", inline=True)
        self.assertEqual(handler.header("Content-Disposition")[:11], "attachment;")
        self.assertEqual(handler.header("Content-Type"), "application/octet-stream")

    def test_non_ascii_filename_uses_rfc5987_encoding(self):
        name = "Option A — compact dark 1440×950.png"
        handler = self._send("image/png", inline=True, name=name)
        header = handler.header("Content-Disposition")

        self.assertEqual(handler.status, 200)
        self.assertTrue(header.startswith("inline;"))
        self.assertIn("filename*=UTF-8''", header)
        self.assertIn("%E2%80%94", header)  # em dash
        self.assertIn("%C3%97", header)  # multiplication sign
        self.assertNotIn("—", header)
        self.assertNotIn("×", header)

        fallback = header.split('filename="', 1)[1].split('"', 1)[0]
        self.assertTrue(fallback.isascii())
        # The fallback folds non-ASCII away instead of substituting "?", so it
        # stays readable and keeps the extension.
        self.assertIn("Option A", fallback)
        self.assertTrue(fallback.endswith(".png"), fallback)

        # http.server latin-1 encodes header values; this must never raise.
        header.encode("latin-1")

    def test_ascii_filename_keeps_plain_fallback(self):
        handler = self._send("image/png", inline=True, name='say "hi" \\ there.png')
        header = handler.header("Content-Disposition")

        self.assertIn('filename="say \\"hi\\" \\\\ there.png"', header)
        self.assertIn("filename*=UTF-8''say%20%22hi%22%20%5C%20there.png", header)
        header.encode("latin-1")


class TestAttachmentGetRoute(unittest.TestCase):
    def _get(self, board, query: str = "id=att1"):
        handler = _Harness(f"/api/kanban/attachment?{query}", method="GET")
        with mock.patch.object(runtime, "BOARD", board):
            handler.do_GET()
        return handler

    def test_inline_flag_and_configured_cap_reach_provider(self):
        board = _AttachmentBoard()
        handler = self._get(board, "id=att1&inline=1")

        self.assertEqual(handler.status, 200)
        self.assertTrue(handler.header("Content-Disposition").startswith("inline;"))
        self.assertEqual(board.calls, [("att1", runtime.MAX_ATTACHMENT_BYTES)])

    def test_default_serves_native_types_inline(self):
        for payload in (
            (b"PNGDATA", "image/png", "pic.png"),
            (b"%PDF-1.7", "application/pdf", "doc.pdf"),
            (b"hello", "text/plain", "notes.txt"),
            (b"hello", "text/plain; charset=utf-8", "notes.txt"),
        ):
            with self.subTest(content_type=payload[1]):
                handler = self._get(_AttachmentBoard(payload))
                self.assertEqual(handler.status, 200)
                self.assertTrue(
                    handler.header("Content-Disposition").startswith("inline;")
                )
                self.assertIn(payload[1], handler.header("Content-Type"))
                self.assertEqual(handler.header("X-Content-Type-Options"), "nosniff")
                self.assertEqual(handler.header("Content-Security-Policy"), "")
                self.assertEqual(handler.wfile.getvalue(), payload[0])

    def test_default_serves_html_inline_with_sandbox_csp(self):
        for content_type in ("text/html", "application/xhtml+xml", "image/svg+xml"):
            with self.subTest(content_type=content_type):
                board = _AttachmentBoard((b"<h1>demo</h1>", content_type, "demo.html"))
                handler = self._get(board)

                self.assertEqual(handler.status, 200)
                self.assertTrue(
                    handler.header("Content-Disposition").startswith("inline;")
                )
                self.assertEqual(handler.header("Content-Type"), content_type)
                self.assertEqual(
                    handler.header("Content-Security-Policy"),
                    "sandbox allow-scripts allow-popups",
                )
                self.assertEqual(handler.header("X-Content-Type-Options"), "nosniff")

    def test_default_serves_binary_preview_page(self):
        board = _AttachmentBoard(
            (b"\x00\x01\x02", "application/octet-stream", "archive.bin")
        )
        handler = self._get(board)

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.header("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(handler.header("Cache-Control"), "no-store")
        self.assertEqual(handler.header("X-Content-Type-Options"), "nosniff")
        self.assertNotIn("Content-Disposition", handler.response_headers)
        body = handler.wfile.getvalue().decode("utf-8")
        self.assertIn("archive.bin", body)
        self.assertIn("application/octet-stream", body)
        self.assertIn("download=1", body)
        self.assertIn("No inline preview", body)

    def test_default_serves_text_preview_page(self):
        board = _AttachmentBoard((b'{"a": 1}', "application/json", "data.json"))
        handler = self._get(board)

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.header("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(handler.header("Cache-Control"), "no-store")
        body = handler.wfile.getvalue().decode("utf-8")
        self.assertIn("data.json", body)
        self.assertIn('<pre>{&quot;a&quot;: 1}</pre>', body)
        self.assertIn("download=1", body)

    def test_download_param_forces_attachment(self):
        for payload in (
            (b"%PDF-1.7", "application/pdf", "doc.pdf"),
            (b"<h1>demo</h1>", "text/html", "demo.html"),
            (b"\x00\x01", "application/octet-stream", "archive.bin"),
        ):
            with self.subTest(content_type=payload[1]):
                handler = self._get(_AttachmentBoard(payload), "id=att1&download=1")

                self.assertEqual(handler.status, 200)
                self.assertTrue(
                    handler.header("Content-Disposition").startswith("attachment;")
                )
                self.assertEqual(handler.wfile.getvalue(), payload[0])

        html = self._get(
            _AttachmentBoard((b"<h1>demo</h1>", "text/html", "demo.html")),
            "id=att1&download=1",
        )
        self.assertEqual(html.header("Content-Type"), "application/octet-stream")
        self.assertEqual(html.header("Content-Security-Policy"), "")

    def test_inline_param_no_longer_forces_a_download(self):
        board = _AttachmentBoard((b"%PDF-1.7", "application/pdf", "doc.pdf"))
        handler = self._get(board, "id=att1&inline=1")

        self.assertEqual(handler.status, 200)
        self.assertTrue(handler.header("Content-Disposition").startswith("inline;"))
        self.assertEqual(handler.header("Content-Type"), "application/pdf")

    def test_missing_id_is_rejected(self):
        handler = self._get(_AttachmentBoard(), "id=")
        self.assertEqual(handler.status, 400)

    def test_missing_attachment_returns_404(self):
        class _EmptyBoard:
            def attachment_bytes(self, attachment_id, max_bytes=None):
                return None

        handler = self._get(_EmptyBoard())
        self.assertEqual(handler.status, 404)

    def test_positional_cap_fallback_when_keyword_is_unsupported(self):
        board = _PositionalAttachmentBoard()
        handler = self._get(board)

        self.assertEqual(handler.status, 200)
        self.assertEqual(board.args, ("att1", runtime.MAX_ATTACHMENT_BYTES))

    def test_base_provider_stub_reports_unsupported(self):
        handler = _Harness("/api/kanban/attachment?id=att1", method="GET")
        with mock.patch.object(runtime, "BOARD", _BaseAttachmentBoard()):
            handler.do_GET()

        self.assertEqual(handler.status, 501)
        self.assertIn("not supported", handler.json_body()["error"])


if __name__ == "__main__":
    unittest.main()
