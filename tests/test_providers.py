"""Fast, isolated unit tests for kb-agent providers (no network or live API calls)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers import (
    Attachment,
    ModelUsage,
    Task,
    estimate_model_cost_usd,
    format_usage_summary,
    is_valid_proxy_token,
    load_agent_provider,
    register_proxy_token,
    unregister_proxy_token,
)
from providers.agy import AgyAgent
from providers.claude import ClaudeAgent, _worktree_git_mount, resolve_skills_dir
from providers.planka import HEX_TO_PLANKA_COLOR, PlankaBoard, SESSION_TAG_RE, _encode_multipart


class TestProviderLoadingAndRegistry(unittest.TestCase):
    def test_load_agy_and_claude_providers(self):
        agy = load_agent_provider("agy", {"AGY_BIN": "/usr/bin/agy"})
        self.assertIsInstance(agy, AgyAgent)
        self.assertFalse(agy.needs_auth_proxy)

        claude_docker = load_agent_provider("claude", {"KB_CLAUDE_MODE": "docker"})
        self.assertIsInstance(claude_docker, ClaudeAgent)
        self.assertTrue(claude_docker.needs_auth_proxy)

        claude_host = load_agent_provider("claude", {"KB_CLAUDE_MODE": "host"})
        self.assertIsInstance(claude_host, ClaudeAgent)
        self.assertFalse(claude_host.needs_auth_proxy)

    def test_proxy_token_lifecycle(self):
        tok = "ephemeral-test-token-123"
        self.assertFalse(is_valid_proxy_token(tok))
        self.assertFalse(is_valid_proxy_token(""))
        register_proxy_token(tok, "task-42")
        self.assertTrue(is_valid_proxy_token(tok))
        unregister_proxy_token(tok)
        self.assertFalse(is_valid_proxy_token(tok))

    def test_secrets_stripped_from_agent_base_env(self):
        dirty_env = {
            "PATH": "/usr/bin",
            "PLANKA_API_KEY": "secret-planka",
            "PLANKA_BOT_API_KEY": "secret-bot",
            "PLANKA_DB_PASSWORD": "secret-db",
            "PLANKA_SECRET_KEY": "secret-key",
            "PLANKA_ADMIN_PASSWORD": "secret-admin",
            "WEBHOOK_SECRET": "secret-hook",
            "CLAUDE_OAUTH_TOKEN": "secret-oauth",
            "TEAMS_WEBHOOK_URL": "https://secret",
            "OPENROUTER_API_KEY": "sk-or-secret",
            "SAFE_VAR": "keep-me",
        }
        secret_keys = (
            "PLANKA_API_KEY",
            "PLANKA_BOT_API_KEY",
            "PLANKA_DB_PASSWORD",
            "PLANKA_SECRET_KEY",
            "PLANKA_ADMIN_PASSWORD",
            "WEBHOOK_SECRET",
            "CLAUDE_OAUTH_TOKEN",
            "TEAMS_WEBHOOK_URL",
            "OPENROUTER_API_KEY",
        )
        for name in ("agy", "claude"):
            agent = load_agent_provider(name, dirty_env)
            for secret_key in secret_keys:
                self.assertNotIn(secret_key, agent.base_env)
            self.assertEqual(agent.base_env.get("SAFE_VAR"), "keep-me")

        from unittest import mock

        with mock.patch.dict(os.environ, dirty_env, clear=True):
            for name in ("agy", "claude"):
                agent = load_agent_provider(name, {})
                for secret_key in secret_keys:
                    self.assertNotIn(secret_key, agent.base_env)
                self.assertEqual(agent.base_env.get("SAFE_VAR"), "keep-me")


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
                    ("Subagents & Tasks", "[subagent] Check auth flow (Explore)", False),
                    ("Subagents & Tasks", "[subagent] Explore flaky check", False),
                    ("Subagents & Tasks", "Write tests", False),
                    ("Subagents & Tasks", "Update docs", False),
                    ("Subagents & Tasks", "[subagent] Check auth flow (Explore)", True),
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

    def test_extract_checklists_and_done_command_regex(self):
        import os
        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge
        from kb_agent import runtime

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
        from kb_agent import runtime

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


class TestPlankaBoardFromEnv(unittest.TestCase):
    def test_empty_webhook_url_falls_back_to_port(self):
        board = PlankaBoard.from_env(
            {
                "KB_PORT": "9123",
                "PLANKA_API_KEY": "api-key",
                "WEBHOOK_SECRET": "secret",
                "PLANKA_WEBHOOK_URL": "",
            }
        )
        self.assertEqual(board.webhook_url, "http://127.0.0.1:9123/planka")


class TestPlankaSessionTagCompat(unittest.TestCase):
    def test_session_tag_matches_agy_claude_and_kanban(self):
        for prefix in ("agy", "claude", "kanban"):
            m = SESSION_TAG_RE.search(f"Body text\n\n<!-- {prefix}-session:abc-123 -->")
            self.assertIsNotNone(m, f"failed for prefix {prefix}")
            self.assertEqual(m.group(1), "abc-123")

    def test_bot_api_key_used_for_moves_checklists_and_ignores_self_echo(self):
        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        calls: list[tuple[str, str, str | None]] = []

        def fake_api(method: str, path: str, payload=None, *, api_key=None):
            calls.append((method, path, api_key))
            if path == "/boards/b1":
                return {"included": {"lists": [{"id": "l2", "name": "Pending", "type": "active"}]}}
            if path == "/cards/c1" and method == "GET":
                return {"item": {"id": "c1", "boardId": "b1", "description": "hi"}, "included": {"taskLists": [], "tasks": []}}
            if path == "/cards/c1/task-lists":
                return {"item": {"id": "tl1", "name": "Subagents & Tasks"}}
            if path == "/task-lists/tl1/tasks":
                return {"item": {"id": "t1", "name": "[subagent] x", "isCompleted": False}}
            return {"item": {}}

        board._api = fake_api  # type: ignore[method-assign]
        t = Task(id="c1", title="Card", project_id="b1")
        self.assertTrue(board.move_to(t, "Pending"))
        board.sync_checklist("c1", "Subagents & Tasks", [("[subagent] x", False)])
        board.attach_session_label("c1", "sess-1", "session:", "grey")

        mut_keys = {k for m, _, k in calls if m in ("POST", "PATCH", "DELETE")}
        self.assertEqual(mut_keys, {"bot-key"})

        # Bot self-echo cardUpdate is ignored; human cardUpdate is processed
        bot_ev = board.parse_webhook(
            {"authorization": "Bearer sec"},
            json.dumps({"event": "cardUpdate", "data": {"item": {"id": "c1"}}, "user": {"username": "agy"}}).encode(),
        )
        self.assertIsNone(bot_ev)
        human_ev = board.parse_webhook(
            {"authorization": "Bearer sec"},
            json.dumps({"event": "cardUpdate", "data": {"item": {"id": "c1"}}, "user": {"username": "bryant"}}).encode(),
        )
        self.assertIsNotNone(human_ev)
        assert human_ev is not None
        self.assertEqual(human_ev.task_id, "c1")

    def test_planka_complete_checklists_filtered_and_all(self):
        from providers.planka import PlankaBoard

        board = PlankaBoard(
            base_url="http://localhost:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        patched: list[tuple[str, dict, str | None]] = []

        def fake_api(method: str, path: str, payload=None, *, api_key=None):
            if method == "GET" and path == "/cards/c1":
                return {
                    "item": {"id": "c1", "boardId": "b1"},
                    "included": {
                        "taskLists": [
                            {"id": "tl1", "name": "Subagents & Tasks"},
                            {"id": "tl2", "name": "Implementation"},
                        ],
                        "tasks": [
                            {"id": "t1", "taskListId": "tl1", "name": "[cmd] cargo test", "isCompleted": False},
                            {"id": "t2", "taskListId": "tl1", "name": "[subagent] review", "isCompleted": True},
                            {"id": "t3", "taskListId": "tl2", "name": "Open PR", "isCompleted": False},
                        ],
                    },
                }
            if method == "PATCH":
                patched.append((path, payload, api_key))
            return {"item": {}}

        board._api = fake_api  # type: ignore[method-assign]
        # Filtered: only Subagents & Tasks incomplete item (t1) is patched
        self.assertEqual(board.complete_checklists("c1", {"Subagents & Tasks"}), 1)
        self.assertEqual(patched, [("/tasks/t1", {"isCompleted": True}, "bot-key")])

        # Unfiltered: both incomplete items (t1, t3) are patched; already-completed t2 is skipped
        patched.clear()
        self.assertEqual(board.complete_checklists("c1"), 2)
        self.assertEqual(
            patched,
            [
                ("/tasks/t1", {"isCompleted": True}, "bot-key"),
                ("/tasks/t3", {"isCompleted": True}, "bot-key"),
            ],
        )

    def test_planka_open_checklist_items(self):
        from providers.planka import PlankaBoard

        board = PlankaBoard(
            base_url="http://localhost:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        board._api = lambda method, path, payload=None, *, api_key=None: {  # type: ignore[method-assign]
            "included": {
                "tasks": [
                    {"id": "t1", "name": "Done item", "isCompleted": True},
                    {"id": "t2", "name": " Open item ", "isCompleted": False},
                ]
            }
        }
        self.assertEqual(board.open_checklist_items("c1"), ["Open item"])

        board._api = lambda method, path, payload=None, *, api_key=None: {  # type: ignore[method-assign]
            "included": {
                "taskLists": [
                    {"id": "l1", "name": "Subagents & Tasks"},
                    {"id": "l2", "name": "Delivery"},
                ],
                "tasks": [
                    {"id": "t1", "name": "Sub open", "isCompleted": False, "taskListId": "l1"},
                    {"id": "t2", "name": "Ship it", "isCompleted": False, "taskListId": "l2"},
                ],
            }
        }
        self.assertEqual(
            board.open_checklist_items("c1", exclude_lists={"Subagents & Tasks"}),
            ["Ship it"],
        )
        self.assertEqual(board.open_checklist_items("c1"), ["Sub open", "Ship it"])

    def test_planka_upload_attachment_url_and_headers(self):
        import io
        from unittest import mock

        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        seen_req = []

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=60):
            seen_req.append(req)
            return _FakeResp(
                json.dumps(
                    {
                        "item": {
                            "id": "att1",
                            "name": "Badge",
                            "type": "file",
                            "data": {"url": "http://localhost:3000/attachments/att1/download/badge.png", "mimeType": "image/png", "sizeInBytes": 8, "image": {"width": 1, "height": 1}},
                        }
                    }
                ).encode()
            )

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "badge.png"
            p.write_bytes(b"\x89PNGDATA")
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                att = board.upload_attachment("c1", p, name="Badge")
            self.assertIsNotNone(att)
            assert att is not None
            self.assertEqual(att.id, "att1")
            self.assertTrue(att.is_image)
            self.assertEqual(seen_req[0].full_url, "http://127.0.0.1:3000/api/cards/c1/attachments")
            self.assertEqual(seen_req[0].headers.get("X-api-key"), "bot-key")

    def test_provider_specific_session_marker(self):
        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="claude",
        )
        patched_descs: list[str] = []

        def fake_api(method: str, path: str, payload=None, *, api_key=None):
            if method == "GET":
                return {"item": {"id": "c1", "description": "Card body"}}
            if method == "PATCH":
                patched_descs.append(payload["description"])
                return {"item": {}}
            return {}

        board._api = fake_api  # type: ignore[method-assign]
        board.attach_session_label("c1", "sess-claude", "session:", "grey", provider="claude")
        board.attach_session_label("c1", "sess-agy", "session:", "grey", provider="agy")
        self.assertEqual(patched_descs[0], "Card body\n\n<!-- claude-session:sess-claude -->")
        self.assertEqual(patched_descs[1], "Card body\n\n<!-- agy-session:sess-agy -->")

    def test_all_mapped_planka_label_colors_are_valid(self):
        # Exact Label.COLORS allowlist from Planka v2 /app/api/models/Label.js
        valid_colors = {
            "muddy-grey", "autumn-leafs", "morning-sky", "antique-blue", "egg-yellow",
            "desert-sand", "dark-granite", "fresh-salad", "lagoon-blue", "midnight-blue",
            "light-orange", "pumpkin-orange", "light-concrete", "sunny-grass", "navy-blue",
            "lilac-eyes", "apricot-red", "orange-peel", "silver-glint", "bright-moss",
            "deep-ocean", "summer-sky", "berry-red", "light-cocoa", "grey-stone",
            "tank-green", "coral-green", "sugar-plum", "pink-tulip", "shady-rust",
            "wet-rock", "wet-moss", "turquoise-sea", "lavender-fields", "piggy-red",
            "light-mud", "gun-metal", "modern-green", "french-coast", "sweet-lilac",
        }
        for hx, color in HEX_TO_PLANKA_COLOR.items():
            self.assertIn(color, valid_colors, f"invalid Planka v2 color {color!r} for #{hx}")


class TestPlankaChecklistReplace(unittest.TestCase):
    """`sync_checklist(..., replace=...)` reconciliation semantics."""

    def _board_with(self, tasks):
        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        calls: list[tuple[str, str, dict | None, str | None]] = []

        def fake_api(method: str, path: str, payload=None, *, api_key=None):
            calls.append((method, path, payload, api_key))
            if method == "GET" and path == "/cards/c1":
                return {
                    "item": {"id": "c1", "boardId": "b1"},
                    "included": {
                        "taskLists": [{"id": "tl1", "name": "Implementation"}],
                        "tasks": tasks,
                    },
                }
            if method == "POST" and path == "/task-lists/tl1/tasks":
                return {"item": {"id": "created-1", "name": (payload or {}).get("name"), "isCompleted": False}}
            if method == "POST" and path == "/cards/c1/task-lists":
                return {"item": {"id": "tl-new", "name": (payload or {}).get("name")}}
            return {"item": {}}

        board._api = fake_api  # type: ignore[method-assign]
        return board, calls

    def test_replace_renamed_item_deletes_old_and_posts_new(self):
        board, calls = self._board_with(
            [{"id": "old1", "taskListId": "tl1", "name": "Old wording", "isCompleted": False}]
        )
        board.sync_checklist("c1", "Implementation", [("New wording", False)], replace=True)
        deletes = [p for m, p, _, _ in calls if m == "DELETE"]
        posts = [(p, pl) for m, p, pl, _ in calls if m == "POST" and p == "/task-lists/tl1/tasks"]
        self.assertEqual(deletes, ["/tasks/old1"])
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1]["name"], "New wording")
        # Rename is a delete+create, never an in-place PATCH that would leave a duplicate.
        self.assertFalse([p for m, p, _, _ in calls if m == "PATCH"])

    def test_append_only_never_deletes(self):
        board, calls = self._board_with(
            [{"id": "t1", "taskListId": "tl1", "name": "Existing", "isCompleted": False}]
        )
        board.sync_checklist("c1", "Implementation", [("Brand new", False)])
        self.assertFalse([p for m, p, _, _ in calls if m == "DELETE"])
        posts = [(p, pl) for m, p, pl, _ in calls if m == "POST" and p == "/task-lists/tl1/tasks"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1]["name"], "Brand new")

    def test_replace_empty_clears_list(self):
        board, calls = self._board_with(
            [
                {"id": "t1", "taskListId": "tl1", "name": "One", "isCompleted": False},
                {"id": "t2", "taskListId": "tl1", "name": "Two", "isCompleted": True},
            ]
        )
        board.sync_checklist("c1", "Implementation", [], replace=True)
        deletes = sorted(p for m, p, _, _ in calls if m == "DELETE")
        self.assertEqual(deletes, ["/tasks/t1", "/tasks/t2"])
        # No new item and no new list created.
        self.assertFalse([p for m, p, _, _ in calls if m == "POST"])

    def test_replace_empty_missing_list_is_noop(self):
        board, calls = self._board_with([])
        board.sync_checklist("c1", "Does Not Exist", [], replace=True)
        self.assertFalse([p for m, p, _, _ in calls if m in ("POST", "DELETE", "PATCH")])

    def test_replace_missing_id_does_not_raise_and_skips_delete(self):
        board, calls = self._board_with(
            [
                {"taskListId": "tl1", "name": "ghost", "isCompleted": False},
                {"id": "t1", "taskListId": "tl1", "name": "Stale", "isCompleted": False},
            ]
        )
        board.sync_checklist("c1", "Implementation", [("Kept", False)], replace=True)
        deletes = [p for m, p, _, _ in calls if m == "DELETE"]
        self.assertEqual(deletes, ["/tasks/t1"])

    def test_is_reserved_checklist_detects_live_list(self):
        import os
        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge
        from kb_agent import runtime

        self.assertTrue(bridge._is_reserved_checklist("Subagents & Tasks"))
        self.assertTrue(bridge._is_reserved_checklist("subagents & tasks"))
        self.assertTrue(bridge._is_reserved_checklist("  SUBAGENTS & TASKS  "))
        self.assertFalse(bridge._is_reserved_checklist("Implementation"))

    def test_extract_checklists_empty_block_clears(self):
        import os
        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge
        from kb_agent import runtime

        raw = "Summary of work.\n\nCHECKLIST: Implementation\n\nAll ready for your review."
        cleaned, cls = bridge.extract_checklists(raw)
        self.assertEqual(cls, [("Implementation", [])])
        self.assertNotIn("CHECKLIST:", cleaned)
        self.assertIn("Summary of work.", cleaned)
        self.assertIn("All ready for your review.", cleaned)


class TestCrossPlatformWorkdirBacklogAndSubagentAudits(unittest.TestCase):
    def test_agent_workdir_for_agy_and_claude_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            scratch = root / "scratch"
            scratch.mkdir()

            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-q", "-m", "init"],
                cwd=repo,
                check=True,
            )
            wt = root / "wt"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "feat/wt", str(wt)], capture_output=True, check=True)

            agy = AgyAgent(agy_bin=sys.executable, base_env={})
            self.assertEqual(agy.agent_workdir(scratch), scratch)

            claude_host = ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={})
            self.assertEqual(claude_host.agent_workdir(scratch), scratch)

            claude_docker = ClaudeAgent(claude_bin=sys.executable, mode="docker", base_env={})
            self.assertEqual(claude_docker.agent_workdir(scratch), Path("/work"))
            self.assertEqual(claude_docker.agent_workdir(wt), wt)

    def test_docker_workdir_mapping_for_inbound_and_outbound_attachments(self):
        import os

        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge
        from kb_agent import runtime

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cwd = root / "task"
            (cwd / "out").mkdir(parents=True)
            (cwd / ".kanban-attachments").mkdir(parents=True)
            chart = cwd / "out" / "chart.png"
            chart.write_bytes(b"\x89PNGDATA")
            inbound = cwd / ".kanban-attachments" / "123456-spec.png"
            inbound.write_bytes(b"\x89PNGIN")
            outside = root / "secret.txt"
            outside.write_text("nope", encoding="utf-8")

            # Container path `/work/out/chart.png` maps cleanly to host `cwd/out/chart.png`
            res, err = bridge.resolve_attachable_path("/work/out/chart.png", cwd, agent_cwd=Path("/work"))
            self.assertIsNone(err)
            self.assertEqual(res, chart)

            # Traversal climbing out of `/work` is still rejected
            res, err = bridge.resolve_attachable_path("/work/../secret.txt", cwd, agent_cwd=Path("/work"))
            self.assertIsNone(res)
            self.assertIsNotNone(err)

            # Inbound prompt block renders `/work/.kanban-attachments/...` in Docker mode
            block = bridge.format_inbound_attachments(
                [Attachment(id="1", name="spec.png", kind="file", is_image=True, size_bytes=6, local_path=inbound)],
                host_cwd=cwd,
                agent_cwd=Path("/work"),
            )
            self.assertIn("`/work/.kanban-attachments/123456-spec.png`", block)

    def test_backlog_parking_ignores_cards_in_backlog(self):
        import os
        from unittest import mock

        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge
        from kb_agent import runtime

        t = Task(id="7", title="Draft", project_id="b1")
        fake_backlog = mock.Mock(current_bucket=mock.Mock(return_value="backlog"))
        with mock.patch.object(runtime, "BOARD", fake_backlog, create=True):
            self.assertTrue(bridge.is_parked_in_backlog(t))
            self.assertFalse(bridge.needs_work(t))
        fake_todo = mock.Mock(current_bucket=mock.Mock(return_value="to-do"))
        with mock.patch.object(runtime, "BOARD", fake_todo, create=True):
            self.assertFalse(bridge.is_parked_in_backlog(t))

    def test_claude_subagent_audit_extraction_separates_parent_and_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "tu_parent", "name": "Read", "input": {"file_path": "/work/a.py"}},
                            {
                                "type": "tool_use",
                                "id": "tu_sub",
                                "name": "Agent",
                                "input": {
                                    "description": "Audit deps",
                                    "subagent_type": "Explore",
                                    "prompt": "Check Cargo.toml for risky deps",
                                },
                            },
                        ]
                    },
                },
                {
                    "type": "assistant",
                    "parent_tool_use_id": "tu_sub",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "tu_child_1", "name": "Bash", "input": {"command": "cargo tree"}},
                        ]
                    },
                },
                {
                    "type": "user",
                    "parent_tool_use_id": "tu_sub",
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "tu_child_1", "is_error": True},
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_sub",
                                "content": [{"type": "text", "text": "No risky deps found."}],
                            }
                        ]
                    },
                },
            ]
            (log_dir / "sess-sub.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")

            agent = ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={}, state_root=log_dir / "state")
            parent_calls = agent.extract_tool_calls("sess-sub", log_dir)
            self.assertEqual(len(parent_calls), 2)
            self.assertFalse(any("cargo tree" in c for c in parent_calls))

            subs = agent.extract_subagent_audits("sess-sub", log_dir)
            self.assertEqual(len(subs), 1)
            self.assertEqual(subs[0].name, "Audit deps (Explore)")
            self.assertEqual(subs[0].prompt, "Check Cargo.toml for risky deps")
            self.assertEqual(len(subs[0].tool_calls), 1)
            self.assertIn("- Bash [ERROR/DENIED]:", subs[0].tool_calls[0])
            self.assertEqual(subs[0].final_report, "No risky deps found.")

    def test_agy_subagent_audit_extraction_reads_child_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child_log = root / "child-transcript.jsonl"
            child_steps = [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls -la"}}],
                },
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "ok"},
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {"name": "send_message", "args": {"Message": '"Only .git exists."', "Recipient": '"parent"'}}
                    ],
                },
            ]
            child_log.write_text("\n".join(json.dumps(s) for s in child_steps), encoding="utf-8")

            parent_events = [
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "parent-1",
                        "step_index": 2,
                        "state": "DONE",
                        "step_type": "subagent",
                        "tool_name": "invoke_subagent",
                        "subagent_info": {
                            "subagents": [
                                {
                                    "type_name": "research",
                                    "role": "Smoke Test Researcher",
                                    "initial_prompt": "Inspect scratch dir",
                                    "conversation_id": "child-1",
                                    "log_uri": f"file://{child_log}",
                                }
                            ]
                        },
                    },
                }
            ]
            (root / "parent-1.jsonl").write_text("\n".join(json.dumps(e) for e in parent_events), encoding="utf-8")

            agent = AgyAgent(agy_bin=sys.executable, base_env={})
            subs = agent.extract_subagent_audits("parent-1", root)
            self.assertEqual(len(subs), 1)
            self.assertEqual(subs[0].name, "Smoke Test Researcher")
            self.assertEqual(subs[0].prompt, "Inspect scratch dir")
            self.assertEqual(len(subs[0].tool_calls), 2)
            self.assertIn("- run_command:", subs[0].tool_calls[0])
            self.assertEqual(subs[0].final_report, "Only .git exists.")

    def test_claude_model_detection_and_reported_cost_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "model": "claude-sonnet-4-6",
                        "content": [{"type": "text", "text": "Working"}],
                        "usage": {"input_tokens": 1000, "output_tokens": 200},
                    },
                },
                {
                    "type": "assistant",
                    "parent_tool_use_id": "tu_sub",
                    "message": {
                        "id": "m2",
                        "model": "claude-haiku-4-5-20251001",
                        "content": [{"type": "text", "text": "Subagent"}],
                        "usage": {"input_tokens": 500, "output_tokens": 100},
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "Done.\nSTATUS: DONE",
                    "total_cost_usd": 0.0425,
                    "modelUsage": {
                        "claude-sonnet-4-6": {
                            "inputTokens": 1000,
                            "outputTokens": 200,
                            "cacheReadInputTokens": 4000,
                            "costUSD": 0.04,
                        },
                        "claude-haiku-4-5-20251001": {
                            "inputTokens": 500,
                            "outputTokens": 100,
                            "costUSD": 0.0025,
                        },
                    },
                },
            ]
            fake_cmd = [sys.executable, "-c", "print(" + repr("\n".join(json.dumps(e) for e in events)) + ")"]
            agent = ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={}, state_root=log_dir / "state")
            res = agent._run_streaming(
                cmd=fake_cmd,
                cwd=log_dir,
                env={},
                timeout=30,
                procs=set(),
                log_path=log_dir / "s-cost.jsonl",
                session_id="s-cost",
            )
            # Parent model is sonnet (not overridden by subagent haiku)
            self.assertEqual(res.model, "claude-sonnet-4-6")

            summary = agent.extract_usage_summary("s-cost", log_dir)
            self.assertAlmostEqual(summary.reported_cost_usd or 0.0, 0.0425, places=6)
            md = format_usage_summary(summary)
            self.assertIn("💰 **Estimated Cost:** **$0.0425**", md)
            self.assertIn("`claude-sonnet-4-6`", md)
            self.assertIn("reported by Claude Code", md)

    def test_agy_model_detection_and_usage_cost_estimation_with_subagents(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent_transcript = root / "parent-transcript.jsonl"
            parent_transcript.write_text(
                "\n".join(
                    json.dumps(x)
                    for x in [
                        {
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-4-hydrogen-medium",
                            "input_tokens": 10000,
                            "cache_read_tokens": 20000,
                            "output_tokens": 1000,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            child_transcript = root / "child-transcript.jsonl"
            child_transcript.write_text(
                "\n".join(
                    json.dumps(x)
                    for x in [
                        {
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-3.5-flash-lite",
                            "input_tokens": 5000,
                            "cache_read_tokens": 0,
                            "output_tokens": 500,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            parent_log = root / "agy-s1.jsonl"
            parent_log.write_text(
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "subagent",
                            "step_index": 2,
                            "state": "DONE",
                            "subagent_info": {
                                "subagents": [
                                    {"role": "Researcher", "conversation_id": "c1", "log_uri": f"file://{child_transcript}"}
                                ]
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            agent = AgyAgent(
                agy_bin=sys.executable,
                base_env={
                    "KB_STATE_ROOT": str(root),
                    "KB_PRICING_URL": "off",
                    "KB_MODEL_PRICING": json.dumps(
                        {
                            "gemini-4-hydrogen": [1.50, 7.50, 0.075, 0.0],
                            "gemini-3.5-flash-lite": [0.30, 2.50, 0.03, 0.0],
                        }
                    ),
                },
            )
            with mock.patch.object(AgyAgent, "_transcript_path", return_value=parent_transcript):
                self.assertEqual(agent._detect_model("agy-s1"), "gemini-4-hydrogen-medium")
                summary = agent.extract_usage_summary("agy-s1", root)

            self.assertEqual([u.model for u in summary.models], ["gemini-4-hydrogen-medium"])
            self.assertEqual([u.model for u in summary.subagent_models], ["gemini-3.5-flash-lite"])
            self.assertIsNotNone(summary.estimated_cost_usd)
            assert summary.estimated_cost_usd is not None
            # 10k*1.5/1M + 20k*0.075/1M + 1k*7.5/1M + 5k*0.3/1M + 500*2.5/1M = 0.015 + 0.0015 + 0.0075 + 0.0015 + 0.00125 = 0.02675
            self.assertAlmostEqual(summary.estimated_cost_usd, 0.02675, places=6)
            md = format_usage_summary(summary, env=agent.base_env)
            self.assertIn("💰 **Estimated Cost:** **~$0.0268**", md)
            self.assertIn("`gemini-4-hydrogen-medium`", md)
            self.assertIn("subagent `gemini-3.5-flash-lite`", md)

    def test_openrouter_pricing_6hr_cache_and_slug_matching(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            env = {"KB_STATE_ROOT": str(state_root)}
            fetch_count = 0
            sample_payload = {
                "data": [
                    {
                        "id": "google/gemini-4-hydrogen",
                        "pricing": {"prompt": "0.0000015", "completion": "0.0000075", "input_cache_read": "0.000000075"},
                    },
                    {
                        "id": "anthropic/claude-sonnet-4.6:batch",
                        "pricing": {"prompt": "0.0000015", "completion": "0.0000075"},
                    },
                    {
                        "id": "anthropic/claude-sonnet-4.6",
                        "pricing": {"prompt": "0.000003", "completion": "0.000015", "input_cache_read": "0.0000003"},
                    },
                    {
                        "id": "anthropic/claude-haiku-4.5",
                        "pricing": {"prompt": "0.000001", "completion": "0.000005", "input_cache_read": "0.0000001"},
                    },
                ]
            }

            def fake_fetch(url: str) -> dict:
                nonlocal fetch_count
                fetch_count += 1
                return sample_payload

            # First call fetches & writes disk cache
            c1 = estimate_model_cost_usd(
                ModelUsage(model="gemini-4-hydrogen-medium", input_tokens=1_000_000, output_tokens=1_000_000),
                env=env,
                now=1000.0,
                fetcher=fake_fetch,
            )
            self.assertAlmostEqual(c1 or 0.0, 9.0, places=6)
            self.assertEqual(fetch_count, 1)

            # Second call within 6 hours hits disk cache (no refetch) and matches dot/hyphen & date suffix
            c2 = estimate_model_cost_usd(
                ModelUsage(model="claude-sonnet-4-6", input_tokens=1_000_000, output_tokens=0),
                env=env,
                now=1000.0 + 3600.0,
                fetcher=fake_fetch,
            )
            self.assertAlmostEqual(c2 or 0.0, 3.0, places=6)  # NOT 1.5 (:batch ignored!)
            self.assertEqual(fetch_count, 1)

            c3 = estimate_model_cost_usd(
                ModelUsage(model="claude-haiku-4-5-20251001", input_tokens=1_000_000, output_tokens=0),
                env=env,
                now=1000.0 + 3600.0,
                fetcher=fake_fetch,
            )
            self.assertAlmostEqual(c3 or 0.0, 1.0, places=6)
            self.assertEqual(fetch_count, 1)

            # After 6 hours (21600s), cache expires and refetches
            c4 = estimate_model_cost_usd(
                ModelUsage(model="claude-sonnet-4-6", input_tokens=1_000_000, output_tokens=0),
                env=env,
                now=1000.0 + 6 * 3600 + 5,
                fetcher=fake_fetch,
            )
            self.assertAlmostEqual(c4 or 0.0, 3.0, places=6)
            self.assertEqual(fetch_count, 2)

            # If refetch fails later, stale cache is still used gracefully
            def fail_fetch(url: str) -> dict:
                raise RuntimeError("offline")

            c5 = estimate_model_cost_usd(
                ModelUsage(model="claude-sonnet-4-6", input_tokens=1_000_000, output_tokens=0),
                env=env,
                now=1000.0 + 20 * 3600,
                fetcher=fail_fetch,
            )
            self.assertAlmostEqual(c5 or 0.0, 3.0, places=6)

    def test_pricing_url_blank_uses_openrouter_and_off_disables(self):
        from unittest import mock
        from providers import _load_openrouter_pricing

        with tempfile.TemporaryDirectory() as tmp:
            calls: list[str] = []

            def fetch(url: str) -> dict:
                calls.append(url)
                return {"data": []}

            with mock.patch("providers._pricing_mem_cache", None):
                _load_openrouter_pricing(
                    {"KB_STATE_ROOT": tmp, "KB_PRICING_URL": ""}, fetcher=fetch
                )
            self.assertEqual(calls, ["https://openrouter.ai/api/v1/models"])

            calls.clear()
            with mock.patch("providers._pricing_mem_cache", None):
                _load_openrouter_pricing(
                    {"KB_STATE_ROOT": tmp, "KB_PRICING_URL": "off"}, fetcher=fetch
                )
            self.assertEqual(calls, [])

    def test_invalid_pricing_cache_ttl_does_not_raise(self):
        from unittest import mock
        from providers import _load_openrouter_pricing

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "KB_STATE_ROOT": tmp,
                "KB_PRICING_URL": "off",
                "KB_PRICING_CACHE_TTL": "not-a-number",
            }
            with mock.patch("providers._pricing_mem_cache", None):
                self.assertEqual(_load_openrouter_pricing(env), {})

    def test_pricing_cache_ttl_fallbacks(self):
        from providers import PRICING_CACHE_TTL, _pricing_cache_ttl

        for invalid in ("", "abc", "-5"):
            with self.subTest(value=invalid):
                self.assertEqual(
                    _pricing_cache_ttl({"KB_PRICING_CACHE_TTL": invalid}),
                    PRICING_CACHE_TTL,
                )
        self.assertEqual(_pricing_cache_ttl({"KB_PRICING_CACHE_TTL": "0"}), 0)
        self.assertEqual(_pricing_cache_ttl({"KB_PRICING_CACHE_TTL": "123"}), 123)
        self.assertEqual(_pricing_cache_ttl({}), PRICING_CACHE_TTL)

    def test_count_pricing_models_dedupes_slug_aliases(self):
        from providers import _count_pricing_models

        rate = (0.0, 0.0, 0.0, 0.0)
        self.assertEqual(_count_pricing_models({"a/x": rate, "x": rate}), 1)
        self.assertEqual(_count_pricing_models({"a/x": rate, "b/x": rate, "x": rate}), 2)
        self.assertEqual(_count_pricing_models({"custom-model": rate}), 1)
        self.assertEqual(_count_pricing_models({}), 0)

    def test_agy_swarm_worker_cost_rollup_from_transcript(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            coord_t = root / "coord.jsonl"
            worker_t = root / "worker.jsonl"
            worker_t.write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-hydrogen-medium",
                        "input_tokens": 20000,
                        "cache_read_tokens": 40000,
                        "output_tokens": 2000,
                    }
                ),
                encoding="utf-8",
            )
            coord_t.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "PLANNER_RESPONSE",
                                "model": "gemini-4-neon-high",
                                "input_tokens": 10000,
                                "cache_read_tokens": 0,
                                "output_tokens": 500,
                            }
                        ),
                        json.dumps(
                            {
                                "type": "GENERIC",
                                "content": 'Created At: ...\n{"status":"added","name":"dev","model":"gemini-4-hydrogen-medium","conversation_id":"worker-cid-1"}',
                            }
                        ),
                    ]
                ),
                encoding="utf-8",
            )

            def fake_tpath(cid):
                return {"coord-cid": coord_t, "worker-cid-1": worker_t}.get(cid)

            agent = AgyAgent(
                agy_bin=sys.executable,
                base_env={
                    "KB_STATE_ROOT": str(root),
                    "KB_PRICING_URL": "off",
                    "KB_MODEL_PRICING": json.dumps(
                        {
                            "gemini-4-neon": [3.0, 15.0, 0.15, 0.0],
                            "gemini-4-hydrogen": [1.5, 7.5, 0.075, 0.0],
                        }
                    ),
                },
            )
            with mock.patch.object(AgyAgent, "_transcript_path", side_effect=fake_tpath):
                summary = agent.extract_usage_summary("coord-cid", root)

            self.assertEqual([u.model for u in summary.models], ["gemini-4-neon-high"])
            self.assertEqual([u.model for u in summary.subagent_models], ["gemini-4-hydrogen-medium"])
            self.assertEqual(summary.subagent_models[0].input_tokens, 20000)
            self.assertEqual(summary.subagent_models[0].cache_read_tokens, 40000)
            self.assertIsNotNone(summary.estimated_cost_usd)
            # coord: 10k*3/1M + 500*15/1M = 0.0375; worker: 20k*1.5/1M + 40k*0.075/1M + 2k*7.5/1M = 0.048 => 0.0855
            self.assertAlmostEqual(summary.estimated_cost_usd or 0.0, 0.0855, places=6)


class TestOrchestratorMode(unittest.TestCase):
    def test_is_orchestrator_and_system_prompt(self):
        import os
        from types import SimpleNamespace
        from unittest import mock

        from providers import Label

        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge
        from kb_agent import runtime

        plain = Task(id="1", title="Normal task", labels=[Label(id="l1", title="direct")])
        jdi = Task(id="3", title="Quick job", labels=[Label(id="l1", title="direct"), Label(id="l3", title="just-do-it")])
        orch = Task(
            id="2",
            title="Big refactor",
            labels=[Label(id="l1", title="direct"), Label(id="l2", title="orchestrator")],
        )
        # Orchestrator is ON by default; only `just-do-it` turns it off.
        self.assertTrue(bridge.is_orchestrator(plain))
        self.assertFalse(bridge.is_orchestrator(jdi))
        self.assertTrue(bridge.is_orchestrator(orch))
        self.assertEqual(bridge._default_orchestrator_model("agy", {}), "gemini-pro-orchestrator-neon")
        self.assertIsNone(bridge._default_orchestrator_model("claude", {}))
        self.assertEqual(
            bridge._default_orchestrator_model("agy", {"KB_ORCHESTRATOR_MODEL": "gemini-pro-orchestrator-argon"}),
            "gemini-pro-orchestrator-argon",
        )
        self.assertEqual(
            bridge._default_orchestrator_model("agy", {"KB_ORCHESTRATOR_MODEL": ""}),
            "gemini-pro-orchestrator-neon",
        )
        self.assertIsNone(bridge._default_orchestrator_model("claude", {"KB_ORCHESTRATOR_MODEL": "   "}))
        self.assertEqual(
            bridge._default_orchestrator_model("claude", {"KB_ORCHESTRATOR_MODEL": "opus"}),
            "opus",
        )

        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            with mock.patch.dict(
                bridge.ENV,
                {"KB_PROMPTS_FILE": str(cwd / "prompt-overrides.json")},
            ):
                p_plain = bridge.system_prompt(plain, [], cwd, orchestrator=False)
                with mock.patch.object(
                    runtime, "AGENT", SimpleNamespace(name="claude"), create=True
                ):
                    p_orch = bridge.system_prompt(orch, [], cwd, orchestrator=True)
                with mock.patch.object(
                    runtime, "AGENT", SimpleNamespace(name="agy"), create=True
                ):
                    p_orch_agy = bridge.system_prompt(orch, [], cwd, orchestrator=True)
                self.assertNotIn("ORCHESTRATOR / COORDINATOR MODE IS ACTIVE", p_plain)
                self.assertIn("ORCHESTRATOR / COORDINATOR MODE IS ACTIVE", p_orch)
                self.assertIn("`Agent` tool", p_orch)
                self.assertIn("`swarm` or `invoke_subagent`", p_orch_agy)

                # The prompt should steer to the `diagram-design` skill (fenced ```diagram-design
                # block) rather than a Mermaid/other code-diagram DSL.
                p_plan = bridge.system_prompt(plain, [], cwd, plan_only=True)
                self.assertIn("diagram-design", p_plan)
                self.assertIn("```diagram-design", p_plan)
                self.assertNotIn("mermaid", p_plan.lower())
                self.assertIn("diagram-design", p_plain)
                self.assertIn("```diagram-design", p_plain)
                self.assertNotIn("mermaid", p_plain.lower())

    def test_model_override_for_claude_and_agy(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "work"
            cwd.mkdir()

            claude = ClaudeAgent(
                claude_bin="/usr/local/bin/claude",
                mode="docker",
                state_root=tmp_path / "state",
                model="sonnet",
                base_env={},
            )
            task = Task(id="10", title="Orch card")
            docker_cmd = claude._build_docker_cmd(
                task=task,
                session_id="11111111-2222-3333-4444-555555555555",
                prompt="Plan and delegate",
                system_instructions="Be coordinator.",
                resume=False,
                cwd=cwd,
                env_extra={},
                run_token="tok",
                tmp_dir=tmp_path,
                container_name="kanban-task-10-abcd",
                model_override="opus",
            )
            idx = docker_cmd.index("--model")
            self.assertEqual(docker_cmd[idx + 1], "opus")

            host_cmd = claude._build_host_cmd(
                session_id="11111111-2222-3333-4444-555555555555",
                prompt="Plan and delegate",
                system_instructions="Be coordinator.",
                resume=False,
                model_override="opus",
            )
            self.assertEqual(host_cmd[host_cmd.index("--model") + 1], "opus")

            agy = AgyAgent(agy_bin="/usr/bin/agy", model="gemini-4-hydrogen-medium", base_env={})
            captured: dict = {}

            def fake_stream(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["default_model"] = kwargs.get("default_model")
                from providers import AgentResult

                return AgentResult(text="ok", session_id="cid-1", model=kwargs.get("default_model"))

            with mock.patch.object(agy, "_run_streaming", side_effect=fake_stream):
                res = agy.run_task(
                    task=task,
                    session_id=None,
                    prompt="Plan and delegate",
                    system_instructions="Be coordinator.",
                    resume=False,
                    cwd=cwd,
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=tmp_path,
                    timeout=60,
                    procs=set(),
                    model_override="gemini-4-neon-high",
                )
            self.assertEqual(captured["cmd"][captured["cmd"].index("--model") + 1], "gemini-4-neon-high")
            self.assertEqual(captured["default_model"], "gemini-4-neon-high")
            self.assertEqual(res.model, "gemini-4-neon-high")

    def test_agy_model_override_falls_back_on_invalid_model_selection(self):
        from unittest import mock
        from providers import AgentResult

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "repo"
            cwd.mkdir()
            task = Task(id="card-fb", title="Fallback test")
            agy = AgyAgent(agy_bin="/usr/bin/agy", model="gemini-4-hydrogen-medium", base_env={})
            calls: list[tuple[list[str], str | None]] = []

            def fake_stream(cmd, **kwargs):
                dm = kwargs.get("default_model")
                calls.append((list(cmd), dm))
                if dm in ("gemini-pro-orchestrator-neon", "gemini-4-hydrogen-medium"):
                    return AgentResult(
                        text=f'⚠️ Agy ended with status `ERROR`:\n\ninvalid model selection (--model "{dm}" --effort "")',
                        session_id=None,
                        is_error=True,
                        model=dm,
                    )
                return AgentResult(text="Succeeded on default\nSTATUS: DONE", session_id="cid-ok", is_error=False, model=None)

            with mock.patch.object(agy, "_run_streaming", side_effect=fake_stream):
                res = agy.run_task(
                    task=task,
                    session_id=None,
                    prompt="Go",
                    system_instructions="Sys",
                    resume=False,
                    cwd=cwd,
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=tmp_path,
                    timeout=60,
                    procs=set(),
                    model_override="gemini-pro-orchestrator-neon",
                )
            self.assertFalse(res.is_error)
            self.assertEqual([dm for _, dm in calls], ["gemini-pro-orchestrator-neon", "gemini-4-hydrogen-medium", None])
            self.assertNotIn("--model", calls[-1][0])

            # Non-model errors must NOT retry
            calls.clear()

            def fake_other_error(cmd, **kwargs):
                calls.append((list(cmd), kwargs.get("default_model")))
                return AgentResult(text="⚠️ Agy ended with status `ERROR`:\n\nquota exceeded", is_error=True)

            with mock.patch.object(agy, "_run_streaming", side_effect=fake_other_error):
                res2 = agy.run_task(
                    task=task,
                    session_id=None,
                    prompt="Go",
                    system_instructions="Sys",
                    resume=False,
                    cwd=cwd,
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=tmp_path,
                    timeout=60,
                    procs=set(),
                    model_override="gemini-pro-orchestrator-neon",
                )
            self.assertTrue(res2.is_error)
            self.assertEqual(len(calls), 1)

    def test_agy_ignores_stale_error_on_resumed_completed_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            agent = AgyAgent(agy_bin=sys.executable, base_env={})

            # Case 1: Resumed turn completed final agent_response (state=DONE) cleanly,
            # but agy's result event still carries a stale ERROR from an earlier turn.
            stale_events = [
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-resumed",
                        "step_index": 36,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "Here is the real reply.\nSTATUS: NEEDS_INPUT",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-resumed",
                        "step_index": 36,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": "\n",
                    },
                },
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-resumed",
                        "status": "ERROR",
                        "response": "Here is the real reply.\nSTATUS: NEEDS_INPUT\n",
                        "error": "NOT_FOUND (code 404): Requested entity was not found.",
                    },
                },
            ]
            fake_cmd_stale = [
                sys.executable,
                "-c",
                "print(" + repr("\n".join(json.dumps(e) for e in stale_events)) + ")",
            ]
            res = agent._run_streaming(
                cmd=fake_cmd_stale,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                log_dir=tmp_path,
                known_session_id="conv-resumed",
            )
            self.assertFalse(res.is_error)
            self.assertEqual(res.text, "Here is the real reply.\nSTATUS: NEEDS_INPUT")

            # Case 2: Genuine mid-turn failure (tool ran after text, then crashed with 404).
            real_err_events = [
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-resumed",
                        "step_index": 28,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": "Checking...",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-resumed",
                        "step_index": 29,
                        "state": "DONE",
                        "step_type": "tool",
                        "tool_name": "run_command",
                    },
                },
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-resumed",
                        "status": "ERROR",
                        "response": "Checking...",
                        "error": "NOT_FOUND (code 404): Requested entity was not found.",
                    },
                },
            ]
            fake_cmd_err = [
                sys.executable,
                "-c",
                "print(" + repr("\n".join(json.dumps(e) for e in real_err_events)) + ")",
            ]
            res2 = agent._run_streaming(
                cmd=fake_cmd_err,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                log_dir=tmp_path,
                known_session_id="conv-resumed",
            )
            self.assertTrue(res2.is_error)
            self.assertIn("NOT_FOUND (code 404)", res2.text)


class TestOpenCodeAgent(unittest.TestCase):
    def test_load_opencode_provider_and_secret_stripping(self):
        import os
        from unittest import mock
        from providers.opencode import OpenCodeAgent

        fake_os_env = {
            "PATH": "/usr/bin",
            "PLANKA_API_KEY": "secret-planka",
            "PLANKA_DB_PASSWORD": "secret-db",
            "PLANKA_SECRET_KEY": "secret-key",
            "PLANKA_ADMIN_PASSWORD": "secret-admin",
            "WEBHOOK_SECRET": "secret-webhook",
            "CLAUDE_OAUTH_TOKEN": "secret-claude",
            "OPENROUTER_API_KEY": "sk-or-os-env-key",
        }
        with mock.patch.dict(os.environ, fake_os_env, clear=True):
            agent = load_agent_provider(
                "opencode",
                {
                    "OPENROUTER_API_KEY": "sk-or-test-key",
                    "PLANKA_DB_PASSWORD": "secret-db-env",
                    "PLANKA_SECRET_KEY": "secret-key-env",
                    "PLANKA_ADMIN_PASSWORD": "secret-admin-env",
                    "KB_OPENCODE_MODEL": "openrouter/anthropic/claude-sonnet-4.6",
                    "KB_OPENCODE_BIN": "/usr/local/bin/opencode",
                },
            )
        self.assertIsInstance(agent, OpenCodeAgent)
        self.assertEqual(agent.name, "opencode")
        self.assertFalse(agent.needs_auth_proxy)
        self.assertNotIn("OPENROUTER_API_KEY", agent.base_env)
        for secret in (
            "PLANKA_API_KEY",
            "PLANKA_DB_PASSWORD",
            "PLANKA_SECRET_KEY",
            "PLANKA_ADMIN_PASSWORD",
            "WEBHOOK_SECRET",
            "CLAUDE_OAUTH_TOKEN",
            "OPENROUTER_API_KEY",
        ):
            self.assertNotIn(secret, agent.base_env)

    def test_opencode_worker_model_loaded_from_env(self):
        from providers.opencode import OpenCodeAgent

        agent = load_agent_provider(
            "opencode", {"KB_WORKER_MODEL": "openrouter/mistralai/devstral-2512"}
        )
        self.assertIsInstance(agent, OpenCodeAgent)
        self.assertEqual(agent.worker_model, "openrouter/mistralai/devstral-2512")

    def test_opencode_worker_model_pins_builtin_subagents(self):
        from providers.opencode import AUDIT_PERMISSION_CONFIG, TASK_PERMISSION_CONFIG, OpenCodeAgent

        worker_model = "openrouter/mistralai/devstral-2512"
        agent = OpenCodeAgent(
            opencode_bin="opencode", base_env={}, worker_model=worker_model
        )
        cfg = json.loads(agent._config_content(TASK_PERMISSION_CONFIG))
        self.assertEqual(cfg["permission"], "allow")
        for name in ("general", "explore"):
            self.assertEqual(cfg["agents"][name]["model"], worker_model)
        audit_cfg = json.loads(agent._config_content(AUDIT_PERMISSION_CONFIG))
        self.assertEqual(audit_cfg["permission"]["*"], "deny")
        self.assertEqual(audit_cfg["agents"]["general"]["model"], worker_model)

        plain = OpenCodeAgent(opencode_bin="opencode", base_env={})
        plain_cfg = json.loads(plain._config_content(TASK_PERMISSION_CONFIG))
        self.assertEqual(plain_cfg["agents"]["reviewer"]["mode"], "subagent")
        self.assertNotIn("model", plain_cfg["agents"]["reviewer"])

    def test_opencode_reviewer_model_pins_readonly_subagent(self):
        from providers.opencode import TASK_PERMISSION_CONFIG, OpenCodeAgent

        agent = OpenCodeAgent(
            opencode_bin="opencode",
            base_env={},
            reviewer_model="openrouter/x/reviewer",
        )
        cfg = json.loads(agent._config_content(TASK_PERMISSION_CONFIG))
        reviewer = cfg["agents"]["reviewer"]
        self.assertEqual(reviewer["model"], "openrouter/x/reviewer")
        self.assertEqual(reviewer["mode"], "subagent")
        self.assertEqual(
            reviewer["permissions"],
            [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "glob", "resource": "*", "effect": "allow"},
                {"action": "grep", "resource": "*", "effect": "allow"},
            ],
        )

    def test_opencode_reviewer_model_falls_back_to_worker(self):
        from providers.opencode import TASK_PERMISSION_CONFIG, OpenCodeAgent

        worker_model = "openrouter/mistralai/devstral-2512"
        agent = OpenCodeAgent(
            opencode_bin="opencode", base_env={}, worker_model=worker_model
        )
        cfg = json.loads(agent._config_content(TASK_PERMISSION_CONFIG))
        self.assertEqual(cfg["agents"]["reviewer"]["model"], worker_model)

    def test_opencode_config_merges_existing_agents(self):
        from providers.opencode import OpenCodeAgent

        agent = OpenCodeAgent(
            opencode_bin="opencode", base_env={}, worker_model="openrouter/worker"
        )
        base = json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "agents": {
                    "custom": {"model": "openrouter/custom", "description": "keep me"},
                    "general": {"description": "existing general"},
                },
            }
        )
        cfg = json.loads(agent._config_content(base))
        self.assertEqual(cfg["agents"]["custom"]["model"], "openrouter/custom")
        self.assertEqual(cfg["agents"]["custom"]["description"], "keep me")
        self.assertEqual(cfg["agents"]["general"]["description"], "existing general")
        self.assertEqual(cfg["agents"]["general"]["model"], "openrouter/worker")

    def test_opencode_run_task_merges_existing_config_content(self):
        from unittest import mock
        from providers import AgentResult
        from providers.opencode import OpenCodeAgent

        agent = OpenCodeAgent(
            opencode_bin="opencode",
            base_env={},
            worker_model="openrouter/worker",
            reviewer_model="openrouter/reviewer",
        )
        captured: dict = {}

        def fake_streaming(**kwargs):
            captured["env"] = kwargs["env"]
            return AgentResult(text="done", session_id="ses_cfg", is_error=False)

        existing = json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "permission": "allow",
                "agents": {"custom": {"model": "openrouter/custom"}},
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            task = Task(id="c-cfg", title="Config merge")
            with mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming):
                agent.run_task(
                    task=task,
                    session_id=None,
                    prompt="hi",
                    system_instructions="sys",
                    resume=False,
                    cwd=Path(tmp),
                    env_extra={"OPENCODE_CONFIG_CONTENT": existing},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=Path(tmp),
                    timeout=30,
                    procs=set(),
                )
        cfg = json.loads(captured["env"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(cfg["agents"]["custom"]["model"], "openrouter/custom")
        self.assertEqual(cfg["agents"]["reviewer"]["model"], "openrouter/reviewer")
        self.assertEqual(cfg["agents"]["general"]["model"], "openrouter/worker")

    def test_opencode_run_task_falls_back_on_invalid_config_content(self):
        from unittest import mock
        from providers import AgentResult
        from providers.opencode import OpenCodeAgent

        agent = OpenCodeAgent(
            opencode_bin="opencode",
            base_env={},
            worker_model="openrouter/worker",
            reviewer_model="openrouter/reviewer",
        )

        for bad_value in ("not-json", "[]"):
            with self.subTest(value=bad_value):
                captured: dict = {}

                def fake_streaming(**kwargs):
                    captured["env"] = kwargs["env"]
                    return AgentResult(text="done", session_id="ses_bad", is_error=False)

                with tempfile.TemporaryDirectory() as tmp:
                    task = Task(id="c-bad", title="Invalid config")
                    with mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming):
                        agent.run_task(
                            task=task,
                            session_id=None,
                            prompt="hi",
                            system_instructions="sys",
                            resume=False,
                            cwd=Path(tmp),
                            env_extra={"OPENCODE_CONFIG_CONTENT": bad_value},
                            on_progress=None,
                            on_session_id=None,
                            log_dir=Path(tmp),
                            timeout=30,
                            procs=set(),
                        )
                cfg = json.loads(captured["env"]["OPENCODE_CONFIG_CONTENT"])
                self.assertEqual(cfg["permission"], "allow")
                self.assertEqual(cfg["agents"]["reviewer"]["model"], "openrouter/reviewer")
                self.assertEqual(cfg["agents"]["general"]["model"], "openrouter/worker")

    def test_claude_reviewer_subagent_passed_via_agents_flag(self):
        agent = ClaudeAgent(
            claude_bin="claude", mode="host", reviewer_model="sonnet", base_env={}
        )
        cmd = agent._build_host_cmd(
            session_id="11111111-2222-3333-4444-555555555555",
            prompt="Review the diff",
            system_instructions="Be coordinator.",
            resume=False,
        )
        self.assertIn("--agents", cmd)
        spec = json.loads(cmd[cmd.index("--agents") + 1])
        self.assertEqual(spec["reviewer"]["model"], "sonnet")
        self.assertEqual(spec["reviewer"]["tools"], ["Read", "Grep", "Glob"])
        self.assertIn("read-only reviewer", spec["reviewer"]["description"])

    def test_claude_reviewer_subagent_in_docker_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "work"
            cwd.mkdir()
            agent = ClaudeAgent(
                claude_bin="claude",
                mode="docker",
                state_root=tmp_path / "state",
                reviewer_model="sonnet",
                base_env={},
            )
            cmd = agent._build_docker_cmd(
                task=Task(id="10", title="Review"),
                session_id="11111111-2222-3333-4444-555555555555",
                prompt="Review the diff",
                system_instructions="Be coordinator.",
                resume=False,
                cwd=cwd,
                env_extra={},
                run_token="tok",
                tmp_dir=tmp_path,
                container_name="kanban-task-10-abcd",
            )
        self.assertIn("--agents", cmd)
        spec = json.loads(cmd[cmd.index("--agents") + 1])
        self.assertEqual(spec["reviewer"]["model"], "sonnet")
        self.assertEqual(spec["reviewer"]["tools"], ["Read", "Grep", "Glob"])
        self.assertIn("read-only reviewer", spec["reviewer"]["description"])

    def test_opencode_streaming_subtasks_audit_and_usage(self):
        from providers.opencode import AUDIT_PERMISSION_CONFIG, OpenCodeAgent, TASK_PERMISSION_CONFIG

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            events = [
                {"type": "step_start", "sessionID": "ses_or_123", "part": {"type": "step-start"}},
                {
                    "type": "text",
                    "sessionID": "ses_or_123",
                    "part": {"type": "text", "text": "Checking tests..."},
                },
                {
                    "type": "tool_use",
                    "sessionID": "ses_or_123",
                    "part": {
                        "id": "prt_1",
                        "callID": "call_bash_1",
                        "tool": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "cargo test"},
                            "output": "ok",
                            "title": "Run cargo test",
                        },
                    },
                },
                {
                    "type": "tool_use",
                    "sessionID": "ses_or_123",
                    "part": {
                        "id": "prt_2",
                        "callID": "call_sub_1",
                        "tool": "task",
                        "state": {
                            "status": "completed",
                            "input": {
                                "description": "Audit dependencies",
                                "subagent_type": "research",
                                "prompt": "Check Cargo.toml",
                            },
                            "output": "Found 2 unused crates.",
                        },
                    },
                },
                {
                    "type": "tool_use",
                    "sessionID": "ses_or_123",
                    "part": {
                        "id": "prt_3",
                        "callID": "call_todo_1",
                        "tool": "todowrite",
                        "state": {
                            "status": "completed",
                            "input": {
                                "todos": [
                                    {"content": "Patch provider", "status": "completed"},
                                    {"content": "Write tests", "status": "in_progress"},
                                ]
                            },
                        },
                    },
                },
                {
                    "type": "step_finish",
                    "sessionID": "ses_or_123",
                    "part": {
                        "type": "step-finish",
                        "reason": "tool-calls",
                        "cost": 0.0125,
                        "tokens": {"input": 5000, "output": 800, "cache": {"read": 2000, "write": 500}},
                    },
                },
                {"type": "step_start", "sessionID": "ses_or_123", "part": {"type": "step-start"}},
                {
                    "type": "text",
                    "sessionID": "ses_or_123",
                    "part": {"type": "text", "text": "Implemented OpenCode provider.\nSTATUS: DONE\n"},
                },
                {
                    "type": "step_finish",
                    "sessionID": "ses_or_123",
                    "part": {
                        "type": "step-finish",
                        "reason": "stop",
                        "cost": 0.0075,
                        "tokens": {"prompt": 3000, "completion": 400},
                    },
                },
            ]
            fake_cmd = [
                sys.executable,
                "-c",
                "print(" + repr("\n".join(json.dumps(e) for e in events)) + ")",
            ]
            agent = OpenCodeAgent(
                opencode_bin=sys.executable,
                model="openrouter/anthropic/claude-sonnet-4.6",
                base_env={},
            )
            seen_sids: list[str] = []
            seen_subtasks: list[tuple[str, str, bool]] = []
            res = agent._run_streaming(
                cmd=fake_cmd,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                on_session_id=seen_sids.append,
                on_subtask=lambda ln, item, done: seen_subtasks.append((ln, item, done)),
                log_dir=tmp_path,
                default_model="openrouter/anthropic/claude-sonnet-4.6",
            )
            self.assertFalse(res.is_error)
            self.assertEqual(res.session_id, "ses_or_123")
            self.assertEqual(seen_sids, ["ses_or_123"])
            self.assertEqual(res.model, "anthropic/claude-sonnet-4.6")
            self.assertEqual(res.text, "Implemented OpenCode provider.\nSTATUS: DONE")
            self.assertIn(("Subagents & Tasks", "[subagent] Audit dependencies (research)", True), seen_subtasks)
            self.assertIn(("Subagents & Tasks", "Patch provider", True), seen_subtasks)
            self.assertIn(("Subagents & Tasks", "Write tests", False), seen_subtasks)

            # Audit extraction
            tools = agent.extract_tool_calls("ses_or_123", tmp_path)
            self.assertTrue(any("Run cargo test" in t for t in tools))
            sub_audits = agent.extract_subagent_audits("ses_or_123", tmp_path)
            self.assertEqual(len(sub_audits), 1)
            self.assertEqual(sub_audits[0].name, "Audit dependencies (research)")
            self.assertIn("Found 2 unused crates", sub_audits[0].final_report)

            # Usage & reported cost
            usage = agent.extract_usage_summary("ses_or_123", tmp_path)
            self.assertAlmostEqual(usage.reported_cost_usd or 0.0, 0.02, places=6)
            self.assertEqual(usage.models[0].model, "anthropic/claude-sonnet-4.6")
            self.assertEqual(usage.models[0].input_tokens, 8000)
            self.assertEqual(usage.models[0].output_tokens, 1200)
            self.assertEqual(usage.models[0].cache_read_tokens, 2000)
            self.assertEqual(usage.models[0].cache_write_tokens, 500)

            # Verify command building and read-only audit config
            built = agent._build_cmd(
                "hello",
                session_id="ses_or_123",
                resume=True,
                model="openrouter/google/gemini-2.5-pro",
                agent_name="build",
            )
            self.assertEqual(
                built,
                [
                    sys.executable,
                    "run",
                    "--standalone",
                    "--format",
                    "json",
                    "--session",
                    "ses_or_123",
                    "--model",
                    "openrouter/google/gemini-2.5-pro",
                    "--agent",
                    "build",
                    "hello",
                ],
            )
            self.assertEqual(json.loads(TASK_PERMISSION_CONFIG)["permission"], "allow")
            self.assertEqual(json.loads(AUDIT_PERMISSION_CONFIG)["permission"]["*"], "deny")
            self.assertEqual(json.loads(AUDIT_PERMISSION_CONFIG)["permission"]["read"], "allow")

            # Planka session marker compatibility
            m = SESSION_TAG_RE.search("Card body\n\n<!-- opencode-session:ses_or_123 -->")
            self.assertIsNotNone(m)
            self.assertEqual(m.group(1), "ses_or_123")


class TestCwdEnvPinning(unittest.TestCase):
    """`Popen(cwd=...)` must also rewrite `PWD` so agents resolve the task worktree.

    Regression for card #1919730183070287226: OpenCode honors `process.env.PWD`, so a
    child spawned with `cwd=<worktree>` but an inherited `PWD=<bridge systemd cwd>`
    resolved (and committed to) the live clone instead of the isolated worktree.
    """

    def test_cwd_env_pins_pwd_and_drops_oldpwd(self):
        from providers import cwd_env

        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp).resolve()
            src = {"PWD": "/home/btsg/workspace/dotfiles", "OLDPWD": "/old", "PATH": "/usr/bin"}
            out = cwd_env(src, worktree)
            self.assertEqual(out["PWD"], str(worktree))
            self.assertNotIn("OLDPWD", out)
            self.assertEqual(out["PATH"], "/usr/bin")
            # Caller's dict is left untouched.
            self.assertEqual(src["PWD"], "/home/btsg/workspace/dotfiles")
            self.assertIn("OLDPWD", src)

    def test_all_agent_providers_spawn_with_pwd_pinned_to_cwd(self):
        import io
        from unittest import mock

        from providers.agy import AgyAgent
        from providers.claude import ClaudeAgent
        from providers.opencode import OpenCodeAgent

        class RecordingPopen:
            last_env: dict | None = None

            def __init__(self, cmd, cwd=None, env=None, **kwargs):
                type(self).last_env = dict(env or {})
                self.pid = 424242
                self.returncode = 0
                self.stdout = io.StringIO("")
                self.stdin = None

            def wait(self, *a, **k):
                return 0

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp).resolve()
            stale = {
                "PWD": "/home/btsg/workspace/kb-agent",
                "OLDPWD": "/home/btsg/workspace/dotfiles",
            }
            agents = [
                AgyAgent(agy_bin=sys.executable, base_env={}),
                ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={}),
                OpenCodeAgent(opencode_bin=sys.executable, base_env={}),
            ]
            for agent in agents:
                RecordingPopen.last_env = None
                with mock.patch("subprocess.Popen", RecordingPopen):
                    agent._run_streaming(
                        cmd=[sys.executable, "-c", "pass"],
                        cwd=cwd,
                        env=dict(stale),
                        timeout=30,
                        procs=set(),
                    )
                assert RecordingPopen.last_env is not None
                self.assertEqual(RecordingPopen.last_env["PWD"], str(cwd), agent.name)
                self.assertNotIn("OLDPWD", RecordingPopen.last_env, agent.name)

    def test_opencode_run_streaming_child_sees_worktree_pwd(self):
        from providers.opencode import OpenCodeAgent

        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp).resolve()
            child = (
                "import json, os; print(json.dumps({'type': 'text', 'part': "
                "{'text': os.environ.get('PWD', '') + '|' + os.getcwd()}}))"
            )
            agent = OpenCodeAgent(opencode_bin=sys.executable, base_env={})
            res = agent._run_streaming(
                cmd=[sys.executable, "-c", child],
                cwd=worktree,
                env={
                    "PWD": "/home/btsg/workspace/kb-agent",
                    "OLDPWD": "/home/btsg/workspace/dotfiles",
                },
                timeout=30,
                procs=set(),
            )
            self.assertFalse(res.is_error)
            seen_pwd, seen_cwd = res.text.split("|", 1)
            self.assertEqual(seen_pwd, str(worktree))
            self.assertEqual(Path(seen_cwd).resolve(), worktree)


class TestModelFallbackList(unittest.TestCase):
    def test_parse_and_resolve_model_candidates(self):
        from providers import is_model_fallback_error, parse_model_list, resolve_model_candidates

        self.assertEqual(parse_model_list(None), [])
        self.assertEqual(
            parse_model_list(" openrouter/google/gemini-2.5-flash , , openrouter/anthropic/claude-haiku-5.5, openrouter/google/gemini-2.5-flash "),
            ["openrouter/google/gemini-2.5-flash", "openrouter/anthropic/claude-haiku-5.5"],
        )
        self.assertEqual(
            resolve_model_candidates("m_override, m1", ["m1", "m2"]),
            ["m_override", "m1", "m2"],
        )
        self.assertEqual(
            resolve_model_candidates(None, [], include_none=True),
            [None],
        )

        self.assertTrue(is_model_fallback_error("429 RESOURCE_EXHAUSTED: Quota exceeded"))
        self.assertTrue(is_model_fallback_error("OpenRouter: No allowed providers for this model"))
        self.assertTrue(is_model_fallback_error("Rate limit exceeded"))
        self.assertFalse(is_model_fallback_error("SyntaxError: unexpected EOF while parsing"))

    def test_opencode_falls_back_on_quota_error_and_stops_on_non_model_error(self):
        from unittest import mock
        from providers import AgentResult
        from providers.opencode import OpenCodeAgent

        agent = OpenCodeAgent(
            opencode_bin="opencode",
            model="openrouter/google/gemini-2.5-flash, openrouter/anthropic/claude-haiku-5.5",
            auditor_model="openrouter/google/gemini-2.5-pro, openrouter/z-ai/glm-5.3",
            worker_model="openrouter/mistralai/devstral-2512, openrouter/google/gemini-2.5-flash",
            base_env={},
        )
        self.assertEqual(agent.model, "openrouter/google/gemini-2.5-flash")
        self.assertEqual(
            agent.models,
            ["openrouter/google/gemini-2.5-flash", "openrouter/anthropic/claude-haiku-5.5"],
        )
        self.assertEqual(agent.worker_model, "openrouter/mistralai/devstral-2512")

        seen_models: list[str | None] = []

        def fake_streaming(**kwargs):
            m = kwargs.get("default_model")
            seen_models.append(m)
            if m == "openrouter/google/gemini-2.5-flash":
                return AgentResult(
                    text="⚠️ OpenCode ended with error:\n\n429 RESOURCE_EXHAUSTED: quota exceeded",
                    is_error=True,
                    model=m,
                )
            return AgentResult(text="done", session_id="ses_2", is_error=False, model=m)

        with tempfile.TemporaryDirectory() as tmp:
            t = Task(id="c1", title="Test")
            with mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming):
                res = agent.run_task(
                    task=t,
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
        self.assertFalse(res.is_error)
        self.assertEqual(res.text, "done")
        self.assertEqual(
            seen_models,
            ["openrouter/google/gemini-2.5-flash", "openrouter/anthropic/claude-haiku-5.5"],
        )

        # Non-model errors should NOT trigger fallback
        seen_non_model: list[str | None] = []

        def fake_non_model_err(**kwargs):
            m = kwargs.get("default_model")
            seen_non_model.append(m)
            return AgentResult(text="⚠️ OpenCode failed: permission denied", is_error=True, model=m)

        with tempfile.TemporaryDirectory() as tmp:
            t = Task(id="c2", title="Test2")
            with mock.patch.object(agent, "_run_streaming", side_effect=fake_non_model_err):
                res2 = agent.run_task(
                    task=t,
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
        self.assertTrue(res2.is_error)
        self.assertEqual(seen_non_model, ["openrouter/google/gemini-2.5-flash"])

        # Auditor fallback
        seen_audit: list[str | None] = []

        def fake_audit(**kwargs):
            m = kwargs.get("default_model")
            seen_audit.append(m)
            if m == "openrouter/google/gemini-2.5-pro":
                return AgentResult(text="429 rate limit exceeded", is_error=True, model=m)
            return AgentResult(text="AUDIT_PASS", is_error=False, model=m)

        with tempfile.TemporaryDirectory() as tmp:
            t = Task(id="c3", title="Audit")
            with mock.patch.object(agent, "_run_streaming", side_effect=fake_audit):
                out = agent.run_audit(t, "audit", "dossier", Path(tmp), 30, set())
        self.assertEqual(out, "AUDIT_PASS")
        self.assertEqual(seen_audit, ["openrouter/google/gemini-2.5-pro", "openrouter/z-ai/glm-5.3"])


class TestExtractSkillsUsed(unittest.TestCase):
    def test_opencode_only_completed_skill_calls(self):
        from providers.opencode import OpenCodeAgent

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "skill",
                        "state": {"status": "completed", "input": {"id": "tdd-workflow"}},
                    },
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "skill",
                        "state": {"status": "error", "input": {"id": "security-review"}},
                    },
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "task",
                        "state": {"status": "completed", "input": {"description": "review"}},
                    },
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "SKILL",
                        "state": {
                            "status": "completed",
                            "input": {"skill": "verification-loop"},
                        },
                    },
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "skill",
                        "state": {"status": "completed", "input": {"id": "tdd-workflow"}},
                    },
                },
            ]
            (log_dir / "ses_skills.jsonl").write_text(
                "\n".join(
                    ["null", "[]", '"text"'] + [json.dumps(e) for e in events]
                ),
                encoding="utf-8",
            )
            agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
            self.assertEqual(
                agent.extract_skills_used("ses_skills", log_dir),
                ["tdd-workflow", "verification-loop"],
            )
            self.assertEqual(agent.extract_skills_used("missing", log_dir), [])

    def test_claude_skill_tool_from_message_content(self):
        from providers.claude import ClaudeAgent

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_skill",
                                "name": "Skill",
                                "input": {"skill": "tdd-workflow"},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu_read",
                                "name": "Read",
                                "input": {"file_path": "/work/a.py"},
                            },
                        ]
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_skill_2",
                                "name": "Skill",
                                "input": {"command": "/verification-loop"},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu_skill_bad",
                                "name": "Skill",
                                "input": {"skill": "security-review"},
                            },
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_skill_bad",
                                "is_error": True,
                            }
                        ]
                    },
                },
            ]
            (log_dir / "sess-claude-skills.jsonl").write_text(
                "\n".join(
                    ["null", "[]", '"text"'] + [json.dumps(e) for e in events]
                ),
                encoding="utf-8",
            )
            agent = ClaudeAgent(claude_bin="claude", mode="host", base_env={})
            self.assertEqual(
                agent.extract_skills_used("sess-claude-skills", log_dir),
                ["tdd-workflow", "verification-loop"],
            )
            self.assertEqual(agent.extract_skills_used("missing", log_dir), [])

    def test_agy_skill_tool_and_skill_file_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "read_file",
                        "tool_info": {
                            "parameters": {
                                "file_path": ".agents/skills/verification-loop/SKILL.md"
                            }
                        },
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "use_skill",
                        "tool_info": {"parameters": {"skill": "tdd-workflow"}},
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "read_file",
                        "parameters": {
                            "file_path": ".agents/skills/verification-loop/SKILL.md"
                        },
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "read_file",
                        "tool_info": {"parameters": {"file_path": "/work/a.py"}},
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "use_skill",
                        "state": "ERROR",
                        "tool_info": {"parameters": {"skill": "security-review"}},
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "grep",
                        "tool_info": {
                            "parameters": {
                                "pattern": "diagram",
                                "path": ".agents/skills/diagram-design/SKILL.md",
                            }
                        },
                    },
                },
            ]
            (log_dir / "agy-skills.jsonl").write_text(
                "\n".join(
                    ["null", "[]", '"text"'] + [json.dumps(e) for e in events]
                ),
                encoding="utf-8",
            )
            agent = AgyAgent(agy_bin="agy", base_env={})
            used = agent.extract_skills_used("agy-skills", log_dir)
            self.assertEqual(used, ["verification-loop", "tdd-workflow"])
            self.assertNotIn("security-review", used)
            self.assertNotIn("diagram-design", used)
            self.assertEqual(agent.extract_skills_used("missing", log_dir), [])

    def test_opencode_child_session_ids_all_sources(self):
        from providers.opencode import OpenCodeAgent

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {"malformed": True},
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "subagent",
                        "state": {
                            "output": (
                                "prose ses_model ses_one ses_url "
                                "child ses_derivedfirst1234567890 "
                                "and ses_abcdefghijklmnopqrst also ses_parent"
                            )
                        },
                    },
                },
                {
                    "type": "background_wait",
                    "jobs": [
                        {"id": "ses_bgjob1234567890", "kind": "subagent"},
                        {"id": "ses_bgempty1234567890"},
                        {"id": "not-a-session", "kind": "other"},
                    ],
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "subagent",
                        "state": {
                            "metadata": {
                                "metadata": {"sessionID": "ses_metanested1234567890"},
                                "sessionID": "ses_metaouter1234567890",
                            }
                        },
                    },
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "subagent",
                        "state": {
                            "input": {
                                "sessionID": "ses_inputid1234567890",
                                "session_id": "ses_inputsnake1234567890",
                            }
                        },
                    },
                },
            ]
            (log_dir / "ses_parent.jsonl").write_text(
                "\n".join(
                    ["not-json", "[]", '"text"'] + [json.dumps(e) for e in events]
                ),
                encoding="utf-8",
            )
            agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
            ids = agent._child_session_ids("ses_parent", log_dir)
            self.assertEqual(
                ids,
                [
                    "ses_bgjob1234567890",
                    "ses_bgempty1234567890",
                    "ses_metanested1234567890",
                    "ses_metaouter1234567890",
                    "ses_inputid1234567890",
                    "ses_inputsnake1234567890",
                    "ses_derivedfirst1234567890",
                    "ses_abcdefghijklmnopqrst",
                ],
            )
            for short in ("ses_model", "ses_one", "ses_url", "ses_parent"):
                self.assertNotIn(short, ids)
            self.assertLess(
                ids.index("ses_metanested1234567890"),
                ids.index("ses_derivedfirst1234567890"),
            )
            self.assertEqual(agent._child_session_ids("missing", log_dir), [])

    def test_opencode_child_session_ids_reliable_before_derived(self):
        from providers.opencode import OpenCodeAgent

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "subagent",
                        "state": {"output": "earlier ses_derived1234567890"},
                    },
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "subagent",
                        "state": {"metadata": {"metadata": {"sessionID": "ses_meta1234567890"}}},
                    },
                },
            ]
            (log_dir / "ses_parent.jsonl").write_text(
                "\n".join(json.dumps(e) for e in events),
                encoding="utf-8",
            )
            agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
            self.assertEqual(
                agent._child_session_ids("ses_parent", log_dir),
                ["ses_meta1234567890", "ses_derived1234567890"],
            )

    def test_opencode_child_session_ids_excludes_parent_with_long_id(self):
        from providers.opencode import OpenCodeAgent

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            parent = "ses_parentsession1234567890"
            event = {
                "type": "tool_use",
                "part": {
                    "tool": "subagent",
                    "state": {
                        "output": f"child of {parent}",
                        "metadata": {"metadata": {"sessionID": parent}},
                    },
                },
            }
            (log_dir / f"{parent}.jsonl").write_text(
                json.dumps(event), encoding="utf-8"
            )
            agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
            # Parent id is long enough for the output regex; the session-id guard
            # must still exclude it from both tiers.
            self.assertEqual(agent._child_session_ids(parent, log_dir), [])

    def test_opencode_child_session_ids_cross_tier_dedupe(self):
        from providers.opencode import OpenCodeAgent

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            dupe = "ses_dupe1234567890"
            events = [
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "subagent",
                        "state": {"metadata": {"metadata": {"sessionID": dupe}}},
                    },
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "subagent",
                        "state": {"output": f"again {dupe}"},
                    },
                },
            ]
            (log_dir / "ses_parent1234567890.jsonl").write_text(
                "\n".join(json.dumps(e) for e in events),
                encoding="utf-8",
            )
            agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
            ids = agent._child_session_ids("ses_parent1234567890", log_dir)
            self.assertEqual(ids, [dupe])
            self.assertEqual(ids.count(dupe), 1)

    def test_opencode_skills_from_export_skips_malformed(self):
        from providers.opencode import OpenCodeAgent

        data = {
            "messages": [
                "not-a-message",
                {"content": "not-a-list"},
                {
                    "content": [
                        "not-an-item",
                        {
                            "type": "tool",
                            "name": "skill",
                            "state": {
                                "status": "completed",
                                "input": {"id": "tdd-workflow"},
                            },
                        },
                        {
                            "type": "tool",
                            "name": "skill",
                            "state": {
                                "status": "error",
                                "input": {"id": "security-review"},
                            },
                        },
                        {
                            "type": "tool",
                            "name": "skill",
                            "state": {
                                "status": "completed",
                                "input": {"skill": "verification-loop"},
                            },
                        },
                        {
                            "type": "tool",
                            "name": "skill",
                            "state": {
                                "status": "completed",
                                "input": {"name": "tdd-workflow"},
                            },
                        },
                    ]
                },
                {
                    "parts": [
                        {
                            "type": "tool",
                            "tool": "skill",
                            "state": {
                                "status": "completed",
                                "input": {"id": "api-design"},
                            },
                        },
                        {
                            "type": "tool",
                            "tool": "skill",
                            "state": {
                                "status": "completed",
                                "input": {"id": "tdd-workflow"},
                            },
                        },
                    ]
                },
            ]
        }
        self.assertEqual(
            OpenCodeAgent._skills_from_export(data),
            ["tdd-workflow", "verification-loop", "api-design"],
        )
        self.assertEqual(OpenCodeAgent._skills_from_export(None), [])

    def test_opencode_session_export_subprocess_contract(self):
        from unittest import mock

        from providers.opencode import OpenCodeAgent

        agent = OpenCodeAgent(opencode_bin="/bin/opencode", base_env={})
        with mock.patch(
            "subprocess.run", return_value=mock.Mock(returncode=2, stdout="")
        ) as run:
            self.assertIsNone(agent._session_export("ses_fail"))
        self.assertEqual(
            run.call_args[0][0], ["/bin/opencode", "session", "export", "ses_fail"]
        )

        timed_out = subprocess.TimeoutExpired(cmd="opencode", timeout=30)
        with mock.patch("subprocess.run", side_effect=timed_out):
            self.assertIsNone(agent._session_export("ses_timeout"))

        ok = mock.Mock(returncode=0, stdout='{"info": {}, "messages": []}')
        with mock.patch.dict(os.environ, {"PATH": "/host/bin", "SECRET_X": "1"}):
            with mock.patch("subprocess.run", return_value=ok) as run_ok:
                self.assertEqual(
                    agent._session_export("ses_ok"),
                    {"info": {}, "messages": []},
                )
        args, kwargs = run_ok.call_args
        self.assertEqual(args[0], ["/bin/opencode", "session", "export", "ses_ok"])
        self.assertEqual(kwargs["env"]["PATH"], "/host/bin")
        self.assertNotIn("SECRET_X", kwargs["env"])

    def test_opencode_child_skills_from_log_and_export(self):
        from unittest import mock

        from providers.opencode import OpenCodeAgent

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            parent_events = [
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "skill",
                        "state": {"status": "completed", "input": {"id": "tdd-workflow"}},
                    },
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "subagent",
                        "state": {"metadata": {"metadata": {"sessionID": "ses_childlog1234567890"}}},
                    },
                },
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "subagent",
                        "state": {"metadata": {"sessionID": "ses_childexport1234567890"}},
                    },
                },
            ]
            (log_dir / "ses_parent.jsonl").write_text(
                "\n".join(["null"] + [json.dumps(e) for e in parent_events]),
                encoding="utf-8",
            )
            (log_dir / "ses_childlog1234567890.jsonl").write_text(
                json.dumps(
                    {
                        "type": "tool_use",
                        "part": {
                            "tool": "skill",
                            "state": {
                                "status": "completed",
                                "input": {"skill": "verification-loop"},
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            export = {
                "messages": [
                    {
                        "content": [
                            {
                                "type": "tool",
                                "name": "skill",
                                "state": {
                                    "status": "completed",
                                    "input": {"id": "security-review"},
                                },
                            }
                        ]
                    }
                ]
            }
            agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
            calls: list[str] = []

            def fake_export(child_id: str):
                calls.append(child_id)
                return export if child_id == "ses_childexport1234567890" else None

            with mock.patch.object(agent, "_session_export", side_effect=fake_export):
                used = agent.extract_skills_used("ses_parent", log_dir)
            self.assertEqual(
                used, ["tdd-workflow", "verification-loop", "security-review"]
            )
            self.assertEqual(calls, ["ses_childexport1234567890"])

    def test_claude_child_subagent_skills_under_state_root(self):
        from unittest import mock

        from providers.claude import ClaudeAgent

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_dir = root / "logs"
            log_dir.mkdir()
            state_root = root / "state_root"
            session = "sess-claude-child"
            sub_dir = (
                state_root
                / "state"
                / "task-42"
                / "projects"
                / "proj"
                / session
                / "subagents"
            )
            sub_dir.mkdir(parents=True)
            parent_events = [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_parent",
                                "name": "Skill",
                                "input": {"skill": "tdd-workflow"},
                            }
                        ]
                    },
                }
            ]
            (log_dir / f"{session}.jsonl").write_text(
                "\n".join(json.dumps(e) for e in parent_events),
                encoding="utf-8",
            )
            child_events = [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_child",
                                "name": "Skill",
                                "input": {"skill": "verification-loop"},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu_child_read",
                                "name": "Read",
                                "input": {"file_path": "/work/a.py"},
                            },
                        ]
                    },
                }
            ]
            (sub_dir / "agent-abc.jsonl").write_text(
                "\n".join(json.dumps(e) for e in child_events),
                encoding="utf-8",
            )
            agent = ClaudeAgent(
                claude_bin="claude", mode="host", state_root=state_root, base_env={}
            )
            # Keep the real ~/.claude/projects out of the search path.
            home = root / "home"
            home.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(home)}):
                self.assertEqual(
                    agent.extract_skills_used(session, log_dir, task_id="42"),
                    ["tdd-workflow", "verification-loop"],
                )
                # The same /state/ lookup also fixes on-disk subagent audits.
                audits = agent.extract_subagent_audits(session, log_dir, task_id="42")
            self.assertIn("file:agent-abc", [a.id for a in audits])

    def test_agy_child_transcript_skills_from_log_uri(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            child = log_dir / "child_transcript.jsonl"
            child_events = [
                {
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "use_skill", "args": {"skill": "tdd-workflow"}},
                        {
                            "name": "read_file",
                            "args": {
                                "file_path": ".agents/skills/verification-loop/SKILL.md"
                            },
                        },
                        {"name": "read_file", "args": {"file_path": "/work/a.py"}},
                        {
                            "name": "use_skill",
                            "args": {"skill": "security-review"},
                            "status": "ERROR",
                        },
                    ],
                }
            ]
            child.write_text(
                "\n".join(["null"] + [json.dumps(e) for e in child_events]),
                encoding="utf-8",
            )
            parent_events = [
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "use_skill",
                        "tool_info": {"parameters": {"skill": "parent-skill"}},
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "subagent",
                        "subagent_info": {
                            "subagents": [
                                {"conversation_id": "child-1", "log_uri": f"file://{child}"}
                            ]
                        },
                    },
                },
            ]
            (log_dir / "agy-child-skills.jsonl").write_text(
                "\n".join(["null"] + [json.dumps(e) for e in parent_events]),
                encoding="utf-8",
            )
            agent = AgyAgent(agy_bin="agy", base_env={})
            with mock.patch.object(agent, "_transcript_path", return_value=None):
                used = agent.extract_skills_used("agy-child-skills", log_dir)
            self.assertEqual(
                used, ["parent-skill", "tdd-workflow", "verification-loop"]
            )
            self.assertNotIn("security-review", used)

    def test_agy_child_paths_conversation_id_and_swarm(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            parent_transcript = log_dir / "parent_transcript.jsonl"
            parent_transcript.write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "use_skill", "args": {"skill": "parent-only-skill"}}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            child1 = log_dir / "child1.jsonl"
            child1.write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "use_skill", "args": {"skill": "tdd-workflow"}}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            child2 = log_dir / "child2.jsonl"
            child2.write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {
                                "name": "read_file",
                                "args": {
                                    "file_path": ".agents/skills/verification-loop/SKILL.md"
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            parent_events = [
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "subagent",
                        "subagent_info": {"subagents": [{"conversation_id": "child-1"}]},
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "swarm",
                        "tool_info": {
                            "output": '{"conversation_id": "child-2", "name": "worker"}'
                        },
                    },
                },
            ]
            (log_dir / "agy-conv.jsonl").write_text(
                "\n".join(json.dumps(e) for e in parent_events), encoding="utf-8"
            )

            def fake_transcript_path(session_id):
                return {
                    "agy-conv": parent_transcript,
                    "child-1": child1,
                    "child-2": child2,
                }.get(str(session_id or ""))

            agent = AgyAgent(agy_bin="agy", base_env={})
            with mock.patch.object(
                agent, "_transcript_path", side_effect=fake_transcript_path
            ):
                paths = agent._child_transcript_paths("agy-conv", log_dir)
                used = agent.extract_skills_used("agy-conv", log_dir)
            self.assertEqual([p.name for p in paths], ["child1.jsonl", "child2.jsonl"])
            self.assertNotIn(parent_transcript, paths)
            self.assertEqual(used, ["tdd-workflow", "verification-loop"])
            self.assertNotIn("parent-only-skill", used)

    def test_agy_missing_or_unreadable_parent_log_returns_empty(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            agent = AgyAgent(agy_bin="agy", base_env={})
            self.assertEqual(agent.extract_skills_used("missing", log_dir), [])
            (log_dir / "agy-unreadable.jsonl").write_text("{}", encoding="utf-8")
            with mock.patch.object(Path, "read_text", side_effect=OSError("denied")):
                self.assertEqual(
                    agent.extract_skills_used("agy-unreadable", log_dir), []
                )


if __name__ == "__main__":
    unittest.main()
