"""Regression tests for quiet client disconnects and header-safe attachments.

Covers three independent fixes:

* ``DisconnectQuietHTTPServer.handle_error`` swallows socket-teardown errors
  (while still surfacing real faults).
* ``_content_disposition`` keeps non-latin-1 filenames and header injection
  attempts out of the wire headers.
* ``_stream_transcript`` and the auth proxy stay quiet when the client goes
  away mid-response.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor import activity, kanban, runtime  # noqa: E402
from belphegor.web import proxy as web_server_proxy  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402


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


class _CaptureHarness(web_server.Handler):
    """Drive handler helpers with in-memory request/response streams."""

    def __init__(self, path: str = "/"):
        self.command = "GET"
        self.path = path
        self.headers = {}
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.status: int | None = None
        self.headers_out: list[tuple[str, str]] = []
        self.protocol_version = "HTTP/1.0"

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.headers_out.append((key, str(value)))

    def end_headers(self):
        pass

    def header(self, name: str) -> str:
        for key, value in self.headers_out:
            if key.lower() == name.lower():
                return value
        return ""

    def body(self) -> bytes:
        return self.wfile.getvalue()


class _EndHeadersBrokenHarness(_CaptureHarness):
    """Harness whose response-headers flush raises like a dead socket."""

    def end_headers(self):
        raise BrokenPipeError("client went away while flushing headers")


class _SseStore:
    """Minimal live transcript store double for the SSE endpoint."""

    def __init__(self, events=()):
        import queue

        self.queue = queue.Queue()
        for event in events:
            self.queue.put(event)
        self.subscribed: list[str] = []
        self.unsubscribed: list[tuple[str, object]] = []

    def subscribe(self, session_id):
        self.subscribed.append(session_id)
        return self.queue

    def unsubscribe(self, session_id, q):
        self.unsubscribed.append((session_id, q))


class TestHandleErrorQuietDisconnect(unittest.TestCase):
    def _server(self):
        srv = web_server.DisconnectQuietHTTPServer(
            ("127.0.0.1", 0), web_server.Handler
        )
        self.addCleanup(srv.server_close)
        return srv

    def _handle(self, exc: BaseException) -> str:
        """Run ``handle_error`` for ``exc`` and return whatever hit stderr."""
        srv = self._server()
        stderr = io.StringIO()
        try:
            raise exc
        except type(exc):
            with contextlib.redirect_stderr(stderr):
                srv.handle_error(None, ("1.2.3.4", 5000))
        return stderr.getvalue()

    def test_disconnect_is_quiet_in_handle_error(self):
        for exc in (
            BrokenPipeError("client went away"),
            ConnectionResetError("client reset the connection"),
            ConnectionAbortedError("client aborted"),
        ):
            with self.subTest(exc=type(exc).__name__):
                output = self._handle(exc)
                self.assertEqual(output, "")
                self.assertNotIn("Exception occurred", output)
                self.assertNotIn("-" * 40, output)

        output = self._handle(ValueError("real handler bug"))
        self.assertIn("Exception occurred during processing of request", output)
        self.assertIn("ValueError", output)
        self.assertIn("-" * 40, output)

    def test_timeout_is_not_filtered(self):
        # No socket timeout is set for Handler, so a TimeoutError can only be a
        # genuine stall (the auth proxy's upstream read) and must stay visible.
        output = self._handle(TimeoutError("upstream stall"))
        self.assertIn("Exception occurred during processing of request", output)
        self.assertIn("TimeoutError", output)
        self.assertIn("-" * 40, output)


class TestAttachmentContentDisposition(unittest.TestCase):
    def _send(self, filename: str, inline: bool = True):
        harness = _CaptureHarness()
        harness._send_attachment(b"x", "image/png", filename, inline=inline)
        return harness

    def test_attachment_filename_is_header_safe(self):
        harness = self._send("Option B — light reference 390×844")
        self.assertEqual(harness.status, 200)
        self.assertEqual(harness.body(), b"x")
        for key, value in harness.headers_out:
            key.encode("latin-1")
            value.encode("latin-1")

        disposition = harness.header("Content-Disposition")
        self.assertTrue(disposition.startswith("inline;"), disposition)
        self.assertIn("filename*=UTF-8''", disposition)
        self.assertIn("%E2%80%94", disposition)

        match = re.search(r'filename="((?:[^"\\]|\\.)*)"', disposition)
        self.assertIsNotNone(match, disposition)
        fallback = match.group(1)
        self.assertTrue(fallback.isascii(), fallback)

    def test_attachment_filename_cannot_inject_headers(self):
        harness = self._send('a"b\r\nX-Inject: 1.png')
        self.assertEqual(harness.status, 200)
        for key, value in harness.headers_out:
            key.encode("latin-1")
            value.encode("latin-1")
        disposition = harness.header("Content-Disposition")
        self.assertNotIn("\r", disposition)
        self.assertNotIn("\n", disposition)
        for key, _value in harness.headers_out:
            self.assertNotEqual(key.lower(), "x-inject")
            self.assertNotIn("\r", key)
            self.assertNotIn("\n", key)

    def test_attachment_extension_survives_erased_stem(self):
        # "—.png" folds to a bare ".png" dot-file; fall back to a real name but
        # keep the extension.
        harness = self._send("—.png")
        self.assertEqual(harness.status, 200)
        disposition = harness.header("Content-Disposition")
        self.assertIn('filename="attachment.png"', disposition)
        self.assertIn("filename*=UTF-8''", disposition)
        self.assertIn("%E2%80%94", disposition)


class TestSseHeaderFlushDisconnect(unittest.TestCase):
    def test_sse_header_flush_disconnect_is_quiet(self):
        harness = _EndHeadersBrokenHarness(
            "/api/kanban/transcript/stream?card_id=c1&node_id=ses_1"
        )
        harness.close_connection = False
        with mock.patch.object(activity, "STORE", _SseStore()), mock.patch.object(
            activity, "read_transcript", return_value=_snapshot()
        ), mock.patch.object(
            kanban, "card", return_value={"session_id": "ses_1"}
        ), mock.patch.object(
            runtime, "AGENT", types.SimpleNamespace(name="opencode")
        ):
            harness._stream_transcript()  # must not raise
        self.assertTrue(harness.close_connection)
        # The headers never flushed, so no body should be streamed afterwards.
        self.assertEqual(harness.body(), b"")


class _ChunkResponse:
    status = 200

    def __init__(self, chunks):
        self._chunks = list(chunks)

    def getheaders(self):
        return [("Content-Type", "text/plain"), ("Content-Length", "5")]

    def read1(self, _size):
        return self._chunks.pop(0) if self._chunks else b""


class _StubHTTPSConnection:
    instances: list["_StubHTTPSConnection"] = []

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.closed = False
        _StubHTTPSConnection.instances.append(self)

    def request(self, *_args, **_kwargs):
        pass

    def getresponse(self):
        return _ChunkResponse([b"hello"])

    def close(self):
        self.closed = True


class _FaultyReadResponse:
    """Upstream response whose body read fails with a non-disconnect error."""

    status = 200

    def getheaders(self):
        return [("Content-Type", "text/plain")]

    def read1(self, _size):
        raise OSError("upstream read fault")


class _FaultyReadConnection(_StubHTTPSConnection):
    def getresponse(self):
        return _FaultyReadResponse()


class _BrokenWFile:
    def write(self, _data):
        raise BrokenPipeError("client went away")

    def flush(self):
        pass


def _proxy_harness(wfile) -> web_server_proxy.ProxyHandler:
    harness = object.__new__(web_server_proxy.ProxyHandler)
    harness.command = "POST"
    harness.path = "/v1/messages"
    harness.headers = {
        "Authorization": "Bearer test-token",
        "Content-Length": "0",
    }
    harness.rfile = io.BytesIO(b"")
    harness.wfile = wfile
    harness.status = None
    harness.response_headers = []
    # BaseHTTPRequestHandler.__init__ normally sets this; the harness bypasses it.
    harness.close_connection = False

    def send_response(code, message=None):
        harness.status = code

    def send_header(key, value):
        harness.response_headers.append((key, str(value)))

    harness.send_response = send_response
    harness.send_header = send_header
    harness.end_headers = lambda: None
    return harness


@contextlib.contextmanager
def _proxy_env(connection):
    """Patch auth/runtime/upstream so ``_proxy`` runs against a stub server."""
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            mock.patch.object(web_server_proxy, "is_valid_proxy_token", return_value=True)
        )
        stack.enter_context(mock.patch.object(runtime, "CLAUDE_OAUTH_TOKEN", "test-token"))
        stack.enter_context(mock.patch.object(runtime, "UPSTREAM", "upstream.test"))
        stack.enter_context(
            mock.patch.object(web_server_proxy.http.client, "HTTPSConnection", connection)
        )
        yield


class TestProxyChunkWriteDisconnect(unittest.TestCase):
    def test_proxy_chunk_write_disconnect_is_quiet(self):
        _StubHTTPSConnection.instances = []
        harness = _proxy_harness(_BrokenWFile())

        stderr = io.StringIO()
        with _proxy_env(_StubHTTPSConnection), contextlib.redirect_stderr(stderr):
            harness._proxy()  # must not raise

        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(_StubHTTPSConnection.instances), 1)
        self.assertTrue(_StubHTTPSConnection.instances[0].closed)
        self.assertEqual(harness.status, 200)
        # The chunked body was truncated, so the connection cannot be reused.
        self.assertTrue(harness.close_connection)

    def test_non_disconnect_oserror_from_upstream_propagates(self):
        _StubHTTPSConnection.instances = []
        harness = _proxy_harness(io.BytesIO())

        with _proxy_env(_FaultyReadConnection):
            with self.assertRaises(OSError) as caught:
                harness._proxy()

        self.assertEqual(str(caught.exception), "upstream read fault")
        self.assertEqual(len(_StubHTTPSConnection.instances), 1)
        self.assertTrue(_StubHTTPSConnection.instances[0].closed)


if __name__ == "__main__":
    unittest.main()
