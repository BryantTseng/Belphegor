# kb-agent (Planka v2 ↔ Headless `agy` / `claude`)

**kb-agent** — formerly `kanban-bridge` — bridges a self-hosted **Planka v2** kanban board to
headless **`agy --sandbox`**, **Claude Code (`claude`)**, or **OpenCode** sessions. Pluggable
`BoardProvider` / `AgentProvider` interfaces let you swap boards (e.g. Trello, Linear) or agent
runtimes without touching the orchestrator.

This is a standalone repository: [BryantTseng/kanban-agent](https://github.com/BryantTseng/kanban-agent).
The package used to live in `dotfiles/kanban-bridge`; `migrate.sh` upgrades an existing install
in place.

---

## Architecture & Workflow

- **Live board UI:** self-hosted Planka v2 at `KB_PUBLIC_URL/board` (default
  `http://localhost:8787/board`), proxied by the bridge on the same host and port as the console,
  backed by PostgreSQL 16 with live WebSocket refresh.
- **Multi-page console:** stdlib-only web console served from the same host/port, split into
  **Overview** (`/`), **Boards** (`/boards`), **Tools** (`/tools`), **Tasks** (`/tasks`),
  **Settings** (`/settings`), and **Logs** (`/logs`). No build step, no third-party deps.
- **Trigger:** applying the configured trigger label (`KB_TRIGGER_LABEL`, default `agy` — or
  `claude`) to any open card outside **Backlog** starts a headless agent run in
  `~/workspace/kanban-tasks/task-<id>-<slug>/` (or an isolated git worktree for `repo:<name>` cards).
- **Session persistence:** the conversation ID is stored invisibly in the card description as
  `<!-- <provider>-session:<uuid> -->`, so every human comment resumes that exact session.
- **Bot user:** moves, checklists, labels, attachments, and replies are performed as a dedicated
  Planka `boardUser` (`BOT_USERNAME`, board `editor` role) so the Actions feed stays clean.
- **Columns:** **Backlog** (parked/drafts; ignored until moved out), **To-Do**, **Need Action**,
  **Doing**, **Pending**, **Auditing**, **Done** (Planka *closed* list, user-only), **Flagged**.
- **Done & audit policy:** cards never move to **Done** automatically. Audits run only when the
  user moves a card to **Auditing**; clean audits land in **Pending**, problems in **Flagged**
  with `audit:<flag>` labels.
- **Plan-first + orchestrator defaults:** new cards explore and write a spec first, delegating
  implementation/review to subagents. `just-do-it` is the only escape hatch (direct + worktree +
  orchestrator off). Reply `do it` / `proceed` to unlock implementation.
- **Two-way attachments:** card files/images are downloaded into `<task-dir>/.kanban-attachments/`
  before a run; agents upload generated files with `ATTACH: <path>`.
- **Access grants:** `gh`, AWS, and Azure credentials are never granted by default. The agent
  requests them with `ACCESS_REQUEST: <items>` and the user approves HMAC-signed
  ✅ Approve / ❌ Deny links.
- **Auto-reload & graceful stop:** editing `bridge.py`, `ui.py`, `providers/*.py`, `tools/*.py`,
  or `console/**/*.py` drains active runs and exits `3`, so systemd restarts cleanly. One Ctrl-C
  or `systemctl --user stop` finishes running jobs; a second Ctrl-C interrupts them.

---

## Repository layout

```text
kb-agent/
├── README.md                 # This runbook
├── AGENTS.md                 # Operational guardrails (symlinked as CLAUDE.md & GEMINI.md)
├── bridge.py                 # Core orchestrator (uv PEP 723 script)
├── ui.py                     # Web UI backend helpers + console back-compat
├── report_ui.py              # Report rendering + Q&A helpers
├── console/                  # Multi-page web console (stdlib, no build step)
├── providers/                # Board/agent providers: planka, agy, claude, opencode
├── tools/                    # Access tools: gh, azure, aws, aws-elevated
├── agent/Dockerfile          # Claude Code container image (kb-agent:latest)
├── skills/kb-agent/          # Agent skill: SKILL.md + scripts/kb-agent.py
├── tui/                      # Optional read-only Rust terminal UI
├── swiftbar/kb-agent.30s.py  # Optional macOS SwiftBar menu-bar plugin
├── planka/docker-compose.yml # Planka v2 + PostgreSQL 16 (localhost only)
├── planka_stack.py           # Provisions Planka, board, bot, lists, labels
├── tests/                    # Fast isolated unit tests
├── install.sh                # Idempotent bootstrap (fresh install)
├── migrate.sh                # Upgrade an existing kanban-bridge install
├── migrate_env.py            # Env-file rewriter used by migrate.sh
├── run.sh                    # Standalone runner (alternative to systemd)
├── kb-agent.service          # systemd user unit
└── env.example               # Template for ~/.config/kb-agent/env (no secrets)
```

---

## Install (fresh machine)

Prerequisites: Linux with a systemd user session, `docker` + `docker compose`, `uv`,
`agy` (authenticated) or `claude`, `git`, `python3`, `openssl`, `notify-send`.
Optional access CLIs: `gh`, `aws`, `az`.

```bash
git clone git@github.com:BryantTseng/kanban-agent.git ~/workspace/kb-agent
cd ~/workspace/kb-agent
./install.sh
```

`install.sh` is idempotent and:

1. links `~/workspace/kb-agent -> this repo` (or leaves a real directory untouched);
2. creates `~/.config/kb-agent/env` from `env.example` (`chmod 600` in a `700` dir), generates
   secrets, and migrates a legacy `planka/.env` / `planka.env` if present;
3. installs and enables `~/.config/systemd/user/kb-agent.service` (**does not start it**);
4. links `skills/*/SKILL.md` into `~/.config/opencode/skills`, `~/.claude/skills`, and (when
   present) `~/workspace/.agents/skills` and `~/workspace/.claude/skills`, removing stale
   `kanban-bridge` links.

If a legacy `~/.config/kanban-bridge` exists and `~/.config/kb-agent` does not, `install.sh`
stops and tells you to run `migrate.sh` so secrets and state are preserved.

---

## Migrating from kanban-bridge

```bash
cd ~/workspace/kb-agent
./migrate.sh --dry-run     # preview
./migrate.sh               # migrate, install, enable and start
```

`migrate.sh` flags:

| Flag | Effect |
| --- | --- |
| `--dry-run` | print every step without changing anything |
| `--no-start` | install/enable the unit but do not start it |
| `--build-image` | also build the `kb-agent:latest` Docker image |

What it does:

- requires Linux + systemd, checks that `kb-agent.service` is not active and port `8787` is free
  (or held by the old service, which it stops);
- moves `~/.config/kanban-bridge` to `~/.config/kb-agent` (or backs the old dir up with a
  timestamp when both exist) and leaves a compat symlink;
- rewrites `~/.config/kb-agent/env` with `migrate_env.py` (`BRIDGE_*` → `KB_*`, legacy paths,
  legacy `kanban-agent` image name → `kb-agent:latest`), creating a mode-`600` timestamped backup;
- stops/disables/removes `kanban-bridge.service`;
- moves `~/.local/share/kanban-bridge` → `~/.local/share/kb-agent` and the old repos directory
  into `~/workspace/kb-agent/repos` when the destination is empty;
- runs `install.sh`, starts `kb-agent.service`, and polls `/health` for up to 60 s.

It never prints env values and never stops or restarts Planka.

**Rollback:** restore the timestamped config backup printed by the script
(`~/.config/kanban-bridge.bak.<timestamp>`) and re-enable the old unit from your previous
checkout.

---

## Configure

Edit **`~/.config/kb-agent/env`** — the only file you edit:

- `KB_PUBLIC_URL` — the address you open in a browser (default `http://localhost:8787`). The
  console is served at `/` and Planka at `/board` on that host/port; `PLANKA_URL` is derived.
- `PLANKA_ADMIN_EMAIL` / `PLANKA_ADMIN_PASSWORD` — Planka admin, used only on first database init.
- `PLANKA_BOARD_NAME`, `BOT_USERNAME`, `KB_TRIGGER_LABEL` — board, bot, and trigger label.
- `KB_AGENT_PROVIDER` — `agy` (default), `claude`, or `opencode`.
- `KB_REPOS_ROOT` — dedicated repo checkout dir (default `~/workspace/kb-agent/repos`).
- Optional tuning: `KB_RUN_TIMEOUT`, `KB_MAX_CONCURRENT`, `KB_NOTIFY`, `KB_TOOLS`,
  `KB_ORCHESTRATOR_MODEL`, `KB_SKILLS_DIR`, and the provider-specific `KB_*` settings documented
  inline in `env.example`.

Planka itself listens only on `127.0.0.1:3000`; the bridge proxies `/board` (HTTP + WebSockets),
so you never need a second public port.

---

## Run

### Linux (systemd user service)

```bash
systemctl --user start kb-agent.service
systemctl --user status kb-agent.service
journalctl --user -u kb-agent -f
curl -sf http://127.0.0.1:8787/health
```

On startup the bridge runs `planka_stack.py`: it starts the `planka` + `planka-postgres`
containers, waits for health, and idempotently provisions the admin key, bot user, board, lists,
and labels. Minted keys are written back into the env file. To run only the Planka step:

```bash
python3 ~/workspace/kb-agent/planka_stack.py up
```

### macOS (standalone runner + optional SwiftBar)

```bash
~/workspace/kb-agent/run.sh
ln -sf ~/workspace/kb-agent/swiftbar/kb-agent.30s.py \
  ~/Library/Application\ Support/SwiftBar/kb-agent.30s.py
```

Set `KB_NOTIFY=off` in `~/.config/kb-agent/env` when using SwiftBar.

---

## Claude Code container image

```bash
docker build -t kb-agent:latest ~/workspace/kb-agent/agent/
docker run --rm kb-agent:latest sh -c 'claude --version; gh --version; aws --version; az version'
```

Docker mode (`KB_CLAUDE_MODE=docker`, default) runs each turn in a fresh `kb-agent:latest`
container with an ephemeral auth-proxy token at `:8788`; the real `CLAUDE_OAUTH_TOKEN` never
enters the container. `KB_CLAUDE_MODE=host` runs the host `claude` CLI directly.

Behind corporate TLS inspection, place your PEM CA bundle at
`~/workspace/kb-agent/agent/ca-bundle.pem` (gitignored) before building.

---

## TUI (optional)

```bash
cd ~/workspace/kb-agent/tui
cargo run --release
```

Reads `PLANKA_URL`, `PLANKA_API_KEY`, and `KB_TRIGGER_LABEL` from `~/.config/kb-agent/env`.
Keys: `Tab`/`Shift+Tab` columns, `↑`/`↓` cards, `o` open, `r` refresh, `q` quit.

---

## Skill

The agent-facing skill lives in `skills/kb-agent/`:

- `skills/kb-agent/SKILL.md` — board semantics, safety guardrails, and examples;
- `skills/kb-agent/scripts/kb-agent.py` — bundled board CLI (reads `PLANKA_*` from the env file
  and never prints secrets).

`install.sh` links it into `~/.config/opencode/skills/kb-agent`, `~/.claude/skills/kb-agent`,
and the workspace skill dirs when they exist. Example:

```bash
KB=~/workspace/kb-agent/skills/kb-agent/scripts/kb-agent.py
$KB board
```

---

## Legacy compatibility

During and after migration these paths keep working:

- `~/workspace/kanban-bridge` → symlink to `~/workspace/kb-agent`
- `~/.config/kanban-bridge` → symlink to `~/.config/kb-agent`

Old service/unit names (`kanban-bridge.service`) and `BRIDGE_*` env keys are not supported after
migration; `migrate.sh` rewrites the env file for you.

---

## Tests

```bash
python3 -m unittest discover -s tests -q
bash -n install.sh migrate.sh run.sh
python3 -m compileall -q .
```

The suite is offline-safe (no network, no live Planka/Docker calls).

---

## Backup & restore

State lives in four places:

1. **Planka PostgreSQL DB:**
   ```bash
   docker exec planka-postgres pg_dump -U postgres planka | gzip > planka-$(date +%F).sql.gz
   gunzip -c planka-YYYY-MM-DD.sql.gz | docker exec -i planka-postgres psql -U postgres -d planka
   ```
2. **Planka uploaded files:** Docker volumes `planka_attachments`, `planka_avatars`,
   `planka_backgrounds`, `planka_favicons`.
3. **Task git repos & host audit logs:** `~/workspace/kanban-tasks/` and
   `~/.local/share/kb-agent/logs/`.
4. **Secrets (back up encrypted only):** `~/.config/kb-agent/`.

---

## Adding providers

- **New board (`BoardProvider`):** implement `providers/<board>.py`, register it in
  `providers/__init__.py`, set `KB_BOARD_PROVIDER=<board>` in `~/.config/kb-agent/env`, and
  restart `kb-agent.service`.
- **New agent (`AgentProvider`):** implement `providers/<agent>.py`, register it in
  `providers/__init__.py`, set `KB_AGENT_PROVIDER=<agent>`, and restart `kb-agent.service`.
