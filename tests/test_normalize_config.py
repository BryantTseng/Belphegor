"""Tests for the one-shot config normalizer (scripts/normalize_config.py)."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.normalize_config as normalize_config  # noqa: E402


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


SAMPLE = (
    "# top comment stays\n"
    "config_version = 1\n"
    "\n"
    "[runtime]\n"
    "# provider comment\n"
    "agent_provider = \"agy\"\n"
    "board_provider = \"planka\"  # retired alias\n"
    "\n"
    "[board]\n"
    "trigger_label = \"agy\"\n"
    "planka_board_id = \"123\"\n"
    "custom_unknown = \"keep me\"\n"
    "\n"
    "[extra]\n"
    "LEGACY_KEY = \"kept\"\n"
    "\n"
    "[secrets]\n"
    "webhook_secret = \"keep-this\"\n"
    "planka_api_key = \"sk-do-not-print\"\n"
    "planka_admin_password = \"hunter2\"\n"
)


class NormalizeConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.path = self.base / "config.toml"
        self.path.write_text(SAMPLE, encoding="utf-8")
        self.path.chmod(0o600)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = normalize_config.main(["--path", str(self.path), *args])
        return code, out.getvalue()

    def test_dry_run_does_not_write(self):
        code, out = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), SAMPLE)
        self.assertIn("dry run: no changes written", out)
        self.assertIn('board_provider: set [runtime] board_provider', out)
        self.assertIn("removed planka keys: 3", out)
        self.assertNotIn("group/world-accessible", out)
        self.assertEqual(list(self.base.glob("config.toml.bak.*")), [])

    def test_provider_alias_is_case_insensitive(self):
        for raw in ("Planka", "PLANKA", "  planka  "):
            with self.subTest(raw=raw):
                self.path.write_text(
                    SAMPLE.replace('board_provider = "planka"', f'board_provider = "{raw}"'),
                    encoding="utf-8",
                )
                code, _ = self._run("--write")
                self.assertEqual(code, 0)
                parsed = tomllib.loads(self.path.read_text(encoding="utf-8"))
                self.assertEqual(parsed["runtime"]["board_provider"], "builtin")

    def test_dotted_key_config_is_refused_without_writing(self):
        dotted = 'runtime.board_provider = "planka"\nconfig_version = 1\n'
        self.path.write_text(dotted, encoding="utf-8")

        dry_code, dry_out = self._run()
        self.assertEqual(dry_code, 2)
        self.assertIn("refusing to write", dry_out)
        self.assertIn("would not parse as TOML", dry_out)

        code, out = self._run("--write")
        self.assertEqual(code, 2)
        self.assertIn("refusing to write", out)
        self.assertEqual(self.path.read_text(encoding="utf-8"), dotted)
        self.assertEqual(list(self.base.glob("config.toml.bak.*")), [])

    def test_dotted_key_inside_runtime_section_still_normalizes(self):
        text = '[runtime]\nagent_provider = "agy"\nruntime.board_provider = "planka"\n'
        self.path.write_text(text, encoding="utf-8")
        code, _ = self._run("--write")
        self.assertEqual(code, 0)
        parsed = tomllib.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["runtime"]["board_provider"], "builtin")
        self.assertEqual(parsed["runtime"]["agent_provider"], "agy")

    def test_world_accessible_parent_warns_without_chmod(self):
        original_mode = _mode(self.base)
        try:
            self.base.chmod(0o755)
            code, out = self._run()
            self.assertEqual(code, 0)
            self.assertIn("group/world-accessible", out)
            self.assertEqual(_mode(self.base), 0o755)
        finally:
            self.base.chmod(original_mode)

    def test_explicit_dry_run_flag_matches_default(self):
        code, out = self._run("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), SAMPLE)
        self.assertIn("dry run: no changes written", out)
        self.assertEqual(list(self.base.glob("config.toml.bak.*")), [])

    def test_write_and_dry_run_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                normalize_config.main(
                    ["--path", str(self.path), "--write", "--dry-run"]
                )
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.path.read_text(encoding="utf-8"), SAMPLE)

    def test_write_normalizes_and_makes_private_backup(self):
        code, out = self._run("--write")
        self.assertEqual(code, 0)

        text = self.path.read_text(encoding="utf-8")
        parsed = tomllib.loads(text)

        self.assertEqual(parsed["runtime"]["board_provider"], "builtin")
        self.assertEqual(parsed["runtime"]["agent_provider"], "agy")
        self.assertNotIn("planka_board_id", parsed["board"])
        self.assertEqual(parsed["board"]["custom_unknown"], "keep me")
        self.assertEqual(parsed["board"]["trigger_label"], "agy")
        self.assertNotIn("planka_api_key", parsed["secrets"])
        self.assertNotIn("planka_admin_password", parsed["secrets"])
        self.assertEqual(parsed["secrets"]["webhook_secret"], "keep-this")
        self.assertEqual(parsed["extra"]["LEGACY_KEY"], "kept")

        # Comments and unrelated lines survive.
        self.assertIn("# top comment stays", text)
        self.assertIn("# provider comment", text)
        self.assertIn("# retired alias", text)
        self.assertEqual(_mode(self.path), 0o600)

        backups = list(self.base.glob("config.toml.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), SAMPLE)
        self.assertEqual(_mode(backups[0]), 0o600)
        self.assertIn("updated: normalized config written", out)

    def test_write_is_idempotent(self):
        first_code, _ = self._run("--write")
        self.assertEqual(first_code, 0)
        normalized = self.path.read_text(encoding="utf-8")
        backups_after_first = sorted(self.base.glob("config.toml.bak.*"))

        second_code, out = self._run("--write")
        self.assertEqual(second_code, 0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), normalized)
        self.assertIn("already normalized; nothing to do", out)
        self.assertEqual(sorted(self.base.glob("config.toml.bak.*")), backups_after_first)

    def test_summary_never_prints_secret_values(self):
        _, out = self._run("--write")
        self.assertNotIn("sk-do-not-print", out)
        self.assertNotIn("hunter2", out)
        self.assertNotIn("keep-this", out)

    def test_clean_config_is_untouched(self):
        clean = (
            "[runtime]\n"
            "board_provider = \"builtin\"\n"
            "\n"
            "[secrets]\n"
            "webhook_secret = \"abc\"\n"
        )
        self.path.write_text(clean, encoding="utf-8")
        code, out = self._run("--write")
        self.assertEqual(code, 0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), clean)
        self.assertIn("board_provider: already builtin", out)
        self.assertEqual(list(self.base.glob("config.toml.bak.*")), [])

    def test_missing_config_errors_without_creating_files(self):
        missing = self.base / "missing.toml"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = normalize_config.main(["--path", str(missing), "--write"])
        self.assertEqual(code, 2)
        self.assertFalse(missing.exists())
        self.assertIn("config not found", out.getvalue())

    def test_invalid_toml_errors(self):
        self.path.write_text("[runtime\nboard_provider = 1\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = normalize_config.main(["--path", str(self.path), "--write"])
        self.assertEqual(code, 2)
        self.assertIn("invalid TOML", out.getvalue())

    def test_missing_provider_is_added(self):
        self.path.write_text("[runtime]\nagent_provider = \"agy\"\n", encoding="utf-8")
        code, _ = self._run("--write")
        self.assertEqual(code, 0)
        parsed = tomllib.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["runtime"]["board_provider"], "builtin")
        self.assertEqual(parsed["runtime"]["agent_provider"], "agy")

    def test_missing_runtime_section_is_appended(self):
        self.path.write_text("[board]\ntrigger_label = \"agy\"\n", encoding="utf-8")
        code, _ = self._run("--write")
        self.assertEqual(code, 0)
        parsed = tomllib.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["runtime"]["board_provider"], "builtin")
        self.assertEqual(parsed["board"]["trigger_label"], "agy")

    def test_help_exits_zero(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                normalize_config.main(["--help"])
        self.assertEqual(caught.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
