"""Pre-run intake: visible label defaults and the setup form (extracted from bridge.py)."""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
import re
import urllib.parse
from pathlib import Path

import prompts
from providers import Comment, Task

from belphegor import approvals, jobs, runtime, task_model, workspace

log = logging.getLogger("bridge")

LABEL_COLORS = {
    runtime.WORKTREE_LABEL: "4f7cff",
    runtime.INPLACE_LABEL: "fb8c00",
    runtime.SCRATCH_LABEL: "9e9e9e",
    runtime.PLAN_FIRST_LABEL: "fbc02d",
    runtime.DIRECT_LABEL: "43a047",
    runtime.ORCHESTRATOR_LABEL: "7e57c2",
    runtime.JUST_DO_IT_LABEL: "ad1457",
}


def _session_of(task: Task) -> str | None:
    return task_model.session_of(task, agent_name=runtime.AGENT.name)


def _has_intake_comment(comments: list[Comment]) -> Comment | None:
    return task_model.has_intake_comment(
        comments, is_from_bot=runtime.BOARD.is_from_bot, intake_head=runtime.INTAKE_HEAD
    )


def _execution_mode_of(task: Task) -> str:
    return task_model.execution_mode_of(
        task,
        current_bucket=lambda: runtime.BOARD.current_bucket(task),
        plan_first_label=runtime.PLAN_FIRST_LABEL,
        direct_label=runtime.DIRECT_LABEL,
        just_do_it_label=runtime.JUST_DO_IT_LABEL,
        planning_bucket=runtime.BUCKET_PLANNING,
    )


def _is_orchestrator(task: Task) -> bool:
    return task_model.is_orchestrator(
        task,
        orchestrator_label=runtime.ORCHESTRATOR_LABEL,
        just_do_it_label=runtime.JUST_DO_IT_LABEL,
    )


def reconcile_default_labels(task: Task) -> Task:
    """Ensure every card carries the mandatory ``plan-first`` + ``orchestrator`` labels.

    Execution mode and orchestration are no longer optional: every card runs
    plan-first and orchestrated. Historical ``direct``/``just-do-it`` labels are
    left in place (never removed here) but no longer change behavior. A
    ``just-do-it`` card still gets the ``worktree`` hint when a repo resolves.
    """
    task = runtime.BOARD.get_task(task.id)
    low = {l.strip().lower() for l in task.label_titles}
    if runtime.PLAN_FIRST_LABEL.lower() not in low:
        runtime.BOARD.add_label(
            task.id, runtime.PLAN_FIRST_LABEL, LABEL_COLORS[runtime.PLAN_FIRST_LABEL]
        )
    if runtime.ORCHESTRATOR_LABEL.lower() not in low:
        runtime.BOARD.add_label(
            task.id, runtime.ORCHESTRATOR_LABEL, LABEL_COLORS[runtime.ORCHESTRATOR_LABEL]
        )
    if (
        runtime.JUST_DO_IT_LABEL.lower() in low
        and runtime.WORKTREE_LABEL not in low
        and workspace.workspace_mode_of(task) == runtime.WORKTREE_LABEL
    ):
        runtime.BOARD.add_label(task.id, runtime.WORKTREE_LABEL, LABEL_COLORS[runtime.WORKTREE_LABEL])
    return runtime.BOARD.get_task(task.id)


def sign_setup(task_id: str) -> str:
    return hmac.new(runtime.SECRET.encode(), f"setup|{task_id}".encode(), hashlib.sha256).hexdigest()[:32]


def setup_link(task_id: str) -> str:
    q = urllib.parse.urlencode({"t": task_id, "s": sign_setup(task_id)})
    return f"{approvals.APPROVAL_BASE}/setup?{q}"


def intake_comment_text(task: Task) -> str:
    board_name = (task.project_name or "").strip()
    target_hint = ""
    if board_name:
        workdirs = workspace.discover_workdirs()
        bkey = board_name.lower()
        if bkey in workdirs:
            subs = workdirs[bkey]
            if len(subs) == 1:
                target_hint = f"- **Board Target:** `{board_name}` → repo `{bkey}` (`worktree`)\n"
            else:
                names = ", ".join(f"`{n}`" for n, _ in subs)
                target_hint = f"- **Board Target:** `{board_name}` → workdir `{bkey}` ({names}, `worktree`)\n"
        else:
            target_hint = f"- **Board Target:** `{board_name}` → standalone `scratch` folder\n"
    repos = sorted(workspace.discover_repos())
    repo_examples = ", ".join(f"`{r}`" for r in repos[:6]) or "`<repo>`"
    if len(repos) > 6:
        repo_examples += f" (+{len(repos) - 6} more)"
    body = prompts.render(
        "intake.body",
        {
            "agent": runtime.AGENT.name,
            "setup_link": setup_link(task.id),
            "target_hint": target_hint,
            "plan_label": runtime.PLAN_FIRST_LABEL,
            "orchestrator_label": runtime.ORCHESTRATOR_LABEL,
            "just_do_it_label": runtime.JUST_DO_IT_LABEL,
            "direct_label": runtime.DIRECT_LABEL,
            "repo_examples": repo_examples,
        },
        env=runtime.ENV,
    )
    return f"### {runtime.INTAKE_HEAD}\n\n" + body


def apply_intake_selection(
    task: Task,
    repo_choice: str,
    custom_path: str,
) -> str:
    """Apply the chosen target (repo worktree or scratch) plus default mode labels."""
    repos = workspace.discover_repos()
    runtime.BOARD.remove_labels(
        task,
        lambda t: t.strip().lower()
        in (
            runtime.WORKTREE_LABEL,
            runtime.INPLACE_LABEL,
            runtime.SCRATCH_LABEL,
        )
        or t.strip().lower().startswith(runtime.REPO_LABEL_PREFIX),
    )

    custom_path = (custom_path or "").strip()
    repo_choice = (repo_choice or "").strip().lower()

    if custom_path:
        p = Path(custom_path).expanduser().resolve()
        if not (p.is_dir() and (p / ".git").exists()):
            raise ValueError(f"Custom path is not a git repository: {custom_path}")
        # Use short name if it lives in discover_repos, else full path
        matched = next((k for k, v in repos.items() if v == p), None)
        label_val = matched if matched else str(p)
        runtime.BOARD.add_label(task.id, f"{runtime.REPO_LABEL_PREFIX}{label_val}", "1e88e5")
        runtime.BOARD.add_label(task.id, runtime.WORKTREE_LABEL, LABEL_COLORS[runtime.WORKTREE_LABEL])
        ws_desc = f"{p.name} ({runtime.WORKTREE_LABEL})"
    elif not repo_choice or repo_choice == runtime.SCRATCH_LABEL:
        runtime.BOARD.add_label(task.id, runtime.SCRATCH_LABEL, LABEL_COLORS[runtime.SCRATCH_LABEL])
        ws_desc = "scratch"
    else:
        if repo_choice not in repos:
            raise ValueError(f"Unknown repository: {repo_choice!r}")
        runtime.BOARD.add_label(task.id, f"{runtime.REPO_LABEL_PREFIX}{repo_choice}", "1e88e5")
        runtime.BOARD.add_label(task.id, runtime.WORKTREE_LABEL, LABEL_COLORS[runtime.WORKTREE_LABEL])
        ws_desc = f"{repo_choice} ({runtime.WORKTREE_LABEL})"

    task = reconcile_default_labels(task)
    mode = _execution_mode_of(task)
    orch = f" · {runtime.ORCHESTRATOR_LABEL}" if _is_orchestrator(task) else ""
    return f"{ws_desc} · {mode}{orch}"


def apply_intake_reply(task: Task, pending: list[str]) -> list[str]:
    """Parse repo/workspace intake keywords; returns non-config comments.

    Execution mode and orchestration are not configurable: every card always runs
    plan-first + orchestrated. Mode/orchestrator tokens are therefore ignored
    (never applied as labels); only the target repo/workspace is parsed here.
    """
    repos = workspace.discover_repos()
    remaining: list[str] = []
    chosen_repo, _ = workspace.resolve_repo(task)
    chosen_ws = workspace.workspace_mode_of(task)
    changed = False

    for text in pending:
        tokens = [t.strip("`,.;:()[]").lower() for t in re.split(r"\s+", text.strip()) if t.strip()]
        recognized = 0
        for tok in tokens:
            if tok == runtime.SCRATCH_LABEL:
                chosen_ws, chosen_repo, recognized = runtime.SCRATCH_LABEL, None, recognized + 1
            elif tok == runtime.WORKTREE_LABEL:
                chosen_ws, recognized = runtime.WORKTREE_LABEL, recognized + 1
            elif (
                tok.startswith(runtime.REPO_LABEL_PREFIX)
                and tok[len(runtime.REPO_LABEL_PREFIX):] in repos
            ):
                chosen_repo = tok[len(runtime.REPO_LABEL_PREFIX):]
                recognized += 1
            elif tok in repos:
                chosen_repo = tok
                recognized += 1
        if recognized > 0:
            changed = True
            if recognized < len(tokens):
                remaining.append(text)
        else:
            remaining.append(text)

    if changed:
        if chosen_ws == runtime.SCRATCH_LABEL:
            runtime.BOARD.remove_labels(
                task,
                lambda t: t.strip().lower() in (runtime.WORKTREE_LABEL, runtime.INPLACE_LABEL)
                or t.strip().lower().startswith(runtime.REPO_LABEL_PREFIX),
            )
            runtime.BOARD.add_label(task.id, runtime.SCRATCH_LABEL, LABEL_COLORS[runtime.SCRATCH_LABEL])
        else:
            if chosen_repo:
                runtime.BOARD.remove_labels(
                    task,
                    lambda t: t.strip().lower() == runtime.SCRATCH_LABEL
                    or (
                        t.strip().lower().startswith(runtime.REPO_LABEL_PREFIX)
                        and t.strip().lower() != f"{runtime.REPO_LABEL_PREFIX}{chosen_repo}"
                    ),
                )
                runtime.BOARD.add_label(task.id, f"{runtime.REPO_LABEL_PREFIX}{chosen_repo}", "1e88e5")
            if chosen_ws in (runtime.WORKTREE_LABEL, runtime.INPLACE_LABEL):
                other = (
                    runtime.INPLACE_LABEL
                    if chosen_ws == runtime.WORKTREE_LABEL
                    else runtime.WORKTREE_LABEL
                )
                runtime.BOARD.remove_labels(
                    task, lambda t: t.strip().lower() in (other, runtime.SCRATCH_LABEL)
                )
                runtime.BOARD.add_label(task.id, chosen_ws, LABEL_COLORS[chosen_ws])
        log.info(
            "task %s: applied intake reply (repo=%s ws=%s)",
            task.id,
            chosen_repo,
            chosen_ws,
        )
    return remaining


def _guess_repo_from_text(task: Task, repos: dict[str, Path]) -> str | None:
    haystack = f"{task.title}\n{task.description_text}".lower()
    for rname in sorted(repos):
        if re.search(rf"\b{re.escape(rname)}\b", haystack):
            return rname
    return None


def handle_setup_click(method: str, query: str, post_body: bytes = b"") -> tuple[int, str]:
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    task_id = q.get("t", "")
    if not task_id or not hmac.compare_digest(q.get("s", ""), sign_setup(task_id)):
        return 403, approvals.access_page("Invalid link", "<p>This setup link's signature doesn't match.</p>")

    back = f'<p><a href="{runtime.BOARD.task_url(task_id)}">Back to the card</a></p>'
    task = runtime.BOARD.get_task(task_id)
    if _session_of(task) is not None:
        return 409, approvals.access_page(
            "Already started", "<p>This card already has an active session.</p>" + back
        )

    if method == "GET":
        repos = workspace.discover_repos()
        cur_repo, _ = workspace.resolve_repo(task)
        cur_ws = workspace.workspace_mode_of(task)

        if cur_ws == runtime.SCRATCH_LABEL:
            default_repo = ""
        elif cur_repo:
            default_repo = cur_repo
        else:
            default_repo = _guess_repo_from_text(task, repos) or ""

        repo_opts = [
            f'<option value=""{" selected" if not default_repo else ""}>None — new standalone scratch folder</option>'
        ]
        for rname, rpath in sorted(repos.items()):
            sel = " selected" if rname == default_repo else ""
            repo_opts.append(
                f'<option value="{html.escape(rname)}"{sel}>{html.escape(rname)} ({html.escape(str(rpath))})</option>'
            )

        body = (
            f"<p><strong>{html.escape(task.title)}</strong></p>"
            '<form method="post">'
            '<fieldset>'
            "<legend>Repository</legend>"
            '<select id="repo" name="repo" class="access-select">'
            + "".join(repo_opts)
            + "</select>"
            '<input id="custom_path" name="custom_path" class="access-input" '
            'placeholder="Or custom git repo path (optional)">'
            "</fieldset>"
            f'<p class="access-note">Every card always runs <code>{html.escape(runtime.PLAN_FIRST_LABEL)}</code> + <code>{html.escape(runtime.ORCHESTRATOR_LABEL)}</code>. '
            "There is no direct/just-do-it opt-out; comment to approve the plan and unlock implementation.</p>"
            + f'<button type="submit">Save &amp; Start {html.escape(runtime.AGENT.name.capitalize())}</button>'
            "</form>"
            + back
        )
        return 200, approvals.access_page(f"Configure card #{task.index or task.id}", body)

    form = {k: v[0] for k, v in urllib.parse.parse_qs(post_body.decode("utf-8", "replace")).items()}
    try:
        summary = apply_intake_selection(
            task,
            form.get("repo", ""),
            form.get("custom_path", ""),
        )
    except ValueError as e:
        return 400, approvals.access_page(
            "Invalid selection", f"<p>{html.escape(str(e))}</p>" + back
        )

    intake_c = _has_intake_comment(runtime.BOARD.get_comments(task_id))
    if intake_c:
        try:
            runtime.BOARD.edit_comment(task_id, intake_c.id, f"⚙️ _Configured: `{summary}` — starting run…_")
        except Exception:
            pass
    jobs.enqueue(task_id)
    return 200, approvals.access_page(
        f"Configured: {summary}",
        f"<p>{html.escape(runtime.AGENT.name.capitalize())} is starting now. Returning to card…</p>" + back,
        auto_close_url=runtime.BOARD.task_url(task_id),
    )
