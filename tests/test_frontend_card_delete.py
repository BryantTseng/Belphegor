"""Source-only guard for deleting a card from the drawer.

The native board's drawer header offers a **Delete** action that asks for
confirmation through ``ConfirmDialog`` and then POSTs to
``/api/kanban/delete``. Intentionally inspects the frontend source (not the
rebuilt bundle), so it passes before the integrator regenerates
``console/static/kanban``.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_card_delete`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

SRC = ROOT / "frontend" / "src"
API = SRC / "api.ts"
TYPES = SRC / "types.ts"
BOARD_PAGE = SRC / "BoardPage.tsx"
CARD_DRAWER = SRC / "CardDrawer.tsx"
CARD_DELETE = SRC / "cardDelete.ts"
CONFIRM_DIALOG = SRC / "components" / "ConfirmDialog.tsx"


class TestCardDeleteApi(unittest.TestCase):
    def test_api_exports_delete_card(self) -> None:
        source = API.read_text(encoding="utf-8")
        self.assertIn("export function deleteCard", source)

    def test_api_posts_to_the_delete_route(self) -> None:
        source = API.read_text(encoding="utf-8")
        self.assertIn("/api/kanban/delete", source)
        start = source.index("export function deleteCard")
        body = source[start : start + 400]
        self.assertIn('method: "POST"', body)
        self.assertIn("card_id", body)

    def test_types_define_delete_card_response(self) -> None:
        source = TYPES.read_text(encoding="utf-8")
        self.assertIn("interface DeleteCardResponse", source)
        self.assertIn("card_id", source)
        self.assertIn("deleted", source)


class TestCardDeleteWiring(unittest.TestCase):
    def test_confirm_dialog_exists_and_is_accessible(self) -> None:
        self.assertTrue(CONFIRM_DIALOG.is_file())
        source = CONFIRM_DIALOG.read_text(encoding="utf-8")
        self.assertIn('role="dialog"', source)
        self.assertIn("aria-modal", source)

    def test_drawer_wires_the_delete_action(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("onRequestDelete", source)
        self.assertIn("canDeleteCard", source)

    def test_board_page_wires_delete_mutation(self) -> None:
        source = BOARD_PAGE.read_text(encoding="utf-8")
        self.assertIn("deleteMutation", source)
        self.assertIn("mutationFn: deleteCard", source)
        self.assertIn("setCardHash(null)", source)

    def test_delete_helpers_are_react_free(self) -> None:
        source = CARD_DELETE.read_text(encoding="utf-8")
        self.assertIn("export function canDeleteCard", source)
        self.assertIn("export function deleteCardPrompt", source)

    def test_frontend_never_uses_window_confirm(self) -> None:
        offenders = [
            path.relative_to(SRC)
            for path in SRC.rglob("*")
            if path.suffix in {".ts", ".tsx"}
            and "window.confirm" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
