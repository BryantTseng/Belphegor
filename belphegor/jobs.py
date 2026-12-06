"""Run-slot acquisition, per-task queueing, and job cleanup (extracted from bridge.py)."""

from __future__ import annotations

import logging
import queue
import threading
import urllib.error
from collections.abc import Callable

from providers import Comment

from belphegor import runtime

log = logging.getLogger("bridge")


def acquire_slot(
    task_id: str,
    placeholder_text: str,
    kind: str,
    on_queued: Callable[[], None] | None = None,
) -> Comment:
    placeholder: Comment | None = None
    got = runtime.RUN_SLOTS.acquire(blocking=False)
    if not got:
        queued_text = runtime.PH_QUEUED_AUDIT if kind == "audit" else runtime.PH_QUEUED
        placeholder = runtime.BOARD.post_comment(task_id, queued_text)
        log.info("task %s: queued for a slot", task_id)
        if on_queued is not None and not runtime.SHUTDOWN.is_set():
            # Board visibility only: a failed move must never break queueing.
            # Skip the move while shutting down; the queued marker is retained
            # and recovery removes it without moving a card that never queued.
            try:
                on_queued()
            except Exception:  # noqa: BLE001 - board hiccups must not stop the wait
                log.warning("task %s: queued card move failed", task_id, exc_info=True)
        while not got and not runtime.SHUTDOWN.is_set():
            got = runtime.RUN_SLOTS.acquire(timeout=1)

    if got and runtime.SHUTDOWN.is_set():
        runtime.RUN_SLOTS.release()
        got = False

    if not got:
        if placeholder:
            # Keep the queued placeholder: it is the restart marker that lets
            # recovery restore the card's intent (audit vs run/plan).
            log.info("task %s: leaving queued marker for restart recovery", task_id)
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


# ---------- queueing ----------

_queues: dict[str, queue.Queue] = {}
_qlock = threading.Lock()

# Bound by bridge after `handle()` is defined; the worker dispatches through it.
_handler = None


def configure(handler) -> None:
    global _handler
    _handler = handler


def _worker(task_id: str, q: queue.Queue) -> None:
    while True:
        try:
            q.get(timeout=5)
        except queue.Empty:
            with _qlock:
                if q.empty():
                    del _queues[task_id]
                    return
            continue
        if runtime.SHUTDOWN.is_set():
            continue
        handler = _handler
        if handler is None:
            log.warning("task %s: no job handler configured; skipping", task_id)
            continue
        try:
            handler(task_id)
        except Exception:
            log.exception("task %s: handling failed", task_id)
        finally:
            # Close the ~5s idle-poll window: a drained queue means the worker
            # is about to exit, so drop the entry now instead of after another
            # timeout. A follow-up enqueue either reuses this queue (between
            # `handler()` returning and this check) or starts a fresh worker.
            with _qlock:
                if q.empty():
                    del _queues[task_id]
                    return


def enqueue(task_id: str) -> None:
    if runtime.SHUTDOWN.is_set():
        return
    with _qlock:
        q = _queues.get(task_id)
        if q is None:
            q = _queues[task_id] = queue.Queue()
            threading.Thread(target=_worker, args=(task_id, q), daemon=True).start()
        if q.empty():
            q.put(True)


def is_busy(task_id: str) -> bool:
    with _qlock:
        return task_id in _queues


def queued_ids() -> set[str]:
    """Return task ids waiting in a queue (i.e. not yet running a slot)."""
    active = runtime.active_jobs()
    with _qlock:
        return {task_id for task_id in _queues if task_id not in active}
