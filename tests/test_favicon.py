"""Favicon and app-icon coverage for every HTML surface and static asset.

The console, the standalone report page, and the signed access pages must all
advertise the same icon set, the icon files themselves must be valid (parsable
SVG, multi-size ICO, correctly sized PNGs), and browsers probing the root-level
aliases (``/favicon.ico`` and friends) must get the real bytes back. Everything
here is stdlib-only and offline.
"""

from __future__ import annotations

import json
import os
import re
import struct
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

import console  # noqa: E402
from belphegor import approvals  # noqa: E402
from console.assets import resolve_static  # noqa: E402
from report import render_report_page  # noqa: E402

# Imported so the page list and the in-memory HTTP harness stay single-sourced.
try:  # `python3 -m unittest tests.test_favicon`
    from tests.test_console import PAGES
    from tests.test_console_routes import _get
except ImportError:  # `python3 -m unittest discover -s tests` imports tests top-level
    from test_console import PAGES
    from test_console_routes import _get

ICON_LINKS = (
    '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">',
    '<link rel="icon" href="/static/favicon.ico" sizes="any">',
    '<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">',
    '<link rel="manifest" href="/static/site.webmanifest">',
)
THEME_COLOR_META = '<meta name="theme-color" content="#D8D1C3">'

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_size(data: bytes) -> tuple[int, int]:
    """Return ``(width, height)`` from a PNG's IHDR chunk."""
    if not data.startswith(PNG_SIGNATURE):
        raise AssertionError("not a PNG file")
    return struct.unpack(">II", data[16:24])


def _ico_sizes(data: bytes) -> list[tuple[int, int]]:
    """Return the ``(width, height)`` pairs listed in an ICO directory."""
    if not data.startswith(b"\x00\x00\x01\x00"):
        raise AssertionError("not an ICO file")
    count = struct.unpack("<H", data[4:6])[0]
    sizes = []
    for index in range(count):
        entry = 6 + index * 16
        width, height = data[entry], data[entry + 1]
        # A stored 0 means 256 pixels in the ICO directory format.
        sizes.append((width or 256, height or 256))
    return sizes


def _relative_luminance(hex_color: str) -> float:
    """Return WCAG relative luminance (0.0 black .. 1.0 white) for ``#rrggbb``."""
    value = hex_color.lstrip("#")
    if len(value) != 6:
        raise AssertionError(f"expected a #rrggbb color, got {hex_color!r}")

    def linearize(channel: float) -> float:
        # sRGB transfer function, per WCAG 2.x relative luminance.
        if channel <= 0.04045:
            return channel / 12.92
        return ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (
        linearize(int(value[index : index + 2], 16) / 255.0) for index in (0, 2, 4)
    )
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _gradient_stop_colors(svg: str) -> list[str]:
    """Return the ``#rrggbb`` gradient stop colors of an SVG, in document order."""
    return re.findall(r'stop-color="(#[0-9a-fA-F]{6})"', svg)


class TestDocumentIconLinks(unittest.TestCase):
    """Every rendered HTML document links the full icon set and theme color."""

    def test_every_console_page_links_every_icon(self):
        for name in PAGES:
            with self.subTest(page=name):
                html = console.render(name)
                head = html.split("</head>", 1)[0]
                for link in ICON_LINKS:
                    self.assertIn(link, head)
                self.assertIn(THEME_COLOR_META, head)

    def test_report_page_links_every_icon(self):
        html = render_report_page(
            {
                "task_id": "icon-1",
                "title": "Icon report",
                "status": "DONE",
                "raw_markdown": "## TL;DR\nAll good.\n",
            },
            card_url="http://localhost/cards/icon-1",
            still_open=False,
        )
        head = html.split("</head>", 1)[0]
        for link in ICON_LINKS:
            self.assertIn(link, head)
        self.assertIn(THEME_COLOR_META, head)

    def test_access_page_links_every_icon(self):
        html = approvals.access_page("Title", "<p>Body</p>", button="Approve")
        for link in ICON_LINKS:
            self.assertIn(link, html)
        self.assertIn(THEME_COLOR_META, html)


class TestIconContentTypes(unittest.TestCase):
    """The static resolver reports the MIME types browsers expect."""

    def test_svg_is_text(self):
        status, content_type, content = resolve_static("/static/favicon.svg")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "image/svg+xml")
        self.assertIsInstance(content, str)
        self.assertIn("<svg", content)

    def test_ico_is_binary(self):
        status, content_type, content = resolve_static("/static/favicon.ico")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "image/x-icon")
        self.assertIsInstance(content, bytes)
        self.assertTrue(content)

    def test_png_is_binary(self):
        status, content_type, content = resolve_static("/static/apple-touch-icon.png")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "image/png")
        self.assertIsInstance(content, bytes)
        self.assertTrue(content)

    def test_webmanifest_is_manifest_json(self):
        status, content_type, content = resolve_static("/static/site.webmanifest")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "application/manifest+json")
        self.assertTrue(content)


class TestIconAssets(unittest.TestCase):
    """The committed icon files are structurally valid and self-contained."""

    def test_svg_is_a_valid_standalone_graphic(self):
        status, _content_type, svg = resolve_static("/static/favicon.svg")
        self.assertEqual(status, 200)
        self.assertIsInstance(svg, str)

        root = ET.fromstring(svg)
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertEqual(root.get("viewBox"), "0 0 64 64")

        lower = svg.lower()
        self.assertNotIn("<script", lower)
        self.assertNotIn("javascript:", lower)
        # The only permitted absolute URL is the SVG namespace declaration.
        without_xmlns = re.sub(r'xmlns="[^"]*"', "", lower)
        self.assertNotIn("http", without_xmlns)

        # Branding details the icon generator keeps in sync with the raster sizes.
        # The tile is a dark demon-red gradient behind a white horned demon head.
        self.assertIn("<title>Belphegor</title>", svg)
        self.assertIn('stop-color="#1a0606"', svg)
        self.assertIn('stop-color="#7f1d1d"', svg)
        self.assertIn('stroke="#ffffff"', svg)

        # The retired blue tile and navy mouth must be gone for good.
        for retired in ("#1f6feb", "#58a6ff", "#0b2545"):
            with self.subTest(retired=retired):
                self.assertNotIn(retired, lower)

    def test_tile_gradient_is_visibly_dark(self):
        status, _content_type, svg = resolve_static("/static/favicon.svg")
        self.assertEqual(status, 200)
        self.assertIsInstance(svg, str)

        stops = _gradient_stop_colors(svg)
        self.assertEqual(len(stops), 2, f"expected two gradient stops, got {stops}")
        start = _relative_luminance(stops[0])
        end = _relative_luminance(stops[1])

        # WCAG relative luminance runs 0.0 (black) to 1.0 (white). A dark demon-red
        # tile has to stay under 0.12 at its start and 0.06 at its end so the white
        # horned glyph keeps strong contrast at both gradient extremes.
        self.assertLess(
            start, 0.12, f"start stop {stops[0]} is not dark enough: {start:.4f}"
        )
        self.assertLess(
            end, 0.06, f"end stop {stops[1]} is not dark enough: {end:.4f}"
        )

    def test_ico_contains_three_square_sizes(self):
        status, _content_type, ico = resolve_static("/static/favicon.ico")
        self.assertEqual(status, 200)
        self.assertIsInstance(ico, bytes)
        self.assertTrue(ico.startswith(b"\x00\x00\x01\x00"))
        self.assertEqual(struct.unpack("<H", ico[4:6])[0], 3)
        sizes = _ico_sizes(ico)
        self.assertEqual(set(sizes), {(16, 16), (32, 32), (48, 48)})

    def test_pngs_have_expected_dimensions(self):
        expected = {
            "apple-touch-icon.png": 180,
            "icons/icon-192.png": 192,
            "icons/icon-512.png": 512,
            "icons/icon-maskable-512.png": 512,
        }
        for name, dimension in expected.items():
            with self.subTest(asset=name):
                status, content_type, data = resolve_static(f"/static/{name}")
                self.assertEqual(status, 200)
                self.assertEqual(content_type, "image/png")
                self.assertIsInstance(data, bytes)
                self.assertEqual(_png_size(data), (dimension, dimension))

    def test_manifest_icons_all_resolve_and_match_declared_sizes(self):
        status, _content_type, content = resolve_static("/static/site.webmanifest")
        self.assertEqual(status, 200)
        manifest = json.loads(content)
        self.assertEqual(manifest.get("start_url"), "/kanban")

        icons = manifest.get("icons") or []
        self.assertTrue(icons)
        maskable = False
        for icon in icons:
            src = icon.get("src", "")
            self.assertTrue(src.startswith("/static/"), src)
            with self.subTest(icon=src):
                status, content_type, data = resolve_static(src)
                self.assertEqual(status, 200)
                self.assertEqual(content_type, "image/png")
                width, height = (
                    int(part) for part in icon.get("sizes", "").lower().split("x")
                )
                self.assertEqual(_png_size(data), (width, height))
            if "maskable" in str(icon.get("purpose", "")).split():
                maskable = True
        self.assertTrue(maskable, "manifest needs at least one maskable icon")


class TestRootIconAliases(unittest.TestCase):
    """Browsers probe root-level icon paths; the server aliases them to /static."""

    CASES = (
        ("/favicon.ico", "image/x-icon"),
        ("/favicon.svg", "image/svg+xml"),
        ("/apple-touch-icon.png", "image/png"),
        ("/site.webmanifest", "application/manifest+json"),
    )

    def test_root_aliases_are_served(self):
        for path, expected_type in self.CASES:
            with self.subTest(path=path):
                handler = _get(path)
                self.assertEqual(handler.status, 200)
                self.assertEqual(handler.response_headers.get("Content-Type"), expected_type)
                self.assertTrue(handler.raw_body())

    def test_root_favicon_matches_static_favicon(self):
        root = _get("/favicon.ico")
        static = _get("/static/favicon.ico")
        self.assertEqual(root.status, 200)
        self.assertEqual(static.status, 200)
        self.assertEqual(root.raw_body(), static.raw_body())


if __name__ == "__main__":
    unittest.main()
