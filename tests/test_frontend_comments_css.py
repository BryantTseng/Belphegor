"""Guard the native /kanban chat-style comment lanes, tint, and timestamps."""

from __future__ import annotations

import re
import unittest

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
TYPES = ROOT / "frontend" / "src" / "types.ts"


def _rule_bodies(css: str, selector: str) -> list[str]:
    """Bodies of every rule whose comma-separated selector list contains ``selector``.

    Works for both hand-written CSS and the minified Vite bundle, and keeps grouped
    selectors (``.kb-comment--agent, .kb-comment--other``) discoverable.
    """
    bodies: list[str] = []
    for match in re.finditer(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}", css):
        selectors = [part.strip() for part in match.group("selectors").split(",")]
        if selector in selectors:
            bodies.append(match.group("body"))
    return bodies


def _normalized(body: str) -> str:
    return re.sub(r"\s+", "", body)


def _selector_bodies(css: str, needle: str) -> list[str]:
    """Bodies of rules whose selector list contains ``needle`` as a substring."""
    bodies: list[str] = []
    for match in re.finditer(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}", css):
        if needle in match.group("selectors"):
            bodies.append(match.group("body"))
    return bodies


def _require_body(css: str, selector: str, path) -> str:
    bodies = _rule_bodies(css, selector)
    if not bodies:
        raise AssertionError(f"{selector} rule not found in {path.name}")
    return _normalized("\n".join(bodies))


class TestChatStyleComments(unittest.TestCase):
    def test_self_lane_is_right_aligned(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            body = _require_body(path.read_text(encoding="utf-8"), ".kb-comment--self", path)
            self.assertIn("flex-direction:row-reverse", body, f"{path.name} self lane is not reversed")
            # row-reverse makes main-start the right edge, so flex-start packs right.
            self.assertIn("justify-content:flex-start", body, f"{path.name} self lane is not right-aligned")

    def test_agent_lane_is_left_aligned(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            body = _require_body(path.read_text(encoding="utf-8"), ".kb-comment--agent", path)
            self.assertIn("justify-content:flex-start", body, f"{path.name} agent lane is not left-aligned")

    def test_agent_lane_uses_scoped_violet(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            css = path.read_text(encoding="utf-8")
            self.assertIn("--kb-comment-agent", css, f"{path.name} lost the scoped agent token")
            # The scoped accent resolves to the scheme-aware tertiary role, so the
            # violet/warm agent identity flips with the light/dark palette.
            self.assertRegex(
                css,
                r"--kb-comment-agent:\s*var\(--md-tertiary\)",
                f"{path.name} agent accent is not scheme-aware",
            )
            bubble_bodies = _selector_bodies(css, ".kb-comment--agent .kb-comment-bubble")
            self.assertTrue(bubble_bodies, f"{path.name} has no agent bubble rule")
            combined = _normalized("".join(bubble_bodies))
            self.assertIn("var(--kb-comment-agent", combined, f"{path.name} agent bubble ignores the violet token")

    def test_bubble_is_bounded_and_rounded(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            body = _require_body(path.read_text(encoding="utf-8"), ".kb-comment-bubble", path)
            self.assertIn("max-width:", body, f"{path.name} bubble has no max-width")
            self.assertIn("border-radius:", body, f"{path.name} bubble has no border-radius")

    def test_drawer_maps_variants_and_timestamps(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("kb-comment--${variant}", source, "comment bubble no longer maps a lane variant")
        self.assertIn("fmtRelative", source, "comment header no longer renders a relative timestamp")

    def test_comment_type_carries_author_metadata(self) -> None:
        source = TYPES.read_text(encoding="utf-8")
        match = re.search(r"interface\s+CardComment\s*\{(?P<body>[^}]*)\}", source)
        if match is None:
            raise AssertionError("CardComment interface not found")
        body = match.group("body")
        self.assertIn("created_at", body, "CardComment lost created_at")
        self.assertIn("is_self", body, "CardComment lost is_self")


if __name__ == "__main__":
    unittest.main()
