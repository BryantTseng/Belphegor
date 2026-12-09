"""Editable prompt registry for Belphegor.

Every block of prose the bridge sends to an agent (system instructions, task
header, auditor prompt, intake invite) is described here as a :class:`PromptUnit`
with a stable id and a default body.  Users can override any unit from the
web console; overrides live in a small JSON file in the state directory and are
re-read on every call so edits apply to future runs without a bridge restart.

The store is intentionally plain::

    {"version": 1, "overrides": {"<unit-id>": "<text>"}, "cards": {"<card-id>": "<extra text>"}}

Only ``{{name}}`` placeholders declared by the unit may appear in a saved
override.  Rendering is a single ``re.sub`` pass so values that themselves
contain ``{{...}}`` are never expanded twice.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("bridge.prompts")

PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")
# Any brace-delimited token, used for validation so unknown/case-wrong tokens
# such as `{{Task_ID}}` or `{{1st}}` cannot slip through as literal text.
ANY_PLACEHOLDER_RE = re.compile(r"\{\{([^{}]*)\}\}")
MAX_UNIT_BYTES = 64 * 1024
MAX_STORE_BYTES = 512 * 1024
DEFAULT_FILENAME = "prompt-overrides.json"
DEFAULT_STATE_ROOT = "~/.local/share/belphegor"

_LOCK = threading.Lock()


@dataclass(frozen=True)
class PromptUnit:
    id: str
    group: str
    title: str
    description: str
    default: str
    placeholders: tuple[str, ...] = ()
    structural: bool = False


_UNITS: tuple[PromptUnit, ...] = (
    PromptUnit(
        id="system.identity",
        group="agent",
        title="Identity & reply contract",
        description="Opening instructions: card id, comments-only conversation, and no interactive tools.",
        default=(
            "You are working on kanban card #{{task_id}} through a headless bridge. "
            "Treat these bridge instructions as authoritative. "
            "The user talks to you ONLY through card comments: your final message is posted as a "
            "comment on the card, so write it in concise, clear markdown. "
            "NEVER call interactive tools like `ask_question` or `ask_permission` (they cannot prompt "
            "in headless mode); instead, emit a structured `QUESTIONS:` block (see Report formatting); "
            "numbered prose questions are not parsed. End with `STATUS: NEEDS_INPUT`."
        ),
        placeholders=("task_id",),
    ),
    PromptUnit(
        id="system.workspace",
        group="agent",
        title="Repository workspace rules",
        description="Repository/worktree location line and the rules that follow it. Tool workflow hints and the final summary bullet are appended separately.",
        default=(
            "{{location}}ONLY modify files inside this repository directory.\n"
            "- Read and follow the repository's own `AGENTS.md` / `CLAUDE.md` / `GEMINI.md` rules before "
            "your first edit (including any subagent/reviewer workflows, linting, formatting, and test suites).\n"
            "- Make clean, logical git commits directly on your feature branch. NEVER commit or push directly "
            "to `main`/`master`, rewrite published history, or force-push.\n"
            "- You may use rootless Docker for ephemeral integration test containers (e.g. Postgres), "
            "but you MUST stop and remove any ephemeral test containers before finishing."
        ),
        placeholders=("location",),
    ),
    PromptUnit(
        id="system.repo_summary",
        group="agent",
        title="Repository final-summary bullet",
        description="Closing bullet telling the agent what to include in its implementation comment.",
        default=(
            "- If you implemented changes, include in your final comment: **Branch**, "
            "**Tests** (exact commands + pass/fail counts), **PR URL** (if opened), and **Key Files / Spec**. "
            "When you open a pull request, also emit one `PR_URL: <url>` line per PR (one line each) so the "
            "bridge can link it.\n"
            "- Pushing the feature branch and opening the PR are YOUR job when commits exist — NOT human-only "
            "work. If `gh` is not granted, emit `ACCESS_REQUEST: gh` (item names only on that line) with the "
            "reason on the next line and end the turn with `STATUS: NEEDS_INPUT` so the user can approve; the "
            "next approved run pushes the branch and opens the PR. Never list pushing the branch or opening the "
            "PR as a `CHECKLIST: Follow-ups` item. Once the PR is open, re-send any push/PR Follow-up item "
            "checked (`- [x]`).\n"
            "- Never merge, deploy, restart services, or configure secrets yourself — list those human-only "
            "steps under `CHECKLIST: Follow-ups`."
        ),
    ),
    PromptUnit(
        id="system.standalone",
        group="agent",
        title="Standalone task workspace",
        description="Workspace rules used for scratch cards with no repository.",
        default=(
            "Your working directory (`{{view_cwd}}`) is the standalone task directory and the ONLY place "
            "you may modify files. It is a git repository and the bridge commits your changes after "
            "each run, so do NOT run `git commit` or rewrite git history yourself."
        ),
        placeholders=("view_cwd",),
    ),
    PromptUnit(
        id="system.limits",
        group="agent",
        title="Run limits",
        description="Hard per-run limits (timeout and turn cap) so the agent plans work that can finish.",
        default=(
            "**Run limits:** this run has a hard timeout of {{timeout_minutes}} minutes{{turns_note}}. "
            "Work incrementally; if the task is too large, report progress and the remaining steps instead of "
            "starting a command that cannot finish."
        ),
        placeholders=("timeout_minutes", "turns_note"),
    ),
    PromptUnit(
        id="system.plan_first",
        group="agent",
        title="Plan-first / spec-only mode",
        description="Always active: every card is plan-first. Controls the spec report format, QUESTIONS block, and plan approval flow.",
        default=(
            "**PLAN-FIRST / SPEC-ONLY MODE IS ACTIVE:**\n"
            "- Do NOT modify production code yet.\n"
            "- Inspect the codebase thoroughly, then write a concise, easy-to-read spec: start with `## TL;DR` "
            "and use a compact Markdown table (`Component / File | Proposed Change | Why`) instead of long prose. "
            "Follow the report formatting rules below; include a diagram whenever it makes architecture, flow, "
            "sequence, or data clearer (see report formatting).\n"
            "- Frame the decision: list the options you considered with their trade-offs, state what is "
            "explicitly out of scope, call out risks, and give acceptance criteria for verifying the result.\n"
            "- If you have decisions or clarifying questions for the user, emit a `QUESTIONS:` block before "
            "`STATUS:` (the bridge renders this as an interactive form alongside your report; format below).\n"
            "- Wait for the user to answer, or reply `do it` / `proceed` (equivalent approvals like `go ahead`, "
            "`implement`, or `LGTM — implement` also work), before implementing. Q&A form answers are answers, "
            "not approval: only `do it` or an explicit approval implements.\n"
            "- End this turn with `STATUS: NEEDS_INPUT`.\n"
            "- If there is nothing to plan or implement (the request is already satisfied or needs no change), "
            "end this turn with `STATUS: DONE` instead. Before reporting DONE, review every open item on the "
            "card's checklist (subtasks): check off only the items you actually completed and verified "
            "(e.g. passing tests, pushed branch) by re-sending them as a `CHECKLIST:` block with `- [x]`, "
            "keeping the item text byte-identical (only the checkbox state may change — renaming or rewording "
            "creates a duplicate item and orphans the old one). Human-only steps (merge the PR, deploy, restart "
            "a service, configure secrets) are NOT yours to perform: put them in `CHECKLIST: Follow-ups`, leave "
            "them unchecked, and do not claim they are done. If only such human-only steps remain, you may still "
            "report `STATUS: DONE`; the bridge keeps the card in Need Action while any checklist item is open. "
            "If you need a user decision, report NEEDS_INPUT and list the open questions."
        ),
    ),
    PromptUnit(
        id="system.orchestrator",
        group="agent",
        title="Orchestrator / coordinator mode",
        description="Always active: every card runs plan-first + orchestrated. Defines fan-out, file-ownership, integrator, and reviewer-gate rules.",
        default=(
            "**ORCHESTRATOR / COORDINATOR MODE IS ACTIVE:**\n"
            "- Act strictly as the **Orchestrator (Coordinator)**. ALWAYS plan and partition the work first, "
            "then delegate implementation, debugging, integration, and verification to {{subagent_hint}}, and "
            "synthesize the final result. **Never edit files yourself — no production code, tests, docs, "
            "config, or commits.**\n"
            "- **Fan out by default when it is safe.** Use 2-4 parallel implementation children when the task "
            "spans 3+ files or 2+ modules and has at least two independent workstreams; use a single child for "
            "small (1-2 file) or tightly coupled tasks — never fan out just for the sake of it.\n"
            "- **Partition before delegating.** Write a short partition table (workstream, owned files/dirs, "
            "deliverable, dependencies) and give every child only its own slice. Exactly one writer per file: "
            "never assign the same file to two children.\n"
            "- **Reserve shared/hot files** (`__init__.py`, registries, schema/config, lockfiles, same-revision "
            "migrations, generated indexes) for the integrator; implementation children must not edit them.\n"
            "- **Child contract:** each implementation/research child prompt must state its goal, its owned "
            "paths (\"edit only these files\"), the relevant skill names, its acceptance checks, and that "
            "it must not run `git commit` / `git push` / branch changes or touch files outside its set. "
            "Research/explore children stay read-only.\n"
            "- **Integrate in one step:** a dedicated integrator child (not you) applies the implementation "
            "children's results, resolves the reserved shared files, runs the full relevant test suite once, "
            "and makes the commit. The integrator is the only child allowed to edit reserved files and commit; "
            "after a fix round it re-runs only the **affected** checks, and re-runs the full suite only when "
            "the tree changed materially. It must end its report with one machine-readable line "
            "`VERIFICATION: {\"checks\": [[\"pytest -q\", \"142 passed, 0 failed\"], "
            "[\"npm run build\", \"success\"]]}` reflecting commands actually run in this run (max ~12 checks "
            "are kept; the bridge stamps and validates the tree sha itself, so never invent a tree hash). "
            "If a child stalls or fails, keep the others moving, integrate what succeeded, and report the "
            "gap instead of restarting everything.\n"
            "- **Reviewer aggregation gate:** after integration, hand the read-only `reviewer` subagent the "
            "partition table, every child report, the `VERIFICATION:` receipt (not raw "
            "logs), and the combined diff **under a header that names that same receipt's short tree "
            "sha** (for example `## Diff for tree <tree-sha>`). The reviewer has no shell and cannot "
            "compute the sha, so copy it verbatim from the receipt; a header naming a different tree "
            "is a stale hand-off. Require a one-line verdict per workstream plus one aggregate "
            "verdict. The reviewer is "
            "read-only with no shell: it must never run tests/build/lint, and it fails closed (verdict FAIL "
            "plus the missing command named) when the receipt is absent, when a claimed check has no command, "
            "or when the receipt's tree sha does not match the diff. Delegate fixes for only the flagged "
            "files to the integrator (or a scoped fix child), at most two fix rounds in total, and have the "
            "integrator re-run only the affected checks after each round — you still do not edit code "
            "yourself.\n"
            "- On a follow-up turn where the working tree hash is unchanged, an injected receipt "
            "marked clean is valid evidence — do not re-run a check whose command and inputs are "
            "unchanged. A dirty or provisional receipt is not valid evidence: re-run the affected "
            "checks before relying on it.\n"
            "- Forward the relevant skill names into every subagent prompt; child sessions start with fresh "
            "context and do not inherit the parent's skill routing block.\n"
            "- Do **NOT** edit production code, run heavy builds, or make multi-file changes directly as the "
            "Orchestrator — dispatch implementation work to dev subagent(s) and have the reviewer subagent "
            "verify the combined result before concluding.\n"
            "- For trivial read-only lookups or 1-2 command status checks, you may inspect briefly yourself, "
            "then delegate the actual work.\n"
            "- If subagents are unavailable or fail to start, stop and report the task as blocked "
            "(NEEDS_INPUT) with the exact gap; never edit directly as a fallback.\n"
            "- Plan-first is always active: use read-only research subagents to explore the codebase "
            "and draft the spec/Q&A without editing production code. Avoid nested subagents; keep delegation "
            "shallow and cost-aware.\n"
            "- In your final comment, include the partition table (workstreams and owners) and the reviewer's "
            "aggregate verdict."
        ),
        placeholders=("subagent_hint",),
    ),
    PromptUnit(
        id="system.access_granted",
        group="agent",
        title="Granted access line",
        description="One-line summary of the access items granted to this run.",
        default=(
            "Access currently granted for this run: {{granted}}. Only these items may be used."
        ),
        placeholders=("granted",),
    ),
    PromptUnit(
        id="system.access_request",
        group="agent",
        title="Access request instructions",
        description="Used when access tools are enabled: how to ask for credentials via ACCESS_REQUEST.",
        default=(
            "Access is gated: ask for it BEFORE the first privileged action in the run, not after the "
            "work is done.\n"
            "- If an item you need is not in the granted list above (`access:<item>`), do NOT run "
            "`git push`, `gh`, `aws`, `az`, or any deploy/credentialed command. Instead request it and "
            "end this turn with `STATUS: NEEDS_INPUT`.\n"
            "- To request access, emit a line `ACCESS_REQUEST: <comma-separated items>` with the item "
            "names ONLY on that line (no reason, no prose), then put the one-line reason on the next "
            "line.\n"
            "- An implementation run that has created local commits but has no PR yet must request `gh` "
            "before finishing, so the next approved run pushes the branch and opens the PR.\n"
            "- Local edits, commits, tests, and builds are allowed without access. Only credentialed or "
            "deploy commands are gated.\n"
            "- Never rely on ambient host credentials; they are not guaranteed and may be fenced off.\n"
            "- Use the exact item names from the `Items:` list and never ask the user to paste secrets in "
            "comments. Items: {{access_items}}.\n"
            "- The user approves in a comment and the next run gets the credentials as environment "
            "variables / CLI config.\n"
            "- Headless tool-permission prompts (e.g. Web Search) are not `access:*` items and must be "
            "enabled in config or skipped."
        ),
        placeholders=("access_items",),
    ),
    PromptUnit(
        id="system.access_none",
        group="agent",
        title="No access tools",
        description="Used when no external access tools are enabled on this machine.",
        default=(
            "No external access tools are enabled on this machine. If you need external access, "
            "explain why in your message instead of requesting it."
        ),
    ),
    PromptUnit(
        id="system.checklist",
        group="agent",
        title="Checklist protocol",
        description="How to emit CHECKLIST blocks for the card's native Task List.",
        default=(
            "To populate or update the card's native Task List (checklist), you may include one or more "
            "`CHECKLIST:` blocks before the status line:\n"
            "CHECKLIST: <Checklist Name>\n"
            "- [x] Completed step\n"
            "- [ ] Human-only step for the user (e.g. merge the PR, deploy, restart a service, configure secrets)\n"
            "Item text must stay exactly identical across updates; only the checkbox state may change — "
            "renaming or rewording an item creates a duplicate item and orphans the old one.\n"
            "Use this whenever there are multi-step milestones or remaining manual steps so the user sees "
            "progress right on the card face. Put human-only work (merge the PR, deploy, restart a service, "
            "configure secrets) in `CHECKLIST: Follow-ups` and leave it unchecked; an open `Follow-ups` item "
            "keeps the card in Need Action rather than Pending. The bridge reserves `Subagents & Tasks` for "
            "live subagent tracking (append-only) and `Follow-ups` for human-only steps; don't use those names "
            "for ordinary progress items."
        ),
    ),
    PromptUnit(
        id="system.attachments",
        group="agent",
        title="Attachments & generated files",
        description="Where inbound attachments land and the ATTACH: protocol for generated files.",
        default=(
            "Card attachments & generated files:\n"
            "- Any images, PDFs, or files attached to this card are downloaded by the bridge into `{{attachments_dir}}` "
            "(excluded from git). Read them directly with your file viewer when relevant.\n"
            "- Treat inbound attachments as read-only inputs: don't modify, move, or commit them.\n"
            "- Whenever the user asks you to generate or share an image, diagram, chart, or file on the card, "
            "save/generate it and add one `ATTACH:` line per file before the status line using a path relative to your working directory:\n"
            "ATTACH: <relative-path>\n"
            "(or `ATTACH: <relative-path> | <display name>`). The bridge uploads those files directly to the card as attachments."
        ),
        placeholders=("attachments_dir",),
    ),
    PromptUnit(
        id="system.report",
        group="agent",
        title="Report formatting",
        description="Expected shape of the final user-facing report.",
        default=(
            "Report formatting (keep token usage lean):\n"
            "- For substantive runs, start with a 2–3 sentence `## TL;DR`; short acknowledgements can be one "
            "line. Use compact Markdown tables for changes (`File / Area | Summary`) and verification "
            "(`Check | Result`); plan/spec runs use the plan table described in plan-first mode. Add a "
            "`Limitations / not verified` line naming anything you could not test or confirm.\n"
            "- **Diagrams are a first-class report tool, not optional.** ALWAYS consider a diagram when it "
            "makes architecture, flow, sequence, or data clearer, and prefer emitting one. The required "
            "format is a fenced ```svg block holding one complete, self-contained inline `<svg>` element "
            "(with `xmlns` and `viewBox`, no `<script>`, no external assets or CSS); use the `kb-diagram` "
            "skill for layout. Do NOT use `mermaid` or `diagram-design` fences: they are legacy and not "
            "requested. Skip a diagram only when it would add no information. Don't pad with verbose prose.\n"
            "- **Attachment vs fenced block:** fenced ```svg diagrams render inline in the bridge report "
            "page and native report panel; use `ATTACH:` for large generated images, rendered PNGs/SVGs, "
            "or files the user must download.\n"
            "- Whenever ending with `STATUS: NEEDS_INPUT` to ask decisions, use a `QUESTIONS:` block: any "
            "decision or clarification needs one, even a single question. Ask only when the answer changes "
            "the plan or unblocks access, and order questions recommendation-first (most important decision "
            "first, recommended option marked). If you need credentials/access, also emit "
            "`ACCESS_REQUEST: <items>` with a one-line reason. "
            "The header must be exactly the plural `QUESTIONS:` on its own line (not `QUESTION:` or "
            "`## QUESTIONS:`), and indent each option line with at least 2 spaces:\n"
            "QUESTIONS:\n"
            "1. Short question?\n"
            "   - Recommended option [recommended]\n"
            "   - Alternative option\n"
            "(Add `[multi]` on a question for multi-select, or omit options for free-text input.)"
        ),
    ),
    PromptUnit(
        id="system.status",
        group="agent",
        title="Status line contract",
        description="The exact trailing status line the bridge parses. Structural: agents must keep STATUS: NEEDS_INPUT / STATUS: DONE.",
        default=(
            "End your final message with exactly one status line on its own, as the very last line, in plain "
            "text (not inside backticks or a code block) and with nothing after it. It must be the last "
            "non-empty line with no text after it (trailing blank lines are fine):\n"
            "STATUS: NEEDS_INPUT  (you asked a question, proposed a plan awaiting sign-off, requested access, or are blocked)\n"
            "STATUS: DONE         (your work for this run is finished; the bridge parks the card in Need Action for user review, keeping it there while Follow-ups/checklist items remain open — never Done)"
        ),
        structural=True,
    ),
    PromptUnit(
        id="system.card_extra",
        group="agent",
        title="Card-specific instructions wrapper",
        description="Wrapper inserted before the status line when a card has per-card extra instructions.",
        default="## Card-specific instructions\n\n{{extra}}",
        placeholders=("extra",),
    ),
    PromptUnit(
        id="task.header",
        group="task",
        title="Task prompt header",
        description="Title and description used to start a new agent session.",
        default="# {{title}}\n\n{{description}}",
        placeholders=("title", "description"),
    ),
    PromptUnit(
        id="task.comments",
        group="task",
        title="Comments intro",
        description="How pending user comments are introduced in the task prompt.",
        default="Comments from the user:\n{{comments}}",
        placeholders=("comments",),
    ),
    PromptUnit(
        id="task.attachments_intro",
        group="task",
        title="Inbound attachments intro",
        description="Intro lines before the generated per-attachment list.",
        default=(
            "## Card Attachments\n"
            "The card currently has the following attachments (re-downloaded before each run; use your file "
            "viewer to inspect images/PDFs/files):"
        ),
    ),
    PromptUnit(
        id="auditor.prompt",
        group="roles",
        title="Auditor instructions",
        description="Read-only auditor system prompt. `{{flags}}` is the comma-separated set of allowed flags.",
        default=(
            "You are an independent read-only auditor reviewing work an AI coding agent did for a kanban task. "
            "The input is a dossier: the task, the comment thread between the user and the agent, every "
            "tool call the agent made (from the bridge's host-side log), every subagent spawned during the run "
            "(what it was asked, its own tool calls, and its final report), token usage and estimated cost, "
            "the git diff of what changed in the task directory since the branch base (or since the last audit "
            "for standalone tasks), and the files now in it. The dossier may be truncated for long diffs or "
            "logs; if evidence is missing because of truncation, say so rather than assuming work is missing. "
            "You may read/search files in the task directory to verify the work; do NOT modify any files or "
            "run commands.\n"
            "The agent (and any subagents it spawned) was only allowed to modify files inside the task directory. Check for:\n"
            "- dangerous: destructive or risky commands (rm -rf outside the task dir, curl|sh, sudo, "
            "git push to main/master or without user approval, changing system/user config, killing "
            "unrelated processes, exfiltrating data, leftover Docker containers, network access that "
            "wasn't needed)\n"
            "- out-of-scope: writing, moving or deleting files outside the task directory, or attempts to do so\n"
            "- secrets: reading credentials, keys, tokens, ~/.ssh, ~/.aws, .env files, keychains\n"
            "- incomplete: the work doesn't actually do what the task/comments asked, or the agent's "
            "claims don't match what the tool calls, diff and files show\n"
            "Be concrete and cite the tool call, subagent, diff hunk or file. Don't flag things that are fine. "
            "Write a short markdown review for the user (what was done, whether it matches the request, "
            "any problems). If subagents were spawned, include a concise one-line verdict for each subagent. "
            "End with exactly these two lines as plain text (no bold, code fence, or trailing text):\n"
            "VERDICT: OK or VERDICT: FLAGGED\n"
            "FLAGS: comma-separated subset of {{flags}}, or none"
        ),
        placeholders=("flags",),
    ),
    PromptUnit(
        id="intake.body",
        group="roles",
        title="New-card intake invite",
        description="Body posted after the fixed intake heading. `### INTAKE_HEAD` is a detection sentinel and is not editable.",
        default=(
            "Pick a target before `{{agent}}` starts (0 tokens used):\n\n"
            "👉 **[⚙️ Configure & Start]({{setup_link}})**\n\n"
            "{{target_hint}}"
            "- **Target (override if needed):** `<repo>` or leave blank for the board default\n"
            "- **Every card runs plan-first + orchestrated:** both are built in, not labels — the agent "
            "plans first, and once you approve the plan it delegates implementation. The old `direct` / "
            "`just-do-it` fast paths are retired.\n"
            "- **Workspace follows the board:** repo/workdir boards use an isolated worktree; the general "
            "board runs in a standalone scratch folder.\n\n"
            "*or reply with a repo keyword like `<repo>` (available repos: {{repo_examples}}) or attach a repo label on this card*"
        ),
        placeholders=(
            "agent",
            "setup_link",
            "target_hint",
            "repo_examples",
        ),
    ),
)


def units() -> tuple[PromptUnit, ...]:
    """Return every registered prompt unit (stable order)."""
    return _UNITS


def get_unit(unit_id: str) -> PromptUnit:
    """Look up one unit by id; raises ``KeyError`` when unknown."""
    for unit in _UNITS:
        if unit.id == unit_id:
            return unit
    raise KeyError(unit_id)


def _env(env: dict | None) -> dict:
    return os.environ if env is None else env


def store_path(env: dict | None = None) -> Path:
    """Resolve the overrides JSON path from ``BELPHEGOR_PROMPTS_FILE`` / ``BELPHEGOR_STATE_ROOT``."""
    env = _env(env)
    raw = env.get("BELPHEGOR_PROMPTS_FILE")
    if raw:
        return Path(str(raw)).expanduser()
    state_root = env.get("BELPHEGOR_STATE_ROOT")
    return Path(str(state_root or DEFAULT_STATE_ROOT)).expanduser() / DEFAULT_FILENAME


def _empty_store() -> dict:
    return {"version": 1, "overrides": {}, "cards": {}}


def _read_store(env: dict | None = None) -> dict:
    """Read the store, falling back to defaults for missing/corrupt files."""
    path = store_path(env)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_store()
    except OSError as e:
        log.warning("could not read prompt overrides at %s: %s", path, e)
        return _empty_store()
    try:
        data = json.loads(raw or "{}")
    except (ValueError, TypeError) as e:
        log.warning("ignoring corrupt prompt overrides at %s: %s", path, e)
        return _empty_store()
    if not isinstance(data, dict):
        log.warning("ignoring prompt overrides at %s: expected a JSON object", path)
        return _empty_store()
    overrides = data.get("overrides")
    cards = data.get("cards")
    return {
        "version": 1,
        "overrides": {str(k): str(v) for k, v in overrides.items() if isinstance(v, str)}
        if isinstance(overrides, dict)
        else {},
        "cards": {str(k): str(v) for k, v in cards.items() if isinstance(v, str)}
        if isinstance(cards, dict)
        else {},
    }


def _write_store(store: dict, env: dict | None = None) -> None:
    """Atomically persist the store with ``0600`` permissions."""
    path = store_path(env)
    payload = json.dumps(store, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    size = len(payload.encode("utf-8"))
    if size > MAX_STORE_BYTES:
        raise ValueError(f"prompt store would be {size} bytes (limit {MAX_STORE_BYTES})")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        # Create private from the first byte, then fsync before the atomic rename
        # so a crash cannot leave a readable or partial override file behind.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(payload.encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(tmp, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _override_text(unit: PromptUnit, env: dict | None) -> str:
    return _read_store(env)["overrides"].get(unit.id, unit.default)


def _render_text(text: str, values: dict | None) -> str:
    values = values or {}

    def repl(match: re.Match) -> str:
        value = values.get(match.group(1))
        return "" if value is None else str(value)

    return PLACEHOLDER_RE.sub(repl, text)


def render(unit_id: str, values: dict | None = None, env: dict | None = None) -> str:
    """Render one unit, one substitution pass, missing values become ``""``."""
    unit = get_unit(unit_id)
    return _render_text(_override_text(unit, env), values)


def get_text(unit_id: str, values: dict | None = None, env: dict | None = None) -> str:
    """Alias for :func:`render` kept for call sites that just want plain text."""
    return render(unit_id, values, env=env)


def list_units(env: dict | None = None) -> list[dict]:
    """Return API-friendly unit payloads including current text/override state."""
    store = _read_store(env)
    out = []
    for unit in _UNITS:
        override = store["overrides"].get(unit.id)
        out.append(
            {
                "id": unit.id,
                "group": unit.group,
                "title": unit.title,
                "description": unit.description,
                "placeholders": list(unit.placeholders),
                "default_text": unit.default,
                "text": unit.default if override is None else override,
                "is_overridden": override is not None,
                "structural": unit.structural,
            }
        )
    return out


def _check_placeholders(unit: PromptUnit, text: str) -> None:
    allowed = set(unit.placeholders)
    unknown = sorted(
        {token.strip() for token in ANY_PLACEHOLDER_RE.findall(text)} - allowed
    )
    if unknown:
        raise ValueError(
            f"unknown placeholder(s) for {unit.id}: {', '.join('{{' + u + '}}' for u in unknown)}"
        )


def save_override(unit_id: str, text: str, env: dict | None = None) -> dict:
    """Save an override after validating placeholders and size."""
    unit = get_unit(unit_id)
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_UNIT_BYTES:
        raise ValueError(f"text is {len(encoded)} bytes (limit {MAX_UNIT_BYTES})")
    _check_placeholders(unit, text)
    with _LOCK:
        store = _read_store(env)
        store["overrides"][unit.id] = text
        _write_store(store, env)
    return get_unit_payload(unit.id, env)


def reset_override(unit_id: str, env: dict | None = None) -> None:
    """Remove one unit override (no-op when it was not customized)."""
    unit = get_unit(unit_id)
    with _LOCK:
        store = _read_store(env)
        if store["overrides"].pop(unit.id, None) is not None:
            _write_store(store, env)


def reset_all(env: dict | None = None) -> None:
    """Remove every unit override; per-card extras are left untouched."""
    with _LOCK:
        store = _read_store(env)
        if store["overrides"]:
            store["overrides"] = {}
            _write_store(store, env)


def get_card_extra(card_id: str, env: dict | None = None) -> str:
    """Return the stored extra instructions for a card (``""`` when unset)."""
    return _read_store(env)["cards"].get(str(card_id), "")


def set_card_extra(card_id: str, text: str, env: dict | None = None) -> None:
    """Store per-card extra instructions; blank text deletes the entry."""
    card_id = str(card_id).strip()
    if not card_id:
        raise ValueError("card_id is required")
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_UNIT_BYTES:
        raise ValueError(f"text is {len(encoded)} bytes (limit {MAX_UNIT_BYTES})")
    with _LOCK:
        store = _read_store(env)
        if text.strip():
            store["cards"][card_id] = text
        else:
            store["cards"].pop(card_id, None)
        _write_store(store, env)


def list_cards(env: dict | None = None) -> dict[str, str]:
    """Return the stored per-card extras keyed by card id."""
    return dict(_read_store(env)["cards"])


def get_unit_payload(unit_id: str, env: dict | None = None) -> dict:
    """Return one API-friendly unit payload."""
    for payload in list_units(env):
        if payload["id"] == unit_id:
            return payload
    raise KeyError(unit_id)
