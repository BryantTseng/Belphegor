#!/usr/bin/env python3
"""Pin the Python live-transcript and SSE-frame contract for the Rust port.

Two independent fixtures are captured:

1. ``transcript_stream_events`` — deterministic fake subscriptions over
   ``belphegor.web.server.transcript_stream_events``: raw snapshot frame,
   entry frames, ignored malformed/unknown events, ``: ping`` comments,
   terminal ``done`` and the unknown-session fallback (snapshot + done).
   Frames are captured as the exact UTF-8 strings the generator yields.
2. ``LiveTranscriptStore`` — a fresh store (seq starts at ``10**12``) driven
   through begin/append(delta, text, upsert, replace, done)/finish/snapshot,
   including the post-finish late append and late subscriber ``done``.  Only
   ``ts`` values are masked with ``"<ts>"``; every key and other value is exact.

Python frames use ``json.dumps(data, separators=(",", ":"), default=str)``
(default ``ensure_ascii=True``, so non-ASCII becomes ``\\uXXXX``); the Rust
serializer must match that exactly.

    python3 tools/parity/transcript_parity.py            # (re)capture fixture
    python3 tools/parity/transcript_parity.py --check    # verify fixture
    python3 tools/parity/transcript_parity.py --capture  # explicit capture

Exit codes: 0 clean, 1 fixture mismatch.
"""

from __future__ import annotations

import argparse
import json
import queue
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from belphegor import live_transcript  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402

FIXTURE = ROOT / "rust" / "tests" / "fixtures" / "transcript_parity.json"

LIVE_SESSION = "sess-live"
PING_INTERVAL = 0.01
FIXED_TS = "2026-01-01T00:00:00.000Z"

SNAPSHOT = {
    "node_id": LIVE_SESSION,
    "entries": [
        {
            "seq": 1_000_000_000_000,
            "key": "text-1",
            "ts": FIXED_TS,
            "role": "assistant",
            "kind": "text",
            "text": "Hello ✓\nworld",
            "summary": None,
            "tool": None,
            "status": None,
            "done": False,
            "live": True,
        }
    ],
    "live": True,
}

EVENTS = [
    {"type": "entry", "entry": SNAPSHOT["entries"][0]},
    "ignored non-dict event",
    {
        "type": "entry",
        "entry": {
            "seq": 1_000_000_000_001,
            "key": "tool-1",
            "ts": FIXED_TS,
            "role": "assistant",
            "kind": "tool",
            "text": "café ✓ \"quoted\"\nline2",
            "summary": "ls -la",
            "tool": "bash",
            "status": "running",
            "done": True,
            "live": True,
        },
    },
    {"type": "unknown_type", "ignored": True},
    {"type": "done"},
]


class FakeSubscription:
    """Queue stand-in: scripted values, ``{"ping": true}`` raises ``Empty``."""

    def __init__(self, script: list[dict]):
        self.script = list(script)

    def get(self, timeout=None):
        if not self.script:
            raise queue.Empty
        item = self.script.pop(0)
        if item.get("ping"):
            raise queue.Empty
        return item["event"]


class FakeStore:
    """Only the ``subscribe``/``unsubscribe`` surface the stream touches."""

    def __init__(self, node_id: str, script: list[dict], *, known: bool):
        self.node_id = node_id
        self.script = script
        self.known = known
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []

    def subscribe(self, node_id: str):
        self.subscribed.append(node_id)
        if not self.known or node_id != self.node_id:
            return None
        return FakeSubscription(self.script)

    def unsubscribe(self, node_id: str, _subscription) -> None:
        self.unsubscribed.append(node_id)


def mask_ts(value, key: str = ""):
    if isinstance(value, dict):
        return {name: mask_ts(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [mask_ts(item) for item in value]
    if key == "ts" and value is not None:
        return "<ts>"
    return value


def frame_text(frame: bytes) -> str:
    return frame.decode("utf-8")


def stream_case(
    name: str,
    node_id: str,
    events: list,
    ping_before_event: list[int],
    *,
    known: bool = True,
) -> dict:
    """Drive ``transcript_stream_events`` and capture the exact frames."""
    script: list[dict] = []
    pings = set(ping_before_event)
    for index, event in enumerate(events):
        if index in pings:
            script.append({"ping": True})
        script.append({"event": event})
    store = FakeStore(node_id, script, known=known)
    frames = [
        frame_text(frame)
        for frame in web_server.transcript_stream_events(
            store, node_id, SNAPSHOT, ping_interval=PING_INTERVAL
        )
    ]
    return {
        "name": name,
        "node_id": node_id,
        "ping_interval": PING_INTERVAL,
        "snapshot": SNAPSHOT,
        "events": events,
        "ping_before_event": ping_before_event,
        "expected_frames": frames,
        "subscribed": store.subscribed,
        "unsubscribed": store.unsubscribed,
        "known_session": known,
    }


def drain(events: queue.Queue) -> list[dict]:
    out = []
    while True:
        try:
            out.append(events.get_nowait())
        except queue.Empty:
            return out


def store_contract() -> dict:
    """Drive a fresh live store and capture its normalized contract."""
    store = live_transcript.LiveTranscriptStore()
    session = store.begin(
        LIVE_SESSION, card_id="card-1", agent="opencode"
    )
    begin = {
        "session_id": session.session_id,
        "node_id": session.node_id,
        "card_id": session.card_id,
        "agent": session.agent,
    }
    early: queue.Queue = store.subscribe(LIVE_SESSION)
    assert early is not None

    steps: list[dict] = []

    def record(name: str, op: str, args: dict) -> None:
        steps.append({"name": name, "op": op, "args": args})

    def append(name: str, **args) -> dict:
        record(name, "append", args)
        entry = session.append(LIVE_SESSION, **args).as_dict()
        entry = mask_ts(entry)
        steps[-1]["expected_entry"] = entry
        return entry

    reasoning_1 = append(
        "reasoning_delta",
        key="reasoning-1",
        kind="reasoning",
        delta="Think ",
        ts=FIXED_TS,
    )
    reasoning_2 = append(
        "reasoning_upsert",
        key="reasoning-1",
        kind="reasoning",
        delta="hard",
    )
    assert reasoning_2["seq"] == reasoning_1["seq"]
    assert reasoning_2["text"] == "Think hard"

    append(
        "text_new",
        key="text-1",
        kind="text",
        text="Hello ✓\nworld",
        ts=FIXED_TS,
    )
    append(
        "tool_new",
        key="tool-1",
        kind="tool",
        tool="bash",
        status="running",
        summary="ls -la",
        ts=FIXED_TS,
    )
    replaced = append(
        "text_replace",
        key="text-1",
        kind="text",
        delta="Replaced",
        replace=True,
        ts=FIXED_TS,
    )
    assert replaced["text"] == "Replaced"
    assert replaced["seq"] == 1_000_000_000_001

    tool_done = append(
        "tool_done",
        key="tool-1",
        kind="tool",
        text="ok",
        status="complete",
        done=True,
        ts=FIXED_TS,
    )
    assert tool_done["summary"] == "ls -la"

    snapshot_before = mask_ts(session.snapshot())
    is_live_before = session.is_live()
    record("snapshot_before_finish", "snapshot", {})
    session.finish()
    record("finish", "finish", {})
    finish_step = steps[-1]
    is_live_after = session.is_live()
    snapshot_after = mask_ts(session.snapshot())
    session.finish()  # idempotent: must not broadcast a second done
    record("finish_again", "finish", {})

    late = append(
        "late_append_after_finish",
        key="late-1",
        kind="text",
        delta="after finish",
    )
    assert late["done"] is True
    snapshot_final = mask_ts(session.snapshot())

    late_queue: queue.Queue = store.subscribe(LIVE_SESSION)
    assert late_queue is not None
    late_events = mask_ts(drain(late_queue))
    early_events = mask_ts(drain(early))
    store.unsubscribe(LIVE_SESSION, early)
    store.unsubscribe(LIVE_SESSION, late_queue)

    entry_events = [event for event in early_events if event["type"] == "entry"]
    done_events = [event for event in early_events if event["type"] == "done"]
    assert len(entry_events) == 7, entry_events
    assert len(done_events) == 1, done_events
    assert early_events[-2]["type"] == "done", early_events[-2]
    assert early_events[-1]["type"] == "entry", early_events[-1]
    assert late_events == [{"type": "done"}], late_events

    return {
        "description": (
            "Fresh LiveTranscriptStore contract: seq starts at 10**12, one seq "
            "per key, ts masked as <ts>."
        ),
        "seq_base": live_transcript.SEQ_BASE,
        "begin": begin,
        "steps": steps,
        "snapshot_before_finish": snapshot_before,
        "is_live_before_finish": is_live_before,
        "finish": finish_step,
        "snapshot_after_finish": snapshot_after,
        "is_live_after_finish": is_live_after,
        "late_append": steps[-1],
        "snapshot_final": snapshot_final,
        "early_subscriber_events": early_events,
        "late_subscriber_events": late_events,
        "second_finish_broadcast_done": False,
    }


def build_fixture() -> dict:
    live = stream_case(
        "live_entry_stream",
        LIVE_SESSION,
        EVENTS,
        [0, 2, 4],
    )
    assert "event: done\ndata: {\"done\":true}\n\n" in live["expected_frames"]
    assert ": ping\n\n" in live["expected_frames"]
    assert sum(frame.startswith("event: entry") for frame in live["expected_frames"]) == 2

    missing = stream_case(
        "unknown_session",
        "sess-missing",
        [],
        [],
        known=False,
    )
    assert missing["expected_frames"][-1] == "event: done\ndata: {\"done\":true}\n\n"
    assert missing["unsubscribed"] == []

    return {
        "description": (
            "Python belphegor.live_transcript + transcript_stream_events "
            "contract for the Rust port. SSE frames are exact UTF-8 strings."
        ),
        "sse_format": {
            "frame": "event: {event}\\ndata: {json}\\n\\n",
            "ping": ": ping\\n\\n",
            "json_dumps": {
                "separators": [",", ":"],
                "ensure_ascii": True,
                "default": "str",
            },
            "encoding": "utf-8",
        },
        "stream_cases": [live, missing],
        "store_contract": store_contract(),
    }


def diff(expected, actual, path: str = "$") -> list[str]:
    if type(expected) is not type(actual):
        return [f"{path}: {expected!r} != {actual!r}"]
    if isinstance(expected, dict):
        out: list[str] = []
        for key in expected:
            if key not in actual:
                out.append(f"{path}.{key}: missing")
            else:
                out.extend(diff(expected[key], actual[key], f"{path}.{key}"))
        for key in actual:
            if key not in expected:
                out.append(f"{path}.{key}: unexpected")
        return out[:20]
    if isinstance(expected, list):
        out = []
        if len(expected) != len(actual):
            out.append(f"{path}: length {len(expected)} != {len(actual)}")
        for index, (left, right) in enumerate(zip(expected, actual)):
            out.extend(diff(left, right, f"{path}[{index}]"))
        return out[:20]
    if expected != actual:
        return [f"{path}: {expected!r} != {actual!r}"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--capture", action="store_true", help="write the fixture")
    group.add_argument("--check", action="store_true", help="verify the fixture")
    args = parser.parse_args(argv)

    fixture = build_fixture()
    frames = sum(len(case["expected_frames"]) for case in fixture["stream_cases"])
    entries = len(fixture["store_contract"]["snapshot_final"])

    if args.check:
        if not FIXTURE.is_file():
            print(f"transcript parity: fixture missing: {FIXTURE}", file=sys.stderr)
            return 1
        expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
        problems = diff(expected, fixture)
        if problems:
            print("transcript parity: DIFF")
            for problem in problems:
                print(f"  {problem}")
            return 1
        print(
            f"transcript parity: OK ({frames} SSE frames, "
            f"{entries} store entries, {len(fixture['stream_cases'])} stream cases)"
        )
        return 0

    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(
        json.dumps(fixture, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(
        f"transcript parity: captured {FIXTURE.relative_to(ROOT)} "
        f"({frames} SSE frames, {entries} store entries)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
