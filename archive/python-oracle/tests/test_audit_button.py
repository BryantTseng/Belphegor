"""Tests for the on-demand ``audit-request`` label trigger.

The card-detail Audit button attaches a persistent label instead of moving the
card into an Auditing column, so a re-audit works from any column and every
result lands in Need Action.
"""

from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor import audit, lifecycle, runner, runtime, task_model  # noqa: E402
from providers import Comment, Label, Task  # noqa: E402


def _task(labels: list[str], task_id: str = "c1") -> Task:
    return Task(
        id=task_id,
        title="Card",
        labels=[
            Label(id=f"l{index}", title=title)
            for index, title in enumerate(labels, start=1)
        ],
    )


class WantsAuditTests(unittest.TestCase):
    def test_audit_request_label_triggers_even_when_already_audited(self):
        task = _task([audit.AUDITED_LABEL, audit.AUDIT_REQUEST_LABEL])

        self.assertTrue(task_model.wants_audit(task))
        self.assertTrue(runner.wants_audit(task))

    def test_missing_label_never_triggers_an_audit(self):
        self.assertFalse(task_model.wants_audit(_task([audit.AUDITED_LABEL])))
        self.assertFalse(task_model.wants_audit(_task([])))


class _AuditBoard:
    def __init__(self, labels: list[str]):
        self.task = _task(labels)
        self.published: list[tuple[str, str, str]] = []
        self.removed: list[str] = []
        self.added: list[tuple[str, str, str]] = []
        self.moves: list[tuple[str, str]] = []
        self.move_ok = True

    def get_comments(self, task_id: str) -> list[Comment]:
        return []

    def publish(self, task_id: str, comment_id: str, body: str) -> None:
        self.published.append((task_id, comment_id, body))

    def get_task(self, task_id: str) -> Task:
        return self.task

    def remove_labels(self, task: Task, predicate) -> None:
        self.removed.extend(l.title for l in task.labels if predicate(l.title))

    def add_label(self, task_id: str, title: str, color: str) -> None:
        self.added.append((task_id, title, color))

    def move_to(self, task: Task, bucket: str) -> bool:
        self.moves.append((task.id, bucket))
        return self.move_ok


class AuditCompletionTests(unittest.TestCase):
    def _run(self, verdict: str, labels: list[str], *, forced: bool = False, move_ok: bool = True):
        board = _AuditBoard(labels)
        board.move_ok = move_ok
        agent = SimpleNamespace(
            name="claude",
            extract_usage_summary=mock.Mock(return_value=SimpleNamespace(models=[])),
            run_audit=mock.Mock(return_value=f"Audit body\n\n{verdict}"),
        )
        force = threading.Event()
        if forced:
            force.set()
        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(runtime, "AGENT", agent),
            mock.patch.object(runtime, "FORCE", force),
            mock.patch.object(runtime, "RUN_SLOTS", mock.Mock()),
            mock.patch.object(audit, "build_dossier", return_value="dossier"),
            mock.patch.object(audit, "format_usage_summary", return_value=""),
            mock.patch.object(audit.workspace, "git", return_value=""),
            mock.patch.object(audit.notifications, "notify") as notify,
        ):
            audit.audit_task(
                board.task,
                "sess-1",
                Path("/tmp/task-audit"),
                Comment(id="ph1", body_text="working"),
            )
        return board, notify

    def test_clean_audit_consumes_request_label_and_lands_in_need_action(self):
        board, notify = self._run("VERDICT: OK\nFLAGS: ", [audit.AUDIT_REQUEST_LABEL])

        self.assertIn(audit.AUDIT_REQUEST_LABEL, board.removed)
        self.assertEqual(board.moves, [("c1", runtime.BUCKET_NEEDS_ACTION)])
        self.assertIn(("c1", audit.AUDITED_LABEL, audit.AUDITED_COLOR), board.added)
        self.assertFalse(any(title.startswith(audit.FLAG_PREFIX) for _, title, _ in board.added))
        notify.assert_called_once()

    def test_flagged_audit_consumes_request_label_and_lands_in_need_action(self):
        board, notify = self._run(
            "VERDICT: FLAGGED\nFLAGS: secrets, dangerous",
            [audit.AUDIT_REQUEST_LABEL, audit.AUDITED_LABEL],
        )

        self.assertIn(audit.AUDIT_REQUEST_LABEL, board.removed)
        self.assertEqual(board.moves, [("c1", runtime.BUCKET_NEEDS_ACTION)])
        self.assertNotIn("flagged", [bucket for _, bucket in board.moves])
        self.assertIn(("c1", audit.FLAG_PREFIX + "secrets", audit.FLAG_COLOR), board.added)
        self.assertIn(("c1", audit.FLAG_PREFIX + "dangerous", audit.FLAG_COLOR), board.added)
        self.assertIn(("c1", audit.AUDITED_LABEL, audit.AUDITED_COLOR), board.added)
        notify.assert_called_once()

    def test_interrupted_audit_keeps_request_label_for_retry(self):
        board, notify = self._run(
            "VERDICT: OK\nFLAGS: ", [audit.AUDIT_REQUEST_LABEL], forced=True
        )

        self.assertNotIn(audit.AUDIT_REQUEST_LABEL, board.removed)
        self.assertEqual(board.moves, [])
        self.assertTrue(board.published)
        self.assertIn("interrupted", board.published[-1][2].lower())
        notify.assert_not_called()

    def test_failed_need_action_move_warns_but_keeps_the_audit_comment(self):
        with self.assertLogs("bridge", level="WARNING") as logs:
            board, notify = self._run(
                "VERDICT: OK\nFLAGS: ", [audit.AUDIT_REQUEST_LABEL], move_ok=False
            )

        self.assertEqual(board.moves, [("c1", runtime.BUCKET_NEEDS_ACTION)])
        self.assertTrue(board.published)
        notify.assert_called_once()
        title, body = notify.call_args.args[1], notify.call_args.args[2]
        self.assertIn("not in Need Action", title)
        self.assertIn("could not be moved to Need Action", body)
        self.assertTrue(any("moving the card" in line for line in logs.output))


class MaybeAuditQueueTests(unittest.TestCase):
    def test_reaudit_runs_and_waits_in_place_without_a_column_move(self):
        task = _task([audit.AUDITED_LABEL, audit.AUDIT_REQUEST_LABEL])
        with (
            mock.patch.object(
                audit.workspace,
                "ensure_task_workspace",
                return_value=(Path("/tmp/task-audit"), None),
            ),
            mock.patch.object(
                audit.jobs,
                "acquire_slot",
                return_value=Comment(id="ph1", body_text="working"),
            ) as acquire,
            mock.patch.object(audit.jobs, "finish_job"),
            mock.patch.object(audit, "audit_task") as audit_task,
            mock.patch.object(audit.kanban, "move_to") as move_to,
        ):
            audit.maybe_audit(task, "sess-1")

        # The ``audited`` label is not a gate, and queueing an audit never parks
        # the card in a column.
        audit_task.assert_called_once()
        self.assertNotIn("on_queued", acquire.call_args.kwargs)
        move_to.assert_not_called()


class NoSessionAuditGuardTests(unittest.TestCase):
    def test_no_session_audit_request_warns_without_starting_a_run(self):
        task = _task([runtime.TRIGGER_LABEL, audit.AUDIT_REQUEST_LABEL])
        board = SimpleNamespace(
            get_task=mock.Mock(return_value=task),
            get_comments=mock.Mock(return_value=[]),
            current_bucket=lambda t: runtime.BUCKET_NEEDS_ACTION,
            is_from_bot=lambda c: False,
            post_comment=mock.Mock(),
            remove_labels=mock.Mock(),
        )
        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode")),
            mock.patch.object(runner.audit, "maybe_audit") as maybe_audit,
            mock.patch.object(runner.jobs, "acquire_slot") as acquire_slot,
            mock.patch.object(runner.notifications, "notify") as notify,
        ):
            runner.handle("c1")

        # The on-demand audit must never fall through to a fresh agent run.
        board.post_comment.assert_called_once()
        warning = board.post_comment.call_args.args[1]
        self.assertIn("Nothing to audit yet", warning)
        self.assertIn("no agent session", warning)
        board.remove_labels.assert_called_once()
        self.assertIs(board.remove_labels.call_args.args[0], task)
        predicate = board.remove_labels.call_args.args[1]
        self.assertTrue(predicate(audit.AUDIT_REQUEST_LABEL))
        self.assertFalse(predicate(audit.AUDITED_LABEL))
        notify.assert_called_once()
        self.assertIn("Nothing to audit", notify.call_args.args[1])
        maybe_audit.assert_not_called()
        acquire_slot.assert_not_called()


class _RecoveryBoard:
    def __init__(
        self,
        task: Task,
        comments: list[Comment],
        bucket: str,
    ):
        self.task = task
        self.comments = comments
        self.bucket = bucket
        self.deleted: list[tuple[str, str]] = []
        self.edited: list[tuple[str, str, str]] = []
        self.added: list[tuple[str, str, str]] = []

    def list_triggered_tasks(self, label: str) -> list[Task]:
        return [self.task]

    def get_comments(self, task_id: str) -> list[Comment]:
        return self.comments

    def is_from_bot(self, comment: Comment) -> bool:
        return True

    def current_bucket(self, task: Task) -> str:
        return self.bucket

    def delete_comment(self, task_id: str, comment_id: str) -> None:
        self.deleted.append((task_id, comment_id))

    def edit_comment(self, task_id: str, comment_id: str, body: str) -> None:
        self.edited.append((task_id, comment_id, body))

    def add_label(self, task_id: str, title: str, color: str) -> None:
        self.added.append((task_id, title, color))


class AuditRecoveryTests(unittest.TestCase):
    def _recover(self, comments: list[Comment], labels: list[str], bucket: str, *, busy=False):
        task = _task(labels)
        board = _RecoveryBoard(task, comments, bucket)
        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(
                runtime,
                "AGENT",
                SimpleNamespace(name="claude", force_cleanup=mock.Mock()),
            ),
            mock.patch.object(lifecycle.kanban, "move_to") as move_to,
            mock.patch.object(lifecycle.notifications, "notify"),
            mock.patch.object(lifecycle.jobs, "enqueue") as enqueue,
            mock.patch.object(lifecycle.jobs, "is_busy", return_value=busy),
        ):
            lifecycle.recover_interrupted()
        return task, board, move_to, enqueue

    def test_queued_audit_moves_to_need_action_and_enqueues(self):
        task, board, move_to, enqueue = self._recover(
            [Comment(id="m1", body_text=runtime.PH_QUEUED_AUDIT)],
            [audit.AUDIT_REQUEST_LABEL],
            runtime.BUCKET_QUEUE,
        )

        move_to.assert_called_once_with(task, runtime.BUCKET_NEEDS_ACTION)
        self.assertEqual(board.deleted, [("c1", "m1")])
        enqueue.assert_called_once_with("c1")
        # The persistent trigger label is kept (not removed/reattached).
        self.assertEqual(board.added, [])

    def test_queued_audit_restores_a_missing_request_label(self):
        _task_obj, board, _move_to, enqueue = self._recover(
            [Comment(id="m1", body_text=runtime.PH_QUEUED_AUDIT)],
            [],
            runtime.BUCKET_QUEUE,
        )

        self.assertEqual(
            board.added,
            [("c1", audit.AUDIT_REQUEST_LABEL, audit.AUDIT_REQUEST_COLOR)],
        )
        enqueue.assert_called_once_with("c1")

    def test_interrupted_audit_is_reenqueued_in_place(self):
        task, board, move_to, enqueue = self._recover(
            [Comment(id="m1", body_text=runtime.PH_AUDIT)],
            [audit.AUDIT_REQUEST_LABEL],
            runtime.BUCKET_NEEDS_ACTION,
        )

        self.assertEqual(
            board.edited,
            [("c1", "m1", "⚠️ _Audit interrupted (bridge restarted)._")],
        )
        move_to.assert_not_called()
        enqueue.assert_called_once_with("c1")

    def test_recovery_does_not_double_enqueue_a_queued_card(self):
        _task_obj, _board, _move_to, enqueue = self._recover(
            [Comment(id="m1", body_text=runtime.PH_QUEUED_AUDIT)],
            [audit.AUDIT_REQUEST_LABEL],
            runtime.BUCKET_QUEUE,
            busy=True,
        )

        enqueue.assert_not_called()


if __name__ == "__main__":
    unittest.main()
