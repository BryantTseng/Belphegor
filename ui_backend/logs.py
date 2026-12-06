"""Session-log inspection helpers for the Belphegor Web UI."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def list_recent_logs(logs_dir: Path, limit: int = 30) -> list[dict[str, Any]]:
    """List recent session JSONL logs sorted newest-first."""
    if not logs_dir.is_dir():
        return []
    entries: list[tuple[float, Path]] = []
    try:
        for p in logs_dir.iterdir():
            if p.is_file() and p.suffix == ".jsonl":
                try:
                    entries.append((p.stat().st_mtime, p))
                except OSError:
                    continue
    except OSError:
        return []
    entries.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, Any]] = []
    for mtime, p in entries[:limit]:
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        out.append(
            {
                "session_id": p.stem,
                "size_bytes": size,
                "mtime": int(mtime),
            }
        )
    return out


def read_log_tail(logs_dir: Path, session_id: str, tail: int = 200) -> dict[str, Any]:
    """Safely read the last `tail` lines of a session log."""
    sid = (session_id or "").strip()
    if not sid or not _SAFE_SESSION_RE.match(sid):
        raise ValueError("Invalid session_id")
    path = (logs_dir / f"{sid}.jsonl").resolve()
    root = logs_dir.resolve()
    if root not in path.parents:
        raise ValueError("Invalid log path")
    if not path.is_file():
        raise FileNotFoundError(f"Log not found: {sid}")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    capped = max(1, min(1000, tail))
    return {
        "session_id": sid,
        "total_lines": total,
        "lines": lines[-capped:],
    }
