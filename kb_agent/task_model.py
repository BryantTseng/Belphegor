"""Pure task/session classification helpers (extracted from bridge.py)."""

from __future__ import annotations

import logging
import re
from typing import Callable

from providers import Comment, Task


log = logging.getLogger("bridge")

SESSION_PREFIX = "session:"
ACCESS_PREFIX = "access:"

# Placeholder comments start with ⏳ so a restarted bridge can find interrupted ones.
PH = "⏳"
LEGACY_PLACEHOLDERS = ("Working on it…", "🔍 Audit: reviewing…")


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


def wants_audit(
    task: Task,
    *,
    current_bucket: Callable[[], str | None],
    audited_label: str,
    auditing_bucket: str,
) -> bool:
    """Audit only when the task has been explicitly moved into the Auditing column."""
    if audited_label in task.label_titles:
        return False
    return current_bucket() == auditing_bucket


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "task"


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


def execution_mode_of(
    task: Task,
    *,
    current_bucket: Callable[[], str | None],
    plan_first_label: str,
    direct_label: str,
    just_do_it_label: str,
    planning_bucket: str,
) -> str:
    """Return 'plan-first' or 'direct'; plan-first is the default."""
    low = {l.strip().lower() for l in task.label_titles}
    if plan_first_label.lower() in low or current_bucket() == planning_bucket:
        return plan_first_label
    if direct_label in low or just_do_it_label.lower() in low:
        return direct_label
    return plan_first_label


def is_plan_first(
    task: Task,
    *,
    current_bucket: Callable[[], str | None],
    plan_first_label: str,
    direct_label: str,
    just_do_it_label: str,
    planning_bucket: str,
) -> bool:
    return (
        execution_mode_of(
            task,
            current_bucket=current_bucket,
            plan_first_label=plan_first_label,
            direct_label=direct_label,
            just_do_it_label=just_do_it_label,
            planning_bucket=planning_bucket,
        )
        == plan_first_label
    )


def is_orchestrator(
    task: Task,
    *,
    orchestrator_label: str,
    just_do_it_label: str,
) -> bool:
    low = {l.strip().lower() for l in task.label_titles}
    if orchestrator_label.lower() in low:
        return True
    return just_do_it_label.lower() not in low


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
