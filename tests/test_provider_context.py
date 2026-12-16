"""Tests for session context rotation support (provider tokens, session clearing, config)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

import config
import settings_schema as schema
from providers import AgentProvider, AgentResult, UsageSummary
from providers.claude import ClaudeAgent
from providers.opencode import OpenCodeAgent
from providers.sqlite import BuiltinBoard
from ui_backend.settings import validate_settings_updates


class _DummyAgent(AgentProvider):
    def run_task(self, *args, **kwargs):
        return AgentResult(text="")

    def run_audit(self, *args, **kwargs):
        return ""

    def extract_tool_calls(self, session_id, log_dir):
        return []

    def extract_usage_summary(self, session_id, log_dir, task_id=None):
        return UsageSummary()


class TestContextTokens(unittest.TestCase):
    def test_agent_provider_default_is_none(self):
        self.assertIsNone(_DummyAgent().last_context_tokens("sid"))

    def test_opencode_returns_last_step_finish_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {"type": "step_start", "part": {"type": "step-start"}},
                {
                    "type": "step_finish",
                    "part": {
                        "cost": 0.01,
                        "tokens": {
                            "input": 5000,
                            "output": 800,
                            "cache": {"read": 2000, "write": 500},
                        },
                    },
                },
                {
                    "type": "step_finish",
                    "part": {"cost": 0.02, "tokens": {"prompt": 3000, "completion": 400}},
                },
            ]
            (log_dir / "ses_ctx.jsonl").write_text(
                "\n".join(json.dumps(e) for e in events), encoding="utf-8"
            )
            agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
            self.assertEqual(agent.last_context_tokens("ses_ctx", log_dir), 3000)

            # Alternate flat cache keys are summed for the single last request.
            alt = [
                {
                    "type": "step_finish",
                    "part": {
                        "tokens": {
                            "input": 100,
                            "cache_read": 20,
                            "cache_write": 10,
                        }
                    },
                }
            ]
            (log_dir / "ses_alt.jsonl").write_text(
                "\n".join(["not json"] + [json.dumps(e) for e in alt]), encoding="utf-8"
            )
            self.assertEqual(agent.last_context_tokens("ses_alt", log_dir), 130)

    def test_opencode_missing_or_bad_logs_return_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            agent = OpenCodeAgent(opencode_bin="opencode", base_env={})
            self.assertIsNone(agent.last_context_tokens("missing", log_dir))
            self.assertIsNone(agent.last_context_tokens("missing", None))
            (log_dir / "empty.jsonl").write_text("", encoding="utf-8")
            self.assertIsNone(agent.last_context_tokens("empty", log_dir))
            (log_dir / "other.jsonl").write_text(
                json.dumps({"type": "text", "part": {"text": "hi"}}), encoding="utf-8"
            )
            self.assertIsNone(agent.last_context_tokens("other", log_dir))

    def test_claude_returns_last_parent_assistant_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "usage": {
                            "input_tokens": 1000,
                            "output_tokens": 200,
                            "cache_read_input_tokens": 4000,
                            "cache_creation_input_tokens": 500,
                        },
                    },
                },
                {
                    "type": "assistant",
                    "parent_tool_use_id": "tu_sub",
                    "message": {
                        "id": "m2",
                        "usage": {
                            "input_tokens": 99999,
                            "cache_read_input_tokens": 99999,
                        },
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "id": "m3",
                        "usage": {
                            "input_tokens": 2000,
                            "output_tokens": 300,
                            "cache_read_input_tokens": 3000,
                            "cache_creation_input_tokens": 100,
                        },
                    },
                },
                {"type": "result", "result": "done"},
            ]
            (log_dir / "sess-claude.jsonl").write_text(
                "\n".join(["null"] + [json.dumps(e) for e in events]),
                encoding="utf-8",
            )
            agent = ClaudeAgent(
                claude_bin="claude", base_env={}, state_root=log_dir / "state"
            )
            self.assertEqual(agent.last_context_tokens("sess-claude", log_dir), 5100)
            self.assertIsNone(agent.last_context_tokens("missing", log_dir))

    def test_claude_reads_large_transcript_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            old = {
                "type": "assistant",
                "message": {"usage": {"input_tokens": 99999}},
            }
            padding = {"type": "user", "message": {"content": "x" * (300 * 1024)}}
            last = {
                "type": "assistant",
                "message": {"usage": {"input_tokens": 123, "cache_read_input_tokens": 7}},
            }
            (log_dir / "sess-big.jsonl").write_text(
                "\n".join(json.dumps(e) for e in (old, padding, last)), encoding="utf-8"
            )
            agent = ClaudeAgent(
                claude_bin="claude", base_env={}, state_root=log_dir / "state"
            )
            self.assertEqual(agent.last_context_tokens("sess-big", log_dir), 130)


class TestClearSessionLabel(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.board = BuiltinBoard(
            root / "board.sqlite3",
            root / "attachments",
            public_url="http://localhost:8787",
        )
        self.board.ensure_setup()
        self.general = self.board.list_boards()[0]
        snapshot = self.board.board_snapshot(self.general["id"])
        self.columns = {column["name"]: column for column in snapshot["columns"]}

    def tearDown(self) -> None:
        self.board.close()
        self.tmp.cleanup()

    def _card(self, title: str = "Card", description: str = "") -> dict:
        return self.board.create_card(
            self.general["id"],
            self.columns["To-Do"]["id"],
            title,
            description,
        )

    def test_clear_removes_session_and_edit_cannot_resurrect(self):
        card = self._card("Session", "Original body")
        self.board.attach_session_label(
            card["id"], "sess-abc", "session:", "9e9e9e", provider="opencode"
        )
        self.assertTrue(self.board.card_detail(card["id"])["card"]["has_session"])

        self.board.clear_session_label(card["id"], provider="opencode")
        detail = self.board.card_detail(card["id"])
        self.assertIsNone(detail["session_id"])
        self.assertFalse(detail["card"]["has_session"])
        self.assertIsNone(detail["card"]["session_id"])
        self.assertEqual(detail["card"]["description"], "Original body")
        task = self.board.get_task(card["id"])
        self.assertEqual(task.description_text, "Original body")
        self.assertFalse(any(t.startswith("session:") for t in task.label_titles))

        self.board.edit_card(card["id"], description="Edited body")
        detail = self.board.card_detail(card["id"])
        self.assertIsNone(detail["session_id"])
        self.assertFalse(detail["card"]["has_session"])
        self.assertEqual(detail["card"]["description"], "Edited body")

    def test_clear_only_matching_provider_preserves_other_tags(self):
        card = self._card(
            "Multi",
            "Body\n\n<!-- claude-session:cl-1 -->\n\n<!-- opencode-session:or-1 -->",
        )
        self.board.clear_session_label(card["id"], provider="opencode")
        detail = self.board.card_detail(card["id"])
        self.assertEqual(detail["session_id"], "cl-1")
        self.assertEqual(detail["card"]["description"], "Body")

        self.board.clear_session_label(card["id"], provider="claude")
        detail = self.board.card_detail(card["id"])
        self.assertIsNone(detail["session_id"])
        self.assertFalse(detail["card"]["has_session"])
        self.assertEqual(detail["card"]["description"], "Body")

    def test_clear_all_providers_when_provider_none(self):
        card = self._card(
            "All",
            "Body\n\n<!-- claude-session:cl-1 -->\n\n<!-- opencode-session:or-1 -->",
        )
        self.board.clear_session_label(card["id"])
        detail = self.board.card_detail(card["id"])
        self.assertIsNone(detail["session_id"])
        self.assertEqual(detail["card"]["description"], "Body")


class TestContextRotateConfig(unittest.TestCase):
    def test_schema_setting_default_and_bounds(self):
        setting = schema.SETTINGS_BY_KEY["BELPHEGOR_CONTEXT_ROTATE_TOKENS"]
        self.assertEqual(setting.kind, "int")
        self.assertEqual(setting.default, "150000")
        self.assertEqual(setting.minimum, 0)
        self.assertGreaterEqual(setting.maximum, 50_000_000)
        self.assertIn("0 disables", setting.help)
        self.assertEqual(schema.toml_section_for(setting.key), "runtime")
        self.assertEqual(schema.toml_key_for(setting.key), "context_rotate_tokens")
        self.assertEqual(
            validate_settings_updates({setting.key: "0"})[setting.key], "0"
        )
        self.assertEqual(
            validate_settings_updates({setting.key: "150000"})[setting.key], "150000"
        )
        for bad in ("-1", "50000001", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_settings_updates({setting.key: bad})

    def test_example_config_round_trips_setting(self):
        example = (ROOT / "config.example.toml").read_text(encoding="utf-8")
        parsed = tomllib.loads(example)
        self.assertEqual(parsed["runtime"]["context_rotate_tokens"], 150000)
        flat = config.flatten_config(parsed)
        self.assertEqual(flat["BELPHEGOR_CONTEXT_ROTATE_TOKENS"], "150000")

    def test_runtime_constant_parses_safely(self):
        root = str(ROOT)
        for raw, expected in (
            ("0", "0"),
            ("5000", "5000"),
            ("-5", "150000"),
            ("bogus", "150000"),
        ):
            with self.subTest(raw=raw):
                env = {
                    **os.environ,
                    "WEBHOOK_SECRET": "test-secret",
                    "BELPHEGOR_CONFIG_FILE": "/nonexistent/belphegor-test.toml",
                    "BELPHEGOR_ENV_FILE": "/nonexistent/belphegor-test.env",
                    "BELPHEGOR_CONTEXT_ROTATE_TOKENS": raw,
                    "PYTHONPATH": root,
                }
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "from belphegor import runtime; print(runtime.CONTEXT_ROTATE_TOKENS)",
                    ],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(proc.stdout.strip(), expected)


if __name__ == "__main__":
    unittest.main()
