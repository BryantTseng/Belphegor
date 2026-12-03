"""Offline unit tests for the ECC harness pack integration."""

from __future__ import annotations

import json
import os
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
        env = {"KB_ECC": "curated", "KB_ECC_ROOT": str(self.tmp / "missing")}
        self.assertIsNone(ecc.resolve(env))
        self.assertIsNone(ecc.resolve({}))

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
        self.assertEqual(cfg["agents"]["code-reviewer"]["mode"], "subagent")
        self.assertIn("Review the diff", cfg["agents"]["code-reviewer"]["prompt"])
        self.assertNotIn("reviewer", cfg["agents"])
        self.assertNotIn("build", cfg["agents"])
        self.assertNotIn("default_agent", cfg)
        self.assertEqual(len(cfg["instructions"]), 1)
        self.assertTrue(cfg["instructions"][0].endswith("INSTRUCTIONS.md"))
        joined = " ".join(cfg["instructions"])
        self.assertNotIn("AGENTS.md", joined)
        self.assertNotIn("CONTRIBUTING.md", joined)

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
        self.assertIn("and 2 more", block)
        self.assertNotIn("build", block)

    def test_merged_skills_dir_concurrent_calls(self):
        from concurrent.futures import ThreadPoolExecutor

        old_state = os.environ.get("KB_STATE_ROOT")
        os.environ["KB_STATE_ROOT"] = str(self.tmp / "state")
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: ecc.merged_skills_dir(self.pack), range(2)))
        finally:
            if old_state is None:
                os.environ.pop("KB_STATE_ROOT", None)
            else:
                os.environ["KB_STATE_ROOT"] = old_state
        for merged in results:
            self.assertTrue(merged.is_dir())
            self.assertTrue((merged / "tdd-workflow").is_dir())

    def test_merged_skills_dir_includes_base(self):
        base = self.tmp / "base-skills"
        _write(base / "board-cli" / "SKILL.md", "# board\n")
        _write(base / "tdd-workflow" / "SKILL.md", "# base duplicate\n")
        old_state = os.environ.get("KB_STATE_ROOT")
        os.environ["KB_STATE_ROOT"] = str(self.tmp / "state")
        try:
            merged = ecc.merged_skills_dir(self.pack, base)
        finally:
            if old_state is None:
                os.environ.pop("KB_STATE_ROOT", None)
            else:
                os.environ["KB_STATE_ROOT"] = old_state
        names = {p.name for p in merged.iterdir()}
        self.assertIn("tdd-workflow", names)
        self.assertIn("api-design", names)
        self.assertIn("board-cli", names)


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
        self.assertEqual(cfg["permission"], "allow")
        self.assertTrue(any(p.endswith("/tdd-workflow") for p in cfg["skills"]))
        self.assertIn("code-reviewer", cfg["agents"])
        self.assertEqual(cfg["agents"]["reviewer"]["model"], "openrouter/x/reviewer")

        audit = json.loads(agent._config_content(TASK_PERMISSION_CONFIG.replace('"allow"', '{"*": "deny"}'), with_ecc=False))
        self.assertNotIn("code-reviewer", audit["agents"])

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
