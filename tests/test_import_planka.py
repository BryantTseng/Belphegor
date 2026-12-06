"""Tests for the one-time Planka -> SQLite importer.

A tiny local HTTP server stands in for Planka, so the suite never needs a live
Planka instance or network access.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.import_planka as import_planka  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"test-image-bytes"
TXT = b"notes from planka\n"


def _users() -> list[dict]:
    return [
        {"id": "u1", "username": "bryant", "name": "Bryant", "email": "b@example.com"},
        {"id": "u2", "username": "agy", "name": "General", "email": "agy@example.com"},
    ]


def _board_one() -> dict:
    return {
        "item": {
            "id": "b1",
            "name": "General",
            "position": 65536,
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-02T00:00:00Z",
        },
        "included": {
            "users": _users(),
            "lists": [
                {"id": "l1", "name": "To-Do", "type": "active", "position": 65536},
                {"id": "l2", "name": "Done", "type": "closed", "position": 131072},
                {"id": "l3", "name": "Archive", "type": "archive", "position": 196608},
                {"id": "l4", "name": "Trash", "type": "trash", "position": 262144},
            ],
            "labels": [
                {"id": "lb1", "name": "agy", "color": "lagoon-blue", "position": 65536},
                {"id": "lb2", "name": "plan-first", "color": "egg-yellow", "position": 131072},
                {"id": "lb3", "name": "unused", "color": "berry-red", "position": 196608},
            ],
            "cardLabels": [
                {"cardId": "c1", "labelId": "lb1"},
                {"cardId": "c1", "labelId": "lb2"},
            ],
            "cards": [
                {
                    "id": "c1",
                    "name": "Fix it",
                    "description": (
                        "See [shot](/board/attachments/a1/download/pic.png)\n\n"
                        "<!-- agy-session:sess-1 -->"
                    ),
                    "listId": "l1",
                    "position": 65536,
                    "createdAt": "2026-01-01T00:00:01Z",
                    "updatedAt": "2026-01-01T00:00:02Z",
                },
                {
                    "id": "c2",
                    "name": "Done card",
                    "description": "",
                    "listId": "l2",
                    "position": 131072,
                    "createdAt": "2026-01-01T00:00:03Z",
                    "updatedAt": "2026-01-01T00:00:04Z",
                },
                {
                    "id": "c3",
                    "name": "Archived card",
                    "description": "",
                    "listId": "l3",
                    "position": 196608,
                },
                {
                    "id": "c4",
                    "name": "Trashed card",
                    "description": "",
                    "listId": "l4",
                    "position": 262144,
                },
            ],
            "taskLists": [
                {"id": "tl1", "cardId": "c1", "name": "Tasks", "position": 65536},
                {"id": "tl2", "cardId": "c2", "name": "Delivery", "position": 131072},
            ],
            "tasks": [
                {
                    "id": "t1",
                    "taskListId": "tl1",
                    "name": "Open item",
                    "position": 65536,
                    "isCompleted": False,
                },
                {
                    "id": "t2",
                    "taskListId": "tl2",
                    "name": "Ship",
                    "position": 131072,
                    "isCompleted": True,
                },
            ],
            "attachments": [
                {
                    "id": "a1",
                    "cardId": "c1",
                    "name": "pic.png",
                    "type": "file",
                    "data": {
                        "url": "/board/attachments/a1/download/pic.png",
                        "mimeType": "image/png",
                        "size": len(PNG),
                        "image": {"width": 1, "height": 1},
                    },
                },
                {
                    "id": "a2",
                    "cardId": "c2",
                    "name": "notes.txt",
                    "type": "file",
                    "data": {
                        "url": "/board/attachments/a2/download/notes.txt",
                        "mimeType": "text/plain",
                        "size": len(TXT),
                    },
                },
                {
                    "id": "a3",
                    "cardId": "c1",
                    "name": "External link",
                    "type": "link",
                    "data": {"url": "https://example.com/link"},
                },
            ],
        },
    }


def _board_two() -> dict:
    return {
        "item": {"id": "b2", "name": "Other", "position": 131072},
        "included": {
            "users": [],
            "lists": [
                {"id": "l5", "name": "To-Do", "type": "active", "position": 65536}
            ],
            "labels": [],
            "cardLabels": [],
            "cards": [
                {
                    "id": "c5",
                    "name": "Other card",
                    "description": "",
                    "listId": "l5",
                    "position": 65536,
                }
            ],
            "taskLists": [],
            "tasks": [],
            "attachments": [],
        },
    }


def _comments(card_id: str) -> dict:
    if card_id == "c1":
        items = [
            {
                "id": "cm1",
                "userId": "u1",
                "text": (
                    "Looks good\n\n"
                    "![shot](/board/attachments/a1/download/pic.png)"
                ),
                "createdAt": "2026-01-01T01:00:00Z",
            },
            {
                "id": "cm2",
                "userId": "u2",
                "text": "🤖 Bridge\n\nrunning the import",
                "createdAt": "2026-01-01T02:00:00Z",
            },
        ]
    elif card_id == "c2":
        items = [
            {
                "id": "cm3",
                "userId": "u1",
                "text": "done",
                "createdAt": "2026-01-01T03:00:00Z",
            },
            {
                "id": "cm4",
                "userId": "u1",
                "text": "🤖 Bridge\n\nlegacy marker from a human account",
                "createdAt": "2026-01-01T04:00:00Z",
            },
        ]
    else:
        items = []
    return {"items": items, "included": {"users": _users()}}


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakePlanka/1.0"
    fail_attachment: str | None = None

    def log_message(self, fmt, *args):  # noqa: A003 - silence test server
        return

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        api_path = path[len("/board/api") :] if path.startswith("/board/api") else None
        if api_path == "/projects":
            self._json(
                {
                    "items": [{"id": "p1", "name": "General"}],
                    "included": {
                        "boards": [
                            {"id": "b1", "name": "General"},
                            {"id": "b2", "name": "Other"},
                        ]
                    },
                }
            )
            return
        if api_path == "/users/me":
            self._json(
                {
                    "item": {
                        "id": "u2",
                        "username": "agy",
                        "name": "General",
                        "email": "agy@example.com",
                    }
                }
            )
            return
        if api_path == "/boards/b1":
            self._json(_board_one())
            return
        if api_path == "/boards/b2":
            self._json(_board_two())
            return
        if api_path and api_path.startswith("/cards/c") and api_path.endswith("/comments"):
            card_id = api_path.split("/")[2]
            self._json(_comments(card_id))
            return
        if path in ("/attachments/a1/download/pic.png", "/board/attachments/a1/download/pic.png"):
            if self.fail_attachment == "a1":
                self._json({"error": "not found"}, status=404)
                return
            self._bytes(PNG, "image/png")
            return
        if path in ("/attachments/a2/download/notes.txt", "/board/attachments/a2/download/notes.txt"):
            if self.fail_attachment == "a2":
                self._json({"error": "not found"}, status=404)
                return
            self._bytes(TXT, "text/plain")
            return
        self._json({"error": "not found", "path": path}, status=404)

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakePlanka:
    def __enter__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address[:2]
        self.url = f"http://{host}:{port}/board"
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        return False


class ImporterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakePlanka().__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.fake.__exit__(None, None, None)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.db = self.base / "kanban.db"
        self.attachments = self.base / "attachments"
        # Keep the importer's own canonical schema under test even when a
        # concurrent providers/sqlite.py exists in the working tree. The
        # compatibility test below explicitly exercises the provider schema.
        self._schema_patch = mock.patch.object(
            import_planka, "_try_provider_schema", return_value=False
        )
        self._schema_patch.start()
        self.addCleanup(self._schema_patch.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _run_cli(self, args: list[str]) -> tuple[int, str, str]:
        env = {
            "BELPHEGOR_CONFIG_FILE": str(self.base / "no-config.toml"),
            "BELPHEGOR_ENV_FILE": str(self.base / "no-env"),
            "BELPHEGOR_STATE_ROOT": str(self.base / "state"),
            "PLANKA_URL": self.fake.url,
            "PLANKA_API_URL": self.fake.url,
            "PLANKA_API_KEY": "admin-secret-do-not-print",
            "PLANKA_BOT_API_KEY": "bot-secret-do-not-print",
            "BOT_USERNAME": "agy",
            "BOT_MARKER": "",
        }
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = import_planka.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def _import_args(self, *extra: str) -> list[str]:
        return [
            "--db",
            str(self.db),
            "--attachments-dir",
            str(self.attachments),
            *extra,
        ]

    def _table_counts(self) -> dict[str, int]:
        conn = sqlite3.connect(self.db)
        try:
            return {
                table: int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                for table in (
                    "boards",
                    "lists",
                    "cards",
                    "labels",
                    "card_labels",
                    "comments",
                    "checklists",
                    "checklist_items",
                    "attachments",
                )
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Tests
    # ------------------------------------------------------------------

    def test_dry_run_writes_nothing_and_reports_source_counts(self):
        code, stdout, stderr = self._run_cli(
            self._import_args("--dry-run", "--json")
        )

        self.assertEqual(code, 0, stderr)
        self.assertFalse(self.db.exists())
        self.assertFalse(self.attachments.exists())

        data = json.loads(stdout)
        self.assertTrue(data["dry_run"])
        self.assertIsNone(data["integrity"])
        boards = {board["id"]: board for board in data["boards"]}
        self.assertEqual(boards["b1"]["source"]["cards"], 2)
        self.assertEqual(boards["b1"]["source"]["comments"], 4)
        self.assertEqual(boards["b1"]["source"]["checklist_items"], 2)
        self.assertEqual(boards["b1"]["source"]["attachments"], 3)
        self.assertEqual(boards["b1"]["source"]["bytes"], len(PNG) + len(TXT))
        self.assertEqual(boards["b2"]["source"]["cards"], 1)
        self.assertEqual(data["totals"]["cards"], 3)
        self.assertEqual(data["totals"]["comments"], 4)
        self.assertEqual(data["totals"]["bytes"], len(PNG) + len(TXT))

    def test_full_import_preserves_ids_content_and_bot_classification(self):
        code, stdout, stderr = self._run_cli(self._import_args("--json"))

        self.assertEqual(code, 0, stderr)
        data = json.loads(stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["integrity"], "ok")
        self.assertNotIn("admin-secret-do-not-print", stdout + stderr)
        self.assertNotIn("bot-secret-do-not-print", stdout + stderr)

        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            board = conn.execute("SELECT * FROM boards WHERE id = 'b1'").fetchone()
            self.assertIsNotNone(board)
            self.assertEqual(board["name"], "General")

            lists = conn.execute(
                "SELECT id, name, type FROM lists WHERE board_id = 'b1' ORDER BY id"
            ).fetchall()
            self.assertEqual(
                [(row["id"], row["name"], row["type"]) for row in lists],
                [("l1", "To-Do", "active"), ("l2", "Done", "closed")],
            )

            card = conn.execute("SELECT * FROM cards WHERE id = 'c1'").fetchone()
            self.assertEqual(card["title"], "Fix it")
            self.assertEqual(card["list_id"], "l1")
            self.assertEqual(card["position"], 65536)
            self.assertEqual(card["created_at"], "2026-01-01T00:00:01Z")
            self.assertEqual(card["session_id"], "sess-1")
            self.assertIn("<!-- agy-session:sess-1 -->", card["description"])
            self.assertIn(
                "/api/kanban/attachment?id=a1&inline=1", card["description"]
            )
            self.assertNotIn("/board/attachments", card["description"])

            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0], 3
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM card_labels").fetchone()[0], 2
            )

            comments = conn.execute(
                "SELECT id, author, is_bot, text FROM comments ORDER BY id"
            ).fetchall()
            self.assertEqual([row["id"] for row in comments], ["cm1", "cm2", "cm3", "cm4"])
            by_id = {row["id"]: row for row in comments}
            self.assertEqual(by_id["cm1"]["author"], "bryant")
            self.assertEqual(by_id["cm1"]["is_bot"], 0)
            self.assertIn(
                "/api/kanban/attachment?id=a1&inline=1", by_id["cm1"]["text"]
            )
            self.assertNotIn("/board/attachments", by_id["cm1"]["text"])
            self.assertEqual(by_id["cm2"]["author"], "agy")
            self.assertEqual(by_id["cm2"]["is_bot"], 1)
            self.assertEqual(by_id["cm3"]["is_bot"], 0)
            # Legacy marker wins even when a human account posted it.
            self.assertEqual(by_id["cm4"]["is_bot"], 1)

            checklists = conn.execute(
                "SELECT id, name, position FROM checklists ORDER BY id"
            ).fetchall()
            self.assertEqual(
                [(row["id"], row["name"], row["position"]) for row in checklists],
                [("tl1", "Tasks", 65536), ("tl2", "Delivery", 131072)],
            )
            items = conn.execute(
                "SELECT id, checklist_id, name, position, is_completed "
                "FROM checklist_items ORDER BY id"
            ).fetchall()
            self.assertEqual(
                [
                    (row["id"], row["checklist_id"], row["name"], row["position"], row["is_completed"])
                    for row in items
                ],
                [("t1", "tl1", "Open item", 65536, 0), ("t2", "tl2", "Ship", 131072, 1)],
            )

            attachments = conn.execute(
                "SELECT id, name, kind, mime_type, size_bytes, is_image, url, path "
                "FROM attachments ORDER BY id"
            ).fetchall()
            by_att = {row["id"]: row for row in attachments}
            self.assertEqual(by_att["a1"]["name"], "pic.png")
            self.assertEqual(by_att["a1"]["mime_type"], "image/png")
            self.assertEqual(by_att["a1"]["size_bytes"], len(PNG))
            self.assertEqual(by_att["a1"]["is_image"], 1)
            self.assertTrue(Path(by_att["a1"]["path"]).is_file())
            self.assertEqual(Path(by_att["a1"]["path"]).read_bytes(), PNG)
            self.assertEqual(by_att["a2"]["size_bytes"], len(TXT))
            self.assertEqual(Path(by_att["a2"]["path"]).read_bytes(), TXT)
            self.assertEqual(by_att["a3"]["kind"], "link")
            self.assertEqual(by_att["a3"]["url"], "https://example.com/link")
            self.assertEqual(by_att["a3"]["path"], "")
            self.assertEqual(by_att["a3"]["size_bytes"], 0)

            meta = dict(conn.execute("SELECT key, value FROM metadata").fetchall())
            self.assertIn("import_source", meta)
            self.assertIn("imported_at", meta)

            self.assertEqual(
                conn.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
        finally:
            conn.close()

        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.attachments.stat().st_mode & 0o777, 0o700)
        for path in self.attachments.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

        # JSON destination counts match the source.
        for board in data["boards"]:
            for key in ("cards", "comments", "checklist_items", "attachments", "bytes"):
                self.assertEqual(
                    board["destination"][key],
                    board["source"][key],
                    f"{board['id']} {key}",
                )

    def test_second_run_requires_flag_then_resume_and_replace_are_idempotent(self):
        code, _out, stderr = self._run_cli(self._import_args())
        self.assertEqual(code, 0, stderr)
        first = self._table_counts()

        code, _out, stderr = self._run_cli(self._import_args())
        self.assertEqual(code, 1)
        self.assertIn("already contains board data", stderr)
        self.assertEqual(self._table_counts(), first)

        code, _out, stderr = self._run_cli(self._import_args("--resume"))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self._table_counts(), first)

        code, _out, stderr = self._run_cli(self._import_args("--replace"))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self._table_counts(), first)

    def test_archive_and_trash_lists_are_opt_in(self):
        code, stdout, stderr = self._run_cli(
            self._import_args("--dry-run", "--json", "--include-archive", "--include-trash")
        )
        self.assertEqual(code, 0, stderr)
        data = json.loads(stdout)
        boards = {board["id"]: board for board in data["boards"]}
        self.assertEqual(boards["b1"]["source"]["cards"], 4)
        self.assertEqual(data["totals"]["cards"], 5)

    def test_board_filter_by_name(self):
        code, stdout, stderr = self._run_cli(
            self._import_args("--dry-run", "--json", "--board", "Other")
        )
        self.assertEqual(code, 0, stderr)
        data = json.loads(stdout)
        self.assertEqual([board["id"] for board in data["boards"]], ["b2"])
        self.assertEqual(data["totals"]["cards"], 1)
        self.assertEqual(data["totals"]["comments"], 0)

    def test_attachment_size_limit_aborts_before_writing(self):
        code, _stdout, stderr = self._run_cli(
            self._import_args("--max-attachment-bytes", "1")
        )
        self.assertEqual(code, 1)
        self.assertIn("above --max-attachment-bytes", stderr)
        self.assertFalse(self.db.exists())
        self.assertFalse(self.attachments.exists())

    def test_missing_attachment_is_skipped_with_a_warning(self):
        _Handler.fail_attachment = "a2"
        try:
            code, stdout, stderr = self._run_cli(self._import_args("--json"))
        finally:
            _Handler.fail_attachment = None

        self.assertEqual(code, 0, stderr)
        self.assertIn("skipping attachment", stderr)
        data = json.loads(stdout)
        boards = {board["id"]: board for board in data["boards"]}
        self.assertEqual(boards["b1"]["source"]["attachments"], 3)
        self.assertEqual(boards["b1"]["source"]["attachments_skipped"], 1)
        self.assertEqual(boards["b1"]["source"]["bytes"], len(PNG))
        self.assertEqual(boards["b1"]["destination"]["attachments_skipped"], 1)
        self.assertEqual(boards["b1"]["destination"]["bytes"], len(PNG))

        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute(
                "SELECT path, size_bytes FROM attachments WHERE id = 'a2'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "")
        # The declared metadata size is kept even though bytes are unavailable.
        self.assertEqual(row[1], len(TXT))

    def test_strict_attachments_aborts_on_a_missing_file(self):
        _Handler.fail_attachment = "a2"
        try:
            code, _stdout, stderr = self._run_cli(
                self._import_args("--strict-attachments")
            )
        finally:
            _Handler.fail_attachment = None
        self.assertEqual(code, 1)
        self.assertIn("download failed with HTTP 404", stderr)
        self.assertFalse(self.db.exists())

    def test_unmatched_board_filter_is_an_error(self):
        code, _stdout, stderr = self._run_cli(
            self._import_args("--dry-run", "--board", "No such board")
        )
        self.assertEqual(code, 1)
        self.assertIn("no Planka board matched", stderr)


class ApiUrlResolutionTests(unittest.TestCase):
    def test_bridge_public_url_maps_to_local_planka_api(self):
        self.assertEqual(
            import_planka.resolve_planka_api_url(
                "http://btsg-wsl.local:8787/board"
            ),
            "http://127.0.0.1:3000",
        )
        self.assertEqual(
            import_planka.resolve_planka_api_url("http://localhost:8787"),
            "http://127.0.0.1:3000",
        )

    def test_other_origins_are_preserved(self):
        self.assertEqual(
            import_planka.resolve_planka_api_url("http://planka.example:3000"),
            "http://planka.example:3000",
        )
        self.assertEqual(
            import_planka.resolve_planka_api_url("http://127.0.0.1:45678"),
            "http://127.0.0.1:45678",
        )
        self.assertEqual(
            import_planka.resolve_planka_api_url(
                "http://planka.example:80/planka"
            ),
            "http://planka.example:80/planka",
        )

    def test_explicit_api_url_always_wins(self):
        self.assertEqual(
            import_planka.resolve_planka_api_url(
                "http://btsg-wsl.local:8787/board",
                "http://127.0.0.1:45678/board",
            ),
            "http://127.0.0.1:45678/board",
        )

    def test_default_paths_follow_the_builtin_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = {
                "BELPHEGOR_CONFIG_FILE": str(base / "none.toml"),
                "BELPHEGOR_ENV_FILE": str(base / "none.env"),
                "BELPHEGOR_STATE_ROOT": str(base / "state"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                db_path, attachments = import_planka._resolve_paths(
                    import_planka.ImportOptions()
                )
            self.assertEqual(
                db_path, base / "state" / "board" / "board.sqlite3"
            )
            self.assertEqual(attachments, db_path.parent / "attachments")


try:  # optional: the provider may be created concurrently with this task
    from providers.sqlite import BuiltinBoard  # type: ignore
except Exception:  # pragma: no cover - compatibility test is skipped
    BuiltinBoard = None  # type: ignore


@unittest.skipUnless(BuiltinBoard is not None, "providers.sqlite is not available")
class ProviderSchemaCompatibilityTests(unittest.TestCase):
    """Import into a temp DB and read it back through the real provider."""

    @classmethod
    def setUpClass(cls):
        cls.fake = FakePlanka().__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.fake.__exit__(None, None, None)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.db = self.base / "board" / "board.sqlite3"
        self.attachments = self.db.parent / "attachments"

    def tearDown(self):
        self._tmp.cleanup()

    def test_imported_database_opens_with_builtin_provider(self):
        env = {
            "BELPHEGOR_CONFIG_FILE": str(self.base / "no-config.toml"),
            "BELPHEGOR_ENV_FILE": str(self.base / "no-env"),
            "BELPHEGOR_STATE_ROOT": str(self.base / "state"),
            "PLANKA_URL": self.fake.url,
            "PLANKA_API_URL": self.fake.url,
            "PLANKA_API_KEY": "admin-secret-do-not-print",
            "PLANKA_BOT_API_KEY": "bot-secret-do-not-print",
            "BOT_USERNAME": "agy",
            "BOT_MARKER": "",
        }
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = import_planka.main(
                    [
                        "--db",
                        str(self.db),
                        "--attachments-dir",
                        str(self.attachments),
                        "--json",
                    ]
                )
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertTrue(self.db.is_file())

        board = BuiltinBoard(
            self.db,
            self.attachments,
            public_url="http://localhost:8787",
        )
        try:
            boards = {item["id"]: item for item in board.list_boards()}
            self.assertEqual(boards["b1"]["name"], "General")
            self.assertEqual(boards["b1"]["card_count"], 2)
            self.assertEqual(boards["b2"]["name"], "Other")
            self.assertEqual(boards["b2"]["card_count"], 1)

            snapshot = board.board_snapshot("b1")
            card = next(item for item in snapshot["cards"] if item["id"] == "c1")
            self.assertEqual(card["title"], "Fix it")
            self.assertTrue(card["has_session"])
            self.assertEqual(card["session_id"], "sess-1")
            self.assertIn(
                "/api/kanban/attachment?id=a1&inline=1", card["description"]
            )
            self.assertEqual(
                [label["title"] for label in card["labels"]],
                ["agy", "plan-first"],
            )

            comments = {item.id: item for item in board.get_comments("c1")}
            self.assertEqual(comments["cm1"].author_username, "bryant")
            self.assertFalse(board.is_from_bot(comments["cm1"]))
            self.assertIn(
                "/api/kanban/attachment?id=a1&inline=1",
                comments["cm1"].body_text,
            )
            self.assertEqual(comments["cm2"].author_username, "agy")
            self.assertTrue(board.is_from_bot(comments["cm2"]))

            detail = board.card_detail("c1")["card"]
            self.assertEqual(
                [(item["name"], [entry["done"] for entry in item["items"]])
                 for item in detail["checklists"]],
                [("Tasks", [False])],
            )
            self.assertTrue(detail["attachments"])
            attachment = next(
                item for item in detail["attachments"] if item["id"] == "a1"
            )
            self.assertEqual(attachment["name"], "pic.png")
            self.assertTrue(attachment["is_image"])
            self.assertEqual(attachment["size_bytes"], len(PNG))

            content, mime, filename = board.attachment_bytes("a1")
            self.assertEqual(content, PNG)
            self.assertEqual(mime, "image/png")
            self.assertEqual(filename, "pic.png")
        finally:
            board.close()



if __name__ == "__main__":
    unittest.main()
