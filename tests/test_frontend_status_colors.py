"""Guard the approved native /kanban status-tone colors.

Live (running) is green with a pulse, idle is neutral grey, needs-action is
amber, done is green. The hand-written stylesheet and the committed Vite
bundle must agree, so the CSS assertions inspect whitespace-normalized rule
bodies instead of raw text (the bundle is minified). Source assertions cover
the React status mappings.

The palette is dual-scheme now: the console defines light ``--green`` /
``--yellow`` / ``--red`` and their dark counterparts, and board.css consumes
those tokens through ``color-mix()`` instead of hard-coded GitHub literals.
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

CONSOLE_CSS = ROOT / "console" / "static" / "console.css"
BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"
BUNDLE_JS = ROOT / "console" / "static" / "kanban" / "app.js"
AGENT_GRAPH = ROOT / "frontend" / "src" / "AgentGraph.tsx"
BOARD_COLUMN = ROOT / "frontend" / "src" / "components" / "BoardColumn.tsx"

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_RULE_RE = re.compile(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}")
_TOKEN_RE = re.compile(r"--(?P<name>[\w-]+)\s*:\s*(?P<value>[^;]+);")
_LIGHT_RE = re.compile(r"(?m)^:root\s*\{(?P<body>[^}]*)\}", re.DOTALL)
_DARK_RE = re.compile(
    r'(?m)^:root\[data-theme="dark"\]\s*\{(?P<body>[^}]*)\}', re.DOTALL
)

# Token names plus the literal spellings minifiers may emit for them.
GREEN_MARKERS = ("var(--green)", "var(--kb-live)", "var(--kb-done)", "63,185,80", "#3fb950")
YELLOW_MARKERS = ("var(--yellow)", "var(--kb-needs)", "210,153,34", "#d29922")


def _has_any(body: str, markers: tuple[str, ...]) -> bool:
    lowered = body.lower()
    return any(marker in lowered for marker in markers)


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


def _scheme_tokens(css: str, pattern: re.Pattern[str]) -> dict[str, str]:
    match = pattern.search(css)
    if match is None:
        raise AssertionError(f"console.css is missing the {pattern.pattern!r} block")
    return {
        item.group("name"): item.group("value").strip()
        for item in _TOKEN_RE.finditer(match.group("body"))
    }


class TestStatusToneColors(unittest.TestCase):
    def test_board_defines_status_tone_tokens(self) -> None:
        for path, css in _css_sources():
            body = _require_body(css, ".kb-board", path)
            self.assertIn("--kb-live:var(--green)", body, f"{path.name} lost the live=green token")
            self.assertIn("--kb-idle:var(--muted)", body, f"{path.name} lost the idle=neutral token")
            self.assertIn("--kb-needs:var(--yellow)", body, f"{path.name} lost the needs=amber token")
            self.assertIn("--kb-done:var(--green)", body, f"{path.name} lost the done=green token")

    def test_console_palette_defines_status_tokens_per_scheme(self) -> None:
        css = CONSOLE_CSS.read_text(encoding="utf-8")
        light = _scheme_tokens(css, _LIGHT_RE)
        dark = _scheme_tokens(css, _DARK_RE)
        self.assertEqual(light["green"], "#17662F")
        self.assertEqual(light["yellow"], "#7A4F00")
        self.assertEqual(light["red"], "#B3261E")
        self.assertEqual(dark["green"], "#3FB950")
        self.assertEqual(dark["yellow"], "#D29922")
        self.assertEqual(dark["red"], "#FF7B72")

    def test_board_consumes_status_tokens_instead_of_literals(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        self.assertIn("var(--green)", css, "board.css must consume --green")
        self.assertIn("var(--yellow)", css, "board.css must consume --yellow")
        self.assertNotIn("rgba(63, 185, 80", css, "green must be a token, not a literal")
        self.assertNotIn("rgba(210, 153, 34", css, "amber must be a token, not a literal")

    def test_board_needs_indicator_uses_needs_tone(self) -> None:
        expectations = (
            (".kb-board-dot-needs", "background:var(--kb-needs)"),
            (".kb-board-row-active .kb-board-dot-needs", "background:var(--kb-needs)"),
            (".kb-board-count-needs", "color:var(--kb-needs)"),
            (".kb-board-row-active .kb-board-count-needs", "color:var(--kb-needs)"),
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
                f"{path.name} idle dot is not neutral",
            )
            self.assertIn(
                "background:var(--kb-needs)",
                _require_body(css, ".kb-dot-needs", path),
                f"{path.name} needs dot is not amber",
            )

    def test_property_status_tones(self) -> None:
        expectations = (
            (".kb-prop-status-live", "color:var(--kb-live)"),
            (".kb-prop-status-ok", "color:var(--kb-done)"),
            (".kb-prop-status-idle", "color:var(--kb-idle)"),
            (".kb-prop-status-needs", "color:var(--kb-needs)"),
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
            self.assertIn("var(--green)", body, f"{path.name} spinner lost the green token tint")
            self.assertNotIn("var(--yellow)", body, f"{path.name} spinner still uses the yellow tint")

    def test_live_pill_uses_live_tone(self) -> None:
        for path, css in _css_sources():
            body = _require_body(css, ".kb-live-pill", path)
            self.assertIn("color:var(--kb-live)", body, f"{path.name} live pill text is not green")
            self.assertIn("var(--green)", body, f"{path.name} live pill lost the green token tint")
            self.assertNotIn("var(--yellow)", body, f"{path.name} live pill still uses the yellow tint")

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
            self.assertTrue(
                any("var(--green)" in body for body in bodies),
                f"{path.name} active card lost the green highlight",
            )
            self.assertFalse(
                any(_has_any(body, YELLOW_MARKERS) for body in bodies),
                f"{path.name} active card still uses the yellow highlight",
            )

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
            self.assertIn("var(--green)", body, f"{path.name} live graph node lost the green token tint")

    def test_done_column_header_uses_done_tone(self) -> None:
        for path, css in _css_sources():
            heading = _require_body(css, ".kb-column-done .kb-column-head h2", path)
            self.assertIn("color:var(--kb-done)", heading, f"{path.name} done column title is not green")
            head = _require_body(css, ".kb-column-done .kb-column-head", path)
            self.assertIn("var(--green)", head, f"{path.name} done column header lost the green token tint")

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

    def test_bundle_keeps_token_based_status_rules(self) -> None:
        css = BUNDLE_CSS.read_text(encoding="utf-8")
        self.assertIn("var(--green)", css, "bundle lost the --green token")
        self.assertIn("var(--yellow)", css, "bundle lost the --yellow token")
        for selector in (".kb-live-pill", ".kb-spinner", ".kb-card-active", ".kb-column-done .kb-column-head"):
            with self.subTest(selector=selector):
                body = _require_body(css, selector, BUNDLE_CSS)
                self.assertIn("var(--green)", body, f"{BUNDLE_CSS.name} {selector} lost the green token")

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
