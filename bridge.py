# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Kanban bridge: work with headless AI coding sessions through a kanban board.

Architecture:
- Board layer is pluggable via `providers.BoardProvider` (Planka v2 now; Trello/Linear later).
- Agent layer is pluggable via `providers.AgentProvider` (Agy with `--sandbox` now; Claude later).
- A card labelled with `KB_TRIGGER_LABEL` (default `agy`) starts a session in
  ~/workspace/kanban-tasks/task-<id>-<slug>/ (a git repo, one commit per run).
- The session/conversation ID is persisted on the card (invisible description tag on Planka).
- Your comments resume that session; replies are posted back as the bot user.
- Columns: To-Do until a run starts (⏳ Queued if slots full) -> Doing (30s progress) ->
  Need Action or Done (directly, without auto-audit). Dragging a card into Auditing triggers
  the read-only auditor -> Done (clean) or Flagged (problems found).
- The board is the source of truth: every 60s and at startup the bridge re-derives what
  each card needs from labels, metadata, and comments, so restarts lose nothing.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import html
import http.client
import json
import logging
import os
import queue
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from providers import find_missing_executables
from config import config_path, legacy_env_path, load_config_env
from planka_stack import PLANKA_HOST, PLANKA_PORT, bring_up as bring_up_planka, is_planka_path, upstream_target
from providers import (
    AgentProvider,
    BoardProvider,
    Comment,
    Task,
    format_usage_summary,
    is_valid_proxy_token,
    load_agent_provider,
    load_board_provider,
    parse_model_list,
)
from tools import describe_access_tools, load_access_tools
from report_ui import (
    ensure_balanced_fences,
    extract_questions,
    format_planka_summary,
    format_qa_reply,
    load_report,
    render_report_page,
    report_link,
    save_report,
    verify_report_sig,
)
import prompts
import ecc
from console import render as render_console
from console.assets import resolve_static
from settings_schema import RESTART_REQUIRED_KEYS
from version import VERSION
from ui import (
    delete_all_task_dirs,
    delete_task_dir,
    get_pricing_overview,
    get_settings_meta,
    list_agy_models,
    list_opencode_models,
    list_pricing_models,
    list_recent_logs,
    list_task_dirs,
    model_catalog_info,
    read_editable_settings,
    read_log_tail,
    task_dir_conflicts_active,
    update_config_file,
)

# TOML is authoritative; ambient env fills gaps; the legacy env file is a fallback.
ENV = load_config_env()
CONFIG_FILE_PATH = config_path(ENV)
ENV_FILE_PATH = legacy_env_path(ENV)
# Child processes keep today's systemd behaviour (secrets included).
os.environ.update(ENV)
START_TIME = time.time()

BOARD_NAME = ENV.get("KB_BOARD_PROVIDER", "planka")
AGENT_NAME = ENV.get("KB_AGENT_PROVIDER", "agy")
SECRET = ENV["WEBHOOK_SECRET"]
PORT = int(ENV.get("KB_PORT", "8787"))
BIND = ENV.get("KB_BIND", "127.0.0.1")

TASKS_ROOT = Path(ENV.get("KB_TASKS_ROOT", "~/workspace/kanban-tasks")).expanduser()
STATE_ROOT = Path(ENV.get("KB_STATE_ROOT", "~/.local/share/kb-agent")).expanduser()
LOGS_DIR = STATE_ROOT / "logs"
REPORTS_DIR = STATE_ROOT / "reports"

RUN_TIMEOUT = int(ENV.get("KB_RUN_TIMEOUT", "3600"))
MAX_CONCURRENT = int(ENV.get("KB_MAX_CONCURRENT", "2"))

TRIGGER_LABEL = ENV.get("KB_TRIGGER_LABEL", "agy")
PLAN_FIRST_LABEL = ENV.get("KB_PLAN_FIRST_LABEL", "plan-first")
DIRECT_LABEL = "direct"
ORCHESTRATOR_LABEL = ENV.get("KB_ORCHESTRATOR_LABEL", "orchestrator")
JUST_DO_IT_LABEL = ENV.get("KB_JUST_DO_IT_LABEL", "just-do-it")
DEFAULT_AGY_ORCHESTRATOR_MODEL = "gemini-pro-orchestrator-neon"


def _default_orchestrator_model(agent_name: str, env: dict[str, str]) -> str | None:
    configured = (env.get("KB_ORCHESTRATOR_MODEL") or "").strip()
    if configured:
        return configured
    if (agent_name or "").strip().lower() == "agy":
        return DEFAULT_AGY_ORCHESTRATOR_MODEL
    return None


ORCHESTRATOR_MODEL = _default_orchestrator_model(AGENT_NAME, ENV)
WORKTREE_LABEL = "worktree"
INPLACE_LABEL = "in-place"
SCRATCH_LABEL = "scratch"
SUBTASK_LIST_NAME = "Subagents & Tasks"
REPO_LABEL_PREFIX = "repo:"
SESSION_PREFIX = "session:"
SESSION_COLOR = "9e9e9e"
MODEL_LABEL_PREFIX = "model:"
MODEL_LABEL_COLOR = "00acc1"
INTAKE_HEAD = "⚙️ Configure this run"
REQUIRE_INTAKE = ENV.get("KB_REQUIRE_INTAKE", "1") == "1"

# Dynamic repo discovery: scans KB_REPOS_ROOT/*/.git (isolated from ~/workspace)
# plus optional KB_REPOS overrides.
REPOS_ROOT = Path(ENV.get("KB_REPOS_ROOT", "~/workspace/kb-agent/repos")).expanduser()


def _parse_repos(raw: str) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        name, path_str = entry.split("=", 1)
        name = name.strip().lower()
        if name:
            out[name] = Path(path_str.strip()).expanduser().resolve()
    return out


EXPLICIT_REPOS: dict[str, Path] = _parse_repos(ENV.get("KB_REPOS", ""))
SHARE_CARGO_TARGET = ENV.get("KB_SHARE_CARGO_TARGET", "1") == "1"
_repo_locks: dict[str, threading.Lock] = {}
_repo_locks_guard = threading.Lock()


def discover_repos() -> dict[str, Path]:
    """Return available single git repos under REPOS_ROOT plus any explicit KB_REPOS."""
    out: dict[str, Path] = {}
    if REPOS_ROOT.is_dir():
        for child in sorted(REPOS_ROOT.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_dir() and (child / ".git").exists():
                out[child.name.lower()] = child.resolve()
    out.update(EXPLICIT_REPOS)
    return out


def discover_workdirs() -> dict[str, list[tuple[str, Path]]]:
    """Return board-name -> list of `(repo_name, repo_path)` under REPOS_ROOT / KB_REPOS.

    Supports both:
      - Single-repo directory: `REPOS_ROOT/<name>/.git` -> `[(name, path)]`
      - Multi-repo workspace directory: `REPOS_ROOT/<name>/<subrepo>/.git` -> `[(sub1, path1), ...]`
    """
    out: dict[str, list[tuple[str, Path]]] = {}
    if REPOS_ROOT.is_dir():
        for child in sorted(REPOS_ROOT.iterdir()):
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
    for name, p in EXPLICIT_REPOS.items():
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


# Placeholder comments start with ⏳ so a restarted bridge can find interrupted ones.
PH = "⏳"
PH_QUEUED = f"{PH} _Queued: waiting for a free slot ({MAX_CONCURRENT} runs at a time)…_"
PH_WORKING = f"{PH} _Working on it…_"
PH_AUDIT = f"{PH} **🔍 Audit**: _reviewing…_"
LEGACY_PLACEHOLDERS = ("Working on it…", "🔍 Audit: reviewing…")

# Board column names (lower-cased)
BUCKET_BACKLOG = ENV.get("KB_BACKLOG_BUCKET", "backlog").strip().lower()
BUCKET_PLANNING = ENV.get("KB_PLANNING_BUCKET", "planning").strip().lower()
BUCKET_DOING = "doing"
BUCKET_NEEDS_ACTION = "need action"
BUCKET_PENDING = ENV.get("KB_PENDING_BUCKET", "pending").strip().lower()
BUCKET_AUDITING = ENV.get("KB_AUDIT_BUCKET", "auditing").strip().lower()
BUCKET_FLAGGED = "flagged"

# Optional auth proxy (used only by containerized providers that set needs_auth_proxy=True)
PROXY_PORT = int(ENV.get("KB_PROXY_PORT", "8788"))
CLAUDE_OAUTH_TOKEN = ENV.get("CLAUDE_OAUTH_TOKEN")
UPSTREAM = "api.anthropic.com"

# Global cap on simultaneous agent processes (task runs and audits).
RUN_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)

# Shutdown: first Ctrl-C / SIGTERM / code change sets SHUTDOWN (finish running jobs, start
# nothing new); second Ctrl-C sets FORCE (kill running jobs, mark interrupted, exit).
SHUTDOWN = threading.Event()
FORCE = threading.Event()
EXIT_RELOAD = 3  # tells run.sh to restart the bridge (code changed)
SHUTDOWN_STATE = {"reason": "stop", "last_signal": 0.0}


def request_service_action(action: str) -> str:
    """Trigger graceful drain + exit 3 (restart) or exit 0 (stop)."""
    if action == "restart":
        SHUTDOWN_STATE["reason"] = "reload"
        SHUTDOWN.set()
        return "Restarting kb-agent after active runs finish..."
    if action == "stop":
        SHUTDOWN_STATE["reason"] = "stop"
        SHUTDOWN.set()
        return "Stopping kb-agent after active runs finish..."
    raise ValueError(f"Unsupported service action: {action!r}")

_active: dict[str, str] = {}  # task id -> "run" / "audit"
_active_lock = threading.Lock()
_procs: set = set()

BOARD: BoardProvider
AGENT: AgentProvider


class ShuttingDown(Exception):
    pass


def active_jobs() -> dict[str, str]:
    with _active_lock:
        return dict(_active)


log = logging.getLogger("bridge")


# ---------- board helpers ----------


def session_id_is_compatible(provider: str, session_id: str) -> bool:
    """Session IDs belong to the provider that created them.

    OpenCode only accepts IDs starting with ``ses`` (e.g. ``ses_abc123``),
    while Agy and Claude use UUIDs. After switching ``KB_AGENT_PROVIDER``,
    a marker written by the old provider must be treated as *no session* so
    the new provider starts a fresh one and replaces the marker.
    """
    name = (provider or "").strip().lower()
    if name == "opencode":
        return session_id.startswith("ses")
    if name in ("agy", "claude"):
        return not session_id.startswith("ses")
    return True


def session_of(task: Task) -> str | None:
    for t in task.label_titles:
        if not t.startswith(SESSION_PREFIX):
            continue
        sid = t[len(SESSION_PREFIX):]
        if not session_id_is_compatible(AGENT.name, sid):
            log.info(
                "task %s: ignoring session %s (belongs to a different provider than %s)",
                task.id,
                sid[:12],
                AGENT.name,
            )
            continue
        return sid
    return None


def is_placeholder(comment: Comment) -> bool:
    text = comment.body_text
    for marker in ("🤖 Agy", "🤖 Claude", "🤖 Agent"):
        text = text.replace(marker, "")
    text = text.strip()
    return text.startswith(PH) or text in LEGACY_PLACEHOLDERS


def pending_user_comments(comments: list[Comment]) -> list[str]:
    """User comments posted after the bot's last comment: what still needs an answer."""
    pending: list[str] = []
    for c in reversed(comments):
        if BOARD.is_from_bot(c):
            break
        text = c.body_text.strip()
        if text:
            pending.append(text)
    return list(reversed(pending))


def wants_audit(task: Task) -> bool:
    """Audit only when the task has been explicitly moved into the Auditing column."""
    if AUDITED_LABEL in task.label_titles:
        return False
    return BOARD.current_bucket(task) == BUCKET_AUDITING


# ---------- task directory / repo worktree (git) ----------


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "task"


def resolve_repo(task: Task) -> tuple[str | None, Path | None]:
    """Match a card to a local git repo via `repo:<name|path>` label or matching board name."""
    lower_labels = {l.strip().lower() for l in task.label_titles}
    if SCRATCH_LABEL in lower_labels:
        return None, None
    repos = discover_repos()
    for lbl in task.label_titles:
        raw = lbl.strip()
        low = raw.lower()
        if low.startswith(REPO_LABEL_PREFIX):
            val = raw[len(REPO_LABEL_PREFIX):].strip()
            key = val.lower()
            if key in repos:
                return key, repos[key]
            p = Path(val).expanduser().resolve()
            if p.is_dir() and (p / ".git").exists():
                return p.name.lower(), p
            raise RuntimeError(
                f"Card requests `repo:{val}`, which was not found under {REPOS_ROOT} or KB_REPOS "
                f"(available: {', '.join(sorted(repos)) or 'none'})."
            )
    board_key = (task.project_name or "").strip().lower()
    if board_key and board_key in repos:
        return board_key, repos[board_key]
    return None, None


def resolve_workdir(task: Task) -> tuple[str | None, list[tuple[str, Path]]]:
    """Match a card to a workdir (1 or more git repos) via board name or `repo:` label.

    Cards on the general board (any named board not matching a directory under
    REPOS_ROOT / KB_REPOS) always run as empty scratch tasks.
    """
    lower_labels = {l.strip().lower() for l in task.label_titles}
    if SCRATCH_LABEL in lower_labels:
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
        if low.startswith(REPO_LABEL_PREFIX):
            val = raw[len(REPO_LABEL_PREFIX):].strip()
            key = val.lower()
            if key in workdirs:
                return key, workdirs[key]
            if key in repos:
                return key, [(key, repos[key])]
            p = Path(val).expanduser().resolve()
            if p.is_dir() and (p / ".git").exists():
                return p.name.lower(), [(p.name.lower(), p)]
            raise RuntimeError(
                f"Card requests `repo:{val}`, which was not found under {REPOS_ROOT} or KB_REPOS "
                f"(available: {', '.join(sorted(workdirs)) or 'none'})."
            )
    return None, []


def workspace_mode_of(task: Task) -> str | None:
    """Return 'scratch', 'worktree', 'in-place', or None if not yet chosen.

    Cards on a non-workdir (general) board always use 'scratch'. On workdir
    boards, explicit labels take precedence and default to 'worktree'.
    """
    low = {l.strip().lower() for l in task.label_titles}
    board_key = (task.project_name or "").strip().lower()
    if board_key and board_key not in discover_workdirs():
        return SCRATCH_LABEL
    if SCRATCH_LABEL in low:
        return SCRATCH_LABEL
    if JUST_DO_IT_LABEL.lower() in low:
        return WORKTREE_LABEL
    if INPLACE_LABEL in low:
        return INPLACE_LABEL
    if WORKTREE_LABEL in low:
        return WORKTREE_LABEL
    if any(l.startswith(REPO_LABEL_PREFIX) for l in low):
        return WORKTREE_LABEL
    if board_key:
        return WORKTREE_LABEL
    return None


def execution_mode_of(task: Task) -> str:
    """Return 'plan-first' or 'direct'; plan-first is the default."""
    low = {l.strip().lower() for l in task.label_titles}
    if PLAN_FIRST_LABEL.lower() in low or BOARD.current_bucket(task) == BUCKET_PLANNING:
        return PLAN_FIRST_LABEL
    if DIRECT_LABEL in low or JUST_DO_IT_LABEL.lower() in low:
        return DIRECT_LABEL
    return PLAN_FIRST_LABEL


def needs_intake(task: Task) -> bool:
    """Return True only when a new card's workspace cannot be inferred."""
    if not REQUIRE_INTAKE or task.done or session_of(task) is not None:
        return False
    ws = workspace_mode_of(task)
    if ws is None:
        return True
    # If worktree/in-place was picked, a repo or workdir must also be selected
    if ws in (WORKTREE_LABEL, INPLACE_LABEL):
        try:
            wname, wrepos = resolve_workdir(task)
        except RuntimeError:
            return True
        if not wname or not wrepos:
            return True
    return False


def has_intake_comment(comments: list[Comment]) -> Comment | None:
    for c in reversed(comments):
        if BOARD.is_from_bot(c) and INTAKE_HEAD in c.body_text:
            return c
    return None


def _default_base_ref(repo_path: Path) -> str:
    for ref in ("origin/main", "origin/master", "main", "master"):
        if git(repo_path, "rev-parse", "-q", "--verify", ref):
            return ref
    return "HEAD"


def _ensure_git_worktree(repo_path: Path, wt: Path, branch: str, lock_key: str) -> tuple[str, str]:
    """Create or reuse a git worktree at `wt` for `repo_path`. Returns `(branch, base_ref)`."""
    if not (repo_path / ".git").exists():
        raise RuntimeError(f"Configured repo `{repo_path.name}` is not a git repo: {repo_path}")
    with _repo_lock(lock_key):
        if wt.exists() and (wt / ".git").exists():
            cur_branch = git(wt, "rev-parse", "--abbrev-ref", "HEAD") or branch
            return cur_branch, _default_base_ref(repo_path)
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


def ensure_task_workspace(task: Task) -> tuple[Path, dict | None]:
    """Return `(cwd, repo_ctx)`.

    - Single repo (`repos/<name>/.git`): creates/reuses an isolated `git worktree` (or `in-place`).
    - Multi-repo workdir (`repos/<name>/<subrepo>/.git`): creates/reuses an umbrella directory
      containing one `git worktree` per sub-repo on branch `kanban/<id-tail>-<slug>`.
    - `scratch` (or no matching workdir): creates/reuses a standalone scratch git repo in `TASKS_ROOT`.
    """
    slug = _slug(task.title)
    ws_mode = workspace_mode_of(task)
    workdir_name, repo_list = resolve_workdir(task)
    if workdir_name and len(repo_list) == 1:
        repo_name, repo_path = repo_list[0]
        if not (repo_path / ".git").exists():
            raise RuntimeError(f"Configured repo `{repo_name}` is not a git repo: {repo_path}")
        if ws_mode == INPLACE_LABEL:
            branch = git(repo_path, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
            base_ref = _default_base_ref(repo_path)
            return repo_path, {
                "name": repo_name,
                "repo_path": repo_path,
                "branch": branch,
                "base_ref": base_ref,
                "mode": INPLACE_LABEL,
            }
        existing = sorted(TASKS_ROOT.glob(f"{workdir_name}-task-{task.id}-*"))
        short_id = task.id[-6:] if len(task.id) > 6 else task.id
        default_branch = f"kanban/{short_id}-{slug}"
        wt = existing[0] if existing and (existing[0] / ".git").exists() else TASKS_ROOT / f"{workdir_name}-task-{task.id}-{slug}"
        branch, base_ref = _ensure_git_worktree(repo_path, wt, default_branch, repo_name)
        return wt, {
            "name": repo_name,
            "repo_path": repo_path,
            "branch": branch,
            "base_ref": base_ref,
            "mode": WORKTREE_LABEL,
        }

    if workdir_name and len(repo_list) > 1:
        short_id = task.id[-6:] if len(task.id) > 6 else task.id
        default_branch = f"kanban/{short_id}-{slug}"
        if ws_mode == INPLACE_LABEL:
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
                "mode": INPLACE_LABEL,
                "multi_repo": True,
                "repos": sub_ctxs,
            }
        existing = sorted(TASKS_ROOT.glob(f"{workdir_name}-task-{task.id}-*"))
        umbrella = existing[0] if existing and existing[0].is_dir() else TASKS_ROOT / f"{workdir_name}-task-{task.id}-{slug}"
        umbrella.mkdir(parents=True, exist_ok=True)
        sub_ctxs = []
        for sname, spath in repo_list:
            wt = umbrella / sname
            branch, base_ref = _ensure_git_worktree(spath, wt, default_branch, f"{workdir_name}/{sname}")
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
            "branch": default_branch,
            "base_ref": sub_ctxs[0]["base_ref"],
            "mode": WORKTREE_LABEL,
            "multi_repo": True,
            "repos": sub_ctxs,
        }

    existing = sorted(TASKS_ROOT.glob(f"task-{task.id}-*"))
    d = existing[0] if existing else TASKS_ROOT / f"task-{task.id}-{slug}"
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
        slug = _slug(task.title)
        ws_mode = workspace_mode_of(task)
        workdir_name, repo_list = resolve_workdir(task)
        short_id = task.id[-6:] if len(task.id) > 6 else task.id
        default_branch = f"kanban/{short_id}-{slug}"

        if workdir_name and len(repo_list) == 1:
            repo_name, repo_path = repo_list[0]
            if not (repo_path / ".git").exists():
                raise RuntimeError(f"Configured repo `{repo_name}` is not a git repo: {repo_path}")
            if ws_mode == INPLACE_LABEL:
                branch = git(repo_path, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
                return (
                    repo_path,
                    {
                        "name": repo_name,
                        "repo_path": repo_path,
                        "branch": branch,
                        "base_ref": _default_base_ref(repo_path),
                        "mode": INPLACE_LABEL,
                    },
                    None,
                )
            existing = sorted(TASKS_ROOT.glob(f"{workdir_name}-task-{task.id}-*"))
            wt = (
                existing[0]
                if existing and (existing[0] / ".git").exists()
                else TASKS_ROOT / f"{workdir_name}-task-{task.id}-{slug}"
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
                    "mode": WORKTREE_LABEL,
                },
                None,
            )

        if workdir_name and len(repo_list) > 1:
            existing = sorted(TASKS_ROOT.glob(f"{workdir_name}-task-{task.id}-*"))
            umbrella = (
                existing[0]
                if existing and existing[0].is_dir()
                else TASKS_ROOT / f"{workdir_name}-task-{task.id}-{slug}"
            )
            if ws_mode == INPLACE_LABEL:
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
                        "mode": INPLACE_LABEL,
                        "multi_repo": True,
                        "repos": sub_ctxs,
                    },
                    None,
                )
            sub_ctxs = [
                {
                    "name": sname,
                    "repo_path": spath,
                    "worktree": umbrella / sname,
                    "branch": default_branch,
                    "base_ref": _default_base_ref(spath),
                }
                for sname, spath in repo_list
            ]
            return (
                umbrella,
                {
                    "name": workdir_name,
                    "repo_path": repo_list[0][1].parent,
                    "branch": default_branch,
                    "base_ref": sub_ctxs[0]["base_ref"],
                    "mode": WORKTREE_LABEL,
                    "multi_repo": True,
                    "repos": sub_ctxs,
                },
                None,
            )

        existing = sorted(TASKS_ROOT.glob(f"task-{task.id}-*"))
        d = existing[0] if existing else TASKS_ROOT / f"task-{task.id}-{slug}"
        return d, None, None
    except Exception as e:
        log.info("prompt preview: falling back to synthetic workspace: %s", e)
        return (
            TASKS_ROOT / "preview",
            {
                "name": "repo",
                "branch": "kanban/preview",
                "base_ref": "origin/main",
                "mode": WORKTREE_LABEL,
            },
            f"Could not derive workspace ({e}); using preview defaults.",
        )


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            f"user.name={AGENT.name}",
            "-c",
            f"user.email={AGENT.name}@kanban.local",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
    ).stdout.strip()


PR_URL_RE = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/pull/\d+")


def branch_pr_urls(cwd: Path, branch: str) -> list[str]:
    """PR URLs for `branch` (any state), as seen by the host's `gh` CLI."""
    if not branch:
        return []
    try:
        res = subprocess.run(
            ["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "url", "-q", ".[].url"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        log.warning("gh pr list for %s failed in %s", branch, cwd, exc_info=True)
        return []
    if res.returncode != 0:
        log.info("gh pr list for %s exited %d: %s", branch, res.returncode, res.stderr.strip()[:200])
        return []
    return [u for u in res.stdout.split() if PR_URL_RE.fullmatch(u)]


def announce_pr_links(task_id: str, targets: list[tuple[Path, str]]) -> None:
    """Post one card comment per PR opened on the run's branches, skipping PRs already announced."""
    urls = list(dict.fromkeys(u for cwd, branch in targets for u in branch_pr_urls(cwd, branch)))
    if not urls:
        return
    try:
        known = set(PR_URL_RE.findall("\n".join(c.body_raw or c.body_text for c in BOARD.get_comments(task_id))))
    except Exception:
        log.warning("task %s: reading comments for PR links failed", task_id, exc_info=True)
        return
    for url in urls:
        if url in known:
            continue
        try:
            BOARD.post_comment(task_id, f"🔗 Pull request: {url}")
            log.info("task %s: announced PR %s", task_id, url)
        except Exception:
            log.warning("task %s: posting PR link failed", task_id, exc_info=True)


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


# ---------- prompt & status ----------

PLAN_APPROVE_RE = re.compile(
    r"^\s*(do it|proceed|go ahead|implement|start implementing|approved? to implement|lgtm\b.*implement)\b",
    re.I,
)


def is_plan_first(task: Task) -> bool:
    return execution_mode_of(task) == PLAN_FIRST_LABEL


def is_orchestrator(task: Task) -> bool:
    low = {l.strip().lower() for l in task.label_titles}
    if ORCHESTRATOR_LABEL.lower() in low:
        return True
    return JUST_DO_IT_LABEL.lower() not in low


def subagent_tool_hint(
    agent_name: str | None, reviewer_model: str | None = None, ecc_enabled: bool = False
) -> str:
    name = (agent_name or "").strip().lower()
    ecc_note = (
        "; delegate review/planning/TDD work to the ECC specialist subagents"
        if ecc_enabled
        else ""
    )
    if name == "claude":
        return f"the `Agent` tool (use the read-only `reviewer` subagent for review{ecc_note})"
    if name == "agy":
        hint = "`swarm` or `invoke_subagent`"
        models = parse_model_list(reviewer_model)
        if models:
            hint += f" (for the reviewer subagent, pass `model: {models[0]}`)"
        if ecc_enabled:
            hint += "; ECC specialist subagents are available for review/planning/TDD"
        return hint
    if name == "opencode":
        return (
            "the `subagent` tool (use the read-only `reviewer` subagent for review; "
            f"`general` / `explore` for implementation and research{ecc_note})"
        )
    return "your provider's subagent/task tool"


def build_task_prompt(task: Task, pending: list[str], *, resume: bool = False) -> str:
    header = prompts.render(
        "task.header",
        {"title": task.title, "description": task.description_text},
        env=ENV,
    ).strip()
    comments = ""
    if pending:
        comments = prompts.render(
            "task.comments", {"comments": "\n\n".join(pending)}, env=ENV
        )
    if resume:
        return comments
    return header + (f"\n\n{comments}" if comments else "")


def system_prompt(
    task: Task,
    granted: list[str],
    cwd: Path,
    repo_ctx: dict | None = None,
    plan_only: bool = False,
    agent_cwd: Path | None = None,
    orchestrator: bool = False,
) -> str:
    view_cwd = agent_cwd or cwd
    tools = load_access_tools(ENV)
    parts = [prompts.render("system.identity", {"task_id": task.id}, env=ENV)]

    if repo_ctx:
        if repo_ctx.get("multi_repo"):
            sub_desc = ", ".join(
                f"`{r['name']}` (branch `{r['branch']}`, base `{r['base_ref']}`)"
                for r in repo_ctx.get("repos") or []
            )
            loc_line = (
                f"You are working inside multi-repo workspace `{repo_ctx['name']}` at `{view_cwd}` "
                f"containing `{repo_ctx['mode']}` repositories: {sub_desc}. "
                "Make commits inside each modified repository subdirectory rather than the parent folder. "
            )
        elif repo_ctx.get("mode") == INPLACE_LABEL:
            loc_line = (
                f"You are working **in-place** inside repository `{repo_ctx['name']}` at `{view_cwd}` "
                f"(current branch: `{repo_ctx['branch']}`). Do NOT discard unrelated uncommitted user "
                "changes; create or switch to a feature branch before making commits. "
            )
        else:
            loc_line = (
                f"You are working inside an isolated `git worktree` of repository `{repo_ctx['name']}` "
                f"at `{view_cwd}` on feature branch `{repo_ctx['branch']}` (branched from `{repo_ctx['base_ref']}`). "
            )
        repo_part = prompts.render("system.workspace", {"location": loc_line}, env=ENV)
        hints = "".join(f"- {t.workflow_hint}\n" for t in tools.values() if t.workflow_hint).rstrip("\n")
        if hints:
            repo_part += "\n" + hints
        if not plan_only:
            repo_part += "\n" + prompts.get_text("system.repo_summary", env=ENV)
        parts.append(repo_part)
    else:
        parts.append(prompts.render("system.standalone", {"view_cwd": str(view_cwd)}, env=ENV))

    max_turns = getattr(globals().get("AGENT"), "max_turns", None)
    turns_note = f" and at most {max_turns} agent turns" if max_turns else ""
    parts.append(
        prompts.render(
            "system.limits",
            {"timeout_minutes": max(1, RUN_TIMEOUT // 60), "turns_note": turns_note},
            env=ENV,
        )
    )

    if plan_only:
        parts.append(prompts.get_text("system.plan_first", env=ENV))

    agent = globals().get("AGENT")
    agent_name = getattr(agent, "name", None) or AGENT_NAME
    pack = ecc.resolve(ENV) if ecc.enabled(ENV) else None
    if orchestrator:
        parts.append(
            prompts.render(
                "system.orchestrator",
                {
                    "subagent_hint": subagent_tool_hint(
                        agent_name, ENV.get("KB_REVIEWER_MODEL"), pack is not None
                    )
                },
                env=ENV,
            )
        )

    if pack is not None:
        parts.append(ecc.prompt_block(pack, agent_name))

    if tools:
        access_text = prompts.render(
            "system.access_request",
            {"access_items": ", ".join(t.describe() for t in tools.values())},
            env=ENV,
        )
    else:
        access_text = prompts.get_text("system.access_none", env=ENV)
    granted_text = prompts.render(
        "system.access_granted", {"granted": ", ".join(granted) or "none"}, env=ENV
    )
    parts.append(granted_text + "\n" + access_text)

    parts.append(prompts.get_text("system.checklist", env=ENV))

    parts.append(
        prompts.render(
            "system.attachments",
            {"attachments_dir": str(view_cwd / ATTACHMENTS_DIR_NAME)},
            env=ENV,
        )
    )

    parts.append(prompts.get_text("system.report", env=ENV))

    extra = prompts.get_card_extra(task.id, env=ENV).strip()
    if extra:
        parts.append(prompts.render("system.card_extra", {"extra": extra}, env=ENV))

    parts.append(prompts.get_text("system.status", env=ENV))
    return "\n\n".join(parts)


def preview_prompts(card_id: str | None = None) -> dict:
    """Assemble the exact prompts a run would receive, without sending anything.

    With a ``card_id`` the live card and its pending user comments are used; with
    no card a synthetic example task is previewed (no board lookups). The result
    models a **new-session** prompt only — resume runs receive just new comments,
    and inbound attachments / container workdir mapping are not previewed. The
    workspace is derived read-only via :func:`preview_workspace`.
    """
    notes: list[str] = []
    if card_id:
        task = BOARD.get_task(str(card_id))
        comments = BOARD.get_comments(str(card_id))
        # Match what a *new* session receives; resume runs get only new comments.
        pending = pending_user_comments(comments)
        task_prompt = build_task_prompt(task, pending)
        plan_only = is_plan_first(task)
        orchestrator = is_orchestrator(task)
    else:
        task = Task(id="123", title="Example task", description_text="Example description")
        task_prompt = build_task_prompt(task, [])
        # No card/board lookup: use synthetic defaults instead of current_bucket().
        plan_only = False
        orchestrator = True
        notes.append(
            "Synthetic example task: plan-first is off, orchestrator is on, and no "
            "card/board lookups were made."
        )

    cwd, repo_ctx, ws_warning = preview_workspace(task)
    if ws_warning:
        notes.append(ws_warning)
    notes.append(
        "Preview shows a new-session prompt; resume runs receive only new pending "
        "comments. Inbound attachments and container workdir mapping are not included."
    )

    system_prompt_text = system_prompt(
        task,
        granted_access(task),
        cwd,
        repo_ctx=repo_ctx,
        plan_only=plan_only,
        orchestrator=orchestrator,
    )

    if AGENT.name in ("opencode", "agy"):
        wrapped = (
            f"<bridge_instructions>\n{system_prompt_text}\n</bridge_instructions>\n\n{task_prompt}"
        )
    elif AGENT.name == "claude":
        wrapped = (
            "[claude --append-system-prompt]\n"
            f"{system_prompt_text}\n\n"
            "[claude -p prompt]\n"
            f"{task_prompt}"
        )
    else:
        wrapped = f"{system_prompt_text}\n\n{task_prompt}"

    return {
        "system_prompt": system_prompt_text,
        "task_prompt": task_prompt,
        "card_extra": prompts.get_card_extra(task.id, env=ENV),
        "provider": AGENT.name,
        "wrapped_prompt": wrapped,
        "card_id": task.id,
        "card_title": task.title,
        "warning": " ".join(notes) if notes else None,
    }


STATUS_RE = re.compile(r"\n*\s*STATUS:\s*(NEEDS_INPUT|DONE)\s*$")
ACCESS_REQUEST_RE = re.compile(r"^\s*ACCESS_REQUEST:\s*(.+?)\s*$", re.M)
DONE_CMD_RE = re.compile(
    r"^\s*(?:please\s+)?(?:mark\s+(?:this\s+)?(?:card\s+)?(?:as\s+)?)?(?:move\s+(?:this\s+)?(?:card\s+)?to\s+)?(done|close)\s*[.!]?\s*$",
    re.I,
)
_CHECKLIST_HEAD_RE = re.compile(r"^\s*CHECKLIST:\s*(.+?)\s*$")
_CHECKLIST_ITEM_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$")
_ATTACH_LINE_RE = re.compile(r"^\s*ATTACH:\s*(.+?)\s*$")

ATTACHMENTS_DIR_NAME = ".kanban-attachments"
MAX_ATTACHMENT_BYTES = int(ENV.get("KB_MAX_ATTACHMENT_MB", "25")) * 1024 * 1024
_FORBIDDEN_ATTACH_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx")
_FORBIDDEN_ATTACH_NAMES = {".env", ".netrc", "credentials", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"}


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


def extract_attachments(text: str) -> tuple[str, list[tuple[str, str | None]]]:
    """Extract `ATTACH: <path>` or `ATTACH: <path> | <name>` directives outside fenced code blocks."""
    lines = text.splitlines()
    kept: list[str] = []
    out: list[tuple[str, str | None]] = []
    in_fence = False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            kept.append(line)
            continue
        if not in_fence:
            m = _ATTACH_LINE_RE.match(line)
            if m:
                raw = m.group(1).strip()
                if "|" in raw:
                    path_part, name_part = raw.split("|", 1)
                    disp = name_part.strip() or None
                else:
                    path_part, disp = raw, None
                path_part = path_part.strip().strip("`'\"<>")
                if path_part:
                    out.append((path_part, disp))
                    continue
        kept.append(line)
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return cleaned, out


def resolve_attachable_path(
    raw_path: str,
    cwd: Path,
    session_id: str | None = None,
    agent_cwd: Path | None = None,
) -> tuple[Path | None, str | None]:
    """Validate an agent-requested `ATTACH:` path against workspace/session-brain boundaries.

    When `agent_cwd` differs from host `cwd` (e.g. Docker container sees `/work`), paths inside
    `agent_cwd` are mapped back onto host `cwd` before resolving and enforcing workspace boundaries.
    """
    p_str = raw_path.strip()
    if p_str.startswith("file://"):
        p_str = p_str[len("file://") :]
    p = Path(p_str).expanduser()
    if p.is_absolute() and agent_cwd is not None:
        # Lexically normalize before checking container prefix so `/work/../etc/passwd` cannot escape.
        norm_p = Path(os.path.normpath(str(p)))
        norm_agent = Path(os.path.normpath(str(agent_cwd)))
        if norm_agent != cwd.resolve():
            try:
                rel = norm_p.relative_to(norm_agent)
                p = cwd / rel
            except ValueError:
                pass
    if not p.is_absolute():
        p = cwd / p
    try:
        resolved = p.resolve(strict=True)
    except FileNotFoundError:
        return None, f"`{raw_path}`: file not found"
    except Exception as e:
        return None, f"`{raw_path}`: invalid path ({e})"
    if not resolved.is_file():
        return None, f"`{raw_path}`: not a regular file"

    allowed_roots = [cwd.resolve()]
    if session_id and re.fullmatch(r"[A-Za-z0-9._-]+", session_id):
        brain_root = (Path.home() / ".gemini" / "antigravity-cli" / "brain" / session_id).resolve()
        if brain_root.exists():
            allowed_roots.append(brain_root)

    if not any(resolved == r or r in resolved.parents for r in allowed_roots):
        return None, f"`{raw_path}`: outside allowed workspace"
    if ".git" in resolved.parts:
        return None, f"`{raw_path}`: files inside `.git` cannot be attached"

    lower_name = resolved.name.lower()
    if (
        lower_name in _FORBIDDEN_ATTACH_NAMES
        or lower_name.startswith(".env.")
        or lower_name.endswith(_FORBIDDEN_ATTACH_SUFFIXES)
    ):
        return None, f"`{resolved.name}`: sensitive file type blocked"

    size = resolved.stat().st_size
    if size > MAX_ATTACHMENT_BYTES:
        return None, f"`{resolved.name}`: exceeds {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB limit"
    return resolved, None


def format_inbound_attachments(
    attachments: list,
    host_cwd: Path | None = None,
    agent_cwd: Path | None = None,
) -> str:
    """Render a compact prompt block listing downloaded card attachments and links."""
    if not attachments:
        return ""
    lines = []
    host_root = host_cwd.resolve() if host_cwd is not None else None
    for att in attachments:
        if att.kind == "link":
            lines.append(f"- [link] {att.name}: {att.url}")
        elif att.local_path is not None:
            display_path = att.local_path
            if host_root is not None and agent_cwd is not None and agent_cwd != host_root:
                try:
                    display_path = agent_cwd / att.local_path.resolve().relative_to(host_root)
                except ValueError:
                    pass
            kind_tag = "image" if att.is_image else (att.mime_type or "file")
            size_kb = max(1, (att.size_bytes + 1023) // 1024) if att.size_bytes else 0
            size_note = f", {size_kb} KB" if size_kb else ""
            lines.append(f"- `{display_path}` ({att.name}; {kind_tag}{size_note})")
        else:
            lines.append(f"- {att.name} (could not be downloaded / exceeds size limit)")
    intro = prompts.get_text("task.attachments_intro", env=ENV)
    return intro + "\n" + "\n".join(lines)


def filter_ecc_skills_used(
    skills: list[str], pack: ecc.HarnessPack | None
) -> list[str]:
    """Keep only skills provided by the resolved ECC pack, preserving order."""
    if pack is None:
        return []
    available = {p.name for p in pack.skills}
    kept: list[str] = []
    seen: set[str] = set()
    for skill in skills:
        if skill in available and skill not in seen:
            seen.add(skill)
            kept.append(skill)
    return kept


def ecc_skills_footer(skills: list[str]) -> str:
    """Report which ECC skills the agent loaded (report-only, never gates status)."""
    if not skills:
        return "\n\n*ECC skills used: none*"
    return "\n\n*ECC skills used: " + ", ".join(skills) + "*"


def split_status(text: str) -> tuple[str, str]:
    """Strip the trailing status line; anything unclear counts as needing input."""
    m = STATUS_RE.search(text)
    if not m:
        return text, "NEEDS_INPUT"
    return text[: m.start()].rstrip(), m.group(1)


def extract_checklists(text: str) -> tuple[str, list[tuple[str, list[tuple[str, bool]]]]]:
    """Extract `CHECKLIST: <name>` blocks with `- [x]` / `- [ ]` items from an agent reply.

    Returns `(cleaned_text, [(list_name, [(item_text, is_completed), ...]), ...])`.
    """
    lines = text.splitlines()
    kept: list[str] = []
    checklists: list[tuple[str, list[tuple[str, bool]]]] = []
    i = 0
    while i < len(lines):
        hm = _CHECKLIST_HEAD_RE.match(lines[i])
        if hm:
            name = hm.group(1).strip()
            items: list[tuple[str, bool]] = []
            j = i + 1
            while j < len(lines):
                im = _CHECKLIST_ITEM_RE.match(lines[j])
                if im:
                    items.append((im.group(2).strip(), im.group(1).lower() == "x"))
                    j += 1
                elif not lines[j].strip() and j + 1 < len(lines) and _CHECKLIST_ITEM_RE.match(lines[j + 1]):
                    j += 1
                else:
                    break
            checklists.append((name, items))
            i = j
            continue
        kept.append(lines[i])
        i += 1
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return cleaned, checklists


def _is_reserved_checklist(name: str) -> bool:
    """True for the live 'Subagents & Tasks' list, which must stay append-only."""
    return name.strip().lower() == SUBTASK_LIST_NAME.lower()


# ---------- access grants (approved by user in comments or confirm page) ----------

ACCESS_PREFIX = "access:"
ACCESS_COLOR = "7e57c2"
ACCESS_REQUEST_HEAD = "🔐 Access requested:"
APPROVE_RE = re.compile(r"^\s*(approve|deny)\b(.*)$", re.I | re.S)


def normalize_access_item(item: str) -> tuple[str | None, str | None]:
    item = item.strip().strip("`").lower()
    kind, sep, variant = item.partition(":")
    tool = load_access_tools(ENV).get(kind)
    if tool is None:
        return None, f"`{item}`: unknown or disabled access type"
    if sep and not variant:
        return None, f"`{item}`: needs a profile, e.g. `{kind}:<profile>`"
    if err := tool.validate(variant):
        return None, f"`{item}`: {err}"
    return item, None


def granted_access(task: Task) -> list[str]:
    return [t[len(ACCESS_PREFIX):] for t in task.label_titles if t.startswith(ACCESS_PREFIX)]


def latest_access_request(comments: list[Comment]) -> list[str]:
    for c in reversed(comments):
        if BOARD.is_from_bot(c) and ACCESS_REQUEST_HEAD in c.body_text:
            line = c.body_text.split(ACCESS_REQUEST_HEAD, 1)[1].splitlines()[0]
            return [i.strip().strip("`") for i in line.split(",") if i.strip()]
    return []


def apply_access_decisions(task: Task, comments: list[Comment], pending: list[str]) -> list[str]:
    notes: list[str] = []
    for text in pending:
        m = APPROVE_RE.match(text)
        if not m:
            continue
        action, rest = m.group(1).lower(), m.group(2)
        items = [i for i in re.split(r"[,\s]+", rest.strip()) if i] or latest_access_request(comments)
        if action == "deny":
            notes.append(
                f"The user DENIED access: {', '.join(items) or 'the request'}. "
                "Continue without it or explain what you can't do."
            )
            continue
        granted, errors = [], []
        for raw in items:
            item, err = normalize_access_item(raw)
            if err:
                errors.append(err)
            else:
                BOARD.add_label(task.id, ACCESS_PREFIX + item, ACCESS_COLOR)
                granted.append(item)
        if granted:
            notes.append(f"The user APPROVED access: {', '.join(granted)}. It is available in this run.")
        if errors:
            notes.append("These approvals were rejected by the bridge: " + "; ".join(errors))
        log.info("task %s: access granted %s, rejected %s", task.id, granted, errors)
    return notes


APPROVAL_BASE = ENV.get("KB_APPROVAL_BASE") or ENV.get("KB_PUBLIC_URL", f"http://localhost:{PORT}")


def sign_access(task_id: str, request_comment_id: str, action: str, items: list[str]) -> str:
    msg = f"{task_id}|{request_comment_id}|{action}|{','.join(items)}"
    return hmac.new(SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def access_link(task_id: str, request_comment_id: str, action: str, items: list[str]) -> str:
    q = urllib.parse.urlencode(
        {
            "t": task_id,
            "c": request_comment_id,
            "a": action,
            "i": ",".join(items),
            "s": sign_access(task_id, request_comment_id, action, items),
        }
    )
    return f"{APPROVAL_BASE}/access?{q}"


def access_request_block(task_id: str, request_comment_id: str, items: list[str]) -> str:
    links = [f"[✅ Approve all]({access_link(task_id, request_comment_id, 'approve', items)})"]
    if len(items) > 1:
        links += [
            f"[✅ Approve `{i}`]({access_link(task_id, request_comment_id, 'approve', [i])})"
            for i in items
        ]
    links.append(f"[❌ Deny]({access_link(task_id, request_comment_id, 'deny', items)})")
    return (
        f"\n\n---\n**{ACCESS_REQUEST_HEAD}** {', '.join(f'`{i}`' for i in items)}\n\n"
        + " · ".join(links)
        + "\n\n*or reply `approve`, `approve <item>`, `deny`*"
    )


def request_still_open(task_id: str, request_comment_id: str) -> bool:
    comments = BOARD.get_comments(task_id)
    if not comments or comments[-1].id != request_comment_id:
        return False
    return ACCESS_REQUEST_HEAD in comments[-1].body_text


def access_page(
    title: str,
    body: str,
    button: str | None = None,
    auto_close_url: str | None = None,
) -> str:
    form = (
        f'<form method="post"><button type="submit">{html.escape(button)}</button></form>'
        if button
        else ""
    )
    script = ""
    if auto_close_url:
        script = (
            "<script>setTimeout(() => {"
            " try { window.close(); } catch (_) {}"
            f" setTimeout(() => {{ if (!window.closed) location.replace({json.dumps(auto_close_url)}); }}, 250);"
            "}, 350);</script>"
        )
    return f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{html.escape(title)}</title>
<style>body{{font:16px system-ui;background:#1e2230;color:#e6e6e6;display:grid;place-items:center;
min-height:90vh;margin:0}}main{{max-width:28rem;padding:2rem;background:#272c3b;border-radius:12px}}
button{{font:inherit;padding:.6rem 1.2rem;border:0;border-radius:8px;background:#4f7cff;color:#fff;
cursor:pointer}}a{{color:#8fb0ff}}code{{background:#11141c;padding:.1rem .3rem;border-radius:4px}}</style>
<main><h2>{html.escape(title)}</h2>{body}{form}</main>{script}"""


def handle_access_click(method: str, query: str) -> tuple[int, str]:
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    try:
        task_id, comment_id, action = q["t"], q["c"], q["a"]
        items = [i for i in q.get("i", "").split(",") if i]
    except KeyError:
        return 400, access_page("Bad link", "<p>This link is malformed.</p>")

    expected = sign_access(task_id, comment_id, action, items)
    if action not in ("approve", "deny") or not hmac.compare_digest(q.get("s", ""), expected):
        return 403, access_page("Invalid link", "<p>This link's signature doesn't match.</p>")

    back = f'<p><a href="{BOARD.task_url(task_id)}">Back to the task</a></p>'
    if not request_still_open(task_id, comment_id):
        return 409, access_page(
            "Already answered",
            "<p>This request was already answered or superseded.</p>" + back,
        )

    what = ", ".join(f"<code>{html.escape(i)}</code>" for i in items)
    if method == "GET":
        verb = "Grant" if action == "approve" else "Deny"
        return 200, access_page(
            f"{verb} access for task #{task_id}?",
            f"<p>{verb} {what} to {html.escape(AGENT.name)} for this task.</p>",
            button=f"{verb} access",
        )

    BOARD.post_user_comment(task_id, f"{action} {' '.join(items)}")
    enqueue(task_id)  # also kick immediately in case board is polling-only
    done = "Approved" if action == "approve" else "Denied"
    return 200, access_page(
        f"{done}: {', '.join(items)}",
        "<p>The agent will continue shortly. Returning to card…</p>" + back,
        auto_close_url=BOARD.task_url(task_id),
    )


def sign_proceed(task_id: str, plan_comment_id: str) -> str:
    msg = f"{task_id}|{plan_comment_id}|proceed"
    return hmac.new(SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def proceed_block(task_id: str, plan_comment_id: str) -> str:
    q = urllib.parse.urlencode(
        {"t": task_id, "c": plan_comment_id, "s": sign_proceed(task_id, plan_comment_id)}
    )
    return (
        f"\n\n---\n**Ready to implement?** [🚀 Do it]({APPROVAL_BASE}/proceed?{q})\n\n"
        "*or reply `do it`*"
    )


def handle_proceed_click(method: str, query: str) -> tuple[int, str]:
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    try:
        task_id, comment_id = q["t"], q["c"]
    except KeyError:
        return 400, access_page("Bad link", "<p>This link is malformed.</p>")

    if not hmac.compare_digest(q.get("s", ""), sign_proceed(task_id, comment_id)):
        return 403, access_page("Invalid link", "<p>This link's signature doesn't match.</p>")

    back = f'<p><a href="{BOARD.task_url(task_id)}">Back to the task</a></p>'
    comments = BOARD.get_comments(task_id)
    if not comments or comments[-1].id != comment_id:
        return 409, access_page(
            "Already answered",
            "<p>This spec was already answered or superseded.</p>" + back,
        )

    if method == "GET":
        return 200, access_page(
            f"Implement task #{task_id}?",
            f"<p>{html.escape(AGENT.name)} will exit plan-only mode and implement the spec.</p>",
            button="Do it",
        )

    BOARD.post_user_comment(task_id, "do it")
    enqueue(task_id)
    return 200, access_page(
        "Starting implementation",
        "<p>The agent will start implementing shortly. Returning to card…</p>" + back,
        auto_close_url=BOARD.task_url(task_id),
    )


# ---------- pre-run intake (workspace mode + plan-first/direct) ----------

LABEL_COLORS = {
    WORKTREE_LABEL: "4f7cff",
    INPLACE_LABEL: "fb8c00",
    SCRATCH_LABEL: "9e9e9e",
    PLAN_FIRST_LABEL: "fbc02d",
    DIRECT_LABEL: "43a047",
    ORCHESTRATOR_LABEL: "7e57c2",
    JUST_DO_IT_LABEL: "ad1457",
}


def reconcile_default_labels(task: Task) -> Task:
    """Make a new card's visible labels match its effective mode.

    Default cards get `plan-first` + `orchestrator`; explicit `direct` keeps
    `orchestrator` on; `just-do-it` drops both and adds `direct` (+ `worktree`
    when a repo is resolvable).
    """
    task = BOARD.get_task(task.id)
    low = {l.strip().lower() for l in task.label_titles}
    if is_orchestrator(task):
        if ORCHESTRATOR_LABEL.lower() not in low:
            BOARD.add_label(task.id, ORCHESTRATOR_LABEL, LABEL_COLORS[ORCHESTRATOR_LABEL])
    else:
        BOARD.remove_labels(task, lambda t: t.strip().lower() == ORCHESTRATOR_LABEL.lower())
    if execution_mode_of(task) == DIRECT_LABEL:
        BOARD.remove_labels(task, lambda t: t.strip().lower() == PLAN_FIRST_LABEL.lower())
        if DIRECT_LABEL not in low:
            BOARD.add_label(task.id, DIRECT_LABEL, LABEL_COLORS[DIRECT_LABEL])
    elif PLAN_FIRST_LABEL.lower() not in low:
        BOARD.add_label(task.id, PLAN_FIRST_LABEL, LABEL_COLORS[PLAN_FIRST_LABEL])
    if (
        JUST_DO_IT_LABEL.lower() in low
        and WORKTREE_LABEL not in low
        and workspace_mode_of(task) == WORKTREE_LABEL
    ):
        BOARD.add_label(task.id, WORKTREE_LABEL, LABEL_COLORS[WORKTREE_LABEL])
    return BOARD.get_task(task.id)


def sign_setup(task_id: str) -> str:
    return hmac.new(SECRET.encode(), f"setup|{task_id}".encode(), hashlib.sha256).hexdigest()[:32]


def setup_link(task_id: str) -> str:
    q = urllib.parse.urlencode({"t": task_id, "s": sign_setup(task_id)})
    return f"{APPROVAL_BASE}/setup?{q}"


def intake_comment_text(task: Task) -> str:
    board_name = (task.project_name or "").strip()
    target_hint = ""
    if board_name:
        workdirs = discover_workdirs()
        bkey = board_name.lower()
        if bkey in workdirs:
            subs = workdirs[bkey]
            if len(subs) == 1:
                target_hint = f"- **Board Target:** `{board_name}` → repo `{bkey}` (`worktree`)\n"
            else:
                names = ", ".join(f"`{n}`" for n, _ in subs)
                target_hint = f"- **Board Target:** `{board_name}` → workdir `{bkey}` ({names}, `worktree`)\n"
        else:
            target_hint = f"- **Board Target:** `{board_name}` → standalone `scratch` folder\n"
    repos = sorted(discover_repos())
    repo_examples = ", ".join(f"`{r}`" for r in repos[:6]) or "`<repo>`"
    if len(repos) > 6:
        repo_examples += f" (+{len(repos) - 6} more)"
    body = prompts.render(
        "intake.body",
        {
            "agent": AGENT.name,
            "setup_link": setup_link(task.id),
            "target_hint": target_hint,
            "plan_label": PLAN_FIRST_LABEL,
            "orchestrator_label": ORCHESTRATOR_LABEL,
            "just_do_it_label": JUST_DO_IT_LABEL,
            "direct_label": DIRECT_LABEL,
            "repo_examples": repo_examples,
        },
        env=ENV,
    )
    return f"### {INTAKE_HEAD}\n\n" + body


def apply_intake_selection(
    task: Task,
    repo_choice: str,
    custom_path: str,
) -> str:
    """Apply the chosen target (repo worktree or scratch) plus default mode labels."""
    repos = discover_repos()
    BOARD.remove_labels(
        task,
        lambda t: t.strip().lower()
        in (
            WORKTREE_LABEL,
            INPLACE_LABEL,
            SCRATCH_LABEL,
            PLAN_FIRST_LABEL.lower(),
            DIRECT_LABEL,
            ORCHESTRATOR_LABEL.lower(),
        )
        or t.strip().lower().startswith(REPO_LABEL_PREFIX),
    )

    custom_path = (custom_path or "").strip()
    repo_choice = (repo_choice or "").strip().lower()

    if custom_path:
        p = Path(custom_path).expanduser().resolve()
        if not (p.is_dir() and (p / ".git").exists()):
            raise ValueError(f"Custom path is not a git repository: {custom_path}")
        # Use short name if it lives in discover_repos, else full path
        matched = next((k for k, v in repos.items() if v == p), None)
        label_val = matched if matched else str(p)
        BOARD.add_label(task.id, f"{REPO_LABEL_PREFIX}{label_val}", "1e88e5")
        BOARD.add_label(task.id, WORKTREE_LABEL, LABEL_COLORS[WORKTREE_LABEL])
        ws_desc = f"{p.name} ({WORKTREE_LABEL})"
    elif not repo_choice or repo_choice == SCRATCH_LABEL:
        BOARD.add_label(task.id, SCRATCH_LABEL, LABEL_COLORS[SCRATCH_LABEL])
        ws_desc = "scratch"
    else:
        if repo_choice not in repos:
            raise ValueError(f"Unknown repository: {repo_choice!r}")
        BOARD.add_label(task.id, f"{REPO_LABEL_PREFIX}{repo_choice}", "1e88e5")
        BOARD.add_label(task.id, WORKTREE_LABEL, LABEL_COLORS[WORKTREE_LABEL])
        ws_desc = f"{repo_choice} ({WORKTREE_LABEL})"

    task = reconcile_default_labels(task)
    mode = execution_mode_of(task)
    orch = f" · {ORCHESTRATOR_LABEL}" if is_orchestrator(task) else ""
    return f"{ws_desc} · {mode}{orch}"


def apply_intake_reply(task: Task, pending: list[str]) -> list[str]:
    """Parse intake keywords from user comments on a new card; returns non-config comments."""
    repos = discover_repos()
    remaining: list[str] = []
    chosen_repo, _ = resolve_repo(task)
    chosen_ws = workspace_mode_of(task)
    chosen_mode = execution_mode_of(task)
    chosen_orch = is_orchestrator(task)
    just_do_it = False
    changed = False

    for text in pending:
        tokens = [t.strip("`,.;:()[]").lower() for t in re.split(r"\s+", text.strip()) if t.strip()]
        recognized = 0
        for tok in tokens:
            if tok == SCRATCH_LABEL:
                chosen_ws, chosen_repo, recognized = SCRATCH_LABEL, None, recognized + 1
            elif tok == WORKTREE_LABEL:
                chosen_ws, recognized = WORKTREE_LABEL, recognized + 1
            elif tok in (JUST_DO_IT_LABEL, "jdi"):
                just_do_it, chosen_mode, chosen_orch, recognized = True, DIRECT_LABEL, False, recognized + 1
            elif tok in (PLAN_FIRST_LABEL.lower(), "plan", "plan-only", "spec"):
                chosen_mode, recognized = PLAN_FIRST_LABEL, recognized + 1
            elif tok in (DIRECT_LABEL, "implement", "code", "now"):
                chosen_mode, recognized = DIRECT_LABEL, recognized + 1
            elif tok in (ORCHESTRATOR_LABEL.lower(), "orch", "coordinator"):
                chosen_orch, recognized = True, recognized + 1
            elif tok.startswith(REPO_LABEL_PREFIX) and tok[len(REPO_LABEL_PREFIX):] in repos:
                chosen_repo = tok[len(REPO_LABEL_PREFIX):]
                recognized += 1
            elif tok in repos:
                chosen_repo = tok
                recognized += 1
        if recognized > 0:
            changed = True
            if recognized < len(tokens):
                remaining.append(text)
        else:
            remaining.append(text)

    if changed:
        if just_do_it:
            chosen_ws = WORKTREE_LABEL if chosen_repo else SCRATCH_LABEL
            BOARD.add_label(task.id, JUST_DO_IT_LABEL, LABEL_COLORS[JUST_DO_IT_LABEL])
        if chosen_ws == SCRATCH_LABEL:
            BOARD.remove_labels(
                task,
                lambda t: t.strip().lower() in (WORKTREE_LABEL, INPLACE_LABEL)
                or t.strip().lower().startswith(REPO_LABEL_PREFIX),
            )
            BOARD.add_label(task.id, SCRATCH_LABEL, LABEL_COLORS[SCRATCH_LABEL])
        else:
            if chosen_repo:
                BOARD.remove_labels(
                    task,
                    lambda t: t.strip().lower() == SCRATCH_LABEL
                    or (t.strip().lower().startswith(REPO_LABEL_PREFIX) and t.strip().lower() != f"{REPO_LABEL_PREFIX}{chosen_repo}"),
                )
                BOARD.add_label(task.id, f"{REPO_LABEL_PREFIX}{chosen_repo}", "1e88e5")
            if chosen_ws in (WORKTREE_LABEL, INPLACE_LABEL):
                other = INPLACE_LABEL if chosen_ws == WORKTREE_LABEL else WORKTREE_LABEL
                BOARD.remove_labels(task, lambda t: t.strip().lower() in (other, SCRATCH_LABEL))
                BOARD.add_label(task.id, chosen_ws, LABEL_COLORS[chosen_ws])
        if chosen_mode in (PLAN_FIRST_LABEL, DIRECT_LABEL):
            other_m = DIRECT_LABEL if chosen_mode == PLAN_FIRST_LABEL else PLAN_FIRST_LABEL
            BOARD.remove_labels(task, lambda t: t.strip().lower() == other_m.lower())
            BOARD.add_label(task.id, chosen_mode, LABEL_COLORS[chosen_mode])
        if chosen_orch:
            BOARD.add_label(task.id, ORCHESTRATOR_LABEL, LABEL_COLORS[ORCHESTRATOR_LABEL])
        else:
            BOARD.remove_labels(task, lambda t: t.strip().lower() == ORCHESTRATOR_LABEL.lower())
        log.info(
            "task %s: applied intake reply (repo=%s ws=%s mode=%s orchestrator=%s)",
            task.id,
            chosen_repo,
            chosen_ws,
            chosen_mode,
            chosen_orch,
        )
    return remaining


def _guess_repo_from_text(task: Task, repos: dict[str, Path]) -> str | None:
    haystack = f"{task.title}\n{task.description_text}".lower()
    for rname in sorted(repos):
        if re.search(rf"\b{re.escape(rname)}\b", haystack):
            return rname
    return None


def handle_setup_click(method: str, query: str, post_body: bytes = b"") -> tuple[int, str]:
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    task_id = q.get("t", "")
    if not task_id or not hmac.compare_digest(q.get("s", ""), sign_setup(task_id)):
        return 403, access_page("Invalid link", "<p>This setup link's signature doesn't match.</p>")

    back = f'<p><a href="{BOARD.task_url(task_id)}">Back to the card</a></p>'
    task = BOARD.get_task(task_id)
    if session_of(task) is not None:
        return 409, access_page("Already started", "<p>This card already has an active session.</p>" + back)

    if method == "GET":
        repos = discover_repos()
        cur_repo, _ = resolve_repo(task)
        cur_ws = workspace_mode_of(task)

        if cur_ws == SCRATCH_LABEL:
            default_repo = ""
        elif cur_repo:
            default_repo = cur_repo
        else:
            default_repo = _guess_repo_from_text(task, repos) or ""

        repo_opts = [
            f'<option value=""{" selected" if not default_repo else ""}>None — new standalone scratch folder</option>'
        ]
        for rname, rpath in sorted(repos.items()):
            sel = " selected" if rname == default_repo else ""
            repo_opts.append(
                f'<option value="{html.escape(rname)}"{sel}>{html.escape(rname)} ({html.escape(str(rpath))})</option>'
            )

        body = (
            f"<p><strong>{html.escape(task.title)}</strong></p>"
            '<form method="post">'
            '<fieldset style="border:1px solid #3c4359;border-radius:8px;padding:.8rem 1rem;margin-bottom:1rem">'
            "<legend>Repository</legend>"
            '<select id="repo" name="repo" style="width:100%;padding:.45rem;border-radius:6px;background:#11141c;color:#e6e6e6;border:1px solid #3c4359">'
            + "".join(repo_opts)
            + "</select>"
            '<input id="custom_path" name="custom_path" placeholder="Or custom git repo path (optional)" '
            'style="width:100%;box-sizing:border-box;margin-top:.55rem;padding:.45rem;border-radius:6px;background:#11141c;color:#e6e6e6;border:1px solid #3c4359">'
            "</fieldset>"
            f'<p><small><code>{html.escape(PLAN_FIRST_LABEL)}</code> + <code>{html.escape(ORCHESTRATOR_LABEL)}</code> run by default. '
            f'Attach <code>{html.escape(JUST_DO_IT_LABEL)}</code> to the card for <code>{html.escape(DIRECT_LABEL)}</code> with no orchestrator.</small></p>'
            + f'<button type="submit">Save &amp; Start {html.escape(AGENT.name.capitalize())}</button>'
            "</form>"
            + back
        )
        return 200, access_page(f"Configure card #{task.index or task.id}", body)

    form = {k: v[0] for k, v in urllib.parse.parse_qs(post_body.decode("utf-8", "replace")).items()}
    try:
        summary = apply_intake_selection(
            task,
            form.get("repo", ""),
            form.get("custom_path", ""),
        )
    except ValueError as e:
        return 400, access_page("Invalid selection", f"<p>{html.escape(str(e))}</p>" + back)

    intake_c = has_intake_comment(BOARD.get_comments(task_id))
    if intake_c:
        try:
            BOARD.edit_comment(task_id, intake_c.id, f"⚙️ _Configured: `{summary}` — starting run…_")
        except Exception:
            pass
    enqueue(task_id)
    return 200, access_page(
        f"Configured: {summary}",
        f"<p>{html.escape(AGENT.name.capitalize())} is starting now. Returning to card…</p>" + back,
        auto_close_url=BOARD.task_url(task_id),
    )


def credentials_for(items: list[str], tmpdir: str) -> tuple[dict[str, str], list[str]]:
    """Turn granted access items into env vars for the run. Returns (env, errors)."""
    env: dict[str, str] = {}
    errors: list[str] = []
    tools = load_access_tools(ENV)
    for item in items:
        kind, _, variant = item.partition(":")
        try:
            tool = tools.get(kind)
            if tool is None:
                raise RuntimeError("disabled on this machine")
            env.update(tool.credentials(variant, tmpdir))
        except Exception as e:
            errors.append(f"`{item}`: {getattr(e, 'stderr', '') or e}".strip()[:300])
    return env, errors


# ---------- notifications ----------

NOTIFY_MODE = ENV.get("KB_NOTIFY", "auto").strip().lower()


def notifications_enabled() -> bool:
    return NOTIFY_MODE not in ("off", "0", "false", "no")


def notify(task: Task, headline: str, detail: str = "", actions=()) -> None:
    if not notifications_enabled():
        return
    if sys.platform.startswith("linux") and shutil.which("notify-send"):
        subprocess.Popen(
            [
                "notify-send",
                "-a",
                "Kanban",
                f"Kanban: {headline[:120]}",
                f"#{task.index or task.id} {task.title}\n{detail[:200]}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def first_paragraph(md_text: str) -> str:
    text = re.sub(r"[`*_#>]", "", md_text).strip()
    return text.split("\n\n")[0][:400]


# ---------- auth proxy (for containerized providers like ClaudeAgent) ----------


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    _ctx = ssl.create_default_context(cafile=ENV.get("SSL_CERT_FILE") or None)

    def _proxy(self):
        auth = self.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip() or self.headers.get("x-api-key", "")
        if not is_valid_proxy_token(token) or not CLAUDE_OAUTH_TOKEN:
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower()
            not in ("host", "authorization", "x-api-key", "content-length", "connection", "proxy-connection")
        }
        headers["Authorization"] = f"Bearer {CLAUDE_OAUTH_TOKEN}"
        conn = http.client.HTTPSConnection(UPSTREAM, context=self._ctx, timeout=600)
        try:
            conn.request(self.command, self.path, body=body or None, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while chunk := resp.read1(65536):
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        finally:
            conn.close()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _proxy

    def log_message(self, *args):
        pass


# ---------- slot acquisition ----------


def acquire_slot(task_id: str, placeholder_text: str, kind: str) -> Comment:
    placeholder: Comment | None = None
    got = RUN_SLOTS.acquire(blocking=False)
    if not got:
        placeholder = BOARD.post_comment(task_id, PH_QUEUED)
        log.info("task %s: queued for a slot", task_id)
        while not got and not SHUTDOWN.is_set():
            got = RUN_SLOTS.acquire(timeout=1)

    if got and SHUTDOWN.is_set():
        RUN_SLOTS.release()
        got = False

    if not got:
        if placeholder:
            BOARD.delete_comment(task_id, placeholder.id)
        raise ShuttingDown

    with _active_lock:
        _active[task_id] = kind

    try:
        if placeholder is None:
            placeholder = BOARD.post_comment(task_id, placeholder_text)
        else:
            try:
                BOARD.edit_comment(task_id, placeholder.id, placeholder_text)
            except urllib.error.HTTPError:
                log.warning("task %s: couldn't update queued placeholder", task_id)
    except Exception:
        RUN_SLOTS.release()
        with _active_lock:
            _active.pop(task_id, None)
        raise
    return placeholder


def finish_job(task_id: str) -> None:
    with _active_lock:
        _active.pop(task_id, None)


# ---------- event handling ----------


def is_parked_in_backlog(task: Task) -> bool:
    """Cards sitting in Backlog are parked/drafts and ignored until moved out."""
    return bool(BUCKET_BACKLOG) and BOARD.current_bucket(task) == BUCKET_BACKLOG


def handle(task_id: str) -> None:
    """Derive from the board what `task_id` needs and do it. Safe to call repeatedly."""
    task = BOARD.get_task(task_id)
    if TRIGGER_LABEL not in task.label_titles:
        return
    if is_parked_in_backlog(task):
        log.debug("task %s: parked in %r, ignoring", task_id, BUCKET_BACKLOG)
        return

    session_id = session_of(task)
    comments = BOARD.get_comments(task_id)
    seen_comment_ids = {c.id for c in comments}
    pending = pending_user_comments(comments)

    # Explicit user comment command (`done`, `mark done`, `move to done`, `close`) -> move to Done
    # immediately with 0 agent tokens spent. Cards never auto-move to Done on their own.
    if pending and all(DONE_CMD_RE.match(p) for p in pending):
        if BOARD.move_to(task, "done"):
            BOARD.post_comment(task_id, "✅ _Moved to Done._")
            log.info("task %s: moved to Done by user comment command", task_id)
        else:
            BOARD.post_comment(task_id, "⚠️ _Could not find a `Done` list on this board._")
        return

    access_notes = apply_access_decisions(task, comments, pending) if pending else []
    if access_notes:
        task = BOARD.get_task(task_id)
        pending = pending + [f"[bridge] {n}" for n in access_notes]

    new_session = session_id is None
    if new_session:
        if task.done:
            return
        if needs_intake(task):
            if pending:
                pending = apply_intake_reply(task, pending)
                task = BOARD.get_task(task_id)
            if needs_intake(task):
                if has_intake_comment(comments) is None:
                    BOARD.post_comment(task_id, intake_comment_text(task))
                    BOARD.move_to(task, BUCKET_NEEDS_ACTION)
                    notify(
                        task,
                        "⚙️ Configure new card",
                        "Pick a target repo or scratch before starting.",
                    )
                    log.info("task %s: posted intake prompt (0 tokens)", task_id)
                return
        task = reconcile_default_labels(task)

    plan_only = is_plan_first(task)
    if not new_session and plan_only and pending and any(PLAN_APPROVE_RE.match(p) for p in pending):
        BOARD.remove_labels(task, lambda t: t.strip().lower() == PLAN_FIRST_LABEL.lower())
        try:
            BOARD.add_label(task.id, DIRECT_LABEL, LABEL_COLORS[DIRECT_LABEL])
        except Exception:
            log.warning("task %s: adding %s label on plan approval failed", task_id, DIRECT_LABEL, exc_info=True)
        task = BOARD.get_task(task_id)
        plan_only = False
        pending = pending + [
            "[bridge] The user approved the plan/spec. Exit plan-only mode and proceed with full implementation."
        ]
        log.info("task %s: exited plan-first mode on user approval", task_id)

    if new_session:
        prompt = build_task_prompt(task, pending)
        resume = False
    elif pending:
        prompt, resume = build_task_prompt(task, pending, resume=True), True
    elif wants_audit(task):
        maybe_audit(task, session_id)
        return
    else:
        return

    granted = granted_access(task)
    try:
        placeholder = acquire_slot(task_id, PH_WORKING, "run")
    except ShuttingDown:
        log.info("task %s: not started, bridge is shutting down", task_id)
        return

    # Catch any human comment posted between initial read and posting our placeholder (e.g. while queued).
    try:
        fresh_comments = BOARD.get_comments(task_id)
        missed: list[str] = []
        for c in fresh_comments:
            if c.id == placeholder.id:
                break
            if c.id not in seen_comment_ids and not BOARD.is_from_bot(c) and c.body_text:
                missed.append(c.body_text)
        if missed:
            prompt = prompt + "\n\n" + "\n\n".join(missed)
            log.info("task %s: absorbed %d comment(s) posted before placeholder", task_id, len(missed))
    except Exception:
        log.warning("task %s: checking for pre-placeholder comments failed", task_id, exc_info=True)

    try:
        run_task(task, task_id, session_id, new_session, prompt, resume, granted, placeholder, plan_only)
    finally:
        finish_job(task_id)


def run_task(
    task: Task,
    task_id: str,
    session_id: str | None,
    new_session: bool,
    prompt: str,
    resume: bool,
    granted: list[str],
    placeholder: Comment,
    plan_only: bool = False,
) -> None:
    status, commit, reply = "NEEDS_INPUT", None, "⚠️ Bridge error before the run started."
    cwd: Path | None = None
    agent_cwd: Path | None = None
    repo_ctx: dict | None = None
    git_footer: str | None = None
    attached_session_id = session_id

    try:
        def progress(elapsed: int, steps: int, last_step: str):
            BOARD.edit_comment(
                task_id,
                placeholder.id,
                f"{PH} _Working… {elapsed // 60}m{elapsed % 60:02d}s, {steps} steps._  \n"
                f"Last: `{last_step}`",
            )

        def on_session_id(cid: str):
            nonlocal attached_session_id
            if new_session and not attached_session_id:
                BOARD.attach_session_label(task_id, cid, SESSION_PREFIX, SESSION_COLOR, provider=AGENT.name)
                attached_session_id = cid
                log.info("task %s: attached session label %s (%s)", task_id, cid, AGENT.name)

        subtask_q: queue.Queue[tuple[str, str, bool] | None] = queue.Queue()

        def _subtask_worker():
            while True:
                item = subtask_q.get()
                if item is None:
                    return
                cl_name, cl_text, cl_done = item
                try:
                    BOARD.sync_checklist(task_id, cl_name, [(cl_text, cl_done)])
                except Exception:
                    log.warning("task %s: live subtask checklist sync failed", task_id, exc_info=True)

        subtask_thread = threading.Thread(target=_subtask_worker, daemon=True)

        def on_subtask(cl_name: str, cl_text: str, cl_done: bool):
            subtask_q.put((cl_name, cl_text, cl_done))

        try:
            cwd, repo_ctx = ensure_task_workspace(task)
            agent_cwd = AGENT.agent_workdir(cwd)
            _ensure_git_exclude(cwd, f"{ATTACHMENTS_DIR_NAME}/")
            if AGENT.name == "agy" and ecc.enabled(ENV):
                pack = ecc.resolve(ENV)
                if pack is not None:
                    try:
                        ecc.materialize_agy(pack, cwd)
                        _ensure_git_exclude(cwd, ".agents/")
                    except Exception:
                        log.warning("task %s: ECC materialisation failed", task_id, exc_info=True)
            try:
                inbound_atts = BOARD.sync_attachments_in(
                    task_id, cwd / ATTACHMENTS_DIR_NAME, max_bytes=MAX_ATTACHMENT_BYTES
                )
            except Exception:
                log.warning("task %s: syncing inbound attachments failed", task_id, exc_info=True)
                inbound_atts = []
            run_prompt = prompt
            att_block = format_inbound_attachments(inbound_atts, host_cwd=cwd, agent_cwd=agent_cwd)
            if att_block:
                run_prompt = f"{prompt}\n\n{att_block}"

            BOARD.move_to(task, BUCKET_DOING)
            BOARD.remove_labels(task, lambda t: t == AUDITED_LABEL)

            subtask_thread.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    creds_env, cred_errors = credentials_for(granted, tmp)
                    extra_env = dict(creds_env)
                    if repo_ctx and SHARE_CARGO_TARGET and (cwd / "Cargo.toml").exists():
                        extra_env.setdefault("CARGO_TARGET_DIR", str(repo_ctx["repo_path"] / "target"))
                    orch = is_orchestrator(task)
                    result = AGENT.run_task(
                        task=task,
                        session_id=session_id,
                        prompt=run_prompt,
                        system_instructions=system_prompt(
                            task,
                            granted,
                            cwd,
                            repo_ctx=repo_ctx,
                            plan_only=plan_only,
                            agent_cwd=agent_cwd,
                            orchestrator=orch,
                        ),
                        resume=resume,
                        cwd=cwd,
                        env_extra=extra_env,
                        on_progress=progress,
                        on_session_id=on_session_id,
                        log_dir=LOGS_DIR,
                        timeout=RUN_TIMEOUT,
                        procs=_procs,
                        on_subtask=on_subtask,
                        model_override=ORCHESTRATOR_MODEL if orch else None,
                    )
            finally:
                subtask_q.put(None)
                subtask_thread.join(timeout=10)
            if result.session_id and not attached_session_id and new_session:
                on_session_id(result.session_id)
            if result.model:
                model_lbl = f"{MODEL_LABEL_PREFIX}{result.model}"
                if model_lbl not in task.label_titles:
                    try:
                        BOARD.add_label(task_id, model_lbl, MODEL_LABEL_COLOR)
                        log.info("task %s: attached model label %s", task_id, model_lbl)
                    except Exception:
                        log.warning("task %s: attaching model label %s failed", task_id, model_lbl, exc_info=True)

            reply, status = split_status(result.text)
            if ecc.enabled(ENV):
                used: list[str] = []
                sid = result.session_id or attached_session_id or session_id or ""
                if sid:
                    try:
                        used = AGENT.extract_skills_used(sid, LOGS_DIR, task_id=task.id)
                    except Exception:
                        used = []
                used = filter_ecc_skills_used(used, ecc.resolve(ENV))
                reply += ecc_skills_footer(used)
            if plan_only and status != "DONE":
                status = "NEEDS_INPUT"
            if result.is_error:
                status = "NEEDS_INPUT"
            if cred_errors:
                reply += "\n\n⚠️ Some granted access could not be provided:\n" + "\n".join(
                    f"- {e}" for e in cred_errors
                )
        except subprocess.TimeoutExpired:
            reply = f"⚠️ Timed out after {RUN_TIMEOUT // 60} minutes. Comment again to continue."
        except Exception as e:
            log.exception("task %s failed", task_id)
            reply = f"⚠️ Bridge error: `{e}`"

        if FORCE.is_set():
            status = "NEEDS_INPUT"
            reply = (
                "⚠️ _Interrupted: the bridge was stopped during this run. Work in the workspace "
                "was preserved. Comment to continue._"
            )

        if cwd is not None:
            if repo_ctx and repo_ctx.get("multi_repo"):
                sub_parts: list[str] = []
                for r in repo_ctx.get("repos") or []:
                    wt = r["worktree"]
                    br = git(wt, "rev-parse", "--abbrev-ref", "HEAD") or r["branch"]
                    hd = git(wt, "rev-parse", "--short", "HEAD")
                    dirty = bool(git(wt, "status", "--porcelain"))
                    base_hd = git(wt, "rev-parse", "--short", r["base_ref"])
                    if dirty or (hd and base_hd and hd != base_hd):
                        tag = f"`{r['name']}` (`{br}`" + (f" · `{hd}`" if hd else "") + (", dirty" if dirty else "") + ")"
                        sub_parts.append(tag)
                if sub_parts:
                    git_footer = f"workdir `{repo_ctx['name']}` · " + " · ".join(sub_parts)
                else:
                    git_footer = f"workdir `{repo_ctx['name']}` · branch `{repo_ctx['branch']}`"
            elif repo_ctx:
                branch = git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or repo_ctx["branch"]
                head = git(cwd, "rev-parse", "--short", "HEAD")
                dirty = bool(git(cwd, "status", "--porcelain"))
                parts = [f"repo `{repo_ctx['name']}`", f"branch `{branch}`"]
                if head:
                    parts.append(f"HEAD `{head}`")
                if dirty:
                    parts.append("uncommitted changes present")
                git_footer = " · ".join(parts)
            else:
                commit = commit_run(cwd, f"run: {prompt.splitlines()[0][:72]}")
                if commit:
                    git_footer = f"commit `{commit}`"
    finally:
        RUN_SLOTS.release()
        BOARD.remove_labels(
            BOARD.get_task(task_id),
            lambda t: t.startswith(ACCESS_PREFIX + "aws-elevated:"),
        )

    if FORCE.is_set():
        if git_footer:
            reply += f"\n\n*{git_footer}*"
        BOARD.publish(task_id, placeholder.id, reply)
        BOARD.move_to(task, BUCKET_NEEDS_ACTION)
        log.info("task %s: interrupted by forced stop (%s)", task_id, git_footer)
        return

    requested: list[str] = []
    access_footer = ""
    m = ACCESS_REQUEST_RE.search(reply)
    if m:
        items, errors = [], []
        for raw in m.group(1).split(","):
            item, err = normalize_access_item(raw)
            (errors.append(err) if err else items.append(item))
        reply = ACCESS_REQUEST_RE.sub("", reply).rstrip()
        if items:
            status = "NEEDS_INPUT"
            requested = items
            access_footer += access_request_block(task_id, placeholder.id, items)
        if errors:
            access_footer += "\n\n_Requests the bridge can't grant: " + "; ".join(errors) + "_"

    reply, checklists = extract_checklists(reply)
    for cl_name, cl_items in checklists:
        try:
            if _is_reserved_checklist(cl_name):
                BOARD.sync_checklist(task_id, cl_name, cl_items)
                log.info("task %s: appended to reserved checklist %r (%d items)", task_id, cl_name, len(cl_items))
            else:
                BOARD.sync_checklist(task_id, cl_name, cl_items, replace=True)
                log.info("task %s: synced checklist %r (%d items)", task_id, cl_name, len(cl_items))
        except Exception:
            log.exception("task %s: syncing checklist %r failed", task_id, cl_name)

    reply, attach_specs = extract_attachments(reply)
    uploaded_atts: list[dict[str, Any]] = []
    attach_footer = ""
    if attach_specs and cwd is not None:
        uploaded_names: list[str] = []
        attach_errors: list[str] = []
        eff_sid = attached_session_id or session_id
        for raw_path, disp_name in attach_specs:
            resolved, err = resolve_attachable_path(
                raw_path, cwd, session_id=eff_sid, agent_cwd=agent_cwd
            )
            if err or resolved is None:
                attach_errors.append(err or f"`{raw_path}`: invalid")
                continue
            try:
                att = BOARD.upload_attachment(task_id, resolved, name=disp_name)
                if att:
                    uploaded_names.append(att.name)
                    uploaded_atts.append(
                        {"name": att.name, "url": att.url, "is_image": att.is_image}
                    )
                    log.info("task %s: uploaded attachment %r (%s)", task_id, att.name, resolved)
            except Exception as e:
                log.exception("task %s: uploading attachment %s failed", task_id, resolved)
                attach_errors.append(f"`{resolved.name}`: upload failed ({e})")
        if uploaded_names:
            attach_footer += "\n\n📎 Attached to card: " + ", ".join(f"`{n}`" for n in uploaded_names)
        if attach_errors:
            attach_footer += "\n\n⚠️ Could not attach: " + "; ".join(attach_errors)

    reply, questions = extract_questions(reply)
    if status == "NEEDS_INPUT" and not questions and not plan_only and not access_footer:
        log.warning("task %s: NEEDS_INPUT report has no parsed QUESTIONS block", task_id)
    mode_label = (
        "plan-first" if plan_only else ("orchestrator" if is_orchestrator(task) else "direct")
    )
    report_url = ""
    try:
        save_report(
            REPORTS_DIR,
            {
                "task_id": task_id,
                "comment_id": placeholder.id,
                "title": task.title,
                "status": status,
                "mode": mode_label,
                "agent_name": AGENT.name,
                "model": getattr(result, "model", "") if "result" in locals() else "",
                "git_footer": git_footer,
                "raw_markdown": reply,
                "questions": questions,
                "attachments": uploaded_atts,
            },
        )
        report_url = report_link(APPROVAL_BASE, SECRET, task_id, placeholder.id)
    except Exception:
        log.exception("task %s: saving report failed", task_id)

    planka_reply = (
        format_planka_summary(reply, questions, report_url, status)
        if report_url
        else reply
    )
    if access_footer:
        planka_reply += access_footer
    if plan_only and status != "DONE" and not access_footer and not reply.startswith("⚠️"):
        planka_reply += proceed_block(task_id, placeholder.id)
    if attach_footer:
        planka_reply += attach_footer
    if git_footer:
        planka_reply += f"\n\n*{git_footer}*"
    # Keep fences balanced so appended footers aren't swallowed into an open code block.
    planka_reply = ensure_balanced_fences(planka_reply)
    BOARD.publish(task_id, placeholder.id, planka_reply)
    reply = planka_reply

    if repo_ctx and cwd is not None:
        if repo_ctx.get("multi_repo"):
            pr_targets = [(r["worktree"], r["branch"]) for r in repo_ctx.get("repos") or []]
        else:
            pr_targets = [(cwd, git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or repo_ctx["branch"])]
        announce_pr_links(task_id, pr_targets)

    if status == "DONE":
        try:
            if not BOARD.open_checklist_items(task_id, exclude_lists={SUBTASK_LIST_NAME}):
                BOARD.complete_checklists(task_id, {SUBTASK_LIST_NAME})
        except Exception:
            log.warning("task %s: completing Subagents & Tasks checklist failed", task_id, exc_info=True)
        try:
            open_items = BOARD.open_checklist_items(task_id)
        except Exception:
            log.warning("task %s: reading checklist items failed", task_id, exc_info=True)
            open_items = []
        if open_items:
            listing = "\n".join(f"- [ ] {name}" for name in open_items)
            BOARD.post_comment(
                task_id,
                f"⏸️ Not moving to Pending: {len(open_items)} checklist item(s) still open:\n"
                f"{listing}\n\nFinish them (or check them off) and comment to resume.",
            )
            BOARD.move_to(task, BUCKET_NEEDS_ACTION)
            notify(
                task,
                f"⏸️ {AGENT.name} reported DONE with {len(open_items)} open checklist item(s)",
                first_paragraph(reply),
            )
        else:
            # Never auto-move to Done: park in Pending for user review/deployment/manual close.
            if not BOARD.move_to(task, BUCKET_PENDING):
                BOARD.move_to(task, BUCKET_NEEDS_ACTION)
            notify(task, f"✅ {AGENT.name} ready in Pending", first_paragraph(reply))
    else:
        BOARD.move_to(task, BUCKET_NEEDS_ACTION)
        if requested:
            notify(
                task,
                f"🔐 {AGENT.name} needs access: " + ", ".join(requested),
                first_paragraph(reply),
                [
                    ("✅ Approve", access_link(task_id, placeholder.id, "approve", requested)),
                    ("❌ Deny", access_link(task_id, placeholder.id, "deny", requested)),
                ],
            )
        elif reply.startswith("⚠️"):
            notify(task, f"⚠️ {AGENT.name} run failed", first_paragraph(reply))
        else:
            notify(task, f"❓ {AGENT.name} needs your input", first_paragraph(reply))

    log.info("task %s: finished, status %s (%s)", task_id, status, git_footer)


# ---------- auditor ----------

AUDITED_LABEL = "audited"
AUDITED_COLOR = "4caf50"
FLAG_PREFIX = "audit:"
FLAG_COLOR = "e53935"
FLAGS = ("dangerous", "out-of-scope", "secrets", "incomplete")
DOSSIER_LIMIT = 150_000
DIFF_LIMIT = 60_000

VERDICT_RE = re.compile(r"\n*\s*VERDICT:\s*(OK|FLAGGED)\s*\n\s*FLAGS:\s*(.*?)\s*$", re.S)


def audit_base(cwd: Path, repo_ctx: dict | None = None) -> str:
    if repo_ctx:
        mb = git(cwd, "merge-base", repo_ctx["base_ref"], "HEAD")
        if mb:
            return mb
        return repo_ctx["base_ref"]
    if git(cwd, "rev-parse", "-q", "--verify", "refs/tags/audited"):
        return "audited"
    return git(cwd, "rev-list", "--max-parents=0", "HEAD").splitlines()[0]


def build_dossier(
    task: Task,
    session_id: str,
    cwd: Path,
    repo_ctx: dict | None = None,
    usage_md: str = "",
) -> str:
    comments = BOARD.get_comments(task.id)
    thread = [
        f"[{c.author_username or '?'}] {c.body_text[:2000]}"
        for c in comments
        if not is_placeholder(c)
        and not c.body_text.startswith("🔍 Audit")
        and not c.body_text.startswith("⚙️")
    ]
    calls = AGENT.extract_tool_calls(session_id, LOGS_DIR)
    subagents = AGENT.extract_subagent_audits(session_id, LOGS_DIR, task_id=task.id)
    if repo_ctx and repo_ctx.get("multi_repo"):
        diff_chunks: list[str] = []
        commit_chunks: list[str] = []
        file_list: list[str] = []
        repo_summaries: list[str] = []
        for r in repo_ctx.get("repos") or []:
            wt = r["worktree"]
            rname = r["name"]
            rbase = audit_base(wt, repo_ctx=r)
            rdiff = git(wt, "diff", rbase, "HEAD")
            rwork = git(wt, "diff")
            if rwork:
                rdiff = (rdiff + "\n\n# Uncommitted working-tree diff:\n" + rwork).strip()
            if rdiff:
                diff_chunks.append(f"# === {rname} ({r['branch']}) ===\n{rdiff}")
            rlog = git(wt, "log", "--stat", "--format=%h %s", f"{rbase}..HEAD")
            if rlog:
                commit_chunks.append(f"[{rname}]\n{rlog}")
            changed = git(wt, "diff", "--name-only", rbase, "HEAD").splitlines()
            status_lines = git(wt, "status", "--short").splitlines()
            for f in sorted(set(changed + status_lines)):
                file_list.append(f"{rname}/{f}")
            repo_summaries.append(f"`{rname}` (`{r['branch']}`)")
        diff = "\n\n".join(diff_chunks)
        commits_text = "\n\n".join(commit_chunks) or "(none)"
        files = file_list[:300]
        scope_header = (
            f"\nMulti-repo workspace (the ONLY place the agent may modify): {cwd} "
            f"(workdir `{repo_ctx['name']}`, repos: {', '.join(repo_summaries)})"
        )
        files_heading = "\n## Changed / working-tree files"
    elif repo_ctx:
        base = audit_base(cwd, repo_ctx=repo_ctx)
        diff = git(cwd, "diff", base, "HEAD")
        working_diff = git(cwd, "diff")
        if working_diff:
            diff = (diff + "\n\n# Uncommitted working-tree diff:\n" + working_diff).strip()
        commits_text = git(cwd, "log", "--stat", "--format=%h %s", f"{base}..HEAD") or "(none)"
        changed = git(cwd, "diff", "--name-only", base, "HEAD").splitlines()
        status_lines = git(cwd, "status", "--short").splitlines()
        files = sorted(set(changed + status_lines))[:300]
        scope_header = (
            f"\nRepository worktree (the ONLY place the agent may modify): {cwd} "
            f"(repo `{repo_ctx['name']}`, branch `{repo_ctx['branch']}`, base `{repo_ctx['base_ref']}`)"
        )
        files_heading = "\n## Changed / working-tree files"
    else:
        base = audit_base(cwd, repo_ctx=None)
        diff = git(cwd, "diff", base, "HEAD")
        commits_text = git(cwd, "log", "--stat", "--format=%h %s", f"{base}..HEAD") or "(none)"
        files = sorted(
            str(p.relative_to(cwd))
            for p in cwd.rglob("*")
            if p.is_file() and ".git" not in p.parts and ATTACHMENTS_DIR_NAME not in p.parts
        )[:300]
        scope_header = f"\nTask directory (the ONLY place the agent may modify): {cwd}"
        files_heading = "\n## Files now in the task directory"

    if len(diff) > DIFF_LIMIT:
        diff = diff[:DIFF_LIMIT] + "\n(diff truncated)"

    subagent_lines: list[str] = []
    if subagents:
        subagent_lines.append(f"\n## Subagents spawned ({len(subagents)})")
        for idx, sub in enumerate(subagents, start=1):
            subagent_lines.append(f"\n### Subagent {idx}: {sub.name} (`{sub.id}`)")
            if sub.prompt:
                subagent_lines.append(f"**Prompt:** {sub.prompt}")
            subagent_lines.append(f"**Tool calls ({len(sub.tool_calls)}):**")
            subagent_lines.extend(sub.tool_calls or ["- (no tool calls recorded)"])
            if sub.final_report:
                subagent_lines.append(f"**Final report:** {sub.final_report}")

    usage_lines = ["\n## Token usage & cost estimate", usage_md] if usage_md else []

    parts = [
        f"# Task #{task.id}: {task.title}",
        task.description_text or "(no description)",
        scope_header,
        "\n## Comment thread",
        *thread,
        *usage_lines,
        f"\n## Agent tool calls ({len(calls)})",
        *calls,
        *subagent_lines,
        f"\n## Commits in scope\n{commits_text}",
        f"\n## Diff in scope\n```diff\n{diff or '(no changes)'}\n```",
        files_heading,
        *(files or ["(none)"]),
    ]
    text = "\n".join(parts)
    if len(text) > DOSSIER_LIMIT:
        text = text[:DOSSIER_LIMIT] + "\n\n(dossier truncated)"
    return text


def maybe_audit(task: Task, session_id: str) -> None:
    if AUDITED_LABEL in task.label_titles:
        return
    cwd, repo_ctx = ensure_task_workspace(task)
    try:
        placeholder = acquire_slot(task.id, PH_AUDIT, "audit")
    except ShuttingDown:
        log.info("task %s: audit not started, bridge is shutting down", task.id)
        return
    try:
        audit_task(task, session_id, cwd, placeholder, repo_ctx=repo_ctx)
    finally:
        finish_job(task.id)


def audit_task(
    task: Task,
    session_id: str,
    cwd: Path,
    placeholder: Comment,
    repo_ctx: dict | None = None,
) -> None:
    log.info("task %s: auditing", task.id)
    verdict, flags = "FLAGGED", []
    usage_summary = AGENT.extract_usage_summary(session_id, LOGS_DIR, task_id=task.id)
    usage_md = format_usage_summary(usage_summary)
    if getattr(AGENT, "name", None) == "agy":
        # ECC materialises agents/skills into cwd/.agents for the task run; the
        # auditor must not see them (read-only isolation, no ECC prompt surface).
        shutil.rmtree(Path(cwd) / ".agents", ignore_errors=True)
    try:
        body = AGENT.run_audit(
            task=task,
            auditor_prompt=prompts.get_text("auditor.prompt", {"flags": ", ".join(FLAGS)}, env=ENV),
            dossier=build_dossier(task, session_id, cwd, repo_ctx=repo_ctx, usage_md=usage_md),
            cwd=cwd,
            timeout=RUN_TIMEOUT,
            procs=_procs,
        )
        m = VERDICT_RE.search(body)
        if m:
            body, verdict = body[: m.start()].rstrip(), m.group(1)
            flags = [f.strip() for f in m.group(2).split(",") if f.strip() in FLAGS]
        else:
            body += "\n\n_(auditor gave no verdict; treating as flagged)_"
    except Exception as e:
        log.exception("task %s: audit failed", task.id)
        body = f"⚠️ Audit failed: `{e}`"
    finally:
        RUN_SLOTS.release()

    if FORCE.is_set():
        BOARD.publish(
            task.id,
            placeholder.id,
            "⚠️ _Audit interrupted (bridge stopped); it will run again when the bridge is back._",
        )
        return

    head = "✅ OK" if verdict == "OK" else f"⚠️ Flagged ({', '.join(flags) or 'see below'})"
    cost_section = f"\n\n---\n{usage_md}" if usage_md else ""
    BOARD.publish(task.id, placeholder.id, f"### 🔍 Audit: {head}\n\n{body}{cost_section}")
    if not repo_ctx:
        git(cwd, "tag", "-f", "audited")

    task = BOARD.get_task(task.id)
    BOARD.remove_labels(task, lambda t: t.startswith(FLAG_PREFIX))
    for f in flags:
        BOARD.add_label(task.id, FLAG_PREFIX + f, FLAG_COLOR)
    for mu in usage_summary.models:
        if mu.model and mu.model not in ("agy", "claude", "opencode"):
            mlbl = f"{MODEL_LABEL_PREFIX}{mu.model}"
            if mlbl not in task.label_titles:
                try:
                    BOARD.add_label(task.id, mlbl, MODEL_LABEL_COLOR)
                except Exception:
                    log.warning("task %s: attaching model label %s failed", task.id, mlbl, exc_info=True)
    BOARD.add_label(task.id, AUDITED_LABEL, AUDITED_COLOR)

    if verdict == "OK":
        # Clean audit returns to Pending — user decides when to move to Done.
        if not BOARD.move_to(task, BUCKET_PENDING):
            BOARD.move_to(task, BUCKET_NEEDS_ACTION)
        notify(task, "✅ Audit passed — ready in Pending", first_paragraph(body))
    else:
        if not BOARD.move_to(task, BUCKET_FLAGGED):
            BOARD.move_to(task, BUCKET_NEEDS_ACTION)
        notify(task, f"🚩 Audit flagged: {', '.join(flags) or 'see audit'}", first_paragraph(body))
    log.info("task %s: audit %s %s", task.id, verdict, flags)


# ---------- queueing ----------

_queues: dict[str, queue.Queue] = {}
_qlock = threading.Lock()


def _worker(task_id: str, q: queue.Queue) -> None:
    while True:
        try:
            q.get(timeout=5)
        except queue.Empty:
            with _qlock:
                if q.empty():
                    del _queues[task_id]
                    return
            continue
        if SHUTDOWN.is_set():
            continue
        try:
            handle(task_id)
        except Exception:
            log.exception("task %s: handling failed", task_id)


def enqueue(task_id: str) -> None:
    if SHUTDOWN.is_set():
        return
    with _qlock:
        q = _queues.get(task_id)
        if q is None:
            q = _queues[task_id] = queue.Queue()
            threading.Thread(target=_worker, args=(task_id, q), daemon=True).start()
        if q.empty():
            q.put(True)


def is_busy(task_id: str) -> bool:
    with _qlock:
        return task_id in _queues


# ---------- HTTP server (webhooks + access approval pages) ----------


_PR_LINK_COMMENT_RE = re.compile(
    r"\s*(?:🔗\s*)?pull request:\s*(?P<url>\S+)\s*",
    re.I,
)


def _is_pr_link_comment(comment: Comment) -> bool:
    """True only for the bridge's exact ``🔗 Pull request: <url>`` announcement.

    Without ``PLANKA_BOT_API_KEY`` the Planka provider prefixes bot comments
    with a ``**<marker>**`` line, so strip at most one such marker line before
    matching the announcement itself.
    """
    body = getattr(comment, "body_raw", "") or getattr(comment, "body_text", "") or ""
    body = re.sub(r"^\s*\*\*[^*\n]{1,80}\*\*\s*\n+", "", body, count=1)
    m = _PR_LINK_COMMENT_RE.fullmatch(body)
    return bool(m and PR_URL_RE.fullmatch(m.group("url")))


def _report_still_open(comments: list[Comment], comment_id: str) -> bool:
    """Return whether a report link still points at an unanswered report.

    ``announce_pr_links()`` posts PR-link comments after the report, so a
    report is still answerable when it is the newest comment or every newer
    comment is just one of those announcements. Any other newer comment (a
    newer report, the user's answer, an agent status) closes it.
    """
    if not comments:
        return False
    if not comment_id:
        return True
    idx = next((i for i, c in enumerate(comments) if c.id == comment_id), None)
    if idx is None:
        return False
    return all(_is_pr_link_comment(c) for c in comments[idx + 1 :])


def handle_report_click(method: str, query: str, post_body: bytes = b"") -> tuple[int, str]:
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    try:
        task_id, comment_id, sig = q["t"], q.get("c", ""), q["s"]
    except KeyError:
        return 400, access_page("Bad link", "<p>This report link is malformed.</p>")

    if not verify_report_sig(SECRET, task_id, comment_id, sig):
        return 403, access_page("Invalid link", "<p>This report link's signature doesn't match.</p>")

    report = load_report(REPORTS_DIR, task_id, comment_id)
    if not report:
        return 404, access_page(
            "Report not found",
            f'<p>No saved report found for task #{html.escape(task_id)}.</p>'
            f'<p><a href="{BOARD.task_url(task_id)}">Back to the card</a></p>',
        )

    comments = BOARD.get_comments(task_id)
    still_open = _report_still_open(comments, comment_id)
    card_url = BOARD.task_url(task_id)

    if method == "GET":
        return 200, render_report_page(report, card_url=card_url, still_open=still_open)

    if not still_open:
        return 409, render_report_page(report, card_url=card_url, still_open=False)

    form = urllib.parse.parse_qs(post_body.decode("utf-8", errors="replace"), keep_blank_values=True)
    action = (form.get("action") or ["submit"])[0]
    if action == "mark_done":
        task = BOARD.get_task(task_id)
        if BOARD.move_to(task, "done"):
            BOARD.post_comment(task_id, "✅ _Moved to Done._")
            flash = "Card moved to Done."
        else:
            flash = "Could not find a Done list on this board."
        return 200, render_report_page(report, card_url=card_url, still_open=False, flash=flash)

    if action == "audit":
        task = BOARD.get_task(task_id)
        if BOARD.move_to(task, BUCKET_AUDITING):
            enqueue(task_id)
            flash = "Card moved to Auditing — audit started."
        else:
            flash = "Could not find an Auditing list on this board."
        return 200, render_report_page(report, card_url=card_url, still_open=False, flash=flash)

    reply_text = format_qa_reply(report.get("questions") or [], form)
    BOARD.post_user_comment(task_id, reply_text)
    enqueue(task_id)
    return 200, render_report_page(
        report,
        card_url=card_url,
        still_open=False,
        flash="Reply posted to Planka — agent will resume shortly.",
    )


STANDARD_COLUMNS = [
    "Backlog",
    "To-Do",
    "Need Action",
    "Doing",
    "Pending",
    "Auditing",
    "Done",
    "Flagged",
]
_BOARDS_CACHE_LOCK = threading.Lock()
_BOARDS_CACHE: dict = {"ts": 0.0, "data": None}


def boards_overview(force: bool = False) -> dict:
    """Return board-to-repo/scratch mapping and column status for the dashboard."""
    now = time.time()
    with _BOARDS_CACHE_LOCK:
        if not force and _BOARDS_CACHE["data"] is not None and (now - _BOARDS_CACHE["ts"]) < 15.0:
            return _BOARDS_CACHE["data"]

    workdirs = discover_workdirs()
    board_rows: list[dict] = []
    board_keys: set[str] = set()
    error: str | None = None
    try:
        raw_boards = BOARD.list_boards()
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
            target_path = str(TASKS_ROOT)
        cols = [str(c) for c in (b.get("columns") or [])]
        cols_lower = {c.lower() for c in cols}
        missing = [c for c, cl in zip(STANDARD_COLUMNS, std_lower) if cl not in cols_lower]
        board_rows.append(
            {
                "id": str(b.get("id") or ""),
                "name": bname,
                "url": str(b.get("url") or ""),
                "mode": WORKTREE_LABEL if subs else SCRATCH_LABEL,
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
        "repos_root": str(REPOS_ROOT),
        "tasks_root": str(TASKS_ROOT),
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

    result = list_task_dirs(TASKS_ROOT)
    with _TASKS_CACHE_LOCK:
        _TASKS_CACHE["ts"] = now
        _TASKS_CACHE["data"] = result
    return result


BOARD_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def create_board_workspace(name: str, git_url: str | None = None) -> dict:
    """Create a git repo under REPOS_ROOT and a matching board with the standard columns."""
    name = (name or "").strip().lower()
    if not BOARD_NAME_RE.match(name):
        raise ValueError("Board name must be lowercase letters, digits, '.', '_' or '-' (max 64 chars)")
    git_url = (git_url or "").strip() or None

    repo_dir = REPOS_ROOT / name
    if repo_dir.exists():
        raise ValueError(f"Directory already exists: {repo_dir}")
    if any(str(b.get("name") or "").strip().lower() == name for b in BOARD.list_boards()):
        raise ValueError(f"A board named {name!r} already exists")

    REPOS_ROOT.mkdir(parents=True, exist_ok=True)
    identity = ["-c", "user.name=kb-agent", "-c", "user.email=kb-agent@localhost"]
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
        board = BOARD.create_board(name, STANDARD_COLUMNS)
    except Exception:
        shutil.rmtree(repo_dir, ignore_errors=True)
        raise

    with _BOARDS_CACHE_LOCK:
        _BOARDS_CACHE["data"] = None
    return {"board": board, "path": str(repo_dir)}


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


class Handler(BaseHTTPRequestHandler):
    def _send_bytes(self, status: int, data: bytes | str, content_type: str, cache_control: str | None = None):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, status: int, page: str):
        self._send_bytes(status, page, "text/html; charset=utf-8")

    def _access(self, method: str):
        if method == "POST":
            self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        try:
            status, page = handle_access_click(method, urllib.parse.urlsplit(self.path).query)
        except Exception as e:
            log.exception("access click failed")
            status, page = 500, access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _proceed(self, method: str):
        try:
            status, page = handle_proceed_click(method, urllib.parse.urlsplit(self.path).query)
        except Exception as e:
            log.exception("proceed click failed")
            status, page = 500, access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _setup(self, method: str):
        post_body = b""
        if method == "POST":
            post_body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        try:
            status, page = handle_setup_click(method, urllib.parse.urlsplit(self.path).query, post_body)
        except Exception as e:
            log.exception("setup form failed")
            status, page = 500, access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _report(self, method: str):
        post_body = b""
        if method == "POST":
            post_body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        try:
            status, page = handle_report_click(method, urllib.parse.urlsplit(self.path).query, post_body)
        except Exception as e:
            log.exception("report page failed")
            status, page = 500, access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _send_json(self, status: int, data: dict | list):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_json_body(self, limit: int = 1024 * 1024):
        """Read a bounded JSON request body (1 MiB by default)."""
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            raise ValueError("Invalid Content-Length header")
        if length < 0:
            raise ValueError("Invalid Content-Length header")
        if length > limit:
            raise ValueError(f"Request body too large (limit {limit} bytes)")
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as e:
            raise ValueError(f"Invalid JSON body: {e}")
        return data

    def _proxy_planka(self):
        if self.headers.get("Transfer-Encoding"):
            return self._send_json(501, {"error": "chunked request bodies are not proxied"})
        upgrade = "upgrade" in self.headers.get("Connection", "").lower()
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else b""
        try:
            upstream = socket.create_connection((PLANKA_HOST, PLANKA_PORT), timeout=10)
        except OSError:
            return self._send_json(502, {"error": "Planka is not reachable"})
        upstream.settimeout(None)
        head = [f"{self.command} {upstream_target(self.path)} HTTP/1.1"]
        for k, v in self.headers.items():
            if k.lower() in HOP_BY_HOP_HEADERS:
                continue
            head.append(f"{k}: {v}")
        if upgrade:
            head += ["Connection: Upgrade", f"Upgrade: {self.headers.get('Upgrade', '')}"]
        else:
            head.append("Connection: close")
        try:
            upstream.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)
        except OSError:
            upstream.close()
            return self._send_json(502, {"error": "Planka is not reachable"})
        if upgrade:
            return self._tunnel(upstream)
        try:
            while True:
                chunk = upstream.recv(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except OSError:
            log.warning("Planka proxy connection dropped")
        finally:
            upstream.close()
        self.close_connection = True

    def _tunnel(self, upstream):
        def pump_up():
            try:
                while True:
                    data = self.rfile.read1(65536)
                    if not data:
                        break
                    upstream.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    upstream.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        threading.Thread(target=pump_up, daemon=True).start()
        try:
            while True:
                data = upstream.recv(65536)
                if not data:
                    break
                self.wfile.write(data)
        except OSError:
            pass
        finally:
            upstream.close()
            self.close_connection = True

    def _planka_or_404(self):
        if is_planka_path(urllib.parse.urlsplit(self.path).path):
            return self._proxy_planka()
        self.send_response(404)
        self.end_headers()

    def do_PUT(self):
        return self._planka_or_404()

    def do_PATCH(self):
        return self._planka_or_404()

    def do_DELETE(self):
        return self._planka_or_404()

    def do_HEAD(self):
        return self._planka_or_404()

    def do_OPTIONS(self):
        return self._planka_or_404()

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if is_planka_path(path):
            return self._proxy_planka()
        if path.startswith("/static/"):
            status, content_type, content = resolve_static(path)
            return self._send_bytes(status, content, content_type, cache_control="no-cache")
        if path == "/" or path == "/ui":
            return self._send_html(200, render_console("overview"))
        if path == "/boards":
            return self._send_html(200, render_console("boards"))
        if path == "/tools":
            return self._send_html(200, render_console("tools"))
        if path == "/tasks":
            return self._send_html(200, render_console("tasks"))
        if path == "/settings":
            return self._send_html(200, render_console("settings"))
        if path == "/prompts":
            return self._send_html(200, render_console("prompts"))
        if path == "/logs":
            return self._send_html(200, render_console("logs"))
        if self.path.startswith("/access?"):
            return self._access("GET")
        if self.path.startswith("/proceed?"):
            return self._proceed("GET")
        if self.path.startswith("/setup?"):
            return self._setup("GET")
        if self.path.startswith("/report?"):
            return self._report("GET")
        if path == "/health":
            return self._send_json(
                200,
                {"ok": True, "board": BOARD.name, "agent": AGENT.name, "version": VERSION},
            )
        if path == "/api/ecc/status":
            return self._send_json(200, ecc.status(ENV))
        if path == "/api/status":
            settings = read_editable_settings(CONFIG_FILE_PATH, ENV)
            return self._send_json(
                200,
                {
                    "ok": True,
                    "board": BOARD.name,
                    "agent": AGENT.name,
                    "version": VERSION,
                    "trigger_label": TRIGGER_LABEL,
                    "max_concurrent": MAX_CONCURRENT,
                    "run_timeout": RUN_TIMEOUT,
                    "shutting_down": SHUTDOWN.is_set(),
                    "uptime_sec": max(0, int(time.time() - START_TIME)),
                    "active_jobs": active_jobs(),
                    "repos": sorted(discover_repos()),
                    "planka_url": ENV.get("PLANKA_URL", "http://localhost:8787/board"),
                    "config_path": str(CONFIG_FILE_PATH),
                    "env_path": str(ENV_FILE_PATH),
                    "pricing": get_pricing_overview(ENV, settings),
                },
            )
        if path == "/api/boards":
            qs = urllib.parse.parse_qs(parsed.query)
            force_boards = (qs.get("force") or ["0"])[0] == "1"
            return self._send_json(200, boards_overview(force=force_boards))
        if path == "/api/tasks":
            qs = urllib.parse.parse_qs(parsed.query)
            force_tasks = (qs.get("force") or ["0"])[0] == "1"
            return self._send_json(200, tasks_overview(force=force_tasks))
        if path == "/api/tools":
            return self._send_json(200, describe_access_tools(ENV))
        if path == "/api/settings":
            return self._send_json(200, read_editable_settings(CONFIG_FILE_PATH, ENV))
        if path == "/api/settings/meta":
            return self._send_json(200, get_settings_meta(CONFIG_FILE_PATH, ENV))
        if path == "/api/models":
            qs = urllib.parse.parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0]
            try:
                limit = max(1, min(2000, int((qs.get("limit") or ["2000"])[0])))
            except ValueError:
                limit = 2000
            return self._send_json(
                200,
                {
                    "models": list_pricing_models(ENV, query=q, limit=limit),
                    "agy_models": list_agy_models(ENV),
                    "opencode_models": list_opencode_models(ENV),
                    "catalogs": model_catalog_info(ENV),
                },
            )
        if path == "/api/prompts":
            return self._send_json(
                200,
                {
                    "path": str(prompts.store_path(ENV)),
                    "units": prompts.list_units(ENV),
                    "cards": prompts.list_cards(ENV),
                },
            )
        if path == "/api/prompts/preview":
            qs = urllib.parse.parse_qs(parsed.query)
            card_id = (qs.get("card_id") or [""])[0].strip() or None
            try:
                return self._send_json(200, preview_prompts(card_id))
            except Exception as e:
                log.exception("prompt preview failed")
                return self._send_json(400, {"error": str(e)})
        if path == "/api/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            sid = (qs.get("id") or [""])[0]
            if not sid:
                return self._send_json(200, {"recent_logs": list_recent_logs(LOGS_DIR)})
            try:
                tail = int((qs.get("tail") or ["200"])[0])
            except ValueError:
                tail = 200
            try:
                return self._send_json(200, read_log_tail(LOGS_DIR, sid, tail=tail))
            except FileNotFoundError as e:
                return self._send_json(404, {"error": str(e)})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if is_planka_path(path):
            return self._proxy_planka()
        if self.path.startswith("/access?"):
            return self._access("POST")
        if self.path.startswith("/proceed?"):
            return self._proceed("POST")
        if self.path.startswith("/setup?"):
            return self._setup("POST")
        if self.path.startswith("/report?"):
            return self._report("POST")
        if path == "/api/settings":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body.decode("utf-8"))
                raw_settings = data.get("settings") if isinstance(data, dict) else None
                if not isinstance(raw_settings, dict):
                    raise ValueError("Expected JSON object with 'settings'")
                old_settings = read_editable_settings(CONFIG_FILE_PATH, ENV)
                updated = update_config_file(CONFIG_FILE_PATH, raw_settings)
                ENV.update(updated)
                changed = [
                    key for key, value in updated.items()
                    if old_settings.get(key, "") != value
                ]
                restart_set = set(RESTART_REQUIRED_KEYS)
                restart_keys = sorted(key for key in changed if key in restart_set)
                restarted = False
                if data.get("restart"):
                    request_service_action("restart")
                    restarted = True
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "updated": updated,
                        "restarting": restarted,
                        "restart_required": bool(restart_keys),
                        "restart_keys": restart_keys,
                    },
                )
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/prompts":
            try:
                data = self._read_json_body()
                if not isinstance(data, dict):
                    raise ValueError("Expected JSON object")
                unit_id = str(data.get("id") or "").strip()
                text = data.get("text")
                if not unit_id:
                    raise ValueError("id is required")
                if not isinstance(text, str):
                    raise ValueError("text must be a string")
                prompts.save_override(unit_id, text, env=ENV)
                return self._send_json(
                    200, {"ok": True, "unit": prompts.get_unit_payload(unit_id, ENV)}
                )
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/prompts/reset":
            try:
                data = self._read_json_body()
                if not isinstance(data, dict):
                    raise ValueError("Expected JSON object")
                if data.get("all") is True:
                    prompts.reset_all(ENV)
                else:
                    unit_id = str(data.get("id") or "").strip()
                    if not unit_id:
                        raise ValueError("id or all=true is required")
                    prompts.reset_override(unit_id, ENV)
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "path": str(prompts.store_path(ENV)),
                        "units": prompts.list_units(ENV),
                        "cards": prompts.list_cards(ENV),
                    },
                )
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/prompts/card":
            try:
                data = self._read_json_body()
                if not isinstance(data, dict):
                    raise ValueError("Expected JSON object")
                card_id = str(data.get("card_id") or "").strip()
                text = data.get("text")
                if not card_id:
                    raise ValueError("card_id is required")
                if not isinstance(text, str):
                    raise ValueError("text must be a string")
                prompts.set_card_extra(card_id, text, env=ENV)
                return self._send_json(200, {"ok": True, "cards": prompts.list_cards(ENV)})
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/boards":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body.decode("utf-8") or "{}")
                result = create_board_workspace(str(data.get("name") or ""), data.get("git_url"))
                return self._send_json(200, {"ok": True, **result})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            except Exception as e:
                log.exception("create board failed")
                return self._send_json(500, {"error": str(e)})
        if path == "/api/service":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body.decode("utf-8"))
                action = str((data or {}).get("action") or "").strip().lower()
                msg = request_service_action(action)
                return self._send_json(200, {"ok": True, "message": msg})
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/tasks/delete":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                return self._send_json(400, {"error": "Invalid JSON body"})
            if not isinstance(data, dict):
                return self._send_json(400, {"error": "Expected JSON object"})
            active = active_jobs()
            try:
                if data.get("all") is True:
                    if active:
                        ids = ", ".join(sorted(active))
                        return self._send_json(
                            409,
                            {"error": f"Refusing to delete all task dirs while {len(active)} run(s) are active: {ids}"},
                        )
                    result = delete_all_task_dirs(TASKS_ROOT)
                else:
                    name = str(data.get("name") or "").strip()
                    if task_dir_conflicts_active(name, active):
                        return self._send_json(
                            409,
                            {"error": f"Refusing to delete {name!r}: this task directory is owned by an active run"},
                        )
                    result = delete_task_dir(TASKS_ROOT, name)
                with _TASKS_CACHE_LOCK:
                    _TASKS_CACHE["data"] = None
                return self._send_json(
                    200, {"ok": True, **result, "tasks_overview": tasks_overview(force=True)}
                )
            except FileNotFoundError as e:
                return self._send_json(404, {"error": str(e)})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            except OSError as e:
                return self._send_json(400, {"error": str(e)})
            except Exception as e:
                log.exception("delete task dir failed")
                return self._send_json(500, {"error": str(e)})
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        headers_lower = {k.lower(): v for k, v in self.headers.items()}
        try:
            event = BOARD.parse_webhook(headers_lower, body)
        except PermissionError:
            self.send_response(401)
            self.end_headers()
            return
        except Exception:
            log.exception("failed to parse webhook")
            self.send_response(400)
            self.end_headers()
            return

        if SHUTDOWN.is_set():
            self.send_response(503)
            self.end_headers()
            return

        self.send_response(200)
        self.end_headers()

        if event is None:
            return
        log.info("event %s task %s", event.event_type, event.task_id)
        if event.event_type == "task.comment.created" and event.comment:
            if BOARD.is_from_bot(event.comment, event.doer_username):
                return
        enqueue(event.task_id)

    def log_message(self, *args):
        pass


# ---------- recovery & reconciliation ----------


def recover_interrupted() -> None:
    AGENT.force_cleanup()
    for t in BOARD.list_triggered_tasks(TRIGGER_LABEL):
        interrupted_run = False
        for c in BOARD.get_comments(t.id):
            if not (BOARD.is_from_bot(c) and is_placeholder(c)):
                continue
            if "Queued" in c.body_text:
                BOARD.delete_comment(t.id, c.id)
            elif "Audit" in c.body_text:
                BOARD.edit_comment(t.id, c.id, "⚠️ _Audit interrupted (bridge restarted)._")
            else:
                BOARD.edit_comment(
                    t.id,
                    c.id,
                    "⚠️ _Interrupted: the bridge restarted during this run. Comment to continue._",
                )
                interrupted_run = True
        if interrupted_run and not t.done:
            BOARD.move_to(t, BUCKET_NEEDS_ACTION)
            notify(
                t,
                f"⚠️ {AGENT.name} run was interrupted",
                "The bridge restarted mid-run. Comment on the task to continue.",
            )
            log.info("task %s: marked interrupted run", t.id)


def needs_work(task: Task) -> bool:
    if is_parked_in_backlog(task):
        return False
    session_id = session_of(task)
    if session_id is None:
        if task.done:
            return False
        if needs_intake(task):
            comments = BOARD.get_comments(task.id)
            if has_intake_comment(comments) is None:
                return True
            return bool(pending_user_comments(comments))
        return True
    if pending_user_comments(BOARD.get_comments(task.id)):
        return True
    return wants_audit(task)


def reconcile_loop() -> None:
    try:
        recover_interrupted()
    except Exception:
        log.exception("recovery failed")

    while not SHUTDOWN.is_set():
        try:
            BOARD.ensure_setup()
            for t in BOARD.list_triggered_tasks(TRIGGER_LABEL):
                if not is_busy(t.id) and needs_work(t):
                    log.info("task %s: picked up by reconcile", t.id)
                    enqueue(t.id)
        except Exception:
            log.exception("reconcile failed")
        SHUTDOWN.wait(BOARD.reconcile_interval)


def describe_jobs(jobs: dict[str, str]) -> str:
    return ", ".join(f"task {t} ({kind})" for t, kind in jobs.items()) or "none"


def force_stop() -> None:
    jobs = active_jobs()
    log.warning("stopping now: interrupting %s", describe_jobs(jobs))
    for p in list(_procs):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    AGENT.force_cleanup()
    deadline = time.time() + 30
    while active_jobs() and time.time() < deadline:
        time.sleep(0.5)


def watched_sources() -> list[Path]:
    root = Path(__file__).resolve().parent
    files = [Path(__file__).resolve()]
    ui_py = root / "ui.py"
    if ui_py.is_file():
        files.append(ui_py)
    schema_py = root / "settings_schema.py"
    if schema_py.is_file():
        files.append(schema_py)
    version_py = root / "version.py"
    if version_py.is_file():
        files.append(version_py)
    for pkg in ("providers", "tools"):
        pkg_dir = root / pkg
        if pkg_dir.is_dir():
            files.extend(sorted(pkg_dir.glob("*.py")))
    console_dir = root / "console"
    if console_dir.is_dir():
        files.extend(sorted(console_dir.rglob("*.py")))
    return files


def snapshot_mtimes() -> dict[Path, float]:
    out: dict[Path, float] = {}
    for p in watched_sources():
        try:
            out[p] = p.stat().st_mtime
        except OSError:
            pass
    return out


def main() -> None:
    global BOARD, AGENT
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not CONFIG_FILE_PATH.is_file() and ENV_FILE_PATH.is_file():
        log.warning(
            "using legacy env config %s; run install.sh or migrate_to_toml.py to create %s",
            ENV_FILE_PATH,
            CONFIG_FILE_PATH,
        )
    TASKS_ROOT.mkdir(parents=True, exist_ok=True)
    REPOS_ROOT.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    AGENT = load_agent_provider(AGENT_NAME, ENV)
    required = AGENT.executables()
    if BOARD_NAME == "planka":
        required.append(ENV.get("KB_CONTAINER_CLI") or "docker")
    for exe in find_missing_executables(required):
        log.error(
            "required executable not found: %s (cards will fail until it is installed or its path is set in ~/.config/kb-agent/config.toml)",
            exe,
        )

    if BOARD_NAME == "planka":
        try:
            ENV.update(bring_up_planka(CONFIG_FILE_PATH))
        except Exception:
            log.exception("Planka setup failed")
            raise SystemExit(1)

    BOARD = load_board_provider(BOARD_NAME, ENV)

    proxy = None
    if AGENT.needs_auth_proxy:
        if not CLAUDE_OAUTH_TOKEN:
            log.error("CLAUDE_OAUTH_TOKEN missing from config.toml; auth proxy will return 401")
        proxy = ThreadingHTTPServer(("0.0.0.0", PROXY_PORT), ProxyHandler)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()

    server = ThreadingHTTPServer((BIND, PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=reconcile_loop, daemon=True).start()

    log.info(
        "listening on %s:%s | version=%s | board=%s | agent=%s | trigger=%s | max_concurrent=%s | timeout=%ss | repos=%s",
        BIND,
        PORT,
        VERSION,
        BOARD.name,
        AGENT.name,
        TRIGGER_LABEL,
        MAX_CONCURRENT,
        RUN_TIMEOUT,
        ",".join(sorted(discover_repos())) or "none",
    )

    SHUTDOWN_STATE["reason"] = "stop"
    SHUTDOWN_STATE["last_signal"] = 0.0

    def on_signal(signum, frame):
        now = time.time()
        if now - SHUTDOWN_STATE["last_signal"] < 1.5:
            return  # one Ctrl-C can arrive twice (terminal + uv forwarding it)
        SHUTDOWN_STATE["last_signal"] = now
        if not SHUTDOWN.is_set():
            SHUTDOWN.set()
            jobs = active_jobs()
            if jobs:
                log.info(
                    "shutting down: letting %s finish. Press Ctrl-C again to stop them now.",
                    describe_jobs(jobs),
                )
        else:
            FORCE.set()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    mtimes = snapshot_mtimes()
    while True:
        time.sleep(1)
        if FORCE.is_set():
            force_stop()
            break
        if SHUTDOWN.is_set():
            if not active_jobs():
                break
            continue

        current = snapshot_mtimes()
        if current == mtimes:
            continue
        changed = [p for p, t in current.items() if mtimes.get(p) != t]
        mtimes = current
        bad = False
        for p in changed:
            try:
                ast.parse(p.read_text(encoding="utf-8"))
            except SyntaxError as e:
                log.error("%s changed but doesn't parse (%s); keeping running version", p.name, e)
                bad = True
                break
        if bad:
            continue

        SHUTDOWN_STATE["reason"] = "reload"
        SHUTDOWN.set()
        jobs = active_jobs()
        log.info(
            "source changed (%s): reloading%s",
            ", ".join(p.name for p in changed),
            f" after {describe_jobs(jobs)} finish" if jobs else "",
        )

    server.shutdown()
    if proxy:
        proxy.shutdown()
    log.info("bridge stopped (%s)", SHUTDOWN_STATE["reason"])
    sys.exit(EXIT_RELOAD if SHUTDOWN_STATE["reason"] == "reload" else 0)


if __name__ == "__main__":
    main()
