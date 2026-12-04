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
import signal
import socket
import ssl
import sys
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
    format_qa_reply,
    load_report,
    render_report_page,
    verify_report_sig,
)
import prompts
import ecc
from kb_agent import agent_output, approvals, audit, intake, jobs, notifications, overview, prompt_build, runner, task_model, workspace
from kb_agent.agent_output import (
    DONE_CMD_RE,
    _is_pr_link_comment,
    _is_reserved_checklist,
    _report_still_open,
    ecc_skills_footer,
    extract_attachments,
    extract_checklists,
    filter_ecc_skills_used,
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
    return task_model.needs_intake(
        task,
        require_intake=runtime.REQUIRE_INTAKE,
        session_of=session_of,
        workspace_mode_of=workspace_mode_of,
        resolve_workdir=resolve_workdir,
    )


def has_intake_comment(comments: list[Comment]) -> Comment | None:
    return task_model.has_intake_comment(
        comments, is_from_bot=runtime.BOARD.is_from_bot, intake_head=INTAKE_HEAD
    )


# ---------- prompt & status ----------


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

# Task dispatch (intake/done/audit decisions plus the run loop) lives in
# kb_agent.runner; re-export so `bridge.<name>` keeps resolving and tests that
# call bridge.handle/run_task still work.
handle = runner.handle
run_task = runner.run_task
is_parked_in_backlog = runner.is_parked_in_backlog

# Queue workers dispatch through `runner.handle`; bind it at import time so the
# reconcile loop and webhooks can enqueue before/after startup.
jobs.configure(runner.handle)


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
    if runner.is_parked_in_backlog(task):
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
