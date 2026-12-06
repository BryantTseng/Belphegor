"""Traversal-safe resolver for console static assets.

No sockets here: ``resolve_static`` is a pure mapping from a request path to
``(status, content_type, content)`` so it can be unit tested directly.
"""

from __future__ import annotations

import urllib.parse
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"

_TEXT_SUFFIXES = {".css", ".js", ".svg", ".json", ".map"}

_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".map": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".png": "image/png",
    ".webp": "image/webp",
}

_NOT_FOUND_TYPE = "text/plain; charset=utf-8"
_NOT_FOUND_BODY = "not found"


def _not_found() -> tuple[int, str, str]:
    return (404, _NOT_FOUND_TYPE, _NOT_FOUND_BODY)


def resolve_static(request_path: str) -> tuple[int, str, bytes | str]:
    """Map a ``/static/...`` request path to a file under ``console/static``.

    Returns ``(status, content_type, content)``. Traversal attempts (``..``,
    percent-encoded separators, absolute paths) and missing/non-file targets
    yield a 404.
    """
    raw = str(request_path or "")
    if raw.startswith("/static/"):
        raw = raw[len("/static/") :]
    elif raw == "/static":
        raw = ""
    else:
        raw = raw.lstrip("/")

    # Decode percent-encoding so `%2e%2e%2f` cannot smuggle a `..` segment.
    decoded = urllib.parse.unquote(raw)

    if not decoded or decoded.startswith("/") or "\\" in decoded or "\x00" in decoded:
        return _not_found()

    base = STATIC_DIR.resolve()
    candidate = (base / decoded).resolve()
    # Reject anything that escapes the static directory (traversal, absolute).
    if candidate != base and base not in candidate.parents:
        return _not_found()
    if not candidate.is_file():
        return _not_found()

    suffix = candidate.suffix.lower()
    content_type = _CONTENT_TYPES.get(suffix, "application/octet-stream")
    if suffix in _TEXT_SUFFIXES:
        return (200, content_type, candidate.read_text(encoding="utf-8"))
    return (200, content_type, candidate.read_bytes())
