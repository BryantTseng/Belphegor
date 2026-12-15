"""Tests for ``BELPHEGOR_BACKEND=rust`` shadow mode on JSON GET routes."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import socket
import sys
import tempfile
import threading
import types
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for path in (str(ROOT), str(ROOT / "tests"), str(ROOT / "tools" / "parity")):
    if path not in sys.path:
        sys.path.insert(0, path)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

import capture_goldens  # noqa: E402
import check_parity  # noqa: E402
import shadow as parity_shadow  # noqa: E402
from belphegor import kanban, runtime, shadow  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402


class _Harness(web_server.Handler):
    """Drive ``Handler`` methods with in-memory request/response streams."""

    def __init__(self, path: str, *, method: str = "GET", headers=None):
        self.command = method
        self.path = path
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = str(value)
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


def _snapshot(handler: _Harness) -> tuple:
    return handler.status, list(handler.headers_out), handler.wfile.getvalue()


def _matching_payload(handler: _Harness) -> tuple[int, dict[str, str], bytes]:
    headers = {
        name: handler.header(name)
        for name in check_parity.HEADER_SUBSET
        if handler.header(name)
    }
    return handler.status, headers, handler.wfile.getvalue()


@contextlib.contextmanager
def _fake_shadow(payload):
    """Serve one fake Rust response per GET and record requested paths."""
    seen: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            seen.append(self.path)
            status, headers, body = (
                payload(self.path) if callable(payload) else payload
            )
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TestShadowMode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.fixture = capture_goldens.build_fixture(root / "fixture")
        names = (
            "BOARD",
            "AGENT",
            "TRIGGER_LABEL",
            "TASKS_ROOT",
            "STATE_ROOT",
            "REPOS_ROOT",
            "EXPLICIT_REPOS",
        )
        cls.saved = {name: getattr(runtime, name) for name in names}
        runtime.BOARD = cls.fixture["board"]
        runtime.AGENT = types.SimpleNamespace(name="opencode")
        runtime.TRIGGER_LABEL = "ai"
        runtime.TASKS_ROOT = root / "tasks"
        runtime.STATE_ROOT = root / "state"
        runtime.REPOS_ROOT = root / "repos"
        runtime.EXPLICIT_REPOS = {}
        kanban.invalidate()

    @classmethod
    def tearDownClass(cls):
        cls.fixture["board"].close()
        for name, value in cls.saved.items():
            setattr(runtime, name, value)
        kanban.invalidate()
        cls.tmp.cleanup()

    _ENV_KEYS = ("BELPHEGOR_BACKEND", "BELPHEGOR_SHADOW_URL")

    def setUp(self):
        self._had_env = {key: key in runtime.ENV for key in self._ENV_KEYS}
        self._saved_env = {key: runtime.ENV.get(key) for key in self._ENV_KEYS}
        for key in self._ENV_KEYS:
            runtime.ENV.pop(key, None)
        self._saved_os = {key: os.environ.get(key) for key in self._ENV_KEYS}
        for key in self._ENV_KEYS:
            os.environ.pop(key, None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, had in self._had_env.items():
            if had:
                runtime.ENV[key] = self._saved_env[key]
            else:
                runtime.ENV.pop(key, None)
        for key, value in self._saved_os.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _enable(self, url: str, value: str = "rust") -> None:
        runtime.ENV["BELPHEGOR_BACKEND"] = value
        runtime.ENV["BELPHEGOR_SHADOW_URL"] = url

    def _drive(self, path: str, *, method: str = "GET", headers=None):
        threads = []
        original = shadow.observe

        def capture(*args, **kwargs):
            thread = original(*args, **kwargs)
            threads.append(thread)
            return thread

        with mock.patch.object(shadow, "observe", capture):
            handler = _Harness(path, method=method, headers=headers)
            getattr(handler, f"do_{method}")()
        for thread in threads:
            if thread is not None:
                thread.join(3)
                self.assertFalse(thread.is_alive(), "shadow thread did not finish")
        return handler, threads

    def test_flag_off_never_fetches_and_response_is_unchanged(self):
        baseline, _ = self._drive("/health")
        baseline_snapshot = _snapshot(baseline)
        with _fake_shadow(_matching_payload(baseline)) as (url, seen):
            for value in (None, "", "python", "RUSTY", "claude"):
                with self.subTest(value=value):
                    runtime.ENV.pop("BELPHEGOR_BACKEND", None)
                    if value is not None:
                        runtime.ENV["BELPHEGOR_BACKEND"] = value
                    runtime.ENV["BELPHEGOR_SHADOW_URL"] = url
                    with self.assertNoLogs("bridge", level="WARNING"):
                        handler, threads = self._drive("/health")
                    self.assertEqual(threads, [None])
                    self.assertEqual(_snapshot(handler), baseline_snapshot)
            self.assertEqual(seen, [])

    def test_matching_shadow_is_silent_and_response_is_unchanged(self):
        baseline, _ = self._drive("/health")
        baseline_snapshot = _snapshot(baseline)
        with _fake_shadow(_matching_payload(baseline)) as (url, seen):
            self._enable(url, value=" RuSt ")
            with self.assertNoLogs("bridge", level="WARNING"):
                handler, threads = self._drive("/health")
            self.assertEqual(len(threads), 1)
            self.assertIsNotNone(threads[0])
            self.assertEqual(_snapshot(handler), baseline_snapshot)
            self.assertEqual(seen, ["/health"])

    def test_differing_shadow_logs_one_diff_and_response_is_unchanged(self):
        baseline, _ = self._drive("/api/kanban/boards")
        baseline_snapshot = _snapshot(baseline)
        body = json.loads(baseline.wfile.getvalue())
        body["boards"][0]["name"] = "Mutated"
        mutated = (
            baseline.status,
            {name: value for name, value in baseline.headers_out
             if name in check_parity.HEADER_SUBSET},
            json.dumps(body).encode("utf-8"),
        )
        with _fake_shadow(mutated) as (url, seen):
            self._enable(url)
            with self.assertLogs("bridge", level="WARNING") as logs:
                handler, threads = self._drive("/api/kanban/boards")
            self.assertEqual(len(logs.records), 1)
            message = logs.records[0].getMessage()
            self.assertIn("DIFF /api/kanban/boards", message)
            self.assertTrue(
                any(
                    line.startswith("  $.boards[0].name:")
                    for line in message.splitlines()
                ),
                message,
            )
            self.assertEqual(_snapshot(handler), baseline_snapshot)
            self.assertEqual(seen, ["/api/kanban/boards"])

    def test_unreachable_shadow_logs_error_and_response_is_unchanged(self):
        baseline, _ = self._drive("/health")
        baseline_snapshot = _snapshot(baseline)
        self._enable(f"http://127.0.0.1:{_free_port()}")
        with self.assertLogs("bridge", level="ERROR") as logs:
            handler, threads = self._drive("/health")
        self.assertEqual(len(threads), 1)
        self.assertEqual(len(logs.records), 1)
        message = logs.records[0].getMessage()
        self.assertTrue(message.startswith("ERROR shadow /health:"), message)
        self.assertNotIn("Traceback", message)
        self.assertEqual(_snapshot(handler), baseline_snapshot)

    def test_process_env_fallback_enables_shadow(self):
        baseline, _ = self._drive("/health")
        with _fake_shadow(_matching_payload(baseline)) as (url, seen):
            os.environ["BELPHEGOR_BACKEND"] = "rust"
            os.environ["BELPHEGOR_SHADOW_URL"] = url
            with self.assertNoLogs("bridge", level="WARNING"):
                _, threads = self._drive("/health")
            self.assertEqual(len(threads), 1)
            self.assertIsNotNone(threads[0])
            self.assertEqual(seen, ["/health"])

    def test_non_json_and_non_get_routes_are_not_shadowed(self):
        self.assertTrue(shadow.eligible("GET", "/health"))
        self.assertTrue(shadow.eligible("GET", "/api/kanban/boards"))
        self.assertFalse(
            shadow.eligible(
                "GET", "/api/kanban/transcript/stream?card_id=c&node_id=n"
            )
        )
        self.assertFalse(shadow.eligible("GET", "/api/kanban/attachment?id=x"))
        self.assertFalse(shadow.eligible("POST", "/api/kanban/boards"))

        card = kanban.card(self.fixture["card_ids"][0])
        attachment_id = card["card"]["attachments"][0]["id"]
        with _fake_shadow(
            (200, {"Content-Type": "application/json; charset=utf-8"}, b"{}")
        ) as (url, seen):
            self._enable(url)
            with self.assertNoLogs("bridge", level="WARNING"):
                stream, stream_threads = self._drive(
                    "/api/kanban/transcript/stream"
                )
                missing, missing_threads = self._drive(
                    "/api/kanban/attachment?id=missing"
                )
                attachment, attachment_threads = self._drive(
                    f"/api/kanban/attachment?id={attachment_id}"
                )
                post, post_threads = self._drive(
                    "/api/kanban/comments",
                    method="POST",
                    headers={"Origin": "http://evil.example"},
                )
            self.assertEqual(stream.status, 400)
            self.assertEqual(stream_threads, [None])
            self.assertEqual(missing.status, 404)
            self.assertEqual(missing_threads, [None])
            self.assertEqual(attachment.status, 200)
            self.assertIn(b"hello attachment", attachment.wfile.getvalue())
            self.assertEqual(attachment_threads, [])
            self.assertEqual(post.status, 403)
            self.assertEqual(post_threads, [None])
            self.assertEqual(seen, [])

    def test_mask_ignores_clock_keys_but_catches_real_diffs(self):
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
        }
        left_body = {
            "ok": True,
            "uptime_sec": 12,
            "pricing": {
                "cache_age_sec": 4,
                "cache_fetched_at": 1700000000,
                "cache_stale": False,
            },
        }
        right_body = {
            "ok": True,
            "uptime_sec": 99,
            "pricing": {
                "cache_age_sec": 55,
                "cache_fetched_at": 1900000000,
                "cache_stale": False,
            },
        }
        left = parity_shadow.comparable_response(
            200, headers, json.dumps(left_body).encode("utf-8")
        )
        right = parity_shadow.comparable_response(
            200, headers, json.dumps(right_body).encode("utf-8")
        )
        self.assertEqual(parity_shadow.diff_responses(left, right), [])
        normalized = check_parity.normalize(left_body)
        self.assertEqual(normalized["uptime_sec"], check_parity.ID_MASK)
        self.assertEqual(
            normalized["pricing"]["cache_age_sec"], check_parity.ID_MASK
        )
        self.assertEqual(
            normalized["pricing"]["cache_fetched_at"], check_parity.ID_MASK
        )
        self.assertEqual(list(normalized), list(left_body))
        self.assertEqual(list(normalized["pricing"]), list(left_body["pricing"]))

        mutated = json.loads(json.dumps(right_body))
        mutated["pricing"]["cache_stale"] = True
        real = parity_shadow.comparable_response(
            200, headers, json.dumps(mutated).encode("utf-8")
        )
        diffs = parity_shadow.diff_responses(left, real)
        self.assertTrue(any("cache_stale" in line for line in diffs), diffs)


if __name__ == "__main__":
    unittest.main()
