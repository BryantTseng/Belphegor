"""Guard the native board's dependency ("blocked by") surface.

Source-only guards read the TypeScript and stylesheet sources, so they pass
before the integrator rebuilds ``console/static/kanban``. The committed bundle
is asserted separately for the same markers, and those assertions only turn
green after that rebuild.

Matches are normalized (comments, whitespace and quotes stripped) where the
minified bundle and the pretty-printed source must agree.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_dependency_chip``
# and ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

SRC = ROOT / "frontend" / "src"
CARD_DRAWER = SRC / "CardDrawer.tsx"
CARD_TILE = SRC / "components" / "CardTile.tsx"
BOARD_PAGE = SRC / "BoardPage.tsx"
BOARD_CSS = SRC / "styles" / "board.css"
BUNDLE_JS = ROOT / "console" / "static" / "kanban" / "app.js"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _normalized(text: str) -> str:
    """Drop comments, whitespace and quotes so source and bundle compare."""
    text = _COMMENT_RE.sub("", text)
    return re.sub(r"\s+", "", text).replace('"', "").replace("'", "")


class TestCardTileBlockedBadge(unittest.TestCase):
    """A card with open blockers shows a ⛔ badge in its footer."""

    def setUp(self) -> None:
        self.source = _read(CARD_TILE)

    def test_badge_renders_for_open_blockers(self) -> None:
        self.assertIn("⛔", self.source, "CardTile.tsx must render the ⛔ blocked badge")
        self.assertIn("blocked_by", self.source, "the badge reads card.blocked_by")
        self.assertIn("kb-card-blocked", self.source)

    def test_badge_names_the_blockers_for_screen_readers(self) -> None:
        self.assertIn("aria-label={`Blocked by ${firstBlocker.title}", self.source)

    def test_style_lives_in_board_css(self) -> None:
        self.assertIn(".kb-card-blocked", _read(BOARD_CSS))


class TestDrawerDependenciesSection(unittest.TestCase):
    """The drawer lists both directions and can add a blocker."""

    def setUp(self) -> None:
        self.source = _read(CARD_DRAWER)

    def test_dependencies_section_exists(self) -> None:
        for marker in ("<h3>Dependencies</h3>", "Blocked by", "Blocks"):
            self.assertIn(marker, self.source, f"CardDrawer.tsx must show {marker!r}")
        self.assertIn("kb-deps", self.source)
        self.assertIn(".kb-deps", _read(BOARD_CSS))

    def test_add_picker_uses_the_shared_select_menu(self) -> None:
        self.assertIn("Add a blocker", self.source)
        self.assertRegex(
            self.source,
            r"<SelectMenu[^>]*className=\"kb-dep-picker\"",
            "the add picker must render through the shared SelectMenu",
        )
        self.assertIn("onLinkChange(card.id, blockerId, action)", self.source)
        self.assertIn('updateDependency(id, "add")', self.source)

    def test_picker_excludes_self_and_existing_links(self) -> None:
        self.assertIn("linkedIds", self.source)
        self.assertRegex(
            self.source,
            r"linkedIds\.has\(item\.id\)",
            "the picker must filter out this card and cards already linked",
        )

    def test_board_page_passes_the_card_list(self) -> None:
        source = _read(BOARD_PAGE)
        self.assertIn(
            "cards={board?.cards ?? []}",
            source,
            "BoardPage.tsx must hand the board cards to the drawer",
        )


class TestCommittedDependencyBundle(unittest.TestCase):
    """Bundle freshness guard: only true after the integrator runs ``npm run build``."""

    def test_bundle_ships_the_dependency_surface(self) -> None:
        self.assertTrue(
            BUNDLE_JS.is_file(),
            f"{BUNDLE_JS} is missing; the integrator must rebuild the bundle",
        )
        self.assertTrue(
            BUNDLE_CSS.is_file(),
            f"{BUNDLE_CSS} is missing; the integrator must rebuild the bundle",
        )
        bundle_js = _read(BUNDLE_JS)
        for marker in ("⛔", "Dependencies", "Blocked by", "Add a blocker"):
            self.assertIn(
                marker,
                bundle_js,
                f"committed app.js predates the {marker!r} dependency marker; "
                "the integrator rebuild is pending",
            )
        bundle_css = _normalized(_read(BUNDLE_CSS))
        for selector in (".kb-card-blocked", ".kb-deps", ".kb-dep-picker"):
            self.assertIn(
                selector,
                bundle_css,
                f"committed app.css predates {selector}; the integrator rebuild is pending",
            )


if __name__ == "__main__":
    unittest.main()
