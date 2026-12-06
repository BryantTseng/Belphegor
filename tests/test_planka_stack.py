"""Tests for single-origin Planka config derivation in planka_stack.py."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import planka_stack  # noqa: E402


class SetEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "env"

    def tearDown(self):
        self.tmp.cleanup()

    def test_replaces_appends_and_removes_keys_preserving_comments(self):
        self.path.write_text("# keep me\nA=1\nB=old\nGONE=x\n")
        planka_stack.set_env(self.path, {"B": "new value", "C": "3", "GONE": None})
        text = self.path.read_text()
        self.assertIn("# keep me", text)
        self.assertIn("A=1", text)
        self.assertIn('B="new value"', text)
        self.assertIn("C=3", text)
        self.assertNotIn("GONE", text)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_read_env_aliases_legacy_kb_keys_and_prefers_canonical(self):
        self.path.write_text(
            "KB_PORT=8888\n"
            "KB_PUBLIC_URL=http://legacy.example:8888\n"
            "BELPHEGOR_PORT=9999\n"
            "PLANKA_URL=http://legacy.example:9999/board\n",
            encoding="utf-8",
        )
        out = planka_stack.read_env(self.path)

        self.assertEqual(out["BELPHEGOR_PORT"], "9999")
        self.assertEqual(out["BELPHEGOR_PUBLIC_URL"], "http://legacy.example:8888")
        self.assertEqual(out["PLANKA_URL"], "http://legacy.example:9999/board")


class EnsureConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.config = base / "config.toml"
        self.legacy_env = base / "env"
        self.planka_env = base / "planka.env"
        self.legacy_host = base / "planka-dot-env"

    def tearDown(self):
        self.tmp.cleanup()

    def _ensure(self):
        return planka_stack.ensure_config(
            self.config,
            self.planka_env,
            self.legacy_host,
            legacy_env_path=self.legacy_env,
        )

    def _write_config(self, data: dict) -> None:
        data = dict(data)
        data.setdefault("config_version", 1)
        config.write_config_atomic(self.config, config.render_config(data))

    def test_migrates_legacy_db_password_and_host_and_derives_planka_urls(self):
        self.planka_env.write_text("POSTGRES_PASSWORD=legacypw\nSECRET_KEY=legacysk\n")
        self.legacy_host.write_text("KANBAN_HOST=wsl.local\nKANBAN_BIND=0.0.0.0\n")
        self._write_config({"runtime": {"port": 8787}})

        env = self._ensure()

        self.assertEqual(env["PLANKA_DB_PASSWORD"], "legacypw")
        self.assertEqual(env["PLANKA_SECRET_KEY"], "legacysk")
        self.assertEqual(env["BELPHEGOR_PUBLIC_URL"], "http://wsl.local:8787")
        self.assertEqual(env["PLANKA_URL"], "http://wsl.local:8787/board")
        self.assertNotIn("BELPHEGOR_APPROVAL_BASE", env)

        values = config.read_config_values(self.config)
        self.assertEqual(values["PLANKA_DB_PASSWORD"], "legacypw")
        self.assertEqual(values["PLANKA_SECRET_KEY"], "legacysk")
        self.assertEqual(values["BELPHEGOR_PUBLIC_URL"], "http://wsl.local:8787")

        derived = planka_stack.read_env(self.planka_env)
        self.assertEqual(derived["POSTGRES_PASSWORD"], "legacypw")
        self.assertEqual(derived["DATABASE_URL"], "postgresql://postgres:legacypw@127.0.0.1:5433/planka")
        self.assertEqual(derived["BASE_URL"], "http://wsl.local:8787/board")
        self.assertEqual(derived["HOST"], "127.0.0.1")
        self.assertEqual(derived["PORT"], "3000")

    def test_fresh_install_copies_template_generates_secrets_and_is_idempotent(self):
        first = self._ensure()
        second = self._ensure()

        for key in ("WEBHOOK_SECRET", "PLANKA_DB_PASSWORD", "PLANKA_SECRET_KEY"):
            self.assertTrue(first[key])
            self.assertEqual(first[key], second[key])
        self.assertEqual(second["PLANKA_URL"], "http://localhost:8787/board")

        self.assertTrue(self.config.is_file())
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        raw = self.config.read_text(encoding="utf-8")
        # The template header/comments survive ensure_config (line-preserving update).
        self.assertTrue(
            raw.startswith("# Belphegor configuration (formerly kb-agent; the only file you edit).")
        )
        self.assertIn("config_version = 1", raw)
        self.assertIn("[secrets]", raw)
        self.assertIn("[runtime]", raw)
        values = config.read_config_values(self.config)
        self.assertEqual(values["BELPHEGOR_PUBLIC_URL"], "http://localhost:8787")
        self.assertEqual(values["PLANKA_URL"], "http://localhost:8787/board")
        self.assertTrue(values["WEBHOOK_SECRET"])

    def test_admin_fields_persist_into_board_and_secrets(self):
        self._write_config({"runtime": {"public_url": "http://localhost:8787"}})
        planka_stack._config_set_values(
            self.config,
            {
                "PLANKA_ADMIN_EMAIL": "me@example.com",
                "PLANKA_ADMIN_NAME": "Admin Person",
                "PLANKA_ADMIN_USERNAME": "adminuser",
                "PLANKA_ADMIN_PASSWORD": "pa ss#1",
            },
        )

        env = self._ensure()

        raw = self.config.read_text(encoding="utf-8")
        board = raw.split("[board]", 1)[1].split("[", 1)[0]
        secrets = raw.split("[secrets]", 1)[1].split("[", 1)[0]
        self.assertIn('planka_admin_email = "me@example.com"', board)
        self.assertIn('planka_admin_name = "Admin Person"', board)
        self.assertIn('planka_admin_username = "adminuser"', board)
        self.assertIn('planka_admin_password = "pa ss#1"', secrets)
        self.assertNotIn("planka_admin_password", board)

        self.assertEqual(env["PLANKA_ADMIN_EMAIL"], "me@example.com")
        self.assertEqual(env["PLANKA_ADMIN_NAME"], "Admin Person")
        self.assertEqual(env["PLANKA_ADMIN_USERNAME"], "adminuser")
        self.assertEqual(env["PLANKA_ADMIN_PASSWORD"], "pa ss#1")

        text = self.planka_env.read_text()
        self.assertIn("DEFAULT_ADMIN_EMAIL=me@example.com", text)
        self.assertIn('DEFAULT_ADMIN_PASSWORD="pa ss#1"', text)

    def test_legacy_env_only_mode_keeps_env_and_does_not_create_toml(self):
        self.legacy_env.write_text(
            "BELPHEGOR_PUBLIC_URL=http://legacy.example:9999\n"
            "BELPHEGOR_NOTIFY=off\n"
            "PLANKA_API_KEY=existing-admin-key\n"
            "WEBHOOK_SECRET=\n"
            "PLANKA_DB_PASSWORD=\n"
            "PLANKA_SECRET_KEY=\n",
            encoding="utf-8",
        )

        first = self._ensure()
        second = self._ensure()

        self.assertFalse(self.config.exists())
        self.assertEqual(first["BELPHEGOR_PUBLIC_URL"], "http://legacy.example:9999")
        self.assertEqual(first["PLANKA_URL"], "http://legacy.example:9999/board")
        self.assertEqual(first["BELPHEGOR_NOTIFY"], "off")
        self.assertEqual(first["PLANKA_API_KEY"], "existing-admin-key")
        for key in ("WEBHOOK_SECRET", "PLANKA_DB_PASSWORD", "PLANKA_SECRET_KEY"):
            self.assertTrue(first[key])
            self.assertEqual(first[key], second[key])

        raw = planka_stack.read_env(self.legacy_env)
        self.assertEqual(raw["BELPHEGOR_NOTIFY"], "off")
        self.assertEqual(raw["PLANKA_API_KEY"], "existing-admin-key")
        self.assertEqual(raw["PLANKA_URL"], "http://legacy.example:9999/board")
        self.assertNotIn("BELPHEGOR_APPROVAL_BASE", raw)
        self.assertTrue(self.planka_env.is_file())
        self.assertEqual(
            planka_stack.read_env(self.planka_env)["BASE_URL"],
            "http://legacy.example:9999/board",
        )

    def test_legacy_env_only_kb_keys_are_canonicalized(self):
        self.legacy_env.write_text(
            "KB_PUBLIC_URL=http://legacy.example:9999\n"
            "KB_PORT=9999\n"
            "KB_TRIGGER_LABEL=claude\n"
            "PLANKA_API_KEY=existing-admin-key\n",
            encoding="utf-8",
        )

        env = self._ensure()

        self.assertFalse(self.config.exists())
        self.assertEqual(env["BELPHEGOR_PUBLIC_URL"], "http://legacy.example:9999")
        self.assertEqual(env["PLANKA_URL"], "http://legacy.example:9999/board")
        self.assertEqual(env["BELPHEGOR_PORT"], "9999")
        self.assertEqual(env["BELPHEGOR_TRIGGER_LABEL"], "claude")
        raw = planka_stack.read_env(self.legacy_env)
        self.assertEqual(raw["BELPHEGOR_PORT"], "9999")

    def test_bring_up_persists_minted_keys_to_toml(self):
        self._ensure()
        keys = {"PLANKA_API_KEY": "minted-admin-key", "PLANKA_BOT_API_KEY": "minted-bot-key"}
        with mock.patch.object(planka_stack, "start_stack"), \
                mock.patch.object(planka_stack, "provision", return_value=dict(keys)):
            env = planka_stack.bring_up(self.config, legacy_env_path=self.legacy_env)

        self.assertEqual(env["PLANKA_API_KEY"], "minted-admin-key")
        values = config.read_config_values(self.config)
        self.assertEqual(values["PLANKA_API_KEY"], "minted-admin-key")
        self.assertEqual(values["PLANKA_BOT_API_KEY"], "minted-bot-key")

    def test_bring_up_persists_minted_keys_to_legacy_env(self):
        self.legacy_env.write_text("BELPHEGOR_PUBLIC_URL=http://legacy.example:9999\n")
        keys = {"PLANKA_API_KEY": "minted-admin-key", "PLANKA_BOT_API_KEY": "minted-bot-key"}
        with mock.patch.object(planka_stack, "start_stack"), \
                mock.patch.object(planka_stack, "provision", return_value=dict(keys)):
            env = planka_stack.bring_up(self.config, legacy_env_path=self.legacy_env)

        self.assertFalse(self.config.exists())
        self.assertEqual(env["PLANKA_API_KEY"], "minted-admin-key")
        raw = planka_stack.read_env(self.legacy_env)
        self.assertEqual(raw["PLANKA_API_KEY"], "minted-admin-key")
        self.assertEqual(raw["PLANKA_BOT_API_KEY"], "minted-bot-key")


class StartStackTests(unittest.TestCase):
    def test_uses_configured_container_cli(self):
        from unittest import mock

        with mock.patch.object(planka_stack.shutil, "which", return_value="/usr/local/bin/nerdctl"), \
                mock.patch.object(planka_stack.subprocess, "run") as run, \
                mock.patch.object(planka_stack.urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.status = 200
            planka_stack.start_stack("nerdctl")
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], ["nerdctl", "compose"])
        self.assertIn("up", argv)


class _FakeApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object, str | None]] = []

    def call(self, method, path, body=None, *, key=None):
        self.calls.append((method, path, body, key))
        return {}


class MigratePendingListTests(unittest.TestCase):
    def test_renames_pending_to_planning_after_todo(self):
        api = _FakeApi()
        lists = [
            {"id": "l1", "name": "To-Do", "position": 131072},
            {"id": "l4", "name": "Pending", "position": 327680},
        ]
        self.assertTrue(planka_stack._migrate_pending_list(api, "admin-key", lists))
        self.assertEqual(
            api.calls,
            [("PATCH", "/lists/l4", {"name": "Planning", "position": 196608}, "admin-key")],
        )
        self.assertEqual(lists[1]["name"], "Planning")
        self.assertEqual(lists[1]["position"], 196608)

        # A repeat call on the same (already mutated) payload is a no-op.
        self.assertTrue(planka_stack._migrate_pending_list(api, "admin-key", lists))
        self.assertEqual(len(api.calls), 1)

    def test_renames_pending_to_midpoint_before_next_column(self):
        api = _FakeApi()
        lists = [
            {"id": "l1", "name": "To-Do", "position": 131072},
            {"id": "l4", "name": "Pending", "position": 100},
            {"id": "l5", "name": "Need Action", "position": 393216},
        ]
        self.assertTrue(planka_stack._migrate_pending_list(api, "admin-key", lists))
        self.assertEqual(
            api.calls,
            [("PATCH", "/lists/l4", {"name": "Planning", "position": 262144}, "admin-key")],
        )
        self.assertEqual(lists[1]["position"], 262144)

    def test_migration_avoids_custom_column_positions(self):
        api = _FakeApi()
        lists = [
            {"id": "l1", "name": "To-Do", "position": 131072},
            {"id": "l4", "name": "Pending", "position": 100},
            {"id": "c1", "name": "Custom", "position": 163840},
            {"id": "l5", "name": "Need Action", "position": 196608},
        ]
        self.assertTrue(planka_stack._migrate_pending_list(api, "admin-key", lists))
        self.assertEqual(lists[1]["position"], 147456)
        self.assertEqual(lists[2]["position"], 163840)
        positions = [l["position"] for l in lists]
        self.assertEqual(len(positions), len(set(positions)))

    def test_both_lists_warns_and_does_not_patch(self):
        api = _FakeApi()
        lists = [
            {"id": "l1", "name": "To-Do", "position": 131072},
            {"id": "l3", "name": "Planning", "position": 196608},
            {"id": "l4", "name": "Pending", "position": 327680},
        ]
        with self.assertLogs("planka_stack", level="WARNING") as logs:
            self.assertFalse(
                planka_stack._migrate_pending_list(api, "admin-key", lists, "kanban-agent")
            )
        self.assertEqual(api.calls, [])
        self.assertTrue(any("kanban-agent" in line for line in logs.output), logs.output)


class ResolvePlankaEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.new = self.home / ".config" / "belphegor" / "planka.env"
        self.legacy = self.home / ".config" / "kb-agent" / "planka.env"
        for path in (self.new, self.legacy):
            path.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _resolve(self, path=None, active_config=None):
        if active_config is None:
            active_config = self.home / "no-config.toml"
        with mock.patch.object(planka_stack, "PLANKA_ENV_PATH", self.new), mock.patch.object(
            planka_stack, "LEGACY_PLANKA_ENV_PATH", self.legacy
        ), mock.patch.object(
            planka_stack.config_mod, "config_path", return_value=active_config
        ):
            return planka_stack.resolve_planka_env(path)

    def test_explicit_path_always_wins(self):
        explicit = self.home / "custom.env"
        self.new.write_text("X=1\n", encoding="utf-8")
        self.assertEqual(self._resolve(explicit), explicit)

    def test_new_path_wins_when_both_exist(self):
        self.new.write_text("X=1\n", encoding="utf-8")
        self.legacy.write_text("X=2\n", encoding="utf-8")
        self.assertEqual(self._resolve(), self.new)

    def test_legacy_fallback_when_new_is_absent(self):
        self.legacy.write_text("X=2\n", encoding="utf-8")
        self.assertEqual(self._resolve(), self.legacy)

    def test_new_default_for_fresh_install(self):
        self.assertEqual(self._resolve(), self.new)

    def test_planka_env_follows_active_legacy_config(self):
        # migrate.sh hand-off: config.toml is still under ~/.config/kb-agent and
        # no planka.env exists yet; writing beside the config avoids creating a
        # stray ~/.config/belphegor directory.
        active = self.legacy.parent / "config.toml"
        active.write_text("[runtime]\n", encoding="utf-8")
        self.assertEqual(self._resolve(active_config=active), self.legacy)


class PathTests(unittest.TestCase):
    def test_upstream_target_strips_prefix_and_keeps_query(self):
        self.assertEqual(planka_stack.upstream_target("/board/api/users/me?x=1"), "/api/users/me?x=1")
        self.assertEqual(planka_stack.upstream_target("/board"), "/")
        self.assertEqual(planka_stack.upstream_target("/board/socket.io/?EIO=4"), "/socket.io/?EIO=4")

    def test_planka_prefix_matches_only_board_paths(self):
        self.assertTrue(planka_stack.is_planka_path("/board"))
        self.assertTrue(planka_stack.is_planka_path("/board/socket.io/?EIO=4"))
        self.assertFalse(planka_stack.is_planka_path("/boards"))
        self.assertFalse(planka_stack.is_planka_path("/planka"))
        self.assertFalse(planka_stack.is_planka_path("/"))


if __name__ == "__main__":
    unittest.main()
