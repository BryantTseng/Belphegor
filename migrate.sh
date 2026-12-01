#!/usr/bin/env bash
# One-shot, user-run migration from the legacy kanban-bridge install to kb-agent.
#
# This script is intentionally NOT executed by the packaging step. It preserves
# secrets/state, installs the new service, and keeps compatibility symlinks so
# old paths keep working. It never prints env values and never touches Planka.
#
# Usage:
#   ./migrate.sh [--dry-run] [--no-start] [--build-image]
#
# Flags:
#   --dry-run       print what would happen, change nothing
#   --no-start      install and enable the service but do not start it
#   --build-image   build the kb-agent:latest Docker image after installing
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
CFG_OLD="${HOME}/.config/kanban-bridge"
CFG_NEW="${HOME}/.config/kb-agent"
STATE_OLD="${HOME}/.local/share/kanban-bridge"
STATE_NEW="${HOME}/.local/share/kb-agent"
WS_OLD="${HOME}/workspace/kanban-bridge"
WS_NEW="${HOME}/workspace/kb-agent"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
UNIT_OLD="kanban-bridge.service"
UNIT_NEW="kb-agent.service"
HEALTH_URL="http://127.0.0.1:8787/health"

DRY_RUN=0
NO_START=0
BUILD_IMAGE=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --no-start) NO_START=1 ;;
    --build-image) BUILD_IMAGE=1 ;;
    -h|--help)
      sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unknown flag: $arg (try --help)" >&2
      exit 2
      ;;
  esac
done

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
do_cmd() {
  if [ "$DRY_RUN" = 1 ]; then
    say "[dry-run] $*"
  else
    "$@"
  fi
}

port_in_use() {
  local p="$1"
  if command -v lsof >/dev/null 2>&1; then
    lsof -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1
  elif command -v ss >/dev/null 2>&1; then
    ss -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "[:.]$p$"
  else
    (exec 3<>"/dev/tcp/127.0.0.1/$p") >/dev/null 2>&1
  fi
}

# --- Preflight ---------------------------------------------------------------
[ "$(uname -s)" = "Linux" ] || die "kb-agent migration supports Linux/systemd only (found $(uname -s))."
command -v systemctl >/dev/null 2>&1 || die "systemctl not found; a systemd user session is required."
for f in install.sh planka_stack.py migrate_env.py env.example; do
  [ -f "$SRC_DIR/$f" ] || die "missing $SRC_DIR/$f; run this script from the kb-agent repo root."
done

if systemctl --user is-active --quiet "$UNIT_NEW"; then
  die "$UNIT_NEW is already active; stop it before migrating (systemctl --user stop $UNIT_NEW)."
fi

if port_in_use 8787; then
  if systemctl --user is-active --quiet "$UNIT_OLD"; then
    say "Port 8787 is held by the old $UNIT_OLD; it will be stopped during migration."
  else
    die "port 8787 is already in use by another process; stop it and re-run."
  fi
fi

say "kb-agent migration (dry-run=$DRY_RUN, no-start=$NO_START)"
say "repo: $SRC_DIR"

# --- 1. Config: move/back up and rewrite ------------------------------------
STAMP="$(date +%Y%m%d-%H%M%S)"

if [ -d "$CFG_NEW" ] && [ -d "$CFG_OLD" ]; then
  say "Both config dirs exist; backing up the legacy one to $CFG_OLD.bak.$STAMP"
  do_cmd mv "$CFG_OLD" "$CFG_OLD.bak.$STAMP"
elif [ -d "$CFG_OLD" ] && [ ! -e "$CFG_NEW" ]; then
  say "Moving legacy config $CFG_OLD -> $CFG_NEW"
  do_cmd mv "$CFG_OLD" "$CFG_NEW"
fi

if [ ! -e "$CFG_NEW" ] && [ "$DRY_RUN" = 0 ]; then
  mkdir -p "$CFG_NEW"
  chmod 700 "$CFG_NEW"
fi

# Compat: old config path keeps working for older scripts.
if [ ! -e "$CFG_OLD" ] && [ ! -L "$CFG_OLD" ]; then
  say "Linking compat $CFG_OLD -> $CFG_NEW"
  do_cmd ln -s "$CFG_NEW" "$CFG_OLD"
elif [ -L "$CFG_OLD" ]; then
  say "Note: $CFG_OLD is already a symlink ($(readlink "$CFG_OLD"))."
fi

say "Rewriting env keys/paths in $CFG_NEW/env (values are never printed)"
if [ "$DRY_RUN" = 1 ]; then
  python3 "$SRC_DIR/migrate_env.py" --path "$CFG_NEW/env" --dry-run
else
  python3 "$SRC_DIR/migrate_env.py" --path "$CFG_NEW/env"
fi

# --- 2. Stop/disable/remove the legacy service ------------------------------
if [ -f "$SYSTEMD_USER_DIR/$UNIT_OLD" ] || systemctl --user is-active --quiet "$UNIT_OLD"; then
  say "Stopping and removing $UNIT_OLD"
  do_cmd systemctl --user stop "$UNIT_OLD" || true
  do_cmd systemctl --user disable "$UNIT_OLD" || true
  do_cmd rm -f "$SYSTEMD_USER_DIR/$UNIT_OLD"
  do_cmd systemctl --user daemon-reload
else
  say "No legacy $UNIT_OLD found; skipping service removal."
fi

# --- 3. Move legacy state ---------------------------------------------------
if [ -d "$STATE_OLD" ] && [ ! -e "$STATE_NEW" ]; then
  say "Moving state $STATE_OLD -> $STATE_NEW"
  do_cmd mv "$STATE_OLD" "$STATE_NEW"
elif [ -d "$STATE_OLD" ] && [ -e "$STATE_NEW" ]; then
  say "Note: both state dirs exist; leaving $STATE_OLD in place."
fi

# --- 4. Workspace symlinks + repos -----------------------------------------
OLD_TARGET=""
if [ -e "$WS_OLD" ] || [ -L "$WS_OLD" ]; then
  OLD_TARGET="$(readlink -f "$WS_OLD" 2>/dev/null || true)"
fi

if [ -L "$WS_NEW" ]; then
  do_cmd ln -sfn "$SRC_DIR" "$WS_NEW"
  say "Repointed $WS_NEW -> $SRC_DIR"
elif [ ! -e "$WS_NEW" ]; then
  do_cmd ln -s "$SRC_DIR" "$WS_NEW"
  say "Linked $WS_NEW -> $SRC_DIR"
else
  say "Note: $WS_NEW exists and is not a symlink; leaving it as-is."
fi

if [ "$DRY_RUN" = 0 ]; then
  mkdir -p "$WS_NEW/repos"
else
  say "[dry-run] mkdir -p $WS_NEW/repos"
fi

if [ -n "$OLD_TARGET" ] && [ -d "$OLD_TARGET/repos" ]; then
  OLD_REPOS="$OLD_TARGET/repos"
  NEW_REPOS_REAL="$(readlink -f "$WS_NEW/repos" 2>/dev/null || true)"
  OLD_REPOS_REAL="$(readlink -f "$OLD_REPOS" 2>/dev/null || true)"
  if [ -n "$OLD_REPOS_REAL" ] && [ "$OLD_REPOS_REAL" = "$NEW_REPOS_REAL" ]; then
    say "Repo dir is already $WS_NEW/repos; nothing to move."
  elif [ -z "$(find "$WS_NEW/repos" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null || true)" ]; then
    say "Moving cloned repos $OLD_REPOS -> $WS_NEW/repos"
    do_cmd mv "$OLD_REPOS/." "$WS_NEW/repos/"
  else
    say "Note: $WS_NEW/repos is not empty; leaving $OLD_REPOS in place."
  fi
fi

# Compat: older docs/scripts still cd into ~/workspace/kanban-bridge.
if [ -L "$WS_OLD" ]; then
  do_cmd ln -sfn "$WS_NEW" "$WS_OLD"
  say "Repointed compat $WS_OLD -> $WS_NEW"
elif [ ! -e "$WS_OLD" ]; then
  do_cmd ln -s "$WS_NEW" "$WS_OLD"
  say "Linked compat $WS_OLD -> $WS_NEW"
else
  say "Note: $WS_OLD is a real directory; leaving it as-is."
fi

# --- 5. Install the new service --------------------------------------------
say "Running $SRC_DIR/install.sh"
if [ "$DRY_RUN" = 1 ]; then
  say "[dry-run] $SRC_DIR/install.sh"
else
  "$SRC_DIR/install.sh"
fi

# --- 6. Start + health check ------------------------------------------------
if [ "$NO_START" = 1 ]; then
  say "Skipping start (--no-start). Start later with: systemctl --user start $UNIT_NEW"
elif [ "$DRY_RUN" = 1 ]; then
  say "[dry-run] systemctl --user start $UNIT_NEW"
  say "[dry-run] poll $HEALTH_URL for up to 60s"
else
  systemctl --user start "$UNIT_NEW"
  say "Waiting for $HEALTH_URL ..."
  healthy=0
  for _ in $(seq 1 60); do
    if curl -sf "$HEALTH_URL" >/dev/null 2>&1; then
      healthy=1
      break
    fi
    sleep 1
  done
  if [ "$healthy" = 1 ]; then
    say "kb-agent is healthy at http://127.0.0.1:8787"
  else
    say "warning: health check did not pass within 60s; check: journalctl --user -u $UNIT_NEW -f"
  fi
fi

# --- 7. Optional image build ------------------------------------------------
if [ "$BUILD_IMAGE" = 1 ]; then
  say "Building kb-agent:latest"
  do_cmd docker build -t kb-agent:latest "$SRC_DIR/agent/"
else
  say "Optional: build the Claude container image with: docker build -t kb-agent:latest $SRC_DIR/agent/"
fi

say ""
say "Migration complete."
say "  Config:  $CFG_NEW (legacy compat: $CFG_OLD)"
say "  Service: systemctl --user status $UNIT_NEW"
say "  Health:  curl -sf $HEALTH_URL"
say "  Console: http://localhost:8787"
say "Rollback: restore the timestamped config backup ($CFG_OLD.bak.*) and the"
say "          legacy service from your old dotfiles checkout if needed."
