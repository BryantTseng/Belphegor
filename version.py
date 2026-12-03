"""Application version for kb-agent.

The standalone ``VERSION`` file at the repository root is the single source of
truth for the application version. This module reads and validates it once at
import time so every consumer (the bridge API, console header, and settings
view) reports the same value.
"""

from __future__ import annotations

import re
from pathlib import Path

VERSION_FILE = Path(__file__).with_name("VERSION")
_FALLBACK = "0.0.0"

# Strict semver: optional pre-release and optional build metadata, e.g.
# 1.2.3-rc.1+build.5. ASCII digits only.
_SEMVER_RE = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)


def is_valid_version(value: str) -> bool:
    """Return True if ``value`` is a valid semver string."""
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


__version__ = read_version()
VERSION = __version__
