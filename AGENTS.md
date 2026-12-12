# Belphegor (`~/workspace/belphegor/`)

Operational notes for AI agents (`claude`, `opencode`, etc.) working in this repository.

## Safety Guardrails
- **Trigger label (`BELPHEGOR_TRIGGER_LABEL`, e.g. `ai` or `claude`)** starts real, quota-consuming headless agent sessions (cards in **Backlog** stay parked until moved out). Never apply it unless explicitly asked.
- **Never touch session metadata** (`<!-- <provider>-session:<uuid> -->` at the end of card descriptions).
- **Never grant `access:*` labels or approve `/access` links** — access approvals belong strictly to the user.
- **Automatic `gh` request before PR creation:** when a DONE repo run has unpushed commits and no PR, the bridge posts the `gh` access request (Approve/Deny links) automatically, at most once per card; approving resumes the run so the next turn pushes the branch and opens the PR. The bridge never auto-grants access.
- **Never print secrets** from `~/.config/belphegor/config.toml` (the `[secrets]` section).
- **One config file:** `~/.config/belphegor/config.toml` (0600, dir 0700); override the path with `BELPHEGOR_CONFIG_FILE`.

## Active Board (built-in SQLite)
- **UI & IDs:** Opening `[runtime] public_url` lands on the native board: `GET /` redirects to `/kanban` (default `http://localhost:8787/kanban`), and `/board` and the legacy `/ui` route also redirect there. Read `[board] trigger_label` from `~/.config/belphegor/config.toml` (or run `belphegor.py board`) — never hardcode machine-specific board/list/label IDs in shared docs/code.
- **Storage:** `~/.local/share/belphegor/board/board.sqlite3` plus attachments under `~/.local/share/belphegor/board/attachments/` (override with `[paths] board_db` / `board_attachments` or `BELPHEGOR_BOARD_DB` / `BELPHEGOR_BOARD_ATTACHMENTS`). Take backups with SQLite's backup API (for example `python3 -c 'import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d)' SRC DST`), not by copying a live database file.
- **Columns (7):** `Backlog` *(parked/ignored)*, `To-Do`, `Queue` *(waiting for a free run slot; configurable via `[board] queue_bucket` / `BELPHEGOR_QUEUE_BUCKET`; auto-moved onward when a slot frees)*, `Need Action` *(question/approval/access/setup/failure, plus finished-run and audit review)*, `Planning` *(plan-first phase gathers info + plans; no production changes)*, `Doing` *(implementation run)*, `Done` *(closed, user-only)*
- **Labels:** `<BELPHEGOR_TRIGGER_LABEL>` (e.g. `ai`/`claude`), `repo:<name>`, `model:<model-name>` (auto-attached), `audited` / `audit:<flag>` *(bridge-managed audit status; never attach by hand)*, `audit-request` *(transient on-demand audit trigger; removed when the audit completes; not user-attachable)*. Plan-first + orchestration are implicit for every card (no label is attached), and workspace mode follows the board: a repo/workdir board runs in an isolated worktree, a general board in a standalone scratch folder. `just-do-it` remains an optional legacy label that maps a legacy card to `worktree` routing; it does not change mode/orchestration and is never attached to new cards. Older cards still carrying `worktree` / `scratch` / `in-place` / `just-do-it` are honored read-only for workspace routing. A convergent purge runs on every `ensure_setup`/reconcile tick and deletes the retired built-in labels (`plan-first`, `orchestrator`, `worktree`, `scratch`, `direct`) from every board — including a user-created label that uses one of those exact names — while never deleting the trigger label. Approval is recorded in the run journal without swapping labels.
- **Done & Audit policy:** Cards **never** move to **Done** automatically — finished runs (`STATUS: DONE`) and **every** audit result (clean or flagged) land in **Need Action** for user review until the user drags the card to **Done**, clicks the drawer's green **✓ Done** button, or comments `done` / `mark done` / `move to done` / `close` (0 tokens). Audits are triggered on demand, never by a column move: open the card detail drawer and click **🔍 Audit** in the drawer header or on the **Details** tab, or click **🔍 Run Audit** in the report panel. Each audit is read-only, covers the parent run **and** every spawned subagent, appends a `💰 Estimated Cost` breakdown to the audit comment, and always returns the card to **Need Action**. A clean pass attaches the `audited` label; findings appear as red `audit:<flag>` labels on the card plus the audit comment — there is **no Flagged column**. Re-auditing is allowed any time from the same button. **Follow-ups:** the bridge owns the canonical `Merge PR #N` Follow-up — agent merge variants are normalized into it and it is auto-checked once the PR is `MERGED` — and any open Follow-up item keeps the card in **Need Action**.

**Bridge-side DONE gate:** a clean `STATUS: DONE` on a repo card still lands in **Need Action** when the branch has commits that are not on its own remote (a local-only merge or fixup — never measured against `main`) or tracked files are left uncommitted. A never-pushed branch counts as unfinished when it has commits ahead of the base and no PR, and a protected live branch (`main`/`master`/`trunk`) forces **Need Action** and is never renamed. Untracked artifacts (screenshots, `.kanban-generated/` output) are deliverables and never block. Plan-only runs are exempt from the dirty gate, but a plan turn that changes tracked files is rejected with a notice and its changes stay for review instead of being committed.

## Architecture
- `bridge.py`: Thin `uv run` PEP 723 entrypoint (provider setup, servers, signals, auto-reload via exit code `3`).
- `version.py` + `bump_version.py`: Root `VERSION` holds the hand-bumped semver base (`BASE_VERSION`); `version.py` appends git build metadata (`+build.<count>.<short-sha>[.dirty]`, disabled by the `BELPHEGOR_VERSION_BUILD` process env var — not a `config.toml` key — set to `off`/`0`/`false`/`no`) and `bump_version.py` updates the base (`patch|minor|major`, `--set`, `--dry-run`).
- `belphegor/`: Implementation package — `runtime.py` (config snapshot + mutable process state), `workspace.py` (repo discovery, git, worktrees), `task_model.py`/`agent_output.py`/`prompt_build.py` (task classification, reply parsing, prompt assembly), `overview.py`, `notifications.py`, `jobs.py`, `audit.py`/`approvals.py`/`intake.py` (audits, signed access/proceed links, setup form), `runner.py` (task dispatch + run loop), `reports.py` (report/Q&A pages), `lifecycle.py` (recovery, reconcile loop, force stop), `main.py` (startup, signals, reload), and `web/` (`server.py` HTTP routes, `proxy.py` auth proxy), where `server.py` also provides `DisconnectQuietHTTPServer` (client disconnects — broken pipe, reset, timeout — log at debug instead of dumping tracebacks).
- `belphegor/` telemetry & board services: `kanban.py` (provider-agnostic board service for the React frontend), `activity.py` (live run/subagent activity + transcript readers), `live_transcript.py` (in-memory streaming deltas), `run_events.py` (append-only run journal), `liveness.py` (journal-backed live-card detection), `routing.py` (post-run column decisions), `pr_links.py` (persisted PR links), and `build_info.py` (served board bundle identity).
- `console/`: Multi-page web console (stdlib-only, no build step). `console/__init__.py` holds the page registry + `render(name)`; `console/layout.py` renders the shared HTML shell (head, nav, header, per-page scripts); `console/pages/*.py` hold one page each (kanban, boards, tools, tasks, settings, prompts, logs); `console/assets.py::resolve_static` is a traversal-safe `/static/...` resolver; `console/static/` holds `console.css`, `common.js`, `pages/*.js`, and the prebuilt `kanban/` bundle. `bridge.py` serves pages + static assets and exposes slimmer per-page JSON endpoints.
- `report/`: Report implementation package — `markdown.py` (markdown/SVG hardening, board/Q&A formatting), `questions.py` (Q&A marker parsing), `page.py` (HTML report page), `store.py` (persistence + signed links); root `page_theme.py` holds shared theme tokens for the standalone report/access/setup pages.
- `ui_backend/`: Web UI implementation package — `settings.py` (TOML settings read/update/validation), `pricing.py` (OpenRouter pricing overview), `catalog.py` (model catalog refresh/cache), `tasks.py` (task-dir sizes/deletion), `logs.py` (session log listing/tail).
- `providers/__init__.py`: `BoardProvider` and `AgentProvider` interfaces (`agent_workdir`, `extract_subagent_audits`), loader (`builtin`, `claude`, `opencode`), and proxy token registry. The supported agent runtimes are `claude` and `opencode` (selected with `[runtime] agent_provider`). Shared plumbing lives in `providers/common.py` (secret-key sets, process/tool-label helpers), `providers/transcripts.py` (JSONL + tool-call formatting), `providers/streaming.py` (spawn/stream harness), and `providers/pricing.py` (OpenRouter pricing + cost estimation). `providers/opencode_live.py` runs a loopback OpenCode server and streams SSE deltas into `belphegor/live_transcript.py`.
- `tools/__init__.py`: `AccessTool` base class and loader (`BELPHEGOR_TOOLS` filter + `available()` checks). One module per access item: `tools/gh.py`, `tools/azure.py`, `tools/aws.py` (`aws`, `aws-elevated`). The agent prompt's access list and workflow hints are generated from the enabled tools. Access is never auto-granted: a DONE repo run with unpushed commits and no PR gets one automatic `gh` access request from the bridge before PR creation, and the user's approval resumes the run.
- `providers/sqlite.py`: Built-in SQLite board backend (stdlib `sqlite3`, WAL, on-disk attachments, boards/lists/cards/labels/comments/checklists, description session footer). Default provider; no server or Docker.
- `providers/claude.py`: Claude Code backend (isolated `belphegor:latest` Docker containers + `:8788` OAuth proxy, or `BELPHEGOR_CLAUDE_MODE=host`, container workdir mapping, live `Subagents & Tasks` checklist emission with `[subagent] <role> · <description>` labels via the shared `subagent_label` helper (also used by `opencode`), subagent audit extraction, plus host read-only `--allowedTools Read,Grep,Glob` auditor).
- **Reviewer subagent (`BELPHEGOR_REVIEWER_MODEL`):** read-only reviewer that judges the diff plus a bridge-stamped, HMAC-signed verification receipt (short tree sha + clean/dirty marker) instead of re-executing checks, failing closed on a missing, dirty, or stale receipt (distinct from the manually triggered Auditor). Pinned natively on `opencode` (dedicated `reviewer` agent, falling back to `BELPHEGOR_WORKER_MODEL`) and via `--agents` on `claude`.
- **Orchestrator fan-out contract (applies to every card):** the orchestrator partitions work with one writer per file (shared/hot files reserved for a dedicated integrator child), runs 2–4 parallel children only when workstreams are independent (3+ files or 2+ modules, at least two independent workstreams), gates the combined diff through one aggregated read-only `reviewer` pass before reporting, and never edits files itself.
- `agent/Dockerfile`: Debian bookworm-slim image for containerized Claude Code runs (`claude`, `gh`, `aws`, `az>=2.70`, `uv`, `git`, `ripgrep`, `nodejs`, optional gitignored `ca-bundle.pem`).
- `belphegor/agent_prompts.py`: Reviewer prompt text handed to the read-only reviewer subagent on both providers. There is no in-tree skills pack: providers load their own user-global skills (`~/.claude/skills`, `~/.config/opencode/skills`) plus repo/worktree project skills, and the bridge copies or projects nothing into those directories. In Docker mode the Claude provider mounts the host skills directory read-only at `/home/agent/.claude/skills` when present (`BELPHEGOR_SKILLS_DIR` overrides it; blank falls back to `~/.claude/skills`); OpenCode discovers skills natively.
- `skills/belphegor/SKILL.md`: The repo's **only** skill — how to use/connect to the board. Belphegor does not install or symlink it (`install.sh` never touches skill directories), so the user copies or symlinks it into `~/.claude/skills/`, `~/.config/opencode/skills/`, or a repo's `.claude/skills/` to have agents load it. The `kb-*` skills are the user's own globals, not shipped here.
- `scripts/belphegor.py`: The agent-facing board CLI, run from the checkout (`python3 scripts/belphegor.py ...`); it also works through the `~/workspace/belphegor` symlink.

## Native Board (`/kanban`)

The native board (`/kanban`) is the app entry point: opening `[runtime] public_url` (`GET /`)
redirects to `/kanban`, and `/board` plus the legacy `/ui` route redirect there too. The board is a
React + Vite app under `frontend/`, talking to
the bridge's own `/api/kanban/*` endpoints. Build output is committed to
`console/static/kanban/`, so the bridge serves it with no Node.js at runtime. Rebuild with
`cd frontend && npm ci && npm run build`.
The card drawer opens saved agent reports in a native centered bottom-sheet panel that slides up
from the bottom edge (same geometry as the drawer) and is backed by
`/api/kanban/report`; report links inside comments open that panel instead of navigating
away.
Card deletion is `POST /api/kanban/delete` (`{card_id}`): the drawer's **Delete** action asks for
confirmation, then hard-deletes the row plus its comments/labels/checklists/attachments and purges
the card's workspace/worktree, run journal, reports, verification receipt, and prompt extra
(session logs are kept). The route is guarded: `409` while a run/plan/audit is live or claimed
(queued runs are drained), `404` for a missing card, and `400` for an invalid id.

**Attachment links behave consistently.** `/api/kanban/attachment?id=` renders raster images, PDFs
and plain text inline, serves HTML/SVG inline as their real type under a `sandbox` CSP (opaque
origin, scripts allowed), shows a themed preview page for other text-ish types, and a
filename/MIME/size page with an explicit **Download** button for binaries; `download=1` forces the
raw download while the legacy `inline=1` is accepted and equivalent to the default.

### Branch lifecycle

- **Placeholder start:** a fresh worktree starts on a deterministic `wip-<8hex>` branch derived from
  the card id (`task_model.branch_placeholder`); the worktree directory name keeps that placeholder,
  so renaming the branch never moves paths or invalidates journals/reports/session logs. Scratch
  (no-repo) cards keep a title-slug directory and have no branch contract.
- **Agent names it once:** on the plan turn the orchestrator emits one `BRANCH: <kebab-slug>` line
  before `STATUS:` (lowercase `a-z0-9-`, <=48 chars, describing the change).
  `agent_output.extract_branch_directive` strips the line from the posted reply, and the last valid
  slug wins.
- **Rename before publish:** the runner calls `workspace.rename_task_branch` to validate the slug
  (reserved names, empty, `origin/`, collisions) and rename every worktree of a multi-repo card to
  the same name, rolling back on failure. A successful rename is journaled as `branch.renamed`
  (`old`, `new`, `repos`) and reported with a `🌿 Branch renamed to …` note.
- **Frozen once published:** an already-pushed branch, or a card with a PR link, is never renamed —
  later `BRANCH:` lines are ignored so PR links and published history stay stable. If an approved
  plan still sits on its placeholder branch, the bridge falls back to the card-title slug.

### Stopping or Interrupting a Running Card

The card drawer exposes two run controls while a run/plan turn is actually live (a queued card has
nothing to stop yet, and audits are excluded): the header **⏹ Stop** button and, in the comment
composer, the primary **⏹ Interrupt & send** action next to a secondary **Comment** (which posts
without taking over the turn). Both go through `POST /api/kanban/interrupt` (`{card_id, text?}`);
the legacy `POST /api/kanban/stop` delegates to the same `kanban.interrupt(card_id, text=None)`
service call and always ignores any supplied `text`. `text` steers a fresh turn, no `text` is a
plain stop, and `409` means nothing was live (an audit can never be interrupted: the bridge
answers `an audit cannot be interrupted` and a message posted during one only queues).

* **Interrupt + resume with a message** (`delivery: "interrupted"`): the bridge posts the
  message as a user comment, queues it in the runtime steer inbox, cancels the current turn,
  kills that card's process group (`SIGTERM`, 5 s grace, then `SIGKILL`) plus its Docker
  container (`docker kill`), and forces one follow-up run (`jobs.enqueue_now`). The interrupted
  turn publishes `⏹ Interrupted by user.` and the follow-up prompt carries the message **exactly
  once** as a steering preamble (`prompt_build.steer_block`); the card keeps its current column.
  The text is only drained from the inbox once the provider accepts the prompt, so a provider
  failure leaves it queued for the next turn.
* **Stop** (`delivery: "stopped"`): the same kill without a follow-up run. It also drains a
  queued follow-up run and any steering text left by an earlier Interrupt & send, so the card
  cannot resurrect in Doing. The card lands in **Need Action** with a "stopped by user" note; a
  card that was only queued has its queued item drained and gets the note immediately. Nothing
  is ever moved to Done.
* A cancel is consumed **when the turn actually starts** (at `run_task` entry and again right
  before the provider call), so a stop aimed at a turn that had not yet spawned the agent costs
  one immediately-aborted turn instead of being silently ignored.
* Each interrupt is recorded in the run journal as a `run.interrupt` event (`reason: steer|stop`).

## Running & Checking
- **Linux (`systemd`):** `~/.config/systemd/user/belphegor.service` (`systemctl --user status belphegor`, `journalctl --user -u belphegor -f`).
- **macOS (`run.sh`):** `~/workspace/belphegor/run.sh` (set `BELPHEGOR_NOTIFY=off` to suppress desktop notifications).
- Check liveness: `lsof -iTCP:8787 -sTCP:LISTEN` and `curl -sf http://127.0.0.1:8787/health` (the response includes the running version); `/api/status` adds jobs, repos, and pricing state.
