"""Guard the centered bottom-sheet card drawer and report panel.

The drawer used to be a right-side slide-over; it is now a centered sheet
anchored to the bottom edge that slides up and takes the full viewport height.
The report panel uses the same centered bottom-sheet geometry as the drawer
and slides up from the bottom edge above it. Structure is asserted
against the stylesheet source so the suite passes before the integrator
rebuilds ``console/static/kanban``; the committed bundle is asserted only for
the base-rule prefix, which changes when that rebuild happens.

Every match is normalized (comments, whitespace and quotes stripped), so the
minified bundle and the pretty-printed source agree.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_drawer_sheet`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
MATERIAL3_CSS = ROOT / "frontend" / "src" / "styles" / "material3.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_RULE_RE = re.compile(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}")

DRAWER_SHEET_PREFIX = "width:min(78vw,1400px);height:100%;"


def _strip_comments(css: str) -> str:
    return _COMMENT_RE.sub("", css)


def _normalized(text: str) -> str:
    """Drop comments, whitespace and quotes so source and bundle compare."""
    return re.sub(r"\s+", "", _strip_comments(text)).replace('"', "").replace("'", "")


def _normalized_selector(selector: str) -> str:
    return re.sub(r"\s+", "", selector).replace('"', "").replace("'", "")


def _rule_body(css: str, selector: str) -> str:
    """Normalized body of the first rule whose selector list has ``selector``.

    Only an exact selector-list member matches, so scoped rules such as
    ``body[data-page="kanban"] .kb-drawer`` never stand in for the base rule.
    """
    wanted = _normalized_selector(selector)
    for match in _RULE_RE.finditer(_strip_comments(css)):
        members = [
            _normalized_selector(part)
            for part in match.group("selectors").split(",")
        ]
        if wanted in members:
            return re.sub(r"\s+", "", match.group("body"))
    raise AssertionError(f"{selector} rule not found")


def _brace_body(css: str, header_pattern: str) -> str:
    """Raw body of the first block opened by ``header_pattern`` (brace matched)."""
    match = re.search(header_pattern, css)
    if match is None:
        raise AssertionError(f"block not found: {header_pattern}")
    start = match.end() - 1  # the header match ends on its opening brace
    depth = 0
    for index in range(start, len(css)):
        char = css[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return css[start + 1 : index]
    raise AssertionError(f"unbalanced block: {header_pattern}")


def _media_blocks(css: str, query_suffix: str) -> list[tuple[int, str]]:
    """``(start, raw body)`` for every ``@media (...)`` block matching ``query_suffix``.

    ``start`` is the offset of the block's opening brace, so callers can assert
    cascade order against the position of an earlier rule.
    """
    blocks = []
    for match in re.finditer(rf"@media\s*{query_suffix}\s*\{{", css):
        start = match.end() - 1
        depth = 0
        for index in range(start, len(css)):
            char = css[index]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    blocks.append((start, css[start + 1 : index]))
                    break
    return blocks


class TestDrawerSheetStructure(unittest.TestCase):
    """The drawer source is a centered, bottom-anchored sheet."""

    def setUp(self) -> None:
        self.css = BOARD_CSS.read_text(encoding="utf-8")

    def test_backdrop_centers_the_sheet_at_the_bottom(self) -> None:
        normalized = _normalized(self.css)
        self.assertIn(
            ".kb-drawer-backdrop{position:fixed;inset:0;z-index:60;", normalized
        )
        body = _rule_body(self.css, ".kb-drawer-backdrop")
        self.assertIn("justify-content:center", body)
        self.assertIn("align-items:flex-end", body)

    def test_drawer_is_a_full_height_bottom_sheet(self) -> None:
        body = _rule_body(self.css, ".kb-drawer")
        self.assertTrue(
            body.startswith(DRAWER_SHEET_PREFIX),
            f"base .kb-drawer must start with {DRAWER_SHEET_PREFIX!r}, got {body!r}",
        )
        self.assertIn("height:100%", body)
        # The sheet owns the full viewport height; a height cap would leave a gap.
        self.assertNotIn("max-height", body)
        self.assertIn("border-radius:16px16px00", body)
        self.assertIn("border-bottom:none", body)
        self.assertIn("display:flex", body)
        self.assertIn("flex-direction:column", body)

    def test_drawer_slides_up_from_the_bottom(self) -> None:
        self.assertIn("@keyframes kb-drawer-in", self.css)
        body = _normalized(_brace_body(self.css, r"@keyframes\s+kb-drawer-in\s*\{"))
        self.assertIn("transform:translateY(100%)", body)
        self.assertIn("transform:translateY(0)", body)
        self.assertNotIn("translateX", body)

    def test_narrow_screens_get_a_full_width_sheet(self) -> None:
        self.assertIn("@media (max-width: 1000px)", self.css)
        blocks = _media_blocks(self.css, r"\(\s*max-width:\s*1000px\s*\)")
        sheet_blocks = [block for block in blocks if ".kb-drawer-wide" in block[1]]
        self.assertTrue(
            sheet_blocks,
            "no @media (max-width: 1000px) block covers .kb-drawer-wide",
        )
        start, raw_block = sheet_blocks[-1]
        body = _normalized(raw_block)
        self.assertIn(
            ".kb-drawer,.kb-drawer-wide{width:100vw;border-radius:12px12px00;",
            body,
        )
        # Full-height sheet on narrow screens too: no height cap in this block.
        self.assertNotIn("max-height", body)
        # Anchor on the base RULE, not on the bare class token: comments above
        # other blocks mention ``.kb-drawer-wide``, and indexing the token would
        # resolve to the first textual occurrence while the cascade breaks.
        base_wide_rule = re.search(r"\.kb-drawer-wide\s*\{", self.css)
        self.assertIsNotNone(base_wide_rule, "base .kb-drawer-wide rule not found")
        self.assertGreater(
            start,
            base_wide_rule.start(),
            "the <=1000px override must come after the base .kb-drawer-wide "
            "rule so source order wins the width cascade",
        )


class TestDrawerSheetMaterialScope(unittest.TestCase):
    """Material 3 portal surface switches its edge border to the top."""

    def test_material3_border_is_on_top(self) -> None:
        css = _normalized(MATERIAL3_CSS.read_text(encoding="utf-8"))
        self.assertIn(
            "body[data-page=kanban].kb-drawer{"
            "background:var(--md-surface-container-low);"
            "border:1pxsolidvar(--md-outline-variant);"
            "border-bottom:none;}",
            css,
        )


class TestReportPanelStackingUnchanged(unittest.TestCase):
    """The report panel uses the same centered bottom sheet above the drawer."""

    def test_report_panel_slides_up_above_the_drawer(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        self.assertIn(
            ".kb-report-panel{position:fixed;left:0;right:0;top:0;bottom:0;"
            "margin:0auto;",
            _normalized(css),
        )
        self.assertIn("z-index:75", _rule_body(css, ".kb-report-panel"))
        self.assertIn("z-index:60", _rule_body(css, ".kb-drawer-backdrop"))
        # The panel rises from the bottom edge, unlike the old left slide-over.
        keyframes = _normalized(_brace_body(css, r"@keyframes\s+kb-report-in\s*\{"))
        self.assertIn("translateY", keyframes)
        self.assertNotIn("translateX", keyframes)


class TestDrawerSheetBundle(unittest.TestCase):
    """Bundle freshness guard: only true after the integrator runs ``npm run build``."""

    def test_bundle_has_the_bottom_sheet_prefix(self) -> None:
        self.assertTrue(
            BUNDLE_CSS.is_file(),
            f"{BUNDLE_CSS} is missing; the integrator must rebuild the bundle",
        )
        body = _rule_body(BUNDLE_CSS.read_text(encoding="utf-8"), ".kb-drawer")
        self.assertTrue(
            body.startswith(DRAWER_SHEET_PREFIX),
            "committed bundle still has the old right-side drawer; "
            "the integrator rebuild is pending",
        )


if __name__ == "__main__":
    unittest.main()
