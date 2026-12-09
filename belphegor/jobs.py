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
# Task ids whose worker is currently executing a claimed run item. Distinct from
# `_queues`: an entry stays registered for a ~5 s idle poll after the queue empties.
_claimed: set[str] = set()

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
        with _qlock:
            _claimed.add(task_id)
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
                _claimed.discard(task_id)
                if q.empty():
                    del _queues[task_id]
                    return


def _ensure_queue_locked(task_id: str) -> queue.Queue:
    """Return the card's queue, starting its worker; caller must hold ``_qlock``."""
    q = _queues.get(task_id)
    if q is None:
        q = _queues[task_id] = queue.Queue()
        threading.Thread(target=_worker, args=(task_id, q), daemon=True).start()
    return q


def enqueue(task_id: str) -> None:
    if runtime.SHUTDOWN.is_set():
        return
    with _qlock:
        q = _ensure_queue_locked(task_id)
        if q.empty():
            q.put(True)


def enqueue_now(task_id: str) -> None:
    """Force one queued run even while the card's worker is already mid-turn.

    ``kanban._enqueue_once`` gates follow-up runs (one run per card at a time),
    which is right for labels, drags and webhooks. A user steer/restart is the
    opposite: it explicitly wants a *fresh* turn after the interrupted one, so
    this bypasses both that gate and the "queue already has an item" check in
    :func:`enqueue`. The worker picks the item up as soon as the current
    ``handler()`` returns.
    """
    if runtime.SHUTDOWN.is_set():
        return
    with _qlock:
        q = _ensure_queue_locked(task_id)
        q.put(True)


def enqueue_once_now(task_id: str) -> None:
    """Force exactly one follow-up run, dropping any pending unclaimed run.

    Used by an Interrupt & send: the new turn already carries the user's latest
    message, so a run that was queued before the click is subsumed by it and
    leaving it behind would only start a redundant second turn. Draining and
    enqueueing under one lock keeps rapid repeat interrupts from stacking N
    forced runs. Only items the worker has not claimed yet are discarded.
    """
    if runtime.SHUTDOWN.is_set():
        return
    with _qlock:
        q = _ensure_queue_locked(task_id)
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break
        q.put(True)


def cancel_queued(task_id: str) -> bool:
    """Drain ``task_id``'s pending queue items; True when anything was removed.

    Safe while a worker is running: only items the worker has not claimed yet
    are discarded, and the queue entry stays registered so a concurrent
    :func:`enqueue_now` and the worker's idle-exit bookkeeping stay consistent.
    A run already holding a slot is stopped through ``runtime.cancel_card``
    instead, not here.
    """
    removed = False
    with _qlock:
        q = _queues.get(task_id)
        if q is not None:
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break
                removed = True
    return removed


def is_busy(task_id: str) -> bool:
    with _qlock:
        return task_id in _queues


def has_pending(task_id: str) -> bool:
    """True when the card's queue actually holds a run item.

    ``is_busy`` also reports a worker that is merely idle-polling an already
    drained queue (up to 5 s after a turn ends), which is not work.
    """
    with _qlock:
        q = _queues.get(task_id)
        return q is not None and not q.empty()


def has_claimed(task_id: str) -> bool:
    """True when the card's worker is currently executing a claimed run item."""
    with _qlock:
        return task_id in _claimed


def queued_ids() -> set[str]:
    """Return task ids waiting in a queue (i.e. not yet running a slot)."""
    active = runtime.active_jobs()
    with _qlock:
        return {task_id for task_id in _queues if task_id not in active}
