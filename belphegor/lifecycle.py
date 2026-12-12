"""Startup recovery, reconciliation loop, and shutdown helpers (extracted from bridge.py)."""

from __future__ import annotations

import logging
import os
import signal
import time

from providers import Comment, Task

from belphegor import (
    audit,
    jobs,
    kanban,
    notifications,
    pr_links,
    run_events,
    runner,
    runtime,
    task_model,
    workspace,
)
from belphegor.task_model import is_placeholder

log = logging.getLogger("bridge")


def _session_of(task: Task) -> str | None:
    return task_model.session_of(task, agent_name=runtime.AGENT.name)


def _pending_user_comments(comments: list[Comment]) -> list[str]:
    return task_model.pending_user_comments(comments, is_from_bot=runtime.BOARD.is_from_bot)


def _wants_audit(task: Task) -> bool:
    return task_model.wants_audit(task)


def _needs_intake(task: Task) -> bool:
    return task_model.needs_intake(
        task,
        require_intake=runtime.REQUIRE_INTAKE,
        session_of=_session_of,
        workspace_mode_of=workspace.workspace_mode_of,
        resolve_workdir=workspace.resolve_workdir,
    )


def _has_intake_comment(comments: list[Comment]) -> Comment | None:
    return task_model.has_intake_comment(
        comments, is_from_bot=runtime.BOARD.is_from_bot, intake_head=runtime.INTAKE_HEAD
    )


def recover_interrupted(*, close_orphans: bool = False) -> None:
    # Closing orphaned journals is a startup-only action: it must only run when
    # a fresh bridge process starts (``reconcile_loop``). The default is off so a
    # direct call (tests, tooling) can never mutate live journals in a shared
    # state root.
    if close_orphans:
        # A fresh process owns no live runs, so every unfinished journal entry
        # was orphaned by the previous process (a crash/restart that never wrote
        # ``run.finished``). Close them before touching placeholders so the board
        # never keeps showing an abandoned run as "running" forever.
        try:
            closed = run_events.finish_orphan_runs(
                "interrupted", summary="Bridge restarted before this run finished."
            )
            log.info(
                "recovery: closed %d orphaned run journal entr%s",
                closed,
                "y" if closed == 1 else "ies",
            )
        except Exception:  # noqa: BLE001 - recovery continues even if the journal fails
            log.warning("recovery: closing orphaned run entries failed", exc_info=True)

    runtime.AGENT.force_cleanup()
    for t in runtime.BOARD.list_triggered_tasks(runtime.TRIGGER_LABEL):
        interrupted_run = False
        queued_markers: list[Comment] = []
        queued_audit = False
        audit_enqueued = False
        for c in runtime.BOARD.get_comments(t.id):
            if not (runtime.BOARD.is_from_bot(c) and is_placeholder(c)):
                continue
            body = c.body_text or ""
            if "Queued" in body:
                # Keep the marker's intent: an audit must run again on startup,
                # but no dedicated Auditing column exists anymore, so the card
                # stays where it is (or is returned to Need Action from Queue).
                queued_markers.append(c)
                if "audit" in body.lower():
                    queued_audit = True
                continue
            if "Audit" in body:
                runtime.BOARD.edit_comment(t.id, c.id, "⚠️ _Audit interrupted (bridge restarted)._")
            else:
                runtime.BOARD.edit_comment(
                    t.id,
                    c.id,
                    "⚠️ _Interrupted: the bridge restarted during this run. Comment to continue._",
                )
                interrupted_run = True

        def _delete_queued_markers() -> None:
            for marker in queued_markers:
                try:
                    runtime.BOARD.delete_comment(t.id, marker.id)
                except Exception:  # noqa: BLE001 - recovery continues for other cards
                    log.warning("task %s: deleting queued marker failed", t.id, exc_info=True)

        def _ensure_audit_request_label() -> None:
            if audit.AUDIT_REQUEST_LABEL in t.label_titles:
                return
            try:
                runtime.BOARD.add_label(
                    t.id, audit.AUDIT_REQUEST_LABEL, audit.AUDIT_REQUEST_COLOR
                )
            except Exception:  # noqa: BLE001 - recovery continues for other cards
                log.warning(
                    "task %s: restoring %s label failed",
                    t.id,
                    audit.AUDIT_REQUEST_LABEL,
                    exc_info=True,
                )

        def _enqueue_audit() -> None:
            nonlocal audit_enqueued
            if audit_enqueued or jobs.is_busy(t.id):
                return
            audit_enqueued = True
            jobs.enqueue(t.id)

        bucket = runtime.BOARD.current_bucket(t)
        if queued_markers and runtime.BUCKET_QUEUE and bucket == runtime.BUCKET_QUEUE:
            target = runtime.BUCKET_NEEDS_ACTION if queued_audit else "to-do"
            kind = "audit" if queued_audit else "run/plan"
            routed = False
            try:
                routed = bool(kanban.move_to(t, target))
            except Exception:  # noqa: BLE001 - recovery continues for other cards
                log.warning(
                    "task %s: returning queued card to %s failed", t.id, target, exc_info=True
                )
            if routed:
                log.info("task %s: queued %s returned to %s after restart", t.id, kind, target)
                _delete_queued_markers()
            else:
                # Keep the markers so the next restart can retry the route.
                log.warning(
                    "task %s: could not route queued %s to %s; retaining marker",
                    t.id,
                    kind,
                    target,
                )
                notifications.notify(
                    t,
                    "⚠️ Queued card could not be routed",
                    f"This card was queued when the bridge restarted and could not be moved to "
                    f"{target}; it will be retried on the next restart.",
                )
        elif queued_markers:
            # Shutdown landed before the Queue move; the card never left its
            # column, so just drop the markers and leave it in place.
            _delete_queued_markers()
        elif runtime.BUCKET_QUEUE and bucket == runtime.BUCKET_QUEUE:
            # Queue is transient: without a marker the run type is unknown, so
            # ask the user to re-drag instead of silently dropping the intent.
            try:
                kanban.move_to(t, runtime.BUCKET_NEEDS_ACTION)
            except Exception:  # noqa: BLE001 - recovery continues for other cards
                log.warning(
                    "task %s: moving unmarked queued card to Need Action failed",
                    t.id,
                    exc_info=True,
                )
            notifications.notify(
                t,
                "⚠️ Queued card needs attention",
                "This card was queued when the bridge restarted and its run type is unknown; "
                "re-drag it to the column you want.",
            )
            log.info("task %s: unmarked queued card returned to Need Action", t.id)

        if interrupted_run and not t.done:
            kanban.move_to(t, runtime.BUCKET_NEEDS_ACTION)
            notifications.notify(
                t,
                f"⚠️ {runtime.AGENT.name} run was interrupted",
                "The bridge restarted mid-run. Comment on the task to continue.",
            )
            log.info("task %s: marked interrupted run", t.id)

        # A queued or interrupted audit keeps (or regains) the audit-request
        # label, so make sure the auditor runs again on this startup.
        if not t.done and (queued_audit or audit.AUDIT_REQUEST_LABEL in t.label_titles):
            _ensure_audit_request_label()
            _enqueue_audit()


def _blocked(task: Task) -> bool:
    """True when the card still waits on an unfinished blocker (fail-open)."""
    try:
        return bool(runtime.BOARD.unfinished_blockers(task.id))
    except Exception:  # noqa: BLE001 - a board hiccup must not stop the loop
        log.warning("task %s: dependency check failed", task.id, exc_info=True)
        return False


def needs_work(task: Task) -> bool:
    if runner.is_parked_in_backlog(task):
        return False
    if _blocked(task):
        # Dependencies gate background pickup only; an explicit user comment
        # or a requested audit must still run.
        comments = runtime.BOARD.get_comments(task.id)
        if not _pending_user_comments(comments) and not _wants_audit(task):
            return False
    session_id = _session_of(task)
    if session_id is None:
        if task.done:
            return False
        if _needs_intake(task):
            comments = runtime.BOARD.get_comments(task.id)
            if _has_intake_comment(comments) is None:
                return True
            return bool(_pending_user_comments(comments))
        # A sessionless card parked in Need Action was stopped by the user (or
        # failed before it ever got a session id). The reconcile loop must not
        # auto-restart it — that would undo the Stop within one interval. Only
        # this background pickup is skipped: explicit starts (a drag into an
        # action column, labels/webhooks, approvals) still go through.
        if runtime.BUCKET_NEEDS_ACTION:
            try:
                bucket = runtime.BOARD.current_bucket(task)
            except Exception:  # noqa: BLE001 - a board hiccup must not spawn a run
                log.warning("task %s: reading the bucket failed", task.id, exc_info=True)
                return False
            if bucket == runtime.BUCKET_NEEDS_ACTION:
                return False
        return True
    if _pending_user_comments(runtime.BOARD.get_comments(task.id)):
        return True
    return _wants_audit(task)


def sync_late_pr_links(tasks: list[Task], *, interval: int | None = None) -> dict:
    """Throttled pickup of late/manual PRs for active cards (never raises).

    ``interval`` overrides ``pr_links.PR_SYNC_INTERVAL`` /
    ``BELPHEGOR_PR_SYNC_INTERVAL`` when an integrator needs to tune cadence.
    """
    try:
        return pr_links.sync_stale_pr_links(
            tasks,
            interval=interval,
            bucket_of=runtime.BOARD.current_bucket,
        )
    except Exception:
        log.warning("late PR link sync failed", exc_info=True)
        return {}


def reconcile_loop() -> None:
    try:
        recover_interrupted(close_orphans=True)
    except Exception:
        log.exception("recovery failed")

    while not runtime.SHUTDOWN.is_set():
        try:
            runtime.BOARD.ensure_setup()
            tasks = runtime.BOARD.list_triggered_tasks(runtime.TRIGGER_LABEL)
            for t in tasks:
                if not jobs.is_busy(t.id) and needs_work(t):
                    log.info("task %s: picked up by reconcile", t.id)
                    jobs.enqueue(t.id)
            sync_late_pr_links(tasks)
        except Exception:
            log.exception("reconcile failed")
        runtime.SHUTDOWN.wait(runtime.BOARD.reconcile_interval)


def describe_jobs(running: dict[str, str]) -> str:
    return ", ".join(f"task {t} ({kind})" for t, kind in running.items()) or "none"


def force_stop() -> None:
    active = runtime.active_jobs()
    log.warning("stopping now: interrupting %s", describe_jobs(active))
    for p in list(runtime._procs):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    runtime.AGENT.force_cleanup()
    deadline = time.time() + 30
    while runtime.active_jobs() and time.time() < deadline:
        time.sleep(0.5)
