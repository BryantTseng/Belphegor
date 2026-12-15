"""Source-only guard for editing a card's description from the drawer.

The native board's **Details** tab renders the description as Markdown and
offers an inline editor that POSTs to ``/api/kanban/edit``. Intentionally
inspects the frontend source (not the rebuilt bundle), so it passes before the
integrator regenerates ``console/static/kanban``.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_card_edit`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

API = ROOT / "frontend" / "src" / "api.ts"
TYPES = ROOT / "frontend" / "src" / "types.ts"
BOARD_PAGE = ROOT / "frontend" / "src" / "BoardPage.tsx"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
README = ROOT / "README.md"


class TestCardEditApi(unittest.TestCase):
    def test_api_exports_update_card(self) -> None:
        source = API.read_text(encoding="utf-8")
        self.assertIn("export function updateCard", source)

    def test_api_posts_to_the_edit_route(self) -> None:
        source = API.read_text(encoding="utf-8")
        self.assertIn("/api/kanban/edit", source)
        # The helper must POST, not GET, since editing is a mutation.
        start = source.index("export function updateCard")
        body = source[start : start + 400]
        self.assertIn('method: "POST"', body)

    def test_types_define_update_card_input(self) -> None:
        source = TYPES.read_text(encoding="utf-8")
        self.assertIn("interface UpdateCardInput", source)
        self.assertIn("card_id", source)
        self.assertIn("description?: string", source)


class TestCardEditWiring(unittest.TestCase):
    def test_board_page_wires_edit_mutation(self) -> None:
        source = BOARD_PAGE.read_text(encoding="utf-8")
        self.assertIn("editMutation", source)
        self.assertIn("mutationFn: updateCard", source)
        self.assertIn("onEdit", source)

    def test_drawer_accepts_on_edit_and_limits_length(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("onEdit", source)
        self.assertIn("maxLength={20000}", source)
        self.assertIn("kb-description-editor", source)


class TestCardEditDocs(unittest.TestCase):
    def test_readme_documents_editing_the_description(self) -> None:
        source = README.read_text(encoding="utf-8")
        # The Native Board section must describe the Details-tab editor, its
        # API route, and the preserved session tag.
        self.assertIn("drawer's **Details** tab shows the full description", source)
        self.assertIn("POST /api/kanban/edit", source)
        self.assertIn("session tag", source)
        self.assertIn("preserved", source)


if __name__ == "__main__":
    unittest.main()
