"""Guard native /kanban card tiles against fixed-height and truncation regressions."""

from __future__ import annotations

import re
import unittest

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"
BUNDLE_JS = ROOT / "console" / "static" / "kanban" / "app.js"
CARD_TILE = ROOT / "frontend" / "src" / "components" / "CardTile.tsx"
LIST_VIEW = ROOT / "frontend" / "src" / "components" / "ListView.tsx"

# `var(--kb-live)` / `var(--green)` in source; minifiers may inline a green literal.
GREEN = re.compile(
    r"var\(--(?:kb-live|green)\)|#3fb9(?:50|58)|rgba?\(\s*63\s*,\s*185\s*,\s*80"
)


def _rule_body(css: str, selector: str) -> str:
    match = re.search(rf"{re.escape(selector)}\s*\{{(?P<body>[^}}]*)\}}", css)
    if match is None:
        raise AssertionError(f"{selector} rule not found")
    return match.group("body")


def _normalized(body: str) -> str:
    return re.sub(r"\s+", "", body)


def _balanced_body(css: str, opening: str) -> str:
    """Return the body of a brace block whose opening text is `opening`."""
    match = re.search(opening, css)
    if match is None:
        raise AssertionError(f"{opening} block not found")
    start = css.index("{", match.end() - 1) + 1
    depth = 1
    for index in range(start, len(css)):
        char = css[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return css[start:index]
    raise AssertionError(f"{opening} block is unterminated")


def _live_ring_body(css: str) -> str:
    """Body of `.kb-card-active::after` / `.kb-card-active:after`."""
    return _balanced_body(css, r"\.kb-card-active::?after\s*\{")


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


class TestLiveCardRing(unittest.TestCase):
    """The running card needs a full-card pulse that leaves the stage rail alone."""

    def _assert_ring_body(self, body: str, label: str) -> None:
        message = f"{label}: missing full-card live ring"
        self.assertTrue(GREEN.search(body), message)
        self.assertRegex(body, r"0\s+0\s+0\s+2px", message)
        self.assertRegex(body, r"pointer-events\s*:\s*none", message)
        self.assertRegex(body, r"opacity\s*:\s*var\(--kb-ring-alpha", message)

    def test_source_has_full_card_ring(self) -> None:
        self._assert_ring_body(
            _live_ring_body(BOARD_CSS.read_text(encoding="utf-8")), BOARD_CSS.name
        )

    def test_ring_alpha_property_is_registered(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        body = _balanced_body(css, r"@property\s+--kb-ring-alpha\s*\{")
        compact = _normalized(body)
        self.assertIn('syntax:"<number>"', compact)
        self.assertIn("initial-value:1", compact)
        self.assertIn("inherits:true", compact)

    def test_blink_animates_only_the_ring_alpha(self) -> None:
        body = _balanced_body(
            BOARD_CSS.read_text(encoding="utf-8"), r"@keyframes\s+kb-card-blink\s*\{"
        )
        self.assertIn("--kb-ring-alpha", body)
        # Animating these erased the stage tint and the inset stage rail.
        self.assertNotIn("box-shadow", body)
        self.assertNotIn("border-color", body)

    def test_reduced_motion_stops_the_card_blink(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        match = re.search(
            r"\.kb-board\s+\.kb-card-active[^{}]*\{[^}]*animation\s*:\s*none", css
        )
        self.assertIsNotNone(match, "reduced motion must stop .kb-card-active animation")

    def test_source_cards_render_a_live_pill(self) -> None:
        tile = CARD_TILE.read_text(encoding="utf-8")
        self.assertIn("kb-live-pill", tile)
        self.assertIn("kb-spinner", tile)
        self.assertIn("activeFlag.text", tile)
        self.assertIn("kb-live-pill", LIST_VIEW.read_text(encoding="utf-8"))

    def test_bundle_keeps_the_full_card_ring(self) -> None:
        css = BUNDLE_CSS.read_text(encoding="utf-8")
        self._assert_ring_body(_live_ring_body(css), BUNDLE_CSS.name)
        self.assertIn("--kb-ring-alpha", css)
        self.assertIn("--kb-live", css)

    def test_bundle_registers_the_ring_alpha_property(self) -> None:
        css = BUNDLE_CSS.read_text(encoding="utf-8")
        body = _balanced_body(css, r"@property\s+--kb-ring-alpha\s*\{")
        compact = _normalized(body)
        self.assertIn("initial-value:1", compact)
        self.assertIn("inherits:true", compact)

    def test_bundle_blink_does_not_touch_box_shadow(self) -> None:
        body = _balanced_body(
            BUNDLE_CSS.read_text(encoding="utf-8"), r"@keyframes\s+kb-card-blink\s*\{"
        )
        self.assertIn("--kb-ring-alpha", body)
        self.assertNotIn("box-shadow", body)

    def test_bundle_keeps_the_live_pill_markup(self) -> None:
        js = BUNDLE_JS.read_text(encoding="utf-8")
        self.assertIn("kb-live-pill", js)
        self.assertIn("kb-spinner", js)


if __name__ == "__main__":
    unittest.main()
