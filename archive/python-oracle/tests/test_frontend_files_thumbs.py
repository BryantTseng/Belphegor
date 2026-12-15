"""Source-only guard for image thumbnails in the native card drawer Files tab.

Intentionally inspects frontend source, not the rebuilt bundle, so it passes
before the integrator regenerates ``console/static/kanban``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_files_thumbs`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
UTILS = ROOT / "frontend" / "src" / "utils.ts"


def _normalized(body: str) -> str:
    return re.sub(r"\s+", "", body)


class TestFilesTabThumbnails(unittest.TestCase):
    def test_drawer_renders_image_thumbnails(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("kb-file-thumb", source)
        self.assertIn("attachmentThumbUrl", source)
        self.assertIn("isImageAttachment", source)

    def test_utils_exports_thumbnail_helpers(self) -> None:
        source = UTILS.read_text(encoding="utf-8")
        self.assertIn("export function attachmentThumbUrl", source)
        self.assertIn("export function isImageAttachment", source)

    def test_thumbnail_styles(self) -> None:
        css = _normalized(BOARD_CSS.read_text(encoding="utf-8"))
        self.assertIn(".kb-file-thumb{", css)
        self.assertIn("width:40px", css)
        self.assertIn(".kb-file-thumbimg{", css)
        self.assertIn("object-fit:cover", css)


if __name__ == "__main__":
    unittest.main()
