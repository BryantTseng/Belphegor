"""Stable identity for the served native board bundle.

The React bundle under ``console/static/kanban/`` is prebuilt and committed, so
its content hash is the natural build id: every rebuild changes ``app.js`` and
the browser can use the id as a cache-busting query parameter. Hashes are
memoized per ``(st_mtime_ns, st_size)`` so a poll never re-reads the file.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

BUNDLE = Path(__file__).resolve().parent.parent / "console" / "static" / "kanban" / "app.js"

_lock = threading.Lock()
# (st_mtime_ns, st_size) of the file the cached id was computed from.
_stat_key: tuple[int, int] | None = None
_build_id = ""


def build_id() -> str:
    """Return the first 12 hex chars of the sha256 of ``BUNDLE``.

    Never raises: a missing or unreadable bundle returns the last id computed
    (or ``""`` when nothing has ever been hashed).
    """
    global _stat_key, _build_id
    try:
        st = BUNDLE.stat()
    except OSError:
        with _lock:
            return _build_id
    key = (st.st_mtime_ns, st.st_size)
    with _lock:
        if key == _stat_key:
            return _build_id
        try:
            digest = hashlib.sha256()
            with BUNDLE.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            return _build_id
        _stat_key = key
        _build_id = digest.hexdigest()[:12]
        return _build_id
