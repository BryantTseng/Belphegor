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

from kb_agent import approvals, jobs, runtime, task_model, workspace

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
    """Make a new card's visible labels match its effective mode.

    Default cards get `plan-first` + `orchestrator`; explicit `direct` keeps
    `orchestrator` on; `just-do-it` drops both and adds `direct` (+ `worktree`
    when a repo is resolvable).
    """
    task = runtime.BOARD.get_task(task.id)
    low = {l.strip().lower() for l in task.label_titles}
    if _is_orchestrator(task):
        if runtime.ORCHESTRATOR_LABEL.lower() not in low:
            runtime.BOARD.add_label(
                task.id, runtime.ORCHESTRATOR_LABEL, LABEL_COLORS[runtime.ORCHESTRATOR_LABEL]
            )
    else:
        runtime.BOARD.remove_labels(
            task, lambda t: t.strip().lower() == runtime.ORCHESTRATOR_LABEL.lower()
        )
    if _execution_mode_of(task) == runtime.DIRECT_LABEL:
        runtime.BOARD.remove_labels(
            task, lambda t: t.strip().lower() == runtime.PLAN_FIRST_LABEL.lower()
        )
        if runtime.DIRECT_LABEL not in low:
            runtime.BOARD.add_label(task.id, runtime.DIRECT_LABEL, LABEL_COLORS[runtime.DIRECT_LABEL])
    elif runtime.PLAN_FIRST_LABEL.lower() not in low:
        runtime.BOARD.add_label(
            task.id, runtime.PLAN_FIRST_LABEL, LABEL_COLORS[runtime.PLAN_FIRST_LABEL]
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
    """Parse intake keywords from user comments on a new card; returns non-config comments."""
    repos = workspace.discover_repos()
    remaining: list[str] = []
    chosen_repo, _ = workspace.resolve_repo(task)
    chosen_ws = workspace.workspace_mode_of(task)
    chosen_mode = _execution_mode_of(task)
    chosen_orch = _is_orchestrator(task)
    just_do_it = False
    changed = False

    for text in pending:
        tokens = [t.strip("`,.;:()[]").lower() for t in re.split(r"\s+", text.strip()) if t.strip()]
        recognized = 0
        for idx, tok in enumerate(tokens):
            # Execution-mode keywords are only honored as the first token, so
            # prose ("plan it, then implement …") can't flip the chosen mode.
            is_first = idx == 0
            if tok == runtime.SCRATCH_LABEL:
                chosen_ws, chosen_repo, recognized = runtime.SCRATCH_LABEL, None, recognized + 1
            elif tok == runtime.WORKTREE_LABEL:
                chosen_ws, recognized = runtime.WORKTREE_LABEL, recognized + 1
            elif is_first and tok in (runtime.JUST_DO_IT_LABEL.lower(), "jdi"):
                just_do_it, chosen_mode, chosen_orch, recognized = (
                    True,
                    runtime.DIRECT_LABEL,
                    False,
                    recognized + 1,
                )
            elif is_first and tok in (runtime.PLAN_FIRST_LABEL.lower(), "plan", "plan-only", "spec"):
                chosen_mode, recognized = runtime.PLAN_FIRST_LABEL, recognized + 1
            elif is_first and tok in (runtime.DIRECT_LABEL.lower(), "implement", "code", "now"):
                chosen_mode, recognized = runtime.DIRECT_LABEL, recognized + 1
            elif tok in (runtime.ORCHESTRATOR_LABEL.lower(), "orch", "coordinator"):
                chosen_orch, recognized = True, recognized + 1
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
        if just_do_it:
            chosen_ws = runtime.WORKTREE_LABEL if chosen_repo else runtime.SCRATCH_LABEL
            runtime.BOARD.add_label(
                task.id, runtime.JUST_DO_IT_LABEL, LABEL_COLORS[runtime.JUST_DO_IT_LABEL]
            )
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
        mode_low = chosen_mode.lower() if isinstance(chosen_mode, str) else chosen_mode
        if mode_low in (runtime.PLAN_FIRST_LABEL.lower(), runtime.DIRECT_LABEL.lower()):
            other_m = (
                runtime.DIRECT_LABEL
                if mode_low == runtime.PLAN_FIRST_LABEL.lower()
                else runtime.PLAN_FIRST_LABEL
            )
            # Add the chosen mode first so a failed add leaves the previous mode
            # intact; only swap away the old label once the new one is attached.
            try:
                runtime.BOARD.add_label(task.id, chosen_mode, LABEL_COLORS[chosen_mode])
            except Exception:
                log.warning(
                    "task %s: adding %s label on intake reply failed; keeping %s",
                    task.id,
                    chosen_mode,
                    other_m,
                    exc_info=True,
                )
            else:
                runtime.BOARD.remove_labels(
                    task, lambda t: t.strip().lower() == other_m.lower()
                )
        if chosen_orch:
            runtime.BOARD.add_label(
                task.id, runtime.ORCHESTRATOR_LABEL, LABEL_COLORS[runtime.ORCHESTRATOR_LABEL]
            )
        else:
            runtime.BOARD.remove_labels(
                task, lambda t: t.strip().lower() == runtime.ORCHESTRATOR_LABEL.lower()
            )
        log.info(
            "task %s: applied intake reply (repo=%s ws=%s mode=%s orchestrator=%s)",
            task.id,
            chosen_repo,
            chosen_ws,
            chosen_mode,
            chosen_orch,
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
            '<fieldset style="border:1px solid #3c4359;border-radius:8px;padding:.8rem 1rem;margin-bottom:1rem">'
            "<legend>Repository</legend>"
            '<select id="repo" name="repo" style="width:100%;padding:.45rem;border-radius:6px;background:#11141c;color:#e6e6e6;border:1px solid #3c4359">'
            + "".join(repo_opts)
            + "</select>"
            '<input id="custom_path" name="custom_path" placeholder="Or custom git repo path (optional)" '
            'style="width:100%;box-sizing:border-box;margin-top:.55rem;padding:.45rem;border-radius:6px;background:#11141c;color:#e6e6e6;border:1px solid #3c4359">'
            "</fieldset>"
            f'<p><small><code>{html.escape(runtime.PLAN_FIRST_LABEL)}</code> + <code>{html.escape(runtime.ORCHESTRATOR_LABEL)}</code> run by default. '
            f'Attach <code>{html.escape(runtime.JUST_DO_IT_LABEL)}</code> to the card for <code>{html.escape(runtime.DIRECT_LABEL)}</code> with no orchestrator.</small></p>'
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
