"""Cross-provider constants and helpers shared by the agent runtimes.

This module only holds plumbing that is identical (or safely parameterizable)
across `agy`, `claude`, and `opencode`; provider-specific behavior stays in the
provider modules so patch targets and public names remain stable.
"""

from __future__ import annotations

import os
import signal
import subprocess

from providers import describe_step

PROGRESS_EVERY = 30
SUBTASK_LIST = "Subagents & Tasks"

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

    The `[subagent] ` prefix is load-bearing (the TUI strips it and agy's
    kill_all checks it), so it is always kept literally. The role comes first
    and stays intact; only the description tail is capped at 160 characters.
    """
    role = str(role or "").strip() or "subagent"
    desc = str(description or "").strip()
    label = f"[subagent] {role}"
    if desc and desc.lower() != role.lower():
        label += f" · {desc}"
    return label[:160]
