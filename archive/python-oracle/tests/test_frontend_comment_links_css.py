"""Guard the filled accent action pills for report/approval links in comments."""

from __future__ import annotations

import re
import unittest

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"

ACTION_PATHS = ("/report?", "/access?", "/proceed?")


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _normalized(css: str) -> str:
    return re.sub(r"\s+", "", css)


def _body(css: str, selector: str, path) -> str:
    """Normalized body of the first rule whose comma-separated selector list has ``selector``."""
    for match in re.finditer(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}", _strip_comments(css)):
        selectors = [part.strip() for part in match.group("selectors").split(",")]
        if selector in selectors:
            return _normalized(match.group("body"))
    raise AssertionError(f"{selector} rule not found in {path.name}")


def _selector_present(css: str, selector: str) -> bool:
    for match in re.finditer(r"(?P<selectors>[^{}]+)\{", _strip_comments(css)):
        selectors = [part.strip() for part in match.group("selectors").split(",")]
        if selector in selectors:
            return True
    return False


class TestCommentActionLinks(unittest.TestCase):
    def test_action_links_are_filled_accent_pills(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            css = path.read_text(encoding="utf-8")
            for suffix in ACTION_PATHS:
                selector = f'.kb-comment-body .kb-markdown a[href*="{suffix}"]'
                self.assertTrue(
                    _selector_present(css, selector),
                    f"{path.name} lost the comment action pill for {suffix}",
                )
                body = _body(css, selector, path)
                self.assertIn("background:var(--accent)", body, f"{path.name} {suffix} pill is not accent-filled")
                self.assertIn("border-radius:999px", body, f"{path.name} {suffix} pill is not rounded")
                self.assertIn("text-decoration:none", body, f"{path.name} {suffix} pill is underlined")
                self.assertIn(
                    "border:1pxsolidcolor-mix(insrgb,var(--accent)60%,var(--text))",
                    body,
                    f"{path.name} {suffix} pill border drifted",
                )
                self.assertIn("color:var(--md-on-primary)", body, f"{path.name} {suffix} pill text drifted")

    def test_action_links_have_hover_and_focus_states(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            css = path.read_text(encoding="utf-8")
            hover = f'.kb-comment-body .kb-markdown a[href*="/report?"]:hover'
            focus = f'.kb-comment-body .kb-markdown a[href*="/report?"]:focus-visible'
            self.assertTrue(_selector_present(css, hover), f"{path.name} lost the action pill hover")
            self.assertTrue(_selector_present(css, focus), f"{path.name} lost the action pill focus ring")
            self.assertIn(
                "background:color-mix(insrgb,var(--accent)88%,var(--text))",
                _body(css, hover, path),
                f"{path.name} hover is not brighter",
            )
            focus_body = _body(css, focus, path)
            self.assertIn(
                "outline:2pxsolidcolor-mix(insrgb,var(--accent)45%,var(--text))",
                focus_body,
                f"{path.name} focus outline drifted",
            )
            self.assertIn("outline-offset:2px", focus_body, f"{path.name} focus offset drifted")

    def test_deny_link_is_not_filled_accent(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            css = path.read_text(encoding="utf-8")
            selector = '.kb-comment-body .kb-markdown a[href*="a=deny"]'
            self.assertTrue(_selector_present(css, selector), f"{path.name} lost the deny pill variant")
            body = _body(css, selector, path)
            self.assertIn("background:transparent", body, f"{path.name} deny pill is still filled")
            self.assertIn("border-color:var(--border)", body, f"{path.name} deny pill border drifted")
            self.assertIn("color:var(--muted)", body, f"{path.name} deny pill text drifted")

    def test_action_pills_stay_scoped_to_comment_bodies(self) -> None:
        for path in (BOARD_CSS, BUNDLE_CSS):
            css = _strip_comments(path.read_text(encoding="utf-8"))
            for match in re.finditer(
                r"(?P<selectors>[^{}]+)\{[^{}]*background:var\(--accent\)[^{}]*\}", css
            ):
                for part in match.group("selectors").split(","):
                    part = part.strip()
                    if "a[href*=" in part:
                        self.assertIn(
                            ".kb-comment-body",
                            part,
                            f"{path.name} styles action links outside comment bubbles: {part}",
                        )


if __name__ == "__main__":
    unittest.main()
