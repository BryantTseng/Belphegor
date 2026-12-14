#!/usr/bin/env python3
"""Prove the prompt override routes answer alike on Python and Rust.

Runs one stateful sequence of ``GET /api/prompts``, ``POST /api/prompts``,
``POST /api/prompts/reset`` and ``POST /api/prompts/card`` against the real
Python handler in-process and ``belphegord``, each over its own fresh temp tree
so writes never interfere. The sequence covers the initial default view, saving
an override, replacing it, resetting one unit, resetting all units (leaving card
extras), per-card save/order/blank-delete, unknown units and placeholders, byte
caps (unit/card and the store cap), exact ``all is true`` reset handling and
bad JSON/body parsing cases.

Every case compares HTTP status, parsed JSON, key order and the raw body (only
the temp root is masked), then the store file: existence, exact bytes, mode
``0600`` and no leftover temp file. ``--python-only`` pins the Python statuses
and proves the masking, so the fixture can be checked before Rust routes exist.

    python3 tools/parity/prompts_parity.py              # build + compare
    python3 tools/parity/prompts_parity.py --no-build   # reuse the binary
    python3 tools/parity/prompts_parity.py --python-only # harness self-check

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/server not
ready).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

# ``runtime`` indexes WEBHOOK_SECRET at import; a scenario replaces ``runtime.ENV``
# before any request is served.
os.environ.setdefault("WEBHOOK_SECRET", "parity-bootstrap")

import check_parity  # noqa: E402
import check_rust  # noqa: E402
import config as config_mod  # noqa: E402
from belphegor import runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402

PROMPTS_PATH = "/api/prompts"
RESET_PATH = "/api/prompts/reset"
CARD_PATH = "/api/prompts/card"
DEFAULT_TIMEOUT = 10.0
MAX_UNIT_BYTES = 64 * 1024
BIG_CARD = "x" * MAX_UNIT_BYTES
TMP_MASK = "<tmp>"


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- mask --------------------------------------------------------------------


def mask_string(value: str, roots: tuple[str, ...]) -> str:
    for root in roots:
        value = value.replace(root, TMP_MASK)
    return value


def normalize(payload, roots: tuple[str, ...]):
    if isinstance(payload, dict):
        return {key: normalize(value, roots) for key, value in payload.items()}
    if isinstance(payload, list):
        return [normalize(item, roots) for item in payload]
    if isinstance(payload, str):
        return mask_string(payload, roots)
    return payload


def diff_bodies(python_raw: str, rust_raw: str, roots: tuple[str, ...]) -> list[str]:
    left = mask_string(python_raw, roots)
    right = mask_string(rust_raw, roots)
    if left == right:
        return []
    index = next(
        (i for i, (a, b) in enumerate(zip(left, right)) if a != b),
        min(len(left), len(right)),
    )
    return [f"raw body: byte {index}: {left[index:index + 60]!r} != {right[index:index + 60]!r}"]


def json_body(value) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


# --- fixture -----------------------------------------------------------------


def server_env(tree: Path) -> dict[str, str]:
    env = check_rust.server_env(tree, tree / "board.sqlite3")
    env["BELPHEGOR_STATE_ROOT"] = str(tree / "state")
    return env


def store_file(tree: Path) -> Path:
    return tree / "state" / "prompt-overrides.json"


def store_snapshot(tree: Path) -> dict:
    path = store_file(tree)
    parent = path.parent
    temps = (
        sorted(entry.name for entry in parent.iterdir() if entry.name.endswith(".tmp"))
        if parent.is_dir()
        else []
    )
    if not path.exists():
        return {"exists": False, "bytes": None, "mode": None, "temps": temps}
    return {
        "exists": True,
        "bytes": path.read_bytes(),
        "mode": stat.S_IMODE(path.stat().st_mode),
        "temps": temps,
    }


# --- requests ----------------------------------------------------------------


def request_cases() -> list[dict]:
    big_limit = "x" * (MAX_UNIT_BYTES + 1)
    cases: list[dict] = [
        {"name": "GET initial", "method": "GET", "path": PROMPTS_PATH, "expect": 200},
        {
            "name": "save override",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": json_body({"id": "task.header", "text": "# {{title}} é\n"}),
            "expect": 200,
        },
        {"name": "GET after save", "method": "GET", "path": PROMPTS_PATH, "expect": 200},
        {
            "name": "save override strips id",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": json_body({"id": " task.header ", "text": "Hello {{title}}"}),
            "expect": 200,
        },
        {
            "name": "save placeholder with spaces",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": json_body(
                {
                    "id": "system.limits",
                    "text": "Limit {{timeout_minutes}} {{ turns_note }}",
                }
            ),
            "expect": 200,
        },
        {
            "name": "reset one",
            "method": "POST",
            "path": RESET_PATH,
            "body": json_body({"id": "task.header"}),
            "expect": 200,
        },
        {
            "name": "reset one no-op",
            "method": "POST",
            "path": RESET_PATH,
            "body": json_body({"id": "task.header"}),
            "expect": 200,
        },
        {
            "name": "card save c2",
            "method": "POST",
            "path": CARD_PATH,
            "body": json_body({"card_id": "c2", "text": "second"}),
            "expect": 200,
        },
        {
            "name": "card save c1 strips id",
            "method": "POST",
            "path": CARD_PATH,
            "body": json_body({"card_id": " c1 ", "text": " first "}),
            "expect": 200,
        },
        {
            "name": "GET card order",
            "method": "GET",
            "path": PROMPTS_PATH,
            "expect": 200,
        },
        {
            "name": "card blank delete c1",
            "method": "POST",
            "path": CARD_PATH,
            "body": json_body({"card_id": "c1", "text": "   "}),
            "expect": 200,
        },
        {
            "name": "reset all leaves cards",
            "method": "POST",
            "path": RESET_PATH,
            "body": json_body({"all": True}),
            "expect": 200,
        },
        {
            "name": "reset all no-op",
            "method": "POST",
            "path": RESET_PATH,
            "body": json_body({"all": True}),
            "expect": 200,
        },
        {
            "name": "reset all string is not boolean",
            "method": "POST",
            "path": RESET_PATH,
            "body": json_body({"all": "true"}),
            "expect": 400,
        },
        {
            "name": "reset needs id or all",
            "method": "POST",
            "path": RESET_PATH,
            "body": json_body({}),
            "expect": 400,
        },
        {
            "name": "reset unknown unit",
            "method": "POST",
            "path": RESET_PATH,
            "body": json_body({"id": "missing.unit"}),
            "expect": 400,
        },
        {
            "name": "save unknown unit",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": json_body({"id": "missing.unit", "text": "x"}),
            "expect": 400,
        },
        {
            "name": "save unknown placeholders",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": json_body(
                {"id": "task.header", "text": "{{z}} {{a}} {{Task_ID}}"}
            ),
            "expect": 400,
        },
        {
            "name": "unit text byte cap",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": json_body({"id": "task.header", "text": big_limit}),
            "expect": 400,
        },
        {
            "name": "save non-string text",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": json_body({"id": "task.header", "text": 123}),
            "expect": 400,
        },
        {
            "name": "save blank id",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": json_body({"id": "   ", "text": "x"}),
            "expect": 400,
        },
        {
            "name": "save numeric id coerces to string",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": json_body({"id": 123, "text": "x"}),
            "expect": 400,
        },
        {
            "name": "card non-string text",
            "method": "POST",
            "path": CARD_PATH,
            "body": json_body({"card_id": "c2", "text": 123}),
            "expect": 400,
        },
        {
            "name": "card blank id",
            "method": "POST",
            "path": CARD_PATH,
            "body": json_body({"card_id": "", "text": "x"}),
            "expect": 400,
        },
        {
            "name": "card text byte cap",
            "method": "POST",
            "path": CARD_PATH,
            "body": json_body({"card_id": "c3", "text": big_limit}),
            "expect": 400,
        },
        {
            "name": "bad JSON body",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": b"{bad json",
            "expect": 400,
        },
        {
            "name": "array body",
            "method": "POST",
            "path": PROMPTS_PATH,
            "body": b"[]",
            "expect": 400,
        },
        {
            "name": "empty reset body",
            "method": "POST",
            "path": RESET_PATH,
            "body": b"",
            "expect": 400,
        },
        {
            "name": "null card body",
            "method": "POST",
            "path": CARD_PATH,
            "body": b"null",
            "expect": 400,
        },
        {
            "name": "card blank text deletes c2",
            "method": "POST",
            "path": CARD_PATH,
            "body": json_body({"card_id": "c2", "text": ""}),
            "expect": 200,
        },
    ]
    # Seven max-size cards fit under the 512 KiB store cap; the eighth trips it
    # after the store is already populated, without touching disk.
    for index in range(9):
        cases.append(
            {
                "name": f"store cap card {index}",
                "method": "POST",
                "path": CARD_PATH,
                "body": json_body({"card_id": f"big{index}", "text": BIG_CARD}),
                "expect": 200 if index < 7 else 400,
            }
        )
    return cases


def request(base_url: str, case: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    url = base_url.rstrip("/") + case["path"]
    data = case.get("body")
    method = case["method"]
    if data is not None or method == "POST":
        req = urllib.request.Request(url, data=data, method=method)
    else:
        req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status, raw_bytes = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw_bytes = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "body": None, "raw": None, "error": str(exc)}
    raw = raw_bytes.decode("utf-8", "replace")
    try:
        return {"status": status, "body": json.loads(raw), "raw": raw, "error": None}
    except ValueError as exc:
        return {
            "status": status,
            "body": None,
            "raw": raw,
            "error": f"body is not JSON: {exc}: {raw[:200]!r}",
        }


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over its own temp tree."""

    def __init__(self, tree: Path):
        self.tree = tree
        self.env = server_env(tree)
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.saved = {
            name: getattr(runtime, name) for name in ("CONFIG_FILE_PATH", "ENV")
        }
        config_path = Path(self.env["BELPHEGOR_CONFIG_FILE"])
        runtime.CONFIG_FILE_PATH = config_path
        runtime.ENV = config_mod.load_config_env(self.env, path=config_path)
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
        return False


class RustServer:
    """``belphegord`` on a free port over its own fresh temp tree."""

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
        self.proc = subprocess.Popen(
            [str(check_rust.BINARY), "--bind", "127.0.0.1", "--port", str(port)],
            env=server_env(self.tree),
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
    if python["error"]:
        return [f"python: {python['error']}"]
    if python["status"] != case["expect"]:
        return [f"python status: {case['expect']!r} != {python['status']!r}"]
    return []


def diff_answers(python: dict, rust: dict, roots: tuple[str, ...]) -> list[str]:
    diffs: list[str] = []
    for side, result in (("python", python), ("rust", rust)):
        if result["error"]:
            diffs.append(f"{side}: {result['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    left = normalize(python["body"], roots)
    right = normalize(rust["body"], roots)
    diffs.extend(check_parity.compare(left, right))
    diffs.extend(
        check_parity.compare_key_order(
            check_parity.key_order(left), check_parity.key_order(right)
        )
    )
    diffs.extend(diff_bodies(python["raw"], rust["raw"], roots))
    return diffs


def diff_store(python_snap: dict, rust_snap: dict) -> list[str]:
    diffs: list[str] = []
    for key in ("exists", "bytes", "mode", "temps"):
        if python_snap[key] != rust_snap[key]:
            if key == "bytes":
                diffs.append("store bytes differ")
            else:
                diffs.append(
                    f"store {key}: {python_snap[key]!r} != {rust_snap[key]!r}"
                )
    return diffs


def run_sequence(
    base_url: str,
    tree: Path,
    cases: list[dict],
    timeout: float = DEFAULT_TIMEOUT,
) -> list[tuple[dict, dict, dict]]:
    results = []
    for case in cases:
        answer = request(base_url, case, timeout)
        results.append((case, answer, store_snapshot(tree)))
    return results


def check_python_results(
    results: list[tuple[dict, dict, dict]], roots: tuple[str, ...]
) -> tuple[int, int, list[str]]:
    failed = 0
    problems: list[str] = []
    for case, python, snap in results:
        diffs = diff_reference(case, python)
        if python["raw"] is not None:
            masked = mask_string(python["raw"], roots)
            diffs.extend(
                f"masked body still contains {root!r}"
                for root in roots
                if root in masked
            )
        if snap["temps"]:
            diffs.append(f"leftover temp files: {snap['temps']!r}")
        if snap["exists"] and snap["mode"] != 0o600:
            diffs.append(f"store mode {snap['mode']:o} != 600")
        if diffs:
            failed += 1
            problems.append(f"DIFF {case['name']}")
            problems.extend(f"  {line}" for line in diffs)
        else:
            problems.append(f"OK {case['name']}")
    return len(results) - failed, len(results), problems


def run_compare(
    python_results: list[tuple[dict, dict, dict]],
    rust_results: list[tuple[dict, dict, dict]],
    roots: tuple[str, ...],
) -> int:
    failed = 0
    for (case, python, python_snap), (_, rust, rust_snap) in zip(
        python_results, rust_results
    ):
        diffs = diff_reference(case, python)
        if not diffs:
            diffs = diff_answers(python, rust, roots)
        if not diffs:
            diffs = diff_store(python_snap, rust_snap)
        if not diffs:
            print(f"OK {case['name']}")
        else:
            failed += 1
            print(f"DIFF {case['name']}")
            for line in diffs:
                print(f"  {line}")
    print(f"prompts parity: {len(python_results) - failed}/{len(python_results)} cases OK")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare prompt override routes on Python and belphegord."
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python side and check the mask/store",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="stream the server's output"
    )
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "prompts_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(
                    f"prompts_parity: cargo build failed (exit {code})",
                    file=sys.stderr,
                )
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"prompts_parity: binary missing: {check_rust.BINARY}", file=sys.stderr
            )
            return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-prompts-parity-") as tmp_name:
        base = Path(tmp_name).resolve()
        python_tree = base / "python"
        rust_tree = base / "rust"
        python_tree.mkdir()
        rust_tree.mkdir()
        cases = request_cases()
        roots = (str(python_tree), str(rust_tree))
        try:
            with PythonServer(python_tree) as python:
                python_results = run_sequence(python.base_url, python_tree, cases)
                if args.python_only:
                    ok, total, lines = check_python_results(
                        python_results, (str(python_tree),)
                    )
                    for line in lines:
                        print(line)
                    print(f"prompts parity: {ok}/{total} cases OK (python-only)")
                    return 1 if ok != total else 0
                with RustServer(rust_tree, verbose=args.verbose) as rust:
                    rust_results = run_sequence(rust.base_url, rust_tree, cases)
                    return run_compare(python_results, rust_results, roots)
        except SetupError as exc:
            print(f"prompts_parity: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
