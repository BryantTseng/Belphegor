# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Belphegor bridge: work with headless AI coding sessions through a kanban board.

Architecture:
- Board layer is pluggable via `providers.BoardProvider` (Planka v2 now; Trello/Linear later).
- Agent layer is pluggable via `providers.AgentProvider` (Agy with `--sandbox` now; Claude later).
- A card labelled with `BELPHEGOR_TRIGGER_LABEL` (default `agy`) starts a session in
  ~/workspace/kanban-tasks/task-<id>-<slug>/ (a git repo, one commit per run).
- The session/conversation ID is persisted on the card (invisible description tag on Planka).
- Your comments resume that session; replies are posted back as the bot user.
- Columns: To-Do -> Queue while a run waits for a free slot
  (`[runtime] max_concurrent`) -> Planning during plan-only runs while the
  orchestrator gathers info and plans -> Doing (30s progress) -> Need Action
  (finished runs land here for user review; never auto-Done). Dragging a card into Auditing
  triggers the read-only auditor -> Need Action (clean) or Flagged (problems found).
- The board is the source of truth: every 60s and at startup the bridge re-derives what
  each card needs from labels, metadata, and comments, so restarts lose nothing.

This module is now a thin `uv run` entrypoint: the implementation lives in the
``belphegor`` package, and the imports below keep the historical ``bridge.<name>``
surface resolving for tests and external scripts. The entrypoint file name is
unchanged from the pre-rename ``kb-agent`` project.
"""

from __future__ import annotations

import logging
from pathlib import Path

import prompts
import skills_pack
from providers import Comment, Task
from version import VERSION

from belphegor import (
    agent_output,
    approvals,
    audit,
    intake,
    jobs,
    lifecycle,
    notifications,
    overview,
    prompt_build,
    reports,
    run_events,
    runner,
    runtime,
    task_model,
    workspace,
)
from belphegor.agent_output import (
    DONE_CMD_RE,
    _is_pr_link_comment,
    _is_reserved_checklist,
    _report_still_open,
    extract_attachments,
    extract_checklists,
    filter_skills_used,
    skills_footer,
)
from belphegor.lifecycle import (
    describe_jobs,
    force_stop,
    needs_work,
    reconcile_loop,
    recover_interrupted,
)
from belphegor.main import main, snapshot_mtimes, watched_sources
from belphegor.reports import handle_report_click
from belphegor.task_model import (
    LEGACY_PLACEHOLDERS,
    PH,
    SESSION_PREFIX,
    is_placeholder,
    session_id_is_compatible,
)
from belphegor.web.proxy import HOP_BY_HOP_HEADERS, ProxyHandler
from belphegor.web.server import Handler

# Config snapshot and read-only constants live in belphegor.runtime; re-export the
# immutable ones here so `bridge.<CONST>` keeps resolving. Mutable state must be
# accessed as `runtime.<name>` so patches/mutations are shared.
from belphegor.runtime import (
    AGENT_NAME,
    BIND,
    BOARD_NAME,
    BUCKET_AUDITING,
    BUCKET_BACKLOG,
    BUCKET_DOING,
    BUCKET_FLAGGED,
    BUCKET_NEEDS_ACTION,
    BUCKET_PLANNING,
    BUCKET_QUEUE,
    CLAUDE_OAUTH_TOKEN,
    CONFIG_FILE_PATH,
    DEFAULT_AGY_ORCHESTRATOR_MODEL,
    DIRECT_LABEL,
    ENV,
    ENV_FILE_PATH,
    EXIT_RELOAD,
    EXPLICIT_REPOS,
    INPLACE_LABEL,
    INTAKE_HEAD,
    JUST_DO_IT_LABEL,
    LOGS_DIR,
    MAX_ATTACHMENT_BYTES,
    MAX_CONCURRENT,
    MODEL_LABEL_COLOR,
    MODEL_LABEL_PREFIX,
    ORCHESTRATOR_LABEL,
    ORCHESTRATOR_MODEL,
    PH_AUDIT,
    PH_QUEUED,
    PH_QUEUED_AUDIT,
    PH_WORKING,
    PLAN_FIRST_LABEL,
    PORT,
    PROXY_PORT,
    REPORTS_DIR,
    REPO_LABEL_PREFIX,
    REPOS_ROOT,
    REQUIRE_INTAKE,
    RUN_TIMEOUT,
    SCRATCH_LABEL,
    SECRET,
    SESSION_COLOR,
    SHARE_CARGO_TARGET,
    START_TIME,
    STATE_ROOT,
    TASKS_ROOT,
    TRIGGER_LABEL,
    UPSTREAM,
    WORKTREE_LABEL,
    _default_orchestrator_model,
    _parse_repos,
)

# Repo discovery / git / worktree helpers live in belphegor.workspace.
discover_repos = workspace.discover_repos
discover_workdirs = workspace.discover_workdirs
resolve_repo = workspace.resolve_repo
resolve_workdir = workspace.resolve_workdir
workspace_mode_of = workspace.workspace_mode_of
ensure_task_workspace = workspace.ensure_task_workspace
preview_workspace = workspace.preview_workspace
git = workspace.git
branch_pr_urls = workspace.branch_pr_urls
announce_pr_links = workspace.announce_pr_links
ensure_repo = workspace.ensure_repo
commit_run = workspace.commit_run
_ensure_git_exclude = workspace._ensure_git_exclude
_repo_lock = workspace._repo_lock
_default_base_ref = workspace._default_base_ref
_ensure_git_worktree = workspace._ensure_git_worktree

# Prompt assembly lives in belphegor.prompt_build.
subagent_tool_hint = prompt_build.subagent_tool_hint
build_task_prompt = prompt_build.build_task_prompt
system_prompt = prompt_build.system_prompt
preview_prompts = prompt_build.preview_prompts

# Overview endpoints / board creation live in belphegor.overview.
STANDARD_COLUMNS = overview.STANDARD_COLUMNS
BOARD_NAME_RE = overview.BOARD_NAME_RE
boards_overview = overview.boards_overview
tasks_overview = overview.tasks_overview
create_board_workspace = overview.create_board_workspace

# Desktop notifications live in belphegor.notifications.
NOTIFY_MODE = notifications.NOTIFY_MODE
notifications_enabled = notifications.notifications_enabled
notify = notifications.notify

# Slot acquisition / queueing / job cleanup live in belphegor.jobs.
acquire_slot = jobs.acquire_slot
finish_job = jobs.finish_job
enqueue = jobs.enqueue
is_busy = jobs.is_busy

# The auditor lives in belphegor.audit.
AUDITED_LABEL = audit.AUDITED_LABEL
AUDITED_COLOR = audit.AUDITED_COLOR
FLAG_PREFIX = audit.FLAG_PREFIX
FLAG_COLOR = audit.FLAG_COLOR
FLAGS = audit.FLAGS
DOSSIER_LIMIT = audit.DOSSIER_LIMIT
DIFF_LIMIT = audit.DIFF_LIMIT
VERDICT_RE = audit.VERDICT_RE
audit_base = audit.audit_base
build_dossier = audit.build_dossier
maybe_audit = audit.maybe_audit
audit_task = audit.audit_task

# Signed access/proceed approvals live in belphegor.approvals.
ACCESS_PREFIX = task_model.ACCESS_PREFIX
ACCESS_COLOR = approvals.ACCESS_COLOR
ACCESS_REQUEST_HEAD = approvals.ACCESS_REQUEST_HEAD
APPROVE_RE = approvals.APPROVE_RE
APPROVAL_BASE = approvals.APPROVAL_BASE
normalize_access_item = approvals.normalize_access_item
apply_access_decisions = approvals.apply_access_decisions
sign_access = approvals.sign_access
access_link = approvals.access_link
access_request_block = approvals.access_request_block
request_still_open = approvals.request_still_open
access_page = approvals.access_page
handle_access_click = approvals.handle_access_click
sign_proceed = approvals.sign_proceed
proceed_block = approvals.proceed_block
handle_proceed_click = approvals.handle_proceed_click
credentials_for = approvals.credentials_for

# Pre-run intake lives in belphegor.intake.
LABEL_COLORS = intake.LABEL_COLORS
reconcile_default_labels = intake.reconcile_default_labels
sign_setup = intake.sign_setup
setup_link = intake.setup_link
intake_comment_text = intake.intake_comment_text
apply_intake_selection = intake.apply_intake_selection
apply_intake_reply = intake.apply_intake_reply
_guess_repo_from_text = intake._guess_repo_from_text
handle_setup_click = intake.handle_setup_click

# Task dispatch (intake/done/audit decisions plus the run loop) lives in belphegor.runner.
handle = runner.handle
run_task = runner.run_task
is_parked_in_backlog = runner.is_parked_in_backlog

log = logging.getLogger("bridge")


# ---------- board helpers ----------


def session_of(task: Task) -> str | None:
    return task_model.session_of(task, agent_name=runtime.AGENT.name)


def pending_user_comments(comments: list[Comment]) -> list[str]:
    """User comments posted after the bot's last comment: what still needs an answer."""
    return task_model.pending_user_comments(comments, is_from_bot=runtime.BOARD.is_from_bot)


def wants_audit(task: Task) -> bool:
    """Audit only when the task has been explicitly moved into the Auditing column."""
    return task_model.wants_audit(
        task,
        current_bucket=lambda: runtime.BOARD.current_bucket(task),
        audited_label=audit.AUDITED_LABEL,
        auditing_bucket=runtime.BUCKET_AUDITING,
    )


def _slug(title: str) -> str:
    return task_model._slug(title)


def execution_mode_of(task: Task) -> str:
    """Return the mandatory execution mode, which is always 'plan-first'."""
    return task_model.execution_mode_of(
        task,
        current_bucket=lambda: runtime.BOARD.current_bucket(task),
        plan_first_label=runtime.PLAN_FIRST_LABEL,
        direct_label=runtime.DIRECT_LABEL,
        just_do_it_label=runtime.JUST_DO_IT_LABEL,
        planning_bucket=runtime.BUCKET_PLANNING,
    )


def needs_intake(task: Task) -> bool:
    """Return True only when a new card's workspace cannot be inferred."""
    return task_model.needs_intake(
        task,
        require_intake=runtime.REQUIRE_INTAKE,
        session_of=session_of,
        workspace_mode_of=workspace_mode_of,
        resolve_workdir=resolve_workdir,
    )


def has_intake_comment(comments: list[Comment]) -> Comment | None:
    return task_model.has_intake_comment(
        comments, is_from_bot=runtime.BOARD.is_from_bot, intake_head=runtime.INTAKE_HEAD
    )


def is_plan_first(task: Task) -> bool:
    return task_model.is_plan_first(
        task,
        current_bucket=lambda: runtime.BOARD.current_bucket(task),
        plan_first_label=runtime.PLAN_FIRST_LABEL,
        direct_label=runtime.DIRECT_LABEL,
        just_do_it_label=runtime.JUST_DO_IT_LABEL,
        planning_bucket=runtime.BUCKET_PLANNING,
        approved=run_events.has_approved_plan(task.id),
    )


def is_orchestrator(task: Task) -> bool:
    return task_model.is_orchestrator(
        task, orchestrator_label=runtime.ORCHESTRATOR_LABEL, just_do_it_label=runtime.JUST_DO_IT_LABEL
    )


def resolve_attachable_path(
    raw_path: str,
    cwd: Path,
    session_id: str | None = None,
    agent_cwd: Path | None = None,
) -> tuple[Path | None, str | None]:
    """Validate an agent-requested `ATTACH:` path against workspace/session-brain boundaries."""
    return agent_output.resolve_attachable_path(
        raw_path,
        cwd,
        session_id=session_id,
        agent_cwd=agent_cwd,
        max_bytes=runtime.MAX_ATTACHMENT_BYTES,
    )


def format_inbound_attachments(
    attachments: list,
    host_cwd: Path | None = None,
    agent_cwd: Path | None = None,
) -> str:
    """Render a compact prompt block listing downloaded card attachments and links."""
    if not attachments:
        return ""
    return agent_output.format_inbound_attachments(
        attachments,
        host_cwd=host_cwd,
        agent_cwd=agent_cwd,
        intro=prompts.get_text("task.attachments_intro", env=runtime.ENV),
    )


def granted_access(task: Task) -> list[str]:
    return task_model.granted_access(task)


def latest_access_request(comments: list[Comment]) -> list[str]:
    return task_model.latest_access_request(
        comments,
        is_from_bot=runtime.BOARD.is_from_bot,
        marker=approvals.ACCESS_REQUEST_HEAD,
    )


if __name__ == "__main__":
    main()
