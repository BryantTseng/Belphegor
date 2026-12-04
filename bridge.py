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
import html
import http.client
import json
import logging
import os
import queue
import re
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
from planka_stack import PLANKA_HOST, PLANKA_PORT, bring_up as bring_up_planka, is_planka_path, upstream_target
from providers import (
    Comment,
    Task,
    is_valid_proxy_token,
    load_agent_provider,
    load_board_provider,
)
from tools import describe_access_tools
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
from kb_agent import agent_output, approvals, audit, intake, jobs, notifications, overview, prompt_build, task_model, workspace
from kb_agent.agent_output import (
    ACCESS_REQUEST_RE,
    ATTACHMENTS_DIR_NAME,
    DONE_CMD_RE,
    PR_URL_RE,
    STATUS_RE,
    SUBTASK_LIST_NAME,
    _is_pr_link_comment,
    _is_reserved_checklist,
    _report_still_open,
    ecc_skills_footer,
    extract_attachments,
    extract_checklists,
    filter_ecc_skills_used,
    first_paragraph,
    split_status,
)
from kb_agent.task_model import (
    LEGACY_PLACEHOLDERS,
    PH,
    SESSION_PREFIX,
    is_placeholder,
    session_id_is_compatible,
)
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
    model_catalog_info,
    read_editable_settings,
    read_log_tail,
    task_dir_conflicts_active,
    update_config_file,
)

# Config snapshot and read-only constants live in kb_agent.runtime; re-export the
# immutable ones here so `bridge.<CONST>` keeps resolving. Mutable state must be
# accessed as `runtime.<name>` so patches/mutations are shared.
from kb_agent import runtime
from kb_agent.runtime import (
    ENV,
    CONFIG_FILE_PATH,
    ENV_FILE_PATH,
    BOARD_NAME,
    AGENT_NAME,
    SECRET,
    PORT,
    BIND,
    TASKS_ROOT,
    STATE_ROOT,
    LOGS_DIR,
    REPORTS_DIR,
    START_TIME,
    RUN_TIMEOUT,
    MAX_CONCURRENT,
    TRIGGER_LABEL,
    PLAN_FIRST_LABEL,
    DIRECT_LABEL,
    ORCHESTRATOR_LABEL,
    JUST_DO_IT_LABEL,
    DEFAULT_AGY_ORCHESTRATOR_MODEL,
    _default_orchestrator_model,
    ORCHESTRATOR_MODEL,
    WORKTREE_LABEL,
    INPLACE_LABEL,
    SCRATCH_LABEL,
    REPO_LABEL_PREFIX,
    SESSION_COLOR,
    MODEL_LABEL_PREFIX,
    MODEL_LABEL_COLOR,
    INTAKE_HEAD,
    REQUIRE_INTAKE,
    REPOS_ROOT,
    _parse_repos,
    EXPLICIT_REPOS,
    SHARE_CARGO_TARGET,
    BUCKET_BACKLOG,
    BUCKET_PLANNING,
    BUCKET_DOING,
    BUCKET_NEEDS_ACTION,
    BUCKET_PENDING,
    BUCKET_AUDITING,
    BUCKET_FLAGGED,
    PROXY_PORT,
    CLAUDE_OAUTH_TOKEN,
    UPSTREAM,
    EXIT_RELOAD,
    MAX_ATTACHMENT_BYTES,
    PH_QUEUED,
    PH_WORKING,
    PH_AUDIT,
)

# Repo discovery / git / worktree helpers live in kb_agent.workspace; re-export the
# public names so `bridge.<name>` keeps resolving, and call `workspace.<name>`
# internally so tests patch the canonical module.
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

# Prompt assembly lives in kb_agent.prompt_build; re-export so `bridge.<name>`
# keeps resolving, and call `prompt_build.<name>` internally so tests patch the
# canonical module.
subagent_tool_hint = prompt_build.subagent_tool_hint
build_task_prompt = prompt_build.build_task_prompt
system_prompt = prompt_build.system_prompt
preview_prompts = prompt_build.preview_prompts

# Overview endpoints / board creation live in kb_agent.overview.
STANDARD_COLUMNS = overview.STANDARD_COLUMNS
BOARD_NAME_RE = overview.BOARD_NAME_RE
boards_overview = overview.boards_overview
tasks_overview = overview.tasks_overview
create_board_workspace = overview.create_board_workspace

# Desktop notifications live in kb_agent.notifications.
NOTIFY_MODE = notifications.NOTIFY_MODE
notifications_enabled = notifications.notifications_enabled
notify = notifications.notify

# Slot acquisition / queueing / job cleanup live in kb_agent.jobs.
acquire_slot = jobs.acquire_slot
finish_job = jobs.finish_job
enqueue = jobs.enqueue
is_busy = jobs.is_busy

# The auditor lives in kb_agent.audit; re-export so `bridge.<name>` keeps resolving.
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

# Signed access/proceed approvals live in kb_agent.approvals.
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

# Pre-run intake lives in kb_agent.intake.
LABEL_COLORS = intake.LABEL_COLORS
reconcile_default_labels = intake.reconcile_default_labels
sign_setup = intake.sign_setup
setup_link = intake.setup_link
intake_comment_text = intake.intake_comment_text
apply_intake_selection = intake.apply_intake_selection
apply_intake_reply = intake.apply_intake_reply
_guess_repo_from_text = intake._guess_repo_from_text
handle_setup_click = intake.handle_setup_click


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
        auditing_bucket=BUCKET_AUDITING,
    )


# ---------- task directory / repo worktree (git) ----------


def _slug(title: str) -> str:
    return task_model._slug(title)


def execution_mode_of(task: Task) -> str:
    """Return 'plan-first' or 'direct'; plan-first is the default."""
    return task_model.execution_mode_of(
        task,
        current_bucket=lambda: runtime.BOARD.current_bucket(task),
        plan_first_label=PLAN_FIRST_LABEL,
        direct_label=DIRECT_LABEL,
        just_do_it_label=JUST_DO_IT_LABEL,
        planning_bucket=BUCKET_PLANNING,
    )


def needs_intake(task: Task) -> bool:
    """Return True only when a new card's workspace cannot be inferred."""
    if not REQUIRE_INTAKE or task.done or session_of(task) is not None:
        return False
    ws = workspace.workspace_mode_of(task)
    if ws is None:
        return True
    # If worktree/in-place was picked, a repo or workdir must also be selected
    if ws in (WORKTREE_LABEL, INPLACE_LABEL):
        try:
            wname, wrepos = workspace.resolve_workdir(task)
        except RuntimeError:
            return True
        if not wname or not wrepos:
            return True
    return False


def has_intake_comment(comments: list[Comment]) -> Comment | None:
    return task_model.has_intake_comment(
        comments, is_from_bot=runtime.BOARD.is_from_bot, intake_head=INTAKE_HEAD
    )


# ---------- prompt & status ----------

PLAN_APPROVE_RE = re.compile(
    r"^\s*(do it|proceed|go ahead|implement|start implementing|approved? to implement|lgtm\b.*implement)\b",
    re.I,
)


def is_plan_first(task: Task) -> bool:
    return task_model.is_plan_first(
        task,
        current_bucket=lambda: runtime.BOARD.current_bucket(task),
        plan_first_label=PLAN_FIRST_LABEL,
        direct_label=DIRECT_LABEL,
        just_do_it_label=JUST_DO_IT_LABEL,
        planning_bucket=BUCKET_PLANNING,
    )


def is_orchestrator(task: Task) -> bool:
    return task_model.is_orchestrator(
        task, orchestrator_label=ORCHESTRATOR_LABEL, just_do_it_label=JUST_DO_IT_LABEL
    )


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
        intro=prompts.get_text("task.attachments_intro", env=ENV),
    )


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


# ---------- event handling ----------


def is_parked_in_backlog(task: Task) -> bool:
    """Cards sitting in Backlog are parked/drafts and ignored until moved out."""
    return bool(BUCKET_BACKLOG) and runtime.BOARD.current_bucket(task) == BUCKET_BACKLOG


def handle(task_id: str) -> None:
    """Derive from the board what `task_id` needs and do it. Safe to call repeatedly."""
    task = runtime.BOARD.get_task(task_id)
    if TRIGGER_LABEL not in task.label_titles:
        return
    if is_parked_in_backlog(task):
        log.debug("task %s: parked in %r, ignoring", task_id, BUCKET_BACKLOG)
        return

    session_id = session_of(task)
    comments = runtime.BOARD.get_comments(task_id)
    seen_comment_ids = {c.id for c in comments}
    pending = pending_user_comments(comments)

    # Explicit user comment command (`done`, `mark done`, `move to done`, `close`) -> move to Done
    # immediately with 0 agent tokens spent. Cards never auto-move to Done on their own.
    if pending and all(DONE_CMD_RE.match(p) for p in pending):
        if runtime.BOARD.move_to(task, "done"):
            runtime.BOARD.post_comment(task_id, "✅ _Moved to Done._")
            log.info("task %s: moved to Done by user comment command", task_id)
        else:
            runtime.BOARD.post_comment(task_id, "⚠️ _Could not find a `Done` list on this board._")
        return

    access_notes = approvals.apply_access_decisions(task, comments, pending) if pending else []
    if access_notes:
        task = runtime.BOARD.get_task(task_id)
        pending = pending + [f"[bridge] {n}" for n in access_notes]

    new_session = session_id is None
    if new_session:
        if task.done:
            return
        if needs_intake(task):
            if pending:
                pending = intake.apply_intake_reply(task, pending)
                task = runtime.BOARD.get_task(task_id)
            if needs_intake(task):
                if has_intake_comment(comments) is None:
                    runtime.BOARD.post_comment(task_id, intake.intake_comment_text(task))
                    runtime.BOARD.move_to(task, BUCKET_NEEDS_ACTION)
                    notifications.notify(
                        task,
                        "⚙️ Configure new card",
                        "Pick a target repo or scratch before starting.",
                    )
                    log.info("task %s: posted intake prompt (0 tokens)", task_id)
                return
        task = intake.reconcile_default_labels(task)

    plan_only = is_plan_first(task)
    if not new_session and plan_only and pending and any(PLAN_APPROVE_RE.match(p) for p in pending):
        runtime.BOARD.remove_labels(task, lambda t: t.strip().lower() == PLAN_FIRST_LABEL.lower())
        try:
            runtime.BOARD.add_label(task.id, DIRECT_LABEL, intake.LABEL_COLORS[DIRECT_LABEL])
        except Exception:
            log.warning("task %s: adding %s label on plan approval failed", task_id, DIRECT_LABEL, exc_info=True)
        task = runtime.BOARD.get_task(task_id)
        plan_only = False
        pending = pending + [
            "[bridge] The user approved the plan/spec. Exit plan-only mode and proceed with full implementation."
        ]
        log.info("task %s: exited plan-first mode on user approval", task_id)

    if new_session:
        prompt = prompt_build.build_task_prompt(task, pending)
        resume = False
    elif pending:
        prompt, resume = prompt_build.build_task_prompt(task, pending, resume=True), True
    elif wants_audit(task):
        audit.maybe_audit(task, session_id)
        return
    else:
        return

    granted = granted_access(task)
    try:
        placeholder = jobs.acquire_slot(task_id, PH_WORKING, "run")
    except runtime.ShuttingDown:
        log.info("task %s: not started, bridge is shutting down", task_id)
        return

    # Catch any human comment posted between initial read and posting our placeholder (e.g. while queued).
    try:
        fresh_comments = runtime.BOARD.get_comments(task_id)
        missed: list[str] = []
        for c in fresh_comments:
            if c.id == placeholder.id:
                break
            if c.id not in seen_comment_ids and not runtime.BOARD.is_from_bot(c) and c.body_text:
                missed.append(c.body_text)
        if missed:
            prompt = prompt + "\n\n" + "\n\n".join(missed)
            log.info("task %s: absorbed %d comment(s) posted before placeholder", task_id, len(missed))
    except Exception:
        log.warning("task %s: checking for pre-placeholder comments failed", task_id, exc_info=True)

    try:
        run_task(task, task_id, session_id, new_session, prompt, resume, granted, placeholder, plan_only)
    finally:
        jobs.finish_job(task_id)


# Queue workers dispatch through `handle`; bind it now that the function exists so
# the reconcile loop and webhooks can enqueue before/after startup.
jobs.configure(handle)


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
            runtime.BOARD.edit_comment(
                task_id,
                placeholder.id,
                f"{PH} _Working… {elapsed // 60}m{elapsed % 60:02d}s, {steps} steps._  \n"
                f"Last: `{last_step}`",
            )

        def on_session_id(cid: str):
            nonlocal attached_session_id
            if new_session and not attached_session_id:
                runtime.BOARD.attach_session_label(task_id, cid, SESSION_PREFIX, SESSION_COLOR, provider=runtime.AGENT.name)
                attached_session_id = cid
                log.info("task %s: attached session label %s (%s)", task_id, cid, runtime.AGENT.name)

        subtask_q: queue.Queue[tuple[str, str, bool] | None] = queue.Queue()

        def _subtask_worker():
            while True:
                item = subtask_q.get()
                if item is None:
                    return
                cl_name, cl_text, cl_done = item
                try:
                    runtime.BOARD.sync_checklist(task_id, cl_name, [(cl_text, cl_done)])
                except Exception:
                    log.warning("task %s: live subtask checklist sync failed", task_id, exc_info=True)

        subtask_thread = threading.Thread(target=_subtask_worker, daemon=True)

        def on_subtask(cl_name: str, cl_text: str, cl_done: bool):
            subtask_q.put((cl_name, cl_text, cl_done))

        try:
            cwd, repo_ctx = workspace.ensure_task_workspace(task)
            agent_cwd = runtime.AGENT.agent_workdir(cwd)
            workspace._ensure_git_exclude(cwd, f"{ATTACHMENTS_DIR_NAME}/")
            if runtime.AGENT.name == "agy" and ecc.enabled(ENV):
                pack = ecc.resolve(ENV)
                if pack is not None:
                    try:
                        ecc.materialize_agy(pack, cwd)
                        workspace._ensure_git_exclude(cwd, ".agents/")
                    except Exception:
                        log.warning("task %s: ECC materialisation failed", task_id, exc_info=True)
            try:
                inbound_atts = runtime.BOARD.sync_attachments_in(
                    task_id, cwd / ATTACHMENTS_DIR_NAME, max_bytes=runtime.MAX_ATTACHMENT_BYTES
                )
            except Exception:
                log.warning("task %s: syncing inbound attachments failed", task_id, exc_info=True)
                inbound_atts = []
            run_prompt = prompt
            att_block = format_inbound_attachments(inbound_atts, host_cwd=cwd, agent_cwd=agent_cwd)
            if att_block:
                run_prompt = f"{prompt}\n\n{att_block}"

            runtime.BOARD.move_to(task, BUCKET_DOING)
            runtime.BOARD.remove_labels(task, lambda t: t == audit.AUDITED_LABEL)

            subtask_thread.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    creds_env, cred_errors = approvals.credentials_for(granted, tmp)
                    extra_env = dict(creds_env)
                    if repo_ctx and SHARE_CARGO_TARGET and (cwd / "Cargo.toml").exists():
                        extra_env.setdefault("CARGO_TARGET_DIR", str(repo_ctx["repo_path"] / "target"))
                    orch = is_orchestrator(task)
                    result = runtime.AGENT.run_task(
                        task=task,
                        session_id=session_id,
                        prompt=run_prompt,
                        system_instructions=prompt_build.system_prompt(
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
                        log_dir=runtime.LOGS_DIR,
                        timeout=RUN_TIMEOUT,
                        procs=runtime._procs,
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
                        runtime.BOARD.add_label(task_id, model_lbl, MODEL_LABEL_COLOR)
                        log.info("task %s: attached model label %s", task_id, model_lbl)
                    except Exception:
                        log.warning("task %s: attaching model label %s failed", task_id, model_lbl, exc_info=True)

            reply, status = split_status(result.text)
            if ecc.enabled(ENV):
                used: list[str] = []
                sid = result.session_id or attached_session_id or session_id or ""
                if sid:
                    try:
                        used = runtime.AGENT.extract_skills_used(sid, runtime.LOGS_DIR, task_id=task.id)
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

        if runtime.FORCE.is_set():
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
                    br = workspace.git(wt, "rev-parse", "--abbrev-ref", "HEAD") or r["branch"]
                    hd = workspace.git(wt, "rev-parse", "--short", "HEAD")
                    dirty = bool(workspace.git(wt, "status", "--porcelain"))
                    base_hd = workspace.git(wt, "rev-parse", "--short", r["base_ref"])
                    if dirty or (hd and base_hd and hd != base_hd):
                        tag = f"`{r['name']}` (`{br}`" + (f" · `{hd}`" if hd else "") + (", dirty" if dirty else "") + ")"
                        sub_parts.append(tag)
                if sub_parts:
                    git_footer = f"workdir `{repo_ctx['name']}` · " + " · ".join(sub_parts)
                else:
                    git_footer = f"workdir `{repo_ctx['name']}` · branch `{repo_ctx['branch']}`"
            elif repo_ctx:
                branch = workspace.git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or repo_ctx["branch"]
                head = workspace.git(cwd, "rev-parse", "--short", "HEAD")
                dirty = bool(workspace.git(cwd, "status", "--porcelain"))
                parts = [f"repo `{repo_ctx['name']}`", f"branch `{branch}`"]
                if head:
                    parts.append(f"HEAD `{head}`")
                if dirty:
                    parts.append("uncommitted changes present")
                git_footer = " · ".join(parts)
            else:
                commit = workspace.commit_run(cwd, f"run: {prompt.splitlines()[0][:72]}")
                if commit:
                    git_footer = f"commit `{commit}`"
    finally:
        runtime.RUN_SLOTS.release()
        runtime.BOARD.remove_labels(
            runtime.BOARD.get_task(task_id),
            lambda t: t.startswith(task_model.ACCESS_PREFIX + "aws-elevated:"),
        )

    if runtime.FORCE.is_set():
        if git_footer:
            reply += f"\n\n*{git_footer}*"
        runtime.BOARD.publish(task_id, placeholder.id, reply)
        runtime.BOARD.move_to(task, BUCKET_NEEDS_ACTION)
        log.info("task %s: interrupted by forced stop (%s)", task_id, git_footer)
        return

    requested: list[str] = []
    access_footer = ""
    m = ACCESS_REQUEST_RE.search(reply)
    if m:
        items, errors = [], []
        for raw in m.group(1).split(","):
            item, err = approvals.normalize_access_item(raw)
            (errors.append(err) if err else items.append(item))
        reply = ACCESS_REQUEST_RE.sub("", reply).rstrip()
        if items:
            status = "NEEDS_INPUT"
            requested = items
            access_footer += approvals.access_request_block(task_id, placeholder.id, items)
        if errors:
            access_footer += "\n\n_Requests the bridge can't grant: " + "; ".join(errors) + "_"

    reply, checklists = extract_checklists(reply)
    for cl_name, cl_items in checklists:
        try:
            if _is_reserved_checklist(cl_name):
                runtime.BOARD.sync_checklist(task_id, cl_name, cl_items)
                log.info("task %s: appended to reserved checklist %r (%d items)", task_id, cl_name, len(cl_items))
            else:
                runtime.BOARD.sync_checklist(task_id, cl_name, cl_items, replace=True)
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
                att = runtime.BOARD.upload_attachment(task_id, resolved, name=disp_name)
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
            runtime.REPORTS_DIR,
            {
                "task_id": task_id,
                "comment_id": placeholder.id,
                "title": task.title,
                "status": status,
                "mode": mode_label,
                "agent_name": runtime.AGENT.name,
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
        planka_reply += approvals.proceed_block(task_id, placeholder.id)
    if attach_footer:
        planka_reply += attach_footer
    if git_footer:
        planka_reply += f"\n\n*{git_footer}*"
    # Keep fences balanced so appended footers aren't swallowed into an open code block.
    planka_reply = ensure_balanced_fences(planka_reply)
    runtime.BOARD.publish(task_id, placeholder.id, planka_reply)
    reply = planka_reply

    if repo_ctx and cwd is not None:
        if repo_ctx.get("multi_repo"):
            pr_targets = [(r["worktree"], r["branch"]) for r in repo_ctx.get("repos") or []]
        else:
            pr_targets = [(cwd, workspace.git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or repo_ctx["branch"])]
        workspace.announce_pr_links(task_id, pr_targets)

    if status == "DONE":
        try:
            if not runtime.BOARD.open_checklist_items(task_id, exclude_lists={SUBTASK_LIST_NAME}):
                runtime.BOARD.complete_checklists(task_id, {SUBTASK_LIST_NAME})
        except Exception:
            log.warning("task %s: completing Subagents & Tasks checklist failed", task_id, exc_info=True)
        try:
            open_items = runtime.BOARD.open_checklist_items(task_id)
        except Exception:
            log.warning("task %s: reading checklist items failed", task_id, exc_info=True)
            open_items = []
        if open_items:
            listing = "\n".join(f"- [ ] {name}" for name in open_items)
            runtime.BOARD.post_comment(
                task_id,
                f"⏸️ Not moving to Pending: {len(open_items)} checklist item(s) still open:\n"
                f"{listing}\n\nFinish them (or check them off) and comment to resume.",
            )
            runtime.BOARD.move_to(task, BUCKET_NEEDS_ACTION)
            notifications.notify(
                task,
                f"⏸️ {runtime.AGENT.name} reported DONE with {len(open_items)} open checklist item(s)",
                first_paragraph(reply),
            )
        else:
            # Never auto-move to Done: park in Pending for user review/deployment/manual close.
            if not runtime.BOARD.move_to(task, BUCKET_PENDING):
                runtime.BOARD.move_to(task, BUCKET_NEEDS_ACTION)
            notifications.notify(task, f"✅ {runtime.AGENT.name} ready in Pending", first_paragraph(reply))
    else:
        runtime.BOARD.move_to(task, BUCKET_NEEDS_ACTION)
        if requested:
            notifications.notify(
                task,
                f"🔐 {runtime.AGENT.name} needs access: " + ", ".join(requested),
                first_paragraph(reply),
                [
                    ("✅ Approve", approvals.access_link(task_id, placeholder.id, "approve", requested)),
                    ("❌ Deny", approvals.access_link(task_id, placeholder.id, "deny", requested)),
                ],
            )
        elif reply.startswith("⚠️"):
            notifications.notify(task, f"⚠️ {runtime.AGENT.name} run failed", first_paragraph(reply))
        else:
            notifications.notify(task, f"❓ {runtime.AGENT.name} needs your input", first_paragraph(reply))

    log.info("task %s: finished, status %s (%s)", task_id, status, git_footer)


# ---------- HTTP server (webhooks + access approval pages) ----------


def handle_report_click(method: str, query: str, post_body: bytes = b"") -> tuple[int, str]:
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    try:
        task_id, comment_id, sig = q["t"], q.get("c", ""), q["s"]
    except KeyError:
        return 400, approvals.access_page("Bad link", "<p>This report link is malformed.</p>")

    if not verify_report_sig(SECRET, task_id, comment_id, sig):
        return 403, approvals.access_page("Invalid link", "<p>This report link's signature doesn't match.</p>")

    report = load_report(runtime.REPORTS_DIR, task_id, comment_id)
    if not report:
        return 404, approvals.access_page(
            "Report not found",
            f'<p>No saved report found for task #{html.escape(task_id)}.</p>'
            f'<p><a href="{runtime.BOARD.task_url(task_id)}">Back to the card</a></p>',
        )

    comments = runtime.BOARD.get_comments(task_id)
    still_open = _report_still_open(comments, comment_id)
    card_url = runtime.BOARD.task_url(task_id)

    if method == "GET":
        return 200, render_report_page(report, card_url=card_url, still_open=still_open)

    if not still_open:
        return 409, render_report_page(report, card_url=card_url, still_open=False)

    form = urllib.parse.parse_qs(post_body.decode("utf-8", errors="replace"), keep_blank_values=True)
    action = (form.get("action") or ["submit"])[0]
    if action == "mark_done":
        task = runtime.BOARD.get_task(task_id)
        if runtime.BOARD.move_to(task, "done"):
            runtime.BOARD.post_comment(task_id, "✅ _Moved to Done._")
            flash = "Card moved to Done."
        else:
            flash = "Could not find a Done list on this board."
        return 200, render_report_page(report, card_url=card_url, still_open=False, flash=flash)

    if action == "audit":
        task = runtime.BOARD.get_task(task_id)
        if runtime.BOARD.move_to(task, BUCKET_AUDITING):
            jobs.enqueue(task_id)
            flash = "Card moved to Auditing — audit started."
        else:
            flash = "Could not find an Auditing list on this board."
        return 200, render_report_page(report, card_url=card_url, still_open=False, flash=flash)

    reply_text = format_qa_reply(report.get("questions") or [], form)
    runtime.BOARD.post_user_comment(task_id, reply_text)
    jobs.enqueue(task_id)
    return 200, render_report_page(
        report,
        card_url=card_url,
        still_open=False,
        flash="Reply posted to Planka — agent will resume shortly.",
    )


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
            status, page = approvals.handle_access_click(method, urllib.parse.urlsplit(self.path).query)
        except Exception as e:
            log.exception("access click failed")
            status, page = 500, approvals.access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _proceed(self, method: str):
        try:
            status, page = approvals.handle_proceed_click(method, urllib.parse.urlsplit(self.path).query)
        except Exception as e:
            log.exception("proceed click failed")
            status, page = 500, approvals.access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _setup(self, method: str):
        post_body = b""
        if method == "POST":
            post_body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        try:
            status, page = intake.handle_setup_click(method, urllib.parse.urlsplit(self.path).query, post_body)
        except Exception as e:
            log.exception("setup form failed")
            status, page = 500, approvals.access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _report(self, method: str):
        post_body = b""
        if method == "POST":
            post_body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        try:
            status, page = handle_report_click(method, urllib.parse.urlsplit(self.path).query, post_body)
        except Exception as e:
            log.exception("report page failed")
            status, page = 500, approvals.access_page("Error", f"<p>{html.escape(str(e))}</p>")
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
                {"ok": True, "board": runtime.BOARD.name, "agent": runtime.AGENT.name, "version": VERSION},
            )
        if path == "/api/ecc/status":
            return self._send_json(200, ecc.status(ENV))
        if path == "/api/status":
            settings = read_editable_settings(CONFIG_FILE_PATH, ENV)
            return self._send_json(
                200,
                {
                    "ok": True,
                    "board": runtime.BOARD.name,
                    "agent": runtime.AGENT.name,
                    "version": VERSION,
                    "trigger_label": TRIGGER_LABEL,
                    "max_concurrent": MAX_CONCURRENT,
                    "run_timeout": RUN_TIMEOUT,
                    "shutting_down": runtime.SHUTDOWN.is_set(),
                    "uptime_sec": max(0, int(time.time() - runtime.START_TIME)),
                    "active_jobs": runtime.active_jobs(),
                    "repos": sorted(workspace.discover_repos()),
                    "planka_url": ENV.get("PLANKA_URL", "http://localhost:8787/board"),
                    "config_path": str(CONFIG_FILE_PATH),
                    "env_path": str(ENV_FILE_PATH),
                    "pricing": get_pricing_overview(ENV, settings),
                },
            )
        if path == "/api/boards":
            qs = urllib.parse.parse_qs(parsed.query)
            force_boards = (qs.get("force") or ["0"])[0] == "1"
            return self._send_json(200, overview.boards_overview(force=force_boards))
        if path == "/api/tasks":
            qs = urllib.parse.parse_qs(parsed.query)
            force_tasks = (qs.get("force") or ["0"])[0] == "1"
            return self._send_json(200, overview.tasks_overview(force=force_tasks))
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
                return self._send_json(200, prompt_build.preview_prompts(card_id))
            except Exception as e:
                log.exception("prompt preview failed")
                return self._send_json(400, {"error": str(e)})
        if path == "/api/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            sid = (qs.get("id") or [""])[0]
            if not sid:
                return self._send_json(200, {"recent_logs": list_recent_logs(runtime.LOGS_DIR)})
            try:
                tail = int((qs.get("tail") or ["200"])[0])
            except ValueError:
                tail = 200
            try:
                return self._send_json(200, read_log_tail(runtime.LOGS_DIR, sid, tail=tail))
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
                    runtime.request_service_action("restart")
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
                result = overview.create_board_workspace(str(data.get("name") or ""), data.get("git_url"))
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
                msg = runtime.request_service_action(action)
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
            active = runtime.active_jobs()
            try:
                if data.get("all") is True:
                    if active:
                        ids = ", ".join(sorted(active))
                        return self._send_json(
                            409,
                            {"error": f"Refusing to delete all task dirs while {len(active)} run(s) are active: {ids}"},
                        )
                    result = delete_all_task_dirs(runtime.TASKS_ROOT)
                else:
                    name = str(data.get("name") or "").strip()
                    if task_dir_conflicts_active(name, active):
                        return self._send_json(
                            409,
                            {"error": f"Refusing to delete {name!r}: this task directory is owned by an active run"},
                        )
                    result = delete_task_dir(runtime.TASKS_ROOT, name)
                overview.invalidate_tasks_cache()
                return self._send_json(
                    200, {"ok": True, **result, "tasks_overview": overview.tasks_overview(force=True)}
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
            event = runtime.BOARD.parse_webhook(headers_lower, body)
        except PermissionError:
            self.send_response(401)
            self.end_headers()
            return
        except Exception:
            log.exception("failed to parse webhook")
            self.send_response(400)
            self.end_headers()
            return

        if runtime.SHUTDOWN.is_set():
            self.send_response(503)
            self.end_headers()
            return

        self.send_response(200)
        self.end_headers()

        if event is None:
            return
        log.info("event %s task %s", event.event_type, event.task_id)
        if event.event_type == "task.comment.created" and event.comment:
            if runtime.BOARD.is_from_bot(event.comment, event.doer_username):
                return
        jobs.enqueue(event.task_id)

    def log_message(self, *args):
        pass


# ---------- recovery & reconciliation ----------


def recover_interrupted() -> None:
    runtime.AGENT.force_cleanup()
    for t in runtime.BOARD.list_triggered_tasks(TRIGGER_LABEL):
        interrupted_run = False
        for c in runtime.BOARD.get_comments(t.id):
            if not (runtime.BOARD.is_from_bot(c) and is_placeholder(c)):
                continue
            if "Queued" in c.body_text:
                runtime.BOARD.delete_comment(t.id, c.id)
            elif "Audit" in c.body_text:
                runtime.BOARD.edit_comment(t.id, c.id, "⚠️ _Audit interrupted (bridge restarted)._")
            else:
                runtime.BOARD.edit_comment(
                    t.id,
                    c.id,
                    "⚠️ _Interrupted: the bridge restarted during this run. Comment to continue._",
                )
                interrupted_run = True
        if interrupted_run and not t.done:
            runtime.BOARD.move_to(t, BUCKET_NEEDS_ACTION)
            notifications.notify(
                t,
                f"⚠️ {runtime.AGENT.name} run was interrupted",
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
            comments = runtime.BOARD.get_comments(task.id)
            if has_intake_comment(comments) is None:
                return True
            return bool(pending_user_comments(comments))
        return True
    if pending_user_comments(runtime.BOARD.get_comments(task.id)):
        return True
    return wants_audit(task)


def reconcile_loop() -> None:
    try:
        recover_interrupted()
    except Exception:
        log.exception("recovery failed")

    while not runtime.SHUTDOWN.is_set():
        try:
            runtime.BOARD.ensure_setup()
            for t in runtime.BOARD.list_triggered_tasks(TRIGGER_LABEL):
                if not jobs.is_busy(t.id) and needs_work(t):
                    log.info("task %s: picked up by reconcile", t.id)
                    jobs.enqueue(t.id)
        except Exception:
            log.exception("reconcile failed")
        runtime.SHUTDOWN.wait(runtime.BOARD.reconcile_interval)


def describe_jobs(jobs: dict[str, str]) -> str:
    return ", ".join(f"task {t} ({kind})" for t, kind in jobs.items()) or "none"


def force_stop() -> None:
    jobs = runtime.active_jobs()
    log.warning("stopping now: interrupting %s", describe_jobs(jobs))
    for p in list(runtime._procs):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    runtime.AGENT.force_cleanup()
    deadline = time.time() + 30
    while runtime.active_jobs() and time.time() < deadline:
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
    kb_agent_dir = root / "kb_agent"
    if kb_agent_dir.is_dir():
        files.extend(sorted(kb_agent_dir.rglob("*.py")))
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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not CONFIG_FILE_PATH.is_file() and ENV_FILE_PATH.is_file():
        log.warning(
            "using legacy env config %s; run install.sh or migrate_to_toml.py to create %s",
            ENV_FILE_PATH,
            CONFIG_FILE_PATH,
        )
    runtime.TASKS_ROOT.mkdir(parents=True, exist_ok=True)
    runtime.REPOS_ROOT.mkdir(parents=True, exist_ok=True)
    runtime.LOGS_DIR.mkdir(parents=True, exist_ok=True)

    runtime.AGENT = load_agent_provider(AGENT_NAME, ENV)
    required = runtime.AGENT.executables()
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

    runtime.BOARD = load_board_provider(BOARD_NAME, ENV)

    proxy = None
    if runtime.AGENT.needs_auth_proxy:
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
        runtime.BOARD.name,
        runtime.AGENT.name,
        TRIGGER_LABEL,
        MAX_CONCURRENT,
        RUN_TIMEOUT,
        ",".join(sorted(workspace.discover_repos())) or "none",
    )

    runtime.SHUTDOWN_STATE["reason"] = "stop"
    runtime.SHUTDOWN_STATE["last_signal"] = 0.0

    def on_signal(signum, frame):
        now = time.time()
        if now - runtime.SHUTDOWN_STATE["last_signal"] < 1.5:
            return  # one Ctrl-C can arrive twice (terminal + uv forwarding it)
        runtime.SHUTDOWN_STATE["last_signal"] = now
        if not runtime.SHUTDOWN.is_set():
            runtime.SHUTDOWN.set()
            jobs = runtime.active_jobs()
            if jobs:
                log.info(
                    "shutting down: letting %s finish. Press Ctrl-C again to stop them now.",
                    describe_jobs(jobs),
                )
        else:
            runtime.FORCE.set()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    mtimes = snapshot_mtimes()
    while True:
        time.sleep(1)
        if runtime.FORCE.is_set():
            force_stop()
            break
        if runtime.SHUTDOWN.is_set():
            if not runtime.active_jobs():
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

        runtime.SHUTDOWN_STATE["reason"] = "reload"
        runtime.SHUTDOWN.set()
        jobs = runtime.active_jobs()
        log.info(
            "source changed (%s): reloading%s",
            ", ".join(p.name for p in changed),
            f" after {describe_jobs(jobs)} finish" if jobs else "",
        )

    server.shutdown()
    if proxy:
        proxy.shutdown()
    log.info("bridge stopped (%s)", runtime.SHUTDOWN_STATE["reason"])
    sys.exit(EXIT_RELOAD if runtime.SHUTDOWN_STATE["reason"] == "reload" else 0)


if __name__ == "__main__":
    main()
