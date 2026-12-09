"""Configuration snapshot and mutable process state (extracted from bridge.py).

This module owns the single source of truth for:

- the loaded config snapshot (``ENV`` and the derived read-only constants), and
- mutable process-wide runtime state (``BOARD``/``AGENT`` providers, run slots,
  shutdown flags, and the active-job registry).

Other modules should import ``from belphegor import runtime`` and reference
``runtime.<name>`` so patches and mutations are visible everywhere, even when a
name is aliased back into ``bridge`` for backwards compatibility.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from config import config_path, legacy_env_path, load_config_env
from providers import AgentProvider, BoardProvider
from providers.common import ProcRegistry

from belphegor.task_model import PH

# TOML is authoritative; ambient env fills gaps; the legacy env file is a fallback.
ENV = load_config_env()
CONFIG_FILE_PATH = config_path(ENV)
ENV_FILE_PATH = legacy_env_path(ENV)
# Child processes keep today's systemd behaviour (secrets included).
os.environ.update(ENV)
START_TIME = time.time()

BOARD_NAME = ENV.get("BELPHEGOR_BOARD_PROVIDER", "builtin")
AGENT_NAME = ENV.get("BELPHEGOR_AGENT_PROVIDER", "agy")
SECRET = ENV["WEBHOOK_SECRET"]
PORT = int(ENV.get("BELPHEGOR_PORT", "8787"))
BIND = ENV.get("BELPHEGOR_BIND", "127.0.0.1")

TASKS_ROOT = Path(ENV.get("BELPHEGOR_TASKS_ROOT", "~/workspace/kanban-tasks")).expanduser()
STATE_ROOT = Path(ENV.get("BELPHEGOR_STATE_ROOT", "~/.local/share/belphegor")).expanduser()
LOGS_DIR = STATE_ROOT / "logs"
REPORTS_DIR = STATE_ROOT / "reports"
# Per-task verification receipts (green checks bound to a working-tree hash).
VERIFICATION_DIR = STATE_ROOT / "verification"

RUN_TIMEOUT = int(ENV.get("BELPHEGOR_RUN_TIMEOUT", "3600"))
MAX_CONCURRENT = int(ENV.get("BELPHEGOR_MAX_CONCURRENT", "2"))

TRIGGER_LABEL = ENV.get("BELPHEGOR_TRIGGER_LABEL", "agy")
# Execution mode and orchestration are implicit for every card (no label is
# attached). ``just-do-it`` remains seeded as an optional legacy label.
JUST_DO_IT_LABEL = ENV.get("BELPHEGOR_JUST_DO_IT_LABEL", "just-do-it")
DEFAULT_AGY_ORCHESTRATOR_MODEL = "gemini-pro-orchestrator-neon"


def _default_orchestrator_model(agent_name: str, env: dict[str, str]) -> str | None:
    configured = (env.get("BELPHEGOR_ORCHESTRATOR_MODEL") or "").strip()
    if configured:
        return configured
    if (agent_name or "").strip().lower() == "agy":
        return DEFAULT_AGY_ORCHESTRATOR_MODEL
    return None


ORCHESTRATOR_MODEL = _default_orchestrator_model(AGENT_NAME, ENV)
WORKTREE_LABEL = "worktree"
INPLACE_LABEL = "in-place"
SCRATCH_LABEL = "scratch"
REPO_LABEL_PREFIX = "repo:"
SESSION_COLOR = "9e9e9e"
MODEL_LABEL_PREFIX = "model:"
MODEL_LABEL_COLOR = "00acc1"
INTAKE_HEAD = "⚙️ Configure this run"
REQUIRE_INTAKE = ENV.get("BELPHEGOR_REQUIRE_INTAKE", "1") == "1"

# Dynamic repo discovery: scans BELPHEGOR_REPOS_ROOT/*/.git (isolated from ~/workspace)
# plus optional BELPHEGOR_REPOS overrides.
REPOS_ROOT = Path(ENV.get("BELPHEGOR_REPOS_ROOT", "~/workspace/belphegor/repos")).expanduser()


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


EXPLICIT_REPOS: dict[str, Path] = _parse_repos(ENV.get("BELPHEGOR_REPOS", ""))
SHARE_CARGO_TARGET = ENV.get("BELPHEGOR_SHARE_CARGO_TARGET", "1") == "1"

# Placeholder comments start with ⏳ so a restarted bridge can find interrupted ones.
PH_QUEUED = f"{PH} _Queued: waiting for a free slot ({MAX_CONCURRENT} runs at a time)…_"
PH_QUEUED_AUDIT = f"{PH} _Queued for audit: waiting for a free slot ({MAX_CONCURRENT} runs at a time)…_"
PH_WORKING = f"{PH} _Working on it…_"
PH_AUDIT = f"{PH} **🔍 Audit**: _reviewing…_"

# Board column names (lower-cased)
BUCKET_BACKLOG = ENV.get("BELPHEGOR_BACKLOG_BUCKET", "backlog").strip().lower()
BUCKET_QUEUE = ENV.get("BELPHEGOR_QUEUE_BUCKET", "queue").strip().lower()
BUCKET_PLANNING = ENV.get("BELPHEGOR_PLANNING_BUCKET", "planning").strip().lower()
BUCKET_DOING = "doing"
BUCKET_NEEDS_ACTION = "need action"
# Main replaced the standalone Pending column with the review-in-Need-Action
# flow. Keep the historical name as an alias so routing/callers never hardcode
# a literal column name.
BUCKET_PENDING = BUCKET_NEEDS_ACTION

# Optional auth proxy (used only by containerized providers that set needs_auth_proxy=True)
PROXY_PORT = int(ENV.get("BELPHEGOR_PROXY_PORT", "8788"))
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
        return "Restarting Belphegor after active runs finish..."
    if action == "stop":
        SHUTDOWN_STATE["reason"] = "stop"
        SHUTDOWN.set()
        return "Stopping Belphegor after active runs finish..."
    raise ValueError(f"Unsupported service action: {action!r}")


_active: dict[str, str] = {}  # task id -> "run" / "plan" / "audit"
_active_lock = threading.Lock()
# Live agent processes, tagged with their card so one card's turn can be killed
# without touching the others. Iterable/len-able for lifecycle.force_stop().
_procs = ProcRegistry()

# Per-card steering/cancel state. `_cancel` holds the reason a card's current
# turn should stop ("steer" or "stop"); `_steer_inbox` queues follow-up comments
# until the runner drains them. One lock guards both.
_state_lock = threading.RLock()
_cancel: dict[str, str] = {}
_steer_inbox: dict[str, list[dict[str, str]]] = {}

# Bound at startup by belphegor.main.main(); kept as None so helper code that
# inspects the provider (e.g. system_prompt before a run) behaves like the old
# unbound module globals did.
BOARD: BoardProvider | None = None
AGENT: AgentProvider | None = None


class ShuttingDown(Exception):
    pass


def active_jobs() -> dict[str, str]:
    with _active_lock:
        return dict(_active)


def _card_key(card_id) -> str | None:
    """Normalize a card id for the steering/cancel maps."""
    if card_id is None:
        return None
    text = str(card_id).strip()
    return text or None


def register_proc(card_id, proc, container: str | None = None) -> None:
    """Track a live process as belonging to ``card_id``."""
    _procs.add(proc, card_id=_card_key(card_id), container=container)


def unregister_proc(card_id, proc) -> None:
    """Stop tracking ``proc``; safe for unknown/foreign processes."""
    _procs.discard(proc)


def kill_card_procs(card_id) -> int:
    """Kill every live process of ``card_id``; return how many were signalled."""
    key = _card_key(card_id)
    if key is None:
        return 0
    return _procs.kill_card(key)


def has_procs(card_id) -> bool:
    """True when ``card_id`` has a live agent process registered right now."""
    key = _card_key(card_id)
    if key is None:
        return False
    return _procs.has_card(key)


def queue_steer(card_id, comment_id, text) -> None:
    """Queue a steering comment for the card's running turn.

    ``comment_id`` is empty when the board did not report the created comment's
    id; the runner then dedupes the pending copy by text instead.
    """
    key = _card_key(card_id)
    if key is None:
        return
    with _state_lock:
        _steer_inbox.setdefault(key, []).append(
            {"comment_id": "" if comment_id is None else str(comment_id), "text": str(text)}
        )


def peek_steer(card_id) -> list[dict]:
    """Return a copy of the card's queued steering comments without draining."""
    key = _card_key(card_id)
    if key is None:
        return []
    with _state_lock:
        return [dict(item) for item in _steer_inbox.get(key, [])]


def take_steer(card_id, items: list[dict] | None = None) -> list[dict]:
    """Atomically drain the card's queued steering comments.

    With ``items`` only those entries are removed — the ones a turn actually put
    in its prompt. Anything queued after that read (a second interrupt landing
    while the turn is still starting) stays in the inbox for the next turn, so
    no steering text is ever dropped.
    """
    key = _card_key(card_id)
    if key is None:
        return []
    with _state_lock:
        queued = _steer_inbox.get(key) or []
        if items is None:
            _steer_inbox.pop(key, None)
            return queued

        def identity(entry: dict) -> tuple[str, str]:
            return (str(entry.get("comment_id") or ""), str(entry.get("text") or ""))

        wanted = {identity(item) for item in items if isinstance(item, dict)}
        removed = [entry for entry in queued if identity(entry) in wanted]
        kept = [entry for entry in queued if identity(entry) not in wanted]
        if kept:
            _steer_inbox[key] = kept
        else:
            _steer_inbox.pop(key, None)
        return removed


def cancel_card(card_id, reason: str = "steer") -> None:
    """Mark the card's current turn for cancellation."""
    key = _card_key(card_id)
    if key is None:
        return
    normalized = "stop" if str(reason).strip().lower() == "stop" else "steer"
    with _state_lock:
        _cancel[key] = normalized


def cancel_reason(card_id) -> str | None:
    """Return the pending cancellation reason for the card, if any."""
    key = _card_key(card_id)
    if key is None:
        return None
    with _state_lock:
        return _cancel.get(key)


def is_cancelled(card_id) -> bool:
    """True when the card's current turn has a pending cancellation."""
    return cancel_reason(card_id) is not None


def clear_cancel(card_id) -> None:
    """Forget any pending cancellation for the card; safe for unknown ids."""
    key = _card_key(card_id)
    if key is None:
        return
    with _state_lock:
        _cancel.pop(key, None)


MAX_ATTACHMENT_BYTES = int(ENV.get("BELPHEGOR_MAX_ATTACHMENT_MB", "100")) * 1024 * 1024
