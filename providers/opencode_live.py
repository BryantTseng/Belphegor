"""Live OpenCode transcript streaming over the server's SSE event bus.

``opencode run --standalone`` starts a throwaway private server that the CLI
owns, so the bridge cannot observe its events. Instead this module starts one
server per task on a loopback port with a random Basic-auth password, points
``opencode run --server <url>`` at it, and subscribes to
``GET /api/event?types=...``. Reasoning/text deltas and tool lifecycle events
are mapped into the in-memory :mod:`belphegor.live_transcript` store, where the
board renders them text-by-text.

Everything here is best-effort: if the server or the SSE stream fails the
normal stdio run keeps working and the persisted transcript remains the source
of truth at the end of the turn.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from belphegor.live_transcript import STORE, LiveTranscriptStore
from providers import cwd_env
from providers.common import kill_proc_group

log = logging.getLogger("bridge.opencode_live")

BASIC_AUTH_USER = "opencode"

# Only the event types the live transcript consumes. Filtering server-side
# keeps the stream small (session parts can be very chatty).
SSE_EVENT_TYPES = (
    "session.reasoning.started",
    "session.reasoning.delta",
    "session.reasoning.ended",
    "session.text.started",
    "session.text.delta",
    "session.text.ended",
    "session.tool.input.started",
    "session.tool.input.delta",
    "session.tool.input.ended",
    "session.tool.called",
    "session.tool.progress",
    "session.tool.success",
    "session.tool.failed",
    "session.idle",
)

_TOOL_RUNNING = (
    "session.tool.input.started",
    "session.tool.input.delta",
    "session.tool.input.ended",
    "session.tool.called",
    "session.tool.progress",
)


def _iso_from_created(value: Any) -> str | None:
    """Convert OpenCode's millisecond ``created`` timestamp to ISO-8601."""
    try:
        millis = float(value)
    except (TypeError, ValueError):
        return None
    if millis <= 0:
        return None
    # OpenCode reports milliseconds; tolerate second-resolution values too.
    if millis > 10_000_000_000:
        millis /= 1000.0
    try:
        return (
            datetime.fromtimestamp(millis, tz=timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
    except (OSError, OverflowError, ValueError):
        return None


def basic_auth_header(password: str) -> str:
    """Build the HTTP Basic header OpenCode expects (user ``opencode``)."""
    token = base64.b64encode(f"{BASIC_AUTH_USER}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def free_loopback_port() -> int:
    """Reserve a currently-free TCP port on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def parse_sse_line(line: str | bytes) -> dict | None:
    """Return the JSON object from one SSE ``data:`` line, or None.

    Comments, ``event:``/``id:``/``retry:`` fields and the ``[DONE]`` sentinel
    are ignored; malformed payloads never raise.
    """
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    if not isinstance(line, str):
        return None
    raw = line.strip()
    if not raw or raw.startswith(":"):
        return None
    if not raw.startswith("data:"):
        return None
    payload = raw[len("data:") :].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        value = json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _input_hint(value: Any) -> str:
    if isinstance(value, dict):
        for key in (
            "description",
            "command",
            "filePath",
            "file_path",
            "path",
            "pattern",
            "url",
            "prompt",
        ):
            if value.get(key):
                return " ".join(str(value[key]).split())[:120]
        try:
            return json.dumps(value, ensure_ascii=False)[:120]
        except (TypeError, ValueError):
            return str(value)[:120]
    if value is None:
        return ""
    return " ".join(str(value).split())[:120]


def _error_text(error: Any) -> str:
    if isinstance(error, dict):
        data = error.get("data")
        if isinstance(data, dict) and data.get("message"):
            return str(data["message"])
        for key in ("message", "name", "detail"):
            if error.get(key):
                return str(error[key])
        try:
            return json.dumps(error, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(error)
    return str(error or "")


def _tool_output_text(data: dict) -> str | None:
    """Best-effort output text for a tool success/failure event."""
    output = data.get("output")
    if isinstance(output, str) and output:
        return output
    if isinstance(output, (dict, list)):
        try:
            return json.dumps(output, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(output)
    content = data.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        if parts:
            return "\n".join(parts)
    if isinstance(data.get("error"), (dict, str)):
        return _error_text(data.get("error"))
    return None


def _ensure_session(
    store: LiveTranscriptStore,
    session_id: str,
    task_id: str | None,
    state: dict | None,
):
    session = store.get(session_id)
    if session is None or not session.is_live():
        # A resumed turn (or a delayed event after ``session.idle``) starts a
        # fresh live session; the previous one lingers for late snapshot reads.
        session = store.begin(
            session_id,
            node_id=session_id,
            card_id=task_id or None,
            agent="opencode",
        )
        log.debug("live transcript: began session %s", session_id)
    if state is not None:
        sessions = state.setdefault("sessions", set())
        lock = state.get("lock")
        if lock is None:
            sessions.add(session_id)
        else:
            with lock:
                sessions.add(session_id)
    return session


def dispatch_event(
    event: Any,
    *,
    task_id: str | None = None,
    state: dict | None = None,
) -> None:
    """Map one OpenCode SSE event into the live transcript store.

    ``state`` (optional) carries the per-stream ``tool_names`` cache and the set
    of touched session ids so the caller can end them on shutdown.
    """
    if not isinstance(event, dict):
        return
    etype = str(event.get("type") or "").strip()
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    store = (state or {}).get("store") or STORE
    session_id = str(data.get("sessionID") or data.get("session_id") or "").strip()
    if not session_id:
        return

    if etype == "session.idle":
        store.end(session_id)
        return

    is_reasoning = etype.startswith("session.reasoning.")
    is_text = etype.startswith("session.text.")
    is_tool = etype.startswith("session.tool.")
    if not (is_reasoning or is_text or is_tool):
        return

    session = _ensure_session(store, session_id, task_id, state)
    ts = _iso_from_created(event.get("created"))

    if is_reasoning or is_text:
        phase = etype.rsplit(".", 1)[-1]
        kind = "reasoning" if is_reasoning else "text"
        message_id = str(
            data.get("assistantMessageID")
            or data.get("messageID")
            or data.get("messageId")
            or "unknown"
        )
        try:
            ordinal = int(data.get("ordinal") or 0)
        except (TypeError, ValueError):
            ordinal = 0
        key = f"{message_id}:{ordinal}"
        full_text = data.get("text")
        delta = str(data.get("delta") or "")
        if phase == "started":
            delta = ""
            done = False
            status = "running"
            full_text = None
        elif phase == "delta":
            done = False
            status = "running"
            full_text = None
        else:  # ended
            done = True
            status = "completed"
            if not isinstance(full_text, str) or not full_text:
                full_text = None
        session.append(
            session_id,
            key=key,
            kind=kind,
            delta=delta,
            text=full_text,
            role="assistant",
            status=status,
            ts=ts,
            done=done,
        )
        return

    # Tool lifecycle events.
    call_id = str(
        data.get("id")
        or data.get("callID")
        or data.get("callId")
        or data.get("partID")
        or ""
    ).strip()
    if not call_id:
        return
    tool_names = state.setdefault("tool_names", {}) if state is not None else {}
    supplied_name = str(data.get("name") or data.get("tool") or "").strip()
    previous_name = tool_names.get(call_id)
    if supplied_name:
        tool_names[call_id] = supplied_name
    name = supplied_name or previous_name or ""

    status_map = {
        "session.tool.called": "running",
        "session.tool.input.started": "running",
        "session.tool.input.delta": "running",
        "session.tool.input.ended": "running",
        "session.tool.progress": "running",
        "session.tool.success": "completed",
        "session.tool.failed": "error",
    }
    status = status_map.get(etype, "running")
    done = etype in ("session.tool.success", "session.tool.failed")

    hint = ""
    if etype == "session.tool.called":
        hint = _input_hint(data.get("input"))
    elif etype == "session.tool.input.ended":
        hint = _input_hint(data.get("text"))
    label = name or "tool"
    summary = f"{label}: {hint}" if hint else (
        label if supplied_name and not previous_name else None
    )

    output_text = _tool_output_text(data) if done else None
    session.append(
        session_id,
        key=f"tool:{call_id}",
        kind="tool",
        text=output_text,
        role="tool",
        summary=summary,
        tool=name or None,
        status=status,
        ts=ts,
        done=done,
    )


class OpenCodeLiveServer:
    """One loopback ``opencode serve`` process plus its run credentials."""

    def __init__(
        self,
        opencode_bin: str,
        *,
        cwd: Path,
        env: dict[str, str],
        log_dir: Path | None = None,
        ready_timeout: float = 10.0,
    ) -> None:
        self.opencode_bin = opencode_bin
        self.cwd = cwd
        self._base_env = dict(env or {})
        self.env = dict(self._base_env)
        self.log_dir = log_dir
        self.ready_timeout = ready_timeout
        self.url: str | None = None
        self.password: str | None = None
        self._proc: subprocess.Popen | None = None
        self._log_fh = None
        self._lock = threading.RLock()

    @property
    def running(self) -> bool:
        proc = self._proc
        return bool(proc is not None and proc.poll() is None)

    @property
    def proc(self) -> subprocess.Popen | None:
        """The server process handle (for the bridge's force-stop registry)."""
        return self._proc

    def start(self) -> bool:
        """Spawn the server and wait for ``/api/info``; never raises."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            try:
                port = free_loopback_port()
            except OSError:
                log.warning("OpenCode live: could not reserve a loopback port")
                return False
            password = secrets.token_urlsafe(24)
            url = f"http://127.0.0.1:{port}"
            env = {**self._base_env, "OPENCODE_PASSWORD": password}
            cmd = [
                self.opencode_bin,
                "serve",
                "--hostname",
                "127.0.0.1",
                "--port",
                str(port),
            ]
            try:
                if self.log_dir is not None:
                    try:
                        self.log_dir.mkdir(parents=True, exist_ok=True)
                        self._log_fh = open(
                            self.log_dir / "opencode-serve.log", "ab"
                        )
                    except OSError:
                        self._log_fh = None
                stdout = self._log_fh if self._log_fh is not None else subprocess.DEVNULL
                proc = subprocess.Popen(
                    cmd,
                    cwd=self.cwd,
                    env=cwd_env(env, self.cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except (OSError, ValueError) as exc:
                log.warning(
                    "OpenCode live: server failed to start (%s); falling back to --standalone",
                    exc,
                )
                self._close_log()
                return False

            self._proc = proc
            self.password = password
            self.env = env
            self.url = url
        if self._wait_ready():
            log.info("OpenCode live: server ready at %s", url)
            return True
        log.warning(
            "OpenCode live: server did not become ready; falling back to --standalone"
        )
        self.stop()
        return False

    def _wait_ready(self) -> bool:
        password = self.password
        url = self.url
        if not password or not url:
            return False
        deadline = time.monotonic() + max(0.0, float(self.ready_timeout))
        headers = {"Authorization": basic_auth_header(password)}
        while time.monotonic() < deadline:
            proc = self._proc
            if proc is not None and proc.poll() is not None:
                return False
            try:
                request = urllib.request.Request(f"{url}/api/info", headers=headers)
                with urllib.request.urlopen(request, timeout=1.0) as response:
                    if int(getattr(response, "status", 200)) == 200:
                        return True
            except (urllib.error.URLError, OSError, ValueError):
                pass
            time.sleep(0.15)
        return False

    def stop(self) -> None:
        """Kill the server process group and forget its credentials."""
        with self._lock:
            proc = self._proc
            self._proc = None
            self.password = None
            self.url = None
            self.env = dict(self._base_env)
        if proc is not None:
            if proc.poll() is None:
                try:
                    kill_proc_group(proc)
                except Exception:  # noqa: BLE001 - shutdown must never raise
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        self._close_log()

    def _close_log(self) -> None:
        fh = self._log_fh
        self._log_fh = None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass

    def __enter__(self) -> "OpenCodeLiveServer":
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()


class OpenCodeLiveStream:
    """Background SSE reader that feeds :func:`dispatch_event`."""

    def __init__(
        self,
        url: str | None,
        password: str | None,
        *,
        task_id: str | None = None,
        store: LiveTranscriptStore | None = None,
        read_timeout: float = 15.0,
        retry_delay: float = 0.5,
    ) -> None:
        self.url = (url or "").rstrip("/")
        self.password = password or ""
        self.task_id = task_id
        self.read_timeout = read_timeout
        self.retry_delay = retry_delay
        self.state: dict = {
            "store": store or STORE,
            "task_id": task_id,
            "tool_names": {},
            "sessions": set(),
            # Guards ``sessions`` between the SSE reader thread and the run
            # loop iterating it during cleanup.
            "lock": threading.Lock(),
        }
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def sessions(self) -> set[str]:
        """A consistent copy of the touched session ids (thread-safe)."""
        lock = self.state.get("lock")
        sessions = self.state.get("sessions") or ()
        if lock is None:
            return set(sessions)
        with lock:
            return set(sessions)

    def track(self, session_id: str | None) -> None:
        """Remember a session id discovered outside the event stream."""
        sid = str(session_id or "").strip()
        if not sid:
            return
        sessions = self.state.setdefault("sessions", set())
        lock = self.state.get("lock")
        if lock is None:
            sessions.add(sid)
        else:
            with lock:
                sessions.add(sid)

    def start(self) -> None:
        if not self.url or not self.password:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run,
            name="opencode-live-sse",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def _event_url(self) -> str:
        return f"{self.url}/api/event?types={','.join(SSE_EVENT_TYPES)}"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": basic_auth_header(self.password),
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
        }

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._read_stream()
            except Exception:  # noqa: BLE001 - stream errors must never kill a run
                log.debug("OpenCode live: SSE stream disconnected", exc_info=True)
            if self._stop.wait(self.retry_delay):
                break

    def _read_stream(self) -> None:
        request = urllib.request.Request(self._event_url(), headers=self._headers())
        with urllib.request.urlopen(request, timeout=self.read_timeout) as response:
            for raw in response:
                if self._stop.is_set():
                    return
                event = parse_sse_line(raw)
                if event is not None:
                    self.handle_event(event)

    def handle_event(self, event: dict) -> None:
        dispatch_event(event, task_id=self.task_id, state=self.state)


def end_live_sessions(
    session_ids,
    *,
    store: LiveTranscriptStore | None = None,
    linger: float = 30.0,
) -> None:
    """Finish every touched session, tolerating unknown/duplicate ids."""
    target = store or STORE
    for session_id in list(session_ids or ()):
        sid = str(session_id or "").strip()
        if not sid:
            continue
        try:
            target.end(sid, linger=linger)
        except Exception:  # noqa: BLE001 - cleanup must never mask a run result
            log.debug("OpenCode live: could not end session %s", sid, exc_info=True)


__all__ = [
    "BASIC_AUTH_USER",
    "OpenCodeLiveServer",
    "OpenCodeLiveStream",
    "SSE_EVENT_TYPES",
    "basic_auth_header",
    "dispatch_event",
    "end_live_sessions",
    "free_loopback_port",
    "parse_sse_line",
]
