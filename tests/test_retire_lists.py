"""The retired Auditing/Flagged columns are migrated away and hidden defensively."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers.planka import RETIRED_LIST_NAMES, PlankaBoard  # noqa: E402

BUNDLE = {
    "item": {"id": "b1", "name": "General"},
    "included": {
        "lists": [
            {"id": "l1", "name": "To-Do", "type": "active", "position": 100},
            {"id": "l2", "name": "Need Action", "type": "active", "position": 200},
            {"id": "l3", "name": "Auditing", "type": "active", "position": 300},
            {"id": "l4", "name": "Done", "type": "closed", "position": 400},
            {"id": "l5", "name": "Flagged", "type": "active", "position": 500},
        ],
        "labels": [],
        "cards": [
            {"id": "c1", "listId": "l1", "name": "todo card"},
            {"id": "c2", "listId": "l3", "name": "audit card"},
            {"id": "c3", "listId": "l5", "name": "flagged card"},
            {"id": "c4", "listId": "l4", "name": "done card"},
        ],
    },
}


def _board() -> PlankaBoard:
    return PlankaBoard(
        base_url="http://localhost:8787/board",
        api_key="admin",
        webhook_secret="s",
        webhook_url="http://127.0.0.1:8787/planka",
    )


class RetiredListNameTests(unittest.TestCase):
    def test_provider_retired_names_are_auditing_and_flagged(self):
        self.assertEqual(RETIRED_LIST_NAMES, frozenset({"auditing", "flagged"}))


class BoardSnapshotHidesRetiredListsTests(unittest.TestCase):
    def test_snapshot_omits_retired_columns_and_their_cards(self):
        pb = _board()

        def fake_api(method, path, body=None, api_key=None):
            if path == "/boards/b1":
                return BUNDLE
            return {}

        with mock.patch.object(pb, "_api", side_effect=fake_api):
            snapshot = pb.board_snapshot("b1")

        self.assertEqual(
            [column["name"] for column in snapshot["columns"]],
            ["To-Do", "Need Action", "Done"],
        )
        # Cards living in the hidden lists are dropped so no card references a
        # column the UI cannot render.
        self.assertEqual([card["id"] for card in snapshot["cards"]], ["c1", "c4"])

    def test_list_boards_omits_retired_columns_and_their_cards(self):
        pb = _board()

        def fake_api(method, path, body=None, api_key=None):
            if path == "/projects":
                return {"included": {"boards": [{"id": "b1", "name": "General"}]}}
            if path == "/boards/b1":
                return BUNDLE
            return {}

        with mock.patch.object(pb, "_api", side_effect=fake_api):
            boards = pb.list_boards()

        self.assertEqual(len(boards), 1)
        self.assertEqual(boards[0]["columns"], ["To-Do", "Need Action", "Done"])
        self.assertEqual(boards[0]["card_count"], 2)


if __name__ == "__main__":
    unittest.main()
