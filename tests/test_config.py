"""Tests for the TOML configuration loader, schema mapping, and writer."""

from __future__ import annotations

import os
import stat
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import config
import settings_schema as schema


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def setting(key: str) -> schema.Setting:
    return schema.SETTINGS_BY_KEY[key]


class TestEnvParser(unittest.TestCase):
    def test_quotes_comments_export_crlf_and_later_wins(self):
        text = (
            "export A=one\r\n"
            'B="two words"   # trailing comment\r\n'
            "C='three # not a comment'\r\n"
            "D=plain  # trailing comment\r\n"
            'E="escaped \\"quote\\" and \\\\ slash"\r\n'
            "F=first\r\n"
            "F=second\r\n"
            "NOT_A_SETTING\r\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_bytes(text.encode("utf-8"))
            values = config.load_env_file(path)

        self.assertEqual(values["A"], "one")
        self.assertEqual(values["B"], "two words")
        self.assertEqual(values["C"], "three # not a comment")
        self.assertEqual(values["D"], "plain")
        self.assertEqual(values["E"], 'escaped "quote" and \\ slash')
        self.assertEqual(values["F"], "second")
        self.assertNotIn("NOT_A_SETTING", values)

    def test_missing_and_empty_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing"
            empty = Path(tmp) / "empty"
            empty.write_text("\n# comment\n", encoding="utf-8")
            self.assertEqual(config.load_env_file(missing), {})
            self.assertEqual(config.load_env_file(empty), {})

    def test_empty_values_and_spacing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text("  KEY = value  \nEMPTY=\n", encoding="utf-8")
            values = config.load_env_file(path)
        self.assertEqual(values["KEY"], "value")
        self.assertEqual(values["EMPTY"], "")


class TestTypeMapping(unittest.TestCase):
    def test_toml_types(self):
        expected = {
            "BELPHEGOR_MAX_CONCURRENT": "number",
            "BELPHEGOR_MODEL_CATALOG_TIMEOUT": "number",
            "BELPHEGOR_REQUIRE_INTAKE": "bool",
            "BELPHEGOR_TOOLS": "array",
            "BELPHEGOR_OPENCODE_MODEL": "array",
            "BELPHEGOR_MODEL_PRICING": "json-string",
            "BELPHEGOR_PUBLIC_URL": "string",
        }
        for key, kind in expected.items():
            with self.subTest(key=key):
                self.assertEqual(schema.setting_toml_type(setting(key)), kind)

    def test_int_float_bool(self):
        int_setting = setting("BELPHEGOR_MAX_CONCURRENT")
        self.assertEqual(schema.encode_setting_value(int_setting, "42"), 42)
        self.assertEqual(schema.decode_setting_value(int_setting, 42), "42")
        with self.assertRaises(ValueError):
            schema.encode_setting_value(int_setting, "nope")

        float_setting = setting("BELPHEGOR_MODEL_CATALOG_TIMEOUT")
        self.assertEqual(schema.encode_setting_value(float_setting, "10"), 10.0)
        self.assertEqual(schema.decode_setting_value(float_setting, 10.0), "10")
        self.assertEqual(schema.decode_setting_value(float_setting, 10.5), "10.5")
        with self.assertRaises(ValueError):
            schema.encode_setting_value(float_setting, "nope")

        bool_setting = setting("BELPHEGOR_REQUIRE_INTAKE")
        for raw in ("1", "true", "YES", "on"):
            self.assertIs(schema.encode_setting_value(bool_setting, raw), True)
        for raw in ("0", "false", "NO", "off"):
            self.assertIs(schema.encode_setting_value(bool_setting, raw), False)
        with self.assertRaises(ValueError):
            schema.encode_setting_value(bool_setting, "maybe")
        self.assertEqual(schema.decode_setting_value(bool_setting, True), "1")
        self.assertEqual(schema.decode_setting_value(bool_setting, False), "0")

    def test_arrays_and_json(self):
        tools = setting("BELPHEGOR_TOOLS")
        native = schema.encode_setting_value(tools, "gh, azure,,aws")
        self.assertEqual(native, ["gh", "azure", "aws"])
        self.assertEqual(schema.decode_setting_value(tools, native), "gh,azure,aws")

        models = setting("BELPHEGOR_OPENCODE_MODEL")
        self.assertEqual(
            schema.encode_setting_value(models, "a,b"), ["a", "b"]
        )
        self.assertEqual(schema.decode_setting_value(models, ["a", "b"]), "a,b")

        pricing = setting("BELPHEGOR_MODEL_PRICING")
        raw = '{"model": [1, 2, 3, 4]}'
        self.assertEqual(schema.encode_setting_value(pricing, raw), raw)
        self.assertEqual(schema.decode_setting_value(pricing, raw), raw)


class TestSchemaMapping(unittest.TestCase):
    def test_derived_never_persisted(self):
        for key in (
            "BELPHEGOR_ENV_FILE",
            "BELPHEGOR_CONFIG_FILE",
            "BELPHEGOR_APPROVAL_BASE",
        ):
            with self.subTest(key=key):
                self.assertIsNone(schema.toml_section_for(key))
                self.assertIsNone(schema.toml_key_for(key))
                self.assertFalse(
                    any(s.key == key for s in schema.SETTINGS_BY_TOML.values())
                )

    def test_builtin_board_keys_are_persisted(self):
        expected = {
            "BELPHEGOR_DEFAULT_BOARD_NAME": ("board", "default_board_name"),
            "BELPHEGOR_BOARD_DB": ("paths", "board_db"),
            "BELPHEGOR_BOARD_ATTACHMENTS": ("paths", "board_attachments"),
        }
        for key, (section, toml_key) in expected.items():
            with self.subTest(key=key):
                self.assertEqual(schema.toml_section_for(key), section)
                self.assertEqual(schema.toml_key_for(key), toml_key)
                self.assertEqual(schema.env_key_for_toml(section, toml_key), key)
                self.assertIn((section, toml_key), schema.SETTINGS_BY_TOML)

    def test_legacy_planka_secrets_stay_secret(self):
        for key in (
            "PLANKA_DB_PASSWORD",
            "PLANKA_SECRET_KEY",
            "PLANKA_API_KEY",
            "PLANKA_BOT_API_KEY",
            "PLANKA_ADMIN_PASSWORD",
        ):
            with self.subTest(key=key):
                self.assertEqual(schema.toml_section_for(key), "secrets")
                self.assertNotEqual(schema.toml_key_for(key), None)

    def test_secrets_always_in_secrets_table(self):
        for secret in schema.SECRET_SETTINGS:
            with self.subTest(key=secret.key):
                self.assertEqual(schema.toml_section_for(secret.key), "secrets")
                key = schema.toml_key_for(secret.key)
                self.assertEqual(schema.env_key_for_toml("secrets", key), secret.key)

    def test_overrides_and_mechanical_mapping(self):
        self.assertEqual(schema.toml_section_for("OPENROUTER_API_KEY"), "secrets")
        self.assertEqual(schema.toml_key_for("OPENROUTER_API_KEY"), "openrouter_api_key")
        self.assertEqual(schema.toml_section_for("BELPHEGOR_TOOLS"), "tools")
        self.assertEqual(schema.toml_key_for("BELPHEGOR_TOOLS"), "enabled")
        self.assertEqual(schema.toml_section_for("BELPHEGOR_SKILLS"), "skills")
        self.assertEqual(schema.toml_key_for("BELPHEGOR_SKILLS"), "skills")
        self.assertEqual(schema.toml_section_for("BELPHEGOR_MAX_CONCURRENT"), "runtime")
        self.assertEqual(schema.toml_key_for("BELPHEGOR_MAX_CONCURRENT"), "max_concurrent")
        self.assertEqual(schema.toml_key_for("BELPHEGOR_AGY_EFFORT"), "agy_effort")
        self.assertEqual(schema.toml_key_for("SSL_CERT_FILE"), "ssl_cert_file")
        self.assertEqual(
            schema.toml_section_for("BELPHEGOR_DEFAULT_BOARD_NAME"), "board"
        )
        self.assertEqual(
            schema.toml_key_for("BELPHEGOR_DEFAULT_BOARD_NAME"), "default_board_name"
        )
        self.assertEqual(
            schema.env_key_for_toml("board", "default_board_name"),
            "BELPHEGOR_DEFAULT_BOARD_NAME",
        )
        self.assertEqual(
            schema.env_key_for_toml("pricing", "catalog_timeout"),
            "BELPHEGOR_MODEL_CATALOG_TIMEOUT",
        )
        self.assertIsNone(schema.env_key_for_toml("runtime", "not_a_key"))


class TestSkillsSection(unittest.TestCase):
    def test_skills_section_replaces_ecc(self):
        self.assertIn("skills", config.SECTION_ORDER)
        self.assertNotIn("ecc", config.SECTION_ORDER)
        self.assertIn("[skills]", config.render_config({"skills": {"skills": "on"}}))


class TestFlattenRender(unittest.TestCase):
    def representative_data(self) -> dict:
        return {
            "config_version": 1,
            "runtime": {
                "max_concurrent": 3,
                "require_intake": True,
                "public_url": "http://example:8787/",
            },
            "models": {"opencode": ["a", "b"]},
            "board": {"default_board_name": "General"},
            "paths": {"board_db": "~/.local/share/belphegor/board/board.sqlite3"},
            "skills": {"skills": "on"},
            "pricing": {
                "catalog_timeout": 10.5,
                "model_pricing": '{"m": [1, 2]}',
            },
            "secrets": {"openrouter_api_key": "sk-secret"},
            "extra": {"LEGACY_KEY": "legacy value", "QUOTED.KEY": "x"},
        }

    def test_round_trip_render_flatten(self):
        text = config.render_config(self.representative_data())
        self.assertTrue(text.startswith("config_version = 1\n"))
        self.assertIn("[secrets]", text)
        self.assertIn("[extra]", text)

        parsed = tomllib.loads(text)
        flat = config.flatten_config(parsed)
        self.assertEqual(flat["BELPHEGOR_MAX_CONCURRENT"], "3")
        self.assertEqual(flat["BELPHEGOR_REQUIRE_INTAKE"], "1")
        self.assertEqual(flat["BELPHEGOR_PUBLIC_URL"], "http://example:8787/")
        self.assertNotIn("PLANKA_URL", flat)
        self.assertEqual(flat["BELPHEGOR_DEFAULT_BOARD_NAME"], "General")
        self.assertEqual(
            flat["BELPHEGOR_BOARD_DB"], "~/.local/share/belphegor/board/board.sqlite3"
        )
        self.assertEqual(flat["BELPHEGOR_OPENCODE_MODEL"], "a,b")
        self.assertEqual(flat["BELPHEGOR_SKILLS"], "on")
        self.assertEqual(flat["BELPHEGOR_MODEL_CATALOG_TIMEOUT"], "10.5")
        self.assertEqual(flat["BELPHEGOR_MODEL_PRICING"], '{"m": [1, 2]}')
        self.assertEqual(flat["OPENROUTER_API_KEY"], "sk-secret")
        self.assertEqual(flat["LEGACY_KEY"], "legacy value")
        self.assertEqual(flat["QUOTED.KEY"], "x")

        self.assertEqual(config.render_config(parsed), text)

    def test_render_is_deterministic_and_escapes_strings(self):
        data = {
            "config_version": 1,
            "runtime": {"bind": 'a"b\\c\t'},
            "extra": {"WEIRD.KEY": "line\nbreak"},
        }
        first = config.render_config(data)
        second = config.render_config(data)
        self.assertEqual(first, second)
        parsed = tomllib.loads(first)
        self.assertEqual(parsed["runtime"]["bind"], 'a"b\\c\t')
        self.assertEqual(parsed["extra"]["WEIRD.KEY"], "line\nbreak")

    def test_empty_config(self):
        self.assertEqual(config.render_config({"config_version": 1}), "config_version = 1\n")

    def test_config_version_of(self):
        self.assertEqual(config.config_version_of({}), config.CONFIG_VERSION)
        self.assertEqual(config.config_version_of({"config_version": 4}), 4)
        with self.assertRaises(config.ConfigError):
            config.config_version_of({"config_version": "nope"})


class TestLoadConfigEnv(unittest.TestCase):
    def test_toml_is_authoritative_and_env_fills_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.toml"
            env_file = root / "env"
            config.write_config_atomic(
                cfg,
                config.render_config(
                    {"config_version": 1, "runtime": {"max_concurrent": 3}}
                ),
            )
            result = config.load_config_env(
                {
                    "BELPHEGOR_CONFIG_FILE": str(cfg),
                    "BELPHEGOR_ENV_FILE": str(env_file),
                    "BELPHEGOR_MAX_CONCURRENT": "9",
                    "BELPHEGOR_RUN_TIMEOUT": "77",
                    "UNRELATED": "x",
                }
            )
        self.assertEqual(result["BELPHEGOR_MAX_CONCURRENT"], "3")
        self.assertEqual(result["BELPHEGOR_RUN_TIMEOUT"], "77")
        self.assertEqual(result["UNRELATED"], "x")
        self.assertEqual(result["BELPHEGOR_CONFIG_FILE"], str(cfg))
        self.assertEqual(result["BELPHEGOR_ENV_FILE"], str(env_file))

    def test_legacy_fallback_process_env_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.toml"
            env_file = root / "env"
            env_file.write_text(
                "BELPHEGOR_PORT=1111\nBELPHEGOR_MAX_CONCURRENT=3\n", encoding="utf-8"
            )
            result = config.load_config_env(
                {
                    "BELPHEGOR_CONFIG_FILE": str(cfg),
                    "BELPHEGOR_ENV_FILE": str(env_file),
                    "BELPHEGOR_PORT": "2222",
                }
            )
        self.assertEqual(result["BELPHEGOR_PORT"], "2222")
        self.assertEqual(result["BELPHEGOR_MAX_CONCURRENT"], "3")
        self.assertEqual(result["BELPHEGOR_CONFIG_FILE"], str(cfg))

    def test_legacy_kb_env_keys_still_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = config.load_config_env(
                {
                    "KB_CONFIG_FILE": str(root / "missing.toml"),
                    "KB_ENV_FILE": str(root / "missing.env"),
                    "KB_PORT": "2222",
                }
            )
        self.assertEqual(result["BELPHEGOR_PORT"], "2222")
        self.assertEqual(
            result["BELPHEGOR_CONFIG_FILE"], str(root / "missing.toml")
        )
        self.assertEqual(result["BELPHEGOR_ENV_FILE"], str(root / "missing.env"))

    def test_legacy_kb_env_file_keys_still_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / "env"
            env_file.write_text(
                "KB_PORT=1111\nKB_MAX_CONCURRENT=3\n", encoding="utf-8"
            )
            result = config.load_config_env(
                {
                    "KB_CONFIG_FILE": str(root / "missing.toml"),
                    "KB_ENV_FILE": str(env_file),
                }
            )
        self.assertEqual(result["BELPHEGOR_PORT"], "1111")
        self.assertEqual(result["BELPHEGOR_MAX_CONCURRENT"], "3")

    def test_canonical_env_key_wins_over_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = config.load_config_env(
                {
                    "BELPHEGOR_CONFIG_FILE": str(root / "missing.toml"),
                    "BELPHEGOR_ENV_FILE": str(root / "missing.env"),
                    "BELPHEGOR_PORT": "3333",
                    "KB_PORT": "2222",
                    "BELPHEGOR_NOTIFY": "off",
                    "KB_NOTIFY": "auto",
                }
            )
        self.assertEqual(result["BELPHEGOR_PORT"], "3333")
        self.assertEqual(result["BELPHEGOR_NOTIFY"], "off")

    def test_missing_config_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = config.load_config_env(
                {
                    "BELPHEGOR_CONFIG_FILE": str(root / "missing.toml"),
                    "BELPHEGOR_ENV_FILE": str(root / "missing.env"),
                }
            )
        self.assertEqual(result["BELPHEGOR_CONFIG_FILE"], str(root / "missing.toml"))
        self.assertEqual(result["BELPHEGOR_ENV_FILE"], str(root / "missing.env"))

    def test_invalid_toml_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            cfg.write_text("[runtime\nmax_concurrent = 2\n", encoding="utf-8")
            with self.assertRaises(config.ConfigError):
                config.load_config_file(cfg)
            with self.assertRaises(config.ConfigError):
                config.load_config_env({"BELPHEGOR_CONFIG_FILE": str(cfg)})

    def test_read_config_values_does_not_merge_environ(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            config.write_config_atomic(
                cfg,
                config.render_config(
                    {"config_version": 1, "runtime": {"max_concurrent": 2}}
                ),
            )
            with mock.patch.dict(os.environ, {"BELPHEGOR_MAX_CONCURRENT": "99"}):
                values = config.read_config_values(cfg)
        self.assertEqual(values["BELPHEGOR_MAX_CONCURRENT"], "2")

    def test_path_overrides(self):
        custom = {"BELPHEGOR_CONFIG_FILE": "~/custom.toml", "BELPHEGOR_ENV_FILE": "~/custom.env"}
        self.assertEqual(
            config.config_path(custom), Path("~/custom.toml").expanduser()
        )
        self.assertEqual(
            config.legacy_env_path(custom), Path("~/custom.env").expanduser()
        )
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                defaults = config.config_path({})
                self.assertEqual(defaults, config.DEFAULT_CONFIG_PATH.expanduser())
                self.assertEqual(
                    config.legacy_env_path({}), config.DEFAULT_ENV_PATH.expanduser()
                )

    def test_new_default_paths_win_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            new_config = home / ".config" / "belphegor" / "config.toml"
            new_env = home / ".config" / "belphegor" / "env"
            old_config = home / ".config" / "kb-agent" / "config.toml"
            old_env = home / ".config" / "kb-agent" / "env"
            for path in (new_config, new_env, old_config, old_env):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                self.assertEqual(config.config_path({}), new_config)
                self.assertEqual(config.legacy_env_path({}), new_env)

    def test_legacy_config_path_fallback_when_new_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old_config = home / ".config" / "kb-agent" / "config.toml"
            old_env = home / ".config" / "kb-agent" / "env"
            old_config.parent.mkdir(parents=True)
            old_config.write_text("", encoding="utf-8")
            old_env.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                self.assertEqual(config.config_path({}), old_config)
                self.assertEqual(config.legacy_env_path({}), old_env)

    def test_legacy_path_fallback_is_skipped_by_explicit_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old_config = home / ".config" / "kb-agent" / "config.toml"
            old_config.parent.mkdir(parents=True)
            old_config.write_text("", encoding="utf-8")
            explicit = home / "explicit.toml"
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                self.assertEqual(
                    config.config_path({"BELPHEGOR_CONFIG_FILE": str(explicit)}),
                    explicit,
                )
                self.assertEqual(
                    config.config_path({"KB_CONFIG_FILE": str(explicit)}),
                    explicit,
                )


class TestUpdateConfig(unittest.TestCase):
    def test_update_preserves_comments_unknown_keys_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "cfg"
            parent.mkdir()
            os.chmod(parent, 0o755)
            path = parent / "config.toml"
            original = (
                "# top comment\n"
                "\n"
                "[runtime]\n"
                "# keep me\n"
                "max_concurrent = 2  # inline note\n"
                "custom_unknown = \"keep\"\n"
                "\n"
                "[models]\n"
                "opencode = [\"a\"]\n"
            )
            path.write_text(original, encoding="utf-8")
            os.chmod(path, 0o644)

            updated = config.update_config(
                path, {"BELPHEGOR_MAX_CONCURRENT": "5", "BELPHEGOR_TOOLS": "gh,aws"}
            )

            text = path.read_text(encoding="utf-8")
            parsed = tomllib.loads(text)
            self.assertEqual(updated["BELPHEGOR_MAX_CONCURRENT"], "5")
            self.assertEqual(updated["BELPHEGOR_TOOLS"], "gh,aws")
            self.assertIn("# top comment", text)
            self.assertIn("# keep me", text)
            self.assertIn("max_concurrent = 5  # inline note", text)
            self.assertIn('custom_unknown = "keep"', text)
            self.assertEqual(parsed["runtime"]["custom_unknown"], "keep")
            self.assertEqual(parsed["tools"]["enabled"], ["gh", "aws"])
            self.assertEqual(mode_of(path), 0o600)
            self.assertEqual(mode_of(parent), 0o700)

    def test_update_inserts_into_existing_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                "[runtime]\nmax_concurrent = 2\n\n[models]\nopencode = []\n",
                encoding="utf-8",
            )
            config.update_config(path, {"BELPHEGOR_RECONCILE_EVERY": "30"})
            parsed = tomllib.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["runtime"]["reconcile_every"], 30)
        self.assertEqual(parsed["runtime"]["max_concurrent"], 2)

    def test_create_from_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "config.toml"
            with mock.patch.dict(
                os.environ, {"BELPHEGOR_ENV_FILE": str(Path(tmp) / "missing-env")}
            ):
                updated = config.update_config(path, {"BELPHEGOR_MAX_CONCURRENT": "4"})
            self.assertTrue(path.is_file())
            self.assertEqual(mode_of(path), 0o600)
            parsed = tomllib.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(updated, {"BELPHEGOR_MAX_CONCURRENT": "4"})
        self.assertEqual(parsed["config_version"], 1)
        self.assertEqual(parsed["runtime"]["max_concurrent"], 4)
        self.assertEqual(parsed["runtime"]["run_timeout"], 3600)

    def test_first_save_seeds_from_legacy_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / "env"
            config_file = root / "config.toml"
            env_file.write_text(
                "BELPHEGOR_MAX_CONCURRENT=3\n"
                "BELPHEGOR_RUN_TIMEOUT=123\n"
                "BELPHEGOR_REQUIRE_INTAKE=yes\n"
                "BELPHEGOR_TOOLS=gh, aws\n"
                "BELPHEGOR_PUBLIC_URL=http://legacy:8787\n"
                "PLANKA_API_KEY=legacy-planka-secret\n"
                "OPENROUTER_API_KEY=sk-legacy-secret\n"
                "LEGACY_UNKNOWN=legacy value\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"BELPHEGOR_ENV_FILE": str(env_file)}):
                updated = config.update_config(
                    config_file, {"BELPHEGOR_MAX_CONCURRENT": "7"}
                )
            text = config_file.read_text(encoding="utf-8")
            parsed = tomllib.loads(text)
            file_mode = mode_of(config_file)

        self.assertEqual(updated, {"BELPHEGOR_MAX_CONCURRENT": "7"})
        self.assertEqual(parsed["config_version"], 1)
        self.assertEqual(parsed["runtime"]["max_concurrent"], 7)
        self.assertEqual(parsed["runtime"]["run_timeout"], 123)
        self.assertIs(parsed["runtime"]["require_intake"], True)
        self.assertEqual(parsed["runtime"]["public_url"], "http://legacy:8787")
        self.assertEqual(parsed["tools"]["enabled"], ["gh", "aws"])
        self.assertEqual(
            parsed["secrets"]["planka_api_key"], "legacy-planka-secret"
        )
        self.assertEqual(
            parsed["secrets"]["openrouter_api_key"], "sk-legacy-secret"
        )
        self.assertEqual(parsed["extra"]["LEGACY_UNKNOWN"], "legacy value")
        self.assertNotIn("planka_api_key", parsed.get("extra", {}))
        self.assertNotIn('PLANKA_URL =', text)
        self.assertEqual(file_mode, 0o600)

    def test_seed_legacy_alias_canonical_wins_regardless_of_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / "env"
            config_file = root / "config.toml"
            env_file.write_text(
                # Canonical first, then legacy.
                "BELPHEGOR_PORT=9999\n"
                "KB_PORT=8888\n"
                # Legacy first, then canonical.
                "KB_MAX_CONCURRENT=2\n"
                "BELPHEGOR_MAX_CONCURRENT=5\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"BELPHEGOR_ENV_FILE": str(env_file)}):
                config.update_config(config_file, {"BELPHEGOR_RUN_TIMEOUT": "90"})
            parsed = tomllib.loads(config_file.read_text(encoding="utf-8"))

        self.assertEqual(parsed["runtime"]["port"], 9999)
        self.assertEqual(parsed["runtime"]["max_concurrent"], 5)
        self.assertEqual(parsed["runtime"]["run_timeout"], 90)

    def test_rejects_secret_derived_and_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            for key in ("OPENROUTER_API_KEY", "BELPHEGOR_ENV_FILE", "BELPHEGOR_APPROVAL_BASE", "NOPE"):
                with self.subTest(key=key):
                    with self.assertRaises(ValueError):
                        config.update_config(path, {key: "x"})
            self.assertFalse(path.exists())

            path.write_text("[runtime]\nmax_concurrent = 2\n", encoding="utf-8")
            original = path.read_text(encoding="utf-8")
            for key in ("OPENROUTER_API_KEY", "BELPHEGOR_ENV_FILE", "BELPHEGOR_APPROVAL_BASE", "NOPE"):
                with self.subTest(key=key):
                    with self.assertRaises(ValueError):
                        config.update_config(path, {key: "x"})
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_update_config_accepts_persisted_board_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                "# keep this comment\n"
                "[runtime]\n"
                "max_concurrent = 2\n",
                encoding="utf-8",
            )
            updated = config.update_config(
                path,
                {
                    "BELPHEGOR_DEFAULT_BOARD_NAME": "General",
                    "BELPHEGOR_BOARD_DB": "~/.local/share/belphegor/board/board.sqlite3",
                },
            )
            text = path.read_text(encoding="utf-8")
            parsed = tomllib.loads(text)

        self.assertEqual(updated["BELPHEGOR_DEFAULT_BOARD_NAME"], "General")
        self.assertEqual(parsed["board"]["default_board_name"], "General")
        self.assertEqual(
            parsed["paths"]["board_db"],
            "~/.local/share/belphegor/board/board.sqlite3",
        )
        self.assertIn("# keep this comment", text)

    def test_update_config_allow_secret_preserves_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                "# head comment\n"
                "[runtime]\n"
                "max_concurrent = 2  # inline note\n"
                "\n"
                "[secrets]\n"
                "# existing secret comment\n"
                'webhook_secret = "old"  # keep note\n',
                encoding="utf-8",
            )
            original = path.read_text(encoding="utf-8")
            with self.assertRaises(ValueError):
                config.update_config(path, {"PLANKA_API_KEY": "api-key-value"})
            self.assertEqual(path.read_text(encoding="utf-8"), original)

            updated = config.update_config(
                path,
                {
                    "PLANKA_API_KEY": "api-key-value",
                    "PLANKA_ADMIN_PASSWORD": "admin-password",
                },
                allow_secret=True,
            )
            text = path.read_text(encoding="utf-8")
            parsed = tomllib.loads(text)
            file_mode = mode_of(path)

        self.assertEqual(updated["PLANKA_API_KEY"], "api-key-value")
        self.assertEqual(parsed["secrets"]["planka_api_key"], "api-key-value")
        self.assertEqual(
            parsed["secrets"]["planka_admin_password"], "admin-password"
        )
        self.assertIn("# head comment", text)
        self.assertIn("# existing secret comment", text)
        self.assertIn("# inline note", text)
        self.assertIn("# keep note", text)
        self.assertEqual(file_mode, 0o600)

    def test_update_config_allow_secret_creates_secrets_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text("[runtime]\nmax_concurrent = 2\n", encoding="utf-8")
            config.update_config(
                path, {"PLANKA_API_KEY": "api-key-value"}, allow_secret=True
            )
            parsed = tomllib.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["secrets"]["planka_api_key"], "api-key-value")

    def test_create_if_missing_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            with self.assertRaises(FileNotFoundError):
                config.update_config(
                    path, {"BELPHEGOR_MAX_CONCURRENT": "2"}, create_if_missing=False
                )
            self.assertFalse(path.exists())


class TestExportEnv(unittest.TestCase):
    def test_export_env_writes_private_shim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.toml"
            env_file = root / "env"
            config.write_config_atomic(
                cfg,
                config.render_config(
                    {
                        "config_version": 1,
                        "runtime": {"max_concurrent": 3},
                        "secrets": {"openrouter_api_key": "sk-test"},
                    }
                ),
            )
            target = config.export_env(cfg, env_file)
            text = env_file.read_text(encoding="utf-8")
            values = config.load_env_file(env_file)
            env_mode = mode_of(env_file)
        self.assertEqual(target, env_file)
        self.assertTrue(text.startswith("# generated from config.toml; do not edit"))
        self.assertEqual(values["BELPHEGOR_MAX_CONCURRENT"], "3")
        self.assertEqual(values["OPENROUTER_API_KEY"], "sk-test")
        self.assertEqual(env_mode, 0o600)


if __name__ == "__main__":
    unittest.main()
