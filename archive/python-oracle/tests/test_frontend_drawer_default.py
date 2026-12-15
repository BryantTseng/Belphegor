"""Source-only guard for the card drawer's default Comments tab.

Intentionally inspects the frontend source (not the rebuilt bundle), so it
passes before the integrator regenerates ``console/static/kanban``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_drawer_default`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"


def _read_drawer() -> str:
    return CARD_DRAWER.read_text(encoding="utf-8")


def _tabs_block(source: str) -> str:
    match = re.search(r"const TABS[^=]*=\s*\[(.*?)\];", source, re.S)
    if match is None:
        raise AssertionError("could not locate the TABS array in CardDrawer.tsx")
    return match.group(1)


class TestDrawerDefaultTab(unittest.TestCase):
    def test_default_tab_constant_is_comments(self) -> None:
        source = _read_drawer()
        self.assertIn('const DEFAULT_TAB: Tab = "comments";', source)

    def test_tab_state_starts_on_the_default(self) -> None:
        source = _read_drawer()
        self.assertIn("useState<Tab>(DEFAULT_TAB)", source)

    def test_comments_is_the_first_tab(self) -> None:
        block = _tabs_block(_read_drawer())
        comments = re.search(r'\{\s*id:\s*"comments"', block)
        details = re.search(r'\{\s*id:\s*"details"', block)
        self.assertIsNotNone(comments, "TABS is missing the comments entry")
        self.assertIsNotNone(details, "TABS is missing the details entry")
        self.assertLess(
            comments.start(),
            details.start(),
            "comments must be listed before details in TABS",
        )
        first_entry = re.search(r'\{\s*id:\s*"([^"]+)"', block)
        self.assertIsNotNone(first_entry)
        self.assertEqual(first_entry.group(1), "comments")

    def test_card_switch_resets_to_the_default_tab(self) -> None:
        source = _read_drawer()
        effect = re.search(
            r"useEffect\(\s*\(\)\s*=>\s*\{(.*?)\}\s*,\s*\[cardId\]\s*\)",
            source,
            re.S,
        )
        self.assertIsNotNone(effect, "could not locate the [cardId] effect")
        self.assertIn("setTab(DEFAULT_TAB)", effect.group(1))


if __name__ == "__main__":
    unittest.main()
