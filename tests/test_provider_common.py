"""Fast, deterministic unit tests for shared provider plumbing."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers.common import (  # noqa: E402
    AGY_SECRET_KEYS,
    CLAUDE_SECRET_KEYS,
    COMMON_SECRET_KEYS,
    OPENCODE_SECRET_KEYS,
)
from providers.transcripts import (  # noqa: E402
    format_tool_call,
    iter_jsonl_lines,
    parse_json_line,
)

# Everything in COMMON_SECRET_KEYS except the Vikunja token, which `agy` does not use.
EXPECTED_SHARED_KEYS = {
    "PLANKA_API_KEY",
    "PLANKA_BOT_API_KEY",
    "PLANKA_DB_PASSWORD",
    "PLANKA_SECRET_KEY",
    "PLANKA_ADMIN_PASSWORD",
    "WEBHOOK_SECRET",
    "BOT_TOKEN",
    "BOT_PASSWORD",
    "CLAUDE_OAUTH_TOKEN",
    "TEAMS_WEBHOOK_URL",
    "OPENROUTER_API_KEY",
}


class TestSecretKeySets(unittest.TestCase):
    def test_agy_excludes_vikunja_but_container_providers_include_it(self):
        self.assertNotIn("VIKUNJA_TOKEN", AGY_SECRET_KEYS)
        self.assertIn("VIKUNJA_TOKEN", CLAUDE_SECRET_KEYS)
        self.assertIn("VIKUNJA_TOKEN", OPENCODE_SECRET_KEYS)

    def test_shared_sets_match_expected_keys(self):
        self.assertEqual(AGY_SECRET_KEYS, EXPECTED_SHARED_KEYS)
        self.assertEqual(CLAUDE_SECRET_KEYS, EXPECTED_SHARED_KEYS | {"VIKUNJA_TOKEN"})
        self.assertEqual(OPENCODE_SECRET_KEYS, EXPECTED_SHARED_KEYS | {"VIKUNJA_TOKEN"})
        self.assertEqual(COMMON_SECRET_KEYS, EXPECTED_SHARED_KEYS | {"VIKUNJA_TOKEN"})

    def test_all_providers_share_the_common_overlap(self):
        for keys in (AGY_SECRET_KEYS, CLAUDE_SECRET_KEYS, OPENCODE_SECRET_KEYS):
            self.assertLessEqual(EXPECTED_SHARED_KEYS, keys)

    def test_sets_are_independent_copies(self):
        self.assertIsNot(CLAUDE_SECRET_KEYS, OPENCODE_SECRET_KEYS)
        self.assertIsNot(CLAUDE_SECRET_KEYS, COMMON_SECRET_KEYS)
        self.assertIsNot(AGY_SECRET_KEYS, COMMON_SECRET_KEYS)


class TestParseJsonLine(unittest.TestCase):
    def test_returns_dict_for_json_objects(self):
        self.assertEqual(parse_json_line('{"a": 1}'), {"a": 1})
        self.assertEqual(parse_json_line('  {"b": [1, 2], "c": null}  '), {"b": [1, 2], "c": None})
        self.assertEqual(parse_json_line("{}"), {})

    def test_returns_none_for_malformed_json(self):
        self.assertIsNone(parse_json_line("not json"))
        self.assertIsNone(parse_json_line('{"a": '))
        self.assertIsNone(parse_json_line(""))
        self.assertIsNone(parse_json_line("   "))

    def test_returns_none_for_non_object_json(self):
        for raw in ('[1, 2]', '["a"]', '"text"', "42", "3.14", "true", "false", "null"):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_json_line(raw))

    def test_returns_none_for_none_input(self):
        self.assertIsNone(parse_json_line(None))  # type: ignore[arg-type]


class TestFormatToolCall(unittest.TestCase):
    def test_plain_form(self):
        self.assertEqual(format_tool_call("X", "y"), "- X: y")

    def test_error_form_includes_flag(self):
        rendered = format_tool_call("X", "y", is_error=True)
        self.assertEqual(rendered, "- X [ERROR/DENIED]: y")
        self.assertIn("[ERROR/DENIED]", rendered)

    def test_empty_detail_still_renders(self):
        self.assertEqual(format_tool_call("Read", ""), "- Read: ")


class TestIterJsonlLines(unittest.TestCase):
    def test_skips_malformed_and_non_dict_lines(self):
        lines = [
            '{"a": 1}',
            "not json",
            "[1, 2]",
            "",
            '"text"',
            '{"b": 2}',
            "42",
        ]
        self.assertEqual(list(iter_jsonl_lines(lines)), [{"a": 1}, {"b": 2}])

    def test_empty_input_yields_nothing(self):
        self.assertEqual(list(iter_jsonl_lines([])), [])

    def test_accepts_any_iterable(self):
        self.assertEqual(
            list(iter_jsonl_lines(iter(['{"a": 1}', "bad"]))),
            [{"a": 1}],
        )


if __name__ == "__main__":
    unittest.main()
