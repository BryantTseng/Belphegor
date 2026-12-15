"""Guard the native board's always-on comment count badge.

The count is the *total* number of comments on a card (agent/bot replies
included), and it is rendered everywhere a card appears - tile, list row and
drawer tab - even when it is zero (monochrome comment icon + ``0`` /
``Comments (0)``).

The source assertions keep the contract visible; the bundle assertion mirrors
``tests/test_frontend_labels.py`` and fails until the integrator regenerates
``console/static/kanban``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_comment_count`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

TYPES = ROOT / "frontend" / "src" / "types.ts"
CARD_TILE = ROOT / "frontend" / "src" / "components" / "CardTile.tsx"
LIST_VIEW = ROOT / "frontend" / "src" / "components" / "ListView.tsx"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
BUNDLE_JS = ROOT / "console" / "static" / "kanban" / "app.js"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TestCommentCount(unittest.TestCase):
    def test_card_type_declares_comment_count(self) -> None:
        source = _read(TYPES)
        self.assertRegex(
            source,
            r"comment_count\?\s*:\s*number",
            "types.ts should expose the backend's total comment count",
        )

    def test_tile_and_list_render_an_always_on_badge(self) -> None:
        for path in (CARD_TILE, LIST_VIEW):
            source = _read(path)
            self.assertIn(
                "card.comment_count ?? 0",
                source,
                f"{path.name} should fall back to zero instead of hiding the badge",
            )
            self.assertIn(
                "<CommentIcon /> {commentCount}",
                source,
                f"{path.name} is missing the monochrome comment icon badge",
            )
            self.assertIn(
                'className="kb-card-meta"',
                source,
                f"{path.name} should reuse the card meta badge styling",
            )

    def test_drawer_comments_tab_label_includes_the_count(self) -> None:
        source = _read(CARD_DRAWER)
        # TABS stays a plain literal array so the drawer-default guard keeps
        # parsing it with its `const TABS[...] = [...]` regex.
        tabs = re.search(r"const TABS[^=]*=\s*\[(.*?)\];", source, re.S)
        self.assertIsNotNone(tabs, "could not locate the TABS array in CardDrawer.tsx")
        assert tabs is not None  # narrow the type for readers
        self.assertIn(
            '{ id: "comments", label: "Comments" }',
            tabs.group(1),
            "the comments tab should keep its plain `Comments` label in TABS",
        )
        self.assertIn(
            'item.id === "comments"',
            source,
            "the drawer should special-case the comments tab label",
        )
        self.assertIn(
            "${item.label} (",
            source,
            "the drawer tab label should render `Comments (<count>)`",
        )
        self.assertIn(
            "card?.comment_count",
            source,
            "the drawer count should read the backend's total",
        )

    def test_rebuilt_bundle_ships_the_badge_and_count(self) -> None:
        self.assertTrue(BUNDLE_JS.is_file(), f"missing built bundle {BUNDLE_JS}")
        bundle = _read(BUNDLE_JS)
        self.assertIn(
            "comment_count",
            bundle,
            "committed app.js does not read comment_count",
        )
        self.assertIn(
            '"Comments"',
            bundle,
            "committed app.js is missing the comments tab label",
        )
        self.assertIn(
            "kb-card-meta",
            bundle,
            "committed app.js is missing the card meta badge styling",
        )


if __name__ == "__main__":
    unittest.main()
