"""Guard the native /kanban page against viewport-scroll regressions.

The chosen model is: the page itself never scrolls; the board area owns a
single vertical scroll shared by every column (no per-column vertical
scroll); the layout stays locked at every viewport size.

Assertions run against both the stylesheet source and the committed bundle.
Selector matching is quote- and whitespace-insensitive so the minified bundle
(``body[data-page=kanban]``) matches the source (``body[data-page="kanban"]``).
"""

from __future__ import annotations

import re
import unittest

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"

# Matches ``selector { body }`` while naturally skipping at-rule preludes such
# as ``@media (...) {`` because their block opens with a nested rule.
_RULE_RE = re.compile(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}")
_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _canonical_selector(selector: str) -> str:
    """Normalize whitespace and quotes so source and minified bundle agree."""
    collapsed = re.sub(r"\s+", " ", selector).strip()
    return collapsed.replace('"', "").replace("'", "")


def _selector_matches(selector: str, wanted: str) -> bool:
    """Match a selector-list member, including a scoped form of the target.

    The whole member may equal the target, or its final compound selector may
    (``body[data-page="kanban"] .kb-board-shell`` matches ``.kb-board-shell``).
    Comparing only the final compound avoids accidental suffix matches such as
    ``.kb-column-body`` matching ``.kb-column``.
    """
    canonical = _canonical_selector(selector)
    if canonical == wanted:
        return True
    return canonical.split(" ")[-1] == wanted


def _rule_bodies(css: str, selector: str) -> list[str]:
    """Return every rule body whose selector list contains ``selector``.

    Handles comments, comma-separated selector lists (either in the source or
    produced by the bundler's rule merging) and media-query overrides.
    """
    wanted = _canonical_selector(selector)
    css = _COMMENT_RE.sub("", css)
    bodies = []
    for match in _RULE_RE.finditer(css):
        selectors = match.group("selectors").split(",")
        if any(_selector_matches(part, wanted) for part in selectors):
            bodies.append(match.group("body"))
    if not bodies:
        raise AssertionError(f"{selector} rule not found")
    return bodies


def _rule_body(css: str, selector: str) -> str:
    """Normalized first (base) rule body for ``selector``."""
    return _normalized(_rule_bodies(css, selector)[0])


def _all_rule_bodies(css: str, selector: str) -> str:
    """Normalized concatenation of every rule body for ``selector``.

    Used for "must not appear" checks so a media-query override cannot quietly
    reintroduce a property.
    """
    return _normalized("".join(_rule_bodies(css, selector)))


def _normalized(body: str) -> str:
    return re.sub(r"\s+", "", body)


def _has_decl(body: str, declaration: str) -> bool:
    """True when a normalized body has the declaration as a whole token.

    Plain substring checks would let ``height:100%`` match inside
    ``max-height:100%``, so require a declaration boundary.
    """
    return body.startswith(declaration) or f";{declaration}" in body


def _viewport_calc(pixels: int) -> re.Pattern[str]:
    return re.compile(rf"calc\(\s*100vh\s*-\s*{pixels}px\s*\)")


class TestKanbanNonScrollingLayout(unittest.TestCase):
    def test_body_locks_the_page_viewport(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                body = _rule_body(path.read_text(encoding="utf-8"), 'body[data-page="kanban"]')
                # _normalized() strips whitespace, so "height: 100dvh" -> "height:100dvh".
                self.assertTrue(
                    _has_decl(body, "height:100dvh"),
                    f"{path.name} must lock body height to the viewport",
                )
                self.assertIn("overflow:hidden", body, f"{path.name} must hide page overflow")
                self.assertIn(
                    "box-sizing:border-box",
                    body,
                    f"{path.name} must not inherit page box-sizing from console.css",
                )

    def test_wrap_fills_viewport_as_bounded_grid(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                body = _rule_body(path.read_text(encoding="utf-8"), 'body[data-page="kanban"] .wrap')
                self.assertIn("display:grid", body, f"{path.name} .wrap must be a grid container")
                self.assertTrue(
                    _has_decl(body, "height:100%"),
                    f"{path.name} .wrap must fill the locked body",
                )
                self.assertIn("min-height:0", body, f"{path.name} .wrap must be shrinkable")
                # "auto minmax(0, 1fr)" collapses to "autominmax(0,1fr)" after normalization.
                self.assertIn(
                    "grid-template-rows:autominmax(0,1fr)",
                    body,
                    f"{path.name} .wrap needs a header row plus a bounded content row",
                )

    def test_main_bounds_the_board_area(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                body = _rule_body(path.read_text(encoding="utf-8"), 'body[data-page="kanban"] main')
                self.assertIn("display:grid", body, f"{path.name} main must be a grid container")
                self.assertIn("min-height:0", body, f"{path.name} main must be shrinkable")
                self.assertIn("overflow:hidden", body, f"{path.name} main must not scroll itself")

    def test_board_shell_and_root_fill_available_height(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            css = path.read_text(encoding="utf-8")
            for selector in (".kb-board-shell", "#board-root"):
                with self.subTest(css=path.name, selector=selector):
                    body = _rule_body(css, selector)
                    self.assertTrue(
                        _has_decl(body, "height:100%"),
                        f"{path.name} {selector} must fill its row",
                    )
                    self.assertIn("min-height:0", body, f"{path.name} {selector} must be shrinkable")

    def test_kb_shell_is_a_bounded_grid(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                body = _rule_body(path.read_text(encoding="utf-8"), ".kb-shell")
                self.assertTrue(
                    _has_decl(body, "height:100%"),
                    f"{path.name} .kb-shell must fill the board shell",
                )
                self.assertIn("min-height:0", body, f"{path.name} .kb-shell must be shrinkable")
                self.assertIn(
                    "grid-template-rows:minmax(0,1fr)",
                    body,
                    f"{path.name} .kb-shell needs a single bounded content row",
                )

    def test_kb_shell_main_is_the_scroll_boundary(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                body = _rule_body(path.read_text(encoding="utf-8"), ".kb-shell-main")
                self.assertIn("display:flex", body, f"{path.name} .kb-shell-main must be a flex container")
                self.assertIn("min-height:0", body, f"{path.name} .kb-shell-main must be shrinkable")
                self.assertIn("overflow:hidden", body, f"{path.name} .kb-shell-main must clip overflow")
                self.assertIn(
                    "flex-direction:column",
                    body,
                    f"{path.name} .kb-shell-main must stack its rows in a column",
                )

    def test_edge_state_rule_is_scoped_to_shell_children(self) -> None:
        # The generic selector matcher compares only the final compound, which
        # cannot distinguish `> .kb-error` from a descendant/global rule, so
        # match the normalized rule text directly and tolerate declaration
        # order (assert each declaration independently).
        rule_re = re.compile(
            r"\.kb-shell-main>\.kb-error,\.kb-shell-main>\.kb-empty\{([^}]*)\}"
        )
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                normalized = _normalized(path.read_text(encoding="utf-8"))
                match = rule_re.search(normalized)
                self.assertIsNotNone(
                    match,
                    f"{path.name} lacks the direct-child .kb-error/.kb-empty rule",
                )
                assert match is not None  # narrow for type checkers
                selector, body = match.group(0).split("{", 1)[0], match.group(1)
                # `>` proves the rule is scoped to shell children, so drawer/modal
                # `.kb-error` and per-column `.kb-empty` keep their own layout.
                self.assertIn(
                    ">",
                    selector,
                    f"{path.name} edge-state rule must target direct children",
                )
                for declaration in ("min-height:0", "overflow:auto", "flex:01auto"):
                    self.assertIn(
                        declaration,
                        body,
                        f"{path.name} edge-state rule needs {declaration}",
                    )

    def test_kb_columns_own_one_shared_vertical_scroll(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            css = path.read_text(encoding="utf-8")
            with self.subTest(css=path.name):
                body = _rule_body(css, ".kb-columns")
                self.assertIn(
                    "overflow:auto",
                    body,
                    f"{path.name} .kb-columns must provide the single vertical scroll",
                )
                self.assertIn("min-height:0", body, f"{path.name} .kb-columns must be shrinkable")
                # "flex: 1 1 auto" collapses to "flex:11auto" after normalization.
                self.assertIn("flex:11auto", body, f"{path.name} .kb-columns must flex to fill its row")
                self.assertNotRegex(
                    css,
                    _viewport_calc(215),
                    f"{path.name} still sizes the board with a hard-coded viewport calc",
                )

    def test_kb_column_has_no_max_height(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                body = _all_rule_bodies(path.read_text(encoding="utf-8"), ".kb-column")
                self.assertNotIn("max-height", body, f"{path.name} .kb-column still caps its height")
                for declaration in (
                    "overflow-y:auto",
                    "overflow-y:scroll",
                    "overflow:auto",
                    "overflow:scroll",
                ):
                    self.assertNotIn(
                        declaration,
                        body,
                        f"{path.name} .kb-column must not scroll on its own ({declaration})",
                    )

    def test_kb_column_body_does_not_scroll_on_its_own(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                body = _all_rule_bodies(path.read_text(encoding="utf-8"), ".kb-column-body")
                for declaration in (
                    "overflow-y:auto",
                    "overflow-y:scroll",
                    "overflow:auto",
                    "overflow:scroll",
                ):
                    self.assertNotIn(
                        declaration,
                        body,
                        f"{path.name} .kb-column-body still scrolls per column ({declaration})",
                    )

    def test_kb_list_scrolls_within_the_board(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                body = _rule_body(path.read_text(encoding="utf-8"), ".kb-list")
                self.assertIn("overflow-y:auto", body, f"{path.name} .kb-list must scroll")
                self.assertIn("flex:11auto", body, f"{path.name} .kb-list must flex to fill its row")
                self.assertIn("min-height:0", body, f"{path.name} .kb-list must be shrinkable")

    def test_kb_sidebar_has_no_viewport_calc(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            css = path.read_text(encoding="utf-8")
            with self.subTest(css=path.name):
                body = _all_rule_bodies(css, ".kb-sidebar")
                self.assertNotIn(
                    "calc(100vh-24px)",
                    body,
                    f"{path.name} .kb-sidebar still clamps itself to the viewport",
                )
                self.assertNotRegex(
                    css,
                    _viewport_calc(24),
                    f"{path.name} still contains a sidebar viewport calc",
                )

    def test_kb_topbar_is_static(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            with self.subTest(css=path.name):
                body = _rule_body(path.read_text(encoding="utf-8"), ".kb-topbar")
                self.assertIn("position:static", body, f"{path.name} .kb-topbar must not stick or float")


if __name__ == "__main__":
    unittest.main()
