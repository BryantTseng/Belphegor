"""Pin the shared page theme to the console's light and dark palette blocks."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import page_theme

CONSOLE_CSS = ROOT / "console" / "static" / "console.css"

LIGHT_BLOCK_RE = re.compile(r"(?m)^:root\s*\{(?P<body>[^}]*)\}", re.DOTALL)
DARK_BLOCK_RE = re.compile(
    r'(?m)^:root\[data-theme="dark"\]\s*\{(?P<body>[^}]*)\}', re.DOTALL
)
MEDIA_BLOCK_RE = re.compile(
    r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{(?P<body>.*?)\n\}",
    re.DOTALL,
)
MEDIA_DARK_RE = re.compile(
    r":root:not\(\[data-theme\]\)\s*\{(?P<body>[^}]*)\}", re.DOTALL
)
TOKEN_RE = re.compile(r"--(?P<name>[\w-]+)\s*:\s*(?P<value>[^;]+);")

LEGACY_VALUES = (
    "#151822",
    "#1e2331",
    "#252b3b",
    "#333b50",
    "#5b82ff",
    # Retired GitHub-dark palette replaced by the Material 3 roles.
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
    # Retired "Urban slate" Material 3 palette.
    "#161211",
    "#a9bbd6",
    "#17273b",
    "#3a4c66",
    "#d6e3ff",
    "#54443b",
    "#2d2725",
)


def _console_css() -> str:
    return CONSOLE_CSS.read_text(encoding="utf-8")


def _tokens(body: str) -> dict[str, str]:
    return {
        item.group("name"): item.group("value").strip()
        for item in TOKEN_RE.finditer(body)
    }


def _console_root_tokens() -> dict[str, str]:
    match = LIGHT_BLOCK_RE.search(_console_css())
    if match is None:
        raise AssertionError("console.css has no :root block")
    return _tokens(match.group("body"))


def _console_dark_tokens() -> dict[str, str]:
    match = DARK_BLOCK_RE.search(_console_css())
    if match is None:
        raise AssertionError("console.css has no :root[data-theme=dark] block")
    return _tokens(match.group("body"))


def _console_media_tokens() -> dict[str, str]:
    media = MEDIA_BLOCK_RE.search(_console_css())
    if media is None:
        raise AssertionError("console.css has no prefers-color-scheme block")
    match = MEDIA_DARK_RE.search(media.group("body"))
    if match is None:
        raise AssertionError("console.css media block has no :root:not([data-theme])")
    return _tokens(match.group("body"))


class TestPageThemeTokens(unittest.TestCase):
    def test_light_and_dark_exactly_match_console_roots(self) -> None:
        self.assertEqual(page_theme.THEME_SCHEMES["light"], _console_root_tokens())
        self.assertEqual(page_theme.THEME_SCHEMES["dark"], _console_dark_tokens())

    def test_media_fallback_matches_explicit_dark(self) -> None:
        self.assertEqual(_console_media_tokens(), _console_dark_tokens())

    def test_light_alias_is_the_default_scheme(self) -> None:
        self.assertIs(page_theme.THEME_TOKENS, page_theme.THEME_SCHEMES["light"])

    def test_shared_font_and_control_colors_appear_in_console_css(self) -> None:
        css = _console_css()
        self.assertIn(page_theme.BODY_FONT, css)
        self.assertIn(page_theme.PRIMARY_BG, css)
        self.assertIn(page_theme.PRIMARY_BORDER, css)
        self.assertIn(page_theme.CONTROL_BG, css)

    def test_theme_css_renders_every_token_per_scheme(self) -> None:
        for scheme, tokens in page_theme.THEME_SCHEMES.items():
            rendered = page_theme.theme_css(scheme)
            with self.subTest(scheme=scheme):
                for name, value in tokens.items():
                    self.assertIn(f"--{name}: {value};", rendered)

    def test_theme_css_all_emits_both_schemes_and_fallback(self) -> None:
        rendered = page_theme.theme_css_all()
        self.assertIn(":root {", rendered)
        self.assertIn('color-scheme: light;', rendered)
        self.assertIn(':root[data-theme="dark"] {', rendered)
        self.assertIn("color-scheme: dark;", rendered)
        self.assertIn("@media (prefers-color-scheme: dark) {", rendered)
        self.assertIn(":root:not([data-theme]) {", rendered)
        for name, value in page_theme.THEME_SCHEMES["light"].items():
            self.assertIn(f"--{name}: {value};", rendered)

    def test_theme_css_honors_separator_and_indent(self) -> None:
        light = page_theme.THEME_SCHEMES["light"]
        compact = page_theme.theme_css("light", indent="  ", separator=" ")
        self.assertNotIn("\n", compact)
        first_name, first_value = next(iter(light.items()))
        last_name, last_value = next(reversed(light.items()))
        self.assertTrue(compact.startswith(f"  --{first_name}: {first_value};"))
        self.assertTrue(compact.endswith(f"  --{last_name}: {last_value};"))
        self.assertIn("  --bg: var(--md-surface);", compact)
        self.assertIn("  --md-shadow: #000000;", compact)

        wrapped = page_theme.theme_css("dark", indent="    ", separator="\n")
        lines = wrapped.split("\n")
        self.assertEqual(len(lines), len(page_theme.THEME_SCHEMES["dark"]))
        for line in lines:
            self.assertTrue(line.startswith("    --"), line)

    def test_every_scheme_is_free_of_the_legacy_palette(self) -> None:
        for scheme in page_theme.THEME_SCHEMES:
            rendered = page_theme.theme_css(scheme)
            for legacy in LEGACY_VALUES:
                with self.subTest(scheme=scheme, legacy=legacy):
                    self.assertNotIn(legacy, rendered)

    def test_theme_css_is_empty_safe(self) -> None:
        self.assertEqual(
            page_theme.theme_css("dark", separator=""),
            "".join(
                f"--{name}: {value};"
                for name, value in page_theme.THEME_SCHEMES["dark"].items()
            ),
        )


if __name__ == "__main__":
    unittest.main()
