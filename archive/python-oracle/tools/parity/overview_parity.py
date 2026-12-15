#!/usr/bin/env python3
"""Prove ``/api/tasks`` and ``/api/logs`` answer alike on Python and Rust.

Seeds one temp tree both backends read — ``state/logs/`` (three ``.jsonl``
logs of different sizes, an ignored ``.txt``, an ignored nested dir, one link to
a log inside the dir, one link out of it, one dangling link, plus the file the
escape link targets) and ``tasks/`` (nested dirs/files, a symlinked dir, a
symlinked file, an empty dir, a plain file at the root) — starts the real Python
handler in-process over it (``runtime.STATE_ROOT``/``LOGS_DIR``/``TASKS_ROOT``)
and ``belphegord`` with
``BELPHEGOR_STATE_ROOT``/``BELPHEGOR_TASKS_ROOT``, then sends the same fifteen
requests to both. Status and the masked JSON body are diffed; only the seeded
roots, ``mtime`` values and stray absolute paths are masked, while sizes,
counts, names, line contents and ordering must match exactly.

    python3 tools/parity/overview_parity.py              # build + compare
    python3 tools/parity/overview_parity.py --no-build   # reuse the binary
    python3 tools/parity/overview_parity.py --python-only # harness self-check

``--python-only`` starts no Rust side: it pins every case's Python status and
proves the mask erases the seeded root, so the fixture and normalizer can be
verified while the Rust routes are still missing.

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/server not
ready).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import check_parity  # noqa: E402
import check_rust  # noqa: E402
from belphegor import overview, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402

TASKS_PATH = "/api/tasks"
LOGS_PATH = "/api/logs"
DEFAULT_TIMEOUT = 10.0

# The readable log the cases pin, and the long one the tail caps need.
KNOWN_LOG = "ses_alpha"
LONG_LOG = "ses_gamma"
LONG_LOG_LINES = 1205  # > 1000, so `tail=99999` clamps to a visible slice
# Fixed stamps: `list_recent_logs` orders newest-first, and mtime itself is
# masked, so only the relative order is the contract.
LOG_EPOCH = 1_700_000_000

TMP_MASK = "<tmp>"
MTIME_MASK = "<mtime>"
PATH_MASK = "<path>"
_ABS_PATH_RE = re.compile(r"(?<![\w<>])/(?:[^\s\"',]+)")
RUNTIME_GLOBALS = ("STATE_ROOT", "LOGS_DIR", "TASKS_ROOT")


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- mask --------------------------------------------------------------------


def mask_string(value: str, roots: tuple[str, ...]) -> str:
    """Replace each seeded root, then any leftover absolute path."""
    for root in roots:
        value = value.replace(root, TMP_MASK)
    return _ABS_PATH_RE.sub(PATH_MASK, value)


def normalize(payload, roots: tuple[str, ...]):
    """Mask roots, ``mtime`` values and absolute paths; everything else is exact."""
    if isinstance(payload, dict):
        return {
            key: MTIME_MASK if key == "mtime" else normalize(value, roots)
            for key, value in payload.items()
        }
    if isinstance(payload, list):
        return [normalize(item, roots) for item in payload]
    if isinstance(payload, str):
        return mask_string(payload, roots)
    return payload


# --- fixture -----------------------------------------------------------------


def _write(path: Path, text: str, mtime: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def build_tree(root: Path) -> None:
    """Seed the one tree both servers read: ``state/logs`` and ``tasks``."""
    logs = root / "state" / "logs"
    _write(
        logs / f"{KNOWN_LOG}.jsonl",
        "".join(json.dumps({"i": i, "text": f"line {i}"}) + "\n" for i in range(3)),
        LOG_EPOCH,
    )
    _write(
        logs / "ses_beta.jsonl",
        json.dumps({"text": "x" * 300}) + "\n",
        LOG_EPOCH + 10,
    )
    _write(
        logs / f"{LONG_LOG}.jsonl",
        "".join(json.dumps({"i": i}) + "\n" for i in range(LONG_LOG_LINES)),
        LOG_EPOCH + 20,
    )
    # Neither is a session log: one other suffix, one nested dir.
    _write(logs / "notes.txt", "not a log\n", LOG_EPOCH + 30)
    _write(logs / "nested" / "ses_nested.jsonl", '{"i": -1}\n', LOG_EPOCH + 40)
    # `p.is_file()` follows links, so the inside link is listed and readable as
    # `link` (its target's size/mtime), while reading `escape`/`dl` is refused:
    # one leads out of the logs dir, the other dangles at a target outside it.
    _write(root / "outside.jsonl", '{"i": 99}\n', LOG_EPOCH - 10)
    (logs / "link.jsonl").symlink_to(logs / f"{KNOWN_LOG}.jsonl")
    (logs / "escape.jsonl").symlink_to(root / "outside.jsonl")
    (logs / "dl.jsonl").symlink_to(root / "missing.jsonl")

    tasks = root / "tasks"
    nested = tasks / "repo-task-a-wip"
    _write(nested / "a.txt", "aaaaa")  # 5 bytes
    _write(nested / "sub" / "b.txt", "bbbbbbb")  # 7 bytes, one level deeper
    _write(tasks / "task-b" / "c.bin", "ccc")  # 3 bytes
    (tasks / "empty-dir").mkdir(parents=True)  # 0 bytes, still a dir entry
    _write(tasks / "plain.txt", "root")  # 4 bytes, counted, never a dir entry
    # Symlinks are skipped on both sides: the dir is not a dir entry and neither
    # payload adds its target's bytes twice.
    (tasks / "link-dir").symlink_to(nested, target_is_directory=True)
    (tasks / "link-file.txt").symlink_to(tasks / "plain.txt")


# --- requests ----------------------------------------------------------------


def request_cases() -> list[dict]:
    """The fifteen requests; ``expect`` is the Python status each must answer."""
    return [
        {"path": TASKS_PATH, "expect": 200},
        {"path": TASKS_PATH + "?force=1", "expect": 200},
        {"path": LOGS_PATH, "expect": 200},
        {"path": f"{LOGS_PATH}?id={KNOWN_LOG}", "expect": 200},
        {"path": f"{LOGS_PATH}?id={LONG_LOG}&tail=2", "expect": 200},
        {"path": f"{LOGS_PATH}?id={KNOWN_LOG}&tail=0", "expect": 200},  # clamps to 1
        {"path": f"{LOGS_PATH}?id={LONG_LOG}&tail=99999", "expect": 200},  # clamps to 1000
        # No tail at all and a non-numeric one both fall back to 200 lines.
        {"path": f"{LOGS_PATH}?id={LONG_LOG}", "expect": 200},
        {"path": f"{LOGS_PATH}?id={LONG_LOG}&tail=nope", "expect": 200},
        # A link inside the logs dir is a readable log; the escape and the
        # dangling link both resolve outside it.
        {"path": f"{LOGS_PATH}?id=link", "expect": 200},
        {"path": f"{LOGS_PATH}?id=escape", "expect": 400},
        {"path": f"{LOGS_PATH}?id=dl", "expect": 400},
        {"path": f"{LOGS_PATH}?id=missing", "expect": 404},
        {"path": f"{LOGS_PATH}?id=../etc/passwd", "expect": 400},
        {"path": f"{LOGS_PATH}?id=bad/name", "expect": 400},
    ]


def request(base_url: str, path: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Fetch one path verbatim (no urljoin: the query is part of the contract)."""
    url = base_url.rstrip("/") + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "body": None, "error": str(exc)}
    try:
        return {"status": status, "body": json.loads(body), "error": None}
    except (ValueError, UnicodeDecodeError) as exc:
        return {"status": status, "body": None, "error": f"body is not JSON: {exc}: {body[:200]!r}"}


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over the shared tree."""

    def __init__(self, tree: Path):
        self.tree = tree
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.saved = {name: getattr(runtime, name) for name in RUNTIME_GLOBALS}
        runtime.STATE_ROOT = self.tree / "state"
        runtime.LOGS_DIR = runtime.STATE_ROOT / "logs"
        runtime.TASKS_ROOT = self.tree / "tasks"
        overview.invalidate_tasks_cache()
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
        for name, value in self.saved.items():
            setattr(runtime, name, value)
        overview.invalidate_tasks_cache()
        return False


class RustServer:
    """``belphegord`` on a free port over the same tree, isolated from the host."""

    def __init__(self, tree: Path, verbose: bool = False):
        self.tree = tree
        self.verbose = verbose
        self.proc: subprocess.Popen | None = None
        self.tail: list[str] = []
        self.base_url = ""

    def __enter__(self) -> "RustServer":
        if not check_rust.BINARY.is_file():
            raise SetupError(f"binary missing: {check_rust.BINARY}")
        port = check_rust.free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        env = check_rust.server_env(self.tree, self.tree / "board.sqlite3")
        env["BELPHEGOR_STATE_ROOT"] = str(self.tree / "state")
        env["BELPHEGOR_TASKS_ROOT"] = str(self.tree / "tasks")
        self.proc = subprocess.Popen(
            [str(check_rust.BINARY), "--bind", "127.0.0.1", "--port", str(port)],
            env=env,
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


def diff_reference(case: dict, python: dict) -> list[str]:
    """The Python answer must be the pinned status and parse as JSON."""
    if python["error"]:
        return [f"python: {python['error']}"]
    if python["status"] != case["expect"]:
        return [f"python status: {case['expect']!r} != {python['status']!r}"]
    return []


def diff_answers(python: dict, rust: dict, roots: tuple[str, ...]) -> list[str]:
    """Diff one request pair: status, then the masked body."""
    diffs: list[str] = []
    for side, result in (("python", python), ("rust", rust)):
        if result["error"]:
            diffs.append(f"{side}: {result['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    diffs.extend(
        check_parity.compare(
            normalize(python["body"], roots), normalize(rust["body"], roots)
        )
    )
    return diffs


def _emit(path: str, diffs: list[str]) -> bool:
    """Print one `OK`/`DIFF` line plus its diff lines; True when it differed."""
    if not diffs:
        print(f"OK {path}")
        return False
    print(f"DIFF {path}")
    for line in diffs:
        print(f"  {line}")
    return True


def run_compare(
    python_url: str,
    rust_url: str,
    cases: list[dict],
    roots: tuple[str, ...],
    timeout: float = DEFAULT_TIMEOUT,
) -> int:
    """Send every case to both URLs; exit 0 when all match, 1 on any diff."""
    failed = 0
    for case in cases:
        path = case["path"]
        python = request(python_url, path, timeout)
        diffs = diff_reference(case, python)
        if not diffs:
            diffs = diff_answers(python, request(rust_url, path, timeout), roots)
        failed += _emit(path, diffs)
    print(f"overview parity: {len(cases) - failed}/{len(cases)} requests OK")
    return 1 if failed else 0


def run_python_only(
    python_url: str,
    cases: list[dict],
    roots: tuple[str, ...],
    timeout: float = DEFAULT_TIMEOUT,
) -> int:
    """Pin every Python status and prove the mask erases the seeded root."""
    failed = 0
    for case in cases:
        path = case["path"]
        python = request(python_url, path, timeout)
        diffs = diff_reference(case, python)
        if not diffs:
            masked = normalize(python["body"], roots)
            text = json.dumps(masked, sort_keys=True)
            diffs = [
                f"masked body still contains {root!r}"
                for root in roots
                if root in text
            ]
            if normalize(masked, roots) != masked:
                diffs.append("normalize is not idempotent")
        failed += _emit(path, diffs)
    print(f"overview parity: {len(cases) - failed}/{len(cases)} requests OK (python-only)")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare /api/tasks and /api/logs on Python and belphegord."
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python side and check the mask",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="stream the server's output"
    )
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "overview_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(f"overview_parity: cargo build failed (exit {code})", file=sys.stderr)
                return 2
        if not check_rust.BINARY.is_file():
            print(f"overview_parity: binary missing: {check_rust.BINARY}", file=sys.stderr)
            return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-overview-parity-") as tmp_name:
        tree = Path(tmp_name).resolve()
        build_tree(tree)
        roots = (str(tree),)
        cases = request_cases()
        try:
            with PythonServer(tree) as python:
                if args.python_only:
                    return run_python_only(python.base_url, cases, roots)
                with RustServer(tree, verbose=args.verbose) as rust:
                    return run_compare(python.base_url, rust.base_url, cases, roots)
        except SetupError as exc:
            print(f"overview_parity: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
