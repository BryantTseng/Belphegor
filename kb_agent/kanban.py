"""Provider-agnostic board service for the React ``/kanban`` frontend.

The HTTP layer should only call this module (never provider internals). All
reads are cached briefly so a board poll does not hammer the board API, and all
user mutations invalidate the cache and optionally enqueue a run.
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time
from typing import Any, Iterable

from providers import Label, Task

from kb_agent import jobs, runtime, workspace

log = logging.getLogger("bridge.kanban")

CACHE_TTL_SECONDS = 15.0
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

_boards_cache: tuple[float, dict[str, Any]] | None = None
_board_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_cache_lock = threading.Lock()


def _provider():
    board = runtime.BOARD
    if board is None:
        raise ValueError("board provider is not configured")
    return board


def _require(method: str):
    board = _provider()
    fn = getattr(board, method, None)
    if not callable(fn):
        raise ValueError(f"board provider does not support {method}")
    return fn


def _cache_get(cache: tuple[float, dict[str, Any]] | None) -> dict[str, Any] | None:
    if cache is None:
        return None
    cached_at, value = cache
    if time.monotonic() - cached_at >= CACHE_TTL_SECONDS:
        return None
    return copy.deepcopy(value)


def invalidate(board_id: str | None = None) -> None:
    """Drop cached board listing/snapshot data (all boards when no id is given)."""
    global _boards_cache
    with _cache_lock:
        _boards_cache = None
        if board_id is None:
            _board_cache.clear()
        else:
            _board_cache.pop(str(board_id), None)


def boards() -> dict[str, Any]:
    """Return ``{"boards": [...]}`` using the provider's board listing."""
    global _boards_cache

    with _cache_lock:
        cached = _cache_get(_boards_cache)
    if cached is not None:
        return cached

    result = {"boards": _require("list_boards")() or []}
    with _cache_lock:
        _boards_cache = (time.monotonic(), result)
    return copy.deepcopy(result)


def _apply_active(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Stamp live run state (``"run"``/``"audit"``) on each card.

    Applied after cache reads so a cached snapshot never carries a stale flag.
    """
    cards = snapshot.get("cards") if isinstance(snapshot, dict) else None
    if isinstance(cards, list):
        active = runtime.active_jobs()
        for card in cards:
            if isinstance(card, dict):
                card["active"] = active.get(str(card.get("id") or "")) or None
    return snapshot


def board(board_id: str) -> dict[str, Any]:
    """Return a board snapshot (columns + cards), cached for a few seconds."""
    bid = str(board_id or "").strip()
    if not bid:
        raise ValueError("board_id is required")

    with _cache_lock:
        cached = _cache_get(_board_cache.get(bid))
    if cached is not None:
        return _apply_active(cached)

    snapshot = _require("board_snapshot")(bid)
    with _cache_lock:
        _board_cache[bid] = (time.monotonic(), snapshot)
    return _apply_active(copy.deepcopy(snapshot))


def _task_from_card(card: dict[str, Any], card_id: str) -> Task:
    labels = []
    for raw in card.get("labels") or []:
        if isinstance(raw, dict):
            labels.append(
                Label(
                    id=str(raw.get("id") or ""),
                    title=str(raw.get("title") or ""),
                    color=str(raw.get("color") or ""),
                )
            )
    return Task(
        id=card_id,
        title=str(card.get("title") or ""),
        description_text=str(card.get("description") or ""),
        labels=labels,
    )


def _workspace_for(card: dict[str, Any], card_id: str) -> dict[str, Any] | None:
    """Best-effort workspace metadata for a card (never raises)."""
    if not _ID_RE.fullmatch(card_id):
        return None
    try:
        dirs = {
            p
            for pattern in (f"*-task-{card_id}-*", f"task-{card_id}-*")
            for p in runtime.TASKS_ROOT.glob(pattern)
            if p.is_dir()
        }
    except OSError:
        return None

    path = sorted(dirs)[0] if dirs else None
    mode: str | None = None
    try:
        mode = workspace.workspace_mode_of(_task_from_card(card, card_id))
    except Exception:
        log.info("card %s: could not derive workspace mode", card_id, exc_info=True)

    if mode is None and path is not None:
        mode = "scratch" if path.name.startswith("task-") else "worktree"
    if mode is None and path is None:
        return None

    branch: str | None = None
    head: str | None = None
    dirty = False
    if path is not None and (path / ".git").exists():
        try:
            branch = workspace.git(path, "rev-parse", "--abbrev-ref", "HEAD") or None
            head = workspace.git(path, "rev-parse", "--short", "HEAD") or None
            dirty = bool(workspace.git(path, "status", "--porcelain"))
        except Exception:
            log.info("card %s: git workspace inspection failed", card_id, exc_info=True)

    return {
        "mode": mode,
        "path": str(path) if path is not None else None,
        "branch": branch,
        "head": head,
        "dirty": dirty,
    }


def _runs_for(card_id: str, session_id: str | None) -> list[dict[str, Any]]:
    active = runtime.active_jobs()
    kind = active.get(card_id)
    runs: list[dict[str, Any]] = []
    if kind:
        runs.append({"id": card_id, "kind": kind, "status": "active", "active": True})
    elif jobs.is_busy(card_id):
        runs.append({"id": card_id, "kind": "queued", "status": "queued", "active": True})
    if session_id:
        runs.append(
            {
                "session_id": session_id,
                "kind": "session",
                "status": "attached",
                "active": False,
            }
        )
    return runs


def card(card_id: str) -> dict[str, Any]:
    """Return a card with rendered detail, runs, and workspace metadata."""
    cid = str(card_id or "").strip()
    if not cid:
        raise ValueError("card_id is required")

    detail = _require("card_detail")(cid)
    if not isinstance(detail, dict) or not isinstance(detail.get("card"), dict):
        raise ValueError("board provider returned an invalid card detail")
    card_out = copy.deepcopy(detail["card"])
    session_id = detail.get("session_id") or card_out.get("session_id")
    card_out["active"] = runtime.active_jobs().get(cid) or None
    return {
        "card": card_out,
        "runs": _runs_for(cid, session_id),
        "workspace": _workspace_for(card_out, cid),
    }


def _enqueue_once(card_id: str) -> None:
    """Enqueue a run unless one is already active or queued (avoids double runs)."""
    if card_id in runtime.active_jobs() or jobs.is_busy(card_id):
        return
    jobs.enqueue(card_id)


def _normalize_labels(labels: Iterable[Any] | None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw in labels or []:
        if isinstance(raw, dict):
            title = str(raw.get("title") or raw.get("name") or "").strip()
            color = str(raw.get("color") or "4f7cff")
        elif isinstance(raw, (tuple, list)) and raw:
            title = str(raw[0] or "").strip()
            color = str(raw[1] if len(raw) > 1 else "4f7cff")
        else:
            title = str(raw or "").strip()
            color = "4f7cff"
        if title:
            out.append((title, color))
    return out


def create_card(
    board_id: str,
    list_id: str,
    title: str,
    description: str = "",
    labels: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """Create a card, attach optional labels, and enqueue if it carries the trigger label."""
    created = _require("create_card")(board_id, list_id, title, description)
    card_id = str((created or {}).get("id") or "")
    for label_title, color in _normalize_labels(labels):
        try:
            _require("add_label")(card_id, label_title, color)
        except Exception:
            log.warning("card %s: adding label %r failed", card_id, label_title, exc_info=True)

    invalidate(str(board_id))
    if card_id and any(
        str(lbl.get("title") or "") == runtime.TRIGGER_LABEL
        for lbl in (created or {}).get("labels") or []
        if isinstance(lbl, dict)
    ):
        _enqueue_once(card_id)
    return created


_ENQUEUE_LISTS = {
    runtime.BUCKET_DOING,
    runtime.BUCKET_AUDITING,
    runtime.BUCKET_NEEDS_ACTION,
}


def move_card(task_id: str, list_id: str, position: float | None = None) -> bool:
    """Move a card and enqueue a run when it lands in an action column."""
    ok = bool(_require("move_card")(task_id, list_id, position))
    invalidate()
    if not ok:
        return False

    list_name = ""
    try:
        detail = _require("card_detail")(str(task_id))
        list_name = str(((detail or {}).get("card") or {}).get("list_name") or "").strip().lower()
    except Exception:
        log.info("card %s: could not read list name after move", task_id, exc_info=True)
    if list_name in _ENQUEUE_LISTS:
        _enqueue_once(str(task_id))
    return True


def comment(card_id: str, text: str) -> None:
    """Post a user comment (always enqueues a run to answer it)."""
    cid = str(card_id or "").strip()
    body = str(text or "").strip()
    if not cid or not body:
        raise ValueError("card_id and text are required")
    _require("post_user_comment")(cid, body)
    invalidate()
    _enqueue_once(cid)


__all__ = [
    "CACHE_TTL_SECONDS",
    "board",
    "boards",
    "card",
    "comment",
    "create_card",
    "invalidate",
    "move_card",
]
