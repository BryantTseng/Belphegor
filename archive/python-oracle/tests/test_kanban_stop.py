"""Service-level tests for stopping/interrupting a card's run.

Covers ``kanban.interrupt`` (steer a live turn, force a queued turn, or stop for
good) plus the ``jobs.enqueue_now`` / ``jobs.enqueue_once_now`` /
``jobs.cancel_queued`` queue controls it builds on.
"""

from __future__ import annotations

import os
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from providers import Task  # noqa: E402
from belphegor import jobs, kanban, liveness, runtime  # noqa: E402


class _FakeBoard:
    """Minimal board that records comments/moves and serves card details."""

    def __init__(self):
        self.user_comments = []
        self.bot_comments = []
        self.moved = []
        self.bucket_moves = []
        self.comments = []

    def _append(self, text: str, is_bot: bool) -> dict:
        comment = {
            "id": f"m{len(self.comments) + 1}",
            "is_bot": is_bot,
            "body_text": text,
        }
        self.comments.append(comment)
        return comment

    def post_user_comment(self, task_id, text):
        self.user_comments.append((task_id, text))
        self._append(text, is_bot=False)

    def post_comment(self, task_id, text):
        self.bot_comments.append((task_id, text))
        comment = self._append(text, is_bot=True)
        return types.SimpleNamespace(id=comment["id"], body_text=text)

    def card_detail(self, task_id):
        return {
            "card": {"id": task_id, "title": "Card", "list_name": "Doing"},
            "comments": [dict(comment) for comment in self.comments],
        }

    def get_task(self, task_id):
        return Task(id=task_id, title="Card", project_id="b1")

    def board_snapshot(self, board_id):
        return {
            "id": board_id,
            "name": "KB",
            "columns": [
                {"id": "l1", "name": "Doing"},
                {"id": "l7", "name": "Need Action"},
            ],
            "cards": [{"id": "c1", "title": "Card"}],
            "labels": [],
        }

    def move_card(self, task_id, list_id, position=None):
        self.moved.append((task_id, list_id, position))
        return True

    def move_to(self, task, bucket):
        self.bucket_moves.append((task, bucket))
        return True


class TestKanbanInterrupt(unittest.TestCase):
    def setUp(self):
        self.board = _FakeBoard()
        self.patches = [
            mock.patch.object(runtime, "BOARD", self.board),
            mock.patch.object(jobs, "enqueue_once_now"),
            mock.patch.object(jobs, "enqueue_now"),
            mock.patch.object(jobs, "cancel_queued", return_value=True),
            mock.patch.object(jobs, "queued_ids", return_value=set()),
            mock.patch.object(jobs, "is_busy", return_value=False),
            mock.patch.object(jobs, "has_pending", return_value=False),
            mock.patch.object(jobs, "has_claimed", return_value=False),
            mock.patch.object(liveness, "active_kind", return_value=None),
            mock.patch.object(liveness, "active_kinds", return_value={}),
            mock.patch.object(runtime, "queue_steer"),
            mock.patch.object(runtime, "cancel_card"),
            mock.patch.object(runtime, "clear_cancel"),
            mock.patch.object(runtime, "kill_card_procs"),
            mock.patch.object(runtime, "take_steer"),
            mock.patch.object(runtime, "active_jobs", return_value={}),
            mock.patch.object(runtime, "has_procs", return_value=False),
        ]
        (
            _board,
            self.enqueue_once_now,
            self.enqueue_now,
            self.cancel_queued,
            self.queued_ids,
            self.is_busy,
            self.has_pending,
            self.has_claimed,
            self.active_kind,
            _active_kinds,
            self.queue_steer,
            self.cancel_card,
            self.clear_cancel,
            self.kill_card_procs,
            self.take_steer,
            self.active_jobs,
            self.has_procs,
        ) = [patch.start() for patch in self.patches]
        kanban.invalidate()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        kanban.invalidate()

    def _make_live(self):
        self.active_kind.return_value = "run"
        self.active_jobs.return_value = {"c1": "run"}
        self.has_procs.return_value = True

    def _make_queued(self):
        self.queued_ids.return_value = {"c1"}
        self.is_busy.return_value = True
        self.has_pending.return_value = True

    def _make_claimed(self):
        # The worker holds an entry and is executing its claimed item, but its
        # queue is empty and no provider process has spawned yet.
        self.is_busy.return_value = True
        self.has_claimed.return_value = True

    # ------------------------------------------------------------- steer text

    def test_steer_on_live_run_posts_comment_and_kills_the_turn(self):
        self._make_live()

        result = kanban.interrupt("c1", "please redo the migration")

        self.assertEqual(
            result,
            {
                "card_id": "c1",
                "delivery": "interrupted",
                "comment_id": "m1",
            },
        )
        self.assertEqual(self.board.user_comments, [("c1", "please redo the migration")])
        self.queue_steer.assert_called_once_with("c1", "m1", "please redo the migration")
        self.enqueue_once_now.assert_called_once_with("c1")
        self.cancel_card.assert_called_once_with("c1", reason="steer")
        self.kill_card_procs.assert_called_once_with("c1")

    def test_steer_reuses_the_newest_human_comment_id(self):
        self._make_live()
        self.board.comments = [
            {"id": "m1", "is_bot": True, "body_text": "working"},
            {"id": "m2", "is_bot": False, "body_text": "earlier answer"},
        ]

        result = kanban.interrupt("c1", "new direction")

        self.assertEqual(result["comment_id"], "m3")
        self.assertEqual(self.board.comments[-1]["id"], "m3")
        self.assertFalse(self.board.comments[-1]["is_bot"])

    def test_steer_does_not_mark_a_raced_human_comment_as_its_own(self):
        self._make_live()
        self.board.card_detail = mock.Mock(
            return_value={
                "card": {"id": "c1", "title": "Card", "list_name": "Doing"},
                "comments": [
                    {"id": "m1", "is_bot": False, "body_text": "go"},
                    {"id": "m2", "is_bot": False, "body_text": "a concurrent reply"},
                ],
            }
        )

        result = kanban.interrupt("c1", "go")

        # Falling back to no id lets the runner dedupe by text instead of
        # excluding the wrong comment from the pending list.
        self.assertIsNone(result["comment_id"])
        self.queue_steer.assert_called_once_with("c1", None, "go")

    def test_steer_without_a_resolved_comment_id_still_queues(self):
        self.board.card_detail = mock.Mock(side_effect=RuntimeError("detail boom"))

        result = kanban.interrupt("c1", "go")

        self.assertEqual(result["delivery"], "queued")
        self.assertIsNone(result["comment_id"])
        self.queue_steer.assert_called_once_with("c1", None, "go")

    def test_steer_on_idle_card_forces_a_queued_run_without_killing(self):
        result = kanban.interrupt("c1", "start over")

        self.assertEqual(result["delivery"], "queued")
        self.assertEqual(result["comment_id"], "m1")
        self.enqueue_once_now.assert_called_once_with("c1")
        self.cancel_card.assert_not_called()
        self.kill_card_procs.assert_not_called()

    def test_steer_on_queued_card_reports_queued(self):
        self._make_queued()

        result = kanban.interrupt("c1", "when it starts, use postgres")

        self.assertEqual(result["delivery"], "queued")
        self.enqueue_once_now.assert_called_once_with("c1")
        self.cancel_card.assert_not_called()

    def test_steer_on_a_claimed_turn_without_procs_marks_it_cancelled(self):
        # The worker claimed the item but is still blocked in acquire_slot: the
        # journal has no live entry yet and no provider process exists, so the
        # steer must cancel that turn instead of reporting a mere queue.
        self._make_claimed()
        self.kill_card_procs.return_value = 0

        result = kanban.interrupt("c1", "use the other approach")

        self.assertEqual(result["delivery"], "interrupted")
        self.cancel_card.assert_called_once_with("c1", reason="steer")
        self.enqueue_once_now.assert_called_once_with("c1")

    def test_steer_with_nothing_live_or_claimed_reports_queued(self):
        self.kill_card_procs.return_value = 0

        result = kanban.interrupt("c1", "start from scratch")

        self.assertEqual(result["delivery"], "queued")
        self.cancel_card.assert_not_called()
        self.kill_card_procs.assert_not_called()
        self.enqueue_once_now.assert_called_once_with("c1")

    def test_steer_with_a_slot_but_nothing_killed_still_interrupts(self):
        # The run still owns a slot, so the turn is marked for cancellation even
        # when the kill signalled no process.
        self.active_jobs.return_value = {"c1": "run"}
        self.kill_card_procs.return_value = 0

        result = kanban.interrupt("c1", "redo it")

        self.assertEqual(result["delivery"], "interrupted")
        self.cancel_card.assert_called_once_with("c1", reason="steer")
        self.clear_cancel.assert_not_called()

    def test_steer_with_stale_journal_liveness_reports_queued(self):
        # The journal still names a run, but no slot, claim or process is left:
        # reporting a kill would be a lie, and the flag must not abort the
        # follow-up turn that carries the message.
        self.active_kind.return_value = "run"
        self.kill_card_procs.return_value = 0

        result = kanban.interrupt("c1", "again")

        self.assertEqual(result["delivery"], "queued")
        self.cancel_card.assert_called_once_with("c1", reason="steer")
        self.clear_cancel.assert_called_once_with("c1")

    def test_blank_or_oversized_text_is_rejected_before_any_write(self):
        for text in ("", "   ", "\n\t", "x" * 20001):
            with self.subTest(text=text[:10]):
                with self.assertRaises(ValueError):
                    kanban.interrupt("c1", text)

        self.assertEqual(self.board.user_comments, [])
        self.queue_steer.assert_not_called()
        self.enqueue_once_now.assert_not_called()

    def test_text_at_the_limit_is_accepted(self):
        result = kanban.interrupt("c1", "x" * 20000)

        self.assertEqual(result["delivery"], "queued")
        self.assertEqual(len(self.board.user_comments), 1)

    def test_non_string_text_is_rejected(self):
        with self.assertRaises(ValueError):
            kanban.interrupt("c1", 5)  # type: ignore[arg-type]

        self.assertEqual(self.board.user_comments, [])

    def test_invalid_card_id_is_rejected(self):
        with self.assertRaises(ValueError):
            kanban.interrupt("../etc/passwd", "hi")

        self.assertEqual(self.board.user_comments, [])
        self.enqueue_now.assert_not_called()

    # ------------------------------------------------------------------- stop

    def test_stop_on_live_run_cancels_without_posting(self):
        self._make_live()

        result = kanban.interrupt("c1")

        self.assertEqual(
            result, {"card_id": "c1", "delivery": "stopped", "comment_id": None}
        )
        self.cancel_card.assert_called_once_with("c1", reason="stop")
        self.kill_card_procs.assert_called_once_with("c1")
        # A stop also drops the follow-up run and steering text an earlier
        # Interrupt & send left behind, so the card cannot resurrect in Doing.
        self.cancel_queued.assert_called_once_with("c1")
        self.take_steer.assert_called_once_with("c1")
        self.assertEqual(self.board.bot_comments, [])

    def test_stop_ignores_stale_liveness_without_a_process(self):
        # Liveness is journal-backed and can lag: with no slot held and no
        # process to kill the stop must not claim success (and must not kill
        # anything), it falls through to the no-live-run answer instead.
        self.active_kind.return_value = "run"

        with self.assertRaises(kanban.NoLiveRun):
            kanban.interrupt("c1")

        self.cancel_card.assert_not_called()
        self.kill_card_procs.assert_not_called()
        self.cancel_queued.assert_not_called()

    def test_stop_with_a_slot_but_no_process_marks_the_claimed_turn(self):
        # The turn holds a slot but has not spawned its provider yet: there is
        # nothing to kill, so the stop marks the claimed turn and parks it.
        self._make_live()
        self.has_procs.return_value = False
        self._make_claimed()

        kanban.interrupt("c1")

        self.cancel_card.assert_called_once_with("c1", reason="stop")
        self.kill_card_procs.assert_not_called()
        self.assertEqual(self.board.moved, [("c1", "l7", None)])

    def test_stop_on_an_audit_is_refused(self):
        self.active_kind.return_value = "audit"

        with self.assertRaises(kanban.NoLiveRun) as ctx:
            kanban.interrupt("c1")

        self.assertEqual(str(ctx.exception), "an audit cannot be interrupted")
        self.cancel_card.assert_not_called()
        self.kill_card_procs.assert_not_called()

    def test_steer_during_an_audit_only_queues(self):
        # Audits never read the cancel flag and their processes are not tagged
        # per card, so a message must queue instead of pretending to kill.
        self.active_kind.return_value = "audit"

        result = kanban.interrupt("c1", "after the audit, fix the flaky test")

        self.assertEqual(result["delivery"], "queued")
        self.queue_steer.assert_called_once()
        self.enqueue_once_now.assert_called_once_with("c1")
        self.cancel_card.assert_not_called()
        self.kill_card_procs.assert_not_called()

    def test_steer_during_a_claimed_and_slotted_audit_still_only_queues(self):
        # An audit runs inside the jobs worker, so it really is claimed and
        # really owns a slot. Neither may be mistaken for an interruptible run:
        # nothing is cancelled or killed, the cancel flag is not cleared, and
        # the message waits for the audit to finish.
        text = "after the audit, fix the flaky test"
        self.active_kind.return_value = "audit"
        self._make_claimed()
        self.active_jobs.return_value = {"c1": "audit"}
        self.kill_card_procs.return_value = 3  # must never be reached

        result = kanban.interrupt("c1", text)

        self.assertEqual(result["delivery"], "queued")
        self.assertEqual(result["comment_id"], "m1")
        # The message is posted as a user comment and queued in the steer inbox.
        self.assertEqual(self.board.user_comments, [("c1", text)])
        self.queue_steer.assert_called_once_with("c1", "m1", text)
        self.cancel_card.assert_not_called()
        self.kill_card_procs.assert_not_called()
        self.clear_cancel.assert_not_called()
        # Exactly one forced run is still queued for after the audit.
        self.enqueue_once_now.assert_called_once_with("c1")

    def test_stop_on_queued_card_drains_queue_notes_and_moves(self):
        self._make_queued()

        result = kanban.interrupt("c1")

        self.assertEqual(result["delivery"], "stopped")
        self.cancel_queued.assert_called_once_with("c1")
        self.assertEqual(
            self.board.bot_comments,
            [("c1", "⏹ Stopped by user before it started.")],
        )
        # Moved with the provider's move_card into the resolved Need Action column.
        self.assertEqual(self.board.moved, [("c1", "l7", None)])
        self.cancel_card.assert_not_called()
        self.kill_card_procs.assert_not_called()

    def test_stop_on_claimed_queue_item_marks_the_turn_for_cancel(self):
        self._make_claimed()

        kanban.interrupt("c1")

        self.cancel_card.assert_called_once_with("c1", reason="stop")
        self.take_steer.assert_called_once_with("c1")

    def test_stop_on_an_idle_worker_entry_is_a_409(self):
        # An empty queue plus a live worker entry is just the ~5 s idle poll:
        # there is nothing to stop, so no false "before it started" note.
        self.is_busy.return_value = True

        with self.assertRaises(kanban.NoLiveRun):
            kanban.interrupt("c1")

        self.cancel_card.assert_not_called()
        self.cancel_queued.assert_not_called()
        self.assertEqual(self.board.bot_comments, [])
        self.assertEqual(self.board.moved, [])

    def test_stop_falls_back_to_move_to_when_column_cannot_be_resolved(self):
        self._make_queued()
        self.board.board_snapshot = lambda board_id: {
            "id": board_id,
            "columns": [],
            "cards": [],
            "labels": [],
        }
        kanban.invalidate()

        kanban.interrupt("c1")

        self.assertEqual(self.board.moved, [])
        self.assertEqual(len(self.board.bucket_moves), 1)
        self.assertEqual(self.board.bucket_moves[0][1], runtime.BUCKET_NEEDS_ACTION)

    def test_stop_with_nothing_live_raises_no_live_run(self):
        with self.assertRaises(kanban.NoLiveRun) as ctx:
            kanban.interrupt("c1")

        self.assertIsInstance(ctx.exception, ValueError)
        self.assertEqual(str(ctx.exception), "no live run for this card")
        self.cancel_queued.assert_not_called()
        self.assertEqual(self.board.bot_comments, [])

    def test_stop_does_not_restart_the_card(self):
        self._make_queued()

        kanban.interrupt("c1")

        self.enqueue_once_now.assert_not_called()


class TestJobsQueueControls(unittest.TestCase):
    """``enqueue_now`` forces a turn; ``cancel_queued`` drains without a slot."""

    def setUp(self):
        with jobs._qlock:
            jobs._queues.clear()
        self.addCleanup(self._clear)
        for name, value in (("SHUTDOWN", threading.Event()), ("_active", {})):
            patch = mock.patch.object(runtime, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        # Keep the queue entries parked: no worker consumes the items.
        worker = mock.patch.object(jobs, "_worker")
        worker.start()
        self.addCleanup(worker.stop)

    @staticmethod
    def _clear():
        with jobs._qlock:
            jobs._queues.clear()

    def _qsize(self, task_id: str) -> int:
        with jobs._qlock:
            return jobs._queues[task_id].qsize()

    def test_enqueue_now_forces_a_run_while_the_card_is_active(self):
        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "run"}):
            kanban._enqueue_once("c1")
        self.assertFalse(jobs.is_busy("c1"))

        jobs.enqueue_now("c1")

        self.assertEqual(self._qsize("c1"), 1)

    def test_enqueue_now_adds_a_second_item_instead_of_collapsing(self):
        jobs.enqueue("c1")
        jobs.enqueue("c1")  # collapsed: the queue already holds one item
        self.assertEqual(self._qsize("c1"), 1)

        jobs.enqueue_now("c1")

        self.assertEqual(self._qsize("c1"), 2)

    def test_enqueue_now_is_a_noop_while_shutting_down(self):
        runtime.SHUTDOWN.set()

        jobs.enqueue_now("c1")

        self.assertFalse(jobs.is_busy("c1"))

    def test_cancel_queued_drains_pending_items(self):
        jobs.enqueue("c1")
        jobs.enqueue_now("c1")
        self.assertEqual(self._qsize("c1"), 2)

        self.assertTrue(jobs.cancel_queued("c1"))
        self.assertEqual(self._qsize("c1"), 0)
        self.assertFalse(jobs.cancel_queued("c1"))

    def test_cancel_queued_keeps_the_worker_entry_while_running(self):
        jobs.enqueue("c1")
        self.assertTrue(jobs.is_busy("c1"))

        self.assertTrue(jobs.cancel_queued("c1"))

        self.assertTrue(jobs.is_busy("c1"))

    def test_cancel_queued_unknown_task_is_false(self):
        self.assertFalse(jobs.cancel_queued("missing"))

    def test_enqueue_once_now_replaces_pending_items(self):
        jobs.enqueue("c1")
        jobs.enqueue_now("c1")
        self.assertEqual(self._qsize("c1"), 2)

        jobs.enqueue_once_now("c1")

        self.assertEqual(self._qsize("c1"), 1)

    def test_enqueue_once_now_is_a_noop_while_shutting_down(self):
        runtime.SHUTDOWN.set()

        jobs.enqueue_once_now("c1")

        self.assertFalse(jobs.is_busy("c1"))

    def test_two_rapid_interrupts_leave_one_pending_run(self):
        board = _FakeBoard()
        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(liveness, "active_kind", return_value=None),
            mock.patch.object(jobs, "has_claimed", return_value=False),
            mock.patch.object(runtime, "has_procs", return_value=False),
            mock.patch.object(runtime, "queue_steer"),
        ):
            kanban.interrupt("c1", "first")
            kanban.interrupt("c1", "second")

        self.assertTrue(jobs.has_pending("c1"))
        self.assertEqual(self._qsize("c1"), 1)
        self.assertEqual(
            board.user_comments, [("c1", "first"), ("c1", "second")]
        )
        # The single forced turn is the only thing left waiting.
        self.assertTrue(jobs.cancel_queued("c1"))
        self.assertFalse(jobs.has_pending("c1"))


if __name__ == "__main__":
    unittest.main()
