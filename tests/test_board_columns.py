"""Tests for the standard board columns, including the Queue column."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

import planka_stack  # noqa: E402
import settings_schema  # noqa: E402
from belphegor import overview, runtime  # noqa: E402


class StandardColumnsTests(unittest.TestCase):
    def test_queue_sits_between_todo_and_planning(self):
        self.assertEqual(overview.STANDARD_COLUMNS[:4], ["Backlog", "To-Do", "Queue", "Planning"])

    def test_board_lists_queue_is_active_right_after_todo(self):
        names = [name for name, _ in planka_stack.BOARD_LISTS]
        self.assertEqual(names[:4], ["Backlog", "To-Do", "Queue", "Planning"])
        self.assertIn(("Queue", "active"), planka_stack.BOARD_LISTS)
        self.assertEqual(
            dict(planka_stack.BOARD_LISTS)["Done"], "closed"
        )

    def test_runtime_bucket_queue_defaults_to_queue(self):
        self.assertEqual(runtime.BUCKET_QUEUE, "queue")


class QueueSettingTests(unittest.TestCase):
    def test_queue_bucket_maps_to_board_toml_key(self):
        setting = settings_schema.SETTINGS_BY_KEY["BELPHEGOR_QUEUE_BUCKET"]
        self.assertEqual(setting.default, "queue")
        self.assertTrue(setting.read_only)
        self.assertEqual(setting.group, "board")
        self.assertEqual(settings_schema.toml_section_for("BELPHEGOR_QUEUE_BUCKET"), "board")
        self.assertEqual(settings_schema.toml_key_for("BELPHEGOR_QUEUE_BUCKET"), "queue_bucket")
        self.assertIs(
            settings_schema.SETTINGS_BY_TOML[("board", "queue_bucket")], setting
        )
        self.assertEqual(
            settings_schema.env_key_for_toml("board", "queue_bucket"), "BELPHEGOR_QUEUE_BUCKET"
        )


class ListInsertPositionTests(unittest.TestCase):
    def test_midpoint_between_todo_and_planning(self):
        columns = [
            {"name": "To-Do", "position": 131072},
            {"name": "Planning", "position": 196608},
        ]
        queue_index = [name for name, _ in planka_stack.BOARD_LISTS].index("Queue")
        self.assertEqual(
            planka_stack._list_insert_position(columns, queue_index), 163840
        )

    def test_after_predecessor_when_no_successor(self):
        columns = [{"name": "To-Do", "position": 100}]
        queue_index = [name for name, _ in planka_stack.BOARD_LISTS].index("Queue")
        self.assertEqual(
            planka_stack._list_insert_position(columns, queue_index), 100 + 65536
        )

    def test_before_successor_when_no_predecessor(self):
        columns = [{"name": "Planning", "position": 196608}]
        queue_index = [name for name, _ in planka_stack.BOARD_LISTS].index("Queue")
        self.assertEqual(
            planka_stack._list_insert_position(columns, queue_index),
            196608 - 65536,
        )

    def test_falls_back_to_index_step_on_empty_board(self):
        queue_index = [name for name, _ in planka_stack.BOARD_LISTS].index("Queue")
        self.assertEqual(
            planka_stack._list_insert_position([], queue_index),
            (queue_index + 1) * 65536,
        )

    def test_ignores_non_numeric_positions(self):
        columns = [
            {"name": "To-Do", "position": "bad"},
            {"name": "Planning", "position": 196608},
        ]
        queue_index = [name for name, _ in planka_stack.BOARD_LISTS].index("Queue")
        self.assertEqual(
            planka_stack._list_insert_position(columns, queue_index), 131072
        )


class _FakeApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object, str | None]] = []

    def call(self, method, path, body=None, *, key=None):
        self.calls.append((method, path, body, key))
        return {}


class EnsureBoardListsTests(unittest.TestCase):
    def test_creates_missing_columns_at_ordered_positions(self):
        api = _FakeApi()
        planka_stack._ensure_board_lists(
            api, "admin-key", "board-1", "General", []
        )
        names = [body["name"] for _, _, body, _ in api.calls]
        self.assertEqual(names, [name for name, _ in planka_stack.BOARD_LISTS])
        positions = [body["position"] for _, _, body, _ in api.calls]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(positions, [(i + 1) * 65536 for i in range(len(names))])
        done = next(body for _, _, body, _ in api.calls if body["name"] == "Done")
        self.assertEqual(done["type"], "closed")

    def test_skips_existing_columns_and_preserves_order(self):
        api = _FakeApi()
        lists = [
            {"name": "Backlog", "position": 65536},
            {"name": "To-Do", "position": 131072},
            {"name": "Planning", "position": 196608},
        ]
        planka_stack._ensure_board_lists(api, "admin-key", "board-1", "General", lists)
        created = {body["name"]: body for _, _, body, _ in api.calls}
        self.assertNotIn("Backlog", created)
        self.assertNotIn("To-Do", created)
        self.assertNotIn("Planning", created)
        self.assertEqual(created["Queue"]["position"], 163840)

    def test_pending_migration_then_queue_is_between_todo_and_planning(self):
        api = _FakeApi()
        lists = [
            {"id": "l1", "name": "Backlog", "position": 65536},
            {"id": "l2", "name": "To-Do", "position": 131072},
            {"id": "l3", "name": "Pending", "position": 100},
            {"id": "l4", "name": "Need Action", "position": 262144},
            {"id": "l5", "name": "Doing", "position": 327680},
            {"id": "l6", "name": "Auditing", "position": 393216},
            {"id": "l7", "name": "Done", "type": "closed", "position": 458752},
            {"id": "l8", "name": "Flagged", "position": 524288},
        ]
        self.assertTrue(
            planka_stack._migrate_pending_list(api, "admin-key", lists, "General")
        )
        planning = next(l for l in lists if l["name"] == "Planning")
        self.assertEqual(planning["position"], 196608)

        planka_stack._ensure_board_lists(api, "admin-key", "board-1", "General", lists)
        by_name = {l["name"]: l for l in lists}
        created = {
            body["name"]: body
            for method, _, body, _ in api.calls
            if method == "POST" and isinstance(body, dict) and body.get("name")
        }
        self.assertLess(by_name["To-Do"]["position"], created["Queue"]["position"])
        self.assertLess(created["Queue"]["position"], by_name["Planning"]["position"])
        self.assertEqual(by_name["Planning"]["position"], 196608)
        self.assertEqual(created["Queue"]["position"], 163840)
        self.assertEqual(by_name["Done"]["type"], "closed")

    def test_degenerate_gap_shifts_successor_before_inserting_queue(self):
        api = _FakeApi()
        lists = [
            {"id": "l1", "name": "To-Do", "position": 131072},
            {"id": "l2", "name": "Planning", "position": 131073},
            {"id": "l3", "name": "Need Action", "position": 262144},
            {"id": "l4", "name": "Doing", "position": 327680},
            {"id": "l5", "name": "Auditing", "position": 393216},
            {"id": "l6", "name": "Done", "type": "closed", "position": 458752},
            {"id": "l7", "name": "Flagged", "position": 524288},
        ]
        planka_stack._ensure_board_lists(api, "admin-key", "board-1", "General", lists)
        by_name = {l["name"]: l for l in lists}
        created = {
            body["name"]: body
            for method, _, body, _ in api.calls
            if method == "POST" and isinstance(body, dict) and body.get("name")
        }
        self.assertLess(by_name["To-Do"]["position"], created["Queue"]["position"])
        self.assertLess(created["Queue"]["position"], by_name["Planning"]["position"])
        self.assertEqual(created["Queue"]["position"], 163840)
        self.assertEqual(by_name["Planning"]["position"], 196608)
        patches = [
            (path, body)
            for method, path, body, _ in api.calls
            if method == "PATCH" and path == "/lists/l2"
        ]
        self.assertEqual(patches, [("/lists/l2", {"position": 196608})])
        positions = [l["position"] for l in lists] + [
            body["position"] for body in created.values() if "position" in body
        ]
        self.assertEqual(len(positions), len(set(positions)))

    def test_custom_column_at_midpoint_gets_a_free_queue_position(self):
        api = _FakeApi()
        lists = [
            {"id": "l1", "name": "Backlog", "position": 65536},
            {"id": "l2", "name": "To-Do", "position": 131072},
            {"id": "c1", "name": "Custom", "position": 163840},
            {"id": "l3", "name": "Planning", "position": 196608},
            {"id": "l4", "name": "Need Action", "position": 262144},
            {"id": "l5", "name": "Doing", "position": 327680},
            {"id": "l6", "name": "Auditing", "position": 393216},
            {"id": "l7", "name": "Done", "type": "closed", "position": 458752},
            {"id": "l8", "name": "Flagged", "position": 524288},
        ]
        planka_stack._ensure_board_lists(api, "admin-key", "board-1", "General", lists)
        by_name = {l["name"]: l for l in lists}
        created = {
            body["name"]: body
            for method, _, body, _ in api.calls
            if method == "POST" and isinstance(body, dict) and body.get("name")
        }
        self.assertEqual(created["Queue"]["position"], 147456)
        self.assertLess(by_name["To-Do"]["position"], created["Queue"]["position"])
        self.assertLess(created["Queue"]["position"], by_name["Planning"]["position"])
        self.assertEqual(by_name["Custom"]["position"], 163840)
        positions = [l["position"] for l in lists] + [
            body["position"] for body in created.values() if "position" in body
        ]
        self.assertEqual(len(positions), len(set(positions)))

    def test_tight_gap_without_successor_shifts_planning(self):
        api = _FakeApi()
        lists = [
            {"id": "l1", "name": "To-Do", "position": 131072},
            {"id": "l2", "name": "Planning", "position": 131073},
        ]
        planka_stack._ensure_board_lists(api, "admin-key", "board-1", "General", lists)
        by_name = {l["name"]: l for l in lists}
        created = {
            body["name"]: body
            for method, _, body, _ in api.calls
            if method == "POST" and isinstance(body, dict) and body.get("name")
        }
        self.assertGreater(by_name["Planning"]["position"], 131073)
        self.assertEqual(created["Queue"]["position"], 163840)
        self.assertLess(by_name["To-Do"]["position"], created["Queue"]["position"])
        self.assertLess(created["Queue"]["position"], by_name["Planning"]["position"])
        patches = [
            (path, body)
            for method, path, body, _ in api.calls
            if method == "PATCH" and path == "/lists/l2"
        ]
        self.assertEqual(
            patches, [("/lists/l2", {"position": by_name["Planning"]["position"]})]
        )
        positions = [l["position"] for l in lists] + [
            body["position"] for body in created.values() if "position" in body
        ]
        self.assertEqual(len(positions), len(set(positions)))

    def test_ensure_board_lists_is_idempotent(self):
        api = _FakeApi()
        planka_stack._ensure_board_lists(api, "admin-key", "board-1", "General", [])
        created = [
            {"id": f"l{index}", **body}
            for index, (method, _, body, _) in enumerate(api.calls, start=1)
            if method == "POST"
        ]
        self.assertEqual(len(created), len(planka_stack.BOARD_LISTS))
        calls_before = len(api.calls)

        planka_stack._ensure_board_lists(api, "admin-key", "board-1", "General", created)

        self.assertEqual(len(api.calls), calls_before)
        self.assertEqual(len(created), len(planka_stack.BOARD_LISTS))
        self.assertEqual(len({c["name"] for c in created}), len(planka_stack.BOARD_LISTS))


class _ProvisionApi:
    """Minimal Planka API fake for exercising ``provision`` end to end."""

    def __init__(self, boards: dict) -> None:
        self.boards = boards
        self.calls: list[tuple[str, str, object, str | None]] = []

    def key_valid(self, key: str) -> bool:
        return True

    def call(self, method, path, body=None, *, key=None):
        self.calls.append((method, path, body, key))
        if path == "/users/me":
            return {"item": {"id": "admin-id"}}
        if path == "/users":
            return {"items": [{"id": "bot-id", "username": "agy"}]}
        if path == "/projects":
            return {
                "included": {
                    "boards": [
                        {"id": bid, "name": bundle["item"]["name"]}
                        for bid, bundle in self.boards.items()
                    ]
                }
            }
        if method == "GET" and path.startswith("/boards/"):
            return self.boards[path.rsplit("/", 1)[-1]]
        return {}


class ProvisionAllBoardsTests(unittest.TestCase):
    def test_provisions_queue_on_every_board_once(self):
        full_lists = [
            {"id": "l1", "name": "Backlog", "position": 65536},
            {"id": "l2", "name": "To-Do", "position": 131072},
            {"id": "l3", "name": "Planning", "position": 196608},
            {"id": "l4", "name": "Need Action", "position": 262144},
            {"id": "l5", "name": "Doing", "position": 327680},
            {"id": "l6", "name": "Auditing", "position": 393216},
            {"id": "l7", "name": "Done", "type": "closed", "position": 458752},
            {"id": "l8", "name": "Flagged", "position": 524288},
        ]
        sparse_lists = [
            {"id": "o1", "name": "Backlog", "position": 65536},
            {"id": "o2", "name": "To-Do", "position": 131072},
            {"id": "o3", "name": "Done", "type": "closed", "position": 458752},
        ]
        boards = {
            "primary": {
                "item": {"id": "primary", "name": "General"},
                "included": {"lists": full_lists, "boardMemberships": [], "labels": []},
            },
            "other": {
                "item": {"id": "other", "name": "clerk"},
                "included": {"lists": sparse_lists, "boardMemberships": [], "labels": []},
            },
        }
        api = _ProvisionApi(boards)
        with mock.patch.object(planka_stack, "PlankaApi", return_value=api):
            planka_stack.provision(
                {"PLANKA_API_KEY": "admin-key", "PLANKA_BOT_API_KEY": "bot-key"}
            )

        primary_gets = [
            c for c in api.calls if c[0] == "GET" and c[1] == "/boards/primary"
        ]
        self.assertEqual(len(primary_gets), 1)

        queue_posts = {
            path: body
            for method, path, body, _ in api.calls
            if method == "POST" and path.endswith("/lists") and body["name"] == "Queue"
        }
        self.assertEqual(
            queue_posts["/boards/primary/lists"]["position"], 163840
        )
        self.assertEqual(queue_posts["/boards/other/lists"]["position"], 294912)
        self.assertEqual(
            queue_posts["/boards/primary/lists"]["type"], "active"
        )
        self.assertFalse(
            any(
                method == "POST" and path == "/boards/other/labels"
                for method, path, _, _ in api.calls
            )
        )


if __name__ == "__main__":
    unittest.main()
