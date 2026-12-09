"""Pin the Material 3 "Autumn luxe" light + dark theme across every surface.

This is the cross-surface integration contract: the console stylesheet, the
standalone report page, and the signed access pages all resolve to the same two
palette blocks and one self-hosted Noto Sans family. The React board bundle is
covered by ``tests/test_frontend_*.py``; here we assert the shared pieces the
integrator owns (tokens, schemes, fonts, theme bootstrap, manifest colors,
static font serving).
"""

from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

import page_theme  # noqa: E402
from belphegor import approvals  # noqa: E402
from console import PAGES, render  # noqa: E402
from console.assets import resolve_static  # noqa: E402
from report import render_report_page  # noqa: E402

CONSOLE_CSS = ROOT / "console" / "static" / "console.css"
WEB_MANIFEST = ROOT / "console" / "static" / "site.webmanifest"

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
COLOR_SCHEME_RE = re.compile(r"color-scheme\s*:\s*(?P<value>[\w-]+)\s*;")

# Palette values that belonged to the old GitHub-dark look, the retired
# "Urban slate" Material 3 roles, and the even older per-page accents. None of
# them may survive on any theme-consuming HTML surface.
RETIRED_VALUES = (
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
    "#161211",
    "#a9bbd6",
    "#17273b",
    "#3a4c66",
    "#d6e3ff",
    "#54443b",
    "#2d2725",
)

THEME_COLOR_META = '<meta name="theme-color" content="#E2E1EB">'
THEME_JS = '<script src="/static/theme.js"></script>'


def _console_css() -> str:
    return CONSOLE_CSS.read_text(encoding="utf-8")


def _tokens(body: str) -> dict[str, str]:
    return {
        item.group("name"): item.group("value").strip()
        for item in TOKEN_RE.finditer(body)
    }


def _scheme_value(body: str) -> str | None:
    match = COLOR_SCHEME_RE.search(body)
    return match.group("value") if match else None


def _console_blocks() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Return the light, explicit dark, and no-JS dark token maps."""
    css = _console_css()
    light = LIGHT_BLOCK_RE.search(css)
    dark = DARK_BLOCK_RE.search(css)
    media = MEDIA_BLOCK_RE.search(css)
    if light is None or dark is None or media is None:
        raise AssertionError("console.css is missing a required scheme block")
    media_dark = MEDIA_DARK_RE.search(media.group("body"))
    if media_dark is None:
        raise AssertionError("console.css media fallback has no :root:not([data-theme])")
    return _tokens(light.group("body")), _tokens(dark.group("body")), _tokens(media_dark.group("body"))


def _relative_luminance(hex_color: str) -> float:
    """WCAG 2.x relative luminance for a ``#rrggbb`` color."""
    value = hex_color.lstrip("#")

    def linearize(channel: float) -> float:
        if channel <= 0.04045:
            return channel / 12.92
        return ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (
        linearize(int(value[index : index + 2], 16) / 255.0) for index in (0, 2, 4)
    )
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(foreground: str, background: str) -> float:
    light = _relative_luminance(foreground)
    dark = _relative_luminance(background)
    hi, lo = max(light, dark), min(light, dark)
    return (hi + 0.05) / (lo + 0.05)


def _render_report() -> str:
    return render_report_page(
        {
            "task_id": "theme-1",
            "title": "Theme report",
            "status": "NEEDS_INPUT",
            "raw_markdown": "## TL;DR\nHello.\n",
            "questions": [
                {
                    "id": "q1",
                    "prompt": "Pick one",
                    "options": [
                        {"label": "Alpha", "recommended": True},
                        {"label": "Beta", "recommended": False},
                    ],
                    "multi": False,
                }
            ],
            "attachments": [],
        },
        card_url="http://localhost/cards/theme-1",
        still_open=True,
    )


class TestConsoleThemeTokens(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.css = _console_css()
        cls.light, cls.dark, cls.media = _console_blocks()

    def test_light_and_dark_match_page_theme_exactly(self) -> None:
        for scheme, tokens in (("light", self.light), ("dark", self.dark)):
            with self.subTest(scheme=scheme):
                self.assertEqual(tokens, page_theme.THEME_SCHEMES[scheme])
                self.assertEqual(list(tokens), list(page_theme.THEME_SCHEMES[scheme]))

    def test_media_fallback_matches_explicit_dark(self) -> None:
        self.assertEqual(self.media, self.dark)
        self.assertEqual(list(self.media), list(self.dark))

    def test_every_scheme_declares_every_token(self) -> None:
        expected = set(page_theme.THEME_SCHEMES["light"])
        self.assertEqual(expected, set(self.dark))
        self.assertEqual(expected, set(self.media))

    def test_color_scheme_declarations(self) -> None:
        self.assertEqual(_scheme_value(LIGHT_BLOCK_RE.search(self.css).group("body")), "light")
        self.assertEqual(_scheme_value(DARK_BLOCK_RE.search(self.css).group("body")), "dark")
        media = MEDIA_BLOCK_RE.search(self.css).group("body")
        media_dark = MEDIA_DARK_RE.search(media).group("body")
        self.assertEqual(_scheme_value(media_dark), "dark")

    def test_key_material_roles(self) -> None:
        self.assertEqual(self.light["md-primary"], "#8A5A22")
        self.assertEqual(self.dark["md-primary"], "#BF8440")
        self.assertEqual(self.light["md-surface"], "#E2E1EB")
        self.assertEqual(self.dark["md-surface"], "#241F1B")
        self.assertEqual(self.light["md-surface-container-low"], "#EBEAF1")
        self.assertEqual(self.dark["md-surface-container-low"], "#322D27")

    def test_status_tokens_per_scheme(self) -> None:
        self.assertEqual(self.light["green"], "#17662F")
        self.assertEqual(self.light["yellow"], "#7A4F00")
        self.assertEqual(self.light["red"], "#B3261E")
        self.assertEqual(self.dark["green"], "#3FB950")
        self.assertEqual(self.dark["yellow"], "#D29922")
        self.assertEqual(self.dark["red"], "#FF7B72")

    def test_primary_accent_is_defined_once_per_scheme(self) -> None:
        self.assertEqual(self.css.count("--md-primary:"), 3)
        for tokens in (self.light, self.dark, self.media):
            self.assertIn("md-primary", tokens)

    def test_no_retired_palette_values(self) -> None:
        for value in RETIRED_VALUES:
            with self.subTest(value=value):
                self.assertNotIn(value, self.css.lower())

    def test_wcag_contrast_for_key_pairs_in_both_schemes(self) -> None:
        text_pairs = (
            ("md-on-surface", "md-surface", 4.5),
            ("md-on-surface", "md-surface-container-low", 4.5),
            ("md-on-surface-variant", "md-surface", 4.5),
            ("md-on-surface-variant", "md-surface-container-low", 4.5),
            ("md-on-primary", "md-primary", 4.5),
            ("green", "md-surface-container-low", 4.5),
            ("yellow", "md-surface-container-low", 4.5),
            ("red", "md-surface-container-low", 4.5),
            ("danger", "md-surface-container-low", 4.5),
        )
        non_text_pairs = (
            ("md-outline", "md-surface", 3.0),
            ("md-primary", "md-surface", 3.0),
        )
        for scheme, tokens in page_theme.THEME_SCHEMES.items():
            for fg, bg, minimum in text_pairs:
                with self.subTest(scheme=scheme, pair=f"{fg}/{bg}"):
                    self.assertGreaterEqual(
                        _contrast(tokens[fg], tokens[bg]),
                        minimum,
                        f"{scheme} {fg} on {bg} fails WCAG {minimum}:1",
                    )
            for fg, bg, minimum in non_text_pairs:
                with self.subTest(scheme=scheme, pair=f"{fg}/{bg} non-text"):
                    self.assertGreaterEqual(
                        _contrast(tokens[fg], tokens[bg]),
                        minimum,
                        f"{scheme} {fg} on {bg} fails WCAG {minimum}:1",
                    )


class TestConsoleFonts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.css = _console_css()

    def test_exactly_two_noto_faces(self) -> None:
        self.assertEqual(self.css.count("@font-face"), 2)
        self.assertIn('src: url("fonts/NotoSans-latin.woff2")', self.css)
        self.assertIn('src: url("fonts/NotoSans-latin-ext.woff2")', self.css)

    def test_body_uses_shared_noto_stack(self) -> None:
        self.assertIn(f"font-family: {page_theme.BODY_FONT};", self.css)

    def test_font_assets_are_served(self) -> None:
        for name in ("NotoSans-latin.woff2", "NotoSans-latin-ext.woff2"):
            with self.subTest(font=name):
                status, content_type, content = resolve_static(f"/static/fonts/{name}")
                self.assertEqual(status, 200)
                self.assertEqual(content_type, "font/woff2")
                self.assertIsInstance(content, bytes)
                self.assertTrue(content.startswith(b"wOF2"))
        status, _content_type, content = resolve_static("/static/fonts/OFL.txt")
        self.assertEqual(status, 200)
        self.assertIn(b"SIL OPEN FONT LICENSE", content)


class TestThemeBootstrap(unittest.TestCase):
    def test_theme_js_is_served(self) -> None:
        status, content_type, content = resolve_static("/static/theme.js")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/javascript; charset=utf-8")
        self.assertIn("belphegor.theme", content)
        self.assertIn('data-theme', content)
        self.assertIn("belphegor:theme", content)
        self.assertIn("#E2E1EB", content)
        self.assertIn("#241F1B", content)


class TestConsolePageShell(unittest.TestCase):
    def test_every_page_carries_theme_and_stylesheet(self) -> None:
        self.assertTrue(PAGES, "expected at least one console page")
        for name in PAGES:
            with self.subTest(page=name):
                html = render(name)
                self.assertIn(f'<body data-page="{name}">', html)
                self.assertIn('href="/static/console.css"', html)
                self.assertIn(THEME_COLOR_META, html)
                self.assertIn(THEME_JS, html)
                self.assertLess(
                    html.index(THEME_JS),
                    html.index('href="/static/console.css"'),
                    "theme.js must run before the stylesheet so the first paint is correct",
                )
                self.assertIn('id="theme-toggle"', html)


class TestWebManifest(unittest.TestCase):
    def test_manifest_colors_match_the_light_theme(self) -> None:
        manifest = json.loads(WEB_MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(manifest["background_color"], "#E2E1EB")
        self.assertEqual(manifest["theme_color"], "#E2E1EB")


class TestStandaloneSurfaces(unittest.TestCase):
    def _assert_dual_scheme(self, page: str) -> None:
        self.assertEqual(page.count("@font-face"), 2)
        self.assertIn('color-scheme: light;', page)
        self.assertIn('color-scheme: dark;', page)
        self.assertIn(THEME_JS, page)
        self.assertIn(THEME_COLOR_META, page)

        light = re.search(r":root\s*\{(?P<body>[^}]*)\}", page)
        dark = re.search(r':root\[data-theme="dark"\]\s*\{(?P<body>[^}]*)\}', page)
        media = re.search(
            r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{(?P<body>.*?)\n\}",
            page,
            re.DOTALL,
        )
        self.assertIsNotNone(light, "standalone page has no light :root block")
        self.assertIsNotNone(dark, "standalone page has no dark :root block")
        self.assertIsNotNone(media, "standalone page has no media fallback")
        assert light is not None and dark is not None and media is not None
        media_dark = MEDIA_DARK_RE.search(media.group("body"))
        self.assertIsNotNone(media_dark, "standalone fallback has no :root:not([data-theme])")
        assert media_dark is not None

        for scheme, body in (
            ("light", light.group("body")),
            ("dark", dark.group("body")),
            ("dark", media_dark.group("body")),
        ):
            with self.subTest(scheme=scheme):
                tokens = _tokens(body)
                self.assertEqual(tokens, page_theme.THEME_SCHEMES[scheme])
                self.assertEqual(list(tokens), list(page_theme.THEME_SCHEMES[scheme]))

        for value in RETIRED_VALUES:
            with self.subTest(value=value):
                self.assertNotIn(value, page.lower())

    def test_report_page_uses_dual_scheme_theme(self) -> None:
        self._assert_dual_scheme(_render_report())

    def test_access_page_uses_dual_scheme_theme(self) -> None:
        self._assert_dual_scheme(approvals.access_page("Title", "<p>Body</p>", button="Approve"))


if __name__ == "__main__":
    unittest.main()
