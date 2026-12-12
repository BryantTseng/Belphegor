"""Tests for the dependency gate in ``lifecycle.needs_work``.

A card with an unfinished blocker is not picked up by background reconciliation,
but an explicit user comment (or an audit request) still runs it. Once every
blocker reaches Done the card becomes eligible again.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from providers import Label, Task  # noqa: E402
from providers.sqlite import BuiltinBoard  # noqa: E402
from belphegor import lifecycle, runtime  # noqa: E402
from belphegor.audit import AUDIT_REQUEST_LABEL  # noqa: E402


class BlockedGateTest(unittest.TestCase):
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
        self.columns = {
            column["name"]: column
            for column in self.board.board_snapshot(self.general["id"])["columns"]
        }
        previous = runtime.BOARD
        self.addCleanup(setattr, runtime, "BOARD", previous)
        runtime.BOARD = self.board

    def tearDown(self) -> None:
        self.board.close()
        self.tmp.cleanup()

    def _card(self, title: str) -> dict:
        return self.board.create_card(
            self.general["id"], self.columns["To-Do"]["id"], title, ""
        )

    def _needs_work(self, card_id: str, *, audit: bool = False) -> bool:
        labels = [Label(id="1", title=runtime.TRIGGER_LABEL)]
        if audit:
            labels.append(Label(id="2", title=AUDIT_REQUEST_LABEL))
        task = Task(
            id=card_id,
            title="Card",
            labels=labels,
        )
        with (
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="test-agent")),
            mock.patch.object(lifecycle, "_needs_intake", return_value=False),
        ):
            return lifecycle.needs_work(task)

    def test_open_blocker_keeps_the_card_out_of_the_loop(self) -> None:
        blocker = self._card("Blocker")
        blocked = self._card("Blocked")
        self.board.add_card_link(blocker["id"], blocked["id"])

        self.assertFalse(self._needs_work(blocked["id"]))
        # The blocker itself has no unfinished dependency.
        self.assertTrue(self._needs_work(blocker["id"]))

    def test_card_runs_once_the_blocker_is_done(self) -> None:
        blocker = self._card("Blocker")
        blocked = self._card("Blocked")
        self.board.add_card_link(blocker["id"], blocked["id"])
        self.assertFalse(self._needs_work(blocked["id"]))

        self.board.move_card(blocker["id"], self.columns["Done"]["id"])
        self.assertTrue(self._needs_work(blocked["id"]))

    def test_pending_user_comment_still_runs_a_blocked_card(self) -> None:
        blocker = self._card("Blocker")
        blocked = self._card("Blocked")
        self.board.add_card_link(blocker["id"], blocked["id"])
        self.assertFalse(self._needs_work(blocked["id"]))

        self.board.post_user_comment(blocked["id"], "please start on this")
        self.assertTrue(self._needs_work(blocked["id"]))

    def test_audit_request_still_runs_a_blocked_card(self) -> None:
        blocker = self._card("Blocker")
        blocked = self._card("Blocked")
        self.board.add_card_link(blocker["id"], blocked["id"])
        self.assertFalse(self._needs_work(blocked["id"]))

        self.assertTrue(self._needs_work(blocked["id"], audit=True))


if __name__ == "__main__":
    unittest.main()
