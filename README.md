# Belphegor

Belphegor connects a local **SQLite kanban board** to headless **`claude`** or **`opencode`** sessions. One Rust daemon (`belphegord`) hosts the board, web console, prompt editor, run scheduler, on-demand audits, and live agent transcripts from a single process. The board and attachments are local files — there is no external board service, database server, or Docker requirement for the board itself.

**Requirements**

- Linux with a `systemd` user session, or macOS with the bundled `run.sh`.
- A Rust toolchain (`cargo`; stable, edition 2024) and `git`.
- An authenticated provider CLI: `opencode` (default) or `claude`, run on the host.
- Optional host `gh` for PR link sync and `notify-send` notifications. Docker is not needed by the daemon; rootless Docker is only allowed for ephemeral test containers an agent starts itself.

## Features

- **Native React board** at `/kanban` — the app entry point (`/` and the legacy `/ui` redirect here): drag-and-drop columns, card drawers, comments, checklists, files, run activity, and agent transcripts.
- **Multi-page console** — Board, Workspaces, Tools, Tasks, Settings, Prompts, Logs — sharing one nav, stylesheet, and script, including a full **prompt editor** with preview and reset.
- **Plan-first + orchestrator** on every card, automatically and without labels: investigate, write a spec, then delegate implementation and review to subagents after explicit approval.
- **On-demand audit** of the run and every subagent with an estimated cost breakdown, plus live subagent tracking in a `Subagents & Tasks` checklist and streaming transcripts.
- **Two-way attachments**, **provider-native skills** (your globals plus repo/project skills, with one optional board-usage skill shipped here), **fallback stacks**, and **reconciliation/liveness recovery** across restarts.
- **In-daemon MCP server** at `POST /mcp` (stateless Streamable HTTP) exposing the board's common operations as MCP tools for agents.

## Install

```bash
git clone https://github.com/BryantTseng/Belphegor.git ~/workspace/belphegor
cd ~/workspace/belphegor && ./install.sh
```

`install.sh` builds `rust/` with `cargo build --release --locked`, installs `~/.local/bin/belphegord` (`0755`), links `~/workspace/belphegor` to the checkout, and runs `belphegord --init-config` to create `~/.config/belphegor/config.toml` (`0600` inside a `0700` directory) with a generated signing secret and public URL. It installs and enables `belphegor.service` **without starting it**, and never creates, symlinks, copies, or cleans any provider skill directory. Re-running it is safe: an existing config is never overwritten.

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
worker = ""                     # blank uses the provider default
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

The systemd unit runs the installed `~/.local/bin/belphegord` binary. For a local dev run use `./run.sh` (debug `cargo run`) or `./run.sh --release` (installed binary or release build). Open `[runtime] public_url`: `GET /` redirects to the board at `/kanban` (likewise `/board` and the legacy `/ui` route). Per-run logs are written under `~/.local/share/belphegor/logs/`.

## Using the board

The pipeline has exactly seven columns:

| Column | Meaning |
| --- | --- |
| **Backlog** | Parked drafts; ignored even with the trigger label until moved out. |
| **To-Do** | Ready to run; moves to **Queue** when every run slot is busy or an upstream blocker is not yet **Done**. |
| **Queue** | Waiting for a free slot or an unfinished blocker; moves onward automatically when a slot frees or every blocker reaches **Done**. |
| **Need Action** | Question, approval, access request, setup need, failure, finished run, or audit result awaiting you. |
| **Planning** | Plan-first phase: gather information and write the spec, no production changes. |
| **Doing** | Implementation run in progress, with periodic progress comments. |
| **Done** | Closed and user-only; the bridge never moves a card here. |

Applying the configured **trigger label** (`[board] trigger_label`, default `ai`) to an open card outside **Backlog** starts the pipeline. A card can also wait on dependencies: link one card as **blocked by** another in its drawer's **Dependencies** tab, and a triggered card moves to **Queue** until every blocker reaches **Done** (staying in **Queue** across restarts), then starts automatically on reconcile. A pending user comment (or a requested audit) still runs a blocked card.

Every card runs plan-first and orchestrated automatically — the bridge enforces both and the agent never chooses between planning and implementation; no `plan-first`/`orchestrator` labels are attached or needed. The conversation ID is stored invisibly at the bottom of the card description as `<!-- <provider>-session:<uuid> -->`; never edit that session footer by hand — the board editor and `POST /api/kanban/edit` preserve it, and comments resume the same session.

Plan-first runs end in **Need Action** with numbered questions. Answer them on the card or use the Q&A **Do it** button. Implementation unlocks only on an explicit approval comment: `do it`, `proceed`, `go ahead`, `implement`, `start implementing`, or `LGTM — implement`. Bare replies such as `ok`, `yes`, `sounds good`, `ship it`, or `approved` are answers, not approval; the gate reads only the latest genuine user comment.

Audits are on demand, never a column move. Open the card drawer and click **🔍 Audit** in the header, or **🔍 Run Audit** in the report panel. The audit is read-only, covers the parent run and every subagent, and appends a **💰 Estimated Cost** breakdown. It always returns the card to **Need Action**: a clean pass attaches `audited`; findings add red `audit:<flag>` labels and the audit comment. There is no Flagged column. Finished runs (`STATUS: DONE`) also land in **Need Action**, and a card moves to **Done** only when you drag it there, click the green **✓ Done** button in its drawer header, or comment `done`, `mark done`, `move to done`, or `close` (zero tokens).

Attachments are two-way: card files are copied into `<task-dir>/.kanban-attachments/` before each run, and an agent can emit `ATTACH: <path>` (optionally `| <title>`) to publish a file back to the card. Uploads are capped by `[runtime] max_attachment_mb` (default 100 MB); images render inline, while other files — including SVG and HTML — stay download links.

Workspace mode is strictly board-bound; no `worktree`/`scratch` label is attached. A repo/workdir board gets an isolated `git worktree` at `~/workspace/kanban-tasks/<repo>-task-<id>-wip-<8hex>/` starting on a placeholder `wip-<8hex>` branch derived from the card id (the directory name keeps the placeholder), so parallel cards never collide. On the plan turn the agent emits one `BRANCH: <kebab-slug>` line; the bridge renames the branch before publish (never once pushed or linked to a PR) and the worktree path stays unchanged. Existing worktrees keep their legacy `kanban/<id-tail>-<slug>` branch, which PR discovery still recognizes. A multi-repo workdir plans without creating any worktrees or branches; the plan emits `REPOS: a, b` alongside `BRANCH:`, and implementation creates worktrees/branches only for the selected repos, reusing existing worktrees and never falling back to all repos when no selection exists. A general board gets a standalone scratch git repo per card under the tasks root. Boards are the only repo/workspace target and resolve repos from `~/workspace/belphegor/repos/<name>`. Retired labels (`plan-first`, `orchestrator`, `worktree`, `scratch`, `in-place`, `just-do-it`, `direct`) and legacy `model:*`/`repo:*` labels are purged and ignored for routing, so old cards follow their board's mode and `repo:*` labels no longer select a workspace. The board mode is exposed on `GET /api/kanban/board` and shown as a compact chip next to the board name in the TopBar. The bridge attributes bot activity separately; legacy `model:*` labels are no longer attached and are purged.

## Native board

The board (`/kanban`) is the app entry point — `/`, `/board`, and the legacy `/ui` route redirect here — and it is a React + Vite app under `frontend/` that calls Belphegor's own `/api/kanban/*` endpoints. The card drawer shows no Mode chip (workspace mode is board-bound and shown next to the board name in the TopBar). The **Details** tab shows the full description rendered as Markdown, with an **Edit** button that swaps in a textarea and saves through `POST /api/kanban/edit`; the hidden `<!-- <provider>-session:<uuid> -->` session tag is preserved automatically. The drawer header also offers a green **✓ Done** action, which moves the card to the board's Done column (it is hidden once the card is there and disabled while a turn or audit is live or a run is queued, and it costs no agent tokens), and **Delete**, which asks for confirmation and then hard-deletes the card through `POST /api/kanban/delete`, purging its workspace/worktree, run journal, reports, verification receipt, prompt extra, and attachments (session logs are kept); a live, planned, audited, or claimed run is refused with a 409. The **Comments** tab opens first, the **Agents** tab shows a spawn graph with a Graph/Tree toggle, per-node live transcripts, and a run selector, and the **Files** tab lists attachments.

Comments render newest first. The composer supports **Attach**, paste, and drag-and-drop; uploaded files become native attachments and are inserted into the Markdown you are writing. The board chimes when a card enters **Need Action**, with a persisted mute toggle and background polling. Build output is committed under `console/static/kanban/`, so the bridge serves it with **no Node.js at runtime**; rebuild with `cd frontend && npm ci && npm run build`.

## Providers

| Provider | Runtime | Notes |
| --- | --- | --- |
| `opencode` *(default)* | Host `opencode` | `[models] opencode` fallback list, `opencode_agent`, `opencode_bin`, `opencode_config`. |
| `claude` | Host `claude` | `[models] claude` fallback list; blank `claude_bin` auto-detects `claude` on PATH or `~/.local/bin/claude`. |

Select one with `[runtime] agent_provider` and restart. Upgrading from a config that still sets `agent_provider = "agy"`: change it to `opencode` or `claude`, because the bridge refuses to start with the removed provider. Stale `agy_*` / `[models] agy*` keys are ignored. Provider model lists are tried in order. `[models] worker` pins built-in `general`/`explore` subagents on `opencode` and `Explore`/`general-purpose` subagents on `claude` (blank uses each provider's default); `[models] reviewer` is the read-only reviewer (blank falls back to the worker/parent model); `[models] orchestrator` and `[models] auditor` override those roles on both providers.

Claude model suggestions on the Settings page come from the Anthropic Models API at runtime; no Claude model IDs are hardcoded. Authenticate with the first present of `ANTHROPIC_AUTH_TOKEN` (Bearer), `ANTHROPIC_API_KEY` (`x-api-key`), `CLAUDE_CODE_OAUTH_TOKEN`, or `CLAUDE_OAUTH_TOKEN` (Bearer), optionally overriding the base URL with `ANTHROPIC_BASE_URL`. These variables are read from the daemon's process environment, so the `belphegor` service must receive them via its environment, a systemd drop-in, or an `EnvironmentFile` — credentials stored only in Claude Code's own login store are not read. Without them the Claude suggestion list is empty and the model field stays free-text; the model still runs as configured.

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

Claude Code and OpenCode both run **on the host**, using the host's own toolchains (`git`, `gh`, node, language runtimes, and so on). There is no container, but the daemon applies an OS-level sandbox to every agent CLI: Landlock on Linux and Seatbelt on macOS. A run can write its card worktree, the owning repo's `.git`, temp directories, provider state, and build caches; extra paths can be allowed with `[sandbox] extra_paths` (tilde-expanded). Confinement can be disabled with `[sandbox] enabled = false` (not recommended), and the sandbox fails closed when it is unavailable. A run executes as your user in the card's task directory, so the tools it needs must be installed on this machine.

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

Skills are discovered natively: Claude Code reads `~/.claude/skills` and the project's own skills, and OpenCode discovers its global and project skills. The former agent-facing board CLI has been retired; agents operate the board through the in-daemon **MCP server** when configured, with the bridge's HTTP API (`/api/kanban/*`) — both documented in `skills/belphegor/SKILL.md` — as the fallback and safety guide. The skill itself remains an optional reference; the MCP server and HTTP API are always available from the running daemon.

## MCP server

`belphegord` exposes a **stateless Streamable HTTP** MCP endpoint at `POST http://localhost:8787/mcp` (use `[runtime] public_url` in installed setups). It has **no authentication** — the same local-only trust boundary as the existing HTTP API — so do not expose it publicly without external access control.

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

Tools (12): `list_boards`, `get_board`, `get_card`, `create_card`, `edit_card`, `move_card`, `comment_card`, `update_labels`, `delete_card`, `audit_card`, `interrupt_card`, `stop_card`.

The same safety rules apply as with the HTTP API: never attach the trigger label unless the user explicitly asked, never grant `access:*` labels or approve access, never include session metadata, and know that cards never move to **Done** automatically while `delete_card` and the run controls (`interrupt_card`, `stop_card`) are destructive. `skills/belphegor/SKILL.md` remains the optional fallback and safety guide.

## Versioning

`VERSION` holds the intentional semver base and is the only version file you edit. At build time the Rust `build.rs` bakes git build metadata into `belphegord` — `1.0.0+build.<commit-count>.<short-sha>`, plus `.dirty` when tracked files have uncommitted changes — so the displayed version advances with every commit. The value appears at `/health` and `/api/status`, in the console header, and as the read-only `BELPHEGOR_VERSION` setting. Set the `BELPHEGOR_VERSION_BUILD` environment variable to `off` (also `0`/`false`/`no`) to show the plain base; it is read at build time and at runtime (where it strips baked metadata) and is not a `config.toml` key. A checkout without git falls back to the base version.

```bash
python3 bump_version.py patch            # dev helper: 1.0.0 -> 1.0.1
python3 bump_version.py minor            # 1.0.0 -> 1.1.0
python3 bump_version.py major            # 1.0.0 -> 2.0.0
python3 bump_version.py --set 1.0.0      # pin an exact version
python3 bump_version.py patch --dry-run  # print without writing
```

Rebuild/reinstall (`./install.sh` or `./run.sh --release`) after bumping `VERSION` so the new build metadata is compiled in. `bump_version.py` is a self-contained optional dev-only script that requires `python3`; neither the daemon nor `install.sh` needs Python.

## Python removal and rollback

The Python production tree (`bridge.py`, `belphegor/`, `providers/`, `console/pages/`, `report/`, `ui_backend/`, and the old `tests/`/`tools/parity/` at the repo root) and its parity oracle archive were removed after the one-release cycle (backlog card `1797339465509551571`); neither was part of current checks or runtime. To roll back to the last Python release, check out the historical tag `python-oracle-final` (commit `19bc0f9`, the last Python-serving main merge before PR #181 moved serving to Rust) from git history, run that tag's old Python `install.sh`/`belphegor.service` (it uses `uv run bridge.py`), and reinstall; the daemon is Rust in this tree.

## Operations and backups

```bash
systemctl --user status|restart|stop belphegor
journalctl --user -u belphegor -f
~/workspace/belphegor/run.sh          # macOS or standalone, no systemd
```

Set `[runtime] notify = "off"` (or `BELPHEGOR_NOTIFY=off`) to disable desktop notifications. State lives in four places:

1. **Board database** — `~/.local/share/belphegor/board/board.sqlite3` (plus `-wal`/`-shm` while running). Take a consistent copy with `.backup`, never by copying a live file:
   ```bash
   mkdir -p ~/backups/belphegor
   sqlite3 "$HOME/.local/share/belphegor/board/board.sqlite3" \
     ".backup '$HOME/backups/belphegor/board-$(date +%F).sqlite3'"
   ```
   Restore with the service stopped so it reopens the restored file.
2. **Board attachments** — `~/.local/share/belphegor/board/attachments/`; archive it with the DB so comment links keep resolving.
3. **Task repos, run journals, logs, and reports** — `~/workspace/kanban-tasks/`, `~/.local/share/belphegor/runs/`, `logs/`, and `reports/`.
4. **Secrets** — `~/.config/belphegor/`; back it up encrypted only (for example `restic`/`borg`).

## Repository layout

```text
belphegor/
├── README.md / AGENTS.md        # guide + agent guardrails (CLAUDE.md, GEMINI.md symlinks)
├── VERSION / bump_version.py    # optional self-contained Python dev version-bump helper (not needed to install/serve)
├── config.example.toml
├── rust/                        # Rust daemon workspace: belphegord (axum + tokio + SQLite)
│   ├── src/                     # HTTP/API, board, runner, providers, console, config, bootstrap
│   └── tests/                   # Rust integration suites (incl. install.rs installer smoke)
├── console/static/              # console.css, common.js, pages/*.js, icons, built kanban/ bundle
├── frontend/                    # React + Vite source for the native board
├── skills/belphegor/SKILL.md     # optional board-usage skill (not installed automatically)
├── scripts/make_icons.py        # dev-only icon generator
└── install.sh / run.sh / belphegor.service
```

## Rust daemon (`belphegord`)

`rust/` builds the single serving binary `belphegord` (axum + tokio + bundled SQLite). It implements
the board, runner/providers, journal/activity/reports, signed links, audits, bootstrap, console and
webhook routes; Python and `uv` are not required.
`install.sh` builds it with `cargo build --release --locked` and installs it to
`~/.local/bin/belphegord`; the systemd unit runs that binary.

```bash
cd rust
cargo build --release --locked
cargo test
cargo clippy --all-targets -- -D warnings
cargo run -- --port 8788      # local run bound to 127.0.0.1
```

## Testing

```bash
cd rust && cargo fmt --check && cargo clippy --all-targets -- -D warnings && cargo test
bash -n install.sh run.sh
cd frontend && npm ci && npm test && npm run build
./install.sh                              # real-HOME smoke; `cargo test --test install` uses a fake $HOME
```

The Rust suite is offline-safe: harnesses use temp directories and no network or live board service. `cargo test --test install` runs `install.sh` in a fake `$HOME` with stub `cargo`/`systemctl` and failing `python3`/`uv` stubs. The checks require neither Python nor `uv`; frontend tests run with Node's built-in test runner.

## Adding providers

- **Board:** the bundled SQLite board in `rust/src/repository/db.rs` / `rust/src/service/boards.rs` is the only backend.
- **Agent:** add the provider in `rust/src/providers/`, register it in `rust/src/providers/mod.rs`, set `[runtime] agent_provider`, rebuild/reinstall, and restart.

## Troubleshooting

- **Service down:** `lsof -iTCP:8787 -sTCP:LISTEN`, `curl -sf http://127.0.0.1:8787/health`, then `journalctl --user -u belphegor -n 200 --no-pager`.
- **Run diagnostics:** inspect `~/.local/share/belphegor/logs/`, `runs/`, and `reports/`, plus the card drawer's **Agents** tab for live and historical transcripts.
- **Settings are read-only:** `port`, `bind`, `public_url`, and board/label/column names are lockout-risk values; edit `config.toml` and restart instead of changing them in the console. Each card's **Read-only values** summary lists them with their effective value and owning `[section] key`.
- **Skills not applied:** providers load skills natively, so check your user-global directories (`~/.claude/skills`, `~/.config/opencode/skills`) and the repo's own project skills. The repo ships only `skills/belphegor/SKILL.md` and does not install it — copy or symlink it yourself if you want it.
