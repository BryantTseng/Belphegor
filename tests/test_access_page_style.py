"""Pin the signed access/proceed/setup pages to the shared console palette.

These pages are standalone HTML (they never link ``console.css``), so the only
thing keeping them visually consistent is ``page_theme``. These tests assert the
rendered markup uses the shared tokens/controls instead of the legacy palette.
Signing, routing, and auto-close behavior are covered elsewhere; this file is
presentation-only.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

import page_theme  # noqa: E402
from belphegor import approvals, intake, runtime  # noqa: E402
from providers import Task  # noqa: E402

LEGACY_ACCESS_VALUES = (
    "#1e2230",
    "#272c3b",
    "#4f7cff",
    "#8fb0ff",
    "#11141c",
    "#e6e6e6",
    # Retired GitHub-dark palette replaced by the Material 3 "Urban slate" roles.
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
)

LEGACY_SETUP_VALUES = (
    "#3c4359",
    "#11141c",
    "#e6e6e6",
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
)


def _fake_board() -> SimpleNamespace:
    return SimpleNamespace(
        get_task=lambda task_id: Task(id=task_id, title="Card"),
        task_url=lambda task_id: f"http://board/{task_id}",
    )


class TestAccessPageStyle(unittest.TestCase):
    def setUp(self) -> None:
        self.page = approvals.access_page("Title", "<p>Body</p>", button="Approve")

    def test_renders_every_shared_theme_token(self) -> None:
        for scheme, tokens in page_theme.THEME_SCHEMES.items():
            for name, value in tokens.items():
                with self.subTest(scheme=scheme, token=name):
                    self.assertIn(f"--{name}: {value};", self.page)

    def test_declares_both_schemes_and_the_theme_bootstrap(self) -> None:
        self.assertIn("color-scheme: light;", self.page)
        self.assertIn("color-scheme: dark;", self.page)
        self.assertIn(':root[data-theme="dark"] {', self.page)
        self.assertIn("@media (prefers-color-scheme: dark) {", self.page)
        self.assertIn('<script src="/static/theme.js"></script>', self.page)
        self.assertIn('<meta name="theme-color" content="#E2E1EB">', self.page)

    def test_uses_shared_primary_control_colors(self) -> None:
        self.assertIn(page_theme.PRIMARY_BG, self.page)
        self.assertIn(page_theme.PRIMARY_BORDER, self.page)
        self.assertIn(page_theme.BODY_FONT, self.page)

    def test_defines_setup_form_control_classes_and_focus_rules(self) -> None:
        self.assertIn(".access-select,.access-input{", self.page)
        self.assertIn(".access-select:focus,.access-input:focus{", self.page)
        self.assertIn(".access-note{", self.page)
        self.assertIn("button:focus-visible{", self.page)
        self.assertIn("button:hover{", self.page)

    def test_has_no_legacy_palette_values(self) -> None:
        for legacy in LEGACY_ACCESS_VALUES:
            self.assertNotIn(legacy, self.page)

    def test_self_hosted_noto_faces_and_m3_primary(self) -> None:
        self.assertEqual(self.page.count("@font-face"), 2)
        self.assertIn("--md-primary: #8A5A22;", self.page)
        self.assertIn("--md-primary: #BF8440;", self.page)

    def test_keeps_action_markup_and_auto_close_behavior(self) -> None:
        self.assertIn('<form method="post"><button type="submit">Approve</button></form>', self.page)
        self.assertIn("<main><h2>Title</h2><p>Body</p>", self.page)

        closing = approvals.access_page("Done", "<p>Bye</p>", auto_close_url="http://board/c1")
        self.assertIn("window.close()", closing)
        self.assertIn("http://board/c1", closing)


class TestSetupFormStyle(unittest.TestCase):
    def _render_setup(self) -> str:
        board = _fake_board()
        with mock.patch.object(intake, "sign_setup", return_value="sig"), \
                mock.patch.object(intake, "_session_of", return_value=None), \
                mock.patch.object(intake.workspace, "discover_repos",
                                  return_value={"repo": Path("/tmp/repo")}), \
                mock.patch.object(intake.workspace, "resolve_repo",
                                  return_value=(None, None)), \
                mock.patch.object(intake.workspace, "workspace_mode_of", return_value=None), \
                mock.patch.object(runtime, "BOARD", board, create=True), \
                mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode"), create=True):
            status, page = intake.handle_setup_click("GET", "t=c1&s=sig")
        self.assertEqual(status, 200)
        return page

    def test_setup_form_uses_shared_control_classes(self) -> None:
        page = self._render_setup()
        self.assertIn("<fieldset>", page)
        self.assertIn('class="access-select"', page)
        self.assertIn('class="access-input"', page)
        self.assertIn('class="access-note"', page)
        self.assertNotIn('style="', page)

    def test_setup_form_keeps_options_placeholder_and_button(self) -> None:
        page = self._render_setup()
        self.assertIn('<option value="" selected>None — board default target</option>', page)
        self.assertIn("The board decides the workspace", page)
        self.assertIn('<option value="repo">repo (/tmp/repo)</option>', page)
        self.assertIn('placeholder="Or custom git repo path (optional)"', page)
        self.assertIn("Save &amp; Start Opencode</button>", page)

    def test_setup_form_has_no_legacy_palette_values(self) -> None:
        page = self._render_setup()
        for legacy in LEGACY_SETUP_VALUES:
            self.assertNotIn(legacy, page)


if __name__ == "__main__":
    unittest.main()
