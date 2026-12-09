"""Live run/subagent activity and transcript readers for the native board.

The public surface is intentionally small:

- ``build_activity(card_id, session_id, agent_name, task_id=None)``
- ``read_transcript(card_id, node_id, agent_name, after=0, limit=200, task_id=None, tail=False)``

OpenCode is the live runtime: sessions and parts come from its persistent
SQLite store, opened strictly read-only. Claude and agy use their JSONL
transcripts. Provider failures degrade to an empty root node instead of a 500.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from belphegor import run_events

try:  # The in-memory live transcript store is provided by a sibling module.
    from belphegor.live_transcript import STORE
except Exception:  # noqa: BLE001 - absent module must never break transcript reads
    STORE = None  # type: ignore[assignment]

log = logging.getLogger("bridge.activity")

MAX_NODES = 200
MAX_ENTRY_TEXT = 8000
MAX_ENTRY_SUMMARY = 240
DEFAULT_LIMIT = 200
MAX_LIMIT = 500
# OpenCode rewrites session_part rows in place (same rowid, later
# time_updated). Re-scan a small time window so same-millisecond writes are
# not missed; the client upserts by seq, so overlap is harmless.
UPDATE_OVERLAP_MS = 5000
_SAFE_NODE_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Only session_* columns are ever selected from OpenCode's store. Account,
# credential and control tables are never touched.
_OC_SESSION_COLUMNS = (
    "id, parent_id, title, agent, model, cost, "
    "tokens_input, tokens_output, tokens_cache_read, tokens_cache_write, "
    "time_created, time_updated, time_busy, time_idle, idle_outcome"
)


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def _iso(ts: Any) -> str | None:
    if ts is None:
        return None
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return str(ts) if isinstance(ts, str) and ts.strip() else None
    # OpenCode timestamps are milliseconds; accept seconds too.
    if value > 10_000_000_000:
        value /= 1000.0
    try:
        return (
            datetime.fromtimestamp(value, tz=timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
    except (OSError, OverflowError, ValueError):
        return None


def _iso_from_any(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return _iso(value)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clip(text: Any, limit: int) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        try:
            text = json.dumps(text, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _first_line(text: str, limit: int = MAX_ENTRY_SUMMARY) -> str:
    for line in str(text or "").splitlines():
        if line.strip():
            return _clip(line.strip(), limit)
    return ""


def _entry(
    seq: int,
    ts: Any,
    role: str,
    kind: str,
    text: Any,
    *,
    tool: str | None = None,
    status: str | None = None,
    summary: str | None = None,
    key: str | None = None,
) -> dict:
    return {
        "seq": int(seq),
        "key": str(key) if key is not None else str(int(seq)),
        "ts": _iso_from_any(ts),
        "role": role,
        "kind": kind,
        "tool": tool,
        "status": status,
        "text": _clip(text, MAX_ENTRY_TEXT),
        "summary": _clip(summary if summary is not None else _first_line(str(text or "")), MAX_ENTRY_SUMMARY),
        "live": False,
    }


def _state_root() -> Path:
    try:
        from belphegor import runtime

        return Path(runtime.STATE_ROOT)
    except Exception:  # noqa: BLE001
        return Path(
            os.environ.get("BELPHEGOR_STATE_ROOT")
            or "~/.local/share/belphegor"
        ).expanduser()


def _logs_dir() -> Path:
    try:
        from belphegor import runtime

        return Path(runtime.LOGS_DIR)
    except Exception:  # noqa: BLE001
        return _state_root() / "logs"


def _active_jobs() -> dict[str, str]:
    # Journal-aware liveness: a card with an unfinished run entry still counts
    # as active even when the process-local map lost the entry (restart/race).
    try:
        from belphegor import liveness

        return liveness.active_kinds()
    except Exception:  # noqa: BLE001 - fall back to the raw map
        try:
            from belphegor import runtime

            return runtime.active_jobs()
        except Exception:  # noqa: BLE001
            return {}


def _safe_node_id(node_id: str | None) -> str | None:
    value = str(node_id or "").strip()
    if not value or not _SAFE_NODE_RE.match(value):
        return None
    return value


def _empty_root(
    card_id: str,
    session_id: str | None,
    agent_name: str,
    *,
    available: bool = False,
    state: str = "unknown",
) -> dict:
    node_id = session_id or "main"
    return {
        "id": node_id,
        "parent_id": None,
        "name": f"{agent_name or 'agent'} main session",
        "kind": "main",
        "state": state,
        "model": None,
        "started_at": None,
        "ended_at": None,
        "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
        "cost_usd": None,
        "has_transcript": False,
        "available": available,
        "run_id": None,
    }


# ---------------------------------------------------------------------------
# OpenCode (SQLite, read-only)
# ---------------------------------------------------------------------------


def _opencode_db_path() -> Path:
    raw = (
        os.environ.get("BELPHEGOR_OPENCODE_DB")
        or "~/.local/share/opencode/opencode.db"
    )
    return Path(raw).expanduser()


def _connect_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=1")
        return conn
    except sqlite3.Error:
        return None


def _oc_rows(conn: sqlite3.Connection, ids: list[str]) -> dict[str, sqlite3.Row]:
    if not ids:
        return {}
    out: dict[str, sqlite3.Row] = {}
    # Batch to stay under SQLite's variable limit.
    for start in range(0, len(ids), 100):
        batch = ids[start : start + 100]
        placeholders = ",".join("?" for _ in batch)
        try:
            rows = conn.execute(
                f"SELECT {_OC_SESSION_COLUMNS} FROM session_v2 WHERE id IN ({placeholders})",
                batch,
            ).fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            out[str(row["id"])] = row
    return out


def _oc_descendant_rows(conn: sqlite3.Connection, root_id: str) -> list[sqlite3.Row]:
    """Breadth-first walk of ``session_v2.parent_id`` starting at *root_id*."""
    rows = _oc_rows(conn, [root_id])
    if root_id not in rows:
        return []
    ordered: list[sqlite3.Row] = [rows[root_id]]
    frontier = [root_id]
    seen = {root_id}
    while frontier and len(ordered) < MAX_NODES:
        children: list[str] = []
        for start in range(0, len(frontier), 100):
            batch = frontier[start : start + 100]
            placeholders = ",".join("?" for _ in batch)
            try:
                found = conn.execute(
                    f"SELECT id FROM session_v2 WHERE parent_id IN ({placeholders})",
                    batch,
                ).fetchall()
            except sqlite3.Error:
                continue
            for row in found:
                cid = str(row["id"])
                if cid not in seen and len(seen) < MAX_NODES:
                    seen.add(cid)
                    children.append(cid)
        if not children:
            break
        child_rows = _oc_rows(conn, children)
        for cid in children:
            row = child_rows.get(cid)
            if row is not None:
                ordered.append(row)
        frontier = children
    return ordered


def _oc_model_label(raw: Any) -> str | None:
    if not raw:
        return None
    if isinstance(raw, dict):
        model_id = raw.get("id") or raw.get("modelID")
        provider = raw.get("providerID") or raw.get("provider")
        if model_id:
            return f"{provider}/{model_id}" if provider and "/" not in str(model_id) else str(model_id)
        return None
    text = str(raw).strip()
    if text.startswith("{"):
        try:
            return _oc_model_label(json.loads(text))
        except (json.JSONDecodeError, TypeError):
            return None
    return text or None


def _oc_terminal_state(row: sqlite3.Row) -> str:
    outcome = str(row["idle_outcome"] or "").strip().lower()
    if outcome in ("succeeded", "success", "completed", "done", "ok"):
        return "completed"
    if outcome in ("failed", "error", "errored"):
        return "failed"
    if outcome in ("cancelled", "canceled", "aborted", "interrupted"):
        return "cancelled"
    return "idle"


def _oc_state(row: sqlite3.Row, *, root: bool, active: bool) -> str:
    # The card's active job is the authoritative liveness signal: without it
    # stale time_busy/time_idle values (resumed sessions, force-stopped
    # children) must never be reported as "running".
    if not active:
        return _oc_terminal_state(row)
    if root:
        return "running"
    if row["time_idle"] is None or _int(row["time_busy"]) > _int(row["time_idle"]):
        return "running"
    return _oc_terminal_state(row)


def _oc_node(row: sqlite3.Row, root_id: str, active: bool) -> dict:
    is_root = str(row["id"]) == root_id
    state = _oc_state(row, root=is_root, active=active)
    return {
        "id": str(row["id"]),
        "parent_id": None if is_root else (str(row["parent_id"]) if row["parent_id"] else None),
        "name": str(row["title"] or row["agent"] or f"session {str(row['id'])[:8]}"),
        "kind": "main" if is_root else "subagent",
        "state": state,
        "model": _oc_model_label(row["model"]),
        "started_at": _iso(row["time_created"]),
        "ended_at": None if state == "running" else _iso(row["time_idle"]),
        "tokens": {
            "input": _int(row["tokens_input"]),
            "output": _int(row["tokens_output"]),
            "cache_read": _int(row["tokens_cache_read"]),
            "cache_write": _int(row["tokens_cache_write"]),
        },
        "cost_usd": _float(row["cost"]),
        "has_transcript": True,
        "available": True,
    }


def _oc_session_live(conn: sqlite3.Connection, session_id: str) -> bool:
    """Whether one OpenCode session is still generating output.

    Purely node-level: no card/job gate, so a finished child stays finished
    even while its parent run is active.
    """
    rows = _oc_rows(conn, [session_id])
    row = rows.get(session_id)
    if row is None:
        return False
    return row["time_idle"] is None or _int(row["time_busy"]) > _int(row["time_idle"])


def _oc_build(card_id: str, session_id: str | None, agent_name: str, task_id: str | None) -> tuple[list[dict], bool]:
    active = bool(task_id and _active_jobs().get(task_id))
    conn = _connect_ro(_opencode_db_path())
    if conn is None:
        return [], False
    try:
        if not session_id:
            return [], False
        rows = _oc_descendant_rows(conn, session_id)
        if not rows:
            return [], False
        return [_oc_node(row, session_id, active) for row in rows], True
    except sqlite3.Error:
        log.warning("activity: opencode query failed", exc_info=True)
        return [], False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Claude Code (JSONL transcripts)
# ---------------------------------------------------------------------------


def _claude_agent():
    from providers.claude import ClaudeAgent

    return ClaudeAgent(claude_bin="claude", state_root=_state_root())


def _claude_main_files(session_id: str, task_id: str | None) -> list[Path]:
    files: list[Path] = []
    primary = _logs_dir() / f"{session_id}.jsonl"
    if primary.is_file():
        files.append(primary)
    try:
        agent = _claude_agent()
        for path in agent._transcript_files(session_id, _logs_dir(), task_id=task_id):
            if path.is_file() and path not in files:
                files.append(path)
    except Exception:  # noqa: BLE001
        pass
    return files


def _claude_subagent_files(session_id: str, task_id: str | None) -> list[Path]:
    try:
        return [p for p in _claude_agent()._subagent_transcript_files(session_id, task_id=task_id) if p.is_file()]
    except Exception:  # noqa: BLE001
        return []


def _jsonl_objects(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                value = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(value, dict):
                out.append(value)
    except OSError:
        pass
    return out


def _claude_child_name(path: Path, objects: list[dict]) -> str:
    for obj in objects:
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return _clip(content.strip().splitlines()[0], 80)
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                    return _clip(str(block["text"]).strip().splitlines()[0], 80)
    return path.stem


def _claude_usage(objects: list[dict]) -> tuple[dict, str | None]:
    tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    model = None
    for obj in objects:
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
        tokens["input"] += _int(usage.get("input_tokens"))
        tokens["output"] += _int(usage.get("output_tokens"))
        tokens["cache_read"] += _int(usage.get("cache_read_input_tokens"))
        tokens["cache_write"] += _int(usage.get("cache_creation_input_tokens"))
        if message.get("model"):
            model = str(message["model"])
    return tokens, model


def _claude_state(objects: list[dict], *, active: bool) -> str:
    if active:
        return "running"
    for obj in reversed(objects):
        if obj.get("type") == "result":
            return "failed" if obj.get("is_error") else "completed"
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        if message.get("stop_reason") in ("end_turn", "stop_sequence"):
            return "completed"
    return "idle"


def _claude_node(
    node_id: str,
    objects: list[dict],
    *,
    parent_id: str | None,
    name: str,
    kind: str,
    active: bool,
    path: Path,
) -> dict:
    tokens, model = _claude_usage(objects)
    started = objects[0].get("timestamp") if objects else None
    ended = objects[-1].get("timestamp") if objects else None
    if not started or not ended:
        try:
            mtime = path.stat().st_mtime
            started = started or _iso(mtime)
            ended = ended or _iso(mtime)
        except OSError:
            pass
    return {
        "id": node_id,
        "parent_id": parent_id,
        "name": name,
        "kind": kind,
        "state": _claude_state(objects, active=active),
        "model": model,
        "started_at": _iso_from_any(started),
        "ended_at": _iso_from_any(ended),
        "tokens": tokens,
        "cost_usd": None,
        "has_transcript": True,
        "available": True,
    }


def _claude_build(card_id: str, session_id: str | None, agent_name: str, task_id: str | None) -> tuple[list[dict], bool]:
    if not session_id:
        return [], False
    active = bool(task_id and _active_jobs().get(task_id))
    main_files = _claude_main_files(session_id, task_id)
    main_objects = _jsonl_objects(main_files[0]) if main_files else []
    nodes = [
        _claude_node(
            session_id,
            main_objects,
            parent_id=None,
            name=(main_objects and _claude_child_name(main_files[0], main_objects)) or "main session",
            kind="main",
            active=active,
            path=main_files[0] if main_files else _logs_dir() / f"{session_id}.jsonl",
        )
    ]
    if not main_files:
        nodes[0]["has_transcript"] = False
        nodes[0]["available"] = False
    for path in _claude_subagent_files(session_id, task_id):
        objects = _jsonl_objects(path)
        nodes.append(
            _claude_node(
                path.stem,
                objects,
                parent_id=session_id,
                name=_claude_child_name(path, objects),
                kind="subagent",
                active=active,
                path=path,
            )
        )
    return nodes, bool(main_files)


# ---------------------------------------------------------------------------
# agy (best effort)
# ---------------------------------------------------------------------------


def _agy_agent():
    from providers.agy import AgyAgent

    return AgyAgent


def _agy_transcript(session_id: str | None) -> Path | None:
    if not session_id:
        return None
    try:
        cls = _agy_agent()
        return cls._transcript_path(session_id)
    except Exception:  # noqa: BLE001
        return None


def _agy_usage(path: Path | None) -> tuple[dict, str | None]:
    tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    model = None
    if path is None:
        return tokens, model
    try:
        cls = _agy_agent()
        by_model = cls._usage_from_transcript(path)
    except Exception:  # noqa: BLE001
        return tokens, model
    total_input = total_output = total_read = total_write = 0
    for name, usage in (by_model or {}).items():
        model = model or name
        total_input += _int(getattr(usage, "input_tokens", 0))
        total_output += _int(getattr(usage, "output_tokens", 0))
        total_read += _int(getattr(usage, "cache_read_tokens", 0))
        total_write += _int(getattr(usage, "cache_write_tokens", 0))
    tokens.update(input=total_input, output=total_output, cache_read=total_read, cache_write=total_write)
    return tokens, model


def _agy_discovered_children(session_id: str, task_id: str | None) -> list[dict]:
    """Return best-effort child descriptors from stream events and transcripts."""
    found: dict[str, dict] = {}
    log_file = _logs_dir() / f"{session_id}.jsonl"
    for obj in _jsonl_objects(log_file):
        if obj.get("event") != "step_update":
            continue
        step = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
        step_type = str(step.get("step_type") or "").lower()
        tool_name = str(step.get("tool_name") or "").lower()
        if step_type == "subagent":
            subs = (step.get("subagent_info") or {}).get("subagents") or []
            for sub in subs if isinstance(subs, list) else []:
                if not isinstance(sub, dict):
                    continue
                cid = str(sub.get("conversation_id") or "").strip()
                if not cid:
                    continue
                role = str(sub.get("role") or sub.get("type_name") or "subagent").strip()
                ttype = str(sub.get("type_name") or "").strip()
                found[cid] = {
                    "id": cid,
                    "name": role + (f" ({ttype})" if ttype and ttype.lower() not in role.lower() else ""),
                }
        elif step_type == "tool" and tool_name in ("invoke_subagent", "swarm"):
            info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
            params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
            cid = str(params.get("conversation_id") or info.get("conversation_id") or "").strip()
            if cid:
                found.setdefault(cid, {"id": cid, "name": f"{tool_name} {cid[:8]}"})
    parent = _agy_transcript(session_id)
    if parent is not None:
        try:
            cls = _agy_agent()
            for cid, name, _path in cls._discover_child_agents_in_transcript(parent):
                found.setdefault(cid, {"id": cid, "name": name})
        except Exception:  # noqa: BLE001
            pass
    return list(found.values())


def _agy_node(
    node_id: str,
    *,
    parent_id: str | None,
    name: str,
    kind: str,
    active: bool,
) -> dict:
    path = _agy_transcript(node_id)
    tokens, model = _agy_usage(path)
    started = ended = None
    state = "running" if active else "idle"
    if path is not None:
        try:
            started = _iso(path.stat().st_ctime)
            ended = _iso(path.stat().st_mtime)
        except OSError:
            pass
    return {
        "id": node_id,
        "parent_id": parent_id,
        "name": name,
        "kind": kind,
        "state": state,
        "model": model,
        "started_at": started,
        "ended_at": ended,
        "tokens": tokens,
        "cost_usd": None,
        "has_transcript": path is not None,
        "available": path is not None,
    }


def _agy_build(card_id: str, session_id: str | None, agent_name: str, task_id: str | None) -> tuple[list[dict], bool]:
    if not session_id:
        return [], False
    active = bool(task_id and _active_jobs().get(task_id))
    main = _agy_node(session_id, parent_id=None, name="main session", kind="main", active=active)
    nodes = [main]
    for child in _agy_discovered_children(session_id, task_id):
        nodes.append(
            _agy_node(
                child["id"],
                parent_id=session_id,
                name=child.get("name") or "subagent",
                kind="subagent",
                active=active,
            )
        )
    return nodes, main["has_transcript"]


# ---------------------------------------------------------------------------
# Run attribution
# ---------------------------------------------------------------------------

# Journal writes land just after a session is created, so a subagent can
# legitimately start a few seconds before the recorded run window opens. This
# slack is a fallback only: containment in a run window always wins.
_RUN_START_SLACK = 5.0
# Same staleness bound as ``belphegor/liveness.py``: an unfinished run older
# than ``RUN_TIMEOUT + grace`` can no longer be live.
_STALE_GRACE_SECONDS = 300.0
_DEFAULT_RUN_TIMEOUT = 3600.0
_EPOCH_MS_THRESHOLD = 10_000_000_000


def _epoch(value: Any) -> float | None:
    """Parse an ISO-8601 string or numeric epoch into epoch seconds (UTC).

    Accepts ``...Z`` and numeric offsets, treats naive ISO as UTC, and reads
    bare numbers as seconds (or milliseconds when the value is large).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _epoch_number(float(value))
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return _epoch_number(float(text))
    except ValueError:
        pass
    iso = text[:-1] + "+00:00" if text[-1:] in ("Z", "z") else text
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.timestamp()
    except (OSError, OverflowError, ValueError):
        return None


def _epoch_number(value: float) -> float | None:
    if value != value or value in (float("inf"), float("-inf")):  # NaN/inf
        return None
    if abs(value) > _EPOCH_MS_THRESHOLD:
        value /= 1000.0
    return value


def _run_timeout() -> float:
    """Return ``runtime.RUN_TIMEOUT`` defensively (no hard import cycle)."""
    try:
        from belphegor import runtime

        return float(runtime.RUN_TIMEOUT)
    except Exception:  # noqa: BLE001 - activity works while config loads
        return _DEFAULT_RUN_TIMEOUT


def _run_stalled(run: dict, now: float | None = None) -> bool:
    """True when an unfinished run is too old to still be live.

    A run summary may carry the journal's own ``stalled`` flag; recompute it
    defensively so hand-built summaries and older payloads behave the same.
    """
    if not isinstance(run, dict):
        return False
    if run.get("stalled"):
        return True
    if run.get("ended_ts") is not None or run.get("ended_at") is not None:
        return False
    started = _epoch(run.get("started_ts"))
    if started is None:
        started = _epoch(run.get("started_at"))
    if started is None:
        return False
    moment = time.time() if now is None else now
    return started < moment - (_run_timeout() + _STALE_GRACE_SECONDS)


def _run_windows(runs: list[dict] | None) -> list[dict]:
    """Build ascending start/end windows from run-journal summaries.

    A stalled unfinished run is not live: its window is bounded at the point it
    went stale so a dead run can never swallow children of a later run.
    """
    windows: list[dict] = []
    now = time.time()
    for run in runs or []:
        if not isinstance(run, dict):
            continue
        started = _epoch(run.get("started_ts"))
        if started is None:
            started = _epoch(run.get("started_at"))
        if started is None:
            continue
        ended = _epoch(run.get("ended_ts"))
        if ended is None:
            ended = _epoch(run.get("ended_at"))
        stalled = _run_stalled(run, now)
        if ended is None and stalled:
            ended = started + _run_timeout() + _STALE_GRACE_SECONDS
        windows.append(
            {
                "run_id": run.get("run_id"),
                "started": started,
                "ended": ended,
                "stalled": stalled,
                "interrupted": bool(run.get("interrupted")),
            }
        )
    windows.sort(key=lambda window: window["started"])
    return windows


def _node_timestamp(node: dict) -> float | None:
    ts = _epoch(node.get("started_at"))
    if ts is None:
        ts = _epoch(node.get("ended_at"))
    return ts


def _window_contains(ts: float, window: dict, windows: list[dict], index: int) -> bool:
    """Strict containment: no start slack, the window's own bounds apply."""
    if ts < window["started"]:
        return False
    if window["ended"] is not None:
        return ts <= window["ended"]
    # An unfinished run is clamped to the next run's start so it cannot swallow
    # children that belong to a later run. Only the newest run stays open-ended.
    if index + 1 < len(windows):
        return ts < windows[index + 1]["started"]
    return True


def _in_run_window(ts: float, window: dict, windows: list[dict], index: int) -> bool:
    """Slack-tolerant containment, used only when no window contains *ts*."""
    if ts < window["started"] - _RUN_START_SLACK:
        return False
    if window["ended"] is not None:
        return ts <= window["ended"]
    # An unfinished run is clamped to the next run's start so it cannot swallow
    # children that belong to a later run. Only the newest run stays open-ended.
    if index + 1 < len(windows):
        return ts < windows[index + 1]["started"]
    return True


def _attribute_runs(nodes: list[dict], runs: list[dict] | None) -> list[dict]:
    """Attach the originating ``run_id`` to every activity node.

    Root nodes (``kind == "main"`` or no parent) always stay ``None`` because
    they represent the card's shared, resumed session. Subagent nodes are
    matched by start (falling back to end) time against the journal's ascending
    run windows.

    Containment wins: a timestamp inside a run's own window belongs to that
    run (overlaps keep the later start). The 5 s journal start slack is only a
    fallback for a child that precedes every containing window, and then the
    window with the nearest start owns it — never simply the latest one, which
    would pull a child of an earlier run forward into the following run.
    """
    for node in nodes:
        if isinstance(node, dict):
            node["run_id"] = None
    windows = _run_windows(runs)
    if not windows:
        return nodes
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if node.get("kind") == "main" or node.get("parent_id") is None:
            continue
        ts = _node_timestamp(node)
        if ts is None:
            continue
        matched = None
        for index, window in enumerate(windows):
            if _window_contains(ts, window, windows, index):
                matched = window
        if matched is None:
            nearest = None
            for index, window in enumerate(windows):
                if not _in_run_window(ts, window, windows, index):
                    continue
                distance = abs(ts - window["started"])
                if nearest is None or distance <= nearest[0]:
                    nearest = (distance, window)
            if nearest is not None:
                matched = nearest[1]
        if matched is not None:
            node["run_id"] = matched["run_id"]
    return nodes


def _run_end_iso(run: dict, node: dict) -> str | None:
    """The terminal timestamp to stamp on a node of a closed run."""
    ended = run.get("ended_ts")
    if ended is not None:
        iso = _iso(ended)
        if iso:
            return iso
    iso = _iso_from_any(run.get("ended_at"))
    if iso:
        return iso
    return node.get("ended_at") or node.get("started_at")


def _settle_nodes(nodes: list[dict], runs: list[dict] | None) -> list[dict]:
    """Terminalize nodes that can no longer be live.

    Providers leave rows in a running state after their run closed: an opencode
    child killed by an interrupt keeps ``time_idle = NULL`` forever, and
    claude/agy nodes look live while the card has an active job. A node
    attributed to a closed run (finished, or unfinished but stalled) must not
    render as running while a later run is live: it becomes ``cancelled`` when
    its run was interrupted and ``idle`` otherwise, stamped with that run's end.

    The provider's idle fallback gets the same treatment: once the card is no
    longer active an opencode child without a recorded outcome reports plain
    ``"idle"`` with no end stamp, which hides the fact that its run was
    interrupted. Such a node is upgraded to ``cancelled`` (only when nothing
    recorded that it finished), while a recorded outcome stays authoritative.
    """
    summaries: dict[str, dict] = {}
    for run in runs or []:
        if not isinstance(run, dict):
            continue
        rid = str(run.get("run_id") or "")
        if rid and rid not in summaries:
            summaries[rid] = run
    if not summaries:
        return nodes
    now = time.time()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        state = node.get("state")
        run = summaries.get(str(node.get("run_id") or ""))
        if run is None:
            # Unattributed (shared root session or pre-journal node): the
            # card-level active logic already decided its state.
            continue
        if state not in ("running", "idle"):
            continue
        if run.get("ended_ts") is None and run.get("ended_at") is None:
            if not _run_stalled(run, now):
                # The run is still live; a running node may legitimately stay so.
                continue
        if state == "running":
            node["state"] = "cancelled" if run.get("interrupted") else "idle"
            node["ended_at"] = _run_end_iso(run, node)
        elif run.get("interrupted") and not node.get("ended_at"):
            node["state"] = "cancelled"
            node["ended_at"] = _run_end_iso(run, node)
    return nodes


# ---------------------------------------------------------------------------
# Public activity API
# ---------------------------------------------------------------------------


def _normalize_agent(agent_name: str | None) -> str:
    return str(agent_name or "").strip().lower()


def build_activity(
    card_id: str,
    session_id: str | None,
    agent_name: str,
    task_id: str | None = None,
) -> dict:
    """Return the run history and agent tree for one card."""
    runs: list[dict] = []
    try:
        if task_id:
            runs = run_events.list_runs(task_id)
    except Exception:  # noqa: BLE001
        runs = []

    agent = _normalize_agent(agent_name)
    nodes: list[dict] = []
    available = False
    try:
        if agent == "opencode":
            nodes, available = _oc_build(card_id, session_id, agent, task_id)
        elif agent == "claude":
            nodes, available = _claude_build(card_id, session_id, agent, task_id)
        elif agent == "agy":
            nodes, available = _agy_build(card_id, session_id, agent, task_id)
    except Exception:  # noqa: BLE001 - activity must never 500
        log.warning("activity: %s provider failed for card %s", agent or "unknown", card_id, exc_info=True)
        nodes, available = [], False

    _attribute_runs(nodes, runs)
    _settle_nodes(nodes, runs)

    if not nodes:
        root = _empty_root(card_id, session_id, agent_name, available=False)
        return {"card_id": card_id, "runs": runs, "nodes": [root], "available": False}

    # Merge runtime/job state into the latest run and the root node.
    active = bool(task_id and _active_jobs().get(task_id))
    if runs:
        latest = runs[0]
        # A stalled run is not live: never force its recorded status to
        # "running" just because the card still looks active.
        stalled = _run_stalled(latest)
        if active and not stalled and latest.get("status") not in ("failed", "cancelled"):
            latest["status"] = "running"
        elif (
            not stalled
            and nodes
            and nodes[0].get("state") == "running"
            and latest.get("status") in ("running", None)
        ):
            latest["status"] = "running"
    if nodes and active:
        root = nodes[0]
        if root.get("state") not in ("completed", "failed", "cancelled"):
            root["state"] = "running"

    return {"card_id": card_id, "runs": runs, "nodes": nodes, "available": available}


# ---------------------------------------------------------------------------
# Live (in-memory) transcript merge
# ---------------------------------------------------------------------------


def live_store():
    """Return the live transcript store, or ``None`` when it is unavailable."""
    return STORE


def _store_is_live(node_id: str) -> bool:
    store = live_store()
    if store is None:
        return False
    try:
        return bool(store.is_live(node_id))
    except Exception:  # noqa: BLE001 - liveness is best effort
        return False


def _live_entry(item: dict) -> dict:
    """Normalize a live store entry to the transcript entry shape."""
    entry = dict(item)
    seq = _int(entry.get("seq"))
    entry["seq"] = seq
    entry["key"] = str(entry.get("key") or seq)
    entry["text"] = _clip(entry.get("text"), MAX_ENTRY_TEXT)
    summary = entry.get("summary")
    entry["summary"] = _clip(
        summary if summary is not None else _first_line(str(entry.get("text") or "")),
        MAX_ENTRY_SUMMARY,
    )
    entry["live"] = True
    return entry


# Providers whose live stream keys are unrelated to their persisted file keys,
# so a finished live row can duplicate the canonical row until a full refetch.
_DEDUPE_LIVE_AGENTS = frozenset({"claude", "agy"})


def _normalize_live_text(value: Any) -> str:
    """Collapse whitespace so equivalent streamed/file text compares equal."""
    return " ".join(str(value or "").split())


def _live_duplicates_canonical(
    entry: dict, canonical: list[dict], agent: str | None
) -> bool:
    """True when a live entry already exists as a canonical file row.

    Claude/agy live keys never match the persisted ``{agent}:{seq}`` keys, so
    compare by kind + normalized text instead: an exact match, or a canonical
    text that is a prefix of the (still growing) live text, means the file row
    already covers it. Entries whose kind/text do not match are kept, and an
    empty canonical text never suppresses a genuinely new live row.
    """
    if agent not in _DEDUPE_LIVE_AGENTS:
        return False
    live_text = _normalize_live_text(entry.get("text"))
    if not live_text:
        return False
    kind = str(entry.get("kind") or "")
    for stored in canonical:
        if str(stored.get("kind") or "") != kind:
            continue
        stored_text = _normalize_live_text(stored.get("text"))
        if not stored_text:
            continue
        if stored_text == live_text or live_text.startswith(stored_text):
            return True
    return False


def _merge_live(
    entries: list[dict], node_id: str, agent: str | None = None
) -> list[dict]:
    """Upsert in-memory live entries into a transcript page by stable ``key``.

    Live entries replace the stored row bearing the same ``key`` (the text is
    still growing), new keys are appended, and the result is ordered by
    ascending ``seq``. For Claude/agy a live row that already has an equivalent
    canonical file row is skipped (their keys differ). Without a live store the
    page is returned unchanged.
    """
    merged = [dict(entry) for entry in entries or [] if isinstance(entry, dict)]
    store = live_store()
    if store is None:
        return merged
    try:
        snapshot = store.snapshot(node_id) or []
    except Exception:  # noqa: BLE001 - never break a poll on live data
        log.debug("activity: live snapshot failed for %s", node_id, exc_info=True)
        return merged
    if not snapshot:
        return merged
    canonical = list(merged)
    index: dict[str, int] = {
        str(entry["key"]): pos for pos, entry in enumerate(merged) if entry.get("key")
    }
    for item in snapshot:
        if not isinstance(item, dict):
            continue
        entry = _live_entry(item)
        key = entry["key"]
        pos = index.get(key)
        if pos is not None:
            merged[pos] = entry
            continue
        if _live_duplicates_canonical(entry, canonical, agent):
            continue
        index[key] = len(merged)
        merged.append(entry)
    merged.sort(key=lambda entry: _int(entry.get("seq")))
    return merged


def _with_live(page: dict, node_id: str, agent: str | None = None) -> dict:
    """Attach merged live entries and the top-level ``live`` flag to a page.

    While a session is live the in-memory deltas are folded in so the UI can
    render text-by-text. Once the session has finished we prefer the canonical
    provider rows: live keys differ from the file-based keys (Claude/agy), so
    merging a lingering snapshot into a non-empty canonical page would show a
    duplicate row until the next full refetch. The lingering snapshot is still
    used when the provider has not flushed any rows yet.
    """
    live = _store_is_live(node_id)
    page["live"] = live
    entries = page.get("entries") or []
    if live or not entries:
        page["entries"] = _merge_live(entries, node_id, agent)
    return page


# ---------------------------------------------------------------------------
# Transcripts
# ---------------------------------------------------------------------------


def _empty_transcript(node_id: str, after: int) -> dict:
    return {
        "node_id": node_id,
        "entries": [],
        "next_cursor": max(0, _int(after)),
        "next_updated_at": None,
        "done": True,
        "available": False,
        "live": False,
    }


def _oc_transcript(
    node_id: str,
    after: int,
    limit: int,
    *,
    active: bool = False,
    root_session: str | None = None,
    tail: bool = False,
    updated_after: int | None = None,
) -> dict:
    conn = _connect_ro(_opencode_db_path())
    if conn is None:
        return _empty_transcript(node_id, after)
    try:
        try:
            exists = conn.execute("SELECT 1 FROM session_v2 WHERE id = ? LIMIT 1", (node_id,)).fetchone()
        except sqlite3.Error:
            exists = None
        if exists is None:
            return _empty_transcript(node_id, after)
        cursor = max(0, _int(after))
        has_more = False
        update_rows: list[sqlite3.Row] = []
        update_has_more = False
        next_updated_at: int | None = None
        if tail:
            # Open the newest page so a pinned/ended panel lands on the latest
            # output, then reverse to the ascending order the UI renders.
            rows = conn.execute(
                """
                SELECT sp.rowid AS rid, sp.ordinal, sp.type AS ptype, sp.call_id,
                       sp.data AS pdata, sp.time_created AS ptime,
                       sp.time_updated AS pupdated,
                       sm.id AS mid, sm.type AS mtype, sm.seq AS mseq
                  FROM session_part sp
                  JOIN session_message sm ON sm.id = sp.message_id
                 WHERE sp.session_id = ?
                 ORDER BY sp.rowid DESC
                 LIMIT ?
                """,
                (node_id, limit),
            ).fetchall()
            rows.reverse()
            next_updated_at = max((_int(row["pupdated"]) for row in rows), default=None)
        else:
            rows = conn.execute(
                """
                SELECT sp.rowid AS rid, sp.ordinal, sp.type AS ptype, sp.call_id,
                       sp.data AS pdata, sp.time_created AS ptime,
                       sp.time_updated AS pupdated,
                       sm.id AS mid, sm.type AS mtype, sm.seq AS mseq
                  FROM session_part sp
                  JOIN session_message sm ON sm.id = sp.message_id
                 WHERE sp.session_id = ? AND sp.rowid > ?
                 ORDER BY sp.rowid
                 LIMIT ?
                """,
                (node_id, cursor, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            if updated_after is not None:
                # Second bounded pass for rows rewritten in place. Restricting
                # rowid <= cursor keeps updates from advancing the forward
                # cursor or skipping unread history.
                update_rows = conn.execute(
                    """
                    SELECT sp.rowid AS rid, sp.ordinal, sp.type AS ptype, sp.call_id,
                           sp.data AS pdata, sp.time_created AS ptime,
                           sp.time_updated AS pupdated,
                           sm.id AS mid, sm.type AS mtype, sm.seq AS mseq
                      FROM session_part sp
                      JOIN session_message sm ON sm.id = sp.message_id
                     WHERE sp.session_id = ? AND sp.rowid <= ? AND sp.time_updated >= ?
                     ORDER BY sp.time_updated, sp.rowid
                     LIMIT ?
                    """,
                    (node_id, cursor, max(0, updated_after - UPDATE_OVERLAP_MS), limit + 1),
                ).fetchall()
                update_has_more = len(update_rows) > limit
                update_rows = update_rows[:limit]
            scanned = list(rows) + list(update_rows)
            if scanned:
                next_updated_at = max(_int(row["pupdated"]) for row in scanned)
            else:
                next_updated_at = updated_after if updated_after is not None else None
        # Merge by rowid, forward rows winning on (theoretically impossible)
        # collision, then emit in ascending rowid order.
        merged: dict[int, sqlite3.Row] = {}
        for row in update_rows:
            merged[_int(row["rid"])] = row
        for row in rows:
            merged[_int(row["rid"])] = row
        ordered = [merged[rid] for rid in sorted(merged)]
        entries: list[dict] = []
        seen: set[int] = set()
        for row in ordered:
            rid = _int(row["rid"])
            if rid in seen:
                continue
            seen.add(rid)
            data = _parse_part(row["pdata"])
            ptype = str(row["ptype"] or data.get("type") or "").strip().lower()
            if ptype not in ("text", "reasoning", "tool"):
                continue
            key = f"{row['mid']}:{row['ordinal']}"
            ts = _iso(row["ptime"])
            if ptype == "tool":
                state = data.get("state") if isinstance(data.get("state"), dict) else {}
                tool = str(data.get("name") or data.get("tool") or "tool")
                status = str(state.get("status") or "").strip() or None
                text = _tool_state_text(state)
                summary = f"{tool}: {_tool_input_hint(state.get('input'))}" if state.get("input") else tool
                entries.append(
                    _entry(
                        rid, ts, "tool", "tool", text, tool=tool, status=status, summary=summary, key=key
                    )
                )
            else:
                text = data.get("text") or data.get("content") or ""
                role = "assistant"
                entries.append(_entry(rid, ts, role, ptype, text, key=key))
        # A live card job keeps the root running, but each child keeps its own
        # liveness so an already-finished subagent can still report done=True.
        running = bool(active) and (
            node_id == root_session or _oc_session_live(conn, node_id)
        )
        if tail:
            # Resume forward polling after the newest visible entry.
            next_cursor = entries[-1]["seq"] if entries else cursor
            return {
                "node_id": node_id,
                "entries": entries,
                "next_cursor": next_cursor,
                "next_updated_at": next_updated_at,
                "done": not running,
                "available": True,
            }
        next_cursor = _int(rows[min(limit, len(rows)) - 1]["rid"]) if rows else cursor
        return {
            "node_id": node_id,
            "entries": entries,
            "next_cursor": next_cursor,
            "next_updated_at": next_updated_at,
            "done": (not has_more) and (not update_has_more) and not running,
            "available": True,
        }
    except sqlite3.Error:
        log.warning("activity: opencode transcript query failed", exc_info=True)
        return _empty_transcript(node_id, after)
    finally:
        conn.close()


def _parse_part(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _tool_state_text(state: dict) -> str:
    content = state.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        if parts:
            return "\n".join(parts)
    output = state.get("output")
    if isinstance(output, str) and output:
        return output
    if isinstance(output, (dict, list)):
        return json.dumps(output, ensure_ascii=False)
    inp = state.get("input")
    if isinstance(inp, (dict, list)):
        return json.dumps(inp, ensure_ascii=False)
    return str(inp or "")


def _tool_input_hint(inp: Any) -> str:
    if isinstance(inp, dict):
        for key in ("description", "command", "filePath", "file_path", "path", "pattern", "url", "prompt"):
            if inp.get(key):
                return _clip(str(inp[key]).replace("\n", " "), 120)
        return _clip(json.dumps(inp, ensure_ascii=False), 120)
    return _clip(str(inp or ""), 120)


def _claude_transcript_file(node_id: str, session_id: str | None, task_id: str | None) -> Path | None:
    if not _SAFE_NODE_RE.match(node_id):
        return None
    main_session = session_id or node_id
    files = _claude_main_files(main_session, task_id)
    for path in files:
        if node_id == main_session or path.stem == node_id:
            return path
    for path in _claude_subagent_files(session_id or "", task_id):
        if path.stem == node_id:
            return path
    # Subagent transcripts live under project/<session>/subagents/. When the
    # caller did not pass a session id, search the known project roots.
    if not session_id:
        roots = [Path("~/.claude/projects").expanduser(), _state_root() / "state"]
        for base in roots:
            if not base.is_dir():
                continue
            for pattern in (f"*/subagents/{node_id}.jsonl", f"*/**/subagents/{node_id}.jsonl"):
                try:
                    found = next((p for p in base.glob(pattern) if p.is_file()), None)
                except OSError:
                    found = None
                if found is not None:
                    return found
    # Direct path in the log dir is the safest fallback.
    candidate = _logs_dir() / f"{node_id}.jsonl"
    return candidate if candidate.is_file() else None


def _claude_entries(path: Path, cursor: int):
    """Yield transcript entries from *path* with ``seq > cursor`` in file order."""
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line_no, raw in enumerate(fh, 1):
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            role = str(message.get("role") or obj.get("type") or "assistant")
            content = message.get("content")
            blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if content else [])
            ts = obj.get("timestamp")
            for idx, block in enumerate(blocks):
                if not isinstance(block, dict):
                    continue
                seq = line_no * 1000 + idx
                if seq <= cursor:
                    continue
                kind = str(block.get("type") or "").lower()
                if kind == "text" and block.get("text"):
                    yield _entry(seq, ts, role, "text", block["text"], key=f"claude:{seq}")
                elif kind == "tool_use":
                    tool = str(block.get("name") or "tool")
                    summary = f"{tool}: {_tool_input_hint(block.get('input'))}"
                    yield _entry(
                        seq,
                        ts,
                        "assistant",
                        "tool",
                        block.get("input"),
                        tool=tool,
                        status="running",
                        summary=summary,
                        key=f"claude:{seq}",
                    )
                elif kind == "tool_result":
                    text = block.get("content")
                    status = "error" if block.get("is_error") else "completed"
                    yield _entry(
                        seq, ts, "tool", "tool", text, status=status, summary="tool result", key=f"claude:{seq}"
                    )


def _claude_transcript(
    node_id: str,
    session_id: str | None,
    task_id: str | None,
    after: int,
    limit: int,
    *,
    tail: bool = False,
) -> dict:
    path = _claude_transcript_file(node_id, session_id, task_id)
    if path is None:
        return _empty_transcript(node_id, after)
    cursor = max(0, _int(after))
    running = bool(task_id and _active_jobs().get(task_id))
    try:
        if tail:
            # Keep only the newest entries; the deque caps memory on big files.
            recent: deque[dict] = deque(maxlen=limit)
            for entry in _claude_entries(path, cursor):
                recent.append(entry)
            visible = list(recent)
            return {
                "node_id": node_id,
                "entries": visible,
                "next_cursor": visible[-1]["seq"] if visible else cursor,
                "next_updated_at": None,
                "done": not running,
                "available": True,
            }
        entries: list[dict] = []
        has_more = False
        for entry in _claude_entries(path, cursor):
            if len(entries) >= limit:
                has_more = True
                break
            entries.append(entry)
    except OSError:
        return _empty_transcript(node_id, after)
    next_cursor = entries[-1]["seq"] if entries else cursor
    return {
        "node_id": node_id,
        "entries": entries,
        "next_cursor": next_cursor,
        "next_updated_at": None,
        "done": (not has_more) and not running,
        "available": True,
    }


def _agy_entries(path: Path, cursor: int):
    """Yield agy transcript entries older cursors skip, in file order."""
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line_no, raw in enumerate(fh, 1):
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            kind = str(obj.get("type") or "")
            ts = obj.get("timestamp") or obj.get("time_created")
            if kind == "PLANNER_RESPONSE":
                text = obj.get("content")
                if text:
                    seq = line_no * 1000
                    if seq > cursor:
                        yield _entry(seq, ts, "assistant", "text", text, key=f"agy:{seq}")
                for idx, call in enumerate(obj.get("tool_calls") or []):
                    if not isinstance(call, dict):
                        continue
                    seq = line_no * 1000 + idx + 1
                    if seq <= cursor:
                        continue
                    tool = str(call.get("name") or "tool")
                    args = call.get("args") if isinstance(call.get("args"), dict) else {}
                    yield _entry(
                        seq,
                        ts,
                        "tool",
                        "tool",
                        args,
                        tool=tool,
                        status="completed",
                        summary=f"{tool}: {_tool_input_hint(args)}",
                        key=f"agy:{seq}",
                    )
            elif kind in ("USER_REQUEST", "USER_MESSAGE") and obj.get("content"):
                seq = line_no * 1000
                if seq > cursor:
                    yield _entry(seq, ts, "user", "text", obj["content"], key=f"agy:{seq}")


def _agy_transcript_entries(node_id: str, after: int, limit: int, *, tail: bool = False) -> dict:
    path = _agy_transcript(node_id)
    if path is None:
        return _empty_transcript(node_id, after)
    cursor = max(0, _int(after))
    try:
        if tail:
            recent: deque[dict] = deque(maxlen=limit)
            for entry in _agy_entries(path, cursor):
                recent.append(entry)
            visible = list(recent)
            return {
                "node_id": node_id,
                "entries": visible,
                "next_cursor": visible[-1]["seq"] if visible else cursor,
                "next_updated_at": None,
                "done": True,
                "available": True,
            }
        entries: list[dict] = []
        has_more = False
        for entry in _agy_entries(path, cursor):
            if len(entries) >= limit:
                has_more = True
                break
            entries.append(entry)
    except OSError:
        return _empty_transcript(node_id, after)
    next_cursor = entries[-1]["seq"] if entries else cursor
    return {
        "node_id": node_id,
        "entries": entries,
        "next_cursor": next_cursor,
        "next_updated_at": None,
        "done": not has_more,
        "available": True,
    }


def _latest_run_session(task_id: str | None, card_id: str) -> str | None:
    """Resolve the card's parent session id from its run journal (best effort)."""
    try:
        runs = run_events.list_runs(str(task_id or card_id))
    except Exception:  # noqa: BLE001 - journal is optional
        return None
    for run in runs:
        if not isinstance(run, dict):
            continue
        session_id = str(run.get("session_id") or "").strip()
        if session_id:
            return session_id
    return None


def read_transcript(
    card_id: str,
    node_id: str,
    agent_name: str,
    after: int = 0,
    limit: int = DEFAULT_LIMIT,
    task_id: str | None = None,
    session_id: str | None = None,
    tail: bool = False,
    updated_after: int | None = None,
) -> dict:
    """Return a page of transcript entries for one activity node.

    With ``tail=True`` the page holds the newest ``limit`` entries (ascending)
    and ``next_cursor`` resumes forward polling after them. ``updated_after``
    (OpenCode only) enables a second pass for parts rewritten in place.
    """
    try:
        node = _safe_node_id(node_id)
    except Exception:  # noqa: BLE001
        node = None
    if node is None:
        return _empty_transcript(str(node_id or ""), after)
    try:
        page_limit = max(1, min(MAX_LIMIT, _int(limit) or DEFAULT_LIMIT))
    except Exception:  # noqa: BLE001
        page_limit = DEFAULT_LIMIT
    agent = _normalize_agent(agent_name)
    active = bool(task_id and _active_jobs().get(task_id))
    page: dict | None = None
    try:
        if agent == "opencode":
            root_session = session_id or _latest_run_session(task_id, card_id)
            page = _oc_transcript(
                node,
                after,
                page_limit,
                active=active,
                root_session=root_session,
                tail=tail,
                updated_after=updated_after,
            )
        elif agent == "claude":
            parent_session = session_id or _latest_run_session(task_id, card_id)
            page = _claude_transcript(node, parent_session, task_id, after, page_limit, tail=tail)
        elif agent == "agy":
            page = _agy_transcript_entries(node, after, page_limit, tail=tail)
    except Exception:  # noqa: BLE001 - never 500 a live poll
        log.warning("activity: transcript read failed for %s/%s", agent, node, exc_info=True)
    if page is None:
        page = _empty_transcript(node, after)
    # Merge in-memory live text (OpenCode/Claude/Agy adapters) so polling
    # clients see deltas before the persistent store is flushed. Cursor fields
    # were already computed from stored rows, so live seq values cannot move
    # them forward.
    return _with_live(page, node, agent)


__all__ = ["build_activity", "read_transcript"]
