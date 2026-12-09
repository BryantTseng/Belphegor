"""Task-directory inspection and cleanup helpers for the Belphegor Web UI."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Iterable

_TASK_DIR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_CARD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _dir_size_bytes(path: Path) -> int:
    """Sum of file sizes under `path`, skipping symlinks/follow-links; never raises."""
    total = 0

    def _on_error(_exc: OSError) -> None:
        return

    try:
        for dirpath, dirnames, filenames in os.walk(path, onerror=_on_error, followlinks=False):
            # Never descend into symlinked directories (guard against cycles).
            dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
            for fname in filenames:
                fp = Path(dirpath) / fname
                if fp.is_symlink():
                    continue
                try:
                    total += fp.stat().st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def list_task_dirs(tasks_root: Path) -> dict[str, Any]:
    """Return the tasks root path (str), existence, total size, and per-child-dir sizes/mtimes."""
    root = tasks_root.expanduser()
    try:
        root_display = str(root.resolve())
    except OSError:
        root_display = str(root)
    result: dict[str, Any] = {
        "root": root_display,
        "exists": False,
        "total_bytes": 0,
        "count": 0,
        "dirs": [],
    }
    if not root.is_dir():
        return result
    result["exists"] = True
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return result

    dirs: list[dict[str, Any]] = []
    total = 0
    for child in children:
        try:
            if child.is_symlink():
                continue
            if child.is_dir():
                size = _dir_size_bytes(child)
                try:
                    mtime = int(child.stat().st_mtime)
                except OSError:
                    mtime = 0
                dirs.append({"name": child.name, "size_bytes": size, "mtime": mtime})
                total += size
            elif child.is_file():
                try:
                    total += child.stat().st_size
                except OSError:
                    pass
        except OSError:
            continue

    result["dirs"] = dirs
    result["count"] = len(dirs)
    result["total_bytes"] = total
    return result


def _git_worktree_mainrepo(target: Path) -> Path | None:
    """Return the main repo root for a git-worktree dir, or None; never raises.

    A linked worktree stores ``gitdir: <mainrepo>/.git/worktrees/<name>`` in its
    ``.git`` file, so the main repo is three parents above ``gitdir``.
    """
    try:
        git_file = target / ".git"
        if not git_file.is_file():
            return None
        content = git_file.read_text(encoding="utf-8", errors="replace").strip()
        if not content.startswith("gitdir:"):
            return None
        gitdir = Path(content.split(":", 1)[1].strip())
        if not gitdir.is_absolute():
            gitdir = (target / gitdir).resolve()
        if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
            return None
        return gitdir.parent.parent.parent
    except Exception:
        return None


def _prune_git_worktree(mainrepo: Path) -> None:
    """Best-effort `git worktree prune` for a main repo; never raises.

    Must run AFTER the worktree directory has been removed so prune can drop the
    now-dangling registration.
    """
    try:
        subprocess.run(
            ["git", "-C", str(mainrepo), "worktree", "prune"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except Exception:
        pass


def _remove_child_dir(root: Path, name: str) -> dict[str, Any]:
    """Delete an already-validated immediate child dir; capture mainrepo, rmtree, then prune."""
    target = (root / name).resolve()
    freed = _dir_size_bytes(target)
    mainrepo = _git_worktree_mainrepo(target)
    shutil.rmtree(target)
    if mainrepo is not None:
        _prune_git_worktree(mainrepo)
    return {"deleted": name, "path": str(target), "freed_bytes": freed}


def delete_task_dir(tasks_root: Path, name: str) -> dict[str, Any]:
    """Delete a single immediate child directory under the tasks root, with traversal guards."""
    raw = (name or "").strip()
    if not raw or raw in (".", "..") or not _TASK_DIR_NAME_RE.match(raw):
        raise ValueError("Invalid task directory name")
    root = tasks_root.expanduser().resolve()
    target = (root / raw).resolve()
    if target.parent != root:
        raise ValueError("Invalid task directory path")
    if not target.is_dir():
        raise FileNotFoundError(f"Task directory not found: {raw}")
    return _remove_child_dir(root, raw)


def delete_all_task_dirs(tasks_root: Path) -> dict[str, Any]:
    """Delete every immediate subdirectory under the tasks root (never the root itself)."""
    root = tasks_root.expanduser()
    try:
        root = root.resolve()
    except OSError:
        pass
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    freed = 0
    if not root.is_dir():
        return {"deleted": deleted, "freed_bytes": 0, "failed": failed}
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as e:
        return {"deleted": deleted, "freed_bytes": 0, "failed": [{"name": str(root), "error": str(e)}]}
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir():
                continue
        except OSError:
            continue
        try:
            res = _remove_child_dir(root, child.name)
            deleted.append(str(res["deleted"]))
            freed += int(res.get("freed_bytes") or 0)
        except Exception as e:
            failed.append({"name": child.name, "error": str(e)})
    return {"deleted": deleted, "freed_bytes": freed, "failed": failed}


def task_dir_names_for_card(tasks_root: Path, card_id: str) -> list[str]:
    """Return the immediate child dir names that belong to ``card_id`` (sorted).

    A workspace dir belongs to a card when its name carries ``task-<id>`` on a
    word boundary (``task-<id>-<suffix>`` for scratch dirs and
    ``<repo>-task-<id>-<suffix>`` for worktrees). Symlinked children are never
    followed, an invalid card id matches nothing, and filesystem errors yield an
    empty list instead of raising.
    """
    cid = str(card_id or "").strip()
    if not _CARD_ID_RE.match(cid):
        return []
    wanted = re.compile(rf"(?:^|-)task-{re.escape(cid)}(?:-|$)")
    try:
        children = list(tasks_root.expanduser().iterdir())
    except OSError:
        return []
    names: list[str] = []
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir():
                continue
        except OSError:
            continue
        if wanted.search(child.name):
            names.append(child.name)
    return sorted(names)


def task_dir_conflicts_active(name: str, active_task_ids: Iterable[str]) -> bool:
    """True if `name` belongs to an in-flight task (`task-<id>` word-boundary match)."""
    n = str(name or "")
    for tid in active_task_ids:
        t = str(tid or "").strip()
        if not t:
            continue
        if re.search(rf"(?:^|-)task-{re.escape(t)}(?:-|$)", n):
            return True
    return False
