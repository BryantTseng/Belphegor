"""Source-only guard for the native card tile's description block.

The description is shown on the bottom of each card tile *and* remains
viewable/editable in the drawer's Details tab. Intentionally inspects the
frontend source (not the rebuilt bundle), so it passes before the integrator
regenerates ``console/static/kanban``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_tile_description`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

CARD_TILE = ROOT / "frontend" / "src" / "components" / "CardTile.tsx"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"


class TestTileDescription(unittest.TestCase):
    def test_tile_derives_description_from_card(self) -> None:
        source = CARD_TILE.read_text(encoding="utf-8")
        self.assertIn("cardDescriptionText(card.description)", source)

    def test_tile_description_renders_above_the_footer(self) -> None:
        source = CARD_TILE.read_text(encoding="utf-8")
        self.assertIn('<p className="kb-card-description"', source)
        self.assertLess(
            source.index("kb-card-description"),
            source.index("kb-card-foot"),
            "the description block must come before the label/metric footer",
        )

    def test_drawer_details_tab_edits_the_description(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("<h3>Description</h3>", source)
        self.assertIn("kb-description-editor", source)
        self.assertIn("onEdit", source)

    def test_board_css_styles_the_tile_description(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        self.assertIn(".kb-card-description", css)

    def test_board_css_does_not_clamp_the_tile_description(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        match = re.search(r"\.kb-card-description\s*\{([^}]*)\}", css)
        self.assertIsNotNone(match, ".kb-card-description rule must exist")
        assert match is not None  # narrow the type for mypy/readers
        body = match.group(1).lower()
        self.assertNotIn("-webkit-line-clamp", body)
        self.assertNotIn("max-height", body)
        self.assertNotRegex(body, r"overflow\s*:\s*hidden")


if __name__ == "__main__":
    unittest.main()
