#!/usr/bin/env python3
"""Prove ``GET /api/kanban/attachment`` answers byte-for-byte alike on both backends.

Seeds the parity fixture (:mod:`capture_goldens`), clones its SQLite file once
per backend, uploads a fixed set of real payloads **through the Python upload
route** (``POST /api/kanban/attachments``), then copies every stored file into
the Rust side under the same id and rewrites that side's ``storage_path``. Both
backends therefore serve the same ids from their own attachment directory, so
responses are directly comparable without masking anything but the temp root.
Finally it seeds the rows an upload cannot create (a charset-typed text file, an
empty file, a ``kind='link'`` row, a missing file, and one row/file over the
pinned 1 MiB cap) into both clones, starts the real Python handler in-process
and ``belphegord`` on the same data, and sends the same requests to both.

For every case it compares the HTTP status, the header subset that makes up the
download contract (``Content-Type``, ``Content-Length``,
``Content-Disposition``, ``Content-Security-Policy``, ``X-Content-Type-Options``,
``Cache-Control``; missing vs present counts) and the raw body bytes exactly.
Ids are mirrored, so they stay part of the contract and are never masked.

    python3 tools/parity/attachment_parity.py              # build + compare
    python3 tools/parity/attachment_parity.py --no-build   # reuse the binary
    python3 tools/parity/attachment_parity.py --python-only # harness self-check

``--python-only`` starts no Rust side and pins every Python status, so the
fixture and the normalizer can be verified while the Rust route is still
missing (a missing route then reports 404 diffs by design, never a false OK).

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/server/upload).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import capture_goldens  # noqa: E402  (seeds the fixture, adds ROOT to sys.path)
import check_rust  # noqa: E402
import write_parity  # noqa: E402  (PythonServer/RustServer/clone_db/PNG_BYTES)
from write_parity import (  # noqa: E402
    ATTACHMENT_LIMIT,
    PNG_BYTES,
    PythonServer,
    RustServer,
    SetupError,
    clone_db,
)

ATTACHMENT_PATH = "/api/kanban/attachment"
ATTACHMENTS_PATH = "/api/kanban/attachments"
DEFAULT_TIMEOUT = 10.0
TMP_MASK = "<tmp>"
# The download contract: a missing header and a present one are a DIFF, and
# every value must match exactly (including a `filename*` percent-encoding).
HEADER_SUBSET = (
    "content-type",
    "content-length",
    "content-disposition",
    "content-security-policy",
    "x-content-type-options",
    "cache-control",
)

# The uploaded fixture set. Each name drives the guess the route makes, so the
# stored MIME type is pinned: a change there would silently test another branch.
UPLOADS = (
    ("png", "shot.png", PNG_BYTES, "image/png"),
    ("pdf", "doc.pdf", b"%PDF-1.7\n", "application/pdf"),
    ("text", "notes.txt", b"hello\n", "text/plain"),
    ("html", "page.html", b"<h1>demo</h1>", "text/html"),
    ("xhtml", "page.xhtml", b"<html>demo</html>", "application/xhtml+xml"),
    ("svg", "icon.svg", b"<svg/>", "image/svg+xml"),
    ("json", "data.json", b'{"a": 1}', "application/json"),
    ("csv", "table.csv", b"a,b\n1,2\n", "text/csv"),
    ("blob", "blob.bin", b"\x00\x01\x02", "application/octet-stream"),
    ("zip", "archive.zip", b"PK\x03\x04parity", "application/zip"),
    # Two names the ASCII-only `filename=` fallback cannot carry: an em dash and
    # a multiplication sign (RFC 5987 `filename*` only).
    ("unicode", "Option A \u2014 compact dark 1440\u00d7950.png", PNG_BYTES, "image/png"),
    # Quotes survive the route's basename/control-char sanitizer, so the
    # header's ASCII `filename` fallback must escape them on both sides.
    ("quoted", 'say "hi".png', PNG_BYTES, "image/png"),
    # 200_005 chars: past the 200_000-char preview cap, so the preview page must
    # mark the text truncated on both sides.
    ("bigjson", "big.json", b"x" * 200_005, "application/json"),
)

# Fixed 19-digit ids for the rows an upload route cannot produce. Identical on
# both sides, so every response is comparable without masking.
SEED_PREFIX = "179800000000000010"
CHARSET_ID = SEED_PREFIX + "1"
ZERO_ID = SEED_PREFIX + "2"
LINK_ID = SEED_PREFIX + "3"
MISSING_ID = SEED_PREFIX + "4"
ROW_CAP_ID = SEED_PREFIX + "5"
FILE_CAP_ID = SEED_PREFIX + "6"
# In the fixture `note.txt` is already stored (id 7), so this is genuinely new.
UNKNOWN_ID = "1799999999999999999"
CHARSET_BYTES = b"hello\n"
ZERO_NAME = "zero.txt"

# Flag spellings Python treats as true, plus false spellings and the legacy
# `inline=1` alias whose outcome must not change.
FLAG_SPELLINGS = (
    "download=true",
    "download=yes",
    "download=on",
    "download=0",
    "download=false",
    "download=no",
    "download=off",
    "inline=1",
    "inline=1&download=1",
)
# Bare 404 on both sides for these verbs. POST is deliberately excluded: on
# Python it falls through `do_POST` to the webhook catch-all (which accepts any
# POST and answers an empty 200), while `belphegord` answers 404 for unmatched
# POST until the webhook is ported (`rust/README.md`). Comparing it would make a
# correct Rust implementation DIFF.
METHODS = ("HEAD", "PUT", "DELETE", "OPTIONS")
# The download=1 group: every type a browser may download rather than preview.
DOWNLOAD_KEYS = (
    "png", "pdf", "text", "charset", "html", "xhtml", "svg", "json", "csv", "blob", "zip",
)


# --- requests ----------------------------------------------------------------


def request(
    base_url: str,
    method: str,
    path: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """Send one request verbatim; never raise, collect an error string instead.

    The query is part of the contract, so the path is appended as-is (no
    ``urljoin`` normalisation). Header names are lowercased; duplicate values
    are joined by urllib, which is deterministic on both sides.
    """
    url = base_url.rstrip("/") + path
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, method=method), timeout=timeout
        ) as response:
            status, raw, headers = response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        status, raw, headers = exc.code, exc.read(), exc.headers
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "headers": {}, "body": b"", "error": str(exc)}
    return {
        "status": status,
        "headers": {name.lower(): value for name, value in headers.items()},
        "body": raw,
        "error": None,
    }


def upload(
    base_url: str,
    card_id: str,
    name: str,
    data: bytes,
    timeout: float = DEFAULT_TIMEOUT,
) -> str:
    """Upload one payload through the real route and return the minted id."""
    query = urllib.parse.urlencode({"card_id": card_id, "name": name})
    url = f"{base_url.rstrip('/')}{ATTACHMENTS_PATH}?{query}"
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, data=data, method="POST"), timeout=timeout
        ) as response:
            payload = json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SetupError(f"upload {name!r} failed: {exc}") from exc
    attachment_id = str((payload.get("attachment") or {}).get("id") or "")
    if not payload.get("ok") or not attachment_id:
        raise SetupError(f"upload {name!r} answered {payload!r}")
    return attachment_id


# --- fixture -----------------------------------------------------------------


def read_attachment_row(db: Path, attachment_id: str) -> dict | None:
    """The stored row of one attachment, so the fixture can assert its type."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT id, name, mime_type, size_bytes, storage_path"
            " FROM attachments WHERE id = ?",
            (attachment_id,),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else dict(row)


def mirror_files(python_db: Path, rust_db: Path, rust_dir: Path) -> None:
    """Copy every stored file to the Rust side and point its row at the copy.

    Same ids on both sides means responses compare directly; only
    ``storage_path`` (never echoed) differs. Missing sources are skipped so the
    deliberately dangling seed rows stay dangling.
    """
    conn = sqlite3.connect(str(python_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, storage_path FROM attachments WHERE kind = 'file'"
        ).fetchall()
    finally:
        conn.close()
    updates: list[tuple[str, str]] = []
    for row in rows:
        source = Path(str(row["storage_path"]))
        if not source.is_file():
            continue
        attachment_id = str(row["id"])
        target = write_seed_file(rust_dir, attachment_id, source.read_bytes())
        updates.append((str(target), attachment_id))
    conn = sqlite3.connect(str(rust_db))
    try:
        conn.executemany(
            "UPDATE attachments SET storage_path = ? WHERE id = ?", updates
        )
        conn.commit()
    finally:
        conn.close()


def write_seed_file(directory: Path, attachment_id: str, data: bytes) -> Path:
    """Store one file as ``<attachments>/<id[:2]>/<id>`` (dir 0700, file 0600)."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    parent = directory / attachment_id[:2]
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, 0o700)
    path = parent / attachment_id
    path.write_bytes(data)
    os.chmod(path, 0o600)
    return path.resolve()


def seed_special_rows(db: Path, attach_dir: Path, card_id: str) -> None:
    """Insert the rows the upload route cannot make into one clone.

    ``charset`` keeps its parameter so the response proves it is preserved
    inline; ``zero`` is the smallest native text; ``link`` is the wrong kind;
    ``missing`` points at a file that was never written; ``row_cap`` is over the
    cap by its stored size (checked before the read) and ``file_cap`` by its
    real bytes (checked after), so both 400 paths are covered. Only the two files
    that must exist are written, into this side's own attachments directory.
    """
    attachment_dir = Path(attach_dir)
    attachment_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(attachment_dir, 0o700)
    charset_path = write_seed_file(attachment_dir, CHARSET_ID, CHARSET_BYTES)
    zero_path = write_seed_file(attachment_dir, ZERO_ID, b"")
    file_cap_path = write_seed_file(
        attachment_dir, FILE_CAP_ID, b"y" * (ATTACHMENT_LIMIT + 1)
    )
    # Never written: the row must resolve to a missing file, not to a wrong one.
    missing_path = (attachment_dir / MISSING_ID[:2] / MISSING_ID).resolve()
    row_cap_path = (attachment_dir / ROW_CAP_ID[:2] / ROW_CAP_ID).resolve()
    rows = [
        (CHARSET_ID, card_id, "charset.txt", "file", "", "text/plain; charset=utf-8",
         len(CHARSET_BYTES), str(charset_path), capture_goldens.FIXED_NOW),
        (ZERO_ID, card_id, ZERO_NAME, "file", "", "text/plain",
         0, str(zero_path), capture_goldens.FIXED_NOW),
        (LINK_ID, card_id, "link.md", "link", "https://example.com/x", "",
         0, "", capture_goldens.FIXED_NOW),
        (MISSING_ID, card_id, "missing.txt", "file", "", "text/plain",
         0, str(missing_path), capture_goldens.FIXED_NOW),
        (ROW_CAP_ID, card_id, "row-cap.bin", "file", "", "application/octet-stream",
         ATTACHMENT_LIMIT + 1, str(row_cap_path), capture_goldens.FIXED_NOW),
        (FILE_CAP_ID, card_id, "file-cap.bin", "file", "", "application/octet-stream",
         0, str(file_cap_path), capture_goldens.FIXED_NOW),
    ]
    conn = sqlite3.connect(str(db))
    try:
        conn.executemany(
            "INSERT INTO attachments (id, card_id, name, kind, url, mime_type,"
            " size_bytes, storage_path, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def prepare(tmp: Path, card_id: str, python: PythonServer) -> tuple[Path, dict[str, str]]:
    """Upload the fixture, mirror it to a Rust clone, then seed the special rows."""
    ids: dict[str, str] = {}
    for key, name, data, expected_mime in UPLOADS:
        attachment_id = upload(python.base_url, card_id, name, data)
        row = read_attachment_row(python.db, attachment_id)
        if row is None:
            raise SetupError(f"upload {name!r} stored no row for id {attachment_id}")
        if row["mime_type"] != expected_mime:
            raise SetupError(
                f"upload {name!r} stored {row['mime_type']!r}, expected {expected_mime!r}"
            )
        ids[key] = attachment_id
    rust_db = tmp / "rust" / "board.sqlite3"
    clone_db(python.db, rust_db)
    mirror_files(python.db, rust_db, tmp / "rust" / "attachments")
    seed_special_rows(python.db, python.attachments, card_id)
    seed_special_rows(rust_db, tmp / "rust" / "attachments", card_id)
    return rust_db, ids


# --- cases -------------------------------------------------------------------


def _case(name: str, path: str, expect: int, method: str = "GET") -> dict:
    return {"name": name, "path": path, "expect": expect, "method": method}


def _id_path(attachment_id: str, extra: str = "") -> str:
    """Quote the id like a browser would; its digits are the contract."""
    return f"{ATTACHMENT_PATH}?id={urllib.parse.quote(attachment_id, safe='')}{extra}"


def build_cases(ids: dict[str, str]) -> list[dict]:
    """Every request, ``expect`` being the status Python must answer.

    The default and ``download=1`` groups pin both outcomes per type; the flag
    spellings repeat one file so only the flag differs; the rejections cover
    empty/short/traversal ids, an unknown id, the wrong kind, a missing file and
    both size caps. ``id=not-an-id`` is a 404, not a 400: ``_ID_RE`` accepts
    ``[A-Za-z0-9_-]`` and the row lookup then finds nothing, while only a shape
    outside that pattern (the traversal cases) is an invalid id. The method
    cases pin the bare 404 both sides answer for every non-GET verb except
    POST, which is excluded because the webhook catch-all is not ported.
    """
    cases: list[dict] = []
    for key in (key for key, _name, _data, _mime in UPLOADS):
        cases.append(_case(f"default_{key}", _id_path(ids[key]), 200))
    cases.append(_case("default_zero", _id_path(ZERO_ID), 200))
    cases.append(_case("default_charset", _id_path(CHARSET_ID), 200))
    for key in DOWNLOAD_KEYS:
        attachment_id = CHARSET_ID if key == "charset" else ids[key]
        cases.append(_case(f"download_{key}", _id_path(attachment_id, "&download=1"), 200))
    for flag in FLAG_SPELLINGS:
        slug = flag.replace("&", "_").replace("=", "_")
        cases.append(_case(f"flag_{slug}", _id_path(ids["png"], f"&{flag}"), 200))
    cases.extend(
        [
            _case("reject_empty_id", f"{ATTACHMENT_PATH}?id=", 400),
            _case("reject_not_an_id", f"{ATTACHMENT_PATH}?id=not-an-id", 404),
            _case("reject_traversal", f"{ATTACHMENT_PATH}?id=../../etc/passwd", 400),
            _case(
                "reject_traversal_encoded",
                f"{ATTACHMENT_PATH}?id=..%2F..%2Fetc%2Fpasswd",
                400,
            ),
            _case("reject_unknown_id", f"{ATTACHMENT_PATH}?id={UNKNOWN_ID}", 404),
            _case("reject_link_row", _id_path(LINK_ID), 404),
            _case("reject_missing_file", _id_path(MISSING_ID), 404),
            _case("reject_row_over_cap", _id_path(ROW_CAP_ID), 400),
            _case("reject_file_over_cap", _id_path(FILE_CAP_ID), 400),
            _case("whitespace_id", f"{ATTACHMENT_PATH}?id=%20{ids['png']}%20", 200),
        ]
    )
    for method in METHODS:
        cases.append(
            _case(f"method_{method.lower()}", _id_path(ids["png"]), 404, method=method)
        )
    return cases


# --- mask and diff -----------------------------------------------------------


def mask(response: dict, root: str) -> dict:
    """Mask the per-run temp root wherever a text body or header leaks it.

    Ids are mirrored and stay exact. Replacement with a fixed marker is
    idempotent by construction; ``--python-only`` asserts it.
    """
    raw = str(root)
    return {
        "status": response["status"],
        "headers": {
            name: value.replace(raw, TMP_MASK)
            for name, value in response["headers"].items()
        },
        "body": response["body"].replace(raw.encode(), TMP_MASK.encode()),
        "error": None
        if response["error"] is None
        else response["error"].replace(raw, TMP_MASK),
    }


def diff_reference(case: dict, python: dict) -> list[str]:
    """The Python answer must exist and be the pinned status."""
    if python["error"]:
        return [f"python: {python['error']}"]
    if python["status"] != case["expect"]:
        return [f"python status {python['status']!r} != expected {case['expect']!r}"]
    return []


def body_difference(python: bytes, rust: bytes) -> list[str]:
    """One line naming the lengths and the first differing byte."""
    if python == rust:
        return []
    index = next(
        (
            index
            for index, (left, right) in enumerate(zip(python, rust))
            if left != right
        ),
        min(len(python), len(rust)),
    )
    return [
        f"body {len(python)} != {len(rust)} bytes, first diff at {index}: "
        f"{python[index:index + 80]!r} != {rust[index:index + 80]!r}"
    ]


def diff_answers(python: dict, rust: dict) -> list[str]:
    """Diff one masked pair: status, the header subset, then the raw bytes."""
    diffs: list[str] = []
    for side, response in (("python", python), ("rust", rust)):
        if response["error"]:
            diffs.append(f"{side}: {response['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"status: {python['status']!r} != {rust['status']!r}")
    # A bare 404 has no body: Python sends no `Content-Length`, while hyper
    # frames an empty body as `Content-Length: 0`. That framing difference is
    # not part of the download contract, so only bodied answers compare it.
    bare_404 = (
        python["status"] == rust["status"] == 404
        and not python["body"]
        and not rust["body"]
    )
    for name in HEADER_SUBSET:
        if name == "content-length" and bare_404:
            continue
        left = python["headers"].get(name)
        right = rust["headers"].get(name)
        if left != right:
            diffs.append(f"header {name}: {left!r} != {right!r}")
    diffs.extend(body_difference(python["body"], rust["body"]))
    return diffs


def _emit(name: str, diffs: list[str]) -> int:
    """Print one ``OK``/``DIFF`` line plus its diff lines; return 1 on a diff."""
    if not diffs:
        print(f"OK {name}")
        return 0
    print(f"DIFF {name}")
    for line in diffs:
        print(f"  {line}")
    return 1


# --- runner ------------------------------------------------------------------


def run_compare(
    python_url: str,
    rust_url: str,
    cases: list[dict],
    root: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> int:
    """Send every case to both servers; exit 0 when all match, 1 on any diff."""
    failed = 0
    for case in cases:
        python = request(python_url, case["method"], case["path"], timeout)
        diffs = diff_reference(case, python)
        if not diffs:
            rust = request(rust_url, case["method"], case["path"], timeout)
            diffs = diff_answers(mask(python, root), mask(rust, root))
        failed += _emit(case["name"], diffs)
    print(f"attachment parity: {len(cases) - failed}/{len(cases)} requests OK")
    return 1 if failed else 0


def run_python_only(
    python_url: str,
    cases: list[dict],
    root: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> int:
    """Pin every Python status and prove the mask erases and re-erases the root."""
    failed = 0
    for case in cases:
        python = request(python_url, case["method"], case["path"], timeout)
        diffs = diff_reference(case, python)
        if not diffs:
            masked = mask(python, root)
            if mask(masked, root) != masked:
                diffs.append("mask is not idempotent")
        failed += _emit(case["name"], diffs)
    print(
        f"attachment parity: {len(cases) - failed}/{len(cases)} requests OK "
        "(python-only)"
    )
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare GET /api/kanban/attachment on the Python handler and "
            "belphegord: status, download headers and raw body bytes."
        )
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python side and check the mask",
    )
    parser.add_argument("--verbose", action="store_true", help="stream the server's output")
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "attachment_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(
                    f"attachment_parity: cargo build failed (exit {code})",
                    file=sys.stderr,
                )
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"attachment_parity: binary missing: {check_rust.BINARY}",
                file=sys.stderr,
            )
            return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-attachment-parity-") as tmp_name:
        tmp = Path(tmp_name).resolve()
        fixture = capture_goldens.build_fixture(tmp / "fixture")
        card_id = fixture["card_ids"][0]
        fixture["board"].close()
        python_db = tmp / "python" / "board.sqlite3"
        clone_db(tmp / "fixture" / "board.sqlite3", python_db)
        root = str(tmp)
        try:
            with PythonServer(
                python_db, tmp / "python" / "attachments", tmp / "python"
            ) as python:
                rust_db, ids = prepare(tmp, card_id, python)
                cases = build_cases(ids)
                if args.python_only:
                    return run_python_only(python.base_url, cases, root)
                with RustServer(tmp / "rust", rust_db, verbose=args.verbose) as rust:
                    return run_compare(python.base_url, rust.base_url, cases, root)
        except SetupError as exc:
            print(f"attachment_parity: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
