"""Startup recovery, reconciliation loop, and shutdown helpers (extracted from bridge.py)."""

from __future__ import annotations

import logging
import os
import signal
import time

from providers import Comment, Task

from kb_agent import audit, jobs, kanban, notifications, pr_links, runner, runtime, task_model, workspace
from kb_agent.task_model import is_placeholder

log = logging.getLogger("bridge")


def _session_of(task: Task) -> str | None:
    return task_model.session_of(task, agent_name=runtime.AGENT.name)


def _pending_user_comments(comments: list[Comment]) -> list[str]:
    return task_model.pending_user_comments(comments, is_from_bot=runtime.BOARD.is_from_bot)


def _wants_audit(task: Task) -> bool:
    return task_model.wants_audit(
        task,
        current_bucket=lambda: runtime.BOARD.current_bucket(task),
        audited_label=audit.AUDITED_LABEL,
        auditing_bucket=runtime.BUCKET_AUDITING,
    )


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


def recover_interrupted() -> None:
    runtime.AGENT.force_cleanup()
    for t in runtime.BOARD.list_triggered_tasks(runtime.TRIGGER_LABEL):
        interrupted_run = False
        for c in runtime.BOARD.get_comments(t.id):
            if not (runtime.BOARD.is_from_bot(c) and is_placeholder(c)):
                continue
            if "Queued" in c.body_text:
                runtime.BOARD.delete_comment(t.id, c.id)
            elif "Audit" in c.body_text:
                runtime.BOARD.edit_comment(t.id, c.id, "⚠️ _Audit interrupted (bridge restarted)._")
            else:
                runtime.BOARD.edit_comment(
                    t.id,
                    c.id,
                    "⚠️ _Interrupted: the bridge restarted during this run. Comment to continue._",
                )
                interrupted_run = True
        if interrupted_run and not t.done:
            kanban.move_to(t, runtime.BUCKET_NEEDS_ACTION)
            notifications.notify(
                t,
                f"⚠️ {runtime.AGENT.name} run was interrupted",
                "The bridge restarted mid-run. Comment on the task to continue.",
            )
            log.info("task %s: marked interrupted run", t.id)


def needs_work(task: Task) -> bool:
    if runner.is_parked_in_backlog(task):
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
        return True
    if _pending_user_comments(runtime.BOARD.get_comments(task.id)):
        return True
    return _wants_audit(task)


def sync_late_pr_links(tasks: list[Task], *, interval: int | None = None) -> dict:
    """Throttled pickup of late/manual PRs for active cards (never raises).

    ``interval`` overrides ``pr_links.PR_SYNC_INTERVAL`` /
    ``KB_PR_SYNC_INTERVAL`` when an integrator needs to tune cadence.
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
        recover_interrupted()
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
