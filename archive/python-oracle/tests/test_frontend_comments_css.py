"""Guard the native /kanban chat-style comment lanes, tint, and timestamps."""

from __future__ import annotations

import re
import unittest

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"
CONSOLE_CSS = ROOT / "console" / "static" / "console.css"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
TYPES = ROOT / "frontend" / "src" / "types.ts"

_TOKEN_RE = re.compile(r"--(?P<name>[\w-]+)\s*:\s*(?P<value>[^;]+);")
_LIGHT_RE = re.compile(r"(?m)^:root\s*\{(?P<body>[^}]*)\}", re.DOTALL)
_DARK_RE = re.compile(
    r'(?m)^:root\[data-theme="dark"\]\s*\{(?P<body>[^}]*)\}', re.DOTALL
)


def _rgb(hex_color: str) -> tuple[int, int, int]:
    value = hex_color.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


def _blend(
    foreground: tuple[int, int, int],
    alpha: float,
    background: tuple[int, int, int],
) -> tuple[float, float, float]:
    return tuple(alpha * fg + (1 - alpha) * bg for fg, bg in zip(foreground, background))


def _luminance(rgb: tuple[float, float, float]) -> float:
    def linearize(channel: float) -> float:
        channel /= 255.0
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (linearize(channel) for channel in rgb)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    light, dark = _luminance(a), _luminance(b)
    hi, lo = max(light, dark), min(light, dark)
    return (hi + 0.05) / (lo + 0.05)


def _console_tokens(scheme: str) -> dict[str, str]:
    css = CONSOLE_CSS.read_text(encoding="utf-8")
    match = (_LIGHT_RE if scheme == "light" else _DARK_RE).search(css)
    if match is None:
        raise AssertionError(f"console.css has no {scheme} token block")
    return {
        item.group("name"): item.group("value").strip()
        for item in _TOKEN_RE.finditer(match.group("body"))
    }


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
            # Tertiary supplies the tint/border; the ink is a separate AA token
            # (#6b4a1a light, #e2e1eb dark) so the warm identity still flips.
            self.assertRegex(
                css,
                r"--kb-comment-agent:\s*#(?:6b4a1a|e2e1eb)",
                f"{path.name} agent ink is not the scheme-aware AA value",
            )
            self.assertIn("var(--md-tertiary)", css, f"{path.name} lost the tertiary tint source")
            bubble_bodies = _selector_bodies(css, ".kb-comment--agent .kb-comment-bubble")
            self.assertTrue(bubble_bodies, f"{path.name} has no agent bubble rule")
            combined = _normalized("".join(bubble_bodies))
            self.assertIn("var(--kb-comment-agent", combined, f"{path.name} agent bubble ignores the agent token")

    def test_agent_comment_ink_reaches_wcag_aa_on_its_tint(self) -> None:
        css = re.sub(r"/\*.*?\*/", "", BOARD_CSS.read_text(encoding="utf-8"), flags=re.S)
        light = re.search(
            r"--kb-comment-agent:\s*(#[0-9a-fA-F]{6})",
            _require_body(css, ".kb-comments", BOARD_CSS),
        )
        dark = re.search(
            r"--kb-comment-agent:\s*(#[0-9a-fA-F]{6})",
            _require_body(css, ':root[data-theme="dark"] .kb-comments', BOARD_CSS),
        )
        media = re.search(
            r"--kb-comment-agent:\s*(#[0-9a-fA-F]{6})",
            _require_body(css, ":root:not([data-theme]) .kb-comments", BOARD_CSS),
        )
        self.assertIsNotNone(light, "missing light agent ink")
        self.assertIsNotNone(dark, "missing explicit-dark agent ink")
        self.assertIsNotNone(media, "missing OS-dark agent ink")
        assert light is not None and dark is not None and media is not None
        self.assertEqual(dark.group(1).lower(), media.group(1).lower())

        for scheme, ink in (("light", light.group(1)), ("dark", dark.group(1))):
            tokens = _console_tokens(scheme)
            tint = _blend(
                _rgb(tokens["md-tertiary"]),
                0.12,
                _rgb(tokens["md-surface-container-low"]),
            )
            ratio = _contrast(_rgb(ink), tint)
            with self.subTest(scheme=scheme):
                self.assertGreaterEqual(
                    ratio,
                    4.5,
                    f"{scheme} agent ink {ink} is {ratio:.2f}:1 on its 12% tint",
                )

    def test_agent_ink_is_shared_by_name_role_and_avatar(self) -> None:
        css = re.sub(r"/\*.*?\*/", "", BOARD_CSS.read_text(encoding="utf-8"), flags=re.S)
        for selector in (
            ".kb-comment--agent .kb-comment-author",
            ".kb-comment--agent .kb-comment-role",
            ".kb-comment--agent .kb-comment-avatar",
        ):
            with self.subTest(selector=selector):
                self.assertIn(
                    "color:var(--kb-comment-agent)",
                    _require_body(css, selector, BOARD_CSS),
                    f"{selector} does not use the scheme-aware agent ink",
                )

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
