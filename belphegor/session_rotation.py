"""Persistent per-card handoff records for automatic session rotation.

When a completed turn's main-session context exceeds the configured budget the
runner records a small handoff under ``STATE_ROOT/handoffs/<task>.json`` and
clears the card's session footer, so the next turn starts a fresh session with
a concise pointer to the old transcript instead of replaying it.

Public functions are defensive: they log and return safe defaults instead of
raising into the task runner. Files are created with ``0600`` permissions
inside ``0700`` directories, written atomically.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("bridge.session_rotation")

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_LOCK = threading.RLock()


def _state_root() -> Path:
    try:
        from belphegor import runtime

        return Path(runtime.STATE_ROOT)
    except Exception:  # noqa: BLE001 - handoff must work even while config loads
        raw = os.environ.get("BELPHEGOR_STATE_ROOT") or "~/.local/share/belphegor"
        return Path(raw).expanduser()


def _slug(task_id: str) -> str:
    text = _SAFE_RE.sub("_", str(task_id or "").strip())[:120].strip("._")
    return text or "task"


def _handoff_path(task_id: str) -> Path:
    return _state_root() / "handoffs" / f"{_slug(task_id)}.json"


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _iso_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def record_handoff(
    task_id: str,
    *,
    provider: str | None = None,
    old_session_id: str | None = None,
    context_tokens: int | None = None,
) -> None:
    """Persist the handoff record for *task_id*; never raises."""
    try:
        raw = str(task_id or "").strip()
        if not raw:
            return
        try:
            tokens = int(context_tokens) if context_tokens is not None else None
        except (TypeError, ValueError):
            tokens = None
        payload = {
            "task_id": raw,
            "provider": str(provider) if provider is not None else None,
            "old_session_id": str(old_session_id) if old_session_id is not None else None,
            "context_tokens": tokens,
            "recorded_at": _iso_now(),
        }
        path = _handoff_path(raw)
        with _LOCK:
            _ensure_dir(path.parent)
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
    except Exception:  # noqa: BLE001 - rotation must never break a run
        log.warning(
            "session rotation: record_handoff failed for task %s", task_id, exc_info=True
        )


def load_handoff(task_id: str) -> dict | None:
    """Return the card's handoff record, or ``None`` when absent/unreadable."""
    try:
        raw = str(task_id or "").strip()
        if not raw:
            return None
        with _LOCK:
            payload = json.loads(_handoff_path(raw).read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else None
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001 - callers treat errors as "no handoff"
        log.warning(
            "session rotation: load_handoff failed for task %s", task_id, exc_info=True
        )
        return None


def clear_handoff(task_id: str) -> None:
    """Remove the card's handoff record; safe when absent; never raises."""
    try:
        raw = str(task_id or "").strip()
        if not raw:
            return
        with _LOCK:
            _handoff_path(raw).unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001 - cleanup must never break a run
        log.warning(
            "session rotation: clear_handoff failed for task %s", task_id, exc_info=True
        )


__all__ = ["record_handoff", "load_handoff", "clear_handoff"]
