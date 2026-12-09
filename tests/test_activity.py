"""Tests for live activity trees, transcripts, and OpenCode subagent detection."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from belphegor import activity  # noqa: E402
from providers.opencode import OpenCodeAgent  # noqa: E402


def _make_opencode_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                parent_id TEXT,
                title TEXT,
                agent TEXT,
                model TEXT,
                cost REAL DEFAULT 0 NOT NULL,
                tokens_input INTEGER DEFAULT 0 NOT NULL,
                tokens_output INTEGER DEFAULT 0 NOT NULL,
                tokens_reasoning INTEGER DEFAULT 0 NOT NULL,
                tokens_cache_read INTEGER DEFAULT 0 NOT NULL,
                tokens_cache_write INTEGER DEFAULT 0 NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                time_busy INTEGER,
                time_idle INTEGER,
                idle_outcome TEXT
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                type TEXT NOT NULL,
                seq INTEGER NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE session_part (
                message_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                type TEXT NOT NULL,
                call_id TEXT,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (message_id, ordinal)
            );
            CREATE TABLE account (id TEXT PRIMARY KEY, email TEXT, access_token TEXT);
            """
        )
        now = 1_700_000_000_000
        conn.execute(
            "INSERT INTO session_v2 (id, project_id, parent_id, title, agent, model, cost, "
            "tokens_input, tokens_output, tokens_cache_read, tokens_cache_write, "
            "time_created, time_updated, time_busy, time_idle, idle_outcome) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "ses_root",
                "proj",
                None,
                "Main task",
                None,
                '{"id":"deepseek-v4.1-flash","providerID":"opencode-go"}',
                0.25,
                100,
                20,
                300,
                4,
                now,
                now + 1000,
                now + 10,
                now + 900,
                "succeeded",
            ),
        )
        conn.execute(
            "INSERT INTO session_v2 (id, project_id, parent_id, title, agent, model, cost, "
            "tokens_input, tokens_output, tokens_cache_read, tokens_cache_write, "
            "time_created, time_updated, time_busy, time_idle, idle_outcome) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "ses_child",
                "proj",
                "ses_root",
                "Explore code",
                "explore",
                '{"id":"deepseek-v4.1-flash","providerID":"opencode-go"}',
                0.1,
                50,
                10,
                60,
                0,
                now + 100,
                now + 500,
                now + 200,
                None,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO account (id, email, access_token) VALUES ('a1','x@example.com','SEKRET_TOKEN')"
        )
        conn.execute(
            "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) "
            "VALUES (?,?,?,?,?,?,?)",
            ("msg_1", "ses_root", "assistant", 1, now + 200, now + 200, "{}"),
        )
        conn.execute(
            "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) "
            "VALUES (?,?,?,?,?,?,?)",
            ("msg_2", "ses_root", "assistant", 2, now + 300, now + 300, "{}"),
        )
        parts = [
            ("msg_1", "ses_root", 0, "text", None, now + 210, json.dumps({"type": "text", "text": "hello"})),
            ("msg_1", "ses_root", 1, "reasoning", None, now + 220, json.dumps({"type": "reasoning", "text": "thinking"})),
            (
                "msg_1",
                "ses_root",
                2,
                "tool",
                "call_1",
                now + 230,
                json.dumps(
                    {
                        "type": "tool",
                        "name": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "ls"},
                            "content": [{"type": "text", "text": "a\nb"}],
                        },
                    }
                ),
            ),
            ("msg_2", "ses_root", 0, "text", None, now + 310, json.dumps({"type": "text", "text": "done"})),
        ]
        for part in parts:
            conn.execute(
                "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, "
                "time_created, time_updated, data) VALUES (?,?,?,?,?,?,?,?)",
                (*part[:5], part[5], part[5], part[6]),
            )
        conn.commit()
    finally:
        conn.close()


class TestOpenCodeActivity(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "opencode.db"
        _make_opencode_db(self.db)
        self.patches = [
            mock.patch.object(activity, "_opencode_db_path", return_value=self.db),
            mock.patch.object(activity, "_active_jobs", return_value={}),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self._tmp.cleanup()

    def test_build_activity_tree_and_security(self):
        result = activity.build_activity("card-1", "ses_root", "opencode")
        self.assertEqual(result["card_id"], "card-1")
        self.assertTrue(result["available"])
        self.assertEqual(len(result["nodes"]), 2)
        root, child = result["nodes"]
        self.assertEqual(root["id"], "ses_root")
        self.assertEqual(root["kind"], "main")
        self.assertEqual(root["state"], "completed")
        self.assertEqual(root["model"], "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(root["tokens"], {"input": 100, "output": 20, "cache_read": 300, "cache_write": 4})
        self.assertEqual(root["cost_usd"], 0.25)
        self.assertTrue(root["has_transcript"])
        self.assertEqual(child["id"], "ses_child")
        self.assertEqual(child["parent_id"], "ses_root")
        self.assertEqual(child["kind"], "subagent")
        # No active job and no idle_outcome -> inactive child is "idle", not "running".
        self.assertEqual(child["state"], "idle")
        self.assertTrue(child["started_at"].endswith("Z"))
        self.assertNotIn("SEKRET_TOKEN", json.dumps(result))

    def test_build_activity_resumed_session_marks_running(self):
        with mock.patch.object(activity, "_active_jobs", return_value={"card-1": "run-now"}):
            result = activity.build_activity("card-1", "ses_root", "opencode", task_id="card-1")
        self.assertTrue(result["available"])
        root, child = result["nodes"]
        self.assertEqual(root["state"], "running")
        self.assertIsNone(root["ended_at"])
        # Child has time_idle=NULL; an active run means it is still live.
        self.assertEqual(child["state"], "running")
        self.assertIsNone(child["ended_at"])

    def test_build_activity_inactive_zombie_child_is_idle(self):
        # Child has time_idle=NULL and no idle_outcome, and the card has no
        # active job: the stale busy timestamp must not report "running".
        with mock.patch.object(activity, "_active_jobs", return_value={}):
            result = activity.build_activity("card-1", "ses_root", "opencode")
        child = result["nodes"][1]
        self.assertEqual(child["id"], "ses_child")
        self.assertEqual(child["state"], "idle")
        self.assertIsNone(child["ended_at"])

    def test_no_session_preserves_run_journal(self):
        runs = [{"run_id": "r1", "status": "succeeded", "session_id": None}]
        with mock.patch.object(activity.run_events, "list_runs", return_value=runs), mock.patch.object(
            activity, "_active_jobs", return_value={}
        ):
            result = activity.build_activity("card-x", None, "opencode", task_id="card-x")
        self.assertEqual(result["runs"], runs)
        self.assertFalse(result["available"])
        self.assertEqual(len(result["nodes"]), 1)
        root = result["nodes"][0]
        self.assertEqual(root["id"], "main")
        self.assertFalse(root["available"])
        self.assertEqual(root["state"], "unknown")

    def test_build_activity_provider_failure_degrades(self):
        with mock.patch.object(activity, "_opencode_db_path", return_value=self.tmp / "missing.db"):
            result = activity.build_activity("card-2", "ses_root", "opencode")
        self.assertFalse(result["available"])
        self.assertEqual(len(result["nodes"]), 1)
        root = result["nodes"][0]
        self.assertEqual(root["id"], "ses_root")
        self.assertFalse(root["has_transcript"])
        self.assertFalse(root["available"])

    def test_read_transcript_cursor_and_limit(self):
        page = activity.read_transcript("card-1", "ses_root", "opencode", after=0, limit=200)
        self.assertTrue(page["available"])
        self.assertEqual([e["kind"] for e in page["entries"]], ["text", "reasoning", "tool", "text"])
        self.assertEqual(page["entries"][2]["tool"], "bash")
        self.assertEqual(page["entries"][2]["status"], "completed")
        self.assertIn("a\nb", page["entries"][2]["text"])
        self.assertEqual(page["next_cursor"], page["entries"][-1]["seq"])
        self.assertTrue(page["done"])

        tail = activity.read_transcript("card-1", "ses_root", "opencode", after=2, limit=200)
        self.assertEqual([e["seq"] for e in tail["entries"]], [3, 4])

        empty = activity.read_transcript("card-1", "ses_root", "opencode", after=page["next_cursor"])
        self.assertEqual(empty["entries"], [])
        self.assertEqual(empty["next_cursor"], page["next_cursor"])

        one = activity.read_transcript("card-1", "ses_root", "opencode", after=0, limit=1)
        self.assertEqual(len(one["entries"]), 1)
        self.assertFalse(one["done"])

    def test_read_transcript_tail_returns_newest_entries_ascending(self):
        page = activity.read_transcript("card-1", "ses_root", "opencode", after=0, limit=2, tail=True)
        self.assertTrue(page["available"])
        self.assertEqual([e["seq"] for e in page["entries"]], [3, 4])
        self.assertEqual(page["next_cursor"], 4)
        self.assertTrue(page["done"])

    def test_read_transcript_tail_done_reflects_live_root(self):
        with mock.patch.object(activity, "_active_jobs", return_value={"card-1": "run-now"}):
            page = activity.read_transcript(
                "card-1", "ses_root", "opencode", limit=2, tail=True,
                task_id="card-1", session_id="ses_root",
            )
        self.assertEqual([e["seq"] for e in page["entries"]], [3, 4])
        self.assertFalse(page["done"])

    def test_read_transcript_rejects_bad_node_and_unknown_session(self):
        bad = activity.read_transcript("card-1", "../etc/passwd", "opencode")
        self.assertFalse(bad["available"])
        missing = activity.read_transcript("card-1", "ses_missing", "opencode")
        self.assertFalse(missing["available"])
        self.assertEqual(missing["entries"], [])

    def _set_session_times(self, session_id, *, time_busy, time_idle):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "UPDATE session_v2 SET time_busy = ?, time_idle = ? WHERE id = ?",
                (time_busy, time_idle, session_id),
            )
            conn.commit()
        finally:
            conn.close()

    def test_transcript_done_for_ended_child_during_active_run(self):
        now = 1_700_000_000_000
        # The child has already finished; the parent card job is still active.
        self._set_session_times("ses_child", time_busy=now + 200, time_idle=now + 800)
        with mock.patch.object(activity, "_active_jobs", return_value={"card-1": "run-now"}):
            page = activity.read_transcript(
                "card-1", "ses_child", "opencode", after=0, limit=200,
                task_id="card-1", session_id="ses_root",
            )
        self.assertTrue(page["available"])
        self.assertTrue(page["done"])
        self.assertFalse(page["entries"])

    def test_transcript_not_done_for_live_child_during_active_run(self):
        # Fixture child has time_idle=NULL, so it is still live.
        with mock.patch.object(activity, "_active_jobs", return_value={"card-1": "run-now"}):
            page = activity.read_transcript(
                "card-1", "ses_child", "opencode", after=0, limit=200,
                task_id="card-1", session_id="ses_root",
            )
        self.assertTrue(page["available"])
        self.assertFalse(page["done"])

    def test_transcript_not_done_for_root_with_stale_idle_during_active_run(self):
        # Root has stale time_busy/time_idle; while the job is active the root
        # is treated as live even after the final page.
        with mock.patch.object(activity, "_active_jobs", return_value={"card-1": "run-now"}):
            page = activity.read_transcript(
                "card-1", "ses_root", "opencode", after=10**9, limit=200,
                task_id="card-1", session_id="ses_root",
            )
        self.assertTrue(page["available"])
        self.assertEqual(page["entries"], [])
        self.assertFalse(page["done"])

    def test_in_place_part_update_is_returned_without_advancing_cursor(self):
        now = 1_700_000_000_000
        baseline = activity.read_transcript("card-1", "ses_root", "opencode")
        reasoning = next(e for e in baseline["entries"] if e["kind"] == "reasoning")
        self.assertEqual(reasoning["text"], "thinking")
        self.assertIsInstance(baseline["next_updated_at"], int)
        baseline_cursor = baseline["next_cursor"]

        new_updated = now + 220 + 1000
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "UPDATE session_part SET data = ?, time_updated = ? "
                "WHERE message_id = ? AND ordinal = ?",
                (
                    json.dumps({"type": "reasoning", "text": "thinking much more"}),
                    new_updated,
                    "msg_1",
                    1,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        updated = activity.read_transcript(
            "card-1",
            "ses_root",
            "opencode",
            after=baseline_cursor,
            updated_after=baseline["next_updated_at"],
        )
        self.assertTrue(updated["available"])
        by_seq = {e["seq"]: e for e in updated["entries"]}
        self.assertIn(reasoning["seq"], by_seq)
        self.assertEqual(by_seq[reasoning["seq"]]["text"], "thinking much more")
        self.assertEqual(updated["next_cursor"], baseline_cursor)
        self.assertGreaterEqual(updated["next_updated_at"], new_updated)
        seqs = [e["seq"] for e in updated["entries"]]
        self.assertEqual(len(seqs), len(set(seqs)))

        # Without updated_after, the old forward-only behavior still holds.
        legacy = activity.read_transcript(
            "card-1", "ses_root", "opencode", after=baseline_cursor
        )
        self.assertEqual(legacy["entries"], [])
        self.assertEqual(legacy["next_cursor"], baseline_cursor)

        tail = activity.read_transcript("card-1", "ses_root", "opencode", tail=True)
        self.assertIsInstance(tail["next_updated_at"], int)

    def test_read_transcript_completion_for_ended_session(self):
        # Ended session (no active job): paged reads must eventually settle on
        # done=True instead of re-deriving "running" from stale busy/idle times.
        cursor = 0
        pages = 0
        first = None
        last = None
        while pages < 20:
            page = activity.read_transcript("card-1", "ses_root", "opencode", after=cursor, limit=1)
            self.assertTrue(page["available"])
            if first is None:
                first = page
            last = page
            pages += 1
            if page["done"]:
                break
            self.assertGreater(page["next_cursor"], cursor)
            cursor = page["next_cursor"]
        self.assertFalse(first["done"])
        self.assertGreater(first["next_cursor"], 0)
        self.assertTrue(last["done"])


class TestFallbackTranscripts(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_claude_main_and_subagent_nodes(self):
        main = self.tmp / "ses_claude.jsonl"
        main.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": "2026-01-01T00:00:00Z",
                            "message": {"role": "user", "content": [{"type": "text", "text": "Do work"}]},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "timestamp": "2026-01-01T00:00:01Z",
                            "message": {
                                "role": "assistant",
                                "model": "claude-sonnet",
                                "usage": {"input_tokens": 10, "output_tokens": 5},
                                "content": [
                                    {"type": "text", "text": "Working"},
                                    {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}},
                                ],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        sub = self.tmp / "agent-abc123.jsonl"
        sub.write_text(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-01-01T00:00:02Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "Explore repo"}]},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(activity, "_claude_main_files", return_value=[main]), mock.patch.object(
            activity, "_claude_subagent_files", return_value=[sub]
        ), mock.patch.object(activity, "_active_jobs", return_value={}):
            result = activity.build_activity("card-c", "ses_claude", "claude")
            self.assertTrue(result["available"])
            self.assertEqual({n["id"] for n in result["nodes"]}, {"ses_claude", "agent-abc123"})
            page = activity.read_transcript("card-c", "ses_claude", "claude")
            self.assertTrue(page["available"])
            self.assertEqual([e["kind"] for e in page["entries"]], ["text", "text", "tool"])
            self.assertEqual(page["entries"][2]["tool"], "Read")

    def test_claude_cursor_keeps_remaining_blocks_on_the_same_line(self):
        main = self.tmp / "ses_cursor.jsonl"
        main.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": "2026-01-01T00:00:00Z",
                            "message": {"role": "user", "content": [{"type": "text", "text": "Go"}]},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "timestamp": "2026-01-01T00:00:01Z",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "text", "text": "first"},
                                    {"type": "text", "text": "second"},
                                ],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(activity, "_claude_main_files", return_value=[main]), mock.patch.object(
            activity, "_active_jobs", return_value={}
        ):
            page = activity.read_transcript(
                "card-c", "ses_cursor", "claude", after=2000, session_id="ses_cursor"
            )
        self.assertTrue(page["available"])
        self.assertEqual([e["text"] for e in page["entries"]], ["second"])

    def test_agy_cursor_keeps_tool_calls_on_the_same_line(self):
        transcript = self.tmp / "transcript_cursor.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps({"type": "USER_REQUEST", "content": "go"}),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": "working",
                            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(activity, "_agy_transcript", return_value=transcript):
            page = activity.read_transcript("card-a", "conv", "agy", after=2000)
        self.assertTrue(page["available"])
        self.assertEqual([(e["kind"], e["tool"]) for e in page["entries"]], [("tool", "run_command")])

    def test_claude_subagent_transcript_uses_card_session(self):
        sub = self.tmp / "agent-x.jsonl"
        sub.write_text(
            json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": [{"type": "text", "text": "Explore"}]},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        calls = []

        def fake_subs(session_id, task_id=None):
            calls.append((session_id, task_id))
            return [sub]

        with mock.patch.object(activity, "_claude_main_files", return_value=[]), mock.patch.object(
            activity, "_claude_subagent_files", side_effect=fake_subs
        ), mock.patch.object(
            activity.run_events, "list_runs", return_value=[{"session_id": "ses_parent"}]
        ), mock.patch.object(
            activity, "_active_jobs", return_value={}
        ):
            page = activity.read_transcript("card-c", "agent-x", "claude", task_id="card-c")

        self.assertTrue(page["available"])
        self.assertIn(("ses_parent", "card-c"), calls)

    def test_claude_tail_returns_newest_entries(self):
        main = self.tmp / "ses_tail.jsonl"
        main.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": "2026-01-01T00:00:00Z",
                            "message": {"role": "user", "content": [{"type": "text", "text": "Go"}]},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "timestamp": "2026-01-01T00:00:01Z",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "text", "text": "first"},
                                    {"type": "text", "text": "second"},
                                    {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}},
                                ],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(activity, "_claude_main_files", return_value=[main]), mock.patch.object(
            activity, "_active_jobs", return_value={}
        ):
            page = activity.read_transcript(
                "card-c", "ses_tail", "claude", after=0, limit=2, tail=True, session_id="ses_tail"
            )
        self.assertTrue(page["available"])
        self.assertEqual([e["seq"] for e in page["entries"]], [2001, 2002])
        self.assertEqual(page["next_cursor"], 2002)
        self.assertTrue(page["done"])

    def test_claude_tail_not_done_while_job_active(self):
        main = self.tmp / "ses_tail_active.jsonl"
        main.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-01-01T00:00:01Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}]},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(activity, "_claude_main_files", return_value=[main]), mock.patch.object(
            activity, "_active_jobs", return_value={"card-c": "run-now"}
        ):
            page = activity.read_transcript(
                "card-c", "ses_tail_active", "claude", limit=2, tail=True,
                task_id="card-c", session_id="ses_tail_active",
            )
        self.assertEqual([e["text"] for e in page["entries"]], ["working"])
        self.assertFalse(page["done"])

    def test_agy_tail_returns_newest_entries(self):
        transcript = self.tmp / "transcript_tail.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps({"type": "USER_REQUEST", "content": "go"}),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": "working",
                            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(activity, "_agy_transcript", return_value=transcript):
            page = activity.read_transcript("card-a", "conv", "agy", after=0, limit=2, tail=True)
        self.assertTrue(page["available"])
        self.assertEqual([(e["seq"], e["kind"], e["tool"]) for e in page["entries"]], [
            (2000, "text", None),
            (2001, "tool", "run_command"),
        ])
        self.assertEqual(page["next_cursor"], 2001)
        self.assertTrue(page["done"])

    def test_agy_root_and_child_nodes(self):
        transcript = self.tmp / "transcript.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps({"type": "USER_REQUEST", "content": "do it"}),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini",
                            "content": "working",
                            "input_tokens": 7,
                            "output_tokens": 3,
                            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(activity, "_agy_transcript", return_value=transcript), mock.patch.object(
            activity, "_agy_discovered_children", return_value=[{"id": "conv-child", "name": "worker"}]
        ), mock.patch.object(activity, "_active_jobs", return_value={}):
            result = activity.build_activity("card-a", "conv", "agy")
            self.assertEqual(len(result["nodes"]), 2)
            self.assertEqual(result["nodes"][1]["parent_id"], "conv")
            page = activity.read_transcript("card-a", "conv", "agy")
            self.assertTrue(page["available"])
            self.assertEqual([e["kind"] for e in page["entries"]], ["text", "text", "tool"])


class TestRunAttribution(unittest.TestCase):
    """Subagent activity nodes are attributed to the run that spawned them."""

    BASE = 1_700_000_000.0  # 2023-11-14T22:13:20Z

    def _iso(self, ts):
        return activity._iso(ts)

    def _run(self, run_id, started_ts, ended_ts=None, *, status="succeeded", interrupted=False,
             interrupt_reason=None, stalled=False):
        return {
            "run_id": run_id,
            "status": status,
            "started_ts": started_ts,
            "ended_ts": ended_ts,
            "started_at": activity._iso(started_ts),
            "ended_at": activity._iso(ended_ts) if ended_ts is not None else None,
            "interrupted": interrupted,
            "interrupt_reason": interrupt_reason,
            "stalled": stalled,
        }

    def _node(
        self,
        node_id,
        *,
        parent_id="ses_root",
        kind="subagent",
        started_at=None,
        ended_at=None,
        state="completed",
    ):
        return {
            "id": node_id,
            "parent_id": parent_id,
            "name": node_id,
            "kind": kind,
            "state": state,
            "model": None,
            "started_at": started_at,
            "ended_at": ended_at,
            "tokens": {},
            "cost_usd": None,
            "has_transcript": True,
            "available": True,
        }

    def _root(self, started_at=None):
        return self._node("ses_root", parent_id=None, kind="main", started_at=started_at)

    def _build(self, nodes, runs, *, task_id="card-1", active=None):
        with mock.patch.object(activity, "_oc_build", return_value=(nodes, True)), mock.patch.object(
            activity.run_events, "list_runs", return_value=runs
        ), mock.patch.object(activity, "_active_jobs", return_value=active or {}):
            return activity.build_activity("card-1", "ses_root", "opencode", task_id=task_id)

    def _by_id(self, result):
        return {node["id"]: node for node in result["nodes"]}

    def test_maps_children_to_separate_runs(self):
        base = self.BASE
        runs = [
            self._run("run-2", base + 1000, base + 2000),
            self._run("run-1", base, base + 900),
        ]
        nodes = [
            self._root(self._iso(base + 50)),
            self._node("child-1", started_at=self._iso(base + 100)),
            self._node("child-2", started_at=self._iso(base + 1500)),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        self.assertEqual(by_id["child-1"]["run_id"], "run-1")
        self.assertEqual(by_id["child-2"]["run_id"], "run-2")

    def test_unfinished_run_clamped_to_next_start(self):
        base = self.BASE
        runs = [self._run("run-2", base + 1000), self._run("run-1", base)]
        nodes = [
            self._root(),
            self._node("child-1", started_at=self._iso(base + 500)),
            self._node("child-2", started_at=self._iso(base + 1200)),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        # run-1 has no end timestamp, but must stop at run-2's start.
        self.assertEqual(by_id["child-1"]["run_id"], "run-1")
        self.assertEqual(by_id["child-2"]["run_id"], "run-2")

    def test_finished_run_end_bound_is_honored(self):
        base = self.BASE
        # A single finished run must reject anything after its recorded end;
        # dropping the ``ended`` check would wrongly attribute the late child.
        runs = [self._run("run-1", base, base + 600)]
        nodes = [
            self._root(),
            self._node("inside", started_at=self._iso(base + 500)),
            self._node("after", started_at=self._iso(base + 700)),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        self.assertEqual(by_id["inside"]["run_id"], "run-1")
        self.assertIsNone(by_id["after"]["run_id"])

    def test_journal_start_slack(self):
        base = self.BASE
        runs = [self._run("run-1", base + 100, base + 300)]
        nodes = [
            self._root(),
            self._node("near", started_at=self._iso(base + 96)),
            self._node("too-early", started_at=self._iso(base + 94)),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        self.assertEqual(by_id["near"]["run_id"], "run-1")
        self.assertIsNone(by_id["too-early"]["run_id"])

    def test_pre_journal_gap_and_missing_are_none(self):
        base = self.BASE
        runs = [
            self._run("run-1", base, base + 100),
            self._run("run-2", base + 500, base + 600),
        ]
        nodes = [
            self._root(),
            self._node("pre", started_at=self._iso(base - 50)),
            self._node("gap", started_at=self._iso(base + 300)),
            self._node("missing"),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        self.assertIsNone(by_id["pre"]["run_id"])
        self.assertIsNone(by_id["gap"]["run_id"])
        self.assertIsNone(by_id["missing"]["run_id"])

    def test_root_is_always_none_regardless_of_order(self):
        base = self.BASE
        runs = [self._run("run-1", base, base + 1000)]
        nodes = [
            # Non-root first: root detection must not depend on node order.
            self._node("child", started_at=self._iso(base + 100)),
            self._node("main-node", parent_id="parent-x", kind="main", started_at=self._iso(base + 100)),
            self._node("parentless", parent_id=None, kind="subagent", started_at=self._iso(base + 100)),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        self.assertIsNone(by_id["main-node"]["run_id"])
        self.assertIsNone(by_id["parentless"]["run_id"])
        self.assertEqual(by_id["child"]["run_id"], "run-1")

    def test_no_journal_leaves_non_root_none(self):
        nodes = [self._root(), self._node("child", started_at=self._iso(self.BASE + 10))]
        by_id = self._by_id(self._build(nodes, []))
        self.assertIsNone(by_id["ses_root"]["run_id"])
        self.assertIsNone(by_id["child"]["run_id"])

    def test_falls_back_to_ended_at(self):
        base = self.BASE
        runs = [self._run("run-1", base, base + 200)]
        nodes = [
            self._root(),
            self._node("child", started_at=None, ended_at=self._iso(base + 150)),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        self.assertEqual(by_id["child"]["run_id"], "run-1")

    def test_overlapping_windows_use_later_start(self):
        base = self.BASE
        runs = [
            self._run("run-2", base + 100, base + 200),
            self._run("run-1", base, base + 1000),
        ]
        nodes = [
            self._root(),
            self._node("overlap", started_at=self._iso(base + 150)),
            self._node("only-run-1", started_at=self._iso(base + 500)),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        # A node inside both windows belongs to the later-started run.
        self.assertEqual(by_id["overlap"]["run_id"], "run-2")
        self.assertEqual(by_id["only-run-1"]["run_id"], "run-1")

    def test_malformed_timestamps_are_tolerated(self):
        base = self.BASE
        runs = [
            {"run_id": "bad-run", "started_ts": "not-a-number", "ended_ts": None},
            self._run("run-1", base, base + 1000),
        ]
        nodes = [
            self._root(),
            self._node("garbage", started_at="not-a-date"),
            self._node("valid", started_at=self._iso(base + 10)),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        self.assertIsNone(by_id["garbage"]["run_id"])
        self.assertEqual(by_id["valid"]["run_id"], "run-1")

    def test_epoch_parser_variants(self):
        self.assertEqual(activity._epoch("2023-11-14T22:13:20Z"), self.BASE)
        self.assertEqual(activity._epoch("2023-11-15T00:13:20+02:00"), self.BASE)
        self.assertEqual(activity._epoch("2023-11-14T22:13:20"), self.BASE)
        self.assertAlmostEqual(activity._epoch(int(self.BASE * 1000)), self.BASE)
        self.assertIsNone(activity._epoch("nope"))
        self.assertIsNone(activity._epoch(None))

    def test_empty_root_has_run_id_none(self):
        runs = [self._run("run-1", self.BASE, self.BASE + 10)]
        with mock.patch.object(activity, "_oc_build", return_value=([], False)), mock.patch.object(
            activity.run_events, "list_runs", return_value=runs
        ), mock.patch.object(activity, "_active_jobs", return_value={}):
            result = activity.build_activity("card-1", "ses_root", "opencode", task_id="card-1")
        self.assertEqual(len(result["nodes"]), 1)
        self.assertIsNone(result["nodes"][0]["run_id"])
        self.assertFalse(result["nodes"][0]["available"])

    def test_run_summary_fields_pass_through_untouched(self):
        # ``activity.build_activity`` is a passthrough for the run journal: the
        # new labelling fields must survive unchanged for the frontend.
        runs = [
            {
                "run_id": "run-1",
                "status": "DONE",
                "started_ts": self.BASE,
                "ended_ts": self.BASE + 60,
                "label": "Implement approved plan",
                "kind": "implement",
                "index": 2,
                "total": 5,
                "summary": "Shipped the change.",
            }
        ]
        by_id_result = self._build([self._root(self._iso(self.BASE))], runs)
        self.assertEqual(by_id_result["runs"], runs)
        run = by_id_result["runs"][0]
        self.assertEqual(run["label"], "Implement approved plan")
        self.assertEqual(run["kind"], "implement")
        self.assertEqual(run["index"], 2)
        self.assertEqual(run["total"], 5)
        self.assertEqual(run["summary"], "Shipped the change.")

    # ---- Regressions: interrupted runs and phantom live agents ------------

    def test_child_starting_just_before_next_run_stays_with_previous_run(self):
        # Real incident: the child started 4.2 s before run 6 opened, which is
        # inside run 5's window and inside run 6's 5 s start slack. Containment
        # must win, so the child belongs to run 5, never to run 6.
        now = time.time()
        run_6_start = now - 5.8
        run_5 = self._run("run-5", run_6_start - 24.022, run_6_start - 0.021,
                          status="NEEDS_INPUT", interrupted=True, interrupt_reason="steer")
        run_6 = self._run("run-6", run_6_start, None, status="running")
        nodes = [
            self._root(self._iso(run_6_start - 24)),
            self._node("child-before-run-6", started_at=self._iso(run_6_start - 4.2)),
        ]
        by_id = self._by_id(self._build(nodes, [run_6, run_5]))
        self.assertEqual(by_id["child-before-run-6"]["run_id"], "run-5")

    def test_zombie_child_of_interrupted_run_is_cancelled(self):
        # An interrupted run leaves its opencode child with time_idle=NULL, so
        # the provider still reports it "running" whenever the card is active.
        # It belongs to a closed run and must render terminal, stamped with the
        # interrupt time, while the next run is live.
        now = time.time()
        run_6_start = now - 5.8
        run_5_end = run_6_start - 0.021
        run_5 = self._run("run-5", run_6_start - 24.022, run_5_end,
                          status="NEEDS_INPUT", interrupted=True, interrupt_reason="steer")
        run_6 = self._run("run-6", run_6_start, None, status="running")
        nodes = [
            self._root(self._iso(run_6_start - 24)),
            self._node("zombie", started_at=self._iso(run_6_start - 20), state="running"),
            self._node("live-child", started_at=self._iso(now - 2), state="running"),
        ]
        by_id = self._by_id(self._build(nodes, [run_6, run_5], active={"card-1": "run-now"}))
        self.assertEqual(by_id["zombie"]["run_id"], "run-5")
        self.assertEqual(by_id["zombie"]["state"], "cancelled")
        self.assertEqual(by_id["zombie"]["ended_at"], self._iso(run_5_end))
        # The node attributed to the run that is genuinely live stays running.
        self.assertEqual(by_id["live-child"]["run_id"], "run-6")
        self.assertEqual(by_id["live-child"]["state"], "running")

    def test_idle_provider_fallback_of_an_interrupted_run_is_cancelled(self):
        # Once the card is idle the opencode builder reports a child with no
        # recorded outcome as plain "idle" and no end stamp, which hides the
        # interrupt. It belongs to the interrupted run, so it must render
        # cancelled at that run's end; a recorded completed node stays completed.
        now = time.time()
        run_5_end = now - 60
        run_5 = self._run("run-5", now - 200, run_5_end,
                          status="NEEDS_INPUT", interrupted=True, interrupt_reason="steer")
        nodes = [
            self._root(self._iso(now - 200)),
            self._node("no-outcome", started_at=self._iso(now - 180), state="idle"),
            self._node("finished", started_at=self._iso(now - 170),
                       ended_at=self._iso(now - 150), state="completed"),
        ]
        by_id = self._by_id(self._build(nodes, [run_5]))
        self.assertEqual(by_id["no-outcome"]["state"], "cancelled")
        self.assertEqual(by_id["no-outcome"]["ended_at"], self._iso(run_5_end))
        self.assertEqual(by_id["finished"]["state"], "completed")
        self.assertEqual(by_id["finished"]["ended_at"], self._iso(now - 150))

    def test_zombie_child_of_finished_run_is_idle(self):
        base = self.BASE
        run_5 = self._run("run-5", base, base + 24.0, status="DONE")
        nodes = [
            self._root(self._iso(base + 1)),
            self._node("zombie", started_at=self._iso(base + 5), state="running"),
        ]
        by_id = self._by_id(self._build(nodes, [run_5]))
        self.assertEqual(by_id["zombie"]["state"], "idle")
        self.assertEqual(by_id["zombie"]["ended_at"], self._iso(base + 24.0))

    def test_stalled_unfinished_run_is_not_live(self):
        # A run that started longer ago than RUN_TIMEOUT + grace can no longer
        # be live: its recorded status is left untouched (never forced to
        # "running") and its unfinished nodes go terminal.
        now = time.time()
        started = now - (activity._run_timeout() + activity._STALE_GRACE_SECONDS + 60)
        runs = [self._run("run-old", started, None, status="active")]
        nodes = [
            self._root(self._iso(started)),
            self._node("stuck-child", started_at=self._iso(started + 5), state="running"),
        ]
        result = self._build(nodes, runs, active={"card-1": "run-now"})
        self.assertTrue(activity._run_stalled(result["runs"][0]))
        self.assertEqual(result["runs"][0]["status"], "active")
        by_id = self._by_id(result)
        self.assertEqual(by_id["stuck-child"]["state"], "idle")
        self.assertEqual(by_id["stuck-child"]["ended_at"], self._iso(started + 5))
        self.assertIsNone(by_id["ses_root"]["run_id"])

    def test_stalled_run_stops_swallowing_later_children(self):
        # The stalled run's window ends when it went stale, so a child far after
        # it is not attributed to the dead run.
        now = time.time()
        started = now - (activity._run_timeout() + activity._STALE_GRACE_SECONDS + 60)
        runs = [self._run("run-old", started, None, status="running")]
        nodes = [
            self._root(self._iso(started)),
            self._node("later-child", started_at=self._iso(now - 30)),
        ]
        by_id = self._by_id(self._build(nodes, runs))
        self.assertIsNone(by_id["later-child"]["run_id"])
        self.assertEqual(by_id["later-child"]["state"], "completed")

    def test_subagent_counts_follow_the_run_id_mapping(self):
        now = time.time()
        run_5 = self._run("run-5", now - 30, now - 15.2, status="NEEDS_INPUT",
                          interrupted=True, interrupt_reason="steer")
        run_6 = self._run("run-6", now - 15, now - 5, status="DONE")
        nodes = [
            self._root(),
            self._node("a", started_at=self._iso(now - 25)),
            self._node("b", started_at=self._iso(now - 15.4)),  # 0.4 s before run 6
            self._node("c", started_at=self._iso(now - 10)),
        ]
        result = self._build(nodes, [run_6, run_5])
        counts = {"run-5": 0, "run-6": 0}
        for node in result["nodes"]:
            if node["run_id"] in counts:
                counts[node["run_id"]] += 1
        self.assertEqual(counts, {"run-5": 2, "run-6": 1})
        self.assertEqual([n["run_id"] for n in result["nodes"] if n["id"] == "b"], ["run-5"])


class TestOpenCodeSubagentToolNormalization(unittest.TestCase):
    def test_subagent_and_task_tools_emit_running_then_done(self):
        events = [
            {"type": "step_start", "sessionID": "ses_norm", "part": {"type": "step-start"}},
            {
                "type": "tool_use",
                "sessionID": "ses_norm",
                "part": {
                    "id": "prt_1",
                    "callID": "call_1",
                    "tool": "subagent",
                    "state": {
                        "status": "completed",
                        "input": {"description": "Explore repo", "agent": "explore", "prompt": "Look"},
                        "metadata": {"metadata": {"sessionID": "ses_child_1"}},
                        "output": "done",
                    },
                },
            },
            {
                "type": "tool_use",
                "sessionID": "ses_norm",
                "part": {
                    "id": "prt_2",
                    "callID": "call_2",
                    "tool": "task",
                    "state": {
                        "status": "running",
                        "input": {"description": "Review diff", "subagent_type": "reviewer", "prompt": "Check"},
                    },
                },
            },
            {"type": "text", "sessionID": "ses_norm", "part": {"type": "text", "text": "ok"}},
        ]
        fake_cmd = [
            sys.executable,
            "-c",
            "print(" + repr("\n".join(json.dumps(e) for e in events)) + ")",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            agent = OpenCodeAgent(opencode_bin=sys.executable, base_env={})
            seen: list[tuple[str, str, bool]] = []
            res = agent._run_streaming(
                cmd=fake_cmd,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                on_subtask=lambda _list, label, done: seen.append((_list, label, done)),
                log_dir=tmp_path,
            )
            self.assertFalse(res.is_error)
            self.assertIn(("Subagents & Tasks", "[subagent] explore · Explore repo", False), seen)
            self.assertIn(("Subagents & Tasks", "[subagent] explore · Explore repo", True), seen)
            self.assertIn(("Subagents & Tasks", "[subagent] reviewer · Review diff", False), seen)
            self.assertNotIn(("Subagents & Tasks", "[subagent] reviewer · Review diff", True), seen)

            audits = agent.extract_subagent_audits("ses_norm", tmp_path)
            self.assertEqual([a.name for a in audits], ["Explore repo", "Review diff (reviewer)"])
            self.assertEqual(audits[0].prompt, "Look")
            self.assertEqual(audits[1].prompt, "Check")


class _FakeLiveStore:
    """Minimal stand-in for belphegor.live_transcript.STORE."""

    def __init__(self, snapshot=None, *, live=True):
        self._snapshot = snapshot or {}
        self._live = live
        self.subscribed: list[str] = []
        self.unsubscribed: list[tuple[str, object]] = []

    def snapshot(self, session_id):
        return [dict(item) for item in self._snapshot.get(session_id, [])]

    def is_live(self, session_id):
        return bool(self._live)

    def subscribe(self, session_id):
        self.subscribed.append(session_id)
        return None

    def unsubscribe(self, session_id, q):
        self.unsubscribed.append((session_id, q))


def _live_part(key, seq, text, *, kind="text", role="assistant"):
    return {
        "seq": seq,
        "key": key,
        "ts": "2026-01-01T00:00:05.000Z",
        "role": role,
        "kind": kind,
        "text": text,
        "summary": text.splitlines()[0] if text else "",
        "tool": None,
        "status": None,
        "done": False,
        "live": True,
    }


class TestLiveTranscriptMerge(unittest.TestCase):
    """In-memory live text merges into stored transcript pages by stable key."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "opencode.db"
        _make_opencode_db(self.db)
        self.patches = [
            mock.patch.object(activity, "_opencode_db_path", return_value=self.db),
            mock.patch.object(activity, "_active_jobs", return_value={}),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self._tmp.cleanup()

    def test_live_entry_replaces_db_row_by_key(self):
        store = _FakeLiveStore(
            {
                "ses_root": [
                    _live_part("msg_1:1", 5_000_000_000, "thinking much further"),
                ]
            }
        )
        with mock.patch.object(activity, "STORE", store):
            page = activity.read_transcript("card-1", "ses_root", "opencode")

        self.assertTrue(page["live"])
        # Same key -> the live text replaces the stored reasoning row in place
        # (no duplicate entry).
        keys = [entry["key"] for entry in page["entries"]]
        self.assertEqual(keys.count("msg_1:1"), 1)
        self.assertEqual(len(page["entries"]), 4)
        reasoning = next(e for e in page["entries"] if e["key"] == "msg_1:1")
        self.assertEqual(reasoning["text"], "thinking much further")
        self.assertTrue(reasoning["live"])
        # Remaining entries stay in ascending seq order and keep their own keys.
        self.assertEqual(
            [e["seq"] for e in page["entries"]],
            sorted(e["seq"] for e in page["entries"]),
        )
        self.assertEqual(keys[0], "msg_1:0")
        self.assertIn("msg_1:2", keys)
        self.assertIn("msg_2:0", keys)

    def test_live_entries_do_not_advance_next_cursor(self):
        baseline = activity.read_transcript("card-1", "ses_root", "opencode")
        store = _FakeLiveStore(
            {
                "ses_root": [
                    _live_part("msg_2:0", 10**12, "done"),
                    _live_part("live:extra", 10**12 + 1, "not yet stored"),
                ]
            }
        )
        with mock.patch.object(activity, "STORE", store):
            page = activity.read_transcript("card-1", "ses_root", "opencode")

        self.assertEqual(page["next_cursor"], baseline["next_cursor"])
        self.assertEqual([e["key"] for e in page["entries"]][-1], "live:extra")
        self.assertEqual(len(page["entries"]), 5)
        self.assertTrue(page["entries"][-1]["live"])

    def test_live_text_is_capped(self):
        huge = "x" * (activity.MAX_ENTRY_TEXT + 500)
        store = _FakeLiveStore({"ses_root": [_live_part("live:huge", 10**12, huge)]})
        with mock.patch.object(activity, "STORE", store):
            page = activity.read_transcript("card-1", "ses_root", "opencode")
        entry = next(e for e in page["entries"] if e["key"] == "live:huge")
        self.assertEqual(len(entry["text"]), activity.MAX_ENTRY_TEXT)
        self.assertTrue(entry["text"].endswith("…"))

    def test_no_live_store_leaves_page_unchanged(self):
        with mock.patch.object(activity, "STORE", None):
            page = activity.read_transcript("card-1", "ses_root", "opencode")
        self.assertFalse(page["live"])
        self.assertEqual([e["key"] for e in page["entries"]],
                         ["msg_1:0", "msg_1:1", "msg_1:2", "msg_2:0"])
        self.assertFalse(any(e["live"] for e in page["entries"]))
        self.assertTrue(page["done"])

    def test_live_store_errors_degrade_to_stored_page(self):
        class _BrokenStore:
            def snapshot(self, session_id):
                raise RuntimeError("store down")

            def is_live(self, session_id):
                raise RuntimeError("store down")

        with mock.patch.object(activity, "STORE", _BrokenStore()):
            page = activity.read_transcript("card-1", "ses_root", "opencode")
        self.assertEqual(len(page["entries"]), 4)
        self.assertFalse(page["live"])


class TestLiveDedupe(unittest.TestCase):
    """Claude/agy live rows that already exist canonically are not duplicated."""

    @staticmethod
    def _canonical(seq, kind, text):
        return {"seq": seq, "key": f"claude:{seq}", "kind": kind, "text": text, "live": False}

    def _merge(self, canonical, live, agent):
        store = _FakeLiveStore({"ses_x": [live]})
        with mock.patch.object(activity, "STORE", store):
            return activity._merge_live([dict(row) for row in canonical], "ses_x", agent)

    def test_claude_exact_text_duplicate_is_suppressed(self):
        canonical = [self._canonical(1, "text", "hello   world")]
        merged = self._merge(
            canonical, _live_part("claude:0", 10**12, "hello world"), "claude"
        )
        self.assertEqual(len(merged), 1)
        self.assertFalse(merged[0]["live"])

    def test_agy_canonical_prefix_is_suppressed(self):
        canonical = [self._canonical(1, "reasoning", "I will list")]
        merged = self._merge(
            canonical,
            _live_part("agy:0", 10**12, "I will list the files", kind="reasoning"),
            "agy",
        )
        self.assertEqual(len(merged), 1)
        self.assertFalse(merged[0]["live"])

    def test_live_only_entry_is_kept(self):
        canonical = [self._canonical(1, "text", "finished output")]
        merged = self._merge(
            canonical, _live_part("claude:0", 10**12, "brand new output"), "claude"
        )
        self.assertEqual([e["key"] for e in merged], ["claude:1", "claude:0"])
        self.assertTrue(merged[-1]["live"])

    def test_empty_canonical_text_does_not_hide_live_entry(self):
        canonical = [self._canonical(1, "tool", "")]
        merged = self._merge(
            canonical, _live_part("claude:0", 10**12, "tool output", kind="tool"), "claude"
        )
        self.assertEqual(len(merged), 2)

    def test_opencode_agent_never_dedupes(self):
        canonical = [self._canonical(1, "text", "same text")]
        merged = self._merge(
            canonical, _live_part("m:0", 10**12, "same text"), "opencode"
        )
        self.assertEqual(len(merged), 2)


class TestFileTranscriptKeys(unittest.TestCase):
    """Claude and agy entries carry stable ``{agent}:{seq}`` keys."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_claude_keys_are_stable(self):
        transcript = self.tmp / "ses_keys.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-01-01T00:00:01Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "hello"},
                            {"type": "tool_use", "name": "bash", "input": {"command": "ls"}},
                        ],
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(activity, "_claude_main_files", return_value=[transcript]), mock.patch.object(
            activity, "_active_jobs", return_value={}
        ), mock.patch.object(activity, "STORE", None):
            page = activity.read_transcript("card-c", "ses_keys", "claude", session_id="ses_keys")
        self.assertEqual([e["key"] for e in page["entries"]], ["claude:1000", "claude:1001"])
        self.assertFalse(page["live"])

    def test_agy_keys_are_stable(self):
        transcript = self.tmp / "transcript_keys.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps({"type": "USER_REQUEST", "content": "go"}),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": "working",
                            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(activity, "_agy_transcript", return_value=transcript), mock.patch.object(
            activity, "STORE", None
        ):
            page = activity.read_transcript("card-a", "conv", "agy")
        self.assertEqual([e["key"] for e in page["entries"]], ["agy:1000", "agy:2000", "agy:2001"])


if __name__ == "__main__":
    unittest.main()
