---
name: belphegor
description: >-
  Operate, inspect, debug, modify, and back up the built-in local kanban board
  (SQLite) and the local Belphegor service (run from the repo checkout;
  `install.sh` installs `belphegord` to `~/.local/bin/belphegord` and no longer
  creates a `~/workspace/belphegor` symlink). Supports Claude
  Code and OpenCode (`BELPHEGOR_AGENT_PROVIDER=claude|opencode`). Trigger
  whenever listing/creating/moving/
  commenting on kanban cards, checking board or Belphegor status, managing the
  Belphegor systemd service, inspecting kanban task directories, or adding
  new board or agent providers, or declaring an access tool (e.g. Trello, Linear, Claude, kubectl).
  Also covers using the in-daemon MCP endpoint (`POST /mcp`) when configured.
---

# Belphegor (`belphegord` installed at `~/.local/bin/belphegord`; checkout can live anywhere)

A **built-in local board** (stdlib SQLite + on-disk attachments; no board server, PostgreSQL, or Docker) served by one Rust daemon (`belphegord`) and bridged to headless **Claude Code (`claude`)** or **OpenCode** sessions (`BELPHEGOR_AGENT_PROVIDER=claude|opencode`, or `[runtime] agent_provider` in `config.toml`). The UI is the native React board at `/kanban`, and opening `[runtime] public_url` lands there.

## Installing this skill

Belphegor does **not** install, copy, or symlink this skill — `install.sh` never touches any provider skill directory. To let agents load it, add this directory yourself:

- Claude Code: copy or symlink `skills/belphegor/` into `~/.claude/skills/`.
- OpenCode: copy or symlink it into `~/.config/opencode/skills/`.
- Per repo: copy or symlink it into that repo's `.claude/skills/`.

The `kb-investigation` / `kb-verification` / `kb-diagram` skills are not shipped here; add your own globals if you want them. Agents operate the board through the bridge's MCP server (`POST /mcp`) when configured, or its HTTP API (`/api/kanban/*`) otherwise; the former agent-facing board CLI has been retired.

## Critical Safety Rules

1. **Always ask before creating/triggering cards:** Whenever the user asks you to create a kanban card (and didn't already specify these), explicitly ask:
   - **Target:** which board? Boards are the repo/workspace target — a repo/workdir board gets an isolated worktree of its repo(s) *(safe for parallel cards)*, a general board gets a standalone scratch folder. `repo:*` labels are retired and never select a workspace.
   - **Start now?** Attach the configured trigger label immediately, or leave the card unstarted in Backlog/To-Do?
   Every card runs **plan-first + orchestrated** automatically — no `plan-first`/`orchestrator` labels are attached, and explicit approval unlocks implementation. Workspace mode is strictly board-bound (shown next to the board name in the TopBar and on `GET /api/kanban/board`); the card drawer has no Mode chip.
2. **Trigger label starts real runs:** Adding the configured trigger label (`BELPHEGOR_TRIGGER_LABEL`, e.g. `ai` or `claude`) to any open card outside **Backlog** starts the bridge flow (cards in **Backlog** stay parked/ignored until moved out). Every card runs plan-first + orchestrated automatically (no labels) and takes its workspace from the board; the bridge only posts a zero-token `⚙️ Configure this run` prompt (`/setup?...`) and waits in **Need Action** when the workspace truly cannot be inferred. Never attach the trigger label (via `POST /api/kanban/cards`, `/api/kanban/labels`, or the UI) unless explicitly instructed by the user.
3. **Never touch session metadata:** Cards persist their conversation ID as an invisible Markdown comment `<!-- <provider>-session:<conversation-id> -->` (`claude-session` or `opencode-session`) at the bottom of the card description. Never add, edit, or delete it manually (`POST /api/kanban/edit` preserves whichever marker exists automatically; do not include a marker in the description you send).
4. **Never grant access or click approvals:** `access:*` labels (e.g. `access:gh`, `access:kubectl`) and `/access?...` approval links are strictly the user's to grant. Never add `access:*` labels, post `approve`/`deny` comments, or POST to `/access` or `/api/kanban/access`. No tool is built in: the user declares each one in a `[tools.<name>]` table in `~/.config/belphegor/config.toml` (see **Access Tools** below), and agents only request an item with `ACCESS_REQUEST: <kind>`.
5. **Never print secrets:** `~/.config/belphegor/config.toml` (the `[secrets]` section) holds tokens/secrets (`chmod 600`). Never echo or log its contents.

## Operating the Board (MCP + HTTP API)

**MCP server (preferred when configured):** the daemon exposes a stateless Streamable HTTP MCP endpoint at `POST http://localhost:8787/mcp` (use `[runtime] public_url`). It has no authentication — same local-only trust boundary as the HTTP API — so never expose it publicly without external access control. If the `belphegor` MCP server is configured in your client, prefer its tools for board operations: `list_boards`, `get_board`, `get_card`, `create_card`, `edit_card`, `move_card`, `comment_card`, `update_labels`, `update_links`, `delete_card`, `audit_card`, `interrupt_card`, `stop_card`. The safety rules above apply identically (never attach the trigger label unless explicitly asked, never grant `access:*` or approve access, never include session metadata, cards never move to **Done** automatically, and `delete_card`/`interrupt_card`/`stop_card` are destructive).

Client setup:

Claude Code:

```bash
claude mcp add --transport http belphegor http://localhost:8787/mcp
```

OpenCode (`opencode.json`):

```json
{ "mcp": { "belphegor": { "type": "remote", "url": "http://localhost:8787/mcp" } } }
```

Generic (`.mcp.json`):

```json
{"mcpServers":{"belphegor":{"type":"http","url":"http://localhost:8787/mcp"}}}
```

**HTTP API (fallback):** when MCP tools are not configured, agents operate the board through the bridge's HTTP API at `[runtime] public_url` (default `http://localhost:8787`; read it from `~/.config/belphegor/config.toml`). The bridge must be running. JSON `POST` endpoints expect `Content-Type: application/json`. Safety guardrails are your responsibility: neither MCP nor the HTTP API enforces the skill's checks (the API does reject bridge-managed labels such as `access:*`, `session:*`, `model:*`, `audit*`).

Missing features are UI-only unless an API endpoint exists: checklists have no `/api/kanban/*` routes, so manage them in the card drawer UI, and never edit the SQLite file directly.

```bash
BASE="http://localhost:8787"   # use [runtime] public_url

# Health and status
curl -sf "$BASE/health"        # {ok, board, agent, version}
curl -sf "$BASE/api/status"    # adds trigger_label, active_jobs, repos, board_url, pricing...

# List boards (never hardcode board/list/label IDs)
curl -sf "$BASE/api/kanban/boards"
# {"boards":[{"id":"...","name":"General","url":"...","columns":[...],"card_count":N}]}

# Resolve IDs dynamically, then read the board snapshot
BOARD_ID=$(curl -sf "$BASE/api/kanban/boards" | jq -r 'first(.boards[] | select(.name | ascii_downcase == "general") | .id) // empty')
curl -sf "$BASE/api/kanban/board?board_id=$BOARD_ID"
# snapshot: id, name, columns[], labels[], cards[], trigger_label, build_id
LIST_ID=$(curl -sf "$BASE/api/kanban/board?board_id=$BOARD_ID" | jq -r 'first(.columns[] | select(.name | ascii_downcase == "to-do") | .id) // empty')
TRIGGER_LABEL=$(curl -sf "$BASE/api/kanban/board?board_id=$BOARD_ID" | jq -r '.trigger_label')

# Card detail (card, runs, workspace; includes description, labels, comments)
curl -sf "$BASE/api/kanban/card?card_id=$CARD_ID"

# Create a card (default list: use the resolved Backlog/To-Do id; no run unless
# the labels array includes the trigger label)
curl -sf -X POST "$BASE/api/kanban/cards" -H 'Content-Type: application/json' \
  -d "{\"board_id\":\"$BOARD_ID\",\"list_id\":\"$LIST_ID\",\"title\":\"Task title\",\"description\":\"Details...\",\"labels\":[]}"

# Create a card on a repo/workdir board (the board selects the worktree;
# plan-first + orchestrated automatically). Resolve $BOARD_ID/$LIST_ID for that board.
curl -sf -X POST "$BASE/api/kanban/cards" -H 'Content-Type: application/json' \
  -d "{\"board_id\":\"$BOARD_ID\",\"list_id\":\"$LIST_ID\",\"title\":\"Backtest feature\",\"description\":\"Details...\",\"labels\":[]}"

# Create AND immediately start an agent run (ONLY when the user explicitly asks)
curl -sf -X POST "$BASE/api/kanban/cards" -H 'Content-Type: application/json' \
  -d "{\"board_id\":\"$BOARD_ID\",\"list_id\":\"$LIST_ID\",\"title\":\"Task title\",\"description\":\"Details...\",\"labels\":[\"$TRIGGER_LABEL\"]}"

# Move a card between columns (list_id resolved from the board snapshot; optional
# position is a finite non-negative number). Moving into an action column may
# enqueue a run for triggered cards.
curl -sf -X POST "$BASE/api/kanban/move" -H 'Content-Type: application/json' \
  -d "{\"card_id\":\"$CARD_ID\",\"list_id\":\"$LIST_ID\"}"

# Edit title/description (preserves the existing session footer automatically)
curl -sf -X POST "$BASE/api/kanban/edit" -H 'Content-Type: application/json' \
  -d "{\"card_id\":\"$CARD_ID\",\"description\":\"Updated details\"}"

# Post a comment (resumes the card's agent session / enqueues if triggered)
# Never post approve/deny access decisions.
curl -sf -X POST "$BASE/api/kanban/comments" -H 'Content-Type: application/json' \
  -d "{\"card_id\":\"$CARD_ID\",\"text\":\"Please also add unit tests.\"}"

# Add/remove non-access labels (never bridge-managed labels; never the trigger
# label unless the user explicitly asked to start the card)
curl -sf -X POST "$BASE/api/kanban/labels" -H 'Content-Type: application/json' \
  -d "{\"action\":\"add\",\"card_id\":\"$CARD_ID\",\"title\":\"needs-review\",\"color\":\"4f7cff\"}"
curl -sf -X POST "$BASE/api/kanban/labels" -H 'Content-Type: application/json' \
  -d "{\"action\":\"remove\",\"card_id\":\"$CARD_ID\",\"title\":\"needs-review\"}"

# Add/remove card dependency links (card_id is blocked by blocker_id on the same
# board; rejects cycles, self-links and cross-board links; create_card also
# accepts optional blocker_ids)
curl -sf -X POST "$BASE/api/kanban/links" -H 'Content-Type: application/json' \
  -d "{\"action\":\"add\",\"card_id\":\"$CARD_ID\",\"blocker_id\":\"$BLOCKER_ID\"}"
curl -sf -X POST "$BASE/api/kanban/links" -H 'Content-Type: application/json' \
  -d "{\"action\":\"remove\",\"card_id\":\"$CARD_ID\",\"blocker_id\":\"$BLOCKER_ID\"}"

# Permanently delete a card with the same guard and full purge as the drawer's
# Delete: row, workspace/worktree, run journal, reports, verification receipt,
# prompt extra and attachment files go (session logs are kept). A live/plan/audit
# or claimed card returns 409; a queued card is drained. 404 missing, 400 invalid.
curl -sf -X POST "$BASE/api/kanban/delete" -H 'Content-Type: application/json' \
  -d "{\"card_id\":\"$CARD_ID\"}"
```

**Audit is on demand, never a column move.** Primary path: open the card detail drawer in the native board (`$BASE/kanban`) and click **🔍 Audit** in the drawer header, or **🔍 Run Audit** in the report panel. The HTTP API also exposes `POST /api/kanban/audit` with `{"card_id": "$CARD_ID"}` (returns `{"ok": true, "card_id": "...", "queued": true}`). The audit is read-only, covers the parent run **and** every spawned subagent, and appends a **💰 Estimated Cost** breakdown to the audit comment. It **always returns the card to Need Action**: a clean pass attaches the `audited` label, while findings show as red `audit:<flag>` labels plus the audit comment — there is no **Flagged** column. Re-audit any time from the same button; never simulate an audit by moving a card between columns.

## Board & Columns (built-in SQLite)

The bridge stores the board in a local SQLite database and the HTTP API resolves lists/labels dynamically, so it works across Linux and macOS installations without hardcoded IDs.

- **UI:** opening `[runtime] public_url` lands on the native board at `/kanban` (default `http://localhost:8787/kanban`); `/board` and the legacy `/ui` route redirect there. Never assume a host or port; read `[runtime] public_url`.
- **Storage:**
  - Database: `~/.local/share/belphegor/board/board.sqlite3` (override `[paths] board_db` / `BELPHEGOR_BOARD_DB`)
  - Attachments: `~/.local/share/belphegor/board/attachments/` (override `[paths] board_attachments` / `BELPHEGOR_BOARD_ATTACHMENTS`)
  - Run journals, transcripts, logs, and reports stay in `~/.local/share/belphegor/` (`runs/`, `logs/`, `reports/`).
- **Backup & restore:** take a consistent SQLite backup with the `sqlite3` CLI's `.backup` command rather than copying a live file:
  ```bash
  mkdir -p ~/backups/belphegor
  sqlite3 "$HOME/.local/share/belphegor/board/board.sqlite3" \
    ".backup '$HOME/backups/belphegor/board-$(date +%F).sqlite3'"
  tar -C ~/.local/share/belphegor/board -czf ~/backups/belphegor/attachments-$(date +%F).tar.gz attachments
  ```
  Restore while the daemon is stopped: copy the `.sqlite3` file back to `board.sqlite3`, extract `attachments/`, then start the service.

| Order | List | Role |
| :---: | :--- | :--- |
| 1 | Backlog | **Parked / drafts** — ignored by the bridge even with the trigger label until moved out (`[board] backlog_bucket`) |
| 2 | To-Do | Ready to run; moves to **Queue** when every run slot is busy or an upstream blocker is not yet Done |
| 3 | Queue | **Waiting for a free run slot** (`[runtime] max_concurrent` / `BELPHEGOR_MAX_CONCURRENT`) **or an unfinished blocker** (`[board] queue_bucket` / `BELPHEGOR_QUEUE_BUCKET`); auto-moved onward when a slot frees or every blocker reaches Done on reconcile. On restart: a queued audit returns to Need Action, a queued run/plan returns to To-Do, and an unmarked non-blocked Queue card goes to Need Action for a re-drag; Queue cards parked for an unfinished blocker stay in Queue. |
| 4 | Need Action | Question, approval, access request, `/setup`, or failure — **and** finished runs (`STATUS: DONE`) plus every audit result (clean or flagged) awaiting user review |
| 5 | Planning | **Plan-first / orchestrator phase** — gather info, write the spec, ask clarifying questions; no production changes yet. Dragging a trigger-labeled card here enqueues a plan run (like Doing / Need Action). |
| 6 | Doing | Actively running the implementation (30s progress updates) |
| 7 | Done | **Closed** column — cards here count as completed; **user-only** (drag manually or comment `done` / `mark done`). The bridge creates it as `closed` and repairs existing `Done` lists that are still `active` at startup. |

Cards never move to **Done** automatically — close one with the drawer's green **✓ Done** button (zero tokens, no agent turn) — and merge/deploy steps stay human.

## Paths, Repo Worktrees, Service Management & Backups

- **Source of truth:** this repository (clone anywhere; `install.sh` no longer creates a `~/workspace/belphegor` symlink).
- **Task repos & worktrees:**
  - Dedicated bridge repos dir: `~/belphegor/repos/<name>` (auto-discovered via `BELPHEGOR_REPOS_ROOT`).
  - Scratch cards: `~/belphegor/tasks/task-<id>-<slug>/`
  - Repo/workdir board cards (the board is the workspace target): isolated `git worktree` at `~/belphegor/tasks/<repo>-task-<id>-wip-<8hex>/` starting on a placeholder `wip-<8hex>` branch derived from the card id (the directory name keeps the placeholder). On the plan turn the agent emits one `BRANCH: <kebab-slug>` line; the bridge renames the branch before publish (never once pushed or linked to a PR) without moving paths. Workspace mode is strictly board-bound; legacy labels (`plan-first`, `orchestrator`, `worktree`, `scratch`, `in-place`, `just-do-it`, `direct`) and legacy `model:*`/`repo:*` labels are retired (purged from every board and ignored for routing; `repo:*` labels never select a workspace), so old cards follow their board mode. Existing worktrees keep their legacy `kanban/<id-tail>-<slug>` branch, which PR discovery still recognizes. Multi-repo workdirs plan with no worktrees and provision only plan-selected repos. Clean up after PR merge with `git -C ~/belphegor/repos/<repo> worktree remove <path>`.
- **Plan-first workflow:** Every card runs **plan-first + orchestrated** automatically (no labels attached); the **bridge** enforces both before each run and the agent never chooses plan vs implement. The agent explores the codebase and writes the spec/Q&A without touching production code; only an explicit approval command (`do it`, `proceed`, `go ahead`, `implement`, `start implementing`, or `LGTM — implement`) unlocks implementation. Approval is recorded in the run journal and does **not** change the mode. Bare `ok` / `yes` / `approved` are Q&A answers, not approval, and the gate reads only the latest genuine user comment. Legacy per-card mode labels are retired and no longer affect routing or orchestration. The orchestrator never edits code itself and reports the task blocked (`NEEDS_INPUT`) if subagents fail.
- **Live Checklists (`Subagents & Tasks`):** Subagents, swarm workers, workflows, backgrounded commands, and `Agent`/`Task`/`TodoWrite` calls automatically stream live into a native `Subagents & Tasks` checklist on the card and check off when finished; on `opencode`/`claude`, subagent items appear as `[subagent] <role> · <description>` (role = agent type, e.g. `general` / `explore` / `reviewer`).
- **Two-Way Card Attachments:** Card attachments are copied into `<task-dir>/.kanban-attachments/` (git-excluded) before each run so agents can inspect images/PDFs/files; agents can emit `ATTACH: <path>` to upload generated images/files directly onto the card.
- **Host audit logs:** `~/.local/share/belphegor/logs/<conversation-id>.jsonl`
- **Service commands** (the Rust daemon `belphegord` always runs on this machine; `install.sh` installs it to `~/.local/bin/belphegord`):
  ```bash
  lsof -iTCP:8787 -sTCP:LISTEN
  curl -sf http://127.0.0.1:8787/health
  # Linux (systemd):
  systemctl --user status|restart|stop belphegor
  journalctl --user -u belphegor -f
  # macOS / local dev (builds and runs the Rust daemon):
  ./run.sh [--release]   # from the repo checkout
  ```
- **Updating the daemon:** `./install.sh` rebuilds the Rust release binary and reinstalls it; restart the service. The unit restarts on failure and on exit code `3` (if the daemon requests a reload), with `TimeoutStopSec=180` bounding graceful drain.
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
