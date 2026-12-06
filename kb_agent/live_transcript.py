"""In-memory live transcript store for streaming agent output.

The bridge persists finished transcripts in provider stores (OpenCode SQLite,
Claude/agy JSONL), but those only become readable *after* a turn is written.
This module keeps the in-flight reasoning/text/tool deltas in memory so the
board can render them text-by-text while the agent is still running.

The public surface is intentionally small:

- ``STORE`` — module-level :class:`LiveTranscriptStore` singleton.
- ``LiveSession.append`` — upsert one entry by stable ``key``.
- ``LiveTranscriptStore.snapshot`` — immutable list of entry dicts.
- ``LiveTranscriptStore.subscribe`` — a queue receiving ``entry``/``done``.

Live sequence numbers start at ``10**12`` so they always sort *after* the
rowids of the persisted provider transcripts, which lets the UI concatenate
live rows with historical ones without special cases.
"""

from __future__ import annotations

import itertools
import logging
import queue
import threading
from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime, timezone

log = logging.getLogger("bridge.live_transcript")

# Persistent provider stores use small rowids; live rows sort after them.
SEQ_BASE = 10**12

# Bounded subscriber queues: each append carries cumulative text, so an
# unbounded queue would grow quadratically when a client stalls. On overflow
# the oldest frame is dropped (the next snapshot refills state anyway).
SUBSCRIBER_QUEUE_MAX = 256


def _now_iso() -> str:
    return (
        datetime.now(tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


@dataclass
class LiveEntry:
    """One live transcript row. ``key`` is the stable upsert identity."""

    key: str
    seq: int
    kind: str
    role: str = "assistant"
    text: str = ""
    summary: str | None = None
    tool: str | None = None
    status: str | None = None
    ts: str | None = None
    done: bool = False

    def as_dict(self) -> dict:
        return {
            "seq": int(self.seq),
            "key": self.key,
            "ts": self.ts,
            "role": self.role,
            "kind": self.kind,
            "text": self.text,
            "summary": self.summary,
            "tool": self.tool,
            "status": self.status,
            "done": bool(self.done),
            "live": True,
        }


class LiveSession:
    """Thread-safe in-memory transcript for one provider session."""

    def __init__(
        self,
        store: "LiveTranscriptStore | None" = None,
        session_id: str = "",
        *,
        node_id: str | None = None,
        card_id: str | None = None,
        agent: str = "opencode",
    ) -> None:
        self.session_id = str(session_id or "")
        self.node_id = node_id or self.session_id
        self.card_id = card_id
        self.agent = agent
        self._store = store
        self._lock = threading.RLock()
        self._entries: dict[str, LiveEntry] = {}
        self._subscribers: list[queue.Queue] = []
        self._closed = False
        self._local_seq = itertools.count(SEQ_BASE)

    # -- lifecycle ---------------------------------------------------------

    def begin(
        self,
        session_id: str,
        *,
        node_id: str | None = None,
        card_id: str | None = None,
        agent: str = "opencode",
    ) -> "LiveSession":
        """Return this session, refreshing its metadata (idempotent)."""
        with self._lock:
            if session_id:
                self.session_id = str(session_id)
            if node_id:
                self.node_id = node_id
            if card_id is not None:
                self.card_id = card_id
            self.agent = agent or self.agent
        return self

    def _next_seq(self) -> int:
        if self._store is not None:
            return self._store._next_seq()
        return next(self._local_seq)

    # -- writes ------------------------------------------------------------

    def append(
        self,
        session_id: str,
        *,
        key: str,
        kind: str,
        delta: str = "",
        text: str | None = None,
        role: str = "assistant",
        summary: str | None = None,
        tool: str | None = None,
        status: str | None = None,
        ts: str | None = None,
        done: bool | None = None,
        replace: bool = False,
    ) -> LiveEntry:
        """Upsert one entry by ``key`` and broadcast it to subscribers.

        ``text`` sets the cumulative value outright; otherwise ``delta`` is
        appended to the previous text. ``replace=True`` discards the previous
        accumulated text before applying ``delta``.
        """
        identity = str(key or "")
        with self._lock:
            entry = self._entries.get(identity)
            if entry is None:
                entry = LiveEntry(
                    key=identity,
                    seq=self._next_seq(),
                    kind=str(kind or "text"),
                )
                self._entries[identity] = entry

            if replace:
                base = ""
            else:
                base = entry.text
            if text is not None:
                entry.text = str(text)
            else:
                entry.text = base + str(delta or "")
            if kind:
                entry.kind = str(kind)
            if role:
                entry.role = str(role)
            if summary is not None:
                entry.summary = summary
            if tool is not None:
                entry.tool = tool
            if status is not None:
                entry.status = status
            if ts is not None:
                entry.ts = ts
            elif entry.ts is None:
                entry.ts = _now_iso()
            if done is None:
                # A late event must not resurrect an already-finished row.
                done = self._closed
            entry.done = bool(done)

            self._broadcast_locked({"type": "entry", "entry": entry.as_dict()})
            return dataclass_replace(entry)

    def finish(self) -> None:
        """Mark the session done and notify subscribers exactly once."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for entry in self._entries.values():
                entry.done = True
            self._broadcast_locked({"type": "done"})

    def is_live(self) -> bool:
        with self._lock:
            return not self._closed

    # -- reads -------------------------------------------------------------

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [entry.as_dict() for entry in sorted(self._entries.values(), key=lambda e: e.seq)]

    # -- subscriptions -----------------------------------------------------

    def subscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q not in self._subscribers:
                self._subscribers.append(q)
            closed = self._closed
        if closed:
            # A subscriber that arrives after completion still learns it is done.
            self._put(q, {"type": "done"})

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    def clear_subscribers(self) -> None:
        """Drop every subscriber queue after a terminal ``done`` broadcast."""
        with self._lock:
            self._subscribers.clear()

    def _broadcast_locked(self, message: dict) -> None:
        for q in list(self._subscribers):
            self._put(q, message)

    @staticmethod
    def _put(q: queue.Queue, message: dict) -> None:
        try:
            q.put_nowait(message)
            return
        except queue.Full:
            pass
        except Exception:  # noqa: BLE001 - a dead subscriber must not break a run
            log.debug("dropping live transcript subscriber that stopped accepting")
            return
        # Bounded queue is full: drop the oldest frame and retry once so a
        # stalled client never blocks the provider's event thread.
        try:
            q.get_nowait()
        except Exception:  # noqa: BLE001 - already drained
            pass
        try:
            q.put_nowait(message)
        except Exception:  # noqa: BLE001 - still full/dead; drop this frame
            log.debug("dropping live transcript frame for a backed-up subscriber")


class LiveTranscriptStore:
    """Registry of live sessions plus their subscriber queues and linger timers."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, LiveSession] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._seq = itertools.count(SEQ_BASE)

    def _next_seq(self) -> int:
        with self._lock:
            return next(self._seq)

    def begin(
        self,
        session_id: str,
        *,
        node_id: str | None = None,
        card_id: str | None = None,
        agent: str = "opencode",
    ) -> LiveSession:
        sid = str(session_id or "")
        session = LiveSession(
            self,
            sid,
            node_id=node_id or sid,
            card_id=card_id,
            agent=agent,
        )
        with self._lock:
            previous = self._sessions.get(sid)
            timer = self._timers.pop(sid, None)
            self._sessions[sid] = session
        if timer is not None:
            timer.cancel()
        if previous is not None and previous is not session:
            # Superseded session: finish it so its SSE subscribers receive the
            # terminal ``done`` instead of silently re-targeting the new
            # session's queues, then release their references.
            previous.finish()
            previous.clear_subscribers()
        return session

    def get(self, session_id: str) -> LiveSession | None:
        with self._lock:
            return self._sessions.get(str(session_id or ""))

    def end(self, session_id: str, linger: float = 30.0) -> None:
        """Finish a session, then drop it after ``linger`` seconds.

        The snapshot keeps working during the linger window so a client that
        polls just after the run can still read the final entries.
        """
        sid = str(session_id or "")
        with self._lock:
            session = self._sessions.get(sid)
        if session is None:
            return
        session.finish()
        try:
            delay = float(linger)
        except (TypeError, ValueError):
            delay = 0.0
        if delay <= 0:
            self._remove(sid, session)
            return
        timer = threading.Timer(delay, self._remove, args=(sid, session))
        timer.daemon = True
        with self._lock:
            old = self._timers.pop(sid, None)
            self._timers[sid] = timer
        if old is not None:
            old.cancel()
        timer.start()

    def _remove(self, session_id: str, session: LiveSession) -> None:
        with self._lock:
            if self._sessions.get(session_id) is session:
                self._sessions.pop(session_id, None)
                self._timers.pop(session_id, None)
                return
            timer = self._timers.get(session_id)
            # Do not drop a still-pending timer for a newer session.
            if timer is not None and not timer.is_alive():
                self._timers.pop(session_id, None)

    def snapshot(self, session_id: str) -> list[dict]:
        session = self.get(session_id)
        return session.snapshot() if session is not None else []

    def subscribe(self, session_id: str) -> queue.Queue | None:
        session = self.get(session_id)
        if session is None:
            return None
        q: queue.Queue = queue.Queue(maxsize=SUBSCRIBER_QUEUE_MAX)
        session.subscribe(q)
        return q

    def unsubscribe(self, session_id: str, q: queue.Queue) -> None:
        session = self.get(session_id)
        if session is not None:
            session.unsubscribe(q)

    def is_live(self, session_id: str) -> bool:
        session = self.get(session_id)
        return bool(session is not None and session.is_live())


STORE = LiveTranscriptStore()


__all__ = [
    "LiveEntry",
    "LiveSession",
    "LiveTranscriptStore",
    "SEQ_BASE",
    "STORE",
    "SUBSCRIBER_QUEUE_MAX",
]
