#!/usr/bin/env bash
# Idempotent bootstrap for the standalone Belphegor repo:
#   1. Builds the Rust daemon (`belphegord`) and installs it to ~/.local/bin
#   2. Links ~/workspace/belphegor -> this repository (unless already present)
#   3. Creates ~/.config/belphegor/config.toml via `belphegord --init-config`
#      (a legacy env file at ~/.config/belphegor/env stays a read-only fallback)
#   4. Installs & enables ~/.config/systemd/user/belphegor.service (does NOT start it)
# The built-in SQLite board needs no external service and is provisioned by the
# daemon on first start.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_REAL="$(cd "$SRC_DIR" && pwd -P)"
CFG_DIR="${HOME}/.config/belphegor"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
WORKSPACE_LINK="${HOME}/workspace/belphegor"
BIN_DIR="${HOME}/.local/bin"
BIN_PATH="$BIN_DIR/belphegord"

for f in backend/Cargo.toml backend/Cargo.lock config.example.toml belphegor.service; do
  [ -f "$SRC_DIR/$f" ] || { echo "missing $SRC_DIR/$f; run this script from the Belphegor repo root." >&2; exit 1; }
done

if ! command -v cargo >/dev/null 2>&1; then
  echo "cargo not found on PATH. Install a Rust toolchain (https://rustup.rs) or add ~/.cargo/bin to PATH, then re-run." >&2
  exit 1
fi

mkdir -p "$CFG_DIR" "$SYSTEMD_USER_DIR" "${HOME}/workspace/kanban-tasks" "$SRC_DIR/repos" "$BIN_DIR"
chmod 700 "$CFG_DIR"
chmod 755 "$BIN_DIR"

# 1. Build the Rust daemon and install the release binary.
(cd "$SRC_DIR/backend" && cargo build --release --locked)
BUILT_BIN="$SRC_DIR/backend/target/release/belphegord"
[ -x "$BUILT_BIN" ] || { echo "cargo build did not produce $BUILT_BIN" >&2; exit 1; }
TMP_BIN="$(mktemp "$BIN_DIR/.belphegord.XXXXXX")"
if ! cp "$BUILT_BIN" "$TMP_BIN" || ! chmod 755 "$TMP_BIN" || ! mv -f "$TMP_BIN" "$BIN_PATH"; then
  rm -f "$TMP_BIN"
  echo "failed to install $BIN_PATH" >&2
  exit 1
fi

# 2. Symlink ~/workspace/belphegor -> this repository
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

# 3. Config: one TOML file with generated secrets; an existing config is never overwritten.
"$BIN_PATH" --init-config

# 4. Install systemd user service (enabled but not started)
cp "$SRC_DIR/belphegor.service" "$SYSTEMD_USER_DIR/belphegor.service"
if command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload
  systemctl --user enable belphegor.service
else
  echo "systemctl not found; skipping systemd user service enable (unit installed at $SYSTEMD_USER_DIR/belphegor.service)" >&2
fi

echo ""
echo "Bootstrap complete. Next steps:"
echo "  1. Edit $CFG_DIR/config.toml (the only config file):"
echo "       [runtime] public_url               the address you open in a browser; it lands on the board (default http://localhost:8787)"
echo "       [paths] board_db                  built-in board database (default ~/.local/share/belphegor/board/board.sqlite3)"
echo "       [board] default_board_name        board created on first start (default General)"
echo "  2. Start belphegord via the systemd user service (it creates and provisions the built-in board):"
echo "       systemctl --user start belphegor.service"
echo "       (installed binary: $BIN_PATH)"
echo "  3. Check it:"
echo "       curl -sf http://127.0.0.1:8787/health"
echo "       open <public_url> to land on the board at <public_url>/kanban"
echo "       (console pages stay at their paths, e.g. <public_url>/settings)"
