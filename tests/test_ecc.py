"""Offline unit tests for the ECC harness pack integration."""

from __future__ import annotations

import json
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ecc


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_pack(base: Path) -> Path:
    """Create a minimal unpacked ECC package."""
    root = base / "pack"
    _write(root / "VERSION", "9.9.9\n")
    _write(
        root / ".opencode" / "opencode.json",
        json.dumps(
            {
                "agent": {
                    "code-reviewer": {
                        "description": "Reviews code",
                        "prompt": "{file:./prompts/agents/code-reviewer.txt}",
                        "model": "sonnet",
                        "tools": {
                            "read": True,
                            "grep": True,
                            "glob": True,
                            "write": False,
                            "edit": False,
                        },
                    },
                    "planner": {
                        "description": "Plans work",
                        "prompt": "{file:./prompts/agents/planner.txt}",
                        "model": "haiku",
                        "tools": {
                            "read": True,
                            "write": True,
                            "edit": True,
                            "bash": True,
                        },
                    },
                    "build": {
                        "description": "OpenCode's built-in primary agent",
                        "mode": "primary",
                        "prompt": "must not shadow the built-in build agent",
                        "tools": {"read": True, "bash": True},
                    },
                    "reviewer": {
                        "description": "Package reviewer",
                        "prompt": "should be skipped",
                        "tools": {"read": True},
                    },
                }
            }
        ),
    )
    _write(
        root / ".opencode" / "prompts" / "agents" / "code-reviewer.txt",
        "Review the diff carefully.",
    )
    _write(
        root / ".opencode" / "prompts" / "agents" / "planner.txt",
        "Plan the implementation.",
    )
    _write(
        root / ".opencode" / "instructions" / "INSTRUCTIONS.md",
        "# ECC instructions\n\nUse tests.\n",
    )
    _write(root / "AGENTS.md", "# should never be linked\n")
    _write(root / "CONTRIBUTING.md", "# should never be linked\n")
    for name in ("tdd-workflow", "api-design", "unrelated"):
        _write(root / "skills" / name / "SKILL.md", f"# {name}\n")
    _write(
        root / "agents" / "code-reviewer.md",
        "---\ntools:\n  - view_file\nmodel: sonnet\n---\nReview.\n",
    )
    return root


class TestEccResolution(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pack_root = build_pack(self.tmp)

    def env(self, **extra):
        env = {"KB_ECC": "curated", "KB_ECC_ROOT": str(self.pack_root)}
        env.update(extra)
        return env

    def test_enabled_values(self):
        self.assertFalse(ecc.enabled({}))
        for off in ("0", "false", "off", "no", "OFF"):
            self.assertFalse(ecc.enabled({"KB_ECC": off}), off)
        for on in ("1", "on", "true", "curated", "all"):
            self.assertTrue(ecc.enabled({"KB_ECC": on}), on)

    def test_curated_filter_skips_unrelated(self):
        pack = ecc.resolve(self.env())
        self.assertIsNotNone(pack)
        names = {p.name for p in pack.skills}
        self.assertEqual(names, {"tdd-workflow", "api-design"})
        self.assertEqual(pack.version, "9.9.9")
        self.assertIn("code-reviewer", pack.agents)
        self.assertIn("Review the diff carefully.", pack.agents["code-reviewer"]["prompt"])

    def test_all_mode_includes_unrelated(self):
        pack = ecc.resolve(self.env(KB_ECC="all"))
        self.assertIsNotNone(pack)
        names = {p.name for p in pack.skills}
        self.assertIn("unrelated", names)
        self.assertEqual(len(names), 3)

    def test_missing_pack_returns_none(self):
        # Isolate the state root so an ECC pack installed in the real home
        # directory cannot leak into this resolution test.
        state = {"KB_STATE_ROOT": str(self.tmp / "state")}
        env = {
            "KB_ECC": "curated",
            "KB_ECC_ROOT": str(self.tmp / "missing"),
            **state,
        }
        self.assertIsNone(ecc.resolve(env))
        self.assertIsNone(ecc.resolve(state))

    def test_status_fields(self):
        stats = ecc.status(self.env())
        self.assertTrue(stats["enabled"])
        self.assertTrue(stats["configured"])
        self.assertEqual(stats["version"], "9.9.9")
        self.assertEqual(stats["source"], "env-root")
        self.assertEqual(stats["skills"], 2)
        self.assertEqual(stats["agents"], 4)
        self.assertGreater(stats["instructions_bytes"], 0)
        self.assertEqual(stats["state_root"], str(ecc.state_root(self.env())))

    def test_invalid_version_is_rejected_without_raising(self):
        env = {
            "KB_ECC": "curated",
            "KB_STATE_ROOT": str(self.tmp / "state"),
            "KB_ECC_VERSION": "../../x",
        }
        self.assertIsNone(ecc.resolve(env))
        stats = ecc.status(env)
        self.assertFalse(stats["configured"])
        self.assertEqual(stats["source"], "invalid")
        self.assertIn("error", stats)
        with self.assertRaises(ValueError):
            ecc.install(version="../../x", tarball=self.tmp / "missing.tgz", env=env)

    def test_unsafe_agent_names_are_skipped(self):
        cfg_path = self.pack_root / ".opencode" / "opencode.json"
        cfg = json.loads(cfg_path.read_text())
        cfg["agent"]["../evil"] = {
            "description": "escape",
            "prompt": "{file:../../../../etc/passwd}",
            "tools": {"read": True},
        }
        cfg["agent"]["prompt-escape"] = {
            "description": "escape",
            "prompt": "{file:../../../../etc/passwd}",
            "tools": {"read": True},
        }
        cfg_path.write_text(json.dumps(cfg))

        pack = ecc.resolve(self.env())
        self.assertIsNotNone(pack)
        self.assertNotIn("../evil", pack.agents)
        self.assertEqual(pack.agents["prompt-escape"]["prompt"], "")

        cwd = self.tmp / "work"
        cwd.mkdir()
        ecc.materialize_agy(pack, cwd)
        names = {p.name for p in (cwd / ".agents" / "agents").iterdir()}
        self.assertNotIn("../evil.md", names)
        self.assertFalse((self.tmp / "evil.md").exists())


class TestEccConversions(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pack_root = build_pack(self.tmp)
        self.pack = ecc.resolve({"KB_ECC": "curated", "KB_ECC_ROOT": str(self.pack_root)})
        assert self.pack is not None

    def test_opencode_config_merge(self):
        base = {"permission": "allow", "skills": ["/base/skill"], "agents": {"keep": {"x": 1}}}
        cfg = ecc.opencode_config(self.pack, base)
        self.assertEqual(base["skills"], ["/base/skill"])  # input untouched
        skill_paths = cfg["skills"]
        self.assertIn("/base/skill", skill_paths)
        self.assertTrue(any(p.endswith("/tdd-workflow") for p in skill_paths))
        self.assertFalse(any(p.endswith("/unrelated") for p in skill_paths))
        self.assertEqual(cfg["permission"], "allow")
        self.assertEqual(cfg["agents"]["keep"], {"x": 1})
        reviewer = cfg["agents"]["code-reviewer"]
        self.assertEqual(reviewer["mode"], "subagent")
        self.assertIn("Review the diff", reviewer["system"])
        self.assertNotIn("prompt", reviewer)
        self.assertNotIn("tools", reviewer)
        # Shorthand models are not valid OpenCode v2 values and must be omitted.
        self.assertNotIn("model", reviewer)
        self.assertIn(
            {"action": "edit", "resource": "*", "effect": "deny"}, reviewer["permissions"]
        )
        self.assertIn(
            {"action": "shell", "resource": "*", "effect": "deny"}, reviewer["permissions"]
        )
        planner = cfg["agents"]["planner"]
        self.assertEqual(planner["system"], "Plan the implementation.")
        self.assertEqual(planner["permissions"], [])
        self.assertNotIn("model", planner)
        self.assertNotIn("reviewer", cfg["agents"])
        self.assertNotIn("build", cfg["agents"])
        self.assertNotIn("default_agent", cfg)
        self.assertEqual(len(cfg["instructions"]), 1)
        self.assertTrue(cfg["instructions"][0].endswith("INSTRUCTIONS.md"))
        joined = " ".join(cfg["instructions"])
        self.assertNotIn("AGENTS.md", joined)
        self.assertNotIn("CONTRIBUTING.md", joined)

    def test_opencode_config_preserves_qualified_model(self):
        self.pack.agents["planner"]["model"] = "openrouter/anthropic/claude-sonnet-4"
        cfg = ecc.opencode_config(self.pack, {})
        self.assertEqual(
            cfg["agents"]["planner"]["model"], "openrouter/anthropic/claude-sonnet-4"
        )

    def test_opencode_permissions_mixed_tools(self):
        self.assertEqual(
            ecc._opencode_permissions({"tools": {"bash": True, "write": False, "edit": False}}),
            [{"action": "edit", "resource": "*", "effect": "deny"}],
        )
        self.assertEqual(
            ecc._opencode_permissions({"tools": {"write": True, "bash": False}}),
            [{"action": "shell", "resource": "*", "effect": "deny"}],
        )

    def test_claude_agents_tools(self):
        agents = ecc.claude_agents(self.pack)
        self.assertNotIn("build", agents)
        self.assertEqual(agents["code-reviewer"]["tools"], ["Read", "Grep", "Glob"])
        self.assertEqual(set(agents["planner"]["tools"]), {"Read", "Write", "Edit", "Bash"})
        self.assertEqual(agents["planner"]["prompt"], "Plan the implementation.")

    def test_materialize_agy(self):
        cwd = self.tmp / "work"
        cwd.mkdir()
        agents_root = ecc.materialize_agy(self.pack, cwd)
        self.assertEqual(agents_root, cwd / ".agents")
        skills = {p.name for p in (cwd / ".agents" / "skills").iterdir()}
        self.assertEqual(skills, {"tdd-workflow", "api-design"})
        rendered = (cwd / ".agents" / "agents" / "code-reviewer.md").read_text()
        self.assertIn("model: pro", rendered)
        self.assertIn("view_file", rendered)
        self.assertNotIn("sonnet", rendered)
        self.assertIn("Review the diff carefully.", rendered)
        planner = (cwd / ".agents" / "agents" / "planner.md").read_text()
        self.assertIn("model: flash", planner)
        self.assertIn("write_to_file", planner)
        self.assertFalse((cwd / ".agents" / "agents" / "build.md").exists())

    def test_materialize_agy_skips_primary_agents(self):
        cwd = self.tmp / "work"
        cwd.mkdir()
        agents = {"build": {"mode": "primary", "prompt": "built-in primary"}}
        agents.update(
            {f"specialist-{i:02d}": {"prompt": f"Specialist {i}."} for i in range(25)}
        )
        pack = ecc.HarnessPack("9.9.9", self.pack_root, (), agents, "")
        ecc.materialize_agy(pack, cwd)
        written = {p.name for p in (cwd / ".agents" / "agents").glob("*.md")}
        self.assertEqual(len(written), 25)
        self.assertNotIn("build.md", written)

    def test_materialize_agy_removes_stale_entries(self):
        cwd = self.tmp / "work"
        _write(cwd / ".agents" / "skills" / "stale-skill" / "SKILL.md", "# stale\n")
        _write(cwd / ".agents" / "agents" / "stale-agent.md", "stale\n")
        ecc.materialize_agy(self.pack, cwd)
        self.assertTrue((cwd / ".agents").is_dir())
        self.assertFalse((cwd / ".agents" / "skills" / "stale-skill").exists())
        self.assertFalse((cwd / ".agents" / "agents" / "stale-agent.md").exists())
        self.assertTrue((cwd / ".agents" / "agents" / "code-reviewer.md").is_file())

    def test_prompt_block_uses_core_shortlist(self):
        block = ecc.prompt_block(self.pack, "claude")
        self.assertIn("planner, code-reviewer", block)
        self.assertIn("and 1 more", block)  # build is primary and must not count
        self.assertIn("2 skills are available", block)
        self.assertNotIn("build", block)
        self.assertNotIn("curated", block)
        self.assertNotIn(str(self.pack.root), block)
        self.assertNotIn("verification-loop", block)
        self.assertIn("name the matching skills in each child prompt", block)

        rich = ecc.HarnessPack(
            self.pack.version,
            self.pack.root,
            self.pack.skills
            + (
                self.pack_root / "skills" / "verification-loop",
                self.pack_root / "skills" / "plan-orchestrate",
            ),
            self.pack.agents,
            self.pack.instructions,
        )
        claude_block = ecc.prompt_block(rich, "claude")
        opencode_block = ecc.prompt_block(rich, "opencode")
        for name in ("tdd-workflow", "verification-loop", "plan-orchestrate"):
            self.assertIn(name, claude_block)
        self.assertIn("`Skill` tool", claude_block)
        self.assertIn("`skill` tool", opencode_block)
        self.assertIn("`subagent` tool", opencode_block)
        self.assertNotIn("`task` tool", opencode_block)
        self.assertIn("`Agent` tool", claude_block)
        self.assertIn("Specialist subagents: planner, code-reviewer", claude_block)
        self.assertIn("verification-loop` before final verification", claude_block)
        self.assertIn("name the matching skills in each child prompt", claude_block)
        self.assertIn("child sessions start with fresh context", claude_block)
        # Skills absent from the pack must not be advertised in the routing map.
        self.assertNotIn("security-review", claude_block)
        self.assertNotIn("golang-patterns", claude_block)

    def test_merged_skills_dir_concurrent_calls(self):
        from concurrent.futures import ThreadPoolExecutor

        env = {"KB_STATE_ROOT": str(self.tmp / "state")}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda _: ecc.merged_skills_dir(self.pack, env=env), range(2))
            )
        for merged in results:
            self.assertTrue(merged.is_dir())
            self.assertTrue((merged / "tdd-workflow").is_dir())
            self.assertFalse((merged / "tdd-workflow").is_symlink())

    def test_merged_skills_dir_includes_base(self):
        base = self.tmp / "base-skills"
        _write(base / "board-cli" / "SKILL.md", "# board\n")
        _write(base / "tdd-workflow" / "SKILL.md", "# base duplicate\n")
        env = {"KB_STATE_ROOT": str(self.tmp / "state")}
        merged = ecc.merged_skills_dir(self.pack, base, env=env)
        names = {p.name for p in merged.iterdir()}
        self.assertIn("tdd-workflow", names)
        self.assertIn("api-design", names)
        self.assertIn("board-cli", names)
        # Copies (not host symlinks) are required so the Docker mount is self-contained.
        self.assertFalse((merged / "board-cli").is_symlink())
        self.assertFalse((merged / "api-design").is_symlink())
        self.assertTrue((merged / "board-cli" / "SKILL.md").is_file())

    def test_merged_skills_dir_skips_ecc_state_in_base(self):
        # Regression: a base_dir that is (or contains) the ECC state root used
        # to copy the merged target into itself, recursing until RecursionError.
        state_root = self.tmp / "state"
        _write(state_root / "board-cli" / "SKILL.md", "# board\n")
        env = {"KB_STATE_ROOT": str(state_root)}
        merged = ecc.merged_skills_dir(self.pack, state_root, env=env)
        self.assertTrue(merged.is_dir())
        names = {p.name for p in merged.iterdir()}
        self.assertIn("tdd-workflow", names)
        self.assertIn("board-cli", names)
        self.assertNotIn("ecc", names)
        self.assertFalse((merged / "ecc").exists())
        self.assertTrue((merged / "board-cli" / "SKILL.md").is_file())


class TestAgyAuditIsolation(unittest.TestCase):
    def test_audit_task_removes_agy_agents_dir(self):
        from types import SimpleNamespace
        from unittest import mock

        from providers import Task, UsageSummary

        import os

        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge
        from kb_agent import audit, notifications, runtime

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        cwd = tmp / "work"
        _write(cwd / ".agents" / "agents" / "planner.md", "secret\n")

        class FakeAgent:
            name = "agy"

            def __init__(self):
                self.saw_agents_dir = None

            def extract_usage_summary(self, *a, **k):
                return UsageSummary()

            def run_audit(self, **kwargs):
                self.saw_agents_dir = (cwd / ".agents").exists()
                return "OK"

        class FakeBoard:
            def publish(self, *a, **k):
                return None

            def get_task(self, task_id):
                return Task(id=task_id, title="t")

            def remove_labels(self, *a, **k):
                return None

            def add_label(self, *a, **k):
                return None

            def move_to(self, *a, **k):
                return True

        agent = FakeAgent()
        with (
            mock.patch.object(runtime, "AGENT", agent, create=True),
            mock.patch.object(runtime, "BOARD", FakeBoard(), create=True),
            mock.patch.object(runtime, "RUN_SLOTS", SimpleNamespace(release=lambda: None)),
            mock.patch.object(runtime, "FORCE", SimpleNamespace(is_set=lambda: False)),
            mock.patch.object(audit, "build_dossier", lambda *a, **k: "dossier"),
            mock.patch.object(notifications, "notify", lambda *a, **k: None),
        ):
            bridge.audit_task(
                Task(id="1", title="t"),
                "session",
                cwd,
                SimpleNamespace(id="comment"),
                repo_ctx={"name": "repo"},
            )
        self.assertFalse(agent.saw_agents_dir)


class TestEccInstall(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _tarball(self, version: str = "3.4.5") -> Path:
        root = build_pack(self.tmp / version)
        package = self.tmp / f"build-{version}" / "package"
        shutil.copytree(root, package)
        _write(package / "VERSION", version + "\n")
        tarball = self.tmp / f"ecc-{version}.tgz"
        with tarfile.open(tarball, "w:gz") as tf:
            tf.add(package, arcname="package")
        return tarball

    def test_install_local_tarball(self):
        tarball = self._tarball()
        state = self.tmp / "state"
        package = ecc.install(version="3.4.5", tarball=tarball, env={"KB_STATE_ROOT": str(state)})
        self.assertTrue((package / "VERSION").is_file())
        self.assertEqual((state / "ecc" / "active").read_text().strip(), "3.4.5")
        lock = json.loads((state / "ecc" / "lock.json").read_text())
        self.assertEqual(lock["version"], "3.4.5")
        self.assertEqual(len(lock["tarball_sha256"]), 64)
        stats = ecc.status({"KB_ECC": "curated", "KB_STATE_ROOT": str(state)})
        self.assertTrue(stats["configured"])
        self.assertEqual(stats["version"], "3.4.5")

    def test_install_bad_sha256_raises(self):
        tarball = self._tarball()
        state = self.tmp / "state"
        with self.assertRaises(ValueError):
            ecc.install(
                version="3.4.5",
                tarball=tarball,
                env={"KB_STATE_ROOT": str(state), "KB_ECC_SHA256": "0" * 64},
            )
        self.assertFalse((state / "ecc" / "active").exists())

    def test_rollback(self):
        state = self.tmp / "state"
        t1 = self._tarball("1.0.0")
        t2 = self._tarball("2.0.0")
        ecc.install(version="1.0.0", tarball=t1, env={"KB_STATE_ROOT": str(state)})
        ecc.install(version="2.0.0", tarball=t2, env={"KB_STATE_ROOT": str(state)})
        package = ecc.rollback({"KB_STATE_ROOT": str(state)})
        self.assertEqual(package.parent.name, "1.0.0")
        self.assertEqual((state / "ecc" / "active").read_text().strip(), "1.0.0")


class TestEccOpenCodeProvider(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pack_root = build_pack(self.tmp)

    def test_build_cmd_uses_standalone(self):
        from providers.opencode import OpenCodeAgent

        agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
        self.assertIn("--standalone", agent._build_cmd("hi"))

    def test_config_content_includes_ecc_only_when_enabled(self):
        from providers.opencode import TASK_PERMISSION_CONFIG, OpenCodeAgent

        agent = OpenCodeAgent(
            opencode_bin="opencode",
            base_env={},
            reviewer_model="openrouter/x/reviewer",
        )
        plain = json.loads(agent._config_content(TASK_PERMISSION_CONFIG))
        self.assertNotIn("skills", plain)

        agent.config_env = {"KB_ECC": "curated", "KB_ECC_ROOT": str(self.pack_root)}
        cfg = json.loads(agent._config_content(TASK_PERMISSION_CONFIG))
        self.assertEqual(
            cfg["permission"],
            {"*": "allow", "webfetch": "allow", "websearch": "allow"},
        )
        self.assertTrue(any(p.endswith("/tdd-workflow") for p in cfg["skills"]))
        self.assertIn("code-reviewer", cfg["agents"])
        self.assertEqual(cfg["agents"]["reviewer"]["model"], "openrouter/x/reviewer")

        audit = json.loads(agent._config_content(TASK_PERMISSION_CONFIG.replace('"allow"', '{"*": "deny"}'), with_ecc=False))
        self.assertNotIn("code-reviewer", audit["agents"])

    def test_run_task_writes_ecc_config_file_for_large_prompts(self):
        from providers import AgentResult, Task
        from providers.opencode import OpenCodeAgent

        prompt_path = (
            self.pack_root / ".opencode" / "prompts" / "agents" / "code-reviewer.txt"
        )
        prompt_path.write_text("x" * 160_000)

        agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
        agent.config_env = {"KB_ECC": "all", "KB_ECC_ROOT": str(self.pack_root)}
        captured: dict = {}

        def fake_run_streaming(**kwargs):
            captured["env"] = dict(kwargs["env"])
            return AgentResult(text="ok", session_id="ses_test", is_error=False)

        agent._run_streaming = fake_run_streaming  # type: ignore[method-assign]
        log_dir = self.tmp / "logs"
        agent.run_task(
            Task(id="1", title="t"),
            "ses_test",
            "do work",
            "instructions",
            False,
            self.tmp,
            {},
            None,
            None,
            log_dir,
            10,
            set(),
        )
        env = captured["env"]
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", env)
        config_path = Path(env["OPENCODE_CONFIG"])
        self.assertTrue(config_path.is_absolute())
        self.assertEqual(config_path.parent, log_dir.resolve())
        data = json.loads(config_path.read_text())
        self.assertIn("code-reviewer", data["agents"])
        self.assertGreater(config_path.stat().st_size, 150_000)

    def test_ecc_failures_degrade_providers(self):
        from unittest import mock

        from providers.claude import ClaudeAgent
        from providers.opencode import TASK_PERMISSION_CONFIG, OpenCodeAgent

        oc = OpenCodeAgent(opencode_bin="opencode", base_env={})
        oc.config_env = {"KB_ECC": "curated", "KB_ECC_ROOT": str(self.pack_root)}
        with mock.patch.object(ecc, "resolve", side_effect=RuntimeError("boom")):
            cfg = json.loads(oc._config_content(TASK_PERMISSION_CONFIG))
        self.assertNotIn("skills", cfg)

        cl = ClaudeAgent(claude_bin="claude", mode="host", base_env={})
        cl.config_env = {"KB_ECC": "curated", "KB_ECC_ROOT": str(self.pack_root)}
        with mock.patch.object(ecc, "resolve", side_effect=RuntimeError("boom")):
            agents = json.loads(cl._agents_json())
        self.assertEqual(set(agents), {"reviewer"})

    def test_claude_agents_json_merges_ecc_and_reviewer_wins(self):
        from providers.claude import ClaudeAgent

        agent = ClaudeAgent(
            claude_bin="claude",
            mode="host",
            base_env={},
            reviewer_model="claude-reviewer",
        )
        plain = json.loads(agent._agents_json())
        self.assertEqual(set(plain), {"reviewer"})

        agent.config_env = {"KB_ECC": "curated", "KB_ECC_ROOT": str(self.pack_root)}
        merged = json.loads(agent._agents_json())
        self.assertIn("code-reviewer", merged)
        self.assertEqual(merged["reviewer"]["model"], "claude-reviewer")
        self.assertEqual(merged["reviewer"]["tools"], ["Read", "Grep", "Glob"])


if __name__ == "__main__":
    unittest.main()
