"""Guard native /kanban card tiles against fixed-height and truncation regressions."""

from __future__ import annotations

import re
import unittest

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"
CARD_TILE = ROOT / "frontend" / "src" / "components" / "CardTile.tsx"


def _rule_body(css: str, selector: str) -> str:
    match = re.search(rf"{re.escape(selector)}\s*\{{(?P<body>[^}}]*)\}}", css)
    if match is None:
        raise AssertionError(f"{selector} rule not found")
    return match.group("body")


def _normalized(body: str) -> str:
    return re.sub(r"\s+", "", body)


class TestAdaptiveCardSizing(unittest.TestCase):
    def test_label_container_does_not_clamp_height(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            body = _normalized(_rule_body(path.read_text(encoding="utf-8"), ".kb-card-labels"))
            self.assertNotIn("max-height", body, f"{path.name} still caps label height")
            self.assertNotIn("overflow:hidden", body, f"{path.name} still clips wrapped labels")

    def test_card_title_is_not_line_clamped(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            css = path.read_text(encoding="utf-8")
            self.assertNotIn("-webkit-line-clamp", css, f"{path.name} still clamps card titles")
            body = _normalized(_rule_body(css, ".kb-card-title"))
            self.assertIn("display:block", body, f"{path.name} title should be block-level")

    def test_card_tile_renders_every_visible_label(self) -> None:
        source = CARD_TILE.read_text(encoding="utf-8")
        self.assertNotIn("labels.slice(0, 4)", source, "card tile still caps labels at four")
        self.assertNotIn("labels.length > 4", source, "card tile still renders a +N counter")
        self.assertIn("labels.map((label) =>", source, "card tile should map all labels")

    def test_synthetic_labels_stay_filtered(self) -> None:
        source = CARD_TILE.read_text(encoding="utf-8")
        self.assertIn("/^(model|session|access):/i", source)


if __name__ == "__main__":
    unittest.main()
