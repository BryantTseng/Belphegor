"""Shared subprocess streaming harness for the agent providers.

Every provider runs its CLI in its own session, captures stream output on stdout,
buffers stderr in an anonymous temp file, and enforces a wall-clock timeout that
kills the process group (and, for containerized runs, the Docker container).
This module centralizes that identical plumbing so the providers only keep their
event-parsing and progress logic.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import io
from pathlib import Path
import subprocess
import tempfile
import threading
from typing import Iterator

from providers import cwd_env
from providers.common import kill_proc_group


@dataclass
class StreamProcess:
    proc: subprocess.Popen
    stderr: io.TextIOBase
    timed_out: threading.Event
    cmd: list[str]
    timeout: int


def _register_proc(
    procs, proc: subprocess.Popen, card_id: str | None, container: str | None
) -> None:
    """Register ``proc`` in ``procs`` (a ProcRegistry or a plain set)."""
    add = getattr(procs, "add", None)
    if add is None:
        return
    try:
        add(proc, card_id=card_id, container=container)
    except TypeError:
        # Legacy plain-set call site: no per-card metadata to keep.
        add(proc)


def _discard_proc(procs, proc: subprocess.Popen) -> None:
    discard = getattr(procs, "discard", None)
    if discard is not None:
        try:
            discard(proc)
        except Exception:
            pass


@contextmanager
def stream_process(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
    procs: set,
    stdin_text: str | None = None,
    container: str | None = None,
    card_id: str | None = None,
) -> Iterator[StreamProcess]:
    """Spawn `cmd` and yield its process handle, stderr buffer, and timeout flag.

    The stderr temp file stays open for the duration of the `with` block so callers
    can read the tail after the process exits. The timeout timer kills the process
    group (and container, when given) and sets `timed_out`; it never raises.

    ``card_id`` attributes the process to a card so the bridge can interrupt just
    that card's turn; ``procs`` may be a :class:`providers.common.ProcRegistry` or
    a legacy plain set.
    """
    with tempfile.TemporaryFile("w+", encoding="utf-8") as err:
        # Own session: Ctrl-C in the bridge terminal must not kill running jobs directly.
        p = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=cwd_env(env, cwd),
            text=True,
            stdout=subprocess.PIPE,
            stderr=err,
            stdin=subprocess.PIPE if stdin_text else subprocess.DEVNULL,
            start_new_session=True,
        )
        _register_proc(procs, p, card_id, container)

        timed_out = threading.Event()

        def on_timeout() -> None:
            timed_out.set()
            kill_proc_group(p, container=container)

        timer = threading.Timer(timeout, on_timeout)
        timer.start()

        try:
            if stdin_text and p.stdin:
                p.stdin.write(stdin_text)
                p.stdin.close()
            yield StreamProcess(
                proc=p,
                stderr=err,
                timed_out=timed_out,
                cmd=cmd,
                timeout=timeout,
            )
        finally:
            timer.cancel()
            _discard_proc(procs, p)
            if p.stdout:
                p.stdout.close()
