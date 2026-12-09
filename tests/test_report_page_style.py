"""Pin the standalone report page to the shared page theme / console palette."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from page_theme import (  # noqa: E402
    BODY_FONT,
    CONTROL_BG,
    PRIMARY_BG,
    THEME_SCHEMES,
    THEME_TOKENS,
)
from report import render_report_page  # noqa: E402

LEGACY_VALUES = (
    "#10131c",
    "#374057",
    "#151822",
    "#1e2331",
    "#252b3b",
    "#333b50",
    "#5b82ff",
    "#e8ecf4",
    "#9aa4bd",
    # Retired GitHub-dark palette replaced by the Material 3 roles.
    "#0d1117",
    "#161b22",
    "#30363d",
    "#58a6ff",
    "#8b949e",
    "#e6edf3",
    "#0b0f14",
    "#1f2937",
    "#1f6feb",
    "#388bfd",
    "#21262d",
    # Retired "Urban slate" Material 3 palette.
    "#161211",
    "#a9bbd6",
    "#17273b",
    "#3a4c66",
    "#d6e3ff",
    "#54443b",
    "#2d2725",
)

STYLE_RE = re.compile(r"<style>(?P<css>.*?)</style>", re.DOTALL)
VAR_USE_RE = re.compile(r"var\(\s*--([\w-]+)\s*\)")
VAR_DEF_RE = re.compile(r"--([\w-]+)\s*:")


def _render() -> str:
    questions = [
        {
            "id": "q1",
            "prompt": "Pick one",
            "options": [
                {"label": "Alpha", "recommended": True},
                {"label": "Beta", "recommended": False},
            ],
            "multi": False,
        }
    ]
    return render_report_page(
        {
            "task_id": "style-1",
            "title": "Style report",
            "status": "NEEDS_INPUT",
            "raw_markdown": "## TL;DR\nHello.\n\n```python\nprint('hi')\n```\n",
            "questions": questions,
            "attachments": [{"name": "arch.png", "url": "http://localhost/arch.png"}],
        },
        card_url="http://localhost/cards/style-1",
        still_open=True,
    )


def _css(page: str) -> str:
    match = STYLE_RE.search(page)
    if match is None:
        raise AssertionError("report page has no inline <style> block")
    return match.group("css")


def _rule(css: str, selector: str) -> str:
    """Return the declaration body of the first exact `selector { ... }` rule."""
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    if match is None:
        raise AssertionError(f"missing rule for {selector!r}")
    return match.group(1)


def _decl(rule: str, prop: str) -> str | None:
    match = re.search(re.escape(prop) + r"\s*:\s*([^;]+);", rule)
    return match.group(1).strip() if match else None


class ReportPageStyleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.page = _render()
        cls.css = _css(cls.page)

    def test_shared_theme_tokens_are_all_declared(self) -> None:
        for scheme, tokens in THEME_SCHEMES.items():
            for name, value in tokens.items():
                with self.subTest(scheme=scheme, token=name):
                    self.assertIn(f"--{name}: {value};", self.css)

    def test_every_var_reference_resolves(self) -> None:
        defined = set(THEME_TOKENS) | set(THEME_SCHEMES["dark"])
        defined |= set(VAR_DEF_RE.findall(self.css))
        used = set(VAR_USE_RE.findall(self.css))
        self.assertTrue(used, "expected the page to use CSS variables")
        self.assertEqual(sorted(used - defined), [])

    def test_declares_both_schemes_and_the_theme_bootstrap(self) -> None:
        self.assertIn("color-scheme: light;", self.css)
        self.assertIn("color-scheme: dark;", self.css)
        self.assertIn(':root[data-theme="dark"] {', self.css)
        self.assertIn("@media (prefers-color-scheme: dark) {", self.css)
        self.assertIn('<script src="/static/theme.js"></script>', self.page)
        self.assertIn('<meta name="theme-color" content="#E2E1EB">', self.page)

    def test_legacy_palette_is_gone(self) -> None:
        for legacy in LEGACY_VALUES:
            with self.subTest(value=legacy):
                self.assertNotIn(legacy, self.css)
        self.assertNotIn("--surface:", self.css)
        self.assertNotIn("--amber:", self.css)

    def test_self_hosted_noto_faces_and_m3_primary(self) -> None:
        self.assertEqual(self.page.count("@font-face"), 2)
        self.assertIn("--md-primary: #8A5A22;", self.css)
        self.assertIn("--md-primary: #BF8440;", self.css)

    def test_body_uses_shared_noto_font_stack(self) -> None:
        self.assertIn(f"font: 16px/1.5 {BODY_FONT};", self.css)
        body = _rule(self.css, "body")
        self.assertIn("Noto Sans", body)

    def test_report_body_matches_panel_typography(self) -> None:
        body = _rule(self.css, ".report-body")
        self.assertEqual(_decl(body, "font-size"), ".86rem")
        self.assertEqual(_decl(body, "background"), "var(--card)")
        link = _rule(self.css, ".report-body a")
        self.assertEqual(_decl(link, "color"), "var(--accent)")

    def test_radio_and_checkbox_controls_use_auto_width_and_accent(self) -> None:
        rules = re.findall(
            r'[^{}]*input\[type="(?:radio|checkbox)"\][^{}]*\{[^}]*\}', self.css
        )
        self.assertTrue(rules, "missing radio/checkbox styling")
        combined = " ".join(rules)
        self.assertRegex(combined, r"width\s*:\s*auto")
        self.assertRegex(combined, r"accent-color\s*:\s*var\(--accent\)")

    def test_focus_rules_exist(self) -> None:
        self.assertRegex(self.css, r":focus-visible|:focus\b")

    def test_button_variants_use_shared_control_colors(self) -> None:
        primary = _rule(self.css, ".btn-primary")
        self.assertEqual(_decl(primary, "background"), PRIMARY_BG)
        secondary = _rule(self.css, ".btn-secondary")
        self.assertEqual(_decl(secondary, "background"), CONTROL_BG)

    def test_question_and_attachment_cards_use_input_surface(self) -> None:
        self.assertEqual(_decl(_rule(self.css, ".q-card"), "background"), "var(--input)")
        self.assertEqual(_decl(_rule(self.css, ".att-card"), "background"), "var(--input)")

    def test_mermaid_render_restores_source_as_text(self) -> None:
        # Agent-authored markdown must never be re-parsed as HTML on re-render.
        self.assertIn("node.textContent = node.dataset.src;", self.page)
        self.assertNotIn("node.innerHTML = node.dataset.src", self.page)
        self.assertIn("removeAttribute('data-processed')", self.page)
        self.assertIn("mermaid.run(", self.page)

    def test_lightbox_uses_a_fixed_white_matte(self) -> None:
        stage = _rule(self.css, "#lightbox-stage img, #lightbox-stage svg")
        self.assertEqual(_decl(stage, "background"), "#fff")
        self.assertIn(
            "background: color-mix(in srgb, var(--md-scrim) 90%, transparent);",
            self.css,
            "the always-dark lightbox scrim must stay on the shared scrim token",
        )
        self.assertIn("intentionally always dark", self.css)

    def test_required_contracts_are_preserved(self) -> None:
        # Lightbox CSS + markup + delegated JS selector.
        for needle in (
            "#lightbox {",
            "#lightbox.open",
            "#lightbox-stage img",
            "cursor: zoom-in",
            'id="lightbox"',
            'id="lightbox-stage"',
            'id="lightbox-close"',
            'id="lightbox-hint"',
            ".report-body img, .diagram-img, .mermaid-wrap svg, .att-card img",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.page)
        # Q&A submit buttons keep their inline flex order.
        for needle in (
            'style="order:1">Approve &amp; Implement',
            'style="order:2">Submit Answers Only',
            'style="order:3">Use Defaults &amp; Implement',
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.page)


if __name__ == "__main__":
    unittest.main()
