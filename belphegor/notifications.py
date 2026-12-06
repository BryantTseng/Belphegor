"""Desktop notifications (extracted from bridge.py)."""

from __future__ import annotations

import shutil
import subprocess
import sys

from providers import Task

from belphegor import runtime

NOTIFY_MODE = runtime.ENV.get("BELPHEGOR_NOTIFY", "auto").strip().lower()


def notifications_enabled() -> bool:
    return NOTIFY_MODE not in ("off", "0", "false", "no")


def notify(task: Task, headline: str, detail: str = "", actions=()) -> None:
    if not notifications_enabled():
        return
    if sys.platform.startswith("linux") and shutil.which("notify-send"):
        subprocess.Popen(
            [
                "notify-send",
                "-a",
                "Kanban",
                f"Kanban: {headline[:120]}",
                f"#{task.index or task.id} {task.title}\n{detail[:200]}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
