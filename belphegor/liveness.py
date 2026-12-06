"""Card liveness that survives a missing process-local ``runtime._active`` entry.

The in-memory map (``runtime.active_jobs()``) is authoritative while the bridge
runs, but it can miss a genuinely running card after a restart, an orphaned
job, or a race where the journal was written before the map entry.  This module
bridges that gap by treating an *unfinished* run-journal entry as live too.

Public API:

- ``active_kinds() -> dict[str, str]`` (card id -> ``"run"`` / ``"plan"`` /
  ``"audit"``), map entries first, journal entries second.
- ``active_kind(card_id) -> str | None``
- ``reset_cache()`` (tests / explicit invalidation)

The journal scan is cached for ``CACHE_TTL_SECONDS`` so the board's short poll
does not rescan the whole runs tree per card.  Everything is defensive: any
IO/JSON problem degrades to the map-only result instead of raising.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from belphegor import run_events

log = logging.getLogger("bridge.liveness")

CACHE_TTL_SECONDS = 2.0
STALE_GRACE_SECONDS = 300.0
_DEFAULT_RUN_TIMEOUT = 3600.0

_lock = threading.Lock()
# (runs root, monotonic scan time) -> {card id: kind}
_cache: tuple[str, float, dict[str, str]] | None = None


def _runs_root() -> Path | None:
    """Resolve ``STATE_ROOT/runs`` from ``runtime`` at call time (patchable)."""
    try:
        from belphegor import runtime

        return Path(runtime.STATE_ROOT) / "runs"
    except Exception:  # noqa: BLE001 - liveness must work while config loads
        return None


def _run_timeout() -> float:
    try:
        from belphegor import runtime

        return float(runtime.RUN_TIMEOUT)
    except Exception:  # noqa: BLE001
        return _DEFAULT_RUN_TIMEOUT


def _journal_kind(raw: object) -> str:
    """Map a journal run kind to the board's active kind."""
    kind = str(raw or "").strip().lower()
    if kind == "plan":
        return "plan"
    if kind == "audit":
        return "audit"
    return "run"


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _map_kinds() -> dict[str, str]:
    try:
        from belphegor import runtime

        return {
            str(card_id): str(kind)
            for card_id, kind in runtime.active_jobs().items()
            if card_id and kind
        }
    except Exception:  # noqa: BLE001
        log.warning("liveness: reading active jobs failed", exc_info=True)
        return {}


def _scan_journal(root: Path) -> dict[str, str]:
    """Return card id -> kind for live-looking unfinished journal runs."""
    runs = run_events.unfinished_runs(root)
    cutoff = time.time() - (_run_timeout() + STALE_GRACE_SECONDS)
    newest: dict[str, tuple[float, str]] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        card_id = str(run.get("task_id") or "").strip()
        if not card_id:
            continue
        started = _number(run.get("started_ts"))
        if started is None or started < cutoff:
            # Unparseable legacy timestamps and stale entries (crashed long ago,
            # never closed) must not keep a card "active" forever. Startup
            # cleanup still closes them on the next real restart.
            continue
        score = started
        kind = _journal_kind(run.get("kind"))
        current = newest.get(card_id)
        if current is None or score >= current[0]:
            newest[card_id] = (score, kind)
    return {card_id: kind for card_id, (_score, kind) in newest.items()}


def _journal_kinds() -> dict[str, str]:
    """Return the cached journal-live cards (empty on any failure)."""
    global _cache
    root = _runs_root()
    if root is None:
        return {}
    key = str(root)
    now = time.monotonic()
    with _lock:
        if _cache is not None:
            cached_root, cached_at, cached = _cache
            if cached_root == key and now - cached_at < CACHE_TTL_SECONDS:
                return dict(cached)
        try:
            kinds = _scan_journal(root)
        except Exception:  # noqa: BLE001 - degrade to map-only liveness
            log.warning("liveness: run journal scan failed", exc_info=True)
            kinds = {}
        _cache = (key, time.monotonic(), kinds)
        return dict(kinds)


def reset_cache() -> None:
    """Drop the cached journal scan (tests and explicit invalidation)."""
    global _cache
    with _lock:
        _cache = None


def active_kinds() -> dict[str, str]:
    """Return ``card id -> kind`` with map entries authoritative over the journal."""
    kinds = _map_kinds()
    for card_id, kind in _journal_kinds().items():
        kinds.setdefault(card_id, kind)
    return kinds


def active_kind(card_id: str) -> str | None:
    """Return one card's active kind, or ``None`` when it is not running."""
    try:
        return active_kinds().get(str(card_id or ""))
    except Exception:  # noqa: BLE001 - liveness must never break a card read
        log.warning("liveness: active_kind failed for %s", card_id, exc_info=True)
        return None


__all__ = ["active_kinds", "active_kind", "reset_cache"]
