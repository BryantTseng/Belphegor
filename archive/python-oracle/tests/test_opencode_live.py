"""OpenCode live SSE bridge: parsing, event mapping, server lifecycle, fallback."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from belphegor.live_transcript import LiveTranscriptStore  # noqa: E402
from providers import AgentResult, Task  # noqa: E402
from providers.opencode import OpenCodeAgent  # noqa: E402
from providers.opencode_live import (  # noqa: E402
    OpenCodeLiveServer,
    OpenCodeLiveStream,
    basic_auth_header,
    dispatch_event,
    end_live_sessions,
    parse_sse_line,
)


def drain_store(store: LiveTranscriptStore, session_id: str) -> list[dict]:
    return store.snapshot(session_id)


class TestSseParsing(unittest.TestCase):
    def test_parses_data_json(self):
        event = {"type": "session.text.delta", "data": {"delta": "hi"}}
        self.assertEqual(
            parse_sse_line("data: " + json.dumps(event)),
            event,
        )

    def test_ignores_comments_event_ids_and_done(self):
        for line in (
            "",
            ": keepalive",
            "event: message",
            "id: 42",
            "retry: 100",
            "data: [DONE]",
            "data: not-json",
            "data: [1, 2]",
        ):
            with self.subTest(line=line):
                self.assertIsNone(parse_sse_line(line))
        self.assertIsNone(parse_sse_line(b"data: {bad"))

    def test_basic_auth_header_uses_opencode_user(self):
        import base64

        header = basic_auth_header("pw")
        self.assertTrue(header.startswith("Basic "))
        decoded = base64.b64decode(header.split(" ", 1)[1]).decode()
        self.assertEqual(decoded, "opencode:pw")


class TestEventDispatch(unittest.TestCase):
    def setUp(self):
        self.store = LiveTranscriptStore()
        self.state = {
            "store": self.store,
            "task_id": "card-7",
            "tool_names": {},
            "sessions": set(),
        }

    def event(self, etype, data, created=1_700_000_000_000):
        return {"id": "evt", "created": created, "type": etype, "data": data}

    def dispatch(self, etype, data, **kwargs):
        dispatch_event(self.event(etype, data), task_id="card-7", state=self.state, **kwargs)

    def test_reasoning_deltas_accumulate_under_one_key(self):
        base = {"sessionID": "ses_a", "assistantMessageID": "msg_1", "ordinal": 0}
        self.dispatch("session.reasoning.started", dict(base))
        self.dispatch("session.reasoning.delta", {**base, "delta": "Think"})
        self.dispatch("session.reasoning.delta", {**base, "delta": "ing"})

        entries = drain_store(self.store, "ses_a")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["key"], "msg_1:0")
        self.assertEqual(entries[0]["kind"], "reasoning")
        self.assertEqual(entries[0]["text"], "Thinking")
        self.assertEqual(entries[0]["status"], "running")
        self.assertFalse(entries[0]["done"])
        session = self.store.get("ses_a")
        self.assertIsNotNone(session)
        self.assertEqual(session.card_id, "card-7")
        self.assertEqual(session.node_id, "ses_a")

    def test_text_ended_replaces_with_full_text_and_marks_done(self):
        base = {"sessionID": "ses_a", "assistantMessageID": "msg_1", "ordinal": 2}
        self.dispatch("session.text.delta", {**base, "delta": "Hel"})
        self.dispatch("session.text.delta", {**base, "delta": "lo"})
        self.dispatch("session.text.ended", {**base, "text": "Hello world"})

        entries = drain_store(self.store, "ses_a")
        self.assertEqual(entries[0]["kind"], "text")
        self.assertEqual(entries[0]["text"], "Hello world")
        self.assertTrue(entries[0]["done"])
        self.assertEqual(entries[0]["status"], "completed")
        self.assertTrue(entries[0]["ts"].endswith("Z"))

    def test_reasoning_and_text_use_distinct_ordinals(self):
        common = {"sessionID": "ses_a", "assistantMessageID": "msg_1"}
        self.dispatch("session.text.delta", {**common, "ordinal": 1, "delta": "answer"})
        self.dispatch("session.reasoning.delta", {**common, "ordinal": 0, "delta": "why"})
        entries = drain_store(self.store, "ses_a")
        self.assertEqual(len(entries), 2)
        by_key = {entry["key"]: entry for entry in entries}
        self.assertEqual(by_key["msg_1:0"]["text"], "why")
        self.assertEqual(by_key["msg_1:1"]["text"], "answer")

    def test_tool_lifecycle_tracks_name_status_and_output(self):
        call = {"sessionID": "ses_a", "assistantMessageID": "msg_1", "id": "call_9"}
        self.dispatch("session.tool.input.started", {**call, "name": "bash"})
        self.dispatch(
            "session.tool.called",
            {**call, "input": {"command": "cargo test"}},
        )
        self.dispatch(
            "session.tool.success",
            {**call, "content": [{"type": "text", "text": "ok"}], "executed": True},
        )

        entries = drain_store(self.store, "ses_a")
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["key"], "tool:call_9")
        self.assertEqual(entry["kind"], "tool")
        self.assertEqual(entry["tool"], "bash")
        self.assertEqual(entry["role"], "tool")
        self.assertEqual(entry["text"], "ok")
        self.assertTrue(entry["done"])
        self.assertEqual(entry["status"], "completed")
        self.assertIn("bash", entry["summary"])
        self.assertIn("cargo test", entry["summary"])

    def test_tool_failure_sets_error_status(self):
        call = {"sessionID": "ses_a", "assistantMessageID": "msg_1", "id": "call_x"}
        self.dispatch("session.tool.input.started", {**call, "name": "read"})
        self.dispatch(
            "session.tool.failed",
            {**call, "error": {"message": "not found"}, "executed": True},
        )
        entry = drain_store(self.store, "ses_a")[0]
        self.assertEqual(entry["status"], "error")
        self.assertTrue(entry["done"])
        self.assertEqual(entry["text"], "not found")

    def test_tool_progress_and_input_delta_stay_running(self):
        call = {"sessionID": "ses_a", "assistantMessageID": "msg_1", "id": "c1"}
        self.dispatch("session.tool.progress", {**call, "metadata": {"pct": 10}})
        entry = drain_store(self.store, "ses_a")[0]
        self.assertEqual(entry["status"], "running")
        self.assertFalse(entry["done"])

    def test_idle_ends_session(self):
        self.dispatch(
            "session.text.delta",
            {"sessionID": "ses_a", "assistantMessageID": "m", "ordinal": 0, "delta": "x"},
        )
        self.assertTrue(self.store.is_live("ses_a"))
        self.dispatch("session.idle", {"sessionID": "ses_a"})
        self.assertFalse(self.store.is_live("ses_a"))
        self.assertTrue(drain_store(self.store, "ses_a")[0]["done"])

    def test_new_turn_after_idle_starts_fresh_live_session(self):
        base = {"sessionID": "ses_a", "assistantMessageID": "m", "ordinal": 0}
        self.dispatch("session.text.delta", {**base, "delta": "first"})
        self.dispatch("session.idle", {"sessionID": "ses_a"})
        self.dispatch("session.text.delta", {**base, "delta": "second"})
        self.assertTrue(self.store.is_live("ses_a"))
        self.assertEqual(
            [entry["text"] for entry in drain_store(self.store, "ses_a")],
            ["second"],
        )

    def test_child_sessions_become_separate_live_sessions(self):
        for sid in ("ses_parent", "ses_child"):
            self.dispatch(
                "session.text.delta",
                {"sessionID": sid, "assistantMessageID": f"m-{sid}", "ordinal": 0, "delta": sid},
            )
        self.assertEqual(len(drain_store(self.store, "ses_parent")), 1)
        self.assertEqual(len(drain_store(self.store, "ses_child")), 1)
        self.assertEqual(self.state["sessions"], {"ses_parent", "ses_child"})

    def test_events_without_session_id_are_ignored(self):
        self.dispatch("session.text.delta", {"delta": "orphan"})
        self.assertEqual(self.store.snapshot(""), [])

    def test_unknown_event_types_are_ignored(self):
        self.dispatch("session.usage.updated", {"sessionID": "ses_a"})
        self.assertIsNone(self.store.get("ses_a"))

    def test_end_live_sessions_accepts_duplicates_and_unknown(self):
        self.store.begin("ses_a")
        end_live_sessions(["ses_a", "ses_a", "", "ses_missing"], store=self.store, linger=0)
        self.assertIsNone(self.store.get("ses_a"))


class TestSseStream(unittest.TestCase):
    def test_read_stream_feeds_dispatch(self):
        store = LiveTranscriptStore()
        stream = OpenCodeLiveStream("http://127.0.0.1:9", "pw", task_id="card-1", store=store)
        lines = [
            b": keepalive\n",
            b"event: message\n",
            b'data: {"type":"session.text.delta","data":{"sessionID":"ses_sse",'
            b'"assistantMessageID":"m1","ordinal":0,"delta":"streamed"}}\n',
            b"\n",
            b'data: {"type":"session.idle","data":{"sessionID":"ses_sse"}}\n',
        ]

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def __iter__(self):
                return iter(lines)

        with mock.patch(
            "providers.opencode_live.urllib.request.urlopen", return_value=FakeResponse()
        ):
            stream._read_stream()

        entries = store.snapshot("ses_sse")
        self.assertEqual(entries[0]["text"], "streamed")
        self.assertTrue(entries[0]["done"])
        self.assertFalse(store.is_live("ses_sse"))
        self.assertIn("http://127.0.0.1:9/api/event", stream._event_url())

    def test_start_requires_url_and_password(self):
        stream = OpenCodeLiveStream("", "pw", store=LiveTranscriptStore())
        stream.start()
        self.assertIsNone(stream._thread)

    def test_sessions_snapshot_is_thread_safe(self):
        stream = OpenCodeLiveStream("", "", store=LiveTranscriptStore())
        errors: list[Exception] = []
        stop = threading.Event()

        def writer():
            for index in range(400):
                stream.track(f"ses_{index}")

        def reader():
            try:
                while not stop.is_set():
                    stream.sessions
            except Exception as exc:  # noqa: BLE001 - surface race failures
                errors.append(exc)

        writer_thread = threading.Thread(target=writer)
        reader_thread = threading.Thread(target=reader)
        reader_thread.start()
        writer_thread.start()
        writer_thread.join()
        stop.set()
        reader_thread.join()

        self.assertEqual(errors, [])
        snapshot = stream.sessions
        self.assertEqual(len(snapshot), 400)
        snapshot.clear()
        self.assertEqual(len(stream.sessions), 400)  # callers get an independent copy


class TestLiveServerCardRegistration(unittest.TestCase):
    """The private server must be killable together with the card's turn."""

    def test_private_server_is_registered_under_the_card_id(self):
        from providers.common import ProcRegistry

        class FakeProc:
            pid = 4242

            def poll(self):
                return None

        class FakeServer:
            def __init__(self, *args, **kwargs):
                self.proc = FakeProc()
                self.url = "http://127.0.0.1:45678"
                self.password = "pw"
                self.env = {"PATH": "/bin"}
                self.stopped = False

            def start(self):
                return True

            def stop(self):
                self.stopped = True

        class FakeStream:
            sessions = ()

            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

            def track(self, session_id):
                pass

            def stop(self):
                pass

        agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
        registry = ProcRegistry()
        seen: dict = {}

        def fake_streaming(**kwargs):
            # The live server is registered while the run process is running.
            seen["registered"] = registry.has_card("card-1")
            seen["container"] = next(iter(registry._procs.values()))[2]
            return AgentResult(text="done", session_id="ses_1", is_error=False)

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch("providers.opencode.OpenCodeLiveServer", FakeServer),
                mock.patch("providers.opencode.OpenCodeLiveStream", FakeStream),
                mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming),
            ):
                agent.run_task(
                    task=Task(id="card-1", title="Card"),
                    session_id=None,
                    prompt="hi",
                    system_instructions="sys",
                    resume=False,
                    cwd=Path(tmp),
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=Path(tmp),
                    timeout=30,
                    procs=registry,
                    cancelled=lambda: False,
                )

        self.assertTrue(seen["registered"], "live server was not tagged with the card id")
        self.assertIsNone(seen["container"], "live server must not be treated as a container")
        # The per-run registration is dropped again when the turn ends.
        self.assertFalse(registry.has_card("card-1"))

class TestServerLifecycle(unittest.TestCase):
    def test_start_spawns_loopback_server_with_password(self):
        captured: dict = {}

        class FakeProc:
            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            return FakeProc()

        server = OpenCodeLiveServer("opencode", cwd=Path("/tmp"), env={"PATH": "/bin"})
        with (
            mock.patch("providers.opencode_live.free_loopback_port", return_value=45678),
            mock.patch("providers.opencode_live.secrets.token_urlsafe", return_value="pw-token"),
            mock.patch("providers.opencode_live.subprocess.Popen", side_effect=fake_popen),
            mock.patch.object(OpenCodeLiveServer, "_wait_ready", return_value=True),
        ):
            self.assertTrue(server.start())

        self.assertEqual(server.url, "http://127.0.0.1:45678")
        self.assertEqual(server.env["OPENCODE_PASSWORD"], "pw-token")
        self.assertEqual(server.password, "pw-token")
        self.assertEqual(captured["env"]["OPENCODE_PASSWORD"], "pw-token")
        self.assertIn("serve", captured["cmd"])
        self.assertIn("--hostname", captured["cmd"])
        self.assertIn("127.0.0.1", captured["cmd"])
        self.assertIn("--port", captured["cmd"])
        self.assertIn("45678", captured["cmd"])

        with mock.patch("providers.opencode_live.kill_proc_group") as kill:
            server.stop()
        kill.assert_called_once()
        self.assertIsNone(server.password)
        self.assertIsNone(server.url)
        self.assertNotIn("OPENCODE_PASSWORD", server.env)

    def test_start_falls_back_when_spawn_fails(self):
        server = OpenCodeLiveServer("opencode", cwd=Path("/tmp"), env={"A": "1"})
        with mock.patch(
            "providers.opencode_live.subprocess.Popen", side_effect=OSError("missing")
        ):
            self.assertFalse(server.start())
        self.assertIsNone(server.url)
        self.assertIsNone(server.password)
        self.assertEqual(server.env, {"A": "1"})

    def test_start_falls_back_when_not_ready(self):
        class FakeProc:
            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

        server = OpenCodeLiveServer("opencode", cwd=Path("/tmp"), env={}, ready_timeout=0)
        with (
            mock.patch("providers.opencode_live.subprocess.Popen", return_value=FakeProc()),
            mock.patch.object(OpenCodeLiveServer, "_wait_ready", return_value=False),
            mock.patch("providers.opencode_live.kill_proc_group"),
        ):
            self.assertFalse(server.start())
        self.assertIsNone(server.url)


class FakeLiveServer:
    instance: "FakeLiveServer | None" = None

    def __init__(self, opencode_bin, *, cwd, env, log_dir=None):
        self.opencode_bin = opencode_bin
        self.cwd = cwd
        self.env = dict(env)
        self.log_dir = log_dir
        self.url = None
        self.password = None
        self.proc = None
        self.stopped = False
        FakeLiveServer.instance = self

    def start(self):
        self.url = "http://127.0.0.1:4999"
        self.password = "live-pw"
        self.env = {**self.env, "OPENCODE_PASSWORD": "live-pw"}
        return True

    def stop(self):
        self.stopped = True


class FakeLiveStream:
    instance: "FakeLiveStream | None" = None

    def __init__(self, url, password, *, task_id=None):
        self.url = url
        self.password = password
        self.task_id = task_id
        self.sessions: set[str] = set()
        self.started = False
        self.stopped = False
        FakeLiveStream.instance = self

    def start(self):
        self.started = True

    def track(self, session_id):
        self.sessions.add(session_id)

    def stop(self):
        self.stopped = True


class TestRunTaskIntegration(unittest.TestCase):
    def make_agent(self):
        return OpenCodeAgent(opencode_bin="opencode", base_env={})

    def run_task(self, agent, tmp: Path, session_id=None):
        captured: dict = {}

        def fake_streaming(**kwargs):
            captured.update(kwargs)
            return AgentResult(text="done", session_id="ses_live", is_error=False)

        task = Task(id="card-live", title="Live")
        with (
            mock.patch("providers.opencode.OpenCodeLiveServer", FakeLiveServer),
            mock.patch("providers.opencode.OpenCodeLiveStream", FakeLiveStream),
            mock.patch("providers.opencode.end_live_sessions") as end_sessions,
            mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming),
        ):
            result = agent.run_task(
                task=task,
                session_id=session_id,
                prompt="hi",
                system_instructions="sys",
                resume=bool(session_id),
                cwd=tmp,
                env_extra={},
                on_progress=None,
                on_session_id=None,
                log_dir=tmp,
                timeout=30,
                procs=set(),
            )
        return result, captured, end_sessions

    def test_run_task_uses_server_command_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = self.make_agent()
            result, captured, end_sessions = self.run_task(agent, Path(tmp))

        self.assertFalse(result.is_error)
        cmd = captured["cmd"]
        self.assertIn("--server", cmd)
        self.assertEqual(cmd[cmd.index("--server") + 1], "http://127.0.0.1:4999")
        self.assertNotIn("--standalone", cmd)
        self.assertEqual(captured["env"]["OPENCODE_PASSWORD"], "live-pw")

        server = FakeLiveServer.instance
        stream = FakeLiveStream.instance
        self.assertTrue(stream.started)
        self.assertTrue(stream.stopped)
        self.assertTrue(server.stopped)
        self.assertIn("ses_live", stream.sessions)
        end_sessions.assert_called_once()
        self.assertIn("ses_live", end_sessions.call_args.args[0])

    def test_resume_session_is_tracked_for_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = self.make_agent()
            _, captured, end_sessions = self.run_task(
                agent, Path(tmp), session_id="ses_existing"
            )
        self.assertIn("--session", captured["cmd"])
        stream = FakeLiveStream.instance
        self.assertIn("ses_existing", stream.sessions)
        self.assertIn("ses_existing", end_sessions.call_args.args[0])

    def test_falls_back_to_standalone_when_server_start_fails(self):
        class FailingServer(FakeLiveServer):
            def start(self):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            agent = self.make_agent()
            captured: dict = {}

            def fake_streaming(**kwargs):
                captured.update(kwargs)
                return AgentResult(text="done", session_id="ses_fb", is_error=False)

            task = Task(id="card-fb", title="Fallback")
            with (
                mock.patch("providers.opencode.OpenCodeLiveServer", FailingServer),
                mock.patch("providers.opencode.OpenCodeLiveStream") as stream_cls,
                mock.patch("providers.opencode.end_live_sessions"),
                mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming),
            ):
                result = agent.run_task(
                    task=task,
                    session_id=None,
                    prompt="hi",
                    system_instructions="sys",
                    resume=False,
                    cwd=Path(tmp),
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=Path(tmp),
                    timeout=30,
                    procs=set(),
                )

        self.assertFalse(result.is_error)
        self.assertIn("--standalone", captured["cmd"])
        self.assertNotIn("--server", captured["cmd"])
        self.assertNotIn("OPENCODE_PASSWORD", captured["env"])
        stream_cls.assert_not_called()

    def test_live_setup_exception_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = self.make_agent()
            captured: dict = {}

            def fake_streaming(**kwargs):
                captured.update(kwargs)
                return AgentResult(text="done", session_id=None, is_error=False)

            with (
                mock.patch(
                    "providers.opencode.OpenCodeLiveServer",
                    side_effect=RuntimeError("boom"),
                ),
                mock.patch("providers.opencode.end_live_sessions"),
                mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming),
            ):
                result = agent.run_task(
                    task=Task(id="card-x", title="Boom"),
                    session_id=None,
                    prompt="hi",
                    system_instructions="sys",
                    resume=False,
                    cwd=Path(tmp),
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=Path(tmp),
                    timeout=30,
                    procs=set(),
                )

        self.assertFalse(result.is_error)
        self.assertIn("--standalone", captured["cmd"])


class TestCommandConstruction(unittest.TestCase):
    def test_build_cmd_defaults_to_standalone(self):
        agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
        cmd = agent._build_cmd("prompt")
        self.assertIn("--standalone", cmd)
        self.assertNotIn("--server", cmd)

    def test_build_cmd_uses_explicit_server(self):
        agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
        cmd = agent._build_cmd("prompt", server_url="http://127.0.0.1:1234")
        self.assertNotIn("--standalone", cmd)
        self.assertEqual(cmd[cmd.index("--server") + 1], "http://127.0.0.1:1234")
        self.assertIn("--format", cmd)
        self.assertEqual(cmd[-1], "prompt")


if __name__ == "__main__":
    unittest.main()
