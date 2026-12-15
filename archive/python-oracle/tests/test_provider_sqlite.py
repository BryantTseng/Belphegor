"""Tests for the built-in SQLite board provider."""

from __future__ import annotations

import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _path in (str(ROOT), str(ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from providers import BoardProvider  # noqa: E402
from providers.sqlite import (  # noqa: E402
    RETIRED_LABEL_NAMES,
    RETIRED_LIST_NAMES,
    STANDARD_COLUMNS,
    BuiltinBoard,
    sniff_image_mime,
)


class BuiltinProviderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.board = BuiltinBoard(
            root / "board.sqlite3",
            root / "attachments",
            public_url="http://localhost:8787",
        )
        self.board.ensure_setup()
        boards = self.board.list_boards()
        self.assertEqual(len(boards), 1)
        self.general = boards[0]
        self.snapshot = self.board.board_snapshot(self.general["id"])
        self.columns = {column["name"]: column for column in self.snapshot["columns"]}

    def tearDown(self) -> None:
        self.board.close()
        self.tmp.cleanup()

    def _card(
        self, title: str = "Card", list_name: str = "To-Do", description: str = ""
    ) -> dict:
        return self.board.create_card(
            self.general["id"],
            self.columns[list_name]["id"],
            title,
            description,
        )

    # --------------------------------------------------------------- setup

    def test_ensure_setup_seeds_general_board_columns_and_labels(self) -> None:
        self.assertIsInstance(self.board, BoardProvider)
        self.assertEqual(self.board.name, "builtin")
        self.assertEqual(self.board.reconcile_interval, 60)
        self.assertEqual(self.general["name"], "General")
        self.assertEqual(
            [column["name"] for column in self.snapshot["columns"]],
            [
                "Backlog",
                "To-Do",
                "Queue",
                "Need Action",
                "Planning",
                "Doing",
                "Done",
            ],
        )
        self.assertEqual(self.columns["Done"]["type"], "closed")
        self.assertEqual(self.columns["To-Do"]["type"], "active")

        label_titles = {label["title"] for label in self.snapshot["labels"]}
        self.assertIn(self.board.trigger_label, label_titles)
        self.assertIn("just-do-it", label_titles)
        for retired in ("plan-first", "orchestrator", "worktree", "scratch", "direct"):
            self.assertNotIn(retired, label_titles)

        # Idempotent: reconcile must not duplicate rows.
        self.board.ensure_setup()
        after = self.board.board_snapshot(self.general["id"])
        self.assertEqual(len(self.board.list_boards()), 1)
        self.assertEqual(len(after["columns"]), 7)
        self.assertEqual(len(after["labels"]), len(self.snapshot["labels"]))

    def test_ensure_setup_purges_retired_builtin_labels(self) -> None:
        card = self._card("Legacy labels")
        self.board.add_label(card["id"], "plan-first", "#fbc02d")
        self.board.add_label(card["id"], "scratch", "#9e9e9e")
        self.board.add_label(card["id"], "just-do-it", "#ad1457")

        before = self.board.board_snapshot(self.general["id"])
        self.assertIn("plan-first", {label["title"] for label in before["labels"]})
        self.assertIn("scratch", {label["title"] for label in before["labels"]})

        self.board.ensure_setup()

        after = self.board.board_snapshot(self.general["id"])
        titles = {label["title"] for label in after["labels"]}
        self.assertNotIn("plan-first", titles)
        self.assertNotIn("scratch", titles)
        self.assertIn("just-do-it", titles)
        self.assertIn(self.board.trigger_label, titles)
        by_id = {item["id"]: item for item in after["cards"]}
        card_titles = {label["title"] for label in by_id[card["id"]]["labels"]}
        self.assertEqual(card_titles, {"just-do-it"})
        # No orphaned attachments remain for the purged labels.
        orphans = self.board._conn().execute(
            """
            SELECT COUNT(*) FROM card_labels cl
            LEFT JOIN labels lb ON lb.id = cl.label_id
            WHERE lb.id IS NULL
            """
        ).fetchone()[0]
        self.assertEqual(orphans, 0)

        # Purging is idempotent and does not resurrect or duplicate labels.
        self.board.ensure_setup()
        again = self.board.board_snapshot(self.general["id"])
        self.assertEqual(
            {label["title"] for label in again["labels"]}, titles
        )
        self.assertEqual(len(again["labels"]), len(after["labels"]))

        with self.subTest("trigger label named like a retired label survives"):
            guarded_root = Path(self.tmp.name) / "worktree-trigger"
            guarded = BuiltinBoard(
                guarded_root / "board.sqlite3",
                guarded_root / "attachments",
                trigger_label="worktree",
            )
            try:
                guarded.ensure_setup()
                board_id = guarded.list_boards()[0]["id"]
                guarded_titles = {
                    label["title"]
                    for label in guarded.board_snapshot(board_id)["labels"]
                }
                self.assertEqual(guarded_titles, {"worktree", "just-do-it"})
                # The guard is not a one-shot exemption: it holds on every tick.
                guarded.ensure_setup()
                again_titles = {
                    label["title"]
                    for label in guarded.board_snapshot(board_id)["labels"]
                }
                self.assertEqual(again_titles, guarded_titles)
            finally:
                guarded.close()

        with self.subTest("labels outside the retired set survive the purge"):
            board_root = Path(self.tmp.name) / "keep-labels"
            board = BuiltinBoard(
                board_root / "board.sqlite3", board_root / "attachments"
            )
            try:
                board.ensure_setup()
                board_id = board.list_boards()[0]["id"]
                columns = {
                    column["name"]: column["id"]
                    for column in board.board_snapshot(board_id)["columns"]
                }
                card = board.create_card(board_id, columns["To-Do"], "Label zoo")
                kept = (
                    "repo:clerk",
                    "model:x",
                    "audited",
                    "audit:security",
                    "audit-request",
                    "just-do-it",
                )
                retired = (
                    "plan-first",
                    "orchestrator",
                    "worktree",
                    "scratch",
                    "direct",
                )
                self.assertEqual(set(retired), set(RETIRED_LABEL_NAMES))
                for title in (*kept, *retired):
                    board.add_label(card["id"], title, "#123456")

                board.ensure_setup()

                after_purge = board.board_snapshot(board_id)
                live_titles = {label["title"] for label in after_purge["labels"]}
                for title in kept:
                    self.assertIn(title, live_titles)
                for title in retired:
                    self.assertNotIn(title, live_titles)
                by_id = {item["id"]: item for item in after_purge["cards"]}
                card_titles = {
                    label["title"] for label in by_id[card["id"]]["labels"]
                }
                self.assertEqual(card_titles, set(kept))
            finally:
                board.close()

    def test_retired_auditing_and_flagged_lists_move_cards_to_need_action(self) -> None:
        self.assertEqual(RETIRED_LIST_NAMES, frozenset({"auditing", "flagged"}))
        root = Path(self.tmp.name) / "legacy"
        board = BuiltinBoard(root / "board.sqlite3", root / "attachments")
        try:
            legacy = board.create_board(
                "General",
                ["To-Do", "Need Action", "Auditing", "Done", "Flagged"],
            )
            columns = {
                column["name"]: column["id"]
                for column in board.board_snapshot(legacy["id"])["columns"]
            }
            # The snapshot already hides retired lists, so read their ids
            # straight from the database (as an imported board would have).
            legacy_ids = {
                str(row["name"]): str(row["id"])
                for row in board._conn()
                .execute(
                    "SELECT id, name FROM lists WHERE board_id = ?",
                    (legacy["id"],),
                )
                .fetchall()
            }
            audit_card = board.create_card(
                legacy["id"], legacy_ids["Auditing"], "Audit me"
            )
            flagged_card = board.create_card(
                legacy["id"], legacy_ids["Flagged"], "Flagged card"
            )
            todo_card = board.create_card(legacy["id"], columns["To-Do"], "Todo card")

            board.ensure_setup()

            snapshot = board.board_snapshot(legacy["id"])
            names = [column["name"] for column in snapshot["columns"]]
            self.assertNotIn("Auditing", names)
            self.assertNotIn("Flagged", names)
            self.assertEqual(set(names), {name for name, _ in STANDARD_COLUMNS})
            by_id = {card["id"]: card for card in snapshot["cards"]}
            self.assertEqual(by_id[audit_card["id"]]["list_name"], "Need Action")
            self.assertEqual(by_id[flagged_card["id"]]["list_name"], "Need Action")
            self.assertEqual(by_id[todo_card["id"]]["list_name"], "To-Do")

            # Retiring is idempotent.
            board.ensure_setup()
            after = board.board_snapshot(legacy["id"])
            self.assertEqual(
                [column["name"] for column in after["columns"]], names
            )
            self.assertEqual(
                len([card for card in after["cards"] if card["id"] in {audit_card["id"], flagged_card["id"]}]),
                2,
            )
        finally:
            board.close()

    def test_ensure_setup_swaps_planning_and_need_action_positions(self) -> None:
        root = Path(self.tmp.name) / "legacy-order"
        board = BuiltinBoard(root / "board.sqlite3", root / "attachments")
        try:
            legacy = board.create_board(
                "General",
                [
                    "Backlog",
                    "To-Do",
                    "Queue",
                    "Planning",
                    "Need Action",
                    "Doing",
                    "Done",
                ],
            )

            def current() -> dict[str, tuple[str, float]]:
                return {
                    str(row["name"]): (str(row["id"]), float(row["position"]))
                    for row in board._conn()
                    .execute(
                        "SELECT id, name, position FROM lists WHERE board_id = ?",
                        (legacy["id"],),
                    )
                    .fetchall()
                }

            before = current()
            planning_card = board.create_card(
                legacy["id"], before["Planning"][0], "Plan it"
            )
            action_card = board.create_card(
                legacy["id"], before["Need Action"][0], "Answer it"
            )

            board.ensure_setup()

            after = current()
            snapshot = board.board_snapshot(legacy["id"])
            self.assertEqual(
                [column["name"] for column in snapshot["columns"]],
                [name for name, _ in STANDARD_COLUMNS],
            )
            # Rows are preserved by id; only the two positions trade places.
            for name, (list_id, position) in before.items():
                self.assertEqual(after[name][0], list_id)
                if name == "Planning":
                    self.assertEqual(after[name][1], before["Need Action"][1])
                elif name == "Need Action":
                    self.assertEqual(after[name][1], before["Planning"][1])
                else:
                    self.assertEqual(after[name][1], position)
            self.assertLess(after["Need Action"][1], after["Planning"][1])

            # Cards keep their original columns.
            cards = {card["id"]: card for card in snapshot["cards"]}
            self.assertEqual(cards[planning_card["id"]]["list_name"], "Planning")
            self.assertEqual(
                cards[planning_card["id"]]["list_id"], before["Planning"][0]
            )
            self.assertEqual(cards[action_card["id"]]["list_name"], "Need Action")
            self.assertEqual(
                cards[action_card["id"]]["list_id"], before["Need Action"][0]
            )

            # Swapping is idempotent: a second pass changes nothing.
            board.ensure_setup()
            self.assertEqual(current(), after)
        finally:
            board.close()

    def test_snapshot_and_list_boards_hide_leftover_retired_lists(self) -> None:
        legacy = self.board.create_board(
            "Legacy",
            ["To-Do", "Need Action", "Auditing", "Done", "Flagged"],
        )
        columns = {
            column["name"]: column["id"]
            for column in self.board.board_snapshot(legacy["id"])["columns"]
        }
        auditing_id = self.board._conn().execute(
            "SELECT id FROM lists WHERE board_id = ? AND lower(name) = 'auditing'",
            (legacy["id"],),
        ).fetchone()["id"]
        visible = self.board.create_card(legacy["id"], columns["To-Do"], "Visible")
        hidden = self.board.create_card(legacy["id"], auditing_id, "Hidden")

        snapshot = self.board.board_snapshot(legacy["id"])
        self.assertEqual(
            [column["name"] for column in snapshot["columns"]],
            ["To-Do", "Need Action", "Done"],
        )
        self.assertEqual([card["id"] for card in snapshot["cards"]], [visible["id"]])
        self.assertNotIn(hidden["id"], {card["id"] for card in snapshot["cards"]})

        entry = next(
            board for board in self.board.list_boards() if board["name"] == "Legacy"
        )
        self.assertEqual(entry["columns"], ["To-Do", "Need Action", "Done"])
        self.assertEqual(entry["card_count"], 1)

    def test_from_env_paths_board_name_and_public_url(self) -> None:
        root = Path(self.tmp.name) / "state"
        db_path = root / "custom" / "board.sqlite3"
        board = BuiltinBoard.from_env(
            {
                "BELPHEGOR_BOARD_DB": str(db_path),
                "BELPHEGOR_PUBLIC_URL": "http://example.test:9123",
                "BELPHEGOR_TRIGGER_LABEL": "agent",
                "BELPHEGOR_DEFAULT_BOARD_NAME": "Workspace",
            }
        )
        try:
            self.assertEqual(board.db_path, db_path)
            self.assertEqual(board.attachments_dir, db_path.parent / "attachments")
            board.ensure_setup()
            self.assertEqual(board.list_boards()[0]["name"], "Workspace")
            bid = board.list_boards()[0]["id"]
            card = board.create_card(
                bid,
                board.board_snapshot(bid)["columns"][1]["id"],
                "Env card",
            )
            self.assertEqual(
                board.task_url(card["id"]),
                f"http://example.test:9123/kanban#card={card['id']}",
            )
            self.assertIn("agent", {label["title"] for label in board.board_snapshot(bid)["labels"]})
        finally:
            board.close()

    def test_create_board_and_card_count(self) -> None:
        work = self.board.create_board("Work", ["To-Do", "Done", "Custom"])
        self.assertRegex(work["id"], r"^\d{19}$")
        self.assertEqual(work["columns"], ["To-Do", "Done", "Custom"])

        work_snapshot = self.board.board_snapshot(work["id"])
        work_columns = {column["name"]: column for column in work_snapshot["columns"]}
        self.assertEqual(work_columns["Done"]["type"], "closed")
        self.assertEqual(work_columns["To-Do"]["type"], "active")

        self.board.create_card(work["id"], work_columns["To-Do"]["id"], "Task")
        boards = {entry["name"]: entry for entry in self.board.list_boards()}
        self.assertEqual(boards["Work"]["card_count"], 1)

    # ------------------------------------------------------- cards and moves

    def test_create_card_shape_and_sparse_position_moves(self) -> None:
        card = self._card("Fix it", description="Body")
        self.assertRegex(card["id"], r"^\d{19}$")
        self.assertEqual(card["index"], card["id"][-4:])
        self.assertEqual(card["title"], "Fix it")
        self.assertEqual(card["list_name"], "To-Do")
        self.assertEqual(card["position"], 65536)
        self.assertFalse(card["done"])
        self.assertFalse(card["has_session"])
        self.assertIsNone(card["session_id"])
        self.assertEqual(card["labels"], [])
        self.assertEqual(card["comment_count"], 0)

        self.assertTrue(
            self.board.move_card(card["id"], self.columns["Done"]["id"], 123.5)
        )
        snapshot = self.board.board_snapshot(self.general["id"])
        moved = next(item for item in snapshot["cards"] if item["id"] == card["id"])
        self.assertEqual(moved["list_name"], "Done")
        self.assertEqual(moved["position"], 123.5)
        self.assertTrue(moved["done"])

        task = self.board.get_task(card["id"])
        self.assertTrue(task.done)
        self.assertEqual(task.index, card["id"][-4:])
        self.assertEqual(self.board.current_bucket(task), "done")

        self.assertTrue(self.board.move_to(task, "To-Do"))
        task = self.board.get_task(card["id"])
        self.assertFalse(task.done)
        self.assertEqual(self.board.current_bucket(task), "to-do")
        self.assertFalse(self.board.move_to(task, "does-not-exist"))

    def test_move_card_rejects_cross_board_list(self) -> None:
        card = self._card()
        other = self.board.create_board("Other", ["To-Do"])
        other_list = self.board.board_snapshot(other["id"])["columns"][0]["id"]
        self.assertFalse(self.board.move_card(card["id"], other_list))

    # ------------------------------------------------------------ comments

    def test_comments_are_ordered_and_classified_by_stored_author_kind(self) -> None:
        card = self._card()
        bot = self.board.post_comment(card["id"], "bot first")
        self.board.post_user_comment(card["id"], "🤖 Bridge is a human marker here")
        human = self.board.get_comments(card["id"])[1]

        comments = self.board.get_comments(card["id"])
        self.assertEqual([comment.id for comment in comments], [bot.id, human.id])
        self.assertTrue(self.board.is_from_bot(comments[0]))
        self.assertFalse(self.board.is_from_bot(comments[1]))
        self.assertEqual(comments[1].author_username, "you")
        self.assertTrue(comments[1].created_at)

        self.board.edit_comment(card["id"], bot.id, "bot edited")
        self.assertEqual(self.board.get_comments(card["id"])[0].body_text, "bot edited")

        # publish must keep the placeholder id and replace its body.
        placeholder = self.board.post_comment(card["id"], "⏳ working")
        before = [comment.id for comment in self.board.get_comments(card["id"])]
        self.board.publish(card["id"], placeholder.id, "final answer")
        after = self.board.get_comments(card["id"])
        self.assertEqual([comment.id for comment in after], before)
        published = next(comment for comment in after if comment.id == placeholder.id)
        self.assertEqual(published.body_text, "final answer")
        self.assertTrue(self.board.is_from_bot(published))

        self.board.delete_comment(card["id"], human.id)
        self.assertNotIn(human.id, [c.id for c in self.board.get_comments(card["id"])])

    # -------------------------------------------------------------- labels

    def test_add_and_remove_labels(self) -> None:
        card = self._card()
        self.board.add_label(card["id"], "bug", "#ff0000")
        self.board.add_label(card["id"], "bug", "#ff0000")

        snapshot = self.board.board_snapshot(self.general["id"])
        labels = next(c for c in snapshot["cards"] if c["id"] == card["id"])["labels"]
        self.assertEqual([label["title"] for label in labels], ["bug"])
        self.assertEqual(labels[0]["color"], "#ff0000")
        self.assertIn("bug", {label["title"] for label in snapshot["labels"]})

        task = self.board.get_task(card["id"])
        self.board.remove_labels(task, lambda title: title == "bug")
        task = self.board.get_task(card["id"])
        self.assertNotIn("bug", task.label_titles)

    def test_remove_labels_skips_synthesized_session_label(self) -> None:
        card = self._card()
        self.board.attach_session_label(
            card["id"], "sess-1", "session:", "9e9e9e", provider="opencode"
        )
        task = self.board.get_task(card["id"])
        self.assertIn("session:sess-1", task.label_titles)

        self.board.remove_labels(task, lambda title: title.startswith("session:"))
        task = self.board.get_task(card["id"])
        self.assertIn("session:sess-1", task.label_titles)

    def _label_id(self, title: str) -> str:
        board = self.board.board_snapshot(self.general["id"])
        return next(
            label["id"] for label in board["labels"] if label["title"] == title
        )

    def test_edit_label_renames_and_recolors_the_attached_card(self) -> None:
        card = self._card()
        self.board.add_label(card["id"], "bug", "#ff0000")
        label_id = self._label_id("bug")

        renamed = self.board.edit_label(label_id, title="defect")
        self.assertEqual(renamed, {"id": label_id, "title": "defect", "color": "#ff0000"})

        recolored = self.board.edit_label(label_id, color="#00ff00")
        self.assertEqual(
            recolored, {"id": label_id, "title": "defect", "color": "#00ff00"}
        )

        snapshot = self.board.board_snapshot(self.general["id"])
        labels = next(c for c in snapshot["cards"] if c["id"] == card["id"])["labels"]
        self.assertEqual([(l["title"], l["color"]) for l in labels], [("defect", "#00ff00")])
        self.assertIn("defect", {label["title"] for label in snapshot["labels"]})
        self.assertNotIn("bug", {label["title"] for label in snapshot["labels"]})

    def test_edit_label_collision_is_case_insensitive_and_case_renames_work(self) -> None:
        card = self._card()
        self.board.add_label(card["id"], "bug", "#ff0000")
        self.board.add_label(card["id"], "feature", "#00ff00")
        bug_id = self._label_id("bug")
        feature_id = self._label_id("feature")

        with self.assertRaisesRegex(ValueError, "already exists"):
            self.board.edit_label(feature_id, title="  BUG ")
        self.assertEqual(self.board.label(feature_id)["title"], "feature")

        # Case-only rename of the same row is allowed.
        self.board.edit_label(bug_id, title="Bug")
        self.assertEqual(self.board.label(bug_id)["title"], "Bug")

    def test_label_methods_raise_keyerror_for_unknown_ids(self) -> None:
        for call in (
            lambda: self.board.label("nope"),
            lambda: self.board.edit_label("nope", title="x"),
            lambda: self.board.delete_label("nope"),
        ):
            with self.assertRaisesRegex(KeyError, "label nope not found"):
                call()

    def test_delete_label_detaches_and_removes_the_row(self) -> None:
        card = self._card()
        self.board.add_label(card["id"], "bug", "#ff0000")
        self.board.add_label(card["id"], "keep", "#00ff00")
        label_id = self._label_id("bug")

        self.board.delete_label(label_id)

        snapshot = self.board.board_snapshot(self.general["id"])
        self.assertNotIn("bug", {label["title"] for label in snapshot["labels"]})
        labels = next(c for c in snapshot["cards"] if c["id"] == card["id"])["labels"]
        self.assertEqual([label["title"] for label in labels], ["keep"])
        with self.assertRaises(KeyError):
            self.board.label(label_id)

    def test_edit_label_leaves_other_labels_untouched(self) -> None:
        card = self._card()
        self.board.add_label(card["id"], "one", "#111111")
        self.board.add_label(card["id"], "two", "#222222")
        one_id = self._label_id("one")
        two_id = self._label_id("two")

        self.board.edit_label(one_id, title="uno", color="#333333")

        self.assertEqual(self.board.label(one_id), {"id": one_id, "title": "uno", "color": "#333333"})
        self.assertEqual(self.board.label(two_id), {"id": two_id, "title": "two", "color": "#222222"})

    # ---------------------------------------------------------- checklists

    def test_checklist_append_replace_and_complete(self) -> None:
        card = self._card("Checklists")
        self.board.sync_checklist(
            card["id"], "Implementation", [("One", False), ("Two", True)]
        )
        self.board.sync_checklist(
            card["id"], "Implementation", [("One", True), ("Three", False)]
        )
        detail = self.board.card_detail(card["id"])
        checklist = detail["card"]["checklists"][0]
        self.assertEqual(checklist["name"], "Implementation")
        self.assertEqual(
            [(item["text"], item["done"]) for item in checklist["items"]],
            [("One", True), ("Two", True), ("Three", False)],
        )
        self.assertEqual(
            self.board.open_checklist_items(card["id"]), ["Three"]
        )

        # Append-only must leave existing items in place.
        self.board.sync_checklist(card["id"], "Implementation", [("Four", False)])
        self.assertEqual(len(self.board.card_detail(card["id"])["card"]["checklists"][0]["items"]), 4)

        # replace=True makes the passed items authoritative.
        self.board.sync_checklist(
            card["id"], "Implementation", [("Two", False)], replace=True
        )
        items = self.board.card_detail(card["id"])["card"]["checklists"][0]["items"]
        self.assertEqual([(item["text"], item["done"]) for item in items], [("Two", False)])

        # replace with [] clears the items but keeps the named checklist.
        self.board.sync_checklist(card["id"], "Implementation", [], replace=True)
        self.assertEqual(
            self.board.card_detail(card["id"])["card"]["checklists"],
            [{"name": "Implementation", "items": []}],
        )
        # Empty append on a missing list is a no-op.
        self.board.sync_checklist(card["id"], "Missing", [])
        self.assertEqual(len(self.board.card_detail(card["id"])["card"]["checklists"]), 1)

    def test_complete_checklists_filtered_and_all(self) -> None:
        card = self._card("Checks")
        self.board.sync_checklist(
            card["id"], "Subagents & Tasks", [("a", False), ("b", True)]
        )
        self.board.sync_checklist(card["id"], "Delivery", [("c", False)])

        self.assertEqual(
            self.board.open_checklist_items(card["id"]), ["a", "c"]
        )
        self.assertEqual(
            self.board.open_checklist_items(
                card["id"], exclude_lists={"Subagents & Tasks"}
            ),
            ["c"],
        )
        self.assertEqual(
            self.board.complete_checklists(card["id"], {"Subagents & Tasks"}), 1
        )
        self.assertEqual(self.board.open_checklist_items(card["id"]), ["c"])
        self.assertEqual(self.board.complete_checklists(card["id"]), 1)
        self.assertEqual(self.board.open_checklist_items(card["id"]), [])

    # --------------------------------------------------------- attachments

    def test_upload_read_and_sync_attachment(self) -> None:
        card = self._card("Files")
        source = Path(self.tmp.name) / "pic.png"
        source.write_bytes(b"\x89PNGDATA")

        uploaded = self.board.upload_attachment(card["id"], source, name="pic.png")
        self.assertIsNotNone(uploaded)
        assert uploaded is not None
        self.assertRegex(uploaded.id, r"^\d{19}$")
        self.assertEqual(uploaded.name, "pic.png")
        self.assertEqual(uploaded.kind, "file")
        self.assertEqual(uploaded.mime_type, "image/png")
        self.assertEqual(uploaded.size_bytes, 8)
        self.assertTrue(uploaded.is_image)
        self.assertEqual(
            uploaded.url, f"/api/kanban/attachment?id={uploaded.id}"
        )

        stored = self.board.attachments_dir / uploaded.id[:2] / uploaded.id
        self.assertTrue(stored.is_file())
        self.assertEqual(stored.read_bytes(), b"\x89PNGDATA")
        self.assertEqual(stat.S_IMODE(stored.stat().st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE(stored.parent.stat().st_mode), 0o700
        )

        data, mime, filename = self.board.attachment_bytes(uploaded.id)
        self.assertEqual((data, mime, filename), (b"\x89PNGDATA", "image/png", "pic.png"))

        detail = self.board.card_detail(card["id"])
        self.assertEqual(
            detail["card"]["attachments"],
            [
                {
                    "id": uploaded.id,
                    "name": "pic.png",
                    "is_image": True,
                    "size_bytes": 8,
                    "url": f"/api/kanban/attachment?id={uploaded.id}",
                }
            ],
        )

        dest = Path(self.tmp.name) / "work" / "attachments"
        synced = self.board.sync_attachments_in(card["id"], dest)
        self.assertEqual(len(synced), 1)
        self.assertEqual(synced[0].local_path, dest / f"{uploaded.id[-6:]}-pic.png")
        self.assertEqual(synced[0].local_path.read_bytes(), b"\x89PNGDATA")
        self.assertTrue(synced[0].is_image)

    def test_attachment_mime_uses_source_suffix_for_extensionless_name(self) -> None:
        card = self._card("Raster")
        source = Path(self.tmp.name) / "pic.png"
        source.write_bytes(b"\x89PNG\r\n\x1a\n" + b"image-bytes")

        uploaded = self.board.upload_attachment(
            card["id"],
            source,
            name="Belphegor icon - dark demon red (512px)",
        )
        assert uploaded is not None
        self.assertEqual(uploaded.name, "Belphegor icon - dark demon red (512px)")
        self.assertEqual(uploaded.mime_type, "image/png")
        self.assertTrue(uploaded.is_image)

        data, mime, _filename = self.board.attachment_bytes(uploaded.id)
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertEqual(mime, "image/png")

        detail = self.board.card_detail(card["id"])
        self.assertTrue(detail["card"]["attachments"][0]["is_image"])

    def test_attachment_mime_sniffs_extensionless_source(self) -> None:
        card = self._card("Sniffed")
        source = Path(self.tmp.name) / "blob"
        source.write_bytes(b"\x89PNG\r\n\x1a\n" + b"sniffed")

        uploaded = self.board.upload_attachment(card["id"], source, name="blob")
        assert uploaded is not None
        self.assertEqual(uploaded.mime_type, "image/png")
        self.assertTrue(uploaded.is_image)
        self.assertTrue(self.board.attachment_is_image(uploaded.id))

    def test_legacy_generic_mime_is_recovered(self) -> None:
        card = self._card("Legacy")
        source = Path(self.tmp.name) / "legacy.png"
        source.write_bytes(b"\x89PNG\r\n\x1a\n" + b"legacy")
        uploaded = self.board.upload_attachment(card["id"], source, name="legacy")
        assert uploaded is not None
        self.assertEqual(uploaded.mime_type, "image/png")

        # Simulate rows written before MIME detection used source/magic bytes.
        with self.board._write() as conn:
            conn.execute(
                "UPDATE attachments SET mime_type = 'application/octet-stream' WHERE id = ?",
                (uploaded.id,),
            )

        _data, mime, _filename = self.board.attachment_bytes(uploaded.id)
        self.assertEqual(mime, "image/png")
        self.assertTrue(self.board.attachment_is_image(uploaded.id))
        detail = self.board.card_detail(card["id"])
        self.assertTrue(detail["card"]["attachments"][0]["is_image"])
        synced = self.board.sync_attachments_in(
            card["id"], Path(self.tmp.name) / "legacy-sync"
        )
        self.assertTrue(synced[0].is_image)

    def test_extensionless_non_image_stays_generic(self) -> None:
        card = self._card("Plain")
        source = Path(self.tmp.name) / "blob"
        source.write_bytes(b"hello")

        uploaded = self.board.upload_attachment(card["id"], source, name="blob")
        assert uploaded is not None
        self.assertEqual(uploaded.mime_type, "application/octet-stream")
        self.assertFalse(uploaded.is_image)
        _data, mime, _filename = self.board.attachment_bytes(uploaded.id)
        self.assertEqual(mime, "application/octet-stream")
        self.assertFalse(self.board.attachment_is_image(uploaded.id))

    def test_svg_and_html_are_never_classified_as_images(self) -> None:
        self.assertEqual(
            sniff_image_mime(b"<svg xmlns='http://www.w3.org/2000/svg'>"), ""
        )
        self.assertEqual(sniff_image_mime(b"<!doctype html><html></html>"), "")

        card = self._card("Markup")
        svg = Path(self.tmp.name) / "logo"
        svg.write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
        uploaded_svg = self.board.upload_attachment(card["id"], svg, name="logo.svg")
        assert uploaded_svg is not None
        self.assertEqual(uploaded_svg.mime_type, "image/svg+xml")
        self.assertFalse(uploaded_svg.is_image)
        self.assertFalse(self.board.attachment_is_image(uploaded_svg.id))

        html = Path(self.tmp.name) / "page"
        html.write_bytes(b"<!doctype html><html></html>")
        uploaded_html = self.board.upload_attachment(card["id"], html, name="page.html")
        assert uploaded_html is not None
        self.assertEqual(uploaded_html.mime_type, "text/html")
        self.assertFalse(uploaded_html.is_image)
        self.assertFalse(self.board.attachment_is_image(uploaded_html.id))

    def test_attachment_size_cap_and_invalid_ids(self) -> None:
        card = self._card("Capped")
        source = Path(self.tmp.name) / "big.bin"
        source.write_bytes(b"12345")
        with mock.patch.dict(
            sys.modules,
            {"belphegor.runtime": types.SimpleNamespace(MAX_ATTACHMENT_BYTES=4)},
        ):
            self.assertIsNone(self.board.upload_attachment(card["id"], source))

        small = Path(self.tmp.name) / "small.txt"
        small.write_bytes(b"abc")
        uploaded = self.board.upload_attachment(card["id"], small)
        assert uploaded is not None
        with mock.patch.dict(
            sys.modules,
            {"belphegor.runtime": types.SimpleNamespace(MAX_ATTACHMENT_BYTES=2)},
        ):
            with self.assertRaises(ValueError):
                self.board.attachment_bytes(uploaded.id)

        self.assertIsNone(self.board.attachment_bytes("0" * 19))
        for bad in ("../etc/passwd", "bad id", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.board.attachment_bytes(bad)
        with self.assertRaises(ValueError):
            self.board.get_task("../etc/passwd")
        with self.assertRaises(ValueError):
            self.board.edit_card("")

    # ------------------------------------------------------- UI API shapes

    def test_board_snapshot_and_card_detail_shapes(self) -> None:
        card = self._card("Shape", description="**bold**\n\nline")
        self.board.add_label(card["id"], "bug", "ff0000")
        self.board.post_comment(card["id"], "**hello**")
        self.board.sync_checklist(card["id"], "Steps", [("do it", False)])

        snapshot = self.board.board_snapshot(self.general["id"])
        self.assertEqual(set(snapshot), {"id", "name", "columns", "labels", "cards"})
        self.assertEqual(set(snapshot["columns"][0]), {"id", "name", "type"})
        self.assertEqual(set(snapshot["labels"][0]), {"id", "title", "color"})
        snap_card = next(item for item in snapshot["cards"] if item["id"] == card["id"])
        self.assertEqual(
            set(snap_card),
            {
                "id",
                "title",
                "description",
                "comment_count",
                "list_id",
                "list_name",
                "position",
                "index",
                "done",
                "has_session",
                "session_id",
                "labels",
                "blocked_by",
                "blocks",
            },
        )
        self.assertEqual(snap_card["description"], "**bold**\n\nline")
        self.assertEqual(snap_card["comment_count"], 1)
        self.assertEqual(snap_card["labels"][0]["title"], "bug")

        detail = self.board.card_detail(card["id"])
        self.assertEqual(detail["session_id"], None)
        body = detail["card"]
        self.assertIn("<strong>bold</strong>", body["body_html"])
        self.assertEqual(set(body["comments"][0]), {
            "id",
            "author",
            "is_bot",
            "is_self",
            "body_text",
            "body_html",
            "created_at",
        })
        self.assertTrue(body["comments"][0]["is_bot"])
        self.assertIn("<strong>hello</strong>", body["comments"][0]["body_html"])
        checklist = body["checklists"][0]
        self.assertEqual(checklist["name"], "Steps")
        self.assertEqual(
            [
                {"text": item["text"], "done": item["done"]}
                for item in checklist["items"]
            ],
            [{"text": "do it", "done": False}],
        )

    # -------------------------------------------------------------- sessions

    def test_session_footer_round_trip_and_edit_preserves_tag(self) -> None:
        card = self._card("Session", description="Original body")
        self.board.attach_session_label(
            card["id"], "sess-abc", "session:", "9e9e9e", provider="opencode"
        )

        task = self.board.get_task(card["id"])
        self.assertEqual(task.description_text, "Original body")
        self.assertIn("session:sess-abc", task.label_titles)
        self.assertEqual(task.index, card["id"][-4:])

        snapshot = self.board.board_snapshot(self.general["id"])
        item = next(c for c in snapshot["cards"] if c["id"] == card["id"])
        self.assertTrue(item["has_session"])
        self.assertEqual(item["session_id"], "sess-abc")
        self.assertEqual(item["description"], "Original body")

        # Editing strips pasted session tags and re-appends the existing one.
        edited = self.board.edit_card(
            card["id"],
            description="Edited body\n\n<!-- kanban-session:evil -->",
        )
        self.assertEqual(edited["id"], card["id"])
        self.assertEqual(edited["name"], "Session")
        detail = self.board.card_detail(card["id"])
        self.assertEqual(detail["card"]["description"], "Edited body")
        self.assertEqual(detail["session_id"], "sess-abc")
        self.assertEqual(
            self.board.get_task(card["id"]).label_titles.count("session:sess-abc"), 1
        )

        # A second attach replaces the old footer instead of stacking tags.
        self.board.attach_session_label(
            card["id"], "sess-def", "session:", "9e9e9e", provider="builtin"
        )
        titles = self.board.get_task(card["id"]).label_titles
        self.assertIn("session:sess-def", titles)
        self.assertNotIn("session:sess-abc", titles)

        self.board.edit_card(card["id"], title="Renamed")
        self.assertEqual(self.board.get_task(card["id"]).title, "Renamed")

    # --------------------------------------------------------- triggered/misc

    def test_list_triggered_tasks_and_webhook(self) -> None:
        first = self._card("First")
        self._card("Second")
        self.board.add_label(first["id"], "ai", "4f7cff")
        self.board.add_label(first["id"], "bug", "ff0000")

        triggered = self.board.list_triggered_tasks("ai")
        self.assertEqual([task.id for task in triggered], [first["id"]])
        self.assertEqual(self.board.list_triggered_tasks("AI")[0].id, first["id"])
        self.assertEqual(self.board.list_triggered_tasks("missing"), [])

        # Done cards stay discoverable for recovery/reconcile.
        self.assertTrue(
            self.board.move_card(first["id"], self.columns["Done"]["id"])
        )
        self.assertEqual(
            [task.id for task in self.board.list_triggered_tasks("ai")],
            [first["id"]],
        )

        self.assertIsNone(self.board.parse_webhook({}, b"{}"))
        self.assertTrue(self.board.task_url(first["id"]).endswith(f"/kanban#card={first['id']}"))

    def test_done_is_derived_from_list_name_or_closed_type(self) -> None:
        card = self._card("Done check")
        task = self.board.get_task(card["id"])
        self.assertFalse(task.done)

        self.board.move_card(card["id"], self.columns["Done"]["id"])
        self.assertTrue(self.board.get_task(card["id"]).done)
        self.assertTrue(self.board.card_detail(card["id"])["card"]["done"])

        # A `closed` list that is not named "done" also counts as done.
        board = self.board.create_board("ClosedBoard", ["Work", "Shipped"])
        with self.board._write() as conn:  # noqa: SLF001 - test repairs a list type
            conn.execute(
                "UPDATE lists SET type = 'closed' WHERE id = ?",
                (
                    self.board.board_snapshot(board["id"])["columns"][1]["id"],
                ),
            )
        closed_card = self.board.create_card(
            board["id"],
            self.board.board_snapshot(board["id"])["columns"][1]["id"],
            "Shipped card",
        )
        self.assertTrue(self.board.get_task(closed_card["id"]).done)

    # ------------------------------------------------------------- deletion

    def test_delete_card_removes_row_children_and_attachment_files(self) -> None:
        card = self._card("Delete me", description="goes away")
        cid = card["id"]
        self.board.add_label(cid, "agy", "4f7cff")
        self.board.post_user_comment(cid, "a comment")
        self.board.sync_checklist(cid, "Tasks", [("one", False), ("two", True)])
        source = Path(self.tmp.name) / "gone.png"
        source.write_bytes(b"\x89PNGDATA")
        uploaded = self.board.upload_attachment(cid, source, name="gone.png")
        assert uploaded is not None
        stored = self.board.attachments_dir / uploaded.id[:2] / uploaded.id
        self.assertTrue(stored.is_file())

        # The card is discoverable through both the snapshot and trigger lookup.
        self.assertIn(
            cid,
            [row["id"] for row in self.board.board_snapshot(self.general["id"])["cards"]],
        )
        self.assertEqual([task.id for task in self.board.list_triggered_tasks("agy")], [cid])

        self.assertTrue(self.board.delete_card(cid))

        with self.assertRaises(ValueError):
            self.board.card_detail(cid)
        with self.assertRaises(ValueError):
            self.board.get_task(cid)
        self.assertNotIn(
            cid,
            [row["id"] for row in self.board.board_snapshot(self.general["id"])["cards"]],
        )
        self.assertEqual(self.board.list_triggered_tasks("agy"), [])
        self.assertFalse(stored.exists())

        with self.board._write() as conn:  # noqa: SLF001 - assert child rows are gone
            self.assertEqual(
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM cards WHERE id = ?", (cid,)
                    ).fetchone()[0]
                ),
                0,
            )
            for table in ("comments", "card_labels", "checklists", "attachments"):
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE card_id = ?", (cid,)
                ).fetchone()[0]
                self.assertEqual(int(count), 0, table)
            items = conn.execute(
                """
                SELECT COUNT(*) FROM checklist_items i
                JOIN checklists c ON c.id = i.checklist_id
                WHERE c.card_id = ?
                """,
                (cid,),
            ).fetchone()[0]
            self.assertEqual(int(items), 0)

    def test_delete_card_is_idempotent_and_rejects_bad_ids(self) -> None:
        card = self._card("Once")

        self.assertTrue(self.board.delete_card(card["id"]))
        self.assertFalse(self.board.delete_card(card["id"]))
        self.assertFalse(self.board.delete_card("missing-card"))
        with self.assertRaises(ValueError):
            self.board.delete_card("")
        with self.assertRaises(ValueError):
            self.board.delete_card(None)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
