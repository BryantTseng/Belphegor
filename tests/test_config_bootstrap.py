"""Tests for the Planka-free config bootstrap."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import config_bootstrap  # noqa: E402


class SetEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "env"

    def tearDown(self):
        self.tmp.cleanup()

    def test_replaces_appends_and_removes_keys_preserving_comments(self):
        self.path.write_text("# keep me\nA=1\nB=old\nGONE=x\n", encoding="utf-8")

        config_bootstrap.set_env(
            self.path, {"B": "new value", "C": "3", "GONE": None}
        )

        text = self.path.read_text(encoding="utf-8")
        self.assertIn("# keep me", text)
        self.assertIn("A=1", text)
        self.assertIn('B="new value"', text)
        self.assertIn("C=3", text)
        self.assertNotIn("GONE", text)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_read_env_aliases_legacy_keys_and_prefers_canonical(self):
        self.path.write_text(
            "KB_PORT=8888\n"
            "KB_PUBLIC_URL=http://legacy.example:8888\n"
            "BELPHEGOR_PORT=9999\n",
            encoding="utf-8",
        )

        env = config_bootstrap.read_env(self.path)

        self.assertEqual(env["BELPHEGOR_PORT"], "9999")
        self.assertEqual(env["BELPHEGOR_PUBLIC_URL"], "http://legacy.example:8888")


class EnsureConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.config = base / "config.toml"
        self.legacy_env = base / "env"
        self.legacy_host = base / "planka-dot-env"

    def tearDown(self):
        self.tmp.cleanup()

    def _ensure(self):
        return config_bootstrap.ensure_config(
            self.config,
            legacy_env_path=self.legacy_env,
            legacy_host_env_path=self.legacy_host,
        )

    def _write_config(self, data: dict) -> None:
        data = dict(data)
        data.setdefault("config_version", 1)
        config.write_config_atomic(self.config, config.render_config(data))

    def test_fresh_install_copies_template_generates_secret_and_is_idempotent(self):
        first = self._ensure()
        second = self._ensure()

        self.assertTrue(first["WEBHOOK_SECRET"])
        self.assertEqual(first["WEBHOOK_SECRET"], second["WEBHOOK_SECRET"])
        self.assertEqual(first["BELPHEGOR_PUBLIC_URL"], "http://localhost:8787")

        self.assertTrue(self.config.is_file())
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.parent.stat().st_mode & 0o777, 0o700)

        raw = self.config.read_text(encoding="utf-8")
        self.assertTrue(
            raw.startswith(
                "# Belphegor configuration (formerly kb-agent; the only file you edit)."
            )
        )
        self.assertIn("config_version = 1", raw)
        self.assertIn("[secrets]", raw)
        self.assertIn('webhook_secret = "', raw)

        # The generic bootstrap must not mint Planka-only secrets or files.
        values = config.read_config_values(self.config)
        self.assertFalse(values.get("PLANKA_DB_PASSWORD"))
        self.assertFalse(values.get("PLANKA_SECRET_KEY"))
        self.assertFalse(values.get("PLANKA_API_KEY"))
        self.assertFalse((self.config.parent / "planka.env").exists())

    def test_existing_secret_and_values_are_preserved(self):
        self._write_config(
            {
                "runtime": {"public_url": "http://keep.example:9000"},
                "secrets": {
                    "webhook_secret": "do-not-touch",
                    "planka_api_key": "existing-admin-key",
                },
            }
        )

        first = self._ensure()
        second = self._ensure()

        self.assertEqual(first["WEBHOOK_SECRET"], "do-not-touch")
        self.assertEqual(second["WEBHOOK_SECRET"], "do-not-touch")
        self.assertEqual(first["BELPHEGOR_PUBLIC_URL"], "http://keep.example:9000")
        self.assertEqual(second["BELPHEGOR_PUBLIC_URL"], "http://keep.example:9000")
        values = config.read_config_values(self.config)
        self.assertEqual(values["PLANKA_API_KEY"], "existing-admin-key")

    def test_legacy_env_only_install_keeps_env_and_does_not_create_toml(self):
        self.legacy_env.write_text(
            "BELPHEGOR_PUBLIC_URL=http://legacy.example:9999\n"
            "BELPHEGOR_NOTIFY=off\n"
            "PLANKA_API_KEY=existing-admin-key\n"
            "WEBHOOK_SECRET=\n",
            encoding="utf-8",
        )

        first = self._ensure()
        second = self._ensure()

        self.assertFalse(self.config.exists())
        self.assertEqual(first["BELPHEGOR_PUBLIC_URL"], "http://legacy.example:9999")
        self.assertEqual(first["BELPHEGOR_NOTIFY"], "off")
        self.assertEqual(first["PLANKA_API_KEY"], "existing-admin-key")
        self.assertTrue(first["WEBHOOK_SECRET"])
        self.assertEqual(first["WEBHOOK_SECRET"], second["WEBHOOK_SECRET"])

        raw = config_bootstrap.read_env(self.legacy_env)
        self.assertEqual(raw["BELPHEGOR_NOTIFY"], "off")
        self.assertEqual(raw["PLANKA_API_KEY"], "existing-admin-key")
        self.assertEqual(raw["WEBHOOK_SECRET"], first["WEBHOOK_SECRET"])
        # PLANKA_URL is derived by config.load_config_env, not persisted by us.
        self.assertNotIn("PLANKA_URL", raw)
        self.assertFalse((self.legacy_env.parent / "planka.env").exists())

    def test_legacy_host_env_derives_public_url(self):
        self.legacy_env.write_text(
            "BELPHEGOR_PORT=9999\nKANBAN_HOST=wsl.local\n", encoding="utf-8"
        )
        self.legacy_host.write_text("KANBAN_HOST=wsl.local\n", encoding="utf-8")

        env = self._ensure()

        self.assertEqual(env["BELPHEGOR_PUBLIC_URL"], "http://wsl.local:9999")
        self.assertTrue(env["WEBHOOK_SECRET"])

    def test_approval_base_is_folded_into_public_url_and_removed(self):
        self.legacy_env.write_text(
            "BELPHEGOR_APPROVAL_BASE=http://approve.example/\n", encoding="utf-8"
        )

        env = self._ensure()

        self.assertEqual(env["BELPHEGOR_PUBLIC_URL"], "http://approve.example")
        self.assertNotIn("BELPHEGOR_APPROVAL_BASE", env)
        raw = config_bootstrap.read_env(self.legacy_env)
        self.assertNotIn("BELPHEGOR_APPROVAL_BASE", raw)

    def test_existing_loose_permissions_are_tightened(self):
        self._write_config({"runtime": {"public_url": "http://localhost:8787"}})
        self.config.chmod(0o644)
        self.config.parent.chmod(0o755)

        self._ensure()

        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.parent.stat().st_mode & 0o777, 0o700)


class MainTests(unittest.TestCase):
    def test_init_prints_console_without_planka(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = base / "config.toml"
            env_path = base / "env"
            with mock.patch.object(
                config_bootstrap, "CONFIG_PATH", cfg
            ), mock.patch.object(
                config_bootstrap, "ENV_PATH", env_path
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = config_bootstrap.main(["config_bootstrap.py", "init"])
            self.assertEqual(code, 0)
            text = out.getvalue()
            self.assertIn(f"Config ready: {cfg}", text)
            self.assertIn("Console: http://localhost:8787", text)
            self.assertNotIn("Planka:", text)
            self.assertTrue(cfg.is_file())

    def test_unknown_command_prints_usage(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = config_bootstrap.main(["config_bootstrap.py", "bogus"])
        self.assertEqual(code, 2)
        self.assertIn("python3 config_bootstrap.py init", out.getvalue())


if __name__ == "__main__":
    unittest.main()
