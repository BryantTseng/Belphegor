#!/usr/bin/env bash
# Runs the Rust Belphegor daemon (belphegord) and keeps it running:
#   - daemon exits 3 (reload request)   -> finishes running jobs, exits, restarts
#   - daemon crashed                    -> restarts after 5 seconds
#   - Ctrl-C once                       -> running jobs finish, then stops cleanly
#   - Ctrl-C twice                      -> running jobs interrupted (marked on cards), then stops
#
# Usage: ./run.sh [--release]
#   default    cargo run --manifest-path backend/Cargo.toml -- (debug build)
#   --release  ~/.local/bin/belphegord if installed, else cargo run --release --

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
cd "$(dirname "$0")"
ROOT="$PWD"

USE_RELEASE=0
for arg in "$@"; do
  case "$arg" in
    --release) USE_RELEASE=1 ;;
    *) echo "usage: $0 [--release]" >&2; exit 2 ;;
  esac
done

if [ "$USE_RELEASE" = 1 ] && [ -x "$HOME/.local/bin/belphegord" ]; then
  CMD=("$HOME/.local/bin/belphegord")
elif [ "$USE_RELEASE" = 1 ]; then
  CMD=(cargo run --release --manifest-path "$ROOT/backend/Cargo.toml" --)
else
  CMD=(cargo run --manifest-path "$ROOT/backend/Cargo.toml" --)
fi

# The daemon handles Ctrl-C itself; this shell must survive it to read the exit code.
trap 'true' INT TERM

while true; do
  "${CMD[@]}"
  code=$?
  case $code in
    0) echo "Belphegor stopped."; exit 0 ;;
    3) echo "reload requested: restarting…" ;;
    *) echo "Belphegor exited with code $code; restarting in 5s (Ctrl-C to quit)…"
       sleep 5 || exit 0 ;;
  esac
done
