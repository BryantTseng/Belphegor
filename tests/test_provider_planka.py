"""Planka board provider: env parsing, session tag compat, checklist sync."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers import (
    Task,
)
from providers.planka import HEX_TO_PLANKA_COLOR, PlankaBoard, SESSION_TAG_RE, _is_inline_image


class TestPlankaBoardFromEnv(unittest.TestCase):
    def test_empty_webhook_url_falls_back_to_port(self):
        board = PlankaBoard.from_env(
            {
                "BELPHEGOR_PORT": "9123",
                "PLANKA_API_KEY": "api-key",
                "WEBHOOK_SECRET": "secret",
                "PLANKA_WEBHOOK_URL": "",
            }
        )
        self.assertEqual(board.webhook_url, "http://127.0.0.1:9123/planka")


class TestInlineImageTypes(unittest.TestCase):
    def test_only_raster_images_are_inline(self):
        for mime in ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "IMAGE/PNG; charset=x"):
            with self.subTest(mime=mime):
                self.assertTrue(_is_inline_image(mime))
        for mime in ("image/svg+xml", "text/html", "application/pdf", ""):
            with self.subTest(mime=mime):
                self.assertFalse(_is_inline_image(mime))
        self.assertTrue(_is_inline_image("", {"width": 1, "height": 1}))


class TestPlankaSessionTagCompat(unittest.TestCase):
    def test_session_tag_matches_agy_claude_and_kanban(self):
        for prefix in ("agy", "claude", "kanban"):
            m = SESSION_TAG_RE.search(f"Body text\n\n<!-- {prefix}-session:abc-123 -->")
            self.assertIsNotNone(m, f"failed for prefix {prefix}")
            self.assertEqual(m.group(1), "abc-123")

    def test_bot_api_key_used_for_moves_checklists_and_ignores_self_echo(self):
        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        calls: list[tuple[str, str, str | None]] = []

        def fake_api(method: str, path: str, payload=None, *, api_key=None):
            calls.append((method, path, api_key))
            if path == "/boards/b1":
                return {"included": {"lists": [{"id": "l2", "name": "Planning", "type": "active"}]}}
            if path == "/cards/c1" and method == "GET":
                return {"item": {"id": "c1", "boardId": "b1", "description": "hi"}, "included": {"taskLists": [], "tasks": []}}
            if path == "/cards/c1/task-lists":
                return {"item": {"id": "tl1", "name": "Subagents & Tasks"}}
            if path == "/task-lists/tl1/tasks":
                return {"item": {"id": "t1", "name": "[subagent] x", "isCompleted": False}}
            return {"item": {}}

        board._api = fake_api  # type: ignore[method-assign]
        t = Task(id="c1", title="Card", project_id="b1")
        self.assertTrue(board.move_to(t, "Planning"))
        board.sync_checklist("c1", "Subagents & Tasks", [("[subagent] x", False)])
        board.attach_session_label("c1", "sess-1", "session:", "grey")

        mut_keys = {k for m, _, k in calls if m in ("POST", "PATCH", "DELETE")}
        self.assertEqual(mut_keys, {"bot-key"})

        # Bot self-echo cardUpdate is ignored; human cardUpdate is processed
        bot_ev = board.parse_webhook(
            {"authorization": "Bearer sec"},
            json.dumps({"event": "cardUpdate", "data": {"item": {"id": "c1"}}, "user": {"username": "agy"}}).encode(),
        )
        self.assertIsNone(bot_ev)
        human_ev = board.parse_webhook(
            {"authorization": "Bearer sec"},
            json.dumps({"event": "cardUpdate", "data": {"item": {"id": "c1"}}, "user": {"username": "bryant"}}).encode(),
        )
        self.assertIsNotNone(human_ev)
        assert human_ev is not None
        self.assertEqual(human_ev.task_id, "c1")

    def test_planka_complete_checklists_filtered_and_all(self):
        from providers.planka import PlankaBoard

        board = PlankaBoard(
            base_url="http://localhost:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        patched: list[tuple[str, dict, str | None]] = []

        def fake_api(method: str, path: str, payload=None, *, api_key=None):
            if method == "GET" and path == "/cards/c1":
                return {
                    "item": {"id": "c1", "boardId": "b1"},
                    "included": {
                        "taskLists": [
                            {"id": "tl1", "name": "Subagents & Tasks"},
                            {"id": "tl2", "name": "Implementation"},
                        ],
                        "tasks": [
                            {"id": "t1", "taskListId": "tl1", "name": "[cmd] cargo test", "isCompleted": False},
                            {"id": "t2", "taskListId": "tl1", "name": "[subagent] review", "isCompleted": True},
                            {"id": "t3", "taskListId": "tl2", "name": "Open PR", "isCompleted": False},
                        ],
                    },
                }
            if method == "PATCH":
                patched.append((path, payload, api_key))
            return {"item": {}}

        board._api = fake_api  # type: ignore[method-assign]
        # Filtered: only Subagents & Tasks incomplete item (t1) is patched
        self.assertEqual(board.complete_checklists("c1", {"Subagents & Tasks"}), 1)
        self.assertEqual(patched, [("/tasks/t1", {"isCompleted": True}, "bot-key")])

        # Unfiltered: both incomplete items (t1, t3) are patched; already-completed t2 is skipped
        patched.clear()
        self.assertEqual(board.complete_checklists("c1"), 2)
        self.assertEqual(
            patched,
            [
                ("/tasks/t1", {"isCompleted": True}, "bot-key"),
                ("/tasks/t3", {"isCompleted": True}, "bot-key"),
            ],
        )

    def test_planka_open_checklist_items(self):
        from providers.planka import PlankaBoard

        board = PlankaBoard(
            base_url="http://localhost:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        board._api = lambda method, path, payload=None, *, api_key=None: {  # type: ignore[method-assign]
            "included": {
                "tasks": [
                    {"id": "t1", "name": "Done item", "isCompleted": True},
                    {"id": "t2", "name": " Open item ", "isCompleted": False},
                ]
            }
        }
        self.assertEqual(board.open_checklist_items("c1"), ["Open item"])

        board._api = lambda method, path, payload=None, *, api_key=None: {  # type: ignore[method-assign]
            "included": {
                "taskLists": [
                    {"id": "l1", "name": "Subagents & Tasks"},
                    {"id": "l2", "name": "Delivery"},
                ],
                "tasks": [
                    {"id": "t1", "name": "Sub open", "isCompleted": False, "taskListId": "l1"},
                    {"id": "t2", "name": "Ship it", "isCompleted": False, "taskListId": "l2"},
                ],
            }
        }
        self.assertEqual(
            board.open_checklist_items("c1", exclude_lists={"Subagents & Tasks"}),
            ["Ship it"],
        )
        self.assertEqual(board.open_checklist_items("c1"), ["Sub open", "Ship it"])

    def test_planka_upload_attachment_url_and_headers(self):
        import io
        from unittest import mock

        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        seen_req = []

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=60):
            seen_req.append(req)
            return _FakeResp(
                json.dumps(
                    {
                        "item": {
                            "id": "att1",
                            "name": "Badge",
                            "type": "file",
                            "data": {"url": "http://localhost:3000/attachments/att1/download/badge.png", "mimeType": "image/png", "size": 8, "image": {"width": 1, "height": 1}},
                        }
                    }
                ).encode()
            )

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "badge.png"
            p.write_bytes(b"\x89PNGDATA")
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                att = board.upload_attachment("c1", p, name="Badge")
            self.assertIsNotNone(att)
            assert att is not None
            self.assertEqual(att.id, "att1")
            self.assertTrue(att.is_image)
            self.assertEqual(seen_req[0].full_url, "http://127.0.0.1:3000/api/cards/c1/attachments")
            self.assertEqual(seen_req[0].headers.get("X-api-key"), "bot-key")

    def test_planka_upload_attachment_as_user_selects_user_key(self):
        import io
        from unittest import mock

        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="user-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        seen_req = []

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        payload = json.dumps(
            {
                "item": {
                    "id": "att1",
                    "name": "Badge",
                    "type": "file",
                    "data": {
                        "url": "http://localhost:3000/attachments/att1/download/badge.png",
                        "mimeType": "image/png",
                        "sizeInBytes": 8,
                        "image": {"width": 1, "height": 1},
                    },
                }
            }
        ).encode()

        def fake_urlopen(req, timeout=60):
            seen_req.append(req)
            return _FakeResp(payload)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "badge.png"
            p.write_bytes(b"\x89PNGDATA")
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                self.assertIsNotNone(board.upload_attachment("c1", p, name="Badge"))
                self.assertIsNotNone(
                    board.upload_attachment("c1", p, name="Badge", as_user=True)
                )

        self.assertEqual(seen_req[0].headers.get("X-api-key"), "bot-key")
        self.assertEqual(seen_req[1].headers.get("X-api-key"), "user-key")

    def test_provider_specific_session_marker(self):
        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="claude",
        )
        patched_descs: list[str] = []

        def fake_api(method: str, path: str, payload=None, *, api_key=None):
            if method == "GET":
                return {"item": {"id": "c1", "description": "Card body"}}
            if method == "PATCH":
                patched_descs.append(payload["description"])
                return {"item": {}}
            return {}

        board._api = fake_api  # type: ignore[method-assign]
        board.attach_session_label("c1", "sess-claude", "session:", "grey", provider="claude")
        board.attach_session_label("c1", "sess-agy", "session:", "grey", provider="agy")
        self.assertEqual(patched_descs[0], "Card body\n\n<!-- claude-session:sess-claude -->")
        self.assertEqual(patched_descs[1], "Card body\n\n<!-- agy-session:sess-agy -->")

    def test_all_mapped_planka_label_colors_are_valid(self):
        # Exact Label.COLORS allowlist from Planka v2 /app/api/models/Label.js
        valid_colors = {
            "muddy-grey", "autumn-leafs", "morning-sky", "antique-blue", "egg-yellow",
            "desert-sand", "dark-granite", "fresh-salad", "lagoon-blue", "midnight-blue",
            "light-orange", "pumpkin-orange", "light-concrete", "sunny-grass", "navy-blue",
            "lilac-eyes", "apricot-red", "orange-peel", "silver-glint", "bright-moss",
            "deep-ocean", "summer-sky", "berry-red", "light-cocoa", "grey-stone",
            "tank-green", "coral-green", "sugar-plum", "pink-tulip", "shady-rust",
            "wet-rock", "wet-moss", "turquoise-sea", "lavender-fields", "piggy-red",
            "light-mud", "gun-metal", "modern-green", "french-coast", "sweet-lilac",
            "red-burgundy", "pirate-gold",
        }
        for hx, color in HEX_TO_PLANKA_COLOR.items():
            self.assertIn(color, valid_colors, f"invalid Planka v2 color {color!r} for #{hx}")


class TestPlankaChecklistReplace(unittest.TestCase):
    """`sync_checklist(..., replace=...)` reconciliation semantics."""

    def _board_with(self, tasks):
        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key="bot-key",
            bot_username="agy",
        )
        calls: list[tuple[str, str, dict | None, str | None]] = []

        def fake_api(method: str, path: str, payload=None, *, api_key=None):
            calls.append((method, path, payload, api_key))
            if method == "GET" and path == "/cards/c1":
                return {
                    "item": {"id": "c1", "boardId": "b1"},
                    "included": {
                        "taskLists": [{"id": "tl1", "name": "Implementation"}],
                        "tasks": tasks,
                    },
                }
            if method == "POST" and path == "/task-lists/tl1/tasks":
                return {"item": {"id": "created-1", "name": (payload or {}).get("name"), "isCompleted": False}}
            if method == "POST" and path == "/cards/c1/task-lists":
                return {"item": {"id": "tl-new", "name": (payload or {}).get("name")}}
            return {"item": {}}

        board._api = fake_api  # type: ignore[method-assign]
        return board, calls

    def test_replace_renamed_item_deletes_old_and_posts_new(self):
        board, calls = self._board_with(
            [{"id": "old1", "taskListId": "tl1", "name": "Old wording", "isCompleted": False}]
        )
        board.sync_checklist("c1", "Implementation", [("New wording", False)], replace=True)
        deletes = [p for m, p, _, _ in calls if m == "DELETE"]
        posts = [(p, pl) for m, p, pl, _ in calls if m == "POST" and p == "/task-lists/tl1/tasks"]
        self.assertEqual(deletes, ["/tasks/old1"])
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1]["name"], "New wording")
        # Rename is a delete+create, never an in-place PATCH that would leave a duplicate.
        self.assertFalse([p for m, p, _, _ in calls if m == "PATCH"])

    def test_append_only_never_deletes(self):
        board, calls = self._board_with(
            [{"id": "t1", "taskListId": "tl1", "name": "Existing", "isCompleted": False}]
        )
        board.sync_checklist("c1", "Implementation", [("Brand new", False)])
        self.assertFalse([p for m, p, _, _ in calls if m == "DELETE"])
        posts = [(p, pl) for m, p, pl, _ in calls if m == "POST" and p == "/task-lists/tl1/tasks"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1]["name"], "Brand new")

    def test_replace_empty_clears_list(self):
        board, calls = self._board_with(
            [
                {"id": "t1", "taskListId": "tl1", "name": "One", "isCompleted": False},
                {"id": "t2", "taskListId": "tl1", "name": "Two", "isCompleted": True},
            ]
        )
        board.sync_checklist("c1", "Implementation", [], replace=True)
        deletes = sorted(p for m, p, _, _ in calls if m == "DELETE")
        self.assertEqual(deletes, ["/tasks/t1", "/tasks/t2"])
        # No new item and no new list created.
        self.assertFalse([p for m, p, _, _ in calls if m == "POST"])

    def test_replace_empty_missing_list_is_noop(self):
        board, calls = self._board_with([])
        board.sync_checklist("c1", "Does Not Exist", [], replace=True)
        self.assertFalse([p for m, p, _, _ in calls if m in ("POST", "DELETE", "PATCH")])

    def test_replace_missing_id_does_not_raise_and_skips_delete(self):
        board, calls = self._board_with(
            [
                {"taskListId": "tl1", "name": "ghost", "isCompleted": False},
                {"id": "t1", "taskListId": "tl1", "name": "Stale", "isCompleted": False},
            ]
        )
        board.sync_checklist("c1", "Implementation", [("Kept", False)], replace=True)
        deletes = [p for m, p, _, _ in calls if m == "DELETE"]
        self.assertEqual(deletes, ["/tasks/t1"])

    def test_is_reserved_checklist_detects_live_list(self):
        import os
        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge

        self.assertTrue(bridge._is_reserved_checklist("Subagents & Tasks"))
        self.assertTrue(bridge._is_reserved_checklist("subagents & tasks"))
        self.assertTrue(bridge._is_reserved_checklist("  SUBAGENTS & TASKS  "))
        self.assertFalse(bridge._is_reserved_checklist("Implementation"))

    def test_extract_checklists_empty_block_clears(self):
        import os
        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge

        raw = "Summary of work.\n\nCHECKLIST: Implementation\n\nAll ready for your review."
        cleaned, cls = bridge.extract_checklists(raw)
        self.assertEqual(cls, [("Implementation", [])])
        self.assertNotIn("CHECKLIST:", cleaned)
        self.assertIn("Summary of work.", cleaned)
        self.assertIn("All ready for your review.", cleaned)


class TestPlankaEditCard(unittest.TestCase):
    """`edit_card` edits title/description while preserving the session tag."""

    def _board_with(self, current_description: str = "", *, bot_api_key="bot-key"):
        board = PlankaBoard(
            base_url="http://127.0.0.1:3000",
            api_key="admin-key",
            webhook_url="http://127.0.0.1:8787/planka",
            webhook_secret="sec",
            bot_api_key=bot_api_key,
            bot_username="agy",
        )
        calls: list[tuple[str, str, dict | None, str | None]] = []

        def fake_api(method: str, path: str, payload=None, *, api_key=None):
            calls.append((method, path, payload, api_key))
            if method == "GET" and path == "/cards/c1":
                return {"item": {"id": "c1", "description": current_description}}
            if method == "PATCH" and path == "/cards/c1":
                return {"item": {"id": "c1", **(payload or {})}}
            return {"item": {}}

        board._api = fake_api  # type: ignore[method-assign]
        return board, calls

    @staticmethod
    def _patch_payload(calls):
        patches = [c for c in calls if c[0] == "PATCH"]
        assert len(patches) == 1, patches
        return patches[0]

    def test_patches_name_and_description_with_bot_key_preserving_tag(self):
        board, calls = self._board_with("Old body\n\n<!-- agy-session:sess-1 -->")

        out = board.edit_card("c1", title="  New title  ", description="New body")

        method, path, payload, api_key = self._patch_payload(calls)
        self.assertEqual((method, path, api_key), ("PATCH", "/cards/c1", "bot-key"))
        self.assertEqual(
            payload,
            {"name": "New title", "description": "New body\n\n<!-- agy-session:sess-1 -->"},
        )
        self.assertEqual(out["id"], "c1")
        self.assertEqual(calls[0][0], "GET")

    def test_strips_pasted_tag_from_new_description(self):
        board, calls = self._board_with("Old body\n\n<!-- agy-session:sess-1 -->")

        board.edit_card(
            "c1", description="Fresh body\n\n<!-- claude-session:do-not-dupe -->"
        )

        _, _, payload, _ = self._patch_payload(calls)
        self.assertEqual(payload["description"], "Fresh body\n\n<!-- agy-session:sess-1 -->")
        self.assertEqual(payload["description"].count("<!--"), 1)

    def test_empty_body_leaves_only_existing_tag(self):
        board, calls = self._board_with("Old body\n\n<!-- agy-session:sess-1 -->")

        board.edit_card("c1", description="   ")

        _, _, payload, _ = self._patch_payload(calls)
        self.assertEqual(payload["description"], "<!-- agy-session:sess-1 -->")

    def test_description_without_existing_tag_stays_untagged(self):
        board, calls = self._board_with("Old body")

        board.edit_card("c1", description="New body")

        _, _, payload, _ = self._patch_payload(calls)
        self.assertEqual(payload["description"], "New body")
        self.assertNotIn("<!--", payload["description"])

    def test_mid_body_pasted_tag_is_stripped(self):
        board, calls = self._board_with("Old body\n\n<!-- agy-session:sess-1 -->")

        board.edit_card(
            "c1",
            description="Intro\n\n<!-- claude-session:do-not-dupe -->\n\nMore text",
        )

        _, _, payload, _ = self._patch_payload(calls)
        self.assertEqual(
            payload["description"],
            "Intro\n\n\n\nMore text\n\n<!-- agy-session:sess-1 -->",
        )
        self.assertEqual(payload["description"].count("<!--"), 1)

    def test_self_edit_card_update_webhook_is_suppressed_once(self):
        # Admin-key fallback: the PATCH doer is not the bot, so the edit's own
        # cardUpdate must be suppressed explicitly.
        board, _ = self._board_with("Old body", bot_api_key=None)
        board.edit_card("c1", description="New body")
        payload = json.dumps(
            {
                "event": "cardUpdate",
                "data": {"item": {"id": "c1"}},
                "user": {"username": "admin"},
            }
        ).encode()

        self.assertIsNone(board.parse_webhook({"authorization": "Bearer sec"}, payload))

        # Suppression is one-shot: a later real edit to the same card is delivered.
        again = board.parse_webhook({"authorization": "Bearer sec"}, payload)
        self.assertIsNotNone(again)
        self.assertEqual(again.event_type, "task.updated")
        self.assertEqual(again.task_id, "c1")

        other = board.parse_webhook(
            {"authorization": "Bearer sec"},
            json.dumps(
                {
                    "event": "cardUpdate",
                    "data": {"item": {"id": "c2"}},
                    "user": {"username": "admin"},
                }
            ).encode(),
        )
        self.assertIsNotNone(other)
        self.assertEqual(other.event_type, "task.updated")
        self.assertEqual(other.task_id, "c2")

    def test_bot_key_edit_does_not_suppress_non_bot_update(self):
        # With a bot key the doer check handles the bot's own webhook, so the
        # edit must not arm suppression and eat a genuine same-card update.
        board, _ = self._board_with("Old body", bot_api_key="bot-key")
        board.edit_card("c1", description="New body")

        event = board.parse_webhook(
            {"authorization": "Bearer sec"},
            json.dumps(
                {
                    "event": "cardUpdate",
                    "data": {"item": {"id": "c1"}},
                    "user": {"username": "admin"},
                }
            ).encode(),
        )
        self.assertIsNotNone(event)
        self.assertEqual(event.event_type, "task.updated")
        self.assertEqual(event.task_id, "c1")

    def test_title_only_does_not_touch_description(self):
        board, calls = self._board_with("Old body\n\n<!-- agy-session:sess-1 -->")

        board.edit_card("c1", title="Renamed")

        _, _, payload, _ = self._patch_payload(calls)
        self.assertEqual(payload, {"name": "Renamed"})
        self.assertFalse([c for c in calls if c[0] == "GET"])

    def test_blank_title_raises_and_does_not_patch(self):
        board, calls = self._board_with("Old body")

        with self.assertRaises(ValueError):
            board.edit_card("c1", title="   ")
        self.assertFalse([c for c in calls if c[0] == "PATCH"])

    def test_no_fields_raises(self):
        board, calls = self._board_with("Old body")

        with self.assertRaises(ValueError):
            board.edit_card("c1")
        self.assertEqual(calls, [])

    def test_empty_task_id_raises(self):
        board, calls = self._board_with("Old body")

        with self.assertRaises(ValueError):
            board.edit_card("   ", title="New")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
