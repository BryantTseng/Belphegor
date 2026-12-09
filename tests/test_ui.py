"""Unit tests for the belphegor Web UI helpers."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import version  # noqa: E402
from settings_schema import (  # noqa: E402
    EDITABLE_SETTINGS_KEYS,
    READ_ONLY_SETTINGS,
    READ_ONLY_SETTING_KEYS,
    RESTART_REQUIRED_KEYS,
    SECRET_SETTINGS,
    SECRET_SETTING_KEYS,
    SETTINGS,
    SETTINGS_BY_KEY,
    SETTINGS_GROUPS,
    encode_setting_value,
    toml_key_for,
    toml_section_for,
)
from ui_backend import (  # noqa: E402
    DEFAULT_AGY_MODELS,
    DEFAULT_OPENCODE_MODELS,
    _git_worktree_mainrepo,
    _model_catalog_timeout,
    _refresh_opencode_models_bg,
    delete_all_task_dirs,
    delete_task_dir,
    get_pricing_overview,
    get_settings_meta,
    list_agy_models,
    list_opencode_models,
    list_pricing_models,
    list_recent_logs,
    list_task_dirs,
    model_catalog_info,
    read_editable_settings,
    read_log_tail,
    read_settings_values,
    secret_status,
    task_dir_conflicts_active,
    update_config_file,
    validate_settings_updates,
)
from ui_backend.tasks import task_dir_names_for_card  # noqa: E402


def write_toml(path: Path, flat: dict[str, str]) -> None:
    """Write a TOML fixture using the schema's section/key mapping."""
    data: dict[str, dict[str, object]] = {}
    for key, value in flat.items():
        section = toml_section_for(key)
        toml_key = toml_key_for(key)
        if section is None or toml_key is None:
            continue
        data.setdefault(section, {})[toml_key] = encode_setting_value(
            SETTINGS_BY_KEY[key], str(value)
        )
    config.write_config_atomic(path, config.render_config(data))


class TestSettingsSchema(unittest.TestCase):
    def test_schema_keys_are_unique_and_well_formed(self):
        keys = [s.key for s in SETTINGS]
        self.assertEqual(len(keys), len(set(keys)))
        group_ids = {group_id for group_id, _title, _desc in SETTINGS_GROUPS}
        kinds = {
            "text", "path", "int", "float", "bool", "select",
            "url", "list", "json", "model", "models",
        }
        for setting in SETTINGS:
            with self.subTest(key=setting.key):
                self.assertTrue(setting.label)
                self.assertIn(setting.group, group_ids)
                self.assertIn(setting.kind, kinds)
                if setting.kind == "select":
                    self.assertTrue(setting.choices)
        self.assertEqual(
            set(EDITABLE_SETTINGS_KEYS),
            {s.key for s in SETTINGS if not s.secret and not s.read_only},
        )
        self.assertFalse(set(EDITABLE_SETTINGS_KEYS) & set(SECRET_SETTING_KEYS))
        self.assertFalse(set(EDITABLE_SETTINGS_KEYS) & set(READ_ONLY_SETTING_KEYS))
        self.assertIn("BELPHEGOR_NOTIFY", EDITABLE_SETTINGS_KEYS)
        self.assertIn("BELPHEGOR_PORT", READ_ONLY_SETTING_KEYS)
        self.assertIn("OPENROUTER_API_KEY", SECRET_SETTING_KEYS)
        self.assertEqual(len(SECRET_SETTINGS), len(SECRET_SETTING_KEYS))
        self.assertEqual(len(READ_ONLY_SETTINGS), len(READ_ONLY_SETTING_KEYS))

    def test_every_editable_schema_default_validates(self):
        for setting in SETTINGS:
            if setting.secret or setting.read_only:
                continue
            with self.subTest(key=setting.key):
                updates = validate_settings_updates({setting.key: setting.default})
                self.assertIn(setting.key, updates)

    def test_bool_normalization(self):
        for raw, expected in (
            ("1", "1"), ("true", "1"), ("TRUE", "1"), ("yes", "1"), ("on", "1"),
            ("0", "0"), ("false", "0"), ("no", "0"), ("off", "0"), ("", "0"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(
                    validate_settings_updates({"BELPHEGOR_REQUIRE_INTAKE": raw})["BELPHEGOR_REQUIRE_INTAKE"],
                    expected,
                )
        with self.assertRaises(ValueError):
            validate_settings_updates({"BELPHEGOR_REQUIRE_INTAKE": "maybe"})

    def test_int_and_float_bounds(self):
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_MAX_CONCURRENT": "3"})["BELPHEGOR_MAX_CONCURRENT"], "3"
        )
        for key, value in (
            ("BELPHEGOR_MAX_CONCURRENT", "0"),
            ("BELPHEGOR_MAX_CONCURRENT", "17"),
            ("BELPHEGOR_MAX_CONCURRENT", ""),
            ("BELPHEGOR_RUN_TIMEOUT", "5"),
            ("BELPHEGOR_RUN_TIMEOUT", "100000"),
            ("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "0.5"),
            ("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "61"),
            ("BELPHEGOR_MODEL_CATALOG_TIMEOUT", "nan"),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaises(ValueError):
                    validate_settings_updates({key: value})
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "2.5"})[
                "BELPHEGOR_MODEL_CATALOG_TIMEOUT"
            ],
            "2.5",
        )

    def test_url_path_and_json_validation(self):
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_PRICING_URL": ""})["BELPHEGOR_PRICING_URL"],
            "https://openrouter.ai/api/v1/models",
        )
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_PRICING_URL": "https://example.com/models"})[
                "BELPHEGOR_PRICING_URL"
            ],
            "https://example.com/models",
        )
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_PRICING_URL": "off"})["BELPHEGOR_PRICING_URL"],
            "off",
        )
        with self.assertRaises(ValueError):
            validate_settings_updates({"BELPHEGOR_PRICING_URL": "ftp://example.com"})
        self.assertEqual(
            validate_settings_updates({"SSL_CERT_FILE": "~/ca.pem"})["SSL_CERT_FILE"],
            "~/ca.pem",
        )
        with self.assertRaises(ValueError):
            validate_settings_updates({"SSL_CERT_FILE": "bad\x00path"})
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_MODEL_PRICING": '{"a": [1, 2, 3, 4]}'})[
                "BELPHEGOR_MODEL_PRICING"
            ],
            '{"a": [1, 2, 3, 4]}',
        )
        for key, value in (
            ("BELPHEGOR_MODEL_PRICING", "not json"),
            ("BELPHEGOR_MODEL_PRICING", '["a"]'),
            ("BELPHEGOR_MODEL_PRICING", '{"a": [1]}'),
            ("BELPHEGOR_MODEL_PRICING", '{"a": ["x", 2]}'),
            ("OPENCODE_CONFIG_CONTENT", '{"agent": {}}'),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaises(ValueError):
                    validate_settings_updates({key: value})

    def test_empty_text_path_and_url_values_use_schema_defaults(self):
        cases = {
            "BELPHEGOR_TASKS_ROOT": "~/workspace/kanban-tasks",
            "BELPHEGOR_STATE_ROOT": "~/.local/share/belphegor",
            "BELPHEGOR_REPOS_ROOT": "~/workspace/belphegor/repos",
            "BELPHEGOR_AGENT_IMAGE": "belphegor:latest",
            "BELPHEGOR_PROMPTS_FILE": "~/.local/share/belphegor/prompt-overrides.json",
            "BELPHEGOR_BOARD_DB": "~/.local/share/belphegor/board/board.sqlite3",
            "BELPHEGOR_BOARD_ATTACHMENTS": "~/.local/share/belphegor/board/attachments",
            "BELPHEGOR_OPENCODE_BIN": "opencode",
            "BELPHEGOR_PRICING_URL": "https://openrouter.ai/api/v1/models",
        }
        for key, expected in cases.items():
            with self.subTest(key=key):
                self.assertEqual(
                    validate_settings_updates({key: ""})[key], expected
                )
        # Binary paths are blank by default so runtime PATH detection works.
        for key in ("CLAUDE_BIN", "AP_BIN"):
            with self.subTest(key=key):
                self.assertEqual(validate_settings_updates({key: ""})[key], "")
        # Fields whose schema default is empty stay empty (dynamic fallbacks).
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_DOCKER_USER": ""})["BELPHEGOR_DOCKER_USER"], ""
        )

    def test_list_model_and_skills_validation(self):
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_TOOLS": "gh, aws"})["BELPHEGOR_TOOLS"], "gh,aws"
        )
        with self.assertRaises(ValueError):
            validate_settings_updates({"BELPHEGOR_TOOLS": "gh,kubectl"})
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_REPOS": "extra=/tmp/x,other=~/y"})[
                "BELPHEGOR_REPOS"
            ],
            "extra=/tmp/x,other=~/y",
        )
        for value in ("noequals", "=path", "name="):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_settings_updates({"BELPHEGOR_REPOS": value})
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_WORKER_MODEL": "openrouter/x"})[
                "BELPHEGOR_WORKER_MODEL"
            ],
            "openrouter/x",
        )
        with self.assertRaises(ValueError):
            validate_settings_updates({"BELPHEGOR_WORKER_MODEL": "a,b"})
        with self.assertRaises(ValueError):
            validate_settings_updates({"BELPHEGOR_WORKER_MODEL": ""})
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_REVIEWER_MODEL": ""})["BELPHEGOR_REVIEWER_MODEL"], ""
        )
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_SKILLS": "on"})["BELPHEGOR_SKILLS"], "on"
        )
        self.assertEqual(
            validate_settings_updates({"BELPHEGOR_SKILLS": "OFF"})["BELPHEGOR_SKILLS"], "off"
        )
        with self.assertRaises(ValueError):
            validate_settings_updates({"BELPHEGOR_SKILLS": "maybe"})

    def test_rejects_secret_readonly_and_unknown(self):
        for key in (
            "OPENROUTER_API_KEY",
            "OPENCODE_CONFIG_CONTENT",
            "BELPHEGOR_PORT",
            "BELPHEGOR_ENV_FILE",
            "NOT_A_SETTING",
        ):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    validate_settings_updates({key: "x"})

    def test_read_settings_values_includes_read_only_and_hides_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            write_toml(
                config_path,
                {
                    "BELPHEGOR_PORT": "9000",
                    "OPENROUTER_API_KEY": "super-secret",
                    "OPENCODE_CONFIG_CONTENT": '{"token":"config-secret"}',
                    "BELPHEGOR_NOTIFY": "off",
                },
            )
            values = read_settings_values(
                config_path, {"BELPHEGOR_PUBLIC_URL": "http://host:1234"}
            )

        self.assertEqual(values["BELPHEGOR_PORT"], "9000")
        self.assertEqual(values["BELPHEGOR_NOTIFY"], "off")
        self.assertEqual(values["BELPHEGOR_CONFIG_FILE"], str(config_path))
        self.assertEqual(values["BELPHEGOR_VERSION"], version.VERSION)
        self.assertNotIn("BELPHEGOR_VERSION", EDITABLE_SETTINGS_KEYS)
        self.assertEqual(values["BELPHEGOR_ENV_FILE"], str(config.legacy_env_path()))
        self.assertNotIn("PLANKA_URL", values)
        self.assertNotIn("OPENROUTER_API_KEY", values)
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", values)
        self.assertNotIn("super-secret", str(values))
        self.assertNotIn("config-secret", str(values))

    def test_toml_uses_native_types_and_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            write_toml(
                config_path,
                {
                    "BELPHEGOR_BIND": "127.0.0.1",
                    "BELPHEGOR_TOOLS": "gh, aws",
                    "BELPHEGOR_REQUIRE_INTAKE": "0",
                },
            )
            values = read_settings_values(config_path, {})
            raw = config_path.read_text(encoding="utf-8")

        self.assertEqual(values["BELPHEGOR_BIND"], "127.0.0.1")
        self.assertEqual(values["BELPHEGOR_TOOLS"], "gh,aws")
        self.assertEqual(values["BELPHEGOR_REQUIRE_INTAKE"], "0")
        self.assertIn("require_intake = false", raw)
        self.assertIn("enabled = [", raw)

    def test_secret_status_only_returns_booleans(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            write_toml(
                config_path,
                {
                    "OPENROUTER_API_KEY": "super-secret",
                    "OPENCODE_CONFIG_CONTENT": '{"token":"config-secret"}',
                    "TEAMS_WEBHOOK_URL": "",
                },
            )
            status = secret_status(config_path, {})

        self.assertIs(status["OPENROUTER_API_KEY"], True)
        self.assertIs(status["OPENCODE_CONFIG_CONTENT"], True)
        self.assertIs(status["TEAMS_WEBHOOK_URL"], False)
        self.assertTrue(all(isinstance(v, bool) for v in status.values()))
        self.assertNotIn("super-secret", str(status))
        self.assertNotIn("config-secret", str(status))

    def test_get_settings_meta_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            write_toml(
                config_path,
                {
                    "OPENROUTER_API_KEY": "super-secret",
                    "OPENCODE_CONFIG_CONTENT": '{"token":"config-secret"}',
                },
            )
            meta = get_settings_meta(config_path, {"BELPHEGOR_NOTIFY": "off"})

        self.assertEqual(meta["config_path"], str(config_path))
        self.assertEqual(meta["env_path"], str(config.legacy_env_path()))
        self.assertEqual(meta["values"]["BELPHEGOR_NOTIFY"], "off")
        self.assertIn("BELPHEGOR_PORT", meta["values"])
        self.assertNotIn("OPENROUTER_API_KEY", meta["values"])
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", meta["values"])
        self.assertNotIn("config-secret", str(meta))
        self.assertIs(meta["secrets"]["OPENROUTER_API_KEY"], True)
        self.assertIs(meta["secrets"]["OPENCODE_CONFIG_CONTENT"], True)
        self.assertEqual(meta["restart_keys"], sorted(RESTART_REQUIRED_KEYS))

    def test_update_config_file_round_trips_new_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            write_toml(config_path, {"WEBHOOK_SECRET": "secret"})
            updates = {
                "BELPHEGOR_NOTIFY": "off",
                "BELPHEGOR_TOOLS": "gh,aws",
                "BELPHEGOR_REPOS": "extra=/tmp/x",
                "BELPHEGOR_MODEL_PRICING": '{"m":[1,2,3,4]}',
            }
            update_config_file(config_path, updates)
            read_back = read_editable_settings(config_path, {})
            raw = config_path.read_text(encoding="utf-8")
            mode = stat.S_IMODE(config_path.stat().st_mode)

        for key, value in updates.items():
            self.assertEqual(read_back[key], value)
        self.assertIn("[secrets]", raw)
        self.assertIn('webhook_secret = "secret"', raw)
        self.assertEqual(mode, 0o600)


class TestUiEnvSettings(unittest.TestCase):
    def test_update_config_file_preserves_secrets_and_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            write_toml(
                config_path,
                {
                    "WEBHOOK_SECRET": "super-secret-webhook",
                    "OPENROUTER_API_KEY": "sk-or-secret",
                    "BELPHEGOR_AGENT_PROVIDER": "agy",
                    "BELPHEGOR_OPENCODE_MODEL": "openrouter/anthropic/claude-haiku-5.5",
                },
            )

            updated = update_config_file(
                config_path,
                {
                    "BELPHEGOR_AGENT_PROVIDER": "opencode",
                    "BELPHEGOR_OPENCODE_MODEL": "openrouter/google/gemini-2.5-flash, openrouter/anthropic/claude-haiku-5.5",
                    "BELPHEGOR_MAX_CONCURRENT": "3",
                    "BELPHEGOR_REVIEWER_MODEL": "openrouter/x/reviewer",
                },
            )
            self.assertEqual(updated["BELPHEGOR_AGENT_PROVIDER"], "opencode")
            self.assertEqual(updated["BELPHEGOR_MAX_CONCURRENT"], "3")
            self.assertEqual(updated["BELPHEGOR_REVIEWER_MODEL"], "openrouter/x/reviewer")

            raw = config_path.read_text(encoding="utf-8")
            self.assertIn("[secrets]", raw)
            self.assertIn('webhook_secret = "super-secret-webhook"', raw)
            self.assertIn('openrouter_api_key = "sk-or-secret"', raw)
            self.assertIn('agent_provider = "opencode"', raw)
            self.assertIn(
                'opencode = ["openrouter/google/gemini-2.5-flash", "openrouter/anthropic/claude-haiku-5.5"]',
                raw,
            )
            self.assertIn("max_concurrent = 3", raw)
            self.assertIn('reviewer = "openrouter/x/reviewer"', raw)

            mode = stat.S_IMODE(config_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            read_back = read_editable_settings(config_path, {})
            self.assertEqual(read_back["BELPHEGOR_AGENT_PROVIDER"], "opencode")
            self.assertEqual(
                read_back["BELPHEGOR_OPENCODE_MODEL"],
                "openrouter/google/gemini-2.5-flash,openrouter/anthropic/claude-haiku-5.5",
            )
            self.assertEqual(read_back["BELPHEGOR_REVIEWER_MODEL"], "openrouter/x/reviewer")
            self.assertNotIn("WEBHOOK_SECRET", read_back)
            self.assertNotIn("OPENROUTER_API_KEY", read_back)

    def test_rejects_secret_or_invalid_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            with self.assertRaises(ValueError):
                update_config_file(config_path, {"OPENROUTER_API_KEY": "hack"})
            with self.assertRaises(ValueError):
                update_config_file(config_path, {"BELPHEGOR_AGENT_PROVIDER": "unknown"})
            with self.assertRaises(ValueError):
                update_config_file(config_path, {"BELPHEGOR_MAX_CONCURRENT": "0"})
            with self.assertRaises(ValueError):
                update_config_file(config_path, {"BELPHEGOR_RUN_TIMEOUT": "5"})


class TestUiLogsAndPricing(unittest.TestCase):
    def test_list_and_tail_logs_with_traversal_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            p1 = logs_dir / "ses_one.jsonl"
            p1.write_text("line1\nline2\nline3\n", encoding="utf-8")

            items = list_recent_logs(logs_dir)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["session_id"], "ses_one")

            tail = read_log_tail(logs_dir, "ses_one", tail=2)
            self.assertEqual(tail["total_lines"], 3)
            self.assertEqual(tail["lines"], ["line2", "line3"])

            with self.assertRaises(ValueError):
                read_log_tail(logs_dir, "../secret")

    def test_pricing_overview_and_model_list(self):
        fake_table = {
            "google/gemini-2.5-flash": (0.3e-6, 2.5e-6, 0.0, 0.0),
            "anthropic/claude-haiku-5.5": (0.1e-6, 0.5e-6, 0.0, 0.0),
            "gemini-2.5-flash": (0.3e-6, 2.5e-6, 0.0, 0.0),
            "claude-haiku-5.5": (0.1e-6, 0.5e-6, 0.0, 0.0),
        }
        settings = {
            "BELPHEGOR_OPENCODE_MODEL": "openrouter/google/gemini-2.5-flash, openrouter/anthropic/claude-haiku-5.5",
            "BELPHEGOR_REVIEWER_MODEL": "openrouter/anthropic/claude-haiku-5.5",
        }
        with tempfile.TemporaryDirectory() as tmp:
            env = {"BELPHEGOR_STATE_ROOT": tmp}
            with mock.patch("ui_backend.pricing._load_openrouter_pricing", return_value=fake_table):
                overview = get_pricing_overview(env, settings)
                models = list_pricing_models(env, query="gemini")

        self.assertNotIn("openrouter_key_configured", overview)
        self.assertEqual(overview["cached_models_count"], 2)
        items = overview["configured"]["BELPHEGOR_OPENCODE_MODEL"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["input_per_m"], 0.3)
        self.assertEqual(items[0]["output_per_m"], 2.5)
        self.assertEqual(items[1]["input_per_m"], 0.1)
        reviewer_items = overview["configured"]["BELPHEGOR_REVIEWER_MODEL"]
        self.assertEqual(len(reviewer_items), 1)
        self.assertEqual(reviewer_items[0]["input_per_m"], 0.1)
        self.assertEqual(reviewer_items[0]["output_per_m"], 0.5)
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]["openrouter_id"], "openrouter/google/gemini-2.5-flash")

    def test_model_list_skips_bare_slugs(self):
        fake_table = {
            "deepseek/deepseek-v4.1-flash": (0.1e-6, 0.2e-6, 0.0, 0.0),
            "deepseek-v4.1-flash": (0.1e-6, 0.2e-6, 0.0, 0.0),
        }
        with mock.patch("ui_backend.pricing._load_openrouter_pricing", return_value=fake_table):
            models = list_pricing_models({"BELPHEGOR_PRICING_URL": "off"})

        self.assertEqual([m["openrouter_id"] for m in models], ["openrouter/deepseek/deepseek-v4.1-flash"])

    def test_pricing_overview_without_key_or_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"BELPHEGOR_STATE_ROOT": tmp, "BELPHEGOR_PRICING_URL": "off"}
            with mock.patch("providers.pricing._pricing_mem_cache", None):
                overview = get_pricing_overview(env, {})

        self.assertNotIn("openrouter_key_configured", overview)
        self.assertEqual(overview["cached_models_count"], 0)
        self.assertIsNone(overview["cache_age_sec"])
        self.assertIsNone(overview["cache_fetched_at"])
        self.assertFalse(overview["cache_stale"])

    def test_pricing_overview_stale_cache_uses_fetched_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"BELPHEGOR_STATE_ROOT": tmp, "BELPHEGOR_PRICING_URL": "off"}
            cache_file = Path(tmp) / "openrouter-pricing-cache.json"
            fetched_at = int(time.time()) - 100_000
            cache_file.write_text(
                json.dumps(
                    {
                        "fetched_at": fetched_at,
                        "models": {
                            "google/gemini-2.5-flash": [0.3e-6, 2.5e-6, 0.0, 0.0],
                            "gemini-2.5-flash": [0.3e-6, 2.5e-6, 0.0, 0.0],
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Fresh file mtime: age must come from fetched_at, not the file timestamp.
            now = time.time()
            os.utime(cache_file, (now, now))
            with mock.patch("providers.pricing._pricing_mem_cache", None):
                overview = get_pricing_overview(env, {})

        self.assertAlmostEqual(overview["cache_age_sec"], 100_000, delta=5)
        self.assertEqual(overview["cache_fetched_at"], fetched_at)
        self.assertTrue(overview["cache_stale"])
        self.assertEqual(overview["cached_models_count"], 1)

    def test_pricing_overview_mtime_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"BELPHEGOR_STATE_ROOT": tmp, "BELPHEGOR_PRICING_URL": "off"}
            cache_file = Path(tmp) / "openrouter-pricing-cache.json"
            cache_file.write_text(
                json.dumps(
                    {"models": {"google/gemini-2.5-flash": [0.3e-6, 2.5e-6, 0.0, 0.0]}}
                ),
                encoding="utf-8",
            )
            now = time.time()
            os.utime(cache_file, (now, now))
            expected_fetched_at = int(cache_file.stat().st_mtime)
            with mock.patch("providers.pricing._pricing_mem_cache", None):
                overview = get_pricing_overview(env, {})

        self.assertEqual(overview["cache_fetched_at"], expected_fetched_at)
        self.assertIsNotNone(overview["cache_age_sec"])
        self.assertLessEqual(overview["cache_age_sec"], 2)
        self.assertFalse(overview["cache_stale"])

    def test_pricing_overview_ttl_boundary_is_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "BELPHEGOR_STATE_ROOT": tmp,
                "BELPHEGOR_PRICING_URL": "off",
                "BELPHEGOR_PRICING_CACHE_TTL": "100",
            }
            cache_file = Path(tmp) / "openrouter-pricing-cache.json"
            cache_file.write_text(
                json.dumps(
                    {
                        "fetched_at": 900,
                        "models": {"a/x": [0.1e-6, 0.2e-6, 0.0, 0.0]},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("ui_backend.pricing.time.time", return_value=1000.0), \
                    mock.patch("providers.pricing._pricing_mem_cache", None):
                overview = get_pricing_overview(env, {})

        self.assertEqual(overview["cache_age_sec"], 100)
        self.assertTrue(overview["cache_stale"])

    def test_pricing_overview_invalid_ttl_uses_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "BELPHEGOR_STATE_ROOT": tmp,
                "BELPHEGOR_PRICING_URL": "off",
                "BELPHEGOR_PRICING_CACHE_TTL": "not-a-number",
            }
            cache_file = Path(tmp) / "openrouter-pricing-cache.json"
            fetched_at = int(time.time()) - 30_000
            cache_file.write_text(
                json.dumps(
                    {
                        "fetched_at": fetched_at,
                        "models": {"a/x": [0.1e-6, 0.2e-6, 0.0, 0.0]},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("providers.pricing._pricing_mem_cache", None):
                overview = get_pricing_overview(env, {})

        self.assertAlmostEqual(overview["cache_age_sec"], 30_000, delta=5)
        self.assertTrue(overview["cache_stale"])

    def test_list_opencode_models_parses_local_catalog(self):
        fake = mock.Mock(
            returncode=0,
            stdout=(
                "openrouter/google/gemini-2.5-flash\n"
                "opencode-go/deepseek-v4.1-flash\n"
                "\r\r"
                "opencode/deepseek-v4.1-flash\n"
                "no-slash-line\n"
                "\n"
            ),
            stderr="",
        )
        with mock.patch("ui_backend.catalog.subprocess.run", return_value=fake) as run_mock, \
                mock.patch("ui_backend.catalog._opencode_models_cache", None):
            _refresh_opencode_models_bg("/usr/bin/opencode")
            models = list_opencode_models({})

        run_mock.assert_called_once_with(
            ["/usr/bin/opencode", "models"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            [m["id"] for m in models],
            [
                "openrouter/google/gemini-2.5-flash",
                "opencode-go/deepseek-v4.1-flash",
                "opencode/deepseek-v4.1-flash",
            ],
        )
        self.assertEqual(models[0]["label"], "openrouter/google/gemini-2.5-flash")
        self.assertEqual(models[1]["label"], "opencode-go/deepseek-v4.1-flash")


class TestModelCatalog(unittest.TestCase):
    """The model catalog is fetched synchronously on a cold/stale cache."""

    CATALOG_OUT = (
        "openrouter/google/gemini-2.5-flash\n"
        "opencode-go/deepseek-v4.1-flash\n"
        "\r\r"
        "opencode/deepseek-v4.1-flash\n"
        "no-slash-line\n"
        "\n"
    )
    AGY_CATALOG_OUT = (
        "Fetching models...\n"
        "gemini-4-neon-high  Gemini 4 Neon (High)\n"
        "gemini-4-carbon-low  Gemini 4 Carbon (Low)\n"
    )

    def _patch_opencode_state(self, cache, refreshing=False, retry_after=0.0):
        return (
            mock.patch("ui_backend.catalog._opencode_models_cache", cache),
            mock.patch("ui_backend.catalog._opencode_models_refreshing", refreshing),
            mock.patch("ui_backend.catalog._opencode_models_retry_after", retry_after),
        )

    def _patch_agy_state(self, cache, refreshing=False, retry_after=0.0):
        return (
            mock.patch("ui_backend.catalog._agy_models_cache", cache),
            mock.patch("ui_backend.catalog._agy_models_refreshing", refreshing),
            mock.patch("ui_backend.catalog._agy_models_retry_after", retry_after),
        )

    def test_cold_cache_returns_full_catalog_on_first_call(self):
        fake = mock.Mock(returncode=0, stdout=self.CATALOG_OUT, stderr="")
        patches = self._patch_opencode_state(None)
        with mock.patch("ui_backend.catalog.subprocess.run", return_value=fake) as run_mock, \
                patches[0], patches[1], patches[2]:
            models = list_opencode_models({"BELPHEGOR_OPENCODE_BIN": "/usr/bin/opencode"})

        run_mock.assert_called_once_with(
            ["/usr/bin/opencode", "models"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(
            [m["id"] for m in models],
            [
                "openrouter/google/gemini-2.5-flash",
                "opencode-go/deepseek-v4.1-flash",
                "opencode/deepseek-v4.1-flash",
            ],
        )

    def test_refresh_failure_without_last_good_falls_back_to_default(self):
        patches = self._patch_opencode_state(None)
        with mock.patch(
            "ui_backend.catalog.subprocess.run",
            side_effect=subprocess.TimeoutExpired("opencode", 10),
        ), mock.patch("ui_backend.catalog._start_opencode_refresh_bg") as bg_mock, \
                patches[0], patches[1], patches[2]:
            models = list_opencode_models({"BELPHEGOR_OPENCODE_BIN": "/usr/bin/opencode"})

        self.assertEqual([m["id"] for m in models],
                         [m["id"] for m in DEFAULT_OPENCODE_MODELS])
        bg_mock.assert_called_once_with("/usr/bin/opencode", reserved=True)

    def test_refresh_failure_keeps_last_known_good_catalog(self):
        known = [{"id": "opencode-go/known", "label": "opencode-go/known"}]
        patches = self._patch_opencode_state((time.time() - 4000, known))
        with mock.patch(
            "ui_backend.catalog.subprocess.run",
            return_value=mock.Mock(returncode=1, stdout="", stderr=""),
        ), mock.patch("ui_backend.catalog._start_opencode_refresh_bg") as bg_mock, \
                patches[0], patches[1], patches[2]:
            models = list_opencode_models({"BELPHEGOR_OPENCODE_BIN": "/usr/bin/opencode"})

        self.assertEqual(models, known)
        bg_mock.assert_not_called()

    def test_agy_cold_cache_returns_full_catalog_on_first_call(self):
        fake = mock.Mock(returncode=0, stdout=self.AGY_CATALOG_OUT, stderr="")
        patches = self._patch_agy_state(None)
        with mock.patch("ui_backend.catalog.subprocess.run", return_value=fake) as run_mock, \
                patches[0], patches[1], patches[2]:
            models = list_agy_models({"AGY_BIN": "/usr/bin/agy"})

        run_mock.assert_called_once_with(
            ["/usr/bin/agy", "models"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(
            models,
            [
                {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
                {"id": "gemini-4-carbon-low", "label": "Gemini 4 Carbon (Low)"},
            ],
        )

    def test_agy_refresh_failure_without_last_good_falls_back_to_default(self):
        patches = self._patch_agy_state(None)
        with mock.patch(
            "ui_backend.catalog.subprocess.run",
            side_effect=subprocess.TimeoutExpired("agy", 10),
        ), mock.patch("ui_backend.catalog._start_agy_refresh_bg") as bg_mock, \
                patches[0], patches[1], patches[2]:
            models = list_agy_models({"AGY_BIN": "/usr/bin/agy"})

        self.assertEqual([m["id"] for m in models],
                         [m["id"] for m in DEFAULT_AGY_MODELS])
        bg_mock.assert_called_once_with("/usr/bin/agy", reserved=True)

    def test_agy_refresh_failure_keeps_last_known_good_catalog(self):
        known = [{"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"}]
        patches = self._patch_agy_state((time.time() - 4000, known))
        with mock.patch(
            "ui_backend.catalog.subprocess.run",
            return_value=mock.Mock(returncode=1, stdout="", stderr=""),
        ), mock.patch("ui_backend.catalog._start_agy_refresh_bg") as bg_mock, \
                patches[0], patches[1], patches[2]:
            models = list_agy_models({"AGY_BIN": "/usr/bin/agy"})

        self.assertEqual(models, known)
        bg_mock.assert_not_called()

    def test_model_catalog_timeout_clamps(self):
        cases = [
            ({}, 10.0),
            ({"BELPHEGOR_MODEL_CATALOG_TIMEOUT": ""}, 10.0),
            ({"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "garbage"}, 10.0),
            ({"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "0"}, 1.0),
            ({"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "-5"}, 1.0),
            ({"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "999"}, 60.0),
            ({"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "2.5"}, 2.5),
        ]
        for env, expected in cases:
            self.assertEqual(_model_catalog_timeout(env), expected)

    def test_model_catalog_info_reports_without_refreshing(self):
        known = [{"id": "opencode-go/known", "label": "opencode-go/known"}]
        fetched_at = int(time.time())
        with mock.patch("ui_backend.catalog.subprocess.run") as run_mock, \
                mock.patch("ui_backend.catalog.shutil.which", return_value=None), \
                mock.patch("ui_backend.catalog._opencode_models_cache", (fetched_at, known)), \
                mock.patch("ui_backend.catalog._opencode_models_refreshing", False), \
                mock.patch("ui_backend.catalog._agy_models_cache", None), \
                mock.patch("ui_backend.catalog._agy_models_refreshing", False):
            info = model_catalog_info({})
            info_with_bins = model_catalog_info(
                {"BELPHEGOR_OPENCODE_BIN": "/usr/bin/opencode", "AGY_BIN": "/usr/bin/agy"}
            )

        run_mock.assert_not_called()
        self.assertEqual(info["opencode"]["source"], "binary")
        self.assertEqual(info["opencode"]["count"], 1)
        self.assertEqual(info["opencode"]["fetched_at"], fetched_at)
        self.assertFalse(info["opencode"]["refreshing"])
        self.assertFalse(info["opencode"]["available"])
        self.assertEqual(info["agy"]["source"], "default")
        self.assertIsNone(info["agy"]["fetched_at"])
        self.assertFalse(info["agy"]["available"])
        self.assertTrue(info_with_bins["opencode"]["available"])
        self.assertTrue(info_with_bins["agy"]["available"])


class TestUiTaskDirs(unittest.TestCase):
    def test_list_task_dirs_reports_sizes_and_totals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            (root / "task-1-abc").mkdir(parents=True)
            (root / "task-1-abc" / "a.bin").write_bytes(b"x" * 1000)
            (root / "task-2-def").mkdir()
            (root / "task-2-def" / "nested").mkdir()
            (root / "task-2-def" / "nested" / "b.bin").write_bytes(b"y" * 500)
            (root / "stray.bin").write_bytes(b"z" * 50)

            info = list_task_dirs(root)
            self.assertTrue(info["exists"])
            self.assertEqual(info["root"], str(root.resolve()))
            self.assertEqual(info["count"], 2)
            self.assertEqual([d["name"] for d in info["dirs"]], ["task-1-abc", "task-2-def"])
            sizes = {d["name"]: d["size_bytes"] for d in info["dirs"]}
            self.assertEqual(sizes["task-1-abc"], 1000)
            self.assertEqual(sizes["task-2-def"], 500)
            # total = child dirs + root-level regular files
            self.assertEqual(info["total_bytes"], 1000 + 500 + 50)
            self.assertTrue(all(d["mtime"] > 0 for d in info["dirs"]))

    def test_list_task_dirs_missing_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist"
            info = list_task_dirs(missing)
            self.assertFalse(info["exists"])
            self.assertEqual(info["count"], 0)
            self.assertEqual(info["total_bytes"], 0)
            self.assertEqual(info["dirs"], [])

    def test_delete_task_dir_frees_and_removes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            target = root / "task-9-xyz"
            target.mkdir(parents=True)
            (target / "blob.bin").write_bytes(b"a" * 2048)

            result = delete_task_dir(root, "task-9-xyz")
            self.assertEqual(result["deleted"], "task-9-xyz")
            self.assertEqual(result["freed_bytes"], 2048)
            self.assertFalse(target.exists())
            self.assertTrue(root.is_dir())

    def test_delete_task_dir_rejects_invalid_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            root.mkdir()
            for bad in ("..", "a/b", "", "  ", "../escape", "/etc", ".hidden"):
                with self.assertRaises(ValueError):
                    delete_task_dir(root, bad)

    def test_delete_task_dir_missing_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            root.mkdir()
            with self.assertRaises(FileNotFoundError):
                delete_task_dir(root, "task-does-not-exist")

    def test_task_dir_names_for_card_matches_only_card_workspaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            owned = ("task-9-xyz", "clerk-task-9-fix", "task-9")
            lookalikes = ("task-90-other", "task-9x-other", "task-19-other")
            for name in (*owned, *lookalikes):
                (root / name).mkdir(parents=True)
            (root / "task-9-file").write_text("not a dir", encoding="utf-8")

            self.assertEqual(task_dir_names_for_card(root, "9"), sorted(owned))
            self.assertEqual(task_dir_names_for_card(root, "90"), ["task-90-other"])
            self.assertEqual(task_dir_names_for_card(root, "missing"), [])
            self.assertEqual(task_dir_names_for_card(root, ""), [])
            self.assertEqual(task_dir_names_for_card(root, "../9"), [])
            self.assertEqual(task_dir_names_for_card(root / "absent", "9"), [])

    def test_delete_all_task_dirs_keeps_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            for name, size in (("task-1-a", 10), ("task-2-b", 20)):
                d = root / name
                d.mkdir(parents=True)
                (d / "f.bin").write_bytes(b"x" * size)

            result = delete_all_task_dirs(root)
            self.assertEqual(sorted(result["deleted"]), ["task-1-a", "task-2-b"])
            self.assertEqual(result["freed_bytes"], 30)
            self.assertEqual(result["failed"], [])
            self.assertTrue(root.is_dir())
            self.assertEqual(list(root.iterdir()), [])

    def test_delete_all_task_dirs_removes_odd_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            for name in ("task-1-a", ".hidden", "name with spaces"):
                (root / name).mkdir(parents=True)

            result = delete_all_task_dirs(root)
            self.assertEqual(sorted(result["deleted"]), [".hidden", "name with spaces", "task-1-a"])
            self.assertEqual(result["failed"], [])
            self.assertTrue(root.is_dir())
            self.assertEqual(list(root.iterdir()), [])

    def _make_repo_with_worktree(self, base: Path, wt_name: str):
        """Create a real git repo with one commit and a linked worktree at base/wt_name."""
        repo = base / "mainrepo"
        repo.mkdir()
        env = dict(os.environ)
        env.update(
            {
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
            }
        )

        def run(*args):
            return subprocess.run(
                ["git", *args], cwd=str(repo), capture_output=True, text=True, env=env, check=True
            )

        run("init", "-q")
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        run("add", "README.md")
        run("commit", "-q", "-m", "init")
        wt = base / wt_name
        run("worktree", "add", "-q", str(wt), "-b", "wtbranch")
        return repo, wt

    @unittest.skipUnless(shutil.which("git"), "git not available")
    def test_git_worktree_mainrepo_detects_main_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, wt = self._make_repo_with_worktree(base, "task-7-wt")
            self.assertTrue((wt / ".git").is_file())
            mainrepo = _git_worktree_mainrepo(wt)
            self.assertIsNotNone(mainrepo)
            self.assertEqual(mainrepo.resolve(), repo.resolve())

    def test_git_worktree_mainrepo_none_for_normal_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain"
            plain.mkdir()
            self.assertIsNone(_git_worktree_mainrepo(plain))
            self.assertIsNone(_git_worktree_mainrepo(Path(tmp) / "missing"))

    @unittest.skipUnless(shutil.which("git"), "git not available")
    def test_delete_task_dir_prunes_worktree_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, wt = self._make_repo_with_worktree(base, "task-7-wt")

            result = delete_task_dir(base, "task-7-wt")
            self.assertEqual(result["deleted"], "task-7-wt")
            self.assertFalse(wt.exists())

            listed = subprocess.run(
                ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertNotIn(str(wt), listed)
            self.assertNotIn(str(wt.resolve()), listed)

            # No stale registration: the same path can be registered again.
            readd = subprocess.run(
                ["git", "-C", str(repo), "worktree", "add", str(wt), "-b", "wtbranch2"],
                capture_output=True, text=True,
            )
            self.assertEqual(readd.returncode, 0, readd.stderr)

    def test_task_dir_conflicts_active(self):
        self.assertTrue(task_dir_conflicts_active("dotfiles-task-123-abc", ["123"]))
        self.assertFalse(task_dir_conflicts_active("task-999-x", ["123"]))
        self.assertFalse(task_dir_conflicts_active("task-12-x", ["123"]))
        self.assertTrue(task_dir_conflicts_active("task-123", ["123"]))
        self.assertFalse(task_dir_conflicts_active("", ["123"]))

    def test_symlinks_are_not_followed_or_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            d = root / "task-1-a"
            d.mkdir(parents=True)
            (d / "real.bin").write_bytes(b"x" * 100)
            try:
                os.symlink(d, d / "loop")  # directory symlink cycle
                os.symlink(d / "real.bin", d / "link.bin")  # file symlink
            except (OSError, NotImplementedError):
                self.skipTest("symlinks not supported on this platform")

            info = list_task_dirs(root)
            self.assertEqual(info["count"], 1)
            self.assertEqual(info["dirs"][0]["size_bytes"], 100)


if __name__ == "__main__":
    unittest.main()
