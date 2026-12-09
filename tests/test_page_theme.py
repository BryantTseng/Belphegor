"""Pin the shared page theme to the console palette in console/static/console.css."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import page_theme

CONSOLE_CSS = ROOT / "console" / "static" / "console.css"

ROOT_BLOCK_RE = re.compile(r":root\s*\{(?P<body>[^}]*)\}", re.DOTALL)
TOKEN_RE = re.compile(r"--(?P<name>[\w-]+)\s*:\s*(?P<value>[^;]+);")

LEGACY_VALUES = (
    "#151822",
    "#1e2331",
    "#252b3b",
    "#333b50",
    "#5b82ff",
    # Retired GitHub-dark palette replaced by the Material 3 "Urban slate" roles.
    "#0d1117",
    "#161b22",
    "#30363d",
    "#58a6ff",
    "#8b949e",
    "#e6edf3",
    "#0b0f14",
    "#1f2937",
    "#1f6feb",
    "#388bfd",
    "#21262d",
)


def _console_css() -> str:
    return CONSOLE_CSS.read_text(encoding="utf-8")


def _console_root_tokens() -> dict[str, str]:
    match = ROOT_BLOCK_RE.search(_console_css())
    if match is None:
        raise AssertionError("console.css has no :root block")
    return {
        item.group("name"): item.group("value").strip()
        for item in TOKEN_RE.finditer(match.group("body"))
    }


class TestPageThemeTokens(unittest.TestCase):
    def test_tokens_exactly_match_console_root(self) -> None:
        self.assertEqual(page_theme.THEME_TOKENS, _console_root_tokens())

    def test_shared_font_and_control_colors_appear_in_console_css(self) -> None:
        css = _console_css()
        self.assertIn(page_theme.BODY_FONT, css)
        self.assertIn(page_theme.PRIMARY_BG, css)
        self.assertIn(page_theme.PRIMARY_BORDER, css)
        self.assertIn(page_theme.CONTROL_BG, css)

    def test_theme_css_renders_every_token(self) -> None:
        rendered = page_theme.theme_css()
        for name, value in page_theme.THEME_TOKENS.items():
            self.assertIn(f"--{name}: {value};", rendered)

    def test_theme_css_honors_separator_and_indent(self) -> None:
        compact = page_theme.theme_css(indent="  ", separator=" ")
        self.assertNotIn("\n", compact)
        first_name, first_value = next(iter(page_theme.THEME_TOKENS.items()))
        last_name, last_value = next(reversed(page_theme.THEME_TOKENS.items()))
        self.assertTrue(compact.startswith(f"  --{first_name}: {first_value};"))
        self.assertTrue(compact.endswith(f"  --{last_name}: {last_value};"))
        self.assertIn("  --bg: var(--md-surface);", compact)
        self.assertIn("  --md-shadow: #000000;", compact)

        wrapped = page_theme.theme_css(indent="    ", separator="\n")
        lines = wrapped.split("\n")
        self.assertEqual(len(lines), len(page_theme.THEME_TOKENS))
        for line in lines:
            self.assertTrue(line.startswith("    --"), line)

    def test_theme_css_has_no_legacy_palette(self) -> None:
        rendered = page_theme.theme_css()
        for legacy in LEGACY_VALUES:
            self.assertNotIn(legacy, rendered)

    def test_theme_css_is_empty_safe(self) -> None:
        self.assertEqual(page_theme.theme_css(separator=""), "".join(
            f"--{name}: {value};" for name, value in page_theme.THEME_TOKENS.items()
        ))


if __name__ == "__main__":
    unittest.main()
