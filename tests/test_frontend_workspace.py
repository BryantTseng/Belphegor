"""Source-only guard for the card drawer's workspace wiring.

``GET /api/kanban/card`` returns ``{ card, runs, workspace }`` with ``workspace``
as a sibling of ``card``. ``getCard()`` folds that sibling into ``card`` so the
drawer keeps rendering ``card.workspace``. This test intentionally inspects the
frontend source (not the rebuilt bundle), so it passes before the integrator
regenerates ``console/static/kanban``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_workspace`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

TYPES = ROOT / "frontend" / "src" / "types.ts"
API = ROOT / "frontend" / "src" / "api.ts"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _card_response_block(source: str) -> str:
    match = re.search(r"export interface CardResponse\s*\{(.*?)\}", source, re.S)
    if match is None:
        raise AssertionError("could not locate the CardResponse interface in types.ts")
    return match.group(1)


def _get_card_block(source: str) -> str:
    start = source.find("export function getCard")
    if start == -1:
        raise AssertionError("could not locate getCard() in api.ts")
    end = source.find("\n}", start)
    if end == -1:
        raise AssertionError("could not locate the end of getCard() in api.ts")
    return source[start : end + len("\n}")]


def _function_block(source: str, start_marker: str, end_marker: str) -> str:
    start = source.find(start_marker)
    if start == -1:
        raise AssertionError(f"could not locate {start_marker!r} in CardDrawer.tsx")
    end = source.find(end_marker, start)
    if end == -1:
        raise AssertionError(f"could not locate {end_marker!r} after {start_marker!r}")
    return source[start:end]


class TestCardResponseContract(unittest.TestCase):
    def test_card_response_declares_workspace_and_runs(self) -> None:
        block = _card_response_block(_read(TYPES))
        self.assertRegex(
            block,
            r"workspace\?\s*:\s*Workspace\s*\|\s*null\s*;",
            "CardResponse must declare `workspace?: Workspace | null;`",
        )
        self.assertRegex(
            block,
            r"runs\?\s*:\s*Run\[\]\s*;",
            "CardResponse must declare `runs?: Run[];`",
        )


class TestGetCardNormalization(unittest.TestCase):
    def test_get_card_folds_top_level_workspace_into_card(self) -> None:
        block = _get_card_block(_read(API))
        self.assertIn(
            "res.workspace",
            block,
            "getCard() must read the top-level `res.workspace`",
        )
        self.assertRegex(
            block,
            r"card\s*:\s*\{\s*\.\.\.res\.card\s*,\s*"
            r"workspace\s*:\s*res\.card\.workspace\s*\?\?\s*res\.workspace\s*\?\?\s*null\s*,?\s*\}",
            "getCard() must normalize workspace into the nested card object",
        )


class TestDrawerReadsNormalizedWorkspace(unittest.TestCase):
    def _drawer_source(self) -> str:
        return _read(CARD_DRAWER)

    def test_header_properties_read_card_workspace(self) -> None:
        header = _function_block(
            self._drawer_source(), "function CardProperties", "function DetailsTab"
        )
        self.assertRegex(
            header,
            r"card\.workspace",
            "CardProperties must read `card.workspace`",
        )

    def test_details_tab_reads_card_workspace(self) -> None:
        details = _function_block(
            self._drawer_source(), "function DetailsTab", "interface PendingUpload"
        )
        self.assertRegex(
            details,
            r"card\.workspace",
            "DetailsTab must read `card.workspace`",
        )


if __name__ == "__main__":
    unittest.main()
