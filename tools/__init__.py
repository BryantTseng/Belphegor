"""Pluggable access tools the bridge can grant to agent runs.

Adding a tool:
  1. Create `tools/<name>.py` implementing `AccessTool`.
  2. Register it in `_tool_classes()` below.
  3. Optionally restrict it per machine with `[tools] enabled = ["gh", ...]` in
     `~/.config/belphegor/config.toml` (empty/unset = every tool whose
     `available()` check passes on this machine).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import logging
from typing import Mapping

log = logging.getLogger("bridge.tools")


class AccessTool(ABC):
    """One external CLI or credential source the user can approve for a run."""

    kind: str = "base"  # item name used in `ACCESS_REQUEST:`, e.g. "gh" or "aws-elevated"
    description: str = ""  # short human-readable summary shown to the agent
    workflow_hint: str = ""  # optional extra guidance for the agent's workflow
    takes_variant: bool = False  # True for items written as `kind:<variant>`, e.g. `aws:<profile>`

    def __init__(self, env: Mapping[str, str]):
        self.env = env

    def available(self) -> bool:
        """Whether this machine can grant the tool at all."""
        return True

    def variants(self) -> list[str]:
        """Selectable variants (e.g. AWS profiles) for the prompt; empty for plain tools."""
        return []

    def validate(self, variant: str) -> str | None:
        """Return an error message if `variant` cannot be granted, else None."""
        if variant and not self.takes_variant:
            return "takes no profile"
        if self.takes_variant and not variant:
            return f"needs a profile, e.g. `{self.kind}:<profile>`"
        return None

    def describe(self) -> str:
        """Entry for the access list in the agent prompt."""
        return f"{self.kind} ({self.description})"

    @abstractmethod
    def credentials(self, variant: str, tmpdir: str) -> dict[str, str]:
        """Environment variables to inject into one run. Raise on failure."""


def _tool_classes() -> list[type[AccessTool]]:
    from tools.aws import AwsElevatedTool, AwsTool
    from tools.azure import AzureTool
    from tools.gh import GhTool

    return [GhTool, AzureTool, AwsTool, AwsElevatedTool]


def describe_access_tools(env: Mapping[str, str]) -> list[dict]:
    """Every registered tool with its state on this machine, for the console."""
    wanted = [t.strip().lower() for t in env.get("BELPHEGOR_TOOLS", "").split(",") if t.strip()]
    out: list[dict] = []
    for cls in _tool_classes():
        tool = cls(env)
        if wanted and cls.kind not in wanted:
            state = "disabled"
        elif not tool.available():
            state = "unavailable"
        else:
            state = "enabled"
        out.append(
            {
                "kind": cls.kind,
                "description": cls.description,
                "state": state,
                "variants": tool.variants() if state == "enabled" else [],
            }
        )
    return out


def load_access_tools(env: Mapping[str, str]) -> dict[str, AccessTool]:
    """Return the enabled and available tools on this machine, keyed by item kind."""
    wanted = [t.strip().lower() for t in env.get("BELPHEGOR_TOOLS", "").split(",") if t.strip()]
    classes = _tool_classes()
    known = {cls.kind for cls in classes}
    unknown = [w for w in wanted if w not in known]
    if unknown:
        log.warning("BELPHEGOR_TOOLS names unknown access tools: %s", ", ".join(unknown))

    tools: dict[str, AccessTool] = {}
    for cls in classes:
        if wanted and cls.kind not in wanted:
            continue
        tool = cls(env)
        if not tool.available():
            if cls.kind in wanted:
                log.warning("access tool %s is enabled in BELPHEGOR_TOOLS but not available on this machine", cls.kind)
            continue
        tools[cls.kind] = tool
    return tools
