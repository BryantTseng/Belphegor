---
name: belphegor
description: >-
  Operate, inspect, debug, modify, and back up the built-in local kanban board
  (SQLite) and the local Belphegor service (default install at
  `~/workspace/belphegor/`; adjust if installed elsewhere). Supports Agy,
  Claude Code, and OpenCode (`BELPHEGOR_AGENT_PROVIDER=agy|claude|opencode`). Trigger
  whenever listing/creating/moving/
  commenting on kanban cards, checking board or Belphegor status, managing the
  Belphegor systemd service, inspecting kanban task directories, or adding
  new board, agent, or access-tool providers (e.g. Trello, Linear, Claude, kubectl).
---

# Belphegor (default install at `~/workspace/belphegor/`; adjust if installed elsewhere)

A **built-in local board** (stdlib SQLite + on-disk attachments; no board server, PostgreSQL, or Docker) bridged to headless **Agy (`agy --sandbox`)**, **Claude Code (`claude`)**, or **OpenCode** sessions via pluggable `BoardProvider` and `AgentProvider` interfaces (`BELPHEGOR_AGENT_PROVIDER=agy|claude|opencode`). The UI is the native React board at `/kanban`.

## Critical Safety Rules

1. **Always ask before creating/triggering cards:** Whenever the user asks you to create a kanban card (and didn't already specify these), explicitly ask:
   - **Workspace mode:** existing repo (`--repo clerk` / `--repo dotfiles`) in **`--workspace worktree`** *(isolated branch, safe for parallel cards, the default)* or **`--workspace scratch`** *(standalone folder)*?
   - **Start now?** Attach **`--trigger`** (`agy`) immediately or leave unstarted in Backlog/To-Do?
   Every card is **`plan-first` + orchestrated** — the CLI always attaches both labels; explicit approval unlocks implementation without swapping labels. `direct` / `just-do-it` are retired: the flags are accepted only for compatibility and ignored (a warning is printed), so never present them as execution-mode choices.
2. **Trigger label starts real runs:** Adding the configured trigger label (`BELPHEGOR_TRIGGER_LABEL`, e.g. `agy` or `claude`) to any open card outside **Backlog** starts the bridge flow (cards in **Backlog** stay parked/ignored until moved out). Every card is `plan-first` + `orchestrator` and infers its workspace from the board; the bridge only posts a zero-token `⚙️ Configure this run` prompt (`/setup?...`) and waits in **Need Action** when the workspace truly cannot be inferred. Never pass `--trigger` / `--confirm-trigger` unless explicitly instructed by the user.
3. **Never touch session metadata:** Cards persist their conversation ID as an invisible Markdown comment `<!-- <provider>-session:<conversation-id> -->` (`agy-session` or `claude-session`) at the bottom of the card description. Never add, edit, or delete it manually (`scripts/belphegor.py edit` preserves whichever marker exists automatically).
4. **Never grant access or click approvals:** `access:*` labels (e.g. `access:gh`, `access:azure`, `access:aws:<profile>`, `access:aws-elevated:<profile>`) and `/access?...` approval links are strictly the user's to grant. Never add `access:*` labels, post `approve`/`deny` comments, or POST to `/access`. Which items exist depends on the machine: only tools listed in `[tools] enabled` (or all available when empty) are offered (see **Access Tools** below).
5. **Never print secrets:** `~/.config/belphegor/config.toml` (the `[secrets]` section) holds tokens/secrets (`chmod 600`). Never echo or log its contents. A legacy `~/.config/belphegor/env` is only a fallback.

## Operating the Board (`scripts/belphegor.py`)

Always prefer the bundled helper CLI. It reads `~/.config/belphegor/config.toml`, opens the built-in SQLite provider directly (the bridge does **not** need to be running), and enforces all safety guardrails in code:

```bash
BELPHEGOR=~/workspace/belphegor/skills/belphegor/scripts/belphegor.py  # adjust if installed elsewhere

# Check the local board store + bridge health (bridge may be down)
$BELPHEGOR health

# List all columns and cards (add --json for machine-readable output)
$BELPHEGOR board
$BELPHEGOR board --json

# Inspect a card's details and full comment thread
$BELPHEGOR show <card_id>

# Create a card (defaults to Backlog, does NOT start an agent run)
$BELPHEGOR create "Task title" --desc "Details..." --list "To-Do"

# Create a repo-backed card (isolated git worktree of clerk; every card is plan-first + orchestrated)
$BELPHEGOR create "Backtest feature" --desc "Details..." --list "To-Do" --repo clerk --workspace worktree

# Create a card with the defaults (plan-first + orchestrator; worktree inferred from the board)
$BELPHEGOR create "Backtest feature" --desc "Details..." --list "To-Do" --repo clerk

# Create a multi-module refactor card (the agent acts as orchestrator, delegating coding & review to subagents)
$BELPHEGOR create "Multi-module refactor" --desc "Details..." --list "To-Do" --repo clerk --workspace worktree

# --direct / --just-do-it are retired; accepted for compatibility but ignored (a warning is printed).

# Create AND immediately start an agent run (ONLY when user explicitly asks!)
$BELPHEGOR create "Task title" --desc "Details..." --list "To-Do" --repo clerk --workspace worktree --trigger

# Move a card between columns (e.g. back to To-Do for a re-run)
$BELPHEGOR move <card_id> "To-Do"

# Audit is NOT a CLI command: open the card detail drawer in the native board (/kanban) and
# click "🔍 Audit" in the drawer header or Details tab, or "🔍 Run Audit" in the report panel.
# This CLI has no audit command - never simulate an audit by moving a card between columns.

# Edit title/description (automatically preserves <!-- agy-session:... -->)
$BELPHEGOR edit <card_id> --desc "Updated details"

# Post a comment (resumes the card's agent session if triggered)
$BELPHEGOR comment <card_id> "Please also add unit tests."

# Manage non-access labels (--confirm-trigger required for 'agy')
$BELPHEGOR label <card_id> add <label>
$BELPHEGOR label <card_id> remove <label>

# Manage native card checklists
$BELPHEGOR checklist <card_id> add "Build Docker image" --list "Implementation"
$BELPHEGOR checklist <card_id> check "Build Docker image"
$BELPHEGOR checklist <card_id> uncheck "Build Docker image"

# Delete a card (the built-in provider reports a clear error; use the /kanban UI)
$BELPHEGOR delete <card_id>
```

## Board & Columns (built-in SQLite)

The CLI stores the board in a local SQLite database and resolves lists/labels dynamically from it, so it works across Linux and macOS installations without hardcoded IDs.

- **UI:** the native board at `[runtime] public_url` + `/kanban` (default `http://localhost:8787/kanban`). The legacy `/board` URL redirects there. Never assume a host or port; read `[runtime] public_url`.
- **Storage:**
  - Database: `~/.local/share/belphegor/board/board.sqlite3` (override `[paths] board_db` / `BELPHEGOR_BOARD_DB`)
  - Attachments: `~/.local/share/belphegor/board/attachments/` (override `[paths] board_attachments` / `BELPHEGOR_BOARD_ATTACHMENTS`)
  - Run journals, transcripts, logs, and reports stay in `~/.local/share/belphegor/` (`runs/`, `logs/`, `reports/`).
- **Backup & restore:** take a consistent SQLite backup (stdlib Python, no `sqlite3` CLI needed) rather than copying a live file:
  ```bash
  mkdir -p ~/backups/belphegor
  python3 -c 'import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d)' \
    "$HOME/.local/share/belphegor/board/board.sqlite3" \
    "$HOME/backups/belphegor/board-$(date +%F).sqlite3"
  tar -C ~/.local/share/belphegor/board -czf ~/backups/belphegor/attachments-$(date +%F).tar.gz attachments
  ```
  Restore while the bridge is stopped: copy the `.sqlite3` file back to `board.sqlite3`, extract `attachments/`, then start the bridge.
- **Migrating from Planka:** run `python3 scripts/import_planka.py --dry-run`, then the real import while the old Planka instance is still reachable. It preserves board/list/card/comment/attachment IDs; keep the old backup until the imported counts and a few cards are verified.

| Order | List | Role |
| :---: | :--- | :--- |
| 1 | Backlog | **Parked / drafts** — ignored by the bridge even with the trigger label until moved out (`[board] backlog_bucket`) |
| 2 | To-Do | Ready to run; moves to **Queue** when every run slot is busy |
| 3 | Queue | **Waiting for a free run slot** (`[runtime] max_concurrent` / `BELPHEGOR_MAX_CONCURRENT`); auto-moved onward when a slot frees (`[board] queue_bucket` / `BELPHEGOR_QUEUE_BUCKET`). On restart: a queued audit returns to Need Action, a queued run/plan returns to To-Do, and an unmarked Queue card goes to Need Action for a re-drag. |
| 4 | Planning | **Plan-first / orchestrator phase** — gather info, write the spec, ask clarifying questions; no production changes yet. Dragging a trigger-labeled card here enqueues a plan run (like Doing / Need Action). |
| 5 | Need Action | Question, approval, access request, `/setup`, or failure — **and** finished runs (`STATUS: DONE`) plus every audit result (clean or flagged) awaiting user review |
| 6 | Doing | Actively running the implementation (30s progress updates) |
| 7 | Done | **Closed** column — cards here count as completed; **user-only** (drag manually or comment `done` / `mark done`). The bridge creates it as `closed` and repairs existing `Done` lists that are still `active` at startup. |

**Audits are on demand, not a column.** Open the card detail drawer and click **🔍 Audit** (drawer header or **Details** tab), or **🔍 Run Audit** in the report panel. The audit is read-only, covers the parent run **and** every spawned subagent, and appends a **💰 Estimated Cost** breakdown to the audit comment. It **always returns the card to Need Action**: a clean pass attaches the `audited` label, while findings show as red `audit:<flag>` labels plus the audit comment — there is no **Flagged** column. Re-audit any time from the same button. The old `Auditing` / `Flagged` lists are retired: on bridge startup their cards are moved to **Need Action** and both lists are deleted (automatic migration, no user action needed). Cards never move to **Done** automatically, and merge/deploy steps stay human.

## Paths, Repo Worktrees, Service Management & Backups

- **Source of truth:** this repository, checked out at `~/workspace/belphegor/` by default (adjust if installed elsewhere; the old `kanban-bridge` package now lives here).
- **Task repos & worktrees:**
  - Dedicated bridge repos dir: `~/workspace/belphegor/repos/<name>` (auto-discovered via `BELPHEGOR_REPOS_ROOT`; keeps the user's personal `~/workspace` untouched).
  - Scratch cards: `~/workspace/kanban-tasks/task-<id>-<slug>/`
  - Repo-backed cards (`repo:<name>` + `worktree`): isolated `git worktree` at `~/workspace/kanban-tasks/<repo>-task-<id>-<slug>/` on branch `<slug>` (from the card title; numeric suffix on collision, no `kanban/` prefix) with shared `CARGO_TARGET_DIR`. Existing worktrees keep their legacy `kanban/<id-tail>-<slug>` branch, which PR discovery still recognizes. Clean up after PR merge with `git -C ~/workspace/belphegor/repos/<repo> worktree remove <path>`. Legacy `in-place` cards still run directly inside the repo.
- **Plan-first workflow:** Every card runs **`plan-first` + `orchestrator`**; the **bridge** enforces both before each run and the agent never chooses plan vs implement. The agent explores the codebase and writes the spec/Q&A without touching production code; only an explicit approval command (`do it`, `proceed`, `go ahead`, `implement`, `start implementing`, or `LGTM — implement`) unlocks implementation. Approval is recorded in the run journal and does **not** swap any label — `plan-first` + `orchestrator` stay attached. Bare `ok` / `yes` / `approved` are Q&A answers, not approval, and the gate reads only the latest genuine user comment. `direct` / `just-do-it` are retired and ignored. The orchestrator never edits code itself and reports the task blocked (`NEEDS_INPUT`) if subagents fail.
- **Live Checklists (`Subagents & Tasks`):** Subagents, swarm workers, workflows, backgrounded commands (`agy`), and `Agent`/`Task`/`TodoWrite` calls (`claude`) automatically stream live into a native `Subagents & Tasks` checklist on the card and check off when finished; on `opencode`/`claude`, subagent items appear as `[subagent] <role> · <description>` (role = agent type, e.g. `general` / `explore` / `reviewer`), while `agy` labels are already role-first, e.g. `[subagent] API Auditor (self)`.
- **Two-Way Card Attachments:** Card attachments are copied into `<task-dir>/.kanban-attachments/` (git-excluded) before each run so agents can inspect images/PDFs/files; agents can emit `ATTACH: <path>` to upload generated images/files directly onto the card.
- **Host audit logs:** `~/.local/share/belphegor/logs/<conversation-id>.jsonl`
- **Bridge service commands** (the bridge always runs on this machine):
  ```bash
  lsof -iTCP:8787 -sTCP:LISTEN
  curl -sf http://127.0.0.1:8787/health
  # Linux (systemd):
  systemctl --user status|restart|stop belphegor
  journalctl --user -u belphegor -f
  # macOS (standalone runner):
  ~/workspace/belphegor/run.sh
  ```
- **Editing `bridge.py`, `providers/*.py`, or `tools/*.py`** triggers graceful drain + exit `3`, and systemd restarts automatically.
- **Access Tools (`tools/`):** each external CLI or credential source is one module (`tools/gh.py`, `tools/azure.py`, `tools/aws.py` for `aws` and `aws-elevated`) built on `AccessTool`. Set `[tools] enabled = ["gh", "aws"]` in `~/.config/belphegor/config.toml` to limit which tools this machine offers; unset/empty = every tool whose `available()` check passes (e.g. `gh` on PATH, `~/.azure` present, AWS profiles found). Tools only control what agents may request and what credentials a run receives. They don't install anything, and the agent image (`agent/Dockerfile`) ships all of its CLIs regardless. To add a tool: create `tools/<name>.py`, register it in `_tool_classes()` in `tools/__init__.py`, and add it to `[tools] enabled` if you restrict the list.
- **Backup the board** (database + attachments) with the SQLite `.backup` command and an archive of `attachments/` shown above; also back up `~/.config/belphegor/` encrypted and the task dirs/logs if you want full history.
