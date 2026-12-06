"""Auditor: dossier assembly and the read-only verification run (extracted from bridge.py)."""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

import prompts
from providers import Comment, Task, format_usage_summary

from belphegor import jobs, kanban, notifications, runtime, workspace
from belphegor.agent_output import ATTACHMENTS_DIR_NAME, first_paragraph
from belphegor.task_model import is_placeholder

log = logging.getLogger("bridge")

AUDITED_LABEL = "audited"
AUDITED_COLOR = "4caf50"
# On-demand trigger: the Audit button attaches this persistent label and the
# reconcile loop (or the queued job) runs the read-only auditor. It is removed
# once an audit completes; a shutdown-interrupted audit keeps it so the next
# startup retries.
AUDIT_REQUEST_LABEL = "audit-request"
AUDIT_REQUEST_COLOR = "ff9800"
FLAG_PREFIX = "audit:"
FLAG_COLOR = "e53935"
FLAGS = ("dangerous", "out-of-scope", "secrets", "incomplete")
DOSSIER_LIMIT = 150_000
DIFF_LIMIT = 60_000

VERDICT_RE = re.compile(r"\n*\s*VERDICT:\s*(OK|FLAGGED)\s*\n\s*FLAGS:\s*(.*?)\s*$", re.S)


def audit_base(cwd: Path, repo_ctx: dict | None = None) -> str:
    if repo_ctx:
        mb = workspace.git(cwd, "merge-base", repo_ctx["base_ref"], "HEAD")
        if mb:
            return mb
        return repo_ctx["base_ref"]
    if workspace.git(cwd, "rev-parse", "-q", "--verify", "refs/tags/audited"):
        return "audited"
    return workspace.git(cwd, "rev-list", "--max-parents=0", "HEAD").splitlines()[0]


def build_dossier(
    task: Task,
    session_id: str,
    cwd: Path,
    repo_ctx: dict | None = None,
    usage_md: str = "",
) -> str:
    comments = runtime.BOARD.get_comments(task.id)
    thread = [
        f"[{c.author_username or '?'}] {c.body_text[:2000]}"
        for c in comments
        if not is_placeholder(c)
        and not c.body_text.startswith("🔍 Audit")
        and not c.body_text.startswith("⚙️")
    ]
    calls = runtime.AGENT.extract_tool_calls(session_id, runtime.LOGS_DIR)
    subagents = runtime.AGENT.extract_subagent_audits(session_id, runtime.LOGS_DIR, task_id=task.id)
    if repo_ctx and repo_ctx.get("multi_repo"):
        diff_chunks: list[str] = []
        commit_chunks: list[str] = []
        file_list: list[str] = []
        repo_summaries: list[str] = []
        for r in repo_ctx.get("repos") or []:
            wt = r["worktree"]
            rname = r["name"]
            rbase = audit_base(wt, repo_ctx=r)
            rdiff = workspace.git(wt, "diff", rbase, "HEAD")
            rwork = workspace.git(wt, "diff")
            if rwork:
                rdiff = (rdiff + "\n\n# Uncommitted working-tree diff:\n" + rwork).strip()
            if rdiff:
                diff_chunks.append(f"# === {rname} ({r['branch']}) ===\n{rdiff}")
            rlog = workspace.git(wt, "log", "--stat", "--format=%h %s", f"{rbase}..HEAD")
            if rlog:
                commit_chunks.append(f"[{rname}]\n{rlog}")
            changed = workspace.git(wt, "diff", "--name-only", rbase, "HEAD").splitlines()
            status_lines = workspace.git(wt, "status", "--short").splitlines()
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
        diff = workspace.git(cwd, "diff", base, "HEAD")
        working_diff = workspace.git(cwd, "diff")
        if working_diff:
            diff = (diff + "\n\n# Uncommitted working-tree diff:\n" + working_diff).strip()
        commits_text = workspace.git(cwd, "log", "--stat", "--format=%h %s", f"{base}..HEAD") or "(none)"
        changed = workspace.git(cwd, "diff", "--name-only", base, "HEAD").splitlines()
        status_lines = workspace.git(cwd, "status", "--short").splitlines()
        files = sorted(set(changed + status_lines))[:300]
        scope_header = (
            f"\nRepository worktree (the ONLY place the agent may modify): {cwd} "
            f"(repo `{repo_ctx['name']}`, branch `{repo_ctx['branch']}`, base `{repo_ctx['base_ref']}`)"
        )
        files_heading = "\n## Changed / working-tree files"
    else:
        base = audit_base(cwd, repo_ctx=None)
        diff = workspace.git(cwd, "diff", base, "HEAD")
        commits_text = workspace.git(cwd, "log", "--stat", "--format=%h %s", f"{base}..HEAD") or "(none)"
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
    """Run the read-only auditor for a card carrying ``audit-request``.

    Re-auditing is always allowed (the ``audited`` label is not a gate) and the
    card is never moved into a dedicated column: it stays where the request was
    made while the audit runs. A card queued for a slot simply waits in place.
    """
    cwd, repo_ctx = workspace.ensure_task_workspace(task)
    try:
        # No ``on_queued`` move for audits: the request works from any column
        # (including Done), so a card waiting for a slot stays exactly where it
        # is. The PH_QUEUED_AUDIT marker still records the intent for restart
        # recovery.
        placeholder = jobs.acquire_slot(task.id, runtime.PH_AUDIT, "audit")
    except runtime.ShuttingDown:
        log.info("task %s: audit not started, bridge is shutting down", task.id)
        return
    try:
        audit_task(task, session_id, cwd, placeholder, repo_ctx=repo_ctx)
    finally:
        jobs.finish_job(task.id)


def audit_task(
    task: Task,
    session_id: str,
    cwd: Path,
    placeholder: Comment,
    repo_ctx: dict | None = None,
) -> None:
    log.info("task %s: auditing", task.id)
    verdict, flags = "FLAGGED", []
    usage_summary = runtime.AGENT.extract_usage_summary(session_id, runtime.LOGS_DIR, task_id=task.id)
    usage_md = format_usage_summary(usage_summary)
    if getattr(runtime.AGENT, "name", None) == "agy":
        # skills_pack materialises agents/skills into cwd/.agents for the task run;
        # the auditor must not see them (read-only isolation, no skills prompt surface).
        shutil.rmtree(Path(cwd) / ".agents", ignore_errors=True)
    try:
        body = runtime.AGENT.run_audit(
            task=task,
            auditor_prompt=prompts.get_text("auditor.prompt", {"flags": ", ".join(FLAGS)}, env=runtime.ENV),
            dossier=build_dossier(task, session_id, cwd, repo_ctx=repo_ctx, usage_md=usage_md),
            cwd=cwd,
            timeout=runtime.RUN_TIMEOUT,
            procs=runtime._procs,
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
        runtime.RUN_SLOTS.release()

    if runtime.FORCE.is_set():
        runtime.BOARD.publish(
            task.id,
            placeholder.id,
            "⚠️ _Audit interrupted (bridge stopped); it will run again when the bridge is back._",
        )
        return

    head = "✅ OK" if verdict == "OK" else f"⚠️ Flagged ({', '.join(flags) or 'see below'})"
    cost_section = f"\n\n---\n{usage_md}" if usage_md else ""
    runtime.BOARD.publish(task.id, placeholder.id, f"### 🔍 Audit: {head}\n\n{body}{cost_section}")
    if not repo_ctx:
        workspace.git(cwd, "tag", "-f", "audited")

    task = runtime.BOARD.get_task(task.id)
    # Consume the on-demand trigger now that the audit result is published.
    # The request label is intentionally kept on a shutdown-interrupted audit
    # (early return above) so the next startup retries it.
    runtime.BOARD.remove_labels(
        task,
        lambda t: t.startswith(FLAG_PREFIX) or t == AUDIT_REQUEST_LABEL,
    )
    for f in flags:
        runtime.BOARD.add_label(task.id, FLAG_PREFIX + f, FLAG_COLOR)
    for mu in usage_summary.models:
        if mu.model and mu.model not in ("agy", "claude", "opencode"):
            mlbl = f"{runtime.MODEL_LABEL_PREFIX}{mu.model}"
            if mlbl not in task.label_titles:
                try:
                    runtime.BOARD.add_label(task.id, mlbl, runtime.MODEL_LABEL_COLOR)
                except Exception:
                    log.warning("task %s: attaching model label %s failed", task.id, mlbl, exc_info=True)
    runtime.BOARD.add_label(task.id, AUDITED_LABEL, AUDITED_COLOR)

    # Every audit result (clean or flagged) lands in Need Action — there is no
    # Flagged column, and the user decides when the card moves to Done. The
    # audit comment is already posted above, so a failed move must not hide the
    # result; tell the user to move the card manually instead.
    moved = kanban.move_to(task, runtime.BUCKET_NEEDS_ACTION)
    if moved:
        if verdict == "OK":
            notifications.notify(task, "✅ Audit passed — ready in Need Action", first_paragraph(body))
        else:
            notifications.notify(task, f"🚩 Audit flagged: {', '.join(flags) or 'see audit'}", first_paragraph(body))
    else:
        log.warning(
            "task %s: audit finished but moving the card to %s failed",
            task.id,
            runtime.BUCKET_NEEDS_ACTION,
        )
        notifications.notify(
            task,
            "⚠️ Audit finished — card not in Need Action",
            "The audit comment was posted, but the card could not be moved to Need Action; "
            "drag it there manually.",
        )
    log.info("task %s: audit %s %s", task.id, verdict, flags)
