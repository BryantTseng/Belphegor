"""Source-only guard for the native card tile composition.

The tile reads top-to-bottom as: title head -> live/queued state row ->
description -> tag labels -> metric footer. This pins that order, the single
card index, and the monochrome metadata icons so the calm card composition
cannot regress before the integrator regenerates ``console/static/kanban``.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_card_composition`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

CARD_TILE = ROOT / "frontend" / "src" / "components" / "CardTile.tsx"
LIST_VIEW = ROOT / "frontend" / "src" / "components" / "ListView.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TestCardComposition(unittest.TestCase):
    def test_blocks_render_head_state_description_labels_foot(self) -> None:
        source = _read(CARD_TILE)
        head = source.index("kb-card-head")
        labels = source.index("kb-card-labels")
        foot = source.index("kb-card-foot")
        description = source.index("kb-card-description")
        self.assertLess(head, labels, "labels must follow the title head")
        self.assertLess(labels, foot, "labels must precede the metric footer")
        self.assertLess(description, foot, "the description must precede the footer")

    def test_card_index_renders_once_per_state(self) -> None:
        source = _read(CARD_TILE)
        self.assertEqual(
            source.count("kb-card-index"),
            3,
            "expected one index in the collapsed row, state row and footer",
        )
        self.assertIn(
            "!(active || queued)",
            source,
            "the footer index must be guarded so active/queued cards show it once",
        )

    def test_no_emoji_metadata_glyphs(self) -> None:
        for path in (CARD_TILE, LIST_VIEW):
            source = _read(path)
            self.assertNotIn("💬", source, f"{path.name} should use the SVG comment icon")
            self.assertNotIn("☑", source, f"{path.name} should use the SVG checklist icon")

    def test_monochrome_metadata_icons_are_used(self) -> None:
        tile = _read(CARD_TILE)
        listing = _read(LIST_VIEW)
        for icon in ("<CommentIcon />", "<ChecklistIcon />"):
            self.assertIn(icon, tile, f"CardTile.tsx is missing {icon}")
            self.assertIn(icon, listing, f"ListView.tsx is missing {icon}")
        self.assertIn("<PaperclipIcon />", tile, "CardTile.tsx is missing the paperclip icon")

    def test_labels_stay_tag_chips(self) -> None:
        source = _read(CARD_TILE)
        self.assertIn("labels.map((label) =>", source)
        self.assertIn('variant="tag"', source)


if __name__ == "__main__":
    unittest.main()
