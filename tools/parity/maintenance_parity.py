#!/usr/bin/env python3
"""Prove ``POST /api/boards``, ``POST /api/service`` and
``POST /api/tasks/delete`` behave identically on Python and Rust.

Each side gets its own isolated temp tree (database cloned from one seeded
template, ``repos/``, ``tasks/``, ``state/`` and ``outside-dir/``) with equal
path lengths so response sizes and freed byte counts are comparable. The real
Python handler runs in-process over its side; ``belphegord`` runs over the
other. The same requests are sent to both and their masked status/body/key
order are diffed after every case, along with the full normalized SQLite rows
and the task/repo/outside file trees. Service actions are side-effect free on
the Rust side and their Python shutdown flags are reset after every request.

Coverage:
- boards: scratch creation (name trim/lower), worktree init+commit, local clone,
  duplicate, existing repo dir (scratch/worktree), bad mode/name, git failure
  from a bad local path and a local non-repo dir, non-string truthy git_url.
- service: restart, stop (with case/whitespace), bad action, empty/missing/null
  body, malformed JSON and a truthy non-object body.
- tasks delete: single (size accounting), all, repeated all, not found, invalid
  names/traversal, symlink escape, file target, and git worktree mainrepo prune.
- Python-only active-run refusals: single conflict and delete-all with sorted
  active ids; checked on both modes without sending them to Rust (the binary's
  active map is empty until the runner slice wires jobs).

    python3 tools/parity/maintenance_parity.py              # build + compare
    python3 tools/parity/maintenance_parity.py --no-build   # reuse the binary
    python3 tools/parity/maintenance_parity.py --python-only # harness self-check
    python3 tools/parity/maintenance_parity.py --verbose

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/server/fixture).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

# `runtime` indexes WEBHOOK_SECRET at import.
os.environ.setdefault("WEBHOOK_SECRET", "parity-bootstrap")

import check_parity  # noqa: E402
import check_rust  # noqa: E402
from belphegor import overview, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from providers.sqlite import BuiltinBoard  # noqa: E402

# The 500-path cases intentionally trigger server log.exception tracebacks.
logging.getLogger("bridge").setLevel(logging.CRITICAL)

BOARDS_PATH = "/api/boards"
SERVICE_PATH = "/api/service"
DELETE_PATH = "/api/tasks/delete"
DEFAULT_TIMEOUT = 20.0

PUBLIC_URL = "http://parity.example:8787"
TRIGGER_LABEL = "ai"
STANDARD_COLUMNS = [
    "Backlog",
    "To-Do",
    "Queue",
    "Need Action",
    "Planning",
    "Doing",
    "Done",
]

ROOT_MASK = "<root>"
ID_MASK = "<id>"
TS_MASK = "<ts>"
MTIME_MASK = "<mtime>"
_ID_RE = re.compile(r"\b\d{19}\b")
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

SIDE_NAMES = ("py-side", "rs-side")  # equal length: freed bytes match
RUNTIME_GLOBALS = (
    "BOARD",
    "AGENT",
    "TRIGGER_LABEL",
    "TASKS_ROOT",
    "STATE_ROOT",
    "LOGS_DIR",
    "REPORTS_DIR",
    "VERIFICATION_DIR",
    "REPOS_ROOT",
    "EXPLICIT_REPOS",
    "SHUTDOWN",
    "FORCE",
    "SHUTDOWN_STATE",
)


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- mask / normalize --------------------------------------------------------


def mask_string(value: str, roots: tuple[str, ...]) -> str:
    for root in sorted(roots, key=len, reverse=True):
        value = value.replace(root, ROOT_MASK)
    value = re.sub(r"board=\d{19}", f"board={ID_MASK}", value)
    if _TS_RE.match(value):
        return TS_MASK
    return _ID_RE.sub(ID_MASK, value)


def normalize(payload, roots: tuple[str, ...]):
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


class Side:
    def __init__(self, name: str, root: Path):
        self.name = name
        self.root = Path(root).resolve()
        self.db = self.root / "board.sqlite3"
        self.attachments = self.root / "attachments"
        self.state = self.root / "state"
        self.tasks = self.root / "tasks"
        self.repos = self.root / "repos"
        self.mainrepo = self.root / "mainrepo"
        self.outside = self.root / "outside-dir"
        self.not_a_repo = self.root / "not-a-repo"


def _write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)


def clone_db(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(dest, 0o600)


def git(args: list[str]) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", *args], capture_output=True, text=True, timeout=60
    )
    if result.returncode != 0:
        raise SetupError(
            f"git {' '.join(args)} failed ({result.returncode}): "
            f"{(result.stderr or result.stdout).strip()}"
        )
    return result


def build_template(tmp: Path) -> Path:
    template = tmp / "template"
    template.mkdir(parents=True)
    db_path = template / "board.sqlite3"
    board = BuiltinBoard(
        db_path,
        template / "attachments",
        public_url=PUBLIC_URL,
        trigger_label=TRIGGER_LABEL,
    )
    try:
        board.ensure_setup()
    finally:
        board.close()
    return db_path


def build_shared_origin(tmp: Path) -> Path:
    origin = tmp / "shared-origin"
    git(["init", "-b", "main", str(origin)])
    _write(origin / "README.md", "seed repo\n", 0o644)
    git(
        [
            "-c",
            "user.name=seed",
            "-c",
            "user.email=seed@example.test",
            "-C",
            str(origin),
            "add",
            "README.md",
        ]
    )
    git(
        [
            "-c",
            "user.name=seed",
            "-c",
            "user.email=seed@example.test",
            "-C",
            str(origin),
            "commit",
            "-m",
            "seed repo",
        ]
    )
    return origin


def seed_side(side: Side, template_db: Path) -> None:
    for directory in (
        side.state,
        side.tasks,
        side.repos,
        side.attachments,
        side.outside,
        side.not_a_repo,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    clone_db(template_db, side.db)

    _write(side.tasks / "task-single" / "a.txt", "aaaaa", 0o640)
    _write(side.tasks / "task-single" / "sub" / "b.txt", "bbbbbbb", 0o600)
    _write(side.tasks / "keep-dir" / "keep.txt", "unrelated\n", 0o644)
    (side.tasks / "empty-dir").mkdir()
    _write(side.tasks / "repo-task-55-wip" / "active.txt", "owned\n", 0o644)
    _write(side.tasks / "plain.txt", "root", 0o644)
    _write(side.outside / "outside.txt", "outside\n", 0o644)
    _write(side.not_a_repo / "marker.txt", "not git\n", 0o644)
    os.symlink(side.outside, side.tasks / "escape-link")

    (side.repos / "occupied").mkdir()
    _write(side.repos / "occupied" / "marker.txt", "occupied\n", 0o644)
    (side.repos / "scratchy").mkdir()

    git(["init", "-b", "main", str(side.mainrepo)])
    git(
        [
            "-c",
            "user.name=belphegor",
            "-c",
            "user.email=belphegor@localhost",
            "-C",
            str(side.mainrepo),
            "commit",
            "--allow-empty",
            "-m",
            "Initial commit",
        ]
    )
    git(
        [
            "-C",
            str(side.mainrepo),
            "worktree",
            "add",
            str(side.tasks / "repo-task-300-wt"),
            "-b",
            "wt-branch",
        ]
    )


# --- snapshots ---------------------------------------------------------------


def read_tables(db: Path, roots: tuple[str, ...]) -> dict:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        names = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        tables = {}
        for name in names:
            rows = [
                dict(row)
                for row in conn.execute(
                    f'SELECT * FROM "{name}" ORDER BY rowid'
                ).fetchall()
            ]
            tables[name] = normalize(rows, roots)
        return tables
    finally:
        conn.close()


def walk_tree(root: Path, roots: tuple[str, ...], skip_names=()) -> list[dict]:
    rows: list[dict] = []
    if not root.is_dir():
        return rows

    def visit(directory: Path) -> None:
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            if path.name in skip_names:
                continue
            rel = path.relative_to(root).as_posix()
            st = path.lstat()
            mode = oct(st.st_mode & 0o777)
            if path.is_symlink():
                rows.append(
                    {
                        "path": rel,
                        "kind": "link",
                        "mode": mode,
                        "target": mask_string(os.readlink(path), roots),
                    }
                )
            elif path.is_dir():
                rows.append({"path": rel, "kind": "dir", "mode": mode})
                visit(path)
            else:
                data = path.read_bytes()
                # Git pointer files embed each side's temp root, so mask it
                # before hashing or the two trees can never compare equal.
                for prefix in sorted(roots, key=len, reverse=True):
                    data = data.replace(prefix.encode(), ROOT_MASK.encode())
                rows.append(
                    {
                        "path": rel,
                        "kind": "file",
                        "mode": mode,
                        "size": st.st_size,
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                )

    visit(root)
    return sorted(rows, key=lambda row: row["path"])


def repos_layout(side: Side) -> list[dict]:
    roots = (str(side.root),)
    if not side.repos.is_dir():
        return []
    rows = []
    for repo in sorted(
        (path for path in side.repos.iterdir() if path.is_dir()),
        key=lambda path: path.name,
    ):
        rows.append(
            {
                "name": repo.name,
                "git": (repo / ".git").exists(),
                "tree": walk_tree(repo, roots, skip_names=(".git",)),
            }
        )
    return rows


def snapshot_side(side: Side) -> dict:
    roots = (str(side.root),)
    return {
        "tables": read_tables(side.db, roots),
        "tasks": walk_tree(side.tasks, roots),
        "repos": repos_layout(side),
        "outside": walk_tree(side.outside, roots),
    }


# --- requests ----------------------------------------------------------------


def _case(
    name: str,
    path: str,
    payload,
    expect: int,
    *,
    no_write: bool = False,
    error: str | None = None,
    error_prefix: str | None = None,
    keys: list[str] | None = None,
    verify=None,
) -> dict:
    return {
        "name": name,
        "path": path,
        "payload": payload,
        "expect": expect,
        "no_write": no_write,
        "error": error,
        "error_prefix": error_prefix,
        "keys": keys,
        "verify": verify,
    }


def verify_board_success(name: str, mode: str, path_suffix: str):
    def verify(body: dict) -> list[str]:
        diffs: list[str] = []
        board = body.get("board")
        if not isinstance(board, dict):
            return [f"board is not an object: {board!r}"]
        expected_board_keys = ["id", "name", "url", "columns", "card_count"]
        if list(board.keys()) != expected_board_keys:
            diffs.append(f"board keys {list(board.keys())!r} != {expected_board_keys!r}")
        if board.get("id") != ID_MASK:
            diffs.append(f"board id {board.get('id')!r} != {ID_MASK!r}")
        if board.get("name") != name:
            diffs.append(f"board name {board.get('name')!r} != {name!r}")
        expected_url = f"{PUBLIC_URL}/kanban#board={ID_MASK}"
        if board.get("url") != expected_url:
            diffs.append(f"board url {board.get('url')!r} != {expected_url!r}")
        if board.get("columns") != STANDARD_COLUMNS:
            diffs.append(f"board columns {board.get('columns')!r}")
        if board.get("card_count") != 0:
            diffs.append(f"board card_count {board.get('card_count')!r} != 0")
        if body.get("mode") != mode:
            diffs.append(f"mode {body.get('mode')!r} != {mode!r}")
        expected_path = f"{ROOT_MASK}/{path_suffix}"
        if body.get("path") != expected_path:
            diffs.append(f"path {body.get('path')!r} != {expected_path!r}")
        return diffs

    return verify


def verify_service_success(message: str):
    def verify(body: dict) -> list[str]:
        diffs = []
        if body.get("message") != message:
            diffs.append(f"message {body.get('message')!r} != {message!r}")
        return diffs

    return verify


def verify_single_delete(body: dict) -> list[str]:
    diffs: list[str] = []
    if body.get("deleted") != "task-single":
        diffs.append(f"deleted {body.get('deleted')!r}")
    if body.get("path") != f"{ROOT_MASK}/tasks/task-single":
        diffs.append(f"path {body.get('path')!r}")
    if body.get("freed_bytes") != 12:
        diffs.append(f"freed_bytes {body.get('freed_bytes')!r} != 12")
    overview_body = body.get("tasks_overview") or {}
    expected_overview_keys = [
        "root",
        "exists",
        "total_bytes",
        "count",
        "dirs",
    ]
    if list(overview_body.keys()) != expected_overview_keys:
        diffs.append(f"tasks_overview keys {list(overview_body.keys())!r}")
    if overview_body.get("root") != f"{ROOT_MASK}/tasks":
        diffs.append(f"tasks_overview root {overview_body.get('root')!r}")
    if overview_body.get("exists") is not True:
        diffs.append("tasks_overview exists is not true")
    names = [row.get("name") for row in overview_body.get("dirs") or []]
    expected_names = [
        "empty-dir",
        "keep-dir",
        "repo-task-300-wt",
        "repo-task-55-wip",
    ]
    if names != expected_names:
        diffs.append(f"tasks_overview dirs {names!r} != {expected_names!r}")
    if overview_body.get("count") != len(expected_names):
        diffs.append(f"tasks_overview count {overview_body.get('count')!r}")
    if not isinstance(overview_body.get("total_bytes"), int):
        diffs.append("tasks_overview total_bytes is not an int")
    return diffs


def verify_all_delete(expected_deleted: list[str], expected_freed_zero: bool):
    def verify(body: dict) -> list[str]:
        diffs: list[str] = []
        if body.get("deleted") != expected_deleted:
            diffs.append(f"deleted {body.get('deleted')!r} != {expected_deleted!r}")
        freed = body.get("freed_bytes")
        if expected_freed_zero:
            if freed != 0:
                diffs.append(f"freed_bytes {freed!r} != 0")
        elif not isinstance(freed, int) or freed <= 0:
            diffs.append(f"freed_bytes {freed!r} is not a positive int")
        if body.get("failed") != []:
            diffs.append(f"failed {body.get('failed')!r} != []")
        overview_body = body.get("tasks_overview") or {}
        if overview_body.get("root") != f"{ROOT_MASK}/tasks":
            diffs.append(f"tasks_overview root {overview_body.get('root')!r}")
        if overview_body.get("count") != 0:
            diffs.append(f"tasks_overview count {overview_body.get('count')!r} != 0")
        if overview_body.get("dirs") != []:
            diffs.append(f"tasks_overview dirs {overview_body.get('dirs')!r} != []")
        if overview_body.get("total_bytes") != 4:
            diffs.append(
                f"tasks_overview total_bytes {overview_body.get('total_bytes')!r} != 4"
            )
        return diffs

    return verify


def verify_git_failure_path(body: dict) -> list[str]:
    error = str(body.get("error") or "")
    diffs = []
    if not error.startswith("git failed: "):
        diffs.append(f"error does not start with 'git failed: ': {error!r}")
    if ROOT_MASK not in error:
        diffs.append(f"error does not name the masked side path: {error!r}")
    return diffs


def request_cases(shared_origin: Path) -> list[dict]:
    restart = "Restarting Belphegor after active runs finish..."
    stop = "Stopping Belphegor after active runs finish..."
    return [
        # ---- service
        _case(
            "service_restart",
            SERVICE_PATH,
            {"action": "restart"},
            200,
            no_write=True,
            keys=["ok", "message"],
            verify=verify_service_success(restart),
        ),
        _case(
            "service_stop",
            SERVICE_PATH,
            {"action": "stop"},
            200,
            no_write=True,
            keys=["ok", "message"],
            verify=verify_service_success(stop),
        ),
        _case(
            "service_whitespace_case",
            SERVICE_PATH,
            {"action": "  STOP "},
            200,
            no_write=True,
            keys=["ok", "message"],
            verify=verify_service_success(stop),
        ),
        _case(
            "service_bad",
            SERVICE_PATH,
            {"action": "Bogus"},
            400,
            no_write=True,
            keys=["error"],
            error="Unsupported service action: 'bogus'",
        ),
        _case(
            "service_empty_object",
            SERVICE_PATH,
            {},
            400,
            no_write=True,
            keys=["error"],
            error="Unsupported service action: ''",
        ),
        _case(
            "service_null_body",
            SERVICE_PATH,
            b"null",
            400,
            no_write=True,
            keys=["error"],
            error="Unsupported service action: ''",
        ),
        _case(
            "service_list_body",
            SERVICE_PATH,
            b'["x"]',
            400,
            no_write=True,
            keys=["error"],
            error="'list' object has no attribute 'get'",
        ),
        _case(
            "service_malformed_json",
            SERVICE_PATH,
            b"{not json",
            400,
            no_write=True,
            keys=["error"],
            error="Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
        # ---- boards
        _case(
            "board_scratch_create",
            BOARDS_PATH,
            {"name": "  Ideas  ", "mode": "scratch"},
            200,
            keys=["ok", "board", "path", "mode"],
            verify=verify_board_success("ideas", "scratch", "tasks"),
        ),
        _case(
            "board_duplicate",
            BOARDS_PATH,
            {"name": "IDEAS", "mode": "scratch"},
            400,
            no_write=True,
            keys=["error"],
            error="A board named 'ideas' already exists",
        ),
        _case(
            "board_bad_mode",
            BOARDS_PATH,
            {"name": "ideas2", "mode": "bogus"},
            400,
            no_write=True,
            keys=["error"],
            error="mode must be 'worktree' or 'scratch'",
        ),
        _case(
            "board_bad_name",
            BOARDS_PATH,
            {"name": "Bad Name!", "mode": "scratch"},
            400,
            no_write=True,
            keys=["error"],
            error="Board name must be lowercase letters, digits, '.', '_' or '-' (max 64 chars)",
        ),
        _case(
            "board_scratch_dir_exists",
            BOARDS_PATH,
            {"name": "scratchy", "mode": "scratch"},
            400,
            no_write=True,
            keys=["error"],
            error=f"Directory exists under the repos root: {ROOT_MASK}/repos/scratchy — pick another name or create a repo board",
        ),
        _case(
            "board_worktree_dir_exists",
            BOARDS_PATH,
            {"name": "occupied", "mode": "worktree"},
            400,
            no_write=True,
            keys=["error"],
            error=f"Directory already exists: {ROOT_MASK}/repos/occupied",
        ),
        _case(
            "board_worktree_create",
            BOARDS_PATH,
            {"name": "worktree-one"},
            200,
            keys=["ok", "board", "path", "mode"],
            verify=verify_board_success(
                "worktree-one", "worktree", "repos/worktree-one"
            ),
        ),
        _case(
            "board_clone_create",
            BOARDS_PATH,
            {"name": "cloned", "git_url": str(shared_origin)},
            200,
            keys=["ok", "board", "path", "mode"],
            verify=verify_board_success("cloned", "worktree", "repos/cloned"),
        ),
        _case(
            "board_git_bad_path",
            BOARDS_PATH,
            lambda side: {
                "name": "badclone",
                "git_url": str(side.root / "missing-origin"),
            },
            400,
            no_write=True,
            keys=["error"],
            error_prefix="git failed: ",
            verify=verify_git_failure_path,
        ),
        _case(
            "board_git_not_a_repo",
            BOARDS_PATH,
            lambda side: {
                "name": "badrepo",
                "git_url": str(side.not_a_repo),
            },
            400,
            no_write=True,
            keys=["error"],
            error_prefix="git failed: ",
            verify=verify_git_failure_path,
        ),
        _case(
            "board_git_url_type",
            BOARDS_PATH,
            {"name": "badurl", "git_url": 123},
            500,
            no_write=True,
            keys=["error"],
            error="'int' object has no attribute 'strip'",
        ),
        _case(
            "boards_non_object_body",
            BOARDS_PATH,
            b"[1]",
            500,
            no_write=True,
            keys=["error"],
            error="'list' object has no attribute 'get'",
        ),
        # ---- tasks delete
        _case(
            "task_traversal",
            DELETE_PATH,
            {"name": "../outside-dir"},
            400,
            no_write=True,
            keys=["error"],
            error="Invalid task directory name",
        ),
        _case(
            "task_empty_name",
            DELETE_PATH,
            {"name": ""},
            400,
            no_write=True,
            keys=["error"],
            error="Invalid task directory name",
        ),
        _case(
            "task_all_int_not_true",
            DELETE_PATH,
            {"all": 1},
            400,
            no_write=True,
            keys=["error"],
            error="Invalid task directory name",
        ),
        _case(
            "task_not_found",
            DELETE_PATH,
            {"name": "missing"},
            404,
            no_write=True,
            keys=["error"],
            error="Task directory not found: missing",
        ),
        _case(
            "task_file_not_dir",
            DELETE_PATH,
            {"name": "plain.txt"},
            404,
            no_write=True,
            keys=["error"],
            error="Task directory not found: plain.txt",
        ),
        _case(
            "task_symlink_escape",
            DELETE_PATH,
            {"name": "escape-link"},
            400,
            no_write=True,
            keys=["error"],
            error="Invalid task directory path",
        ),
        _case(
            "task_single_delete",
            DELETE_PATH,
            {"name": "task-single"},
            200,
            keys=["ok", "deleted", "path", "freed_bytes", "tasks_overview"],
            verify=verify_single_delete,
        ),
        _case(
            "task_all_delete",
            DELETE_PATH,
            {"all": True},
            200,
            keys=["ok", "deleted", "freed_bytes", "failed", "tasks_overview"],
            verify=verify_all_delete(
                [
                    "empty-dir",
                    "keep-dir",
                    "repo-task-300-wt",
                    "repo-task-55-wip",
                ],
                False,
            ),
        ),
        _case(
            "task_all_delete_again",
            DELETE_PATH,
            {"all": True},
            200,
            keys=["ok", "deleted", "freed_bytes", "failed", "tasks_overview"],
            verify=verify_all_delete([], True),
        ),
    ]


def send_request(base_url: str, case: dict, side: Side, timeout: float) -> dict:
    payload = case["payload"]
    if callable(payload):
        payload = payload(side)
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        base_url.rstrip("/") + case["path"],
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "body": None, "raw": None, "error": str(exc)}
    text = raw.decode("utf-8", "replace")
    try:
        body_json = json.loads(text)
    except ValueError as exc:
        return {
            "status": status,
            "body": None,
            "raw": text,
            "error": f"body is not JSON: {exc}: {text[:200]!r}",
        }
    roots = (str(side.root),)
    return {
        "status": status,
        "body": normalize(body_json, roots),
        "raw": mask_string(text, roots),
        "error": None,
    }


def reset_python_service_state() -> None:
    runtime.SHUTDOWN.clear()
    runtime.FORCE.clear()
    runtime.SHUTDOWN_STATE = {"reason": "stop", "last_signal": 0.0}


# --- servers -----------------------------------------------------------------


class PythonServer:
    def __init__(self, side: Side):
        self.side = side
        self.board: BuiltinBoard | None = None
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.saved_active: dict[str, str] = {}
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.board = BuiltinBoard(
            self.side.db,
            self.side.attachments,
            public_url=PUBLIC_URL,
            trigger_label=TRIGGER_LABEL,
        )
        self.saved = {
            name: getattr(runtime, name)
            for name in RUNTIME_GLOBALS
            if hasattr(runtime, name)
        }
        with runtime._active_lock:
            self.saved_active = dict(runtime._active)
            runtime._active.clear()
        runtime.BOARD = self.board
        runtime.AGENT = types.SimpleNamespace(name="opencode")
        runtime.TRIGGER_LABEL = TRIGGER_LABEL
        runtime.TASKS_ROOT = self.side.tasks
        runtime.STATE_ROOT = self.side.state
        runtime.LOGS_DIR = self.side.state / "logs"
        runtime.REPORTS_DIR = self.side.state / "reports"
        runtime.VERIFICATION_DIR = self.side.state / "verification"
        runtime.REPOS_ROOT = self.side.repos
        runtime.EXPLICIT_REPOS = {}
        reset_python_service_state()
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
        if self.board is not None:
            self.board.close()
        for name, value in self.saved.items():
            setattr(runtime, name, value)
        with runtime._active_lock:
            runtime._active.clear()
            runtime._active.update(self.saved_active)
        overview.invalidate_tasks_cache()
        return False


class RustServer:
    def __init__(self, side: Side, env_root: Path, verbose: bool = False):
        self.side = side
        self.env_root = env_root
        self.verbose = verbose
        self.proc: subprocess.Popen | None = None
        self.tail: list[str] = []
        self.base_url = ""

    def __enter__(self) -> "RustServer":
        if not check_rust.BINARY.is_file():
            raise SetupError(f"binary missing: {check_rust.BINARY}")
        port = check_rust.free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        env = check_rust.server_env(self.env_root, self.side.db)
        env.update(
            {
                "BELPHEGOR_BOARD_ATTACHMENTS": str(self.side.attachments),
                "BELPHEGOR_STATE_ROOT": str(self.side.state),
                "BELPHEGOR_TASKS_ROOT": str(self.side.tasks),
                "BELPHEGOR_REPOS_ROOT": str(self.side.repos),
                "BELPHEGOR_REPOS": "",
                "BELPHEGOR_PUBLIC_URL": PUBLIC_URL,
                "BELPHEGOR_TRIGGER_LABEL": TRIGGER_LABEL,
            }
        )
        self.proc = subprocess.Popen(
            [
                str(check_rust.BINARY),
                "--bind",
                "127.0.0.1",
                "--port",
                str(port),
            ],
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


# --- checks ------------------------------------------------------------------


def reference_diffs(case: dict, response: dict) -> list[str]:
    diffs: list[str] = []
    if response.get("error"):
        diffs.append(f"python: {response['error']}")
        return diffs
    if response["status"] != case["expect"]:
        diffs.append(
            f"python status {response['status']!r} != expected {case['expect']!r}"
        )
    body = response.get("body")
    if case.get("keys") is not None and isinstance(body, dict):
        if list(body.keys()) != case["keys"]:
            diffs.append(
                f"python keys {list(body.keys())!r} != expected {case['keys']!r}"
            )
    if case.get("error") is not None:
        actual = body.get("error") if isinstance(body, dict) else None
        if actual != case["error"]:
            diffs.append(f"python error {actual!r} != {case['error']!r}")
    if case.get("error_prefix") is not None:
        actual = str(body.get("error") if isinstance(body, dict) else "")
        if not actual.startswith(case["error_prefix"]):
            diffs.append(
                f"python error {actual!r} does not start with {case['error_prefix']!r}"
            )
    verify = case.get("verify")
    if verify is not None and isinstance(body, dict):
        diffs.extend(f"python {line}" for line in verify(body))
    return diffs


def diff_answers(python: dict, rust: dict) -> list[str]:
    diffs: list[str] = []
    for side, result in (("python", python), ("rust", rust)):
        if result.get("error"):
            diffs.append(f"{side}: {result['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    diffs.extend(check_parity.compare(python["body"], rust["body"]))
    left_order = check_parity.key_order(python["body"])
    right_order = check_parity.key_order(rust["body"])
    diffs.extend(
        check_parity.compare_key_order(left_order, right_order)
    )
    return diffs


def diff_snapshots(left: dict, right: dict) -> list[str]:
    diffs: list[str] = []
    if left["tables"] != right["tables"]:
        diffs.append("python tables differ from rust tables")
        diffs.extend(
            check_parity.compare(left["tables"], right["tables"])[:20]
        )
    for key in ("tasks", "repos", "outside"):
        if left[key] != right[key]:
            diffs.append(f"python {key} tree differs from rust {key} tree")
            diffs.extend(check_parity.compare(left[key], right[key])[:20])
    return diffs


def _report(name: str, diffs: list[str], stream=sys.stdout) -> int:
    if not diffs:
        print(f"OK {name}", file=stream)
        return 0
    print(f"DIFF {name}", file=stream)
    for line in diffs:
        print(f"  {line}", file=stream)
    return 1


def git_meta(repo: Path) -> dict:
    branch = git(["-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    subject = git(["-C", str(repo), "log", "-1", "--pretty=%s"]).stdout.strip()
    author = git(["-C", str(repo), "log", "-1", "--pretty=%an <%ae>"]).stdout.strip()
    top = sorted(path.name for path in repo.iterdir())
    return {"branch": branch, "subject": subject, "author": author, "top": top}


def verify_final_state(side: Side, label: str) -> list[str]:
    diffs: list[str] = []
    worktree = side.repos / "worktree-one"
    if not worktree.is_dir():
        diffs.append(f"{label}: worktree-one repo missing")
    else:
        meta = git_meta(worktree)
        expected = {
            "branch": "main",
            "subject": "Initial commit",
            "author": "belphegor <belphegor@localhost>",
            "top": [".git"],
        }
        if meta != expected:
            diffs.append(f"{label}: worktree-one meta {meta!r} != {expected!r}")
    cloned = side.repos / "cloned"
    if not cloned.is_dir():
        diffs.append(f"{label}: cloned repo missing")
    else:
        meta = git_meta(cloned)
        if meta.get("branch") != "main":
            diffs.append(f"{label}: cloned branch {meta.get('branch')!r} != 'main'")
        if meta.get("subject") != "seed repo":
            diffs.append(f"{label}: cloned subject {meta.get('subject')!r}")
        if meta.get("top") != [".git", "README.md"]:
            diffs.append(f"{label}: cloned top {meta.get('top')!r}")
        if not (cloned / "README.md").is_file():
            diffs.append(f"{label}: cloned README.md missing")
    for name in ("badclone", "badrepo"):
        if os.path.lexists(side.repos / name):
            diffs.append(f"{label}: failed clone left {name}")
    for name in (
        "task-single",
        "empty-dir",
        "keep-dir",
        "repo-task-55-wip",
        "repo-task-300-wt",
    ):
        if os.path.lexists(side.tasks / name):
            diffs.append(f"{label}: task dir {name} still exists")
    if not (side.tasks / "plain.txt").is_file():
        diffs.append(f"{label}: tasks/plain.txt was removed")
    if not os.path.islink(side.tasks / "escape-link"):
        diffs.append(f"{label}: tasks/escape-link symlink was removed")
    if not (side.outside / "outside.txt").is_file():
        diffs.append(f"{label}: outside dir was modified")
    remaining = sorted(path.name for path in side.tasks.iterdir())
    if remaining != ["escape-link", "plain.txt"]:
        diffs.append(f"{label}: remaining tasks entries {remaining!r}")
    listing = git(
        ["-C", str(side.mainrepo), "worktree", "list", "--porcelain"]
    ).stdout
    if "repo-task-300-wt" in listing:
        diffs.append(f"{label}: git worktree registration not pruned")
    db_mode = oct(side.db.stat().st_mode & 0o777)
    if db_mode != "0o600":
        diffs.append(f"{label}: board db mode {db_mode} != 0o600")
    return diffs


def run_active_checks(
    python_url: str,
    side: Side,
    timeout: float = DEFAULT_TIMEOUT,
    stream=sys.stdout,
) -> tuple[int, int]:
    """Python-only active-run refusals; Rust has no injected jobs yet."""
    before = snapshot_side(side)
    with runtime._active_lock:
        runtime._active.clear()
        runtime._active.update({"55": "run", "77": "plan"})
    checks = 0
    failed = 0
    try:
        cases = [
            _case(
                "active_all_refusal",
                DELETE_PATH,
                {"all": True},
                409,
                no_write=True,
                keys=["error"],
                error="Refusing to delete all task dirs while 2 run(s) are active: 55, 77",
            ),
            _case(
                "active_single_refusal",
                DELETE_PATH,
                {"name": "repo-task-55-wip"},
                409,
                no_write=True,
                keys=["error"],
                error="Refusing to delete 'repo-task-55-wip': this task directory is owned by an active run",
            ),
        ]
        for case in cases:
            response = send_request(python_url, case, side, timeout)
            diffs = reference_diffs(case, response)
            if snapshot_side(side) != before:
                diffs.append("python state changed on active refusal")
            checks += 1
            failed += _report(case["name"], diffs, stream)
    finally:
        with runtime._active_lock:
            runtime._active.clear()
    return checks, failed


def run_python_only(
    python_url: str,
    side: Side,
    cases: list[dict],
    timeout: float = DEFAULT_TIMEOUT,
    stream=sys.stdout,
) -> int:
    initial = snapshot_side(side)
    checks = 0
    failed = 0
    checks += 1
    failed += _report(
        "fixture_initial",
        [] if initial["tasks"] else ["python tasks fixture is empty"],
        stream,
    )
    active_checks, active_failed = run_active_checks(
        python_url, side, timeout, stream
    )
    checks += active_checks
    failed += active_failed
    for case in cases:
        before = snapshot_side(side)
        response = send_request(python_url, case, side, timeout)
        if case["path"] == SERVICE_PATH:
            reset_python_service_state()
        diffs = reference_diffs(case, response)
        after = snapshot_side(side)
        if case["no_write"] and before != after:
            diffs.append("python state changed on rejected/no-write case")
        checks += 1
        failed += _report(case["name"], diffs, stream)
    checks += 1
    failed += _report(
        "python_final_invariants",
        verify_final_state(side, "python"),
        stream,
    )
    print(f"maintenance parity: {checks - failed}/{checks} checks OK (python-only)", file=stream)
    return 1 if failed else 0


def run_compare(
    python_url: str,
    rust_url: str,
    python_side: Side,
    rust_side: Side,
    cases: list[dict],
    timeout: float = DEFAULT_TIMEOUT,
    stream=sys.stdout,
) -> int:
    initial_python = snapshot_side(python_side)
    initial_rust = snapshot_side(rust_side)
    checks = 0
    failed = 0
    checks += 1
    failed += _report(
        "initial_state", diff_snapshots(initial_python, initial_rust), stream
    )
    active_checks, active_failed = run_active_checks(
        python_url, python_side, timeout, stream
    )
    checks += active_checks
    failed += active_failed

    for case in cases:
        before_python = snapshot_side(python_side)
        before_rust = snapshot_side(rust_side)
        python_response = send_request(python_url, case, python_side, timeout)
        if case["path"] == SERVICE_PATH:
            reset_python_service_state()
        rust_response = send_request(rust_url, case, rust_side, timeout)
        diffs = reference_diffs(case, python_response)
        diffs.extend(diff_answers(python_response, rust_response))
        after_python = snapshot_side(python_side)
        after_rust = snapshot_side(rust_side)
        if case["no_write"]:
            if before_python != after_python:
                diffs.append("python state changed on rejected/no-write case")
            if before_rust != after_rust:
                diffs.append("rust state changed on rejected/no-write case")
        diffs.extend(diff_snapshots(after_python, after_rust))
        checks += 1
        failed += _report(case["name"], diffs, stream)

    checks += 1
    failed += _report(
        "final_invariants",
        verify_final_state(python_side, "python")
        + verify_final_state(rust_side, "rust"),
        stream,
    )
    print(f"maintenance parity: {checks - failed}/{checks} checks OK", file=stream)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare POST /api/boards, /api/service and /api/tasks/delete on "
            "Python and belphegord."
        )
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python side and run self-checks",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="stream the server's output"
    )
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "maintenance_parity: cargo not found on PATH; install Rust or "
                    "pass --no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(
                    f"maintenance_parity: cargo build failed (exit {code})",
                    file=sys.stderr,
                )
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"maintenance_parity: binary missing: {check_rust.BINARY}",
                file=sys.stderr,
            )
            return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-maint-parity-") as tmp_name:
        tmp = Path(tmp_name).resolve()
        try:
            template_db = build_template(tmp)
            shared_origin = build_shared_origin(tmp)
            python_side = Side(SIDE_NAMES[0], tmp / SIDE_NAMES[0])
            seed_side(python_side, template_db)
            cases = request_cases(shared_origin)
            with PythonServer(python_side) as python:
                if args.python_only:
                    return run_python_only(
                        python.base_url, python_side, cases
                    )
                rust_side = Side(SIDE_NAMES[1], tmp / SIDE_NAMES[1])
                seed_side(rust_side, template_db)
                with RustServer(
                    rust_side, tmp / "rust-env", verbose=args.verbose
                ) as rust:
                    return run_compare(
                        python.base_url,
                        rust.base_url,
                        python_side,
                        rust_side,
                        cases,
                    )
        except SetupError as exc:
            print(f"maintenance_parity: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
