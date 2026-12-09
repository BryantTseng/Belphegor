"""Append-only run journal for live card telemetry.

Each run writes a JSONL journal and a small metadata document under
``STATE_ROOT/runs/<task_id>/<session_id>/``.  The journal is the source of
truth; ``meta.json`` is a convenience snapshot for operators and older UI code.

Public API (all functions are defensive: they log and return safe defaults
instead of raising into the task runner):

- ``start_run(task_id, session_id, agent, model=None, cwd=None, *, label=None,
  kind=None, trigger=None, comment_id=None) -> run_id``
- ``append(run_id, type, **fields)``
- ``finish_run(run_id, status, model=None, git_footer=None, *, summary=None)``
- ``list_runs(task_id) -> list[dict]`` (newest first, with ``index``/``total``)
- ``unfinished_runs(runs_root=None) -> list[dict]`` (started, never finished)
- ``finish_orphan_runs(status="interrupted") -> int`` (startup recovery)
- ``read_events(run_id, after=0) -> list[dict]`` (events with ``seq > after``)
- ``clean_run_label(text, limit=64) -> str`` (pure, human-readable label)

Files are created with ``0600`` permissions inside ``0700`` directories.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("bridge.run_events")

MAX_META_RUNS = 50
# A still-unfinished run whose start is older than ``RUN_TIMEOUT + grace`` can
# no longer be live (same bound as ``belphegor/liveness.py``).
STALE_GRACE_SECONDS = 300.0
_DEFAULT_RUN_TIMEOUT = 3600.0
_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_LOCK = threading.RLock()
_SEQ_CACHE: dict[str, int] = {}

_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"<[^>]*>")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*")
_MD_EMPHASIS_RE = re.compile(r"[`*_~]+")
_WS_RE = re.compile(r"\s+")
_SURROUNDING_QUOTES = "\"'“”‘’"


def clean_run_label(text: Any, limit: int = 64) -> str:
    """Return a short, single-line, human-readable label from markdown-ish text.

    Pure helper shared by the run journal and task classification.  It keeps the
    first non-empty line, turns markdown links into their text, drops HTML tags
    and markdown emphasis/heading markers, collapses whitespace, strips
    surrounding quotes, and truncates to *limit* characters with a single
    trailing ellipsis.  The result never contains newlines and never exceeds
    *limit* characters.
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 64
    if limit <= 0:
        return ""

    raw = str(text if text is not None else "")
    line = ""
    for candidate in raw.splitlines():
        if candidate.strip():
            line = candidate.strip()
            break
    if not line:
        return ""

    line = _MD_IMAGE_RE.sub(r"\1", line)
    line = _MD_LINK_RE.sub(r"\1", line)
    line = _HTML_TAG_RE.sub("", line)
    line = _HEADING_RE.sub("", line)
    line = _MD_EMPHASIS_RE.sub("", line)
    line = _WS_RE.sub(" ", line).strip()
    line = line.strip(_SURROUNDING_QUOTES).strip()
    if not line:
        return ""

    if len(line) > limit:
        line = line[: max(0, limit - 1)].rstrip() + "…"
    return line[:limit]


# ---------------------------------------------------------------------------
# Paths and small helpers
# ---------------------------------------------------------------------------


def _state_root() -> Path:
    """Return the configured state root without importing config at module load."""
    try:
        from belphegor import runtime

        return Path(runtime.STATE_ROOT)
    except Exception:  # noqa: BLE001 - journal must work even while config loads
        raw = (
            os.environ.get("BELPHEGOR_STATE_ROOT")
            or "~/.local/share/belphegor"
        )
        return Path(raw).expanduser()


def _runs_root() -> Path:
    return _state_root() / "runs"


def _run_timeout() -> float:
    """Return ``runtime.RUN_TIMEOUT`` defensively (no hard import cycle)."""
    try:
        from belphegor import runtime

        return float(runtime.RUN_TIMEOUT)
    except Exception:  # noqa: BLE001 - journal summaries work without config
        return _DEFAULT_RUN_TIMEOUT


def _is_stale(started_ts: Any, now: float | None = None) -> bool:
    """True when an unfinished run started too long ago to still be live."""
    try:
        started = float(started_ts)
    except (TypeError, ValueError):
        return False
    moment = time.time() if now is None else now
    return started < moment - (_run_timeout() + STALE_GRACE_SECONDS)


def _slug(value: Any, default: str = "run") -> str:
    text = _SAFE_RE.sub("_", str(value or "").strip())[:120].strip("._")
    return text or default


def _run_dir(run_id: str) -> Path | None:
    """Map a run id back to its session directory.

    A run id is ``<safe_task>/<safe_session>/<timestamp>-<hex>`` so the first
    two segments identify the append-only journal for that session.
    """
    parts = str(run_id or "").split("/")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    return _runs_root() / parts[0] / parts[1]


def _events_path(run_id: str) -> Path | None:
    directory = _run_dir(run_id)
    return directory / "events.jsonl" if directory is not None else None


def _iso(ts: float | int | None) -> str | None:
    if not ts:
        return None
    try:
        return (
            datetime.fromtimestamp(float(ts), tz=timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _open_private(path: Path) -> None:
    """Create *path* with 0600 permissions if it does not exist yet."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _last_seq(path: Path) -> int:
    """Return the last ``seq`` in a JSONL journal (0 when empty/unreadable)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size <= 0:
                return 0
            chunk = min(size, 64 * 1024)
            fh.seek(size - chunk)
            data = fh.read()
        for raw in reversed(data.splitlines()):
            if not raw.strip():
                continue
            try:
                value = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(value, dict):
                try:
                    return int(value.get("seq") or 0)
                except (TypeError, ValueError):
                    return 0
    except OSError:
        return 0
    return 0


def _next_seq(path: Path) -> int:
    """Return the next free ``seq`` for *path*.

    In-process appends are serialised by ``_LOCK``. The on-disk tail is
    reconciled on each call as well, so an external append (startup recovery or
    a normally-single bridge writer) cannot produce a duplicate sequence. This
    is not a cross-process file lock: two processes appending in the same
    instant could still collide, but normal single-bridge operation is safe.
    """
    key = str(path)
    sequence = max(_SEQ_CACHE.get(key, 0), _last_seq(path)) + 1
    _SEQ_CACHE[key] = sequence
    return sequence


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _write_json_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, sort_keys=True)
            fh.write("\n")
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _update_meta(run_id: str, *, run_entry: dict | None = None, status: str | None = None,
                 model: str | None = None, git_footer: str | None = None,
                 summary: str | None = None) -> None:
    """Create/merge ``meta.json`` for the session journal (best effort)."""
    directory = _run_dir(run_id)
    if directory is None:
        return
    path = directory / "meta.json"
    now = time.time()
    meta = _read_json(path) or {}
    parts = str(run_id).split("/")
    runs = meta.get("runs") if isinstance(meta.get("runs"), list) else []

    if run_entry is not None:
        entry = dict(run_entry)
        runs = [r for r in runs if isinstance(r, dict) and r.get("run_id") != run_id]
        runs.insert(0, entry)
    else:
        found = None
        for entry in runs:
            if isinstance(entry, dict) and entry.get("run_id") == run_id:
                found = entry
                break
        if found is None:
            found = {"run_id": run_id, "task_id": parts[0], "session_id": parts[1]}
            runs.insert(0, found)
        if status is not None:
            found["status"] = status
        if model is not None:
            found["model"] = model
        if git_footer is not None:
            found["git_footer"] = git_footer
        if summary is not None:
            found["summary"] = summary
        found["ended_at"] = _iso(now)
        found["ended_ts"] = now

    payload = {
        "task_id": meta.get("task_id") or (run_entry or {}).get("task_id") or parts[0],
        "session_id": meta.get("session_id") or (run_entry or {}).get("session_id") or parts[1],
        "created_at": meta.get("created_at") or now,
        "updated_at": now,
        "runs": runs[:MAX_META_RUNS],
    }
    _write_json_atomic(path, payload)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def start_run(
    task_id: str,
    session_id: str | None,
    agent: str,
    model: str | None = None,
    cwd: str | Path | None = None,
    *,
    label: str | None = None,
    kind: str | None = None,
    trigger: str | None = None,
    comment_id: Any = None,
) -> str:
    """Start a journal entry and return its opaque ``run_id``.

    Never raises: on filesystem failure the generated id is still returned so
    the runner can continue without telemetry.
    """
    safe_task = _slug(task_id, "task")
    safe_session = _slug(session_id or f"task-{task_id}", "session")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    run_id = f"{safe_task}/{safe_session}/{stamp}-{uuid.uuid4().hex[:8]}"

    try:
        directory = _runs_root() / safe_task / safe_session
        with _LOCK:
            _ensure_dir(directory)
            events = directory / "events.jsonl"
            _open_private(events)
            now = time.time()
            record = {
                "seq": _next_seq(events),
                "ts": now,
                "run_id": run_id,
                "type": "run.started",
                "task_id": str(task_id),
                "session_id": str(session_id or ""),
                "agent": str(agent or ""),
                "model": model,
                "cwd": str(cwd) if cwd is not None else None,
                "label": label,
                "kind": kind,
                "trigger": trigger,
                "comment_id": comment_id,
            }
            with open(events, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
            _update_meta(
                run_id,
                run_entry={
                    "run_id": run_id,
                    "task_id": str(task_id),
                    "session_id": str(session_id or ""),
                    "agent": str(agent or ""),
                    "model": model,
                    "status": "running",
                    "started_at": _iso(now),
                    "started_ts": now,
                    "ended_at": None,
                    "ended_ts": None,
                    "cwd": str(cwd) if cwd is not None else None,
                    "git_footer": None,
                    "label": label,
                    "kind": kind,
                    "trigger": trigger,
                    "comment_id": comment_id,
                    "summary": None,
                },
            )
    except Exception:  # noqa: BLE001 - telemetry must never break a run
        log.warning("run journal: start_run failed for task %s", task_id, exc_info=True)
    return run_id


def append(run_id: str, type: str, **fields: Any) -> bool:
    """Append one event to a run journal. Returns ``True`` on success."""
    try:
        events = _events_path(run_id)
        if events is None:
            return False
        with _LOCK:
            if not events.parent.is_dir():
                return False
            _ensure_dir(events.parent)
            if not events.exists():
                _open_private(events)
            record: dict[str, Any] = {
                "seq": _next_seq(events),
                "ts": time.time(),
                "run_id": run_id,
                "type": str(type or "event"),
            }
            for key, value in fields.items():
                if key not in record:
                    record[key] = value
            line = json.dumps(record, ensure_ascii=False, default=str)
            with open(events, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
        return True
    except Exception:  # noqa: BLE001
        log.warning("run journal: append failed for %s", run_id, exc_info=True)
        return False


def finish_run(
    run_id: str,
    status: str,
    model: str | None = None,
    git_footer: str | None = None,
    *,
    summary: str | None = None,
) -> bool:
    """Record the terminal status for a run. Never raises."""
    try:
        now = time.time()
        append(
            run_id,
            "run.finished",
            status=str(status or "unknown"),
            model=model,
            git_footer=git_footer,
            summary=summary,
            ended_at=now,
        )
        with _LOCK:
            _update_meta(
                run_id,
                status=str(status or "unknown"),
                model=model,
                git_footer=git_footer,
                summary=summary,
            )
        return True
    except Exception:  # noqa: BLE001
        log.warning("run journal: finish_run failed for %s", run_id, exc_info=True)
        return False


def read_events(run_id: str, after: int = 0) -> list[dict]:
    """Return journal events for *run_id* with ``seq > after``."""
    try:
        events = _events_path(run_id)
        if events is None or not events.is_file():
            return []
        try:
            cursor = int(after or 0)
        except (TypeError, ValueError):
            cursor = 0
        out: list[dict] = []
        with open(events, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                try:
                    value = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(value, dict) or value.get("run_id") != run_id:
                    continue
                try:
                    seq = int(value.get("seq") or 0)
                except (TypeError, ValueError):
                    continue
                if seq > cursor:
                    out.append(value)
        out.sort(key=lambda ev: int(ev.get("seq") or 0))
        return out
    except Exception:  # noqa: BLE001
        log.warning("run journal: read_events failed for %s", run_id, exc_info=True)
        return []


def _summaries_from_events(events: list[dict]) -> dict[str, dict]:
    runs: dict[str, dict] = {}
    for event in events:
        rid = str(event.get("run_id") or "")
        if not rid:
            continue
        kind = str(event.get("type") or "")
        summary = runs.get(rid)
        if kind == "run.started":
            summary = runs[rid] = {
                "run_id": rid,
                "task_id": event.get("task_id"),
                "session_id": event.get("session_id"),
                "agent": event.get("agent"),
                "model": event.get("model"),
                "status": "running",
                "started_at": _iso(event.get("ts")),
                "started_ts": event.get("ts"),
                "ended_at": None,
                "ended_ts": None,
                "cwd": event.get("cwd"),
                "git_footer": None,
                "label": event.get("label"),
                "kind": event.get("kind"),
                "trigger": event.get("trigger"),
                "comment_id": event.get("comment_id"),
                "summary": None,
                "interrupted": False,
                "interrupt_reason": None,
                "stalled": False,
                "event_count": 0,
            }
        if summary is None:
            parts = rid.split("/")
            summary = runs[rid] = {
                "run_id": rid,
                "task_id": parts[0] if parts else None,
                "session_id": parts[1] if len(parts) > 1 else None,
                "agent": None,
                "model": None,
                "status": "unknown",
                "started_at": None,
                "started_ts": None,
                "ended_at": None,
                "ended_ts": None,
                "cwd": None,
                "git_footer": None,
                "label": None,
                "kind": None,
                "trigger": None,
                "comment_id": None,
                "summary": None,
                "interrupted": False,
                "interrupt_reason": None,
                "stalled": False,
                "event_count": 0,
            }
        summary["event_count"] = int(summary.get("event_count") or 0) + 1
        if kind == "run.interrupt":
            # User interrupts are recorded in the run's own journal: "steer"
            # resumes with a follow-up turn, "stop" ends the card's activity.
            summary["interrupted"] = True
            reason = str(event.get("reason") or "").strip()
            if reason:
                summary["interrupt_reason"] = reason
        if kind == "run.finished":
            summary["status"] = str(event.get("status") or "unknown")
            summary["model"] = event.get("model") or summary.get("model")
            summary["git_footer"] = event.get("git_footer") or summary.get("git_footer")
            if event.get("summary") is not None:
                summary["summary"] = event.get("summary")
            ended = event.get("ended_at") or event.get("ts")
            summary["ended_at"] = _iso(ended)
            summary["ended_ts"] = ended
    now = time.time()
    for summary in runs.values():
        if summary.get("ended_ts") is not None or summary.get("ended_at") is not None:
            summary["stalled"] = False
        else:
            summary["stalled"] = _is_stale(summary.get("started_ts"), now)
    return runs


def list_runs(task_id: str) -> list[dict]:
    """Return run summaries for a card, newest first."""
    try:
        root = _runs_root() / _slug(task_id, "task")
        if not root.is_dir():
            return []
        summaries: list[dict] = []
        for events in root.glob("*/events.jsonl"):
            try:
                lines: list[dict] = []
                with open(events, "r", encoding="utf-8", errors="replace") as fh:
                    for raw in fh:
                        if not raw.strip():
                            continue
                        try:
                            value = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if isinstance(value, dict):
                            lines.append(value)
                summaries.extend(_summaries_from_events(lines).values())
            except OSError:
                continue
        summaries.sort(
            key=lambda item: (
                item.get("started_ts")
                if isinstance(item.get("started_ts"), (int, float))
                else 0
            ),
            reverse=True,
        )
        total = len(summaries)
        for position, item in enumerate(summaries):
            # Newest-first order, but ``index`` counts chronologically from 1.
            item["index"] = total - position
            item["total"] = total
        return summaries
    except Exception:  # noqa: BLE001
        log.warning("run journal: list_runs failed for task %s", task_id, exc_info=True)
        return []


def _sorted_dirs(path: Path) -> list[Path]:
    try:
        return sorted(entry for entry in path.iterdir() if entry.is_dir())
    except OSError:
        return []


def _unfinished_entry(entry: dict, task_hint: str) -> dict | None:
    """Normalize one meta entry into an unfinished-run record (or ``None``)."""
    run_id = str(entry.get("run_id") or "").strip()
    if not run_id:
        return None
    if entry.get("ended_ts") is not None or entry.get("ended_at") is not None:
        return None
    status = str(entry.get("status") or "").strip().lower()
    if status not in ("", "running", "active"):
        return None
    return {
        "run_id": run_id,
        "task_id": str(entry.get("task_id") or task_hint),
        "session_id": entry.get("session_id"),
        "kind": entry.get("kind"),
        "started_ts": entry.get("started_ts"),
        "status": "running",
    }


def _meta_unfinished(session_dir: Path, task_hint: str) -> tuple[list[dict], int] | None:
    """Return ``(unfinished, run_count)`` from ``meta.json`` (``None`` if unusable)."""
    meta = _read_json(session_dir / "meta.json")
    if not isinstance(meta, dict) or not isinstance(meta.get("runs"), list):
        return None
    runs = [entry for entry in meta["runs"] if isinstance(entry, dict)]
    unfinished = [
        found
        for found in (_unfinished_entry(entry, task_hint) for entry in runs)
        if found is not None
    ]
    return unfinished, len(runs)


def _events_unfinished(session_dir: Path, task_hint: str) -> list[dict]:
    """Derive unfinished runs from the append-only journal (meta fallback)."""
    events = session_dir / "events.jsonl"
    if not events.is_file():
        return []
    started: dict[str, dict] = {}
    finished: set[str] = set()
    try:
        with open(events, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                try:
                    value = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(value, dict):
                    continue
                run_id = str(value.get("run_id") or "").strip()
                if not run_id:
                    continue
                kind = str(value.get("type") or "")
                if kind == "run.started":
                    started[run_id] = value
                elif kind == "run.finished":
                    finished.add(run_id)
    except OSError:
        return []
    return [
        {
            "run_id": run_id,
            "task_id": str(event.get("task_id") or task_hint),
            "session_id": event.get("session_id"),
            "kind": event.get("kind"),
            "started_ts": event.get("ts"),
            "status": "running",
        }
        for run_id, event in started.items()
        if run_id not in finished
    ]


def _session_unfinished(session_dir: Path, task_hint: str) -> list[dict]:
    from_meta = _meta_unfinished(session_dir, task_hint)
    if from_meta is None:
        return _events_unfinished(session_dir, task_hint)
    unfinished, run_count = from_meta
    try:
        # A newer journal than meta means the snapshot cannot be trusted: either
        # a live run is still appending, or a crash landed between the start
        # event and the meta write. A truncated run list has the same problem.
        stale = (session_dir / "events.jsonl").stat().st_mtime > (
            session_dir / "meta.json"
        ).stat().st_mtime
    except OSError:
        stale = False
    if stale or run_count >= MAX_META_RUNS:
        return _events_unfinished(session_dir, task_hint)
    return unfinished


def unfinished_runs(runs_root: str | Path | None = None) -> list[dict]:
    """Return every run with a ``run.started`` and no ``run.finished``.

    Reads ``meta.json`` (cheap) and falls back to ``events.jsonl`` when meta is
    missing, truncated, or older than the journal.  Never raises.
    """
    try:
        root = Path(runs_root) if runs_root is not None else _runs_root()
        if not root.is_dir():
            return []
        found: list[dict] = []
        for task_dir in _sorted_dirs(root):
            for session_dir in _sorted_dirs(task_dir):
                found.extend(_session_unfinished(session_dir, task_dir.name))
        return found
    except Exception:  # noqa: BLE001 - liveness reads must never break a poll
        log.warning("run journal: unfinished_runs failed", exc_info=True)
        return []


def _has_finished_event(run_id: str) -> bool:
    """True when the journal already records a terminal event for *run_id*."""
    return any(
        str(event.get("type") or "") == "run.finished"
        for event in read_events(run_id)
    )


def _active_cards() -> set[str]:
    """Snapshot the process-local active task ids (empty when unavailable)."""
    try:
        from belphegor import runtime

        return set(runtime.active_jobs())
    except Exception:  # noqa: BLE001 - recovery works without the map
        return set()


def finish_orphan_runs(
    status: str = "interrupted",
    *,
    summary: str | None = "Bridge restarted before this run finished.",
) -> int:
    """Close every unfinished run left behind by a previous process.

    A fresh process cannot own a live run, so all unfinished journals are
    orphans. Runs the current process still considers active are skipped as a
    safety net for a side-by-side recovery call. Idempotent and never raises;
    returns the number of runs closed.
    """
    try:
        closed = 0
        for run in unfinished_runs():
            run_id = str(run.get("run_id") or "").strip()
            if not run_id:
                continue
            if str(run.get("task_id") or "") in _active_cards():
                # Re-read per candidate: a webhook-started run may acquire its
                # slot and write its journal while this scan is in progress.
                continue
            if _has_finished_event(run_id):
                # A racing writer finished it after the scan; never append a
                # second terminal event (it would win and hide the real status).
                continue
            events = _events_path(run_id)
            if events is not None:
                # Drop any cached cursor so seq continues after another writer.
                _SEQ_CACHE.pop(str(events), None)
            if finish_run(run_id, status, summary=summary):
                closed += 1
        if closed:
            log.info(
                "run journal: closed %d orphaned run%s as %s",
                closed,
                "" if closed == 1 else "s",
                status,
            )
        return closed
    except Exception:  # noqa: BLE001 - startup recovery must never raise
        log.warning("run journal: finish_orphan_runs failed", exc_info=True)
        return 0


def delete_card_journal(task_id: str) -> bool:
    """Delete every journal directory stored for a card.

    The card's journal lives under ``STATE_ROOT/runs/<slug(task_id)>/`` with one
    subdirectory per session, so the whole tree is removed.  Returns ``True``
    when something was removed, ``False`` when the card had no journal.  Best
    effort: an ``OSError`` is logged and reported as ``False``.
    """
    raw = str(task_id or "").strip()
    if not raw:
        return False
    target = _runs_root() / _slug(raw, "task")
    try:
        if not target.is_dir():
            return False
        shutil.rmtree(target)
    except FileNotFoundError:
        return False
    except OSError:
        log.warning(
            "run journal: could not delete journal for task %s", task_id, exc_info=True
        )
        return False
    return True


def has_approved_plan(task_id: str) -> bool:
    """Return True when the card's run journal contains an ``implement`` run.

    Plan approval is derived from the append-only journal (no extra label is
    introduced). Any journal failure is treated as "not approved" so the card
    stays safely plan-only.
    """
    try:
        return any(
            str(run.get("kind") or "") == "implement" for run in list_runs(task_id)
        )
    except Exception:  # noqa: BLE001 - approval check must never break a run
        log.warning(
            "run journal: has_approved_plan failed for task %s", task_id, exc_info=True
        )
        return False


__all__ = [
    "start_run",
    "append",
    "finish_run",
    "list_runs",
    "unfinished_runs",
    "finish_orphan_runs",
    "read_events",
    "delete_card_journal",
    "has_approved_plan",
    "clean_run_label",
]
