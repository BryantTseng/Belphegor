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
from belphegor import jobs, kanban, lifecycle, runtime  # noqa: E402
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

    def _blocked_pair(self) -> tuple[dict, dict]:
        blocker = self._card("Blocker")
        blocked = self._card("Blocked")
        self.board.add_card_link(blocker["id"], blocked["id"])
        return blocker, blocked

    def _no_queue(self) -> mock.MagicMock:
        """Patch the job queue so a test can assert what was enqueued."""
        for patch in (
            mock.patch.object(jobs, "is_busy", return_value=False),
            mock.patch.object(jobs, "enqueue"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        return jobs.enqueue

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

    def test_drag_to_todo_or_doing_does_not_start_a_blocked_card(self) -> None:
        _blocker, blocked = self._blocked_pair()
        enqueue = self._no_queue()

        kanban.move_card(blocked["id"], self.columns["To-Do"]["id"])
        kanban.move_card(blocked["id"], self.columns["Doing"]["id"])

        enqueue.assert_not_called()

    def test_card_created_with_trigger_label_while_blocked_does_not_start(self) -> None:
        blocker = self._card("Blocker")
        enqueue = self._no_queue()
        original = self.board.create_card

        def create_then_link(board_id, list_id, title, description=""):
            created = original(board_id, list_id, title, description)
            self.board.add_card_link(blocker["id"], created["id"])
            return created

        with mock.patch.object(self.board, "create_card", side_effect=create_then_link):
            kanban.create_card(
                self.general["id"],
                self.columns["To-Do"]["id"],
                "Blocked",
                "",
                [runtime.TRIGGER_LABEL],
            )

        enqueue.assert_not_called()

    def test_trigger_label_on_a_blocked_card_does_not_start_it(self) -> None:
        _blocker, blocked = self._blocked_pair()
        enqueue = self._no_queue()

        kanban.add_label(blocked["id"], runtime.TRIGGER_LABEL)

        enqueue.assert_not_called()

    def test_comment_still_starts_a_blocked_card(self) -> None:
        _blocker, blocked = self._blocked_pair()
        enqueue = self._no_queue()

        kanban.comment(blocked["id"], "please start on this")

        enqueue.assert_called_once_with(blocked["id"])

    def test_drag_starts_once_the_blocker_is_done(self) -> None:
        blocker, blocked = self._blocked_pair()
        enqueue = self._no_queue()

        kanban.move_card(blocked["id"], self.columns["Doing"]["id"])
        enqueue.assert_not_called()

        self.board.move_card(blocker["id"], self.columns["Done"]["id"])
        kanban.move_card(blocked["id"], self.columns["To-Do"]["id"])

        enqueue.assert_called_once_with(blocked["id"])

    def test_dependency_check_failure_still_enqueues(self) -> None:
        blocked = self._card("Blocked")
        enqueue = self._no_queue()

        with (
            mock.patch.object(
                self.board, "unfinished_blockers", side_effect=RuntimeError("boom")
            ),
            self.assertLogs("bridge.kanban", level="WARNING"),
        ):
            kanban.move_card(blocked["id"], self.columns["To-Do"]["id"])

        enqueue.assert_called_once_with(blocked["id"])

    def test_unblocked_drag_still_enqueues(self) -> None:
        card = self._card("Free")
        enqueue = self._no_queue()

        kanban.move_card(card["id"], self.columns["To-Do"]["id"])

        enqueue.assert_called_once_with(card["id"])


if __name__ == "__main__":
    unittest.main()
