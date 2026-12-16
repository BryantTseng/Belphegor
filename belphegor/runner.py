"""Task dispatch and the agent run loop.

`handle` derives from the board what a card needs and either replies with zero
tokens (intake prompt, done command, audit) or starts a run. `run_task` performs
one agent run, publishes the result, syncs attachments/checklists, and moves the
card to its next column.
"""

from __future__ import annotations

import logging
import queue
import re
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import prompts
from providers import Comment, Task
from report.markdown import contains_mermaid_fence, format_extras_block
from tools import declared_access_tools, load_access_tools  # noqa: F401 - runner tests patch it
from report import (
    ensure_balanced_fences,
    extract_questions,
    format_board_summary,
    report_link,
    save_report,
)

from belphegor import (
    agent_output,
    approvals,
    audit,
    intake,
    jobs,
    kanban,
    notifications,
    pr_links,
    prompt_build,
    routing,
    run_events,
    runtime,
    session_rotation,
    task_model,
    verification,
    workspace,
)
from belphegor.agent_output import (
    ACCESS_REQUEST_RE,
    ATTACHMENTS_DIR_NAME,
    DONE_CMD_RE,
    FOLLOWUPS_LIST_NAME,
    SUBTASK_LIST_NAME,
    _is_reserved_checklist,
    extract_attachments,
    extract_branch_directive,
    extract_checklists,
    first_paragraph,
    parse_status_detail,
    skills_footer,
)
from belphegor.task_model import PH, SESSION_PREFIX

log = logging.getLogger("bridge")

PLAN_APPROVE_RE = re.compile(
    r"^\s*(?:"
    r"do it|do all|do everything|proceed|go ahead|implement|start implementing|"
    r"approved? to implement|lgtm\b.*implement"
    r")\b",
    re.I,
)
BRIDGE_NOTE_PREFIX = "[bridge]"
ACCESS_CMD_RE = re.compile(r"^(approve|deny)\b", re.I)
RUN_TRIGGER_MAX = 160
# P2-2: a compact restatement of the reply contract, appended after the (also
# appended) verification receipt so a long prompt cannot bury the markers the
# runner parses. Keep it one line; the full contract stays in the system prompt.
REPLY_CONTRACT_RECAP = (
    "Reply contract recap: end with `STATUS: DONE` or `STATUS: NEEDS_INPUT`; "
    "a `QUESTIONS:` block goes before the status line; keep `CHECKLIST:` item "
    "text byte-identical; `ACCESS_REQUEST: <items>` on its own line, reason on "
    "the next; in the plan turn, `BRANCH: <kebab-slug>` on its own line names "
    "the card's branch."
)

# A turn that ended mid-flow (no STATUS line, or a present-progressive hand-off
# to the reviewer) is resumed once instead of being published as a report.
INTERIM_NUDGE = (
    "Your previous message was an interim update and was **not** posted: it ended "
    "without a final report. Finish any work still in flight, run the read-only "
    "reviewer on the combined diff and the verification receipt, wait for its "
    "verdict, then post the final report ending with exactly one `STATUS:` line. "
    "Do not send a progress note or a promise."
)
INTERIM_WARNING = "⚠️ The agent ended its turn before a final report."
INTERIM_HANDOFF_RE = re.compile(
    r"\b(?:sending|handing|passing)\b[^.\n]{0,120}?\b(?:reviewer|subagent)\b"
    r"|\bwaiting (?:for|on) the reviewer\b"
    r"|\breviewer is still running\b",
    re.I,
)


def _is_interim_turn(text: str) -> bool:
    """True when a reply stopped mid-flow instead of reporting a final status."""
    parsed = parse_status_detail(text)
    if parsed.quality is agent_output.StatusQuality.MALFORMED:
        return False
    if parsed.quality is agent_output.StatusQuality.MISSING:
        return True
    # The reported sentence is the last paragraph; an earlier mention of the
    # reviewer (e.g. its verdict) must not trigger a retry.
    last_paragraph = parsed.body.rsplit("\n\n", 1)[-1]
    return bool(INTERIM_HANDOFF_RE.search(last_paragraph))

_TLDR_LABEL_RE = re.compile(r"^\**\s*TL;DR\s*:?\s*\**$", re.I)
# Lines that are never a human "why": headings, fences, table rows, images,
# HTML/XML (inline SVG diagrams), and a bare ``TL;DR`` label.
_ACCESS_REASON_NOISE = ("#", "```", "~~~", "|", "![", "<")
# Reply control lines are never a human "why", even without a preceding reason.
_CONTROL_LINE_RE = re.compile(
    r"^\s*\**\s*(?:STATUS|CHECKLIST|ATTACH|BRANCH|ACCESS_REQUEST)\s*:", re.I
)
_ACCESS_REASON_STRIP = " \t\r\n.;!)]}(—–-"


def _inline_access_reason(raw: str) -> str:
    """Trailing prose after the leading item list (``ACCESS_REQUEST: gh — why``)."""
    text = approvals._ACCESS_LEADING_RE.sub("", raw or "")
    pos = 0
    while match := approvals._ACCESS_TOKEN_RE.match(text, pos):
        pos = match.end()
        while pos < len(text) and text[pos] in " \t":
            pos += 1
        if pos < len(text) and text[pos] == ",":
            pos += 1
            while pos < len(text) and text[pos] in " \t":
                pos += 1
            continue
        break
    return text[pos:].strip(_ACCESS_REASON_STRIP)


def _access_reason(reply: str, marker: re.Match | None = None) -> str:
    """Human "why" for an ACCESS_REQUEST footer, or ``""`` when there is none.

    The prompt contract puts the reason on the line after ``ACCESS_REQUEST:``, so
    a marker scan wins and prose trailing the item list is next; otherwise the
    first real paragraph of the reply is used. Headings, fences, table rows,
    images, HTML/XML, and a bare ``TL;DR`` label are never reasons.
    """

    def clean(line: str) -> str:
        return re.sub(r"[`*_#>]", "", line).strip()

    def suitable(line: str) -> bool:
        text = line.strip()
        return bool(
            text
            and not text.startswith(_ACCESS_REASON_NOISE)
            and not _TLDR_LABEL_RE.match(text)
            and not _CONTROL_LINE_RE.match(text)
        )

    def prose(lines):
        """First suitable line outside a fenced code block."""
        fenced = False
        for line in lines:
            text = line.strip()
            if text.startswith(("```", "~~~")):
                fenced = not fenced
                continue
            if fenced or not suitable(text):
                continue
            if cleaned := clean(text):
                yield cleaned

    if marker is not None:
        for cleaned in prose((reply or "")[marker.end() :].splitlines()):
            return cleaned[:400]
        inline = _inline_access_reason(marker.group(1))
        if inline:
            return inline[:400]

    for cleaned in prose((reply or "").splitlines()):
        return cleaned[:400]
    return ""


def _pending_without_bridge(pending: list[str]) -> list[str]:
    """User notes only: bridge-generated notes are internal context, not triggers."""
    return [
        p.strip()
        for p in pending or []
        if p and not p.strip().startswith(BRIDGE_NOTE_PREFIX)
    ]


def _access_only_pending(pending: list[str]) -> bool:
    """True when every genuine user note is just an access approve/deny command."""
    notes = _pending_without_bridge(pending)
    return bool(notes) and all(ACCESS_CMD_RE.match(note) for note in notes)


def _latest_trigger(pending: list[str]) -> str | None:
    """Latest genuine user note, clipped for the run journal (or None)."""
    notes = _pending_without_bridge(pending)
    if not notes:
        return None
    return run_events.clean_run_label(notes[-1], RUN_TRIGGER_MAX) or None


def _tracked_dirty_lines(porcelain: str) -> bool:
    """True when ``git status --porcelain`` shows a tracked-file change.

    Untracked entries (``?? path``) never count: agents produce untracked
    deliverables (screenshots, `.kanban-generated/` output, mockups) that must
    not park a finished card. Only modified/staged/deleted *tracked* files are
    unfinished work, so the DONE gate uses this instead of "any output".
    """
    return any(
        line.strip() and line[:2] != "??"
        for line in (porcelain or "").splitlines()
    )


def _live_branch(cwd: Path, repo_ctx: dict) -> str:
    """Current branch of a worktree context (git first, ``repo_ctx`` fallback)."""
    branch = ""
    try:
        if repo_ctx.get("multi_repo"):
            repos = [r for r in repo_ctx.get("repos") or [] if r.get("worktree")]
            if repos:
                branch = workspace.git(
                    repos[0]["worktree"], "rev-parse", "--abbrev-ref", "HEAD"
                )
        else:
            branch = workspace.git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    except Exception:  # noqa: BLE001 - branch detection must never break a run
        log.warning("reading the live branch failed", exc_info=True)
        branch = ""
    return branch or str(repo_ctx.get("branch") or "")


def _workspace_heads(cwd: Path, repo_ctx: dict | None) -> dict[str, str]:
    """HEAD sha per worktree before a plan turn (empty when git cannot tell)."""
    heads: dict[str, str] = {}
    try:
        if repo_ctx and repo_ctx.get("multi_repo"):
            for entry in repo_ctx.get("repos") or []:
                worktree = entry.get("worktree")
                if worktree:
                    key = str(entry.get("name") or worktree)
                    heads[key] = workspace.git(worktree, "rev-parse", "HEAD")
        else:
            key = str((repo_ctx or {}).get("name") or cwd.name)
            heads[key] = workspace.git(cwd, "rev-parse", "HEAD")
    except Exception:  # noqa: BLE001 - a git hiccup must never break a run
        log.warning("reading the worktree HEAD failed", exc_info=True)
    return heads


_MERGE_RE = re.compile(r"\bmerge\b", re.I)
_PR_RE = re.compile(r"\b(?:pr|pull request)\b", re.I)


def _is_merge_followup(text: str) -> bool:
    """True when a Follow-ups item asks to merge a PR (any wording)."""
    return bool(_MERGE_RE.search(text or "") and _PR_RE.search(text or ""))


def _plan_approval_pending(pending: list[str]) -> bool:
    """True only when the latest genuine user note explicitly approves implementing.

    Ambiguous acknowledgements ("ok", "yes", "lgtm") and older approvals later
    walked back ("do it" followed by "wait") must not flip plan-first cards.
    """
    notes = _pending_without_bridge(pending)
    if not notes:
        return False
    return bool(PLAN_APPROVE_RE.match(notes[-1]))


def _peek_steer(card_id: str) -> list[dict]:
    """Steering items queued by a user interrupt (``[{"comment_id","text"}]``)."""
    try:
        raw = runtime.peek_steer(card_id) or []
    except Exception:  # noqa: BLE001 - steering must never break a run
        log.warning("task %s: reading queued steering text failed", card_id, exc_info=True)
        return []
    items: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        items.append({"comment_id": str(entry.get("comment_id") or ""), "text": text})
    return items


def _drop_steered_pending(pending: list[str], steer_items: list[dict]) -> list[str]:
    """Drop the pending copy of steering text that has no comment id.

    ``kanban.interrupt`` normally tags the steer comment by id so ``handle`` can
    filter it out of the timeline. When the board does not report the created
    comment's id, the same text still arrives as a pending comment; removing the
    newest matching entry keeps the exactly-once delivery contract (the agent
    gets it through the steering block, not twice).
    """
    remaining = list(pending)
    for item in steer_items:
        if item.get("comment_id"):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        for index in range(len(remaining) - 1, -1, -1):
            if remaining[index].strip() == text:
                del remaining[index]
                break
    return remaining


def _take_steer(card_id: str, items: list[dict]) -> None:
    """Drain exactly the steering items this turn put in its prompt."""
    try:
        runtime.take_steer(card_id, items)
    except Exception:  # noqa: BLE001 - steering must never break a run
        log.warning("task %s: draining steering text failed", card_id, exc_info=True)


def _cancel_reason(card_id: str) -> str:
    """User cancel reason for ``card_id`` (``""`` when the run was not cancelled)."""
    try:
        if not runtime.is_cancelled(card_id):
            return ""
        return str(runtime.cancel_reason(card_id) or "").strip().lower() or "stop"
    except Exception:  # noqa: BLE001 - telemetry must never break a run
        log.warning("task %s: checking the cancel flag failed", card_id, exc_info=True)
        return ""


def _clear_cancel(card_id: str) -> None:
    """Forget the cancel flag once the interrupted turn has been handled."""
    try:
        runtime.clear_cancel(card_id)
    except Exception:  # noqa: BLE001 - telemetry must never break a run
        log.warning("task %s: clearing the cancel flag failed", card_id, exc_info=True)


def _interrupt_reply(reason: str) -> str:
    """The single bot reply published for an interrupted turn."""
    return "⏹ Interrupted by user." + (
        " Continuing with your message." if reason == "steer" else ""
    )


def _maybe_rotate_session(task_id: str, sid: str, journal_run_id: str | None) -> None:
    """Record a handoff and clear the card session once context exceeds budget.

    Runs only after a turn returns with a session id; never mid-turn. A failed
    provider attempt without a session id leaves any pending handoff intact.
    """
    if not sid:
        return
    try:
        threshold = int(getattr(runtime, "CONTEXT_ROTATE_TOKENS", 0) or 0)
    except (TypeError, ValueError):
        threshold = 0
    if threshold <= 0:
        return
    try:
        getter = getattr(runtime.AGENT, "last_context_tokens", None)
        if not callable(getter):
            return
        ctx = getter(sid, runtime.LOGS_DIR, task_id=task_id)
        if ctx is None:
            return
        ctx = int(ctx)
    except Exception:  # noqa: BLE001 - rotation must never break a run
        log.warning(
            "task %s: reading session context tokens failed", task_id, exc_info=True
        )
        return
    if ctx < threshold:
        return
    provider = getattr(runtime.AGENT, "name", None) or getattr(runtime, "AGENT_NAME", None)
    try:
        session_rotation.record_handoff(
            task_id,
            provider=provider,
            old_session_id=sid,
            context_tokens=ctx,
        )
    except Exception:  # noqa: BLE001 - rotation must never break a run
        log.warning("task %s: recording session handoff failed", task_id, exc_info=True)
    try:
        clear = getattr(runtime.BOARD, "clear_session_label", None)
        if callable(clear):
            clear(task_id, provider=provider)
        else:
            log.warning(
                "task %s: board cannot clear the session label for %s", task_id, sid
            )
    except Exception:  # noqa: BLE001 - board hiccups must never break a run
        log.warning(
            "task %s: clearing the session label failed", task_id, exc_info=True
        )
    if journal_run_id:
        try:
            run_events.append(
                journal_run_id,
                "session.rotated",
                old_session_id=sid,
                context_tokens=ctx,
                provider=provider,
            )
        except Exception:  # noqa: BLE001 - telemetry must never break a run
            log.warning(
                "task %s: appending the rotation to the run journal failed",
                task_id,
                exc_info=True,
            )


def _session_of(task: Task) -> str | None:
    return task_model.session_of(task, agent_name=runtime.AGENT.name)


def needs_intake(task: Task) -> bool:
    """Return True only when a new card's workspace cannot be inferred."""
    return task_model.needs_intake(
        task,
        require_intake=runtime.REQUIRE_INTAKE,
        session_of=_session_of,
        workspace_mode_of=workspace.workspace_mode_of,
        resolve_workdir=workspace.resolve_workdir,
    )


def is_plan_first(task: Task) -> bool:
    return task_model.is_plan_first(task, approved=run_events.has_approved_plan(task.id))


def is_orchestrator(task: Task) -> bool:
    return task_model.is_orchestrator(task)


def wants_audit(task: Task) -> bool:
    """Audit on demand: the persistent ``audit-request`` label is the trigger."""
    return task_model.wants_audit(task)


def is_parked_in_backlog(task: Task) -> bool:
    """Cards sitting in Backlog are parked/drafts and ignored until moved out."""
    return bool(runtime.BUCKET_BACKLOG) and runtime.BOARD.current_bucket(task) == runtime.BUCKET_BACKLOG


def handle(task_id: str) -> None:
    """Derive from the board what `task_id` needs and do it. Safe to call repeatedly."""
    task = runtime.BOARD.get_task(task_id)
    if runtime.TRIGGER_LABEL not in task.label_titles:
        return
    if is_parked_in_backlog(task):
        log.debug("task %s: parked in %r, ignoring", task_id, runtime.BUCKET_BACKLOG)
        return

    session_id = _session_of(task)
    comments = runtime.BOARD.get_comments(task_id)
    seen_comment_ids = {c.id for c in comments}
    # Text typed while interrupting a run is delivered as the prompt preamble of
    # this turn. Drop those same comments from the pending list so the agent
    # never receives the instruction twice.
    steer_items = _peek_steer(task_id)
    steer_texts = [item["text"] for item in steer_items]
    steer_comment_ids = {item["comment_id"] for item in steer_items if item["comment_id"]}
    if steer_comment_ids:
        comments = [
            c for c in comments if str(getattr(c, "id", "")) not in steer_comment_ids
        ]
    pending = task_model.pending_user_comments(comments, is_from_bot=runtime.BOARD.is_from_bot)
    # Without a readable comment id the steer text is still in `pending`; remove
    # that copy so the turn delivers it exactly once (as the steering preamble).
    if steer_items:
        pending = _drop_steered_pending(pending, steer_items)

    # Explicit user comment command (`done`, `mark done`, `move to done`, `close`) -> move to Done
    # immediately with 0 agent tokens spent. Cards never auto-move to Done on their own.
    if pending and all(DONE_CMD_RE.match(p) for p in pending):
        if kanban.move_to(task, "done"):
            runtime.BOARD.post_comment(task_id, "✅ _Moved to Done._")
            log.info("task %s: moved to Done by user comment command", task_id)
        else:
            runtime.BOARD.post_comment(task_id, "⚠️ _Could not find a `Done` list on this board._")
        return

    access_notes = approvals.apply_access_decisions(task, comments, pending) if pending else []
    if access_notes:
        task = runtime.BOARD.get_task(task_id)
        pending = pending + [f"[bridge] {n}" for n in access_notes]

    # An audit request needs an existing agent session to inspect. Without one
    # the card would fall into the ``new_session`` branch below and start a
    # fresh, quota-consuming run, so drop the trigger and tell the user instead.
    if session_id is None and wants_audit(task):
        runtime.BOARD.post_comment(
            task_id,
            "⚠️ _Nothing to audit yet — this card has no agent session._",
        )
        runtime.BOARD.remove_labels(task, lambda t: t == audit.AUDIT_REQUEST_LABEL)
        notifications.notify(
            task,
            "⚠️ Nothing to audit yet",
            "This card has no agent session, so there is no run to audit.",
        )
        log.info("task %s: audit requested without an agent session; skipped", task_id)
        return

    new_session = session_id is None
    if new_session:
        if task.done:
            return
        if needs_intake(task):
            if pending:
                pending = intake.apply_intake_reply(task, pending)
                task = runtime.BOARD.get_task(task_id)
            if needs_intake(task):
                if (
                    task_model.has_intake_comment(
                        comments, is_from_bot=runtime.BOARD.is_from_bot, intake_head=runtime.INTAKE_HEAD
                    )
                    is None
                ):
                    runtime.BOARD.post_comment(task_id, intake.intake_comment_text(task))
                    kanban.move_to(task, runtime.BUCKET_NEEDS_ACTION)
                    notifications.notify(
                        task,
                        "⚙️ Configure new card",
                        "Pick a target repo or leave the board default before starting.",
                    )
                    log.info("task %s: posted intake prompt (0 tokens)", task_id)
                return
        task = runtime.BOARD.get_task(task_id)

    plan_only = is_plan_first(task)
    plan_approved = False
    # Steering text is the user's latest instruction, so it counts as a note.
    intent_pending = pending + steer_texts
    if not new_session and plan_only and _plan_approval_pending(intent_pending):
        # Approval unlocks implementation for this run only; it is journaled as
        # an ``implement`` run, so the mode stays plan-first and no labels change.
        plan_only = False
        plan_approved = True
        pending = pending + [
            "[bridge] The user approved the plan/spec. Exit plan-only mode and proceed with full implementation."
        ]
        log.info("task %s: run unlocked by plan approval (labels unchanged)", task_id)

    steer = steer_texts or None
    if new_session:
        prompt = prompt_build.build_task_prompt(task, pending, steer=steer)
        resume = False
    elif pending or steer:
        prompt = prompt_build.build_task_prompt(task, pending, resume=True, steer=steer)
        resume = True
    elif wants_audit(task):
        audit.maybe_audit(task, session_id)
        return
    else:
        return

    granted = task_model.granted_access(task)
    try:
        placeholder = jobs.acquire_slot(
            task_id,
            runtime.PH_WORKING,
            "plan" if plan_only else "run",
            on_queued=lambda: kanban.move_to(task, runtime.BUCKET_QUEUE),
        )
    except runtime.ShuttingDown:
        log.info("task %s: not started, bridge is shutting down", task_id)
        return

    # Catch any human comment posted between initial read and posting our placeholder (e.g. while queued).
    try:
        fresh_steer = _peek_steer(task_id)
        fresh_steer_ids = {item["comment_id"] for item in fresh_steer if item["comment_id"]}
        fresh_steer_texts = {item["text"] for item in fresh_steer}
        fresh_comments = runtime.BOARD.get_comments(task_id)
        missed: list[str] = []
        for c in fresh_comments:
            if c.id == placeholder.id:
                break
            if (
                c.id in seen_comment_ids
                or runtime.BOARD.is_from_bot(c)
                or not c.body_text
            ):
                continue
            # A steer comment posted while this turn waited for a slot already
            # reaches the agent through its steering block (or stays queued for
            # the next turn) — absorb it here would deliver it twice.
            if c.id in fresh_steer_ids or c.body_text.strip() in fresh_steer_texts:
                continue
            missed.append(c.body_text)
        if missed:
            prompt = prompt + "\n\n" + "\n\n".join(missed)
            log.info("task %s: absorbed %d comment(s) posted before placeholder", task_id, len(missed))
    except Exception:
        log.warning("task %s: checking for pre-placeholder comments failed", task_id, exc_info=True)

    run_kind, run_label = task_model.describe_run_intent(
        card_title=task.title,
        pending=intent_pending,
        new_session=new_session,
        plan_only=plan_only,
        plan_approved=plan_approved,
        resume=resume,
        access_only=_access_only_pending(intent_pending),
    )
    run_trigger = _latest_trigger(intent_pending)

    try:
        run_task(
            task,
            task_id,
            session_id,
            new_session,
            prompt,
            resume,
            granted,
            placeholder,
            plan_only,
            plan_approved=plan_approved,
            run_kind=run_kind,
            run_label=run_label,
            run_trigger=run_trigger,
            consume_steer=steer_items or None,
        )
    finally:
        jobs.finish_job(task_id)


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
    run_kind: str | None = None,
    run_label: str | None = None,
    run_trigger: str | None = None,
    plan_approved: bool = False,
    consume_steer: list[dict] | None = None,
) -> None:
    """Run one agent turn and make sure no user cancel outlives it."""
    try:
        _run_turn(
            task=task,
            task_id=task_id,
            session_id=session_id,
            new_session=new_session,
            prompt=prompt,
            resume=resume,
            granted=granted,
            placeholder=placeholder,
            plan_only=plan_only,
            run_kind=run_kind,
            run_label=run_label,
            run_trigger=run_trigger,
            plan_approved=plan_approved,
            consume_steer=consume_steer,
        )
    finally:
        # A cancel that arrives after the last cancellation check (while the run
        # is routing/publishing) must not survive the turn: it would abort the
        # user's next comment turn with a bogus "interrupted by user".
        _clear_cancel(task_id)


def _run_turn(
    task: Task,
    task_id: str,
    session_id: str | None,
    new_session: bool,
    prompt: str,
    resume: bool,
    granted: list[str],
    placeholder: Comment,
    plan_only: bool = False,
    run_kind: str | None = None,
    run_label: str | None = None,
    run_trigger: str | None = None,
    plan_approved: bool = False,
    consume_steer: list[dict] | None = None,
) -> None:
    status, commit, reply = "NEEDS_INPUT", None, "⚠️ Bridge error before the run started."
    cwd: Path | None = None
    agent_cwd: Path | None = None
    repo_ctx: dict | None = None
    git_footer: str | None = None
    attached_session_id = session_id
    journal_run_id: str | None = None
    result = None
    run_started_at = datetime.now(timezone.utc)
    run_env: dict[str, str] = {}
    status_quality = agent_output.StatusQuality.MISSING
    raw_status = ""
    provider_error = False
    timed_out = False
    access_requested = False
    checklist_unreadable = False
    cancel_reason: str = ""
    branch_notice = ""
    # Worktree dirtiness observed while building the git footer, reused by the
    # bridge-side DONE gate so the gate never shells out to `git status` twice.
    dirty_worktree = False
    live_branches: list[str] = []
    plan_head_before: dict[str, str] = {}
    plan_heads_changed = False
    guard_notices: list[str] = []

    def _journal_start(sid: str | None) -> None:
        """Start the append-only run journal once per run (telemetry only)."""
        nonlocal journal_run_id
        if journal_run_id:
            return
        try:
            journal_run_id = run_events.start_run(
                task_id,
                sid or task_id,
                runtime.AGENT.name,
                cwd=cwd,
                label=run_label,
                kind=run_kind,
                trigger=run_trigger,
                comment_id=getattr(placeholder, "id", None),
            )
        except Exception:  # noqa: BLE001 - telemetry must never break a run
            log.warning("task %s: starting run journal failed", task_id, exc_info=True)

    def _handle_cancel() -> bool:
        """Publish/journal/route a user cancel; True when this turn was cancelled.

        Called when the turn starts, immediately before the provider call and
        after it returns, so a stop or interrupt aimed at any phase of the turn
        is consumed where it is observed instead of being silently ignored.
        """
        nonlocal cancel_reason, reply, status
        reason = _cancel_reason(task_id)
        if not reason:
            return False
        cancel_reason = reason
        status = "NEEDS_INPUT"
        reply = _interrupt_reply(reason)
        decision = routing.decide_target_column(
            routing.RunSignals(
                status=status,
                status_quality=status_quality,
                raw_status=raw_status,
                cancel_reason=reason,
            )
        )
        if reason == "stop":
            # A stop means "nothing may continue": drop a follow-up run forced by
            # an earlier interrupt and the steering text it would deliver, or the
            # card would come back to life in Doing.
            try:
                runtime.take_steer(task_id)
            except Exception:  # noqa: BLE001 - cleanup must never break a run
                log.warning("task %s: draining steering text failed", task_id, exc_info=True)
            try:
                jobs.cancel_queued(task_id)
            except Exception:  # noqa: BLE001 - cleanup must never break a run
                log.warning("task %s: draining queued run failed", task_id, exc_info=True)
        if not journal_run_id:
            _journal_start(attached_session_id or session_id or task_id)
        if journal_run_id:
            try:
                run_events.append(journal_run_id, "run.interrupt", reason=reason)
            except Exception:  # noqa: BLE001 - telemetry must never break a run
                log.warning(
                    "task %s: appending the interrupt to the run journal failed",
                    task_id,
                    exc_info=True,
                )
        runtime.BOARD.publish(task_id, placeholder.id, reply)
        if decision.column == routing.COLUMN_NEED_ACTION:
            kanban.move_to(task, runtime.BUCKET_NEEDS_ACTION)
            try:
                runtime.BOARD.post_comment(
                    task_id,
                    "⏹ _Stopped by user — the card stays in Need Action. "
                    "Comment to continue._",
                )
            except Exception:  # noqa: BLE001 - board hiccups must never break a run
                log.warning("task %s: posting the stop note failed", task_id, exc_info=True)
            notifications.notify(task, f"⏹ {runtime.AGENT.name} run stopped by user", reply)
        log.info("task %s: run interrupted by user (%s)", task_id, reason)
        return True

    try:
        # A cancel flag that predates this turn belongs to the turn that already
        # ended. A stop still aborts this turn (the user wanted nothing to
        # continue), but a steer flag must not: this turn's prompt is the one
        # carrying that text, and aborting it would drop the message.
        if consume_steer and _cancel_reason(task_id) == "steer":
            log.info("task %s: ignoring a stale steer flag from the previous turn", task_id)
            _clear_cancel(task_id)
        if _handle_cancel():
            return

        # Show the card in Doing immediately once the run slot is held: the
        # workspace/skills/attachment setup below can be slow, and a card that
        # sits in To-Do while it is actually running looks parked. Plan-only
        # runs surface in Planning instead, since they make no changes yet.
        # This is a visibility nicety only — a board/network error must not
        # abort the run.
        try:
            kanban.move_to(task, runtime.BUCKET_PLANNING if plan_only else runtime.BUCKET_DOING)
        except Exception:  # noqa: BLE001 - board hiccups must never break a run
            log.warning("task %s: early active move failed", task_id, exc_info=True)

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
                runtime.BOARD.attach_session_label(
                    task_id,
                    cid,
                    SESSION_PREFIX,
                    runtime.SESSION_COLOR,
                    provider=runtime.AGENT.name,
                )
                attached_session_id = cid
                log.info("task %s: attached session label %s (%s)", task_id, cid, runtime.AGENT.name)
                _journal_start(cid)
                # The new session accepted the handoff prompt: consume it so a
                # later resumed turn never re-injects the block.
                session_rotation.clear_handoff(task_id)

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
            # The bridge-owned .agents/ directory must never show up as dirty,
            # independent of which provider consumes it.
            workspace._ensure_git_exclude(cwd, ".agents/")
            try:
                inbound_atts = runtime.BOARD.sync_attachments_in(
                    task_id, cwd / ATTACHMENTS_DIR_NAME, max_bytes=runtime.MAX_ATTACHMENT_BYTES
                )
            except Exception:
                log.warning("task %s: syncing inbound attachments failed", task_id, exc_info=True)
                inbound_atts = []
            run_prompt = prompt
            att_block = (
                agent_output.format_inbound_attachments(
                    inbound_atts,
                    host_cwd=cwd,
                    agent_cwd=agent_cwd,
                    intro=prompts.get_text("task.attachments_intro", env=runtime.ENV),
                )
                if inbound_atts
                else ""
            )
            if att_block:
                run_prompt = f"{prompt}\n\n{att_block}"

            # A receipt from an earlier turn is only valid for the same tree, so
            # the agent can skip re-running checks that cannot have changed.
            if cwd is not None:
                try:
                    receipt = verification.load(
                        runtime.VERIFICATION_DIR, task_id, cwd, secret=runtime.SECRET
                    )
                    block = verification.prompt_block(receipt)
                    if block:
                        run_prompt = f"{run_prompt}\n\n{block}"
                except Exception:  # noqa: BLE001 - receipts must never break a run
                    log.warning(
                        "task %s: injecting verification receipt failed", task_id, exc_info=True
                    )
                # Appended after the receipt so the last thing the agent reads is
                # the marker contract, not the receipt's check results.
                run_prompt = f"{run_prompt}\n\n{REPLY_CONTRACT_RECAP}"

            runtime.BOARD.remove_labels(task, lambda t: t == audit.AUDITED_LABEL)

            subtask_thread.start()
            if not new_session:
                _journal_start(attached_session_id or session_id)
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    creds_env, cred_errors = approvals.credentials_for(granted, tmp)
                    extra_env = {**creds_env, **approvals.gh_fence_env(granted, tmp)}
                    if repo_ctx and runtime.SHARE_CARGO_TARGET and (cwd / "Cargo.toml").exists():
                        extra_env.setdefault("CARGO_TARGET_DIR", str(repo_ctx["repo_path"] / "target"))
                    run_env = dict(extra_env)
                    orch = is_orchestrator(task)
                    phase = "plan" if plan_only else "implement"
                    if _handle_cancel():
                        # Cancelled while this turn was still setting up: never
                        # start the provider call (and never spend quota on it).
                        return
                    if plan_only:
                        # A plan turn must make no production change; remember
                        # each worktree HEAD so the footer can detect a commit.
                        plan_head_before = _workspace_heads(cwd, repo_ctx)
                    system_instructions = prompt_build.system_prompt(
                        task,
                        granted,
                        cwd,
                        repo_ctx=repo_ctx,
                        plan_only=plan_only,
                        agent_cwd=agent_cwd,
                        orchestrator=orch,
                        phase=phase,
                        resume=resume,
                    )
                    model_override = runtime.ORCHESTRATOR_MODEL if orch else None

                    def _call_agent(call_prompt: str, sid: str | None, resumed: bool):
                        return runtime.AGENT.run_task(
                            task=task,
                            session_id=sid,
                            prompt=call_prompt,
                            system_instructions=system_instructions,
                            resume=resumed,
                            cwd=cwd,
                            env_extra=extra_env,
                            on_progress=progress,
                            on_session_id=on_session_id,
                            log_dir=runtime.LOGS_DIR,
                            timeout=runtime.RUN_TIMEOUT,
                            procs=runtime._procs,
                            on_subtask=on_subtask,
                            model_override=model_override,
                            phase=phase,
                            cancelled=lambda: bool(_cancel_reason(task_id)),
                        )

                    result = _call_agent(run_prompt, session_id, resume)
                    if consume_steer:
                        # The provider returned normally, so the steering text was
                        # delivered: drain exactly those inbox items. An exception
                        # before this point leaves them queued for the next turn.
                        _take_steer(task_id, consume_steer)
                    # A turn that stopped mid-flow has not produced its report:
                    # resume the same session once with a nudge instead of
                    # publishing the interim text. Plan turns keep their reply.
                    if (
                        not plan_only
                        and not result.is_error
                        and not _cancel_reason(task_id)
                        and not runtime.FORCE.is_set()
                        and (result.session_id or session_id)
                        and _is_interim_turn(result.text)
                    ):
                        log.info(
                            "task %s: interim turn without a final report; nudging once", task_id
                        )
                        result = _call_agent(INTERIM_NUDGE, result.session_id or session_id, True)
            finally:
                subtask_q.put(None)
                subtask_thread.join(timeout=10)
            if result.session_id and not attached_session_id and new_session:
                on_session_id(result.session_id)
            _journal_start(result.session_id or attached_session_id)
            if result.model:
                model_lbl = f"{runtime.MODEL_LABEL_PREFIX}{result.model}"
                if model_lbl not in task.label_titles:
                    try:
                        runtime.BOARD.add_label(task_id, model_lbl, runtime.MODEL_LABEL_COLOR)
                        log.info("task %s: attached model label %s", task_id, model_lbl)
                    except Exception:
                        log.warning(
                            "task %s: attaching model label %s failed", task_id, model_lbl, exc_info=True
                        )

            parsed = parse_status_detail(result.text)
            reply, status = parsed.body, parsed.status
            status_quality = parsed.quality
            raw_status = parsed.raw_status
            used: list[str] = []
            sid = result.session_id or attached_session_id or session_id or ""
            if sid:
                try:
                    used = runtime.AGENT.extract_skills_used(sid, runtime.LOGS_DIR, task_id=task.id)
                except Exception:
                    used = []
            if used:
                reply += skills_footer(used)
            if sid:
                _maybe_rotate_session(task_id, sid, journal_run_id)
            if plan_only and status != "DONE":
                status = "NEEDS_INPUT"
            if result.is_error:
                provider_error = True
                status = "NEEDS_INPUT"
            # The retry is the last attempt: if it also stopped mid-flow, publish
            # it as-is but say so, so the user never reads it as a final report.
            if not plan_only and not provider_error and _is_interim_turn(result.text):
                status = "NEEDS_INPUT"
                reply += f"\n\n{INTERIM_WARNING}"
            if cred_errors:
                reply += "\n\n⚠️ Some granted access could not be provided:\n" + "\n".join(
                    f"- {e}" for e in cred_errors
                )
        except subprocess.TimeoutExpired:
            timed_out = True
            reply = f"⚠️ Timed out after {runtime.RUN_TIMEOUT // 60} minutes. Comment again to continue."
        except Exception as e:
            log.exception("task %s failed", task_id)
            reply = f"⚠️ Bridge error: `{e}`"

        # A cancel observed after the provider returns (or raised) is consumed
        # here: one marker reply, the journal event, routing, and the flag clear.
        if _handle_cancel():
            return

        if runtime.FORCE.is_set():
            status = "NEEDS_INPUT"
            reply = (
                "⚠️ _Interrupted: the bridge was stopped during this run. Work in the workspace "
                "was preserved. Comment to continue._"
            )

        # Capture the agent's own VERIFICATION block against the bridge-computed
        # tree hash. This happens before the git footer is appended so the
        # receipt is bound to the tree the agent actually tested. Only a
        # trustworthy turn is recorded: a provider error, timeout, forced stop,
        # or non-DONE status means the reported checks cannot be evidence.
        if (
            cwd is not None
            and not provider_error
            and not timed_out
            and not runtime.FORCE.is_set()
            and status == "DONE"
        ):
            try:
                captured = verification.capture(reply, cwd)
                if captured is not None:
                    verification.save(
                        runtime.VERIFICATION_DIR, task_id, captured, secret=runtime.SECRET
                    )
            except Exception:  # noqa: BLE001 - receipts must never break a run
                log.warning(
                    "task %s: capturing verification receipt failed", task_id, exc_info=True
                )

        # A `BRANCH:` directive names the worktree branch. The line is always
        # stripped from a trustworthy reply (the prompt unit is injected for every
        # plan turn, including scratch/in-place ones where no branch exists), and
        # the rename is applied before the git footer (and, later, the auto-gh
        # reason) reads the branch name, so every consumer reports the new name.
        # An approved plan on a placeholder branch falls back to the card-title
        # slug. A failed rename never breaks the run.
        if cwd is not None and not provider_error and not timed_out:
            reply, branch_slug = extract_branch_directive(reply)
            explicit = bool(branch_slug)
            worktree_ctx = bool(repo_ctx) and repo_ctx.get("mode") == runtime.WORKTREE_LABEL
            if worktree_ctx:
                if not branch_slug and plan_approved:
                    try:
                        is_placeholder = task_model.is_placeholder_branch(
                            _live_branch(cwd, repo_ctx), task.id
                        )
                    except Exception:  # noqa: BLE001 - rename detection must never break a run
                        log.warning(
                            "task %s: checking the placeholder branch failed",
                            task_id,
                            exc_info=True,
                        )
                        is_placeholder = False
                    if is_placeholder:
                        branch_slug = task_model._slug(task.title)
                if branch_slug:
                    try:
                        rename = workspace.rename_task_branch(task, cwd, repo_ctx, branch_slug)
                    except Exception as e:  # noqa: BLE001 - rename must never break a run
                        log.warning("task %s: renaming the branch failed", task_id, exc_info=True)
                        rename = {
                            "ok": False,
                            "changed": False,
                            "reason": str(e) or type(e).__name__,
                        }
                    if rename.get("ok"):
                        if rename.get("changed"):
                            new_branch = str(rename.get("branch") or branch_slug)
                            changed_repos = list(rename.get("changed_repos") or [])
                            if journal_run_id:
                                try:
                                    run_events.append(
                                        journal_run_id,
                                        "branch.renamed",
                                        old=rename.get("old"),
                                        new=new_branch,
                                        repos=changed_repos,
                                    )
                                except Exception:  # noqa: BLE001 - telemetry must never break a run
                                    log.warning(
                                        "task %s: appending the branch rename to the run journal failed",
                                        task_id,
                                        exc_info=True,
                                    )
                            if repo_ctx.get("multi_repo") and len(changed_repos) > 1:
                                branch_notice = (
                                    f"🌿 Branch renamed to `{new_branch}` in "
                                    f"{len(changed_repos)} repos."
                                )
                            else:
                                branch_notice = f"🌿 Branch renamed to `{new_branch}`."
                        else:
                            # Idempotent re-emission (a plan revision naming the
                            # same branch again): nothing changed, so stay quiet.
                            log.info(
                                "task %s: branch already `%s`",
                                task_id,
                                rename.get("branch") or branch_slug,
                            )
                    elif explicit:
                        reason = str(rename.get("reason") or "unknown error").strip()
                        branch_notice = f"⚠️ Branch not renamed: {reason}."
                    else:
                        log.info(
                            "task %s: keeping the placeholder branch (%s)",
                            task_id,
                            rename.get("reason"),
                        )

        if cwd is not None:
            if repo_ctx and repo_ctx.get("multi_repo"):
                sub_parts: list[str] = []
                for r in repo_ctx.get("repos") or []:
                    wt = r["worktree"]
                    br = workspace.git(wt, "rev-parse", "--abbrev-ref", "HEAD") or r["branch"]
                    if br:
                        live_branches.append(br)
                    hd = workspace.git(wt, "rev-parse", "--short", "HEAD")
                    status_lines = workspace.git(wt, "status", "--porcelain")
                    dirty = bool(status_lines)
                    # The footer still flags any change (untracked included);
                    # only the DONE gate ignores untracked artifacts.
                    dirty_worktree = dirty_worktree or _tracked_dirty_lines(status_lines)
                    if plan_only:
                        head_full = workspace.git(wt, "rev-parse", "HEAD")
                        key = str(r.get("name") or wt)
                        if head_full and plan_head_before.get(key) != head_full:
                            plan_heads_changed = True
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
                if branch:
                    live_branches.append(branch)
                head = workspace.git(cwd, "rev-parse", "--short", "HEAD")
                status_lines = workspace.git(cwd, "status", "--porcelain")
                dirty = bool(status_lines)
                # Gate signal: tracked modifications only (untracked artifacts
                # such as screenshots are deliverables, not unfinished work).
                dirty_worktree = _tracked_dirty_lines(status_lines)
                if plan_only:
                    head_full = workspace.git(cwd, "rev-parse", "HEAD")
                    key = str(repo_ctx.get("name") or cwd.name)
                    if head_full and plan_head_before.get(key) != head_full:
                        plan_heads_changed = True
                parts = [f"repo `{repo_ctx['name']}`", f"branch `{branch}`"]
                if head:
                    parts.append(f"HEAD `{head}`")
                if dirty:
                    parts.append("uncommitted changes present")
                git_footer = " · ".join(parts)
            elif plan_only:
                # A plan turn must never commit: report tracked edits instead and
                # leave the changes in the workspace for review.
                status_lines = workspace.git(cwd, "status", "--porcelain")
                dirty_worktree = _tracked_dirty_lines(status_lines)
                head_full = workspace.git(cwd, "rev-parse", "HEAD")
                if head_full and plan_head_before.get(str(cwd.name)) != head_full:
                    plan_heads_changed = True
            else:
                commit = workspace.commit_run(cwd, f"run: {prompt.splitlines()[0][:72]}")
                if commit:
                    git_footer = f"commit `{commit}`"

        # A plan turn that touched tracked files was rejected, not accepted: the
        # changes stay for review and the user must decide. Publishing from a
        # protected branch (`main`/`master`/`trunk`) is likewise refused. Neither
        # overrides a provider failure, timeout, or forced stop, which already
        # speak for themselves.
        if not provider_error and not timed_out and not runtime.FORCE.is_set():
            if plan_only and (dirty_worktree or plan_heads_changed):
                status = "NEEDS_INPUT"
                guard_notices.append(
                    "🚧 Plan turn changed tracked files; review before implementing."
                )
            protected = sorted(
                {b for b in live_branches if workspace.is_protected_branch(b)}
            )
            if protected:
                status = "NEEDS_INPUT"
                guard_notices.append(
                    "🚧 Worktree is on protected branch "
                    + ", ".join(f"`{b}`" for b in protected)
                    + "; refusing to publish."
                )
    finally:
        try:
            if not journal_run_id:
                _journal_start(attached_session_id or task_id)
            if "reply" in locals() and reply and contains_mermaid_fence(reply):
                log.warning(
                    "task %s: report contains a mermaid fence; inline SVG is required",
                    task_id,
                )
                if journal_run_id:
                    try:
                        run_events.append(
                            journal_run_id,
                            "report_warning",
                            message="report contains a mermaid fence; inline SVG is required",
                        )
                    except Exception:  # noqa: BLE001 - telemetry must never break the run
                        log.warning(
                            "task %s: appending report warning to run journal failed",
                            task_id,
                            exc_info=True,
                        )
            if journal_run_id:
                model = getattr(result, "model", None) if "result" in locals() else None
                summary = None
                if "reply" in locals() and reply:
                    try:
                        summary = run_events.clean_run_label(first_paragraph(reply), 160) or None
                    except Exception:  # noqa: BLE001 - summary is optional telemetry
                        summary = None
                run_events.finish_run(
                    journal_run_id,
                    status,
                    model=model,
                    git_footer=git_footer,
                    summary=summary,
                )
        except Exception:  # noqa: BLE001 - never change run outcome for telemetry
            log.warning("task %s: finishing run journal failed", task_id, exc_info=True)
        runtime.RUN_SLOTS.release()
        # One-run grants (e.g. write access) are dropped once the run is over.
        # Declared, not available: a tool whose `check` now fails must still lose
        # its grant.
        one_run = {
            kind
            for kind, tool in declared_access_tools(runtime.ENV).items()
            if getattr(tool, "one_run", False)
        }
        runtime.BOARD.remove_labels(
            runtime.BOARD.get_task(task_id),
            lambda t: t.startswith(task_model.ACCESS_PREFIX)
            and t[len(task_model.ACCESS_PREFIX):].partition(":")[0] in one_run,
        )

    if runtime.FORCE.is_set():
        if git_footer:
            reply += f"\n\n*{git_footer}*"
        runtime.BOARD.publish(task_id, placeholder.id, reply)
        kanban.move_to(task, runtime.BUCKET_NEEDS_ACTION)
        log.info("task %s: interrupted by forced stop (%s)", task_id, git_footer)
        return

    requested: list[str] = []
    access_footer = ""
    access_reason = ""
    errors: list[str] = []
    m = ACCESS_REQUEST_RE.search(reply)
    if m:
        items, errors = approvals.parse_access_items(m.group(1))
        # Read the reason against the unmodified reply: the marker offset points
        # at the line the prompt contract puts the "why" on.
        access_reason = _access_reason(reply, m)
        reply = ACCESS_REQUEST_RE.sub("", reply).rstrip()
        if items:
            status = "NEEDS_INPUT"
            requested = items
            access_requested = True
            access_footer += approvals.access_request_block(
                task_id, placeholder.id, items, reason=access_reason
            )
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
    uploaded_atts: list[dict] = []
    attach_footer = ""
    if attach_specs and cwd is not None:
        uploaded_names: list[str] = []
        attach_errors: list[str] = []
        eff_sid = attached_session_id or session_id
        for raw_path, disp_name in attach_specs:
            resolved, err = agent_output.resolve_attachable_path(
                raw_path,
                cwd,
                session_id=eff_sid,
                agent_cwd=agent_cwd,
                max_bytes=runtime.MAX_ATTACHMENT_BYTES,
            )
            if err or resolved is None:
                attach_errors.append(err or f"`{raw_path}`: invalid")
                continue
            try:
                att = runtime.BOARD.upload_attachment(task_id, resolved, name=disp_name)
                if att:
                    uploaded_names.append(att.name)
                    uploaded_atts.append(
                        {
                            "name": att.name,
                            "url": att.url,
                            "is_image": att.is_image,
                            "mime": att.mime_type,
                        }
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
    questions_parsed = bool(questions)
    notification_summary = re.sub(
        r"^\s*TL;DR\s*:?\s*", "", first_paragraph(reply), flags=re.I
    )
    if status == "NEEDS_INPUT" and not questions and not access_footer:
        log.warning("task %s: NEEDS_INPUT report has no parsed QUESTIONS block", task_id)
    # Execution mode is mandatory and never changes; the phase describes which
    # stage this particular run represented.
    mode_label = "plan-first"
    phase = "plan" if plan_only else ("implement" if plan_approved else "follow-up")
    report_url = ""

    # Retire live subagent tracking before routing: a DONE card whose only open
    # non-reserved rows are gone should still reach Pending, even when manual
    # Follow-ups remain open (those keep it in Need Action, but must not leave
    # stale subagent rows behind).
    if status == "DONE":
        try:
            if not runtime.BOARD.open_checklist_items(
                task_id, exclude_lists={SUBTASK_LIST_NAME, FOLLOWUPS_LIST_NAME}
            ):
                runtime.BOARD.complete_checklists(task_id, {SUBTASK_LIST_NAME})
        except Exception:
            log.warning("task %s: completing Subagents & Tasks checklist failed", task_id, exc_info=True)

    open_items: list[str] = []
    followups: list[str] = []
    try:
        open_items = list(runtime.BOARD.open_checklist_items(task_id))
    except Exception:
        checklist_unreadable = True
        log.warning("task %s: reading checklist items failed", task_id, exc_info=True)
    if open_items:
        try:
            non_followup = set(
                runtime.BOARD.open_checklist_items(
                    task_id, exclude_lists={FOLLOWUPS_LIST_NAME}
                )
            )
        except Exception:
            log.warning("task %s: reading Follow-ups checklist failed", task_id, exc_info=True)
            non_followup = set(open_items)
        followups = [name for name in open_items if name not in non_followup]

    # Discover PR links once, from both the reply and the repo branches, then
    # persist them so the report, the console, and the reconcile loop agree.
    links: list[dict] = []
    pr_errors: list[str] = []
    try:
        links, pr_errors = pr_links.collect_pr_links(
            task_id,
            repo_ctx,
            cwd,
            reply,
            started_at=run_started_at,
            env=run_env,
        )
    except Exception as exc:  # noqa: BLE001 - PR discovery is best effort
        log.warning("task %s: collecting PR links failed", task_id, exc_info=True)
        pr_errors = [f"{type(exc).__name__}: {exc}"]

    pr_sync: dict[str, object] = {}
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        pr_links.save_pr_link_state(
            task_id,
            links,
            last_checked_at=checked_at,
            last_error="; ".join(pr_errors) or None,
        )
        pr_sync = {
            "last_checked_at": checked_at,
            "last_error": "; ".join(pr_errors) or None,
        }
    except Exception:
        log.warning("task %s: persisting PR links failed", task_id, exc_info=True)
        pr_sync = {"last_error": "; ".join(pr_errors) or "failed to persist PR link state"}

    # The bridge owns the canonical merge Follow-up: normalise every agent merge
    # wording into one `Merge PR #N` item per link and tick it once the PR is
    # merged. Other Follow-ups (restart/deploy/visual checks) are untouched.
    try:
        pr_known = pr_links.merge_links(links, pr_links.load_pr_links(task_id))
    except Exception:
        log.warning("task %s: reading persisted PR links failed", task_id, exc_info=True)
        pr_known = list(links)
    pr_present = bool(pr_known)
    if pr_known:
        try:
            canonical: list[tuple[str, bool]] = []
            for link in pr_known:
                number = link.get("number")
                if number in (None, ""):
                    parsed = pr_links.parse_pr_url(str(link.get("url") or ""))
                    number = parsed.get("number") if parsed else None
                if number in (None, ""):
                    # No number means no canonical item, so never check off the
                    # agent's merge wording (the merge step would disappear).
                    continue
                canonical.append(
                    (
                        f"Merge PR #{number}",
                        str(link.get("state") or "").lower() == "merged",
                    )
                )
            if canonical:
                merged_items = [name for name in followups if _is_merge_followup(name)]
                if merged_items:
                    runtime.BOARD.sync_checklist(
                        task_id,
                        FOLLOWUPS_LIST_NAME,
                        [(name, True) for name in merged_items],
                        replace=False,
                    )
                runtime.BOARD.sync_checklist(
                    task_id, FOLLOWUPS_LIST_NAME, canonical, replace=False
                )
                open_items = list(runtime.BOARD.open_checklist_items(task_id))
                non_followup = set(
                    runtime.BOARD.open_checklist_items(
                        task_id, exclude_lists={FOLLOWUPS_LIST_NAME}
                    )
                )
                followups = [name for name in open_items if name not in non_followup]
        except Exception:
            log.warning(
                "task %s: normalizing merge Follow-ups failed", task_id, exc_info=True
            )

    # Commits ahead of the base are needed by both the auto-gh request and the
    # never-pushed DONE gate, so compute them once even when auto-gh is skipped.
    commits_total: int | None = None
    if repo_ctx and cwd is not None and not plan_only:
        try:
            if repo_ctx.get("multi_repo"):
                known_ahead = [
                    count
                    for r in repo_ctx.get("repos") or []
                    if (count := workspace.commits_ahead(r.get("worktree"), r.get("base_ref")))
                    is not None
                ]
                commits_total = sum(known_ahead) if known_ahead else None
            else:
                commits_total = workspace.commits_ahead(cwd, repo_ctx.get("base_ref"))
        except Exception:
            commits_total = None
            log.warning("task %s: counting commits ahead failed", task_id, exc_info=True)

    # Auto-request the PR tool (the declared tool with `opens_pr = true`) when a
    # finished implementation run has unpushed commits and no PR, so the user
    # does not have to ask for the access block. Bounded to one automatic
    # request per card; this never grants anything.
    if not access_requested and not plan_only and status == "DONE" and repo_ctx:
        try:
            pr_kind = approvals.pr_access_tool(runtime.ENV)
        except Exception:
            pr_kind = None

        if pr_kind:
            prior_known = True
            prior_request = False
            try:
                prior_request = approvals.has_prior_access_request(
                    runtime.BOARD.get_comments(task_id),
                    pr_kind,
                    is_from_bot=runtime.BOARD.is_from_bot,
                )
            except Exception:
                # Without the comment history we cannot promise "once per card", so
                # skip rather than risk a duplicate request.
                prior_known = False
                log.warning(
                    "task %s: reading comments for prior access requests failed",
                    task_id,
                    exc_info=True,
                )

            if prior_known:
                auto_reason = approvals.auto_pr_access_reason(
                    pr_kind,
                    status=status,
                    plan_only=plan_only,
                    has_repo=True,
                    commits_ahead=commits_total,
                    pr_present=pr_present,
                    granted=granted,
                    available=True,
                    prior_request=prior_request,
                    branch=repo_ctx.get("branch"),
                )
                if auto_reason:
                    status = "NEEDS_INPUT"
                    requested = [pr_kind]
                    access_requested = True
                    access_reason = auto_reason
                    access_footer += approvals.access_request_block(
                        task_id, placeholder.id, [pr_kind], reason=auto_reason
                    )
                    log.info(
                        "task %s: auto-requested %s access (%s)",
                        task_id,
                        pr_kind,
                        auto_reason,
                    )

    # Bridge-side DONE gate facts: commits that only exist locally (a merge of
    # `origin/main`, local fixups) and uncommitted edits to *tracked* files mean
    # the work is not actually delivered, even when the agent reports DONE.
    # Untracked artifacts (screenshots, generated output) are deliverables, not
    # unfinished work. Multi-repo workdirs
    # sum every sub-repo that has a resolvable upstream, so one sub-repo with
    # unpushed commits blocks the clean finish; `None` means "unknown" (branch
    # never pushed, no `origin/<branch>`, or git failed) and never blocks.
    # Plan-only runs are exempt: they make no production changes.
    unpushed_commits: int | None = None
    if repo_ctx and cwd is not None and not plan_only:
        try:
            if repo_ctx.get("multi_repo"):
                counts = [
                    workspace.unpushed_commits(r.get("worktree"), r.get("branch"))
                    for r in repo_ctx.get("repos") or []
                ]
                known = [count for count in counts if count is not None]
                unpushed_commits = sum(known) if known else None
            else:
                unpushed_commits = workspace.unpushed_commits(
                    cwd, repo_ctx.get("branch")
                )
        except Exception:  # noqa: BLE001 - a git hiccup must never break routing
            log.warning(
                "task %s: counting unpushed commits failed", task_id, exc_info=True
            )
            unpushed_commits = None
    # A DONE branch that was never pushed has no remote ref, so the unpushed
    # count is `None` ("unknown") and would otherwise look finished. Commits
    # ahead plus no PR means the work is not on the remote; an already-issued
    # access request owns the next step, so do not duplicate its notice.
    if (
        status == "DONE"
        and not plan_only
        and repo_ctx is not None
        and not access_requested
        and (commits_total or 0) > 0
        and not pr_present
        and unpushed_commits is None
    ):
        status = "NEEDS_INPUT"
        guard_notices.append(
            f"🚧 Not finished yet: {commits_total} commit(s) not pushed and no PR; "
            "push and open the PR."
        )
    finish_gate_blocked = (
        status == "DONE"
        and repo_ctx is not None
        and not plan_only
        and not open_items
        and ((unpushed_commits or 0) > 0 or dirty_worktree)
    )

    decision = routing.decide_target_column(
        routing.RunSignals(
            status=status,
            status_quality=status_quality,
            raw_status=raw_status,
            provider_error=provider_error,
            timed_out=timed_out,
            forced_stop=runtime.FORCE.is_set(),
            access_requested=access_requested,
            questions_parsed=questions_parsed,
            checklist_unreadable=checklist_unreadable,
            open_checklist_items=tuple(open_items),
            followup_items=tuple(followups),
            pr_present=pr_present,
            unpushed_commits=unpushed_commits,
            dirty_worktree=dirty_worktree,
        )
    )

    try:
        report_payload = {
            "task_id": task_id,
            "comment_id": placeholder.id,
            "title": task.title,
            "status": status,
            "mode": mode_label,
            "phase": phase,
            "agent_name": runtime.AGENT.name,
            "model": getattr(result, "model", "") if result is not None else "",
            "git_footer": git_footer,
            "raw_markdown": reply,
            "questions": questions,
            "attachments": uploaded_atts,
            "pr_links": links,
            "pr_sync": pr_sync,
            "followups": followups,
            "requested_access": requested,
            "access_reason": access_reason,
        }
        if errors:
            report_payload["access_errors"] = errors
        save_report(runtime.REPORTS_DIR, report_payload)
        report_url = report_link(approvals.APPROVAL_BASE, runtime.SECRET, task_id, placeholder.id)
    except Exception:
        log.exception("task %s: saving report failed", task_id)

    if report_url:
        board_reply = format_board_summary(
            reply,
            questions,
            report_url,
            status,
            pr_links=links,
            followups=followups,
        )
    else:
        # No report link: the fallback comment still carries the canonical block.
        board_reply = reply
        extras = format_extras_block(links, followups)
        if extras:
            board_reply = (
                f"{board_reply.rstrip()}\n\n{extras}"
                if board_reply.strip()
                else extras
            )
    if access_footer:
        board_reply += access_footer
    if plan_only and status != "DONE" and not guard_notices and not reply.startswith("⚠️"):
        board_reply += approvals.proceed_block(task_id, placeholder.id)
    if attach_footer:
        board_reply += attach_footer
    if branch_notice:
        board_reply += f"\n\n{branch_notice}"
    if git_footer:
        board_reply += f"\n\n*{git_footer}*"
    # Keep fences balanced so appended footers aren't swallowed into an open code block.
    board_reply = ensure_balanced_fences(board_reply)

    # Fold checklist notices into the canonical comment. Posting them as a new
    # comment would make the just-published report link look superseded
    # (link_still_open treats any newer non-PR comment as closing it).
    followup_set = set(followups)
    notices: list[str] = []
    if decision.column != routing.COLUMN_PENDING and status == "DONE" and open_items:
        listing = "\n".join(
            f"- [ ] {name}" + (" _(Follow-ups)_" if name in followup_set else "")
            for name in open_items
        )
        notices.append(
            f"⏸️ Card stays in Need Action: {len(open_items)} checklist item(s) still open:\n"
            f"{listing}\n\nFinish them (or check them off) and comment to resume."
        )
    if decision.column != routing.COLUMN_PENDING and checklist_unreadable:
        notices.append(
            "⚠️ Checklist items could not be read; keeping this card in Need Action "
            "so Follow-ups are not missed."
        )
    if finish_gate_blocked:
        # One sentence: the precise reason from routing, so the user knows the
        # run reported DONE but the branch/remote is not actually finished.
        notices.append(f"🚧 Not finished yet: {decision.reason}.")
    notices.extend(guard_notices)
    if notices:
        # Balance first, then append: ensure_balanced_fences only closes a
        # dangling fence at the very end, so appending afterwards keeps the
        # notice outside any code block.
        board_reply = ensure_balanced_fences(
            board_reply.rstrip() + "\n\n" + "\n\n".join(notices)
        )
    runtime.BOARD.publish(task_id, placeholder.id, board_reply)
    reply = board_reply

    if links:
        try:
            pr_links.save_pr_links(
                task_id, [{**link, "announced": True} for link in links]
            )
        except Exception:
            log.warning("task %s: marking PR links announced failed", task_id, exc_info=True)

    if decision.column == routing.COLUMN_PENDING:
        # Never auto-move to Done: finished runs land in the review column
        # (main renamed Pending -> Need Action; BUCKET_PENDING aliases it).
        if not kanban.move_to(task, runtime.BUCKET_PENDING):
            kanban.move_to(task, runtime.BUCKET_NEEDS_ACTION)
        notifications.notify(task, f"✅ {runtime.AGENT.name} ready in Need Action", notification_summary)
    else:
        if status == "DONE" and open_items:
            kanban.move_to(task, runtime.BUCKET_NEEDS_ACTION)
            notifications.notify(
                task,
                f"⏸️ {runtime.AGENT.name} reported DONE with {len(open_items)} open checklist item(s)",
                notification_summary,
            )
        else:
            kanban.move_to(task, runtime.BUCKET_NEEDS_ACTION)
            if requested:
                notifications.notify(
                    task,
                    f"🔐 {runtime.AGENT.name} needs access: " + ", ".join(requested),
                    notification_summary,
                    [
                        ("✅ Approve", approvals.access_link(task_id, placeholder.id, "approve", requested)),
                        ("❌ Deny", approvals.access_link(task_id, placeholder.id, "deny", requested)),
                    ],
                )
            elif reply.startswith("⚠️"):
                notifications.notify(task, f"⚠️ {runtime.AGENT.name} run failed", notification_summary)
            elif finish_gate_blocked:
                notifications.notify(
                    task,
                    f"⏳ {runtime.AGENT.name} reported DONE with work still unpushed",
                    notification_summary,
                )
            else:
                notifications.notify(task, f"❓ {runtime.AGENT.name} needs your input", notification_summary)

    log.info(
        "task %s: finished, status %s -> %s (%s; %s)",
        task_id,
        status,
        decision.column,
        decision.reason,
        git_footer,
    )
