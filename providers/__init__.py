"""Pluggable provider interfaces for Belphegor.

Adding a new board (e.g. Trello, Linear, GitHub Projects):
  1. Create `providers/<name>.py` implementing `BoardProvider`.
  2. Register it in `load_board_provider()` below.
  3. Set `[runtime] board_provider = "<name>"` in `~/.config/belphegor/config.toml`.

The built-in SQLite board (`providers/sqlite.py`) is the default backend.

Adding a new agent runtime (e.g. Claude Code, Codex):
  1. Create `providers/<name>.py` implementing `AgentProvider`.
  2. Register it in `load_agent_provider()` below.
  3. Set `[runtime] agent_provider = "<name>"` in `~/.config/belphegor/config.toml`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import shutil
import threading
from typing import Any, Callable

# Pricing/cost logic lives in `providers.pricing`; re-exported here for backwards
# compatibility so existing `from providers import estimate_model_cost_usd` etc. keep working.
from providers.pricing import (
    OPENROUTER_MODELS_URL,
    PRICING_CACHE_TTL,
    _count_pricing_models,
    _load_openrouter_pricing,
    _load_pricing_table,
    _lookup_model_rates,
    _parse_openrouter_models,
    _pricing_cache_path,
    _pricing_cache_ttl,
    estimate_model_cost_usd,
    format_usage_summary,
)

log = logging.getLogger("bridge.providers")

# Thread-safe registry of ephemeral per-run auth-proxy tokens (used by containerized providers
# like ClaudeAgent so the real OAuth token never enters a container).
_proxy_tokens: dict[str, str] = {}
_proxy_tokens_lock = threading.Lock()


def register_proxy_token(token: str, task_id: str) -> None:
    with _proxy_tokens_lock:
        _proxy_tokens[token] = task_id


def unregister_proxy_token(token: str) -> None:
    with _proxy_tokens_lock:
        _proxy_tokens.pop(token, None)


def is_valid_proxy_token(token: str) -> bool:
    if not token:
        return False
    with _proxy_tokens_lock:
        return token in _proxy_tokens


def cwd_env(env: dict[str, str], cwd: Path) -> dict[str, str]:
    """Return a copy of `env` with `PWD` pinned to `cwd` and `OLDPWD` dropped.

    `subprocess.Popen(cwd=...)` changes the child process's real working directory but
    does not rewrite the inherited `PWD`, so runtimes that honor `process.env.PWD`
    (e.g. OpenCode) would resolve the bridge's systemd `WorkingDirectory` instead of the
    isolated task worktree — causing agents and their subagents to edit/commit in the
    live clone rather than the worktree. Pin `PWD` so `/proc/<pid>/cwd` and `$PWD` agree.
    """
    out = dict(env)
    out["PWD"] = str(cwd)
    out.pop("OLDPWD", None)
    return out


@dataclass
class Label:
    id: str
    title: str
    color: str = ""


@dataclass
class Comment:
    id: str
    body_text: str
    body_raw: str = ""
    author_username: str = ""
    created_at: str = ""


@dataclass
class Task:
    id: str
    title: str
    description_text: str = ""
    project_id: str = ""
    project_name: str = ""
    done: bool = False
    index: str = ""
    labels: list[Label] = field(default_factory=list)

    @property
    def label_titles(self) -> list[str]:
        return [l.title for l in self.labels]


@dataclass
class Attachment:
    id: str
    name: str
    kind: str = "file"  # "file" | "link"
    url: str = ""
    mime_type: str = ""
    size_bytes: int = 0
    is_image: bool = False
    local_path: Path | None = None


@dataclass
class WebhookEvent:
    event_type: str  # "task.created" | "task.updated" | "task.comment.created"
    task_id: str
    comment: Comment | None = None
    doer_username: str | None = None


@dataclass
class AgentResult:
    text: str
    session_id: str | None = None
    is_error: bool = False
    model: str | None = None


@dataclass
class SubagentAudit:
    id: str
    name: str
    prompt: str = ""
    tool_calls: list[str] = field(default_factory=list)
    final_report: str = ""


@dataclass
class ModelUsage:
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reported_cost_usd: float | None = None


@dataclass
class UsageSummary:
    models: list[ModelUsage] = field(default_factory=list)
    subagent_models: list[ModelUsage] = field(default_factory=list)
    reported_cost_usd: float | None = None
    estimated_cost_usd: float | None = None
    cost_note: str = ""

    @property
    def primary_cost_usd(self) -> float | None:
        return self.reported_cost_usd if self.reported_cost_usd is not None else self.estimated_cost_usd


_MODEL_FALLBACK_ERROR_RE = re.compile(
    r"(?:"
    r"\b429\b|\b402\b|\b502\b|\b503\b"
    r"|rate[-_ ]?limit|too many requests"
    r"|quota|resource[-_ ]?exhausted|insufficient[-_ ]?quota|exceeded your current quota"
    r"|insufficient credits?|out of credits?|credit balance|billing|payment required"
    r"|overloaded|capacity|service unavailable|temporarily unavailable"
    r"|provider returned error|no endpoints found|no allowed providers"
    r"|invalid model(?: selection)?|model not found|model_not_found|not a valid model|unsupported model"
    r")",
    re.IGNORECASE,
)


def parse_model_list(value: str | None) -> list[str]:
    """Parse a comma-separated model list into a deduplicated, ordered list."""
    if not value:
        return []
    out: list[str] = []
    for part in str(value).split(","):
        m = part.strip()
        if m and m not in out:
            out.append(m)
    return out


def resolve_model_candidates(
    model_override: str | None,
    default_models: list[str],
    *,
    include_none: bool = False,
) -> list[str | None]:
    """Build an ordered, deduplicated list of model candidates to try."""
    candidates: list[str | None] = []
    for m in parse_model_list(model_override) + list(default_models):
        if m and m not in candidates:
            candidates.append(m)
    if not candidates or include_none:
        if None not in candidates:
            candidates.append(None)
    return candidates


def is_model_fallback_error(text: str | None) -> bool:
    """Return True when an agent error looks like quota/rate-limit/provider/model failure."""
    if not text:
        return False
    return bool(_MODEL_FALLBACK_ERROR_RE.search(text))


_STEP_VERBS = {
    "bash": "Run", "shell": "Run", "run_command": "Run", "command_status": "Check",
    "read": "Read", "read_file": "Read", "view_file": "Read",
    "write": "Write", "write_file": "Write", "edit": "Edit", "multiedit": "Edit",
    "grep": "Search", "glob": "Find", "ls": "List", "list": "List",
    "webfetch": "Fetch", "websearch": "Web search",
    "task": "Subagent", "agent": "Subagent", "invoke_subagent": "Subagent",
    "todowrite": "Plan",
}


def describe_step(tool: str, detail: str | None = None, limit: int = 80) -> str:
    """Render a tool call as a short, human-readable `Verb: detail` label shared by all agents."""
    name = str(tool or "").strip()
    verb = _STEP_VERBS.get(name.lower()) or name or "Step"
    text = " ".join(str(detail or "").split())[:limit]
    return f"{verb}: {text}" if text else verb


class BoardProvider(ABC):
    """Abstract interface for a kanban board backend (Planka, Trello, Linear, etc.)."""

    name: str = "base"
    webhook_path: str = "/webhook"
    reconcile_interval: int = 60

    @abstractmethod
    def ensure_setup(self) -> None:
        """Idempotent startup/reconcile setup (sharing boards, registering webhooks, etc.)."""

    def list_boards(self) -> list[dict[str, Any]]:
        """Return metadata dicts for all boards (`id`, `name`, `url`, `columns`, `card_count`)."""
        return []

    def create_board(self, name: str, columns: list[str]) -> dict[str, Any]:
        """Create a board with the given ordered active lists and return its metadata."""
        raise NotImplementedError(f"{self.name} does not support creating boards")

    @abstractmethod
    def get_task(self, task_id: str) -> Task:
        """Fetch a single task/card by ID."""

    @abstractmethod
    def list_triggered_tasks(self, trigger_label: str) -> list[Task]:
        """Return all active/done cards across boards carrying `trigger_label`."""

    @abstractmethod
    def get_comments(self, task_id: str) -> list[Comment]:
        """Return comments on a card in chronological (oldest -> newest) order."""

    @abstractmethod
    def post_comment(self, task_id: str, md_text: str) -> Comment:
        """Post a comment as the agent/bot."""

    @abstractmethod
    def edit_comment(self, task_id: str, comment_id: str, md_text: str) -> None:
        """Edit an existing agent/bot comment."""

    @abstractmethod
    def delete_comment(self, task_id: str, comment_id: str) -> None:
        """Delete a comment (best-effort)."""

    def delete_card(self, task_id: str) -> bool:
        """Delete a card and its board-side children; return False when absent.

        Backends that cannot delete cards keep this default, which raises
        ``NotImplementedError`` so the service and the bundled CLI can report a
        clear unsupported-provider error instead of pretending the card is gone.
        """
        raise NotImplementedError(f"{self.name} does not support deleting cards")

    def label(self, label_id: str) -> dict[str, Any]:
        """Return one board-level label as ``{"id", "title", "color"}``."""
        raise NotImplementedError(f"{self.name} does not support editing labels")

    def edit_label(
        self, label_id: str, title: str | None = None, color: str | None = None
    ) -> dict[str, Any]:
        """Rename and/or recolor a board-level label; return the fresh row."""
        raise NotImplementedError(f"{self.name} does not support editing labels")

    def delete_label(self, label_id: str) -> None:
        """Delete a board-level label and detach it from every card."""
        raise NotImplementedError(f"{self.name} does not support editing labels")

    @abstractmethod
    def publish(self, task_id: str, placeholder_id: str, md_text: str) -> None:
        """Replace a placeholder comment with final text, falling back safely if edit fails."""

    @abstractmethod
    def post_user_comment(self, task_id: str, text: str) -> None:
        """Post a comment as the human user (used by web Approve/Deny confirmation clicks)."""

    @abstractmethod
    def add_label(self, task_id: str, title: str, color: str) -> None:
        """Attach a label to a card, creating the label first if needed."""

    @abstractmethod
    def attach_session_label(
        self, task_id: str, session_id: str, prefix: str, color: str, provider: str = "opencode"
    ) -> None:
        """Persist the session/conversation ID on the card."""

    @abstractmethod
    def remove_labels(self, task: Task, predicate: Callable[[str], bool]) -> None:
        """Remove all labels on `task` whose title matches `predicate`."""

    @abstractmethod
    def move_to(self, task: Task, bucket_name: str) -> bool:
        """Move `task` to the named column (`'done'` uses the board's done list). Returns success."""

    @abstractmethod
    def current_bucket(self, task: Task) -> str | None:
        """Return lower-cased column name the card is currently in, or None."""

    @abstractmethod
    def task_url(self, task_id: str) -> str:
        """Return browser URL for opening this card."""

    @abstractmethod
    def is_from_bot(self, comment: Comment, doer_username: str | None = None) -> bool:
        """Return True if `comment` was authored by the bridge/agent rather than the human user."""

    def parse_webhook(self, headers: dict[str, str], body: bytes) -> WebhookEvent | None:
        """Verify and parse an incoming webhook payload.

        Raise PermissionError on invalid signature. Return None if irrelevant or unsupported
        (e.g. for polling-only providers).
        """
        return None

    def sync_checklist(
        self,
        task_id: str,
        list_name: str,
        items: list[tuple[str, bool]],
        *,
        replace: bool = False,
    ) -> None:
        """Create or update a named checklist (`[(text, is_completed), ...]`) on a card.

        With `replace=True` the passed `items` are authoritative (existing items not present
        are removed; empty `items` clears the list); the default is append/update-only.
        """
        return None

    def complete_checklists(
        self, task_id: str, list_names: set[str] | None = None
    ) -> int:
        """Mark incomplete items completed in matching checklists (or all checklists if None)."""
        return 0

    def open_checklist_items(
        self, task_id: str, exclude_lists: set[str] | None = None
    ) -> list[str]:
        """Names of checklist items on `task_id` that are still incomplete, skipping `exclude_lists`."""
        return []

    def sync_attachments_in(
        self, task_id: str, dest_dir: Path, max_bytes: int = 100 * 1024 * 1024
    ) -> list[Attachment]:
        """Download file attachments on `task_id` into `dest_dir` and return attachment metadata."""
        return []

    def upload_attachment(
        self,
        task_id: str,
        file_path: Path,
        name: str | None = None,
        *,
        as_user: bool = False,
    ) -> Attachment | None:
        """Upload a local file as a native attachment on `task_id`.

        With `as_user=True` the upload is attributed to the human user (their API
        key) instead of the bot user, which is what the native board's comment
        composer wants. Backends without a separate user/bot identity may ignore it.
        """
        return None

    def attachment_bytes(
        self, attachment_id: str, max_bytes: int | None = None
    ) -> tuple[bytes, str, str] | None:
        """Return `(data, content_type, filename)` for an attachment, or `None`.

        Providers that cannot serve attachment bytes leave this default in place;
        callers should treat the `None` return as "not supported".
        """
        return None

    def attachment_is_image(self, attachment_id: str) -> bool | None:
        """Return whether an attachment is an inline-safe image, or None when unsupported."""
        return None


class AgentProvider(ABC):
    """Abstract interface for an AI coding agent runtime (Claude Code, OpenCode, etc.)."""

    name: str = "base"
    needs_auth_proxy: bool = False

    def executables(self) -> list[str]:
        """Command names or absolute paths this provider runs and needs at startup."""
        return []

    @abstractmethod
    def run_task(
        self,
        task: Task,
        session_id: str | None,
        prompt: str,
        system_instructions: str,
        resume: bool,
        cwd: Path,
        env_extra: dict[str, str],
        on_progress: Callable[[int, int, str], None] | None,
        on_session_id: Callable[[str], None] | None,
        log_dir: Path,
        timeout: int,
        procs: set,
        on_subtask: Callable[[str, str, bool], None] | None = None,
        model_override: str | None = None,
        phase: str | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> AgentResult:
        """Run one agent turn on `task` inside `cwd`.

        `phase` (plan/implement/review) selects the prompt-preloaded skill;
        providers keep that skill out of any advertised skill paths. `cancelled`
        is polled between model-fallback attempts so a user stop never spawns
        another agent process for the same turn.
        """

    @abstractmethod
    def run_audit(
        self,
        task: Task,
        auditor_prompt: str,
        dossier: str,
        cwd: Path,
        timeout: int,
        procs: set,
    ) -> str:
        """Run a read-only audit pass over `dossier` in `cwd` and return its markdown output."""

    def agent_workdir(self, cwd: Path) -> Path:
        """Return the directory path where the agent sees `cwd` (e.g. `/work` in Docker)."""
        return cwd

    @abstractmethod
    def extract_tool_calls(self, session_id: str, log_dir: Path) -> list[str]:
        """Return human-readable tool-call lines from the host-side audit log for `session_id`."""

    def extract_skills_used(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> list[str]:
        """Return core-skill ids loaded during the session (best effort, never raises)."""
        return []

    def extract_subagent_audits(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> list[SubagentAudit]:
        """Return per-subagent prompts, tool calls, and final reports for the auditor dossier."""
        return []

    def extract_usage_summary(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> UsageSummary:
        """Return token counts and reported/estimated USD cost across parent + subagents."""
        return UsageSummary()

    def force_cleanup(self) -> None:
        """Optional cleanup of leftover agent processes/containers on startup or forced stop."""
        return None


def _builtin_board_class():
    """Return the built-in SQLite board class without hardcoding one spelling."""
    from providers import sqlite as sqlite_provider

    for attr in ("SQLiteBoard", "SqliteBoard", "BuiltinBoard"):
        candidate = getattr(sqlite_provider, attr, None)
        if candidate is not None:
            return candidate
    raise ImportError("providers.sqlite does not expose a SQLite board class")


def load_board_provider(name: str, env: dict[str, str]) -> BoardProvider:
    key = (name or "builtin").strip().lower()
    if key == "builtin":
        return _builtin_board_class().from_env(env)
    raise ValueError(f"Unknown board provider {name!r}. Supported: builtin")


def find_missing_executables(names: list[str]) -> list[str]:
    missing = []
    for name in names:
        if os.sep in name:
            found = os.path.isfile(name) and os.access(name, os.X_OK)
        else:
            found = shutil.which(name) is not None
        if not found:
            missing.append(name)
    return missing


def load_agent_provider(name: str, env: dict[str, str]) -> AgentProvider:
    key = (name or "opencode").strip().lower()
    if key == "claude":
        from providers.claude import ClaudeAgent

        return ClaudeAgent.from_env(env)
    if key == "opencode":
        from providers.opencode import OpenCodeAgent

        return OpenCodeAgent.from_env(env)
    raise ValueError(f"Unknown agent provider {name!r}. Supported: claude, opencode")
