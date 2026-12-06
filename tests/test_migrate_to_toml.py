"""Tests for the one-shot env -> TOML migration tool."""

from __future__ import annotations

import contextlib
import io
import os
import stat
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import config
import migrate_to_toml
from migrate_to_toml import MigrationError, build_config_data, migrate, to_env


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def backups_for(path: Path) -> list[Path]:
    prefix = f"{path.name}.bak."
    return sorted(
        item for item in path.parent.iterdir() if item.name.startswith(prefix)
    )


def write_env(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    os.chmod(path, 0o600)


SAMPLE_ENV = (
    "BELPHEGOR_MAX_CONCURRENT=3\n"
    "BELPHEGOR_REQUIRE_INTAKE=true\n"
    "BELPHEGOR_TOOLS=gh, azure\n"
    "OPENROUTER_API_KEY=sk-test-secret\n"
    "BELPHEGOR_PUBLIC_URL=http://example:8787\n"
    "PLANKA_URL=http://example:8787/board\n"
    "BELPHEGOR_ENV_FILE=~/.config/belphegor/env\n"
    "NOT_A_SETTING=legacy value\n"
)


class TestMigrate(unittest.TestCase):
    def test_env_to_toml_values_secrets_extras_and_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "cfg" / "config.toml"
            write_env(env, SAMPLE_ENV)
            original = env.read_bytes()

            result = migrate(env, output)

            self.assertTrue(result["changed"])
            self.assertTrue(output.is_file())
            self.assertEqual(mode_of(output), 0o600)
            self.assertEqual(mode_of(output.parent), 0o700)
            data = tomllib.loads(output.read_text(encoding="utf-8"))
            text = output.read_text(encoding="utf-8")
            flat = config.flatten_config(data)

            self.assertEqual(data["config_version"], 1)
            self.assertEqual(data["runtime"]["max_concurrent"], 3)
            self.assertIs(data["runtime"]["require_intake"], True)
            self.assertEqual(data["tools"]["enabled"], ["gh", "azure"])
            self.assertEqual(
                data["secrets"]["openrouter_api_key"], "sk-test-secret"
            )
            self.assertEqual(data["runtime"]["public_url"], "http://example:8787")
            self.assertEqual(data["extra"]["NOT_A_SETTING"], "legacy value")
            self.assertEqual(flat["PLANKA_URL"], "http://example:8787/board")
            self.assertNotIn('PLANKA_URL =', text)
            self.assertNotIn('BELPHEGOR_ENV_FILE =', text)
            self.assertNotIn("BELPHEGOR_ENV_FILE", data.get("extra", {}))

            backup = Path(result["env_backup"])
            self.assertTrue(backup.is_file())
            self.assertTrue(backup.name.startswith("env.bak."))
            self.assertEqual(mode_of(backup), 0o600)
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(env.read_bytes(), original)

    def test_legacy_kb_env_keys_migrate_to_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(
                env,
                "KB_MAX_CONCURRENT=3\n"
                "KB_REQUIRE_INTAKE=true\n"
                "KB_TOOLS=gh, azure\n"
                "KB_PUBLIC_URL=http://example:8787\n",
            )

            result = migrate(env, output)

            self.assertTrue(result["changed"])
            data = tomllib.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(data["runtime"]["max_concurrent"], 3)
            self.assertIs(data["runtime"]["require_intake"], True)
            self.assertEqual(data["tools"]["enabled"], ["gh", "azure"])
            self.assertEqual(
                data["runtime"]["public_url"], "http://example:8787"
            )

    def test_idempotent_second_run_does_not_write_or_back_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(env, SAMPLE_ENV)

            first = migrate(env, output)
            self.assertTrue(first["changed"])
            output_text = output.read_text(encoding="utf-8")
            env_backups = backups_for(env)
            output_backups = backups_for(output)
            self.assertEqual(len(env_backups), 1)

            second = migrate(env, output)

            self.assertFalse(second["changed"])
            self.assertIsNone(second["env_backup"])
            self.assertIsNone(second["output_backup"])
            self.assertEqual(output.read_text(encoding="utf-8"), output_text)
            self.assertEqual(backups_for(env), env_backups)
            self.assertEqual(backups_for(output), output_backups)

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(env, SAMPLE_ENV)

            result = migrate(env, output, dry_run=True)

            self.assertTrue(result["changed"])
            self.assertTrue(result["dry_run"])
            self.assertFalse(output.exists())
            self.assertIsNone(result["env_backup"])
            self.assertEqual(backups_for(env), [])

    def test_dry_run_does_not_require_force_for_existing_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(env, SAMPLE_ENV)
            output.write_text("config_version = 1\n", encoding="utf-8")
            old = output.read_text(encoding="utf-8")

            result = migrate(env, output, dry_run=True)

            self.assertTrue(result["changed"])
            self.assertTrue(result["needs_force"])
            self.assertEqual(output.read_text(encoding="utf-8"), old)
            self.assertEqual(backups_for(env), [])

    def test_existing_output_requires_force_and_is_backed_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(env, SAMPLE_ENV)
            output.write_text("config_version = 1\n", encoding="utf-8")
            os.chmod(output, 0o600)
            old = output.read_text(encoding="utf-8")

            with self.assertRaises(MigrationError):
                migrate(env, output)
            self.assertEqual(output.read_text(encoding="utf-8"), old)

            result = migrate(env, output, force=True)
            self.assertTrue(result["changed"])
            self.assertTrue(result["output_backup"])
            backup = Path(result["output_backup"])
            self.assertTrue(backup.name.startswith("config.toml.bak."))
            self.assertEqual(backup.read_text(encoding="utf-8"), old)
            self.assertEqual(mode_of(backup), 0o600)
            self.assertIn("[runtime]", output.read_text(encoding="utf-8"))

    def test_round_trip_mismatch_aborts_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(env, SAMPLE_ENV)

            with mock.patch.object(
                migrate_to_toml.config, "flatten_config", return_value={}
            ):
                with self.assertRaises(MigrationError):
                    migrate(env, output)

            self.assertFalse(output.exists())
            self.assertEqual(backups_for(env), [])

    def test_symlinked_source_is_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "real-env"
            link = root / "env-link"
            output = root / "config.toml"
            write_env(target, SAMPLE_ENV)
            link.symlink_to(target)

            result = migrate(link, output)

            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), target)
            self.assertTrue(target.is_file())
            self.assertFalse((root / "env-link.bak" / "").exists())
            backup = Path(result["env_backup"])
            self.assertEqual(backup.parent, root)
            self.assertEqual(backup.read_bytes(), target.read_bytes())
            self.assertIn("[runtime]", output.read_text(encoding="utf-8"))

    def test_write_env_shim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(env, SAMPLE_ENV)

            result = migrate(env, output, write_env_shim=True)

            text = env.read_text(encoding="utf-8")
            values = config.load_env_file(env)
            self.assertTrue(text.startswith("# generated from config.toml; do not edit"))
            self.assertEqual(values["BELPHEGOR_MAX_CONCURRENT"], "3")
            self.assertEqual(values["OPENROUTER_API_KEY"], "sk-test-secret")
            self.assertEqual(result["shim"], str(env))
            self.assertIsNotNone(result["env_backup"])

    def test_build_config_data_includes_planka_admin_setup_keys(self):
        data = build_config_data(
            {
                "PLANKA_ADMIN_EMAIL": "admin@example.com",
                "PLANKA_ADMIN_NAME": "Admin Person",
                "PLANKA_ADMIN_USERNAME": "adminuser",
                "PLANKA_ADMIN_PASSWORD": "admin-password",
                "PLANKA_URL": "http://example:8787/board",
                "BELPHEGOR_ENV_FILE": "~/.config/belphegor/env",
            }
        )
        self.assertEqual(data["board"]["planka_admin_email"], "admin@example.com")
        self.assertEqual(data["board"]["planka_admin_name"], "Admin Person")
        self.assertEqual(data["board"]["planka_admin_username"], "adminuser")
        self.assertEqual(
            data["secrets"]["planka_admin_password"], "admin-password"
        )
        self.assertNotIn("PLANKA_URL", data.get("board", {}))
        self.assertNotIn("BELPHEGOR_ENV_FILE", data.get("extra", {}))
        self.assertNotIn("planka_admin_email", data.get("secrets", {}))

    def test_planka_admin_setup_keys_migrate_and_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(
                env,
                "PLANKA_ADMIN_EMAIL=admin@example.com\n"
                "PLANKA_ADMIN_NAME=Admin Person\n"
                "PLANKA_ADMIN_USERNAME=adminuser\n"
                "PLANKA_ADMIN_PASSWORD=admin-password\n"
                "BELPHEGOR_PUBLIC_URL=http://example:8787\n"
                "PLANKA_URL=http://example:8787/board\n",
            )

            result = migrate(env, output)

            self.assertTrue(result["changed"])
            data = tomllib.loads(output.read_text(encoding="utf-8"))
            flat = config.flatten_config(data)
            self.assertEqual(
                data["board"]["planka_admin_email"], "admin@example.com"
            )
            self.assertEqual(
                data["board"]["planka_admin_name"], "Admin Person"
            )
            self.assertEqual(
                data["board"]["planka_admin_username"], "adminuser"
            )
            self.assertEqual(
                data["secrets"]["planka_admin_password"], "admin-password"
            )
            self.assertNotIn("planka_admin_email", data["secrets"])
            self.assertNotIn("planka_admin_password", data["board"])
            self.assertEqual(flat["PLANKA_ADMIN_EMAIL"], "admin@example.com")
            self.assertEqual(flat["PLANKA_ADMIN_NAME"], "Admin Person")
            self.assertEqual(flat["PLANKA_ADMIN_USERNAME"], "adminuser")
            self.assertEqual(flat["PLANKA_ADMIN_PASSWORD"], "admin-password")
            self.assertEqual(flat["PLANKA_URL"], "http://example:8787/board")

            second = migrate(env, output)
            self.assertFalse(second["changed"])

    def test_check_reports_counts_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(env, SAMPLE_ENV)

            report = migrate_to_toml.check_config(output, env)

            self.assertEqual(report["source"], "env")
            self.assertEqual(report["known"], 5)
            self.assertEqual(report["secrets"], 1)
            self.assertEqual(report["extras"], 1)
            self.assertEqual(report["config_version"], 1)
            self.assertFalse(output.exists())

    def test_check_invalid_toml_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "config.toml"
            output.write_text("[runtime\nmax_concurrent = 2\n", encoding="utf-8")
            with self.assertRaises(config.ConfigError):
                migrate_to_toml.check_config(output)

    def test_cli_never_prints_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(env, SAMPLE_ENV)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = migrate_to_toml.main(
                    ["--path", str(env), "--output", str(output)]
                )
            printed = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(code, 0)
        self.assertNotIn("sk-test-secret", printed)
        self.assertNotIn("legacy value", printed)
        self.assertIn(str(output), printed)


class TestToEnv(unittest.TestCase):
    def test_rollback_writes_env_with_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            output = root / "config.toml"
            write_env(env, SAMPLE_ENV)
            migrate(env, output)

            write_env(env, "BELPHEGOR_MAX_CONCURRENT=99\n")
            old = env.read_bytes()

            result = to_env(output, env)

            text = env.read_text(encoding="utf-8")
            values = config.load_env_file(env)
            backup = Path(result["backup"])
            self.assertTrue(text.startswith("# generated from config.toml; do not edit"))
            self.assertEqual(values["BELPHEGOR_MAX_CONCURRENT"], "3")
            self.assertEqual(values["OPENROUTER_API_KEY"], "sk-test-secret")
            self.assertEqual(values["NOT_A_SETTING"], "legacy value")
            self.assertEqual(mode_of(env), 0o600)
            self.assertEqual(backup.read_bytes(), old)
            self.assertEqual(mode_of(backup), 0o600)

    def test_to_env_missing_config_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(MigrationError):
                to_env(root / "missing.toml", root / "env")

    def test_to_env_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "config.toml"
            env = root / "env"
            config.write_config_atomic(
                output,
                config.render_config(
                    {"config_version": 1, "runtime": {"max_concurrent": 2}}
                ),
            )
            result = to_env(output, env, dry_run=True)
            self.assertEqual(result["count"], 1)
            self.assertFalse(env.exists())
            self.assertEqual(backups_for(env), [])


class TestDefaults(unittest.TestCase):
    def test_default_output_is_the_belphegor_config_path(self):
        self.assertEqual(
            migrate_to_toml.DEFAULT_CONFIG_PATH,
            "~/.config/belphegor/config.toml",
        )

    def test_default_input_stays_the_legacy_kb_agent_env(self):
        # The env file is the migration source from pre-rename installs.
        self.assertEqual(
            migrate_to_toml.DEFAULT_ENV_PATH,
            "~/.config/kb-agent/env",
        )


if __name__ == "__main__":
    unittest.main()
