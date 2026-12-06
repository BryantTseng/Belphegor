#!/usr/bin/env bash
# One-shot, user-run migration from the legacy kanban-bridge install to Belphegor.
#
# This script is intentionally NOT executed by the packaging step. It first lands
# on the intermediate kb-agent paths, installs the current belphegor.service, and
# then hands off to migrate_to_belphegor.sh to finish the rename. It preserves
# secrets/state and keeps compatibility symlinks so old paths keep working. It
# never prints env values and never touches the board database.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_REAL="$(cd "$SRC_DIR" && pwd -P)"
CFG_OLD="${HOME}/.config/kanban-bridge"
CFG_NEW="${HOME}/.config/kb-agent"
STATE_OLD="${HOME}/.local/share/kanban-bridge"
STATE_NEW="${HOME}/.local/share/kb-agent"
WS_OLD="${HOME}/workspace/kanban-bridge"
WS_NEW="${HOME}/workspace/kb-agent"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
UNIT_OLD="kanban-bridge.service"
# The repo now ships belphegor.service, so that is what install.sh installs here.
# The intermediate step still keeps config/state under the kb-agent names until
# migrate_to_belphegor.sh moves them.
UNIT_NEW="belphegor.service"
PREFLIGHT_PORT=8787
ENV_FILE=""

DRY_RUN=0
NO_START=0
BUILD_IMAGE=0

usage() {
  cat <<'EOF'
Usage: ./migrate.sh [--dry-run] [--no-start] [--build-image]

Upgrade an existing kanban-bridge install to Belphegor and start the new unit.

Options:
  --dry-run       print what would happen, change nothing
  --no-start      install and enable belphegor.service but do not start it
  --build-image   build the kb-agent:latest Docker image after installing
  -h, --help      show this help

The script never prints env values and never touches the board database.
EOF
}

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --no-start) NO_START=1 ;;
    --build-image) BUILD_IMAGE=1 ;;
    -h|--help) usage; exit 0 ;;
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

# Read a single config.toml value (flat view) without printing secrets.
# Falls back to the legacy env file and then to the provided default.
config_get() {
  local key="$1" default="${2:-}"
  if [ ! -f "$CFG_NEW/config.toml" ]; then
    env_get "$key" "$ENV_FILE" "$default"
    return
  fi
  python3 - "$SRC_DIR" "$CFG_NEW/config.toml" "$key" "$default" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
try:
    from config import load_config_env
except Exception:
    print(sys.argv[4])
    raise SystemExit(0)
env = load_config_env(path=sys.argv[2])
print(env.get(sys.argv[3]) or sys.argv[4])
PY
}
env_get() {
  local key="$1" file="$2" default="${3:-}" line val legacy
  [ -f "$file" ] || { printf '%s' "$default"; return 0; }
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=" "$file" | tail -n 1 || true)"
  if [ -z "$line" ] && [ "${key#BELPHEGOR_}" != "$key" ]; then
    local suffix="${key#BELPHEGOR_}"
    for legacy in "KB_${suffix}" "BRIDGE_${suffix}"; do
      line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${legacy}[[:space:]]*=" "$file" | tail -n 1 || true)"
      [ -n "$line" ] && break
    done
  fi
  [ -n "$line" ] || { printf '%s' "$default"; return 0; }
  val="${line#*=}"
  val="${val%%#*}"
  val="${val#"${val%%[![:space:]]*}"}"
  val="${val%"${val##*[![:space:]]}"}"
  val="${val%\"}"; val="${val#\"}"
  val="${val%\'}"; val="${val#\'}"
  if [ -n "$val" ]; then printf '%s' "$val"; else printf '%s' "$default"; fi
}

# --- Preflight ---------------------------------------------------------------
[ "$(uname -s)" = "Linux" ] || die "Belphegor migration supports Linux/systemd only (found $(uname -s))."
command -v systemctl >/dev/null 2>&1 || die "systemctl not found; a systemd user session is required."
command -v python3 >/dev/null 2>&1 || die "python3 not found; install Python 3.11+ and re-run."
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
  || die "Python 3.11+ is required (TOML config uses stdlib tomllib); found $(python3 -V 2>&1)."
command -v curl >/dev/null 2>&1 || die "curl not found; install it and re-run."
# N8b: resolve the container CLI now (BELPHEGOR_CONTAINER_CLI, else legacy
# KB_CONTAINER_CLI/BRIDGE_CONTAINER_CLI, else docker) and check the binary requested.
PREFLIGHT_ENV="$CFG_NEW/env"
if [ ! -f "$PREFLIGHT_ENV" ] && [ -f "$CFG_OLD/env" ]; then
  PREFLIGHT_ENV="$CFG_OLD/env"
fi
CONTAINER_CLI="$(env_get BELPHEGOR_CONTAINER_CLI "$PREFLIGHT_ENV" docker)"
if [ "$BUILD_IMAGE" = 1 ]; then
  command -v "$CONTAINER_CLI" >/dev/null 2>&1 || die "$CONTAINER_CLI not found but --build-image was requested (set BELPHEGOR_CONTAINER_CLI)."
fi
for f in install.sh config_bootstrap.py migrate_env.py migrate_env_prefix.py migrate_to_toml.py config.example.toml; do
  [ -f "$SRC_DIR/$f" ] || die "missing $SRC_DIR/$f; run this script from the Belphegor repo root."
done

if systemctl --user is-active --quiet "$UNIT_NEW"; then
  die "$UNIT_NEW is already active; stop it before migrating (systemctl --user stop $UNIT_NEW)."
fi

if port_in_use "$PREFLIGHT_PORT"; then
  if systemctl --user is-active --quiet "$UNIT_OLD"; then
    say "Port $PREFLIGHT_PORT is held by the old $UNIT_OLD; it will be stopped during migration."
  else
    die "port $PREFLIGHT_PORT is already in use by another process; stop it and re-run."
  fi
fi

say "Belphegor migration (dry-run=$DRY_RUN, no-start=$NO_START)"
say "repo: $SRC_REAL"

# --- 1. Stop the old service before touching config -------------------------
# N7: do this after preflight but before moving/rewriting the env file so no
# running bridge can write to it mid-migration. Disabling/deleting the unit is
# deferred until the repos move succeeds (B2 recovery safety).
OLD_UNIT_PRESENT=0
if [ -f "$SYSTEMD_USER_DIR/$UNIT_OLD" ] || systemctl --user is-active --quiet "$UNIT_OLD"; then
  OLD_UNIT_PRESENT=1
  say "Stopping $UNIT_OLD (unit removed after the repos move succeeds)"
  do_cmd systemctl --user stop "$UNIT_OLD" || true
else
  say "No legacy $UNIT_OLD found; skipping service stop."
fi

# --- 2. Config: move/back up and rewrite ------------------------------------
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

# S9: in dry-run the config dir was not actually moved, so preview the real
# legacy env file instead of reporting "not found".
if [ -f "$CFG_NEW/env" ]; then
  ENV_FILE="$CFG_NEW/env"
elif [ "$DRY_RUN" = 1 ] && [ -f "$CFG_OLD/env" ]; then
  ENV_FILE="$CFG_OLD/env"
else
  ENV_FILE="$CFG_NEW/env"
fi
say "Rewriting env keys/paths in $ENV_FILE (values are never printed)"
if [ "$DRY_RUN" = 1 ]; then
  python3 "$SRC_DIR/migrate_env.py" --path "$ENV_FILE" --dry-run
  python3 "$SRC_DIR/migrate_env_prefix.py" --path "$ENV_FILE" --dry-run
else
  python3 "$SRC_DIR/migrate_env.py" --path "$ENV_FILE"
  # Canonicalize KB_* keys to BELPHEGOR_* in the retained fallback env file.
  python3 "$SRC_DIR/migrate_env_prefix.py" --path "$ENV_FILE"
fi

# Convert the rewritten legacy env file into the new sectioned TOML config.
CONFIG_FILE="$CFG_NEW/config.toml"
say "Migrating $ENV_FILE -> $CONFIG_FILE (values are never printed)"
if [ "$DRY_RUN" = 1 ]; then
  python3 "$SRC_DIR/migrate_to_toml.py" --path "$ENV_FILE" --output "$CONFIG_FILE" --dry-run
else
  python3 "$SRC_DIR/migrate_to_toml.py" --path "$ENV_FILE" --output "$CONFIG_FILE"
fi

# --- 3. Move legacy state ---------------------------------------------------
if [ -d "$STATE_OLD" ] && [ ! -e "$STATE_NEW" ]; then
  say "Moving state $STATE_OLD -> $STATE_NEW"
  do_cmd mv "$STATE_OLD" "$STATE_NEW"
elif [ -d "$STATE_OLD" ] && [ -e "$STATE_NEW" ]; then
  say "Note: both state dirs exist; leaving $STATE_OLD in place."
fi

# --- 4. Workspace symlinks + repos -----------------------------------------
# Compute the old workspace target BEFORE repointing the compat symlink.
OLD_TARGET=""
if [ -e "$WS_OLD" ] || [ -L "$WS_OLD" ]; then
  OLD_TARGET="$(readlink -f "$WS_OLD" 2>/dev/null || true)"
fi

# B1: never create a self-referential ~/workspace/kb-agent -> kb-agent link
# when this repo is itself reached through that symlink.
if [ -L "$WS_NEW" ]; then
  CUR_TARGET="$(readlink -f "$WS_NEW" 2>/dev/null || true)"
  if [ "$CUR_TARGET" = "$SRC_REAL" ]; then
    say "Workspace link already points at the repo: $WS_NEW -> $SRC_REAL"
  else
    do_cmd ln -sfn "$SRC_REAL" "$WS_NEW"
    say "Repointed $WS_NEW -> $SRC_REAL"
  fi
elif [ ! -e "$WS_NEW" ]; then
  do_cmd ln -s "$SRC_REAL" "$WS_NEW"
  say "Linked $WS_NEW -> $SRC_REAL"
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
    if [ "$DRY_RUN" = 1 ]; then
      say "[dry-run] find $OLD_REPOS -mindepth 1 -maxdepth 1 -exec mv -t $WS_NEW/repos {} +"
    else
      # B2: GNU coreutils 9.7 rejects `mv "$OLD_REPOS/."`, so move each entry
      # (including hidden ones) instead. Check the result before removing the
      # legacy unit so a failure is visible and recoverable.
      if ! find "$OLD_REPOS" -mindepth 1 -maxdepth 1 -exec mv -t "$WS_NEW/repos" {} +; then
        die "failed to move cloned repos from $OLD_REPOS to $WS_NEW/repos. Config was migrated and state moved, but $UNIT_OLD is still installed (stopped). Recover with: find '$OLD_REPOS' -mindepth 1 -maxdepth 1 -exec mv -t '$WS_NEW/repos' {} + ; then re-run ./migrate.sh or ./install.sh."
      fi
      if [ -n "$(find "$OLD_REPOS" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null || true)" ]; then
        die "cloned repos remain in $OLD_REPOS after the move (partial failure). $UNIT_OLD is still installed (stopped). Finish moving them manually into $WS_NEW/repos, then re-run ./migrate.sh or ./install.sh."
      fi
      rmdir "$OLD_REPOS" 2>/dev/null || true
      say "Moved cloned repos to $WS_NEW/repos"
    fi
  else
    say "Note: $WS_NEW/repos is not empty; leaving $OLD_REPOS in place."
  fi
fi

# Repos move succeeded (or dry-run); now it is safe to remove the old unit.
if [ "$OLD_UNIT_PRESENT" = 1 ]; then
  say "Disabling and removing $UNIT_OLD"
  do_cmd systemctl --user disable "$UNIT_OLD" || true
  do_cmd rm -f "$SYSTEMD_USER_DIR/$UNIT_OLD"
  do_cmd systemctl --user daemon-reload
fi

# Compat: older docs/scripts still cd into ~/workspace/kanban-bridge.
if [ -L "$WS_OLD" ]; then
  CUR_COMPAT="$(readlink -f "$WS_OLD" 2>/dev/null || true)"
  NEW_COMPAT="$(readlink -f "$WS_NEW" 2>/dev/null || true)"
  [ -n "$NEW_COMPAT" ] || NEW_COMPAT="$SRC_REAL"
  if [ "$CUR_COMPAT" = "$NEW_COMPAT" ]; then
    say "Compat link already points at the new workspace: $WS_OLD -> $NEW_COMPAT"
  else
    do_cmd ln -sfn "$NEW_COMPAT" "$WS_OLD"
    say "Repointed compat $WS_OLD -> $NEW_COMPAT"
  fi
elif [ ! -e "$WS_OLD" ]; then
  NEW_COMPAT="$(readlink -f "$WS_NEW" 2>/dev/null || true)"
  [ -n "$NEW_COMPAT" ] || NEW_COMPAT="$SRC_REAL"
  do_cmd ln -s "$NEW_COMPAT" "$WS_OLD"
  say "Linked compat $WS_OLD -> $NEW_COMPAT"
else
  say "Note: $WS_OLD is a real directory; leaving it as-is."
fi

# --- 5. Install the current service -----------------------------------------
# install.sh normally refuses to run while the config still lives at the
# intermediate ~/.config/kb-agent path (it points users at
# migrate_to_belphegor.sh instead). This script already performed that config
# migration, so opt in for this one invocation only; a plain ./install.sh keeps
# the safe default refusal.
say "Running $SRC_DIR/install.sh (BELPHEGOR_ALLOW_LEGACY_CONFIG=1)"
if [ "$DRY_RUN" = 1 ]; then
  say "[dry-run] BELPHEGOR_ALLOW_LEGACY_CONFIG=1 $SRC_DIR/install.sh"
else
  BELPHEGOR_ALLOW_LEGACY_CONFIG=1 "$SRC_DIR/install.sh"
fi

# --- 6. Start + health check ------------------------------------------------
HEALTH_BIND="$(config_get BELPHEGOR_BIND 127.0.0.1)"
HEALTH_PORT="$(config_get BELPHEGOR_PORT 8787)"
if [ "$HEALTH_BIND" = "0.0.0.0" ] || [ "$HEALTH_BIND" = "*" ]; then
  HEALTH_BIND="127.0.0.1"
fi
HEALTH_URL="http://${HEALTH_BIND}:${HEALTH_PORT}/health"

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
    say "Belphegor is healthy at http://${HEALTH_BIND}:${HEALTH_PORT}"
  else
    say "warning: health check did not pass within 60s; check: journalctl --user -u $UNIT_NEW -f"
  fi
fi

# --- 7. Optional image build ------------------------------------------------
# Re-resolve from the migrated config; fall back to the preflight value.
CONTAINER_CLI="$(config_get BELPHEGOR_CONTAINER_CLI "$CONTAINER_CLI")"
if [ "$BUILD_IMAGE" = 1 ]; then
  say "Building kb-agent:latest with $CONTAINER_CLI"
  do_cmd "$CONTAINER_CLI" build -t kb-agent:latest "$SRC_DIR/agent/"
else
  say "Optional: build the Claude container image with: $CONTAINER_CLI build -t kb-agent:latest $SRC_DIR/agent/"
fi

say ""
say "Intermediate migration complete (kanban-bridge -> kb-agent names)."
say "Next: run ./migrate_to_belphegor.sh to finish the Belphegor rename"
say "      (it stops $UNIT_NEW, moves the config/state, and starts it again)."
say "  Config:  $CFG_NEW (legacy compat: $CFG_OLD)"
say "  Service: systemctl --user status $UNIT_NEW"
say "  Health:  curl -sf $HEALTH_URL"
say "  Console: http://localhost:8787"
say "Rollback: restore the legacy env backup and remove the TOML config:"
say "          cp $CFG_NEW/env.bak.<timestamp> $CFG_NEW/env"
say "          mv $CFG_NEW/config.toml $CFG_NEW/config.toml.migrated  (or delete it)"
say "          State and repos were moved (not backed up); move them back if needed."
say "          The old unit file was deleted; reinstall kanban-bridge.service from your"
say "          previous dotfiles checkout to roll back the service."
