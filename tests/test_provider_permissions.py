"""OpenCode provider: headless permission baseline and error formatting.

These tests target the headless task config (``TASK_PERMISSION_CONFIG`` /
``_task_config_content``) and the friendly error summariser used when OpenCode
asks for an interactive permission it cannot answer in a headless run.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

# Allow the documented invocation ``python3 -m unittest tests.test_provider_permissions``
# from the repo root, where ``tests/`` is not implicitly on sys.path.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers.opencode import (  # noqa: E402
    TASK_PERMISSION_CONFIG,
    OpenCodeAgent,
    _format_error_message,
)

DEFAULT_PERMISSION = {"*": "allow", "webfetch": "allow", "websearch": "allow"}


class TestTaskPermissionConfig(unittest.TestCase):
    def test_task_config_allows_all_tools_and_web(self):
        cfg = json.loads(TASK_PERMISSION_CONFIG)
        self.assertEqual(cfg["permission"], DEFAULT_PERMISSION)
        self.assertEqual(cfg["$schema"], "https://opencode.ai/config.json")
        self.assertIn("openrouter", cfg["providers"])
        self.assertIn(
            "deepseek/deepseek-v4.1-flash",
            cfg["providers"]["openrouter"]["models"],
        )


class TestTaskConfigContentMerge(unittest.TestCase):
    def setUp(self):
        self.agent = OpenCodeAgent(opencode_bin="opencode", base_env={})

    def _content(self, existing):
        return json.loads(self.agent._task_config_content(existing))

    def test_missing_permission_gets_default_baseline(self):
        cfg = self._content(json.dumps({"$schema": "https://opencode.ai/config.json"}))
        self.assertEqual(cfg["permission"], DEFAULT_PERMISSION)

    def test_dict_permission_backfills_web_tools(self):
        cfg = self._content(json.dumps({"permission": {"bash": "deny"}}))
        self.assertEqual(cfg["permission"]["bash"], "deny")
        self.assertEqual(cfg["permission"]["*"], "allow")
        self.assertEqual(cfg["permission"]["webfetch"], "allow")
        self.assertEqual(cfg["permission"]["websearch"], "allow")

    def test_existing_permission_values_are_preserved(self):
        cfg = self._content(
            json.dumps({"permission": {"webfetch": "ask", "bash": "deny"}})
        )
        self.assertEqual(
            cfg["permission"],
            {
                "webfetch": "ask",
                "bash": "deny",
                "*": "allow",
                "websearch": "allow",
            },
        )

    def test_deny_all_permission_is_not_backfilled(self):
        cfg = self._content(
            json.dumps({"permission": {"*": "deny", "bash": "deny"}})
        )
        self.assertEqual(cfg["permission"], {"*": "deny", "bash": "deny"})
        self.assertNotIn("webfetch", cfg["permission"])
        self.assertNotIn("websearch", cfg["permission"])

    def test_string_permission_left_as_is(self):
        for value in ("allow", "deny"):
            with self.subTest(value=value):
                cfg = self._content(json.dumps({"permission": value}))
                self.assertEqual(cfg["permission"], value)

    def test_invalid_and_non_object_fall_back_to_default(self):
        for bad in ("not-json", "[]", '"text"', "null"):
            with self.subTest(value=bad):
                cfg = self._content(bad)
                self.assertEqual(cfg["permission"], DEFAULT_PERMISSION)

    def test_none_existing_uses_default(self):
        cfg = self._content(None)
        self.assertEqual(cfg["permission"], DEFAULT_PERMISSION)

    def test_default_permission_is_copied_not_shared(self):
        first = self._content(json.dumps({}))
        first["permission"]["*"] = "deny"
        second = self._content(json.dumps({}))
        self.assertEqual(second["permission"], DEFAULT_PERMISSION)

    def test_merge_preserves_schema_and_providers(self):
        existing = {
            "$schema": "https://opencode.ai/config.json",
            "permission": {"bash": "deny"},
            "providers": {"openrouter": {"options": {"keep": True}}},
        }
        cfg = self._content(json.dumps(existing))
        self.assertEqual(cfg["$schema"], "https://opencode.ai/config.json")
        self.assertEqual(cfg["providers"], {"openrouter": {"options": {"keep": True}}})


class TestFormatErrorMessage(unittest.TestCase):
    def test_blocked_interactive_permission_message(self):
        msg = _format_error_message(
            "Cancelled a request for input this run cannot answer: Web Search"
        )
        self.assertIn("Blocked", msg)
        self.assertIn("`Web Search`", msg)
        self.assertIn("Headless runs cannot answer permission prompts", msg)
        self.assertIn("permission.webfetch", msg)
        self.assertIn("permission.websearch", msg)
        self.assertIn("continue without that tool", msg)

    def test_blocked_match_is_case_insensitive(self):
        msg = _format_error_message(
            "cancelled a request for input this run cannot answer:   webfetch"
        )
        self.assertIn("`webfetch`", msg)
        self.assertNotIn("ended with error", msg)

    def test_blocked_message_keeps_leading_text_out_of_tool_name(self):
        msg = _format_error_message(
            "some prefix\nCancelled a request for input this run cannot answer: websearch\n"
        )
        self.assertIn("`websearch`", msg)

    def test_generic_error_message(self):
        self.assertEqual(
            _format_error_message("rate limited"),
            "⚠️ OpenCode ended with error:\n\nrate limited",
        )


class TestRunStreamingPermissionError(unittest.TestCase):
    def test_error_event_uses_blocked_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            events = [
                {
                    "type": "error",
                    "error": {
                        "data": {
                            "message": (
                                "Cancelled a request for input this run cannot answer: "
                                "Web Search"
                            )
                        }
                    },
                }
            ]
            fake_cmd = [
                sys.executable,
                "-c",
                "print(" + repr("\n".join(json.dumps(e) for e in events)) + ")",
            ]
            agent = OpenCodeAgent(opencode_bin=sys.executable, base_env={})
            res = agent._run_streaming(
                cmd=fake_cmd,
                cwd=tmp_path,
                env={},
                timeout=30,
                procs=set(),
                log_dir=tmp_path,
            )
        self.assertTrue(res.is_error)
        self.assertIn("Blocked", res.text)
        self.assertIn("`Web Search`", res.text)


if __name__ == "__main__":
    unittest.main()
