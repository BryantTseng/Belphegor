#!/usr/bin/env python3
"""One-shot normalizer for an older Belphegor ``config.toml`` (stdlib only).

The finished migration era left a few values behind that the current code no
longer accepts or reads.  This script rewrites only those values, in place, and
preserves comments, unknown keys, ordering, and every other section:

* ``[runtime] board_provider`` is forced to ``"builtin"`` when it is missing or
  still set to the retired ``"planka"`` alias.
* ``[secrets] planka_*`` keys are removed (they are never read again).
* ``[board] planka_*`` keys are removed.

It is intentionally conservative: it is a dry run unless ``--write`` is passed,
it never deletes the config or any other file, and it prints a summary that never
contains secret values.  With ``--write`` it rewrites the config in place,
leaving one timestamped ``0600`` backup next to it.  The rewritten text is parsed
once more before anything is written; if it would not be valid TOML the script
refuses with exit code ``2`` and leaves the file untouched.

Usage::

    python3 scripts/normalize_config.py                        # dry run
    python3 scripts/normalize_config.py --dry-run               # explicit dry run
    python3 scripts/normalize_config.py --write                 # apply changes
    python3 scripts/normalize_config.py --path /tmp/config.toml --write

Running it twice is safe: the second run finds nothing to do and writes nothing.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
import tomllib
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("~/.config/belphegor/config.toml")
BOARD_PROVIDER_KEY = "board_provider"
BOARD_PROVIDER_VALUE = "builtin"
RETIRED_BOARD_PROVIDER = "planka"
RETIRED_SECTIONS = ("secrets", "board")
RETIRED_KEY_PREFIX = "planka_"

_SECTION_RE = re.compile(r"^\s*\[\s*([^\]]+?)\s*\]\s*(?:#.*)?$")
_KEY_RE = re.compile(
    r"""^\s*(?:
        "(?:[^"\\]|\\.)*"     # basic quoted key
      | '[^']*'               # literal quoted key
      | [A-Za-z0-9_-]+        # bare key
    )\s*=""",
    re.VERBOSE,
)


def _section_name(line: str) -> str | None:
    match = _SECTION_RE.match(line.rstrip("\r\n"))
    if not match:
        return None
    name = match.group(1).strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "\"'":
        name = name[1:-1]
    return name


def _key_name(line: str) -> str | None:
    if not _KEY_RE.match(line.rstrip("\r\n")):
        return None
    stripped = line.strip()
    if stripped[0] in "\"'":
        quote = stripped[0]
        end = stripped.find(quote, 1)
        return stripped[1:end] if end != -1 else None
    return re.match(r"[A-Za-z0-9_-]+", stripped).group(0)


def _trailing_comment(line: str) -> str:
    """Return the trailing ``# ...`` comment on a simple key/value line."""
    in_double = False
    in_single = False
    escaped = False
    for index, char in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char == "#":
            return line[index:].rstrip("\r\n")
    return ""


def _drop_retired_keys(
    text: str,
) -> tuple[str, list[str], int]:
    """Remove retired ``planka_*`` keys and report the affected sections."""
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    dropped_sections: list[str] = []
    dropped = 0
    section: str | None = None
    for line in lines:
        name = _section_name(line)
        if name is not None:
            section = name
            kept.append(line)
            continue
        if section in RETIRED_SECTIONS:
            key = _key_name(line)
            if key is not None and key.lower().startswith(RETIRED_KEY_PREFIX):
                dropped += 1
                if section not in dropped_sections:
                    dropped_sections.append(section)
                continue
        kept.append(line)
    return "".join(kept), dropped_sections, dropped


def _set_board_provider(text: str) -> tuple[str, str]:
    """Force ``[runtime] board_provider``; return ``(text, action)``."""
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    start = None
    for index, line in enumerate(lines):
        if _section_name(line) == "runtime":
            start = index
            break

    if start is None:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
        if lines and lines[-1].strip():
            lines.append(newline)
        lines.append(f"[runtime]{newline}")
        lines.append(f'{BOARD_PROVIDER_KEY} = "{BOARD_PROVIDER_VALUE}"{newline}')
        return "".join(lines), "added [runtime] board_provider"

    end = len(lines)
    for index in range(start + 1, len(lines)):
        if _SECTION_RE.match(lines[index].rstrip("\r\n")):
            end = index
            break

    for index in range(start + 1, end):
        if _key_name(lines[index]) != BOARD_PROVIDER_KEY:
            continue
        comment = _trailing_comment(lines[index])
        before = lines[index][: lines[index].find(comment)] if comment else lines[index]
        spacing = before[len(before.rstrip()):]
        suffix = f"{spacing}{comment}" if comment else ""
        lines[index] = (
            f'{BOARD_PROVIDER_KEY} = "{BOARD_PROVIDER_VALUE}"{suffix}{newline}'
        )
        return "".join(lines), "set [runtime] board_provider"

    insert_at = end
    while insert_at - 1 > start and not lines[insert_at - 1].strip():
        insert_at -= 1
    if insert_at > 0 and not lines[insert_at - 1].endswith(("\n", "\r")):
        lines[insert_at - 1] += newline
    lines.insert(insert_at, f'{BOARD_PROVIDER_KEY} = "{BOARD_PROVIDER_VALUE}"{newline}')
    return "".join(lines), "added [runtime] board_provider"


def normalize_text(text: str) -> tuple[str, dict[str, object]]:
    """Return normalized TOML text plus a value-free change summary."""
    data = tomllib.loads(text)
    runtime_table = data.get("runtime")
    current = None
    if isinstance(runtime_table, dict):
        current = runtime_table.get(BOARD_PROVIDER_KEY)

    normalized, dropped_sections, dropped = _drop_retired_keys(text)
    summary: dict[str, object] = {
        "removed_keys": dropped,
        "removed_sections": dropped_sections,
        "provider_action": "unchanged",
    }
    if current is None or str(current).strip().lower() == RETIRED_BOARD_PROVIDER:
        normalized, action = _set_board_provider(normalized)
        summary["provider_action"] = action
    return normalized, summary


def _parent_mode_warning(path: Path) -> str | None:
    """Return a warning when ``path.parent`` is group/world-accessible."""
    try:
        mode = path.parent.stat().st_mode & 0o777
    except OSError:
        return None
    if not mode & 0o077:
        return None
    return (
        f"warning: directory {path.parent} is group/world-accessible "
        f"({oct(mode)}); {path.name} may be readable by other users"
    )


def _backup_path(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak.{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak.{stamp}.{counter}")
        counter += 1
    return candidate


def _backup(path: Path) -> Path:
    """Write a timestamped ``0600`` copy of ``path`` next to it."""
    backup = _backup_path(path)
    fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(path.read_bytes())
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            backup.unlink()
        except OSError:
            pass
        raise
    return backup


def _write_private(path: Path, text: str) -> None:
    """Atomically replace ``path`` with ``text`` at mode ``0600``."""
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="normalize_config.py",
        description=(
            "Normalize an older Belphegor config.toml: force the built-in board "
            "provider and drop retired planka keys. Dry run unless --write, which "
            "rewrites the file and leaves a 0600 backup."
        ),
    )
    parser.add_argument(
        "--path",
        default=str(DEFAULT_CONFIG_PATH),
        help="config.toml to normalize (default: ~/.config/belphegor/config.toml)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="print the planned changes only (the default)",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="apply the changes (default is a dry run)",
    )
    args = parser.parse_args(argv)

    path = Path(os.path.expanduser(args.path))
    if not path.is_file():
        print(f"error: config not found: {path}", file=sys.stderr)
        return 2

    try:
        original = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"error: cannot read {path}: {exc}", file=sys.stderr)
        return 2

    try:
        normalized, summary = normalize_text(original)
    except tomllib.TOMLDecodeError as exc:
        print(f"error: invalid TOML in {path}: {exc}", file=sys.stderr)
        return 2

    print(f"config: {path}")
    warning = _parent_mode_warning(path)
    if warning:
        print(warning)
    if summary["provider_action"] != "unchanged":
        print(f"board_provider: {summary['provider_action']}")
    else:
        print("board_provider: already builtin")
    if summary["removed_keys"]:
        sections = ", ".join(str(s) for s in summary["removed_sections"])
        print(f"removed planka keys: {summary['removed_keys']} (sections: {sections})")
    else:
        print("removed planka keys: none")

    try:
        tomllib.loads(normalized)
    except tomllib.TOMLDecodeError as exc:
        location = re.search(r"\(at line \d+, column \d+\)", str(exc))
        where = f" {location.group(0)}" if location else ""
        print(
            f"error: refusing to write {path}: normalized config would not parse "
            f"as TOML{where}",
            file=sys.stderr,
        )
        return 2

    if normalized == original:
        print("already normalized; nothing to do")
        return 0

    if not args.write:
        print("dry run: no changes written (re-run with --write to apply)")
        return 0

    try:
        backup = _backup(path)
        _write_private(path, normalized)
    except OSError as exc:
        print(f"error: could not update {path}: {exc}", file=sys.stderr)
        return 2

    print(f"backup: {backup}")
    print("updated: normalized config written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
