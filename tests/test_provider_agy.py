"""agy provider: final response parsing and bridge parser compatibility."""

from __future__ import annotations

import json
import os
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
from providers.agy import AgyAgent, _AgyStreamTracker, _agy_reasoning_delta
from providers.common import _encode_multipart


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



class TestAgyFinalResponseAndBridgeParsers(unittest.TestCase):
    def test_agy_strips_intermediate_background_wait_chatter(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            events = [
                {"event": "init", "conversation_id": "conv-abc"},
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-abc",
                        "step_index": 10,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": "Running `cargo test` to compile; waiting for build to finish.\n",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-abc",
                        "step_index": 71,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "Implemented the Rust notifier.\n",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-abc",
                        "step_index": 71,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": "STATUS: DONE\n",
                    },
                },
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-abc",
                        "status": "SUCCESS",
                        "response": "Running `cargo test` to compile; waiting for build to finish.\nImplemented the Rust notifier.\nSTATUS: DONE\n",
                    },
                },
            ]
            fake_cmd = [
                sys.executable,
                "-c",
                "import sys; print(" + repr("\n".join(json.dumps(e) for e in events)) + ")",
            ]
            agent = AgyAgent(agy_bin=sys.executable, base_env={})
            res = agent._run_streaming(
                cmd=fake_cmd,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                log_dir=tmp_path,
            )
            self.assertFalse(res.is_error)
            self.assertEqual(res.session_id, "conv-abc")
            self.assertNotIn("waiting for build to finish", res.text)
            self.assertEqual(res.text, "Implemented the Rust notifier.\nSTATUS: DONE")

    def test_agy_live_subtask_sync_on_success_and_error(self):
        def _step(
            idx: int,
            name: str,
            state: str,
            params: dict | None = None,
            output: str = "",
            step_type: str = "tool",
            duration: float | None = None,
            subagent_info: dict | None = None,
        ) -> dict:
            su: dict = {
                "conversation_id": "conv-sub",
                "step_index": idx,
                "state": state,
                "step_type": step_type,
                "tool_name": name,
            }
            if params is not None or output:
                su["tool_info"] = {"name": name, "parameters": params or {}, "output": output}
            if duration is not None:
                su["duration_seconds"] = duration
            if subagent_info is not None:
                su["subagent_info"] = subagent_info
            return {"event": "step_update", "step_update": su}

        base_events = [
            {"event": "init", "conversation_id": "conv-sub"},
            # Real agy stream-json schema for invoke_subagent: step_type="subagent" + subagent_info
            _step(
                1,
                "invoke_subagent",
                "ACTIVE",
                step_type="subagent",
                subagent_info={
                    "subagents": [
                        {"type_name": "research", "role": "Codebase Researcher"},
                        {"type_name": "self", "role": "API Auditor"},
                    ]
                },
            ),
            _step(2, "swarm", "ACTIVE", {"action": "add", "name": "dev", "model": "medium", "n": 2}),
            _step(3, "swarm", "ACTIVE", {"action": "kill", "name": "dev-1"}),
            _step(4, "run_workflow", "ACTIVE", {"Description": "Fan out lint checks"}),
            _step(4, "run_workflow", "DONE", {"Description": "Fan out lint checks"}, output="All checks passed"),
            # Fast command (<2s): should NOT appear in checklist
            _step(5, "run_command", "ACTIVE", {"CommandLine": "git status"}),
            _step(5, "run_command", "DONE", {"CommandLine": "git status"}, output="Command exited with code 0.", duration=0.3),
            # Long/backgrounded command (>=2s, exit 0): appears and marks checked
            _step(6, "run_command", "ACTIVE", {"CommandLine": "sleep 2 && echo bg-ok"}),
            _step(6, "run_command", "DONE", {"CommandLine": "sleep 2 && echo bg-ok"}, output="Command exited with code 0.\nbg-ok", duration=4.28),
            # Failed long command (exit 101): stays unchecked even on SUCCESS
            _step(7, "run_command", "ACTIVE", {"CommandLine": "cargo test --broken"}),
            _step(7, "run_command", "DONE", {"CommandLine": "cargo test --broken"}, output="Command exited with code 101.", duration=12.5),
            # Explicit background task output
            _step(
                8,
                "run_command",
                "DONE",
                {"toolSummary": "Cargo test build", "CommandLine": "cargo test"},
                output="Tool is running as a background task (id: bg-1)",
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            agent = AgyAgent(agy_bin=sys.executable, base_env={})

            # 1) Clean SUCCESS auto-completes remaining non-failed subtasks
            ok_events = base_events + [
                {"event": "result", "result": {"conversation_id": "conv-sub", "status": "SUCCESS", "response": "Done"}}
            ]
            ok_cmd = [sys.executable, "-c", "print(" + repr("\n".join(json.dumps(e) for e in ok_events)) + ")"]
            ok_captured: list[tuple[str, str, bool]] = []
            res_ok = agent._run_streaming(
                cmd=ok_cmd,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                log_dir=tmp_path,
                on_subtask=lambda cl, text, done: ok_captured.append((cl, text, done)),
            )
            self.assertFalse(res_ok.is_error)
            self.assertEqual(
                ok_captured,
                [
                    ("Subagents & Tasks", "[subagent] Codebase Researcher", False),
                    ("Subagents & Tasks", "[subagent] API Auditor (self)", False),
                    ("Subagents & Tasks", "[swarm] dev-1 (medium)", False),
                    ("Subagents & Tasks", "[swarm] dev-2 (medium)", False),
                    ("Subagents & Tasks", "[swarm] dev-1 (medium)", True),
                    ("Subagents & Tasks", "[workflow] Fan out lint checks", False),
                    ("Subagents & Tasks", "[workflow] Fan out lint checks", True),
                    ("Subagents & Tasks", "[cmd] sleep 2 && echo bg-ok", True),
                    ("Subagents & Tasks", "[cmd] cargo test --broken", False),
                    ("Subagents & Tasks", "[cmd] Cargo test build", False),
                    ("Subagents & Tasks", "[subagent] Codebase Researcher", True),
                    ("Subagents & Tasks", "[subagent] API Auditor (self)", True),
                    ("Subagents & Tasks", "[swarm] dev-2 (medium)", True),
                    ("Subagents & Tasks", "[cmd] Cargo test build", True),
                ],
            )

            # 2) Non-SUCCESS status leaves still-open subtasks unchecked
            err_events = base_events + [
                {"event": "result", "result": {"conversation_id": "conv-sub", "status": "ERROR", "error": "boom"}}
            ]
            err_cmd = [sys.executable, "-c", "print(" + repr("\n".join(json.dumps(e) for e in err_events)) + ")"]
            err_captured: list[tuple[str, str, bool]] = []
            res_err = agent._run_streaming(
                cmd=err_cmd,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                log_dir=tmp_path,
                on_subtask=lambda cl, text, done: err_captured.append((cl, text, done)),
            )
            self.assertTrue(res_err.is_error)
            self.assertEqual(
                err_captured,
                [
                    ("Subagents & Tasks", "[subagent] Codebase Researcher", False),
                    ("Subagents & Tasks", "[subagent] API Auditor (self)", False),
                    ("Subagents & Tasks", "[swarm] dev-1 (medium)", False),
                    ("Subagents & Tasks", "[swarm] dev-2 (medium)", False),
                    ("Subagents & Tasks", "[swarm] dev-1 (medium)", True),
                    ("Subagents & Tasks", "[workflow] Fan out lint checks", False),
                    ("Subagents & Tasks", "[workflow] Fan out lint checks", True),
                    ("Subagents & Tasks", "[cmd] sleep 2 && echo bg-ok", True),
                    ("Subagents & Tasks", "[cmd] cargo test --broken", False),
                    ("Subagents & Tasks", "[cmd] Cargo test build", False),
                ],
            )

    def test_agy_materialises_core_skills_pack(self):
        import skills_pack

        pack = skills_pack.resolve({})
        self.assertIsNotNone(pack)
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "task"
            cwd.mkdir()
            root = skills_pack.materialize_agy(pack, cwd)

            self.assertEqual(Path(root), cwd / ".agents")
            skills_dir = cwd / ".agents" / "skills"
            self.assertTrue(skills_dir.is_dir())
            skills = sorted(p.name for p in skills_dir.iterdir())
            # agy loads skills from disk, so every core skill (including the
            # prompt-preloaded one) must be materialised.
            self.assertEqual(set(skills), set(skills_pack.CORE_SKILLS))
            self.assertTrue(all((skills_dir / name).is_dir() for name in skills))
            self.assertTrue(
                (cwd / ".agents" / "agents" / "reviewer.md").is_file(),
                "core pack must materialise the reviewer agent for agy",
            )

    def test_extract_checklists_and_done_command_regex(self):
        import os
        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge

        raw = (
            "Summary of work.\n\n"
            "CHECKLIST: Implementation\n"
            "- [x] Build Rust notifier\n"
            "- [X] Pass unit tests\n"
            "- [ ] Run docker compose with Discord token\n\n"
            "All ready for your review."
        )
        cleaned, cls = bridge.extract_checklists(raw)
        self.assertEqual(len(cls), 1)
        self.assertEqual(cls[0][0], "Implementation")
        self.assertEqual(
            cls[0][1],
            [
                ("Build Rust notifier", True),
                ("Pass unit tests", True),
                ("Run docker compose with Discord token", False),
            ],
        )
        self.assertNotIn("CHECKLIST:", cleaned)
        self.assertIn("Summary of work.", cleaned)
        self.assertIn("All ready for your review.", cleaned)

        for ok_msg in ("done", "Done.", "mark done", "move to done", "please mark this card as done!", "close"):
            self.assertIsNotNone(bridge.DONE_CMD_RE.match(ok_msg), f"should match: {ok_msg!r}")
        for no_msg in ("done with step 1, now add tests", "not done yet", "close the modal after click"):
            self.assertIsNone(bridge.DONE_CMD_RE.match(no_msg), f"should NOT match: {no_msg!r}")

    def test_extract_attachments_and_path_validation(self):
        import os
        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge

        raw = (
            "Here is the chart and example:\n\n"
            "```markdown\n"
            "ATTACH: example_inside_code_block.png\n"
            "```\n\n"
            "ATTACH: `out/diagram.png` | Architecture Diagram\n"
            "ATTACH: report.txt\n"
            "All done."
        )
        cleaned, specs = bridge.extract_attachments(raw)
        self.assertEqual(
            specs,
            [
                ("out/diagram.png", "Architecture Diagram"),
                ("report.txt", None),
            ],
        )
        self.assertIn("ATTACH: example_inside_code_block.png", cleaned)
        self.assertNotIn("ATTACH: report.txt", cleaned)
        self.assertIn("All done.", cleaned)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cwd = root / "task"
            (cwd / "out").mkdir(parents=True)
            (cwd / ".git").mkdir()
            ok_file = cwd / "out" / "diagram.png"
            ok_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            env_file = cwd / ".env"
            env_file.write_text("SECRET=1", encoding="utf-8")
            pem_file = cwd / "private.pem"
            pem_file.write_text("key", encoding="utf-8")
            git_file = cwd / ".git" / "config"
            git_file.write_text("git", encoding="utf-8")
            outside = root / "outside.txt"
            outside.write_text("nope", encoding="utf-8")

            res, err = bridge.resolve_attachable_path("out/diagram.png", cwd)
            self.assertIsNone(err)
            self.assertEqual(res, ok_file)

            res, err = bridge.resolve_attachable_path(f"file://{ok_file}", cwd)
            self.assertIsNone(err)
            self.assertEqual(res, ok_file)

            for bad in ("../outside.txt", ".env", "private.pem", ".git/config", "missing.png"):
                res, err = bridge.resolve_attachable_path(bad, cwd)
                self.assertIsNone(res, f"should reject {bad}")
                self.assertIsNotNone(err)

        body, ctype = _encode_multipart(
            fields=[("type", "file"), ("name", "chart.png")],
            file_field="file",
            filename="chart.png",
            content_type="image/png",
            data=b"\x89PNGDATA",
        )
        self.assertIn("multipart/form-data; boundary=", ctype)
        # Sails/Skipper requires text fields before file payload
        self.assertLess(body.index(b'name="type"'), body.index(b'name="file"'))
        self.assertLess(body.index(b'name="name"'), body.index(b'name="file"'))
        self.assertIn(b"\x89PNGDATA", body)


class TestAgyLiveStreaming(unittest.TestCase):
    def _deltas(self, store, kind):
        return [
            args
            for _, args in store.appends
            if args["kind"] == kind and args.get("delta")
        ]

    def _step(self, **su) -> dict:
        return {"event": "step_update", "step_update": su}

    def test_reasoning_delta_tolerates_all_known_fields(self):
        for field in (
            "reasoning_delta",
            "thought_delta",
            "thinking_delta",
            "reasoning_content",
            "thought",
            "reasoning",
        ):
            self.assertEqual(_agy_reasoning_delta({field: "x"}), "x", field)
        # Priority order prevents double-counting aliases and non-strings are ignored.
        self.assertEqual(
            _agy_reasoning_delta({"reasoning": "a", "reasoning_content": "b"}), "b"
        )
        self.assertEqual(_agy_reasoning_delta({"reasoning": {"nested": 1}, "text_delta": "t"}), "")

    def test_step_updates_map_reasoning_and_text_with_stable_keys(self):
        store = _FakeLiveStore()
        tracker = _AgyStreamTracker(store, card_id="9")
        tracker.handle({"event": "init", "conversation_id": "conv-1"})
        self.assertEqual(store.begun[0][0], "conv-1")
        self.assertEqual(store.begun[0][1]["agent"], "agy")
        self.assertEqual(store.begun[0][1]["card_id"], "9")

        tracker.handle(
            self._step(
                conversation_id="conv-1",
                step_index=3,
                state="ACTIVE",
                step_type="agent_response",
                reasoning_delta="pondering ",
                text_delta="Hi",
            )
        )
        tracker.handle(
            self._step(
                conversation_id="conv-1",
                step_index=3,
                state="ACTIVE",
                step_type="agent_response",
                thought_delta="deeply",
                text_delta=" there",
            )
        )
        tracker.handle(
            self._step(
                conversation_id="conv-1",
                step_index=3,
                state="DONE",
                step_type="agent_response",
                text_delta="!",
            )
        )

        reasoning = self._deltas(store, "reasoning")
        self.assertEqual("".join(a["delta"] for a in reasoning), "pondering deeply")
        self.assertEqual({a["key"] for a in reasoning}, {"agy:3:reasoning"})

        text = self._deltas(store, "text")
        self.assertEqual("".join(a["delta"] for a in text), "Hi there!")
        self.assertEqual({a["key"] for a in text}, {"agy:3:text"})
        self.assertTrue(
            any(args["key"] == "agy:3:text" and args.get("done") for _, args in store.appends)
        )

    def test_no_reasoning_entries_without_reasoning_fields(self):
        store = _FakeLiveStore()
        tracker = _AgyStreamTracker(store, card_id="9")
        tracker.handle({"event": "init", "conversation_id": "conv-1"})
        tracker.handle(
            self._step(
                conversation_id="conv-1",
                step_index=1,
                state="ACTIVE",
                step_type="agent_response",
                text_delta="only text",
            )
        )
        self.assertFalse(any(args["kind"] == "reasoning" for _, args in store.appends))
        self.assertEqual("".join(a["delta"] for a in self._deltas(store, "text")), "only text")

    def test_tool_events_use_call_id_when_present(self):
        store = _FakeLiveStore()
        tracker = _AgyStreamTracker(store, card_id="9")
        tracker.handle({"event": "init", "conversation_id": "conv-1"})
        tracker.handle(
            self._step(
                conversation_id="conv-1",
                step_index=4,
                state="ACTIVE",
                step_type="tool",
                tool_name="run_command",
                tool_call_id="call-1",
            )
        )
        tracker.handle(
            self._step(
                conversation_id="conv-1",
                step_index=4,
                state="DONE",
                step_type="tool",
                tool_name="run_command",
                tool_call_id="call-1",
            )
        )
        tools = [args for _, args in store.appends if args["kind"] == "tool"]
        self.assertEqual({a["key"] for a in tools}, {"tool:call-1"})
        self.assertTrue(any(a.get("tool") == "run_command" for a in tools))
        self.assertTrue(any(a.get("done") for a in tools))

    def test_deltas_buffer_until_conversation_known(self):
        store = _FakeLiveStore()
        tracker = _AgyStreamTracker(store, card_id="9")
        tracker.handle(
            self._step(step_index=1, state="ACTIVE", step_type="agent_response", text_delta="early")
        )
        self.assertEqual(store.appends, [])
        self.assertEqual(store.begun, [])

        tracker.handle({"event": "init", "conversation_id": "conv-late"})
        self.assertEqual(store.begun[0][0], "conv-late")
        self.assertEqual("".join(a["delta"] for a in self._deltas(store, "text")), "early")

    def test_run_streaming_feeds_live_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            events = [
                {"event": "init", "conversation_id": "conv-live"},
                self._step(
                    conversation_id="conv-live",
                    step_index=2,
                    state="ACTIVE",
                    step_type="agent_response",
                    reasoning_delta="weighing",
                    text_delta="Answer",
                ),
                self._step(
                    conversation_id="conv-live",
                    step_index=2,
                    state="DONE",
                    step_type="agent_response",
                    text_delta=".",
                ),
                {"event": "result", "result": {"conversation_id": "conv-live", "status": "SUCCESS", "response": "Answer."}},
            ]
            fake_cmd = [
                sys.executable,
                "-c",
                "print(" + repr("\n".join(json.dumps(e) for e in events)) + ")",
            ]
            store = _FakeLiveStore()
            agent = AgyAgent(agy_bin=sys.executable, base_env={})
            with mock.patch("providers.agy.STORE", store):
                res = agent._run_streaming(
                    cmd=fake_cmd,
                    cwd=tmp_path,
                    env={},
                    timeout=30,
                    procs=set(),
                    log_dir=tmp_path,
                    card_id="9",
                )
            self.assertFalse(res.is_error)
            self.assertEqual(store.begun[0][0], "conv-live")
            self.assertEqual("".join(a["delta"] for a in self._deltas(store, "reasoning")), "weighing")
            self.assertEqual("".join(a["delta"] for a in self._deltas(store, "text")), "Answer.")

    def test_run_task_ends_live_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            events = [
                {"event": "init", "conversation_id": "conv-end"},
                {"event": "result", "result": {"conversation_id": "conv-end", "status": "SUCCESS", "response": "ok"}},
            ]
            script = tmp_path / "fake-agy"
            script.write_text(
                "#!/usr/bin/env python3\nimport json\n"
                + "".join(f"print(json.dumps({e!r}))\n" for e in events),
                encoding="utf-8",
            )
            script.chmod(0o755)
            store = _FakeLiveStore()
            agent = AgyAgent(agy_bin=str(script), base_env={})
            with mock.patch("providers.agy.STORE", store):
                res = agent.run_task(
                    task=Task(id="9", title="T"),
                    session_id=None,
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
            self.assertEqual(store.ended[0][0], "conv-end")


if __name__ == "__main__":
    unittest.main()
