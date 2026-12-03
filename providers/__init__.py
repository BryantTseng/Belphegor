"""Pluggable provider interfaces for kb-agent.

Adding a new board (e.g. Trello, Linear, GitHub Projects):
  1. Create `providers/<name>.py` implementing `BoardProvider`.
  2. Register it in `load_board_provider()` below.
  3. Set `[runtime] board_provider = "<name>"` in `~/.config/kb-agent/config.toml`.

Adding a new agent runtime (e.g. Claude Code, Codex):
  1. Create `providers/<name>.py` implementing `AgentProvider`.
  2. Register it in `load_agent_provider()` below.
  3. Set `[runtime] agent_provider = "<name>"` in `~/.config/kb-agent/config.toml`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import shutil
import ssl
import threading
import time
from typing import Callable
import urllib.request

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


OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
PRICING_CACHE_TTL = 6 * 3600  # 6 hours
_DATE_SUFFIX_RE = re.compile(r"-20\d{6}$")
_EFFORT_SUFFIX_RE = re.compile(r"-(?:minimal|low|medium|high|max)$")
_pricing_lock = threading.Lock()
_pricing_mem_cache: tuple[float, dict[str, tuple[float, float, float, float]]] | None = None


def _pricing_cache_ttl(env: dict[str, str] | None = None) -> int:
    """Return the pricing cache TTL, falling back safely on empty/invalid/negative values."""
    src = env if env is not None else os.environ
    raw = str(src.get("KB_PRICING_CACHE_TTL", "") or "").strip()
    try:
        ttl = int(raw)
    except (TypeError, ValueError):
        return PRICING_CACHE_TTL
    return ttl if ttl >= 0 else PRICING_CACHE_TTL


def _pricing_cache_path(env: dict[str, str] | None = None) -> Path:
    src = env if env is not None else os.environ
    state_root = Path(src.get("KB_STATE_ROOT", "~/.local/share/kb-agent")).expanduser()
    return state_root / "openrouter-pricing-cache.json"


def _parse_openrouter_models(payload: dict) -> dict[str, tuple[float, float, float, float]]:
    """Extract per-token USD rates `(in, out, cache_read, cache_write)` from OpenRouter's /models JSON."""
    rates: dict[str, tuple[float, float, float, float]] = {}
    for m in payload.get("data") or []:
        mid = str(m.get("id") or "").strip().lower()
        if not mid or ":" in mid:  # skip :batch, :free, :nitro, etc.
            continue
        p = m.get("pricing") or {}
        try:
            r_in = float(p.get("prompt") or 0.0)
            r_out = float(p.get("completion") or 0.0)
            r_cr = float(p.get("input_cache_read") or 0.0)
            r_cw = float(p.get("input_cache_write") or 0.0)
        except (TypeError, ValueError):
            continue
        if r_in < 0 or r_out < 0:
            continue
        tuple_val = (r_in, r_out, r_cr, r_cw)
        rates[mid] = tuple_val
        if "/" in mid:
            slug = mid.split("/", 1)[1]
            rates.setdefault(slug, tuple_val)
    return rates


def _count_pricing_models(table: dict[str, tuple[float, float, float, float]]) -> int:
    """Count unique canonical model ids, excluding bare-slug aliases of canonical ids."""
    canonical = {k for k in table if "/" in k}
    aliases = {k.split("/", 1)[1] for k in canonical}
    return len(canonical) + sum(1 for k in table if "/" not in k and k not in aliases)


def _load_openrouter_pricing(
    env: dict[str, str] | None = None,
    *,
    now: float | None = None,
    fetcher: Callable[[str], dict] | None = None,
) -> dict[str, tuple[float, float, float, float]]:
    """Load OpenRouter per-token USD pricing with a 6-hour disk + in-memory cache."""
    global _pricing_mem_cache
    src = env if env is not None else os.environ
    ttl = _pricing_cache_ttl(src)
    raw_url = (src.get("KB_PRICING_URL") or OPENROUTER_MODELS_URL).strip()
    url = "" if raw_url.lower() in ("off", "none", "disabled") else raw_url
    ts_now = time.time() if now is None else now
    cache_file = _pricing_cache_path(src)

    with _pricing_lock:
        if fetcher is None and _pricing_mem_cache is not None and (ts_now - _pricing_mem_cache[0]) < ttl:
            return _pricing_mem_cache[1]

        stale: dict[str, tuple[float, float, float, float]] | None = None
        if cache_file.is_file():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                fetched_at = float(cached.get("fetched_at") or 0.0)
                raw_models = cached.get("models") or {}
                parsed = {
                    k: (float(v[0]), float(v[1]), float(v[2]), float(v[3]))
                    for k, v in raw_models.items()
                    if isinstance(v, list) and len(v) == 4
                }
                if parsed:
                    stale = parsed
                    if (ts_now - fetched_at) < ttl:
                        if fetcher is None:
                            _pricing_mem_cache = (fetched_at, parsed)
                        return parsed
            except Exception:
                log.warning("could not read pricing cache %s", cache_file, exc_info=True)

        if not url:
            return stale or {}

        try:
            if fetcher is not None:
                payload = fetcher(url)
            else:
                ctx = ssl.create_default_context(cafile=src.get("SSL_CERT_FILE") or None)
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "kb-agent/1.0", "Accept": "application/json"},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                    payload = json.loads(resp.read())
            fresh = _parse_openrouter_models(payload)
            if fresh:
                try:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cache_file.with_suffix(".json.tmp")
                    tmp.write_text(
                        json.dumps({"fetched_at": ts_now, "models": {k: list(v) for k, v in fresh.items()}}),
                        encoding="utf-8",
                    )
                    tmp.replace(cache_file)
                except Exception:
                    log.warning("could not write pricing cache %s", cache_file, exc_info=True)
                if fetcher is None:
                    _pricing_mem_cache = (ts_now, fresh)
                return fresh
        except Exception as e:
            log.warning("fetching OpenRouter pricing failed (%s); using cached data if available", e)

        return stale or {}


def _load_pricing_table(
    env: dict[str, str] | None = None,
    *,
    now: float | None = None,
    fetcher: Callable[[str], dict] | None = None,
) -> dict[str, tuple[float, float, float, float]]:
    """Return per-token USD rates from OpenRouter (6h cache) merged with `KB_MODEL_PRICING` overrides."""
    table = dict(_load_openrouter_pricing(env, now=now, fetcher=fetcher))
    raw = (env if env is not None else os.environ).get("KB_MODEL_PRICING", "").strip()
    if raw:
        try:
            overrides = json.loads(raw)
            if isinstance(overrides, dict):
                for k, v in overrides.items():
                    if isinstance(v, (list, tuple)) and len(v) >= 2:
                        # KB_MODEL_PRICING values are USD per 1M tokens for human ergonomics.
                        inp = float(v[0]) / 1_000_000.0
                        out = float(v[1]) / 1_000_000.0
                        cr = (float(v[2]) / 1_000_000.0) if len(v) >= 3 else inp * 0.1
                        cw = (float(v[3]) / 1_000_000.0) if len(v) >= 4 else 0.0
                        table[str(k).strip().lower()] = (inp, out, cr, cw)
        except Exception:
            pass
    return table


def _lookup_model_rates(
    model_name: str, table: dict[str, tuple[float, float, float, float]]
) -> tuple[float, float, float, float] | None:
    if not model_name or not table:
        return None
    m = model_name.strip().lower()
    norm_index: dict[str, tuple[float, float, float, float]] = {}
    for k, v in table.items():
        norm_index[k] = v
        norm_index.setdefault(k.replace(".", "-"), v)

    candidates = [m]
    if "/" in m:
        candidates.append(m.split("/", 1)[1])
    for base in list(candidates):
        stripped_date = _DATE_SUFFIX_RE.sub("", base)
        stripped_effort = _EFFORT_SUFFIX_RE.sub("", stripped_date)
        for c in (stripped_date, stripped_effort):
            if c and c not in candidates:
                candidates.append(c)

    for c in candidates:
        for variant in (c, c.replace(".", "-")):
            if variant in norm_index:
                return norm_index[variant]

    # Longest boundary-aligned prefix match (e.g. `gemini-4-hydrogen-medium` -> `gemini-4-hydrogen`)
    for c in candidates:
        cn = c.replace(".", "-")
        for key in sorted(norm_index, key=len, reverse=True):
            if cn.startswith(key + "-"):
                return norm_index[key]
    return None


def estimate_model_cost_usd(
    usage: ModelUsage,
    env: dict[str, str] | None = None,
    *,
    now: float | None = None,
    fetcher: Callable[[str], dict] | None = None,
) -> float | None:
    """Return reported USD cost if present, else estimate from OpenRouter (6h cache) / overrides."""
    if usage.reported_cost_usd is not None:
        return usage.reported_cost_usd
    if not (usage.input_tokens or usage.output_tokens or usage.cache_read_tokens or usage.cache_write_tokens):
        return 0.0
    table = _load_pricing_table(env, now=now, fetcher=fetcher)
    rates = _lookup_model_rates(usage.model, table)
    if rates is None:
        return None
    r_in, r_out, r_cr, r_cw = rates
    return (
        usage.input_tokens * r_in
        + usage.output_tokens * r_out
        + usage.cache_read_tokens * r_cr
        + usage.cache_write_tokens * r_cw
    )


def format_usage_summary(summary: UsageSummary, env: dict[str, str] | None = None) -> str:
    """Render a compact markdown cost & token summary for audit dossiers and comments."""
    all_rows = [(False, u) for u in summary.models] + [(True, u) for u in summary.subagent_models]
    if not all_rows and summary.primary_cost_usd is None:
        return ""

    cost = summary.primary_cost_usd
    if cost is not None:
        prefix = "" if summary.reported_cost_usd is not None else "~"
        cost_str = f"**{prefix}${cost:.4f}**" if cost < 0.10 else f"**{prefix}${cost:.2f}**"
    else:
        cost_str = "**unknown**"
    note = f" _{summary.cost_note}_" if summary.cost_note else ""

    tot_in = sum(u.input_tokens for _, u in all_rows)
    tot_cr = sum(u.cache_read_tokens for _, u in all_rows)
    tot_cw = sum(u.cache_write_tokens for _, u in all_rows)
    tot_out = sum(u.output_tokens for _, u in all_rows)

    tok_parts = [f"{tot_in:,} in"]
    if tot_cr:
        tok_parts.append(f"{tot_cr:,} cache-read")
    if tot_cw:
        tok_parts.append(f"{tot_cw:,} cache-write")
    tok_parts.append(f"{tot_out:,} out")

    lines = [f"💰 **Estimated Cost:** {cost_str} ({', '.join(tok_parts)}){note}"]
    for is_sub, u in all_rows:
        tag = f"subagent `{u.model}`" if is_sub else f"`{u.model}`"
        mc = estimate_model_cost_usd(u, env=env)
        mc_str = f" (~${mc:.4f})" if mc is not None else ""
        u_parts = [f"{u.input_tokens:,} in"]
        if u.cache_read_tokens:
            u_parts.append(f"{u.cache_read_tokens:,} cache-read")
        if u.cache_write_tokens:
            u_parts.append(f"{u.cache_write_tokens:,} cache-write")
        u_parts.append(f"{u.output_tokens:,} out")
        lines.append(f"- {tag}: {', '.join(u_parts)}{mc_str}")
    return "\n".join(lines)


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
        self, task_id: str, session_id: str, prefix: str, color: str, provider: str = "agy"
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
        self, task_id: str, dest_dir: Path, max_bytes: int = 25 * 1024 * 1024
    ) -> list[Attachment]:
        """Download file attachments on `task_id` into `dest_dir` and return attachment metadata."""
        return []

    def upload_attachment(
        self, task_id: str, file_path: Path, name: str | None = None
    ) -> Attachment | None:
        """Upload a local file as a native attachment on `task_id`."""
        return None


class AgentProvider(ABC):
    """Abstract interface for an AI coding agent runtime (Agy, Claude Code, etc.)."""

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
    ) -> AgentResult:
        """Run one agent turn on `task` inside `cwd`."""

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
        """Return ECC skill ids loaded during the session (best effort, never raises)."""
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


def load_board_provider(name: str, env: dict[str, str]) -> BoardProvider:
    key = (name or "planka").strip().lower()
    if key == "planka":
        from providers.planka import PlankaBoard

        return PlankaBoard.from_env(env)
    raise ValueError(f"Unknown board provider {name!r}. Supported: planka")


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
    key = (name or "agy").strip().lower()
    if key == "agy":
        from providers.agy import AgyAgent

        return AgyAgent.from_env(env)
    if key == "claude":
        from providers.claude import ClaudeAgent

        return ClaudeAgent.from_env(env)
    if key == "opencode":
        from providers.opencode import OpenCodeAgent

        return OpenCodeAgent.from_env(env)
    raise ValueError(f"Unknown agent provider {name!r}. Supported: agy, claude, opencode")
