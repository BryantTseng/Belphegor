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
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unicodedata
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for path in (str(ROOT), str(ROOT / "tests"), str(ROOT / "tools" / "parity")):
    if path not in sys.path:
        sys.path.insert(0, path)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

import capture_goldens  # noqa: E402
import attachment_parity  # noqa: E402
import delete_parity  # noqa: E402
import check_parity  # noqa: E402
import check_rust  # noqa: E402
import console  # noqa: E402
import overview_parity  # noqa: E402
import prompt_preview_parity as prompts_parity  # noqa: E402
import route_gates  # noqa: E402
import settings_parity  # noqa: E402
import shadow  # noqa: E402
import tools_models_parity  # noqa: E402
import write_parity  # noqa: E402
import prompts  # noqa: E402
from belphegor import kanban, runtime  # noqa: E402
from belphegor.web import attachment_preview  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from console import assets  # noqa: E402
from ui_backend import logs as ui_logs  # noqa: E402
from ui_backend import tasks as ui_tasks  # noqa: E402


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


WRITE_CARD = "1700000000000000006"


class TestWriteParityCases(unittest.TestCase):
    def test_cases_are_the_four_comment_requests(self):
        cases = write_parity.request_cases(WRITE_CARD)
        self.assertEqual(
            [case["name"] for case in cases],
            ["valid_comment", "missing_text", "unknown_card", "malformed_json"],
        )
        self.assertEqual({case["path"] for case in cases}, {"/api/kanban/comments"})
        self.assertEqual([case["expect"] for case in cases], [200, 400, 400, 400])
        self.assertEqual(
            json.loads(cases[0]["body"]), {"card_id": WRITE_CARD, "text": "hello"}
        )
        self.assertNotIn("text", json.loads(cases[1]["body"]))
        self.assertNotEqual(json.loads(cases[2]["body"])["card_id"], WRITE_CARD)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(cases[3]["body"])
        self.assertFalse(any("origin" in case for case in cases))

    def test_cross_origin_case_is_a_rejected_write(self):
        case = write_parity.cross_origin_case(WRITE_CARD)
        self.assertEqual(case["path"], "/api/kanban/comments")
        self.assertEqual(case["origin"], "http://evil.example")
        self.assertEqual(case["expect"], 403)
        self.assertEqual(json.loads(case["body"])["text"], "hello")

    def test_chunked_case_sends_no_content_length(self):
        case = write_parity.chunked_case(WRITE_CARD)
        self.assertEqual(case["path"], "/api/kanban/comments")
        self.assertTrue(case["chunked"])
        self.assertEqual(case["expect"], 400)
        self.assertEqual(case["error"], "card_id and text are required")
        self.assertEqual(json.loads(case["body"])["card_id"], WRITE_CARD)


WRITE_CARD2 = "1700000000000000007"
# The third fixture card: edits target it because it is the one card the
# harness never moves (a move into an action column enqueues a run).
WRITE_CARD3 = "1700000000000000008"
DOING_LIST = "1700000000000000003"
BOARD_ID = "1700000000000000001"
TODO_LIST = "1700000000000000002"


class TestWriteMoveCases(unittest.TestCase):
    def test_cases_are_the_six_move_requests(self):
        cases = write_parity.move_cases(WRITE_CARD, WRITE_CARD2, DOING_LIST)
        self.assertEqual(
            [case["name"] for case in cases],
            [
                "valid_move",
                "default_position_move",
                "negative_position",
                "non_numeric_position",
                "move_unknown_card",
                "move_cross_origin",
            ],
        )
        self.assertEqual({case["path"] for case in cases}, {"/api/kanban/move"})
        self.assertEqual([case["expect"] for case in cases], [200, 200, 400, 400, 200, 403])
        self.assertEqual(json.loads(cases[0]["body"]), {
            "card_id": WRITE_CARD,
            "list_id": DOING_LIST,
            "position": 1.5,
        })
        # No position at all: Python's default must be what both backends store.
        self.assertEqual(json.loads(cases[1]["body"]), {
            "card_id": WRITE_CARD2,
            "list_id": DOING_LIST,
        })
        self.assertEqual(json.loads(cases[2]["body"])["position"], -1)
        self.assertEqual(json.loads(cases[3]["body"])["position"], "abc")
        self.assertEqual(cases[2]["error"], write_parity.POSITION_ERROR)
        self.assertEqual(cases[3]["error"], write_parity.POSITION_ERROR)
        self.assertEqual(json.loads(cases[4]["body"])["card_id"], write_parity.UNKNOWN_CARD)
        # Python answers an unresolvable card with 200 and `result: false`.
        self.assertNotIn("error", cases[4])

    def test_cross_origin_move_must_not_write(self):
        case = write_parity.move_cases(WRITE_CARD, WRITE_CARD2, DOING_LIST)[-1]
        self.assertEqual(case["origin"], "http://evil.example")
        self.assertEqual(case["expect"], 403)
        self.assertTrue(case["no_write"])
        self.assertEqual(json.loads(case["body"])["position"], 7.0)
        # Only the cross-origin probe is a no-write assertion.
        others = write_parity.move_cases(WRITE_CARD, WRITE_CARD2, DOING_LIST)[:-1]
        self.assertFalse(any(item.get("no_write") for item in others))


class TestWriteCreateCases(unittest.TestCase):
    def test_cases_are_the_seven_create_requests(self):
        cases = write_parity.create_cases(BOARD_ID, TODO_LIST)
        self.assertEqual(
            [case["name"] for case in cases],
            [
                "valid_create",
                "minimal_create",
                "missing_title",
                "labels_not_a_list",
                "unknown_list",
                "unknown_label",
                "create_cross_origin",
            ],
        )
        self.assertEqual({case["path"] for case in cases}, {"/api/kanban/cards"})
        self.assertEqual(
            [case["expect"] for case in cases], [200, 200, 400, 400, 400, 200, 403]
        )
        self.assertEqual(
            json.loads(cases[0]["body"]),
            {
                "board_id": BOARD_ID,
                "list_id": TODO_LIST,
                "title": "Labeled card",
                "description": "hello **parity**",
                "labels": [{"title": "bug", "color": "ff0000"}],
            },
        )
        # Only the required fields: no description, no labels.
        self.assertEqual(
            json.loads(cases[1]["body"]),
            {"board_id": BOARD_ID, "list_id": TODO_LIST, "title": "Minimal card"},
        )
        self.assertNotIn("title", json.loads(cases[2]["body"]))
        self.assertEqual(cases[2]["error"], write_parity.TITLE_ERROR)
        self.assertEqual(json.loads(cases[3]["body"])["labels"], "bug")
        self.assertEqual(
            json.loads(cases[4]["body"])["list_id"], write_parity.UNKNOWN_LIST
        )
        self.assertEqual(cases[4]["error"], write_parity.UNKNOWN_LIST_ERROR)
        self.assertEqual(
            json.loads(cases[5]["body"])["labels"], [write_parity.UNKNOWN_LABEL]
        )

    def test_only_real_creates_mask_generated_ids(self):
        cases = write_parity.create_cases(BOARD_ID, TODO_LIST)
        self.assertEqual(
            [case["name"] for case in cases if case.get("mask")],
            ["valid_create", "minimal_create", "unknown_label"],
        )
        self.assertFalse(any(case.get("no_write") for case in cases[:-1]))

    def test_create_cross_origin_is_a_rejected_write(self):
        case = write_parity.create_cases(BOARD_ID, TODO_LIST)[-1]
        self.assertEqual(case["origin"], "http://evil.example")
        self.assertEqual(case["expect"], 403)
        self.assertTrue(case["no_write"])
        self.assertEqual(json.loads(case["body"])["title"], "Cross origin")


class TestWriteEditCases(unittest.TestCase):
    def test_cases_are_the_nine_edit_requests(self):
        cases = write_parity.edit_cases(WRITE_CARD3)
        self.assertEqual(
            [case["name"] for case in cases],
            [
                "edit_title",
                "edit_description",
                "edit_both",
                "edit_footer_preserved",
                "edit_no_fields",
                "edit_title_not_a_string",
                "edit_description_too_long",
                "edit_unknown_card",
                "edit_cross_origin",
            ],
        )
        self.assertEqual({case["path"] for case in cases}, {"/api/kanban/edit"})
        self.assertEqual(
            [case["expect"] for case in cases],
            [200, 200, 200, 200, 400, 400, 400, 400, 403],
        )
        self.assertEqual(
            json.loads(cases[0]["body"]),
            {"card_id": WRITE_CARD3, "title": "Edited title"},
        )
        # An omitted field is absent, never sent as null: both are left alone.
        self.assertNotIn("description", json.loads(cases[0]["body"]))
        self.assertNotIn("title", json.loads(cases[1]["body"]))
        self.assertEqual(
            json.loads(cases[2]["body"]),
            {
                "card_id": WRITE_CARD3,
                "title": "Both fields",
                "description": "both **fields**",
            },
        )
        # The footer card is the extra row the harness seeds into both clones.
        footer = cases[3]
        self.assertEqual(
            json.loads(footer["body"]),
            {"card_id": write_parity.FOOTER_CARD, "description": "new body"},
        )
        self.assertIs(footer["verify"], write_parity.footer_session_entry)
        self.assertEqual(json.loads(cases[4]["body"]), {"card_id": WRITE_CARD3})
        self.assertEqual(cases[4]["error"], write_parity.EDIT_FIELDS_ERROR)
        # A number is rejected, never coerced with str().
        self.assertEqual(json.loads(cases[5]["body"])["title"], 12)
        self.assertEqual(cases[5]["error"], write_parity.TITLE_TYPE_ERROR)
        self.assertEqual(
            len(json.loads(cases[6]["body"])["description"]),
            write_parity.DESCRIPTION_LIMIT + 1,
        )
        self.assertEqual(cases[6]["error"], write_parity.DESCRIPTION_ERROR)
        self.assertEqual(
            json.loads(cases[7]["body"])["card_id"], write_parity.UNKNOWN_CARD
        )
        self.assertEqual(cases[7]["error"], write_parity.UNKNOWN_CARD_ERROR)

    def test_only_the_first_edit_of_a_card_asserts_its_timestamp_bump(self):
        cases = write_parity.edit_cases(WRITE_CARD3)
        self.assertEqual(
            [case["name"] for case in cases if case.get("bumps")],
            ["edit_title", "edit_footer_preserved"],
        )
        self.assertEqual(cases[0]["bumps"], [WRITE_CARD3])
        self.assertEqual(cases[3]["bumps"], [write_parity.FOOTER_CARD])

    def test_every_rejection_must_not_write(self):
        cases = write_parity.edit_cases(WRITE_CARD3)
        self.assertEqual(
            [case["name"] for case in cases if case.get("no_write")],
            [
                "edit_no_fields",
                "edit_title_not_a_string",
                "edit_description_too_long",
                "edit_unknown_card",
                "edit_cross_origin",
            ],
        )
        # Fixture ids are deterministic and timestamps are masked by normalize,
        # so a real edit needs no mask of its own: title/description stay exact.
        self.assertFalse(any(case.get("mask") for case in cases))
        self.assertEqual(cases[-1]["origin"], "http://evil.example")
        self.assertEqual(json.loads(cases[-1]["body"])["title"], "Cross origin")


class TestWriteEditRowChecks(unittest.TestCase):
    """The raw-row checks the masked diff cannot see: the footer and the bump."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        fixture = capture_goldens.build_fixture(root / "fixture")
        self.board_id = fixture["board_id"]
        columns = fixture["board"].board_snapshot(self.board_id)["columns"]
        self.doing = {column["name"]: column["id"] for column in columns}["Doing"]
        fixture["board"].close()
        source = root / "fixture" / "board.sqlite3"
        self.left = root / "python" / "board.sqlite3"
        self.right = root / "rust" / "board.sqlite3"
        write_parity.clone_db(source, self.left)
        write_parity.clone_db(source, self.right)

    def _seed(self):
        write_parity.seed_footer_card(self.left, self.board_id, self.doing)
        write_parity.seed_footer_card(self.right, self.board_id, self.doing)

    def _set_description(self, db: Path, description: str) -> None:
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "UPDATE cards SET description = ? WHERE id = ?",
                (description, write_parity.FOOTER_CARD),
            )
            conn.commit()
        finally:
            conn.close()

    def test_the_footer_card_is_seeded_into_both_clones(self):
        self._seed()
        seeded = f"refer to the plan\n\n{write_parity.FOOTER_TAG}"
        for db in (self.left, self.right):
            self.assertEqual(
                write_parity.read_description(db, write_parity.FOOTER_CARD), seeded
            )
            self.assertEqual(
                write_parity.read_updated_at(db)[write_parity.FOOTER_CARD],
                capture_goldens.FIXED_NOW,
            )
        # Not edited yet, so the post-edit expectation is not met.
        self.assertTrue(write_parity.footer_rows(self.left, self.right))

    def test_footer_rows_compares_the_stored_footer_on_both_sides(self):
        self._seed()
        for db in (self.left, self.right):
            self._set_description(
                db, f"{write_parity.FOOTER_BODY}\n\n{write_parity.FOOTER_TAG}"
            )
        self.assertEqual(write_parity.footer_rows(self.left, self.right), [])
        # A dropped footer on one side is exactly the diff the case exists for.
        self._set_description(self.right, write_parity.FOOTER_BODY)
        diffs = write_parity.footer_rows(self.left, self.right)
        self.assertEqual(len(diffs), 1, diffs)
        self.assertIn("rust description", diffs[0])

    def test_the_footer_edit_response_must_name_the_session(self):
        body = {
            "ok": True,
            "card": {"description": write_parity.FOOTER_BODY},
            "runs": [
                {
                    "session_id": check_parity.ID_MASK,
                    "kind": "session",
                    "status": "attached",
                    "active": False,
                }
            ],
            "workspace": None,
        }
        self.assertEqual(write_parity.footer_session_entry({"body": body}), [])
        for mutated, needle in (
            ({"runs": []}, "$.runs"),
            ({"card": {"description": "refer to the plan"}}, "$.card.description"),
        ):
            with self.subTest(mutated=mutated):
                diffs = write_parity.footer_session_entry(
                    {"body": {**body, **mutated}}
                )
                self.assertTrue(diffs)
                self.assertIn(needle, diffs[0])


class TestWriteEditTimestampBumps(unittest.TestCase):
    def test_a_missing_bump_is_a_diff_for_both_sides(self):
        was = {WRITE_CARD: "2026-01-01T00:00:00Z", WRITE_CARD2: "2026-01-01T00:00:00Z"}
        diffs = write_parity.diff_bumps((was, was), (was, was), [WRITE_CARD])
        self.assertEqual(len(diffs), 2, diffs)
        self.assertTrue(diffs[0].startswith("python "), diffs)
        self.assertTrue(diffs[1].startswith("rust "), diffs)
        self.assertIn("updated_at was not bumped", diffs[0])

    def test_a_bumped_card_and_untouched_siblings_are_ok(self):
        was = {WRITE_CARD: "2026-01-01T00:00:00Z", WRITE_CARD2: "2026-01-01T00:00:00Z"}
        now = {WRITE_CARD: "2026-12-14T10:00:00Z", WRITE_CARD2: "2026-01-01T00:00:00Z"}
        self.assertEqual(write_parity.diff_bumps((was, was), (now, now), [WRITE_CARD]), [])

    def test_a_sibling_that_changes_is_a_diff(self):
        was = {WRITE_CARD: "2026-01-01T00:00:00Z", WRITE_CARD2: "2026-01-01T00:00:00Z"}
        now = {WRITE_CARD: "2026-12-14T10:00:00Z", WRITE_CARD2: "2026-12-14T10:00:00Z"}
        diffs = write_parity.diff_bumps((was, was), (now, now), [WRITE_CARD])
        self.assertEqual(len(diffs), 2, diffs)
        self.assertIn("updated_at changed", diffs[0])


class TestWriteCreateMasking(unittest.TestCase):
    def _body(self, card_id="1797216681467680619", label_id="1700000000000000009"):
        return {
            "ok": True,
            "card": {
                "id": card_id,
                "title": "Labeled card",
                "description": "hello **parity**",
                "comment_count": 0,
                "list_id": TODO_LIST,
                "list_name": "To-Do",
                "position": 65536.0,
                "index": card_id[-4:],
                "done": False,
                "has_session": False,
                "session_id": None,
                "labels": [{"id": label_id, "title": "bug", "color": "ff0000"}],
                "body_html": "<p>hello <strong>parity</strong></p>",
                "comments": [],
                "checklists": [],
                "attachments": [],
                "blocked_by": [],
                "blocks": [],
                "active": None,
                "last_run_status": None,
            },
        }

    def test_only_ids_are_masked(self):
        body = write_parity.mask_created_card(check_parity.normalize(self._body()))
        card = body["card"]
        self.assertEqual(card["id"], check_parity.ID_MASK)
        self.assertEqual(card["index"], check_parity.ID_MASK)
        self.assertEqual(card["labels"][0]["id"], check_parity.ID_MASK)
        # Everything a create must get right stays exact.
        self.assertEqual(card["title"], "Labeled card")
        self.assertEqual(card["description"], "hello **parity**")
        self.assertEqual(card["list_id"], TODO_LIST)
        self.assertEqual(card["list_name"], "To-Do")
        self.assertEqual(card["position"], 65536.0)
        self.assertEqual(card["body_html"], "<p>hello <strong>parity</strong></p>")
        self.assertEqual(card["comment_count"], 0)
        self.assertEqual(card["labels"][0]["title"], "bug")
        self.assertEqual(card["labels"][0]["color"], "ff0000")

    def test_generated_ids_are_not_a_diff(self):
        left = write_parity.mask_created_card(check_parity.normalize(self._body()))
        right = write_parity.mask_created_card(
            check_parity.normalize(
                self._body(
                    card_id="1797216681470407156",
                    label_id="1797216681476605518",
                )
            )
        )
        self.assertEqual(check_parity.compare(left, right), [])

    def test_a_changed_field_is_still_a_diff(self):
        left = write_parity.mask_created_card(check_parity.normalize(self._body()))
        mutated = self._body()
        mutated["card"]["body_html"] = "<p>different</p>"
        right = write_parity.mask_created_card(check_parity.normalize(mutated))
        diffs = check_parity.compare(left, right)
        self.assertTrue(any("body_html" in line for line in diffs), diffs)

    def test_non_card_bodies_are_untouched(self):
        error = {"error": "labels must be a list"}
        self.assertEqual(write_parity.mask_created_card(error), error)
        self.assertIsNone(write_parity.mask_created_card(None))


class TestWriteParityRows(unittest.TestCase):
    def _row(self, **overrides) -> dict:
        row = {
            "seq": 3,
            "id": "1700000000000000010",
            "card_id": WRITE_CARD,
            "body_text": "hello",
            "body_raw": "hello",
            "author_kind": "human",
            "author_username": "you",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        row.update(overrides)
        return row

    def test_normalize_row_masks_only_ids_and_timestamps(self):
        masked = write_parity.normalize_row(self._row())
        self.assertEqual(set(masked), set(write_parity.COMMENT_COLUMNS))
        self.assertEqual(masked["id"], check_parity.ID_MASK)
        self.assertEqual(masked["created_at"], "<timestamp>")
        self.assertEqual(masked["updated_at"], "<timestamp>")
        self.assertEqual(masked["body_text"], "hello")
        self.assertEqual(masked["author_kind"], "human")
        self.assertEqual(masked["seq"], 3)

    def test_new_ids_and_timestamps_are_not_a_diff(self):
        left = (3, [write_parity.normalize_row(self._row())])
        right = (
            3,
            [
                write_parity.normalize_row(
                    self._row(
                        id="1700000000000000099",
                        created_at="2026-02-02T03:04:05Z",
                        updated_at="2026-02-02T03:04:05Z",
                    )
                )
            ],
        )
        self.assertEqual(write_parity.diff_comments(left, right), [])

    def test_changed_body_or_count_is_a_diff(self):
        base = (3, [write_parity.normalize_row(self._row())])
        changed = (
            3,
            [write_parity.normalize_row(self._row(body_text="hi", body_raw="hi"))],
        )
        self.assertTrue(write_parity.diff_comments(base, changed))
        self.assertTrue(
            any("row count" in line for line in write_parity.diff_comments(base, (2, [])))
        )


class TestWriteParityCardRows(unittest.TestCase):
    def _card(self, **overrides) -> dict:
        row = {
            "id": WRITE_CARD,
            "board_id": "1700000000000000001",
            "list_id": "1700000000000000002",
            "title": "First card",
            "description": "hello **world**",
            "position": 65536.0,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        row.update(overrides)
        return row

    def test_normalize_card_row_masks_only_updated_at(self):
        masked = write_parity.normalize_card_row(self._card())
        self.assertEqual(set(masked), set(write_parity.CARD_COLUMNS))
        self.assertEqual(masked["updated_at"], check_parity.TIMESTAMP_MASK)
        # Everything a move must not touch stays exact, ids included.
        self.assertEqual(masked["created_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(masked["title"], "First card")
        self.assertEqual(masked["position"], 65536.0)

    def test_moved_list_or_position_is_a_diff(self):
        left = (3, [write_parity.normalize_card_row(self._card())])
        same = (
            3,
            [
                write_parity.normalize_card_row(
                    self._card(updated_at="2026-02-02T03:04:05Z")
                )
            ],
        )
        self.assertEqual(write_parity.diff_state("cards", left, same), [])
        for changed in (
            self._card(list_id="1700000000000000003"),
            self._card(position=1.5),
            self._card(title="Renamed"),
        ):
            with self.subTest(changed=changed):
                diffs = write_parity.diff_state(
                    "cards", left, (3, [write_parity.normalize_card_row(changed)])
                )
                self.assertTrue(diffs)
        self.assertTrue(
            any(
                "cards row count" in line
                for line in write_parity.diff_state("cards", left, (2, []))
            )
        )


class TestWriteCreateRows(unittest.TestCase):
    def _card(self, **overrides) -> dict:
        row = {
            "id": "1797216681467680619",
            "board_id": BOARD_ID,
            "list_id": TODO_LIST,
            "title": "Labeled card",
            "description": "hello **parity**",
            "position": 65536.0,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        row.update(overrides)
        return row

    def _label(self, **overrides) -> dict:
        row = {
            "card_id": "1797216681467680619",
            "label_id": "1700000000000000009",
            "created_at": "2026-01-01T00:00:00Z",
            "card_title": "Labeled card",
            "label_title": "bug",
        }
        row.update(overrides)
        return row

    def test_normalize_created_card_row_masks_id_and_timestamps(self):
        masked = write_parity.normalize_created_card_row(self._card())
        self.assertEqual(set(masked), set(write_parity.CARD_COLUMNS))
        self.assertEqual(masked["id"], check_parity.ID_MASK)
        self.assertEqual(masked["created_at"], check_parity.TIMESTAMP_MASK)
        self.assertEqual(masked["updated_at"], check_parity.TIMESTAMP_MASK)
        self.assertEqual(masked["title"], "Labeled card")
        self.assertEqual(masked["position"], 65536.0)

    def test_new_ids_and_timestamps_are_not_a_diff(self):
        left = {
            "created_cards": (1, [write_parity.normalize_created_card_row(self._card())])
        }
        right = {
            "created_cards": (
                1,
                [
                    write_parity.normalize_created_card_row(
                        self._card(
                            id="1797216681470407156",
                            created_at="2026-02-02T03:04:05Z",
                            updated_at="2026-02-02T03:04:05Z",
                        )
                    )
                ],
            )
        }
        self.assertEqual(write_parity.diff_tables(left, right), [])

    def test_a_changed_card_row_is_a_diff(self):
        left = {
            "created_cards": (1, [write_parity.normalize_created_card_row(self._card())])
        }
        for changed in (
            self._card(title="Renamed"),
            self._card(list_id=DOING_LIST),
            self._card(position=65537.0),
            self._card(description="other"),
        ):
            with self.subTest(changed=changed):
                right = {
                    "created_cards": (1, [write_parity.normalize_created_card_row(changed)])
                }
                self.assertTrue(write_parity.diff_tables(left, right))
        self.assertTrue(
            any(
                "created_cards row count" in line
                for line in write_parity.diff_tables(left, {"created_cards": (2, [])})
            )
        )

    def test_card_label_rows_keep_the_joined_titles(self):
        masked = write_parity.normalize_card_label_row(self._label())
        self.assertEqual(masked["card_id"], check_parity.ID_MASK)
        self.assertEqual(masked["label_id"], check_parity.ID_MASK)
        self.assertEqual(masked["created_at"], check_parity.TIMESTAMP_MASK)
        self.assertEqual(masked["card_title"], "Labeled card")
        self.assertEqual(masked["label_title"], "bug")
        # A different card/label pair is a real diff, not masked away.
        left = {"card_labels": (1, [masked])}
        right = {
            "card_labels": (
                1,
                [write_parity.normalize_card_label_row(self._label(label_title="ai"))],
            )
        }
        self.assertTrue(write_parity.diff_tables(left, right))


BUG_LABEL = "1700000000000000009"
TRIGGER_LABEL_ID = "1700000000000000004"
LABEL_NAMES = [
    "add_existing_label",
    "add_new_label",
    "remove_label",
    "edit_label_title_color",
    "edit_missing_label_id",
    "edit_no_fields",
    "bad_action",
    "bridge_managed_label",
    "unknown_label_id",
    "delete_label",
    "label_cross_origin",
]


class TestWriteLabelCases(unittest.TestCase):
    def _labels(self):
        return write_parity.label_cases(WRITE_CARD3, BUG_LABEL, TRIGGER_LABEL_ID)

    def test_cases_are_the_eleven_label_requests(self):
        cases = self._labels()
        self.assertEqual([case["name"] for case in cases], LABEL_NAMES)
        self.assertEqual({case["path"] for case in cases}, {"/api/kanban/labels"})
        self.assertEqual(
            [case["expect"] for case in cases],
            [200, 200, 200, 200, 400, 400, 400, 400, 404, 200, 403],
        )

    def test_every_label_write_names_the_third_card(self):
        # The one fixture card no move enqueued: its envelope keeps `runs: []`.
        for name in (
            "add_existing_label",
            "add_new_label",
            "remove_label",
            "bad_action",
            "label_cross_origin",
        ):
            case = next(item for item in self._labels() if item["name"] == name)
            self.assertEqual(json.loads(case["body"])["card_id"], WRITE_CARD3)
        remove = json.loads(self._labels()[2]["body"])
        self.assertEqual(remove, {"card_id": WRITE_CARD3, "title": "bug", "action": "remove"})

    def test_only_the_auto_created_label_response_masks_ids(self):
        # `urgent` is minted per backend; every other answer echoes fixture ids.
        cases = self._labels()
        self.assertIs(cases[1]["mask"], write_parity.mask_label_ids)
        # ... and `remove_label` answers with the same minted label still attached.
        self.assertIs(cases[2]["mask"], write_parity.mask_label_ids)
        self.assertFalse(
            any(case.get("mask") for case in cases[:1] + cases[3:])
        )

    def test_edit_and_delete_name_the_fixture_label_by_id(self):
        cases = {case["name"]: json.loads(case["body"]) for case in self._labels()}
        for name in ("edit_label_title_color", "delete_label"):
            self.assertEqual(cases[name]["label_id"], BUG_LABEL)
        self.assertEqual(cases["edit_label_title_color"]["action"], "edit")
        self.assertEqual(cases["edit_label_title_color"]["title"], "defect")
        self.assertEqual(cases["edit_label_title_color"]["color"], "#112233")
        self.assertEqual(cases["delete_label"], {"action": "delete", "label_id": BUG_LABEL})

    def test_every_rejection_and_the_cross_origin_probe_must_not_write(self):
        cases = self._labels()
        rejected = [case for case in cases if case["expect"] != 200]
        self.assertEqual(len(rejected), 6)
        for case in rejected:
            self.assertTrue(case["no_write"], case["name"])
        self.assertEqual(rejected[-1]["origin"], "http://evil.example")
        self.assertEqual(json.loads(rejected[-1]["body"])["title"], "cross")

    def test_the_error_contract(self):
        errors = {
            case["name"]: case["error"] for case in self._labels() if case.get("error")
        }
        self.assertEqual(
            errors,
            {
                "edit_missing_label_id": "label_id is required",
                "edit_no_fields": "title or color is required",
                "bad_action": "action must be 'add' or 'remove'",
                "bridge_managed_label": write_parity.BRIDGE_LABEL_ERROR,
                "unknown_label_id": write_parity.UNKNOWN_LABEL_ERROR,
            },
        )
        bridge = json.loads(
            next(
                case for case in self._labels() if case["name"] == "bridge_managed_label"
            )["body"]
        )
        # The fixture trigger label: the bridge owns it, so a rename is refused.
        self.assertEqual(bridge["label_id"], TRIGGER_LABEL_ID)
        self.assertEqual(bridge["title"], "renamed")


class TestWriteLabelMasking(unittest.TestCase):
    def _body(self, label_ids=("1700000000000000009", "1797216681476605518")):
        return {
            "ok": True,
            "card": {
                "id": WRITE_CARD3,
                "index": WRITE_CARD3[-4:],
                "title": "Both fields",
                "labels": [
                    {"id": label_ids[0], "title": "bug", "color": "ff0000"},
                    {"id": label_ids[1], "title": "urgent", "color": "#00ff00"},
                ],
            },
            "runs": [],
            "workspace": None,
        }

    def test_only_the_label_ids_are_masked(self):
        body = write_parity.mask_label_ids(check_parity.normalize(self._body()))
        card = body["card"]
        self.assertEqual(
            [label["id"] for label in card["labels"]],
            [check_parity.ID_MASK, check_parity.ID_MASK],
        )
        # The card is a fixture row and every title/color is exact.
        self.assertEqual(card["id"], WRITE_CARD3)
        self.assertEqual(card["index"], WRITE_CARD3[-4:])
        self.assertEqual(card["title"], "Both fields")
        self.assertEqual(
            [(label["title"], label["color"]) for label in card["labels"]],
            [("bug", "ff0000"), ("urgent", "#00ff00")],
        )
        self.assertEqual(body["runs"], [])
        self.assertIsNone(body["workspace"])

    def test_a_minted_label_id_is_not_a_diff(self):
        left = write_parity.mask_label_ids(check_parity.normalize(self._body()))
        right = write_parity.mask_label_ids(
            check_parity.normalize(
                self._body(("1700000000000000009", "1797222563930358000"))
            )
        )
        self.assertEqual(check_parity.compare(left, right), [])

    def test_a_changed_title_or_color_is_still_a_diff(self):
        left = write_parity.mask_label_ids(check_parity.normalize(self._body()))
        for mutate in (
            lambda card: card["labels"][1].update(color="#123456"),
            lambda card: card["labels"][1].update(title="urgent2"),
            lambda card: card["labels"].pop(),
        ):
            mutated = self._body()
            mutate(mutated["card"])
            right = write_parity.mask_label_ids(check_parity.normalize(mutated))
            self.assertTrue(check_parity.compare(left, right))

    def test_non_card_bodies_are_untouched(self):
        error = {"error": "label_id is required"}
        self.assertEqual(write_parity.mask_label_ids(error), error)
        self.assertIsNone(write_parity.mask_label_ids(None))


class TestWriteLabelRows(unittest.TestCase):
    def _row(self, **overrides) -> dict:
        row = {
            "id": BUG_LABEL,
            "board_id": BOARD_ID,
            "title": "bug",
            "color": "ff0000",
            "position": 196608.0,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        row.update(overrides)
        return row

    def test_normalize_label_row_masks_only_ids_and_timestamps(self):
        masked = write_parity.normalize_label_row(self._row())
        self.assertEqual(set(masked), set(write_parity.LABEL_COLUMNS))
        self.assertEqual(masked["id"], check_parity.ID_MASK)
        self.assertEqual(masked["created_at"], check_parity.TIMESTAMP_MASK)
        self.assertEqual(masked["updated_at"], check_parity.TIMESTAMP_MASK)
        self.assertEqual(masked["board_id"], BOARD_ID)
        self.assertEqual((masked["title"], masked["color"]), ("bug", "ff0000"))
        self.assertEqual(masked["position"], 196608.0)

    def test_a_minted_id_and_a_bumped_stamp_are_not_a_diff(self):
        left = (2, [write_parity.normalize_label_row(self._row())])
        right = (
            2,
            [
                write_parity.normalize_label_row(
                    self._row(
                        id="1797222563930358000",
                        updated_at="2026-12-14T10:00:00Z",
                    )
                )
            ],
        )
        self.assertEqual(write_parity.diff_state("labels", left, right), [])

    def test_a_changed_title_color_or_position_is_a_diff(self):
        left = (2, [write_parity.normalize_label_row(self._row())])
        for changed in (
            self._row(title="defect"),
            self._row(color="#112233"),
            self._row(position=131072.0),
        ):
            with self.subTest(changed=changed):
                self.assertTrue(
                    write_parity.diff_state(
                        "labels", left, (2, [write_parity.normalize_label_row(changed)])
                    )
                )
        self.assertTrue(
            any(
                "labels row count" in line
                for line in write_parity.diff_state("labels", left, (1, []))
            )
        )


class TestWriteLinkCases(unittest.TestCase):
    def test_cases_are_the_ten_link_requests(self):
        cases = write_parity.link_cases(
            WRITE_CARD3, WRITE_CARD, write_parity.FOREIGN_CARD
        )
        self.assertEqual(
            [case["name"] for case in cases],
            [
                "add_blocker",
                "remove_blocker",
                "self_link",
                "cross_board",
                "add_cycle_first",
                "cycle_rejected",
                "link_unknown_card",
                "missing_action",
                "invalid_action",
                "link_cross_origin",
            ],
        )
        self.assertEqual({case["path"] for case in cases}, {"/api/kanban/links"})
        self.assertEqual(
            [case["expect"] for case in cases],
            [200, 200, 409, 409, 200, 409, 404, 400, 400, 403],
        )
        self.assertEqual(
            json.loads(cases[0]["body"]),
            {"card_id": WRITE_CARD3, "blocker_id": WRITE_CARD, "action": "add"},
        )
        self.assertEqual(json.loads(cases[1]["body"])["action"], "remove")
        # A card cannot block itself, and a foreign card is a 409, not a 404.
        self.assertEqual(
            json.loads(cases[2]["body"])["blocker_id"], WRITE_CARD3
        )
        self.assertEqual(cases[2]["error"], write_parity.SELF_LINK_ERROR)
        self.assertEqual(
            json.loads(cases[3]["body"])["blocker_id"], write_parity.FOREIGN_CARD
        )
        self.assertEqual(cases[3]["error"], write_parity.CROSS_BOARD_ERROR)
        # A blocks B, then B blocks A: the second add is the cycle.
        self.assertEqual(
            json.loads(cases[4]["body"]),
            {"card_id": WRITE_CARD3, "blocker_id": WRITE_CARD, "action": "add"},
        )
        self.assertEqual(
            json.loads(cases[5]["body"]),
            {"card_id": WRITE_CARD, "blocker_id": WRITE_CARD3, "action": "add"},
        )
        self.assertEqual(cases[5]["error"], write_parity.CYCLE_ERROR)
        self.assertEqual(
            json.loads(cases[6]["body"])["card_id"], write_parity.UNKNOWN_CARD
        )
        self.assertEqual(cases[6]["error"], write_parity.UNKNOWN_LINK_ERROR)
        # Python's exact shape: a missing and a bad action are the same 400.
        self.assertNotIn("action", json.loads(cases[7]["body"]))
        self.assertEqual(json.loads(cases[8]["body"])["action"], "frobnicate")
        for case in (cases[7], cases[8]):
            self.assertEqual(case["error"], write_parity.LINK_ERROR)

    def test_every_rejection_must_not_write(self):
        cases = write_parity.link_cases(
            WRITE_CARD3, WRITE_CARD, write_parity.FOREIGN_CARD
        )
        self.assertEqual(
            [case["name"] for case in cases if case.get("no_write")],
            [
                "self_link",
                "cross_board",
                "cycle_rejected",
                "link_unknown_card",
                "missing_action",
                "invalid_action",
                "link_cross_origin",
            ],
        )
        # The three 200s answer with the refreshed card, so they diffuse labels.
        self.assertEqual(
            [case["name"] for case in cases if case.get("mask")],
            ["add_blocker", "remove_blocker", "add_cycle_first"],
        )
        self.assertEqual(cases[-1]["origin"], "http://evil.example")


class TestWriteLinkRows(unittest.TestCase):
    def _row(self, **overrides) -> dict:
        row = {
            "blocker_id": WRITE_CARD,
            "blocked_id": WRITE_CARD3,
            "created_at": "2026-01-01T00:00:00Z",
        }
        row.update(overrides)
        return row

    def test_normalize_card_link_row_masks_only_created_at(self):
        masked = write_parity.normalize_card_link_row(self._row())
        self.assertEqual(set(masked), set(write_parity.LINK_COLUMNS))
        self.assertEqual(masked["created_at"], check_parity.TIMESTAMP_MASK)
        # Both endpoints stay exact: linking never mints a card id.
        self.assertEqual(masked["blocker_id"], WRITE_CARD)
        self.assertEqual(masked["blocked_id"], WRITE_CARD3)

    def test_a_new_stamp_is_not_a_diff_but_a_rewired_edge_is(self):
        left = (1, [write_parity.normalize_card_link_row(self._row())])
        same = (
            1,
            [
                write_parity.normalize_card_link_row(
                    self._row(created_at="2026-12-14T10:00:00Z")
                )
            ],
        )
        self.assertEqual(write_parity.diff_state("card_links", left, same), [])
        reversed_edge = (
            1,
            [
                write_parity.normalize_card_link_row(
                    self._row(blocker_id=WRITE_CARD3, blocked_id=WRITE_CARD)
                )
            ],
        )
        self.assertTrue(write_parity.diff_state("card_links", left, reversed_edge))
        self.assertTrue(
            any(
                "card_links row count" in line
                for line in write_parity.diff_state("card_links", left, (0, []))
            )
        )


class TestWriteAttachmentCases(unittest.TestCase):
    def _cases(self):
        return write_parity.attachment_cases(WRITE_CARD3)

    def test_cases_are_the_eight_upload_requests(self):
        cases = self._cases()
        self.assertEqual(
            [case["name"] for case in cases],
            [
                "upload_png",
                "upload_binary",
                "upload_extensionless",
                "upload_second_paste",
                "oversize_upload",
                "upload_missing_name",
                "upload_missing_data",
                "upload_unknown_card",
                "upload_cross_origin",
            ],
        )
        self.assertEqual(
            {case["path"].split("?")[0] for case in cases},
            {"/api/kanban/attachments"},
        )
        self.assertEqual(
            [case["expect"] for case in cases],
            [200, 200, 200, 200, 413, 400, 400, 400, 403],
        )

    def test_every_upload_names_the_card_in_the_query_string(self):
        # The route takes both fields from the query, never from the body.
        cases = self._cases()
        self.assertEqual(
            [urllib.parse.parse_qs(case["path"].split("?", 1)[1])["card_id"] for case in cases],
            [[WRITE_CARD3]] * 7
            + [[write_parity.UNKNOWN_CARD], [WRITE_CARD3]],
        )
        self.assertEqual(cases[0]["body"], write_parity.PNG_BYTES)

    def test_each_upload_carries_its_own_content_type(self):
        cases = self._cases()
        self.assertEqual(
            [case["content_type"] for case in cases],
            [
                "image/png",
                "application/octet-stream",
                "text/plain",
                "text/plain",
                "application/octet-stream",
                "image/png",
                "text/plain",
                "image/png",
                "image/png",
            ],
        )
        self.assertEqual(
            urllib.parse.parse_qs(cases[2]["path"].split("?", 1)[1])["name"],
            ["paste"],
        )

    def test_only_real_uploads_mask_the_minted_id(self):
        cases = self._cases()
        self.assertEqual(
            [case["name"] for case in cases if case.get("mask")],
            [
                "upload_png",
                "upload_binary",
                "upload_extensionless",
                "upload_second_paste",
            ],
        )
        self.assertFalse(any(case.get("mask") for case in cases[4:]))

    def test_the_oversize_case_declares_the_cap_and_sends_no_body(self):
        case = self._cases()[4]
        # Only the declared length crosses the wire: Python rejects on it alone
        # and a real body would abort the client with a broken pipe.
        self.assertEqual(case["declared_length"], write_parity.ATTACHMENT_LIMIT + 1)
        self.assertEqual(case["body"], b"")
        self.assertEqual(case["error"], write_parity.OVERSIZE_ERROR)
        self.assertIn(str(write_parity.ATTACHMENT_LIMIT), case["error"])
        self.assertFalse(any(item.get("declared_length") for item in self._cases()[:4]))

    def test_every_rejection_must_not_write(self):
        cases = self._cases()
        self.assertEqual(
            [case["name"] for case in cases if case.get("no_write")],
            [
                "oversize_upload",
                "upload_missing_name",
                "upload_missing_data",
                "upload_unknown_card",
                "upload_cross_origin",
            ],
        )
        missing_name = cases[5]
        self.assertEqual(
            urllib.parse.parse_qs(missing_name["path"].split("?", 1)[1]),
            {"card_id": [WRITE_CARD3]},
        )
        self.assertEqual(cases[6]["body"], b"")
        self.assertIn(write_parity.UNKNOWN_CARD, cases[7]["path"])
        self.assertEqual(cases[8]["origin"], "http://evil.example")
        self.assertEqual(cases[8]["error"], write_parity.CROSS_ORIGIN_ERROR)


class TestWriteAttachmentMasking(unittest.TestCase):
    def _body(self, attachment_id="1797216681467680619"):
        return {
            "ok": True,
            "attachment": {
                "id": attachment_id,
                "name": "shot.png",
                "is_image": True,
                "size_bytes": 70,
                "url": f"/api/kanban/attachment?id={attachment_id}",
            },
        }

    def test_only_the_id_and_the_url_id_are_masked(self):
        body = write_parity.mask_attachment(check_parity.normalize(self._body()))
        attachment = body["attachment"]
        self.assertEqual(attachment["id"], check_parity.ID_MASK)
        self.assertEqual(
            attachment["url"], f"/api/kanban/attachment?id={check_parity.ID_MASK}"
        )
        # Everything an upload must get right stays exact.
        self.assertEqual(attachment["name"], "shot.png")
        self.assertIs(attachment["is_image"], True)
        self.assertEqual(attachment["size_bytes"], 70)
        self.assertIs(body["ok"], True)

    def test_a_minted_id_is_not_a_diff(self):
        left = write_parity.mask_attachment(check_parity.normalize(self._body()))
        right = write_parity.mask_attachment(
            check_parity.normalize(self._body("1797216681470407156"))
        )
        self.assertEqual(check_parity.compare(left, right), [])

    def test_a_changed_name_size_or_type_is_still_a_diff(self):
        left = write_parity.mask_attachment(check_parity.normalize(self._body()))
        for mutate in (
            lambda item: item["attachment"].update(name="shot.jpg"),
            lambda item: item["attachment"].update(size_bytes=71),
            lambda item: item["attachment"].update(is_image=False),
        ):
            mutated = self._body()
            mutate(mutated)
            right = write_parity.mask_attachment(check_parity.normalize(mutated))
            self.assertTrue(check_parity.compare(left, right))

    def test_non_attachment_bodies_are_untouched(self):
        error = {"error": "card_id, name and file data are required"}
        self.assertEqual(write_parity.mask_attachment(error), error)
        self.assertIsNone(write_parity.mask_attachment(None))


class TestWriteAttachmentRows(unittest.TestCase):
    def _row(self, **overrides) -> dict:
        row = {
            "id": "1797216681467680619",
            "card_id": WRITE_CARD3,
            "name": "shot.png",
            "kind": "file",
            "url": "",
            "mime_type": "image/png",
            "size_bytes": 70,
            "storage_path": "/tmp/run/python/attachments/17/1797216681467680619",
            "created_at": "2026-01-01T00:00:00Z",
        }
        row.update(overrides)
        return row

    def test_normalize_attachment_row_masks_only_the_volatile_columns(self):
        masked = write_parity.normalize_attachment_row(self._row())
        self.assertEqual(set(masked), set(write_parity.ATTACHMENT_COLUMNS))
        self.assertEqual(masked["id"], check_parity.ID_MASK)
        self.assertEqual(masked["storage_path"], write_parity.STORAGE_PATH_MASK)
        self.assertEqual(masked["created_at"], check_parity.TIMESTAMP_MASK)
        self.assertEqual(masked["card_id"], WRITE_CARD3)
        self.assertEqual(
            (masked["name"], masked["kind"], masked["mime_type"], masked["size_bytes"]),
            ("shot.png", "file", "image/png", 70),
        )

    def test_a_storage_path_outside_the_layout_is_not_masked_away(self):
        # Both sides must point at `<attachments>/<id[:2]>/<id>`: a path that
        # breaks the layout keeps its raw shape so the diff can name it.
        for path in (
            "17/shot.png",
            "/tmp/run/python/attachments/1797216681467680619",
            "/tmp/run/python/elsewhere/17/1797216681467680619",
        ):
            with self.subTest(path=path):
                masked = write_parity.normalize_attachment_row(
                    self._row(storage_path=path)
                )
                self.assertNotEqual(masked["storage_path"], write_parity.STORAGE_PATH_MASK)
                self.assertTrue(
                    any(
                        "storage_path" in line
                        for line in write_parity.diff_state(
                            "attachments",
                            (4, [write_parity.normalize_attachment_row(self._row())]),
                            (4, [masked]),
                        )
                    )
                )

    def test_a_minted_id_and_a_bumped_stamp_are_not_a_diff(self):
        left = (4, [write_parity.normalize_attachment_row(self._row())])
        right = (
            4,
            [
                write_parity.normalize_attachment_row(
                    self._row(
                        id="1797216681470407156",
                        storage_path="/tmp/run/python/attachments/17/1797216681470407156",
                        created_at="2026-12-14T10:00:00Z",
                    )
                )
            ],
        )
        self.assertEqual(write_parity.diff_state("attachments", left, right), [])

    def test_a_changed_name_type_size_or_path_is_a_diff(self):
        left = (4, [write_parity.normalize_attachment_row(self._row())])
        for changed in (
            self._row(name="shot.jpg"),
            self._row(mime_type="application/octet-stream"),
            self._row(size_bytes=71),
            self._row(kind="link"),
            self._row(storage_path="17/shot.png"),
        ):
            with self.subTest(changed=changed):
                self.assertTrue(
                    write_parity.diff_state(
                        "attachments",
                        left,
                        (4, [write_parity.normalize_attachment_row(changed)]),
                    )
                )
        self.assertTrue(
            any(
                "attachments row count" in line
                for line in write_parity.diff_state("attachments", left, (3, []))
            )
        )

    def test_the_id_inside_a_url_is_masked_too(self):
        # Stored link rows carry the id in `url`; it must not become a diff.
        left = write_parity.normalize_attachment_row(
            self._row(url="/api/kanban/attachment?id=1797216681467680619")
        )
        right = write_parity.normalize_attachment_row(
            self._row(
                id="1797216681470407156",
                url="/api/kanban/attachment?id=1797216681470407156",
            )
        )
        self.assertEqual(left["url"], right["url"])
        self.assertIn(check_parity.ID_MASK, left["url"])

    def test_storage_paths_must_be_absolute_and_point_at_the_file(self):
        attachment_id = "1797216681467680619"
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "board.sqlite3"
            conn = sqlite3.connect(str(db))
            conn.execute(
                "CREATE TABLE attachments (id TEXT, card_id TEXT, name TEXT, storage_path TEXT)"
            )
            conn.execute(
                "INSERT INTO attachments VALUES (?, ?, ?, ?)",
                (
                    attachment_id,
                    WRITE_CARD3,
                    "shot.png",
                    f"/tmp/run/python/attachments/{attachment_id[:2]}/{attachment_id}",
                ),
            )
            conn.commit()
            conn.close()
            self.assertEqual(write_parity.attachment_storage_paths(db, db), [])
            for broken in (
                f"{attachment_id[:2]}/{attachment_id}",
                f"/tmp/run/python/{attachment_id[:2]}/{attachment_id}",
                f"/tmp/run/python/attachments/{attachment_id}",
            ):
                with self.subTest(path=broken):
                    conn = sqlite3.connect(str(db))
                    conn.execute(
                        "UPDATE attachments SET storage_path = ?", (broken,)
                    )
                    conn.commit()
                    conn.close()
                    diffs = write_parity.attachment_storage_paths(db, db)
                    self.assertTrue(diffs)
                    self.assertIn("storage_path", "\n".join(diffs))


class TestWriteAttachmentFiles(unittest.TestCase):
    def test_a_missing_attachments_dir_scans_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                write_parity.scan_attachment_files(Path(tmp) / "attachments"), []
            )

    def test_files_are_read_as_hash_mode_dirs_and_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "attachments"
            directory.mkdir()
            directory.chmod(0o700)
            path = directory / "ab" / "abcdef"
            path.parent.mkdir()
            path.parent.chmod(0o700)
            path.write_bytes(write_parity.PNG_BYTES)
            path.chmod(0o600)
            self.assertEqual(
                write_parity.scan_attachment_files(directory),
                [
                    {
                        "sha256": hashlib.sha256(write_parity.PNG_BYTES).hexdigest(),
                        "mode": "0o600",
                        "dir_mode": "0o700",
                        "root_mode": "0o700",
                        "layout": True,
                        "shared_prefix": False,
                    }
                ],
            )
            # A second file in the same prefix dir shares it...
            mate = path.parent / "abdcef"
            mate.write_bytes(write_parity.BLOB_BYTES)
            mate.chmod(0o600)
            shared = write_parity.scan_attachment_files(directory)
            self.assertEqual(len(shared), 2)
            self.assertTrue(all(row["shared_prefix"] for row in shared))
            # ... and a flatter path is not the frozen layout, mode kept.
            flat = directory / "abcdef"
            flat.write_bytes(write_parity.PNG_BYTES)
            flat.chmod(0o644)
            scanned = write_parity.scan_attachment_files(directory)
            self.assertEqual(len(scanned), 3)
            by_mode = {row["mode"]: row for row in scanned}
            self.assertTrue(by_mode["0o600"]["layout"])
            self.assertFalse(by_mode["0o644"]["layout"])
            self.assertEqual(by_mode["0o644"]["dir_mode"], "0o700")
            self.assertEqual(by_mode["0o644"]["root_mode"], "0o700")

    def test_attachment_files_pins_the_payloads_and_dirs_on_both_sides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sides = []
            for side in ("python", "rust"):
                directory = root / side / "attachments"
                directory.mkdir(parents=True)
                directory.chmod(0o700)
                # One shared `<id[:2]>` dir for every payload, like the run.
                prefix = directory / "ab"
                prefix.mkdir()
                prefix.chmod(0o700)
                for index, payload in enumerate(write_parity.ATTACHMENT_PAYLOADS):
                    path = prefix / f"ab{index}file"
                    path.write_bytes(payload)
                    path.chmod(0o600)
                sides.append(root / side / "board.sqlite3")
            self.assertEqual(write_parity.attachment_files(*sides), [])
            first = root / "python" / "attachments" / "ab" / "ab0file"
            # A wrong mode on one side is a diff...
            first.chmod(0o644)
            self.assertIn("python files", "\n".join(write_parity.attachment_files(*sides)))
            first.chmod(0o600)
            self.assertEqual(write_parity.attachment_files(*sides), [])
            # ... so is a wrong prefix dir or attachments root mode ...
            prefix = first.parent
            prefix.chmod(0o755)
            self.assertIn("python", "\n".join(write_parity.attachment_files(*sides)))
            prefix.chmod(0o700)
            root_dir = prefix.parent
            root_dir.chmod(0o755)
            self.assertIn("python", "\n".join(write_parity.attachment_files(*sides)))
            root_dir.chmod(0o700)
            # ... a missing payload, and a file outside <id[:2]>/<id>.
            first.unlink()
            self.assertTrue(write_parity.attachment_files(*sides))
            extra = first.parent.parent / "ab0file"
            extra.write_bytes(write_parity.PNG_BYTES)
            extra.chmod(0o600)
            self.assertTrue(write_parity.attachment_files(*sides))


class TestWriteAttachmentsRealPython(unittest.TestCase):
    """The real handler answers every upload case and stores row plus file."""

    def test_statuses_rows_and_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = capture_goldens.build_fixture(root / "fixture")
            card = fixture["card_ids"][2]
            fixture["board"].close()
            db = root / "python" / "board.sqlite3"
            write_parity.clone_db(root / "fixture" / "board.sqlite3", db)
            with write_parity.PythonServer(
                db, root / "python" / "attachments", root / "python"
            ) as server:
                # The harness pins the cap the oversize case is measured against.
                self.assertEqual(
                    runtime.MAX_ATTACHMENT_BYTES, write_parity.ATTACHMENT_LIMIT
                )
                bodies = {}
                for case in write_parity.attachment_cases(card):
                    with self.subTest(case=case["name"]):
                        response = write_parity.send_request(server.base_url, case)
                        self.assertEqual(response["status"], case["expect"], response)
                        self.assertIsInstance(response["body"], dict, response)
                        if case["expect"] == 200:
                            bodies[case["name"]] = response["body"]["attachment"]
            total, rows = write_parity.read_attachments(db)
            files_total, files = write_parity.read_attachment_files(db)
            layout = write_parity.attachment_files(db, db)
            storage = write_parity.attachment_storage_paths(db, db)

        self.assertEqual(
            {
                name: (body["name"], body["is_image"], body["size_bytes"])
                for name, body in bodies.items()
            },
            {
                "upload_png": ("shot.png", True, len(write_parity.PNG_BYTES)),
                "upload_binary": ("blob.bin", False, len(write_parity.BLOB_BYTES)),
                "upload_extensionless": ("paste.txt", False, len(write_parity.PASTE_BYTES)),
                "upload_second_paste": (
                    "paste-two.txt",
                    False,
                    len(write_parity.SECOND_PASTE_BYTES),
                ),
            },
        )
        self.assertEqual(
            [body["id"] for body in bodies.values()], [check_parity.ID_MASK] * 4
        )
        for body in bodies.values():
            self.assertEqual(
                body["url"], f"/api/kanban/attachment?id={check_parity.ID_MASK}"
            )
        # The fixture row plus exactly the four uploads: no refusal wrote one.
        self.assertEqual(total, 5)
        self.assertEqual(
            [
                (row["card_id"], row["name"], row["mime_type"], row["size_bytes"])
                for row in rows
            ],
            [
                (WRITE_CARD, "note.txt", "text/plain", 17),
                (card, "blob.bin", "application/octet-stream", len(write_parity.BLOB_BYTES)),
                (card, "paste-two.txt", "text/plain", len(write_parity.SECOND_PASTE_BYTES)),
                (card, "paste.txt", "text/plain", len(write_parity.PASTE_BYTES)),
                (card, "shot.png", "image/png", len(write_parity.PNG_BYTES)),
            ],
        )
        for row in rows:
            self.assertEqual(row["id"], check_parity.ID_MASK)
            self.assertEqual(row["kind"], "file")
            self.assertEqual(row["created_at"], check_parity.TIMESTAMP_MASK)
        # Exactly the four real payloads, mode 0600, under 0700 dirs, at
        # `<id[:2]>/<id>`, with two uploads sharing one prefix dir.
        self.assertEqual(files_total, 4)
        self.assertTrue(all(item["layout"] for item in files))
        self.assertTrue(all(item["shared_prefix"] for item in files))
        self.assertTrue(all(item["dir_mode"] == "0o700" for item in files))
        self.assertTrue(all(item["root_mode"] == "0o700" for item in files))
        self.assertEqual(
            sorted((item["sha256"], item["mode"]) for item in files),
            sorted((digest, "0o600") for digest in write_parity.ATTACHMENT_FILE_HASHES),
        )
        self.assertEqual(layout, [])
        self.assertEqual(storage, [])


class TestWriteForeignCardSeed(unittest.TestCase):
    def test_the_foreign_board_and_card_are_seeded_into_both_clones(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = capture_goldens.build_fixture(root / "fixture")
            fixture["board"].close()
            source = root / "fixture" / "board.sqlite3"
            left = root / "python" / "board.sqlite3"
            right = root / "rust" / "board.sqlite3"
            write_parity.clone_db(source, left)
            write_parity.clone_db(source, right)
            write_parity.seed_foreign_card(left)
            write_parity.seed_foreign_card(right)
            self.assertEqual(
                write_parity.read_card_links(left),
                write_parity.read_card_links(right),
            )
            self.assertEqual(write_parity.read_card_links(left), (0, []))
            conn = sqlite3.connect(str(left))
            try:
                row = conn.execute(
                    "SELECT board_id, list_id, title FROM cards WHERE id = ?",
                    (write_parity.FOREIGN_CARD,),
                ).fetchone()
                board = conn.execute(
                    "SELECT name FROM boards WHERE id = ?", (write_parity.FOREIGN_BOARD,)
                ).fetchone()
            finally:
                conn.close()
        self.assertEqual(
            row, (write_parity.FOREIGN_BOARD, write_parity.FOREIGN_LIST, "Foreign card")
        )
        self.assertEqual(board, ("Foreign",))


class TestWriteParityGroups(unittest.TestCase):
    def test_the_seven_groups_run_in_order(self):
        groups = write_parity.endpoint_groups(
            WRITE_CARD,
            WRITE_CARD2,
            DOING_LIST,
            BOARD_ID,
            TODO_LIST,
            WRITE_CARD3,
            {"bug": BUG_LABEL, "ai": TRIGGER_LABEL_ID},
        )
        self.assertEqual(
            [
                sorted({case["path"].split("?")[0] for case in group["cases"]})
                for group in groups
            ],
            [
                ["/api/kanban/comments"],
                ["/api/kanban/move"],
                ["/api/kanban/cards"],
                ["/api/kanban/edit"],
                ["/api/kanban/labels"],
                ["/api/kanban/links"],
                ["/api/kanban/attachments"],
            ],
        )
        # Every label answer is diffed against the whole label picture.
        self.assertEqual(
            set(groups[-3]["tables"]), {"labels", "card_labels", "label_cards"}
        )

    def test_links_diff_the_whole_edge_table(self):
        groups = write_parity.endpoint_groups(
            WRITE_CARD,
            WRITE_CARD2,
            DOING_LIST,
            BOARD_ID,
            TODO_LIST,
            WRITE_CARD3,
            {"bug": BUG_LABEL, "ai": TRIGGER_LABEL_ID},
        )
        # One edge table, no group-level row check: the cases carry the arrays.
        self.assertEqual(set(groups[-2]["tables"]), {"card_links"})
        self.assertNotIn("checks", groups[-2])

    def test_uploads_diff_the_table_and_the_files_beside_it(self):
        groups = write_parity.endpoint_groups(
            WRITE_CARD,
            WRITE_CARD2,
            DOING_LIST,
            BOARD_ID,
            TODO_LIST,
            WRITE_CARD3,
            {"bug": BUG_LABEL, "ai": TRIGGER_LABEL_ID},
        )
        uploads = groups[-1]
        # The dir scan is a table on purpose: no-write probes include it.
        self.assertEqual(set(uploads["tables"]), {"attachments", "attachment_files"})
        self.assertIs(uploads["tables"]["attachment_files"], write_parity.read_attachment_files)
        self.assertEqual(
            set(uploads["checks"]), {"attachment_layout", "attachment_storage"}
        )
        self.assertIs(
            uploads["checks"]["attachment_storage"], write_parity.attachment_storage_paths
        )


class _WriteStub(http.server.BaseHTTPRequestHandler):
    """Answer each POST from a ``(Origin, raw body)`` → ``(status, body)`` table."""

    responses: dict[tuple[str, bytes], tuple[int, bytes]] = {}

    def do_POST(self):  # noqa: N802 - http.server API
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        status, body = self.responses.get(
            (self.headers.get("Origin", ""), raw), (500, b'{"error": "unstubbed"}')
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def _write_responses() -> dict[tuple[str, bytes], tuple[int, bytes]]:
    cases = write_parity.request_cases(WRITE_CARD) + [
        write_parity.cross_origin_case(WRITE_CARD)
    ]
    return {
        (case.get("origin", ""), case["body"]): (
            case["expect"],
            json.dumps({"case": case["name"]}).encode("utf-8"),
        )
        for case in cases
    }


class TestWriteParityStubDiff(unittest.TestCase):
    def _serve(self, responses) -> str:
        handler = type("Stub", (_WriteStub,), {"responses": responses})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _run(self, python_url: str, rust_url: str) -> tuple[int, str]:
        output = io.StringIO()
        failed = write_parity.check_cases(
            write_parity.request_cases(WRITE_CARD), python_url, rust_url, stream=output
        )
        return failed, output.getvalue()

    def test_identical_answers_are_ok(self):
        failed, output = self._run(self._serve(_write_responses()), self._serve(_write_responses()))
        self.assertEqual(failed, 0, output)
        ok = [line for line in output.splitlines() if line.startswith("OK ")]
        self.assertEqual(len(ok), 4)
        self.assertIn("OK valid_comment", output)

    def test_a_different_body_is_a_diff(self):
        responses = _write_responses()
        key = ("", write_parity.request_cases(WRITE_CARD)[0]["body"])
        mutated = dict(responses)
        mutated[key] = (200, b'{"case": "mutated"}')
        failed, output = self._run(self._serve(responses), self._serve(mutated))
        self.assertEqual(failed, 1)
        self.assertIn("DIFF valid_comment", output)
        self.assertIn("mutated", output)

    def test_a_different_status_is_a_diff(self):
        responses = _write_responses()
        key = ("", write_parity.request_cases(WRITE_CARD)[0]["body"])
        mutated = dict(responses)
        mutated[key] = (500, responses[key][1])
        failed, output = self._run(self._serve(responses), self._serve(mutated))
        self.assertEqual(failed, 1)
        self.assertIn("DIFF valid_comment", output)
        self.assertIn("$.status: 200 != 500", output)

    def test_python_status_must_match_the_case_contract(self):
        responses = _write_responses()
        key = ("", write_parity.request_cases(WRITE_CARD)[0]["body"])
        mutated = dict(responses)
        mutated[key] = (500, responses[key][1])
        # Both sides agree on 500, but Python is supposed to answer 200 here.
        failed, output = self._run(self._serve(mutated), self._serve(mutated))
        self.assertEqual(failed, 1)
        self.assertIn("python status 500", output)


class TestWriteParityStoredRows(unittest.TestCase):
    """`check_cases` compares the stored rows after every case it sends."""

    def _serve(self, responses) -> str:
        handler = type("Stub", (_WriteStub,), {"responses": responses})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_a_rust_write_on_a_no_write_case_is_a_diff(self):
        case = write_parity.move_cases(WRITE_CARD, WRITE_CARD2, DOING_LIST)[-1]
        responses = {(case["origin"], case["body"]): (403, b'{"error": "no"}')}
        state_calls: list[int] = []

        def state():
            # Second call (after the case): rust wrote one card row.
            state_calls.append(1)
            return (
                {"cards": (3, [])},
                {"cards": (3 if len(state_calls) < 2 else 4, [])},
            )

        output = io.StringIO()
        failed = write_parity.check_cases(
            [case],
            self._serve(responses),
            self._serve(responses),
            stream=output,
            state=state,
        )
        self.assertEqual(failed, 1, output.getvalue())
        self.assertIn("rust wrote on a 403", output.getvalue())
        self.assertIn("cards row count: 3 != 4", output.getvalue())

    def test_same_rows_after_every_case_are_ok(self):
        case = write_parity.request_cases(WRITE_CARD)[0]
        responses = {("", case["body"]): (200, b'{"ok": true, "result": true}')}
        state = lambda: (
            {"cards": (3, [{"id": WRITE_CARD}])},
            {"cards": (3, [{"id": WRITE_CARD}])},
        )
        output = io.StringIO()
        failed = write_parity.check_cases(
            [case],
            self._serve(responses),
            self._serve(responses),
            stream=output,
            state=state,
        )
        self.assertEqual(failed, 0, output.getvalue())
        self.assertIn("OK valid_comment", output.getvalue())

    def test_a_case_that_does_not_bump_updated_at_is_a_diff(self):
        case = write_parity.edit_cases(WRITE_CARD3)[0]
        responses = {("", case["body"]): (case["expect"], b'{"ok": true}')}
        stamps = {WRITE_CARD3: "2026-01-01T00:00:00Z"}
        output = io.StringIO()
        failed = write_parity.check_cases(
            [case],
            self._serve(responses),
            self._serve(responses),
            stream=output,
            timestamps=lambda: (stamps, stamps),
        )
        self.assertEqual(failed, 1, output.getvalue())
        self.assertIn(f"python {WRITE_CARD3} updated_at was not bumped", output.getvalue())
        self.assertIn(f"rust {WRITE_CARD3} updated_at was not bumped", output.getvalue())

    def test_every_tracked_table_is_diffed(self):
        case = write_parity.request_cases(WRITE_CARD)[0]
        responses = {("", case["body"]): (200, b'{"ok": true, "result": true}')}
        state = lambda: (
            {"cards": (3, []), "card_labels": (1, [{"card_title": "Card"}])},
            {"cards": (3, []), "card_labels": (2, [])},
        )
        output = io.StringIO()
        failed = write_parity.check_cases(
            [case],
            self._serve(responses),
            self._serve(responses),
            stream=output,
            state=state,
        )
        self.assertEqual(failed, 1, output.getvalue())
        self.assertIn("card_labels row count: 1 != 2", output.getvalue())


class TestWriteParityPythonSide(unittest.TestCase):
    """The real Python handler answers every case as frozen and writes the rows."""

    def test_python_contract_and_the_rows_it_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = capture_goldens.build_fixture(root / "fixture")
            board_id = fixture["board_id"]
            card_id, other_card = fixture["card_ids"][:2]
            edit_card = fixture["card_ids"][2]
            columns = fixture["board"].board_snapshot(board_id)["columns"]
            lists = {column["name"]: column["id"] for column in columns}
            doing, todo = lists["Doing"], lists["To-Do"]
            snapshot = fixture["board"].board_snapshot(board_id)
            label_ids = {label["title"]: label["id"] for label in snapshot["labels"]}
            fixture["board"].close()
            python_db = root / "python" / "board.sqlite3"
            write_parity.clone_db(root / "fixture" / "board.sqlite3", python_db)
            write_parity.seed_footer_card(python_db, board_id, doing)
            write_parity.seed_foreign_card(python_db)
            with write_parity.PythonServer(
                python_db, root / "python" / "attachments", root / "python"
            ) as server:
                cases = write_parity.request_cases(card_id) + [
                    write_parity.cross_origin_case(card_id),
                    write_parity.chunked_case(card_id),
                ]
                cases += write_parity.move_cases(card_id, other_card, doing)
                cases += write_parity.create_cases(board_id, todo)
                cases += write_parity.edit_cases(edit_card)
                cases += write_parity.label_cases(
                    edit_card, label_ids["bug"], label_ids[capture_goldens.TRIGGER_LABEL]
                )
                cases += write_parity.link_cases(
                    edit_card, card_id, write_parity.FOREIGN_CARD
                )
                for case in cases:
                    with self.subTest(case=case["name"]):
                        response = write_parity.send_request(server.base_url, case)
                        self.assertEqual(response["status"], case["expect"], response)
                        self.assertIsInstance(response["body"], dict, response)
                        if case["name"] in ("valid_move", "default_position_move"):
                            self.assertIs(response["body"]["result"], True)
                        if case["name"] == "move_unknown_card":
                            self.assertIs(response["body"]["result"], False)
                        if case["name"] == "valid_create":
                            card = response["body"]["card"]
                            self.assertEqual(card["id"], check_parity.ID_MASK)
                            self.assertEqual(
                                card["body_html"], "<p>hello <strong>parity</strong></p>"
                            )
                            self.assertEqual(card["labels"][0]["title"], "bug")
                            self.assertEqual(card["position"], 65536.0)
                        if case["name"] == "minimal_create":
                            self.assertEqual(response["body"]["card"]["description"], "")
                            self.assertEqual(response["body"]["card"]["labels"], [])
                        if case["name"] == "unknown_label" and case["path"] == write_parity.CARDS_PATH:
                            # Python reads labels as titles: the id becomes one.
                            labels = response["body"]["card"]["labels"]
                            self.assertEqual(
                                [(label["title"], label["color"]) for label in labels],
                                [(write_parity.UNKNOWN_LABEL, "4f7cff")],
                            )
                        if case["path"] == write_parity.EDIT_PATH and case["expect"] == 200:
                            # The card detail envelope, whole: runs/workspace keep
                            # their fixture shape for the Rust port to match.
                            self.assertEqual(
                                set(response["body"]), {"ok", "card", "runs", "workspace"}
                            )
                            self.assertIsNone(response["body"]["workspace"])
                            if case["name"] == "edit_footer_preserved":
                                # Normalized, so the footer's own id is masked.
                                self.assertEqual(
                                    response["body"]["runs"],
                                    [
                                        {
                                            "session_id": check_parity.ID_MASK,
                                            "kind": "session",
                                            "status": "attached",
                                            "active": False,
                                        }
                                    ],
                                )
                            else:
                                self.assertEqual(response["body"]["runs"], [])
                            card = response["body"]["card"]
                            expected = {
                                "edit_title": (
                                    "Edited title",
                                    "doing",
                                    "<p>doing</p>",
                                ),
                                "edit_description": (
                                    "Edited title",
                                    "hello **edited**",
                                    "<p>hello <strong>edited</strong></p>",
                                ),
                                "edit_both": (
                                    "Both fields",
                                    "both **fields**",
                                    "<p>both <strong>fields</strong></p>",
                                ),
                                "edit_footer_preserved": (
                                    "Session card",
                                    "new body",
                                    "<p>new body</p>",
                                ),
                            }[case["name"]]
                            self.assertEqual(
                                (card["title"], card["description"], card["body_html"]),
                                expected,
                            )
                        if case["name"] in ("add_existing_label", "add_new_label", "remove_label"):
                            # Add/remove answer with the same card envelope.
                            self.assertEqual(
                                set(response["body"]), {"ok", "card", "runs", "workspace"}
                            )
                            self.assertEqual(response["body"]["runs"], [])
                            self.assertEqual(
                                response["body"]["card"]["title"], "Both fields"
                            )
                        if case["name"] == "add_existing_label":
                            # Unmasked: the existing label keeps its fixture id.
                            self.assertEqual(
                                response["body"]["card"]["labels"],
                                [{"id": BUG_LABEL, "title": "bug", "color": "ff0000"}],
                            )
                        if case["name"] == "add_new_label":
                            self.assertEqual(
                                [
                                    (label["title"], label["color"])
                                    for label in response["body"]["card"]["labels"]
                                ],
                                [("bug", "ff0000"), ("urgent", "#00ff00")],
                            )
                        if case["name"] == "remove_label":
                            self.assertEqual(
                                [label["title"] for label in response["body"]["card"]["labels"]],
                                ["urgent"],
                            )
                        if case["name"] == "edit_label_title_color":
                            self.assertEqual(
                                response["body"]["label"],
                                {"id": BUG_LABEL, "title": "defect", "color": "#112233"},
                            )
                        if case["name"] == "delete_label":
                            self.assertEqual(
                                response["body"], {"ok": True, "deleted": BUG_LABEL}
                            )
                        if case["path"] == write_parity.LINKS_PATH:
                            if case["expect"] == 200:
                                # The refreshed blocked card, direction exact.
                                blocked = response["body"]["card"]["blocked_by"]
                                if case["name"] == "remove_blocker":
                                    self.assertEqual(blocked, [])
                                else:
                                    self.assertEqual(
                                        blocked,
                                        [
                                            {
                                                "id": card_id,
                                                "title": "First card",
                                                "list_name": "Doing",
                                                "done": False,
                                            }
                                        ],
                                    )
                                    self.assertEqual(
                                        response["body"]["card"]["blocks"], []
                                    )
                            else:
                                self.assertEqual(
                                    set(response["body"]), {"error"}
                                )
            total, rows = write_parity.read_comments(python_db, card_id)
            cards_total, cards = write_parity.read_cards(python_db)
            created_total, created = write_parity.read_created_cards(python_db)
            label_total, card_labels = write_parity.read_card_labels(python_db)
            labels_total, label_rows = write_parity.read_labels(python_db)
            link_total, link_rows = write_parity.read_card_links(python_db)
            # The footer edit re-attached the seeded footer and bumped the stamp.
            footer_description = write_parity.read_description(
                python_db, write_parity.FOOTER_CARD
            )
            footer_stamp = write_parity.read_updated_at(python_db)[
                write_parity.FOOTER_CARD
            ]
            edited_stamp = write_parity.read_updated_at(python_db)[edit_card]
        self.assertEqual(total, 3)  # two fixture comments plus the "hello" one
        self.assertEqual([row["body_text"] for row in rows], [
            "a human note",
            "a bot note",
            "hello",
        ])
        self.assertEqual(rows[-1]["author_kind"], "human")
        self.assertEqual(
            cards_total, 8
        )  # three fixture cards, the footer, the foreign card, three creates
        moved = {row["id"]: (row["list_id"], row["position"]) for row in cards}
        self.assertEqual(moved[card_id], (doing, 1.5))
        # No position: Python's 65536 default, and the cross-origin 7.0 never land.
        self.assertEqual(moved[other_card], (doing, 65536.0))
        self.assertEqual(moved[fixture["card_ids"][2]], (doing, 65536.0))
        self.assertEqual(moved[write_parity.FOOTER_CARD], (doing, 80000.0))
        self.assertEqual(created_total, cards_total)
        created_by_title = {row["title"]: row for row in created}
        self.assertEqual(
            set(created_by_title) - {"First card", "Second card", "Both fields"},
            {
                "Labeled card",
                "Minimal card",
                "Unknown label",
                "Session card",
                "Foreign card",
            },
        )
        # The edit group renamed the third fixture card in place: still in Doing
        # at its fixture position, with the new title/description.
        edited = created_by_title["Both fields"]
        self.assertEqual(edited["id"], check_parity.ID_MASK)
        self.assertEqual(edited["description"], "both **fields**")
        self.assertEqual((edited["list_id"], edited["position"]), (doing, 65536.0))
        # Appended to the To-Do list the moves emptied, one position apart.
        self.assertEqual(
            [
                created_by_title[title]["position"]
                for title in ("Labeled card", "Minimal card", "Unknown label")
            ],
            [65536.0, 65537.0, 65538.0],
        )
        for title in ("Labeled card", "Minimal card", "Unknown label"):
            self.assertEqual(created_by_title[title]["list_id"], todo)
            self.assertEqual(created_by_title[title]["id"], check_parity.ID_MASK)
            self.assertEqual(
                created_by_title[title]["created_at"], check_parity.TIMESTAMP_MASK
            )
        # The label group deleted "bug" (detaching it everywhere) and minted
        # "urgent" on the third card, so two links remain.
        self.assertEqual(label_total, 2)
        self.assertEqual(
            [(row["card_title"], row["label_title"]) for row in card_labels],
            [
                ("Both fields", "urgent"),
                ("Unknown label", write_parity.UNKNOWN_LABEL),
            ],
        )
        for row in card_labels:
            self.assertEqual(row["card_id"], check_parity.ID_MASK)
            self.assertEqual(row["label_id"], check_parity.ID_MASK)
        # Four board labels: the two untouched fixture ones ("ai", "just-do-it"),
        # the title one create minted and the edited/auto-created "urgent".
        self.assertEqual(labels_total, 4)
        self.assertEqual(
            [
                (row["title"], row["color"], row["position"])
                for row in label_rows
            ],
            [
                (write_parity.UNKNOWN_LABEL, "4f7cff", 262144.0),
                (capture_goldens.TRIGGER_LABEL, "4f7cff", 65536.0),
                ("just-do-it", "ad1457", 131072.0),
                ("urgent", "#00ff00", 327680.0),
            ],
        )
        for row in label_rows:
            self.assertEqual(row["id"], check_parity.ID_MASK)
            self.assertEqual(row["board_id"], board_id)
            self.assertEqual(row["updated_at"], check_parity.TIMESTAMP_MASK)
        self.assertEqual(
            footer_description,
            f"{write_parity.FOOTER_BODY}\n\n{write_parity.FOOTER_TAG}",
        )
        for stamp in (footer_stamp, edited_stamp):
            self.assertNotEqual(stamp, capture_goldens.FIXED_NOW)
        # The link group's add was removed, re-added for the cycle probe and the
        # cycle was refused: exactly one edge, both endpoints exact.
        self.assertEqual(link_total, 1)
        self.assertEqual(
            link_rows,
            [
                {
                    "blocker_id": card_id,
                    "blocked_id": edit_card,
                    "created_at": check_parity.TIMESTAMP_MASK,
                }
            ],
        )


class TestWriteParitySetup(unittest.TestCase):
    def test_missing_binary_is_a_setup_failure(self):
        with mock.patch.object(check_rust, "BINARY", Path("/nonexistent/belphegord")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(write_parity.main(["--no-build"]), 2)
        self.assertIn("binary missing", err.getvalue())

    def test_missing_cargo_is_a_setup_failure(self):
        err = io.StringIO()
        with mock.patch.object(write_parity.shutil, "which", return_value=None):
            with contextlib.redirect_stderr(err):
                self.assertEqual(write_parity.main([]), 2)
        self.assertIn("cargo not found", err.getvalue())


@unittest.skipUnless(
    os.environ.get("BELPHEGOR_RUST_PARITY") == "1",
    "set BELPHEGOR_RUST_PARITY=1 to build belphegord and compare the write path",
)
class TestWriteParityRust(unittest.TestCase):
    def test_rust_writes_the_same_comments_moves_creates_edits_and_labels(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "parity" / "write_parity.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK comments_rows", result.stdout)
        self.assertIn("OK cards_rows", result.stdout)
        self.assertIn("OK created_cards_rows", result.stdout)
        self.assertIn("OK card_labels_rows", result.stdout)
        self.assertIn("OK edited_cards_rows", result.stdout)
        self.assertIn("OK labels_rows", result.stdout)
        self.assertIn("OK label_cards_rows", result.stdout)
        self.assertIn("OK card_links_rows", result.stdout)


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


class TestVersionPillNormalization(unittest.TestCase):
    """The pill mask must be tight: only the pill's own value, nothing else."""

    def test_pill_value_is_masked(self):
        page = (
            '<h1>Belphegor Console <span id="version-pill" class="pill" '
            'title="Belphegor version">v1.0.0+build.572.fbb72fc</span> '
            '<span id="status-pill" class="pill ok">Online</span></h1>'
        )
        self.assertEqual(
            route_gates.normalize_html(page),
            '<h1>Belphegor Console <span id="version-pill" class="pill" '
            'title="Belphegor version">v<version></span> '
            '<span id="status-pill" class="pill ok">Online</span></h1>',
        )

    def test_version_like_text_elsewhere_is_untouched(self):
        page = (
            '<p>Rust port v1.2.3 of the console</p>'
            '<span id="version-pill">v9</span>'
            '<p>still v1.2.3</p>'
        )
        self.assertEqual(
            route_gates.normalize_html(page),
            '<p>Rust port v1.2.3 of the console</p>'
            '<span id="version-pill">v<version></span>'
            '<p>still v1.2.3</p>',
        )

    def test_normalization_is_idempotent(self):
        once = route_gates.normalize_html('<span id="version-pill">v1.0.0</span>')
        self.assertEqual(route_gates.normalize_html(once), once)

    def test_only_html_bodies_are_normalized(self):
        page = b'<span id="version-pill">v1.0.0</span>'
        self.assertEqual(
            route_gates.normalize_body(page, "text/html; charset=utf-8"),
            b'<span id="version-pill">v<version></span>',
        )
        self.assertEqual(route_gates.normalize_body(page, "text/plain"), page)


class TestRouteGatesCapture(unittest.TestCase):
    """The route corpus must freeze real handler answers and stay byte-stable."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.path = Path(cls.tmp.name) / "route_goldens.json"
        cls.records = route_gates.capture()
        route_gates.write_goldens(cls.path, cls.records)
        cls.first = cls.path.read_bytes()
        route_gates.write_goldens(cls.path, route_gates.capture())
        cls.second = cls.path.read_bytes()
        cls.by_request = {
            (record["request"]["method"], record["request"]["path"]): record
            for record in cls.records
        }

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_every_frozen_route_is_captured(self):
        self.assertEqual(len(self.by_request), len(route_gates.requests_for()))
        self.assertEqual(set(self.by_request), set(route_gates.requests_for()))
        self.assertEqual(len(self.records), 30)
        statuses = {}
        for record in self.records:
            statuses[record["status"]] = statuses.get(record["status"], 0) + 1
        self.assertEqual(statuses, {302: 4, 200: 14, 404: 12})

    def test_capture_is_byte_stable(self):
        self.assertEqual(self.first, self.second)
        written = json.loads(self.first)
        keys = [
            (record["request"]["method"], record["request"]["path"])
            for record in written
        ]
        self.assertEqual(keys, sorted(keys))

    def test_committed_golden_matches_a_fresh_capture(self):
        self.assertEqual(
            route_gates.DEFAULT_GOLDENS.read_bytes(),
            self.first,
            "committed route golden is stale; run "
            "`python3 tools/parity/route_gates.py --capture` after asset changes",
        )

    def test_golden_lives_outside_the_board_corpus(self):
        # goldens/*.json is one board golden per file for check_parity/shadow.
        self.assertNotEqual(
            route_gates.DEFAULT_GOLDENS.parent, check_parity.DEFAULT_GOLDENS
        )
        self.assertFalse(
            list(check_parity.DEFAULT_GOLDENS.glob(route_gates.DEFAULT_GOLDENS.name))
        )

    def test_redirects_are_bare_302_to_the_board(self):
        for path in ("/", "/ui", "/board", "/board/deep"):
            with self.subTest(path=path):
                record = self.by_request[("GET", path)]
                self.assertEqual(record["status"], 302)
                self.assertEqual(record["headers"], {"Location": "/kanban"})
                self.assertEqual(record["body_text"], "")

    def test_static_files_are_served_no_cache(self):
        cases = {
            "/static/console.css": "text/css; charset=utf-8",
            "/static/pages/kanban.js": "text/javascript; charset=utf-8",
            "/static/kanban/app.js": "text/javascript; charset=utf-8",
            "/favicon.ico": "image/x-icon",
            "/favicon.svg": "image/svg+xml",
            "/apple-touch-icon.png": "image/png",
            "/site.webmanifest": "application/manifest+json",
        }
        for path, content_type in cases.items():
            with self.subTest(path=path):
                record = self.by_request[("GET", path)]
                self.assertEqual(record["status"], 200)
                self.assertEqual(
                    record["headers"],
                    {"Content-Type": content_type, "Cache-Control": "no-cache"},
                )
        # Small text is frozen exactly; large bundles by sha256 only.
        small = self.by_request[("GET", "/static/pages/kanban.js")]
        self.assertEqual(
            small["body_text"],
            (assets.STATIC_DIR / "pages" / "kanban.js").read_text(encoding="utf-8"),
        )
        large = self.by_request[("GET", "/static/kanban/app.js")]
        self.assertNotIn("body_text", large)
        self.assertEqual(
            large["body_sha256"],
            hashlib.sha256((assets.STATIC_DIR / "kanban" / "app.js").read_bytes()).hexdigest(),
        )

    def test_console_pages_are_frozen_as_masked_html(self):
        for path in route_gates.HTML_PAGES:
            with self.subTest(path=path):
                record = self.by_request[("GET", path)]
                self.assertEqual(record["status"], 200)
                self.assertEqual(
                    record["headers"], {"Content-Type": "text/html; charset=utf-8"}
                )
                # Stored as text (not a hash) so a typo in the body shows a diff.
                self.assertEqual(
                    record["body_text"],
                    route_gates.normalize_html(console.render(path.lstrip("/"))),
                )

    def test_the_version_pill_is_masked_and_nothing_else(self):
        text = self.by_request[("GET", "/boards")]["body_text"]
        pill = (
            '<span id="version-pill" class="pill" title="Belphegor version">'
            "v<version></span>"
        )
        self.assertIn(pill, text)
        # Only the pill value was replaced: the rest of the page is exact.
        self.assertEqual(
            text.replace("v<version>", f"v{console.layout.APP_VERSION}"),
            console.render("boards"),
        )

    def test_all_seven_console_pages_are_frozen(self):
        self.assertEqual(
            set(route_gates.HTML_PAGES),
            {"/kanban", "/boards", "/tools", "/tasks", "/settings", "/logs", "/prompts"},
        )
        for path in route_gates.HTML_PAGES:
            self.assertIn(("GET", path), self.by_request)

    def test_misses_are_plain_text_not_found(self):
        for path in route_gates.MISSES:
            with self.subTest(path=path):
                record = self.by_request[("GET", path)]
                self.assertEqual(record["status"], 404)
                self.assertEqual(
                    record["headers"],
                    {
                        "Content-Type": "text/plain; charset=utf-8",
                        "Cache-Control": "no-cache",
                    },
                )
                self.assertEqual(record["body_text"], "not found")

    def test_method_gates_use_the_real_method_and_answer_empty(self):
        for method, path in route_gates.METHOD_GATES:
            with self.subTest(method=method, path=path):
                record = self.by_request[(method, path)]
                self.assertEqual(record["request"]["method"], method)
                self.assertEqual(record["status"], 404)
                self.assertEqual(record["headers"], {})
                self.assertEqual(record["body_text"], "")

    def test_bare_misses_are_a_plain_404(self):
        # Captured as Python answers them: not JSON, no headers, no body.
        for path in (route_gates.UNKNOWN_API, *route_gates.BARE_MISSES):
            with self.subTest(path=path):
                record = self.by_request[("GET", path)]
                self.assertEqual(record["status"], 404)
                self.assertEqual(record["headers"], {})
                self.assertEqual(record["body_text"], "")


SETTINGS_ASSET = ROOT / "rust" / "assets" / "settings.html"
SETTINGS_REGEN = (
    "python3 -c \"import console; p=console.render('settings'); "
    "print(p.split('<main>\\n',1)[1].rsplit('\\n  </main>',1)[0], end='')\" "
    "> rust/assets/settings.html"
)


def _settings_main_slice() -> str:
    """The exact bytes the Rust build includes: between `<main>` and `\\n  </main>`."""
    page = route_gates.normalize_html(console.render("settings"))
    return page.split("<main>\n", 1)[1].rsplit("\n  </main>", 1)[0]


class TestSettingsAsset(unittest.TestCase):
    """`rust/assets/settings.html` is a checked-in copy of one Python page body."""

    def test_rust_settings_asset_is_the_current_main_slice(self):
        # Byte equality: a settings page change without a regenerated asset fails here.
        self.assertEqual(
            SETTINGS_ASSET.read_bytes(),
            _settings_main_slice().encode("utf-8"),
            "rust/assets/settings.html is stale after a settings page change; regenerate it "
            f"(BEFORE `python3 tools/parity/route_gates.py --capture`) with:\n{SETTINGS_REGEN}",
        )


def _stub_body(record: dict) -> bytes:
    """Serve a golden's real body; large bundles are not frozen as text."""
    if "body_text" in record:
        return record["body_text"].encode("utf-8")
    path = record["request"]["path"]
    if not path.startswith("/static/"):
        path = "/static" + path
    _status, _content_type, content = assets.resolve_static(path)
    return content.encode("utf-8") if isinstance(content, str) else content


class _RouteStub(http.server.BaseHTTPRequestHandler):
    responses: dict[tuple[str, str], tuple[int, dict, bytes]] = {}

    def _serve(self):  # noqa: N802 - http.server API
        status, headers, body = self.responses.get(
            (self.command, self.path), (404, {}, b"")
        )
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _serve

    def log_message(self, *_args):
        pass


class TestRouteGatesCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.path = Path(cls.tmp.name) / "route_goldens.json"
        records = route_gates.capture()
        route_gates.write_goldens(cls.path, records)
        cls.responses = {
            (record["request"]["method"], record["request"]["path"]): (
                record["status"],
                dict(record["headers"]),
                _stub_body(record),
            )
            for record in records
        }

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _serve(self, overrides=None) -> str:
        responses = dict(self.responses)
        responses.update(overrides or {})
        handler = type("Stub", (_RouteStub,), {"responses": responses})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _run(self, base_url: str, goldens: Path | None = None) -> int:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = route_gates.main(
                [
                    "--base-url",
                    base_url,
                    "--goldens",
                    str(goldens or self.path),
                    "--timeout",
                    "5",
                ]
            )
        self.output = output.getvalue()
        return code

    def test_stub_matching_the_goldens_exits_zero(self):
        self.assertEqual(self._run(self._serve()), 0, self.output)
        lines = [line for line in self.output.splitlines() if line.startswith("OK ")]
        self.assertEqual(len(lines), 30)
        self.assertIn("OK GET /", self.output)
        self.assertIn("OK GET /kanban", self.output)
        self.assertIn("OK HEAD /", self.output)
        self.assertIn("OK PATCH /static/console.css", self.output)
        self.assertIn("OK OPTIONS /", self.output)
        self.assertIn("OK DELETE /static/console.css", self.output)

    def test_mutated_nav_label_in_a_page_body_is_a_diff(self):
        key = ("GET", "/kanban")
        status, headers, body = self.responses[key]
        mutated = body.replace(b">Tasks</a>", b">Jobs</a>")
        self.assertNotEqual(mutated, body)
        self.assertEqual(
            self._run(self._serve({key: (status, headers, mutated)})), 1
        )
        self.assertIn("DIFF GET /kanban", self.output)
        self.assertIn("diff: body", self.output)

    def test_a_new_version_stamp_in_a_page_is_not_a_diff(self):
        key = ("GET", "/kanban")
        status, headers, body = self.responses[key]
        bumped = body.replace(b"v<version>", b"v9.9.9+build.999.deadbee")
        self.assertNotEqual(bumped, body)
        self.assertEqual(
            self._run(self._serve({key: (status, headers, bumped)})), 0, self.output
        )

    def test_mutated_status_is_a_diff(self):
        key = ("GET", "/")
        self.assertEqual(self._run(self._serve({key: (200, {}, b"")})), 1)
        self.assertIn("DIFF GET /", self.output)
        self.assertIn("diff: status: 302 != 200", self.output)

    def test_mutated_header_is_a_diff(self):
        key = ("GET", "/")
        self.assertEqual(self._run(self._serve({key: (302, {"Location": "/old"}, b"")})), 1)
        self.assertIn("diff: header Location", self.output)

    def test_missing_frozen_header_is_a_diff(self):
        key = ("GET", "/")
        self.assertEqual(self._run(self._serve({key: (302, {}, b"")})), 1)
        self.assertIn("diff: header Location", self.output)

    def test_added_header_where_the_golden_froze_none_is_a_diff(self):
        # The corpus freezes Content-Type/Location/Cache-Control as absent too.
        key = ("PUT", "/static/console.css")
        self.assertEqual(
            self._run(self._serve({key: (404, {"Cache-Control": "no-cache"}, b"")})), 1
        )
        self.assertIn("diff: header Cache-Control", self.output)

    def test_added_content_type_where_the_golden_froze_none_is_a_diff(self):
        key = ("OPTIONS", "/")
        self.assertEqual(
            self._run(
                self._serve({key: (404, {"Content-Type": "text/plain; charset=utf-8"}, b"")})
            ),
            1,
        )
        self.assertIn("diff: header Content-Type", self.output)

    def test_mutated_text_body_is_a_diff(self):
        key = ("GET", "/static/nope.css")
        status, headers, _body = self.responses[key]
        self.assertEqual(self._run(self._serve({key: (status, headers, b"missing")})), 1)
        self.assertIn("DIFF GET /static/nope.css", self.output)
        self.assertIn("-not found", self.output)
        self.assertIn("+missing", self.output)

    def test_mutated_binary_body_is_a_diff(self):
        key = ("GET", "/static/console.css")
        status, headers, body = self.responses[key]
        self.assertEqual(
            self._run(self._serve({key: (status, headers, body + b"x")})), 1
        )
        self.assertIn("diff: body sha256", self.output)

    def test_unreadable_goldens_exit_one(self):
        missing = Path(self.tmp.name) / "missing.json"
        self.assertEqual(self._run("http://127.0.0.1:1", missing), 1)
        self.assertIn("DIFF missing.json: unreadable goldens", self.output)

    def test_goldens_match_the_live_python_handler(self):
        server = web_server.DisconnectQuietHTTPServer(
            ("127.0.0.1", 0), web_server.Handler
        )
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        self.assertEqual(self._run(base_url), 0, self.output)
        self.assertIn("OK GET /api/does-not-exist", self.output)
        self.assertIn("OK GET /kanban", self.output)
        self.assertIn("OK GET /prompts", self.output)


class TestOverviewMask(unittest.TestCase):
    """Only the seeded roots, `mtime` and stray absolute paths may be masked."""

    ROOTS = ("/tmp/parity-abc",)

    def test_roots_and_mtimes_are_masked(self):
        payload = {
            "root": "/tmp/parity-abc/tasks",
            "dirs": [{"name": "a", "size_bytes": 12, "mtime": 1700000000}],
        }
        self.assertEqual(
            overview_parity.normalize(payload, self.ROOTS),
            {
                "root": "<tmp>/tasks",
                "dirs": [{"name": "a", "size_bytes": 12, "mtime": "<mtime>"}],
            },
        )

    def test_a_stray_absolute_path_is_masked(self):
        self.assertEqual(
            overview_parity.mask_string("see /etc/passwd", self.ROOTS), "see <path>"
        )

    def test_sizes_names_lines_and_order_stay_exact(self):
        body = {
            "total_bytes": 19,
            "count": 2,
            "lines": ['{"i": 0}', '{"i": 1}'],
        }
        self.assertEqual(overview_parity.normalize(body, self.ROOTS), body)

    def test_two_seeded_roots_mask_to_the_same_body(self):
        left = {"root": "/tmp/a/tasks", "dirs": [{"name": "d", "mtime": 1}]}
        right = {"root": "/tmp/b/tasks", "dirs": [{"name": "d", "mtime": 2}]}
        self.assertEqual(
            check_parity.compare(
                overview_parity.normalize(left, ("/tmp/a",)),
                overview_parity.normalize(right, ("/tmp/b",)),
            ),
            [],
        )

    def test_a_different_size_is_still_a_diff(self):
        left = overview_parity.normalize({"total_bytes": 19}, self.ROOTS)
        right = overview_parity.normalize({"total_bytes": 18}, self.ROOTS)
        self.assertTrue(check_parity.compare(left, right))

    def test_normalize_is_idempotent(self):
        once = overview_parity.normalize(
            {"root": "/tmp/parity-abc/logs", "mtime": 5}, self.ROOTS
        )
        self.assertEqual(overview_parity.normalize(once, self.ROOTS), once)


class TestOverviewFixture(unittest.TestCase):
    """The seeded tree is the fixture both servers read; pin its shape."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tree = Path(self.tmp.name)
        overview_parity.build_tree(self.tree)

    @property
    def logs(self) -> Path:
        return self.tree / "state" / "logs"

    def test_tasks_tree_counts_dirs_and_the_root_file_and_skips_symlinks(self):
        result = ui_tasks.list_task_dirs(self.tree / "tasks")
        self.assertTrue(result["exists"])
        self.assertEqual(result["root"], str((self.tree / "tasks").resolve()))
        self.assertEqual(result["count"], 3)
        # 12 + 3 + 0 for the dirs, plus the 4-byte plain file at the root; the
        # symlinked dir and file are skipped, so nothing is counted twice.
        self.assertEqual(result["total_bytes"], 19)
        self.assertEqual(
            [(entry["name"], entry["size_bytes"]) for entry in result["dirs"]],
            [("empty-dir", 0), ("repo-task-a-wip", 12), ("task-b", 3)],
        )

    def test_logs_tree_lists_the_three_sessions_and_the_linked_logs(self):
        entries = ui_logs.list_recent_logs(self.logs)
        ids = [entry["session_id"] for entry in entries]
        self.assertEqual(ids[:2], ["ses_gamma", "ses_beta"])
        # The escape link carries its target's (older) stamp; `ses_alpha` and the
        # inside link share one, so only the stable readdir order decides between
        # them, and `dl` dangles so it is never listed. Each linked log reports
        # the file it points at, never the link.
        self.assertEqual(ids[-1], "escape")
        self.assertEqual(
            {entry["session_id"]: entry["size_bytes"] for entry in entries},
            {
                "ses_gamma": (self.logs / "ses_gamma.jsonl").stat().st_size,
                "ses_beta": (self.logs / "ses_beta.jsonl").stat().st_size,
                "ses_alpha": (self.logs / "ses_alpha.jsonl").stat().st_size,
                "link": (self.logs / "ses_alpha.jsonl").stat().st_size,
                "escape": (self.tree / "outside.jsonl").stat().st_size,
            },
        )

    def test_the_ignored_suffix_and_nested_dir_are_not_sessions(self):
        self.assertTrue((self.logs / "notes.txt").is_file())
        self.assertTrue((self.logs / "nested" / "ses_nested.jsonl").is_file())
        self.assertEqual(
            {entry["session_id"] for entry in ui_logs.list_recent_logs(self.logs)},
            {"ses_alpha", "ses_beta", "ses_gamma", "link", "escape"},
        )

    def test_the_links_prove_following_listing_and_the_escape_refusal(self):
        # The escape link points at a real file outside the logs dir: it is
        # listed (`p.is_file()` follows) but reading it is the invalid path.
        listed = {
            entry["session_id"]: entry["size_bytes"]
            for entry in ui_logs.list_recent_logs(self.logs)
        }
        self.assertEqual(listed["escape"], (self.tree / "outside.jsonl").stat().st_size)
        for name in ("escape", "dl"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError) as caught:
                    ui_logs.read_log_tail(self.logs, name)
                self.assertEqual(str(caught.exception), "Invalid log path")
        inside = ui_logs.read_log_tail(self.logs, "link")
        self.assertEqual(inside["session_id"], "link")
        self.assertEqual(inside["total_lines"], 3)

    def test_the_long_log_pins_both_tail_clamps(self):
        self.assertEqual(overview_parity.LONG_LOG_LINES, 1205)
        full = ui_logs.read_log_tail(
            self.logs, overview_parity.LONG_LOG, tail=99999
        )
        self.assertEqual(full["total_lines"], overview_parity.LONG_LOG_LINES)
        self.assertEqual(len(full["lines"]), 1000)
        self.assertEqual(len(ui_logs.read_log_tail(self.logs, overview_parity.LONG_LOG, tail=0)["lines"]), 1)


class TestOverviewCases(unittest.TestCase):
    def test_the_fifteen_requests_and_their_python_statuses(self):
        self.assertEqual(
            [
                (case["path"], case["expect"])
                for case in overview_parity.request_cases()
            ],
            [
                ("/api/tasks", 200),
                ("/api/tasks?force=1", 200),
                ("/api/logs", 200),
                ("/api/logs?id=ses_alpha", 200),
                ("/api/logs?id=ses_gamma&tail=2", 200),
                ("/api/logs?id=ses_alpha&tail=0", 200),
                ("/api/logs?id=ses_gamma&tail=99999", 200),
                ("/api/logs?id=ses_gamma", 200),
                ("/api/logs?id=ses_gamma&tail=nope", 200),
                ("/api/logs?id=link", 200),
                ("/api/logs?id=escape", 400),
                ("/api/logs?id=dl", 400),
                ("/api/logs?id=missing", 404),
                ("/api/logs?id=../etc/passwd", 400),
                ("/api/logs?id=bad/name", 400),
            ],
        )

    def test_the_known_logs_are_the_seeded_ones(self):
        self.assertEqual(overview_parity.KNOWN_LOG, "ses_alpha")
        self.assertEqual(overview_parity.LONG_LOG, "ses_gamma")


class TestOverviewCompare(unittest.TestCase):
    """A stub pair proves OK and DIFF without cargo or belphegord."""

    CASES = [
        {"path": "/api/tasks", "expect": 200},
        {"path": "/api/logs", "expect": 200},
    ]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.roots = (str(Path(self.tmp.name) / "py"), str(Path(self.tmp.name) / "rs"))

    def _server(self, payloads: dict[str, bytes]) -> str:
        handler = type("Stub", (_StubServer,), {"payloads": payloads})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _run(self, root: str, total_bytes: int, mtime: int) -> int:
        python_root, _rust_root = self.roots
        python = {
            "/api/tasks": json.dumps(
                {
                    "root": f"{python_root}/tasks",
                    "exists": True,
                    "total_bytes": 19,
                    "count": 1,
                    "dirs": [{"name": "task-b", "size_bytes": 3, "mtime": 1}],
                }
            ).encode("utf-8"),
            "/api/logs": json.dumps(
                {"recent_logs": [{"session_id": "ses_alpha", "size_bytes": 81, "mtime": 1}]}
            ).encode("utf-8"),
        }
        rust = {
            "/api/tasks": json.dumps(
                {
                    "root": f"{root}/tasks",
                    "exists": True,
                    "total_bytes": total_bytes,
                    "count": 1,
                    "dirs": [{"name": "task-b", "size_bytes": 3, "mtime": mtime}],
                }
            ).encode("utf-8"),
            "/api/logs": json.dumps(
                {"recent_logs": [{"session_id": "ses_alpha", "size_bytes": 81, "mtime": mtime}]}
            ).encode("utf-8"),
        }
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = overview_parity.run_compare(
                self._server(python), self._server(rust), self.CASES, self.roots
            )
        self.output = output.getvalue()
        return code

    def test_a_different_root_and_mtime_are_not_a_diff(self):
        self.assertEqual(self._run(self.roots[1], 19, 2), 0, self.output)
        self.assertIn("OK /api/tasks", self.output)
        self.assertIn("OK /api/logs", self.output)

    def test_a_different_size_is_a_diff(self):
        self.assertEqual(self._run(self.roots[1], 20, 2), 1)
        self.assertIn("DIFF /api/tasks", self.output)
        self.assertIn("$.total_bytes: 19 != 20", self.output)


class TestOverviewPythonOnly(unittest.TestCase):
    """`--python-only` proves the fixture and mask without belphegord."""

    def test_python_only_run_pins_every_case(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "parity" / "overview_parity.py"),
                "--python-only",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK /api/tasks?force=1", result.stdout)
        self.assertIn("15/15 requests OK (python-only)", result.stdout)


@unittest.skipUnless(
    os.environ.get("BELPHEGOR_RUST_PARITY") == "1",
    "set BELPHEGOR_RUST_PARITY=1 to build belphegord and compare the overview endpoints",
)
class TestOverviewParityRust(unittest.TestCase):
    def test_belphegord_matches_the_python_overview(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "parity" / "overview_parity.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK /api/tasks", result.stdout)


class TestAttachmentCases(unittest.TestCase):
    """The pinned request set: 49 requests, ids mirrored, statuses fixed."""

    IDS = {
        key: f"1798{index:015d}"
        for index, (key, _name, _data, _mime) in enumerate(attachment_parity.UPLOADS)
    }

    def cases(self) -> list[dict]:
        return attachment_parity.build_cases(self.IDS)

    def test_the_forty_nine_requests_and_their_python_statuses(self):
        cases = self.cases()
        self.assertEqual(len(cases), 49)
        statuses = {case["name"]: case["expect"] for case in cases}
        self.assertEqual(statuses["default_png"], 200)
        self.assertEqual(statuses["default_charset"], 200)
        self.assertEqual(statuses["default_bigjson"], 200)
        self.assertEqual(statuses["download_html"], 200)
        self.assertEqual(statuses["reject_empty_id"], 400)
        self.assertEqual(statuses["reject_not_an_id"], 404)
        self.assertEqual(statuses["reject_traversal"], 400)
        self.assertEqual(statuses["reject_traversal_encoded"], 400)
        self.assertEqual(statuses["reject_unknown_id"], 404)
        self.assertEqual(statuses["reject_link_row"], 404)
        self.assertEqual(statuses["reject_missing_file"], 404)
        self.assertEqual(statuses["reject_row_over_cap"], 400)
        self.assertEqual(statuses["reject_file_over_cap"], 400)
        self.assertEqual(statuses["whitespace_id"], 200)
        for method in attachment_parity.METHODS:
            self.assertEqual(statuses[f"method_{method.lower()}"], 404)

    def test_the_paths_carry_the_mirrored_and_pinned_ids(self):
        cases = {case["name"]: case for case in self.cases()}
        self.assertEqual(
            cases["default_png"]["path"],
            f"{attachment_parity.ATTACHMENT_PATH}?id={self.IDS['png']}",
        )
        self.assertEqual(
            cases["download_png"]["path"],
            f"{attachment_parity.ATTACHMENT_PATH}?id={self.IDS['png']}&download=1",
        )
        self.assertEqual(
            cases["reject_unknown_id"]["path"],
            f"{attachment_parity.ATTACHMENT_PATH}?id={attachment_parity.UNKNOWN_ID}",
        )
        self.assertEqual(
            cases["method_head"]["method"], "HEAD"
        )
        self.assertEqual(
            cases["reject_row_over_cap"]["path"],
            f"{attachment_parity.ATTACHMENT_PATH}?id={attachment_parity.ROW_CAP_ID}",
        )
        self.assertEqual(
            cases["reject_file_over_cap"]["path"],
            f"{attachment_parity.ATTACHMENT_PATH}?id={attachment_parity.FILE_CAP_ID}",
        )


class TestAttachmentAssets(unittest.TestCase):
    """The embedded assets must be the Python source, byte for byte."""

    def test_the_stylesheet_is_python_page_css(self):
        expected = attachment_preview._page_css().encode("utf-8")
        self.assertEqual(
            (ROOT / "rust" / "assets" / "attachment_preview.css").read_bytes(), expected
        )

    def test_the_latin_fold_table_matches_unicodedata(self):
        text = (ROOT / "rust" / "assets" / "nfkd_latin.rs").read_text(encoding="utf-8")
        rows = re.findall(
            r"\('\\u\{([0-9a-f]+)\}', \"((?:[^\"\\\\]|\\\\.)*)\"\),", text
        )
        expected = []
        for cp in range(0xA0, 0x180):
            folded = (
                unicodedata.normalize("NFKD", chr(cp))
                .encode("ascii", "ignore")
                .decode("ascii")
            )
            if folded:
                expected.append((cp, folded))
        self.assertEqual([(int(cp, 16), value) for cp, value in rows], expected)
        # `binary_search_by_key` in `attachment.rs` needs the rows sorted.
        codepoints = [int(cp, 16) for cp, _value in rows]
        self.assertEqual(codepoints, sorted(codepoints))


class _AttachmentStub(http.server.BaseHTTPRequestHandler):
    responses: dict[str, tuple[int, dict[str, str], bytes]] = {}

    def do_GET(self):  # noqa: N802 - http.server API
        status, headers, body = self.responses.get(self.path, (404, {}, b""))
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep the test output clean
        pass


class TestAttachmentCompare(unittest.TestCase):
    """A stub pair proves OK and DIFF without cargo or belphegord."""

    CASES = [
        {
            "name": "raster",
            "path": "/api/kanban/attachment?id=1",
            "expect": 200,
            "method": "GET",
        }
    ]
    HEADERS = {"Content-Type": "image/png", "X-Content-Type-Options": "nosniff"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _server(self, responses: dict[str, tuple[int, dict[str, str], bytes]]) -> str:
        handler = type("Stub", (_AttachmentStub,), {"responses": responses})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _run(self, rust_body: bytes = b"png") -> int:
        python = self._server(
            {"/api/kanban/attachment?id=1": (200, self.HEADERS, b"png")}
        )
        rust = self._server(
            {"/api/kanban/attachment?id=1": (200, self.HEADERS, rust_body)}
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = attachment_parity.run_compare(
                python, rust, self.CASES, self.tmp.name
            )
        self.output = output.getvalue()
        return code

    def test_matching_downloads_are_ok(self):
        self.assertEqual(self._run(), 0, self.output)
        self.assertIn("OK raster", self.output)
        self.assertIn("1/1 requests OK", self.output)

    def test_a_mutated_body_is_a_diff(self):
        self.assertEqual(self._run(rust_body=b"png!"), 1)
        self.assertIn("DIFF raster", self.output)
        self.assertIn("body 3 != 4 bytes", self.output)

    def test_a_missing_header_is_a_diff(self):
        python = {
            "status": 200,
            "headers": {"content-type": "image/png"},
            "body": b"png",
            "error": None,
        }
        rust = {"status": 200, "headers": {}, "body": b"png", "error": None}
        self.assertEqual(
            attachment_parity.diff_answers(python, rust),
            ["header content-type: 'image/png' != None"],
        )

    def test_a_bare_404_ignores_the_framing_content_length(self):
        python = {"status": 404, "headers": {}, "body": b"", "error": None}
        rust = {
            "status": 404,
            "headers": {"content-length": "0"},
            "body": b"",
            "error": None,
        }
        self.assertEqual(attachment_parity.diff_answers(python, rust), [])


class TestAttachmentPythonOnly(unittest.TestCase):
    """`--python-only` proves the fixture and mask without belphegord."""

    def test_python_only_run_pins_every_case(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "parity" / "attachment_parity.py"),
                "--python-only",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK reject_traversal", result.stdout)
        self.assertIn("49/49 requests OK (python-only)", result.stdout)


@unittest.skipUnless(
    os.environ.get("BELPHEGOR_RUST_PARITY") == "1",
    "set BELPHEGOR_RUST_PARITY=1 to build belphegord and compare the attachment route",
)
class TestAttachmentParityRust(unittest.TestCase):
    def test_belphegord_serves_attachments_like_python(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "parity" / "attachment_parity.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK default_png", result.stdout)
        self.assertIn("49/49 requests OK", result.stdout)


class TestSettingsMask(unittest.TestCase):
    """Only the scenario root and the build metadata may be masked."""

    ROOTS = ("/tmp/settings-parity-abc/defaults",)

    def test_the_root_and_build_metadata_are_masked(self):
        raw = json.dumps(
            {
                "config_path": f"{self.ROOTS[0]}/config.toml",
                "BELPHEGOR_VERSION": "1.0.0+build.610.434af87",
            }
        )
        self.assertEqual(
            settings_parity.mask_string(raw, self.ROOTS),
            '{"config_path": "<tmp>/config.toml", '
            '"BELPHEGOR_VERSION": "1.0.0<build>"}',
        )

    def test_dirty_build_metadata_is_masked(self):
        self.assertEqual(
            settings_parity.mask_string(
                "1.0.0+build.610.434af87.dirty", self.ROOTS
            ),
            "1.0.0<build>",
        )

    def test_counts_booleans_and_lists_survive(self):
        self.assertEqual(
            (
                settings_parity.EDITABLE_COUNT,
                settings_parity.VALUE_COUNT,
                settings_parity.SECRET_COUNT,
                settings_parity.RESTART_COUNT,
            ),
            (30, 43, 2, 26),
        )
        body = {
            "values": {f"VALUE_{i}": f"v{i}" for i in range(43)},
            "secrets": {"WEBHOOK_SECRET": True, "OPENCODE_CONFIG_CONTENT": False},
            "restart_keys": [f"KEY_{i}" for i in range(26)],
            "editable": {f"EDITABLE_{i}": "" for i in range(30)},
        }
        self.assertEqual(settings_parity.normalize(body, self.ROOTS), body)

    def test_a_changed_value_is_still_a_diff(self):
        left = settings_parity.normalize({"BELPHEGOR_MAX_CONCURRENT": "5"}, self.ROOTS)
        right = settings_parity.normalize({"BELPHEGOR_MAX_CONCURRENT": "7"}, self.ROOTS)
        self.assertTrue(check_parity.compare(left, right))

    def test_a_reordered_key_is_still_a_diff(self):
        left = {"BELPHEGOR_AGENT_PROVIDER": "claude", "BELPHEGOR_MAX_CONCURRENT": "5"}
        right = {"BELPHEGOR_MAX_CONCURRENT": "5", "BELPHEGOR_AGENT_PROVIDER": "claude"}
        # The parsed compare sorts keys; the ordered walk and the raw body catch it.
        self.assertEqual(
            check_parity.compare(
                settings_parity.normalize(left, self.ROOTS),
                settings_parity.normalize(right, self.ROOTS),
            ),
            [],
        )
        self.assertTrue(
            check_parity.compare_key_order(
                check_parity.key_order(left), check_parity.key_order(right)
            )
        )
        self.assertTrue(
            settings_parity.diff_bodies(
                json.dumps(left), json.dumps(right), self.ROOTS
            )
        )

    def test_a_separator_change_is_still_a_diff(self):
        self.assertEqual(
            settings_parity.diff_bodies('{"a":"1"}', '{"a":"1"}', self.ROOTS), []
        )
        self.assertTrue(
            settings_parity.diff_bodies('{"a":"1"}', '{"a": "1"}', self.ROOTS)
        )

    def test_normalize_is_idempotent(self):
        once = settings_parity.normalize(
            {
                "config_path": f"{self.ROOTS[0]}/config.toml",
                "BELPHEGOR_VERSION": "1.0.0+build.610.434af87",
            },
            self.ROOTS,
        )
        self.assertEqual(settings_parity.normalize(once, self.ROOTS), once)


class TestSettingsCases(unittest.TestCase):
    """The seeded scenarios and the three requests each one runs."""

    def test_the_three_requests_and_their_python_statuses(self):
        self.assertEqual(
            [
                (case["path"], case["expect"])
                for case in settings_parity.request_cases()
            ],
            [
                ("/api/settings", 200),
                ("/api/settings/meta", 200),
                ("/api/settings", 200),
            ],
        )

    def test_the_two_scenarios_seed_the_stated_settings(self):
        scenarios = settings_parity.scenarios()
        self.assertEqual([scenario["name"] for scenario in scenarios], ["defaults", "secrets"])
        defaults, secrets = scenarios
        self.assertEqual(defaults["secrets"], ())
        self.assertIn("max_concurrent = 5", defaults["toml"])
        self.assertIn('opencode_agent = "  build  "', defaults["toml"])
        self.assertNotIn("[secrets]", defaults["toml"])
        self.assertIn("[secrets]", secrets["toml"])
        self.assertEqual(secrets["secrets"], ("toml-s3cret-token", "env-s3cret-token"))
        seeded = secrets["toml"] + json.dumps(secrets["env"])
        for token in secrets["secrets"]:
            self.assertIn(token, seeded)

    def test_seed_scenario_writes_one_config_and_one_env_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            config_path, env = settings_parity.seed_scenario(
                tree, settings_parity.scenarios()[0]
            )
            self.assertEqual(config_path, tree / "config.toml")
            self.assertTrue(config_path.is_file())
            self.assertNotIn("{root}", config_path.read_text(encoding="utf-8"))
            self.assertEqual(env["BELPHEGOR_CONFIG_FILE"], str(config_path))
            self.assertEqual(
                env["BELPHEGOR_ENV_FILE"], str(tree / "home" / ".config" / "belphegor" / "env")
            )
            self.assertEqual(env["BELPHEGOR_REPOS_ROOT"], str(tree / "repos"))


class TestSettingsParityPythonOnly(unittest.TestCase):
    """`--python-only` proves the fixture and mask without belphegord."""

    def test_python_only_run_pins_every_case(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "parity" / "settings_parity.py"),
                "--python-only",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK /api/settings", result.stdout)
        self.assertIn("OK /api/settings/meta", result.stdout)
        self.assertIn("6/6 requests OK (python-only)", result.stdout)


@unittest.skipUnless(
    os.environ.get("BELPHEGOR_RUST_PARITY") == "1",
    "set BELPHEGOR_RUST_PARITY=1 to build belphegord and compare the settings endpoints",
)
class TestSettingsParityRust(unittest.TestCase):
    def test_belphegord_matches_the_python_settings(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "parity" / "settings_parity.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK /api/settings", result.stdout)


class TestToolsModelsMask(unittest.TestCase):
    """Only the scenario root and `catalogs.opencode.fetched_at` may be masked."""

    ROOTS = ("/tmp/tools-models-parity-abc/one_tool",)

    def test_the_root_and_fetched_at_are_masked(self):
        body = {
            "models": [{"id": "google/gemini-2.5-pro", "input_per_m": 1.25}],
            "opencode_models": [{"id": "opencode/x", "label": "opencode/x"}],
            "catalogs": {
                "opencode": {
                    "source": "binary",
                    "refreshing": False,
                    "available": True,
                    "fetched_at": 1700000000,
                    "count": 3,
                }
            },
        }
        masked = tools_models_parity.normalize(body, self.ROOTS)
        self.assertEqual(
            masked["catalogs"]["opencode"]["fetched_at"],
            tools_models_parity.FETCHED_AT_MASK,
        )
        self.assertEqual(masked["catalogs"]["opencode"]["count"], 3)
        self.assertEqual(masked["models"], body["models"])
        self.assertEqual(
            tools_models_parity.normalize(
                {"config_path": f"{self.ROOTS[0]}/config.toml"}, self.ROOTS
            ),
            {"config_path": "<tmp>/config.toml"},
        )

    def test_a_missing_cache_leaves_fetched_at_none_and_unrelated_keys_alone(self):
        body = {
            "fetched_at": 123,
            "catalogs": {"opencode": {"fetched_at": None}},
        }
        self.assertEqual(
            tools_models_parity.normalize(body, self.ROOTS),
            {"fetched_at": 123, "catalogs": {"opencode": {"fetched_at": None}}},
        )

    def test_two_temproots_and_fetched_at_values_are_not_a_diff(self):
        left = tools_models_parity.normalize(
            {
                "root": "/tmp/a/one_tool",
                "catalogs": {"opencode": {"fetched_at": 1, "count": 3}},
            },
            ("/tmp/a",),
        )
        right = tools_models_parity.normalize(
            {
                "root": "/tmp/b/one_tool",
                "catalogs": {"opencode": {"fetched_at": 2, "count": 3}},
            },
            ("/tmp/b",),
        )
        self.assertEqual(check_parity.compare(left, right), [])

    def test_a_changed_value_is_still_a_diff(self):
        left = tools_models_parity.normalize(
            {"catalogs": {"opencode": {"fetched_at": 1, "count": 3}}},
            self.ROOTS,
        )
        right = tools_models_parity.normalize(
            {"catalogs": {"opencode": {"fetched_at": 2, "count": 4}}},
            self.ROOTS,
        )
        diffs = check_parity.compare(left, right)
        self.assertTrue(diffs)
        self.assertTrue(any("count" in line for line in diffs), diffs)

    def test_raw_bodies_mask_root_and_fetched_at(self):
        raw = (
            '{"catalogs":{"opencode":{"fetched_at": 1700000000,'
            f'"path":"{self.ROOTS[0]}/x"}}}}'
        )
        masked = tools_models_parity.mask_raw(raw, self.ROOTS)
        self.assertIn('"fetched_at": "<fetched_at>"', masked)
        self.assertIn('"path":"<tmp>/x"', masked)
        self.assertNotIn("1700000000", masked)
        self.assertNotIn(self.ROOTS[0], masked)
        self.assertEqual(tools_models_parity.mask_raw(masked, self.ROOTS), masked)

    def test_raw_separator_and_order_changes_are_still_diffs(self):
        self.assertEqual(
            tools_models_parity.diff_bodies('{"a":"1"}', '{"a":"1"}', self.ROOTS), []
        )
        self.assertTrue(
            tools_models_parity.diff_bodies('{"a":"1"}', '{"a": "1"}', self.ROOTS)
        )
        self.assertTrue(
            tools_models_parity.diff_bodies('{"a":"1","b":"2"}', '{"b":"2","a":"1"}', self.ROOTS)
        )

    def test_normalize_is_idempotent(self):
        once = tools_models_parity.normalize(
            {
                "root": f"{self.ROOTS[0]}/config.toml",
                "catalogs": {"opencode": {"fetched_at": 1700000000, "count": 3}},
            },
            self.ROOTS,
        )
        self.assertEqual(tools_models_parity.normalize(once, self.ROOTS), once)


class TestToolsModelsScenarios(unittest.TestCase):
    """The seeded scenarios, their fixtures and the request corpus."""

    def test_the_seventeen_requests_and_their_python_statuses(self):
        cases = tools_models_parity.request_cases()
        self.assertEqual({case["expect"] for case in cases}, {200})
        paths = [case["path"] for case in cases]
        self.assertEqual(paths[0], "/api/tools")
        self.assertEqual(paths.count("/api/models"), 2)
        for path in (
            "/api/models?q=gemini",
            "/api/models?q=%20GEMINI%20",
            "/api/models?q=missing",
            "/api/models?limit=1",
            "/api/models?limit=0",
            "/api/models?limit=-5",
            "/api/models?limit=2001",
            "/api/models?limit=abc",
            "/api/models?limit=3.5",
            "/api/models?q=gemini&q=claude",
            "/api/models?limit=1&limit=2",
            "/api/models?q=&q=gemini",
            "/api/models?limit=&limit=2",
            "/api/models?q=&limit=",
        ):
            with self.subTest(path=path):
                self.assertIn(path, paths)
        self.assertEqual(paths[-1], "/api/models")

    def test_the_four_scenarios_and_their_configs(self):
        scenarios = tools_models_parity.scenarios()
        self.assertEqual(
            [scenario["name"] for scenario in scenarios],
            ["empty", "one_tool", "unavailable_tool", "inline_tools"],
        )
        empty, one_tool, unavailable, inline = scenarios
        self.assertNotIn("[tools", empty["toml"])
        self.assertFalse(empty["models"])
        self.assertIn("[tools.gh]", one_tool["toml"])
        self.assertIn('description = "GitHub CLI as the user"', one_tool["toml"])
        self.assertIn('check = "true"', one_tool["toml"])
        self.assertTrue(one_tool["models"])
        self.assertIn("BELPHEGOR_OPENCODE_BIN", one_tool["env"])
        self.assertFalse(unavailable["models"])
        self.assertIn('check = "false"', unavailable["toml"])
        self.assertIn("enabled = true", unavailable["toml"])
        self.assertIn('[tools."Bad Kind"]', unavailable["toml"])
        self.assertIn('[tools.array]\ndescription = ["x"]', unavailable["toml"])
        self.assertEqual(
            tools_models_parity.EXPECTED_TOOLS["unavailable_tool"][1],
            {"kind": "array", "description": "['x']", "state": "enabled"},
        )
        self.assertNotIn("BELPHEGOR_OPENCODE_BIN", unavailable["env"])
        self.assertFalse(inline["models"])
        self.assertIn("tools = { zeta =", inline["toml"])
        self.assertLess(inline["toml"].index("zeta"), inline["toml"].index("alpha"))
        self.assertEqual(
            [tool["kind"] for tool in tools_models_parity.EXPECTED_TOOLS["inline_tools"]],
            ["zeta", "alpha"],
        )
        self.assertEqual(inline["env"], {})

    def test_seed_scenario_isolates_env_and_writes_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve() / "one_tool"
            config_path, env = tools_models_parity.seed_scenario(
                tree, tools_models_parity.scenarios()[1]
            )
            self.assertEqual(config_path, tree / "config.toml")
            self.assertIn("[tools.gh]", config_path.read_text(encoding="utf-8"))
            self.assertEqual(env["PATH"], str(tree / "bin"))
            self.assertEqual(env["HOME"], str(tree / "home"))
            self.assertEqual(env["BELPHEGOR_CONFIG_FILE"], str(config_path))
            self.assertEqual(
                env["BELPHEGOR_ENV_FILE"],
                str(tree / "home" / ".config" / "belphegor" / "env"),
            )
            self.assertEqual(
                env["BELPHEGOR_BOARD_DB"], str(tree / "board.sqlite3")
            )
            self.assertEqual(env["BELPHEGOR_STATE_ROOT"], str(tree / "state"))
            self.assertEqual(env["BELPHEGOR_PRICING_URL"], "off")
            self.assertEqual(
                env["BELPHEGOR_MODEL_CATALOG_TIMEOUT"],
                tools_models_parity.OPENCODE_MODEL_TIMEOUT,
            )
            self.assertEqual(
                env["BELPHEGOR_OPENCODE_BIN"], str(tree / "bin" / "opencode")
            )
            self.assertEqual(
                sorted(path.name for path in (tree / "bin").iterdir()), ["opencode"]
            )
            script = tree / "bin" / "opencode"
            self.assertTrue(os.access(script, os.X_OK))
            cache = json.loads(
                (tree / "state" / "openrouter-pricing-cache.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                cache["fetched_at"], tools_models_parity.PRICING_FETCHED_AT
            )
            self.assertIn("google/gemini-2.5-pro", cache["models"])
            self.assertIn("gemini-2.5-pro", cache["models"])
            self.assertNotEqual(
                cache["models"]["google/gemini-2.5-pro"],
                cache["models"]["gemini-2.5-pro"],
            )
            # The fake opencode emits the CR/blank/no-slash fixture once only.
            first = subprocess.run([str(script), "models"], capture_output=True)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(first.stdout, tools_models_parity.OPENCODE_OUTPUT.encode())
            self.assertIn(b"\r\r", first.stdout)
            self.assertIn(b"\n\n", first.stdout)
            second = subprocess.run([str(script), "models"], capture_output=True)
            self.assertNotEqual(second.returncode, 0)

    def test_empty_and_unavailable_scenarios_seed_no_model_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            for scenario in tools_models_parity.scenarios():
                if scenario["name"] == "one_tool":
                    continue
                with self.subTest(name=scenario["name"]):
                    tree = base / scenario["name"]
                    _config_path, env = tools_models_parity.seed_scenario(
                        tree, scenario
                    )
                    self.assertNotIn("BELPHEGOR_OPENCODE_BIN", env)
                    self.assertFalse(
                        (tree / "state" / "openrouter-pricing-cache.json").exists()
                    )
                    self.assertFalse((tree / "bin" / "opencode").exists())


class TestToolsModelsPythonOnly(unittest.TestCase):
    """`--python-only` proves the fixtures and mask without belphegord."""

    def test_python_only_run_pins_every_case(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "parity" / "tools_models_parity.py"),
                "--python-only",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK /api/tools", result.stdout)
        self.assertIn("OK /api/models?q=gemini", result.stdout)
        self.assertIn("68/68 requests OK (python-only)", result.stdout)


@unittest.skipUnless(
    os.environ.get("BELPHEGOR_RUST_PARITY") == "1",
    "set BELPHEGOR_RUST_PARITY=1 to build belphegord and compare the tools/models endpoints",
)
class TestToolsModelsParityRust(unittest.TestCase):
    def test_belphegord_matches_the_python_tools_and_models(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "parity" / "tools_models_parity.py"),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK /api/tools", result.stdout)


DELETE_TARGET_CARD = "1700000000000000123"
DELETE_OTHER_CARD = "1700000000000000006"
DELETE_TARGET_ATTACHMENT = "1798000000000000101"
DELETE_FIXTURE_ATTACHMENT = "1700000000000000012"


class TestDeleteParityCases(unittest.TestCase):
    def _cases(self):
        return delete_parity.request_cases(DELETE_TARGET_CARD)

    def test_cases_are_the_five_refusals_then_success(self):
        cases = self._cases()
        self.assertEqual(
            [case["name"] for case in cases],
            [
                "missing_card_id",
                "invalid_card_id",
                "unknown_card",
                "cross_origin",
                "chunked_no_length",
                "delete_card",
            ],
        )
        self.assertEqual({case["path"] for case in cases}, {delete_parity.DELETE_PATH})
        self.assertEqual(
            [case["expect"] for case in cases],
            [400, 400, 404, 403, 400, 200],
        )
        self.assertEqual(json.loads(cases[0]["body"]), {})
        self.assertEqual(json.loads(cases[1]["body"]), {"card_id": "bad/id"})
        self.assertEqual(
            json.loads(cases[2]["body"]), {"card_id": delete_parity.UNKNOWN_CARD}
        )
        self.assertEqual(cases[2]["error"], delete_parity.UNKNOWN_CARD_ERROR)
        self.assertEqual(cases[3]["origin"], write_parity.CROSS_ORIGIN)
        self.assertEqual(cases[3]["error"], write_parity.CROSS_ORIGIN_ERROR)
        self.assertEqual(json.loads(cases[3]["body"]), {"card_id": DELETE_TARGET_CARD})
        self.assertIs(cases[4]["chunked"], True)
        self.assertEqual(json.loads(cases[4]["body"]), {"card_id": DELETE_TARGET_CARD})
        self.assertEqual(
            json.loads(cases[5]["body"]), {"card_id": DELETE_TARGET_CARD}
        )

    def test_only_refusals_are_no_write(self):
        cases = self._cases()
        self.assertEqual(
            [case["name"] for case in cases if case.get("no_write")],
            [
                "missing_card_id",
                "invalid_card_id",
                "unknown_card",
                "cross_origin",
                "chunked_no_length",
            ],
        )
        self.assertEqual(
            {
                case["name"]: case["error"]
                for case in cases
                if case.get("error")
            },
            {
                "missing_card_id": "card_id is required",
                "invalid_card_id": "invalid card_id",
                "unknown_card": delete_parity.UNKNOWN_CARD_ERROR,
                "cross_origin": write_parity.CROSS_ORIGIN_ERROR,
                "chunked_no_length": "card_id is required",
            },
        )

    def test_success_body_is_pinned_exactly(self):
        case = self._cases()[-1]
        verify = case["verify"]
        self.assertEqual(
            verify(
                {
                    "body": {
                        "ok": True,
                        "card_id": DELETE_TARGET_CARD,
                        "deleted": True,
                    }
                }
            ),
            [],
        )
        for bad in (
            {"body": {"ok": True, "card_id": DELETE_TARGET_CARD, "deleted": False}},
            {"body": {"ok": True, "deleted": True}},
            {"body": None},
        ):
            with self.subTest(bad=bad):
                self.assertTrue(verify(bad))


def _make_private_dir(path: Path) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir()
        os.chmod(directory, 0o700)
    os.chmod(path, 0o700)


class TestDeleteArtifactsSeed(unittest.TestCase):
    def test_seed_artifacts_matches_both_sides_and_keeps_prompt_store_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            info = delete_parity.build_info(
                DELETE_TARGET_CARD,
                DELETE_OTHER_CARD,
                DELETE_TARGET_ATTACHMENT,
                DELETE_FIXTURE_ATTACHMENT,
            )
            sides = {}
            for name in ("python", "rust"):
                side = delete_parity.Side(name, root / name)
                delete_parity.seed_artifacts(
                    side, DELETE_TARGET_CARD, DELETE_OTHER_CARD
                )
                sides[name] = side
            for attr in ("state", "tasks"):
                self.assertEqual(
                    delete_parity.scan_tree(getattr(sides["python"], attr)),
                    delete_parity.scan_tree(getattr(sides["rust"], attr)),
                )
            state_paths = {
                row["path"] for row in delete_parity.scan_tree(sides["python"].state)
            }
            for path in (
                f"reports/{DELETE_TARGET_CARD}_latest.json",
                f"reports/{DELETE_TARGET_CARD}.prs.json",
                f"reports/{DELETE_OTHER_CARD}_latest.json",
                f"verification/{DELETE_TARGET_CARD}.json",
                f"verification/{DELETE_OTHER_CARD}.json",
                f"runs/{DELETE_TARGET_CARD}/{delete_parity.TARGET_SESSION}/events.jsonl",
                f"runs/{DELETE_OTHER_CARD}/{delete_parity.OTHER_SESSION}/events.jsonl",
                f"logs/{delete_parity.SESSION_LOG_NAME}",
                "prompt-overrides.json",
            ):
                self.assertIn(path, state_paths)
            task_paths = {
                row["path"] for row in delete_parity.scan_tree(sides["python"].tasks)
            }
            for path in (
                f"parity-repo-task-{DELETE_TARGET_CARD}-wip/file.txt",
                f"task-{DELETE_TARGET_CARD}-slug/file.txt",
                f"{delete_parity.UNRELATED_TASK_DIR}/keep.txt",
            ):
                self.assertIn(path, task_paths)
            prompt = sides["python"].state / "prompt-overrides.json"
            self.assertEqual(
                oct(prompt.stat().st_mode & 0o777), "0o600"
            )
            self.assertEqual(
                json.loads(prompt.read_text(encoding="utf-8")),
                {
                    "version": 1,
                    "overrides": {
                        delete_parity.PROMPT_OVERRIDE_UNIT: delete_parity.PROMPT_OVERRIDE_TEXT
                    },
                    "cards": {
                        DELETE_TARGET_CARD: delete_parity.TARGET_EXTRA,
                        DELETE_OTHER_CARD: delete_parity.OTHER_EXTRA,
                    },
                },
            )
            self.assertEqual(
                info["prompt_store_expected"],
                {
                    "version": 1,
                    "overrides": {
                        delete_parity.PROMPT_OVERRIDE_UNIT: delete_parity.PROMPT_OVERRIDE_TEXT
                    },
                    "cards": {DELETE_OTHER_CARD: delete_parity.OTHER_EXTRA},
                },
            )


class TestDeleteSnapshotMasking(unittest.TestCase):
    def _build_side(self, root: Path, name: str):
        side = delete_parity.Side(name, root / name)
        for directory in (
            side.root,
            side.state / "logs",
            side.tasks / "unrelated-dir",
            side.attachments / "17",
        ):
            _make_private_dir(directory)
        log = side.state / "logs" / "ses_keep.jsonl"
        log.write_bytes(b'{"kept": true}\n')
        os.chmod(log, 0o600)
        keep = side.tasks / "unrelated-dir" / "keep.txt"
        keep.write_text("keep\n", encoding="utf-8")
        os.chmod(keep, 0o600)
        attachment = side.attachments / "17" / DELETE_TARGET_ATTACHMENT
        attachment.write_bytes(b"payload\n")
        os.chmod(attachment, 0o600)
        conn = sqlite3.connect(str(side.db))
        try:
            conn.execute(
                "CREATE TABLE attachments (id TEXT, storage_path TEXT)"
            )
            conn.execute(
                "INSERT INTO attachments VALUES (?, ?)",
                (DELETE_TARGET_ATTACHMENT, str(attachment)),
            )
            conn.commit()
        finally:
            conn.close()
        return side

    def test_side_roots_are_masked_but_rows_and_trees_still_compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            python_side = self._build_side(root, "python")
            rust_side = self._build_side(root, "rust")
            python = delete_parity.snapshot_side(python_side)
            rust = delete_parity.snapshot_side(rust_side)
            self.assertEqual(delete_parity.diff_snapshots(python, rust), [])
            self.assertEqual(
                delete_parity.normalize_rows(
                    [{"storage_path": str(python_side.attachments / "17" / "x")}],
                    python_side.root,
                ),
                [{"storage_path": "<root>/attachments/17/x"}],
            )
            self.assertEqual(
                delete_parity.normalize_rows(
                    [{"storage_path": str(rust_side.attachments / "17" / "x")}],
                    rust_side.root,
                ),
                [{"storage_path": "<root>/attachments/17/x"}],
            )

    def test_changed_table_file_mode_content_and_extra_path_are_diffs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            python_side = self._build_side(root, "python")
            rust_side = self._build_side(root, "rust")
            base = delete_parity.snapshot_side(python_side)

            extra = python_side.attachments / "17" / "extra"
            extra.write_bytes(b"extra\n")
            os.chmod(extra, 0o600)
            diffs = delete_parity.diff_snapshots(
                base, delete_parity.snapshot_side(python_side)
            )
            self.assertTrue(any("attachments_tree" in line for line in diffs), diffs)
            extra.unlink()

            log = python_side.state / "logs" / "ses_keep.jsonl"
            os.chmod(log, 0o644)
            diffs = delete_parity.diff_snapshots(
                base, delete_parity.snapshot_side(python_side)
            )
            self.assertTrue(any("0o644" in line for line in diffs), diffs)
            os.chmod(log, 0o600)

            log.write_bytes(b'{"kept": false}\n')
            diffs = delete_parity.diff_snapshots(
                base, delete_parity.snapshot_side(python_side)
            )
            self.assertTrue(any("sha256" in line for line in diffs), diffs)
            log.write_bytes(b'{"kept": true}\n')

            conn = sqlite3.connect(str(python_side.db))
            try:
                conn.execute(
                    "UPDATE attachments SET storage_path = ?",
                    ("17/elsewhere",),
                )
                conn.commit()
            finally:
                conn.close()
            diffs = delete_parity.diff_snapshots(
                base, delete_parity.snapshot_side(python_side)
            )
            self.assertTrue(any("table attachments" in line for line in diffs), diffs)
            self.assertEqual(
                delete_parity.diff_snapshots(
                    delete_parity.snapshot_side(rust_side),
                    delete_parity.snapshot_side(rust_side),
                ),
                [],
            )


def _build_invariant_side(root: Path):
    side = delete_parity.Side("python", root)
    _make_private_dir(side.root)
    for directory in (side.state, side.tasks, side.attachments):
        _make_private_dir(directory)
    info = delete_parity.build_info(
        DELETE_TARGET_CARD,
        DELETE_OTHER_CARD,
        DELETE_TARGET_ATTACHMENT,
        DELETE_FIXTURE_ATTACHMENT,
    )
    target_path = attachment_parity.write_seed_file(
        side.attachments,
        DELETE_TARGET_ATTACHMENT,
        delete_parity.TARGET_ATTACHMENT_BYTES,
    )
    fixture_path = attachment_parity.write_seed_file(
        side.attachments,
        DELETE_FIXTURE_ATTACHMENT,
        delete_parity.FIXTURE_ATTACHMENT_BYTES,
    )
    conn = sqlite3.connect(str(side.db))
    try:
        conn.execute("CREATE TABLE cards (id TEXT PRIMARY KEY, title TEXT)")
        conn.execute(
            "CREATE TABLE comments (id TEXT PRIMARY KEY, card_id TEXT, body TEXT)"
        )
        conn.execute(
            "CREATE TABLE attachments (id TEXT PRIMARY KEY, card_id TEXT,"
            " storage_path TEXT)"
        )
        conn.executemany(
            "INSERT INTO cards VALUES (?, ?)",
            [
                (DELETE_TARGET_CARD, "Delete me"),
                (DELETE_OTHER_CARD, "Other card"),
            ],
        )
        conn.executemany(
            "INSERT INTO comments VALUES (?, ?, ?)",
            [
                ("c1", DELETE_TARGET_CARD, "delete"),
                ("c2", DELETE_OTHER_CARD, "keep"),
            ],
        )
        conn.executemany(
            "INSERT INTO attachments VALUES (?, ?, ?)",
            [
                (
                    DELETE_TARGET_ATTACHMENT,
                    DELETE_TARGET_CARD,
                    str(target_path),
                ),
                (
                    DELETE_FIXTURE_ATTACHMENT,
                    DELETE_OTHER_CARD,
                    str(fixture_path),
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    delete_parity.seed_artifacts(side, DELETE_TARGET_CARD, DELETE_OTHER_CARD)
    initial = delete_parity.snapshot_side(side)
    for rel in (
        f"reports/{DELETE_TARGET_CARD}_latest.json",
        f"reports/{DELETE_TARGET_CARD}.prs.json",
        f"verification/{DELETE_TARGET_CARD}.json",
    ):
        (side.state / rel).unlink()
    shutil.rmtree(side.state / "runs" / info["target_slug"])
    for name in info["target_task_dirs"]:
        shutil.rmtree(side.tasks / name)
    (side.attachments / DELETE_TARGET_ATTACHMENT[:2] / DELETE_TARGET_ATTACHMENT).unlink()
    prompts.set_card_extra(
        DELETE_TARGET_CARD, "", env={"BELPHEGOR_STATE_ROOT": str(side.state)}
    )
    conn = sqlite3.connect(str(side.db))
    try:
        conn.execute("DELETE FROM cards WHERE id = ?", (DELETE_TARGET_CARD,))
        conn.execute(
            "DELETE FROM comments WHERE card_id = ?", (DELETE_TARGET_CARD,)
        )
        conn.execute(
            "DELETE FROM attachments WHERE card_id = ?", (DELETE_TARGET_CARD,)
        )
        conn.commit()
    finally:
        conn.close()
    final = delete_parity.snapshot_side(side)
    return side, info, initial, final


class TestDeleteFinalInvariants(unittest.TestCase):
    def test_clean_delete_passes_all_invariants(self):
        with tempfile.TemporaryDirectory() as tmp:
            side, info, initial, final = _build_invariant_side(Path(tmp) / "python")
            self.assertEqual(
                delete_parity.verify_final_snapshot(
                    "python", initial, final, info
                ),
                [],
            )
            self.assertEqual(
                delete_parity.verify_prompt_store(side, info, label="python"), []
            )

    def test_leftover_missing_or_changed_artifacts_are_diffs(self):
        def leftover_attachment(side, info):
            path = (
                side.attachments
                / DELETE_TARGET_ATTACHMENT[:2]
                / DELETE_TARGET_ATTACHMENT
            )
            path.write_bytes(delete_parity.TARGET_ATTACHMENT_BYTES)
            os.chmod(path, 0o600)

        def missing_session_log(side, info):
            (side.state / "logs" / delete_parity.SESSION_LOG_NAME).unlink()

        def changed_unrelated_report(side, info):
            (side.state / "reports" / f"{DELETE_OTHER_CARD}_latest.json").write_text(
                "mutated\n", encoding="utf-8"
            )

        def leftover_card_row(side, info):
            conn = sqlite3.connect(str(side.db))
            try:
                conn.execute(
                    "INSERT INTO cards VALUES (?, ?)",
                    (DELETE_TARGET_CARD, "Delete me"),
                )
                conn.commit()
            finally:
                conn.close()

        for label, mutate in (
            ("leftover attachment", leftover_attachment),
            ("missing session log", missing_session_log),
            ("changed unrelated report", changed_unrelated_report),
            ("leftover card row", leftover_card_row),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                side, info, initial, _final = _build_invariant_side(
                    Path(tmp) / "python"
                )
                mutate(side, info)
                mutated = delete_parity.snapshot_side(side)
                diffs = delete_parity.verify_final_snapshot(
                    "python", initial, mutated, info
                )
                self.assertTrue(diffs, label)

    def test_prompt_store_mode_and_content_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            side, info, _initial, _final = _build_invariant_side(
                Path(tmp) / "python"
            )
            store = side.state / "prompt-overrides.json"
            os.chmod(store, 0o644)
            diffs = delete_parity.verify_prompt_store(
                side, info, label="python"
            )
            self.assertTrue(any("mode" in line for line in diffs), diffs)
            os.chmod(store, 0o600)
        with tempfile.TemporaryDirectory() as tmp:
            side, info, _initial, _final = _build_invariant_side(
                Path(tmp) / "python"
            )
            prompts.set_card_extra(
                DELETE_TARGET_CARD,
                "still present",
                env={"BELPHEGOR_STATE_ROOT": str(side.state)},
            )
            self.assertTrue(
                delete_parity.verify_prompt_store(side, info, label="python")
            )


class TestDeleteParitySetup(unittest.TestCase):
    def test_missing_binary_is_a_setup_failure(self):
        with mock.patch.object(check_rust, "BINARY", Path("/nonexistent/belphegord")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(delete_parity.main(["--no-build"]), 2)
        self.assertIn("binary missing", err.getvalue())

    def test_missing_cargo_is_a_setup_failure(self):
        err = io.StringIO()
        with mock.patch.object(delete_parity.shutil, "which", return_value=None):
            with contextlib.redirect_stderr(err):
                self.assertEqual(delete_parity.main([]), 2)
        self.assertIn("cargo not found", err.getvalue())


class TestDeleteParityPythonOnly(unittest.TestCase):
    def test_python_only_run_pins_every_case_and_invariant(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "parity" / "delete_parity.py"),
                "--python-only",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK delete_card", result.stdout)
        self.assertIn("OK prompt_store", result.stdout)
        self.assertIn("OK delete_invariants", result.stdout)
        self.assertIn("delete parity: 8/8 checks OK (python-only)", result.stdout)


@unittest.skipUnless(
    os.environ.get("BELPHEGOR_RUST_PARITY") == "1",
    "set BELPHEGOR_RUST_PARITY=1 to build belphegord and compare delete parity",
)
class TestDeleteParityRust(unittest.TestCase):
    def test_belphegord_matches_python_delete_and_artifact_purge(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "parity" / "delete_parity.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK delete_card", result.stdout)
        self.assertIn("OK tables_after_delete", result.stdout)
        self.assertIn("OK state_tree_after_delete", result.stdout)
        self.assertIn("OK tasks_tree_after_delete", result.stdout)
        self.assertIn("OK attachments_tree_after_delete", result.stdout)
        self.assertIn("OK prompt_store", result.stdout)
        self.assertIn("OK delete_invariants", result.stdout)


class TestPromptsMask(unittest.TestCase):
    """Only ISO timestamps may be masked; paths, ids, versions stay exact."""

    ROOT = "/tmp/belphegor-prompts-parity-abc/opencode"

    def test_only_timestamps_are_masked(self):
        payload = {
            "at": "2026-01-01T00:00:00Z",
            "nested": [
                "2026-01-01T00:00:00.123456+02:00",
                "2026-01-01T00:00:00",
            ],
            "path": f"{self.ROOT}/state/prompt-overrides.json",
            "card_id": "1700000000000000006",
            "version": "1.0.0+build.610.434af87",
        }
        self.assertEqual(
            prompts_parity.normalize(payload),
            {
                "at": "<timestamp>",
                "nested": ["<timestamp>", "2026-01-01T00:00:00"],
                "path": f"{self.ROOT}/state/prompt-overrides.json",
                "card_id": "1700000000000000006",
                "version": "1.0.0+build.610.434af87",
            },
        )

    def test_raw_body_masks_timestamps_only(self):
        raw = (
            '{"at":"2026-01-01T00:00:00Z",'
            f'"path":"{self.ROOT}/x","id":"1700000000000000006"}}'
        )
        masked = prompts_parity.mask_raw(raw)
        self.assertEqual(
            masked,
            '{"at":"<timestamp>",'
            f'"path":"{self.ROOT}/x","id":"1700000000000000006"}}',
        )
        self.assertEqual(prompts_parity.mask_raw(masked), masked)

    def test_a_changed_value_is_still_a_diff(self):
        left = prompts_parity.normalize({"warning": "a"})
        right = prompts_parity.normalize({"warning": "b"})
        self.assertTrue(check_parity.compare(left, right))

    def test_reordered_keys_and_separators_are_still_diffs(self):
        left = {"card_id": "1", "warning": "x"}
        right = {"warning": "x", "card_id": "1"}
        self.assertEqual(
            check_parity.compare(
                prompts_parity.normalize(left), prompts_parity.normalize(right)
            ),
            [],
        )
        self.assertTrue(
            check_parity.compare_key_order(
                check_parity.key_order(left), check_parity.key_order(right)
            )
        )
        self.assertEqual(
            prompts_parity.diff_bodies('{"a":"1"}', '{"a":"1"}'), []
        )
        self.assertTrue(
            prompts_parity.diff_bodies('{"a":"1"}', '{"a": "1"}')
        )
        self.assertTrue(
            prompts_parity.diff_bodies('{"a":"1","b":"2"}', '{"b":"2","a":"1"}')
        )

    def test_header_and_status_differences_are_diffs(self):
        python = {
            "status": 200,
            "body": {"a": 1},
            "raw": '{"a": 1}',
            "headers": {
                "Content-Type": "application/json; charset=utf-8",
                "Cache-Control": "no-store",
            },
            "error": None,
        }
        rust = {
            **python,
            "headers": {
                "Content-Type": "application/json; charset=utf-8",
                "Cache-Control": "no-cache",
            },
        }
        self.assertTrue(
            any("Cache-Control" in line for line in prompts_parity.diff_answers(python, rust))
        )
        self.assertTrue(
            any(
                "status" in line
                for line in prompts_parity.diff_answers(
                    python, {**python, "status": 400}
                )
            )
        )

    def test_timestamps_in_answers_are_masked_but_other_values_stay_exact(self):
        left = {
            "status": 200,
            "body": {"warning": "at 2026-01-01T00:00:00Z"},
            "raw": '{"warning": "at 2026-01-01T00:00:00Z"}',
            "headers": {
                "Content-Type": "application/json; charset=utf-8",
                "Cache-Control": "no-store",
            },
            "error": None,
        }
        right = {
            **left,
            "body": {"warning": "at 2026-01-01T00:00:01Z"},
            "raw": '{"warning": "at 2026-01-01T00:00:01Z"}',
        }
        self.assertEqual(prompts_parity.diff_answers(left, right), [])
        changed = {**right, "body": {"warning": "at 2026-01-01T00:00:01Z!"}}
        changed["raw"] = '{"warning": "at 2026-01-01T00:00:01Z!"}'
        self.assertTrue(prompts_parity.diff_answers(left, changed))


class TestPromptsCases(unittest.TestCase):
    """The seeded fixture, scenarios and pinned Python statuses/shape."""

    def test_cases_pin_the_eight_requests_and_statuses(self):
        self.assertEqual(
            [
                (case["path"], case["expect"])
                for case in prompts_parity.request_cases()
            ],
            [
                ("/api/prompts", 200),
                ("/api/prompts/preview?card_id=1700000000000000006", 200),
                ("/api/prompts/preview?card_id=1700000000000000008", 200),
                ("/api/prompts/preview", 200),
                ("/api/prompts/preview?card_id=", 200),
                ("/api/prompts/preview?card_id=bad%20id", 400),
                ("/api/prompts/preview?card_id=1700000000000000999", 400),
                ("/api/prompts", 200),
            ],
        )

    def test_scenarios_pin_provider_and_store_mode(self):
        self.assertEqual(
            [
                (item["name"], item["provider"], item["store"])
                for item in prompts_parity.scenarios()
            ],
            [
                ("opencode", "opencode", "seeded"),
                ("claude", "claude", "seeded"),
                ("corrupt_store", "opencode", "corrupt"),
            ],
        )
        self.assertEqual(prompts_parity.UNIT_COUNT, 24)
        self.assertEqual(
            list(prompts_parity.CARD_EXTRAS),
            [
                prompts_parity.CARD_SECOND,
                prompts_parity.CARD_MAIN,
            ],
        )

    def test_seed_scenario_builds_one_shared_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            config_path, env = prompts_parity.seed_scenario(
                tree, prompts_parity.scenarios()[0]
            )
            self.assertEqual(config_path, tree / "config.toml")
            config_text = config_path.read_text(encoding="utf-8")
            self.assertIn('agent_provider = "opencode"', config_text)
            self.assertIn("run_timeout = 7200", config_text)
            self.assertEqual(env["BELPHEGOR_CONFIG_FILE"], str(config_path))
            self.assertEqual(
                env["BELPHEGOR_PROMPTS_FILE"],
                str(tree / "state" / "prompt-overrides.json"),
            )
            self.assertEqual(env["BELPHEGOR_BOARD_DB"], str(tree / "board.sqlite3"))
            self.assertEqual(env["BELPHEGOR_STATE_ROOT"], str(tree / "state"))
            self.assertEqual(env["BELPHEGOR_TASKS_ROOT"], str(tree / "tasks"))
            self.assertEqual(env["BELPHEGOR_REPOS_ROOT"], str(tree / "repos"))

            store = json.loads(
                (tree / "state" / "prompt-overrides.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                store,
                {
                    "version": 1,
                    "overrides": {"system.identity": prompts_parity.OVERRIDE_TEXT},
                    "cards": prompts_parity.CARD_EXTRAS,
                },
            )
            self.assertEqual(
                list(store["cards"]),
                [prompts_parity.CARD_SECOND, prompts_parity.CARD_MAIN],
            )
            self.assertIn(
                "{{task_id}}", store["overrides"]["system.identity"]
            )
            self.assertEqual(store["overrides"]["system.identity"], prompts_parity.OVERRIDE_TEXT)

            slug = prompts_parity.run_events._slug(
                prompts_parity.CARD_APPROVED, "task"
            )
            events_path = (
                tree / "state" / "runs" / slug / "ses_parity" / "events.jsonl"
            )
            events = [
                json.loads(line)
                for line in events_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(events[0]["type"], "run.started")
            self.assertEqual(events[0]["kind"], "implement")
            self.assertTrue((tree / "repos" / "parity" / ".git").exists())

            conn = sqlite3.connect(str(tree / "board.sqlite3"))
            conn.row_factory = sqlite3.Row
            try:
                labels = {
                    row["title"]
                    for row in conn.execute(
                        "SELECT l.title FROM labels l JOIN card_labels cl "
                        "ON cl.label_id = l.id WHERE cl.card_id = ?",
                        (prompts_parity.CARD_MAIN,),
                    )
                }
                comments = [
                    row["body_text"]
                    for row in conn.execute(
                        "SELECT body_text FROM comments WHERE card_id = ? "
                        "ORDER BY created_at, seq",
                        (prompts_parity.CARD_MAIN,),
                    )
                ]
            finally:
                conn.close()
            self.assertTrue(
                {
                    "bug",
                    "access:gh",
                    "direct",
                    "worktree",
                    "scratch",
                }.issubset(labels),
                labels,
            )
            self.assertEqual(
                comments,
                ["a human note", "a bot note", prompts_parity.PENDING_COMMENT],
            )

    def test_corrupt_store_seeds_invalid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            prompts_parity.seed_scenario(tree, prompts_parity.scenarios()[2])
            self.assertEqual(
                (tree / "state" / "prompt-overrides.json").read_text(encoding="utf-8"),
                prompts_parity.CORRUPT_STORE_TEXT,
            )

    def test_python_server_answers_every_pinned_case_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve() / "opencode"
            config_path, env = prompts_parity.seed_scenario(
                tree, prompts_parity.scenarios()[0]
            )
            with prompts_parity.PythonServer(tree, config_path, env) as server:
                for case in prompts_parity.request_cases():
                    with self.subTest(path=case["path"]):
                        result = prompts_parity.request(server.base_url, case["path"])
                        self.assertEqual(
                            prompts_parity.diff_reference(case, result, "opencode"),
                            [],
                        )
                        self.assertIn(
                            "application/json",
                            result["headers"]["Content-Type"].lower(),
                        )
                        self.assertEqual(
                            result["headers"]["Cache-Control"].lower(), "no-store"
                        )
                prompts = prompts_parity.request(
                    server.base_url, prompts_parity.PROMPTS_PATH
                )
                self.assertEqual(
                    list(prompts["body"]), prompts_parity.PROMPTS_KEYS
                )
                self.assertEqual(len(prompts["body"]["units"]), 24)
                synthetic = prompts_parity.request(
                    server.base_url, prompts_parity.PREVIEW_PATH
                )
                self.assertEqual(
                    list(synthetic["body"]), prompts_parity.PREVIEW_KEYS
                )
                self.assertIn("Synthetic example task", synthetic["body"]["warning"])


class TestPromptsCompare(unittest.TestCase):
    """A stub pair proves OK and DIFF without cargo or belphegord."""

    CASES = [
        {"path": "/api/prompts", "expect": 200},
        {"path": "/api/prompts/preview", "expect": 200},
    ]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tree = Path(self.tmp.name).resolve()

    def _server(self, payloads: dict[str, bytes]) -> str:
        handler = type("Stub", (_StubServer,), {"payloads": payloads})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _payloads(self, stamp: str, card_title: str = "Example task"):
        store = str(self.tree / "state" / "prompt-overrides.json")
        units = prompts.list_units(
            env={"BELPHEGOR_PROMPTS_FILE": str(self.tree / "missing.json")}
        )
        prompts_body = json.dumps(
            {"path": store, "units": units, "cards": {}}
        ).encode("utf-8")
        system_prompt = "SYSTEM"
        task_prompt = "# Example task\n\nExample description"
        preview_body = json.dumps(
            {
                "system_prompt": system_prompt,
                "task_prompt": task_prompt,
                "card_extra": "",
                "provider": "opencode",
                "wrapped_prompt": (
                    f"<bridge_instructions>\n{system_prompt}\n</bridge_instructions>\n\n"
                    f"{task_prompt}"
                ),
                "card_id": "123",
                "card_title": card_title,
                "warning": (
                    f"Synthetic example task: new-session prompt at {stamp}"
                ),
            }
        ).encode("utf-8")
        return {
            "/api/prompts": prompts_body,
            "/api/prompts/preview": preview_body,
        }

    def _run(self, python_payloads, rust_payloads):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = prompts_parity.run_compare(
                self._server(python_payloads),
                self._server(rust_payloads),
                self.CASES,
                "corrupt_store",
            )
        self.output = output.getvalue()
        return result

    def test_identical_answers_with_different_timestamps_are_ok(self):
        self.assertEqual(
            self._run(
                self._payloads("2026-01-01T00:00:00Z"),
                self._payloads("2026-01-01T00:00:01Z"),
            ),
            (2, 2),
        )
        self.assertIn("OK /api/prompts", self.output)
        self.assertIn("OK /api/prompts/preview", self.output)

    def test_a_changed_value_is_a_diff(self):
        self.assertEqual(
            self._run(
                self._payloads("2026-01-01T00:00:00Z"),
                self._payloads("2026-01-01T00:00:00Z", card_title="Mutated"),
            ),
            (1, 2),
        )
        self.assertIn("DIFF /api/prompts/preview", self.output)


class TestPromptsPythonOnly(unittest.TestCase):
    """`--python-only` proves the fixture and mask without belphegord."""

    def test_python_only_run_pins_every_case(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "parity" / "prompt_preview_parity.py"),
                "--python-only",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK /api/prompts/preview", result.stdout)
        self.assertIn(
            "OK /api/prompts/preview?card_id=1700000000000000006",
            result.stdout,
        )
        self.assertIn("24/24 requests OK (python-only)", result.stdout)


@unittest.skipUnless(
    os.environ.get("BELPHEGOR_RUST_PARITY") == "1",
    "set BELPHEGOR_RUST_PARITY=1 to build belphegord and compare the prompts endpoints",
)
class TestPromptsParityRust(unittest.TestCase):
    def test_belphegord_matches_the_python_prompts(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "parity" / "prompt_preview_parity.py"),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK /api/prompts", result.stdout)


if __name__ == "__main__":
    unittest.main()
