#!/usr/bin/env python3
"""Rewrite legacy ``KB_*`` env keys to ``BELPHEGOR_*`` (stdlib only, one-shot).

This is Phase 1 of the kb-agent -> Belphegor rename: the env prefix becomes
``BELPHEGOR_*`` while the legacy ``KB_*`` prefix keeps working as a runtime
fallback. The migration is intentionally conservative:

* env keys starting with ``KB_`` become ``BELPHEGOR_`` (an optional leading
  ``export `` and the original spacing are preserved);
* comment-only lines get the same text prefix rewrite so documentation stays
  accurate;
* values, quoting, inline comments, paths, line order, blank lines, and CRLF
  line endings are left byte-for-byte untouched, except that a legacy ``KB_X``
  line is dropped when the canonical ``BELPHEGOR_X`` key already exists in the
  file (canonical wins, duplicate removed);
* writes are atomic, the file keeps mode ``600``, and a timestamped ``600``
  backup is created before the first change;
* symlinked env files are migrated in place (the resolved target is rewritten;
  the symlink itself is never replaced);
* re-running on an already migrated file is a no-op (no write, no backup).

The CLI only prints counts and paths, never env values.

Usage:
  python3 migrate_env_prefix.py [--path ~/.config/belphegor/env] [--dry-run]

The default path prefers ``~/.config/belphegor/env`` when it exists, then the
pre-rename ``~/.config/kb-agent/env``, and otherwise the new path.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
from pathlib import Path

OLD_KEY_PREFIX = "KB_"
NEW_KEY_PREFIX = "BELPHEGOR_"

DEFAULT_ENV_PATH = "~/.config/belphegor/env"
LEGACY_ENV_PATH = "~/.config/kb-agent/env"


def default_env_path() -> str:
    """Prefer an existing new env file, then an existing pre-rename one."""
    new_path = Path(DEFAULT_ENV_PATH).expanduser()
    if new_path.is_file():
        return str(new_path)
    legacy_path = Path(LEGACY_ENV_PATH).expanduser()
    if legacy_path.is_file():
        return str(legacy_path)
    return DEFAULT_ENV_PATH


# Matches an optional indent + `export `, the key, spacing around `=`, and the
# remainder (value + optional inline comment + newline). ``re.S`` keeps the
# trailing CRLF/LF in ``rest`` so it survives unchanged.
KEY_LINE_RE = re.compile(
    r"^(?P<lead>\s*(?:export\s+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?P<eq>\s*=\s*)(?P<rest>.*)$",
    re.S,
)


def _rewrite_line(line: str) -> str:
    stripped = line.lstrip()
    if stripped.startswith("#"):
        # Comment-only line: rewrite the env prefix only; never a value.
        return line.replace(OLD_KEY_PREFIX, NEW_KEY_PREFIX)

    match = KEY_LINE_RE.match(line)
    if not match:
        return line

    key = match.group("key")
    if not key.startswith(OLD_KEY_PREFIX):
        return line
    key = NEW_KEY_PREFIX + key[len(OLD_KEY_PREFIX):]
    return f"{match.group('lead')}{key}{match.group('eq')}{match.group('rest')}"


def rewrite_env_text(text: str) -> tuple[str, int]:
    """Return ``(new_text, changed_line_count)`` for a legacy env file body.

    Lines that would duplicate a canonical key already present in the file are
    dropped (canonical wins), so a file holding both ``BELPHEGOR_X`` and
    ``KB_X`` ends up with a single ``BELPHEGOR_X`` line.
    """
    lines = text.splitlines(keepends=True)
    canonical_keys = set()
    for line in lines:
        if line.lstrip().startswith("#"):
            continue
        match = KEY_LINE_RE.match(line)
        if match and match.group("key").startswith(NEW_KEY_PREFIX):
            canonical_keys.add(match.group("key"))
    changed = 0
    out: list[str] = []
    for line in lines:
        if not line.lstrip().startswith("#"):
            match = KEY_LINE_RE.match(line)
            if match:
                key = match.group("key")
                if key.startswith(OLD_KEY_PREFIX):
                    canonical = NEW_KEY_PREFIX + key[len(OLD_KEY_PREFIX):]
                    if canonical in canonical_keys:
                        changed += 1
                        continue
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
    """Rewrite one env file in place, returning a value-free report.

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
    parser = argparse.ArgumentParser(
        description="Rewrite legacy KB_* env keys to BELPHEGOR_* (values are never printed)."
    )
    parser.add_argument(
        "--path",
        default=default_env_path(),
        help="env file to rewrite (default: ~/.config/belphegor/env, falling "
        "back to ~/.config/kb-agent/env when that is the only one present)",
    )
    parser.add_argument("--dry-run", action="store_true", help="report changes without writing")
    args = parser.parse_args(argv)

    result = rewrite_env_file(args.path, dry_run=args.dry_run)
    path = result["path"]
    if not result["exists"]:
        print(f"belphegor env: not found ({path})")
        return 0
    changed = int(result["changed"])
    if changed == 0:
        print(f"belphegor env: no changes needed ({path})")
        return 0
    if args.dry_run:
        print(f"belphegor env: {changed} line(s) would change ({path}); dry run, nothing written")
        return 0
    print(f"belphegor env: {changed} line(s) changed ({path})")
    print(f"backup: {result['backup']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
