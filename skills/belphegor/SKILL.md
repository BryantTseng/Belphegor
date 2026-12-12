---
name: belphegor
description: >-
  Operate, inspect, debug, modify, and back up the built-in local kanban board
  (SQLite) and the local Belphegor service (default install at
  `~/workspace/belphegor/`; adjust if installed elsewhere). Supports Claude
  Code and OpenCode (`BELPHEGOR_AGENT_PROVIDER=claude|opencode`). Trigger
  whenever listing/creating/moving/
  commenting on kanban cards, checking board or Belphegor status, managing the
  Belphegor systemd service, inspecting kanban task directories, or adding
  new board or agent providers, or declaring an access tool (e.g. Trello, Linear, Claude, kubectl).
---

# Belphegor (default install at `~/workspace/belphegor/`; adjust if installed elsewhere)

A **built-in local board** (stdlib SQLite + on-disk attachments; no board server, PostgreSQL, or Docker) bridged to headless **Claude Code (`claude`)** or **OpenCode** sessions via pluggable `BoardProvider` and `AgentProvider` interfaces (`BELPHEGOR_AGENT_PROVIDER=claude|opencode`). The UI is the native React board at `/kanban`, and opening `[runtime] public_url` lands there.

## Installing this skill

Belphegor does **not** install, copy, or symlink this skill — `install.sh` never touches any provider skill directory. To let agents load it, add this directory yourself:

- Claude Code: copy or symlink `skills/belphegor/` into `~/.claude/skills/`.
- OpenCode: copy or symlink it into `~/.config/opencode/skills/`.
- Per repo: copy or symlink it into that repo's `.claude/skills/`.

The `kb-investigation` / `kb-verification` / `kb-diagram` skills are not shipped here; add your own globals if you want them. The board CLI itself lives at `scripts/belphegor.py` in this checkout (or through the `~/workspace/belphegor` symlink).

## Critical Safety Rules

1. **Always ask before creating/triggering cards:** Whenever the user asks you to create a kanban card (and didn't already specify these), explicitly ask:
   - **Target:** which repo (`--repo clerk` / `--repo dotfiles`) or board? The CLI only tags the repo (`repo:<name>`); the board decides the workspace — a repo/workdir board gets an isolated worktree *(safe for parallel cards)*, a general board gets a standalone scratch folder.
   - **Start now?** Attach **`--trigger`** (`ai`) immediately or leave unstarted in Backlog/To-Do?
   Every card runs **plan-first + orchestrated** automatically — no `plan-first`/`orchestrator`/`worktree`/`scratch` labels are attached, and explicit approval unlocks implementation.
2. **Trigger label starts real runs:** Adding the configured trigger label (`BELPHEGOR_TRIGGER_LABEL`, e.g. `ai` or `claude`) to any open card outside **Backlog** starts the bridge flow (cards in **Backlog** stay parked/ignored until moved out). Every card runs plan-first + orchestrated automatically (no labels) and takes its workspace from the board; the bridge only posts a zero-token `⚙️ Configure this run` prompt (`/setup?...`) and waits in **Need Action** when the workspace truly cannot be inferred. Never pass `--trigger` / `--confirm-trigger` unless explicitly instructed by the user.
3. **Never touch session metadata:** Cards persist their conversation ID as an invisible Markdown comment `<!-- <provider>-session:<conversation-id> -->` (`claude-session` or `opencode-session`) at the bottom of the card description. Never add, edit, or delete it manually (`scripts/belphegor.py edit` preserves whichever marker exists automatically).
4. **Never grant access or click approvals:** `access:*` labels (e.g. `access:gh`, `access:kubectl`) and `/access?...` approval links are strictly the user's to grant. Never add `access:*` labels, post `approve`/`deny` comments, or POST to `/access`. No tool is built in: the user declares each one in a `[tools.<name>]` table in `~/.config/belphegor/config.toml` (see **Access Tools** below), and agents only request an item with `ACCESS_REQUEST: <kind>`.
5. **Never print secrets:** `~/.config/belphegor/config.toml` (the `[secrets]` section) holds tokens/secrets (`chmod 600`). Never echo or log its contents.

## Operating the Board (`scripts/belphegor.py`)

Always prefer the board CLI. It reads `~/.config/belphegor/config.toml`, opens the built-in SQLite provider directly (the bridge does **not** need to be running), and enforces all safety guardrails in code:

```bash
BELPHEGOR=~/workspace/belphegor/scripts/belphegor.py  # adjust if installed elsewhere

# Check the local board store + bridge health (bridge may be down)
$BELPHEGOR health

# List all columns and cards (add --json for machine-readable output)
$BELPHEGOR board
$BELPHEGOR board --json

# Inspect a card's details and full comment thread
$BELPHEGOR show <card_id>

# Create a card (defaults to Backlog, does NOT start an agent run)
$BELPHEGOR create "Task title" --desc "Details..." --list "To-Do"

# Create a repo-backed card (isolated git worktree of clerk; every card runs plan-first + orchestrated automatically)
$BELPHEGOR create "Backtest feature" --desc "Details..." --list "To-Do" --repo clerk

# Create a general-board card (standalone scratch workspace; plan-first + orchestrated automatically)
$BELPHEGOR create "Backtest feature" --desc "Details..." --list "To-Do"

# Create a multi-module refactor card (the agent acts as orchestrator, delegating coding & review to subagents)
$BELPHEGOR create "Multi-module refactor" --desc "Details..." --list "To-Do" --repo clerk

# Create AND immediately start an agent run (ONLY when user explicitly asks!)
$BELPHEGOR create "Task title" --desc "Details..." --list "To-Do" --repo clerk --trigger

# Move a card between columns (e.g. back to To-Do for a re-run)
$BELPHEGOR move <card_id> "To-Do"

# Audit is NOT a CLI command: open the card detail drawer in the native board (/kanban) and
# click "🔍 Audit" in the drawer header or Details tab, or "🔍 Run Audit" in the report panel.
# This CLI has no audit command - never simulate an audit by moving a card between columns.

# Edit title/description (automatically preserves <!-- opencode-session:... -->)
$BELPHEGOR edit <card_id> --desc "Updated details"

# Post a comment (resumes the card's agent session if triggered)
$BELPHEGOR comment <card_id> "Please also add unit tests."

# Manage non-access labels (--confirm-trigger required for the trigger label)
$BELPHEGOR label <card_id> add <label>
$BELPHEGOR label <card_id> remove <label>

# Manage native card checklists
$BELPHEGOR checklist <card_id> add "Build Docker image" --list "Implementation"
$BELPHEGOR checklist <card_id> check "Build Docker image"
$BELPHEGOR checklist <card_id> uncheck "Build Docker image"

# Permanently delete a card through the same guard and full purge as the drawer's
# Delete: the row, workspace/worktree, run journal, reports, verification receipt,
# prompt extra and attachment files go (session logs are kept). A live/plan/audit or
# claimed card is refused; a queued card is drained. The CLI sees journal-backed runs
# but not the bridge's in-memory queue claim, so stop a just-queued card first when
# the bridge is busy.
$BELPHEGOR delete <card_id>
```

## Board & Columns (built-in SQLite)

The CLI stores the board in a local SQLite database and resolves lists/labels dynamically from it, so it works across Linux and macOS installations without hardcoded IDs.

- **UI:** opening `[runtime] public_url` lands on the native board at `/kanban` (default `http://localhost:8787/kanban`); `/board` and the legacy `/ui` route redirect there. Never assume a host or port; read `[runtime] public_url`.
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

| Order | List | Role |
| :---: | :--- | :--- |
| 1 | Backlog | **Parked / drafts** — ignored by the bridge even with the trigger label until moved out (`[board] backlog_bucket`) |
| 2 | To-Do | Ready to run; moves to **Queue** when every run slot is busy |
| 3 | Queue | **Waiting for a free run slot** (`[runtime] max_concurrent` / `BELPHEGOR_MAX_CONCURRENT`); auto-moved onward when a slot frees (`[board] queue_bucket` / `BELPHEGOR_QUEUE_BUCKET`). On restart: a queued audit returns to Need Action, a queued run/plan returns to To-Do, and an unmarked Queue card goes to Need Action for a re-drag. |
| 4 | Need Action | Question, approval, access request, `/setup`, or failure — **and** finished runs (`STATUS: DONE`) plus every audit result (clean or flagged) awaiting user review |
| 5 | Planning | **Plan-first / orchestrator phase** — gather info, write the spec, ask clarifying questions; no production changes yet. Dragging a trigger-labeled card here enqueues a plan run (like Doing / Need Action). |
| 6 | Doing | Actively running the implementation (30s progress updates) |
| 7 | Done | **Closed** column — cards here count as completed; **user-only** (drag manually or comment `done` / `mark done`). The bridge creates it as `closed` and repairs existing `Done` lists that are still `active` at startup. |

**Audits are on demand, not a column.** Open the card detail drawer and click **🔍 Audit** (drawer header or **Details** tab), or **🔍 Run Audit** in the report panel. The audit is read-only, covers the parent run **and** every spawned subagent, and appends a **💰 Estimated Cost** breakdown to the audit comment. It **always returns the card to Need Action**: a clean pass attaches the `audited` label, while findings show as red `audit:<flag>` labels plus the audit comment — there is no **Flagged** column. Re-audit any time from the same button. Cards never move to **Done** automatically — close one with the drawer's green **✓ Done** button (zero tokens, no agent turn) — and merge/deploy steps stay human.

## Paths, Repo Worktrees, Service Management & Backups

- **Source of truth:** this repository, checked out at `~/workspace/belphegor/` by default (adjust if installed elsewhere).
- **Task repos & worktrees:**
  - Dedicated bridge repos dir: `~/workspace/belphegor/repos/<name>` (auto-discovered via `BELPHEGOR_REPOS_ROOT`; keeps the user's personal `~/workspace` untouched).
  - Scratch cards: `~/workspace/kanban-tasks/task-<id>-<slug>/`
  - Repo-backed cards (`repo:<name>`; worktree chosen by the board): isolated `git worktree` at `~/workspace/kanban-tasks/<repo>-task-<id>-<slug>/` on branch `<slug>` (from the card title; numeric suffix on collision, no `kanban/` prefix) with shared `CARGO_TARGET_DIR`. New cards never carry a `worktree`/`scratch` label; legacy `worktree` / `scratch` / `in-place` / `just-do-it` labels on older cards are still honored for routing. Existing worktrees keep their legacy `kanban/<id-tail>-<slug>` branch, which PR discovery still recognizes. Clean up after PR merge with `git -C ~/workspace/belphegor/repos/<repo> worktree remove <path>`. Legacy `in-place` cards still run directly inside the repo.
- **Plan-first workflow:** Every card runs **plan-first + orchestrated** automatically (no labels attached); the **bridge** enforces both before each run and the agent never chooses plan vs implement. The agent explores the codebase and writes the spec/Q&A without touching production code; only an explicit approval command (`do it`, `proceed`, `go ahead`, `implement`, `start implementing`, or `LGTM — implement`) unlocks implementation. Approval is recorded in the run journal and does **not** change the mode. Bare `ok` / `yes` / `approved` are Q&A answers, not approval, and the gate reads only the latest genuine user comment. `just-do-it` remains an accepted optional legacy label that maps a legacy card to `worktree` routing; it does not change mode/orchestration and is never attached to new cards. `direct` is retired. The orchestrator never edits code itself and reports the task blocked (`NEEDS_INPUT`) if subagents fail.
- **Live Checklists (`Subagents & Tasks`):** Subagents, swarm workers, workflows, backgrounded commands, and `Agent`/`Task`/`TodoWrite` calls automatically stream live into a native `Subagents & Tasks` checklist on the card and check off when finished; on `opencode`/`claude`, subagent items appear as `[subagent] <role> · <description>` (role = agent type, e.g. `general` / `explore` / `reviewer`).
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
- **Editing `bridge.py` or `providers/*.py`** triggers graceful drain + exit `3`, and systemd restarts automatically.
- **Access Tools (`[tools.<name>]`):** no tool is built in and none is offered until the user declares it in `~/.config/belphegor/config.toml`, one table per tool:

  ```toml
  [tools.gh]
  description = "GitHub CLI as the user"
  check = "gh auth status"                     # optional; exit 0 = available here
  env = { GH_TOKEN = "cmd:gh auth token" }     # literal, ~/path, or cmd:<shell>
  opens_pr = true                              # lets the bridge auto-request it before PR creation
  one_run = false                              # grant dropped after one run
  ```

  The table name is the item an agent requests (`ACCESS_REQUEST: gh`, names only on that line, reason on the next), and the user approves the signed `/access` link — agents never grant themselves access. For variants, declare one table each: `[tools.aws-dev]` with `env = { AWS_PROFILE = "dev" }`. Tools only control what an agent may request and what credentials a run receives. They don't install anything, so an agent that needs a CLI reports it as missing instead of installing it. Skills (yours, from `~/.claude/skills` or `~/.config/opencode/skills`) teach how to use each CLI — the bridge does not.
- **Backup the board** (database + attachments) with the SQLite `.backup` command and an archive of `attachments/` shown above; also back up `~/.config/belphegor/` encrypted and the task dirs/logs if you want full history.
