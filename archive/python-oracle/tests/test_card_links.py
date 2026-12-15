"""Tests for card dependencies ("blocked by").

``POST /api/kanban/links`` adds or removes a link between two cards on the same
board; ``belphegor.kanban`` owns validation (no self links, no cross-board
links, no cycles); the SQLite provider owns the rows and the unfinished-blocker
query that gates background pickup.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from providers.sqlite import BuiltinBoard  # noqa: E402
from belphegor import kanban, runtime  # noqa: E402
from belphegor.web.server import Handler  # noqa: E402


class _Harness(Handler):
    """Drive handler methods directly with in-memory request/response streams."""

    def __init__(self, path: str, *, body: bytes = b"", headers=None):
        self.command = "POST"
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


def _links_request(payload: dict) -> _Harness:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Host": "127.0.0.1:8787",
        "Content-Length": str(len(body)),
        "Content-Type": "application/json",
    }
    return _Harness("/api/kanban/links", body=body, headers=headers)


class CardLinksTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.board = BuiltinBoard(
            root / "board.sqlite3",
            root / "attachments",
            public_url="http://localhost:8787",
            trigger_label=runtime.TRIGGER_LABEL,
        )
        self.board.ensure_setup()
        self.general = self.board.list_boards()[0]
        snapshot = self.board.board_snapshot(self.general["id"])
        self.columns = {column["name"]: column for column in snapshot["columns"]}
        previous = runtime.BOARD
        self.addCleanup(setattr, runtime, "BOARD", previous)
        runtime.BOARD = self.board

    def tearDown(self) -> None:
        self.board.close()
        self.tmp.cleanup()

    def _card(self, title: str, list_name: str = "To-Do") -> dict:
        return self.board.create_card(
            self.general["id"], self.columns[list_name]["id"], title, ""
        )

    def _link(self, card_id: str, blocker_id: str, action: str) -> _Harness:
        handler = _links_request(
            {"card_id": card_id, "blocker_id": blocker_id, "action": action}
        )
        handler.do_POST()
        return handler

    def _snapshot_card(self, card_id: str) -> dict:
        snapshot = self.board.board_snapshot(self.general["id"])
        return next(card for card in snapshot["cards"] if card["id"] == card_id)

    # ------------------------------------------------------------ HTTP route

    def test_add_and_remove_round_trip(self) -> None:
        blocker = self._card("Blocker")
        blocked = self._card("Blocked")

        handler = self._link(blocked["id"], blocker["id"], "add")
        self.assertEqual(handler.status, 200)
        body = handler.json_body()
        self.assertTrue(body["ok"])
        self.assertEqual(
            [link["id"] for link in body["card"]["blocked_by"]],
            [blocker["id"]],
        )
        self.assertEqual(self.board.unfinished_blockers(blocked["id"]), [blocker["id"]])

        handler = self._link(blocked["id"], blocker["id"], "remove")
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.json_body()["card"]["blocked_by"], [])
        self.assertEqual(self.board.unfinished_blockers(blocked["id"]), [])

    def test_payload_directions(self) -> None:
        blocker = self._card("Blocker")
        blocked = self._card("Blocked")
        self.assertEqual(self._link(blocked["id"], blocker["id"], "add").status, 200)

        blocked_snapshot = self._snapshot_card(blocked["id"])
        blocker_snapshot = self._snapshot_card(blocker["id"])
        self.assertEqual(
            blocked_snapshot["blocked_by"],
            [
                {
                    "id": blocker["id"],
                    "title": "Blocker",
                    "list_name": "To-Do",
                    "done": False,
                }
            ],
        )
        self.assertEqual(blocked_snapshot["blocks"], [])
        self.assertEqual(
            [link["id"] for link in blocker_snapshot["blocks"]], [blocked["id"]]
        )
        self.assertEqual(blocker_snapshot["blocked_by"], [])

    def test_card_detail_carries_the_links(self) -> None:
        blocker = self._card("Blocker")
        blocked = self._card("Blocked")
        self.assertEqual(self._link(blocked["id"], blocker["id"], "add").status, 200)

        detail = self.board.card_detail(blocked["id"])["card"]
        self.assertEqual([link["id"] for link in detail["blocked_by"]], [blocker["id"]])
        self.assertEqual(detail["blocks"], [])
        detail = self.board.card_detail(blocker["id"])["card"]
        self.assertEqual([link["id"] for link in detail["blocks"]], [blocked["id"]])

    def test_self_link_is_rejected(self) -> None:
        card = self._card("Card")
        handler = self._link(card["id"], card["id"], "add")
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.json_body(), {"error": "self link"})
        self.assertEqual(self.board.card_links(card["id"]), [])

    def test_cross_board_link_is_rejected(self) -> None:
        other = self.board.create_board("Other", ["To-Do", "Done"])
        other_todo = next(
            column
            for column in self.board.board_snapshot(other["id"])["columns"]
            if column["name"] == "To-Do"
        )
        foreign = self.board.create_card(other["id"], other_todo["id"], "Foreign", "")
        card = self._card("Card")

        handler = self._link(card["id"], foreign["id"], "add")
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.json_body(), {"error": "cross board"})
        self.assertEqual(self.board.card_links(card["id"]), [])

    def test_cycle_is_rejected_and_leaves_the_graph_unchanged(self) -> None:
        a, b, c = self._card("A"), self._card("B"), self._card("C")
        self.assertEqual(self._link(b["id"], a["id"], "add").status, 200)
        self.assertEqual(self._link(c["id"], b["id"], "add").status, 200)

        handler = self._link(a["id"], c["id"], "add")
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.json_body(), {"error": "cycle"})

        self.assertEqual(self.board.unfinished_blockers(b["id"]), [a["id"]])
        self.assertEqual(self.board.unfinished_blockers(c["id"]), [b["id"]])
        self.assertEqual(self.board.unfinished_blockers(a["id"]), [])
        self.assertEqual(self._snapshot_card(a["id"])["blocked_by"], [])

    def test_two_node_cycle_is_rejected(self) -> None:
        a, b = self._card("A"), self._card("B")
        self.assertEqual(self._link(b["id"], a["id"], "add").status, 200)

        handler = self._link(a["id"], b["id"], "add")
        self.assertEqual(handler.status, 409)
        self.assertEqual(handler.json_body(), {"error": "cycle"})

        self.assertEqual(self.board.unfinished_blockers(b["id"]), [a["id"]])
        self.assertEqual(self.board.unfinished_blockers(a["id"]), [])
        self.assertEqual(self._snapshot_card(a["id"])["blocked_by"], [])

    def test_unknown_card_is_404(self) -> None:
        card = self._card("Card")
        handler = self._link(card["id"], "no-such-card", "add")
        self.assertEqual(handler.status, 404)
        self.assertEqual(handler.json_body(), {"error": "unknown card"})

    def test_invalid_payload_is_400(self) -> None:
        card = self._card("Card")
        payloads = [
            {"card_id": card["id"], "blocker_id": "", "action": "add"},
            {"card_id": "", "blocker_id": card["id"], "action": "add"},
            {"card_id": card["id"], "blocker_id": card["id"], "action": "frobnicate"},
            {"card_id": card["id"], "blocker_id": 12, "action": "add"},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertEqual(
                    self._link(
                        payload["card_id"], payload["blocker_id"], payload["action"]
                    ).status,
                    400,
                )

    # --------------------------------------------------------- provider layer

    def test_unfinished_blockers_empties_when_the_blocker_lands_in_done(self) -> None:
        blocker = self._card("Blocker")
        blocked = self._card("Blocked")
        kanban.add_link(blocked["id"], blocker["id"])
        self.assertEqual(self.board.unfinished_blockers(blocked["id"]), [blocker["id"]])

        self.board.move_card(blocker["id"], self.columns["Done"]["id"])
        self.assertEqual(self.board.unfinished_blockers(blocked["id"]), [])
        self.assertEqual(self._snapshot_card(blocked["id"])["blocked_by"][0]["done"], True)


if __name__ == "__main__":
    unittest.main()
