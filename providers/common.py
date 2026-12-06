"""Cross-provider constants and helpers shared by the agent runtimes.

This module only holds plumbing that is identical (or safely parameterizable)
across `agy`, `claude`, and `opencode`; provider-specific behavior stays in the
provider modules so patch targets and public names remain stable.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import uuid
from typing import Any

from providers import describe_step

PROGRESS_EVERY = 30
SUBTASK_LIST = "Subagents & Tasks"

# Session marker embedded in card descriptions. Shared by every board/agent
# backend so a card moved between providers keeps its conversation id.
SESSION_TAG_RE = re.compile(
    r"\n*<!--\s*(?:agy|claude|opencode|kanban)-session:([A-Za-z0-9._-]+)\s*-->\s*$"
)
SESSION_TAG_ANYWHERE_RE = re.compile(
    r"<!--\s*(?:agy|claude|opencode|kanban)-session:[A-Za-z0-9._-]+\s*-->"
)

# Map bridge hex colors to Planka v2 Label.COLORS. Kept after the Planka
# provider itself was retired: legacy label data and the frontend palette
# still use these names.
HEX_TO_PLANKA_COLOR = {
    "4caf50": "fresh-salad",     # audited
    "e53935": "berry-red",       # audit:*
    "7e57c2": "lilac-eyes",      # access:*
    "9e9e9e": "muddy-grey",      # session:* / scratch
    "4f7cff": "lagoon-blue",     # agy trigger / worktree
    "fbc02d": "egg-yellow",      # plan-first
    "1e88e5": "antique-blue",    # repo:*
    "fb8c00": "pumpkin-orange",  # in-place
    "43a047": "sunny-grass",     # direct
    "00acc1": "turquoise-sea",   # model:*
    "ad1457": "pink-tulip",      # just-do-it
}


def _planka_color(color: str) -> str:
    c = (color or "").strip().lstrip("#").lower()
    if c in HEX_TO_PLANKA_COLOR:
        return HEX_TO_PLANKA_COLOR[c]
    if "-" in c:
        return c  # already a Planka named color
    return "lagoon-blue"


def _safe_filename(name: str, fallback: str = "file") -> str:
    """Return a filesystem-safe, length-capped filename."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._")
    return cleaned[:100] or fallback


def _attachment_size(data: dict) -> int:
    """Return an attachment's byte size from a board/vendor ``data`` payload.

    Planka v2 exposes the size as ``data.size``; older payloads used
    ``data.sizeInBytes``. Malformed/missing values resolve to ``0``.
    """
    if not isinstance(data, dict):
        return 0
    for key in ("size", "sizeInBytes"):
        value = data.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def _encode_multipart(
    fields: list[tuple[str, str]],
    file_field: str,
    filename: str,
    content_type: str,
    data: bytes,
) -> tuple[bytes, str]:
    """Build a multipart/form-data body with text fields first (required by Sails/Skipper)."""
    boundary = f"----KanbanBridge{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, val in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{val}\r\n"
            ).encode("utf-8")
        )
    safe_fn = filename.replace('"', "_").replace("\r", "").replace("\n", "")
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_fn}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(data)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# Lists of this name are created (or repaired) as `closed`, so cards in them
# count as completed. Shared by importers and board providers.
DONE_LIST_NAMES = {"done"}
MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024

# Raster image types the native board may render inline; SVG/HTML stay downloads.
INLINE_IMAGE_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
)


def _is_inline_image(mime: str, image_data: Any = None) -> bool:
    """True only for raster images the board serves inline (never SVG/HTML)."""
    base = str(mime or "").lower().split(";")[0].strip()
    if base:
        return base in INLINE_IMAGE_TYPES
    return bool(image_data)

# Union of secrets stripped by the container/CLI providers. `agy` omits
# `VIKUNJA_TOKEN`; `claude`/`opencode` strip it as well.
COMMON_SECRET_KEYS = {
    "PLANKA_API_KEY",
    "PLANKA_BOT_API_KEY",
    "PLANKA_DB_PASSWORD",
    "PLANKA_SECRET_KEY",
    "PLANKA_ADMIN_PASSWORD",
    "VIKUNJA_TOKEN",
    "WEBHOOK_SECRET",
    "BOT_TOKEN",
    "BOT_PASSWORD",
    "CLAUDE_OAUTH_TOKEN",
    "TEAMS_WEBHOOK_URL",
    "OPENROUTER_API_KEY",
}

AGY_SECRET_KEYS = COMMON_SECRET_KEYS - {"VIKUNJA_TOKEN"}
CLAUDE_SECRET_KEYS = set(COMMON_SECRET_KEYS)
OPENCODE_SECRET_KEYS = set(COMMON_SECRET_KEYS)


def kill_proc_group(p: subprocess.Popen, container: str | None = None) -> None:
    """Kill an agent process group, optionally stopping its Docker container first."""
    if container:
        subprocess.run(["docker", "kill", container], capture_output=True)
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def describe_tool(tool: str, detail: str | None = None) -> str:
    """Render a tool call as a short `Verb: detail` label shared by all agents."""
    return describe_step(tool, detail)


def subagent_label(role: str, description: str = "") -> str:
    """Render a subagent checklist label as `[subagent] <role> · <description>`.

    The `[subagent] ` prefix is load-bearing (agy's `kill_all` checks it), so
    it is always kept literally. The role comes first
    and stays intact; only the description tail is capped at 160 characters.
    """
    role = str(role or "").strip() or "subagent"
    desc = str(description or "").strip()
    label = f"[subagent] {role}"
    if desc and desc.lower() != role.lower():
        label += f" · {desc}"
    return label[:160]
