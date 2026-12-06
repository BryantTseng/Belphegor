#!/usr/bin/env bash
# Guarded Planka -> built-in SQLite board cutover.
#
# Safe default: print the plan and run the importer's READ-ONLY dry-run.
# Nothing is stopped, written, imported or deleted without --apply.
#
#   ./cutover.sh                         # preview + importer dry-run
#   ./cutover.sh --apply                 # backup, stop, import, switch, start
#   ./cutover.sh --apply --yes --delete-volumes
#                                        # apply, then delete Planka containers/volumes
#   ./cutover.sh --cleanup-only --delete-volumes --yes
#                                        # only delete the old Planka stack
#
# The importer reads credentials from config.toml but connects directly to
# Planka (default http://127.0.0.1:3000) instead of the old /board proxy, so it
# also works after the new server stops proxying /board. Secrets are never
# printed; they are passed to the importer through its environment.
#
# Human-only steps (backup restore rehearsal, reviewing the new board, removing
# legacy PLANKA_* secrets) are documented in README-cutover.md.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
# The script may live beside the patch instead of inside the checkout; when
# invoked from a Belphegor repo root, use that checkout.
if [ ! -f "$SRC_DIR/scripts/import_planka.py" ] && [ -f "$PWD/scripts/import_planka.py" ]; then
  SRC_DIR="$PWD"
fi
STAMP="$(date +%Y%m%d-%H%M%S)"
CONFIG_PATH="${HOME}/.config/belphegor/config.toml"
SERVICE="belphegor.service"
PLANKA_URL_OVERRIDE=""
DB_PATH=""
ATTACHMENTS_DIR=""
BACKUP_ROOT="${HOME}/.local/share/belphegor/backups"
BACKUP_DIR="${BACKUP_ROOT}/planka-removal-${STAMP}"

APPLY=0
YES=0
DELETE_VOLUMES=0
CLEANUP_ONLY=0
REPLACE=0
SKIP_BACKUP=0
NO_START=0

usage() {
  cat <<'EOF'
Usage: ./cutover.sh [options]

Options:
  --apply             perform backup + import + config switch + service restart
  --yes               confirm destructive Docker container/volume deletion
  --delete-volumes    remove Planka containers and volumes (requires --yes)
  --cleanup-only      only run --delete-volumes/--yes, then exit
  --replace           replace non-empty rows in the target database
  --planka-url URL    direct Planka URL (default http://127.0.0.1:3000)
  --db PATH           target SQLite database (default from config / state root)
  --attachments-dir P target attachment directory (default database sibling)
  --config PATH       config.toml to read and update
  --backup-dir PATH   backup destination (default ~/.local/share/belphegor/backups/planka-removal-<stamp>)
  --skip-backup       do not create the backup directory (not recommended)
  --no-start          do not restart belphegor.service after switching
  -h, --help          show this help

Without --apply this script only previews and runs `import_planka.py --dry-run`.
Nothing is stopped or written. Docker deletion additionally requires --yes.
EOF
}

say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
do_cmd() {
  if [ "$APPLY" = 1 ]; then
    "$@"
  else
    say "[preview] $*"
  fi
}

delete_planka_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    warn "docker not found; remove the old Planka containers/volumes manually"
    return 0
  fi
  docker rm -f planka planka-postgres || warn "containers were already absent or could not be removed"
  mapfile -t volumes < <(docker volume ls -q 2>/dev/null | grep -E '(^|_)planka(_|$)' || true)
  if [ "${#volumes[@]}" -gt 0 ]; then
    docker volume rm "${volumes[@]}" || warn "some Planka volumes could not be removed (still in use?)"
  else
    say "No Planka-named Docker volumes found."
  fi
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --yes) YES=1 ;;
    --delete-volumes) DELETE_VOLUMES=1 ;;
    --cleanup-only) CLEANUP_ONLY=1 ;;
    --replace) REPLACE=1 ;;
    --no-start) NO_START=1 ;;
    --skip-backup) SKIP_BACKUP=1 ;;
    --planka-url) shift; [ "$#" -gt 0 ] || die "--planka-url needs a value"; PLANKA_URL_OVERRIDE="$1" ;;
    --db) shift; [ "$#" -gt 0 ] || die "--db needs a value"; DB_PATH="$1" ;;
    --attachments-dir) shift; [ "$#" -gt 0 ] || die "--attachments-dir needs a value"; ATTACHMENTS_DIR="$1" ;;
    --config) shift; [ "$#" -gt 0 ] || die "--config needs a value"; CONFIG_PATH="$1" ;;
    --backup-dir) shift; [ "$#" -gt 0 ] || die "--backup-dir needs a value"; BACKUP_DIR="$1"; BACKUP_ROOT="$(dirname "$BACKUP_DIR")" ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
  shift
done

# Cleanup-only never needs config, credentials, or the importer.
if [ "$CLEANUP_ONLY" = 1 ]; then
  [ "$DELETE_VOLUMES" = 1 ] || die "--cleanup-only requires --delete-volumes"
  [ "$YES" = 1 ] || die "--delete-volumes is destructive and requires --yes"
  say "Deleting Planka containers and Docker volumes (cleanup-only)"
  delete_planka_docker
  exit 0
fi

command -v python3 >/dev/null 2>&1 || die "python3 not found"
[ -f "$SRC_DIR/scripts/import_planka.py" ] || die "missing $SRC_DIR/scripts/import_planka.py; run from the Belphegor repo root"
[ -f "$CONFIG_PATH" ] || die "missing $CONFIG_PATH; run install.sh first"

# --- Resolve target paths and credentials from config without printing them.
IFS="|" read -r CFG_BOARD_DB CFG_ATTACHMENTS CFG_STATE_ROOT CFG_PLANKA_API_KEY CFG_PLANKA_BOT_KEY < <(
  python3 - "$SRC_DIR" "$CONFIG_PATH" <<'PY'
import os
import sys

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402

path = sys.argv[2]
env = config.load_config_env(env=os.environ, path=path)
state = env.get("BELPHEGOR_STATE_ROOT", "~/.local/share/belphegor")
db = env.get("BELPHEGOR_BOARD_DB") or os.path.join(state, "board", "board.sqlite3")
att = env.get("BELPHEGOR_BOARD_ATTACHMENTS") or os.path.join(os.path.dirname(db), "attachments")
print("|".join((
    db,
    att,
    state,
    env.get("PLANKA_API_KEY", ""),
    env.get("PLANKA_BOT_API_KEY", ""),
)))
PY
)

DB_PATH="${DB_PATH:-$CFG_BOARD_DB}"
ATTACHMENTS_DIR="${ATTACHMENTS_DIR:-$CFG_ATTACHMENTS}"
PLANKA_URL="${PLANKA_URL_OVERRIDE:-http://127.0.0.1:3000}"
DB_PATH="${DB_PATH/#\~/$HOME}"
ATTACHMENTS_DIR="${ATTACHMENTS_DIR/#\~/$HOME}"
BACKUP_DIR="${BACKUP_DIR/#\~/$HOME}"

[ -n "$CFG_PLANKA_API_KEY" ] || die "PLANKA_API_KEY is not set in $CONFIG_PATH; the importer needs the old admin key"
command -v curl >/dev/null 2>&1 || die "curl not found"

say "Planka removal cutover"
say "  repo:        $SRC_DIR"
say "  config:      $CONFIG_PATH"
say "  Planka URL:  $PLANKA_URL (direct; not the old /board proxy)"
say "  target DB:   $DB_PATH"
say "  attachments: $ATTACHMENTS_DIR"
say "  backup:      ${BACKUP_DIR}${SKIP_BACKUP:+ (skipped)}"
say "  mode:        $([ "$APPLY" = 1 ] && echo APPLY || echo PREVIEW)"
say ""

# --- Optional destructive Docker cleanup flag guard.
if [ "$DELETE_VOLUMES" = 1 ] && [ "$YES" != 1 ]; then
  die "--delete-volumes is destructive and requires --yes (containers 'planka'/'planka-postgres' and their volumes are removed)"
fi

# --- Backup (config, SQLite DB, attachments, legacy planka.env, Docker metadata).
backup() {
  if [ "$SKIP_BACKUP" = 1 ]; then
    warn "skipping backup (--skip-backup)"
    return 0
  fi
  say "Creating backup: $BACKUP_DIR"
  do_cmd mkdir -p "$BACKUP_DIR"
  do_cmd chmod 700 "$BACKUP_ROOT" "$BACKUP_DIR"

  if [ -f "$CONFIG_PATH" ]; then
    do_cmd cp -p "$CONFIG_PATH" "$BACKUP_DIR/config.toml"
  fi
  for legacy in "${HOME}/.config/belphegor/planka.env" "${HOME}/.config/kb-agent/planka.env"; do
    if [ -f "$legacy" ]; then
      do_cmd cp -p "$legacy" "$BACKUP_DIR/$(basename "$(dirname "$legacy")")-planka.env"
    fi
  done
  if [ -f "$DB_PATH" ]; then
    do_cmd cp -p "$DB_PATH" "$BACKUP_DIR/board.sqlite3"
    for suffix in -wal -shm; do
      [ -f "${DB_PATH}${suffix}" ] && do_cmd cp -p "${DB_PATH}${suffix}" "$BACKUP_DIR/board.sqlite3${suffix}"
    done
  fi
  if [ -d "$ATTACHMENTS_DIR" ]; then
    do_cmd tar -C "$(dirname "$ATTACHMENTS_DIR")" -czf "$BACKUP_DIR/attachments.tar.gz" "$(basename "$ATTACHMENTS_DIR")"
  fi
  if command -v docker >/dev/null 2>&1; then
    do_cmd sh -c "docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}' > '$BACKUP_DIR/docker-containers.txt' 2>/dev/null || true"
    do_cmd sh -c "docker volume ls --format '{{.Name}}' > '$BACKUP_DIR/docker-volumes.txt' 2>/dev/null || true"
    if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx 'planka-postgres'; then
      say "Dumping Planka Postgres (best effort)"
      do_cmd sh -c "docker exec planka-postgres pg_dump -U postgres planka > '$BACKUP_DIR/planka-postgres.sql' 2>/dev/null || rm -f '$BACKUP_DIR/planka-postgres.sql'"
    fi
  fi
  do_cmd sh -c "printf 'created=%s\nconfig=%s\ndb=%s\nattachments=%s\n' '$STAMP' '$CONFIG_PATH' '$DB_PATH' '$ATTACHMENTS_DIR' > '$BACKUP_DIR/MANIFEST.txt'"
  say "Backup written to $BACKUP_DIR"
}

# --- Refuse a destructive import into a DB that already has cards.
db_has_cards() {
  python3 - "$DB_PATH" <<'PY'
import sqlite3
import sys
from pathlib import Path

path = Path(sys.argv[1]).expanduser()
if not path.is_file():
    raise SystemExit(1)
try:
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='cards'"
        ).fetchone()
        if row is None:
            raise SystemExit(1)
        count = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if count else 1)
PY
}

run_import() {
  local mode="$1"
  local tmpcfg
  tmpcfg="$(mktemp "${TMPDIR:-/tmp}/belphegor-planka-import.XXXXXX.toml")"
  chmod 600 "$tmpcfg"
  # An empty TOML file lets PLANKA_* environment values fill in, while the
  # user's real config (which may still hold the old /board proxy URL) does not
  # override the direct URL. Secrets are exported only to this child process.
  local args=(--config "$tmpcfg" --db "$DB_PATH" --attachments-dir "$ATTACHMENTS_DIR")
  [ "$mode" = "dry-run" ] && args+=(--dry-run)
  [ "$REPLACE" = 1 ] && args+=(--replace)
  env \
    PLANKA_URL="$PLANKA_URL" \
    PLANKA_API_KEY="$CFG_PLANKA_API_KEY" \
    PLANKA_BOT_API_KEY="$CFG_PLANKA_BOT_KEY" \
    python3 "$SRC_DIR/scripts/import_planka.py" "${args[@]}"
  rm -f "$tmpcfg"
}

# --- 1. Backup first when applying (before the read-only dry-run).
if [ "$APPLY" = 1 ]; then
  say "== 1. Backup =="
  backup
fi

# --- 2. Dry-run import (read-only; always executed, even in preview).
say ""
say "== 2. Dry-run import =="
run_import dry-run

if [ "$APPLY" != 1 ]; then
  say ""
  say "Preview complete. No files, services, containers or volumes were changed."
  say "Re-run with --apply to back up, stop Belphegor, import, switch to builtin, and restart."
  exit 0
fi

if db_has_cards && [ "$REPLACE" != 1 ]; then
  die "$DB_PATH already contains cards; re-run with --replace (a backup was written to $BACKUP_DIR)"
fi

# --- 3. Stop the old service so it cannot write while we import/switch.
say ""
say "== 3. Stop Belphegor =="
if command -v systemctl >/dev/null 2>&1; then
  do_cmd systemctl --user stop "$SERVICE" || warn "could not stop $SERVICE; stop it manually and re-run"
else
  warn "systemctl not found; stop Belphegor manually before continuing"
fi

# --- 4. Real import.
say ""
say "== 4. Import Planka into SQLite =="
do_cmd mkdir -p "$(dirname "$DB_PATH")" "$ATTACHMENTS_DIR"
run_import import

# --- 5. Switch board_provider to builtin.
say ""
say "== 5. Switch config to the built-in board =="
do_cmd python3 - "$SRC_DIR" "$CONFIG_PATH" <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402

updated = config.update_config(
    __import__("pathlib").Path(sys.argv[2]).expanduser(),
    {"BELPHEGOR_BOARD_PROVIDER": "builtin"},
)
print(f"board_provider={updated['BELPHEGOR_BOARD_PROVIDER']}")
PY

# --- 6. Start + verify.
say ""
say "== 6. Start and verify =="
if [ "$NO_START" = 1 ]; then
  say "Skipping start (--no-start). Start later with: systemctl --user start $SERVICE"
else
  if command -v systemctl >/dev/null 2>&1; then
    do_cmd systemctl --user start "$SERVICE"
  fi
  do_cmd env BELPHEGOR_CONFIG_FILE="$CONFIG_PATH" python3 - "$SRC_DIR" <<'PY'
import json
import sys
import time
import urllib.request

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402

env = config.load_config_env()
bind = env.get("BELPHEGOR_BIND", "127.0.0.1")
port = env.get("BELPHEGOR_PORT", "8787")
if bind in ("0.0.0.0", "*", ""):
    bind = "127.0.0.1"
base = f"http://{bind}:{port}"
health = None
for _ in range(60):
    try:
        with urllib.request.urlopen(base + "/health", timeout=2) as response:
            health = json.loads(response.read().decode("utf-8"))
        break
    except Exception:
        time.sleep(1)
if health is None:
    raise SystemExit("health check did not pass within 60s; check journalctl --user -u belphegor.service")
if health.get("board") != "builtin":
    raise SystemExit(f"unexpected board provider after switch: {health.get('board')!r}")
with urllib.request.urlopen(base + "/api/status", timeout=5) as response:
    status = json.loads(response.read().decode("utf-8"))
if "planka_url" in status:
    raise SystemExit("/api/status still exposes planka_url")
if status.get("board_url") != "/kanban":
    raise SystemExit(f"unexpected board_url: {status.get('board_url')!r}")
boards = json.loads(urllib.request.urlopen(base + "/api/kanban/boards", timeout=10).read().decode("utf-8"))
print(f"health OK: board={health['board']} version={health.get('version')}")
print(f"native boards: {len(boards.get('boards', []))}")
PY
fi

# --- 7. Optional destructive Docker cleanup (explicit --yes required).
if [ "$DELETE_VOLUMES" = 1 ]; then
  say ""
  say "== 7. Delete Planka containers and Docker volumes =="
  if [ "$YES" != 1 ]; then
    die "--delete-volumes requires --yes"
  fi
  if [ "$APPLY" = 1 ]; then
    delete_planka_docker
  else
    say "[preview] delete containers planka, planka-postgres and their volumes"
  fi
else
  say ""
  say "Planka containers/volumes were left running. After verifying the new board:"
  say "  ./cutover.sh --apply --yes --delete-volumes"
fi

say ""
say "Cutover complete. Verify the native board at <public_url>/kanban."
say "Backup: $BACKUP_DIR"
say "Human follow-ups: README-cutover.md (review import, remove legacy PLANKA_* secrets, delete old volumes)."
