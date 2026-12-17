# Belphegor (`~/workspace/belphegor/`)

Operational notes for AI agents (`claude`, `opencode`, etc.) working in this repository.

## Safety Guardrails
- **Trigger label (`BELPHEGOR_TRIGGER_LABEL`, e.g. `ai` or `claude`)** starts real, quota-consuming headless agent sessions (cards in **Backlog** stay parked until moved out). Never apply it unless explicitly asked.
- **Never touch session metadata** (`<!-- <provider>-session:<uuid> -->` at the end of card descriptions).
- **Never grant `access:*` labels or approve `/access` links** — access approvals belong strictly to the user.
- **Automatic PR access request:** when a DONE repo run has unpushed commits and no PR, the bridge posts the `access` request for the tool declared with `opens_pr = true` (Approve/Deny links) automatically, at most once per card; approving resumes the run so the next turn pushes the branch and opens the PR. The bridge never auto-grants access.
- **Never print secrets** from `~/.config/belphegor/config.toml` (the `[secrets]` section).
- **One config file:** `~/.config/belphegor/config.toml` (0600, dir 0700); override the path with `BELPHEGOR_CONFIG_FILE`.

## Active Board (built-in SQLite)
- **UI & IDs:** Opening `[runtime] public_url` lands on the native board: `GET /` redirects to `/kanban` (default `http://localhost:8787/kanban`), and `/board` and the legacy `/ui` route also redirect there. Read `[board] trigger_label` from `~/.config/belphegor/config.toml` (or `GET /api/kanban/board?board_id=...`, which returns `trigger_label`) — never hardcode machine-specific board/list/label IDs in shared docs/code.
- **Storage:** `~/.local/share/belphegor/board/board.sqlite3` plus attachments under `~/.local/share/belphegor/board/attachments/` (override with `[paths] board_db` / `board_attachments` or `BELPHEGOR_BOARD_DB` / `BELPHEGOR_BOARD_ATTACHMENTS`). Take backups with SQLite's `.backup` command (for example `sqlite3 SRC ".backup 'DST'"`), not by copying a live database file.
- **Columns (7):** `Backlog` *(parked/ignored)*, `To-Do`, `Queue` *(waiting for a free run slot or an unfinished dependency blocker; configurable via `[board] queue_bucket` / `BELPHEGOR_QUEUE_BUCKET`; auto-moved onward when a slot frees or every blocker reaches Done on reconcile; blocker-parked cards stay in Queue across restarts, while unmarked non-blocked Queue cards go to Need Action)*, `Need Action` *(question/approval/access/setup/failure, plus finished-run and audit review)*, `Planning` *(plan-first phase gathers info + plans; no production changes)*, `Doing` *(implementation run)*, `Done` *(closed, user-only)*
- **Labels:** `<BELPHEGOR_TRIGGER_LABEL>` (e.g. `ai`/`claude`), `audited` / `audit:<flag>` *(bridge-managed audit status; never attach by hand)*, `audit-request` *(transient on-demand audit trigger; removed when the audit completes; not user-attachable)*. Plan-first + orchestration are implicit for every card (no label is attached), and workspace mode is strictly board-bound: a repo/workdir board runs in an isolated worktree (multi-repo workdirs plan with no worktrees and provision only plan-selected repos, reusing existing ones), a general board in a standalone scratch folder. Boards are the repo/workspace target; `repo:*` labels are retired and never select a workspace. Legacy per-card mode labels (`worktree`, `scratch`, `in-place`, `just-do-it`) are retired too: they no longer affect routing, old cards follow their board mode, and they are never attached to new cards. Board mode is exposed on `GET /api/kanban/board` and shown as a compact chip next to the board name in the TopBar; the card drawer has no Mode chip, and card detail `workspace.mode` uses the card's board mode. A convergent purge runs on every `ensure_setup`/reconcile tick and deletes the retired built-in labels (`plan-first`, `orchestrator`, `worktree`, `scratch`, `in-place`, `just-do-it`, `direct`) plus legacy `model:*` and `repo:*` labels from every board — including a user-created label that uses one of those exact names — while never deleting the trigger label. Approval is recorded in the run journal without swapping labels.
- **Done & Audit policy:** Cards **never** move to **Done** automatically — finished runs (`STATUS: DONE`) and **every** audit result (clean or flagged) land in **Need Action** for user review until the user drags the card to **Done**, clicks the drawer's green **✓ Done** button, or comments `done` / `mark done` / `move to done` / `close` (0 tokens). Audits are triggered on demand, never by a column move: open the card detail drawer and click **🔍 Audit** in the drawer header, or click **🔍 Run Audit** in the report panel. Each audit is read-only, covers the parent run **and** every spawned subagent, appends a `💰 Estimated Cost` breakdown to the audit comment, and always returns the card to **Need Action**. A clean pass attaches the `audited` label; findings appear as red `audit:<flag>` labels on the card plus the audit comment — there is **no Flagged column**. Re-auditing is allowed any time from the same button. **Follow-ups:** the bridge owns the canonical `Merge PR #N` Follow-up — agent merge variants are normalized into it and it is auto-checked once the PR is `MERGED` — and any open Follow-up item keeps the card in **Need Action**.

**Bridge-side DONE gate:** a clean `STATUS: DONE` on a repo card still lands in **Need Action** when the branch has commits that are not on its own remote (a local-only merge or fixup — never measured against `main`) or tracked files are left uncommitted. A never-pushed branch counts as unfinished when it has commits ahead of the base and no PR, and a protected live branch (`main`/`master`/`trunk`) forces **Need Action** and is never renamed. Untracked artifacts (screenshots, `.kanban-generated/` output) are deliverables and never block. Plan-only runs are exempt from the dirty gate, but a plan turn that changes tracked files is rejected with a notice and its changes stay for review instead of being committed.

## Architecture
- **Serving/install/run:** `belphegord` — the Rust daemon built from `rust/` (axum + tokio + bundled SQLite). `install.sh` builds `rust/` with `cargo build --release --locked` and installs `~/.local/bin/belphegord`; `belphegord --init-config` bootstraps config; `belphegor.service` runs it; `run.sh [--release]` runs it for development. The Python production tree and archived oracle have been removed after the one-release cycle; these entrypoints never require Python or `uv`.
- `VERSION` + Rust `rust/build.rs` / `rust/src/utils/version_format.rs`: Root `VERSION` holds the hand-bumped semver base; the build bakes git metadata (`+build.<count>.<short-sha>[.dirty]`, disabled by `BELPHEGOR_VERSION_BUILD` set to `off`/`0`/`false`/`no`); `bump_version.py` is a dev helper updating the base (`patch|minor|major`, `--set`, `--dry-run`).
- `rust/src/`: Rust implementation — `main.rs` (entrypoint, `--init-config`, signals); HTTP/MCP handlers in `transport/api.rs`/`transport/routes.rs`/`transport/report_routes.rs`/`transport/signed_routes.rs`/`transport/mcp.rs`; board and task model in `repository/db.rs`/`service/boards.rs`/`repository/board_ops.rs`/`service/task_model.rs` (SQLite schema/CRUD/attachments, session footer, branch placeholders); dispatch in `service/runner.rs`/`service/jobs.rs`/`service/routing.rs`/`utils/process.rs`; `providers/` (Claude + OpenCode + live SSE); run history in `repository/journal.rs`/`service/liveness.rs`/`service/activity.rs`/`service/live_transcript.rs`/`service/transcript_stream.rs`/`service/reports.rs`/`repository/report_store.rs`; audits, workspace, PR links, approvals, markdown, previews, and verification in `service/audit.rs`/`service/workspace_ops.rs`/`service/pr_links.rs`/`service/approvals_format.rs`/`service/markdown.rs`/`service/preview_support.rs`/`service/verification.rs`/`service/git_gates.rs`; bootstrap/config/settings in `utils/bootstrap.rs`/`utils/config.rs`/`utils/settings.rs`/`service/settings_write.rs`; infrastructure utilities/logging in `utils/`; console/UI in `transport/console.rs`/`transport/page_theme.rs`; webhook in `transport/webhook.rs`. Browse the module directories for the full layout.
- `console/static/` + `frontend/`: Prebuilt React/Vite board bundle and multi-page console assets served by `belphegord`; source under `frontend/`; rebuild with `cd frontend && npm ci && npm run build`.
- **Python removal and rollback (historical):** removed after the one-release cycle (backlog card `1797339465509551571`). Rollback source tag `python-oracle-final` at commit `19bc0f9` (the last Python-serving main merge, PR #180, before PR #181 moved serving to Rust) remains in git history; checkout the tag, run its old Python `install.sh`/unit that uses `uv run bridge.py`, and reinstall. The Rust daemon and `install.sh` never require Python or `uv`.
- **Per-role models:** `BELPHEGOR_ORCHESTRATOR_MODEL` selects the main coordinator; `BELPHEGOR_RESEARCHER_MODEL`, `BELPHEGOR_WORKER_MODEL`, `BELPHEGOR_INTEGRATOR_MODEL`, and `BELPHEGOR_REVIEWER_MODEL` pin read-only researcher, scoped implementation worker, integrator/commit, and read-only reviewer subagents (each falls back to `worker` when blank). `BELPHEGOR_AUDITOR_MODEL` selects the manually triggered Auditor (distinct from the reviewer that judges the diff plus a bridge-stamped, HMAC-signed verification receipt). Claude and OpenCode expose native `researcher` / `worker` / `integrator` / `reviewer` subagents with those pins. On `agy`, the same pins are enforced by a generated workspace `PreToolUse` hook (injected via `--add-dir`) that rewrites `invoke_subagent`'s `Model` tier by role (`flash` maps to Gemini 4 Hydrogen; exact slugs are not accepted by agy yet).
- **Delegation contract (applies to every card):** the orchestrator decides per task whether to work directly or delegate based on complexity/breadth. Simple read-only questions, focused lookups, and small single-file changes can be handled directly (including the commit); broad research or multi-file implementation should be delegated with one writer per file (shared/hot files reserved for an integrator child) and 2–4 parallel children only when workstreams are independent. A delegated or multi-file meaningful diff gets one aggregated read-only `reviewer` pass; trivial direct work skips the ceremony.
- There is no in-tree skills pack: providers load their own user-global skills (`~/.claude/skills`, `~/.config/opencode/skills`) plus repo/worktree project skills, and the daemon copies or projects nothing into those directories. The Claude provider reads the host skills directory directly; OpenCode discovers skills natively.
- `skills/belphegor/SKILL.md`: The repo's **only** skill — how to use/connect to the board. Belphegor does not install or symlink it (`install.sh` never touches skill directories), so the user copies or symlinks it into `~/.claude/skills/`, `~/.config/opencode/skills/`, or a repo's `.claude/skills/` to have agents load it. The `kb-*` skills are the user's own globals, not shipped here.
- **Board operations (MCP + HTTP API):** the former agent-facing board CLI has been retired. Agents use the in-daemon MCP server at `POST /mcp` (preferred when configured) with the bridge's `/api/kanban/*` HTTP endpoints on `[runtime] public_url` (default `http://localhost:8787`) as fallback, as documented in `skills/belphegor/SKILL.md`.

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
- **Multi-repo selection:** a fresh multi-repo workdir plan turn creates no worktrees or branches
  (umbrella cwd, `ctx.multi_repo = true`, `ctx.repos = []`). The plan emits `REPOS: a, b` alongside
  `BRANCH:`; implementation creates worktrees/branches only for selected repos, reuses existing
  worktrees, and never falls back to all repos when no selection exists.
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

### Card title proposals

- On the plan turn the agent may emit one `TITLE: <concise title>` line (plain text, <=120 chars).
  `agent_output.extract_title_directive` strips it from the plan reply and the plan report stores
  `proposed_title`; the card title is **not** changed at plan time.
- When the user approves the plan and the implementation turn starts, the runner applies the
  proposal with a compare-and-set title update (`Board::rename_card_title`; a manual title edit
  wins), uses the new title for that turn's report and notifications, and appends
  `🏷️ Card renamed to …` only when it changed. Follow-up turns never rename the card again.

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
  kills that card's process group (`SIGTERM`, 5 s grace, then `SIGKILL`), and forces one follow-up
  run (`jobs.enqueue_now`). The interrupted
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
- **Install/update:** `./install.sh` — builds `rust/` (`cargo build --release --locked`), installs `~/.local/bin/belphegord`, links `~/workspace/belphegor`, runs `belphegord --init-config`, installs/enables the unit. Python and `uv` are not required.
- **Linux (`systemd`):** `~/.config/systemd/user/belphegor.service` runs `~/.local/bin/belphegord` (`systemctl --user status belphegor`, `journalctl --user -u belphegor -f`). `Restart=on-failure` with `RestartForceExitStatus=3`; `TimeoutStopSec=180` bounds drain.
- **macOS/dev (`run.sh`):** `~/workspace/belphegor/run.sh` runs `cargo run --manifest-path rust/Cargo.toml --`; `./run.sh --release` uses `~/.local/bin/belphegord` if installed, else `cargo run --release --`. Set `BELPHEGOR_NOTIFY=off` to suppress desktop notifications.
- Check liveness: `lsof -iTCP:8787 -sTCP:LISTEN` and `curl -sf http://127.0.0.1:8787/health` (the response includes the running version); `/api/status` adds jobs, repos, and pricing state.
- Checks: `cd rust && cargo fmt --check && cargo clippy --all-targets -- -D warnings && cargo test`; `cargo test --test install` covers `install.sh` in a fake `$HOME` (stub `cargo`/`systemctl`, failing `python3`/`uv` stubs); `bash -n install.sh run.sh`; `cd frontend && npm ci && npm test && npm run build`; `./install.sh` for a real-HOME smoke. Runtime and checks do not require Python or `uv`.
