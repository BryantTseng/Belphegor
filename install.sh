#!/usr/bin/env bash
# Idempotent bootstrap for the standalone Belphegor repo:
#   1. Links ~/workspace/belphegor -> this repository (unless already present)
#   2. Creates ~/.config/belphegor/config.toml (config_bootstrap.py init; migrates
#      a legacy env file if present)
#   3. Installs & enables ~/.config/systemd/user/belphegor.service (does NOT start it)
#   4. Links every skill (skills/<skill>/SKILL.md) into the workspace skill dirs
#      (~/workspace/.agents & ~/workspace/.claude, when present) and into the
#      tool-global dirs ~/.config/opencode/skills (OpenCode) and ~/.claude/skills
#      (Claude Code personal), creating the latter two if missing.
#   Upgrading from kanban-bridge? Run `migrate.sh` from this repo first.
#   Upgrading from the old kb-agent install? Run `migrate_to_belphegor.sh`
#   instead of install.sh; it moves the old config/state and then calls this script.
# The built-in SQLite board needs no external service and is provisioned by the
# bridge on first start.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_REAL="$(cd "$SRC_DIR" && pwd -P)"
CFG_DIR="${HOME}/.config/belphegor"
LEGACY_CFG_DIR="${HOME}/.config/kanban-bridge"
LEGACY_KB_AGENT_CFG_DIR="${HOME}/.config/kb-agent"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
WORKSPACE_LINK="${HOME}/workspace/belphegor"

for f in config.example.toml config_bootstrap.py migrate_to_toml.py; do
  [ -f "$SRC_DIR/$f" ] || { echo "missing $SRC_DIR/$f; run this script from the Belphegor repo root." >&2; exit 1; }
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 not found; Python 3.11+ is required (TOML config uses stdlib tomllib)." >&2
  exit 1
fi
if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Python 3.11+ is required (TOML config uses stdlib tomllib); found $(python3 -V 2>&1)." >&2
  exit 1
fi

# Refuse to create a fresh config over a legacy install; the migration scripts preserve secrets.
# ``migrate.sh`` (the kanban-bridge -> kb-agent intermediate step) is the one
# caller allowed to bypass this: it has already migrated the config and only
# needs install.sh to (re)install the unit. It sets this opt-in for its single
# invocation; a plain ``./install.sh`` must always point users at
# ``./migrate_to_belphegor.sh`` instead of clobbering the intermediate config.
ALLOW_LEGACY_CONFIG=0
case "${BELPHEGOR_ALLOW_LEGACY_CONFIG:-}" in
  1|true|TRUE|yes|YES|on|ON) ALLOW_LEGACY_CONFIG=1 ;;
esac

if [ "$ALLOW_LEGACY_CONFIG" = 1 ]; then
  # Keep using the intermediate ~/.config/kb-agent dir so this run does not
  # create an empty ~/.config/belphegor that would make the follow-up
  # migrate_to_belphegor.sh treat the real config as an "both dirs exist" case.
  if [ ! -e "$CFG_DIR" ] && [ -d "$LEGACY_KB_AGENT_CFG_DIR" ]; then
    CFG_DIR="$LEGACY_KB_AGENT_CFG_DIR"
    echo "Note: BELPHEGOR_ALLOW_LEGACY_CONFIG=1: using intermediate config $CFG_DIR." >&2
  fi
else
  if [ -d "$LEGACY_CFG_DIR" ] && [ ! -d "$CFG_DIR" ]; then
    echo "Found legacy config at $LEGACY_CFG_DIR but no $CFG_DIR." >&2
    echo "Run the migration scripts instead so secrets and state are preserved:" >&2
    echo "  cd $SRC_DIR && ./migrate.sh" >&2
    echo "  cd $SRC_DIR && ./migrate_to_belphegor.sh" >&2
    echo "(Use each script's --dry-run first to preview changes.)" >&2
    exit 1
  fi

  if [ -d "$LEGACY_KB_AGENT_CFG_DIR" ] && [ ! -e "$CFG_DIR" ]; then
    echo "Found the previous kb-agent config at $LEGACY_KB_AGENT_CFG_DIR but no $CFG_DIR." >&2
    echo "Run the Belphegor migration script instead so secrets and state are preserved:" >&2
    echo "  cd $SRC_DIR && ./migrate_to_belphegor.sh" >&2
    echo "(Use migrate_to_belphegor.sh --dry-run first to preview changes.)" >&2
    exit 1
  fi
fi

mkdir -p "$CFG_DIR" "$SYSTEMD_USER_DIR" "${HOME}/workspace/kanban-tasks" "$SRC_DIR/repos"
chmod 700 "$CFG_DIR"

# 1. Symlink ~/workspace/belphegor -> this repository
if [ -L "$WORKSPACE_LINK" ]; then
  current="$(readlink -f "$WORKSPACE_LINK" 2>/dev/null || true)"
  if [ "$current" = "$SRC_REAL" ]; then
    echo "Symlink already correct: $WORKSPACE_LINK -> $SRC_REAL"
  else
    ln -sfn "$SRC_REAL" "$WORKSPACE_LINK"
    echo "Repointed $WORKSPACE_LINK -> $SRC_REAL"
  fi
elif [ ! -e "$WORKSPACE_LINK" ]; then
  ln -s "$SRC_REAL" "$WORKSPACE_LINK"
  echo "Linked $WORKSPACE_LINK -> $SRC_REAL"
else
  echo "Note: $WORKSPACE_LINK exists and is not a symlink; leaving it as-is."
fi

# 2. Config: one TOML file, generated secrets, migrated legacy values (never overwrites secrets)
if [ -f "$CFG_DIR/env" ] && [ ! -f "$CFG_DIR/config.toml" ]; then
  echo "Migrating legacy env file -> $CFG_DIR/config.toml"
  python3 "$SRC_DIR/migrate_to_toml.py" --path "$CFG_DIR/env" --output "$CFG_DIR/config.toml"
fi
python3 "$SRC_DIR/config_bootstrap.py" init

# 3. Install systemd user service (enabled but not started)
if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found on PATH. Install it (https://docs.astral.sh/uv/) or add ~/.local/bin to PATH, then re-run." >&2
  exit 1
fi
cp "$SRC_DIR/belphegor.service" "$SYSTEMD_USER_DIR/belphegor.service"
systemctl --user daemon-reload
systemctl --user enable belphegor.service

# 4. Link every skill into the workspace skill dirs, when those dirs exist.
#    Remove stale links left behind by the former kanban-bridge repo and the
#    previous kb-agent skill name.
link_skills_into() {
  local target_root="$1" stale skill_dir skill
  for stale in kanban-bridge kb-agent; do
    if [ -L "$target_root/$stale" ]; then
      rm -f "$target_root/$stale"
      echo "Removed stale $target_root/$stale"
    fi
  done
  for skill_dir in "$SRC_REAL"/skills/*/; do
    skill_dir="${skill_dir%/}"
    [ -f "$skill_dir/SKILL.md" ] || continue
    skill="$(basename "$skill_dir")"
    ln -sfn "$skill_dir" "$target_root/$skill"
    echo "Linked $target_root/$skill -> $skill_dir"
  done
}

for target_root in "${HOME}/workspace/.agents/skills" "${HOME}/workspace/.claude/skills"; do
  [ -d "$target_root" ] || continue
  link_skills_into "$target_root"
done

# 4b. Link skills into the tool-global dirs, creating them if missing.
#     OpenCode reads ~/.config/opencode/skills; Claude Code reads ~/.claude/skills.
mkdir -p "${HOME}/.config/opencode/skills" "${HOME}/.claude/skills"
for target_root in "${HOME}/.config/opencode/skills" "${HOME}/.claude/skills"; do
  link_skills_into "$target_root"
done

echo ""
echo "Bootstrap complete. Next steps:"
echo "  1. Edit $CFG_DIR/config.toml (the only config file):"
echo "       [runtime] public_url               the address you open in a browser; it lands on the board (default http://localhost:8787)"
echo "       [paths] board_db                  built-in board database (default ~/.local/share/belphegor/board/board.sqlite3)"
echo "       [board] default_board_name        board created on first start (default General)"
echo "  2. Start Belphegor (it creates and provisions the built-in board):"
echo "       systemctl --user start belphegor.service"
echo "  3. Check it:"
echo "       curl -sf http://127.0.0.1:8787/health"
echo "       open <public_url> to land on the board at <public_url>/kanban"
echo "       (console pages stay at their paths, e.g. <public_url>/settings)"
