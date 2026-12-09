"""Guard the needs-input card-status wiring across the frontend sources.

The bug was a single wiring line: the drawer passed no newest-run status to
``resolveCardStatus``, so a card whose last run ended NEEDS_INPUT read Idle.
These assertions inspect the source text (no Node needed) so deleting that
line or the ``needs`` fallback fails the Python suite even if no frontend
test happens to cover it.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
UTILS = ROOT / "frontend" / "src" / "utils.ts"
TYPES = ROOT / "frontend" / "src" / "types.ts"

_WS_RE = re.compile(r"\s+")


def _squash(text: str) -> str:
    """Collapse whitespace so formatting/line wrapping cannot break a match."""
    return _WS_RE.sub(" ", text).strip()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TestCardStatusWiring(unittest.TestCase):
    def test_drawer_passes_last_run_status(self) -> None:
        # The one line that actually fixes the bug: without it resolveCardStatus
        # never sees NEEDS_INPUT and the drawer falls back to Idle.
        drawer = _squash(_read(DRAWER))
        self.assertIn(
            "lastRunStatus: card?.last_run_status ?? null,",
            drawer,
            f"{DRAWER.name} no longer passes card.last_run_status to resolveCardStatus",
        )

    def test_utils_resolves_needs_before_idle(self) -> None:
        utils = _squash(_read(UTILS))
        start = utils.find("export function resolveCardStatus(")
        self.assertNotEqual(start, -1, f"{UTILS.name} lost resolveCardStatus")
        end = utils.find("}: CardStatusInput): CardStatus {", start)
        self.assertNotEqual(end, -1, "resolveCardStatus no longer destructures CardStatusInput")

        signature = utils[start:end]
        self.assertIn(
            "lastRunStatus",
            signature,
            "resolveCardStatus must destructure lastRunStatus from CardStatusInput",
        )

        needs = utils.find('title: "Needs input", tone: "needs"', start)
        idle = utils.find('return { kind: null, title: "Idle", tone: "idle" }', start)
        self.assertNotEqual(needs, -1, "resolveCardStatus lost the Needs input fallback")
        self.assertNotEqual(idle, -1, "resolveCardStatus lost the Idle fallback")
        self.assertLess(
            needs,
            idle,
            "the Needs input fallback must run before the Idle fallback",
        )

    def test_card_type_declares_last_run_status(self) -> None:
        types = _squash(_read(TYPES))
        start = types.find("export interface Card {")
        self.assertNotEqual(start, -1, f"{TYPES.name} lost the Card interface")
        end = types.find("}", start)
        card_iface = types[start:end]
        self.assertIn(
            "last_run_status?: string | null;",
            card_iface,
            "Card must declare last_run_status?: string | null",
        )


if __name__ == "__main__":
    unittest.main()
