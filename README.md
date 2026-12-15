# Belphegor

Belphegor connects a local **SQLite kanban board** to headless **`claude`** or **`opencode`** sessions. One Python service hosts the board, web console, prompt editor, run scheduler, on-demand audits, and live agent transcripts from a single process. The board and attachments are local files — there is no external board service, database server, or Docker requirement for the board itself. Board and agent runtimes are pluggable through `BoardProvider` and `AgentProvider` interfaces.

## Features

- **Native React board** at `/kanban` — the app entry point (`/` and the legacy `/ui` redirect here): drag-and-drop columns, card drawers, comments, checklists, files, run activity, and agent transcripts.
- **Multi-page console** — Board, Workspaces, Tools, Tasks, Settings, Prompts, Logs — sharing one nav, stylesheet, and script, including a full **prompt editor** with preview and reset.
- **Plan-first + orchestrator** on every card, automatically and without labels: investigate, write a spec, then delegate implementation and review to subagents after explicit approval.
- **On-demand audit** of the run and every subagent with an estimated cost breakdown, plus live subagent tracking in a `Subagents & Tasks` checklist and streaming transcripts.
- **Two-way attachments**, **provider-native skills** (your globals plus repo/project skills, with one optional board-usage skill shipped here), **model labels**, **fallback stacks**, and **reconciliation/liveness recovery** across restarts.

## Requirements

- Linux with a `systemd` user session, or macOS with the bundled `run.sh`.
- Python **3.11+** (stdlib `tomllib`), [`uv`](https://docs.astral.sh/uv/), and `git`.
- An authenticated provider CLI: `opencode` (default) or `claude`, run on the host.
- Optional host `gh` for PR link sync and `notify-send` notifications. Docker is not needed by the bridge; rootless Docker is only allowed for ephemeral test containers an agent starts itself.

## Install

```bash
git clone https://github.com/BryantTseng/Belphegor.git ~/workspace/belphegor
cd ~/workspace/belphegor && ./install.sh
```

`install.sh` links `~/workspace/belphegor` to the checkout, creates `~/.config/belphegor/config.toml` (`0600` inside a `0700` directory), generates the signing secret and public URL, and installs and enables `belphegor.service` **without starting it**. It never creates, symlinks, copies, or cleans any provider skill directory. Re-running it is safe: existing values are never overwritten.

## Configure

Edit **`~/.config/belphegor/config.toml`** — the only configuration file. Secrets live in `[secrets]` and are never printed or written by the console; the Settings page shows only whether each one is set. Point Belphegor at a different file with `BELPHEGOR_CONFIG_FILE`.

```toml
config_version = 1
[runtime]
agent_provider = "opencode"     # "opencode" or "claude"
max_concurrent = 2
run_timeout = 3600
port = 8787
bind = "127.0.0.1"
public_url = "http://localhost:8787"
[board]
trigger_label = "ai"            # label that starts a run
default_board_name = "General"
[models]
opencode = ["openrouter/anthropic/claude-haiku-5.5"]  # provider fallback list, tried in order
worker = "openrouter/mistralai/devstral-2512"
reviewer = ""                   # blank falls back to the worker/parent model
orchestrator = []
auditor = []
```

[`config.example.toml`](config.example.toml) documents every section, type, range, and default. The built-in SQLite board is the only backend; its database and attachments live under `~/.local/share/belphegor/board/` and can be relocated with `[paths] board_db` and `[paths] board_attachments`.

## Run and verify

```bash
systemctl --user start belphegor.service
systemctl --user status belphegor.service
curl -sf http://127.0.0.1:8787/health       # ok, board, agent, version
curl -sf http://127.0.0.1:8787/api/status   # trigger, concurrency, jobs, uptime
journalctl --user -u belphegor -f
```

Open `[runtime] public_url`: `GET /` redirects to the board at `/kanban` (likewise `/board` and the legacy `/ui` route). Per-run logs are written under `~/.local/share/belphegor/logs/`.

## Using the board

The pipeline has exactly seven columns:

| Column | Meaning |
| --- | --- |
| **Backlog** | Parked drafts; ignored even with the trigger label until moved out. |
| **To-Do** | Ready to run; moves to **Queue** when every run slot is busy. |
| **Queue** | Waiting for a free slot; moves onward automatically when one frees. |
| **Need Action** | Question, approval, access request, setup need, failure, finished run, or audit result awaiting you. |
| **Planning** | Plan-first phase: gather information and write the spec, no production changes. |
| **Doing** | Implementation run in progress, with periodic progress comments. |
| **Done** | Closed and user-only; the bridge never moves a card here. |

Applying the configured **trigger label** (`[board] trigger_label`, default `ai`) to an open card outside **Backlog** starts the pipeline. A card can also wait on dependencies: link one card as **blocked by** another in its drawer's **Details** tab, and it stays in **To-Do** until every blocker reaches **Done**, then starts automatically. A pending user comment (or a requested audit) still runs a blocked card.

Every card runs plan-first and orchestrated automatically — the bridge enforces both and the agent never chooses between planning and implementation; no `plan-first`/`orchestrator` labels are attached or needed. The conversation ID is stored invisibly at the bottom of the card description as `<!-- <provider>-session:<uuid> -->`; never edit that session footer by hand — the board editor and bundled CLI preserve it, and comments resume the same session.

Plan-first runs end in **Need Action** with numbered questions. Answer them on the card or use the Q&A **Do it** button. Implementation unlocks only on an explicit approval comment: `do it`, `proceed`, `go ahead`, `implement`, `start implementing`, or `LGTM — implement`. Bare replies such as `ok`, `yes`, `sounds good`, `ship it`, or `approved` are answers, not approval; the gate reads only the latest genuine user comment.

Audits are on demand, never a column move. Open the card drawer and click **🔍 Audit** in the header or **Details** tab, or **🔍 Run Audit** in the report panel. The audit is read-only, covers the parent run and every subagent, and appends a **💰 Estimated Cost** breakdown. It always returns the card to **Need Action**: a clean pass attaches `audited`; findings add red `audit:<flag>` labels and the audit comment. There is no Flagged column. Finished runs (`STATUS: DONE`) also land in **Need Action**, and a card moves to **Done** only when you drag it there, click the green **✓ Done** button in its drawer header, or comment `done`, `mark done`, `move to done`, or `close` (zero tokens).

Attachments are two-way: card files are copied into `<task-dir>/.kanban-attachments/` before each run, and an agent can emit `ATTACH: <path>` (optionally `| <title>`) to publish a file back to the card. Uploads are capped by `[runtime] max_attachment_mb` (default 100 MB); images render inline, while other files — including SVG and HTML — stay download links.

Workspace mode follows the board; no `worktree`/`scratch` label is attached. A repo/workdir board gets an isolated `git worktree` at `~/workspace/kanban-tasks/<repo>-task-<id>-<slug>/` on a fresh `<slug>` branch from `origin/main` (from the card title; numeric `-2`, `-3`, … suffix on collision, no `kanban/` prefix), so parallel cards never collide. Existing worktrees keep their legacy `kanban/<id-tail>-<slug>` branch, which PR discovery still recognizes. A general board gets a standalone scratch git repo per card under the tasks root. Legacy `worktree` / `scratch` / `in-place` / `just-do-it` labels on older cards are still honored for routing: `just-do-it` is an optional legacy label that maps a legacy card to worktree routing, does not change mode/orchestration, and is never attached to new cards. Repo cards carry `repo:<name>` and resolve repos from `~/workspace/belphegor/repos/<name>`. The bridge also attaches a `model:<name>` label for the model each run used and attributes bot activity separately.

## Native board

The board (`/kanban`) is the app entry point — `/`, `/board`, and the legacy `/ui` route redirect here — and it is a React + Vite app under `frontend/` that calls Belphegor's own `/api/kanban/*` endpoints. The card drawer's **Details** tab shows the full description rendered as Markdown, with an **Edit** button that swaps in a textarea and saves through `POST /api/kanban/edit`; the hidden `<!-- <provider>-session:<uuid> -->` session tag is preserved automatically. The drawer header also offers a green **✓ Done** action, which moves the card to the board's Done column (it is hidden once the card is there and disabled while a turn or audit is live or a run is queued, and it costs no agent tokens), and **Delete**, which asks for confirmation and then hard-deletes the card through `POST /api/kanban/delete`, purging its workspace/worktree, run journal, reports, verification receipt, prompt extra, and attachments (session logs are kept); a live, planned, audited, or claimed run is refused with a 409. The **Comments** tab opens first, the **Agents** tab shows a spawn graph with a Graph/Tree toggle, per-node live transcripts, and a run selector, and the **Files** tab lists attachments.

Comments render newest first. The composer supports **Attach**, paste, and drag-and-drop; uploaded files become native attachments and are inserted into the Markdown you are writing. The board chimes when a card enters **Need Action**, with a persisted mute toggle and background polling. Build output is committed under `console/static/kanban/`, so the bridge serves it with **no Node.js at runtime**; rebuild with `cd frontend && npm ci && npm run build`.

## Providers

| Provider | Runtime | Notes |
| --- | --- | --- |
| `opencode` *(default)* | Host `opencode` | `[models] opencode` fallback list, `opencode_agent`, `opencode_bin`, `opencode_config`. |
| `claude` | Host `claude` | `[models] claude` fallback list; blank `claude_bin` auto-detects `claude` on PATH or `~/.local/bin/claude`. |

Select one with `[runtime] agent_provider` and restart. Upgrading from a config that still sets `agent_provider = "agy"`: change it to `opencode` or `claude`, because the bridge refuses to start with the removed provider. Stale `agy_*` / `[models] agy*` keys are ignored. Provider model lists are tried in order. `[models] worker` is the model for built-in `general`/`explore` subagents; `[models] reviewer` is the read-only reviewer (blank falls back to the worker/parent model); `[models] orchestrator` and `[models] auditor` override those roles.

Agents get no credentials by default, and no access tool is built in: nothing is offered until you declare it in `~/.config/belphegor/config.toml`, one `[tools.<name>]` table per tool. Agents request access with `ACCESS_REQUEST: <item>` (names only on that line, the reason on the next) and end the turn with `STATUS: NEEDS_INPUT`; the bridge posts HMAC-signed **✅ Approve / ❌ Deny** links served at `/access`. Approving attaches `access:<item>` for the run; a tool declared with `one_run = true` is dropped after one run. Access is never granted automatically. When a repo run finishes DONE with unpushed commits and no PR, the bridge automatically posts the access request for the tool declared with `opens_pr = true`, at most one automatic request per card; approving resumes the run so the next turn pushes the branch and opens the PR.

```toml
[tools.gh]
description = "GitHub CLI as the user"
check = "gh auth status"                     # optional; exit 0 = available here
env = { GH_TOKEN = "cmd:gh auth token" }     # literal, ~/path, or cmd:<shell>
opens_pr = true                              # lets the bridge auto-request it before PR creation
one_run = false                              # grant dropped after one run
```

The table name is the item agents request, and `[tools.aws-dev]` with `env = { AWS_PROFILE = "dev" }` is how you offer a variant. Tools only control what an agent may request and which credentials a run receives — they install nothing, and skills (not the bridge) teach how to use each CLI. Until a `gh` item or any tool declared with `opens_pr = true` is granted, a run gets blanked `GH_TOKEN`/`GITHUB_TOKEN` and an isolated `GH_CONFIG_DIR`, so host credentials stay fenced; granting such a tool re-exposes the host `gh` login for that run. The bridge's own host `gh` use for PR link sync is unchanged, so `gh` must be installed for PR features.

## Claude Code setup

Claude Code and OpenCode both run **on the host**, using the host's own toolchains (`git`, `gh`, node, language runtimes, and so on). There is no container and no sandbox: a run executes as your user in the card's task directory, so the tools it needs must be installed on this machine.

The agent prompt tells the agent not to install packages, not to use `sudo`, and not to write outside its task directory; when a tool it needs is missing it reports that on the card instead of installing it. Install anything you want it to use yourself.

Authenticate `claude` on the host (`claude` on PATH, or `~/.local/bin/claude`, or set `CLAUDE_BIN`), then configure and restart:

```toml
[runtime]
agent_provider = "claude"
```

`/health` should then report `"agent": "claude"`.

## Skills

Skills come from the providers themselves: your user-global skill directories (`~/.claude/skills` for Claude Code, `~/.config/opencode/skills` for OpenCode) and the repo/worktree's own project skills. Belphegor has no skills switch and never copies or projects skill files into those directories.

The repo ships **one optional skill**: `skills/belphegor/SKILL.md`, which describes how to use and connect to this kanban board. Belphegor does **not** install or symlink it — `install.sh` leaves every skill directory untouched. To use it, copy or symlink the `skills/belphegor/` directory yourself into `~/.claude/skills/` (Claude Code), `~/.config/opencode/skills/` (OpenCode), or a repo's `.claude/skills/`. The `kb-investigation` / `kb-verification` / `kb-diagram` skills are the user's own globals, not shipped here.

Skills are discovered natively: Claude Code reads `~/.claude/skills` and the project's own skills, and OpenCode discovers its global and project skills. The agent-facing board CLI is run from the checkout (`python3 scripts/belphegor.py ...`), also through the `~/workspace/belphegor` symlink.

## Versioning

`VERSION` holds the intentional semver base and is the only version file you edit. At runtime `version.py` appends git build metadata — `1.0.0+build.<commit-count>.<short-sha>`, plus `.dirty` when tracked files have uncommitted changes — so the displayed version advances with every commit. The value appears at `/health` and `/api/status`, in the console header, and as the read-only `BELPHEGOR_VERSION` setting. Set the `BELPHEGOR_VERSION_BUILD` process environment variable to `off` (also `0`/`false`/`no`) to show the plain base; it is read before config, so it is not a `config.toml` key. A checkout without git falls back to the base version.

```bash
python3 bump_version.py patch            # 1.0.0 -> 1.0.1
python3 bump_version.py minor            # 1.0.0 -> 1.1.0
python3 bump_version.py major            # 1.0.0 -> 2.0.0
python3 bump_version.py --set 1.0.0      # pin an exact version
python3 bump_version.py patch --dry-run  # print without writing
```

`VERSION` is watched, so bumping it triggers the same graceful reload as a Python source change.

## Operations and backups

```bash
systemctl --user status|restart|stop belphegor
journalctl --user -u belphegor -f
~/workspace/belphegor/run.sh          # macOS or standalone, no systemd
```

Set `[runtime] notify = "off"` (or `BELPHEGOR_NOTIFY=off`) to disable desktop notifications. State lives in four places:

1. **Board database** — `~/.local/share/belphegor/board/board.sqlite3` (plus `-wal`/`-shm` while running). Take a consistent copy with SQLite's backup API, never by copying a live file:
   ```bash
   mkdir -p ~/backups/belphegor
   python3 -c 'import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d)' \
     "$HOME/.local/share/belphegor/board/board.sqlite3" \
     "$HOME/backups/belphegor/board-$(date +%F).sqlite3"
   ```
   Restore with the service stopped so it reopens the restored file.
2. **Board attachments** — `~/.local/share/belphegor/board/attachments/`; archive it with the DB so comment links keep resolving.
3. **Task repos, run journals, logs, and reports** — `~/workspace/kanban-tasks/`, `~/.local/share/belphegor/runs/`, `logs/`, and `reports/`.
4. **Secrets** — `~/.config/belphegor/`; back it up encrypted only (for example `restic`/`borg`).

## Repository layout

```text
belphegor/
├── README.md / AGENTS.md        # guide + agent guardrails (CLAUDE.md, GEMINI.md symlinks)
├── bridge.py                     # thin uv PEP 723 entrypoint
├── VERSION / version.py / bump_version.py
├── config.py / config_bootstrap.py / config.example.toml
├── prompts.py / settings_schema.py / page_theme.py
├── belphegor/                    # runtime implementation
│   ├── main.py / runtime.py / lifecycle.py / liveness.py
│   ├── runner.py / jobs.py / routing.py / run_events.py
│   ├── task_model.py / agent_output.py / prompt_build.py
│   ├── agent_prompts.py          # reviewer/auditor prompt text
│   ├── workspace.py / pr_links.py / activity.py / live_transcript.py
│   ├── audit.py / approvals.py / intake.py / reports.py / overview.py
│   ├── notifications.py / build_info.py / kanban.py
│   └── web/                      # server.py (HTTP routes)
├── console/                      # stdlib multi-page console
│   ├── __init__.py / layout.py / assets.py
│   ├── pages/                    # kanban, boards, tools, tasks, settings, prompts, logs
│   └── static/                   # console.css, common.js, pages/*.js, favicon + app icons, built kanban/ bundle
├── frontend/                     # React + Vite source for the native board
├── providers/                    # __init__, common, transcripts, streaming, pricing
│   ├── sqlite.py                 # built-in board backend
│   ├── claude.py / opencode.py
│   └── opencode_live.py          # SSE live transcript bridge
├── report/                       # markdown, questions, page, store
├── ui_backend/                   # settings, pricing, catalog, tasks, logs
├── skills/belphegor/SKILL.md     # optional board-usage skill (not installed automatically)
├── scripts/
│   ├── belphegor.py               # agent-facing board CLI (run from the checkout)
│   └── make_icons.py              # regenerate favicon + app icons: uv run --no-project --with pillow python scripts/make_icons.py
├── install.sh / run.sh / belphegor.service
└── tests/                        # offline unit tests
```

## Rust runner port (Phase 3)

`rust/` is a parallel axum backend (`belphegord`) that now runs the task loop natively:
`rust/src/runner.rs` (dispatch, interrupt/stop/delete), `jobs.rs`, `runtime.rs`,
`journal.rs`, `liveness.rs`, `process.rs`, `agent_output.rs`, `prompt_build.rs`,
`task_model.rs`, `routing.rs`, `workspace_ops.rs`, `questions.rs`,
`report_store.rs`/`report_summary.rs`, `approvals_format.rs`, `activity.rs`,
`transcript_stream.rs`, `live_transcript.rs`, plus `providers/{common,claude,opencode,opencode_live}.rs`.

New routes: `POST /api/kanban/interrupt` and `/api/kanban/stop` (steer or stop a live/queued
turn, 409 when nothing is live), `GET /api/kanban/transcript` (paged transcript),
`GET /api/kanban/transcript/stream` (SSE snapshot/entry/done frames with a 15s `: ping`),
and `GET /api/kanban/activity` (run history + agent tree). Board/card responses now carry the
runner overlay (`active`, `last_run_status`, `runs`) and the write routes enqueue exactly like
Python: create with the trigger label, comments (piercing), moves into action columns, label
adds, and the delete busy gate/drain.

```bash
cd rust
cargo test                    # lib + http + runner integration suites
cargo clippy --all-targets -- -D warnings
python3 ../tools/parity/journal_parity.py --check      # Python journal fixture
python3 ../tools/parity/transcript_parity.py --check   # live transcript/SSE fixture
```

Known omissions/divergences: audit execution, report pages plus Q&A/access approval routes,
PR link sync, verification receipts, intake forms, attachment upload, notifications, and the
git commit/push gates stay in Python. Activity uses a fixed 3600s run timeout, and workspace
detail in the Rust card payload is still `null`.

## Testing

```bash
python3 -m unittest discover -s tests -q
bash -n install.sh run.sh
python3 -m compileall -q .
cd frontend && npm ci && npm test && npm run build
```

The Python suite is offline-safe: no network or live board service is required. Frontend tests run with Node's built-in test runner.

## Adding providers

- **Board:** the bundled SQLite board (`providers/sqlite.py`) is the only backend; a new one would implement `providers/<board>.py` against `BoardProvider` and be wired in `providers/__init__.py`.
- **Agent:** implement `providers/<agent>.py` against `AgentProvider`, register it in `providers/__init__.py`, set `[runtime] agent_provider`, and restart.

## Troubleshooting

- **Service down:** `lsof -iTCP:8787 -sTCP:LISTEN`, `curl -sf http://127.0.0.1:8787/health`, then `journalctl --user -u belphegor -n 200 --no-pager`.
- **Run diagnostics:** inspect `~/.local/share/belphegor/logs/`, `runs/`, and `reports/`, plus the card drawer's **Agents** tab for live and historical transcripts.
- **Settings are read-only:** `port`, `bind`, `public_url`, and board/label/column names are lockout-risk values; edit `config.toml` and restart instead of changing them in the console. Each card's **Read-only values** summary lists them with their effective value and owning `[section] key`.
- **Skills not applied:** providers load skills natively, so check your user-global directories (`~/.claude/skills`, `~/.config/opencode/skills`) and the repo's own project skills. The repo ships only `skills/belphegor/SKILL.md` and does not install it — copy or symlink it yourself if you want it.
