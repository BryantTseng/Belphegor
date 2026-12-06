# Belphegor (Local Board ↔ Headless `agy` / `claude`)

**Belphegor** — formerly **kb-agent** (and `kanban-bridge`) — is a standalone repository
([BryantTseng/Belphegor](https://github.com/BryantTseng/Belphegor)) that connects a built-in
**SQLite** kanban board to headless **`agy --sandbox`**, **Claude Code (`claude`)**, or
**OpenCode** sessions, with pluggable `BoardProvider` and `AgentProvider` interfaces so you can
swap boards (e.g. Trello, Linear) or agent runtimes without touching the orchestrator. The board
and its attachments live in local files; there is no external board service, database server, or
Docker requirement for the board. The package used to live in `dotfiles/kanban-bridge`;
`migrate.sh` upgrades such an install to the intermediate `kb-agent` names and then hands off to
`migrate_to_belphegor.sh`, which finishes the Belphegor rename.

> **Rename status:** Phase 2 is complete: the `belphegor/` package, the `~/.config/belphegor`,
> `~/.local/share/belphegor`, and `~/workspace/belphegor` paths, the `belphegor.service` unit,
> the `belphegor:latest` image, and the `belphegor` core skill all use the new name. The
> compatibility surface keeps `bridge.py`, the `[bridge]` config section/logger, the legacy
> `kanban/<id-tail>-<slug>` branch names (new task worktrees use `<slug>` from the card title,
> with a numeric suffix on collision; PR discovery still recognizes both), `KB_*` env fallbacks,
> and legacy config-file fallbacks.
> Upgrading from the old `kb-agent` names? Run `./migrate_to_belphegor.sh` (see below).

---

## Architecture & Workflow

- **Live Board UI:** The native **`/kanban`** React board (default `http://localhost:8787/kanban`) served by the same local bridge, backed by a built-in SQLite store with polling auto-refresh (no manual page reloads). `/board` redirects to `/kanban`.
- **Multi-Page Console:** A stdlib-only web console served from the same host/port as the board, split into focused pages that share one nav, one stylesheet (`/static/console.css`) and one script (`/static/common.js`): **Overview** (`/` — status + stat cards), **Board** (`/kanban` — native React kanban board), **Workspaces** (`/boards` — board/workspace mapping + board creation), **Tools** (`/tools` — external access tools), **Tasks** (`/tasks`), **Settings** (`/settings` — all non-secret settings), **Prompts** (`/prompts` — hot-editable agent prompts + per-card extras), and **Logs** (`/logs`). The legacy `/ui` route still serves the Overview page, and pages read slimmer per-page JSON endpoints (`/api/status`, `/api/kanban/*`, `/api/boards`, `/api/tasks`, `/api/tools`, `/api/settings`, `/api/settings/meta`, `/api/prompts`, `/api/logs`) instead of one over-fetching `/api/status`. Console pages need no build step or third-party deps; the native board ships prebuilt.
- **Console Task Monitoring:** The **Tasks** page (`/tasks`) lists the tasks root (`BELPHEGOR_TASKS_ROOT`) with per-directory and total sizes plus modified times, and provides **Delete** / **Delete All Task Directories** buttons (directories owned by an active run are protected; deletion is permanent).
- **Console Settings (`/settings`):** The Settings page is schema-driven and covers every non-secret Belphegor setting: runtime limits/notifications, provider/model fallback stacks, access tools, paths, containers/proxy, core skills, and pricing/catalog overrides. Per-field **restart required** badges plus **Save Settings** / **Save & Restart Bridge** make it clear what needs a restart. Secrets are status-only (**Set** / **Not set**): they are never displayed or written by the console; only their presence is checked. Lockout-risk values (port/bind/public URL) and board/label/column names are read-only; edit `~/.config/belphegor/config.toml` and restart to change them.

### Native Board (`/kanban`)

The **Board** page (`/kanban`) is a **React + Vite** app under `frontend/` that drives the bridge's own `/api/kanban/*` endpoints (boards, cards, moves, comments, attachments, run activity, and subagent transcripts) backed by the built-in SQLite provider. Card tiles show each card's description as plain text beneath their labels and session/branch metadata. The drawer's **Details** tab shows the full description rendered as Markdown with an **Edit** button that swaps in a textarea (**Save** or Ctrl/Cmd+Enter to commit, **Cancel** to discard), so descriptions can be edited without leaving the board; edits go through `POST /api/kanban/edit`, and the hidden `<!-- <provider>-session:<uuid> -->` session tag at the bottom of the description is preserved automatically. The card drawer opens on the **Comments** tab first, and switching cards while it is open returns to **Comments**. The card drawer's **Agents** tab shows the spawn graph with a **Graph / Tree** toggle; click a node to open its live transcript, or browse a finished node's history with **Load more** — hover a node to preview its live transcript, move onto the preview to scroll it, and it closes when you move away. A **Run** selector (All runs or one run) scopes the tab to the subagents that run spawned and shows per-run subagent counts. The board chimes when a card enters **Need Action** or **Blocked** on any polled board, with a persisted mute toggle and background polling so unfocused tabs still alert. Built assets are committed under `console/static/kanban/`, so the bridge serves them straight from the static handler — **no Node.js at runtime**. `/board` redirects to `/kanban`. Rebuild the board after changing the frontend:

```bash
cd frontend && npm ci && npm run build
```

Comments render **newest first** (the API still stores them oldest → newest), and the comment composer accepts **Attach**, clipboard paste, and drag-and-drop. Uploads become native card attachments and are inserted into the Markdown you are writing; raster images (`png`, `jpeg`, `gif`, `webp`, `avif`) render inline, while everything else — including SVG and HTML — stays a download link and also appears under the card's **Files** tab. Comment uploads are attributed to you rather than the bot user. Uploads are capped by `[runtime] max_attachment_mb` (default **100 MB**, range 1–1024), editable on the **Settings** page or in `config.toml`.

### Prompt editor

The **Prompts** page (`/prompts`) lists every prompt unit the bridge sends to an agent, grouped as **Agent** system instructions (identity, workspace, limits, plan-first, orchestrator, access, checklist, attachments, report, status), the **Task** prompt (header + comments intro), and **Roles** (auditor instructions + new-card intake). Each unit can be edited in place: saved edits are re-read on every run, so they apply to future sessions immediately — no bridge restart. Overrides apply to resume comments too, because resume runs render the editable `task.comments` intro. Use the `{{placeholder}}` chips shown for a unit; unknown placeholders are rejected. **Reset to default** restores one unit and **Reset all overrides** restores every unit. A read-only preview assembles the new-session system + task + provider-wrapped prompt for a card id (or a synthetic example when left blank) without posting or creating anything; resume runs contain only new comments, and inbound attachments / container workdir mapping are not previewed. **Per-card instructions** add extra text to one card's system prompt (blank text deletes the entry).

Overrides live in `prompt-overrides.json` in the state directory (`BELPHEGOR_STATE_ROOT`, default `~/.local/share/belphegor/`), written atomically with `0600` permissions; override the path with `BELPHEGOR_PROMPTS_FILE`. A corrupt or missing file falls back to the built-in defaults. The fixed `### ⚙️ Configure this run` intake heading and the `STATUS:` parsing contract remain structural and cannot be removed (the status unit is editable but must keep the lines the bridge parses).
- **Trigger:** Applying the configured trigger label (`BELPHEGOR_TRIGGER_LABEL`, default `agy` — or `claude`) to any open card outside **Backlog** starts a headless `agy --sandbox` or `claude` session in `~/workspace/kanban-tasks/task-<id>-<slug>/`.
- **Session Persistence:** The session/conversation ID is stored invisibly at the bottom of the card description as `<!-- <provider>-session:<uuid> -->` (`agy-session` or `claude-session`), keeping the card's label list clean. Every human comment on the card resumes that exact session.
- **Bot vs. human comments:** Card moves, live checklist updates, labels, attachments, and replies are attributed to the bridge/agent so the comment stream cleanly separates bot updates from your manual drags/edits.
- **Columns (7):**
  1. **Backlog** — **parked / drafts**; ignored by the bridge even if carrying the trigger label (configurable via `BELPHEGOR_BACKLOG_BUCKET=backlog`) until moved out
  2. **To-Do** — ready to run; the bridge moves the card to **Queue** when every run slot is busy
  3. **Queue** — **waiting for a free run slot** (`[runtime] max_concurrent`, `BELPHEGOR_MAX_CONCURRENT`); the bridge moves the card onward automatically as soon as a slot frees. Column name configurable via `[board] queue_bucket` / `BELPHEGOR_QUEUE_BUCKET` (default `queue`). On restart, a queued audit returns to **Need Action**, a queued run/plan returns to **To-Do**, and an unmarked **Queue** card goes to **Need Action** for a re-drag
  4. **Planning** — **plan-first / orchestrator phase**; the agent gathers codebase info, writes the spec, and asks clarifying questions **without touching production code**. Dragging a trigger-labeled card here enqueues a plan run (same as **Doing** / **Need Action**); a ready plan awaiting sign-off ends in **Need Action**, and an explicit approval (`do it`) moves it to **Doing**
  5. **Need Action** — agent asked a question, needs approval, requested access, needs `/setup` config, or failed — **and** finished runs (`STATUS: DONE`) plus every audit result (clean or flagged), waiting for **your** review / live test / deployment
  6. **Doing** — actively running the implementation (30-second live progress updates on placeholder comment; an approved `do it` run moves here)
  7. **Done** *(closed list)* — **never entered automatically**; only moved here when you drag the card manually or comment `done` / `mark done` / `move to done` / `close` (0 tokens)
- **On-Demand Audit (`🔍 Audit`):** Open the card detail drawer and click **🔍 Audit** in the drawer header or on the **Details** tab — or click **🔍 Run Audit** in the report panel. The audit is read-only, covers the parent run **and** every spawned subagent, and appends a **💰 Estimated Cost** breakdown to the audit comment (exact USD when reported by Claude Code, or estimated via OpenRouter's `/api/v1/models` pricing with a 6-hour local cache). It **always returns the card to Need Action**: a clean pass attaches the `audited` label, and findings appear as red `audit:<flag>` labels on the card plus the audit comment — there is **no Flagged column**. Re-audit any time from the same button.
- **Column Migration:** On bridge startup, cards left in a retired `Auditing` / `Flagged` list are moved to **Need Action** and both lists are then deleted, so upgraded boards converge on the 7-column pipeline above.
- **Model Labels (`model:<name>`):** The bridge automatically attaches the model used by the run (e.g. `model:gemini-4-hydrogen-medium`, `model:claude-sonnet-4-6`) as a sky-blue label on the card.
- **Notifications:** Linux uses `notify-send` when `BELPHEGOR_NOTIFY=auto` (default); set `BELPHEGOR_NOTIFY=off` to disable desktop popups (for example on macOS where `notify-send` is unavailable).
- **Native Checklists (`CHECKLIST:` + Live `Subagents & Tasks`):**
  - **Live automatic tracking:** Whenever an agent spawns a subagent, swarm worker, workflow, or background command (`agy`: `invoke_subagent`, `swarm`, `run_workflow`, backgrounded `run_command`; `claude`: `Agent`/`Task`, `TodoWrite`), the bridge syncs each one live into a **`Subagents & Tasks`** checklist on the card and checks items off as they finish (or on clean turn completion). On `opencode` and `claude`, subagent items render as `[subagent] <role> · <description>`, where `<role>` is the agent type (for example `general`, `explore`, or `reviewer`) so you can tell which kind of child is running; `agy` already emits role-first labels such as `[subagent] API Auditor (self)`.
  - **Explicit `CHECKLIST:` blocks:** Agents can also include `CHECKLIST: <Title>` blocks with `- [x]` / `- [ ]` items before `STATUS:` to sync deliverables/follow-ups onto the card face.
- **Two-Way Card Attachments (Images & Files):**
  - **Inbound (Board → Agent):** Before every run, any files/images attached to the card are copied into `<task-dir>/.kanban-attachments/` (excluded from git via `.git/info/exclude`) and listed in the prompt so the agent can inspect screenshots, PDFs, or logs directly.
  - **Outbound (Agent → Board):** When you ask the agent to generate an image, diagram, or file, it emits `ATTACH: <path>` (or `ATTACH: <path> | <title>`) before `STATUS:`, and the bridge uploads the file directly onto the card (validating workspace/session boundaries and blocking sensitive files like `.env` / `*.pem`).
- **Pre-Run Intake (`⚙️ Configure this run` — 0 tokens):** Every card is **`plan-first` + `orchestrator`** — both labels are attached to every card and cannot be turned off (the old `direct` / `just-do-it` fast paths are deprecated and ignored). The workspace is inferred from the board (a repo board → isolated `worktree`; a general board → standalone `scratch`), so most cards start immediately. The bridge posts a signed 1-click setup form link (`http://localhost:8787/setup?...`) on the card and parks it in **Need Action** only when the workspace is truly unknowable; the setup form only changes the repo/workspace and never changes the mode. The bridge (not the agent) enforces the mode before every run.
- **Git Tracking & Isolated Repos (`~/workspace/belphegor/repos/`):**
  - **Standalone scratch cards (`scratch`):** Each card gets its own git repo in `~/workspace/kanban-tasks/task-<id>-<slug>/` (one commit per run).
  - **Repo worktree cards (`repo:<name>` + `worktree`):** Clone repos the bridge should work on into `~/workspace/belphegor/repos/<name>` (keeping your personal `~/workspace` untouched). The bridge auto-discovers `~/workspace/belphegor/repos/*/.git` and creates an isolated `git worktree` at `~/workspace/kanban-tasks/<repo>-task-<id>-<slug>/` on a fresh feature branch `<slug>` (from the card title, branched from `origin/main`; a numeric `-2`, `-3`, … suffix avoids collisions and there is no `kanban/` prefix), so concurrent cards never collide. Existing worktrees keep their legacy `kanban/<id-tail>-<slug>` branch, which PR discovery still recognizes.
  - **Legacy in-place cards (`repo:<name>` + `in-place`):** No longer offered by intake or the CLI, but existing cards labeled `in-place` still resolve and run directly inside `~/workspace/belphegor/repos/<name>`.
  - Both repo modes defer to the repo's `AGENTS.md` (e.g., Dev Worker + Mandatory Reviewer Gate swarm), let the agent make clean PR commits, share `CARGO_TARGET_DIR` for fast Rust builds, and diff against `merge-base origin/main HEAD` during a manual audit.
- **Plan-First Spec Gate (mandatory):** Every card runs **`plan-first`** — the **bridge** enforces it before each run, and the orchestrator agent never chooses plan vs implement. While plan-first is active the agent explores the codebase, writes a design spec, and asks numbered clarifying questions on the card without touching production code. Only an explicit approval unlocks implementation: `do it`, `proceed`, `go ahead`, `implement`, `start implementing`, or `LGTM — implement` (the Q&A **Do it** button posts `do it`). Approval is recorded in the run journal and does **not** swap any label — `plan-first` + `orchestrator` stay attached. Bare answers like `ok`, `yes`, `sounds good`, `ship it`, or `approved` are Q&A answers, **not** approval, and never unlock implementation; the gate only reads the latest genuine user comment, so an older `do it` cannot override a newer comment. `direct` and `just-do-it` are deprecated and ignored.
- **Orchestrator Mode (mandatory):** Every card runs its agent as a **Coordinator** that delegates coding, debugging, and review to subagents (`Agent` in Claude Code; `swarm` / `invoke_subagent` in Agy; the `subagent` tool with its `general` / `explore` subagents in OpenCode) instead of editing production code directly. The orchestrator **never edits files itself — no production code, tests, docs, config, or commits.** It fans out adaptively: 2-4 parallel implementation children when the task spans 3+ files or 2+ modules and has at least two independent workstreams, but a single child for small (1-2 file) or tightly coupled tasks. It partitions work with one writer per file, reserves shared/hot files for a dedicated integrator child that also makes the commit (the orchestrator stays non-editing), and gates the result through one aggregated read-only reviewer pass (per-workstream verdicts plus one aggregate verdict, max two fix rounds). If subagents are unavailable or fail to start, the orchestrator stops and reports the task as blocked (`NEEDS_INPUT`) with the exact gap; it never edits directly as a fallback. This helps wall-clock time on independent modules but not on small or tightly coupled changes. `direct` / `just-do-it` are deprecated and ignored — they no longer change the mode or turn the orchestrator off. On `agy`, orchestrator mode automatically switches to `gemini-pro-orchestrator-neon` by default (override or set for `claude` via `BELPHEGOR_ORCHESTRATOR_MODEL` in `~/.config/belphegor/config.toml`).
- **Reviewer Subagent Model (`BELPHEGOR_REVIEWER_MODEL`):** The **Settings** page exposes a read-only reviewer picker (all providers). OpenCode pins a dedicated `reviewer` subagent and falls back to `BELPHEGOR_WORKER_MODEL` when unset. Claude Code defines the reviewer natively via its `--agents` CLI flag; Agy passes the reviewer model as a prompt hint only (no dedicated subagent definition). The reviewer verifies diffs and test results inside normal task turns — unlike the **Auditor**, which is a separate, manually triggered whole-run audit started from the drawer's **🔍 Audit** button (or **🔍 Run Audit** in the report panel).
- **Long Runs & Skills:** Default `BELPHEGOR_RUN_TIMEOUT=3600` (60 min) with slash-commands/skills enabled by default so heavy Rust builds, ephemeral Docker Postgres integration tests, and multi-agent swarm reviews finish cleanly.
- **Explicit Access Grants:** The agent never gets `gh`, AWS, or Azure credentials by default. It requests them with `ACCESS_REQUEST: <items>`, and the bridge posts HMAC-signed **✅ Approve / ❌ Deny** links served on `http://localhost:8787/access?...`. Approving attaches `access:<item>` and injects credentials for the run (`aws-elevated:*` is removed after one run).
- **Board as Source of Truth:** On startup and every 60 seconds, the bridge reconciles all `agy`-labelled cards, recovers interrupted placeholders, and catches any comments posted while offline.
- **Auto-Reload & Graceful Stop:** Editing `VERSION`, `bridge.py`, `ui.py`, `report_ui.py`, `settings_schema.py`, `version.py`, `belphegor/**/*.py`, `providers/*.py`, `tools/*.py`, `console/**/*.py`, `report/*.py`, or `ui_backend/*.py` drains active runs and exits with code `3`, triggering `systemd` to restart cleanly. `systemctl --user stop` (or first Ctrl-C) lets running jobs finish; a second Ctrl-C interrupts them and marks their cards in **Need Action**.

---

## Directory Layout

```text
belphegor/
├── README.md                 # This setup plan & runbook
├── AGENTS.md                 # Operational guardrails (symlinked as CLAUDE.md & GEMINI.md)
├── bridge.py                 # Thin uv PEP 723 entrypoint + compat re-exports
├── belphegor/                # Extracted implementation package
│   ├── runtime.py            # Config snapshot + mutable process state
│   ├── task_model.py         # Task/session classification helpers
│   ├── workspace.py          # Repo discovery, git, task workspaces/worktrees
│   ├── agent_output.py       # Agent reply/checklist/attachment parsing
│   ├── prompt_build.py       # Task/system prompt assembly
│   ├── overview.py           # Board/task overview endpoints + board creation
│   ├── notifications.py      # Desktop notifications
│   ├── jobs.py               # Run slots, per-task queueing, job cleanup
│   ├── audit.py              # Read-only auditor (dossier + verification run)
│   ├── approvals.py          # Signed access/proceed approval links
│   ├── intake.py             # Pre-run setup form + default labels
│   ├── runner.py             # Task dispatch + agent run loop
│   ├── reports.py            # Saved report page + Q&A handling
│   ├── lifecycle.py          # Recovery, reconcile loop, force stop
│   ├── main.py               # uv entrypoint: providers, servers, signals, reload
│   └── web/                  # HTTP layer
│       ├── server.py         # Console/approval routes + legacy route redirects
│       └── proxy.py          # Auth proxy for containerized providers
├── ui.py                     # Thin compatibility facade over ui_backend (settings, pricing, logs, tasks)
├── report_ui.py              # Thin compatibility facade over report (rendering, Q&A, signed links)
├── report/                   # Report implementation package
│   ├── __init__.py           # Public surface + __all__
│   ├── markdown.py           # Markdown/SVG hardening + board/Q&A formatting
│   ├── questions.py          # Q&A marker/option parsing
│   ├── page.py               # HTML report page rendering
│   └── store.py              # Report persistence + signed links
├── ui_backend/               # Web UI implementation package (facade behind ui.py)
│   ├── __init__.py           # Public surface + __all__
│   ├── settings.py           # TOML settings read/update + validation
│   ├── pricing.py            # OpenRouter pricing overview
│   ├── catalog.py            # Model catalog refresh/cache
│   ├── tasks.py              # Task-dir sizes/deletion
│   └── logs.py               # Session log listing/tail
├── console/                  # Multi-page web console (stdlib static handler, no build step)
│   ├── __init__.py           # Page registry + render() (+ back-compat DASHBOARD_HTML)
│   ├── layout.py             # Shared HTML shell (head, nav, header, scripts)
│   ├── assets.py             # Traversal-safe /static resolver
│   ├── pages/                # One module per page: overview, kanban, boards, tools, tasks, settings, prompts, logs
│   └── static/               # console.css, common.js, pages/*.js, kanban/ (built React bundle)
├── frontend/                 # React + Vite source for the native /kanban board (build output committed)
├── prompts.py                # Editable prompt registry + JSON override store (hot reload)
├── providers/
│   ├── __init__.py           # Pluggable BoardProvider & AgentProvider ABCs + proxy token registry
│   ├── common.py             # Shared secret-key sets + process/tool-label helpers
│   ├── transcripts.py        # JSONL reading + tool-call formatting
│   ├── streaming.py          # Spawn/stream harness shared by agent providers
│   ├── pricing.py            # OpenRouter pricing + cost estimation
│   ├── sqlite.py             # Built-in SQLite board provider (default)
│   ├── agy.py                # Host `agy --sandbox` provider + read-only auditor
│   ├── claude.py             # Claude Code provider (Docker+auth-proxy or host mode) + auditor
│   └── opencode.py           # OpenCode provider + read-only auditor
├── agent/
│   └── Dockerfile            # Isolated container image for Claude Code (`belphegor:latest`, optional `ca-bundle.pem`)
├── skills/
│   └── belphegor/            # Agent skill: SKILL.md + scripts/belphegor.py board CLI
├── scripts/
│   └── import_planka.py      # One-time read-only importer for an existing Planka install
├── tests/                    # Fast isolated unit tests (providers, console, tools, migrate_env)
├── belphegor.service         # systemd user service unit
├── run.sh                    # Standalone runner (alternative to systemd)
├── install.sh                # Idempotent fresh-install bootstrap
├── migrate.sh                # Upgrade kanban-bridge -> intermediate kb-agent (then hand off)
├── migrate_to_belphegor.sh   # Rename an existing kb-agent install to Belphegor
├── migrate_env.py            # Env-file rewriter used by the migration scripts (BRIDGE_* -> KB_*)
├── migrate_env_prefix.py     # Env-file rewriter used by the migration scripts (KB_* -> BELPHEGOR_*)
├── migrate_to_toml.py        # Explicit env -> config.toml converter (install/migrate)
├── config.py                 # TOML config loader/writer (secrets, flat env view)
├── config.example.toml       # Sectioned template for ~/.config/belphegor/config.toml
└── .gitignore                # venv, bytecode, cloned repos, image CA bundle, board store
```

---

## Fresh-Machine Setup Plan

### Prerequisites
- Linux (tested on EndeavourOS / Arch with COSMIC desktop)
- `uv`, `agy` (authenticated), `git`, `python3 (3.11+)`, `openssl`, `notify-send`
- Optional: `docker` + `docker compose` only if you use containerized Claude Code (the board itself needs no Docker).
- Optional CLIs for approved access grants: `gh`, `aws`, `az`. Each access tool lives in `tools/<name>.py`; set `BELPHEGOR_TOOLS` in `~/.config/belphegor/config.toml` to limit which ones this machine offers (unset = all available).

### Step 1 — Built-in board storage (no services)
The board lives in a local SQLite file, created automatically on first start:
- **Database:** `~/.local/share/belphegor/board/board.sqlite3` (override with `[paths] board_db` or `BELPHEGOR_BOARD_DB`)
- **Attachments:** `~/.local/share/belphegor/board/attachments/` (override with `[paths] board_attachments` or `BELPHEGOR_BOARD_ATTACHMENTS`)

There is no board server, PostgreSQL, or Docker Compose stack to start, and no second port.

### Step 2 — Bootstrap (one config file)
```bash
git clone https://github.com/BryantTseng/Belphegor.git ~/workspace/belphegor
~/workspace/belphegor/install.sh
```
This links `~/workspace/belphegor` to the repository, creates `~/.config/belphegor/config.toml`
from `config.example.toml` (`chmod 600` in a `700` dir), generates the secrets, installs and
enables `belphegor.service` (it does not start it), and links the bundled skill. Re-running it
never overwrites existing values. If a legacy `~/.config/belphegor/env` exists, `install.sh`
converts it with `migrate_to_toml.py` first.

### Step 3 — Configure
Edit **`~/.config/belphegor/config.toml`**. It is the only file you edit (sectioned TOML with
native types; the legacy `env` file is only a fallback):
```toml
[runtime]
public_url = "http://localhost:8787"   # the address you open in a browser
port = 8787                            # must match public_url
board_provider = "builtin"

[board]
default_board_name = "General"
trigger_label = "agy"
```
The console is served at `/` and the native board at `/kanban` on this host and port. The built-in
SQLite store and attachments live under `~/.local/share/belphegor/board/` by default; set
`[paths] board_db` / `board_attachments` (or `BELPHEGOR_BOARD_DB` / `BELPHEGOR_BOARD_ATTACHMENTS`)
only if you want another location. There is no separate board port or server process.

### Step 3b — Skill (agent board CLI)
The agent-facing skill ships in this repo at `skills/belphegor/`: `SKILL.md` (board semantics and
safety guardrails) plus `scripts/belphegor.py` (the board CLI that reads `config.toml`, opens the
built-in SQLite provider directly, and never prints secrets). `install.sh` links it into `~/.config/opencode/skills/belphegor`,
`~/.claude/skills/belphegor`, and the workspace skill dirs when present, removing stale
`kanban-bridge` and previous `kb-agent` links.

Containerized Claude mounts this repo's `skills/` directory as a single read-only bind.
`BELPHEGOR_SKILLS_DIR` is an explicit override: point it at another skills directory (for example
a merged directory that adds project-specific skills next to `belphegor`) and that directory
is mounted instead:

```bash
mkdir -p ~/workspace/belphegor/skills-merged
ln -sfn ~/workspace/belphegor/skills/belphegor ~/workspace/belphegor/skills-merged/belphegor
# BELPHEGOR_SKILLS_DIR=~/workspace/belphegor/skills-merged
```

### Step 4 — Start the Bridge
```bash
systemctl --user start belphegor.service
systemctl --user status belphegor.service
curl -sf http://127.0.0.1:8787/health
```
On startup the bridge opens (and seeds, when empty) the built-in SQLite board with the default
**General** board, standard columns, and labels. No external board service is started.


Open **`[runtime] public_url` + `/kanban`** (default **http://localhost:8787/kanban**), create a card in **To-Do**, and attach the trigger label (`[board] trigger_label`). The legacy `/board` URL redirects here.

---

## Migrating from kanban-bridge

```bash
cd /path/to/Belphegor     # this repository checkout
./migrate.sh --dry-run     # preview, change nothing
./migrate.sh               # migrate, install, enable and start
```

Flags: `--dry-run` (preview), `--no-start` (install/enable but don't start), `--build-image`
(also build the `kb-agent:latest` image with `BELPHEGOR_CONTAINER_CLI`).

What it does, in order:

- preflights Linux + systemd, `python3`, `curl`, a free port (or the old service holding it),
  and that the intermediate `kb-agent.service` is not already active;
- stops the old `kanban-bridge.service` before touching config, so no run can rewrite the
  config files mid-migration;
- moves `~/.config/kanban-bridge` to `~/.config/kb-agent` (or backs the old dir up with a
  timestamp when both exist, then links the old path for compatibility);
- rewrites `~/.config/kb-agent/env` with `migrate_env.py` (legacy `BRIDGE_*` keys, legacy paths,
  legacy image name → `kb-agent:latest`) and then `migrate_env_prefix.py` (`KB_*` →
  `BELPHEGOR_*`). This creates a mode-`600` timestamped backup next to
  it whenever the rewrite changes anything (always for a legacy file):
  `~/.config/kb-agent/env.bak.<timestamp>`;
- converts the rewritten env file into `~/.config/kb-agent/config.toml` with
  `migrate_to_toml.py` (sectioned TOML, native types, `[secrets]` kept 0600). The legacy `env`
  file is retained as a fallback, so the bridge keeps working either way;
- disables and deletes the old unit file;
- moves `~/.local/share/kanban-bridge` → `~/.local/share/kb-agent` and the old repos directory
  into `~/workspace/kb-agent/repos` when the destination is empty (these are **moved**, not
  backed up);
- repoints/creates the compatibility symlinks, then runs `install.sh` with
  `BELPHEGOR_ALLOW_LEGACY_CONFIG=1` (its explicit opt-in: a plain `./install.sh` still refuses to
  run over a legacy config and points at `./migrate_to_belphegor.sh`), starts the current
  `belphegor.service` unless `--no-start`, and polls `/health` for up to 60 s.

This first upgrade lands on the previous `kb-agent` config/state paths but already installs the
current `belphegor.service`. Run `./migrate_to_belphegor.sh` afterwards to finish the rename
(next section): it stops the intermediate `belphegor.service`, moves the config/state/workspace,
and restarts it.

It never prints env values and never starts, stops, or restarts the board store.

**Rollback:** restore the legacy env backup and stop using the TOML config:
```bash
cp ~/.config/kb-agent/env.bak.<timestamp> ~/.config/kb-agent/env
mv ~/.config/kb-agent/config.toml ~/.config/kb-agent/config.toml.migrated   # or delete it
```
If a `config.toml.bak.<timestamp>` exists (created when converting an existing TOML file),
restore that instead. If both config dirs existed before migration, a
`~/.config/kanban-bridge.bak.<timestamp>` copy also exists. State and repos were **moved**, so
move them back if needed. The old unit file was deleted; re-install it from your previous
dotfiles checkout and re-enable `kanban-bridge.service`.

## Migrating from kb-agent

```bash
cd /path/to/Belphegor     # this repository checkout
./migrate_to_belphegor.sh --dry-run     # preview, change nothing
./migrate_to_belphegor.sh               # migrate, install, enable and start
```

Flags: `--dry-run` (preview), `--no-start` (install/enable but don't start), `--build-image`
(also build the `belphegor:latest` image with `BELPHEGOR_CONTAINER_CLI`).

What it does, in order:

- preflights Linux + systemd, `python3`, `curl`, a free port (or the old service holding it),
  and that `belphegor.service` is not already active — except in the normal
  `migrate.sh` hand-off, where `belphegor.service` is running against the intermediate
  `~/.config/kb-agent` config; that unit is stopped automatically and the migration continues;
- stops `kb-agent.service` before touching config, so no run can rewrite the config files
  mid-migration; the old unit is disabled and removed only after the rest succeeds;
- moves `~/.config/kb-agent` to `~/.config/belphegor` (or backs the old dir up with a mode-`700`
  timestamp when both exist), then leaves `~/.config/kb-agent` as a compatibility symlink;
- atomically rewrites `~/.local/share/kb-agent` → `~/.local/share/belphegor`,
  `~/workspace/kb-agent` → `~/workspace/belphegor`, and `kb-agent:latest` → `belphegor:latest`
  inside `config.toml` and the legacy `env` (mode-`600` timestamped backups;
  values are never printed), then runs `migrate_env_prefix.py` on an existing env file
  (`KB_*` → `BELPHEGOR_*`);
- moves `~/.local/share/kb-agent` → `~/.local/share/belphegor` (leaves the old directory in
  place when both exist);
- repoints `~/workspace/belphegor` at the repo, carries cloned repos over when the old
  workspace was a real directory, and leaves `~/workspace/kb-agent` as a compatibility symlink;
- disables and removes the old unit, runs `install.sh`, retags `kb-agent:latest` →
  `belphegor:latest` when the old image exists (or builds it with `--build-image`), starts
  `belphegor.service` unless `--no-start`, and polls `/health` for up to 60 s.

It never prints config values and never starts, stops, or restarts the board store.

**Rollback:** stop `belphegor.service`, reinstall the old unit from your previous checkout, and
restore any `.bak.<timestamp>` files next to the migrated config. State and repos were **moved**
(not backed up); move them back if needed.

## Legacy compatibility

During and after migration these paths keep working:

- `~/workspace/kanban-bridge` → symlink to `~/workspace/belphegor`
- `~/.config/kanban-bridge` → symlink to `~/.config/belphegor`
- `~/workspace/kb-agent` → symlink to `~/workspace/belphegor`
- `~/.config/kb-agent` → symlink to `~/.config/belphegor`

Old service/unit names (`kanban-bridge.service`, `kb-agent.service`) are not supported after
migration; the migration scripts rewrite the legacy config/env files, and `migrate_to_belphegor.sh`
retags `kb-agent:latest` as `belphegor:latest`.

---

## Daily Operations & Backups

### Service Management (Linux `systemd` vs. macOS `run.sh`)
- **Linux (`systemd` user service):**
  ```bash
  systemctl --user status|restart|stop belphegor
  journalctl --user -u belphegor -f
  ```
- **macOS (`run.sh`):**
  ```bash
  ~/workspace/belphegor/run.sh
  ```
  Set `[runtime] notify = "off"` in `~/.config/belphegor/config.toml` to suppress desktop notifications.
  Behind corporate TLS inspection (e.g. Netskope/Zscaler), place your PEM CA bundle at `~/workspace/belphegor/agent/ca-bundle.pem` (gitignored) before building `belphegor:latest`.

### Versioning
The root `VERSION` file is the intentional semver base and the only version file you edit. At runtime `version.py` appends git-derived build metadata — `0.1.0+build.<commit-count>.<short-sha>`, plus `.dirty` when tracked files have uncommitted changes — so the displayed version advances with every commit without rewriting `VERSION`. The value is exposed at `/health` and `/api/status`, shown in the console header, and surfaced as the read-only `BELPHEGOR_VERSION` setting. Set the `BELPHEGOR_VERSION_BUILD` **process environment variable** to `off` (also `0`/`false`/`no`) to display the plain base version; it is not a `config.toml` key because `version.py` is imported before the runtime copies config into the environment. A checkout without git (or with no commits) also falls back to the plain base. Bump the base through the CLI instead of editing by hand:

```bash
python3 bump_version.py patch|minor|major   # 0.1.0 -> 0.1.1 / 0.2.0 / 1.0.0
python3 bump_version.py --set 1.2.3          # pin an exact version
python3 bump_version.py patch --dry-run      # print the result without writing
```

Because `VERSION` is watched, bumping it triggers the same graceful auto-reload as a Python source change.

### Backup & Restore
State lives in four places:
1. **Board SQLite DB:** `~/.local/share/belphegor/board/board.sqlite3` (plus its `-wal`/`-shm`
   siblings while the bridge runs). Take a consistent copy with SQLite's backup command rather
   than copying a live file:
   ```bash
   mkdir -p ~/backups/belphegor
   python3 -c 'import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d)' \
     "$HOME/.local/share/belphegor/board/board.sqlite3" \
     "$HOME/backups/belphegor/board-$(date +%F).sqlite3"
   ```
   Restore (stop the bridge first so it reopens the restored file):
   ```bash
   systemctl --user stop belphegor
   cp ~/backups/belphegor/board-YYYY-MM-DD.sqlite3 ~/.local/share/belphegor/board/board.sqlite3
   systemctl --user start belphegor
   ```
2. **Board attachments:** `~/.local/share/belphegor/board/attachments/` (archive it with the DB so
   comment links keep resolving).
3. **Task git repos & host audit logs:** `~/workspace/kanban-tasks/`, `~/.local/share/belphegor/logs/`,
   and `~/.local/share/belphegor/reports/`.
4. **Secrets (back up encrypted only, e.g. `restic`/`borg`):** `~/.config/belphegor/`.

---

## Migrating from Planka

If this machine still has the old Planka-backed install, import its boards, cards, comments,
checklists, attachments, and timestamps into the built-in store with the one-time read-only
importer:

```bash
python3 scripts/import_planka.py --dry-run   # report counts, write nothing
python3 scripts/import_planka.py             # import into the built-in SQLite store
```

Run the importer while Planka is still reachable, verify the counts and a few cards (including a
session footer and an attachment), then stop the bridge, set `[runtime] board_provider = "builtin"`,
remove the old board-service `PLANKA_*` keys and generated secrets, and restart. Keep the Planka database/volume backup
until you have confirmed the import; rollback is restoring that backup and the previous config.
The importer preserves existing board/list/card/comment/attachment IDs so task directories, branch
names, and report links keep working.

---

## Using Claude Code (`BELPHEGOR_AGENT_PROVIDER=claude`)

You can run the exact same local board, `/setup` intake, `plan-first` gate, git worktrees, and manual auditing with **Claude Code** instead of `agy`:

### Option A — Isolated Docker Containers + Auth Proxy *(default)*
Containers never see your real `CLAUDE_OAUTH_TOKEN`; each run receives a per-run secret valid only at the bridge's local proxy (`:8788`), which swaps in the real token upstream.

1. **Build the agent image:**
   ```bash
   docker build -t belphegor:latest ~/workspace/belphegor/agent/
   docker run --rm belphegor:latest sh -c 'claude --version; gh --version; aws --version; az version'
   ```
2. **Generate a Claude OAuth token** in your own terminal (`claude setup-token`) and add it to `~/.config/belphegor/config.toml`:
   ```toml
   [runtime]
   agent_provider = "claude"

   [containers]
   claude_mode = "docker"
   # On Linux rootless Docker so container-created files stay owned by your host UID:
   # docker_net = "host"
   # docker_user = "0:0"

   [board]
   # Optional: rename trigger/bot from agy -> claude
   # trigger_label = "claude"
   # bot_username = "claude"

   [secrets]
   claude_oauth_token = "<token-from-claude-setup-token>"
   ```
3. **Restart the bridge:**
   ```bash
   systemctl --user restart belphegor.service
   curl -sf http://127.0.0.1:8787/health   # -> {"ok": true, "board": "builtin", "agent": "claude"}
   ```

### Option B — Host Claude CLI (`BELPHEGOR_CLAUDE_MODE=host`)
Skip Docker and the auth proxy when cards need local toolchains (e.g. Rust/Cargo or rootless Docker integration tests):
```toml
[runtime]
agent_provider = "claude"

[containers]
claude_mode = "host"
```
Uses your local `claude` CLI login directly in `cwd` (stripping all bridge secrets from the child environment).

---

## Core skills (default on)

The core skill pack ships in-tree under `skills/` (`belphegor`, `kb-investigation`,
`kb-verification`, `kb-diagram`). `BELPHEGOR_SKILLS` is the single switch:

```toml
[skills]
skills = "on"    # "off" disables core-skill projection for a bare run
```

With `on` (the default) the bridge pre-loads skills by phase: planning pulls in
`kb-investigation`, while implement/review pulls in `kb-verification`. The pack
is projected per provider — OpenCode gets skill paths in its task config, Claude
Docker mode mounts the skills, and `agy` gets `.agents` symlinks in the task
worktree. Prompts carry a provenance footer naming the skills used, and diagrams
are always preferred for architecture/flow work. Project repos own their own
skills (out of scope here). Check `GET /api/skills/status` for the active state.

---

## Tests

```bash
python3 -m unittest discover -s tests -q
bash -n install.sh migrate.sh migrate_to_belphegor.sh run.sh
python3 -m compileall -q .
```

The suite is offline-safe (no network or live board-service calls).

---

## Adding New Providers Later

- **New Board (`BoardProvider`):** Implement `providers/<board>.py`, register in `providers/__init__.py`, set `[runtime] board_provider = "<board>"` in `~/.config/belphegor/config.toml`, and restart `belphegor.service`.
- **New Agent (`AgentProvider`):** Implement `providers/<agent>.py`, register in `providers/__init__.py`, set `[runtime] agent_provider = "<agent>"` in `~/.config/belphegor/config.toml`, and restart `belphegor.service`.
