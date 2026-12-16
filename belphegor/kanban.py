"""Provider-agnostic board service for the React ``/kanban`` frontend.

The HTTP layer should only call this module (never provider internals). All
reads are cached for a short window (``CACHE_TTL_SECONDS``, currently 3s) so a
board poll does not hammer the board API, and all user mutations invalidate the
cache and optionally enqueue a run.
"""

from __future__ import annotations

import copy
import logging
import mimetypes
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Iterable

from providers import Label, Task

from belphegor import jobs, liveness, run_events, runtime, verification, workspace

log = logging.getLogger("bridge.kanban")

CACHE_TTL_SECONDS = 3.0
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_DIRTY_FILES_LIMIT = 8
# Bridge-managed dirs are git-excluded before each run; filter them anyway so a
# missing/stale exclude can never surface them as uncommitted user changes.
_DIRTY_IGNORED_PREFIXES = (".agents/", ".kanban-attachments/")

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


# Cached columns an active job may still be leaving; only these are overridden.
_PRE_ACTIVE_COLUMNS = {
    "run": {
        runtime.BUCKET_BACKLOG,
        "to-do",
        "todo",
        runtime.BUCKET_QUEUE,
        runtime.BUCKET_PLANNING,
        runtime.BUCKET_NEEDS_ACTION,
        runtime.BUCKET_DOING,
    },
    "plan": {
        runtime.BUCKET_BACKLOG,
        "to-do",
        "todo",
        runtime.BUCKET_QUEUE,
        runtime.BUCKET_PLANNING,
        runtime.BUCKET_NEEDS_ACTION,
        runtime.BUCKET_DOING,
    },
}

# Live-job kind -> column the card should appear in while it runs.
# Audits are deliberately absent: an audit is read-only and leaves the card in
# whatever column it was requested from (its ``active="audit"`` flag still
# drives the header spinner).
_ACTIVE_TARGETS = {
    "run": runtime.BUCKET_DOING,
    "plan": runtime.BUCKET_PLANNING,
}


def _column_named(columns: Any, name: str) -> dict[str, Any] | None:
    """Return the snapshot column whose name matches ``name`` (case-insensitive)."""
    if not isinstance(columns, list):
        return None
    wanted = name.strip().lower()
    for column in columns:
        if isinstance(column, dict) and str(column.get("name") or "").strip().lower() == wanted:
            return column
    return None


def _apply_active(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Stamp live run state (``"run"``/``"plan"``/``"audit"``/``"queued"``) on each card.

    Applied after cache reads so a cached snapshot never carries a stale flag.
    For a live job the column is also made authoritative: a card cached in a
    pre-active column is returned in the job's target column
    (Doing/Planning), so a slow runner move cannot leave it looking parked in
    To-Do. Audits have no target column: they run read-only in place and only
    carry the ``active`` flag. Queued cards (waiting for a slot) keep whatever
    column they are currently in; only their ``active`` flag is set.
    """
    cards = snapshot.get("cards") if isinstance(snapshot, dict) else None
    if isinstance(cards, list):
        active = liveness.active_kinds()
        queued = jobs.queued_ids()
        columns = snapshot.get("columns") if isinstance(snapshot, dict) else None
        for card in cards:
            if not isinstance(card, dict):
                continue
            cid = str(card.get("id") or "")
            kind = active.get(cid) or ("queued" if cid in queued else None)
            card["active"] = kind
            target_bucket = _ACTIVE_TARGETS.get(kind)
            if target_bucket is None:
                continue
            cached_column = str(card.get("list_name") or "").strip().lower()
            if cached_column not in _PRE_ACTIVE_COLUMNS[kind]:
                continue
            target = _column_named(columns, target_bucket)
            if target is not None:
                card["list_id"] = target.get("id")
                card["list_name"] = target.get("name")
    return snapshot


def board(board_id: str) -> dict[str, Any]:
    """Return a board snapshot (columns + cards), cached for ``CACHE_TTL_SECONDS``."""
    bid = str(board_id or "").strip()
    if not bid:
        raise ValueError("board_id is required")

    with _cache_lock:
        cached = _cache_get(_board_cache.get(bid))
    if cached is not None:
        cached["trigger_label"] = runtime.TRIGGER_LABEL
        return _apply_active(cached)

    snapshot = _require("board_snapshot")(bid)
    snapshot["trigger_label"] = runtime.TRIGGER_LABEL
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


def _workspace_git_repos(path: Path) -> list[tuple[Path, str]]:
    """Return ``(repo, path_prefix)`` pairs for a task workspace.

    A single repo is ``[(path, "")]``; a multi-repo umbrella (no ``.git`` at
    the root, child dirs with ``.git``) yields one pair per child, sorted by
    name, with ``"<subrepo>/"`` as the prefix for display paths.
    """
    try:
        if (path / ".git").exists():
            return [(path, "")]
        children = sorted(
            (
                child
                for child in path.iterdir()
                if child.is_dir()
                and not child.name.startswith(".")
                and (child / ".git").exists()
            ),
            key=lambda child: child.name,
        )
    except OSError:
        return []
    return [(child, f"{child.name}/") for child in children]


def _select_workspace_dir(
    dirs: Iterable[Path],
    mode: str | None,
    card_id: str,
    workdir_name: str | None = None,
) -> Path | None:
    """Pick the directory a run would actually use (deterministically).

    Directories that look like a git workspace win, then the name matching the
    card's resolved workdir (``<workdir>-task-<id>-...``), then the name shape
    that matches the card's mode (``task-<id>-...`` for ``scratch``,
    ``<repo>-task-<id>-...`` for ``worktree``), then plain name order. This
    stops a stale scratch/other-repo dir from shadowing the real worktree and
    vice versa.
    """
    candidates = list(dirs)
    if not candidates:
        return None
    scratch_prefix = f"task-{card_id}-"
    workdir_prefix = f"{workdir_name}-task-{card_id}-" if workdir_name else None

    def sort_key(path: Path) -> tuple[int, int, int, str]:
        has_git = 0 if _workspace_git_repos(path) else 1
        if workdir_prefix:
            workdir_mismatch = 0 if path.name.startswith(workdir_prefix) else 1
        else:
            workdir_mismatch = 0
        is_scratch_name = path.name.startswith(scratch_prefix)
        if mode == "scratch":
            mode_mismatch = 0 if is_scratch_name else 1
        elif mode == "worktree":
            mode_mismatch = 0 if not is_scratch_name else 1
        else:
            mode_mismatch = 0
        return (has_git, workdir_mismatch, mode_mismatch, path.name)

    return min(candidates, key=sort_key)


def _empty_dirty_summary() -> dict[str, int]:
    return {"modified": 0, "added": 0, "deleted": 0, "untracked": 0}


def _classify_status(code: str) -> str:
    """Map a porcelain ``XY`` status to one dirty-summary bucket."""
    if "??" in code:
        return "untracked"
    if "A" in code:
        return "added"
    if "D" in code:
        return "deleted"
    # M/R/C/T/U (and any unexpected code) are reported as modifications.
    return "modified"


def _dirty_for_repo(
    path: Path, prefix: str = ""
) -> tuple[dict[str, int], list[str]] | None:
    """Parse ``git status --porcelain -z`` for one repo into counts + sample paths.

    The NUL-delimited form keeps filenames with spaces, quotes and UTF-8
    intact (no quoting/escaping to undo). The output is decoded leniently
    (``errors="replace"``) because git prints raw bytes for filenames that are
    not valid UTF-8; such a path still counts and is shown with a replacement
    character. Rename/copy records carry the new path first and the original as
    the next record; they count once and show the new path. Reads git directly
    (not ``workspace.git``) because stripping the output would eat the leading
    status-column space of an unstaged modification.

    Returns ``None`` when the tree could not be inspected (spawn failure or a
    non-zero exit), so callers can report "unknown" instead of "clean".
    """
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain", "-z"],
            cwd=path,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except Exception:
        return None
    if res.returncode != 0:
        return None
    raw = res.stdout

    summary = _empty_dirty_summary()
    files: list[str] = []

    records = raw.split("\0")
    index = 0
    while index < len(records):
        entry = records[index]
        index += 1
        if not entry.strip():
            continue
        code = entry[:2]
        target = entry[3:] if len(entry) > 3 else ""
        if "R" in code or "C" in code:
            # The original path follows as its own NUL-delimited record.
            index += 1
        if not target:
            continue
        if any(
            target == ignored.rstrip("/") or target.startswith(ignored)
            for ignored in _DIRTY_IGNORED_PREFIXES
        ):
            continue
        summary[_classify_status(code)] += 1
        if len(files) < _DIRTY_FILES_LIMIT:
            files.append(f"{prefix}{target}")
    return summary, files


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

    task = _task_from_card(card, card_id)
    mode: str | None = None
    try:
        mode = workspace.workspace_mode_of(task)
    except Exception:
        log.info("card %s: could not derive workspace mode", card_id, exc_info=True)

    workdir_name: str | None = None
    try:
        workdir_name, _repo_list = workspace.resolve_workdir(task)
    except Exception:
        log.info("card %s: could not resolve workdir", card_id, exc_info=True)

    path = _select_workspace_dir(dirs, mode, card_id, workdir_name)
    if mode is None and path is not None:
        mode = "scratch" if path.name.startswith(f"task-{card_id}-") else "worktree"
    if mode is None and path is None:
        return None

    branch: str | None = None
    head: str | None = None
    # Unknown unless at least one git repo could be inspected (e.g. no dir yet
    # or an uninitialised scratch dir); then it is exactly ``dirty_count > 0``.
    dirty: bool | None = None
    dirty_count = 0
    dirty_files: list[str] = []
    dirty_summary = _empty_dirty_summary()
    repos = _workspace_git_repos(path) if path is not None else []
    if repos:
        try:
            branch = workspace.git(repos[0][0], "rev-parse", "--abbrev-ref", "HEAD") or None
            head = workspace.git(repos[0][0], "rev-parse", "--short", "HEAD") or None
        except Exception:
            log.info("card %s: git workspace inspection failed", card_id, exc_info=True)
        unknown = False
        for repo, prefix in repos:
            result = _dirty_for_repo(repo, prefix)
            if result is None:
                unknown = True
                continue
            summary, files = result
            for key, value in summary.items():
                dirty_summary[key] += value
            for rel in files:
                if len(dirty_files) >= _DIRTY_FILES_LIMIT:
                    break
                dirty_files.append(rel)
        dirty_count = sum(dirty_summary.values())
        # Any repo we could not inspect makes the card's state unknown even if
        # sibling repos looked clean; counts still reflect what did succeed.
        dirty = None if unknown else dirty_count > 0

    return {
        "mode": mode,
        "path": str(path) if path is not None else None,
        "branch": branch,
        "head": head,
        "dirty": dirty,
        "dirty_count": dirty_count,
        "dirty_files": dirty_files,
        "dirty_summary": dirty_summary,
    }


def _runs_for(card_id: str, session_id: str | None) -> list[dict[str, Any]]:
    kind = liveness.active_kind(card_id)
    runs: list[dict[str, Any]] = []
    if kind:
        runs.append({"id": card_id, "kind": kind, "status": "active", "active": True})
    elif card_id in jobs.queued_ids():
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


def _last_run_status(card_id: str) -> str | None:
    """Return the newest journaled run status, or ``None`` when unknown.

    The run journal is a diagnostic side channel: a read failure must never
    break the card detail payload, so it degrades to ``None`` with a warning.
    """
    try:
        runs = run_events.list_runs(card_id)
        if not runs:
            return None
        status = runs[0].get("status") if isinstance(runs[0], dict) else None
        return str(status) if status else None
    except Exception:  # noqa: BLE001 - journal must never fail card detail
        log.warning("card %s: run journal status lookup failed", card_id, exc_info=True)
        return None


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
    card_out["active"] = liveness.active_kind(cid) or (
        "queued" if cid in jobs.queued_ids() else None
    )
    card_out["last_run_status"] = _last_run_status(cid)
    return {
        "card": card_out,
        "runs": _runs_for(cid, session_id),
        "workspace": _workspace_for(card_out, cid),
    }


def _unfinished_blockers(card_id: str) -> bool:
    """True when the card still waits on an unfinished blocker (fail-open)."""
    try:
        return bool(runtime.BOARD.unfinished_blockers(card_id))
    except Exception:  # noqa: BLE001 - a board hiccup must not block an explicit start
        log.warning("card %s: dependency check failed", card_id, exc_info=True)
        return False


def _enqueue_once(card_id: str, pierce: bool = False) -> None:
    """Enqueue a run unless one is active/queued or a dependency still blocks it.

    ``pierce`` is for explicit user turns (a comment) that must run even on a
    blocked card; drags, label attaches and creates keep the dependency gate.
    """
    if card_id in runtime.active_jobs() or jobs.is_busy(card_id):
        return
    if not pierce and _unfinished_blockers(card_id):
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
    normalized = _normalize_labels(labels)
    for label_title, color in normalized:
        try:
            _require("add_label")(card_id, label_title, color)
        except Exception:
            log.warning("card %s: adding label %r failed", card_id, label_title, exc_info=True)

    invalidate(str(board_id))
    present_on_card = any(
        str(lbl.get("title") or "") == runtime.TRIGGER_LABEL
        for lbl in (created or {}).get("labels") or []
        if isinstance(lbl, dict)
    )
    # Some provider create responses omit labels (always ``[]``), so also trust
    # the normalized request titles rather than relying on the response alone.
    requested_trigger = any(title == runtime.TRIGGER_LABEL for title, _ in normalized)
    if card_id and (requested_trigger or present_on_card):
        _enqueue_once(card_id)
    # Providers return a card snapshot taken *before* labels were attached, and
    # some omit labels entirely. Re-read so the UI sees them immediately.
    if card_id:
        try:
            refreshed = card(card_id)
            if isinstance(refreshed, dict) and isinstance(refreshed.get("card"), dict):
                return refreshed["card"]
        except Exception:
            log.warning("card %s: could not re-read after creation", card_id, exc_info=True)
    return created


def edit_card(
    card_id: str,
    *,
    title: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Edit a card's title/description without enqueuing a run."""
    cid = str(card_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise ValueError("invalid card_id")
    if title is None and description is None:
        raise ValueError("title or description is required")
    if title is not None:
        if not isinstance(title, str):
            raise TypeError("card title must be a string")
        title = title.strip()
        if not title:
            raise ValueError("card title cannot be empty")
    if description is not None:
        if not isinstance(description, str):
            raise TypeError("card description must be a string")
        if len(description) > 20000:
            raise ValueError("description is too long")
    _require("edit_card")(cid, title=title, description=description)
    invalidate()
    return card(cid)


class CardBusy(ValueError):
    """Raised when a card still has a live/claimed turn or audit to stop first."""


def _purge_card_artifacts(cid: str) -> None:
    """Best-effort removal of every bridge-side artifact stored for a card.

    Each step is isolated: the board row is already gone, so a leftover file
    (locked, vanished, permission denied) is logged and never turns a completed
    delete into a failure.
    """
    reports_dir = Path(runtime.REPORTS_DIR)
    try:
        for pattern in (f"{cid}_*.json", f"{cid}.prs.json"):
            for path in reports_dir.glob(pattern):
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
    except OSError:
        log.warning("card %s: report cleanup failed", cid, exc_info=True)

    try:
        verification.clear(Path(runtime.VERIFICATION_DIR), cid)
    except Exception:  # noqa: BLE001 - purge must never fail the delete
        log.warning("card %s: verification receipt cleanup failed", cid, exc_info=True)

    try:
        # ``prompts`` is a root module; imported lazily so kanban stays cheap
        # to import for a board read.
        import prompts

        prompts.set_card_extra(cid, "")
    except Exception:  # noqa: BLE001
        log.warning("card %s: prompt extra cleanup failed", cid, exc_info=True)

    try:
        run_events.delete_card_journal(cid)
    except Exception:  # noqa: BLE001
        log.warning("card %s: run journal cleanup failed", cid, exc_info=True)

    try:
        from belphegor import session_rotation

        session_rotation.clear_handoff(cid)
    except Exception:  # noqa: BLE001
        log.warning("card %s: session handoff cleanup failed", cid, exc_info=True)

    try:
        from ui_backend import tasks as task_dirs

        root = Path(runtime.TASKS_ROOT)
        for name in task_dirs.task_dir_names_for_card(root, cid):
            try:
                task_dirs.delete_task_dir(root, name)
            except FileNotFoundError:
                # Another actor removed the dir between the scan and the delete.
                continue
    except Exception:  # noqa: BLE001
        log.warning("card %s: workspace cleanup failed", cid, exc_info=True)

    try:
        liveness.reset_cache()
    except Exception:  # noqa: BLE001
        log.warning("card %s: liveness cache reset failed", cid, exc_info=True)


def delete_card(card_id: str) -> dict[str, Any]:
    """Delete a card and purge the artifacts the bridge stored for it.

    Refuses while a turn or audit is live or claimed (:class:`CardBusy`), so a
    delete can never race a writer. A merely queued card has its queued item
    drained and is then deleted. The provider row goes first; the artifact
    purge afterwards is best effort.
    """
    cid = str(card_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise ValueError("invalid card_id")

    kind = liveness.active_kind(cid)
    if kind == "audit":
        raise CardBusy("an audit is running; wait for it to finish")
    if kind is not None or jobs.has_claimed(cid) or runtime.has_procs(cid):
        raise CardBusy("stop the running turn before deleting this card")

    # A queued entry has no turn to stop: drain it, then re-check that nothing
    # became live in between (a worker may claim the item while we drain).
    jobs.cancel_queued(cid)
    if (
        liveness.active_kind(cid) is not None
        or jobs.has_claimed(cid)
        or runtime.has_procs(cid)
    ):
        raise CardBusy("stop the running turn before deleting this card")

    runtime.take_steer(cid)
    runtime.clear_cancel(cid)

    try:
        deleted = _require("delete_card")(cid)
    except NotImplementedError:
        raise ValueError("board provider does not support deleting cards") from None
    if deleted is False:
        raise KeyError(f"card {cid} not found")

    _purge_card_artifacts(cid)
    invalidate()
    return {"card_id": cid, "deleted": True}


def reset_session(card_id: str) -> dict[str, Any]:
    """Clear the card's stored session so the next turn starts fresh.

    Refuses while a turn or audit is live or claimed (:class:`CardBusy`). A
    queued entry and any pending steering are drained, but no run is enqueued
    and the card keeps its column; the next user comment starts a new session.
    """
    cid = str(card_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise ValueError("invalid card_id")

    kind = liveness.active_kind(cid)
    if kind == "audit":
        raise CardBusy("an audit is running; wait for it to finish")
    if kind is not None or jobs.has_claimed(cid) or runtime.has_procs(cid):
        raise CardBusy("stop the running turn before resetting the session")

    try:
        detail = _require("card_detail")(cid)
    except ValueError as exc:
        if "not found" in str(exc).lower():
            raise KeyError(f"card {cid} not found") from None
        raise
    if not isinstance(detail, dict) or not isinstance(detail.get("card"), dict):
        raise KeyError(f"card {cid} not found")
    card_row = detail["card"]
    session_id = detail.get("session_id") or card_row.get("session_id")
    if not session_id:
        return {"ok": True, "card_id": cid}

    jobs.cancel_queued(cid)
    if (
        liveness.active_kind(cid) is not None
        or jobs.has_claimed(cid)
        or runtime.has_procs(cid)
    ):
        raise CardBusy("stop the running turn before resetting the session")
    runtime.take_steer(cid)
    runtime.clear_cancel(cid)

    provider = getattr(runtime.AGENT, "name", None)
    from belphegor import session_rotation

    session_rotation.record_handoff(
        cid,
        provider=provider,
        old_session_id=str(session_id),
        context_tokens=None,
    )
    _require("clear_session_label")(cid, provider=provider)
    invalidate()
    return {"ok": True, "card_id": cid}


# Labels the bridge owns (run metadata and audit state). They must never be
# attachable/detachable from the board UI, or a user could fake a session and
# hijack approvals, or clear an audit finding without re-auditing.
_BRIDGE_LABEL_RE = re.compile(
    r"^(?:(?:model|session|access|audit):|audited$|audit-request$)", re.IGNORECASE
)


def _label_title(raw: Any) -> str:
    title = str(raw or "").strip()
    if not title:
        raise ValueError("label title is required")
    if len(title) > 128:
        raise ValueError("label title is too long")
    return title


def add_label(card_id: str, title: str, color: Any = None) -> dict[str, Any]:
    """Attach a label to an existing card, creating the board label if needed."""
    cid = str(card_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise ValueError("invalid card_id")
    label_title = _label_title(title)
    if _BRIDGE_LABEL_RE.match(label_title):
        raise ValueError("bridge-managed labels cannot be edited from the board")
    label_color = str(color or "").strip() or "4f7cff"
    _require("add_label")(cid, label_title, label_color)
    # Adding the trigger label to an open card is an explicit request to run it.
    if label_title == runtime.TRIGGER_LABEL:
        _enqueue_once(cid)
    invalidate()
    return card(cid)


def remove_label(card_id: str, title: str) -> dict[str, Any]:
    """Detach a label from an existing card (does not delete the board label)."""
    cid = str(card_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise ValueError("invalid card_id")
    label_title = _label_title(title)
    if _BRIDGE_LABEL_RE.match(label_title):
        raise ValueError("bridge-managed labels cannot be edited from the board")
    task = _require("get_task")(cid)
    _require("remove_labels")(
        task, lambda label: str(label).strip().lower() == label_title.lower()
    )
    invalidate()
    return card(cid)


def _link_task(card_id: str) -> Task:
    try:
        return _require("get_task")(card_id)
    except ValueError:
        raise ValueError("unknown card") from None


def _link(card_id: str, blocker_id: str, action: str) -> dict[str, Any]:
    cid = str(card_id or "").strip()
    bid = str(blocker_id or "").strip()
    if not _ID_RE.fullmatch(cid) or not _ID_RE.fullmatch(bid):
        raise ValueError("unknown card")
    if cid == bid:
        raise ValueError("self link")
    blocked_task = _link_task(cid)
    blocker_task = _link_task(bid)
    if blocked_task.project_id != blocker_task.project_id:
        raise ValueError("cross board")
    board = _provider()
    if action == "add":
        # The provider validates the cycle inside the insert transaction.
        board.add_card_link(bid, cid)
    else:
        board.remove_card_link(bid, cid)
    invalidate()
    return card(cid)


def add_link(card_id: str, blocker_id: str) -> dict[str, Any]:
    """Make ``card_id`` wait for ``blocker_id``; returns the refreshed card."""
    return _link(card_id, blocker_id, "add")


def remove_link(card_id: str, blocker_id: str) -> dict[str, Any]:
    return _link(card_id, blocker_id, "remove")


def _label_id(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("label_id is required")
    return raw.strip()


def _label_color(raw: Any) -> str:
    color = str(raw or "").strip()
    # Optional '#' + 3/4/6/8 hex digits, or empty to clear the color.
    if not re.fullmatch(
        r"(?:#?[0-9a-fA-F]{3,4}|#?[0-9a-fA-F]{6}|#?[0-9a-fA-F]{8})?", color
    ):
        raise ValueError("invalid label color")
    return color


def _guard_label_title(title: str) -> None:
    """Refuse to rename/delete a label the bridge relies on."""
    current = str(title or "").strip()
    lowered = current.lower()
    if (
        _BRIDGE_LABEL_RE.match(current)
        or lowered.startswith("repo:")
        or lowered == str(runtime.TRIGGER_LABEL or "").strip().lower()
    ):
        raise ValueError("bridge-managed labels cannot be edited from the board")


def _label_call(method: str, *args: Any, **kwargs: Any) -> Any:
    """Call a label method, reporting a provider without one as a 400."""
    try:
        return _require(method)(*args, **kwargs)
    except NotImplementedError:
        raise ValueError("board provider does not support editing labels") from None


def label(label_id: str) -> dict[str, Any]:
    """Return one board-level label."""
    return _label_call("label", _label_id(label_id))


def edit_label(
    label_id: str, title: str | None = None, color: str | None = None
) -> dict[str, Any]:
    """Rename and/or recolor a board-level label."""
    lid = _label_id(label_id)
    current = _label_call("label", lid)
    fields: dict[str, str] = {}
    if title is not None:
        fields["title"] = _label_title(title)
    if color is not None:
        fields["color"] = _label_color(color)
    if not fields:
        raise ValueError("title or color is required")
    _guard_label_title(str((current or {}).get("title") or ""))
    # A rename must not mint a bridge-managed name the bridge would trust later.
    if "title" in fields:
        _guard_label_title(fields["title"])
    updated = _label_call("edit_label", lid, **fields)
    invalidate()
    return updated


def delete_label(label_id: str) -> dict[str, Any]:
    """Delete a board-level label and detach it from every card."""
    lid = _label_id(label_id)
    current = _label_call("label", lid)
    _guard_label_title(str((current or {}).get("title") or ""))
    _label_call("delete_label", lid)
    invalidate()
    return {"id": lid, "deleted": True}


_ENQUEUE_LISTS = {
    runtime.BUCKET_PLANNING,
    runtime.BUCKET_DOING,
    runtime.BUCKET_NEEDS_ACTION,
    # To-Do is an action column too. Native board drags are self-filtered by
    # the provider's cardUpdate path, so a move into To-Do would otherwise wait
    # for the 60s reconcile loop before the card starts.
    # These are the two spellings used by the default board; localized or
    # custom column names still rely on the reconcile fallback.
    "to-do",
    "todo",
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


def move_to(task, bucket: str) -> bool:
    """Move a task to a named bucket and drop that board's cached snapshot.

    Runner-side moves happen after slow setup, so invalidating here keeps the
    native board from serving a stale column until the cache TTL expires.
    """
    try:
        return bool(_require("move_to")(task, bucket))
    finally:
        # Clear the cache even if the provider raised (e.g. a network error),
        # so the next read reflects the provider's real state.
        invalidate(getattr(task, "project_id", None) or None)


def _card_has_label(card_id: str, title: str) -> bool:
    """Best-effort check whether a card already carries ``title``."""
    try:
        detail = _require("card_detail")(card_id)
    except Exception:
        return False
    card = (detail or {}).get("card") if isinstance(detail, dict) else None
    if not isinstance(card, dict):
        return False
    wanted = title.strip().lower()
    for raw in card.get("labels") or []:
        if isinstance(raw, dict) and str(raw.get("title") or "").strip().lower() == wanted:
            return True
    return False


def request_audit(card_id: str) -> dict[str, Any]:
    """Request a read-only audit from any column by attaching ``audit-request``.

    The persistent label is the audit trigger (the reconcile loop and restart
    recovery both read it), so the card is deliberately **not** moved: a live
    audit keeps whatever column it was requested from. The worker queue runs the
    existing auditor through the normal ``handle()`` dispatch.
    """
    cid = str(card_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise ValueError("invalid card_id")

    # Imported lazily: belphegor.audit imports this module (jobs/kanban helpers),
    # so a module-level import here would be circular.
    from belphegor.audit import AUDIT_REQUEST_COLOR, AUDIT_REQUEST_LABEL

    try:
        _require("add_label")(cid, AUDIT_REQUEST_LABEL, AUDIT_REQUEST_COLOR)
    except Exception:
        # Providers treat a duplicate attach as an idempotent no-op; only a
        # genuine board failure should surface.
        if not _card_has_label(cid, AUDIT_REQUEST_LABEL):
            raise
        log.info("card %s: %s label already attached", cid, AUDIT_REQUEST_LABEL)
    invalidate()
    jobs.enqueue(cid)
    return {"card_id": cid, "queued": True}


def comment(card_id: str, text: str) -> None:
    """Post a user comment (always enqueues a run to answer it)."""
    cid = str(card_id or "").strip()
    body = str(text or "").strip()
    if not cid or not body:
        raise ValueError("card_id and text are required")
    _require("post_user_comment")(cid, body)
    invalidate()
    _enqueue_once(cid, pierce=True)


class NoLiveRun(ValueError):
    """Raised when a stop request finds nothing running or queued for the card."""


_STEER_TEXT_LIMIT = 20000
_STOPPED_NOTE = "⏹ Stopped by user before it started."


def _newest_human_comment_id(card_id: str, text: str) -> str | None:
    """Return the id of the steer comment just posted (or None if unreadable).

    ``post_user_comment`` does not return the created comment, so the id is read
    back from the card detail. Used as the steer marker so the runner can tell
    which timeline comment it already answered. The newest human comment must
    match ``text``; otherwise another comment raced in and the runner falls back
    to matching the steering text itself.
    """
    try:
        detail = _require("card_detail")(card_id)
    except Exception:
        log.warning("card %s: could not read comments after steering", card_id, exc_info=True)
        return None
    comments = detail.get("comments") if isinstance(detail, dict) else None
    if not isinstance(comments, list):
        return None
    wanted = str(text or "").strip()
    for raw in reversed(comments):
        if not isinstance(raw, dict) or raw.get("is_bot"):
            continue
        if wanted and str(raw.get("body_text") or "").strip() != wanted:
            # A different human comment landed last (a race, or the board has
            # not returned the new one yet): do not claim its id.
            return None
        comment_id = str(raw.get("id") or "").strip()
        return comment_id or None
    return None


def _move_to_needs_action(card_id: str) -> bool:
    """Best-effort move of a card into the configured Need Action column.

    Uses the provider's ``move_card`` (the call behind ``/api/kanban/move``)
    with the column id resolved from the board snapshot, so the move does not
    run through :func:`move_card`, which re-enqueues Need Action moves and
    would restart the very card that was just stopped. Falls back to
    :func:`move_to` when the column id cannot be resolved.
    """
    try:
        task = _require("get_task")(card_id)
    except Exception:
        log.info("card %s: could not read task before stop move", card_id, exc_info=True)
        return False
    board_id = str(getattr(task, "project_id", "") or "")
    list_id = ""
    if board_id:
        try:
            column = _column_named(
                board(board_id).get("columns"), runtime.BUCKET_NEEDS_ACTION
            )
            list_id = str((column or {}).get("id") or "")
        except Exception:
            log.info("card %s: could not resolve Need Action column", card_id, exc_info=True)
    if list_id:
        try:
            ok = bool(_require("move_card")(card_id, list_id))
            invalidate(board_id)
            return ok
        except Exception:
            log.info("card %s: Need Action move failed", card_id, exc_info=True)
    try:
        return bool(move_to(task, runtime.BUCKET_NEEDS_ACTION))
    except Exception:
        log.info("card %s: Need Action fallback move failed", card_id, exc_info=True)
        return False


def _stop(cid: str) -> dict[str, Any]:
    """Stop without steering text (interrupt/stop with no message)."""
    # Liveness is journal-backed and can lag behind reality, so a stop only takes
    # the live path when the run still holds a slot *and* has a process to kill.
    # Otherwise it must not report success for a no-op: fall through to the
    # queued/409 handling below (which then still marks a claimed turn).
    if cid in runtime.active_jobs() and runtime.has_procs(cid):
        runtime.cancel_card(cid, reason="stop")
        runtime.kill_card_procs(cid)
        # A stop means "nothing may continue": drop any queued follow-up run and
        # the steering text an earlier Interrupt & send left behind, or the card
        # would come back to life in Doing.
        jobs.cancel_queued(cid)
        runtime.take_steer(cid)
        # The runner publishes the note and moves the card to Need Action; drop
        # the cached snapshot now so the board stops showing it as active.
        invalidate()
        return {"card_id": cid, "delivery": "stopped", "comment_id": None}

    # A worker entry with an empty queue is only the ~5 s idle poll after a turn,
    # not work. Require a real queued item (or a claimed handler) before calling
    # it a stop, so a Stop on a just-finished card is a 409, not a false note.
    if not jobs.has_pending(cid) and not jobs.has_claimed(cid):
        raise NoLiveRun("no live run for this card")

    jobs.cancel_queued(cid)
    if jobs.has_claimed(cid):
        # The worker already claimed an item (e.g. it is blocked in
        # acquire_slot, so it is not in active_jobs yet): mark the turn so the
        # runner aborts it as soon as it looks.
        runtime.cancel_card(cid, reason="stop")
    runtime.take_steer(cid)
    try:
        _require("post_comment")(cid, _STOPPED_NOTE)
    except Exception:
        log.warning("card %s: could not post stop note", cid, exc_info=True)
    _move_to_needs_action(cid)
    invalidate()
    return {"card_id": cid, "delivery": "stopped", "comment_id": None}


def interrupt(card_id: str, text: str | None = None) -> dict[str, Any]:
    """Interrupt a card's run and restart it with the user's message.

    With ``text`` the message is posted as a human comment, queued in the
    runtime steer inbox, and one run is forced: a live turn is cancelled and
    its processes are killed (``delivery="interrupted"``) so the forced turn
    picks the steer up, while an idle/queued card just gets the new run
    (``delivery="queued"``). A turn counts as live when the run journal says so
    or while the worker holds a claimed item, the run owns a slot, or tagged
    processes are still registered; journal-only liveness with nothing left to
    signal is reported as ``queued`` instead of a kill nobody performed. An
    audit is never interrupted or killed (it runs inside the jobs worker, but
    its processes are not tagged per card and it ignores the cancel flag), so
    with ``text`` it only queues for after the audit. Without ``text`` the run
    is only stopped (``delivery="stopped"``) and :class:`NoLiveRun` is raised
    when there is nothing to stop.
    """
    cid = str(card_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise ValueError("invalid card_id")

    # Audits never read the cancel flag and their processes are not tagged per
    # card, so nothing can be interrupted or killed: a stop is refused and a
    # message only queues for after the audit (it is never reported as a kill).
    kind = liveness.active_kind(cid)
    if kind == "audit" and text is None:
        raise NoLiveRun("an audit cannot be interrupted")

    if text is None:
        return _stop(cid)

    if not isinstance(text, str):
        raise ValueError("text must be a string")
    body = text.strip()
    if not body:
        raise ValueError("text cannot be empty")
    if len(body) > _STEER_TEXT_LIMIT:
        raise ValueError("text is too long")

    # Read every liveness signal *before* forcing the run: the forced worker can
    # acquire a slot immediately, and killing that fresh turn would only delay
    # the steer. The journal lags behind reality, so a card also counts as live
    # while the worker holds a claimed item it has not slotted yet, while the
    # run still owns a slot, or while tagged processes are still registered.
    # An audit runs inside the same worker (so it is claimed and occupies a
    # slot) but it cannot be cancelled or killed, so it never counts as live.
    in_audit = kind == "audit"
    journal_live = kind is not None and not in_audit
    claimed = jobs.has_claimed(cid) and not in_audit
    active = cid in runtime.active_jobs() and not in_audit
    has_procs = runtime.has_procs(cid) and not in_audit
    was_live = journal_live or claimed or active or has_procs

    _require("post_user_comment")(cid, body)
    invalidate()
    comment_id = _newest_human_comment_id(cid, body)
    runtime.queue_steer(cid, comment_id, body)

    # Stop the old turn *before* queueing the follow-up: the worker may already
    # be idle-exiting, and a kill that ran after the enqueue could hit the new
    # turn's process instead of the one the user interrupted.
    signalled = 0
    if was_live:
        runtime.cancel_card(cid, reason="steer")
        killed = runtime.kill_card_procs(cid)
        signalled = killed if isinstance(killed, int) else 0
    # Only a process we actually signalled, or a claimed/active turn we just
    # marked for cancellation, is an interrupt. Journal-only liveness with
    # nothing left to signal is a stale entry: report a queued run instead of
    # pretending something was killed, and drop the flag so the follow-up turn
    # is not aborted by a cancellation nobody consumed. An audit never reports
    # an interrupt: its message simply queues until the audit finishes.
    interrupted = not in_audit and (bool(signalled) or claimed or active)
    if was_live and not interrupted:
        runtime.clear_cancel(cid)
    # An Interrupt & send subsumes any run that was already queued: the forced
    # turn carries this message, and N rapid clicks must leave exactly one item.
    jobs.enqueue_once_now(cid)
    return {
        "card_id": cid,
        "delivery": "interrupted" if interrupted else "queued",
        "comment_id": comment_id,
    }


# Raster image types the native board may render inline; SVG/HTML stay downloads.
_INLINE_RASTER_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
)


def _sanitize_filename(raw: str) -> str:
    """Reduce an upload filename to a safe basename (no paths/control chars, ~120 chars)."""
    base = os.path.basename(str(raw or "").replace("\\", "/"))
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip().strip(".")
    if not base:
        return "attachment"
    stem, ext = os.path.splitext(base)
    if not stem:
        stem, ext = base, ""
    ext = ext[:16]
    stem = stem[: max(1, 120 - len(ext))].strip() or "attachment"
    return f"{stem}{ext}"


def upload_attachment(
    card_id: str, filename: str, data: bytes, mime: str = ""
) -> dict[str, Any]:
    """Upload binary data onto a card and return the frontend attachment shape.

    Files are stored as native card attachments and later referenced from the
    Markdown comment body. The temp file keeps the original extension so the
    provider can infer a MIME type when the caller did not supply one.
    """
    cid = str(card_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise ValueError("invalid card_id")

    name = _sanitize_filename(filename)
    raw = bytes(data) if isinstance(data, (bytes, bytearray)) else b""
    if not raw:
        raise ValueError("attachment data is required")
    if len(raw) > runtime.MAX_ATTACHMENT_BYTES:
        raise ValueError(
            f"attachment exceeds the maximum allowed size ({runtime.MAX_ATTACHMENT_BYTES} bytes)"
        )

    upload = _require("upload_attachment")
    content_type = str(mime or "").strip() or (
        mimetypes.guess_type(name)[0] or "application/octet-stream"
    )
    ext = os.path.splitext(name)[1]
    if not ext:
        base_type = content_type.lower().split(";")[0].strip()
        # Extensionless pastes (clipboard images) still need a suffix so the
        # provider can infer the MIME type; keep the original name otherwise.
        if base_type and base_type != "application/octet-stream":
            guessed = mimetypes.guess_extension(base_type)
            if guessed:
                ext = guessed
                name = f"{name}{guessed}"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix="kb-upload-", suffix=ext, delete=False
        ) as tmp:
            tmp.write(raw)
            tmp_path = tmp.name
        uploaded = upload(cid, Path(tmp_path), name=name, as_user=True)
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                log.info("could not remove temp upload %s", tmp_path, exc_info=True)

    if not uploaded:
        raise ValueError("board provider did not store the attachment")

    aid = str(getattr(uploaded, "id", "") or "")
    if not aid:
        raise ValueError("board provider did not return an attachment id")
    out_name = str(getattr(uploaded, "name", "") or name)
    size_bytes = int(getattr(uploaded, "size_bytes", 0) or len(raw))
    # Prefer the provider's classification; otherwise only safe raster types are inline.
    provider_is_image = getattr(uploaded, "is_image", None)
    if provider_is_image is None:
        base_type = content_type.lower().split(";")[0].strip()
        is_image = base_type in _INLINE_RASTER_TYPES
    else:
        is_image = bool(provider_is_image)

    invalidate()
    return {
        "id": aid,
        "name": out_name,
        "is_image": is_image,
        "size_bytes": size_bytes,
        "url": f"/api/kanban/attachment?id={urllib.parse.quote(aid, safe='')}",
    }


__all__ = [
    "CACHE_TTL_SECONDS",
    "CardBusy",
    "NoLiveRun",
    "board",
    "boards",
    "card",
    "comment",
    "create_card",
    "delete_card",
    "edit_card",
    "interrupt",
    "invalidate",
    "move_card",
    "move_to",
    "request_audit",
    "reset_session",
    "upload_attachment",
]
