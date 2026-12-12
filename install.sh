#!/usr/bin/env bash
# Idempotent bootstrap for the standalone Belphegor repo:
#   1. Links ~/workspace/belphegor -> this repository (unless already present)
#   2. Creates ~/.config/belphegor/config.toml (config_bootstrap.py init; a
#      legacy env file at ~/.config/belphegor/env stays a read-only fallback)
#   3. Installs & enables ~/.config/systemd/user/belphegor.service (does NOT start it)
# The built-in SQLite board needs no external service and is provisioned by the
# bridge on first start.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_REAL="$(cd "$SRC_DIR" && pwd -P)"
CFG_DIR="${HOME}/.config/belphegor"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
WORKSPACE_LINK="${HOME}/workspace/belphegor"

for f in config.example.toml config_bootstrap.py; do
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

# 2. Config: one TOML file with generated secrets; an existing config is never overwritten.
python3 "$SRC_DIR/config_bootstrap.py" init

# 3. Install systemd user service (enabled but not started)
if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found on PATH. Install it (https://docs.astral.sh/uv/) or add ~/.local/bin to PATH, then re-run." >&2
  exit 1
fi
cp "$SRC_DIR/belphegor.service" "$SYSTEMD_USER_DIR/belphegor.service"
systemctl --user daemon-reload
systemctl --user enable belphegor.service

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
