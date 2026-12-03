#!/usr/bin/env bash
# Idempotent bootstrap for the standalone kb-agent repo:
#   1. Links ~/workspace/kb-agent -> this repository (unless already present)
#   2. Creates ~/.config/kb-agent/config.toml from config.example.toml and fills
#      generated secrets (planka_stack.py init; migrates a legacy env file and the
#      legacy planka.env / planka/.env if present)
#   3. Installs & enables ~/.config/systemd/user/kb-agent.service (does NOT start it)
#   4. Links every skill (skills/<skill>/SKILL.md) into the workspace skill dirs
#      (~/workspace/.agents & ~/workspace/.claude, when present) and into the
#      tool-global dirs ~/.config/opencode/skills (OpenCode) and ~/.claude/skills
#      (Claude Code personal), creating the latter two if missing.
#   Upgrading from kanban-bridge? Run `migrate.sh` from this repo instead of
#   install.sh; it moves the old config/state and then calls this script.
# Planka itself is started and provisioned by the bridge on first start.
set -euo pipefail

WITH_ECC=0
for arg in "$@"; do
  case "$arg" in
    --with-ecc) WITH_ECC=1 ;;
    *) echo "Unknown argument: $arg (supported: --with-ecc)" >&2; exit 2 ;;
  esac
done

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_REAL="$(cd "$SRC_DIR" && pwd -P)"
CFG_DIR="${HOME}/.config/kb-agent"
LEGACY_CFG_DIR="${HOME}/.config/kanban-bridge"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
WORKSPACE_LINK="${HOME}/workspace/kb-agent"

for f in config.example.toml planka_stack.py migrate_to_toml.py; do
  [ -f "$SRC_DIR/$f" ] || { echo "missing $SRC_DIR/$f; run this script from the kb-agent repo root." >&2; exit 1; }
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 not found; Python 3.11+ is required (TOML config uses stdlib tomllib)." >&2
  exit 1
fi
if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Python 3.11+ is required (TOML config uses stdlib tomllib); found $(python3 -V 2>&1)." >&2
  exit 1
fi

# Refuse to create a fresh config over a legacy install; migrate.sh preserves secrets.
if [ -d "$LEGACY_CFG_DIR" ] && [ ! -d "$CFG_DIR" ]; then
  echo "Found legacy config at $LEGACY_CFG_DIR but no $CFG_DIR." >&2
  echo "Run the migration script instead so secrets and state are preserved:" >&2
  echo "  cd $SRC_DIR && ./migrate.sh" >&2
  echo "(Use migrate.sh --dry-run first to preview changes.)" >&2
  exit 1
fi

mkdir -p "$CFG_DIR" "$SYSTEMD_USER_DIR" "${HOME}/workspace/kanban-tasks" "$SRC_DIR/repos"
chmod 700 "$CFG_DIR"

# 1. Symlink ~/workspace/kb-agent -> this repository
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
python3 "$SRC_DIR/planka_stack.py" init

# 3. Install systemd user service (enabled but not started)
if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found on PATH. Install it (https://docs.astral.sh/uv/) or add ~/.local/bin to PATH, then re-run." >&2
  exit 1
fi
cp "$SRC_DIR/kb-agent.service" "$SYSTEMD_USER_DIR/kb-agent.service"
systemctl --user daemon-reload
systemctl --user enable kb-agent.service

# 4. Link every skill into the workspace skill dirs, when those dirs exist.
#    Remove stale links left behind by the former kanban-bridge repo.
for target_root in "${HOME}/workspace/.agents/skills" "${HOME}/workspace/.claude/skills"; do
  [ -d "$target_root" ] || continue
  if [ -L "$target_root/kanban-bridge" ]; then
    rm -f "$target_root/kanban-bridge"
    echo "Removed legacy $target_root/kanban-bridge"
  fi
  for skill_dir in "$SRC_REAL"/skills/*/; do
    skill_dir="${skill_dir%/}"
    [ -f "$skill_dir/SKILL.md" ] || continue
    skill="$(basename "$skill_dir")"
    ln -sfn "$skill_dir" "$target_root/$skill"
    echo "Linked $target_root/$skill -> $skill_dir"
  done
done

# 4b. Link skills into the tool-global dirs, creating them if missing.
#     OpenCode reads ~/.config/opencode/skills; Claude Code reads ~/.claude/skills.
mkdir -p "${HOME}/.config/opencode/skills" "${HOME}/.claude/skills"
for target_root in "${HOME}/.config/opencode/skills" "${HOME}/.claude/skills"; do
  if [ -L "$target_root/kanban-bridge" ]; then
    rm -f "$target_root/kanban-bridge"
    echo "Removed legacy $target_root/kanban-bridge"
  fi
  for skill_dir in "$SRC_REAL"/skills/*/; do
    skill_dir="${skill_dir%/}"
    [ -f "$skill_dir/SKILL.md" ] || continue
    skill="$(basename "$skill_dir")"
    ln -sfn "$skill_dir" "$target_root/$skill"
    echo "Linked $target_root/$skill -> $skill_dir"
  done
done

# 5. Optional: install the ECC harness pack (requires network).
if [ "$WITH_ECC" = "1" ]; then
  python3 "$SRC_DIR/ecc.py" install
fi

echo ""
echo "Bootstrap complete. Next steps:"
echo "  1. Edit ~/.config/kb-agent/config.toml (the only config file):"
echo "       [runtime] public_url               the address you open in a browser (default http://localhost:8787)"
echo "       [board] planka_admin_email         first install only, for the Planka admin"
echo "       [secrets] planka_admin_password    first install only, for the Planka admin"
echo "  2. Start kb-agent (it starts Planka and provisions the board):"
echo "       systemctl --user start kb-agent.service"
echo "  3. Check it:"
echo "       curl -sf http://127.0.0.1:8787/health"
echo "       open the console at [runtime] public_url and Planka at <public_url>/board"
