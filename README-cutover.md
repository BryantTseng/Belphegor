# Planka removal cutover

This release makes the built-in SQLite board the default and removes Planka
from startup, runtime, configuration, the web proxy, and the shipped code.
Existing installs keep working through a one-release config alias:
`board_provider = "planka"` now resolves to the built-in board with a warning.

The one-time migration is:

1. back up config, SQLite data (if any), attachments, and Planka data,
2. import boards/lists/cards/comments/checklists/attachments from Planka,
3. switch `[runtime] board_provider` to `builtin`,
4. restart and verify `/kanban`,
5. only then delete the Planka containers and Docker volumes.

`cutover.sh` automates the guarded path. Steps marked **HUMAN** require a person
to review or confirm; the script does not do them.

---

## 0. Preconditions

- Run from the new Belphegor checkout (the one containing `scripts/import_planka.py`,
  `config_bootstrap.py`, and `providers/sqlite.py`).
- The old Planka stack is still running and reachable directly at
  `http://127.0.0.1:3000` (the compose stack uses host networking).
- `PLANKA_API_KEY` is still present in `~/.config/belphegor/config.toml`.
  The importer needs the admin key; it is never printed.
- Python 3.11+, `curl`. Docker is only needed for backup/cleanup of the old
  stack.
- Optional: apply the release patch/checkout first. `cutover.sh` ships at the
  repo root and reads the old config, but uses the new importer.

```bash
cd /path/to/belphegor
# if you received a patch file:
git apply /path/to/planka-removal.patch
```

Default board storage:

| Item | Default |
| --- | --- |
| SQLite database | `~/.local/share/belphegor/board/board.sqlite3` |
| Attachments | `~/.local/share/belphegor/board/attachments` |
| Board name on first start | `General` (`[board] default_board_name`) |

Override `board_db` / `board_attachments` under `[paths]`, or pass
`--db` / `--attachments-dir` to `cutover.sh` and `scripts/import_planka.py`.

---

## 1. Preview (safe, read-only)

```bash
./cutover.sh
```

This prints the resolved paths and runs `scripts/import_planka.py --dry-run`
against the direct Planka URL (`http://127.0.0.1:3000` by default). It writes
nothing, stops nothing, and deletes nothing.

If Planka is on another host/port:

```bash
./cutover.sh --planka-url http://planka.example:3000
```

Review the dry-run board/card/attachment counts. **HUMAN:** confirm the totals
match what you expect from the Planka UI before proceeding.

---

## 2. Apply (backup + import + switch + restart)

```bash
./cutover.sh --apply
```

What it does:

1. **Backup** to `~/.local/share/belphegor/backups/planka-removal-<timestamp>/`
   (mode `0700`):
   - `config.toml`
   - `board.sqlite3` plus `-wal`/`-shm` if present
   - `attachments.tar.gz` if the directory exists
   - any legacy `planka.env` copies
   - Docker container/volume listings
   - best-effort `planka-postgres.sql` (`pg_dump`), when the container is up
   - `MANIFEST.txt`
2. Runs the importer **dry-run** again.
3. Stops `belphegor.service` (if `systemctl` is available).
4. Runs the real import into the target database/attachments directory.
5. Sets `[runtime] board_provider = "builtin"` in `config.toml`.
6. Starts the service and verifies:
   - `/health` reports `"board": "builtin"`
   - `/api/status` has `board_url: "/kanban"` and no `planka_url`
   - `/api/kanban/boards` returns the imported boards

Useful variants:

```bash
./cutover.sh --apply --no-start          # import + switch only
./cutover.sh --apply --skip-backup       # not recommended
./cutover.sh --apply --replace           # target DB already has cards
./cutover.sh --apply --db /path/board.sqlite3 --attachments-dir /path/attachments
```

If the target DB already contains cards, the importer refuses unless
`--replace` is passed. A backup is written before that check, so the previous
database is always recoverable.

**HUMAN:** do not continue to deletion until you have completed step 3.

---

## 3. Verify the native board

1. Open `<public_url>/kanban` (default `http://localhost:8787/kanban`).
2. **HUMAN:** check:
   - every expected board appears,
   - columns are in workflow order (Backlog, To-Do, Queue, Planning, Need Action,
     Doing, Done), and any imported Auditing/Flagged lists were retired into
     Need Action,
   - labels/session ids/comments/checklists survived,
   - at least one image attachment opens inline and one non-image downloads,
   - a card can be created, edited, moved, and commented on.
3. Check logs:

```bash
journalctl --user -u belphegor.service -n 100 --no-pager
curl -sf http://127.0.0.1:8787/health
curl -sf http://127.0.0.1:8787/api/status | python3 -m json.tool
```

4. Old links to `/board` and `/board/...` now `302` redirect to `/kanban`.
   **HUMAN:** update bookmarks if desired.

If anything is wrong, stop and use the rollback section below.

---

## 4. Delete the old Planka stack (destructive)

Only after step 3 passes. This removes the containers and Docker volumes that
hold the old Postgres data and attachments.

```bash
./cutover.sh --cleanup-only --delete-volumes --yes
```

The script removes containers named `planka` and `planka-postgres`, then any
Docker volume matching `planka` (`planka_*`, `*_planka_*`). It refuses
`--delete-volumes` (and `--cleanup-only`) without `--yes`. If you prefer a
single command, `./cutover.sh --apply --yes --delete-volumes` also deletes the
stack after a successful cutover, but re-running the full cutover requires
`--replace` once the SQLite board contains cards.

Manual equivalent if you prefer to inspect each item:

```bash
docker ps -a --format '{{.Names}}\t{{.Image}}' | grep -i planka
docker rm -f planka planka-postgres
docker volume ls
docker volume rm <each planka volume>
```

**HUMAN:** confirm the backup directory from step 2 is intact and offline/archived
before deleting volumes. Docker volume deletion is irreversible.

---

## 5. Legacy config and secret cleanup (HUMAN)

The new code ignores these, but they may remain in old files:

- `~/.config/belphegor/planka.env` (generated by the old stack)
- `~/.config/kb-agent/planka.env`
- `[secrets] planka_db_password`, `planka_secret_key`, `planka_api_key`,
  `planka_bot_api_key`, `planka_admin_password`
- `[board] planka_*` keys in a hand-edited config

They are backed up by `cutover.sh`. After verifying the import and keeping the
backup, remove them yourself:

```bash
# review first; secrets are not printed
grep -n 'planka_' ~/.config/belphegor/config.toml
$EDITOR ~/.config/belphegor/config.toml
rm -f ~/.config/belphegor/planka.env ~/.config/kb-agent/planka.env
```

`PLANKA_*` secret settings remain declared in the schema only so old configs
migrate them into `[secrets]` instead of leaking them into plaintext `[extra]`.
Nothing reads them at runtime.

---

## Rollback

Stop the new service and restore the backup:

```bash
systemctl --user stop belphegor.service
restore_dir=~/.local/share/belphegor/backups/planka-removal-<timestamp>

# config (contains the old board_provider and Planka keys)
cp -p "$restore_dir/config.toml" ~/.config/belphegor/config.toml

# SQLite/attachments only matter if the service had started writing
# cp -p "$restore_dir/board.sqlite3" ~/.local/share/belphegor/board/board.sqlite3
# tar -C ~/.local/share/belphegor/board -xzf "$restore_dir/attachments.tar.gz"

# the old code/proxy is required for /board; check out the previous release
# (or reverse-apply the patch) before starting the old service
```

Postgres data can be restored from `planka-postgres.sql` (or the untouched
Docker volumes if you have not run step 4). Restore the old service only from a
checkout that still contains `planka_stack.py` and the Planka proxy.

---

## What changed in this release

- `builtin` is the default board provider; `planka` is a deprecated alias to it
  for one release (logged warning).
- `belphegor/main.py` no longer starts/provisions Planka and no longer requires
  Docker for the board. Docker is still required for containerized Claude runs.
- `belphegor/web/server.py` no longer proxies `/board`; it redirects to
  `/kanban`. `/api/status` exposes `board_url` only.
- `config.py` / UI settings no longer derive or display `PLANKA_URL`.
- New settings: `[paths] board_db`, `[paths] board_attachments`,
  `[board] default_board_name`.
- `WEBHOOK_SECRET` is labeled **Signing Secret** because it still signs
  report/approval links.
- `install.sh` calls `config_bootstrap.py init`; migration scripts preflight it
  and no longer rewrite `planka.env`.
- Deleted: `providers/planka.py`, `planka_stack.py`, `planka/`, and the
  Planka-only tests.
