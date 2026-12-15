#!/usr/bin/env python3
"""Safely bump the repository ``VERSION`` file (strict semver).

The tool is deliberately small and conservative:

* ``patch`` / ``minor`` / ``major`` bump the numeric core and drop any
  pre-release or build metadata (``1.2.3-rc.1+build.5`` -> ``1.2.4``);
* ``--set X.Y.Z`` pins an exact version but refuses no-ops and obvious core
  downgrades;
* ``--dry-run`` prints the result without touching the file;
* writes are atomic (same-directory temp file + ``os.replace``) and always
  leave exactly one trailing newline;
* expected user errors print one line and exit non-zero, never a traceback.

Usage:
  python3 bump_version.py patch|minor|major [--dry-run] [--path VERSION]
  python3 bump_version.py --set X.Y.Z [--dry-run] [--path VERSION]
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

DEFAULT_VERSION_PATH = Path(__file__).with_name("VERSION")
PARTS = ("patch", "minor", "major")

# Permissive semver check (legacy `version.py`): optional pre-release and
# optional build metadata, ASCII digits only.
_SEMVER_RE = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)

# The whole string is validated by is_valid_version first, so this only
# needs to pull the numeric core out of a value that is already acceptable.
_CORE_RE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:[-+].*)?")


def is_valid_version(value: str) -> bool:
    """Return True if ``value`` looks like a semver string (permissive)."""
    return bool(_SEMVER_RE.fullmatch(value))


class BumpError(Exception):
    """Raised for expected, user-facing failures.

    ``exit_code`` distinguishes I/O problems (1) from bad version semantics or
    usage (2), mirroring common CLI conventions.
    """

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _core(value: str) -> tuple[int, int, int]:
    """Return the numeric ``(major, minor, patch)`` core of a valid version."""
    if not is_valid_version(value):
        raise BumpError(
            f"invalid version {value!r}; expected MAJOR.MINOR.PATCH", exit_code=2
        )
    match = _CORE_RE.fullmatch(value)
    if match is None:  # pragma: no cover - defensive, validator ran above
        raise BumpError(f"invalid version {value!r}", exit_code=2)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def bump(base: str, part: str) -> str:
    """Return the next version after ``base`` for ``part``.

    Pre-release and build metadata are always dropped. ``base`` may be any
    value accepted by :func:`is_valid_version`.
    """
    if part not in PARTS:
        raise BumpError(
            f"unknown part {part!r}; expected one of {', '.join(PARTS)}",
            exit_code=2,
        )
    major, minor, patch = _core(base)
    if part == "major":
        major, minor, patch = major + 1, 0, 0
    elif part == "minor":
        minor, patch = minor + 1, 0
    else:
        patch += 1
    return f"{major}.{minor}.{patch}"


def _display(path: Path) -> str:
    try:
        return str(path)
    except Exception:  # pragma: no cover - Path is always printable
        return "<VERSION>"


def read_base(path: Path | str = DEFAULT_VERSION_PATH) -> str:
    """Read and validate the current version from ``path``."""
    target = Path(path).expanduser()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise BumpError(f"version file not found: {_display(target)}") from None
    except IsADirectoryError:
        raise BumpError(f"version path is a directory: {_display(target)}") from None
    except UnicodeDecodeError:
        raise BumpError(
            f"version file is not valid UTF-8: {_display(target)}"
        ) from None
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise BumpError(
            f"cannot read version file {_display(target)}: {reason}"
        ) from None

    value = text.strip()
    if not value:
        raise BumpError(
            f"version file is empty: {_display(target)}", exit_code=2
        )
    if not is_valid_version(value):
        raise BumpError(
            f"invalid version {value!r} in {_display(target)}; "
            "expected MAJOR.MINOR.PATCH",
            exit_code=2,
        )
    return value


def _resolve_target(path: Path) -> Path:
    target = Path(path).expanduser()
    if target.is_symlink():
        return Path(os.path.realpath(target))
    return target


def write_version(path: Path | str, value: str) -> Path:
    """Atomically write ``value`` plus one trailing newline to ``path``.

    The temporary file is created in the same directory so ``os.replace`` is
    atomic on a single filesystem. An existing file keeps its permission bits.
    """
    normalized = str(value).strip()
    if not is_valid_version(normalized):
        raise BumpError(
            f"refusing to write invalid version {normalized!r}", exit_code=2
        )

    target = _resolve_target(Path(path))
    parent = target.parent
    if not parent.is_dir():
        raise BumpError(f"version directory not found: {_display(parent)}")

    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        mode = 0o644

    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(parent)
        )
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise BumpError(
            f"cannot create temporary file in {_display(parent)}: {reason}"
        ) from None

    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(normalized + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        reason = exc.strerror or str(exc)
        raise BumpError(
            f"cannot write version file {_display(target)}: {reason}"
        ) from None
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def _set_target(old: str, requested: str) -> str:
    """Validate an explicit ``--set`` value against ``old``."""
    target = requested.strip()
    if not is_valid_version(target):
        raise BumpError(
            f"invalid --set value {requested!r}; expected MAJOR.MINOR.PATCH",
            exit_code=2,
        )
    if target == old:
        raise BumpError(
            f"--set {target} is a no-op; version is already {old}", exit_code=2
        )
    if _core(target) < _core(old):
        raise BumpError(
            f"--set {target} would downgrade the version core below {old}; "
            "refusing",
            exit_code=2,
        )
    return target


def main(argv: list[str] | None = None) -> int:
    """Run the CLI; return a process exit code instead of raising."""
    parser = argparse.ArgumentParser(
        prog="bump_version.py",
        description="Bump the repository VERSION file (semver).",
    )
    parser.add_argument(
        "part",
        nargs="?",
        metavar="patch|minor|major",
        help="numeric component to increment",
    )
    parser.add_argument(
        "--set",
        dest="set_version",
        metavar="X.Y.Z",
        help="set an exact version instead of bumping",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the result without writing anything",
    )
    parser.add_argument(
        "--path",
        default=str(DEFAULT_VERSION_PATH),
        help="version file to update (default: repository VERSION)",
    )
    args = parser.parse_args(argv)

    try:
        if args.part is not None and args.set_version is not None:
            raise BumpError(
                "specify either a part (patch/minor/major) or --set, not both",
                exit_code=2,
            )
        if args.part is None and args.set_version is None:
            raise BumpError(
                "specify a part (patch/minor/major) or --set X.Y.Z",
                exit_code=2,
            )
        if args.part is not None and args.part not in PARTS:
            raise BumpError(
                f"unknown part {args.part!r}; expected one of "
                f"{', '.join(PARTS)}",
                exit_code=2,
            )

        path = Path(args.path)
        old = read_base(path)
        if args.set_version is not None:
            target = _set_target(old, args.set_version)
        else:
            target = bump(old, args.part)

        if not args.dry_run:
            write_version(path, target)

        suffix = " (dry run)" if args.dry_run else ""
        print(f"{old} -> {target}{suffix}")
        return 0
    except BumpError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
