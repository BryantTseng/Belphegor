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

# Map bridge hex colors to the legacy named-color palette persisted in imported
# label data and used by the frontend. Kept for data compatibility.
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
