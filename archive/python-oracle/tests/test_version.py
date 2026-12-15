"""Tests for the root VERSION file and version.py reader."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import version  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class TestVersionFile(unittest.TestCase):
    def test_version_file_is_valid_and_matches_base_version(self):
        text = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertTrue(version.is_valid_version(text))
        self.assertEqual(text, version.BASE_VERSION)

    def test_runtime_version_builds_on_base_version(self):
        self.assertTrue(version.VERSION.startswith(version.BASE_VERSION))
        self.assertTrue(version.is_valid_version(version.VERSION))
        self.assertEqual(version.VERSION, version.__version__)


class TestReadVersion(unittest.TestCase):
    def test_is_valid_version(self):
        self.assertTrue(version.is_valid_version("1.2.3"))
        self.assertFalse(version.is_valid_version("1.2"))

    def test_reads_valid_value_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_text("1.2.3\n", encoding="utf-8")
            self.assertEqual(version.read_version(path), "1.2.3")

    def test_accepts_prerelease_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_text("2.0.0-rc.1\n", encoding="utf-8")
            self.assertEqual(version.read_version(path), "2.0.0-rc.1")

    def test_accepts_prerelease_and_build_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_text("1.2.3-rc.1+build.5\n", encoding="utf-8")
            self.assertEqual(version.read_version(path), "1.2.3-rc.1+build.5")

    def test_empty_content_returns_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_text("", encoding="utf-8")
            self.assertEqual(version.read_version(path), "0.0.0")

    def test_whitespace_only_content_returns_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_text("   \n\t\n", encoding="utf-8")
            self.assertEqual(version.read_version(path), "0.0.0")

    def test_missing_file_returns_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "does-not-exist"
            self.assertEqual(version.read_version(path), "0.0.0")

    def test_invalid_content_returns_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_text("not-a-version\n", encoding="utf-8")
            self.assertEqual(version.read_version(path), "0.0.0")

    def test_short_version_returns_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_text("1.2\n", encoding="utf-8")
            self.assertEqual(version.read_version(path), "0.0.0")

    def test_non_utf8_content_returns_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_bytes(b"\xff\xfe")
            self.assertEqual(version.read_version(path), "0.0.0")


if __name__ == "__main__":
    unittest.main()
