#!/usr/bin/env python3
"""Prove a write endpoint behaves identically on Python and Rust.

Seeds the parity fixture (:mod:`capture_goldens`), clones its SQLite file twice
with SQLite's backup API (one DB per backend), starts the real Python handler
in-process over the first copy and ``belphegord`` over the second, then sends the
same ``POST /api/kanban/comments`` requests to both. For every case it compares
the HTTP status and normalized JSON body, and afterwards the ``comments`` rows
each backend actually wrote (ids and timestamps masked) plus the table count.
One cross-origin request proves both answer 403 and neither writes; one chunked
request with no ``Content-Length`` proves both read an empty body (Python reads
the declared length only), answer 400, and write nothing.

    python3 tools/parity/write_parity.py            # build + compare
    python3 tools/parity/write_parity.py --no-build # reuse the binary

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/server not ready).
"""

from __future__ import annotations

import argparse
import collections
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import capture_goldens  # noqa: E402  (seeds the fixture, adds ROOT to sys.path)
import check_parity  # noqa: E402
import check_rust  # noqa: E402
from belphegor import kanban, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from providers.sqlite import BuiltinBoard  # noqa: E402

COMMENTS_PATH = "/api/kanban/comments"
DEFAULT_TIMEOUT = 10.0
CROSS_ORIGIN = "http://evil.example"
# Cards in the fixture; the fourth case must never resolve.
UNKNOWN_CARD = "1700000000000000999"
# Every comment column, in table order: the diff shows exactly what was written.
COMMENT_COLUMNS = (
    "seq",
    "id",
    "card_id",
    "body_text",
    "body_raw",
    "author_kind",
    "author_username",
    "created_at",
    "updated_at",
)
RUNTIME_GLOBALS = (
    "BOARD",
    "AGENT",
    "TRIGGER_LABEL",
    "TASKS_ROOT",
    "STATE_ROOT",
    "REPOS_ROOT",
    "EXPLICIT_REPOS",
)


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- requests ----------------------------------------------------------------


def _case(name: str, payload: dict | None, raw: bytes | None, status: int, **extra) -> dict:
    body = raw if raw is not None else json.dumps(payload).encode("utf-8")
    return {"name": name, "path": COMMENTS_PATH, "body": body, "expect": status, **extra}


def request_cases(card_id: str) -> list[dict]:
    """The fixed comment cases: one write and the three rejections Python makes."""
    return [
        _case("valid_comment", {"card_id": card_id, "text": "hello"}, None, 200),
        _case("missing_text", {"card_id": card_id}, None, 400),
        _case("unknown_card", {"card_id": UNKNOWN_CARD, "text": "hello"}, None, 400),
        _case("malformed_json", None, b"{not json", 400),
    ]


def chunked_case(card_id: str) -> dict:
    """A valid comment sent chunked, with no `Content-Length` at all.

    Python reads `Content-Length` and nothing else (`server.py:419`), so it sees
    an empty body, parses `{}`, and rejects the comment; the same must hold here.
    """
    return _case(
        "chunked_body",
        {"card_id": card_id, "text": "hello"},
        None,
        400,
        chunked=True,
        error="card_id and text are required",
    )


def cross_origin_case(card_id: str) -> dict:
    """A valid comment carrying a foreign Origin: rejected before any write."""
    return _case(
        "cross_origin",
        {"card_id": card_id, "text": "hello"},
        None,
        403,
        origin=CROSS_ORIGIN,
    )


def _normalized(status: int, raw: bytes) -> dict:
    """Normalize one raw response body the way `check_parity` compares it."""
    try:
        return {"status": status, "body": check_parity.normalize(json.loads(raw)), "invalid": None}
    except (ValueError, UnicodeDecodeError) as exc:
        return {"status": status, "body": None, "invalid": f"{exc}: {raw[:200]!r}"}


def send_chunked(base_url: str, case: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """POST a chunked body over a raw socket, so no `Content-Length` is sent.

    `urllib` refuses to send an unframed body, and the framing is the point here.
    """
    url = urllib.parse.urlsplit(base_url.rstrip("/") + case["path"])
    head = (
        f"POST {case['path']} HTTP/1.1\r\n"
        f"Host: {url.netloc}\r\n"
        "Content-Type: application/json\r\n"
        "Accept: application/json\r\n"
        "Transfer-Encoding: chunked\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    framed = b"%x\r\n%s\r\n0\r\n\r\n" % (len(case["body"]), case["body"])
    try:
        with socket.create_connection((url.hostname, url.port), timeout=timeout) as conn:
            conn.sendall(head + framed)
            raw = b""
            while chunk := conn.recv(65536):
                raw += chunk
    except OSError as exc:
        return {"status": None, "body": None, "invalid": f"request failed: {exc}"}
    header, _, payload = raw.partition(b"\r\n\r\n")
    try:
        status = int(header.split(b"\r\n", 1)[0].split(b" ", 2)[1])
    except (IndexError, ValueError) as exc:
        return {"status": None, "body": None, "invalid": f"{exc}: {raw[:200]!r}"}
    return _normalized(status, payload)


def send_request(base_url: str, case: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """POST one case and return its status plus the normalized JSON body."""
    if case.get("chunked"):
        return send_chunked(base_url, case, timeout)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if case.get("origin"):
        headers["Origin"] = case["origin"]
    request = urllib.request.Request(
        base_url.rstrip("/") + case["path"],
        data=case["body"],
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "body": None, "invalid": f"request failed: {exc}"}
    return _normalized(status, raw)


def diff_case(case: dict, python: dict, rust: dict) -> list[str]:
    """Diff one case: Python against its own contract, then Rust against Python."""
    diffs: list[str] = []
    if python["status"] != case["expect"]:
        diffs.append(
            f"python status {python['status']!r} != expected {case['expect']!r}"
        )
    expected_error = case.get("error")
    if expected_error and (python["body"] or {}).get("error") != expected_error:
        diffs.append(f"python error != {expected_error!r}")
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    for side, response in (("python", python), ("rust", rust)):
        if response["invalid"]:
            diffs.append(f"diff: {side} body: {response['invalid']}")
    if not python["invalid"] and not rust["invalid"]:
        diffs.extend(check_parity.compare(python["body"], rust["body"]))
    return diffs


def _report(name: str, diffs: list[str], stream) -> int:
    if diffs:
        print(f"DIFF {name}", file=stream)
        for line in diffs:
            print(f"  {line}", file=stream)
        return 1
    print(f"OK {name}", file=stream)
    return 0


def check_cases(
    cases: list[dict],
    python_url: str,
    rust_url: str,
    timeout: float = DEFAULT_TIMEOUT,
    stream=sys.stdout,
) -> int:
    """Send every case to both servers; print OK/DIFF; return the diff count."""
    failed = 0
    for case in cases:
        diffs = diff_case(
            case,
            send_request(python_url, case, timeout),
            send_request(rust_url, case, timeout),
        )
        failed += _report(case["name"], diffs, stream)
    return failed


# --- SQLite rows -------------------------------------------------------------


def clone_db(source: Path, target: Path) -> None:
    """Copy a live SQLite DB with the backup API (never a raw file copy)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def normalize_row(row: dict) -> dict:
    """Mask the per-run comment id and timestamps; keep everything else exact."""
    masked = {name: row[name] for name in COMMENT_COLUMNS}
    masked["id"] = check_parity.ID_MASK
    return check_parity.normalize(masked)


def read_comments(db: Path, card_id: str) -> tuple[int, list[dict]]:
    """Return the whole-table comment count and this card's normalized rows."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT {', '.join(COMMENT_COLUMNS)} FROM comments"
            " WHERE card_id = ? ORDER BY seq",
            (str(card_id),),
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
    finally:
        conn.close()
    return int(total), [normalize_row(dict(row)) for row in rows]


def diff_comments(python: tuple[int, list[dict]], rust: tuple[int, list[dict]]) -> list[str]:
    """Diff the comment rows both backends wrote: table count, then rows."""
    (python_total, python_rows), (rust_total, rust_rows) = python, rust
    diffs: list[str] = []
    if python_total != rust_total:
        diffs.append(f"comments row count: {python_total} != {rust_total}")
    diffs.extend(check_parity.compare(python_rows, rust_rows))
    return diffs


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over its own fixture copy."""

    def __init__(self, db: Path, attachments: Path, root: Path):
        self.db = db
        self.attachments = attachments
        self.root = root
        self.board: BuiltinBoard | None = None
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.board = BuiltinBoard(
            self.db,
            self.attachments,
            public_url=capture_goldens.PUBLIC_URL,
            trigger_label=capture_goldens.TRIGGER_LABEL,
        )
        self.saved = {name: getattr(runtime, name) for name in RUNTIME_GLOBALS}
        runtime.BOARD = self.board
        runtime.AGENT = types.SimpleNamespace(name="opencode")
        runtime.TRIGGER_LABEL = capture_goldens.TRIGGER_LABEL
        runtime.TASKS_ROOT = self.root / "tasks"
        runtime.STATE_ROOT = self.root / "state"
        runtime.REPOS_ROOT = self.root / "repos"
        runtime.EXPLICIT_REPOS = {}
        kanban.invalidate()
        self.server = web_server.DisconnectQuietHTTPServer(
            ("127.0.0.1", 0), web_server.Handler
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def __exit__(self, *_exc) -> bool:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.board is not None:
            self.board.close()
        for name, value in self.saved.items():
            setattr(runtime, name, value)
        kanban.invalidate()
        return False


class RustServer:
    """``belphegord`` on a free port, isolated from the host config and home."""

    def __init__(self, env_root: Path, db: Path, verbose: bool = False):
        self.env_root = env_root
        self.db = db
        self.verbose = verbose
        self.proc: subprocess.Popen | None = None
        self.tail: collections.deque[str] = collections.deque(maxlen=check_rust.LOG_TAIL)
        self.base_url = ""

    def __enter__(self) -> "RustServer":
        if not check_rust.BINARY.is_file():
            raise SetupError(f"binary missing: {check_rust.BINARY}")
        port = check_rust.free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        self.proc = subprocess.Popen(
            [str(check_rust.BINARY), "--bind", "127.0.0.1", "--port", str(port)],
            env=check_rust.server_env(self.env_root, self.db),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._pump, daemon=True).start()
        if not check_rust.wait_ready(self.base_url, self.proc):
            check_rust.quit_server(self.proc)
            raise SetupError(
                f"belphegord not ready at {self.base_url} within "
                f"{check_rust.READY_TIMEOUT:.0f}s (exit {self.proc.poll()}): "
                + " | ".join(self.tail)
            )
        return self

    def _pump(self) -> None:
        for line in self.proc.stdout or ():
            self.tail.append(line.rstrip())
            if self.verbose:
                print(line, end="", file=sys.stderr)

    def __exit__(self, *_exc) -> bool:
        if self.proc is not None:
            check_rust.quit_server(self.proc)
        return False


# --- runner ------------------------------------------------------------------


def run(
    python_url: str,
    rust_url: str,
    python_db: Path,
    rust_db: Path,
    card_id: str,
    timeout: float = DEFAULT_TIMEOUT,
    stream=sys.stdout,
) -> int:
    """Compare every case, then the comment rows, then the no-write rejections."""
    failed = check_cases(request_cases(card_id), python_url, rust_url, timeout, stream)
    failed += _report(
        "comments_rows",
        diff_comments(read_comments(python_db, card_id), read_comments(rust_db, card_id)),
        stream,
    )

    for case in (cross_origin_case(card_id), chunked_case(card_id)):
        before = (read_comments(python_db, card_id), read_comments(rust_db, card_id))
        diffs = diff_case(
            case,
            send_request(python_url, case, timeout),
            send_request(rust_url, case, timeout),
        )
        after = (read_comments(python_db, card_id), read_comments(rust_db, card_id))
        for side, (was, now) in zip(("python", "rust"), zip(before, after)):
            if was[0] != now[0]:
                diffs.append(
                    f"{side} wrote {now[0] - was[0]} comment rows on a {case['expect']}"
                )
        failed += _report(case["name"], diffs, stream)

    total = len(request_cases(card_id)) + 3
    print(f"write_parity: {total - failed} OK, {failed} DIFF", file=stream)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare POST /api/kanban/comments on the Python handler and "
            "belphegord: HTTP answer plus the rows actually written."
        )
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument("--verbose", action="store_true", help="stream the server's output")
    args = parser.parse_args(argv)

    if not args.no_build:
        if shutil.which("cargo") is None:
            print(
                "write_parity: cargo not found on PATH; install Rust or pass --no-build "
                "with an existing binary",
                file=sys.stderr,
            )
            return 2
        code = check_rust.build(ROOT / "rust" / "Cargo.toml")
        if code != 0:
            print(f"write_parity: cargo build failed (exit {code})", file=sys.stderr)
            return 2
    if not check_rust.BINARY.is_file():
        print(f"write_parity: binary missing: {check_rust.BINARY}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-write-parity-") as tmp_name:
        tmp = Path(tmp_name)
        fixture = capture_goldens.build_fixture(tmp / "fixture")
        card_id = fixture["card_ids"][0]
        fixture["board"].close()
        source = tmp / "fixture" / "board.sqlite3"
        python_db = tmp / "python" / "board.sqlite3"
        rust_db = tmp / "rust" / "board.sqlite3"
        clone_db(source, python_db)
        clone_db(source, rust_db)
        try:
            with PythonServer(
                python_db, tmp / "python" / "attachments", tmp / "python"
            ) as python, RustServer(tmp / "rust", rust_db, args.verbose) as rust:
                return run(python.base_url, rust.base_url, python_db, rust_db, card_id)
        except SetupError as exc:
            print(f"write_parity: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
