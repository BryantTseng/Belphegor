"""Agent/task prompt assembly (extracted from bridge.py).

Canonical implementations live here so tests can patch ``prompt_build.*`` (for
example ``load_access_tools``). ``bridge`` re-exports the public names for
backwards compatibility and calls this module internally.
"""

from __future__ import annotations

from pathlib import Path

import prompts
import skills_pack
from providers import Task, parse_model_list
from tools import load_access_tools

from belphegor import run_events, runtime, task_model, workspace
from belphegor.agent_output import ATTACHMENTS_DIR_NAME


def subagent_tool_hint(agent_name: str | None, reviewer_model: str | None = None) -> str:
    name = (agent_name or "").strip().lower()
    if name == "claude":
        return (
            "the `Agent` tool (issue independent `Agent` calls together to run children "
            "in parallel; use the read-only `reviewer` subagent for review)"
        )
    if name == "agy":
        hint = (
            "`swarm` or `invoke_subagent` (fan out with `swarm ... n` or an "
            "`invoke_subagent` list to run children in parallel"
        )
        models = parse_model_list(reviewer_model)
        if models:
            hint += f"; for the reviewer subagent, pass `model: {models[0]}`"
        hint += ")"
        return hint
    if name == "opencode":
        return (
            "the `subagent` tool (issue multiple `subagent` calls in one message to run "
            "children in parallel; use the read-only `reviewer` subagent for review; "
            "`general` / `explore` for implementation and research)"
        )
    return "your provider's subagent/task tool"


STEER_HEADER = "⏹ The user interrupted the previous turn to say:"
STEER_FOOTER = (
    "Treat this as the current instruction and re-validate your last step if it "
    "was cut off mid-tool-call."
)


def steer_block(steer: list[str] | None) -> str:
    """Render queued interrupt-with-message text as a prompt preamble.

    Every steering entry is one instruction from the user; multi-line entries are
    bulleted line by line so the block stays readable. Returns ``""`` when there
    is nothing to steer.
    """
    lines: list[str] = []
    for raw in steer or ():
        for line in str(raw or "").splitlines():
            text = line.strip()
            if text:
                lines.append(f"- {text}")
    if not lines:
        return ""
    return "\n".join([STEER_HEADER, *lines, STEER_FOOTER])


def build_task_prompt(
    task: Task,
    pending: list[str],
    *,
    resume: bool = False,
    steer: list[str] | None = None,
) -> str:
    header = prompts.render(
        "task.header",
        {"title": task.title, "description": task.description_text},
        env=runtime.ENV,
    ).strip()
    comments = ""
    if pending:
        comments = prompts.render(
            "task.comments", {"comments": "\n\n".join(pending)}, env=runtime.ENV
        )
    steering = steer_block(steer)
    if resume:
        # A resume turn normally carries only new comments; steering text from an
        # interrupted turn goes first so it outranks whatever came before.
        parts = [part for part in (steering, comments) if part]
        return "\n\n".join(parts)
    # New-session safety net: a steer can (rarely) arrive before any session
    # exists, so it must still reach the agent ahead of the pending comments.
    parts = [part for part in (header, steering, comments) if part]
    return "\n\n".join(parts)


def system_prompt(
    task: Task,
    granted: list[str],
    cwd: Path,
    repo_ctx: dict | None = None,
    plan_only: bool = False,
    agent_cwd: Path | None = None,
    orchestrator: bool = False,
    phase: str | None = None,
    resume: bool = False,
) -> str:
    view_cwd = agent_cwd or cwd
    tools = load_access_tools(runtime.ENV)
    parts = [prompts.render("system.identity", {"task_id": task.id}, env=runtime.ENV)]

    if repo_ctx:
        if repo_ctx.get("multi_repo"):
            sub_desc = ", ".join(
                f"`{r['name']}` (branch `{r['branch']}`, base `{r['base_ref']}`)"
                for r in repo_ctx.get("repos") or []
            )
            loc_line = (
                f"You are working inside multi-repo workspace `{repo_ctx['name']}` at `{view_cwd}` "
                f"containing `{repo_ctx['mode']}` repositories: {sub_desc}. "
                "Make commits inside each modified repository subdirectory rather than the parent folder. "
            )
        elif repo_ctx.get("mode") == runtime.INPLACE_LABEL:
            loc_line = (
                f"You are working **in-place** inside repository `{repo_ctx['name']}` at `{view_cwd}` "
                f"(current branch: `{repo_ctx['branch']}`). Do NOT discard unrelated uncommitted user "
                "changes; create or switch to a feature branch before making commits. "
            )
        else:
            loc_line = (
                f"You are working inside an isolated `git worktree` of repository `{repo_ctx['name']}` "
                f"at `{view_cwd}` on feature branch `{repo_ctx['branch']}` (branched from `{repo_ctx['base_ref']}`). "
            )
        repo_part = prompts.render("system.workspace", {"location": loc_line}, env=runtime.ENV)
        hints = "".join(f"- {t.workflow_hint}\n" for t in tools.values() if t.workflow_hint).rstrip("\n")
        if hints:
            repo_part += "\n" + hints
        if plan_only:
            # Plan turns have no commit/push contract, but still need the
            # "what your final comment must contain" bullet.
            repo_part += "\n" + prompts.render("system.plan_summary", env=runtime.ENV)
        else:
            repo_part += "\n" + prompts.get_text("system.repo_summary", env=runtime.ENV)
        parts.append(repo_part)
    else:
        parts.append(prompts.render("system.standalone", {"view_cwd": str(view_cwd)}, env=runtime.ENV))

    max_turns = getattr(runtime.AGENT, "max_turns", None)
    turns_note = f" and at most {max_turns} agent turns" if max_turns else ""
    parts.append(
        prompts.render(
            "system.limits",
            {"timeout_minutes": max(1, runtime.RUN_TIMEOUT // 60), "turns_note": turns_note},
            env=runtime.ENV,
        )
    )

    # The QUESTIONS grammar sits right before the first unit that mentions it so
    # the format is adjacent to the instruction instead of ~190 lines later.
    parts.append(prompts.render("system.questions", env=runtime.ENV))

    if plan_only:
        parts.append(prompts.get_text("system.plan_first", env=runtime.ENV))

    agent = runtime.AGENT
    agent_name = getattr(agent, "name", None) or runtime.AGENT_NAME
    phase = phase or ("plan" if plan_only else "implement")
    pack = skills_pack.resolve(runtime.ENV) if skills_pack.enabled(runtime.ENV) else None
    if orchestrator:
        parts.append(
            prompts.render(
                "system.orchestrator",
                {
                    "subagent_hint": subagent_tool_hint(
                        agent_name, runtime.ENV.get("BELPHEGOR_REVIEWER_MODEL")
                    )
                },
                env=runtime.ENV,
            )
        )

    if pack is not None:
        # The full SKILL.md body is loaded on demand through the provider's
        # `skill` tool; only the router and the phase pointer are sent, on every
        # turn (fresh or resume) and in every phase.
        parts.append(
            skills_pack.prompt_block(pack, agent_name, phase, inline_body=False)
        )

    if tools:
        access_text = prompts.render(
            "system.access_request",
            {"access_items": ", ".join(t.describe() for t in tools.values())},
            env=runtime.ENV,
        )
    else:
        access_text = prompts.get_text("system.access_none", env=runtime.ENV)
    granted_text = prompts.render(
        "system.access_granted", {"granted": ", ".join(granted) or "none"}, env=runtime.ENV
    )
    parts.append(granted_text + "\n" + access_text)

    parts.append(prompts.get_text("system.checklist", env=runtime.ENV))

    parts.append(
        prompts.render(
            "system.attachments",
            {"attachments_dir": str(view_cwd / ATTACHMENTS_DIR_NAME)},
            env=runtime.ENV,
        )
    )

    parts.append(prompts.get_text("system.report", env=runtime.ENV))

    extra = prompts.get_card_extra(task.id, env=runtime.ENV).strip()
    if extra:
        parts.append(prompts.render("system.card_extra", {"extra": extra}, env=runtime.ENV))

    parts.append(prompts.get_text("system.status", env=runtime.ENV))
    return "\n\n".join(parts)


def preview_prompts(card_id: str | None = None) -> dict:
    """Assemble the exact prompts a run would receive, without sending anything.

    With a ``card_id`` the live card and its pending user comments are used; with
    no card a synthetic example task is previewed (no board lookups). The result
    models a **new-session** prompt only — resume runs receive just new comments,
    and inbound attachments / container workdir mapping are not previewed. The
    workspace is derived read-only via :func:`preview_workspace`.
    """
    notes: list[str] = []
    if card_id:
        task = runtime.BOARD.get_task(str(card_id))
        comments = runtime.BOARD.get_comments(str(card_id))
        # Match what a *new* session receives; resume runs get only new comments.
        pending = task_model.pending_user_comments(comments, is_from_bot=runtime.BOARD.is_from_bot)
        task_prompt = build_task_prompt(task, pending)
        plan_only = task_model.is_plan_first(
            task, approved=run_events.has_approved_plan(task.id)
        )
        orchestrator = task_model.is_orchestrator(task)
    else:
        task = Task(id="123", title="Example task", description_text="Example description")
        task_prompt = build_task_prompt(task, [])
        # No card/board lookup: use synthetic defaults instead of current_bucket().
        plan_only = False
        orchestrator = True
        notes.append(
            "Synthetic example task: plan-first is off, orchestrator is on, and no "
            "card/board lookups were made."
        )

    cwd, repo_ctx, ws_warning = workspace.preview_workspace(task)
    if ws_warning:
        notes.append(ws_warning)
    notes.append(
        "Preview shows a new-session prompt; resume runs receive only new pending "
        "comments. Inbound attachments and container workdir mapping are not included."
    )

    phase = "plan" if plan_only else "implement"
    system_prompt_text = system_prompt(
        task,
        task_model.granted_access(task),
        cwd,
        repo_ctx=repo_ctx,
        plan_only=plan_only,
        orchestrator=orchestrator,
        phase=phase,
    )

    if runtime.AGENT.name in ("opencode", "agy"):
        wrapped = (
            f"<bridge_instructions>\n{system_prompt_text}\n</bridge_instructions>\n\n{task_prompt}"
        )
    elif runtime.AGENT.name == "claude":
        wrapped = (
            "[claude --append-system-prompt]\n"
            f"{system_prompt_text}\n\n"
            "[claude -p prompt]\n"
            f"{task_prompt}"
        )
    else:
        wrapped = f"{system_prompt_text}\n\n{task_prompt}"

    return {
        "system_prompt": system_prompt_text,
        "task_prompt": task_prompt,
        "card_extra": prompts.get_card_extra(task.id, env=runtime.ENV),
        "provider": runtime.AGENT.name,
        "wrapped_prompt": wrapped,
        "card_id": task.id,
        "card_title": task.title,
        "warning": " ".join(notes) if notes else None,
    }
