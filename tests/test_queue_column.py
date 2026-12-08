"""Tests for the Queue column runtime transitions.

A card whose run has to wait for a free slot is parked in the Queue column and
pulled back out when the slot is acquired (or when the bridge restarts).
"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor import audit, jobs, kanban, lifecycle, runner, runtime  # noqa: E402
from providers import Comment, Label, Task  # noqa: E402


class _FakeSlots:
    """Scripted semaphore: ``acquire`` returns each queued result in turn."""

    def __init__(self, *results):
        self._results = list(results)
        self.release = mock.Mock()

    def acquire(self, blocking=True, timeout=None):
        if not self._results:
            raise AssertionError("unexpected extra acquire()")
        return self._results.pop(0)


def _placeholder_board():
    return SimpleNamespace(
        post_comment=mock.Mock(return_value=SimpleNamespace(id="ph1")),
        edit_comment=mock.Mock(),
        delete_comment=mock.Mock(),
    )


class AcquireSlotQueueTests(unittest.TestCase):
    def _acquire(self, slots, shutdown, on_queued=None, kind="run"):
        board = _placeholder_board()
        text = runtime.PH_AUDIT if kind == "audit" else runtime.PH_WORKING
        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(runtime, "RUN_SLOTS", slots),
            mock.patch.object(runtime, "SHUTDOWN", shutdown),
            mock.patch.object(runtime, "_active", {}),
        ):
            placeholder = jobs.acquire_slot(
                "c1", text, kind, on_queued=on_queued
            )
        return board, placeholder

    def test_on_queued_called_once_when_slot_is_busy(self):
        slots = _FakeSlots(False, False, True)
        on_queued = mock.Mock()

        board, placeholder = self._acquire(slots, threading.Event(), on_queued)

        on_queued.assert_called_once_with()
        self.assertIs(placeholder, board.post_comment.return_value)
        board.post_comment.assert_any_call("c1", runtime.PH_QUEUED)
        board.edit_comment.assert_called_once_with("c1", "ph1", runtime.PH_WORKING)

    def test_on_queued_not_called_when_slot_is_acquired_immediately(self):
        slots = _FakeSlots(True)
        on_queued = mock.Mock()

        board, _ = self._acquire(slots, threading.Event(), on_queued)

        on_queued.assert_not_called()
        board.post_comment.assert_called_once_with("c1", runtime.PH_WORKING)
        board.edit_comment.assert_not_called()

    def test_on_queued_exception_is_swallowed(self):
        slots = _FakeSlots(False, True)
        on_queued = mock.Mock(side_effect=RuntimeError("board down"))

        with self.assertLogs("bridge", level="WARNING"):
            board, placeholder = self._acquire(slots, threading.Event(), on_queued)

        on_queued.assert_called_once_with()
        self.assertIs(placeholder, board.post_comment.return_value)
        board.edit_comment.assert_called_once_with("c1", "ph1", runtime.PH_WORKING)

    def test_audit_queue_posts_audit_marker(self):
        slots = _FakeSlots(False, True)
        on_queued = mock.Mock()

        board, _ = self._acquire(slots, threading.Event(), on_queued, kind="audit")

        on_queued.assert_called_once_with()
        board.post_comment.assert_any_call("c1", runtime.PH_QUEUED_AUDIT)
        board.edit_comment.assert_called_once_with("c1", "ph1", runtime.PH_AUDIT)

    def test_shutdown_skips_queue_move_and_retains_placeholder(self):
        slots = _FakeSlots(False)
        shutdown = threading.Event()
        shutdown.set()
        board = _placeholder_board()
        on_queued = mock.Mock()

        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(runtime, "RUN_SLOTS", slots),
            mock.patch.object(runtime, "SHUTDOWN", shutdown),
            mock.patch.object(runtime, "_active", {}),
        ):
            with self.assertRaises(runtime.ShuttingDown):
                jobs.acquire_slot(
                    "c1", runtime.PH_WORKING, "run", on_queued=on_queued
                )

        on_queued.assert_not_called()
        board.post_comment.assert_called_once_with("c1", runtime.PH_QUEUED)
        board.delete_comment.assert_not_called()

    def test_mid_wait_shutdown_retains_marker_after_queue_move(self):
        slots = _FakeSlots(False)
        shutdown = threading.Event()
        board = _placeholder_board()
        on_queued = mock.Mock(side_effect=shutdown.set)

        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(runtime, "RUN_SLOTS", slots),
            mock.patch.object(runtime, "SHUTDOWN", shutdown),
            mock.patch.object(runtime, "_active", {}),
        ):
            with self.assertRaises(runtime.ShuttingDown):
                jobs.acquire_slot(
                    "c1", runtime.PH_WORKING, "run", on_queued=on_queued
                )

        on_queued.assert_called_once_with()
        board.post_comment.assert_called_once_with("c1", runtime.PH_QUEUED)
        board.edit_comment.assert_not_called()
        board.delete_comment.assert_not_called()


class RunnerQueueTransitionTests(unittest.TestCase):
    def test_handle_forwards_on_queued_that_moves_card_to_queue(self):
        task = Task(
            id="c1",
            title="Card",
            labels=[Label(id="1", title=runtime.TRIGGER_LABEL)],
        )
        board = SimpleNamespace(
            get_task=mock.Mock(return_value=task),
            get_comments=mock.Mock(return_value=[]),
            current_bucket=lambda t: "to-do",
            is_from_bot=lambda c: False,
        )
        placeholder = SimpleNamespace(id="ph1")
        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy")),
            mock.patch.object(runner, "needs_intake", return_value=False),
            mock.patch.object(runner, "is_plan_first", return_value=False),
            mock.patch.object(
                runner.intake, "reconcile_default_labels", return_value=task
            ),
            mock.patch.object(
                runner.prompt_build, "build_task_prompt", return_value="prompt"
            ),
            mock.patch.object(
                runner.jobs, "acquire_slot", return_value=placeholder
            ) as acquire,
            mock.patch.object(runner.jobs, "finish_job"),
            mock.patch.object(runner, "run_task"),
            mock.patch.object(runner.kanban, "move_to") as move_to,
        ):
            runner.handle("c1")
            acquire.call_args.kwargs["on_queued"]()

        kwargs = acquire.call_args.kwargs
        self.assertIn("on_queued", kwargs)
        self.assertEqual(acquire.call_args.args[:3], ("c1", runtime.PH_WORKING, "run"))
        move_to.assert_called_once_with(task, runtime.BUCKET_QUEUE)


class AuditQueueTransitionTests(unittest.TestCase):
    def test_maybe_audit_acquires_a_slot_without_moving_the_card(self):
        task = Task(
            id="c1",
            title="Card",
            labels=[Label(id="1", title=runtime.TRIGGER_LABEL)],
        )
        placeholder = SimpleNamespace(id="ph1")

        with (
            mock.patch.object(
                audit.workspace,
                "ensure_task_workspace",
                return_value=(Path("/tmp/queue-audit"), None),
            ),
            mock.patch.object(
                audit.jobs, "acquire_slot", return_value=placeholder
            ) as acquire,
            mock.patch.object(audit.jobs, "finish_job"),
            mock.patch.object(audit, "audit_task") as audit_task,
            mock.patch.object(audit.kanban, "move_to") as move_to,
        ):
            audit.maybe_audit(task, "sess-1")

        # An audit is read-only: no on_queued move, no column change at all.
        self.assertEqual(acquire.call_args.args, ("c1", runtime.PH_AUDIT, "audit"))
        self.assertNotIn("on_queued", acquire.call_args.kwargs)
        move_to.assert_not_called()
        audit_task.assert_called_once()

    def test_maybe_audit_never_moves_the_card_even_if_the_board_fails(self):
        task = Task(
            id="c1",
            title="Card",
            labels=[Label(id="1", title=runtime.TRIGGER_LABEL)],
        )
        placeholder = SimpleNamespace(id="ph1")
        with (
            mock.patch.object(
                audit.workspace,
                "ensure_task_workspace",
                return_value=(Path("/tmp/queue-audit"), None),
            ),
            mock.patch.object(
                audit.jobs, "acquire_slot", return_value=placeholder
            ),
            mock.patch.object(audit.jobs, "finish_job"),
            mock.patch.object(audit, "audit_task") as audit_task,
            mock.patch.object(
                audit.kanban, "move_to", side_effect=RuntimeError("board down")
            ) as move_to,
        ):
            audit.maybe_audit(task, "sess-1")

        move_to.assert_not_called()
        audit_task.assert_called_once()


class LifecycleQueueRecoveryTests(unittest.TestCase):
    def _recover(
        self,
        move_to,
        *,
        body=runtime.PH_QUEUED,
        bucket=runtime.BUCKET_QUEUE,
        bodies=None,
    ):
        task = Task(
            id="c1",
            title="Card",
            labels=[Label(id="1", title=runtime.TRIGGER_LABEL)],
        )
        if bodies is None:
            bodies = [] if body is None else [body]
        comments = [
            Comment(id=f"m{index}", body_text=text, body_raw=text)
            for index, text in enumerate(bodies, start=1)
        ]
        board = SimpleNamespace(
            list_triggered_tasks=mock.Mock(return_value=[task]),
            get_comments=mock.Mock(return_value=comments),
            is_from_bot=lambda c: True,
            current_bucket=lambda t: bucket,
            delete_comment=mock.Mock(),
            edit_comment=mock.Mock(),
            add_label=mock.Mock(),
        )
        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(
                runtime,
                "AGENT",
                SimpleNamespace(name="agy", force_cleanup=mock.Mock()),
            ),
            mock.patch.object(lifecycle.kanban, "move_to", move_to),
            mock.patch.object(lifecycle.notifications, "notify") as notify,
            mock.patch.object(lifecycle.jobs, "is_busy", return_value=False),
            mock.patch.object(lifecycle.jobs, "enqueue") as enqueue,
        ):
            lifecycle.recover_interrupted()
        return task, board, notify, enqueue

    def test_recover_interrupted_returns_queued_card_to_todo(self):
        move_to = mock.Mock(return_value=True)

        task, board, notify, enqueue = self._recover(move_to)

        move_to.assert_called_once_with(task, "to-do")
        board.delete_comment.assert_called_once_with("c1", "m1")
        board.add_label.assert_not_called()
        enqueue.assert_not_called()
        notify.assert_not_called()

    def test_recover_interrupted_returns_queued_audit_to_needs_action(self):
        move_to = mock.Mock(return_value=True)

        task, board, notify, enqueue = self._recover(
            move_to, body=runtime.PH_QUEUED_AUDIT
        )

        # There is no Auditing column anymore: a queued audit returns to Need
        # Action and regains the audit-request label so it runs again.
        move_to.assert_called_once_with(task, runtime.BUCKET_NEEDS_ACTION)
        board.delete_comment.assert_called_once_with("c1", "m1")
        board.add_label.assert_called_once_with(
            "c1", audit.AUDIT_REQUEST_LABEL, audit.AUDIT_REQUEST_COLOR
        )
        enqueue.assert_called_once_with("c1")
        notify.assert_not_called()

    def test_recover_interrupted_sends_unmarked_queue_card_to_needs_action(self):
        move_to = mock.Mock(return_value=True)

        task, board, notify, enqueue = self._recover(move_to, body=None)

        move_to.assert_called_once_with(task, runtime.BUCKET_NEEDS_ACTION)
        notify.assert_called_once()
        board.delete_comment.assert_not_called()
        board.add_label.assert_not_called()
        enqueue.assert_not_called()

    def test_recover_interrupted_deletes_marker_when_not_in_queue(self):
        move_to = mock.Mock(return_value=True)

        _task, board, notify, enqueue = self._recover(
            move_to, body=runtime.PH_QUEUED_AUDIT, bucket=runtime.BUCKET_NEEDS_ACTION
        )

        # The card never left its column, so only the marker is dropped; the
        # audit is still replayed on startup via the label + worker queue.
        move_to.assert_not_called()
        board.delete_comment.assert_called_once_with("c1", "m1")
        board.add_label.assert_called_once_with(
            "c1", audit.AUDIT_REQUEST_LABEL, audit.AUDIT_REQUEST_COLOR
        )
        enqueue.assert_called_once_with("c1")
        notify.assert_not_called()

    def test_recover_interrupted_retains_markers_when_move_raises(self):
        move_to = mock.Mock(side_effect=RuntimeError("board down"))

        with self.assertLogs("bridge", level="WARNING"):
            _task, board, notify, enqueue = self._recover(
                move_to, bodies=[runtime.PH_QUEUED, runtime.PH_QUEUED_AUDIT]
            )

        move_to.assert_called_once()
        board.delete_comment.assert_not_called()
        notify.assert_called_once()
        enqueue.assert_called_once_with("c1")

    def test_recover_interrupted_retains_markers_when_move_returns_false(self):
        move_to = mock.Mock(return_value=False)

        _task, board, notify, enqueue = self._recover(move_to)

        move_to.assert_called_once()
        board.delete_comment.assert_not_called()
        notify.assert_called_once()

    def test_recover_interrupted_deletes_all_markers_on_success(self):
        move_to = mock.Mock(return_value=True)

        task, board, notify, enqueue = self._recover(
            move_to, bodies=[runtime.PH_QUEUED, runtime.PH_QUEUED_AUDIT]
        )

        move_to.assert_called_once_with(task, runtime.BUCKET_NEEDS_ACTION)
        self.assertEqual(
            [call.args for call in board.delete_comment.call_args_list],
            [("c1", "m1"), ("c1", "m2")],
        )
        board.add_label.assert_called_once_with(
            "c1", audit.AUDIT_REQUEST_LABEL, audit.AUDIT_REQUEST_COLOR
        )
        enqueue.assert_called_once_with("c1")
        notify.assert_not_called()


class NeedsWorkReconcileTests(unittest.TestCase):
    """The reconcile pickup must not undo a Stop on a sessionless card."""

    def _needs_work(self, bucket: str, *, intake: bool = False) -> bool:
        task = Task(
            id="c1",
            title="Card",
            labels=[Label(id="1", title=runtime.TRIGGER_LABEL)],
        )
        board = SimpleNamespace(
            current_bucket=mock.Mock(return_value=bucket),
            get_comments=mock.Mock(return_value=[]),
            is_from_bot=mock.Mock(return_value=True),
        )
        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="test-agent")),
            mock.patch.object(lifecycle.runner, "is_parked_in_backlog", return_value=False),
            mock.patch.object(lifecycle, "_needs_intake", return_value=intake),
        ):
            return lifecycle.needs_work(task)

    def test_sessionless_card_in_need_action_is_not_restarted(self):
        # A card stopped before it ever got a session id parks in Need Action;
        # restarting it here would undo the Stop within one interval.
        self.assertFalse(self._needs_work(runtime.BUCKET_NEEDS_ACTION))

    def test_sessionless_card_in_an_action_column_still_runs(self):
        self.assertTrue(self._needs_work("to-do"))

    def test_sessionless_intake_card_in_need_action_still_gets_its_prompt(self):
        self.assertTrue(self._needs_work(runtime.BUCKET_NEEDS_ACTION, intake=True))


class QueuedIdsAndWorkerDrainTests(unittest.TestCase):
    """`queued_ids` must reflect waiting work, not work already holding a slot."""

    def setUp(self):
        self._clear_queues()
        self.addCleanup(self._clear_queues)

        shutdown = threading.Event()
        for name, value in (("SHUTDOWN", shutdown), ("_active", {})):
            patcher = mock.patch.object(runtime, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _clear_queues():
        with jobs._qlock:
            jobs._queues.clear()

    def test_queued_ids_excludes_tasks_already_holding_a_slot(self):
        # A mocked worker keeps the entry parked in `_queues` (not consumed).
        with mock.patch.object(jobs, "_worker"):
            jobs.enqueue("c1")

        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "run"}):
            self.assertEqual(jobs.queued_ids(), set())

        with mock.patch.object(runtime, "active_jobs", return_value={}):
            self.assertIn("c1", jobs.queued_ids())

    def test_worker_drops_the_drained_queue_without_waiting_for_the_idle_poll(self):
        handled = threading.Event()

        def handler(task_id):
            self.assertEqual(task_id, "c1")
            handled.set()

        with mock.patch.object(jobs, "_handler", handler):
            jobs.enqueue("c1")
            self.assertTrue(handled.wait(2.0), "worker never ran the handler")

            # The drain check runs in the worker's `finally`; the ~5s idle
            # timeout must not be involved. 2s is comfortably prompt.
            deadline = time.monotonic() + 2.0
            while jobs.is_busy("c1") and time.monotonic() < deadline:
                time.sleep(0.01)

        self.assertFalse(jobs.is_busy("c1"))


class KanbanQueueOverlayTests(unittest.TestCase):
    @staticmethod
    def _snapshot(list_name="Queue", list_id="l6"):
        return {
            "columns": [
                {"id": "l1", "name": "To-Do"},
                {"id": "l2", "name": "Doing"},
                {"id": "l3", "name": "Auditing"},
                {"id": "l4", "name": "Planning"},
                {"id": "l6", "name": "Queue"},
            ],
            "cards": [{"id": "c1", "list_id": list_id, "list_name": list_name}],
        }

    def test_active_jobs_pull_cached_queue_cards_to_their_target_column(self):
        cases = (
            ("run", "l2", "Doing"),
            ("plan", "l4", "Planning"),
        )
        for kind, target_id, target_name in cases:
            with self.subTest(kind=kind):
                snapshot = self._snapshot()

                with mock.patch.object(
                    runtime, "active_jobs", return_value={"c1": kind}
                ):
                    card = kanban._apply_active(snapshot)["cards"][0]

                self.assertEqual(card["active"], kind)
                self.assertEqual(card["list_id"], target_id)
                self.assertEqual(card["list_name"], target_name)

    def test_active_audit_keeps_the_card_in_its_current_column(self):
        # Audits are read-only and have no target column: only the ``active``
        # flag is set so the drawer can show the spinner.
        snapshot = self._snapshot(list_name="Need Action", list_id="l5")

        with mock.patch.object(runtime, "active_jobs", return_value={"c1": "audit"}):
            card = kanban._apply_active(snapshot)["cards"][0]

        self.assertEqual(card["active"], "audit")
        self.assertEqual(card["list_id"], "l5")
        self.assertEqual(card["list_name"], "Need Action")

    def test_queue_is_not_an_enqueue_column(self):
        self.assertIn("to-do", kanban._ENQUEUE_LISTS)
        self.assertIn("todo", kanban._ENQUEUE_LISTS)
        self.assertNotIn(runtime.BUCKET_QUEUE, kanban._ENQUEUE_LISTS)


if __name__ == "__main__":
    unittest.main()
