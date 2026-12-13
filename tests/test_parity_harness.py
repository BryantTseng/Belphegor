"""Tests for the Phase 0 parity harness (golden capture + replay diff).

The harness must stay stdlib-only and read-only: captures go to temporary
directories, and the comparison/normalization rules are exercised directly.
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import sys
import tempfile
import threading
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
        cls.before = sorted(path.name for path in check_parity.DEFAULT_GOLDENS.glob("*.json"))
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
                record["content_type"], "application/json; charset=utf-8"
            )

    def test_committed_goldens_are_not_touched(self):
        after = sorted(path.name for path in check_parity.DEFAULT_GOLDENS.glob("*.json"))
        self.assertEqual(after, self.before)
        self.assertNotEqual(self.goldens, check_parity.DEFAULT_GOLDENS)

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
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        pass


class TestCheckerMain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.goldens = Path(self.tmp.name) / "goldens"
        self.goldens.mkdir()
        self.payloads: dict[str, bytes] = {}
        for source in sorted(check_parity.DEFAULT_GOLDENS.glob("*.json")):
            golden = json.loads(source.read_text(encoding="utf-8"))
            (self.goldens / source.name).write_text(
                json.dumps(golden), encoding="utf-8"
            )
            self.payloads[golden["request"]["path"]] = json.dumps(
                golden["body"]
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
            return check_parity.main(
                ["--base-url", self.base_url, "--goldens", str(self.goldens), "--timeout", "5"]
            )

    def test_matching_goldens_exit_zero(self):
        self.assertEqual(self._run(), 0)

    def test_mutated_golden_exits_non_zero(self):
        path = self.goldens / "kanban_board.json"
        golden = json.loads(path.read_text(encoding="utf-8"))
        golden["body"]["name"] = "Mutated"
        path.write_text(json.dumps(golden), encoding="utf-8")
        self.assertEqual(self._run(), 1)

    def test_missing_base_url_is_a_usage_error(self):
        with mock.patch.dict(os.environ, {"BELPHEGOR_PARITY_URL": ""}):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    check_parity.main(["--goldens", str(self.goldens)])


if __name__ == "__main__":
    unittest.main()
