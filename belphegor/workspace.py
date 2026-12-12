"""Repo discovery, git helpers, and task workspace/worktree management.

Extracted from ``bridge.py`` so the canonical implementations live here and can
be patched at the module boundary. ``bridge`` re-exports the public names for
backwards compatibility.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
from pathlib import Path

from providers import Task

from belphegor import pr_links, runtime, task_model


log = logging.getLogger("bridge")

_repo_locks: dict[str, threading.Lock] = {}
_repo_locks_guard = threading.Lock()


def discover_repos() -> dict[str, Path]:
    """Return available single git repos under REPOS_ROOT plus any explicit BELPHEGOR_REPOS."""
    out: dict[str, Path] = {}
    if runtime.REPOS_ROOT.is_dir():
        for child in sorted(runtime.REPOS_ROOT.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_dir() and (child / ".git").exists():
                out[child.name.lower()] = child.resolve()
    out.update(runtime.EXPLICIT_REPOS)
    return out


def discover_workdirs() -> dict[str, list[tuple[str, Path]]]:
    """Return board-name -> list of `(repo_name, repo_path)` under REPOS_ROOT / BELPHEGOR_REPOS.

    Supports both:
      - Single-repo directory: `REPOS_ROOT/<name>/.git` -> `[(name, path)]`
      - Multi-repo workspace directory: `REPOS_ROOT/<name>/<subrepo>/.git` -> `[(sub1, path1), ...]`
    """
    out: dict[str, list[tuple[str, Path]]] = {}
    if runtime.REPOS_ROOT.is_dir():
        for child in sorted(runtime.REPOS_ROOT.iterdir()):
            if child.name.startswith(".") or not child.is_dir():
                continue
            key = child.name.lower()
            if (child / ".git").exists():
                out[key] = [(key, child.resolve())]
            else:
                subs = [
                    (sub.name.lower(), sub.resolve())
                    for sub in sorted(child.iterdir())
                    if not sub.name.startswith(".") and sub.is_dir() and (sub / ".git").exists()
                ]
                if subs:
                    out[key] = subs
    for name, p in runtime.EXPLICIT_REPOS.items():
        if (p / ".git").exists():
            out[name] = [(name, p)]
        elif p.is_dir():
            subs = [
                (sub.name.lower(), sub.resolve())
                for sub in sorted(p.iterdir())
                if not sub.name.startswith(".") and sub.is_dir() and (sub / ".git").exists()
            ]
            if subs:
                out[name] = subs
    return out


def _repo_lock(repo_name: str) -> threading.Lock:
    with _repo_locks_guard:
        if repo_name not in _repo_locks:
            _repo_locks[repo_name] = threading.Lock()
        return _repo_locks[repo_name]


def resolve_repo(task: Task) -> tuple[str | None, Path | None]:
    """Match a card to a local git repo via `repo:<name|path>` label or matching board name."""
    lower_labels = {l.strip().lower() for l in task.label_titles}
    if runtime.SCRATCH_LABEL in lower_labels:
        return None, None
    repos = discover_repos()
    for lbl in task.label_titles:
        raw = lbl.strip()
        low = raw.lower()
        if low.startswith(runtime.REPO_LABEL_PREFIX):
            val = raw[len(runtime.REPO_LABEL_PREFIX):].strip()
            key = val.lower()
            if key in repos:
                return key, repos[key]
            p = Path(val).expanduser().resolve()
            if p.is_dir() and (p / ".git").exists():
                return p.name.lower(), p
            raise RuntimeError(
                f"Card requests `repo:{val}`, which was not found under {runtime.REPOS_ROOT} or BELPHEGOR_REPOS "
                f"(available: {', '.join(sorted(repos)) or 'none'})."
            )
    board_key = (task.project_name or "").strip().lower()
    if board_key and board_key in repos:
        return board_key, repos[board_key]
    return None, None


def resolve_workdir(task: Task) -> tuple[str | None, list[tuple[str, Path]]]:
    """Match a card to a workdir (1 or more git repos) via board name or `repo:` label.

    Cards on the general board (any named board not matching a directory under
    REPOS_ROOT / BELPHEGOR_REPOS) always run as empty scratch tasks.
    """
    lower_labels = {l.strip().lower() for l in task.label_titles}
    if runtime.SCRATCH_LABEL in lower_labels:
        return None, []
    workdirs = discover_workdirs()
    board_key = (task.project_name or "").strip().lower()
    if board_key:
        if board_key in workdirs:
            return board_key, workdirs[board_key]
        return None, []
    repos = discover_repos()
    for lbl in task.label_titles:
        raw = lbl.strip()
        low = raw.lower()
        if low.startswith(runtime.REPO_LABEL_PREFIX):
            val = raw[len(runtime.REPO_LABEL_PREFIX):].strip()
            key = val.lower()
            if key in workdirs:
                return key, workdirs[key]
            if key in repos:
                return key, [(key, repos[key])]
            p = Path(val).expanduser().resolve()
            if p.is_dir() and (p / ".git").exists():
                return p.name.lower(), [(p.name.lower(), p)]
            raise RuntimeError(
                f"Card requests `repo:{val}`, which was not found under {runtime.REPOS_ROOT} or BELPHEGOR_REPOS "
                f"(available: {', '.join(sorted(workdirs)) or 'none'})."
            )
    return None, []


def workspace_mode_of(task: Task) -> str | None:
    """Return 'scratch', 'worktree', 'in-place', or None if not yet chosen.

    Cards on a non-workdir (general) board always use 'scratch'. On workdir
    boards, explicit labels take precedence and default to 'worktree'.
    """
    return task_model.workspace_mode_of(
        task,
        workdirs=discover_workdirs,
        scratch_label=runtime.SCRATCH_LABEL,
        worktree_label=runtime.WORKTREE_LABEL,
        inplace_label=runtime.INPLACE_LABEL,
        just_do_it_label=runtime.JUST_DO_IT_LABEL,
        repo_label_prefix=runtime.REPO_LABEL_PREFIX,
    )


def _default_base_ref(repo_path: Path) -> str:
    for ref in ("origin/main", "origin/master", "main", "master"):
        if git(repo_path, "rev-parse", "-q", "--verify", ref):
            return ref
    return "HEAD"


def _ensure_git_worktree(
    repo_path: Path,
    wt: Path,
    branch: str,
    lock_key: str,
    slug: str | None = None,
) -> tuple[str, str]:
    """Create or reuse a git worktree at `wt` for `repo_path`. Returns `(branch, base_ref)`.

    Pass `slug` when a *new* task worktree may be created: the unique branch
    name is then chosen inside the same lock that guards creation, so two
    concurrent cards cannot both pick `<slug>` (the second serializes and gets
    the numeric suffix). Reused worktrees keep their current branch, including
    legacy `kanban/<id-tail>-<slug>` names.
    """
    if not (repo_path / ".git").exists():
        raise RuntimeError(f"Configured repo `{repo_path.name}` is not a git repo: {repo_path}")
    with _repo_lock(lock_key):
        if wt.exists() and (wt / ".git").exists():
            cur_branch = git(wt, "rev-parse", "--abbrev-ref", "HEAD") or branch
            return cur_branch, _default_base_ref(repo_path)
        if slug is not None:
            branch = _unique_branch_name([repo_path], slug)
        subprocess.run(
            ["git", "-C", str(repo_path), "fetch", "--prune", "origin"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        base_ref = _default_base_ref(repo_path)
        if git(repo_path, "rev-parse", "-q", "--verify", f"refs/heads/{branch}"):
            cmd = ["git", "-C", str(repo_path), "worktree", "add", str(wt), branch]
        else:
            cmd = ["git", "-C", str(repo_path), "worktree", "add", "-b", branch, str(wt), base_ref]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"git worktree add failed for {repo_path.name}: {res.stderr.strip() or res.stdout.strip()}")
        log.info("created worktree %s on branch %s (base %s)", wt, branch, base_ref)
        return branch, base_ref


def _repo_branch_names(repo_paths: list[Path]) -> set[str]:
    """Return the local branch names that exist across `repo_paths` (best effort)."""
    names: set[str] = set()
    for repo_path in repo_paths:
        try:
            res = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_path),
                    "for-each-ref",
                    "--format=%(refname:short)",
                    "refs/heads/",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if res.returncode != 0:
            continue
        names.update(line.strip() for line in res.stdout.splitlines() if line.strip())
    return names


def _unique_branch_name(
    repo_paths: list[Path], slug: str, ignore: set[str] | None = None
) -> str:
    """Return a task branch name free across `repo_paths`.

    The base is the requested slug (a `wip-<hash>` placeholder for fresh
    worktrees); collisions get a numeric suffix (`<slug>-2`, `<slug>-3`, ...).
    Existing worktrees are still reused as-is by `_ensure_git_worktree`, so their
    legacy branch names are never renamed. ``ignore`` names are treated as free:
    a rename passes this task's own live branches so converging on a name one
    sub-repo already uses is not mistaken for a collision.
    """
    base = (slug or "").strip() or "task"
    taken = _repo_branch_names(repo_paths)
    if ignore:
        taken -= set(ignore)
    if base not in taken:
        return base
    for n in range(2, 51):
        candidate = f"{base}-{n}"
        if candidate not in taken:
            return candidate
    return f"{base}-51"


def ensure_task_workspace(task: Task) -> tuple[Path, dict | None]:
    """Return `(cwd, repo_ctx)`.

    - Single repo (`repos/<name>/.git`): creates/reuses an isolated `git worktree` (or `in-place`).
    - Multi-repo workdir (`repos/<name>/<subrepo>/.git`): creates/reuses an umbrella directory
      containing one `git worktree` per sub-repo on the shared branch `<placeholder>` (numeric
      suffix on collision).
    - `scratch` (or no matching workdir): creates/reuses a standalone scratch git repo in `TASKS_ROOT`.

    Fresh worktrees start on the deterministic placeholder branch
    (`task_model.branch_placeholder(task.id)`), so the bridge can later rename it
    to a meaningful slug once the task is understood. Reused worktrees keep the
    branch they already have.
    """
    title_slug = task_model._slug(task.title)
    branch_slug = task_model.branch_placeholder(task.id)
    ws_mode = workspace_mode_of(task)
    workdir_name, repo_list = resolve_workdir(task)
    if workdir_name and len(repo_list) == 1:
        repo_name, repo_path = repo_list[0]
        if not (repo_path / ".git").exists():
            raise RuntimeError(f"Configured repo `{repo_name}` is not a git repo: {repo_path}")
        if ws_mode == runtime.INPLACE_LABEL:
            branch = git(repo_path, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
            base_ref = _default_base_ref(repo_path)
            return repo_path, {
                "name": repo_name,
                "repo_path": repo_path,
                "branch": branch,
                "base_ref": base_ref,
                "mode": runtime.INPLACE_LABEL,
            }
        existing = sorted(runtime.TASKS_ROOT.glob(f"{workdir_name}-task-{task.id}-*"))
        wt = existing[0] if existing and (existing[0] / ".git").exists() else runtime.TASKS_ROOT / f"{workdir_name}-task-{task.id}-{branch_slug}"
        branch, base_ref = _ensure_git_worktree(
            repo_path, wt, branch_slug, repo_name, slug=branch_slug
        )
        return wt, {
            "name": repo_name,
            "repo_path": repo_path,
            "branch": branch,
            "base_ref": base_ref,
            "mode": runtime.WORKTREE_LABEL,
        }

    if workdir_name and len(repo_list) > 1:
        if ws_mode == runtime.INPLACE_LABEL:
            parent_dir = repo_list[0][1].parent
            sub_ctxs = [
                {
                    "name": sname,
                    "repo_path": spath,
                    "worktree": spath,
                    "branch": git(spath, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD",
                    "base_ref": _default_base_ref(spath),
                }
                for sname, spath in repo_list
            ]
            return parent_dir, {
                "name": workdir_name,
                "repo_path": parent_dir,
                "branch": sub_ctxs[0]["branch"],
                "base_ref": sub_ctxs[0]["base_ref"],
                "mode": runtime.INPLACE_LABEL,
                "multi_repo": True,
                "repos": sub_ctxs,
            }
        # One shared name for every sub-repo, chosen under an umbrella lock so
        # concurrent same-title cards serialize here and the second gets the
        # numeric suffix. The key is distinct from the per-sub-repo keys (which
        # are acquired inside) to keep the locks non-reentrant-safe.
        with _repo_lock(f"{workdir_name}::umbrella"):
            shared_branch = _unique_branch_name(
                [spath for _sname, spath in repo_list], branch_slug
            )
            existing = sorted(runtime.TASKS_ROOT.glob(f"{workdir_name}-task-{task.id}-*"))
            umbrella = (
                existing[0]
                if existing and existing[0].is_dir()
                else runtime.TASKS_ROOT / f"{workdir_name}-task-{task.id}-{branch_slug}"
            )
            umbrella.mkdir(parents=True, exist_ok=True)
            sub_ctxs = []
            for sname, spath in repo_list:
                wt = umbrella / sname
                branch, base_ref = _ensure_git_worktree(
                    spath, wt, shared_branch, f"{workdir_name}/{sname}"
                )
                sub_ctxs.append(
                    {
                        "name": sname,
                        "repo_path": spath,
                        "worktree": wt,
                        "branch": branch,
                        "base_ref": base_ref,
                    }
                )
        return umbrella, {
            "name": workdir_name,
            "repo_path": repo_list[0][1].parent,
            "branch": sub_ctxs[0]["branch"] if sub_ctxs else shared_branch,
            "base_ref": (
                sub_ctxs[0]["base_ref"] if sub_ctxs else _default_base_ref(repo_list[0][1])
            ),
            "mode": runtime.WORKTREE_LABEL,
            "multi_repo": True,
            "repos": sub_ctxs,
        }

    existing = sorted(runtime.TASKS_ROOT.glob(f"task-{task.id}-*"))
    d = existing[0] if existing else runtime.TASKS_ROOT / f"task-{task.id}-{title_slug}"
    d.mkdir(parents=True, exist_ok=True)
    ensure_repo(d)
    return d, None


def preview_workspace(task: Task) -> tuple[Path, dict | None, str | None]:
    """Derive the workspace a run *would* use without creating anything.

    Mirrors :func:`ensure_task_workspace` path/branch selection but never makes
    directories, worktrees, or initial commits. Read-only ``git rev-parse`` /
    ref lookups are allowed. Returns ``(cwd, repo_ctx, warning)``.
    """
    try:
        title_slug = task_model._slug(task.title)
        branch_slug = task_model.branch_placeholder(task.id)
        ws_mode = workspace_mode_of(task)
        workdir_name, repo_list = resolve_workdir(task)

        if workdir_name and len(repo_list) == 1:
            repo_name, repo_path = repo_list[0]
            if not (repo_path / ".git").exists():
                raise RuntimeError(f"Configured repo `{repo_name}` is not a git repo: {repo_path}")
            if ws_mode == runtime.INPLACE_LABEL:
                branch = git(repo_path, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
                return (
                    repo_path,
                    {
                        "name": repo_name,
                        "repo_path": repo_path,
                        "branch": branch,
                        "base_ref": _default_base_ref(repo_path),
                        "mode": runtime.INPLACE_LABEL,
                    },
                    None,
                )
            default_branch = _unique_branch_name([repo_path], branch_slug)
            existing = sorted(runtime.TASKS_ROOT.glob(f"{workdir_name}-task-{task.id}-*"))
            wt = (
                existing[0]
                if existing and (existing[0] / ".git").exists()
                else runtime.TASKS_ROOT / f"{workdir_name}-task-{task.id}-{branch_slug}"
            )
            branch = (
                git(wt, "rev-parse", "--abbrev-ref", "HEAD")
                if (wt / ".git").exists()
                else default_branch
            ) or default_branch
            return (
                wt,
                {
                    "name": repo_name,
                    "repo_path": repo_path,
                    "branch": branch,
                    "base_ref": _default_base_ref(repo_path),
                    "mode": runtime.WORKTREE_LABEL,
                },
                None,
            )

        if workdir_name and len(repo_list) > 1:
            existing = sorted(runtime.TASKS_ROOT.glob(f"{workdir_name}-task-{task.id}-*"))
            umbrella = (
                existing[0]
                if existing and existing[0].is_dir()
                else runtime.TASKS_ROOT / f"{workdir_name}-task-{task.id}-{branch_slug}"
            )
            if ws_mode == runtime.INPLACE_LABEL:
                parent_dir = repo_list[0][1].parent
                sub_ctxs = [
                    {
                        "name": sname,
                        "repo_path": spath,
                        "worktree": spath,
                        "branch": git(spath, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD",
                        "base_ref": _default_base_ref(spath),
                    }
                    for sname, spath in repo_list
                ]
                return (
                    parent_dir,
                    {
                        "name": workdir_name,
                        "repo_path": parent_dir,
                        "branch": sub_ctxs[0]["branch"],
                        "base_ref": sub_ctxs[0]["base_ref"],
                        "mode": runtime.INPLACE_LABEL,
                        "multi_repo": True,
                        "repos": sub_ctxs,
                    },
                    None,
                )
            # An existing umbrella already has checked-out branches (possibly
            # legacy `kanban/<id-tail>-...`); report those. Only a brand-new
            # umbrella needs the computed placeholder branch.
            fallback = (
                ""
                if existing and existing[0].is_dir()
                else _unique_branch_name([spath for _sname, spath in repo_list], branch_slug)
            )
            sub_ctxs = []
            for sname, spath in repo_list:
                wt = umbrella / sname
                branch = (
                    git(wt, "rev-parse", "--abbrev-ref", "HEAD")
                    if (wt / ".git").exists()
                    else ""
                )
                if not branch:
                    if not fallback:
                        fallback = _unique_branch_name(
                            [spath_ for _sname_, spath_ in repo_list], branch_slug
                        )
                    branch = fallback
                sub_ctxs.append(
                    {
                        "name": sname,
                        "repo_path": spath,
                        "worktree": wt,
                        "branch": branch,
                        "base_ref": _default_base_ref(spath),
                    }
                )
            return (
                umbrella,
                {
                    "name": workdir_name,
                    "repo_path": repo_list[0][1].parent,
                    "branch": sub_ctxs[0]["branch"] if sub_ctxs else fallback,
                    "base_ref": sub_ctxs[0]["base_ref"],
                    "mode": runtime.WORKTREE_LABEL,
                    "multi_repo": True,
                    "repos": sub_ctxs,
                },
                None,
            )

        existing = sorted(runtime.TASKS_ROOT.glob(f"task-{task.id}-*"))
        d = existing[0] if existing else runtime.TASKS_ROOT / f"task-{task.id}-{title_slug}"
        return d, None, None
    except Exception as e:
        log.info("prompt preview: falling back to synthetic workspace: %s", e)
        return (
            runtime.TASKS_ROOT / "preview",
            {
                "name": "repo",
                "branch": "preview",
                "base_ref": "origin/main",
                "mode": runtime.WORKTREE_LABEL,
            },
            f"Could not derive workspace ({e}); using preview defaults.",
        )


_RESERVED_BRANCH_NAMES = frozenset({"main", "master", "trunk", "head", "detached"})
_BRANCH_SLUG_MAX = 60


def is_protected_branch(name: str | None) -> bool:
    """True when a run must never publish from ``name`` (default/trunk/detached)."""
    return str(name or "").strip().lower() in _RESERVED_BRANCH_NAMES


def _normalize_branch_slug(slug: str | None) -> str:
    """Turn arbitrary text into a safe git branch slug (may return empty)."""
    text = str(slug or "").strip().lower()
    text = re.sub(r"[^a-z0-9\-/]+", "-", text)
    text = re.sub(r"-{2,}", "-", text)
    text = re.sub(r"/{2,}", "/", text)
    text = text.strip("-/")
    if len(text) > _BRANCH_SLUG_MAX:
        text = text[:_BRANCH_SLUG_MAX].strip("-/")
    return text


def _task_worktrees(cwd: Path, repo_ctx: dict) -> list[tuple[str, Path, dict | None]]:
    """Resolve ``(name, worktree, repo_entry)`` for every worktree of a task."""
    repos = repo_ctx.get("repos")
    if isinstance(repos, list) and repos:
        out: list[tuple[str, Path, dict | None]] = []
        for entry in repos:
            if not isinstance(entry, dict):
                continue
            worktree = entry.get("worktree")
            if worktree is None:
                continue
            out.append((str(entry.get("name") or Path(worktree).name), Path(worktree), entry))
        return out
    return [(str(repo_ctx.get("name") or cwd.name), cwd, None)]


def _task_repo_paths(cwd: Path, repo_ctx: dict) -> list[Path]:
    """Source repos whose local refs must be free of the candidate branch name."""
    repos = repo_ctx.get("repos")
    if isinstance(repos, list) and repos:
        paths: list[Path] = []
        for entry in repos:
            if not isinstance(entry, dict):
                continue
            raw = entry.get("repo_path") or entry.get("worktree")
            if raw is not None:
                paths.append(Path(raw))
        return paths
    return [Path(repo_ctx.get("repo_path") or cwd)]


def _branch_is_pushed(worktrees: list[tuple[str, Path, dict | None]], branches: set[str]) -> bool:
    """True when a local ``refs/remotes/<remote>/<branch>`` exists for a branch."""
    if not branches:
        return False
    for _name, wt, _entry in worktrees:
        if not (wt / ".git").exists():
            continue
        out = git(wt, "for-each-ref", "--format=%(refname)", "refs/remotes/")
        for line in out.splitlines():
            ref = line.strip()
            if not ref.startswith("refs/remotes/"):
                continue
            rest = ref[len("refs/remotes/"):]
            _remote, sep, branch_part = rest.partition("/")
            candidates = {rest.rsplit("/", 1)[-1]}
            if sep:
                candidates.add(branch_part)
            if candidates & branches:
                return True
    return False


def _branch_rename_result(
    ok: bool,
    changed: bool,
    branch: str | None,
    old: str | None,
    reason: str | None,
    changed_repos: list[str] | None = None,
) -> dict:
    return {
        "ok": bool(ok),
        "changed": bool(changed),
        "branch": branch,
        "old": old,
        "reason": reason,
        "changed_repos": list(changed_repos or []),
    }


def rename_task_branch(task: Task, cwd: Path, repo_ctx: dict | None, slug: str) -> dict:
    """Rename this task's worktree branch(es) to ``slug``, safely.

    Refuses reserved/empty names, an existing PR, and an already-pushed branch;
    allocates a suffix on collision under a process-wide lock; renames every
    worktree of a multi-repo task to the same name and rolls back on failure.
    Idempotent when the live branch already equals the target. Never raises and
    never imports the run journal — the caller records the event.
    """
    cwd = Path(cwd)
    ctx_branch = repo_ctx.get("branch") if isinstance(repo_ctx, dict) else None
    if not isinstance(repo_ctx, dict) or repo_ctx.get("mode") != runtime.WORKTREE_LABEL:
        return _branch_rename_result(
            False, False, ctx_branch, ctx_branch, "not a git worktree"
        )

    worktrees = _task_worktrees(cwd, repo_ctx)
    live: list[str] = []
    for _name, wt, _entry in worktrees:
        if not (wt / ".git").exists():
            continue
        branch = git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip()
        if branch and branch != "HEAD":
            live.append(branch)
    current = live[0] if live else (str(ctx_branch) if ctx_branch else None)
    if any(is_protected_branch(branch) for branch in live):
        return _branch_rename_result(
            False, False, current, current, "live branch is protected"
        )

    target = _normalize_branch_slug(slug)
    if not target:
        return _branch_rename_result(
            False, False, current, current, "branch name is empty after normalization"
        )
    if target in _RESERVED_BRANCH_NAMES:
        return _branch_rename_result(
            False, False, current, current, f"`{target}` is a reserved branch name"
        )
    if target.startswith("origin/"):
        return _branch_rename_result(
            False, False, current, current, "branch names may not start with `origin/`"
        )
    if live and all(branch == target for branch in live):
        return _branch_rename_result(True, False, target, current, None)
    if not live:
        return _branch_rename_result(
            False, False, current, current, "no git worktree found"
        )

    if pr_links.load_pr_links(task.id):
        return _branch_rename_result(
            False, False, current, current, "a pull request already exists"
        )
    if _branch_is_pushed(worktrees, set(live)):
        return _branch_rename_result(
            False, False, current, current, "branch already pushed"
        )

    repo_paths = _task_repo_paths(cwd, repo_ctx)
    with _repo_lock("branch-rename"):
        # A sub-repo may already sit on the target while its siblings do not (a
        # diverged multi-repo card). Its own live branch is not a collision, so
        # the remaining worktrees converge on the same name instead of a `-2`.
        new = _unique_branch_name(repo_paths, target, ignore=set(live))
        applied: list[tuple[Path, str]] = []
        renamed: list[tuple[str, dict | None, str]] = []
        unchanged: list[str] = []
        error = ""
        for name, wt, entry in worktrees:
            if not (wt / ".git").exists():
                error = f"{name}: worktree is not a git checkout"
                break
            old = git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip()
            if not old or old == "HEAD":
                error = f"{name}: detached HEAD"
                break
            if old == new:
                # Already on the target: `git branch -m <same> <same>` would fail.
                unchanged.append(name)
                continue
            res = subprocess.run(
                ["git", "-C", str(wt), "branch", "-m", old, new],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                error = res.stderr.strip() or res.stdout.strip() or f"{name}: git branch -m failed"
                break
            applied.append((wt, old))
            verified = git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip()
            if verified != new:
                error = f"{name}: rename verification failed (HEAD on {verified or 'unknown'})"
                break
            renamed.append((name, entry, old))

        if error:
            for wt, old in reversed(applied):
                rollback = subprocess.run(
                    ["git", "-C", str(wt), "branch", "-m", new, old],
                    capture_output=True,
                    text=True,
                )
                if rollback.returncode != 0:
                    log.warning(
                        "branch rename rollback failed in %s: %s",
                        wt,
                        rollback.stderr.strip() or rollback.stdout.strip(),
                    )
            return _branch_rename_result(
                False, False, current, current, error.strip()[:200]
            )

    repo_ctx["branch"] = new
    for _name, _wt, entry in worktrees:
        if isinstance(entry, dict):
            entry["branch"] = new
    if unchanged:
        log.info(
            "branch %s already live in %s; renamed the remaining worktrees",
            new,
            ", ".join(unchanged),
        )
    previous = current
    if previous == new and renamed:
        previous = renamed[0][2]
    return _branch_rename_result(
        True,
        True,
        new,
        previous,
        None,
        [name for name, _entry, _old in renamed],
    )


def git(cwd: Path, *args: str) -> str:
    agent_name = getattr(runtime.AGENT, "name", None) or runtime.AGENT_NAME
    return subprocess.run(
        [
            "git",
            "-c",
            f"user.name={agent_name}",
            "-c",
            f"user.email={agent_name}@kanban.local",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commits_ahead(path: Path, base_ref: str | None) -> int | None:
    """Number of commits on ``HEAD`` that are not on ``base_ref``, else ``None``.

    Uses an explicit base ref rather than ``@{u}``: fresh worktrees often have no
    upstream configured, and a missing/bad base must not look like zero commits.
    """
    if not base_ref:
        return None
    out = git(path, "rev-list", "--count", f"{base_ref}..HEAD")
    try:
        count = int(out.strip())
    except (TypeError, ValueError):
        return None
    return count if count >= 0 else None


def unpushed_commits(path: Path, branch: str | None) -> int | None:
    """Number of commits on ``HEAD`` that are not yet on the branch's own remote.

    Never compares against a base branch: a task branch that tracks
    ``origin/main`` (a common misconfiguration) must not report every pushed
    commit as unpushed, so an ``@{upstream}`` is only accepted when its branch
    component is the local branch itself (``origin/<branch>`` -> ``<branch>``);
    upstreams pointing at ``main``/``master`` or any other branch are rejected.

    Resolution order: the branch's own upstream, then ``origin/<branch>``
    (task worktrees are usually created without an upstream), then ``None``.
    Returns ``None`` when neither ref exists (a branch that was never pushed has
    no remote ref to compare against) or when any git call fails, so callers
    must read ``None`` as "unknown", never as "nothing to push".
    """
    try:
        name = (branch or "").strip()
        ref = ""
        upstream = git(
            path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"
        )
        # Strip the remote prefix: ``origin/<branch>`` tracks ``<branch>``; a
        # ref whose remaining path differs is a base branch, not this branch.
        if name and upstream and upstream.split("/", 1)[-1] == name:
            ref = upstream
        if not ref and name:
            candidate = f"origin/{name}"
            if git(path, "rev-parse", "--verify", "--quiet", candidate):
                ref = candidate
        if not ref:
            return None
        count = int(git(path, "rev-list", "--count", f"{ref}..HEAD").strip())
    except Exception:  # noqa: BLE001 - "unknown" must never break the caller
        log.debug("unpushed commit count failed for %s (%s)", path, branch, exc_info=True)
        return None
    return count if count >= 0 else None


def branch_pr_links(
    cwd: Path,
    branch: str,
    *,
    repo: str | None = None,
    limit: int = pr_links.GH_LIMIT,
    env: dict[str, str] | None = None,
) -> list[dict]:
    """PR link dicts for `branch` (any state), as seen by the host's `gh` CLI."""
    links, errors = pr_links.list_branch_prs(cwd, branch, repo=repo, limit=limit, env=env)
    for error in errors:
        log.info("PR lookup for %s in %s failed: %s", branch, cwd, error)
    return links


def branch_pr_urls(
    cwd: Path,
    branch: str,
    *,
    repo: str | None = None,
    limit: int = pr_links.GH_LIMIT,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Compatibility wrapper returning just the PR URLs for `branch`."""
    return [link["url"] for link in branch_pr_links(cwd, branch, repo=repo, limit=limit, env=env)]


def _canonical_pr_urls(comments: list) -> set[str]:
    """URLs already announced via canonical `🔗 Pull request:` comments."""
    urls: set[str] = set()
    for comment in comments:
        body = getattr(comment, "body_raw", "") or getattr(comment, "body_text", "") or ""
        for match in pr_links.CANONICAL_PR_COMMENT_RE.finditer(body):
            normalized = pr_links.normalize_pr_url(match.group(1))
            if normalized:
                urls.add(normalized)
    return urls


def announce_pr_links(
    task_id: str,
    targets: list[tuple],
    *,
    links: list[dict] | None = None,
    repo: str | None = None,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Post one card comment per new PR, deduped by exact normalized URL only.

    ``targets`` entries are ``(cwd, branch)`` or ``(cwd, branch, repo)``.  Pass
    ``links`` to announce already-collected link dicts instead of re-querying
    ``gh``.  Deduplication trusts only persisted links and canonical
    ``🔗 Pull request:`` comments — bare PR URLs mentioned in prose never
    suppress an announcement.  Returns the URLs that were posted; failures are
    logged and left unannounced so a later call retries them.
    """
    discovered = pr_links.merge_links(links or [])
    if not discovered:
        for target in targets or []:
            cwd, branch = target[0], target[1]
            target_repo = target[2] if len(target) > 2 else repo
            discovered.extend(branch_pr_links(cwd, branch, repo=target_repo, env=env))
        discovered = pr_links.merge_links(discovered)
    if not discovered:
        return []

    persisted = pr_links.load_pr_links(task_id)
    try:
        comments = runtime.BOARD.get_comments(task_id)
    except Exception:
        log.warning("task %s: reading comments for PR links failed", task_id, exc_info=True)
        try:
            pr_links.save_pr_links(task_id, discovered)
        except Exception:
            log.warning("task %s: saving PR links failed", task_id, exc_info=True)
        return []

    known = _canonical_pr_urls(comments)
    known.update(
        url
        for link in persisted
        if link.get("announced", True)
        for url in [pr_links.normalize_pr_url(str(link.get("url") or ""))]
        if url
    )

    posted: list[str] = []
    for link in discovered:
        url = link["url"]
        if url in known:
            continue
        try:
            runtime.BOARD.post_comment(task_id, f"🔗 Pull request: {url}")
        except Exception:
            log.warning("task %s: posting PR link failed", task_id, exc_info=True)
            continue
        link["announced"] = True
        known.add(url)
        posted.append(url)
        log.info("task %s: announced PR %s", task_id, url)

    try:
        pr_links.save_pr_links(task_id, discovered)
    except Exception:
        log.warning("task %s: saving PR links failed", task_id, exc_info=True)
    return posted


def ensure_repo(cwd: Path) -> None:
    if (cwd / ".git").exists():
        return
    git(cwd, "init", "-q")
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "--allow-empty", "-m", "start (files present before git tracking)")


def commit_run(cwd: Path, message: str) -> str | None:
    """Commit whatever the run changed; returns the short hash, or None if nothing changed."""
    git(cwd, "add", "-A")
    if not git(cwd, "status", "--porcelain"):
        return None
    git(cwd, "commit", "-q", "-m", message)
    return git(cwd, "rev-parse", "--short", "HEAD")


def _ensure_git_exclude(cwd: Path, pattern: str) -> None:
    """Add `pattern` to the repository's `.git/info/exclude` (works for worktrees too)."""
    common = git(cwd, "rev-parse", "--git-common-dir")
    if not common:
        return
    git_dir = Path(common)
    if not git_dir.is_absolute():
        git_dir = (cwd / git_dir).resolve()
    exclude = git_dir / "info" / "exclude"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text(encoding="utf-8", errors="replace").splitlines() if exclude.exists() else []
        if pattern not in [ln.strip() for ln in existing]:
            with exclude.open("a", encoding="utf-8") as f:
                if existing and not exclude.read_text(encoding="utf-8", errors="replace").endswith("\n"):
                    f.write("\n")
                f.write(f"{pattern}\n")
    except Exception:
        log.warning("could not update git exclude at %s", exclude, exc_info=True)
