"""Offline unit tests for the first-party core skills pack."""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import skills_pack


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestSkillsResolution(unittest.TestCase):
    def test_resolve_returns_core_skills(self):
        pack = skills_pack.resolve()
        self.assertIsNotNone(pack)
        assert pack is not None
        self.assertEqual(pack.names(), skills_pack.CORE_SKILLS)
        self.assertEqual(
            set(pack.names()),
            {"belphegor", "kb-investigation", "kb-verification", "kb-diagram"},
        )
        self.assertEqual(pack.version, "1")
        self.assertEqual(pack.root, ROOT / "skills")
        self.assertEqual(skills_pack.skills_dir(pack), ROOT / "skills")
        self.assertEqual(skills_pack.skills_dir(None), ROOT / "skills")
        # The board skill itself is renamed; the remaining core skills keep
        # their historical names.
        self.assertEqual(pack.names()[0], "belphegor")
        board_skill = pack.get("belphegor")
        assert board_skill is not None
        self.assertEqual(board_skill.path, ROOT / "skills" / "belphegor")
        self.assertTrue((board_skill.path / "SKILL.md").is_file())
        self.assertTrue(
            (board_skill.path / "scripts" / "belphegor.py").is_file()
        )

    def test_enabled_values(self):
        self.assertTrue(skills_pack.enabled({}))
        for on in ("1", "on", "true", "yes", "ON"):
            self.assertTrue(skills_pack.enabled({"BELPHEGOR_SKILLS": on}), on)
        for off in ("0", "false", "off", "no", "", "  ", "OFF"):
            self.assertFalse(skills_pack.enabled({"BELPHEGOR_SKILLS": off}), off)
        self.assertIsNone(skills_pack.resolve({"BELPHEGOR_SKILLS": "off"}))

    def test_skill_frontmatter_and_body(self):
        pack = skills_pack.resolve()
        assert pack is not None
        investigation = pack.get("kb-investigation")
        assert investigation is not None
        self.assertTrue(investigation.description)
        self.assertNotIn("\n", investigation.description)
        self.assertIn("unfamiliar", investigation.description)
        body = investigation.body()
        self.assertNotIn("---\nname:", body)
        self.assertIn("# KB Investigation", body)

    def test_diagram_skill_is_svg_only(self):
        pack = skills_pack.resolve()
        assert pack is not None
        diagram = pack.get("kb-diagram")
        assert diagram is not None
        self.assertTrue(diagram.description)
        self.assertNotIn("\n", diagram.description)
        body = diagram.body()
        self.assertIn("<svg", body)
        self.assertIn("```svg", body)
        for retired in ("mermaid", "diagram-design"):
            self.assertNotIn(retired, diagram.description.lower())
            self.assertNotIn(retired, body.lower())
        blocks = re.findall(r"```svg\n(.*?)```", body, re.S)
        self.assertEqual(len(blocks), 4)
        for block in blocks:
            lowered = block.lower()
            for unsafe in ("<script", "onload=", 'href="http', "<image"):
                self.assertNotIn(unsafe, lowered)
            root = ET.fromstring(block)
            self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
            self.assertTrue(root.get("viewBox"))

    def test_missing_skill_dir_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            skills_root = repo / "skills"
            (skills_root).mkdir(parents=True)
            (skills_root / "VERSION").write_text("9\n", encoding="utf-8")
            present = [n for n in skills_pack.CORE_SKILLS if n != "kb-verification"]
            for name in present:
                _write(
                    skills_root / name / "SKILL.md",
                    f"---\nname: {name}\ndescription: test fixture\n---\n# {name}\n",
                )
            with mock.patch.object(skills_pack, "_REPO_ROOT", repo):
                pack = skills_pack.resolve({})
        assert pack is not None
        self.assertEqual(pack.names(), tuple(present))
        self.assertIsNone(pack.get("kb-verification"))

    def test_preload_and_advertised(self):
        pack = skills_pack.resolve()
        assert pack is not None

        plan = pack.preload("plan")
        assert plan is not None
        self.assertEqual(plan.name, "kb-investigation")
        self.assertNotIn("kb-investigation", [s.name for s in pack.advertised("plan")])

        for phase in ("implement", "review"):
            loaded = pack.preload(phase)
            assert loaded is not None
            self.assertEqual(loaded.name, "kb-verification")
            self.assertNotIn(
                "kb-verification", [s.name for s in pack.advertised(phase)]
            )

        self.assertIsNone(pack.preload("unknown"))
        self.assertEqual(
            {s.name for s in pack.advertised("spec")},
            set(skills_pack.CORE_SKILLS),
        )
        self.assertLess(len(pack.advertised("plan")), len(pack.skills))

    def test_describe(self):
        pack = skills_pack.resolve()
        self.assertEqual(
            skills_pack.describe(pack),
            "belphegor@1, kb-investigation@1, kb-verification@1, kb-diagram@1",
        )
        self.assertEqual(skills_pack.describe(None), "")


class TestOpencodeConfig(unittest.TestCase):
    def setUp(self):
        self.pack = skills_pack.resolve()
        assert self.pack is not None
        self.dirs = {s.path.resolve() for s in self.pack.skills}

    def test_list_shape(self):
        base = {"permission": "allow", "skills": ["/base/skill"], "agents": {"k": 1}}
        cfg = skills_pack.opencode_config(self.pack, base)
        self.assertEqual(base["skills"], ["/base/skill"])  # input untouched
        paths = [Path(p).resolve() for p in cfg["skills"]]
        self.assertIn(Path("/base/skill").resolve(), paths)
        for directory in self.dirs:
            self.assertIn(directory, paths)
        self.assertEqual(cfg["permission"], "allow")
        self.assertEqual(cfg["agents"], {"k": 1})

    def test_dict_shape_and_dedupe(self):
        existing = str(self.pack.get("belphegor").path.resolve())  # type: ignore[union-attr]
        base = {"skills": {"paths": ["/base", existing]}}
        cfg = skills_pack.opencode_config(self.pack, base)
        paths = cfg["skills"]["paths"]
        self.assertEqual(len(paths), len([Path(p).resolve() for p in paths]))
        self.assertEqual(paths.count(existing), 1)
        self.assertIn("/base", paths)
        self.assertEqual(base["skills"]["paths"], ["/base", existing])

    def test_dict_shape_phase_excludes_preloaded(self):
        cfg = skills_pack.opencode_config(self.pack, {"skills": {"paths": []}}, "plan")
        paths = {Path(p).resolve() for p in cfg["skills"]["paths"]}
        self.assertNotIn(self.pack.get("kb-investigation").path.resolve(), paths)  # type: ignore[union-attr]
        self.assertIn(self.pack.get("kb-verification").path.resolve(), paths)  # type: ignore[union-attr]

    def test_missing_skills_key_uses_dict_shape(self):
        cfg = skills_pack.opencode_config(self.pack, {})
        self.assertIsInstance(cfg["skills"], dict)
        self.assertIn("paths", cfg["skills"])
        self.assertEqual(len(cfg["skills"]["paths"]), len(self.pack.skills))

    def test_none_pack_is_noop(self):
        base = {"skills": ["/base"]}
        self.assertIs(skills_pack.opencode_config(None, base), base)
        self.assertEqual(skills_pack.prompt_block(None, "claude"), "")
        self.assertEqual(skills_pack.describe(None), "")


class TestMaterializeAgy(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pack = skills_pack.resolve()
        assert self.pack is not None

    def test_creates_symlinks_and_reviewer(self):
        cwd = self.tmp / "work"
        root = skills_pack.materialize_agy(self.pack, cwd)
        self.assertEqual(root, cwd / ".agents")
        for name in skills_pack.CORE_SKILLS:
            link = cwd / ".agents" / "skills" / name
            self.assertTrue(link.is_symlink(), name)
            self.assertTrue(link.is_dir(), name)
            self.assertTrue((link / "SKILL.md").is_file(), name)
        rendered = (cwd / ".agents" / "agents" / "reviewer.md").read_text()
        self.assertIn("name: reviewer", rendered)
        self.assertIn("description:", rendered)
        self.assertIn("read-only", rendered)
        self.assertIn("no shell", rendered.lower())
        self.assertIn("never run", rendered.lower())

    def test_reviewer_prompt_forbids_running_commands(self):
        prompt = skills_pack.REVIEWER_INSTRUCTIONS
        self.assertIn("no shell", prompt.lower())
        self.assertIn("never run", prompt.lower())
        self.assertIn("read-only", prompt.lower())
        self.assertIn("verification receipt", prompt.lower())
        self.assertIn("tree sha", prompt.lower())
        self.assertIn("PASS / FAIL", prompt)
        self.assertIn("path:line", prompt)
        self.assertIn("missing", prompt.lower())
        self.assertIn("stale", prompt.lower())
        # Fail closed on bridge-stamped evidence, without demanding reproduction
        # the reviewer cannot perform (no shell, so no `git status`/`rev-parse`).
        flat = " ".join(prompt.lower().split())
        self.assertIn("fails closed", flat)
        self.assertIn("diff header", flat)
        self.assertIn("clean/dirty marker", flat)
        self.assertIn("marked dirty or provisional", flat)
        self.assertIn("has a result but no command", flat)
        self.assertNotIn("git status --porcelain", prompt)
        self.assertNotIn("rev-parse", prompt)
        self.assertNotIn("must report `git status` as empty", prompt)
        # reviewer_prompt() is the same text, stripped and newline-terminated.
        self.assertEqual(
            skills_pack.reviewer_prompt(), prompt.strip() + "\n"
        )

    def test_prunes_stale_bridge_children_only(self):
        cwd = self.tmp / "work"
        _write(cwd / ".agents" / "skills" / "kb-verification" / "stale.txt", "old\n")
        _write(cwd / ".agents" / "skills" / "user-skill" / "SKILL.md", "# keep\n")
        _write(cwd / ".agents" / "agents" / "reviewer.md", "stale reviewer\n")

        skills_pack.materialize_agy(self.pack, cwd)

        verification = cwd / ".agents" / "skills" / "kb-verification"
        self.assertTrue(verification.is_symlink())
        self.assertFalse((verification / "stale.txt").exists())
        self.assertTrue((cwd / ".agents" / "skills" / "user-skill" / "SKILL.md").is_file())
        self.assertIn(
            "read-only", (cwd / ".agents" / "agents" / "reviewer.md").read_text()
        )

    def test_none_pack_creates_reviewer_without_skills(self):
        cwd = self.tmp / "work"
        skills_pack.materialize_agy(None, cwd)
        self.assertEqual(
            list((cwd / ".agents" / "skills").iterdir()), []
        )
        self.assertTrue((cwd / ".agents" / "agents" / "reviewer.md").is_file())


class TestPromptBlock(unittest.TestCase):
    def setUp(self):
        self.pack = skills_pack.resolve()
        assert self.pack is not None

    def test_header_count_and_provider_hints(self):
        opencode = skills_pack.prompt_block(self.pack, "opencode")
        self.assertTrue(opencode.startswith("## Skills"))
        self.assertIn("4 skills are available", opencode)
        self.assertIn("`skill` tool", opencode)

        claude = skills_pack.prompt_block(self.pack, "claude")
        self.assertIn("`Skill` tool", claude)

        agy = skills_pack.prompt_block(self.pack, "agy")
        self.assertIn(".agents/skills", agy)

        for block in (opencode, claude, agy):
            self.assertNotIn("E" + "CC", block)

    def test_preloaded_body_inline_and_not_advertised(self):
        body_phrase = "Use this skill before proposing a plan"
        block = skills_pack.prompt_block(self.pack, "claude", "plan")
        self.assertIn("3 skills are available", block)
        self.assertIn("### Already loaded: kb-investigation", block)
        self.assertIn(body_phrase, block)
        self.assertIn("do not load it again", block)
        # The preloaded skill's capability line must not be advertised again.
        self.assertNotIn("Planning, unfamiliar repo, tracing code", block)
        self.assertIn("Before claiming done", block)
        self.assertIn("kb-diagram", block)
        self.assertIn("(inline SVG)", block)

    def test_implement_preloads_verification(self):
        block = skills_pack.prompt_block(self.pack, "opencode", "implement")
        self.assertIn("### Already loaded: kb-verification", block)
        self.assertIn("without command output is a guess", block.lower())
        self.assertNotIn("Before claiming done", block)
        self.assertIn("Planning, unfamiliar repo", block)

    def test_no_phase_advertises_everything(self):
        block = skills_pack.prompt_block(self.pack, "opencode")
        self.assertNotIn("### Already loaded:", block)
        for name in skills_pack.CORE_SKILLS:
            self.assertIn(name, block)


class TestStatus(unittest.TestCase):
    def test_status_fields(self):
        stats = skills_pack.status({})
        self.assertTrue(stats["enabled"])
        self.assertEqual(stats["version"], "1")
        self.assertEqual(stats["skills"], list(skills_pack.CORE_SKILLS))
        self.assertEqual(stats["preload_by_phase"], skills_pack.PRELOAD_BY_PHASE)
        self.assertEqual(stats["root"], str(ROOT / "skills"))

    def test_status_disabled(self):
        stats = skills_pack.status({"BELPHEGOR_SKILLS": "off"})
        self.assertFalse(stats["enabled"])
        self.assertEqual(stats["skills"], [])
        self.assertEqual(stats["version"], "")

    def test_status_never_raises(self):
        with mock.patch.object(
            skills_pack, "resolve", side_effect=RuntimeError("boom")
        ):
            stats = skills_pack.status({})
        self.assertFalse(stats["enabled"])
        self.assertIn("error", stats)
        self.assertEqual(stats["skills"], [])

    def test_resolve_never_raises(self):
        with mock.patch.object(skills_pack, "_version_of", side_effect=RuntimeError):
            # _version_of is called inside the guarded resolve body.
            self.assertIsNone(skills_pack.resolve({}))


if __name__ == "__main__":
    unittest.main()
