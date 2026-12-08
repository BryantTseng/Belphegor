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
import threading
import time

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


class ProcRegistry:
    """Thread-safe registry of live agent processes, scoped per card.

    Behaves like a set of ``subprocess.Popen`` objects (``add``/``discard``/
    iteration/``len``/``in``) so existing call sites that only need a plain
    collection keep working, while remembering which card and (optional) Docker
    container each process belongs to so a single card's turn can be interrupted
    without touching other cards.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # pid -> (proc, card_id, container)
        self._procs: dict[int, tuple[subprocess.Popen, str | None, str | None]] = {}

    def add(
        self,
        proc: subprocess.Popen,
        *,
        card_id: str | None = None,
        container: str | None = None,
    ) -> None:
        """Register ``proc`` under ``card_id`` (and its container, if any)."""
        key = getattr(proc, "pid", None)
        if key is None:
            return
        with self._lock:
            self._procs[int(key)] = (
                proc,
                str(card_id) if card_id is not None else None,
                container,
            )

    def discard(self, proc: subprocess.Popen) -> None:
        """Remove ``proc`` from the registry; a no-op when it is unknown."""
        key = getattr(proc, "pid", None)
        with self._lock:
            if key is not None:
                entry = self._procs.get(int(key))
                if entry is not None and entry[0] is proc:
                    self._procs.pop(int(key), None)
                    return
            # Fall back to identity when the pid changed or was never recorded.
            for pid, (entry_proc, _card, _container) in list(self._procs.items()):
                if entry_proc is proc:
                    self._procs.pop(pid, None)
                    return

    def has_card(self, card_id: str) -> bool:
        """True when any registered process belongs to ``card_id``."""
        if card_id is None:
            return False
        wanted = str(card_id)
        with self._lock:
            return any(cid == wanted for _proc, cid, _container in self._procs.values())

    def kill_card(self, card_id: str, *, grace: float = 5.0) -> int:
        """Terminate every process belonging to ``card_id``; return how many.

        Sends ``SIGTERM`` to each process group (and ``docker kill`` to known
        containers) first, waits up to ``grace`` seconds for the processes to
        exit, then escalates to ``SIGKILL`` for those still alive. Processes of
        other cards are never touched.
        """
        if card_id is None:
            return 0
        wanted = str(card_id)
        with self._lock:
            targets = [
                (proc, container)
                for proc, cid, container in self._procs.values()
                if cid == wanted
            ]
        if not targets:
            return 0

        for proc, container in targets:
            if container:
                try:
                    subprocess.run(["docker", "kill", container], capture_output=True)
                except Exception:
                    pass
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass

        deadline = time.monotonic() + max(0.0, float(grace))
        for proc, _container in targets:
            while time.monotonic() < deadline:
                try:
                    if proc.poll() is not None:
                        break
                except Exception:
                    break
                time.sleep(0.05)

        for proc, _container in targets:
            still_running = True
            try:
                still_running = proc.poll() is None
            except Exception:
                still_running = True
            if not still_running:
                continue
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

        return len(targets)

    def __iter__(self):
        with self._lock:
            procs = [proc for proc, _cid, _container in self._procs.values()]
        return iter(procs)

    def __len__(self) -> int:
        with self._lock:
            return len(self._procs)

    def __contains__(self, proc: object) -> bool:
        key = getattr(proc, "pid", None)
        with self._lock:
            if key is not None:
                entry = self._procs.get(int(key))
                if entry is not None and entry[0] is proc:
                    return True
            return any(entry_proc is proc for entry_proc, _c, _ct in self._procs.values())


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
