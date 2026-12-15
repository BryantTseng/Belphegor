"""Shadow-mode comparison of read responses against the Rust backend.

When ``BELPHEGOR_BACKEND=rust`` the Python server stays the sole responder but,
for JSON GET routes, sends the same request to ``BELPHEGOR_SHADOW_URL`` in a
daemon thread and logs only non-empty diffs. Any other value (or unset) disables
all shadow work.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import urllib.parse
from pathlib import Path

from belphegor import runtime

log = logging.getLogger("bridge")

DEFAULT_SHADOW_URL = "http://127.0.0.1:8788"
SHADOW_TIMEOUT = 2.0
SKIP_PATHS = frozenset({"/api/kanban/transcript/stream", "/api/kanban/attachment"})
_PARITY_DIR = Path(__file__).resolve().parents[1] / "tools" / "parity"


def _setting(name: str) -> str:
    value = runtime.ENV.get(name)
    if value is None:
        value = os.environ.get(name, "")
    return str(value or "")


def enabled() -> bool:
    return _setting("BELPHEGOR_BACKEND").strip().lower() == "rust"


def shadow_url() -> str:
    return (_setting("BELPHEGOR_SHADOW_URL").strip() or DEFAULT_SHADOW_URL).rstrip("/")


def eligible(method: str, path: str) -> bool:
    if method != "GET":
        return False
    route = urllib.parse.urlsplit(path).path
    if route in SKIP_PATHS:
        return False
    return route == "/health" or route.startswith("/api/")


def _parity():
    parity_dir = str(_PARITY_DIR)
    if parity_dir not in sys.path:
        sys.path.insert(0, parity_dir)
    import shadow as parity_shadow

    return parity_shadow


def _compare(path: str, status: int, headers: dict, body: bytes, url: str) -> None:
    try:
        parity_shadow = _parity()
        expected = parity_shadow.comparable_response(status, headers, body)
        actual = parity_shadow.fetch(
            url, {"method": "GET", "path": path}, SHADOW_TIMEOUT
        )
        diffs = parity_shadow.diff_responses(expected, actual)
    except Exception as exc:  # noqa: BLE001 - shadow must never affect serving
        log.error("ERROR shadow %s: %s", path, exc)
        return
    if diffs:
        log.warning("DIFF %s\n%s", path, "\n".join(f"  {line}" for line in diffs))


def observe(method: str, path: str, status: int, headers: dict, body: bytes):
    """Start one daemon shadow comparison; return the thread when started."""
    if not eligible(method, path) or not enabled():
        return None
    thread = threading.Thread(
        target=_compare,
        args=(path, status, dict(headers), bytes(body), shadow_url()),
        daemon=True,
        name="shadow-compare",
    )
    try:
        thread.start()
    except Exception as exc:  # noqa: BLE001 - shadow must never affect serving
        log.error("ERROR shadow %s: %s", path, exc)
        return None
    return thread
