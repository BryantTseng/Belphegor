"""Run-slot acquisition and job cleanup (extracted from bridge.py).

Queueing itself (``_queues``/``_worker``/``enqueue``/``is_busy``) stays in
``bridge`` for now.
"""

from __future__ import annotations

import logging
import urllib.error

from providers import Comment

from kb_agent import runtime

log = logging.getLogger("bridge")


def acquire_slot(task_id: str, placeholder_text: str, kind: str) -> Comment:
    placeholder: Comment | None = None
    got = runtime.RUN_SLOTS.acquire(blocking=False)
    if not got:
        placeholder = runtime.BOARD.post_comment(task_id, runtime.PH_QUEUED)
        log.info("task %s: queued for a slot", task_id)
        while not got and not runtime.SHUTDOWN.is_set():
            got = runtime.RUN_SLOTS.acquire(timeout=1)

    if got and runtime.SHUTDOWN.is_set():
        runtime.RUN_SLOTS.release()
        got = False

    if not got:
        if placeholder:
            runtime.BOARD.delete_comment(task_id, placeholder.id)
        raise runtime.ShuttingDown

    with runtime._active_lock:
        runtime._active[task_id] = kind

    try:
        if placeholder is None:
            placeholder = runtime.BOARD.post_comment(task_id, placeholder_text)
        else:
            try:
                runtime.BOARD.edit_comment(task_id, placeholder.id, placeholder_text)
            except urllib.error.HTTPError:
                log.warning("task %s: couldn't update queued placeholder", task_id)
    except Exception:
        runtime.RUN_SLOTS.release()
        with runtime._active_lock:
            runtime._active.pop(task_id, None)
        raise
    return placeholder


def finish_job(task_id: str) -> None:
    with runtime._active_lock:
        runtime._active.pop(task_id, None)
