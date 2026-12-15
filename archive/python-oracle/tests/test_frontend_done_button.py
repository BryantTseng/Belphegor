"""Source-only guard for the drawer's green **✓ Done** action.

The native board's card drawer header offers a green **✓ Done** button that
moves the card to the board's Done column without an agent turn, a bridge
comment, or a backend change. The action is hidden when the card is already in
Done (or the board has no Done column) and disabled while a turn or audit is
live or a run is queued.

Intentionally inspects the frontend source, not the rebuilt bundle, so most of
it passes before the integrator regenerates ``console/static/kanban``. The one
bundle assertion is the delivery guard: the shipped CSS must carry the new
button style after the rebuild.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SRC = ROOT / "frontend" / "src"
CARD_DONE = SRC / "cardDone.ts"
CARD_DRAWER = SRC / "CardDrawer.tsx"
BOARD_CSS = SRC / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"

DONE_BUTTON_LABEL = "✓ Done"
DONE_BUTTON_ARIA = 'aria-label="Move card to Done"'
DELETE_BUTTON_ARIA = 'aria-label="Delete card"'
DONE_ON_CLICK = "onMove(card.id, doneTarget.column.id)"

AUDIT_REASON = "Wait for the audit to finish"
QUEUED_REASON = "Wait for the queued run to start or stop it first"
LIVE_REASON = "Stop the running turn first"


def _compact(text: str) -> str:
    """Collapse all whitespace so compact (prettier-cleaned) CSS still matches."""
    return re.sub(r"\s+", "", text)


def _rule_bodies(css: str, selector: str) -> list[str]:
    """Bodies of every rule whose selector list contains ``selector`` exactly.

    Comments are stripped and the CSS compacted first, so a rule written as
    ``.kb-board .kb-btn.kb-btn-success {`` matches the selector
    ``.kb-board.kb-btn.kb-btn-success``. Nested blocks (``@media``) are handled
    by matching the text between braces rather than assuming a flat file.
    """
    compact = _compact(re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL))
    bodies: list[str] = []
    for match in re.finditer(r"([^{}]+)\{", compact):
        parts = {part for part in match.group(1).split(",")}
        if selector not in parts:
            continue
        start = match.end()
        depth = 1
        for index in range(start, len(compact)):
            char = compact[index]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    bodies.append(compact[start:index])
                    break
    return bodies


class TestCardDoneModule(unittest.TestCase):
    """The React-free helper that resolves the target column and the guards."""

    def test_module_exists_and_exports_the_helpers(self) -> None:
        self.assertTrue(CARD_DONE.is_file(), f"{CARD_DONE} is missing")
        source = CARD_DONE.read_text(encoding="utf-8")
        for symbol in ("doneTargetFor", "doneDisabledReason"):
            self.assertRegex(
                source,
                rf"export\s+(?:function|const)\s+{symbol}\b",
                f"cardDone.ts must export {symbol}",
            )

    def test_module_carries_the_three_disable_reasons(self) -> None:
        source = CARD_DONE.read_text(encoding="utf-8")
        for reason in (AUDIT_REASON, QUEUED_REASON, LIVE_REASON):
            self.assertIn(reason, source, f"cardDone.ts is missing the reason: {reason}")


class TestDrawerDoneButton(unittest.TestCase):
    """The header renders Done after Stop and before Delete."""

    def test_drawer_renders_the_green_done_button(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("kb-btn-success", source, "CardDrawer.tsx must style the button green")
        self.assertIn(DONE_BUTTON_LABEL, source, "CardDrawer.tsx must render ✓ Done")
        self.assertIn(DONE_BUTTON_ARIA, source, "the Done button needs its aria-label")
        self.assertIn(
            DONE_ON_CLICK,
            source,
            "the Done button must move the card to the resolved Done column",
        )

    def test_done_button_renders_before_delete(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn(DELETE_BUTTON_ARIA, source, "the Delete button marker is missing")
        self.assertLess(
            source.index(DONE_BUTTON_ARIA),
            source.index(DELETE_BUTTON_ARIA),
            "the ✓ Done button must render before the Delete button",
        )


class TestDoneButtonStyles(unittest.TestCase):
    """A green button class, restated for the board's own button rules."""

    def test_board_css_defines_the_success_button(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        bodies = _rule_bodies(css, ".kb-btn-success")
        self.assertTrue(bodies, "board.css is missing the .kb-btn-success rule")
        self.assertTrue(
            any("var(--green" in body for body in bodies),
            ".kb-btn-success must use var(--green)",
        )

    def test_board_css_restates_the_success_button_for_the_board(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        bodies = _rule_bodies(css, ".kb-board.kb-btn.kb-btn-success")
        self.assertTrue(
            bodies,
            "board.css is missing the .kb-board .kb-btn.kb-btn-success restatement",
        )
        self.assertTrue(
            any("var(--green" in body for body in bodies),
            "the .kb-board restatement must use var(--green)",
        )


class TestDoneButtonBundle(unittest.TestCase):
    """The committed bundle must ship the new style (rebuilt by the integrator)."""

    def test_bundle_css_ships_the_success_button(self) -> None:
        self.assertTrue(BUNDLE_CSS.is_file(), f"{BUNDLE_CSS} is missing")
        css = BUNDLE_CSS.read_text(encoding="utf-8")
        self.assertIn(
            ".kb-btn-success",
            css,
            "console/static/kanban/assets/app.css is stale: rebuild the board bundle",
        )


if __name__ == "__main__":
    unittest.main()
