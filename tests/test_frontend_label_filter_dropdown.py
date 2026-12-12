"""Guard the native board's custom dropdown over native ``<select>`` popups.

The native label filter (and every other board select) renders through the
shared ``SelectMenu`` component so the popup is themed HTML instead of the
OS-drawn ``<select>`` popup. These are source-only guards: they read the
TypeScript and stylesheet sources, so they pass before the integrator rebuilds
``console/static/kanban``. The committed bundle is asserted separately for the
menu markers, and those assertions only turn green after that rebuild.

Matches are normalized (comments, whitespace and quotes stripped) where the
minified bundle and the pretty-printed source must agree.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_label_filter_dropdown``
# and ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

COMPONENTS = ROOT / "frontend" / "src" / "components"
TOP_BAR = COMPONENTS / "TopBar.tsx"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
LIST_VIEW = COMPONENTS / "ListView.tsx"
NEW_CARD_MODAL = COMPONENTS / "NewCardModal.tsx"
SELECT_MENU = COMPONENTS / "SelectMenu.tsx"
SELECT_MENU_UTIL = ROOT / "frontend" / "src" / "selectMenu.ts"
MATERIAL3_CSS = ROOT / "frontend" / "src" / "styles" / "material3.css"
BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_JS = ROOT / "console" / "static" / "kanban" / "app.js"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"

# Import paths count too, so these are deliberate lower bounds, not exact uses.
MIN_SELECT_MENU_REFERENCES = {
    TOP_BAR: 1,
    CARD_DRAWER: 2,
    LIST_VIEW: 1,
    NEW_CARD_MODAL: 1,
}

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _normalized(text: str) -> str:
    """Drop comments, whitespace and quotes so source and bundle compare."""
    text = _COMMENT_RE.sub("", text)
    return re.sub(r"\s+", "", text).replace('"', "").replace("'", "")


class TestLabelFilterUsesSelectMenu(unittest.TestCase):
    """The top bar label filter is the shared custom menu, not a native select."""

    def setUp(self) -> None:
        self.source = _read(TOP_BAR)

    def test_no_native_select_or_option_elements(self) -> None:
        self.assertNotIn("<select", self.source, "TopBar.tsx must not use a native <select>")
        self.assertNotIn("<option", self.source, "TopBar.tsx must not use native <option>")

    def test_imports_select_menu(self) -> None:
        self.assertIn(
            'from "./SelectMenu"',
            self.source,
            "TopBar.tsx must import the shared SelectMenu component",
        )

    def test_label_filter_is_the_custom_menu(self) -> None:
        self.assertIn("<SelectMenu", self.source, "label filter must render <SelectMenu>")
        self.assertIn(
            'ariaLabel="Filter by label"',
            self.source,
            "the label filter menu keeps its accessible name",
        )
        self.assertIn(
            'className="kb-filter-menu"',
            self.source,
            "the label filter menu keeps its kb-filter-menu class",
        )


class TestSelectMenuComponent(unittest.TestCase):
    """The shared menu implements a real listbox with keyboard navigation."""

    def setUp(self) -> None:
        self.source = _read(SELECT_MENU)

    def test_component_file_exists(self) -> None:
        self.assertTrue(SELECT_MENU.is_file(), f"missing {SELECT_MENU}")

    def test_renders_a_listbox(self) -> None:
        self.assertIn('role="listbox"', self.source)
        self.assertIn("aria-haspopup", self.source)

    def test_keyboard_navigation_is_wired(self) -> None:
        for key in ("Escape", "ArrowDown", "ArrowUp", "Enter"):
            self.assertIn(key, self.source, f"SelectMenu.tsx must handle {key}")

    def test_tracks_the_active_option(self) -> None:
        self.assertIn("aria-activedescendant", self.source)
        self.assertIn("data-active", self.source)

    def test_trigger_is_a_labeled_combobox(self) -> None:
        self.assertIn('role="combobox"', self.source)
        self.assertIn(
            "aria-label={ariaLabel}",
            self.source,
            "the trigger must take its accessible name from ariaLabel",
        )

    def test_trigger_owns_the_active_descendant(self) -> None:
        trigger = re.search(r"<button\b[^>]*>", self.source)
        popup = re.search(r"<ul\b[^>]*>", self.source)
        self.assertIsNotNone(trigger, "SelectMenu.tsx must render a trigger button")
        self.assertIsNotNone(popup, "SelectMenu.tsx must render the listbox popup")
        assert trigger is not None and popup is not None  # narrowing for type checkers
        self.assertIn(
            "aria-activedescendant",
            trigger.group(0),
            "the focused combobox trigger must own aria-activedescendant",
        )
        self.assertNotIn(
            "aria-activedescendant",
            popup.group(0),
            "the popup listbox must not own aria-activedescendant",
        )

    def test_skips_noop_selection(self) -> None:
        self.assertRegex(
            self.source,
            r"option\.id\s*!==\s*value",
            "choose() must skip onChange when the picked option is already selected",
        )

    def test_uses_the_shared_popup_class(self) -> None:
        self.assertIn("kb-menu-popup", self.source)


class TestSelectMenuHelpers(unittest.TestCase):
    """Pure helpers keep the index math testable outside the component."""

    def setUp(self) -> None:
        self.source = _read(SELECT_MENU_UTIL)

    def test_helper_file_exists(self) -> None:
        self.assertTrue(SELECT_MENU_UTIL.is_file(), f"missing {SELECT_MENU_UTIL}")

    def test_exports_the_index_helpers(self) -> None:
        for name in ("selectedOptionIndex", "moveActiveIndex", "typeaheadIndex"):
            self.assertRegex(
                self.source,
                rf"export\s+function\s+{name}\b",
                f"selectMenu.ts must export {name}",
            )


class TestNoNativeBoardSelects(unittest.TestCase):
    """Every remaining board select dropped its native popup markup."""

    def test_no_native_selects_outside_the_top_bar(self) -> None:
        for path in (CARD_DRAWER, LIST_VIEW, NEW_CARD_MODAL):
            source = _read(path)
            self.assertNotIn("<select", source, f"{path.name} must not use a native <select>")
            self.assertNotIn("<option", source, f"{path.name} must not use native <option>")

    def test_all_board_selects_reference_the_shared_menu(self) -> None:
        for path, minimum in MIN_SELECT_MENU_REFERENCES.items():
            source = _read(path)
            self.assertGreaterEqual(
                source.count("SelectMenu"),
                minimum,
                f"{path.name} must use the shared SelectMenu (>= {minimum} references)",
            )


class TestMaterial3DropsNativeSelectBaseline(unittest.TestCase):
    """Material 3 no longer leans on the experimental ``base-select`` popup."""

    def test_no_base_select_marker(self) -> None:
        css = _read(MATERIAL3_CSS)
        self.assertNotIn("base-select", css)
        self.assertNotIn(
            "@supports (appearance: base-select)",
            css,
            "the native base-select @supports block must be removed",
        )


class TestBoardMenuStyles(unittest.TestCase):
    """The dropdown surface classes live in the board stylesheet."""

    def test_menu_classes_are_styled(self) -> None:
        css = _read(BOARD_CSS)
        for selector in (".kb-menu-popup", ".kb-menu-trigger", ".kb-menu-option"):
            self.assertIn(selector, css, f"board.css must style {selector}")


class TestCommittedDropdownBundle(unittest.TestCase):
    """Bundle freshness guard: only true after the integrator runs ``npm run build``."""

    def test_bundle_ships_the_custom_menu(self) -> None:
        self.assertTrue(
            BUNDLE_JS.is_file(),
            f"{BUNDLE_JS} is missing; the integrator must rebuild the bundle",
        )
        self.assertTrue(
            BUNDLE_CSS.is_file(),
            f"{BUNDLE_CSS} is missing; the integrator must rebuild the bundle",
        )
        bundle_js = _read(BUNDLE_JS)
        self.assertIn(
            "kb-menu-popup",
            bundle_js,
            "committed app.js predates the custom dropdown; "
            "the integrator rebuild is pending",
        )
        self.assertIn(
            "Filter by label",
            bundle_js,
            "committed app.js predates the label filter menu",
        )
        self.assertIn(
            ".kb-menu-popup",
            _normalized(_read(BUNDLE_CSS)),
            "committed app.css predates the custom dropdown styles; "
            "the integrator rebuild is pending",
        )


if __name__ == "__main__":
    unittest.main()
