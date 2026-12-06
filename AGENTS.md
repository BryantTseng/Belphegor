# Belphegor (`~/workspace/belphegor/`)

Operational notes for AI agents (`agy`, `claudecode`, etc.) working in this repository.

## Safety Guardrails
- **Trigger label (`BELPHEGOR_TRIGGER_LABEL`, e.g. `agy` or `claude`)** starts real, quota-consuming headless agent sessions (cards in **Backlog** stay parked until moved out). Never apply it unless explicitly asked.
- **Never touch session metadata** (`<!-- <provider>-session:<uuid> -->` at the end of Planka card descriptions).
- **Never grant `access:*` labels or approve `/access` links** — access approvals belong strictly to the user.
- **Never print secrets** from `~/.config/belphegor/config.toml` (the `[secrets]` section) or `~/.config/belphegor/planka.env`.
- **One config file:** `~/.config/belphegor/config.toml` (0600, dir 0700). `planka.env` is generated runtime state; the legacy `env` file is only a fallback.

## Active Board (Planka v2)
- **URL & IDs:** Read `[runtime] public_url` (the Planka URL is `<public_url>/board`) and `[board] trigger_label` from `~/.config/belphegor/config.toml` (or run `belphegor.py board`) — never hardcode machine-specific board/list/label IDs in shared docs/code.
- **Columns:** `Backlog` *(parked/ignored)*, `To-Do`, `Queue` *(waiting for a free run slot; configurable via `[board] queue_bucket` / `BELPHEGOR_QUEUE_BUCKET`; auto-moved onward when a slot frees)*, `Planning` *(plan-first/orchestrator gathers info + plans; no production changes)*, `Need Action` *(question/approval/access/setup/failure or finished-run review)*, `Doing` *(implementation run)*, `Auditing` *(manual trigger)*, `Done` *(closed, user-only)*, `Flagged` *(audit issues)*
- **Labels:** `<BELPHEGOR_TRIGGER_LABEL>` (e.g. `agy`/`claude`), `plan-first` + `orchestrator` *(mandatory for every card)*, `worktree` / `scratch`, `repo:<name>`, `model:<model-name>` (auto-attached). `direct` / `just-do-it` are retired and ignored on historical cards; there is no approval-time label swap — explicit approval is recorded in the run journal. Legacy `in-place` cards still resolve.
- **Done & Audit policy:** Cards **never** move to **Done** automatically — finished runs (`STATUS: DONE`) and clean audits land in **Need Action** for user review until the user drags the card to **Done** or comments `done` / `mark done` / `move to done` / `close` (0 tokens). Audits run **only** when the user explicitly moves a card into **Auditing** (covering both parent + spawned subagents and appending a `💰 Estimated Cost` breakdown to the audit comment).

## Architecture
- `bridge.py`: Thin `uv run` PEP 723 entrypoint (provider setup, servers, signals, auto-reload via exit code `3`) plus compatibility re-exports so the historical `bridge.<name>` surface keeps resolving.
- `version.py` + `bump_version.py`: Root `VERSION` holds the hand-bumped semver base (`BASE_VERSION`); `version.py` appends git build metadata (`+build.<count>.<short-sha>[.dirty]`, disabled by the `BELPHEGOR_VERSION_BUILD` process env var — not a `config.toml` key — set to `off`/`0`/`false`/`no`) and `bump_version.py` updates the base (`patch|minor|major`, `--set`, `--dry-run`).
- `belphegor/`: Extracted implementation package — `runtime.py` (config snapshot + mutable process state), `workspace.py` (repo discovery, git, worktrees), `task_model.py`/`agent_output.py`/`prompt_build.py` (task classification, reply parsing, prompt assembly), `overview.py`, `notifications.py`, `jobs.py`, `audit.py`/`approvals.py`/`intake.py` (audits, signed access/proceed links, setup form), `runner.py` (task dispatch + run loop), `reports.py` (report/Q&A pages), `lifecycle.py` (recovery, reconcile loop, force stop), `main.py` (startup, signals, reload), and `web/` (`server.py` HTTP routes/Planka proxy, `proxy.py` auth proxy).
- `console/`: Multi-page web console (stdlib-only, no build step) that replaced the old single embedded `DASHBOARD_HTML` string. `console/__init__.py` holds the page registry + `render(name)` (and re-exports `DASHBOARD_HTML`); `console/layout.py` renders the shared HTML shell (head, nav, header, per-page scripts); `console/pages/*.py` hold one page each (overview, kanban, boards, tools, tasks, settings, logs); `console/assets.py::resolve_static` is a traversal-safe `/static/...` resolver; `console/static/` holds `console.css`, `common.js`, `pages/*.js`, and the prebuilt `kanban/` bundle. `bridge.py` serves pages + static assets and exposes slimmer per-page JSON endpoints.
- `ui.py`: Thin compatibility facade re-exporting `ui_backend` (kept for historical imports); `report_ui.py`: thin compatibility facade re-exporting `report`.
- `report/`: Report implementation package — `markdown.py` (markdown/SVG hardening, Planka/Q&A formatting), `questions.py` (Q&A marker parsing), `page.py` (HTML report page), `store.py` (persistence + signed links).
- `ui_backend/`: Web UI implementation package — `settings.py` (TOML settings read/update/validation), `pricing.py` (OpenRouter pricing overview), `catalog.py` (model catalog refresh/cache), `tasks.py` (task-dir sizes/deletion), `logs.py` (session log listing/tail).
- `providers/__init__.py`: `BoardProvider` and `AgentProvider` interfaces (`agent_workdir`, `extract_subagent_audits`), loader (`planka`, `agy`, `claude`, `opencode`), and proxy token registry. Shared plumbing lives in `providers/common.py` (secret-key sets, process/tool-label helpers), `providers/transcripts.py` (JSONL + tool-call formatting), `providers/streaming.py` (spawn/stream harness), and `providers/pricing.py` (OpenRouter pricing + cost estimation).
- `tools/__init__.py`: `AccessTool` base class and loader (`BELPHEGOR_TOOLS` filter + `available()` checks). One module per access item: `tools/gh.py`, `tools/azure.py`, `tools/aws.py` (`aws`, `aws-elevated`). The agent prompt's access list and workflow hints are generated from the enabled tools.
- `providers/planka.py`: Planka v2 backend (live WebSocket UI, `X-Api-Key`, board `editor` bot user for moves/checklists/labels/attachments/comments, provider-specific description session tag, webhooks).
- `providers/agy.py`: Host `agy --sandbox` backend (`stream-json`, immediate session capture, live `Subagents & Tasks` checklist emission with role-first `[subagent] <role> (<type>)` labels, subagent transcript audit extraction, host audit log, read-only `--mode plan` auditor).
- `providers/claude.py`: Claude Code backend (isolated `belphegor:latest` Docker containers + `:8788` OAuth proxy, or `BELPHEGOR_CLAUDE_MODE=host`, container workdir mapping, live `Subagents & Tasks` checklist emission with `[subagent] <role> · <description>` labels via the shared `subagent_label` helper (also used by `opencode`), subagent audit extraction, plus host read-only `--allowedTools Read,Grep,Glob` auditor).
- **Reviewer subagent (`BELPHEGOR_REVIEWER_MODEL`):** read-only reviewer that verifies diffs/test results inside normal task turns (distinct from the manually triggered Auditor). Pinned natively on `opencode` (dedicated `reviewer` agent, falling back to `BELPHEGOR_WORKER_MODEL`), via `--agents` on `claude`, and via a prompt hint on `agy`.
- **Orchestrator fan-out contract (applies to every card):** the orchestrator partitions work with one writer per file (shared/hot files reserved for a dedicated integrator child), runs 2–4 parallel children only when workstreams are independent (3+ files or 2+ modules, at least two independent workstreams), gates the combined diff through one aggregated read-only `reviewer` pass before reporting, and never edits files itself.
- `agent/Dockerfile`: Debian bookworm-slim image for containerized Claude Code runs (`claude`, `gh`, `aws`, `az>=2.70`, `uv`, `git`, `ripgrep`, `nodejs`, optional gitignored `ca-bundle.pem`).
- `skills_pack.py`: Repo-owned core skills pack in `skills/` (`belphegor`, `kb-investigation`, `kb-verification`, `kb-diagram`; versioned by `skills/VERSION`). `BELPHEGOR_SKILLS` (default on) is the single switch. `prompt_block()` injects a compact skill router plus the phase-preloaded skill (`plan` → `kb-investigation`, `implement`/`review` → `kb-verification`; preloaded skills are excluded from the advertised list), and providers project the pack without copying it: OpenCode gets skill paths via `opencode_config`, `agy` gets `.agents` symlinks via `materialize_agy`, and Claude mounts the repo `skills/` dir once. Architecture/flow work defaults to diagrams (`kb-diagram`).
- `skills/belphegor/`: The agent-facing board `SKILL.md` and bundled `scripts/belphegor.py` board CLI (installed by `install.sh`), part of the in-tree core pack.

## Native Board (`/kanban`)

The console's **Board** page (`/kanban`) is a React + Vite app under `frontend/`, talking to
the bridge's own `/api/kanban/*` endpoints. Build output is committed to
`console/static/kanban/`, so the bridge serves it with no Node.js at runtime. `/board` still
proxies the Planka v2 UI. Rebuild with `cd frontend && npm ci && npm run build`.
The card drawer opens saved agent reports in a native left slide-over panel backed by
`/api/kanban/report`, and report links inside comments open that panel instead of navigating
away.

## Running & Checking
- **Linux (`systemd`):** `~/.config/systemd/user/belphegor.service` (`systemctl --user status belphegor`, `journalctl --user -u belphegor -f`).
- **macOS (`run.sh`):** `~/workspace/belphegor/run.sh` (set `BELPHEGOR_NOTIFY=off` to suppress desktop notifications).
- Check liveness: `lsof -iTCP:8787 -sTCP:LISTEN` and `curl -sf http://127.0.0.1:8787/health`.
- **Legacy install:** upgrading from `kanban-bridge`? Run `./migrate.sh` first (intermediate `kb-agent` names), then `./migrate_to_belphegor.sh` to finish. Upgrading from the previous `kb-agent` names? Run `./migrate_to_belphegor.sh` directly. Add `--dry-run` to either to preview.
