"""Tests for the ``KB_`` -> ``BELPHEGOR_`` env-prefix migration helper.

The utility mirrors :mod:`migrate_env` (which handled ``BRIDGE_`` -> ``KB_``):
it rewrites env keys and comments only, leaves values/paths untouched, writes
atomically with a mode-0600 backup, supports ``--dry-run``, is idempotent, and
never prints env values.
"""

from __future__ import annotations

import contextlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import migrate_env_prefix
from migrate_env_prefix import rewrite_env_file, rewrite_env_text


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class TestRewriteEnvText(unittest.TestCase):
    def test_key_rewrite_and_value_preservation(self):
        text = (
            "KB_PORT=8787\n"
            "KB_PUBLIC_URL=http://localhost:8787\n"
            "PLANKA_URL=http://localhost:8787/board\n"
            "KB_REPOS_ROOT=~/workspace/kb-agent/repos\n"
            "KB_AGENT_IMAGE=kb-agent:latest\n"
            "UNRELATED=KB_NOT_A_KEY\n"
        )
        out, changed = rewrite_env_text(text)

        self.assertEqual(changed, 4)
        self.assertIn("BELPHEGOR_PORT=8787\n", out)
        self.assertIn("BELPHEGOR_PUBLIC_URL=http://localhost:8787\n", out)
        self.assertIn("PLANKA_URL=http://localhost:8787/board\n", out)
        # Values (including paths and image names) are never rewritten.
        self.assertIn("BELPHEGOR_REPOS_ROOT=~/workspace/kb-agent/repos\n", out)
        self.assertIn("BELPHEGOR_AGENT_IMAGE=kb-agent:latest\n", out)
        # Only env-key positions on the left of ``=`` are touched.
        self.assertIn("UNRELATED=KB_NOT_A_KEY\n", out)

    def test_comment_rewrite(self):
        text = (
            "# KB_PORT lives in ~/.config/kb-agent/env\n"
            "KB_PORT=8787  # keep in sync with KB_PUBLIC_URL\n"
        )
        out, changed = rewrite_env_text(text)

        self.assertEqual(changed, 2)
        self.assertIn("# BELPHEGOR_PORT lives in ~/.config/kb-agent/env\n", out)
        # The key is rewritten; the inline comment after the value is left
        # byte-for-byte untouched (values/spacing are preserved).
        self.assertIn(
            "BELPHEGOR_PORT=8787  # keep in sync with KB_PUBLIC_URL\n", out
        )

    def test_export_prefix_and_indentation_are_preserved(self):
        text = (
            "export KB_PORT=8787\n"
            "  export KB_PUBLIC_URL='http://localhost:8787'\n"
        )
        out, changed = rewrite_env_text(text)

        self.assertEqual(changed, 2)
        self.assertIn("export BELPHEGOR_PORT=8787\n", out)
        self.assertIn("  export BELPHEGOR_PUBLIC_URL='http://localhost:8787'\n", out)

    def test_crlf_line_endings_are_preserved(self):
        text = "KB_PORT=8787\r\n# KB_PUBLIC_URL comment\r\nPLANKA_URL=x\r\n"
        out, changed = rewrite_env_text(text)

        self.assertEqual(changed, 2)
        self.assertIn("BELPHEGOR_PORT=8787\r\n", out)
        self.assertIn("# BELPHEGOR_PUBLIC_URL comment\r\n", out)
        self.assertIn("PLANKA_URL=x\r\n", out)
        self.assertNotIn("\n", out.replace("\r\n", ""))

    def test_idempotent_text(self):
        migrated = "BELPHEGOR_PORT=8787\nBELPHEGOR_PUBLIC_URL=http://localhost:8787\n"
        out, changed = rewrite_env_text(migrated)

        self.assertEqual(changed, 0)
        self.assertEqual(out, migrated)

    def test_does_not_double_prefix_already_migrated_keys(self):
        text = "BELPHEGOR_KB_PORT=8787\n"
        out, changed = rewrite_env_text(text)

        self.assertEqual(changed, 0)
        self.assertEqual(out, text)

    def test_legacy_duplicate_is_dropped_when_canonical_present(self):
        for text, expected in (
            (
                "BELPHEGOR_PORT=9999\nKB_PORT=8888\n",
                "BELPHEGOR_PORT=9999\n",
            ),
            (
                "KB_PORT=8888\nBELPHEGOR_PORT=9999\n",
                "BELPHEGOR_PORT=9999\n",
            ),
        ):
            with self.subTest(order=text.splitlines()[0]):
                out, changed = rewrite_env_text(text)
                self.assertEqual(out, expected)
                self.assertEqual(changed, 1)

    def test_comments_are_not_dropped_as_duplicates(self):
        text = (
            "# KB_PORT is the console port\n"
            "BELPHEGOR_PORT=9999\n"
            "KB_PORT=8888\n"
        )
        out, changed = rewrite_env_text(text)

        self.assertEqual(changed, 2)
        self.assertEqual(
            out, "# BELPHEGOR_PORT is the console port\nBELPHEGOR_PORT=9999\n"
        )


class TestRewriteEnvFile(unittest.TestCase):
    def test_backup_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            original = "KB_PORT=8787\nKB_PUBLIC_URL='http://localhost:8787'\n"
            path.write_text(original, encoding="utf-8")
            os.chmod(path, 0o600)

            result = rewrite_env_file(path)

            self.assertEqual(result["changed"], 2)
            backup = Path(str(result["backup"]))
            self.assertTrue(backup.exists())
            self.assertEqual(backup.read_text(encoding="utf-8"), original)
            self.assertEqual(mode_of(backup), 0o600)
            self.assertEqual(mode_of(path), 0o600)
            text = path.read_text(encoding="utf-8")
            self.assertIn("BELPHEGOR_PORT=8787", text)
            self.assertIn("BELPHEGOR_PUBLIC_URL='http://localhost:8787'", text)

    def test_idempotent_file_writes_no_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text("KB_PORT=8787\n", encoding="utf-8")
            first = rewrite_env_file(path)
            self.assertEqual(first["changed"], 1)
            self.assertIsNotNone(first["backup"])

            second = rewrite_env_file(path)
            self.assertEqual(second["changed"], 0)
            self.assertIsNone(second["backup"])
            backups = list(Path(tmp).glob("env.bak.*"))
            self.assertEqual(len(backups), 1)

    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            original = "KB_PORT=8787\n"
            path.write_text(original, encoding="utf-8")

            result = rewrite_env_file(path, dry_run=True)

            self.assertEqual(result["changed"], 1)
            self.assertIsNone(result["backup"])
            self.assertTrue(result["dry_run"])
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertEqual(list(Path(tmp).glob("env.bak.*")), [])

    def test_missing_file_is_a_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = rewrite_env_file(Path(tmp) / "missing")

            self.assertEqual(result["changed"], 0)
            self.assertFalse(result["exists"])
            self.assertIsNone(result["backup"])

    def test_symlinked_env_rewrites_target_and_keeps_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "real-env"
            target.write_text("KB_PORT=8787\n", encoding="utf-8")
            os.chmod(target, 0o600)
            link = root / "env-link"
            link.symlink_to(target)

            result = rewrite_env_file(link)

            self.assertEqual(result["changed"], 1)
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), target)
            self.assertIn("BELPHEGOR_PORT=8787", target.read_text(encoding="utf-8"))
            self.assertEqual(mode_of(target), 0o600)
            self.assertIsNotNone(result["backup"])
            self.assertEqual(mode_of(Path(str(result["backup"]))), 0o600)


class TestDefaultPath(unittest.TestCase):
    def test_prefers_new_path_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            new_env = home / ".config" / "belphegor" / "env"
            old_env = home / ".config" / "kb-agent" / "env"
            for path in (new_env, old_env):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                self.assertEqual(migrate_env_prefix.default_env_path(), str(new_env))

    def test_falls_back_to_legacy_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old_env = home / ".config" / "kb-agent" / "env"
            old_env.parent.mkdir(parents=True)
            old_env.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                self.assertEqual(migrate_env_prefix.default_env_path(), str(old_env))

    def test_returns_new_default_when_neither_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                self.assertEqual(
                    migrate_env_prefix.default_env_path(),
                    migrate_env_prefix.DEFAULT_ENV_PATH,
                )


class TestCli(unittest.TestCase):
    def test_main_reports_without_printing_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text(
                "KB_PORT=8787\nOPENROUTER_API_KEY=sk-do-not-print\n",
                encoding="utf-8",
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = migrate_env_prefix.main(["--path", str(path)])
            printed = stdout.getvalue() + stderr.getvalue()
            rewritten = path.read_text(encoding="utf-8")

        self.assertEqual(code, 0)
        self.assertNotIn("sk-do-not-print", printed)
        self.assertNotIn("8787", printed)
        self.assertIn(str(path), printed)
        self.assertIn("BELPHEGOR_PORT=8787", rewritten)

    def test_main_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            original = "KB_PORT=8787\n"
            path.write_text(original, encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = migrate_env_prefix.main(["--path", str(path), "--dry-run"])

            self.assertEqual(code, 0)
            self.assertEqual(path.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
