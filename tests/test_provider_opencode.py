"""OpenCode provider: command construction, permissions, skills extraction."""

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
    load_agent_provider,
)
from providers.agy import AgyAgent
from providers.claude import ClaudeAgent
from providers.common import SESSION_TAG_RE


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
                    "BELPHEGOR_OPENCODE_MODEL": "openrouter/anthropic/claude-sonnet-4.6",
                    "BELPHEGOR_OPENCODE_BIN": "/usr/local/bin/opencode",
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
            "opencode", {"BELPHEGOR_WORKER_MODEL": "openrouter/mistralai/devstral-2512"}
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
        self.assertEqual(
            cfg["permission"],
            {"*": "allow", "webfetch": "allow", "websearch": "allow"},
        )
        for name in ("general", "explore"):
            self.assertEqual(cfg["agents"][name]["model"], worker_model)
        audit_cfg = json.loads(agent._config_content(AUDIT_PERMISSION_CONFIG))
        self.assertEqual(audit_cfg["permission"]["*"], "deny")
        self.assertEqual(audit_cfg["agents"]["general"]["model"], worker_model)

        plain = OpenCodeAgent(opencode_bin="opencode", base_env={})
        plain_cfg = json.loads(plain._config_content(TASK_PERMISSION_CONFIG))
        self.assertEqual(plain_cfg["agents"]["reviewer"]["mode"], "subagent")
        self.assertNotIn("model", plain_cfg["agents"]["reviewer"])
        # The task baseline allows everything, yet the reviewer stays read-only.
        self.assertEqual(plain_cfg["permission"]["*"], "allow")
        self.assertEqual(plain_cfg["agents"]["reviewer"]["permission"]["*"], "deny")
        self.assertNotIn("bash", plain_cfg["agents"]["reviewer"]["permission"])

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
        prompt = reviewer["prompt"]
        self.assertIsInstance(prompt, str)
        self.assertIn("read-only", prompt.lower())
        self.assertIn("no shell", prompt.lower())
        self.assertIn("never run", prompt.lower())
        self.assertIn("verification receipt", prompt.lower())
        import skills_pack

        self.assertEqual(prompt, skills_pack.REVIEWER_INSTRUCTIONS.strip())
        # Canonical permission dict (same shape as the auditor), never the
        # unverified list form, and no bash/shell allowance for a reviewer.
        from providers.opencode import REVIEWER_PERMISSION

        self.assertEqual(
            reviewer["permission"],
            {"*": "deny", "read": "allow", "glob": "allow", "grep": "allow", "list": "allow"},
        )
        self.assertEqual(reviewer["permission"], REVIEWER_PERMISSION)
        self.assertNotIn("permissions", reviewer)
        for tool in ("bash", "shell"):
            self.assertNotIn(tool, reviewer["permission"])
            self.assertNotEqual(reviewer["permission"].get(tool), "allow")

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

    def test_opencode_config_projects_skills_pack(self):
        import skills_pack
        from providers.opencode import TASK_PERMISSION_CONFIG, OpenCodeAgent

        agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
        cfg = json.loads(agent._config_content(TASK_PERMISSION_CONFIG))
        pack = skills_pack.resolve({})
        self.assertIsNotNone(pack)
        skills = cfg.get("skills")
        paths = skills.get("paths") if isinstance(skills, dict) else skills
        self.assertTrue(paths, "core skills pack must advertise at least one skill")
        core_dir = skills_pack.skills_dir(pack).resolve()
        for path in paths:
            resolved = Path(path).resolve()
            self.assertTrue(resolved.is_dir(), path)
            self.assertIn(core_dir, resolved.parents)

    def test_opencode_config_phase_excludes_preloaded_skill(self):
        import skills_pack
        from providers.opencode import TASK_PERMISSION_CONFIG, OpenCodeAgent

        pack = skills_pack.resolve({})
        self.assertIsNotNone(pack)
        root = skills_pack.skills_dir(pack).resolve()
        agent = OpenCodeAgent(opencode_bin="opencode", base_env={})

        for phase, preloaded, advertised in (
            ("plan", "kb-investigation", "kb-verification"),
            ("implement", "kb-verification", "kb-investigation"),
        ):
            with self.subTest(phase=phase):
                cfg = json.loads(agent._config_content(TASK_PERMISSION_CONFIG, phase))
                paths = {Path(p).resolve() for p in cfg["skills"]["paths"]}
                self.assertNotIn(root / preloaded, paths)
                self.assertIn(root / advertised, paths)

    def test_opencode_run_task_forwards_phase_to_skill_paths(self):
        import skills_pack
        from unittest import mock
        from providers import AgentResult
        from providers.opencode import OpenCodeAgent

        pack = skills_pack.resolve({})
        self.assertIsNotNone(pack)
        root = skills_pack.skills_dir(pack).resolve()
        agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
        captured: dict = {}

        def fake_streaming(**kwargs):
            captured["env"] = kwargs["env"]
            return AgentResult(text="done", session_id="ses_phase", is_error=False)

        with tempfile.TemporaryDirectory() as tmp:
            task = Task(id="c-phase", title="Phase skills")
            with mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming):
                agent.run_task(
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
                    phase="plan",
                )
        cfg = json.loads(captured["env"]["OPENCODE_CONFIG_CONTENT"])
        paths = {Path(p).resolve() for p in cfg["skills"]["paths"]}
        self.assertNotIn(root / "kb-investigation", paths)
        self.assertIn(root / "kb-verification", paths)

    def test_opencode_with_skills_false_omits_pack(self):
        from providers.opencode import AUDIT_PERMISSION_CONFIG, OpenCodeAgent

        agent = OpenCodeAgent(
            opencode_bin="opencode", base_env={}, worker_model="openrouter/worker"
        )
        cfg = json.loads(
            agent._config_content(AUDIT_PERMISSION_CONFIG, with_skills=False)
        )
        self.assertNotIn("skills", cfg)
        self.assertEqual(cfg["permission"]["*"], "deny")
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
                self.assertEqual(
            cfg["permission"],
            {"*": "allow", "webfetch": "allow", "websearch": "allow"},
        )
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
        import skills_pack

        self.assertEqual(
            spec["reviewer"]["prompt"], skills_pack.REVIEWER_INSTRUCTIONS.strip()
        )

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
        # The docker reviewer carries the same read-only, never-run, fail-closed
        # contract as every other provider.
        import skills_pack

        self.assertEqual(
            spec["reviewer"]["prompt"], skills_pack.REVIEWER_INSTRUCTIONS.strip()
        )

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
            self.assertIn(("Subagents & Tasks", "[subagent] research · Audit dependencies", True), seen_subtasks)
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
            self.assertEqual(
                json.loads(TASK_PERMISSION_CONFIG)["permission"],
                {"*": "allow", "webfetch": "allow", "websearch": "allow"},
            )
            self.assertEqual(json.loads(AUDIT_PERMISSION_CONFIG)["permission"]["*"], "deny")
            self.assertEqual(json.loads(AUDIT_PERMISSION_CONFIG)["permission"]["read"], "allow")

            # Planka session marker compatibility
            m = SESSION_TAG_RE.search("Card body\n\n<!-- opencode-session:ses_or_123 -->")
            self.assertIsNotNone(m)
            self.assertEqual(m.group(1), "ses_or_123")

    def test_subagent_label_has_role_and_is_stable(self):
        from providers.opencode import _subagent_label

        self.assertEqual(
            _subagent_label({"description": "Explore repo", "agent": "explore"}),
            "[subagent] explore · Explore repo",
        )
        self.assertEqual(
            _subagent_label({"description": "Review diff", "subagent_type": "reviewer"}),
            "[subagent] reviewer · Review diff",
        )
        inp = {"description": "Explore repo", "agent": "explore"}
        self.assertEqual(_subagent_label(inp), _subagent_label(inp))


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
