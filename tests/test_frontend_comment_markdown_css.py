"""Guard the approved comment-bubble layout and comment-scoped markdown typography.

Comments are wider (94%, 96% on phones), top-align their avatar with the author
row, and render generated report/access comments with compact section headings,
soft dividers, tightened lists, and muted emphasis. Every new markdown rule must
stay prefixed with ``.kb-comment-body`` so the card description and the report
panel keep their existing markdown styling.

The source assertions run against ``frontend/src/styles/board.css`` and pass
immediately. The bundle assertions run against the committed Vite stylesheet and
intentionally fail until the integrator rebuilds ``console/static/kanban`` (the
same regression-guard style as ``test_frontend_status_colors.py``).
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_comment_markdown_css`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_RULE_RE = re.compile(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}")

# Markdown constructs that only the comment typography block may restyle. The
# global ``.kb-markdown p/code/pre/a/img`` rules predate this block and stay as-is.
_COMMENT_SCOPED_TAGS = ("h1", "h2", "h3", "h4", "hr", "ul", "ol", "li", "blockquote", "em")

# A tag selector must be a real simple selector: at the start of the part or
# after a combinator, and not the prefix of a longer name (``.kb-markdownh3``).
# Match against the raw selector, never the whitespace-compacted form.
_TAG_SELECTOR_RE = re.compile(
    r"(?:^|[\s>+~])(" + "|".join(_COMMENT_SCOPED_TAGS) + r")(?![\w-])"
)

ACTION_PATH = "/access?"


def _strip_comments(css: str) -> str:
    return _COMMENT_RE.sub("", css)


def _normalized(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _loose(text: str) -> str:
    """Whitespace-free and tolerant of esbuild dropping leading zeros (.92rem)."""
    return re.sub(r"(?<![\d.])0\.(\d)", r".\1", _normalized(text))


def _selector_parts(selector_group: str) -> list[str]:
    return [part.strip() for part in selector_group.split(",")]


def _rule_bodies(css: str, selector: str) -> list[str]:
    """Bodies of every rule whose comma-separated selector list contains ``selector``."""
    bodies: list[str] = []
    for match in _RULE_RE.finditer(_strip_comments(css)):
        if selector in _selector_parts(match.group("selectors")):
            bodies.append(match.group("body"))
    return bodies


def _selector_bodies(css: str, needle: str) -> list[str]:
    """Bodies of rules whose selector text contains ``needle`` as a substring."""
    compact = _normalized(needle)
    bodies: list[str] = []
    for match in _RULE_RE.finditer(_strip_comments(css)):
        if compact in _normalized(match.group("selectors")):
            bodies.append(match.group("body"))
    return bodies


def _styles_markdown_tag(selector_part: str) -> str | None:
    """Return the comment-scoped markdown tag a raw selector part targets.

    Runs on the un-compacted selector: whitespace is the descendant combinator,
    so stripping it turned ``.kb-markdown h3`` into ``.kb-markdownh3`` and made
    every tag probe miss (only the ``:has(`` branch matched).
    """
    match = _TAG_SELECTOR_RE.search(selector_part)
    return match.group(1) if match else None


def _markdown_tag_rule_sweep(css: str) -> tuple[set[str], set[str], list[str]]:
    """Audit every ``.kb-markdown`` tag rule; return seen parts, seen tags, violations.

    ``.kb-report-main .kb-markdown h1..h4`` predate the comment typography block
    and own the report panel on purpose, so that surface is skipped; any other
    tag rule must be scoped to ``.kb-comment-body``.
    """
    seen: set[str] = set()
    tags: set[str] = set()
    violations: list[str] = []
    for match in _RULE_RE.finditer(_strip_comments(css)):
        for part in _selector_parts(match.group("selectors")):
            compact = _normalized(part)
            if ".kb-markdown" not in compact:
                continue
            if compact.startswith(".kb-report-main"):
                continue
            tag = _styles_markdown_tag(part)
            if tag is None and ":has(" not in compact:
                continue
            seen.add(part)
            if tag is not None:
                tags.add(tag)
            if ".kb-comment-body" not in compact:
                violations.append(part)
    return seen, tags, violations


def _require_body(css: str, selector: str, path: Path) -> str:
    bodies = _rule_bodies(css, selector)
    if not bodies:
        raise AssertionError(f"{selector} rule not found in {path.name}")
    return _loose("\n".join(bodies))


def _require_selector_body(css: str, needle: str, path: Path) -> str:
    bodies = _selector_bodies(css, needle)
    if not bodies:
        raise AssertionError(f"{needle} rule not found in {path.name}")
    return _loose("\n".join(bodies))


def _mobile_bubble_body(css: str, path: Path) -> str:
    match = re.search(
        r"@media\s*\(max-width:\s*640px\)\s*\{[^{}]*\.kb-comment-bubble\s*\{([^}]*)\}",
        _strip_comments(css),
    )
    if match is None:
        raise AssertionError(f"{path.name} lost the mobile comment-bubble rule")
    return _loose(match.group(1))


class _CommentMarkdownChecks:
    """Assertions shared by the source stylesheet and the committed bundle."""

    path: Path
    css: str

    def test_bubble_is_wider(self) -> None:
        bubble = _require_body(self.css, ".kb-comment-bubble", self.path)
        self.assertIn(
            "max-width:min(94%,680px)",
            bubble,
            f"{self.path.name} comment bubble is not 94% wide",
        )
        mobile = _mobile_bubble_body(self.css, self.path)
        self.assertIn("max-width:96%", mobile, f"{self.path.name} mobile bubble is not 96%")

    def test_lane_top_aligns_avatar_with_author_row(self) -> None:
        lane = _require_body(self.css, ".kb-comment", self.path)
        self.assertIn(
            "align-items:flex-start",
            lane,
            f"{self.path.name} comment lanes still bottom-align the avatar",
        )
        avatar = _require_body(self.css, ".kb-comment-avatar", self.path)
        self.assertIn("margin-top:2px", avatar, f"{self.path.name} avatar lost its top offset")
        head = _require_body(self.css, ".kb-comment-head", self.path)
        self.assertIn("margin-bottom:6px", head, f"{self.path.name} author row is too tight")

    def test_heading_rules_are_compact_sections(self) -> None:
        for tag in ("h1", "h2", "h3", "h4"):
            body = _require_selector_body(
                self.css, f".kb-comment-body .kb-markdown {tag}", self.path
            )
            self.assertIn("margin:10px06px", body, f"{self.path.name} {tag} margins drifted")
            self.assertIn("font-size:.92rem", body, f"{self.path.name} {tag} size drifted")
            self.assertIn("font-weight:600", body, f"{self.path.name} {tag} weight drifted")
            self.assertIn("line-height:1.35", body, f"{self.path.name} {tag} line-height drifted")
            self.assertIn("color:var(--text)", body, f"{self.path.name} {tag} color drifted")

    def test_dividers_lists_and_emphasis(self) -> None:
        hr = _require_selector_body(self.css, ".kb-comment-body .kb-markdown hr", self.path)
        self.assertIn("margin:10px0", hr, f"{self.path.name} hr margins drifted")
        self.assertIn("border:0", hr, f"{self.path.name} hr kept the browser bevel")
        self.assertIn("border-top:1pxsolidvar(--border)", hr, f"{self.path.name} hr divider drifted")

        for tag in ("ul", "ol"):
            body = _require_selector_body(
                self.css, f".kb-comment-body .kb-markdown {tag}", self.path
            )
            self.assertIn("margin:008px", body, f"{self.path.name} {tag} margins drifted")
            self.assertIn(
                "padding-left:18px",
                body,
                f"{self.path.name} {tag} kept the 40px browser indent",
            )

        li = _require_selector_body(self.css, ".kb-comment-body .kb-markdown li", self.path)
        self.assertIn("margin:2px0", li, f"{self.path.name} li rhythm drifted")

        quote = _require_selector_body(
            self.css, ".kb-comment-body .kb-markdown blockquote", self.path
        )
        self.assertIn("border-left:3pxsolidvar(--border)", quote, f"{self.path.name} quote lost its rule")
        self.assertIn("color:var(--muted)", quote, f"{self.path.name} quote is not muted")

        em = _require_selector_body(self.css, ".kb-comment-body .kb-markdown em", self.path)
        self.assertIn("color:var(--muted)", em, f"{self.path.name} emphasis is not muted")

    def test_bubble_edges_and_action_row(self) -> None:
        first = _require_selector_body(
            self.css, ".kb-comment-body .kb-markdown>:first-child", self.path
        )
        self.assertIn("margin-top:0", first, f"{self.path.name} first comment block keeps a gap")
        last = _require_selector_body(
            self.css, ".kb-comment-body .kb-markdown>:last-child", self.path
        )
        self.assertIn("margin-bottom:0", last, f"{self.path.name} last comment block keeps a gap")

        row = _require_selector_body(
            self.css, f'.kb-comment-body .kb-markdownp:has(>a[href*="{ACTION_PATH}"])', self.path
        )
        self.assertIn("display:flex", row, f"{self.path.name} approve/deny row is not a flex row")
        self.assertIn("flex-wrap:wrap", row, f"{self.path.name} approve/deny row cannot wrap")
        self.assertIn("align-items:center", row, f"{self.path.name} approve/deny row is misaligned")
        self.assertIn("gap:8px", row, f"{self.path.name} approve/deny pills have uneven spacing")

    def test_new_markdown_rules_stay_comment_scoped(self) -> None:
        seen, tags, violations = _markdown_tag_rule_sweep(self.css)
        self.assertTrue(seen, f"{self.path.name} has no comment markdown typography rules")
        # The sweep is only meaningful if it actually sees tag selectors; the
        # old whitespace-compacted probe silently matched none of them.
        self.assertTrue(
            tags,
            f"{self.path.name} sweep visited no tag selectors (inert scoping guard)",
        )
        self.assertLessEqual(
            set(_COMMENT_SCOPED_TAGS),
            tags,
            f"{self.path.name} sweep missed tag selectors: {set(_COMMENT_SCOPED_TAGS) - tags}",
        )
        self.assertEqual(
            violations,
            [],
            f"{self.path.name} restyles markdown outside comment bubbles: {violations}",
        )

    def test_scoping_sweep_flags_unscoped_synthetic_selector(self) -> None:
        # Predicate self-check: a tag rule without .kb-comment-body must be caught.
        synthetic = ".kb-markdown h3 { margin: 10px 0 6px; }"
        seen, tags, violations = _markdown_tag_rule_sweep(synthetic)
        self.assertEqual(seen, {".kb-markdown h3"})
        self.assertEqual(tags, {"h3"})
        self.assertEqual(violations, [".kb-markdown h3"])

        # ...and the compacted form alone is not mistaken for a tag selector.
        self.assertIsNone(_styles_markdown_tag(".kb-markdownh3"))
        self.assertEqual(_styles_markdown_tag(".kb-markdown > hr"), "hr")

    def test_action_pills_are_not_shadowed(self) -> None:
        css = _strip_comments(self.css)
        pill = '.kb-comment-body .kb-markdown a[href*="/report?"]'
        occurrences = sum(
            1
            for match in _RULE_RE.finditer(css)
            if pill in _selector_parts(match.group("selectors"))
        )
        self.assertEqual(
            occurrences,
            1,
            f"{self.path.name} defines the report pill more than once; the first rule wins",
        )
        for match in _RULE_RE.finditer(css):
            if "background:#1f6feb" not in _normalized(match.group("body")):
                continue
            for part in _selector_parts(match.group("selectors")):
                if "a[href*=" in part:
                    self.assertIn(
                        ".kb-comment-body",
                        part,
                        f"{self.path.name} fills a link outside comment bubbles: {part}",
                    )


class TestCommentMarkdownSource(_CommentMarkdownChecks, unittest.TestCase):
    """Hand-written stylesheet assertions (pass before the bundle rebuild)."""

    path = BOARD_CSS
    css = BOARD_CSS.read_text(encoding="utf-8")


class TestCommentMarkdownBundle(_CommentMarkdownChecks, unittest.TestCase):
    """Committed bundle assertions; these pass once the integrator rebuilds it."""

    path = BUNDLE_CSS
    css = BUNDLE_CSS.read_text(encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
