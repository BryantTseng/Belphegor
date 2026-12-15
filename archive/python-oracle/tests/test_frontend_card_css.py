"""Guard native /kanban card tiles against fixed-height and truncation regressions."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow ``python3 -m unittest tests.test_frontend_card_css`` from the repo root;
# the sibling frontend test modules bootstrap the shared helper the same way.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
MATERIAL3 = ROOT / "frontend" / "src" / "styles" / "material3.css"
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


_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_RULE_RE = re.compile(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}")


def _rule_bodies(css: str, selector: str) -> list[str]:
    """Bodies of EVERY rule whose comma-separated selector list contains ``selector``.

    Selector-list parsing (not substring search) keeps ancestor variants such as
    ``.kb-board .kb-card-active`` out, and works for source and minified CSS.
    """
    bodies: list[str] = []
    for match in _RULE_RE.finditer(_COMMENT_RE.sub("", css)):
        selectors = [
            _normalized(part) for part in match.group("selectors").split(",")
        ]
        if selector in selectors:
            bodies.append(match.group("body"))
    return bodies


def _without_media_blocks(css: str) -> str:
    """Drop ``@media``/``@supports`` wrappers so only top-level rules remain."""
    pattern = re.compile(r"@(?:media|supports)\b[^{]*\{")
    out: list[str] = []
    index = 0
    while index < len(css):
        match = pattern.search(css, index)
        if match is None:
            out.append(css[index:])
            break
        out.append(css[index : match.start()])
        body = _brace_body(css, match.end() - 1)
        index = match.end() + len(body) + 1
    return "".join(out)


def _brace_body(css: str, open_index: int) -> str:
    start = open_index + 1
    depth = 1
    for index in range(start, len(css)):
        char = css[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return css[start:index]
    raise AssertionError("unterminated block")


def _reduced_motion_blocks(css: str) -> list[str]:
    pattern = re.compile(
        r"@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{"
    )
    return [_brace_body(css, match.end() - 1) for match in pattern.finditer(css)]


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


def _live_beam_body(css: str) -> str:
    """Body of `.kb-card-active::before` / `.kb-card-active:before`."""
    return _balanced_body(css, r"\.kb-card-active::?before\s*\{")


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
        # The unmasked ring/glow layer must not carry the clipped beam paint.
        compact = _normalized(body)
        self.assertNotIn("mask-composite", compact, message)
        self.assertNotIn("conic-gradient", compact, message)

    def _assert_beam_body(self, body: str, label: str) -> None:
        message = f"{label}: missing travelling ring beam"
        compact = _normalized(body)
        self.assertIn("conic-gradient", compact, message)
        self.assertIn("var(--kb-ring-angle", compact, message)
        self.assertIn("padding:2px", compact, message)
        self.assertIn("mask-composite:exclude", compact, message)
        self.assertIn("-webkit-mask-composite:xor", compact, message)
        self.assertIn("border-radius:inherit", compact, message)
        self.assertIn("pointer-events:none", compact, message)

    def test_source_has_full_card_ring(self) -> None:
        self._assert_ring_body(
            _live_ring_body(BOARD_CSS.read_text(encoding="utf-8")), BOARD_CSS.name
        )

    def test_source_beam_paints_the_ring_rim(self) -> None:
        self._assert_beam_body(
            _live_beam_body(BOARD_CSS.read_text(encoding="utf-8")), BOARD_CSS.name
        )

    def test_ring_alpha_property_is_registered(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        body = _balanced_body(css, r"@property\s+--kb-ring-alpha\s*\{")
        compact = _normalized(body)
        self.assertIn('syntax:"<number>"', compact)
        self.assertIn("initial-value:1", compact)
        self.assertIn("inherits:true", compact)

    def test_ring_angle_property_is_registered(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        body = _balanced_body(css, r"@property\s+--kb-ring-angle\s*\{")
        compact = _normalized(body)
        self.assertIn('syntax:"<angle>"', compact)
        self.assertIn("initial-value:0deg", compact)
        self.assertIn("inherits:true", compact)

    def test_run_animates_only_the_ring_angle(self) -> None:
        body = _balanced_body(
            BOARD_CSS.read_text(encoding="utf-8"), r"@keyframes\s+kb-card-run\s*\{"
        )
        self.assertIn("--kb-ring-angle", body)
        self.assertNotIn("box-shadow", body)
        self.assertNotIn("border-color", body)

    def test_active_card_animation_drives_blink_and_run(self) -> None:
        bodies = [
            _normalized(body)
            for body in _rule_bodies(
                BOARD_CSS.read_text(encoding="utf-8"), ".kb-card-active"
            )
        ]
        # Two bodies exist and the later override wins the cascade, so guard both.
        self.assertGreaterEqual(len(bodies), 2, "expected both .kb-card-active rules")
        for body in bodies:
            self.assertIn("animation:kb-card-blink", body)
            self.assertIn("kb-card-run", body)

    def test_drag_overlay_never_animates(self) -> None:
        bodies = _rule_bodies(
            _without_media_blocks(BOARD_CSS.read_text(encoding="utf-8")),
            ".kb-card-overlay",
        )
        self.assertGreaterEqual(len(bodies), 1, ".kb-card-overlay rule not found")
        self.assertIn(
            "animation:none",
            _normalized(bodies[-1]),
            "the last .kb-card-overlay override must cancel the live card animation",
        )

    def test_reduced_motion_shows_only_the_static_ring(self) -> None:
        blocks = [
            _normalized(body)
            for body in _reduced_motion_blocks(
                BOARD_CSS.read_text(encoding="utf-8")
            )
        ]
        card_blocks = [body for body in blocks if ".kb-card-active" in body]
        self.assertTrue(card_blocks, "reduced motion must target .kb-card-active")
        self.assertTrue(
            # Minifiers collapse `::before` to `:before`, so accept both forms.
            any(
                re.search(r"\.kb-card-active::?before\{display:none", body)
                for body in card_blocks
            ),
            "reduced motion must hide the beam arc and keep the static ring",
        )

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

    def test_cards_and_list_rows_drop_the_live_pill(self) -> None:
        # The moving border and the list rail already mark a live surface, so
        # neither the tile nor the list row renders the green pill; the active
        # status text stays in the accessible label and the hover tooltip.
        for path in (CARD_TILE, LIST_VIEW):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("kb-live-pill", source, f"{path.name} still renders a live pill")
            self.assertNotIn("kb-spinner", source, f"{path.name} still renders a spinner")
            self.assertIn(
                "activeFlag.title",
                source,
                f"{path.name} lost the active status text for assistive tech",
            )

    def test_bundle_card_tile_state_chunk_drops_the_live_pill(self) -> None:
        """Pin the shipped tile chunk, not just "kb-live-pill somewhere in app.js".

        The top bar, the drawer and the transcript still render a live pill, so a
        global ``assertIn`` cannot catch a stale bundle tile. Anchor on the
        minified tile's own state row and inspect only a bounded window: the
        state row sits right after the title head and is followed by the
        description block, so 600 characters comfortably cover the tile's
        state markup without reaching another component.
        """
        js = BUNDLE_JS.read_text(encoding="utf-8")
        anchor = 'className:"kb-card-state"'
        start = js.find(anchor)
        self.assertNotEqual(
            start, -1, f"bundle anchor {anchor!r} disappeared; update this guard"
        )
        window = js[start : start + 600]
        # Prove the window really is the tile state row before trusting it.
        self.assertIn('className:"kb-card-queued-badge"', window)
        self.assertIn("kb-card-index", window)
        self.assertNotIn("kb-live-pill", window, "the bundled card tile still renders a live pill")
        self.assertNotIn("kb-spinner", window, "the bundled card tile still renders a spinner")

    def test_bundle_list_row_chunk_drops_the_live_pill(self) -> None:
        """Pin the shipped list-row chunk the same way the tile chunk is pinned.

        The global ``assertIn`` in ``test_bundle_keeps_the_live_pill_markup``
        only proves some surface still uses the pill, so anchor on the minified
        list row's meta container and inspect a bounded window: the queued badge
        follows the pill slot immediately, so the window stays inside the row.
        """
        js = BUNDLE_JS.read_text(encoding="utf-8")
        anchor = 'className:"kb-list-meta"'
        start = js.find(anchor)
        self.assertNotEqual(
            start, -1, f"bundle anchor {anchor!r} disappeared; update this guard"
        )
        window = js[start : start + 300]
        # Prove the window really is the list row before trusting it.
        self.assertIn('className:"kb-list-queued-badge"', window)
        self.assertNotIn(
            "kb-live-pill",
            window,
            "the bundled list row still renders a live pill (rebuild frontend to refresh the bundle)",
        )
        self.assertNotIn(
            "kb-spinner",
            window,
            "the bundled list row still renders a spinner (rebuild frontend to refresh the bundle)",
        )

    def test_bundle_keeps_the_full_card_ring(self) -> None:
        css = BUNDLE_CSS.read_text(encoding="utf-8")
        self._assert_ring_body(_live_ring_body(css), BUNDLE_CSS.name)
        self.assertIn("--kb-ring-alpha", css)
        self.assertIn("--kb-live", css)

    def test_bundle_beam_paints_the_ring_rim(self) -> None:
        self._assert_beam_body(
            _live_beam_body(BUNDLE_CSS.read_text(encoding="utf-8")), BUNDLE_CSS.name
        )

    def test_bundle_registers_the_ring_angle_property(self) -> None:
        css = BUNDLE_CSS.read_text(encoding="utf-8")
        body = _balanced_body(css, r"@property\s+--kb-ring-angle\s*\{")
        compact = _normalized(body)
        self.assertIn('syntax:"<angle>"', compact)
        self.assertIn("initial-value:0deg", compact)
        self.assertIn("inherits:true", compact)

    def test_bundle_run_animation_animates_only_the_angle(self) -> None:
        body = _balanced_body(
            BUNDLE_CSS.read_text(encoding="utf-8"), r"@keyframes\s+kb-card-run\s*\{"
        )
        self.assertIn("--kb-ring-angle", body)
        self.assertNotIn("box-shadow", body)
        self.assertNotIn("border-color", body)

    def test_bundle_active_card_animation_drives_blink_and_run(self) -> None:
        bodies = [
            _normalized(body)
            for body in _rule_bodies(
                BUNDLE_CSS.read_text(encoding="utf-8"), ".kb-card-active"
            )
        ]
        self.assertGreaterEqual(len(bodies), 2, "expected both .kb-card-active rules")
        for body in bodies:
            self.assertIn("animation:kb-card-blink", body)
            self.assertIn("kb-card-run", body)

    def test_bundle_drag_overlay_never_animates(self) -> None:
        bodies = _rule_bodies(
            _without_media_blocks(BUNDLE_CSS.read_text(encoding="utf-8")),
            ".kb-card-overlay",
        )
        self.assertGreaterEqual(len(bodies), 1, ".kb-card-overlay rule not found")
        self.assertIn("animation:none", _normalized(bodies[-1]))

    def test_bundle_reduced_motion_shows_only_the_static_ring(self) -> None:
        blocks = [
            _normalized(body)
            for body in _reduced_motion_blocks(
                BUNDLE_CSS.read_text(encoding="utf-8")
            )
        ]
        card_blocks = [body for body in blocks if ".kb-card-active" in body]
        self.assertTrue(card_blocks, "reduced motion must target .kb-card-active")
        self.assertTrue(
            # Minifiers collapse `::before` to `:before`, so accept both forms.
            any(
                re.search(r"\.kb-card-active::?before\{display:none", body)
                for body in card_blocks
            ),
            "reduced motion must hide the beam arc and keep the static ring",
        )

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


class TestEditorialCardSkin(unittest.TestCase):
    """The "Editorial Bold" column-view skin stays scoped to board cards."""

    STAGE_LABELS = {
        "backlog": "BACKLOG",
        "todo": "TO-DO",
        "queue": "QUEUE",
        "planning": "PLANNING",
        "needs": "NEED ACTION",
        "doing": "DOING",
        "done": "DONE",
    }

    def test_material3_keeps_the_card_shell_and_band(self) -> None:
        css = MATERIAL3.read_text(encoding="utf-8")
        self.assertIn("border-radius: 8px", _rule_body(css, ".kb-board .kb-card"))
        band = _rule_body(css, ".kb-board .kb-column[data-stage] .kb-card-head")
        self.assertIn("margin: -12px -13px 8px", band)
        self.assertIn(
            "background: color-mix(in srgb, var(--kb-stage) 12%, var(--md-surface-container-high))",
            band,
        )
        self.assertIn("border-radius: 7px 7px 0 0", band)

    def test_stage_kicker_is_declared_per_stage(self) -> None:
        """Seven ancestor rules, each scoped to a stage column: no list rows."""
        css = MATERIAL3.read_text(encoding="utf-8")
        for stage, label in self.STAGE_LABELS.items():
            selector = f'.kb-board .kb-column[data-stage="{stage}"] .kb-card-head::before'
            self.assertEqual(
                f'content: "{label}";',
                _rule_body(css, selector).strip(),
                f"missing the {label} kicker",
            )
        self.assertNotRegex(
            css,
            r"(?m)^\.kb-card-head::?before\s*\{",
            "the kicker must never be declared globally",
        )
        self.assertNotRegex(
            css,
            r"\.kb-list-group[^{]*\.kb-card-head",
            "list rows must not grow a card head band",
        )

    def test_no_bare_status_rule_is_added(self) -> None:
        """test_frontend_status_colors counts exactly two .kb-card-active bodies."""
        css = MATERIAL3.read_text(encoding="utf-8")
        self.assertNotRegex(
            css,
            r"(?m)^\.kb-card-active\s*\{",
            f"{MATERIAL3.name} must not add an unscoped .kb-card-active rule",
        )

    def test_chips_and_accents_stay_scoped(self) -> None:
        """Chips skip the drag overlay; the queued ring is the only amber cue."""
        css = MATERIAL3.read_text(encoding="utf-8")
        self.assertIn(
            ".kb-board .kb-column[data-stage] .kb-card .kb-label.kb-tag {", css
        )
        self.assertNotRegex(
            css,
            r"(?m)^\.kb-board \.kb-card \.kb-label\.kb-tag\s*\{",
            "the chip rule must not reach non-column surfaces (drag overlay)",
        )
        self.assertNotRegex(
            css,
            r"\.kb-card-queued[^{]*\.kb-card-head\s*\{",
            "the queued amber ring already marks the card; no header rail stub",
        )

    def test_bundle_ships_the_band_and_chips(self) -> None:
        css = BUNDLE_CSS.read_text(encoding="utf-8")
        self.assertIn(".kb-column[data-stage] .kb-card-head", css)
        self.assertIn("--kb-stage) 12%", css)
        for label in self.STAGE_LABELS.values():
            self.assertIn(f'content:"{label}"', css, f"bundle lost the {label} kicker")
        self.assertIn(
            ".kb-board .kb-column[data-stage] .kb-card .kb-label.kb-tag{", css,
            "bundle lost the label chips",
        )
        self.assertNotIn(
            ".kb-card-queued .kb-card-head", css, "bundle regained the header rail stub"
        )
        self.assertIn(
            ".kb-column[data-stage] .kb-card-foot{border-top-color:", css,
            "bundle lost the stage-tinted footer rule",
        )


class TestDragOverlayHead(unittest.TestCase):
    """The drag overlay must keep the title in the same track as a real tile."""

    # `_rule_bodies` compares whitespace-stripped selectors, so pre-normalize.
    TITLE = _normalized(".kb-card-overlay .kb-card-head > .kb-card-title")
    CLONE_TITLE = _normalized(".kb-drop-measure .kb-card-head > .kb-card-title")
    TEMPLATE = re.compile(
        r"grid-template-columns:\s*16px\s+minmax\(\s*0\s*,\s*1fr\s*\)\s+20px"
    )

    def test_titles_pin_to_the_wide_track_outside_any_media_block(self) -> None:
        css = _without_media_blocks(BOARD_CSS.read_text(encoding="utf-8"))
        for selector in (self.TITLE, self.CLONE_TITLE):
            bodies = _rule_bodies(css, selector)
            self.assertTrue(bodies, f"no top-level grid-column rule for {selector}")
            self.assertTrue(
                any("grid-column:2" in _normalized(body) for body in bodies),
                f"{selector} must sit in grid-column 2, not the ghost checkbox track",
            )

    def test_overlay_reserves_the_real_chevron_track(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        bodies = _rule_bodies(
            _without_media_blocks(css),
            _normalized(".kb-card-overlay .kb-card-head"),
        )
        self.assertTrue(bodies, ".kb-card-overlay .kb-card-head rule not found")
        self.assertTrue(
            any(self.TEMPLATE.search(body) for body in bodies),
            "the overlay head must reserve a 20px chevron track (16px + 1fr + 20px)",
        )
        coarse = _balanced_body(css, r"@media\s*\(\s*pointer:\s*coarse\s*\)\s*\{")
        self.assertRegex(
            coarse,
            r"\.kb-card-overlay \.kb-card-head\s*\{\s*"
            r"grid-template-columns:\s*24px\s+minmax\(\s*0\s*,\s*1fr\s*\)\s+20px",
            "coarse pointers need the 24px target plus the 20px chevron track",
        )

    def test_bundle_ships_the_fix(self) -> None:
        # The bundle is regenerated by the frontend build step; this pins the
        # expected minified form until the integrator rebuilds it.
        css = BUNDLE_CSS.read_text(encoding="utf-8")
        compact = re.sub(r"\s*([>{}:;,])\s*", r"\1", css)
        self.assertTrue(
            re.search(
                r"\.kb-card-overlay \.kb-card-head>\.kb-card-title[^{}]*\{grid-column:2",
                compact,
            ),
            "bundle lost the overlay title's grid-column: 2 placement",
        )
        self.assertTrue(
            re.search(
                r"\.kb-card-overlay \.kb-card-head\{"
                r"grid-template-columns:16px minmax\(0, ?1fr\) 20px\}",
                compact,
            ),
            "bundle lost the overlay head's 20px chevron track",
        )


if __name__ == "__main__":
    unittest.main()
