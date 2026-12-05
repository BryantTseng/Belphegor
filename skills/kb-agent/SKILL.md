---
name: kb-agent
description: >-
  Operate, inspect, debug, modify, and back up the Planka v2 <-> headless agent
  kanban board (local or remote) and the local kb-agent service (default install
  at `~/workspace/kb-agent/`; adjust if installed elsewhere). Supports Agy,
  Claude Code, and OpenCode (`KB_AGENT_PROVIDER=agy|claude|opencode`). Trigger
  whenever listing/creating/moving/
  commenting on kanban cards, checking board or kb-agent status, managing the
  kb-agent systemd service, inspecting kanban task directories, or adding
  new board, agent, or access-tool providers (e.g. Trello, Linear, Claude, kubectl).
---

# KB Agent (default install at `~/workspace/kb-agent/`; adjust if installed elsewhere)

**Planka v2** board (live WebSockets + PostgreSQL; may be hosted on this machine or remotely) bridged to headless **Agy (`agy --sandbox`)**, **Claude Code (`claude`)**, or **OpenCode** sessions via pluggable `BoardProvider` and `AgentProvider` interfaces (`KB_AGENT_PROVIDER=agy|claude|opencode`).

## Critical Safety Rules

1. **Always ask before creating/triggering cards:** Whenever the user asks you to create a kanban card (and didn't already specify these), explicitly ask:
   - **Workspace mode:** existing repo (`--repo clerk` / `--repo dotfiles`) in **`--workspace worktree`** *(isolated branch, safe for parallel cards, the default)* or **`--workspace scratch`** *(standalone folder)*?
   - **Execution mode:** **`--plan-first`** *(the default: explore, write spec & numbered Q&A before coding; the bridge selects it for every new card)*, **`--direct`** *(skip planning; orchestrator still on)*, or **`--just-do-it`** *(direct + worktree when a repo is resolvable (otherwise scratch) + orchestrator off — the only way to disable the orchestrator)*?
   - **Start now?** Attach **`--trigger`** (`agy`) immediately or leave unstarted in Backlog/To-Do?
   New cards default to `plan-first` + `orchestrator` (independent defaults; the bridge decides from labels before each run), so use `--direct` to skip planning while keeping the orchestrator, and pass `--just-do-it` only when the user explicitly wants to skip planning *and* turn delegation off.
2. **Trigger label starts real runs:** Adding the configured trigger label (`KB_TRIGGER_LABEL`, e.g. `agy` or `claude`) to any open card outside **Backlog** starts the bridge flow (cards in **Backlog** stay parked/ignored until moved out). New cards default to `plan-first` + `orchestrator` and infer their workspace from the board; the bridge only posts a zero-token `⚙️ Configure this run` prompt (`/setup?...`) and waits in **Need Action** when the workspace truly cannot be inferred. Never pass `--trigger` / `--confirm-trigger` unless explicitly instructed by the user.
3. **Never touch session metadata:** Cards persist their conversation ID as an invisible Markdown comment `<!-- <provider>-session:<conversation-id> -->` (`agy-session` or `claude-session`) at the bottom of the card description. Never add, edit, or delete it manually (`scripts/kb-agent.py edit` preserves whichever marker exists automatically).
4. **Never grant access or click approvals:** `access:*` labels (e.g. `access:gh`, `access:azure`, `access:aws:<profile>`, `access:aws-elevated:<profile>`) and `/access?...` approval links are strictly the user's to grant. Never add `access:*` labels, post `approve`/`deny` comments, or POST to `/access`. Which items exist depends on the machine: only tools listed in `[tools] enabled` (or all available when empty) are offered (see **Access Tools** below).
5. **Never print secrets:** `~/.config/kb-agent/config.toml` (the `[secrets]` section) and `~/.config/kb-agent/planka.env` hold tokens/secrets (`chmod 600`). Never echo or log their contents. A legacy `~/.config/kb-agent/env` is only a fallback.

## Operating the Board (`scripts/kb-agent.py`)

Always prefer the bundled helper CLI (it loads `[secrets] planka_api_key` from `~/.config/kb-agent/config.toml` silently, falling back to the legacy env file, and enforces all safety guardrails in code):

```bash
KB=~/workspace/kb-agent/skills/kb-agent/scripts/kb-agent.py  # adjust if installed elsewhere

# Check Planka API (at PLANKA_URL, may be remote) + bridge health
$KB health

# List all columns and cards (add --json for machine-readable output)
$KB board
$KB board --json

# Inspect a card's details and full comment thread
$KB show <card_id>

# Create a card (defaults to Backlog, does NOT start an agent run)
$KB create "Task title" --desc "Details..." --list "To-Do"

# Create a repo-backed, plan-first card (isolated git worktree of clerk, spec/Q&A before coding)
$KB create "Backtest feature" --desc "Details..." --list "To-Do" --repo clerk --workspace worktree --plan-first

# Create a card with the defaults (plan-first + orchestrator; worktree inferred from the board)
$KB create "Backtest feature" --desc "Details..." --list "To-Do" --repo clerk

# Create an orchestrator card (agent acts as coordinator, delegating coding & review to subagents)
$KB create "Multi-module refactor" --desc "Details..." --list "To-Do" --repo clerk --workspace worktree --direct --orchestrator

# Create a just-do-it card (direct + worktree when a repo is resolvable, otherwise scratch + orchestrator off; the only way to disable the orchestrator)
$KB create "Quick fix" --desc "Details..." --list "To-Do" --repo clerk --just-do-it
$KB create "Scratch note" --desc "Details..." --list "To-Do" --workspace scratch --just-do-it

# Create AND immediately start an agent run (ONLY when user explicitly asks!)
$KB create "Task title" --desc "Details..." --list "To-Do" --repo clerk --workspace worktree --plan-first --trigger

# Move a card between columns (e.g. drag to Auditing to trigger read-only audit)
$KB move <card_id> "Auditing"

# Edit title/description (automatically preserves <!-- agy-session:... -->)
$KB edit <card_id> --desc "Updated details"

# Post a comment (resumes the card's agent session if triggered)
$KB comment <card_id> "Please also add unit tests."

# Manage non-access labels (--confirm-trigger required for 'agy')
$KB label <card_id> add <label>
$KB label <card_id> remove <label>

# Manage native Planka checklists (Task Lists)
$KB checklist <card_id> add-list "Implementation"
$KB checklist <card_id> add "Build Docker image" --list "Implementation"
$KB checklist <card_id> check "Build Docker image"
$KB checklist <card_id> uncheck "Build Docker image"

# Delete a card
$KB delete <card_id>
```

## Board & Columns (Planka v2)

`scripts/kb-agent.py` resolves the board, lists, and labels dynamically from `~/.config/kb-agent/config.toml` (defaulting to the board matching `[board] trigger_label`, else `Agy`), so it works across Linux and macOS installations without hardcoded IDs.

- **UI / API:** the Planka URL from `[runtime] public_url` + `/board` (API at `/api` via `X-Api-Key`). Never assume a host or port; the bridge derives it from `[runtime] public_url` (default `http://localhost:8787/board`) and it can point to a remote Planka.
- **Bot user:** `BOT_USERNAME` (board `editor` role — handles moves, checklists, labels, attachments, and comments)
- **Local hosting only:** `~/workspace/kb-agent/planka/docker-compose.yml` (`planka` + `planka-postgres` on `127.0.0.1:5433`). Only relevant when Planka runs on this machine; a remote board has no local compose stack to manage.

| Order | List | Role |
| :---: | :--- | :--- |
| 1 | Backlog | **Parked / drafts** — ignored by the bridge even with the trigger label until moved out (`[board] backlog_bucket`) |
| 2 | To-Do | Ready / queued (`⏳ Queued` if 2 slots busy) |
| 3 | Need Action | Blocked mid-run (Q&A, `/setup`, access request, or failure) |
| 4 | Doing | Actively running (30s progress updates) |
| 5 | Pending | Finished run or passed audit — waiting for user review / close |
| 6 | Auditing | **Manual audit trigger** — move card here for read-only audit (covers parent + spawned subagents) |
| 7 | Done | Planka **closed** list — cards here count as completed; **user-only** (drag manually or comment `done` / `mark done`). The bridge creates it as `closed` and repairs existing `Done` lists that are still `active` at startup. |
| 8 | Flagged | Auditor found problems (`audit:<flag>` labels) |

## Paths, Repo Worktrees, Service Management & Backups

- **Source of truth:** this repository, checked out at `~/workspace/kb-agent/` by default (adjust if installed elsewhere; the old `kanban-bridge` package now lives here).
- **Task repos & worktrees:**
  - Dedicated bridge repos dir: `~/workspace/kb-agent/repos/<name>` (auto-discovered via `KB_REPOS_ROOT`; keeps the user's personal `~/workspace` untouched).
  - Scratch cards: `~/workspace/kanban-tasks/task-<id>-<slug>/`
  - Repo-backed cards (`repo:<name>` + `worktree`): isolated `git worktree` at `~/workspace/kanban-tasks/<repo>-task-<id>-<slug>/` on branch `kanban/<id-tail>-<slug>` with shared `CARGO_TARGET_DIR` (clean up after PR merge with `git -C ~/workspace/kb-agent/repos/<repo> worktree remove <path>`). Legacy `in-place` cards still run directly inside the repo.
- **Plan-first workflow:** The **bridge** selects `plan-first` + `orchestrator` for every new card from its labels before each run (independent defaults; the agent never chooses plan vs implement). Only an explicit approval command (`do it`, `proceed`, `go ahead`, `implement`, `start implementing`, or `LGTM — implement`) swaps `plan-first` for `direct` and unlocks implementation while keeping the orchestrator on; bare `ok` / `yes` / `approved` are Q&A answers, not approval, and the gate reads only the latest genuine user comment. Attach `direct` to skip planning alone (it wins over `plan-first` when both are present; legacy cards with no mode label get a visible one), or `just-do-it` to also turn the orchestrator off (direct + `worktree` when a repo is resolvable, otherwise `scratch`) — the only way to do so.
- **Live Task Lists (`Subagents & Tasks`):** Subagents, swarm workers, workflows, backgrounded commands (`agy`), and `Agent`/`Task`/`TodoWrite` calls (`claude`) automatically stream live into a native `Subagents & Tasks` checklist on the card (`showOnFrontOfCard: true`) and check off when finished.
- **Two-Way Card Attachments:** Card attachments are auto-downloaded into `<task-dir>/.kanban-attachments/` (git-excluded) before each run so agents can inspect images/PDFs/files; agents can emit `ATTACH: <path>` to upload generated images/files directly onto the card as `Agy`.
- **Host audit logs:** `~/.local/share/kb-agent/logs/<conversation-id>.jsonl`
- **Bridge service commands** (the bridge always runs on this machine, even when the board is remote):
  ```bash
  lsof -iTCP:8787 -sTCP:LISTEN
  curl -sf http://127.0.0.1:8787/health
  # Linux (systemd):
  systemctl --user status|restart|stop kb-agent
  journalctl --user -u kb-agent -f
  # macOS (standalone runner + optional SwiftBar plugin):
  ~/workspace/kb-agent/run.sh
  ```
- **Editing `bridge.py`, `providers/*.py`, or `tools/*.py`** triggers graceful drain + exit `3`, and systemd restarts automatically.
- **Access Tools (`tools/`):** each external CLI or credential source is one module (`tools/gh.py`, `tools/azure.py`, `tools/aws.py` for `aws` and `aws-elevated`) built on `AccessTool`. Set `[tools] enabled = ["gh", "aws"]` in `~/.config/kb-agent/config.toml` to limit which tools this machine offers; unset/empty = every tool whose `available()` check passes (e.g. `gh` on PATH, `~/.azure` present, AWS profiles found). Tools only control what agents may request and what credentials a run receives. They don't install anything, and the agent image (`agent/Dockerfile`) ships all of its CLIs regardless. To add a tool: create `tools/<name>.py`, register it in `_tool_classes()` in `tools/__init__.py`, and add it to `[tools] enabled` if you restrict the list.
- **Backup Planka DB** (local hosting only; for a remote board, run the equivalent on the host that runs Planka, or ask the user):
  ```bash
  docker exec planka-postgres pg_dump -U postgres planka | gzip > planka-$(date +%F).sql.gz
  ```
