"""Tests for the Phase 0 parity harness (golden capture + replay diff).

The harness must stay stdlib-only and read-only: captures go to temporary
directories, and the comparison/normalization rules are exercised directly.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for path in (str(ROOT), str(ROOT / "tests"), str(ROOT / "tools" / "parity")):
    if path not in sys.path:
        sys.path.insert(0, path)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

import capture_goldens  # noqa: E402
import check_parity  # noqa: E402
import check_rust  # noqa: E402
import shadow  # noqa: E402
from belphegor import kanban, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402


class TestNormalize(unittest.TestCase):
    def test_timestamps_are_masked(self):
        for value in ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.123456+02:00"):
            with self.subTest(value=value):
                self.assertEqual(
                    check_parity.normalize({"created_at": value}),
                    {"created_at": "<timestamp>"},
                )

    def test_build_metadata_is_masked(self):
        self.assertEqual(
            check_parity.normalize("1.0.0+build.555.bb6a04d.dirty"),
            "1.0.0<build>",
        )

    def test_temp_paths_and_run_ids_are_masked(self):
        self.assertEqual(
            check_parity.normalize(
                {"path": "/tmp/abc/worktree", "session_id": "ses_1", "run_id": None}
            ),
            {"path": "<tmp-path>", "session_id": "<id>", "run_id": None},
        )

    def test_deterministic_fields_are_left_alone(self):
        payload = {
            "id": "1700000000000000001",
            "name": "Parity",
            "title": "First card",
            "position": 65536.0,
            "done": False,
            "cards": [{"id": "1700000000000000006", "comment_count": 2}],
        }
        self.assertEqual(check_parity.normalize(payload), payload)

    def test_normalize_is_idempotent(self):
        once = check_parity.normalize(
            {"version": "1.0.0+build.9.abcdef0", "at": "2026-01-01T00:00:00Z"}
        )
        self.assertEqual(check_parity.normalize(once), once)


class TestCapture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.goldens = root / "goldens"
        cls.before = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in check_parity.DEFAULT_GOLDENS.glob("*.json")
        }
        cls.records = capture_goldens.capture_into(cls.goldens, root / "fixture")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_writes_the_four_endpoint_goldens(self):
        self.assertEqual(
            sorted(path.name for path in self.goldens.glob("*.json")),
            ["health.json", "kanban_board.json", "kanban_boards.json", "kanban_card.json"],
        )
        for record in self.records:
            self.assertEqual(record["status"], 200)
            self.assertEqual(record["request"]["method"], "GET")
            self.assertEqual(
                record["headers"]["Content-Type"], "application/json; charset=utf-8"
            )
            self.assertEqual(record["headers"]["Cache-Control"], "no-store")
            # Not set by the JSON routes: never fabricated in the golden.
            self.assertNotIn("X-Content-Type-Options", record["headers"])
            top = {
                path
                for path in record["body_key_order"]
                if "." not in path and "[" not in path
            }
            self.assertEqual(top, set(record["body"]))

    def test_committed_goldens_are_not_touched(self):
        after = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in check_parity.DEFAULT_GOLDENS.glob("*.json")
        }
        self.assertEqual(after, self.before)
        self.assertNotEqual(self.goldens, check_parity.DEFAULT_GOLDENS)
        # Same fixture in, same bytes out: a repo capture would be a no-op.
        for path in self.goldens.glob("*.json"):
            self.assertEqual(
                path.read_bytes(), (check_parity.DEFAULT_GOLDENS / path.name).read_bytes()
            )

    def test_top_level_keys(self):
        bodies = {
            path.stem: json.loads(path.read_text(encoding="utf-8"))["body"]
            for path in self.goldens.glob("*.json")
        }
        self.assertEqual(
            set(bodies["health"]), {"ok", "board", "agent", "version"}
        )
        self.assertEqual(set(bodies["kanban_boards"]), {"boards"})
        self.assertEqual(
            set(bodies["kanban_board"]),
            {"id", "name", "columns", "labels", "cards", "trigger_label", "build_id"},
        )
        self.assertEqual(set(bodies["kanban_card"]), {"card", "runs", "workspace"})

    def test_fixture_shape_is_frozen(self):
        board = json.loads((self.goldens / "kanban_board.json").read_text())["body"]
        card = json.loads((self.goldens / "kanban_card.json").read_text())["body"]
        self.assertEqual(len(board["columns"]), 2)
        self.assertEqual([item["title"] for item in board["cards"]], [
            "First card",
            "Second card",
            "Third card",
        ])
        self.assertEqual(card["card"]["comment_count"], 2)
        self.assertEqual(len(card["card"]["checklists"][0]["items"]), 2)
        self.assertEqual(len(card["card"]["attachments"]), 1)


class TestCompare(unittest.TestCase):
    def test_identical_payloads_are_ok(self):
        payload = {"id": "b1", "cards": [{"id": "c1", "title": "Card"}]}
        self.assertEqual(check_parity.compare(payload, payload), [])

    def test_mutated_payload_is_diff(self):
        original = {"id": "b1", "cards": [{"id": "c1", "title": "Card"}]}
        mutated = {"id": "b1", "cards": [{"id": "c1", "title": "Mutated"}]}
        diffs = check_parity.compare(original, mutated)
        self.assertTrue(diffs)
        self.assertTrue(any("title" in line for line in diffs))

    def test_missing_and_extra_keys_are_diff(self):
        self.assertTrue(check_parity.compare({"a": 1}, {}))
        self.assertTrue(check_parity.compare({}, {"a": 1}))


class _StubServer(http.server.BaseHTTPRequestHandler):
    payloads: dict[str, bytes] = {}

    def do_GET(self):  # noqa: N802 - http.server API
        raw = self.payloads.get(self.path)
        if raw is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        pass


def _raw(value, key=None):
    """Undo the masks: the stub serves the volatile values a real server would."""
    if isinstance(value, dict):
        return {name: _raw(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [_raw(item, key) for item in value]
    if isinstance(value, str):
        if "<build>" in value:
            return value.replace("<build>", "+build.1.abc")
        return {"<timestamp>": "2026-02-03T04:05:06.789+00:00", "<id>": "run_9f3"}.get(
            value, value
        )
    return value


class TestRealPythonServer(unittest.TestCase):
    """The checker must pass over real HTTP against the real Python handler."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.fixture = capture_goldens.build_fixture(root / "fixture")
        cls.saved = {
            name: getattr(runtime, name)
            for name in (
                "BOARD",
                "AGENT",
                "TRIGGER_LABEL",
                "TASKS_ROOT",
                "STATE_ROOT",
                "REPOS_ROOT",
                "EXPLICIT_REPOS",
            )
        }
        runtime.BOARD = cls.fixture["board"]
        runtime.AGENT = types.SimpleNamespace(name="opencode")
        runtime.TRIGGER_LABEL = "ai"
        runtime.TASKS_ROOT = root / "tasks"
        runtime.STATE_ROOT = root / "state"
        runtime.REPOS_ROOT = root / "repos"
        runtime.EXPLICIT_REPOS = {}
        kanban.invalidate()
        cls.server = web_server.DisconnectQuietHTTPServer(
            ("127.0.0.1", 0), web_server.Handler
        )
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fixture["board"].close()
        for name, value in cls.saved.items():
            setattr(runtime, name, value)
        kanban.invalidate()
        cls.tmp.cleanup()

    def test_committed_goldens_match_the_live_handler(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = check_parity.main(
                ["--base-url", self.base_url, "--timeout", "5"]
            )
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("OK kanban_card.json", output.getvalue())


class TestCheckerMain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.goldens = Path(self.tmp.name) / "goldens"
        self.goldens.mkdir()
        self.payloads: dict[str, bytes] = {}
        for source in sorted(check_parity.DEFAULT_GOLDENS.glob("*.json")):
            golden = json.loads(source.read_text(encoding="utf-8"))
            if source.name == "health.json":
                # Not in the fixture, but proves a volatile run id survives HTTP.
                golden["body"]["run_id"] = "<id>"
                golden["body_key_order"] = check_parity.key_order(golden["body"])
            (self.goldens / source.name).write_text(
                json.dumps(golden), encoding="utf-8"
            )
            self.payloads[golden["request"]["path"]] = json.dumps(
                _raw(golden["body"])
            ).encode("utf-8")

        handler = type("Stub", (_StubServer,), {"payloads": self.payloads})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _run(self) -> int:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = check_parity.main(
                ["--base-url", self.base_url, "--goldens", str(self.goldens), "--timeout", "5"]
            )
        self.output = output.getvalue()
        return code

    def _mutate(self, name: str, mutate) -> None:
        path = self.goldens / name
        golden = json.loads(path.read_text(encoding="utf-8"))
        mutate(golden)
        path.write_text(json.dumps(golden), encoding="utf-8")

    def test_matching_goldens_exit_zero(self):
        card_path = next(p for p in self.payloads if p.startswith("/api/kanban/card"))
        self.assertIn(b"1.0.0+build.1.abc", self.payloads["/health"])
        self.assertNotIn(b"<build>", self.payloads["/health"])
        self.assertNotIn(b"<timestamp>", self.payloads[card_path])
        self.assertIn(b"2026-02-03T04:05:06.789+00:00", self.payloads[card_path])
        self.assertEqual(self._run(), 0)
        self.assertIn("OK health.json", self.output)

    def test_mutated_golden_exits_non_zero(self):
        self._mutate("kanban_board.json", lambda golden: golden["body"].update(name="Mutated"))

        self.assertEqual(self._run(), 1)

    def test_swapped_key_order_is_a_diff(self):
        def swap(golden):
            order = golden["body_key_order"]
            order[0], order[1] = order[1], order[0]

        self._mutate("kanban_board.json", swap)
        self.assertEqual(self._run(), 1)
        self.assertIn("diff: key order", self.output)

    def test_mutated_header_is_a_diff(self):
        self._mutate(
            "kanban_board.json", lambda golden: golden["headers"].update({"Cache-Control": "max-age=0"})
        )
        self.assertEqual(self._run(), 1)
        self.assertIn("diff: header Cache-Control", self.output)

    def test_missing_base_url_is_a_usage_error(self):
        with mock.patch.dict(os.environ, {"BELPHEGOR_PARITY_URL": ""}):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    check_parity.main(["--goldens", str(self.goldens)])


class TestRustReplayHelpers(unittest.TestCase):
    """Isolation helpers run without cargo or a server."""

    def test_free_port_is_a_bindable_loopback_port(self):
        port = check_rust.free_port()
        self.assertGreater(port, 0)
        self.assertLess(port, 65536)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))

    def test_server_env_isolates_the_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "fixture" / "board.sqlite3"
            env = check_rust.server_env(root, db)
            self.assertEqual(env["BELPHEGOR_BOARD_DB"], str(db))
            self.assertEqual(Path(env["HOME"]), root / "home")
            self.assertTrue(Path(env["HOME"]).is_dir())
            config = Path(env["BELPHEGOR_CONFIG_FILE"])
            self.assertEqual(config, root / "missing.toml")
            self.assertFalse(config.exists())
            # Nothing else from the host can leak into the server process.
            self.assertEqual(
                sorted(env),
                [
                    "BELPHEGOR_BOARD_DB",
                    "BELPHEGOR_CONFIG_FILE",
                    "HOME",
                    "PATH",
                ],
            )

    def test_version_mismatch_reports_only_real_differences(self):
        self.assertIsNone(check_rust.version_mismatch("1.0.0", "1.0.0", True))
        self.assertIsNone(check_rust.version_mismatch("1.0.0", "1.0.0", False))
        built = check_rust.version_mismatch("1.0.0", "1.0.0+build.1.abc", True)
        self.assertTrue(built.startswith("version mismatch"), built)
        warning = check_rust.version_mismatch("1.0.0", "1.0.0+build.1.abc", False)
        self.assertTrue(warning.startswith("warning: version mismatch"), warning)


@unittest.skipUnless(
    os.environ.get("BELPHEGOR_RUST_PARITY") == "1",
    "set BELPHEGOR_RUST_PARITY=1 to build belphegord and replay the goldens",
)
class TestRustReplay(unittest.TestCase):
    def test_belphegord_matches_the_committed_goldens(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "parity" / "check_rust.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK kanban_board.json", result.stdout)


def _golden_payloads() -> dict[str, bytes]:
    """Serve each golden's raw (unmasked) body so real HTTP normalization runs."""
    payloads: dict[str, bytes] = {}
    for path in sorted(check_parity.DEFAULT_GOLDENS.glob("*.json")):
        golden = json.loads(path.read_text(encoding="utf-8"))
        payloads[golden["request"]["path"]] = json.dumps(
            _raw(golden["body"])
        ).encode("utf-8")
    return payloads


class _CacheStub(_StubServer):
    """Serve the same bodies with a mutated Cache-Control header."""

    def do_GET(self):  # noqa: N802 - http.server API
        raw = self.payloads.get(self.path)
        if raw is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "max-age=0")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _ErrorStub(_StubServer):
    """Answer every path with the same 400 JSON body (live-board false green)."""

    def do_GET(self):  # noqa: N802 - http.server API
        raw = b'{"error": "board not found"}'
        self.send_response(400)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestShadowDiffHelpers(unittest.TestCase):
    @staticmethod
    def _response(body, status=200, headers=None, invalid=None):
        return {
            "status": status,
            "headers": dict.fromkeys(check_parity.HEADER_SUBSET, "") | (headers or {}),
            "body": None if body is None else check_parity.normalize(body),
            "key_order": [] if body is None else check_parity.key_order(body),
            "invalid": invalid,
        }

    def test_identical_responses_are_ok(self):
        body = {"id": "b1", "cards": [{"id": "c1", "title": "Card"}]}
        self.assertEqual(
            shadow.diff_responses(self._response(body), self._response(body)), []
        )

    def test_body_change_is_a_diff(self):
        original = {"id": "b1", "cards": [{"id": "c1", "title": "Card"}]}
        mutated = {"id": "b1", "cards": [{"id": "c1", "title": "Mutated"}]}
        diffs = shadow.diff_responses(self._response(original), self._response(mutated))
        self.assertTrue(any("title" in line for line in diffs), diffs)
        self.assertTrue(any(line.startswith("---") for line in diffs), diffs)

    def test_header_change_is_a_diff(self):
        body = {"ok": True}
        diffs = shadow.diff_responses(
            self._response(body, headers={"Cache-Control": "no-store"}),
            self._response(body, headers={"Cache-Control": "max-age=0"}),
        )
        self.assertTrue(
            any(line.startswith("diff: header Cache-Control") for line in diffs), diffs
        )

    def test_status_change_is_a_diff(self):
        body = {"ok": True}
        diffs = shadow.diff_responses(
            self._response(body), self._response(body, status=503)
        )
        self.assertIn("$.status: 200 != 503", diffs)

    def test_key_order_change_is_a_diff(self):
        body = {"a": 1, "b": 2}
        swapped = {"b": 2, "a": 1}
        diffs = shadow.diff_responses(self._response(body), self._response(swapped))
        self.assertTrue(any(line.startswith("diff: key order") for line in diffs), diffs)

    def test_non_json_body_is_a_diff(self):
        diffs = shadow.diff_responses(
            self._response({"ok": True}),
            self._response(None, invalid="Expecting value: b'<html>'"),
        )
        self.assertTrue(any("shadow body is not JSON" in line for line in diffs), diffs)

    def test_large_body_diff_is_truncated(self):
        big = {"cards": [{"id": str(i), "title": "x" * 100} for i in range(200)]}
        mutated = {"cards": [{"id": str(i), "title": "y" * 100} for i in range(200)]}
        diffs = shadow.diff_responses(self._response(big), self._response(mutated))
        # Compact key-path lines survive; the pretty body dump is capped.
        self.assertTrue(any(line.startswith("$.cards[") for line in diffs), diffs[:3])
        self.assertIn("…truncated", diffs)
        dump_at = next(i for i, line in enumerate(diffs) if line.startswith("---"))
        dump = "\n".join(diffs[dump_at:])
        self.assertLessEqual(len(dump), shadow.BODY_DUMP_LIMIT + 20)

    def test_exit_codes(self):
        clean = {
            "ok": 4,
            "diff": 0,
            "vacuous": 0,
            "error": 0,
            "shadow_failed": 0,
            "base_answered": 4,
        }
        self.assertEqual(shadow.exit_code(clean, 4), 0)
        self.assertEqual(shadow.exit_code({**clean, "diff": 1}, 4), 1)
        self.assertEqual(shadow.exit_code({**clean, "vacuous": 1}, 4), 1)
        self.assertEqual(shadow.exit_code({**clean, "error": 1}, 4), 1)
        self.assertEqual(
            shadow.exit_code({**clean, "error": 1, "shadow_failed": 1}, 4), 1
        )
        self.assertEqual(
            shadow.exit_code({**clean, "error": 4, "shadow_failed": 4}, 4), 2
        )
        # Base down too: the shadow never answered, but 2 would blame only it.
        self.assertEqual(
            shadow.exit_code(
                {**clean, "error": 4, "shadow_failed": 4, "base_answered": 0}, 4
            ),
            1,
        )


class TestShadowMain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.payloads = _golden_payloads()

    def _serve(self, handler=_StubServer, payloads=None) -> str:
        stub = type(
            "Stub",
            (handler,),
            {"payloads": self.payloads if payloads is None else payloads},
        )
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), stub)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _run(self, base_url: str, shadow_url: str, *extra: str) -> int:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = shadow.main(
                [
                    "--base-url",
                    base_url,
                    "--shadow-url",
                    shadow_url,
                    "--once",
                    "--timeout",
                    "5",
                    *extra,
                ]
            )
        self.output = output.getvalue()
        return code

    def test_identical_servers_exit_zero(self):
        code = self._run(self._serve(), self._serve())
        self.assertEqual(code, 0, self.output)
        self.assertIn("OK /health", self.output)
        self.assertEqual(
            len([line for line in self.output.splitlines() if line.startswith("OK ")]),
            4,
        )
        self.assertIn("4 OK, 0 DIFF, 0 ERROR", self.output)

    def test_mutated_body_exits_one(self):
        base_url = self._serve()
        board_path = next(
            path for path in self.payloads if path.startswith("/api/kanban/board?")
        )
        payload = json.loads(self.payloads[board_path])
        payload["name"] = "Mutated"
        mutated = dict(self.payloads)
        mutated[board_path] = json.dumps(payload).encode("utf-8")
        code = self._run(base_url, self._serve(payloads=mutated))
        self.assertEqual(code, 1, self.output)
        self.assertIn(f"DIFF {board_path}", self.output)
        self.assertIn("3 OK, 1 DIFF", self.output)

    def test_mutated_header_exits_one(self):
        code = self._run(self._serve(), self._serve(_CacheStub))
        self.assertEqual(code, 1, self.output)
        self.assertIn("diff: header Cache-Control", self.output)
        self.assertIn("0 OK, 4 DIFF", self.output)

    def test_shadow_down_exits_two(self):
        code = self._run(self._serve(), f"http://127.0.0.1:{check_rust.free_port()}")
        self.assertEqual(code, 2, self.output)
        self.assertIn("ERROR shadow /health:", self.output)
        self.assertIn("0 OK, 0 DIFF, 4 ERROR", self.output)

    def test_both_sides_down_exits_one(self):
        dead = f"http://127.0.0.1:{check_rust.free_port()}"
        code = self._run(dead, dead)
        self.assertEqual(code, 1, self.output)
        self.assertIn("ERROR base unreachable", self.output)
        self.assertIn("0 OK, 0 DIFF, 8 ERROR, 0 VACUOUS", self.output)

    def test_identical_non_2xx_pair_is_vacuous(self):
        code = self._run(self._serve(_ErrorStub), self._serve(_ErrorStub))
        self.assertEqual(code, 1, self.output)
        self.assertIn("VACUOUS /health (python 400, shadow 400)", self.output)
        self.assertIn("4 VACUOUS", self.output)
        self.assertNotIn("OK /health", self.output)

    def _golden_dir(self) -> Path:
        target = Path(self.tmp.name) / "goldens"
        target.mkdir()
        for source in check_parity.DEFAULT_GOLDENS.glob("*.json"):
            (target / source.name).write_bytes(source.read_bytes())
        return target

    def _run_with_goldens(self, goldens: Path) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = shadow.main(
                [
                    "--base-url",
                    "http://127.0.0.1:1",
                    "--shadow-url",
                    "http://127.0.0.1:1",
                    "--goldens",
                    str(goldens),
                    "--once",
                ]
            )
        return code, err.getvalue()

    def test_malformed_golden_exits_one_without_traceback(self):
        goldens = Path(self.tmp.name) / "goldens"
        goldens.mkdir()
        (goldens / "broken.json").write_text("{not json", encoding="utf-8")
        code, err = self._run_with_goldens(goldens)
        self.assertEqual(code, 1)
        self.assertIn("ERROR goldens", err)
        self.assertIn("broken.json", err)
        self.assertNotIn("Traceback", err)

    def test_non_get_golden_exits_one(self):
        goldens = self._golden_dir()
        path = goldens / "health.json"
        golden = json.loads(path.read_text(encoding="utf-8"))
        golden["request"]["method"] = "POST"
        path.write_text(json.dumps(golden), encoding="utf-8")
        code, err = self._run_with_goldens(goldens)
        self.assertEqual(code, 1)
        self.assertIn("ERROR goldens", err)
        self.assertIn("method POST is not allowed", err)

    def test_golden_without_request_path_exits_one_without_traceback(self):
        path = self._golden_dir() / "health.json"
        for request in ({"method": "GET"}, {"method": "GET", "path": "  "}):
            with self.subTest(request=request):
                path.write_text(json.dumps({"request": request}), encoding="utf-8")
                code, err = self._run_with_goldens(path.parent)
                self.assertEqual(code, 1)
                self.assertIn("ERROR goldens", err)
                self.assertIn("health.json", err)
                self.assertNotIn("Traceback", err)

    def test_non_positive_interval_and_timeout_are_usage_errors(self):
        for flag, value in (("--interval", "0"), ("--interval", "-1"), ("--timeout", "0")):
            with self.subTest(flag=flag, value=value):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as caught:
                        shadow.main(
                            [
                                "--base-url",
                                "http://127.0.0.1:1",
                                "--shadow-url",
                                "http://127.0.0.1:1",
                                "--once",
                                flag,
                                value,
                            ]
                        )
                self.assertEqual(caught.exception.code, 2)

    def test_log_file_replaces_stdout(self):
        log = Path(self.tmp.name) / "shadow.log"
        code = self._run(self._serve(), self._serve(), "--log", str(log))
        self.assertEqual(code, 0, self.output)
        self.assertEqual(self.output, "")
        text = log.read_text(encoding="utf-8")
        self.assertIn("OK /health", text)
        self.assertIn("4 OK, 0 DIFF, 0 ERROR", text)


if __name__ == "__main__":
    unittest.main()
