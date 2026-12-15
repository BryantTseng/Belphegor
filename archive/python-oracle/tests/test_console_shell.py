"""Tests for the shared console shell after the board-first re-entry.

The board is the entry point, so the overview nav item and the header action
buttons (Open Board / Refresh / Restart Bridge / Stop Bridge) are gone. The
shared ``common.js`` no longer wires page-level refresh hooks or service
actions.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import console  # noqa: E402
from console.assets import resolve_static  # noqa: E402


class TestShellHasNoHeaderActions(unittest.TestCase):
    def test_rendered_pages_drop_header_action_buttons(self):
        for name in ("kanban", "boards"):
            with self.subTest(page=name):
                html = console.render(name)
                for label in ("Open Board", "Restart Bridge", "Stop Bridge"):
                    with self.subTest(page=name, label=label):
                        self.assertNotIn(label, html)
                self.assertNotIn('class="actions"', html)

    def test_rendered_pages_drop_overview_nav(self):
        for name in ("kanban", "boards"):
            with self.subTest(page=name):
                html = console.render(name)
                self.assertNotIn(">Overview<", html)
                self.assertNotIn('<a href="/"', html)

    def test_board_nav_link_is_present(self):
        for name in ("kanban", "boards"):
            with self.subTest(page=name):
                html = console.render(name)
                self.assertIn('<a href="/kanban"', html)
                self.assertIn(">Board<", html)

    def test_board_is_first_nav_item(self):
        html = console.render("kanban")
        nav_start = html.index('class="nav"')
        nav_end = html.index("</nav>", nav_start)
        nav = html[nav_start:nav_end]
        first_link = nav.index("<a href=")
        self.assertTrue(nav[first_link:].startswith('<a href="/kanban"'))


class TestCommonJsHasNoDeadHooks(unittest.TestCase):
    def test_common_js_drops_header_button_helpers(self):
        status, _content_type, js = resolve_static("/static/common.js")
        self.assertEqual(status, 200)
        for dead in ("serviceAction", "refreshAll", "setPageRefresh", "board-link"):
            with self.subTest(symbol=dead):
                self.assertNotIn(dead, js)
        # The helpers the pages still rely on must remain.
        self.assertIn("window.Console", js)
        self.assertIn("refreshStatus", js)


if __name__ == "__main__":
    unittest.main()
