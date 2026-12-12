"""Declarative access tools: credentials the bridge can grant to agent runs.

Tools are declared in ``~/.config/belphegor/config.toml`` (or the file named by
``BELPHEGOR_CONFIG_FILE``); no Python module or registry is involved:

    [tools.gh]
    description = "GitHub CLI as the user"
    check = "gh auth status"                        # optional; exit 0 = available
    env = { GH_TOKEN = "cmd:gh auth token" }        # literal, ~/path, or cmd:<shell> (stdout stripped)
    opens_pr = true                                 # optional; enables bridge auto-request before PR
    one_run = false                                 # optional; access:<kind> label dropped after one run

Each ``[tools.<kind>]`` table is one item; ``kind`` (the table name) is what the
agent writes in ``ACCESS_REQUEST:`` and must match ``^[a-z0-9][a-z0-9_-]{0,31}$``.
Invalid entries are logged and skipped, never fatal. ``env`` values beginning
with ``cmd:`` run through ``/bin/sh -c`` (timeout 60) and their stripped stdout
is the value; other values get ``~``/env-var expansion and ``{tmpdir}``
substitution at grant time. No tools are enabled by default.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from typing import Mapping

import config

log = logging.getLogger("bridge.tools")

KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

# Keys of the retired `[tools]` settings table; older configs still carry them.
# Dropped silently so an upgrade does not warn on every prompt build.
RETIRED_KEYS = frozenset({"enabled", "aws_readonly_profiles", "ap_bin"})


class Tool:
    """One declared external CLI or credential source."""

    def __init__(
        self,
        kind: str,
        description: str = "",
        *,
        check: str = "",
        env: Mapping[str, object] | None = None,
        opens_pr: bool = False,
        one_run: bool = False,
    ) -> None:
        self.kind = kind
        self.description = description
        self.check = check
        self.opens_pr = opens_pr
        self.one_run = one_run
        # Resolve paths/env vars once; `cmd:` values run per grant (secrets stay
        # out of memory until a run actually needs them).
        self.env: dict[str, str] = {}
        for key, value in (env or {}).items():
            text = str(value)
            self.env[str(key)] = (
                text if text.startswith("cmd:") else os.path.expandvars(os.path.expanduser(text))
            )

    def describe(self) -> str:
        """Entry for the access list in the agent prompt."""
        return f"{self.kind} ({self.description})" if self.description else self.kind

    def available(self) -> bool:
        """Whether this machine can grant the tool at all (``check`` exits 0)."""
        if not self.check:
            return True
        try:
            result = subprocess.run(
                self.check,
                shell=True,
                timeout=30,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def credentials(self, tmpdir: str) -> dict[str, str]:
        """Environment variables to inject into one run. Raise on failure."""
        resolved: dict[str, str] = {}
        for key, value in self.env.items():
            if value.startswith("cmd:"):
                command = value[4:]
                try:
                    result = subprocess.run(
                        command,
                        shell=True,
                        timeout=60,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    raise RuntimeError(f"`{command}` failed: {exc}") from exc
                if result.returncode != 0:
                    detail = (result.stderr or result.stdout or "").strip()
                    raise RuntimeError(
                        f"`{command}` failed (exit {result.returncode}): {detail}"
                    )
                resolved[key] = result.stdout.strip()
            else:
                resolved[key] = value.replace("{tmpdir}", str(tmpdir))
        return resolved


def declared_access_tools(env: Mapping[str, str]) -> dict[str, Tool]:
    """Every valid declared tool, keyed by kind, without running ``check``."""
    path = config.config_path(env)
    try:
        data = config.load_config_file(path)
    except Exception as exc:  # noqa: BLE001 - bad config must not crash the bridge
        log.warning("could not read access tools from %s: %s", path, exc)
        return {}
    table = data.get("tools")
    if not isinstance(table, dict):
        return {}

    tools: dict[str, Tool] = {}
    for raw_kind, spec in table.items():
        kind = str(raw_kind).strip()
        if kind in RETIRED_KEYS:
            continue
        if not KIND_RE.match(kind):
            log.warning("ignoring access tool %r: kind must match %s", raw_kind, KIND_RE.pattern)
            continue
        if not isinstance(spec, dict):
            log.warning("ignoring access tool %r: expected a [tools.%s] table", kind, kind)
            continue
        env_spec = spec.get("env")
        tools[kind] = Tool(
            kind,
            str(spec.get("description") or ""),
            check=str(spec.get("check") or ""),
            env=env_spec if isinstance(env_spec, dict) else {},
            opens_pr=bool(spec.get("opens_pr", False)),
            one_run=bool(spec.get("one_run", False)),
        )
    return tools


def describe_access_tools(env: Mapping[str, str]) -> list[dict]:
    """Every declared tool with its state on this machine, for the console."""
    out: list[dict] = []
    for tool in declared_access_tools(env).values():
        state = "enabled" if tool.available() else "unavailable"
        out.append({"kind": tool.kind, "description": tool.description, "state": state})
    return out


def load_access_tools(env: Mapping[str, str]) -> dict[str, Tool]:
    """Return the declared and available tools, keyed by item kind."""
    return {
        kind: tool
        for kind, tool in declared_access_tools(env).items()
        if tool.available()
    }
