"""Board/task overview endpoints and board workspace creation."""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time

from ui_backend import list_task_dirs

from belphegor import runtime, workspace

STANDARD_COLUMNS = [
    "Backlog",
    "To-Do",
    "Queue",
    "Need Action",
    "Planning",
    "Doing",
    "Done",
]
_BOARDS_CACHE_LOCK = threading.Lock()
_BOARDS_CACHE: dict = {"ts": 0.0, "data": None}


def boards_overview(force: bool = False) -> dict:
    """Return board-to-repo/scratch mapping and column status for the dashboard."""
    now = time.time()
    with _BOARDS_CACHE_LOCK:
        if not force and _BOARDS_CACHE["data"] is not None and (now - _BOARDS_CACHE["ts"]) < 15.0:
            return _BOARDS_CACHE["data"]

    workdirs = workspace.discover_workdirs()
    board_rows: list[dict] = []
    board_keys: set[str] = set()
    error: str | None = None
    try:
        raw_boards = runtime.BOARD.list_boards()
    except Exception as e:
        raw_boards = []
        error = str(e)

    std_lower = [c.lower() for c in STANDARD_COLUMNS]
    for b in raw_boards:
        bname = str(b.get("name") or "")
        bkey = bname.strip().lower()
        if bkey:
            board_keys.add(bkey)
        subs = workdirs.get(bkey) or []
        if len(subs) == 1:
            target_path = str(subs[0][1])
        elif len(subs) > 1:
            target_path = str(subs[0][1].parent)
        else:
            target_path = str(runtime.TASKS_ROOT)
        cols = [str(c) for c in (b.get("columns") or [])]
        cols_lower = {c.lower() for c in cols}
        missing = [c for c, cl in zip(STANDARD_COLUMNS, std_lower) if cl not in cols_lower]
        board_rows.append(
            {
                "id": str(b.get("id") or ""),
                "name": bname,
                "url": str(b.get("url") or ""),
                "mode": runtime.WORKTREE_LABEL if subs else runtime.SCRATCH_LABEL,
                "repo_name": bkey if subs else None,
                "repos": [n for n, _ in subs],
                "target_path": target_path,
                "columns": cols,
                "missing_columns": missing,
                "card_count": int(b.get("card_count") or 0),
            }
        )

    unlinked = []
    for wname, subs in sorted(workdirs.items()):
        if wname not in board_keys:
            wpath = str(subs[0][1]) if len(subs) == 1 else str(subs[0][1].parent)
            unlinked.append({"name": wname, "path": wpath, "repos": [n for n, _ in subs]})
    result = {
        "boards": board_rows,
        "unlinked_repos": unlinked,
        "repos_root": str(runtime.REPOS_ROOT),
        "tasks_root": str(runtime.TASKS_ROOT),
        "standard_columns": STANDARD_COLUMNS,
        "error": error,
    }
    if error is None:
        with _BOARDS_CACHE_LOCK:
            _BOARDS_CACHE["ts"] = now
            _BOARDS_CACHE["data"] = result
    return result


_TASKS_CACHE_LOCK = threading.Lock()
_TASKS_CACHE: dict = {"ts": 0.0, "data": None}


def tasks_overview(force: bool = False) -> dict:
    """Return tasks-root directory sizes for the dashboard (cached 15s)."""
    now = time.time()
    with _TASKS_CACHE_LOCK:
        if not force and _TASKS_CACHE["data"] is not None and (now - _TASKS_CACHE["ts"]) < 15.0:
            return _TASKS_CACHE["data"]

    result = list_task_dirs(runtime.TASKS_ROOT)
    with _TASKS_CACHE_LOCK:
        _TASKS_CACHE["ts"] = now
        _TASKS_CACHE["data"] = result
    return result


def invalidate_tasks_cache() -> None:
    with _TASKS_CACHE_LOCK:
        _TASKS_CACHE["data"] = None


BOARD_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def create_board_workspace(name: str, git_url: str | None = None, mode: str = "worktree") -> dict:
    """Create a board; a worktree board also gets a git repo under REPOS_ROOT."""
    mode = (mode or "worktree").strip().lower()
    if mode not in ("worktree", "scratch"):
        raise ValueError("mode must be 'worktree' or 'scratch'")
    name = (name or "").strip().lower()
    if not BOARD_NAME_RE.match(name):
        raise ValueError("Board name must be lowercase letters, digits, '.', '_' or '-' (max 64 chars)")
    git_url = (git_url or "").strip() or None

    repo_dir = runtime.REPOS_ROOT / name
    if any(str(b.get("name") or "").strip().lower() == name for b in runtime.BOARD.list_boards()):
        raise ValueError(f"A board named {name!r} already exists")

    if mode == "scratch":
        if repo_dir.exists():
            raise ValueError(
                f"Directory exists under the repos root: {repo_dir} — pick another name or create a repo board"
            )
        board = runtime.BOARD.create_board(name, STANDARD_COLUMNS)
        with _BOARDS_CACHE_LOCK:
            _BOARDS_CACHE["data"] = None
        return {"board": board, "path": str(runtime.TASKS_ROOT), "mode": mode}

    if repo_dir.exists():
        raise ValueError(f"Directory already exists: {repo_dir}")

    runtime.REPOS_ROOT.mkdir(parents=True, exist_ok=True)
    identity = ["-c", "user.name=belphegor", "-c", "user.email=belphegor@localhost"]
    try:
        if git_url:
            subprocess.run(
                ["git", "clone", git_url, str(repo_dir)],
                check=True, capture_output=True, text=True, timeout=600,
            )
        else:
            subprocess.run(
                ["git", "init", "-b", "main", str(repo_dir)],
                check=True, capture_output=True, text=True, timeout=60,
            )
            subprocess.run(
                ["git", *identity, "-C", str(repo_dir), "commit", "--allow-empty", "-m", "Initial commit"],
                check=True, capture_output=True, text=True, timeout=60,
            )
    except subprocess.CalledProcessError as e:
        shutil.rmtree(repo_dir, ignore_errors=True)
        raise ValueError(f"git failed: {(e.stderr or e.stdout or str(e)).strip()}") from e

    try:
        board = runtime.BOARD.create_board(name, STANDARD_COLUMNS)
    except Exception:
        shutil.rmtree(repo_dir, ignore_errors=True)
        raise

    with _BOARDS_CACHE_LOCK:
        _BOARDS_CACHE["data"] = None
    return {"board": board, "path": str(repo_dir), "mode": mode}
