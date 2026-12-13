#!/usr/bin/env python3
"""Capture the frozen Python board-API goldens for the parity harness.

Builds a deterministic temporary SQLite board through the real provider, drives
the real HTTP handler in-process (no sockets), and writes one JSON golden per
endpoint under ``tools/parity/goldens/``.

``--seed DIR`` materializes the same fixture at ``DIR`` and exits, so a live
server can be pointed at it and replayed with ``check_parity.py``::

    python3 tools/parity/capture_goldens.py --seed /tmp/parity-board
    BELPHEGOR_BOARD_DB=/tmp/parity-board/board.sqlite3 python3 bridge.py
    python3 tools/parity/check_parity.py --base-url http://127.0.0.1:8787
"""

from __future__ import annotations

import argparse
import io
import itertools
import json
import os
import sys
import tempfile
import types
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from providers.sqlite import BuiltinBoard  # noqa: E402
from belphegor import kanban, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402

from check_parity import DEFAULT_GOLDENS, HEADER_SUBSET, key_order, normalize  # noqa: E402

PUBLIC_URL = "http://localhost:8787"
TRIGGER_LABEL = "ai"
FIXED_NOW = "2026-01-01T00:00:00Z"


class _CaptureHarness(web_server.Handler):
    """Drive ``do_GET`` with in-memory request/response streams."""

    def __init__(self, path: str):
        self.command = "GET"
        self.path = path
        self.headers = Message()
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


def build_fixture(root: Path) -> dict:
    """Seed one board, two lists, and three cards with fixed ids and wording."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    counter = itertools.count(1)

    def next_id() -> str:
        # 19-digit numeric ids keep the provider's real id shape and sort order.
        return f"17{next(counter):017d}"

    with mock.patch("providers.sqlite._new_id", next_id), mock.patch(
        "providers.sqlite._now", lambda: FIXED_NOW
    ):
        board = BuiltinBoard(
            root / "board.sqlite3",
            root / "attachments",
            public_url=PUBLIC_URL,
            trigger_label=TRIGGER_LABEL,
        )
        created = board.create_board("Parity", ["To-Do", "Doing"])
        board_id = created["id"]
        columns = {
            column["name"]: column
            for column in board.board_snapshot(board_id)["columns"]
        }
        first = board.create_card(
            board_id, columns["To-Do"]["id"], "First card", "hello **world**"
        )
        second = board.create_card(
            board_id, columns["To-Do"]["id"], "Second card", ""
        )
        third = board.create_card(
            board_id, columns["Doing"]["id"], "Third card", "doing"
        )
        board.add_label(first["id"], "bug", "ff0000")
        board.post_user_comment(first["id"], "a human note")
        board.post_comment(first["id"], "a bot note")
        board.sync_checklist(first["id"], "Tasks", [("one", False), ("two", True)])
        source = root / "note.txt"
        source.write_text("hello attachment\n", encoding="utf-8")
        board.upload_attachment(first["id"], source, name="note.txt")

    return {
        "board": board,
        "board_id": board_id,
        "card_ids": [first["id"], second["id"], third["id"]],
    }


def requests_for(fixture: dict) -> list[tuple[str, str]]:
    board_id = fixture["board_id"]
    card_id = fixture["card_ids"][0]
    return [
        ("health", "/health"),
        ("kanban_boards", "/api/kanban/boards"),
        ("kanban_board", f"/api/kanban/board?board_id={board_id}"),
        ("kanban_card", f"/api/kanban/card?card_id={card_id}"),
    ]


def capture_into(goldens_dir: Path, fixture_root: Path) -> list[dict]:
    """Capture every endpoint, write normalized goldens, and return them."""
    fixture = build_fixture(fixture_root)
    board = fixture["board"]
    restored = {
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
    records: list[dict] = []
    try:
        runtime.BOARD = board
        runtime.AGENT = types.SimpleNamespace(name="opencode")
        runtime.TRIGGER_LABEL = TRIGGER_LABEL
        runtime.TASKS_ROOT = Path(fixture_root) / "tasks"
        # Keep capture hermetic: liveness/journal and workspace discovery read
        # these roots, so point them at the empty fixture tree, never the host's.
        runtime.STATE_ROOT = Path(fixture_root) / "state"
        runtime.REPOS_ROOT = Path(fixture_root) / "repos"
        runtime.EXPLICIT_REPOS = {}
        kanban.invalidate()
        for name, path in requests_for(fixture):
            harness = _CaptureHarness(path)
            harness.do_GET()
            payload = json.loads(harness.wfile.getvalue())
            headers = {
                name: harness.header(name)
                for name in HEADER_SUBSET
                if harness.header(name)
            }
            records.append(
                {
                    "request": {"method": "GET", "path": path},
                    "status": harness.status,
                    "headers": headers,
                    "body": normalize(payload),
                    "body_key_order": key_order(payload),
                }
            )
            if records[-1]["status"] != 200:
                raise RuntimeError(f"{path} returned {harness.status}")
            goldens_dir.mkdir(parents=True, exist_ok=True)
            (goldens_dir / f"{name}.json").write_text(
                json.dumps(records[-1], indent=2) + "\n",
                encoding="utf-8",
            )
    finally:
        for name, value in restored.items():
            setattr(runtime, name, value)
        kanban.invalidate()
        board.close()
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Capture the frozen board-API goldens (or seed their fixture)."
    )
    parser.add_argument(
        "--goldens", type=Path, default=DEFAULT_GOLDENS, help="output directory"
    )
    parser.add_argument(
        "--seed",
        type=Path,
        help="materialize the fixture DB at DIR and exit (for live replay)",
    )
    args = parser.parse_args(argv)

    if args.seed:
        if (args.seed / "board.sqlite3").exists():
            print(f"refusing to overwrite {args.seed / 'board.sqlite3'}", file=sys.stderr)
            return 1
        fixture = build_fixture(args.seed)
        try:
            for name, path in requests_for(fixture):
                print(f"{name}: {path}")
        finally:
            fixture["board"].close()
        return 0

    with tempfile.TemporaryDirectory(prefix="belphegor-parity-") as tmp:
        records = capture_into(args.goldens, Path(tmp))
    for record in records:
        print(f"captured {record['request']['path']} ({record['status']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
