#!/usr/bin/env python3
"""Rewrite a legacy kanban-bridge env file for kb-agent (stdlib only).

The migration is intentionally conservative:

* keys starting with ``BRIDGE_`` become ``KB_`` (an optional leading
  ``export `` is preserved);
* values and comments get the path/image rewrites listed in ``VALUE_REWRITES``;
* comments also get ``BRIDGE_`` -> ``KB_`` so documentation stays accurate;
* line order, comments, quoting, CRLF line endings, and blank lines are preserved;
* writes are atomic, the file keeps mode ``600``, and a timestamped ``600``
  backup is created before the first change;
* symlinked env files are migrated in place (the resolved target is rewritten;
  the symlink itself is never replaced);
* re-running on an already migrated file is a no-op (no write, no backup).

The CLI only prints counts and paths, never env values.

Usage:
  python3 migrate_env.py --path ~/.config/kb-agent/env [--dry-run]
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
from pathlib import Path

OLD_KEY_PREFIX = "BRIDGE_"
NEW_KEY_PREFIX = "KB_"

# Longest/most specific first: "workspace/dotfiles/kanban-bridge" must be
# rewritten before the generic "/kanban-bridge" rule.
VALUE_REWRITES: tuple[tuple[str, str], ...] = (
    ("workspace/dotfiles/kanban-bridge", "workspace/kb-agent"),
    ("kanban-agent:latest", "kb-agent:latest"),
    ("/kanban-bridge", "/kb-agent"),
)

# Matches an optional indent + `export `, the key, spacing around `=`, and the
# remainder (value + optional inline comment + newline).
KEY_LINE_RE = re.compile(
    r"^(?P<lead>\s*(?:export\s+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?P<eq>\s*=\s*)(?P<rest>.*)$",
    re.S,
)


def _rewrite_value(text: str) -> str:
    for old, new in VALUE_REWRITES:
        text = text.replace(old, new)
    return text


def _rewrite_line(line: str) -> str:
    stripped = line.lstrip()
    if stripped.startswith("#"):
        # Comment-only line: rewrite the env prefix and legacy paths/values.
        return _rewrite_value(line.replace(OLD_KEY_PREFIX, NEW_KEY_PREFIX))

    match = KEY_LINE_RE.match(line)
    if not match:
        return line

    key = match.group("key")
    if key.startswith(OLD_KEY_PREFIX):
        key = NEW_KEY_PREFIX + key[len(OLD_KEY_PREFIX):]
    rest = _rewrite_value(match.group("rest").replace(OLD_KEY_PREFIX, NEW_KEY_PREFIX))
    return f"{match.group('lead')}{key}{match.group('eq')}{rest}"


def rewrite_env_text(text: str) -> tuple[str, int]:
    """Return ``(new_text, changed_line_count)`` for a legacy env file body."""
    lines = text.splitlines(keepends=True)
    changed = 0
    out: list[str] = []
    for line in lines:
        new_line = _rewrite_line(line)
        if new_line != line:
            changed += 1
        out.append(new_line)
    return "".join(out), changed


def _default_backup_path(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak.{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak.{stamp}.{counter}")
        counter += 1
    return candidate


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _write_backup(path: Path, data: bytes) -> Path:
    """Create a mode-600 backup without ever exposing a 0644 window."""
    backup_path = _default_backup_path(path)
    fd = os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            backup_path.unlink()
        except OSError:
            pass
        raise
    return backup_path


def rewrite_env_file(path: str | Path, dry_run: bool = False) -> dict[str, object]:
    """Rewrite one env file in place.

    Returns ``{"path", "exists", "changed", "backup", "dry_run"}``. ``changed``
    is the number of rewritten lines (0 when already migrated). ``backup`` is
    the backup path, or None when nothing was written or on dry runs. A
    symlinked ``path`` is followed: the target is rewritten and the symlink is
    left untouched.
    """
    input_path = Path(path).expanduser()
    env_path = Path(os.path.realpath(input_path)) if input_path.is_symlink() else input_path
    result: dict[str, object] = {
        "path": str(env_path),
        "exists": env_path.exists(),
        "changed": 0,
        "backup": None,
        "dry_run": bool(dry_run),
    }
    if not env_path.exists():
        return result

    with open(env_path, "r", encoding="utf-8", newline="") as handle:
        original = handle.read()
    raw = env_path.read_bytes()
    rewritten, changed = rewrite_env_text(original)
    result["changed"] = changed
    if changed == 0:
        return result
    if dry_run:
        return result

    result["backup"] = str(_write_backup(env_path, raw))
    _atomic_write(env_path, rewritten)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rewrite a legacy kanban-bridge env file for kb-agent.")
    parser.add_argument(
        "--path",
        default="~/.config/kb-agent/env",
        help="env file to rewrite (default: ~/.config/kb-agent/env)",
    )
    parser.add_argument("--dry-run", action="store_true", help="report changes without writing")
    args = parser.parse_args(argv)

    result = rewrite_env_file(args.path, dry_run=args.dry_run)
    path = result["path"]
    if not result["exists"]:
        print(f"kb-agent env: not found ({path})")
        return 0
    changed = int(result["changed"])
    if changed == 0:
        print(f"kb-agent env: no changes needed ({path})")
        return 0
    if args.dry_run:
        print(f"kb-agent env: {changed} line(s) would change ({path}); dry run, nothing written")
        return 0
    print(f"kb-agent env: {changed} line(s) changed ({path})")
    print(f"backup: {result['backup']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
