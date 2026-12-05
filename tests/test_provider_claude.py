"""Claude Code provider: docker/host command construction and skills discovery."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers import (
    Task,
)
from providers.claude import ClaudeAgent, _worktree_git_mount, resolve_skills_dir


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


if __name__ == "__main__":
    unittest.main()
