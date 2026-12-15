#!/usr/bin/env python3
"""Prove ``GET /api/boards`` and card-detail ``workspace`` match on Python/Rust.

Seeds one temp tree both backends read: a SQLite board with repo/workdir boards
and scratch/general boards, ``repos/`` with single, multi-repo, unlinked, hidden
and case-mixed workdirs, an explicit ``BELPHEGOR_REPOS`` repo, and real git
task directories covering scratch/multi-repo/workdir selection, dirty
classification, ignored bridge dirs, missing and absent workspaces. Starts the
real Python handler in-process and ``belphegord`` over the same tree, then diffs
status, key order and exact JSON bodies.

    python3 tools/parity/boards_parity.py              # build + compare
    python3 tools/parity/boards_parity.py --no-build   # reuse the binary
    python3 tools/parity/boards_parity.py --python-only # pin the Python fixture

Exit codes: 0 clean, 1 any diff, 2 setup failure.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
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

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

import check_parity  # noqa: E402
import check_rust  # noqa: E402
from belphegor import liveness, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from providers.sqlite import SCHEMA, BuiltinBoard  # noqa: E402

PUBLIC_URL = "http://localhost:8787"
DEFAULT_TIMEOUT = 10.0
NOW = "2026-01-01T00:00:00Z"
STANDARD_COLUMNS = [
    "Backlog",
    "To-Do",
    "Queue",
    "Need Action",
    "Planning",
    "Doing",
    "Done",
]
RUNTIME_GLOBALS = (
    "BOARD",
    "TASKS_ROOT",
    "REPOS_ROOT",
    "EXPLICIT_REPOS",
    "STATE_ROOT",
    "LOGS_DIR",
    "REPORTS_DIR",
    "VERIFICATION_DIR",
)


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(path: Path, files: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    for name, body in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")


def _fake_repo(path: Path) -> None:
    (path / ".git").mkdir(parents=True, exist_ok=True)


def build_tree(tree: Path) -> None:
    """Seed the shared DB, repos/workdirs and git task directories."""
    repos = tree / "repos"
    tasks = tree / "tasks"
    extra = tree / "extra"
    state = tree / "state"
    attachments = tree / "attachments"
    for path in (repos, tasks, state, attachments):
        path.mkdir(parents=True, exist_ok=True)
    for name in ("clerk", "suite/api", "suite/web", "orphan", "CaseRepo", ".hidden"):
        _fake_repo(repos / name)
    _fake_repo(extra)

    # Scratch card: modified, added, deleted, untracked, plus ignored bridge dirs.
    scratch = tasks / "task-cardscratch1-dirty"
    _init_repo(scratch, {"tracked.txt": "one\n", "removed.txt": "gone\n"})
    (scratch / "tracked.txt").write_text("two\n", encoding="utf-8")
    (scratch / "removed.txt").unlink()
    (scratch / "new.txt").write_text("new\n", encoding="utf-8")
    (scratch / "staged.txt").write_text("staged\n", encoding="utf-8")
    _git(scratch, "add", "staged.txt")
    (scratch / ".agents").mkdir()
    (scratch / ".agents" / "SKILL.md").write_text("skill\n", encoding="utf-8")
    (scratch / ".kanban-attachments").mkdir()
    (scratch / ".kanban-attachments" / "a.bin").write_bytes(b"x")

    # Multi-repo umbrella card.
    umbrella = tasks / "belphegor-task-cardmulti2-multi"
    alpha = umbrella / "alpha"
    beta = umbrella / "beta"
    _init_repo(alpha, {"a.txt": "a\n"})
    _init_repo(beta, {"b.txt": "b\n"})
    (alpha / "a.txt").write_text("changed\n", encoding="utf-8")
    (beta / "new.txt").write_text("new\n", encoding="utf-8")

    # Resolved workdir card with an alphabetically earlier stale scratch dir.
    stale = tasks / "aaa-task-cardrepo5-stale"
    _init_repo(stale, {"stale.txt": "a\n"})
    (stale / "stale.txt").write_text("changed\n", encoding="utf-8")
    real = tasks / "clerk-task-cardrepo5-real"
    _init_repo(real, {"real.txt": "a\n"})
    (real / "real.txt").write_text("changed\n", encoding="utf-8")

    db_path = tree / "board.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO boards(id, name, position, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        [
            ("b1", "General", 0, NOW, NOW),
            ("b2", " CLERK ", 1, NOW, NOW),
            ("b3", "suite", 2, NOW, NOW),
            ("b4", "CASEREPO", 3, NOW, NOW),
            ("b5", "extra", 4, NOW, NOW),
        ],
    )
    lists = []
    for pos, name in enumerate(["To-Do", "Doing", "Done"], start=1):
        lists.append((f"l{pos}", "b1", name, "active", pos, NOW, NOW))
    for pos, name in enumerate(
        ["backlog", "To-Do", "queue", "need action", "planning", "Doing", "done"], start=1
    ):
        lists.append((f"c{pos}", "b2", name, "active", pos, NOW, NOW))
    for pos, name in enumerate(["Backlog", "To-Do", "Doing", "Done"], start=1):
        lists.append((f"s{pos}", "b3", name, "active", pos, NOW, NOW))
    for board, prefix in (("b4", "r"), ("b5", "e")):
        for pos, name in enumerate(STANDARD_COLUMNS, start=1):
            lists.append((f"{prefix}{pos}", board, name, "active", pos, NOW, NOW))
    conn.executemany(
        "INSERT INTO lists(id, board_id, name, type, position, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        lists,
    )
    cards = [
        ("cardscratch1", "Dirty scratch"),
        ("cardmulti2", "Multi repo"),
        ("cardmissing3", "Missing workspace"),
        ("cardnone4", "No workspace"),
        ("cardrepo5", "Resolved repo"),
    ]
    conn.executemany(
        "INSERT INTO cards(id, board_id, list_id, title, description, position, created_at, updated_at) "
        "VALUES (?, 'b1', 'l1', ?, '', 1, ?, ?)",
        [(cid, title, NOW, NOW) for cid, title in cards],
    )
    labels = [
        ("lb1", "scratch", 1),
        ("lb2", "worktree", 2),
        ("lb3", "repo:clerk", 3),
    ]
    conn.executemany(
        "INSERT INTO labels(id, board_id, title, color, position, created_at, updated_at) "
        "VALUES (?, 'b1', ?, '4f7cff', ?, ?, ?)",
        [(lid, title, pos, NOW, NOW) for lid, title, pos in labels],
    )
    conn.executemany(
        "INSERT INTO card_labels(card_id, label_id, created_at) VALUES (?, ?, ?)",
        [
            ("cardscratch1", "lb1", NOW),
            ("cardmulti2", "lb2", NOW),
            ("cardmissing3", "lb2", NOW),
            ("cardrepo5", "lb3", NOW),
            ("cardrepo5", "lb2", NOW),
        ],
    )
    conn.execute(
        "INSERT INTO board_meta(key, value) VALUES ('schema_version', '1'), ('created_at', ?)",
        (NOW,),
    )
    conn.commit()
    conn.close()


def request_cases() -> list[dict]:
    return [
        {"path": "/api/boards?force=1", "expect": 200},
        {"path": "/api/boards", "expect": 200},
        {"path": "/api/kanban/card?card_id=cardscratch1", "expect": 200},
        {"path": "/api/kanban/card?card_id=cardmulti2", "expect": 200},
        {"path": "/api/kanban/card?card_id=cardmissing3", "expect": 200},
        {"path": "/api/kanban/card?card_id=cardnone4", "expect": 200},
        {"path": "/api/kanban/card?card_id=cardrepo5", "expect": 200},
    ]


def request(base_url: str, path: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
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


class PythonServer:
    """The real Python handler in-process over the shared tree."""

    def __init__(self, tree: Path):
        self.tree = tree
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.board: BuiltinBoard | None = None
        self.saved: dict[str, object] = {}
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.saved = {name: getattr(runtime, name) for name in RUNTIME_GLOBALS}
        state = self.tree / "state"
        runtime.STATE_ROOT = state
        runtime.LOGS_DIR = state / "logs"
        runtime.REPORTS_DIR = state / "reports"
        runtime.VERIFICATION_DIR = state / "verification"
        runtime.TASKS_ROOT = self.tree / "tasks"
        runtime.REPOS_ROOT = self.tree / "repos"
        runtime.EXPLICIT_REPOS = {"extra": (self.tree / "extra").resolve()}
        self.board = BuiltinBoard(
            self.tree / "board.sqlite3",
            self.tree / "attachments",
            public_url=PUBLIC_URL,
            trigger_label="ai",
        )
        runtime.BOARD = self.board
        liveness.reset_cache()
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
        liveness.reset_cache()
        return False


class RustServer:
    """``belphegord`` over the same tree, isolated from the host."""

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
        env["BELPHEGOR_REPOS_ROOT"] = str(self.tree / "repos")
        env["BELPHEGOR_REPOS"] = f"extra={self.tree / 'extra'}"
        env["BELPHEGOR_PUBLIC_URL"] = PUBLIC_URL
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


def diff_answers(python: dict, rust: dict) -> list[str]:
    diffs: list[str] = []
    for side, result in (("python", python), ("rust", rust)):
        if result["error"]:
            diffs.append(f"{side}: {result['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    diffs.extend(
        check_parity.compare_key_order(
            check_parity.key_order(python["body"]),
            check_parity.key_order(rust["body"]),
        )
    )
    diffs.extend(check_parity.compare(python["body"], rust["body"]))
    return diffs


def run_compare(python_url: str, rust_url: str, cases: list[dict]) -> int:
    failed = 0
    for case in cases:
        path = case["path"]
        python = request(python_url, path)
        diffs: list[str] = []
        if python["error"]:
            diffs.append(f"python: {python['error']}")
        elif python["status"] != case["expect"]:
            diffs.append(f"python status: {case['expect']!r} != {python['status']!r}")
        if not diffs:
            diffs = diff_answers(python, request(rust_url, path))
        if diffs:
            failed += 1
            print(f"DIFF {path}")
            for line in diffs:
                print(f"  {line}")
        else:
            print(f"OK {path}")
    print(f"boards parity: {len(cases) - failed}/{len(cases)} requests OK")
    return 1 if failed else 0


def _check_keys(value: dict, keys: list[str], label: str) -> None:
    if list(value.keys()) != keys:
        raise AssertionError(f"{label} keys {list(value.keys())} != {keys}")


def run_python_only(python_url: str, cases: list[dict]) -> int:
    bodies = {}
    for case in cases:
        path = case["path"]
        python = request(python_url, path)
        if python["error"] or python["status"] != case["expect"]:
            print(f"DIFF {path}: {python}")
            return 1
        bodies[path] = python["body"]
        print(f"OK {path}")
    boards = bodies["/api/boards?force=1"]
    _check_keys(
        boards,
        [
            "boards",
            "unlinked_repos",
            "repos_root",
            "tasks_root",
            "standard_columns",
            "error",
        ],
        "overview",
    )
    if boards["error"] is not None or boards["standard_columns"] != STANDARD_COLUMNS:
        raise AssertionError(f"overview header mismatch: {boards}")
    rows = {row["name"]: row for row in boards["boards"]}
    if rows["General"]["mode"] != "scratch" or rows["General"]["repo_name"] is not None:
        raise AssertionError(f"General row: {rows['General']}")
    if rows["General"]["missing_columns"] != ["Backlog", "Queue", "Need Action", "Planning"]:
        raise AssertionError(f"General missing columns: {rows['General']}")
    if rows[" CLERK "]["mode"] != "worktree" or rows[" CLERK "]["repos"] != ["clerk"]:
        raise AssertionError(f"clerk row: {rows[' CLERK ']}")
    if rows["suite"]["repos"] != ["api", "web"]:
        raise AssertionError(f"suite row: {rows['suite']}")
    if rows["CASEREPO"]["repo_name"] != "caserepo":
        raise AssertionError(f"case row: {rows['CASEREPO']}")
    if rows["extra"]["repo_name"] != "extra":
        raise AssertionError(f"extra row: {rows['extra']}")
    if boards["unlinked_repos"] != [
        {"name": "orphan", "path": boards["unlinked_repos"][0]["path"], "repos": ["orphan"]}
    ]:
        raise AssertionError(f"unlinked: {boards['unlinked_repos']}")

    scratch = bodies["/api/kanban/card?card_id=cardscratch1"]["workspace"]
    _check_keys(
        scratch,
        [
            "mode",
            "path",
            "branch",
            "head",
            "dirty",
            "dirty_count",
            "dirty_files",
            "dirty_summary",
        ],
        "scratch workspace",
    )
    if (
        scratch["mode"] != "scratch"
        or scratch["dirty"] is not True
        or scratch["dirty_count"] != 4
        or scratch["dirty_summary"]
        != {"modified": 1, "added": 1, "deleted": 1, "untracked": 1}
        or sorted(scratch["dirty_files"])
        != ["new.txt", "removed.txt", "staged.txt", "tracked.txt"]
        or scratch["branch"] != "main"
        or not scratch["head"]
    ):
        raise AssertionError(f"scratch workspace: {scratch}")

    multi = bodies["/api/kanban/card?card_id=cardmulti2"]["workspace"]
    if (
        multi["dirty_count"] != 2
        or multi["dirty_files"] != ["alpha/a.txt", "beta/new.txt"]
        or multi["dirty_summary"]
        != {"modified": 1, "added": 0, "deleted": 0, "untracked": 1}
    ):
        raise AssertionError(f"multi workspace: {multi}")

    missing = bodies["/api/kanban/card?card_id=cardmissing3"]["workspace"]
    if missing != {
        "mode": "worktree",
        "path": None,
        "branch": None,
        "head": None,
        "dirty": None,
        "dirty_count": 0,
        "dirty_files": [],
        "dirty_summary": {"modified": 0, "added": 0, "deleted": 0, "untracked": 0},
    }:
        raise AssertionError(f"missing workspace: {missing}")
    if bodies["/api/kanban/card?card_id=cardnone4"]["workspace"] is not None:
        raise AssertionError("cardnone4 workspace must be null")
    resolved = bodies["/api/kanban/card?card_id=cardrepo5"]["workspace"]
    if resolved["dirty_files"] != ["real.txt"] or not resolved["path"].endswith(
        "/clerk-task-cardrepo5-real"
    ):
        raise AssertionError(f"resolved workspace: {resolved}")
    print(f"boards parity: {len(cases)}/{len(cases)} requests OK (python-only)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare /api/boards and card workspace on Python and belphegord."
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python fixture",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="stream the server's output"
    )
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "boards_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(f"boards_parity: cargo build failed (exit {code})", file=sys.stderr)
                return 2
        if not check_rust.BINARY.is_file():
            print(f"boards_parity: binary missing: {check_rust.BINARY}", file=sys.stderr)
            return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-boards-parity-") as tmp_name:
        tree = Path(tmp_name).resolve()
        build_tree(tree)
        cases = request_cases()
        try:
            with PythonServer(tree) as python:
                if args.python_only:
                    return run_python_only(python.base_url, cases)
                with RustServer(tree, verbose=args.verbose) as rust:
                    return run_compare(python.base_url, rust.base_url, cases)
        except (SetupError, AssertionError) as exc:
            print(f"boards_parity: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
