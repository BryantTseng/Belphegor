"""Application version for Belphegor (formerly kb-agent).

The standalone ``VERSION`` file at the repository root is the single source of
truth for the intentional semver base. This module reads and validates it once
at import time, then appends git-derived build metadata (commit count, short
SHA, and an optional ``.dirty`` marker) so the visible app version changes with
every commit without rewriting the ``VERSION`` file. Git is queried read-only,
with optional locks disabled so importing never refreshes ``.git/index``. Set
the ``BELPHEGOR_VERSION_BUILD`` process environment variable (legacy
``KB_VERSION_BUILD`` still works) to ``off`` (or ``0``/``false``/``no``) to
disable the metadata; it is read before config.toml, so it cannot be set there.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

VERSION_FILE = Path(__file__).with_name("VERSION")
_FALLBACK = "0.0.0"

# Permissive semver check (legacy): optional pre-release and optional build
# metadata, e.g. 1.2.3-rc.1+build.5. ASCII digits only.
_SEMVER_RE = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)

# Values that disable git-derived build metadata (case-insensitive).
_BUILD_DISABLED_VALUES = frozenset({"off", "0", "false", "no"})

# Never let a slow or broken git repository block importing this module.
_GIT_TIMEOUT_SECONDS = 2

GitMetadata = tuple[int, str, bool]


def is_valid_version(value: str) -> bool:
    """Return True if ``value`` looks like a semver string (permissive)."""
    return bool(_SEMVER_RE.fullmatch(value))


def read_version(path: Path = VERSION_FILE) -> str:
    """Return the validated version from ``path``, or the fallback value.

    The file is read as UTF-8 and stripped. A missing, unreadable, or non-UTF-8
    file, or content that is not a valid semver string, yields ``_FALLBACK``.
    """
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return _FALLBACK
    return text if is_valid_version(text) else _FALLBACK


def compose_version(
    base: str,
    count: int | None,
    sha: str | None,
    dirty: bool = False,
) -> str:
    """Return ``base`` with git build metadata appended.

    Any build metadata already present in ``base`` is replaced (never
    duplicated) while a pre-release suffix is preserved. When ``count`` or
    ``sha`` is ``None``, ``base`` is returned unchanged.
    """
    if count is None or sha is None:
        return base
    clean_base = base.split("+", 1)[0]
    version = f"{clean_base}+build.{count}.{sha}"
    return f"{version}.dirty" if dirty else version


def _git_env() -> dict[str, str]:
    """Return an environment that stops read-only git calls writing ``.git/index``."""
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _git_build_metadata(root: Path) -> GitMetadata | None:
    """Return ``(commit_count, short_sha, dirty)`` for ``root``, or ``None``.

    The queries are read-only and run with ``GIT_OPTIONAL_LOCKS=0`` so importing
    this module never refreshes the repository index. Any failure (git missing,
    not a repository, no commits, timeout, or unparseable output) yields
    ``None`` so callers can fall back to the plain base version.
    """
    env = _git_env()
    try:
        count_text = subprocess.run(
            ["git", "-C", str(root), "rev-list", "--count", "HEAD"],
            timeout=_GIT_TIMEOUT_SECONDS,
            capture_output=True,
            text=True,
            check=True,
            env=env,
        ).stdout.strip()
        sha = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short=7", "HEAD"],
            timeout=_GIT_TIMEOUT_SECONDS,
            capture_output=True,
            text=True,
            check=True,
            env=env,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            timeout=_GIT_TIMEOUT_SECONDS,
            capture_output=True,
            text=True,
            check=True,
            env=env,
        ).stdout
        count = int(count_text)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not sha:
        return None
    return count, sha, bool(status.strip())


def _build_metadata_enabled(value: str | None = None) -> bool:
    """Return False when ``BELPHEGOR_VERSION_BUILD`` requests plain output."""
    if value is None:
        value = os.environ.get("BELPHEGOR_VERSION_BUILD")
        if value is None:
            value = os.environ.get("KB_VERSION_BUILD", "")
    return value.strip().lower() not in _BUILD_DISABLED_VALUES


def _runtime_version(base: str, metadata: GitMetadata | None) -> str:
    """Compose the runtime version, falling back to ``base`` without metadata."""
    if metadata is None:
        return base
    count, sha, dirty = metadata
    return compose_version(base, count, sha, dirty)


BASE_VERSION = read_version()

_metadata = (
    _git_build_metadata(Path(__file__).resolve().parent)
    if _build_metadata_enabled()
    else None
)
__version__ = _runtime_version(BASE_VERSION, _metadata)
VERSION = __version__
