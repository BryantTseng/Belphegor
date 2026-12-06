"""Guard the frontend label palette against the canonical board color allowlist."""

from __future__ import annotations

import re
import unittest

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers.common import HEX_TO_PLANKA_COLOR

UTILS_TS = ROOT / "frontend" / "src" / "utils.ts"
BUNDLE_JS = ROOT / "console" / "static" / "kanban" / "app.js"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"

# Canonical Planka v2 Label.COLORS (42 entries, order preserved).
CANONICAL = (
    "muddy-grey",
    "autumn-leafs",
    "morning-sky",
    "antique-blue",
    "egg-yellow",
    "desert-sand",
    "dark-granite",
    "fresh-salad",
    "lagoon-blue",
    "midnight-blue",
    "light-orange",
    "pumpkin-orange",
    "light-concrete",
    "sunny-grass",
    "navy-blue",
    "lilac-eyes",
    "apricot-red",
    "orange-peel",
    "silver-glint",
    "bright-moss",
    "deep-ocean",
    "summer-sky",
    "berry-red",
    "light-cocoa",
    "grey-stone",
    "tank-green",
    "coral-green",
    "sugar-plum",
    "pink-tulip",
    "shady-rust",
    "wet-rock",
    "wet-moss",
    "turquoise-sea",
    "lavender-fields",
    "piggy-red",
    "light-mud",
    "gun-metal",
    "modern-green",
    "french-coast",
    "sweet-lilac",
    "red-burgundy",
    "pirate-gold",
)

# Boards created with the old 16-color table still reference these names.
LEGACY_ALIASES = frozenset({"gunmetal", "tiny-red", "sunny-yellow", "soft-blue"})

ENTRY_RE = re.compile(r'"([a-z-]+)"\s*:\s*"(#[0-9a-fA-F]{6})"')


def parse_palette() -> dict[str, str]:
    """Extract the `BOARD_LABEL_COLORS` object literal from `utils.ts`."""
    source = UTILS_TS.read_text(encoding="utf-8")
    match = re.search(r"BOARD_LABEL_COLORS[^=]*=\s*\{(?P<body>.*?)\n\};", source, re.DOTALL)
    if match is None:
        raise AssertionError("BOARD_LABEL_COLORS declaration not found in utils.ts")
    return dict(ENTRY_RE.findall(match.group("body")))


class TestFrontendLabelPalette(unittest.TestCase):
    def setUp(self):
        self.palette = parse_palette()

    def test_canonical_names_are_present(self):
        missing = [name for name in CANONICAL if name not in self.palette]
        self.assertEqual(missing, [], f"missing canonical Planka colors: {missing}")
        self.assertEqual(len(CANONICAL), 42)

    def test_extra_keys_are_only_legacy_aliases(self):
        extras = set(self.palette) - set(CANONICAL)
        self.assertEqual(extras, set(LEGACY_ALIASES))

    def test_every_value_is_lowercase_hex(self):
        for name, value in self.palette.items():
            self.assertRegex(value, r"^#[0-9a-f]{6}$", f"{name} has invalid hex {value!r}")

    def test_provider_hex_map_values_are_in_palette(self):
        for hex_code, color in HEX_TO_PLANKA_COLOR.items():
            self.assertIn(
                color,
                self.palette,
                f"provider maps #{hex_code} to {color!r}, not in the frontend palette",
            )

    def test_committed_bundle_is_not_stale(self):
        self.assertTrue(BUNDLE_JS.is_file(), f"missing built bundle {BUNDLE_JS}")
        self.assertTrue(BUNDLE_CSS.is_file(), f"missing built stylesheet {BUNDLE_CSS}")
        bundle_js = BUNDLE_JS.read_text(encoding="utf-8").lower()
        missing = [hex_code for hex_code in self.palette.values() if hex_code not in bundle_js]
        self.assertEqual(missing, [], f"committed app.js is missing palette colors: {missing}")
        bundle_css = BUNDLE_CSS.read_text(encoding="utf-8")
        self.assertIn("kb-chip-swatch", bundle_css)

        # The new-card label picker shipped after the palette work; without this
        # marker the committed bundle is a pre-feature build and must be rebuilt.
        self.assertIn(
            "kb-label-picker",
            bundle_css,
            "committed app.css is missing the new-card label picker styles",
        )
        self.assertIn(
            "starts an agent run",
            bundle_js,
            "committed app.js is missing the label picker trigger hint",
        )


if __name__ == "__main__":
    unittest.main()
