"""Live transcript store: upsert, ordering, snapshots, subscriptions, linger."""

from __future__ import annotations

import queue
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from belphegor.live_transcript import (  # noqa: E402
    SEQ_BASE,
    STORE,
    SUBSCRIBER_QUEUE_MAX,
    LiveTranscriptStore,
)


ENTRY_KEYS = {
    "seq",
    "key",
    "ts",
    "role",
    "kind",
    "text",
    "summary",
    "tool",
    "status",
    "done",
    "live",
}


def drain(q: queue.Queue) -> list[dict]:
    out: list[dict] = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


class TestLiveTranscriptStore(unittest.TestCase):
    def setUp(self):
        self.store = LiveTranscriptStore()

    def test_singleton_exists(self):
        self.assertIsInstance(STORE, LiveTranscriptStore)

    def test_append_and_upsert_by_key(self):
        session = self.store.begin("ses_1", node_id="ses_1", card_id="card-1")
        first = session.append("ses_1", key="m1:0", kind="text", delta="Hel")
        second = session.append("ses_1", key="m1:0", kind="text", delta="lo")

        entries = self.store.snapshot("ses_1")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["text"], "Hello")
        self.assertEqual(entries[0]["key"], "m1:0")
        self.assertEqual(first.seq, second.seq)
        self.assertFalse(entries[0]["done"])
        self.assertTrue(entries[0]["live"])

    def test_entry_dict_contract(self):
        session = self.store.begin("ses_1")
        session.append("ses_1", key="m1:0", kind="reasoning", delta="think")
        entry = self.store.snapshot("ses_1")[0]
        self.assertEqual(set(entry), ENTRY_KEYS)
        self.assertEqual(entry["kind"], "reasoning")
        self.assertEqual(entry["role"], "assistant")
        self.assertIsNotNone(entry["ts"])
        self.assertTrue(entry["ts"].endswith("Z"))

    def test_distinct_keys_are_ordered_and_seq_above_persisted_rowids(self):
        session = self.store.begin("ses_1")
        a = session.append("ses_1", key="m1:0", kind="text", delta="first")
        b = session.append("ses_1", key="m1:1", kind="text", delta="second")
        c = session.append("ses_1", key="tool:call_1", kind="tool", tool="bash")

        entries = self.store.snapshot("ses_1")
        self.assertEqual([e["key"] for e in entries], ["m1:0", "m1:1", "tool:call_1"])
        self.assertEqual([e["seq"] for e in entries], sorted([e["seq"] for e in entries]))
        self.assertGreaterEqual(a.seq, SEQ_BASE)
        self.assertLess(a.seq, b.seq)
        self.assertLess(b.seq, c.seq)

    def test_explicit_text_and_replace(self):
        session = self.store.begin("ses_1")
        session.append("ses_1", key="m1:0", kind="text", delta="partial")
        session.append("ses_1", key="m1:0", kind="text", text="complete")
        self.assertEqual(self.store.snapshot("ses_1")[0]["text"], "complete")
        session.append("ses_1", key="m1:0", kind="text", delta="new", replace=True)
        self.assertEqual(self.store.snapshot("ses_1")[0]["text"], "new")

    def test_snapshot_is_immutable(self):
        session = self.store.begin("ses_1")
        session.append("ses_1", key="m1:0", kind="text", delta="safe")
        snap = self.store.snapshot("ses_1")
        snap[0]["text"] = "tampered"
        snap.append({"seq": 1})
        self.assertEqual(self.store.snapshot("ses_1")[0]["text"], "safe")
        self.assertEqual(len(self.store.snapshot("ses_1")), 1)

    def test_snapshot_of_unknown_session_is_empty(self):
        self.assertEqual(self.store.snapshot("ses_missing"), [])
        self.assertIsNone(self.store.subscribe("ses_missing"))
        self.assertFalse(self.store.is_live("ses_missing"))

    def test_subscribe_receives_entries_and_done(self):
        session = self.store.begin("ses_1")
        q = self.store.subscribe("ses_1")
        self.assertIsNotNone(q)
        session.append("ses_1", key="m1:0", kind="text", delta="Hi")
        session.finish()

        messages = drain(q)
        self.assertEqual(messages[0]["type"], "entry")
        self.assertEqual(messages[0]["entry"]["text"], "Hi")
        self.assertEqual(messages[-1], {"type": "done"})

    def test_unsubscribe_stops_delivery(self):
        session = self.store.begin("ses_1")
        q = self.store.subscribe("ses_1")
        self.store.unsubscribe("ses_1", q)
        session.append("ses_1", key="m1:0", kind="text", delta="ignored")
        self.assertEqual(drain(q), [])

    def test_end_marks_done_and_keeps_snapshot_during_linger(self):
        session = self.store.begin("ses_1")
        q = self.store.subscribe("ses_1")
        session.append("ses_1", key="m1:0", kind="text", delta="bye")
        self.assertTrue(self.store.is_live("ses_1"))

        self.store.end("ses_1", linger=0.2)

        self.assertFalse(self.store.is_live("ses_1"))
        self.assertTrue(self.store.snapshot("ses_1")[0]["done"])
        self.assertEqual(drain(q)[-1], {"type": "done"})

        # Still readable while lingering, then removed.
        deadline = time.monotonic() + 2.0
        while self.store.get("ses_1") is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(self.store.get("ses_1"))
        self.assertEqual(self.store.snapshot("ses_1"), [])
        self.assertFalse(self.store.is_live("ses_1"))

    def test_end_immediately_removes_with_zero_linger(self):
        self.store.begin("ses_1")
        self.store.end("ses_1", linger=0)
        self.assertEqual(self.store.snapshot("ses_1"), [])

    def test_subscribe_after_end_during_linger_gets_done(self):
        self.store.begin("ses_1")
        self.store.end("ses_1", linger=1.0)
        q = self.store.subscribe("ses_1")
        self.assertIsNotNone(q)
        self.assertEqual(drain(q)[0], {"type": "done"})
        self.store.end("ses_1", linger=0)  # clean up

    def test_finish_is_idempotent_for_done_message(self):
        session = self.store.begin("ses_1")
        q = self.store.subscribe("ses_1")
        session.finish()
        session.finish()
        done = [m for m in drain(q) if m.get("type") == "done"]
        self.assertEqual(len(done), 1)

    def test_begin_replaces_previous_session(self):
        old = self.store.begin("ses_1")
        old.append("ses_1", key="m1:0", kind="text", delta="old")
        new = self.store.begin("ses_1")
        self.assertIsNot(old, new)
        self.assertEqual(self.store.snapshot("ses_1"), [])
        self.assertTrue(self.store.is_live("ses_1"))

    def test_begin_finishes_superseded_session_and_notifies_subscribers(self):
        old = self.store.begin("ses_1")
        q = self.store.subscribe("ses_1")
        self.assertIsNotNone(q)
        old.append("ses_1", key="m1:0", kind="text", delta="old")
        drain(q)  # discard entry frames; only the terminal frame matters

        new = self.store.begin("ses_1")

        self.assertIsNot(old, new)
        self.assertFalse(old.is_live())
        self.assertEqual(drain(q), [{"type": "done"}])
        self.assertEqual(old._subscribers, [])  # cleaned up, not re-targeted

        # A late unsubscribe for the old queue must not disturb the new session.
        q_new = self.store.subscribe("ses_1")
        self.store.unsubscribe("ses_1", q)
        new.append("ses_1", key="m2:0", kind="text", delta="new")
        self.assertEqual([m["type"] for m in drain(q_new)], ["entry"])

    def test_subscriber_queue_is_bounded_and_drops_oldest(self):
        session = self.store.begin("ses_1")
        q = self.store.subscribe("ses_1")
        self.assertIsNotNone(q)
        self.assertEqual(q.maxsize, SUBSCRIBER_QUEUE_MAX)

        total = SUBSCRIBER_QUEUE_MAX + 20
        for index in range(total):
            session.append("ses_1", key=f"m:{index}", kind="text", delta=str(index))

        self.assertLessEqual(q.qsize(), SUBSCRIBER_QUEUE_MAX)
        messages = drain(q)
        self.assertEqual(len(messages), SUBSCRIBER_QUEUE_MAX)
        # The newest frame survives; the oldest frames were dropped.
        self.assertEqual(messages[-1]["entry"]["key"], f"m:{total - 1}")
        self.assertNotEqual(messages[0]["entry"]["key"], "m:0")


if __name__ == "__main__":
    unittest.main()
