"""Claude Code provider: host command construction and skills discovery."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers import (
    Task,
)
from providers.claude import (
    ClaudeAgent,
    _ClaudeStreamTracker,
)


class _FakeLiveStore:
    """Records live-transcript calls so streaming can be tested without the real store."""

    def __init__(self):
        self.begun: list[tuple[str, dict]] = []
        self.appends: list[tuple[str, dict]] = []
        self.ended: list[tuple[str, float]] = []

    def begin(self, session_id, **kwargs):
        self.begun.append((session_id, kwargs))
        return object()

    def append(self, session_id, **kwargs):
        self.appends.append((session_id, kwargs))
        return object()

    def end(self, session_id, linger=30.0):
        self.ended.append((session_id, linger))

    def is_live(self, session_id):
        return any(sid == session_id for sid, _ in self.begun) and not any(
            sid == session_id for sid, _ in self.ended
        )


def _stream_event(event: dict, session_id: str | None = "sess-live") -> dict:
    return {
        "type": "stream_event",
        "session_id": session_id,
        "parent_tool_use_id": None,
        "event": event,
    }


class TestClaudeAgent(unittest.TestCase):
    def test_stream_json_parsing_and_tool_call_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_path = tmp_path / "sess-1.jsonl"
            events = [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "/work/a.py"}},
                            {"type": "tool_use", "id": "tu_2", "name": "Bash", "input": {"command": "false"}},
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "tu_2", "is_error": True},
                        ]
                    },
                },
                {"type": "result", "subtype": "success", "is_error": False, "result": "All done.\nSTATUS: DONE"},
            ]
            # Fake claude binary emitting stream-json lines via python3
            fake_cmd = [
                sys.executable,
                "-c",
                "import sys; print(" + repr("\n".join(json.dumps(e) for e in events)) + ")",
            ]
            agent = ClaudeAgent(claude_bin=sys.executable, base_env={})
            res = agent._run_streaming(
                cmd=fake_cmd,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                log_path=log_path,
                session_id="sess-1",
            )
            self.assertFalse(res.is_error)
            self.assertEqual(res.text, "All done.\nSTATUS: DONE")

            calls = agent.extract_tool_calls("sess-1", tmp_path)
            self.assertEqual(len(calls), 2)
            self.assertIn("- Read:", calls[0])
            self.assertIn("- Bash [ERROR/DENIED]:", calls[1])

    def test_live_subtask_sync_for_agents_and_todowrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            events = [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_agent_ok",
                                "name": "Agent",
                                "input": {"description": "Check auth flow", "subagent_type": "Explore"},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu_agent_err",
                                "name": "Task",
                                "input": {"description": "Explore flaky check", "subagent_type": "Explore"},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu_todo_1",
                                "name": "TodoWrite",
                                "input": {
                                    "todos": [
                                        {"content": "Write tests", "status": "in_progress"},
                                        {"content": "Update docs", "status": "pending"},
                                    ]
                                },
                            },
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "tu_agent_ok", "is_error": False},
                            {"type": "tool_result", "tool_use_id": "tu_agent_err", "is_error": True},
                        ]
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_todo_2",
                                "name": "TodoWrite",
                                "input": {
                                    "todos": [
                                        {"content": "Write tests", "status": "completed"},
                                        {"content": "Update docs", "status": "pending"},
                                    ]
                                },
                            }
                        ]
                    },
                },
                {"type": "result", "subtype": "success", "is_error": False, "result": "Done.\nSTATUS: DONE"},
            ]
            fake_cmd = [
                sys.executable,
                "-c",
                "import sys; print(" + repr("\n".join(json.dumps(e) for e in events)) + ")",
            ]
            captured: list[tuple[str, str, bool]] = []
            agent = ClaudeAgent(claude_bin=sys.executable, base_env={})
            res = agent._run_streaming(
                cmd=fake_cmd,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                log_path=tmp_path / "s.jsonl",
                session_id="s",
                on_subtask=lambda cl, text, done: captured.append((cl, text, done)),
            )
            self.assertFalse(res.is_error)
            self.assertEqual(
                captured,
                [
                    ("Subagents & Tasks", "[subagent] Explore · Check auth flow", False),
                    ("Subagents & Tasks", "[subagent] Explore · Explore flaky check", False),
                    ("Subagents & Tasks", "Write tests", False),
                    ("Subagents & Tasks", "Update docs", False),
                    ("Subagents & Tasks", "[subagent] Explore · Check auth flow", True),
                    ("Subagents & Tasks", "Write tests", True),
                ],
            )


class TestClaudeHostCommand(unittest.TestCase):
    """Host command construction never mounts a skills directory."""

    def test_host_command_has_no_skills_mount(self):
        from belphegor.agent_prompts import REVIEWER_INSTRUCTIONS

        agent = ClaudeAgent(
            claude_bin="claude", reviewer_model="sonnet", base_env={}
        )
        cmd = agent._build_host_cmd(
            session_id="11111111-2222-3333-4444-555555555555",
            prompt="Review the diff",
            system_instructions="Be coordinator.",
            resume=False,
        )
        self.assertNotIn("-v", cmd)
        self.assertFalse(any("/home/agent" in a for a in cmd))
        spec = json.loads(cmd[cmd.index("--agents") + 1])
        self.assertEqual(spec["reviewer"]["prompt"], REVIEWER_INSTRUCTIONS.strip())

    def test_agents_json_only_bridge_owned_reviewer(self):
        from belphegor.agent_prompts import REVIEWER_INSTRUCTIONS

        agent = ClaudeAgent(
            claude_bin="claude", reviewer_model="sonnet", base_env={}
        )
        spec = json.loads(agent._agents_json())
        self.assertEqual(list(spec), ["reviewer"])
        self.assertEqual(spec["reviewer"]["model"], "sonnet")
        # Claude imports the shared contract, so its prompt must match exactly.
        self.assertEqual(spec["reviewer"]["prompt"], REVIEWER_INSTRUCTIONS.strip())
        prompt = spec["reviewer"]["prompt"]
        self.assertIn("no shell", prompt.lower())
        self.assertIn("never run", prompt.lower())
        self.assertIn("fails closed", prompt.lower())
        self.assertNotIn("git status --porcelain", prompt)
        self.assertEqual(spec["reviewer"]["tools"], ["Read", "Grep", "Glob"])


class TestClaudeLiveStreaming(unittest.TestCase):
    def _deltas(self, store, kind, key=None):
        return [
            args
            for _, args in store.appends
            if args["kind"] == kind
            and args.get("delta")
            and (key is None or args["key"] == key)
        ]

    def test_stream_events_map_thinking_text_and_tool(self):
        store = _FakeLiveStore()
        tracker = _ClaudeStreamTracker(store, session_id="sess-live", card_id="42")
        self.assertEqual(store.begun[0][0], "sess-live")
        self.assertEqual(store.begun[0][1]["agent"], "claude")
        self.assertEqual(store.begun[0][1]["card_id"], "42")

        tracker.handle(_stream_event({"type": "message_start", "message": {"id": "msg_1"}}))
        tracker.handle(
            _stream_event(
                {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}
            )
        )
        tracker.handle(
            _stream_event(
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Let me "}}
            )
        )
        tracker.handle(
            _stream_event(
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "think."}}
            )
        )
        tracker.handle(_stream_event({"type": "content_block_stop", "index": 0}))

        tracker.handle(
            _stream_event(
                {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}
            )
        )
        tracker.handle(
            _stream_event(
                {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello"}}
            )
        )
        tracker.handle(_stream_event({"type": "content_block_stop", "index": 1}))

        tracker.handle(
            _stream_event(
                {
                    "type": "content_block_start",
                    "index": 2,
                    "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Read"},
                }
            )
        )
        tracker.handle(
            _stream_event(
                {
                    "type": "content_block_delta",
                    "index": 2,
                    "delta": {"type": "input_json_delta", "partial_json": '{"file_path":'},
                }
            )
        )
        tracker.handle(
            _stream_event(
                {
                    "type": "content_block_delta",
                    "index": 2,
                    "delta": {"type": "input_json_delta", "partial_json": '"/work/a.py"}'},
                }
            )
        )
        tracker.handle(_stream_event({"type": "content_block_stop", "index": 2}))

        reasoning = self._deltas(store, "reasoning")
        self.assertEqual("".join(a["delta"] for a in reasoning), "Let me think.")
        self.assertEqual({a["key"] for a in reasoning}, {"msg_1:0"})

        text = self._deltas(store, "text")
        self.assertEqual("".join(a["delta"] for a in text), "Hello")
        self.assertEqual({a["key"] for a in text}, {"msg_1:1"})

        tools = self._deltas(store, "tool")
        self.assertEqual("".join(a["delta"] for a in tools), '{"file_path":"/work/a.py"}')
        self.assertEqual({a["key"] for a in tools}, {"tool:toolu_1"})
        self.assertTrue(any(a.get("tool") == "Read" for a in tools))
        self.assertTrue(
            any(args["key"] == "tool:toolu_1" and args.get("done") for _, args in store.appends)
        )

    def test_message_ids_keep_block_keys_stable_and_distinct(self):
        store = _FakeLiveStore()
        tracker = _ClaudeStreamTracker(store, session_id="sess-live")

        for message_id, piece in (("msg_a", "A"), ("msg_b", "B")):
            tracker.handle(_stream_event({"type": "message_start", "message": {"id": message_id}}))
            tracker.handle(
                _stream_event(
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
                )
            )
            tracker.handle(
                _stream_event(
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": piece}}
                )
            )
            tracker.handle(_stream_event({"type": "content_block_stop", "index": 0}))

        text = self._deltas(store, "text")
        self.assertEqual({a["key"] for a in text}, {"msg_a:0", "msg_b:0"})
        self.assertEqual("".join(a["delta"] for a in text), "AB")

    def test_no_reasoning_entries_without_thinking_deltas(self):
        store = _FakeLiveStore()
        tracker = _ClaudeStreamTracker(store, session_id="sess-live")
        tracker.handle(_stream_event({"type": "message_start", "message": {"id": "msg_plain"}}))
        tracker.handle(
            _stream_event(
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
            )
        )
        tracker.handle(
            _stream_event(
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "plain"}}
            )
        )
        tracker.handle(_stream_event({"type": "content_block_stop", "index": 0}))

        self.assertFalse(any(args["kind"] == "reasoning" for _, args in store.appends))
        self.assertEqual("".join(a["delta"] for a in self._deltas(store, "text")), "plain")

    def test_deltas_buffer_until_session_bound(self):
        store = _FakeLiveStore()
        tracker = _ClaudeStreamTracker(store)  # session id not known yet
        tracker.handle(
            _stream_event(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": ""},
                },
                session_id=None,
            )
        )
        tracker.handle(
            _stream_event(
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "early"}},
                session_id=None,
            )
        )
        self.assertEqual(store.appends, [])
        self.assertEqual(store.begun, [])

        tracker.begin("late-session")
        self.assertEqual(store.begun[0][0], "late-session")
        self.assertEqual("".join(a["delta"] for a in self._deltas(store, "reasoning")), "early")

    def test_run_streaming_feeds_live_store_from_stream_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            events = [
                {"type": "system", "subtype": "init", "session_id": "sess-live"},
                _stream_event({"type": "message_start", "message": {"id": "msg_x"}}),
                _stream_event(
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}
                ),
                _stream_event(
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}}
                ),
                _stream_event({"type": "content_block_stop", "index": 0}),
                _stream_event(
                    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}
                ),
                _stream_event(
                    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "done"}}
                ),
                _stream_event({"type": "content_block_stop", "index": 1}),
                {"type": "result", "subtype": "success", "is_error": False, "result": "done"},
            ]
            fake_cmd = [
                sys.executable,
                "-c",
                "print(" + repr("\n".join(json.dumps(e) for e in events)) + ")",
            ]
            store = _FakeLiveStore()
            agent = ClaudeAgent(claude_bin=sys.executable, base_env={})
            with mock.patch("providers.claude.STORE", store):
                res = agent._run_streaming(
                    cmd=fake_cmd,
                    cwd=tmp_path,
                    env={},
                    timeout=30,
                    procs=set(),
                    log_path=tmp_path / "s.jsonl",
                    session_id="sess-live",
                    card_id="42",
                )
            self.assertFalse(res.is_error)
            self.assertEqual(store.begun[0][0], "sess-live")
            self.assertEqual(
                "".join(a["delta"] for a in self._deltas(store, "reasoning")), "hmm"
            )
            self.assertEqual("".join(a["delta"] for a in self._deltas(store, "text")), "done")

    def test_task_commands_request_partial_messages(self):
        agent = ClaudeAgent(claude_bin="/usr/bin/claude", base_env={})
        host_cmd = agent._build_host_cmd("sid", "prompt", "system", False)
        self.assertIn("--include-partial-messages", host_cmd)

    def test_run_task_ends_live_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            events = [
                {"type": "system", "subtype": "init", "session_id": "sid-live"},
                {"type": "result", "subtype": "success", "is_error": False, "result": "ok"},
            ]
            script = tmp_path / "fake-claude"
            script.write_text(
                "#!/usr/bin/env python3\nimport json\n"
                + "".join(f"print(json.dumps({e!r}))\n" for e in events),
                encoding="utf-8",
            )
            script.chmod(0o755)
            store = _FakeLiveStore()
            agent = ClaudeAgent(claude_bin=str(script), base_env={})
            with mock.patch("providers.claude.STORE", store):
                res = agent.run_task(
                    task=Task(id="42", title="T"),
                    session_id="sid-live",
                    prompt="prompt",
                    system_instructions="system",
                    resume=False,
                    cwd=tmp_path,
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=tmp_path,
                    timeout=30,
                    procs=set(),
                )
            self.assertFalse(res.is_error)
            self.assertEqual(store.ended[0][0], "sid-live")
