"""Tests for editing/deleting board-level labels.

The native board renames, recolors and deletes whole labels through
``POST /api/kanban/labels`` (``action: "edit" | "delete"``). The route owns
validation and error mapping; ``belphegor.kanban`` owns the bridge-managed
guards; the SQLite provider owns the rows. These tests run the real service and
provider against a temporary board so the three layers are covered together.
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
from belphegor import runtime  # noqa: E402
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


def _labels_request(payload: dict) -> _Harness:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Host": "127.0.0.1:8787",
        "Content-Length": str(len(body)),
        "Content-Type": "application/json",
    }
    return _Harness("/api/kanban/labels", body=body, headers=headers)


class KanbanLabelTest(unittest.TestCase):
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
        self.card = self.board.create_card(
            self.general["id"], self.columns["To-Do"]["id"], "Card", ""
        )
        previous = runtime.BOARD
        self.addCleanup(setattr, runtime, "BOARD", previous)
        runtime.BOARD = self.board

    def tearDown(self) -> None:
        self.board.close()
        self.tmp.cleanup()

    def _make_label(self, title: str, color: str = "4f7cff") -> str:
        self.board.add_label(self.card["id"], title, color)
        snapshot = self.board.board_snapshot(self.general["id"])
        return next(
            label["id"] for label in snapshot["labels"] if label["title"] == title
        )

    # ------------------------------------------------------------ HTTP route

    def test_edit_renames_and_recolors_over_http(self) -> None:
        label_id = self._make_label("bug", "#ff0000")
        handler = _labels_request(
            {"action": "edit", "label_id": label_id, "title": "defect", "color": "#00ff00"}
        )
        handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(
            handler.json_body(),
            {
                "ok": True,
                "label": {"id": label_id, "title": "defect", "color": "#00ff00"},
            },
        )
        self.assertEqual(
            self.board.label(label_id),
            {"id": label_id, "title": "defect", "color": "#00ff00"},
        )

    def test_edit_forwards_only_provided_fields(self) -> None:
        label_id = self._make_label("bug", "#ff0000")
        handler = _labels_request(
            {"action": "edit", "label_id": label_id, "color": "#00ff00"}
        )
        handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.json_body()["label"]["title"], "bug")
        self.assertEqual(handler.json_body()["label"]["color"], "#00ff00")

    def test_delete_removes_the_label(self) -> None:
        label_id = self._make_label("bug")
        handler = _labels_request({"action": "delete", "label_id": label_id})
        handler.do_POST()

        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.json_body(), {"ok": True, "deleted": label_id})
        with self.assertRaises(KeyError):
            self.board.label(label_id)

    def test_unknown_label_id_is_404(self) -> None:
        for action in ("edit", "delete"):
            with self.subTest(action=action):
                payload = {"action": action, "label_id": "no-such-label"}
                if action == "edit":
                    payload["title"] = "x"
                handler = _labels_request(payload)
                handler.do_POST()
                self.assertEqual(handler.status, 404)

    def test_bridge_managed_labels_are_rejected(self) -> None:
        titles = ["audited", "model:gpt", "repo:foo", runtime.TRIGGER_LABEL]
        for title in titles:
            label_id = self._make_label(title)
            for payload in (
                {"action": "edit", "label_id": label_id, "title": "renamed"},
                {"action": "edit", "label_id": label_id, "color": "#123456"},
                {"action": "delete", "label_id": label_id},
            ):
                with self.subTest(title=title, action=payload["action"]):
                    handler = _labels_request(payload)
                    handler.do_POST()
                    self.assertEqual(handler.status, 400)
            # Rejected edits/deletes leave the row exactly as it was.
            self.assertEqual(self.board.label(label_id)["title"], title)

    def test_invalid_edit_payloads_are_400(self) -> None:
        label_id = self._make_label("bug")
        payloads = [
            {"action": "edit", "label_id": label_id},
            {"action": "edit", "label_id": label_id, "title": "   "},
            {"action": "edit", "label_id": label_id, "title": "x" * 129},
            {"action": "edit", "label_id": label_id, "color": "red"},
            {"action": "edit", "label_id": label_id, "color": "12345"},
            {"action": "edit", "label_id": label_id, "color": "#"},
            {"action": "edit", "label_id": label_id, "color": 12},
            {"action": "edit", "label_id": label_id, "title": 12},
            {"action": "edit", "title": "x"},
            {"action": "delete"},
            {"action": "frobnicate", "card_id": self.card["id"], "title": "x"},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                handler = _labels_request(payload)
                handler.do_POST()
                self.assertEqual(handler.status, 400)
        self.assertEqual(self.board.label(label_id)["title"], "bug")

    # --------------------------------------------------------- service layer

    def test_service_label_returns_the_row(self) -> None:
        from belphegor import kanban

        label_id = self._make_label("bug", "#ff0000")
        self.assertEqual(
            kanban.label(label_id),
            {"id": label_id, "title": "bug", "color": "#ff0000"},
        )
        with self.assertRaises(ValueError):
            kanban.label("")
        with self.assertRaises(ValueError):
            kanban.label(None)

    def test_service_guards_apply_before_mutation(self) -> None:
        from belphegor import kanban

        trigger_id = self._make_label(runtime.TRIGGER_LABEL)
        repo_id = self._make_label("repo:foo")
        for label_id in (trigger_id, repo_id):
            with self.assertRaisesRegex(ValueError, "bridge-managed"):
                kanban.edit_label(label_id, title="renamed")
            with self.assertRaisesRegex(ValueError, "bridge-managed"):
                kanban.delete_label(label_id)

    def test_service_edit_cannot_mint_a_bridge_managed_name(self) -> None:
        from belphegor import kanban

        label_id = self._make_label("bug")
        with self.assertRaisesRegex(ValueError, "bridge-managed"):
            kanban.edit_label(label_id, title="audited")
        self.assertEqual(self.board.label(label_id)["title"], "bug")

    def test_clearing_the_color_keeps_the_label_on_the_card(self) -> None:
        label_id = self._make_label("bug", "#ff0000")
        handler = _labels_request(
            {"action": "edit", "label_id": label_id, "color": ""}
        )
        handler.do_POST()
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.json_body()["label"]["color"], "")
        self.assertEqual(self.board.label(label_id)["color"], "")

        snapshot = self.board.board_snapshot(self.general["id"])
        labels = next(c for c in snapshot["cards"] if c["id"] == self.card["id"])[
            "labels"
        ]
        self.assertEqual([label["title"] for label in labels], ["bug"])

    def test_renaming_a_label_to_the_trigger_title_is_400(self) -> None:
        label_id = self._make_label("bug")
        handler = _labels_request(
            {"action": "edit", "label_id": label_id, "title": runtime.TRIGGER_LABEL}
        )
        handler.do_POST()
        self.assertEqual(handler.status, 400)
        self.assertIn("bridge-managed", handler.json_body()["error"])
        self.assertEqual(self.board.label(label_id)["title"], "bug")


if __name__ == "__main__":
    unittest.main()
