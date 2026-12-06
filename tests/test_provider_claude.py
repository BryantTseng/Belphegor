"""Claude Code provider: docker/host command construction and skills discovery."""

from __future__ import annotations

import json
import os
import subprocess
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
    _worktree_git_mount,
    resolve_skills_dir,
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
    def test_docker_cmd_uses_proxy_token_not_real_secret_and_mounts_azure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "work"
            cwd.mkdir()
            azure_dir = tmp_path / "azure-copy"
            azure_dir.mkdir()
            state_root = tmp_path / "state-root"

            agent = ClaudeAgent(
                claude_bin="/usr/local/bin/claude",
                mode="docker",
                state_root=state_root,
                docker_net="host",
                docker_user="0:0",
                base_env={
                    "CLAUDE_OAUTH_TOKEN": "real-token-must-never-leak",
                    "PLANKA_DB_PASSWORD": "db-password-must-not-leak",
                    "PLANKA_SECRET_KEY": "secret-key-must-not-leak",
                    "PLANKA_ADMIN_PASSWORD": "admin-password-must-not-leak",
                },
            )
            task = Task(id="99", title="Test card")
            cmd = agent._build_docker_cmd(
                task=task,
                session_id="11111111-2222-3333-4444-555555555555",
                prompt="Do the thing",
                system_instructions="Be concise.",
                resume=False,
                cwd=cwd,
                env_extra={
                    "GH_TOKEN": "gh-temp-tok",
                    "AZURE_CONFIG_DIR": str(azure_dir),
                    "CARGO_TARGET_DIR": "/host/target",
                },
                run_token="per-run-proxy-secret",
                tmp_dir=tmp_path,
                container_name="kanban-task-99-abcd",
            )

            self.assertIn("--net=host", cmd)
            self.assertIn("--user", cmd)
            self.assertIn("0:0", cmd)
            self.assertIn("--session-id", cmd)
            self.assertIn(f"{azure_dir}:/home/agent/.azure", cmd)
            self.assertIn(f"{cwd}:/work", cmd)

            env_text = (tmp_path / "env").read_text(encoding="utf-8")
            self.assertIn("CLAUDE_CODE_OAUTH_TOKEN=per-run-proxy-secret", env_text)
            self.assertIn("ANTHROPIC_BASE_URL=http://127.0.0.1:8788", env_text)
            self.assertIn("GH_TOKEN=gh-temp-tok", env_text)
            self.assertNotIn("real-token-must-never-leak", env_text)
            self.assertNotIn("db-password-must-not-leak", env_text)
            self.assertNotIn("secret-key-must-not-leak", env_text)
            self.assertNotIn("admin-password-must-not-leak", env_text)
            self.assertNotIn("CARGO_TARGET_DIR", env_text)

    def test_worktree_git_mount_includes_parent_git_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            repo = tmp_path / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(
                ["git", "-c", "user.name=test", "-c", "user.email=t@t", "commit", "--allow-empty", "-q", "-m", "init"],
                cwd=repo,
                check=True,
            )
            wt = tmp_path / "wt"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "feat/x", str(wt)], capture_output=True, check=True)

            workdir, mounts = _worktree_git_mount(wt)
            self.assertEqual(workdir, str(wt))
            self.assertIn(f"{wt}:{wt}", mounts)
            self.assertIn(f"{repo / '.git'}:{repo / '.git'}", mounts)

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
            agent = ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={})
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
            agent = ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={})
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


class TestClaudeSharedSkillsDiscovery(unittest.TestCase):
    def test_resolve_skills_dir_env_override_honored(self):
        with tempfile.TemporaryDirectory() as tmp:
            skills = Path(tmp) / "my-skills"
            skills.mkdir()
            self.assertEqual(resolve_skills_dir({"KB_SKILLS_DIR": str(skills)}), skills)
            # Tilde expansion is applied to the override.
            self.assertEqual(resolve_skills_dir({"KB_SKILLS_DIR": "~"}), Path("~").expanduser())

    def test_resolve_skills_dir_prefers_repo_skills(self):
        from unittest import mock

        repo_skills = Path(__file__).resolve().parents[1] / "skills"
        self.assertTrue(repo_skills.is_dir())
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch("providers.claude.Path.home", return_value=home):
                self.assertEqual(resolve_skills_dir({}), repo_skills)
                # A stale override that is not a directory falls through.
                self.assertEqual(
                    resolve_skills_dir({"KB_SKILLS_DIR": "/no/such/skills"}), repo_skills
                )

    def test_resolve_skills_dir_falls_back_to_dotfiles_shared(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            dotfiles_shared = home / "workspace" / "dotfiles" / "skills" / "shared"
            dotfiles_shared.mkdir(parents=True)
            # Fake a repo checkout with no skills/ directory of its own.
            fake_file = root / "repo" / "providers" / "claude.py"
            fake_file.parent.mkdir(parents=True)
            with mock.patch("providers.claude.Path.home", return_value=home), mock.patch(
                "providers.claude.__file__", str(fake_file)
            ):
                self.assertEqual(resolve_skills_dir({}), dotfiles_shared)
                self.assertEqual(
                    resolve_skills_dir({"KB_SKILLS_DIR": "/no/such/skills"}), dotfiles_shared
                )

    def test_resolve_skills_dir_env_override_wins(self):
        from unittest import mock

        repo_skills = Path(__file__).resolve().parents[1] / "skills"
        with tempfile.TemporaryDirectory() as tmp:
            merged = Path(tmp) / "merged-skills"
            merged.mkdir()
            home = Path(tmp) / "home"
            dotfiles_shared = home / "workspace" / "dotfiles" / "skills" / "shared"
            dotfiles_shared.mkdir(parents=True)
            with mock.patch("providers.claude.Path.home", return_value=home):
                self.assertEqual(
                    resolve_skills_dir({"KB_SKILLS_DIR": str(merged)}), merged
                )
            self.assertNotEqual(merged, repo_skills)

    def test_resolve_skills_dir_none_when_neither_exists(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fake_file = home / "a" / "b" / "claude.py"
            with mock.patch("providers.claude.Path.home", return_value=home), mock.patch(
                "providers.claude.__file__", str(fake_file)
            ):
                self.assertIsNone(resolve_skills_dir({}))
                self.assertIsNone(resolve_skills_dir({"KB_SKILLS_DIR": "/no/such/skills"}))

    def test_docker_cmd_mounts_shared_skills_after_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "work"
            cwd.mkdir()
            skills = tmp_path / "skills"
            skills.mkdir()

            agent = ClaudeAgent(
                claude_bin="/usr/local/bin/claude",
                mode="docker",
                state_root=tmp_path / "state-root",
                docker_net="host",
                base_env={"KB_SKILLS_DIR": str(skills)},
            )
            cmd = agent._build_docker_cmd(
                task=Task(id="7", title="Skills card"),
                session_id="11111111-2222-3333-4444-555555555555",
                prompt="Do the thing",
                system_instructions="Be concise.",
                resume=False,
                cwd=cwd,
                env_extra={},
                run_token="tok",
                tmp_dir=tmp_path,
                container_name="kanban-task-7-abcd",
            )
            mount = f"{skills}:/home/agent/.claude/skills:ro"
            self.assertIn(mount, cmd)
            # Nested mount order: skills must come after the state_dir mount.
            state_idx = next(i for i, a in enumerate(cmd) if a.endswith(":/home/agent/.claude"))
            self.assertLess(state_idx, cmd.index(mount))

    def test_docker_cmd_omits_skills_mount_when_unavailable(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "work"
            cwd.mkdir()

            agent = ClaudeAgent(
                claude_bin="/usr/local/bin/claude",
                mode="docker",
                state_root=tmp_path / "state-root",
                docker_net="host",
                base_env={},
            )
            with mock.patch("providers.claude.resolve_skills_dir", return_value=None):
                cmd = agent._build_docker_cmd(
                    task=Task(id="8", title="No skills"),
                    session_id="11111111-2222-3333-4444-555555555555",
                    prompt="Do the thing",
                    system_instructions="Be concise.",
                    resume=False,
                    cwd=cwd,
                    env_extra={},
                    run_token="tok",
                    tmp_dir=tmp_path,
                    container_name="kanban-task-8-abcd",
                )
            self.assertFalse(any(":/home/agent/.claude/skills" in a for a in cmd))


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
            agent = ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={})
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
        agent = ClaudeAgent(claude_bin="/usr/bin/claude", mode="host", base_env={})
        host_cmd = agent._build_host_cmd("sid", "prompt", "system", False)
        self.assertIn("--include-partial-messages", host_cmd)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "work"
            cwd.mkdir()
            docker_agent = ClaudeAgent(
                claude_bin="/usr/bin/claude",
                mode="docker",
                state_root=tmp_path / "state",
                docker_net="host",
                base_env={},
            )
            docker_cmd = docker_agent._build_docker_cmd(
                task=Task(id="1", title="T"),
                session_id="sid",
                prompt="prompt",
                system_instructions="system",
                resume=False,
                cwd=cwd,
                env_extra={},
                run_token="tok",
                tmp_dir=tmp_path,
                container_name="kanban-task-1-abcd",
            )
            self.assertIn("--include-partial-messages", docker_cmd)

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
            agent = ClaudeAgent(claude_bin=str(script), mode="host", base_env={})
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
