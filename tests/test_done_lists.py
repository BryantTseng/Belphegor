"""Done lists must be Planka `closed` lists so cards in them count as completed."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers.planka import PlankaBoard  # noqa: E402


def _board() -> PlankaBoard:
    return PlankaBoard(
        base_url="http://localhost:8787/board",
        api_key="admin",
        webhook_secret="s",
        webhook_url="http://127.0.0.1:8787/planka",
    )


class CreateBoardDoneListTests(unittest.TestCase):
    def test_done_is_closed_and_other_lists_active(self):
        calls: list[tuple[str, str, dict | None]] = []

        def fake_api(method, path, body=None, api_key=None):
            calls.append((method, path, body))
            if method == "GET" and path == "/projects":
                return {"items": [{"id": "p1"}]}
            if method == "POST" and path == "/projects/p1/boards":
                return {"item": {"id": "b9"}}
            return {}

        with mock.patch.object(PlankaBoard, "_api", side_effect=fake_api):
            _board().create_board("Work", ["To-Do", "Done", "Flagged"])

        list_posts = {body["name"]: body["type"] for m, p, body in calls if m == "POST" and p == "/boards/b9/lists"}
        self.assertEqual(list_posts, {"To-Do": "active", "Done": "closed", "Flagged": "active"})


class CloseDoneListsTests(unittest.TestCase):
    def test_repairs_active_done_list_and_leaves_others(self):
        lists = [
            {"id": "l1", "name": "To-Do", "type": "active"},
            {"id": "l2", "name": "Done", "type": "active"},
            {"id": "l3", "name": "Flagged", "type": "active"},
        ]
        patches: list[tuple[str, dict]] = []

        def fake_api(method, path, body=None, api_key=None):
            if method == "GET" and path == "/projects":
                return {"included": {"boards": [{"id": "b1", "name": "General"}]}}
            if method == "GET" and path == "/boards/b1":
                return {"included": {"lists": lists}}
            if method == "PATCH":
                patches.append((path, body))
            return {}

        with mock.patch.object(PlankaBoard, "_api", side_effect=fake_api):
            _board()._close_done_lists()

        self.assertEqual(patches, [("/lists/l2", {"type": "closed"})])

    def test_already_closed_done_list_is_not_touched(self):
        def fake_api(method, path, body=None, api_key=None):
            if method == "GET" and path == "/projects":
                return {"included": {"boards": [{"id": "b1", "name": "General"}]}}
            if method == "GET" and path == "/boards/b1":
                return {"included": {"lists": [{"id": "l2", "name": "Done", "type": "closed"}]}}
            if method == "PATCH":
                raise AssertionError("should not patch")
            return {}

        with mock.patch.object(PlankaBoard, "_api", side_effect=fake_api):
            _board()._close_done_lists()


if __name__ == "__main__":
    unittest.main()
