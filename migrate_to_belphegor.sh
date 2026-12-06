#!/usr/bin/env bash
# One-shot, user-run migration from the previous "kb-agent" technical names to
# Belphegor: ~/.config, ~/.local/share, ~/workspace, the systemd unit, and the
# container image. Keeps compatibility symlinks so old paths keep working.
#
# The script preserves secrets/state, installs the new unit, and never prints
# config values. It never stops or restarts Planka.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_REAL="$(cd "$SRC_DIR" && pwd -P)"
CFG_OLD="${HOME}/.config/kb-agent"
CFG_NEW="${HOME}/.config/belphegor"
LEGACY_KANBAN_BRIDGE_CFG="${HOME}/.config/kanban-bridge"
STATE_OLD="${HOME}/.local/share/kb-agent"
STATE_NEW="${HOME}/.local/share/belphegor"
WS_OLD="${HOME}/workspace/kb-agent"
WS_NEW="${HOME}/workspace/belphegor"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
UNIT_OLD="kb-agent.service"
UNIT_NEW="belphegor.service"
IMAGE_OLD="kb-agent:latest"
IMAGE_NEW="belphegor:latest"
PREFLIGHT_PORT=8787
ENV_FILE=""

DRY_RUN=0
NO_START=0
BUILD_IMAGE=0

usage() {
  cat <<'EOF'
Usage: ./migrate_to_belphegor.sh [--dry-run] [--no-start] [--build-image]

Migrate an existing kb-agent install to Belphegor and start the new unit.

Options:
  --dry-run       print what would happen, change nothing
  --no-start      install and enable belphegor.service but do not start it
  --build-image   build the belphegor:latest Docker image after installing
  -h, --help      show this help

The script never prints config values and never stops or restarts Planka.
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

# Rewrite old technical paths/image inside one config file, atomically and
# without ever printing its values. Keeps a mode-600 timestamped backup.
rewrite_config_file() {
  local path="$1" stamp="$2"
  [ -f "$path" ] || return 0
  if [ "$DRY_RUN" = 1 ]; then
    python3 - "$path" --dry-run <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
try:
    text = path.read_text(encoding="utf-8")
except (OSError, UnicodeError):
    raise SystemExit(0)
home = Path.home()
replacements = [
    ("~/.config/kb-agent", "~/.config/belphegor"),
    ("~/.local/share/kb-agent", "~/.local/share/belphegor"),
    ("~/workspace/kb-agent", "~/workspace/belphegor"),
    (str(home / ".config/kb-agent"), str(home / ".config/belphegor")),
    (str(home / ".local/share/kb-agent"), str(home / ".local/share/belphegor")),
    (str(home / "workspace/kb-agent"), str(home / "workspace/belphegor")),
    ("kb-agent:latest", "belphegor:latest"),
]
new = text
for old, replacement in replacements:
    new = new.replace(old, replacement)
if new != text:
    print(f"would rewrite {path}")
PY
  else
    python3 - "$path" "$stamp" <<'PY'
import os
import shutil
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
stamp = sys.argv[2]
try:
    text = path.read_text(encoding="utf-8")
except (OSError, UnicodeError):
    raise SystemExit(0)
home = Path.home()
replacements = [
    ("~/.config/kb-agent", "~/.config/belphegor"),
    ("~/.local/share/kb-agent", "~/.local/share/belphegor"),
    ("~/workspace/kb-agent", "~/workspace/belphegor"),
    (str(home / ".config/kb-agent"), str(home / ".config/belphegor")),
    (str(home / ".local/share/kb-agent"), str(home / ".local/share/belphegor")),
    (str(home / "workspace/kb-agent"), str(home / "workspace/belphegor")),
    ("kb-agent:latest", "belphegor:latest"),
]
new = text
for old, replacement in replacements:
    new = new.replace(old, replacement)
if new == text:
    raise SystemExit(0)

backup = path.with_name(f"{path.name}.bak.{stamp}")
shutil.copy2(path, backup)
os.chmod(backup, 0o600)
fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(new)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
print(f"Rewrote {path} (backup: {backup.name}, 0600)")
PY
  fi
}

# --- Preflight ---------------------------------------------------------------
[ "$(uname -s)" = "Linux" ] || die "Belphegor migration supports Linux/systemd only (found $(uname -s))."
command -v systemctl >/dev/null 2>&1 || die "systemctl not found; a systemd user session is required."
command -v python3 >/dev/null 2>&1 || die "python3 not found; install Python 3.11+ and re-run."
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
  || die "Python 3.11+ is required (TOML config uses stdlib tomllib); found $(python3 -V 2>&1)."
command -v curl >/dev/null 2>&1 || die "curl not found; install it and re-run."
for f in install.sh planka_stack.py migrate_env_prefix.py migrate_to_toml.py config.example.toml; do
  [ -f "$SRC_DIR/$f" ] || die "missing $SRC_DIR/$f; run this script from the Belphegor repo root."
done

if systemctl --user is-active --quiet "$UNIT_NEW"; then
  # migrate.sh installs the current belphegor.service while the config still
  # lives under the intermediate ~/.config/kb-agent path. That is a normal
  # hand-off, not an already-migrated install, so stop it and continue. An
  # active unit with the new config in place is a real conflict.
  if [ -d "$CFG_OLD" ] && [ ! -L "$CFG_OLD" ] && [ ! -f "$CFG_NEW/config.toml" ]; then
    say "Stopping $UNIT_NEW (intermediate kb-agent install) before finishing the rename"
    do_cmd systemctl --user stop "$UNIT_NEW" || true
  else
    die "$UNIT_NEW is already active; stop it before migrating (systemctl --user stop $UNIT_NEW)."
  fi
fi

if [ ! -e "$CFG_OLD" ] && [ ! -e "$CFG_NEW" ]; then
  if [ -d "$LEGACY_KANBAN_BRIDGE_CFG" ]; then
    die "no kb-agent config found, but a kanban-bridge install exists. Run ./migrate.sh first, then re-run ./migrate_to_belphegor.sh."
  fi
  die "no kb-agent config found at $CFG_OLD; run ./install.sh for a fresh Belphegor install."
fi

# Resolve the container CLI (BELPHEGOR_CONTAINER_CLI, else legacy KB_*).
PREFLIGHT_ENV="$CFG_NEW/env"
if [ ! -f "$PREFLIGHT_ENV" ] && [ -f "$CFG_OLD/env" ]; then
  PREFLIGHT_ENV="$CFG_OLD/env"
fi
CONTAINER_CLI="$(env_get BELPHEGOR_CONTAINER_CLI "$PREFLIGHT_ENV" docker)"
if [ "$BUILD_IMAGE" = 1 ]; then
  command -v "$CONTAINER_CLI" >/dev/null 2>&1 || die "$CONTAINER_CLI not found but --build-image was requested (set BELPHEGOR_CONTAINER_CLI)."
fi

PREFLIGHT_PORT="$(env_get BELPHEGOR_PORT "$PREFLIGHT_ENV" "$PREFLIGHT_PORT")"
if port_in_use "$PREFLIGHT_PORT"; then
  if systemctl --user is-active --quiet "$UNIT_OLD"; then
    say "Port $PREFLIGHT_PORT is held by the old $UNIT_OLD; it will be stopped during migration."
  else
    die "port $PREFLIGHT_PORT is already in use by another process; stop it and re-run."
  fi
fi

say "Belphegor migration from kb-agent names (dry-run=$DRY_RUN, no-start=$NO_START)"
say "repo: $SRC_REAL"

# --- 1. Stop the old service before touching config -------------------------
# Unit removal is deferred until the config/state/repos migration succeeds, so
# a partial failure leaves the old unit installed but stopped.
OLD_UNIT_PRESENT=0
if [ -f "$SYSTEMD_USER_DIR/$UNIT_OLD" ] || systemctl --user is-active --quiet "$UNIT_OLD"; then
  OLD_UNIT_PRESENT=1
  say "Stopping $UNIT_OLD (unit removed after the migration succeeds)"
  do_cmd systemctl --user stop "$UNIT_OLD" || true
else
  say "No legacy $UNIT_OLD found; skipping service stop."
fi

# --- 2. Config: move/back up and rewrite ------------------------------------
STAMP="$(date +%Y%m%d-%H%M%S)"

if [ -d "$CFG_NEW" ] && [ -d "$CFG_OLD" ] && [ ! -L "$CFG_OLD" ]; then
  say "Both config dirs exist; backing up the legacy one to $CFG_OLD.bak.$STAMP"
  do_cmd mv "$CFG_OLD" "$CFG_OLD.bak.$STAMP"
  if [ "$DRY_RUN" = 0 ]; then
    chmod 700 "$CFG_OLD.bak.$STAMP" 2>/dev/null || true
    find "$CFG_OLD.bak.$STAMP" -type f -exec chmod 600 {} + 2>/dev/null || true
  fi
elif [ -d "$CFG_OLD" ] && [ ! -e "$CFG_NEW" ] && [ ! -L "$CFG_OLD" ]; then
  say "Moving legacy config $CFG_OLD -> $CFG_NEW"
  do_cmd mv "$CFG_OLD" "$CFG_NEW"
fi

if [ ! -e "$CFG_NEW" ] && [ "$DRY_RUN" = 0 ]; then
  mkdir -p "$CFG_NEW"
fi
if [ -d "$CFG_NEW" ]; then
  chmod 700 "$CFG_NEW" 2>/dev/null || true
fi

# Compat: the old config path keeps working (including for older scripts).
if [ ! -e "$CFG_OLD" ] && [ ! -L "$CFG_OLD" ]; then
  say "Linking compat $CFG_OLD -> $CFG_NEW"
  do_cmd ln -s "$CFG_NEW" "$CFG_OLD"
elif [ -L "$CFG_OLD" ]; then
  say "Note: $CFG_OLD is already a symlink ($(readlink "$CFG_OLD"))."
fi

# S9-style preview: in dry-run the config dir was not actually moved, so read
# the legacy copy instead of reporting "not found".
if [ -f "$CFG_NEW/env" ]; then
  ENV_FILE="$CFG_NEW/env"
elif [ "$DRY_RUN" = 1 ] && [ -f "$CFG_OLD/env" ]; then
  ENV_FILE="$CFG_OLD/env"
else
  ENV_FILE="$CFG_NEW/env"
fi

say "Rewriting legacy paths/image in the migrated config (values are never printed)"
REWRITE_DIR="$CFG_NEW"
if [ "$DRY_RUN" = 1 ] && [ ! -d "$CFG_NEW" ] && [ -d "$CFG_OLD" ]; then
  REWRITE_DIR="$CFG_OLD"
fi
for cfg_file in "$REWRITE_DIR/config.toml" "$REWRITE_DIR/env" "$REWRITE_DIR/planka.env"; do
  rewrite_config_file "$cfg_file" "$STAMP"
done

# Canonicalize KB_* keys to BELPHEGOR_* in the retained fallback env file.
if [ -f "$ENV_FILE" ]; then
  say "Canonicalizing env keys in $ENV_FILE (values are never printed)"
  if [ "$DRY_RUN" = 1 ]; then
    python3 "$SRC_DIR/migrate_env_prefix.py" --path "$ENV_FILE" --dry-run
  else
    python3 "$SRC_DIR/migrate_env_prefix.py" --path "$ENV_FILE"
  fi
else
  say "No legacy env file found; skipping env key canonicalization."
fi

# --- 3. Move legacy state ---------------------------------------------------
if [ -d "$STATE_OLD" ] && [ ! -e "$STATE_NEW" ]; then
  say "Moving state $STATE_OLD -> $STATE_NEW"
  do_cmd mv "$STATE_OLD" "$STATE_NEW"
elif [ -d "$STATE_OLD" ] && [ -e "$STATE_NEW" ]; then
  say "Note: both state dirs exist; leaving $STATE_OLD in place."
fi

# --- 4. Workspace link + repos ---------------------------------------------
# Compute the old workspace target BEFORE repointing/creating compat links.
OLD_TARGET=""
if [ -e "$WS_OLD" ] || [ -L "$WS_OLD" ]; then
  OLD_TARGET="$(readlink -f "$WS_OLD" 2>/dev/null || true)"
fi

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

# When the old workspace was a real directory (not this repo), carry its cloned
# repos over if the destination is empty.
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
      if ! find "$OLD_REPOS" -mindepth 1 -maxdepth 1 -exec mv -t "$WS_NEW/repos" {} +; then
        die "failed to move cloned repos from $OLD_REPOS to $WS_NEW/repos. Config was migrated and state moved, but $UNIT_OLD is still installed (stopped). Recover with: find '$OLD_REPOS' -mindepth 1 -maxdepth 1 -exec mv -t '$WS_NEW/repos' {} + ; then re-run ./migrate_to_belphegor.sh or ./install.sh."
      fi
      if [ -n "$(find "$OLD_REPOS" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null || true)" ]; then
        die "cloned repos remain in $OLD_REPOS after the move (partial failure). $UNIT_OLD is still installed (stopped). Finish moving them manually into $WS_NEW/repos, then re-run ./migrate_to_belphegor.sh or ./install.sh."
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

# Compat: older docs/scripts still cd into ~/workspace/kb-agent.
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

# --- 5. Install the new service --------------------------------------------
say "Running $SRC_DIR/install.sh"
if [ "$DRY_RUN" = 1 ]; then
  say "[dry-run] $SRC_DIR/install.sh"
else
  "$SRC_DIR/install.sh"
fi

# --- 6. Retag the container image ------------------------------------------
CONTAINER_CLI="$(config_get BELPHEGOR_CONTAINER_CLI "$CONTAINER_CLI")"
if [ "$BUILD_IMAGE" = 1 ]; then
  say "Building $IMAGE_NEW with $CONTAINER_CLI"
  do_cmd "$CONTAINER_CLI" build -t "$IMAGE_NEW" "$SRC_DIR/agent/"
elif [ "$DRY_RUN" = 1 ]; then
  say "[dry-run] retag $IMAGE_OLD -> $IMAGE_NEW when the old image exists"
elif command -v "$CONTAINER_CLI" >/dev/null 2>&1 \
  && "$CONTAINER_CLI" image inspect "$IMAGE_OLD" >/dev/null 2>&1; then
  say "Retagging $IMAGE_OLD -> $IMAGE_NEW"
  if ! "$CONTAINER_CLI" tag "$IMAGE_OLD" "$IMAGE_NEW"; then
    say "warning: could not retag $IMAGE_OLD; build it with: $CONTAINER_CLI build -t $IMAGE_NEW $SRC_DIR/agent/"
  fi
else
  say "No $IMAGE_OLD image found; build $IMAGE_NEW with: $CONTAINER_CLI build -t $IMAGE_NEW $SRC_DIR/agent/"
fi

# --- 7. Start + health check ------------------------------------------------
HEALTH_BIND="$(config_get BELPHEGOR_BIND 127.0.0.1)"
HEALTH_PORT="$(config_get BELPHEGOR_PORT "$PREFLIGHT_PORT")"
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

say ""
say "Migration complete."
say "  Config:  $CFG_NEW (legacy compat: $CFG_OLD)"
say "  State:   $STATE_NEW (legacy: $STATE_OLD is left in place only when both existed)"
say "  Service: systemctl --user status $UNIT_NEW"
say "  Health:  curl -sf $HEALTH_URL"
say "  Console: http://localhost:8787"
say "Rollback: stop $UNIT_NEW, reinstall the old unit from your previous checkout, and restore"
say "          any .bak.<timestamp> files next to the migrated config. State and repos were"
say "          moved (not backed up); move them back if needed."
