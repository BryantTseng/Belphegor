"""Guard the approved native /kanban status-tone colors.

Live (running) is green with a pulse, idle is yellow, done is green. The
hand-written stylesheet and the committed Vite bundle must agree, so the CSS
assertions inspect whitespace-normalized rule bodies instead of raw text (the
bundle is minified). Source assertions cover the React status mappings.

These checks intentionally fail until the production change lands and the
bundle is rebuilt; they are a regression guard, not a fix.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_status_colors`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"
BUNDLE_JS = ROOT / "console" / "static" / "kanban" / "app.js"
AGENT_GRAPH = ROOT / "frontend" / "src" / "AgentGraph.tsx"
BOARD_COLUMN = ROOT / "frontend" / "src" / "components" / "BoardColumn.tsx"

GREEN = "63,185,80"
YELLOW = "210,153,34"

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_RULE_RE = re.compile(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}")

# esbuild rewrites some ``rgba(63,185,80,0.12)`` literals into the equivalent
# eight-digit hex form (``#3fb9501f``) in the committed bundle. Accept either
# spelling for bundle assertions; source CSS stays strict about the rgba form.
_HEX_FOR_DECIMAL = {GREEN: "#3fb950", YELLOW: "#d29922"}


def _has_color(body: str, decimal: str) -> bool:
    return decimal in body or _HEX_FOR_DECIMAL[decimal] in body.lower()


def _selector_key(selector: str) -> str:
    """Collapse source line breaks inside a selector to single spaces."""
    return re.sub(r"\s+", " ", selector).strip()


def _rule_bodies(css: str, selector: str) -> list[str]:
    """Bodies of every rule whose comma-separated selector list contains ``selector``.

    Works for both the hand-written stylesheet and the minified Vite bundle,
    and keeps grouped selectors discoverable. Comments are stripped first so a
    section comment immediately above a rule does not pollute its selector.
    """
    key = _selector_key(selector)
    bodies: list[str] = []
    for match in _RULE_RE.finditer(_COMMENT_RE.sub("", css)):
        selectors = [_selector_key(part) for part in match.group("selectors").split(",")]
        if key in selectors:
            bodies.append(match.group("body"))
    return bodies


def _normalized(body: str) -> str:
    return re.sub(r"\s+", "", body)


def _css_sources() -> list[tuple[Path, str]]:
    return [(path, path.read_text(encoding="utf-8")) for path in (BOARD_CSS, BUNDLE_CSS)]


def _require_body(css: str, selector: str, path: Path) -> str:
    bodies = _rule_bodies(css, selector)
    if not bodies:
        raise AssertionError(f"{selector} rule not found in {path.name}")
    return _normalized("".join(bodies))


class TestStatusToneColors(unittest.TestCase):
    def assert_tint(self, body: str, path: Path, decimal: str, message: str) -> None:
        """Require a color tint; the bundle may spell it as rgba() or hex."""
        if path == BUNDLE_CSS:
            self.assertTrue(_has_color(body, decimal), message)
        else:
            self.assertIn(decimal, body, message)

    def assert_no_tint(self, body: str, path: Path, decimal: str, message: str) -> None:
        """Forbid a color tint in either spelling, in source and in the bundle."""
        self.assertNotIn(decimal, body, message)
        self.assertNotIn(_HEX_FOR_DECIMAL[decimal], body.lower(), message)

    def test_board_defines_status_tone_tokens(self) -> None:
        for path, css in _css_sources():
            body = _require_body(css, ".kb-board", path)
            self.assertIn("--kb-live:var(--green)", body, f"{path.name} lost the live=green token")
            self.assertIn("--kb-idle:var(--yellow)", body, f"{path.name} lost the idle=yellow token")
            self.assertIn("--kb-done:var(--green)", body, f"{path.name} lost the done=green token")

    def test_board_needs_indicator_uses_idle_tone(self) -> None:
        expectations = (
            (".kb-board-dot-needs", "background:var(--kb-idle)"),
            (".kb-board-row-active .kb-board-dot-needs", "background:var(--kb-idle)"),
            (".kb-board-count-needs", "color:var(--kb-idle)"),
            (".kb-board-row-active .kb-board-count-needs", "color:var(--kb-idle)"),
        )
        for path, css in _css_sources():
            for selector, expected in expectations:
                body = _require_body(css, selector, path)
                self.assertIn(expected, body, f"{path.name} {selector} lost {expected}")

    def test_status_dots_use_tone_tokens(self) -> None:
        for path, css in _css_sources():
            live = _require_body(css, ".kb-dot-live", path)
            self.assertIn("background:var(--kb-live)", live, f"{path.name} live dot is not green")
            self.assertIn("animation:kb-pulse", live, f"{path.name} live dot stopped pulsing")
            self.assertIn(
                "background:var(--kb-done)",
                _require_body(css, ".kb-dot-ok", path),
                f"{path.name} done dot is not green",
            )
            self.assertIn(
                "background:var(--kb-idle)",
                _require_body(css, ".kb-dot-idle", path),
                f"{path.name} idle dot is not yellow",
            )

    def test_property_status_tones(self) -> None:
        expectations = (
            (".kb-prop-status-live", "color:var(--kb-live)"),
            (".kb-prop-status-ok", "color:var(--kb-done)"),
            (".kb-prop-status-idle", "color:var(--kb-idle)"),
            (".kb-prop-status-warn", "color:var(--yellow)"),
        )
        for path, css in _css_sources():
            for selector, expected in expectations:
                body = _require_body(css, selector, path)
                self.assertIn(expected, body, f"{path.name} {selector} lost {expected}")

    def test_ok_text_uses_done_tone(self) -> None:
        for path, css in _css_sources():
            body = _require_body(css, ".kb-ok", path)
            self.assertIn("color:var(--kb-done)", body, f"{path.name} .kb-ok is not green")

    def test_spinner_uses_live_tone(self) -> None:
        for path, css in _css_sources():
            body = _require_body(css, ".kb-spinner", path)
            self.assertIn(
                "border-top-color:var(--kb-live)",
                body,
                f"{path.name} spinner tip is not green",
            )
            self.assert_tint(body, path, GREEN, f"{path.name} spinner lost the green rgba tint")
            self.assert_no_tint(body, path, YELLOW, f"{path.name} spinner still uses the yellow tint")

    def test_live_pill_uses_live_tone(self) -> None:
        for path, css in _css_sources():
            body = _require_body(css, ".kb-live-pill", path)
            self.assertIn("color:var(--kb-live)", body, f"{path.name} live pill text is not green")
            self.assert_tint(body, path, GREEN, f"{path.name} live pill lost the green rgba tint")
            self.assert_no_tint(body, path, YELLOW, f"{path.name} live pill still uses the yellow tint")

    def test_active_card_border_pulses(self) -> None:
        for path, css in _css_sources():
            bodies = [_normalized(body) for body in _rule_bodies(css, ".kb-card-active")]
            self.assertTrue(
                any("animation:kb-card-blink" in body for body in bodies),
                f"{path.name} active card border stopped pulsing",
            )
            self.assertIn(
                "@keyframeskb-card-blink",
                _normalized(css),
                f"{path.name} lost the kb-card-blink keyframes",
            )

    def test_active_card_uses_live_tone(self) -> None:
        for path, css in _css_sources():
            bodies = [_normalized(body) for body in _rule_bodies(css, ".kb-card-active")]
            self.assertEqual(
                2,
                len(bodies),
                f"{path.name} expected two .kb-card-active rule bodies, found {len(bodies)}",
            )
            has_green = (
                any(_has_color(body, GREEN) for body in bodies)
                if path == BUNDLE_CSS
                else any(GREEN in body for body in bodies)
            )
            # Reject amber in both rgba and hex spelling, even in source CSS.
            has_yellow = any(_has_color(body, YELLOW) for body in bodies)
            self.assertTrue(has_green, f"{path.name} active card lost the green highlight")
            self.assertFalse(has_yellow, f"{path.name} active card still uses the yellow highlight")

    def test_active_list_row_uses_live_tone(self) -> None:
        for path, css in _css_sources():
            body = _require_body(css, ".kb-list-row-active", path)
            self.assertIn("var(--kb-live)", body, f"{path.name} active list row is not green")
            self.assertIn(
                "animation:kb-list-row-blink",
                body,
                f"{path.name} active list row stopped pulsing",
            )
            self.assertIn(
                "@keyframeskb-list-row-blink",
                _normalized(css),
                f"{path.name} lost the kb-list-row-blink keyframes",
            )

    def test_graph_live_node_uses_live_tone(self) -> None:
        for path, css in _css_sources():
            body = _require_body(css, ".kb-graph-node-live .kb-graph-node-rect", path)
            self.assertIn(
                "stroke:var(--kb-live)",
                body,
                f"{path.name} live graph node border is not green",
            )
            self.assert_tint(body, path, GREEN, f"{path.name} live graph node lost the green rgba tint")

    def test_done_column_header_uses_done_tone(self) -> None:
        for path, css in _css_sources():
            heading = _require_body(css, ".kb-column-done .kb-column-head h2", path)
            self.assertIn("color:var(--kb-done)", heading, f"{path.name} done column title is not green")
            head = _require_body(css, ".kb-column-done .kb-column-head", path)
            self.assert_tint(head, path, GREEN, f"{path.name} done column header lost the green tint")

    def test_agent_graph_dot_fill_maps_tone_tokens(self) -> None:
        source = AGENT_GRAPH.read_text(encoding="utf-8")
        for needle in (
            'live: "var(--kb-live',
            'ok: "var(--kb-done',
            'idle: "var(--kb-idle',
        ):
            self.assertIn(needle, source, f"{AGENT_GRAPH.name} DOT_FILL lost {needle!r}")

    def test_bundle_dot_fill_maps_tone_tokens(self) -> None:
        """The committed app.js must not keep a stale yellow/idle DOT_FILL mapping."""
        source = BUNDLE_JS.read_text(encoding="utf-8")
        for needle in ("var(--kb-live", "var(--kb-done", "var(--kb-idle"):
            self.assertIn(needle, source, f"{BUNDLE_JS.name} DOT_FILL lost {needle!r}")

    def test_board_column_detects_done_columns(self) -> None:
        source = BOARD_COLUMN.read_text(encoding="utf-8")
        self.assertIn("kb-column-done", source, f"{BOARD_COLUMN.name} no longer marks done columns")
        # Done detection is centralized in cardCollapse.isDoneColumn, which
        # delegates to stageKey's `type === "closed"` -> done rule.
        self.assertIn(
            "isDoneColumn(column)",
            source,
            f"{BOARD_COLUMN.name} no longer derives the Done stage from the column",
        )


if __name__ == "__main__":
    unittest.main()
