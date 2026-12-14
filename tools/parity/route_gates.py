#!/usr/bin/env python3
"""Freeze Python's non-JSON route behavior for the parity harness.

Capture drives the real handler in-process (no socket, board, or config), so the
redirects, static assets, root icon aliases, misses and method gates are frozen
exactly as Python answers them. Check replays the same requests over HTTP
against any base URL (the future Rust server) and diffs status, the recorded
header subset, and the body::

    python3 tools/parity/route_gates.py --capture
    python3 tools/parity/route_gates.py --base-url http://127.0.0.1:8788
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor.web import server as web_server  # noqa: E402
from console import assets  # noqa: E402

# shortcut: the corpus sits beside goldens/ because check_parity and shadow read
# every goldens/*.json as one board golden; move it back once they skip lists.
DEFAULT_GOLDENS = Path(__file__).resolve().parent / "route_goldens.json"
DEFAULT_TIMEOUT = 5.0

# Response headers frozen per route; only the ones the handler actually sets.
HEADER_SUBSET = ("Content-Type", "Location", "Cache-Control")

# Bodies up to this size are frozen as exact text, larger ones as a sha256.
TEXT_LIMIT = 4096
# Console pages are a few KB; 16 KB keeps every one of them diffable.
HTML_TEXT_LIMIT = 16384

# The console HTML pages frozen so the Rust port can be byte-compared. `/settings`
# is deliberately absent: it is still moving, so it is not frozen yet.
HTML_PAGES = ("/kanban", "/boards", "/tools", "/tasks", "/logs", "/prompts")

# The version pill embeds the git build stamp, which changes every commit. Only
# that span's value is masked; every other byte of the page stays exact.
VERSION_PILL = re.compile(r'(<span id="version-pill"[^>]*>v)[^<]*(</span>)')

REDIRECT_PATHS = ("/", "/ui", "/board", "/board/deep")
STATIC_FILES = ("console.css", "pages/kanban.js", "kanban/app.js")
ICON_ALIASES = (
    "/favicon.ico",
    "/favicon.svg",
    "/apple-touch-icon.png",
    "/site.webmanifest",
)
MISSES = (
    "/static/nope.css",
    "/static/../Cargo.toml",
    "/static/%2e%2e/Cargo.toml",
    "/static/a%00b",
    "/static/%2fetc/passwd",
)
# `/static` is not under the static prefix: Python answers a bare 404.
BARE_MISSES = ("/static",)
METHOD_GATES = (
    ("HEAD", "/"),
    ("PUT", "/static/console.css"),
    ("PATCH", "/static/console.css"),
    ("DELETE", "/static/console.css"),
    ("OPTIONS", "/"),
)
UNKNOWN_API = "/api/does-not-exist"


def requests_for() -> list[tuple[str, str]]:
    """The frozen request list; static files and icons only when they exist."""
    requests = [("GET", path) for path in REDIRECT_PATHS + HTML_PAGES]
    requests += [
        ("GET", f"/static/{name}")
        for name in STATIC_FILES
        if (assets.STATIC_DIR / name).is_file()
    ]
    for alias in ICON_ALIASES:
        if (assets.STATIC_DIR / alias.lstrip("/")).is_file():
            requests.append(("GET", alias))
    requests += [("GET", path) for path in MISSES + BARE_MISSES]
    requests += list(METHOD_GATES)
    requests.append(("GET", UNKNOWN_API))
    return requests


class _CaptureHarness(web_server.Handler):
    """Drive one handler method with in-memory request/response streams."""

    def __init__(self, method: str, path: str):
        self.command = method
        self.path = path
        self.headers = Message()
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.status: int | None = None
        self.headers_out: list[tuple[str, str]] = []
        self.protocol_version = "HTTP/1.0"

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.headers_out.append((key, str(value)))

    def end_headers(self):
        pass

    def header(self, name: str) -> str:
        for key, value in self.headers_out:
            if key.lower() == name.lower():
                return value
        return ""


def normalize_html(text: str) -> str:
    """Mask the version pill's value so a build-stamp bump is not a diff."""
    return VERSION_PILL.sub(r"\1<version>\2", text)


def normalize_body(body: bytes, content_type: str) -> bytes:
    """HTML routes only: the version pill is the one value frozen out."""
    if not str(content_type or "").lower().startswith("text/html"):
        return body
    return normalize_html(body.decode("utf-8", "replace")).encode("utf-8")


def capture() -> list[dict]:
    """Run every frozen request through the real handler and record it."""
    records: list[dict] = []
    for method, path in requests_for():
        harness = _CaptureHarness(method, path)
        getattr(harness, f"do_{method}")()
        content_type = harness.header("Content-Type")
        body = normalize_body(harness.wfile.getvalue(), content_type)
        record = {
            "request": {"method": method, "path": path},
            "status": harness.status,
            "headers": {
                name: harness.header(name)
                for name in HEADER_SUBSET
                if harness.header(name)
            },
            "body_sha256": hashlib.sha256(body).hexdigest(),
        }
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        is_html = content_type.lower().startswith("text/html")
        if is_html and len(body) > HTML_TEXT_LIMIT:
            print(
                f"WARNING {path}: {len(body)} bytes of text/html exceed the "
                f"{HTML_TEXT_LIMIT}-byte text budget, so this body is frozen by sha256 "
                "and a diff shows only the hash (raise HTML_TEXT_LIMIT to keep it readable)",
                file=sys.stderr,
            )
        if text is not None and len(body) <= (HTML_TEXT_LIMIT if is_html else TEXT_LIMIT):
            record["body_text"] = text
        records.append(record)
    return records


def write_goldens(path: Path, records: list[dict]) -> None:
    """Write the corpus sorted by method then path, so a recapture is byte-stable."""
    ordered = sorted(
        records, key=lambda record: (record["request"]["method"], record["request"]["path"])
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ordered, indent=2, sort_keys=True) + "\n", encoding="utf-8")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect status is part of the frozen contract, never followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def fetch(base_url: str, method: str, path: str, timeout: float):
    """One method-specific request; an HTTP error status is a response too.

    The path is concatenated, not urljoin'd: ``..`` segments must reach the
    server exactly as frozen (urljoin would collapse them).
    """
    request = urllib.request.Request(base_url.rstrip("/") + path, method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers if exc.headers else {}, exc.read()


def _header(value) -> str:
    return " ".join(str(value or "").split())


def diff_response(golden: dict, status: int, headers, body: bytes) -> list[str]:
    """Diff one live response against its golden; an empty list means OK."""
    diffs: list[str] = []
    if status != golden["status"]:
        diffs.append(f"diff: status: {golden['status']} != {status}")
    frozen = golden.get("headers", {})
    # Both directions: a header the golden froze absent must stay absent.
    for name in sorted(set(HEADER_SUBSET) | set(frozen)):
        expected = frozen.get(name, "")
        actual = headers.get(name, "")
        if _header(expected) != _header(actual):
            diffs.append(f"diff: header {name}: {expected!r} != {actual!r}")
    body = normalize_body(body, headers.get("Content-Type", ""))
    if "body_text" in golden:
        text = body.decode("utf-8", "replace")
        if text != golden["body_text"]:
            diffs.append(
                f"diff: body: {len(golden['body_text'])} != {len(text)} chars"
            )
            diffs.extend(
                difflib.unified_diff(
                    golden["body_text"].splitlines(),
                    text.splitlines(),
                    fromfile="golden",
                    tofile="target",
                    lineterm="",
                    n=2,
                )
            )
    else:
        actual = hashlib.sha256(body).hexdigest()
        if actual != golden["body_sha256"]:
            diffs.append(f"diff: body sha256: {golden['body_sha256']} != {actual}")
    return diffs


def check(base_url: str, goldens_path: Path, timeout: float) -> int:
    """Replay the corpus; print ``OK|DIFF <method> <path>`` and return the code."""
    try:
        records = json.loads(goldens_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"DIFF {goldens_path.name}: unreadable goldens: {exc}")
        return 1
    if not isinstance(records, list) or not records:
        print(f"DIFF {goldens_path.name}: no route goldens")
        return 1

    failed = 0
    for golden in records:
        try:
            method = golden["request"]["method"]
            path = golden["request"]["path"]
        except (KeyError, TypeError):
            failed += 1
            print("DIFF goldens: record without a request method and path")
            continue
        try:
            status, headers, body = fetch(base_url, method, path, timeout)
        except (urllib.error.URLError, OSError) as exc:
            failed += 1
            print(f"DIFF {method} {path}")
            print(f"  request failed: {exc}")
            continue
        diffs = diff_response(golden, status, headers, body)
        if diffs:
            failed += 1
            print(f"DIFF {method} {path}")
            for line in diffs:
                print(f"  {line}")
        else:
            print(f"OK {method} {path}")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Capture or replay the frozen non-JSON routes."
    )
    parser.add_argument(
        "--capture", action="store_true", help="rewrite the golden (the default)"
    )
    parser.add_argument("--base-url", help="server root to replay against")
    parser.add_argument("--goldens", type=Path, default=DEFAULT_GOLDENS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    args = parser.parse_args(argv)
    if args.base_url:
        if args.capture:
            parser.error("--capture and --base-url are exclusive")
        return check(args.base_url, args.goldens, args.timeout)

    records = capture()
    write_goldens(args.goldens, records)
    for record in sorted(
        records, key=lambda record: (record["request"]["method"], record["request"]["path"])
    ):
        print(
            "captured {method} {path} ({status})".format(
                status=record["status"], **record["request"]
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
