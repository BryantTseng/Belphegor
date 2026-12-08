"""Pin the Material 3 "Urban slate" theme across every HTML surface.

This is the cross-surface integration contract: the console stylesheet, the
React board bundle's shared tokens, the standalone report page, and the signed
access pages all resolve to one palette and one self-hosted Noto Sans family.
The board bundle itself is covered by ``tests/test_frontend_*.py``; here we
only assert the shared pieces the integrator owns (tokens, fonts, manifest
theme color, static font serving).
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

ROOT_BLOCK_RE = re.compile(r":root\s*\{(?P<body>[^}]*)\}", re.DOTALL)
TOKEN_RE = re.compile(r"--(?P<name>[\w-]+)\s*:\s*(?P<value>[^;]+);")

# Palette values that belonged to the old GitHub-dark look (and the even older
# per-page accents). None of them may survive on any HTML surface.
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
)

THEME_COLOR_META = '<meta name="theme-color" content="#161211">'


def _console_css() -> str:
    return CONSOLE_CSS.read_text(encoding="utf-8")


def _first_root_tokens(css: str) -> dict[str, str]:
    match = ROOT_BLOCK_RE.search(css)
    if match is None:
        raise AssertionError("console.css has no :root block")
    return {
        item.group("name"): item.group("value").strip()
        for item in TOKEN_RE.finditer(match.group("body"))
    }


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
        cls.tokens = _first_root_tokens(cls.css)

    def test_first_root_block_matches_page_theme(self) -> None:
        self.assertEqual(self.tokens, page_theme.THEME_TOKENS)
        # Pin insertion order too, not just dict equality: the standalone pages
        # emit the tokens in this exact order.
        self.assertEqual(list(self.tokens), list(page_theme.THEME_TOKENS))

    def test_key_material_roles_and_color_scheme(self) -> None:
        for needle in (
            "--md-primary: #a9bbd6;",
            "--md-on-primary: #17273b;",
            "--md-surface: #161211;",
            "--md-secondary-container: #54443b;",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.css)
        self.assertIn("color-scheme: dark", self.css)

    def test_single_primary_accent_definition(self) -> None:
        self.assertEqual(self.css.count("--md-primary:"), 1)

    def test_no_retired_palette_values(self) -> None:
        for value in RETIRED_VALUES:
            with self.subTest(value=value):
                self.assertNotIn(value, self.css)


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


class TestConsolePageShell(unittest.TestCase):
    def test_every_page_carries_theme_and_stylesheet(self) -> None:
        self.assertTrue(PAGES, "expected at least one console page")
        for name in PAGES:
            with self.subTest(page=name):
                html = render(name)
                self.assertIn(f'<body data-page="{name}">', html)
                self.assertIn('href="/static/console.css"', html)
                self.assertIn(THEME_COLOR_META, html)


class TestWebManifest(unittest.TestCase):
    def test_manifest_colors_match_the_theme(self) -> None:
        manifest = json.loads(WEB_MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(manifest["background_color"], "#161211")
        self.assertEqual(manifest["theme_color"], "#161211")


class TestStandaloneSurfaces(unittest.TestCase):
    def test_report_page_uses_theme(self) -> None:
        page = _render_report()
        self.assertEqual(page.count("@font-face"), 2)
        self.assertIn("--md-primary: #a9bbd6;", page)
        for value in RETIRED_VALUES:
            with self.subTest(value=value):
                self.assertNotIn(value, page)

    def test_access_page_uses_theme(self) -> None:
        page = approvals.access_page("Title", "<p>Body</p>", button="Approve")
        self.assertEqual(page.count("@font-face"), 2)
        self.assertIn("--md-primary: #a9bbd6;", page)
        for value in RETIRED_VALUES:
            with self.subTest(value=value):
                self.assertNotIn(value, page)


if __name__ == "__main__":
    unittest.main()
