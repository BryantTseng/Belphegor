"""Tests for the auto-reload watch list and source validation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from belphegor.main import changed_sources_are_valid, watched_sources

ROOT = Path(__file__).resolve().parent.parent


class TestWatchedSources(unittest.TestCase):
    def test_includes_root_version_file(self):
        self.assertTrue((ROOT / "VERSION").is_file())
        self.assertIn(ROOT / "VERSION", watched_sources())

    def test_includes_root_modules(self):
        watched = watched_sources()
        for name in (
            "bridge.py",
            "config.py",
            "prompts.py",
            "page_theme.py",
            "settings_schema.py",
            "version.py",
        ):
            with self.subTest(name=name):
                self.assertTrue((ROOT / name).is_file(), f"missing source {name}")
                self.assertIn(ROOT / name, watched)

    def test_includes_agent_prompts_module(self):
        # Reviewer prompt text lives in belphegor/agent_prompts.py; the package
        # tree is watched recursively, so an edit reloads the bridge.
        path = ROOT / "belphegor" / "agent_prompts.py"
        self.assertTrue(path.is_file())
        self.assertIn(path, watched_sources())

    def test_retired_facades_are_not_watched(self):
        names = {path.name for path in watched_sources()}
        self.assertNotIn("ui.py", names)
        self.assertNotIn("report_ui.py", names)

    def test_watched_sources_exist(self):
        for path in watched_sources():
            self.assertTrue(path.is_file(), f"watched source missing: {path}")


class TestChangedSourcesAreValid(unittest.TestCase):
    def test_accepts_non_python_version_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "VERSION"
            version_file.write_text("1.2.3\n", encoding="utf-8")
            self.assertTrue(changed_sources_are_valid([version_file]))

    def test_accepts_valid_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            module = Path(tmp) / "good.py"
            module.write_text("VALUE = 1\n", encoding="utf-8")
            self.assertTrue(changed_sources_are_valid([module]))

    def test_rejects_broken_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            module = Path(tmp) / "broken.py"
            module.write_text("def broken(:\n", encoding="utf-8")
            with self.assertLogs("bridge", level="ERROR"):
                self.assertFalse(changed_sources_are_valid([module]))

    def test_version_and_python_are_checked_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "VERSION"
            version_file.write_text("1.2.3\n", encoding="utf-8")
            module = Path(tmp) / "good.py"
            module.write_text("VALUE = 1\n", encoding="utf-8")
            self.assertTrue(changed_sources_are_valid([version_file, module]))


if __name__ == "__main__":
    unittest.main()
