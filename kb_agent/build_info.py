"""Stable identity for the served native board bundle.

The React bundle under ``console/static/kanban/`` is prebuilt and committed, so
its content hash is the natural build id: every rebuild changes the bundle and
the browser can use the id as a cache-busting query parameter. Vite emits the
JavaScript (``app.js``) and its extracted stylesheet (``assets/app.css``)
separately, so the digest covers both inputs -- a CSS-only rebuild must still
produce a new id. Hashes are memoized per ``(st_mtime_ns, st_size)`` of every
input so a poll never re-reads the files.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

KANBAN_DIR = Path(__file__).resolve().parent.parent / "console" / "static" / "kanban"
BUNDLE = KANBAN_DIR / "app.js"
STYLES = KANBAN_DIR / "assets" / "app.css"


def _inputs() -> tuple[Path, ...]:
    """Read the current inputs (not frozen at import, so tests can patch paths)."""
    return (BUNDLE, STYLES)


# Default inputs, for introspection/tests. The live digest uses ``_inputs()``.
INPUTS = _inputs()

_lock = threading.Lock()
# (path, st_mtime_ns, st_size) of every input the cached id was computed from.
_stat_key: tuple[tuple[str, int, int], ...] | None = None
_build_id = ""


def build_id() -> str:
    """Return the first 12 hex chars of the sha256 of every input bundle file.

    Never raises: a missing or unreadable input returns the last id computed
    (or ``""`` when nothing has ever been hashed).
    """
    global _stat_key, _build_id
    inputs = _inputs()
    key: list[tuple[str, int, int]] = []
    for path in inputs:
        try:
            st = path.stat()
        except OSError:
            with _lock:
                return _build_id
        key.append((str(path), st.st_mtime_ns, st.st_size))
    stat_key = tuple(key)
    with _lock:
        if stat_key == _stat_key:
            return _build_id
        try:
            digest = hashlib.sha256()
            for path in inputs:
                # Mix the filename in so content moved between inputs cannot
                # collide, and separate each file's bytes unambiguously.
                digest.update(path.name.encode("utf-8"))
                digest.update(b"\0")
                with path.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                digest.update(b"\0")
        except OSError:
            return _build_id
        _stat_key = stat_key
        _build_id = digest.hexdigest()[:12]
        return _build_id
