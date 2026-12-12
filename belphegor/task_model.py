"""Pure task/session classification helpers (extracted from bridge.py)."""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Callable

from providers import Comment, Task

from belphegor.run_events import clean_run_label


log = logging.getLogger("bridge")

SESSION_PREFIX = "session:"
ACCESS_PREFIX = "access:"

BRIDGE_NOTE_PREFIX = "[bridge]"
ACCESS_CMD_RE = re.compile(r"^(approve|deny)\b", re.I)

# Placeholder comments start with ⏳ so a restarted bridge can find interrupted ones.
PH = "⏳"
LEGACY_PLACEHOLDERS = ("Working on it…", "🔍 Audit: reviewing…")


def session_id_is_compatible(provider: str, session_id: str) -> bool:
    """Session IDs belong to the provider that created them.

    OpenCode only accepts IDs starting with ``ses`` (e.g. ``ses_abc123``),
    while Claude uses UUIDs. After switching ``BELPHEGOR_AGENT_PROVIDER``,
    a marker written by the old provider must be treated as *no session* so
    the new provider starts a fresh one and replaces the marker.
    """
    name = (provider or "").strip().lower()
    if name == "opencode":
        return session_id.startswith("ses")
    if name == "claude":
        return not session_id.startswith("ses")
    return True


def session_of(task: Task, *, agent_name: str) -> str | None:
    for t in task.label_titles:
        if not t.startswith(SESSION_PREFIX):
            continue
        sid = t[len(SESSION_PREFIX):]
        if not session_id_is_compatible(agent_name, sid):
            log.info(
                "task %s: ignoring session %s (belongs to a different provider than %s)",
                task.id,
                sid[:12],
                agent_name,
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


def pending_user_comments(comments: list[Comment], *, is_from_bot) -> list[str]:
    """User comments posted after the bot's last comment: what still needs an answer."""
    pending: list[str] = []
    for c in reversed(comments):
        if is_from_bot(c):
            break
        text = c.body_text.strip()
        if text:
            pending.append(text)
    return list(reversed(pending))


def _latest_actionable_pending(pending: list[str]) -> str:
    """Latest user note that is neither a bridge note nor a bare access command."""
    for raw in reversed(list(pending or [])):
        text = str(raw or "").strip()
        if not text or text.startswith(BRIDGE_NOTE_PREFIX):
            continue
        if ACCESS_CMD_RE.match(text):
            continue
        return text
    return ""


def describe_run_intent(
    *,
    card_title: str,
    pending: list[str],
    new_session: bool,
    plan_only: bool,
    plan_approved: bool,
    resume: bool,
    access_only: bool = False,
    max_len: int = 64,
) -> tuple[str, str]:
    """Return ``(kind, label)`` describing why this run is starting.

    ``kind`` is one of ``implement``, ``plan``, ``new``, ``follow-up`` or
    ``resume``.  Labels are single-line, secret-safe, and clipped to ``max_len``.
    """
    title = clean_run_label(card_title or "", max_len)
    if plan_approved:
        return "implement", "Implement approved plan"
    if new_session and plan_only:
        label = clean_run_label(f"Plan — {title}", max_len)
        return "plan", label or "Plan"
    if new_session:
        return "new", title or "New session"
    if access_only:
        text = ""
    else:
        text = _latest_actionable_pending(pending)
    if not text:
        label = clean_run_label(f"Continue — {title}", max_len)
        return "resume", label or "Continue"
    return "follow-up", clean_run_label(text, max_len)


def wants_audit(task: Task) -> bool:
    """Audit on demand: the persistent ``audit-request`` label is the trigger.

    Column position and the ``audited`` label are deliberately ignored, so a
    card can be re-audited from any column at any time.
    """
    # Imported lazily: belphegor.audit imports this module (is_placeholder), so a
    # module-level import here would be circular.
    from belphegor.audit import AUDIT_REQUEST_LABEL

    return AUDIT_REQUEST_LABEL in task.label_titles


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "task"


_PLACEHOLDER_SUFFIX_RE = re.compile(r"^[0-9]+$")


def branch_placeholder(task_id: str) -> str:
    """Return the deterministic, title-free branch name for a fresh worktree.

    The hash keeps branch names stable across runs without leaking the card
    title, and lets the bridge recognise its own placeholder when it later
    renames the branch to a meaningful slug.
    """
    digest = hashlib.sha1(str(task_id).encode()).hexdigest()[:8]
    return f"wip-{digest}"


def is_placeholder_branch(branch: str | None, task_id: str) -> bool:
    """True when ``branch`` is this card's placeholder, with or without `-<n>`."""
    name = (branch or "").strip()
    if not name:
        return False
    placeholder = branch_placeholder(task_id)
    if name == placeholder:
        return True
    if not name.startswith(f"{placeholder}-"):
        return False
    suffix = name[len(placeholder) + 1:]
    return bool(_PLACEHOLDER_SUFFIX_RE.match(suffix))


def workspace_mode_of(
    task: Task,
    *,
    workdirs: Callable[[], dict],
    scratch_label: str,
    worktree_label: str,
    inplace_label: str,
    just_do_it_label: str,
    repo_label_prefix: str,
) -> str | None:
    """Return 'scratch', 'worktree', 'in-place', or None if not yet chosen.

    Cards on a non-workdir (general) board always use 'scratch'. On workdir
    boards, explicit labels take precedence and default to 'worktree'.

    The label parameters are legacy read-compat names: ``scratch``,
    ``worktree``, ``in-place`` and ``just-do-it`` are no longer seeded or
    auto-attached, but older cards that still carry them continue to drive
    workspace routing.
    """
    low = {l.strip().lower() for l in task.label_titles}
    board_key = (task.project_name or "").strip().lower()
    if board_key and board_key not in workdirs():
        return scratch_label
    if scratch_label in low:
        return scratch_label
    if just_do_it_label.lower() in low:
        return worktree_label
    if inplace_label in low:
        return inplace_label
    if worktree_label in low:
        return worktree_label
    if any(l.startswith(repo_label_prefix) for l in low):
        return worktree_label
    if board_key:
        return worktree_label
    return None


def execution_mode_of(task: Task) -> str:
    """Return the mandatory execution mode, which is always ``plan-first``.

    Plan-first is implicit for every card; it is no longer a label and cannot
    be opted out of. The historical ``direct`` and ``just-do-it`` labels are
    retired and ignored (they are intentionally not removed here).
    """
    return "plan-first"


def is_plan_first(task: Task, *, approved: bool = False) -> bool:
    """Return True when this run must stay plan-only.

    Every card is plan-first, so a run is plan-only until the run journal shows
    an ``implement`` run. ``approved`` carries that journal-derived signal.
    """
    return not approved


def is_orchestrator(task: Task) -> bool:
    """Orchestration is mandatory for every card, so always return True."""
    return True


# Workspace-mode labels that also require a repo/workdir selection.
WORKTREE_LABEL = "worktree"
INPLACE_LABEL = "in-place"


def needs_intake(
    task: Task,
    *,
    require_intake: bool,
    session_of: Callable[[Task], str | None],
    workspace_mode_of: Callable[[Task], str | None],
    resolve_workdir: Callable[[Task], tuple[str | None, list]],
) -> bool:
    """Return True only when a new card's workspace cannot be inferred."""
    if not require_intake or task.done or session_of(task) is not None:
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


def has_intake_comment(
    comments: list[Comment],
    *,
    is_from_bot,
    intake_head: str,
) -> Comment | None:
    for c in reversed(comments):
        if is_from_bot(c) and intake_head in c.body_text:
            return c
    return None


def granted_access(task: Task) -> list[str]:
    return [t[len(ACCESS_PREFIX):] for t in task.label_titles if t.startswith(ACCESS_PREFIX)]


def latest_access_request(comments: list[Comment], *, is_from_bot, marker: str) -> list[str]:
    for c in reversed(comments):
        if is_from_bot(c) and marker in c.body_text:
            line = c.body_text.split(marker, 1)[1].splitlines()[0]
            return [i.strip().strip("`") for i in line.split(",") if i.strip()]
    return []
