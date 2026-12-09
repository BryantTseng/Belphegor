"""Hermetic tests for the bundled skill CLI's ``create`` and ``delete`` behavior.

The CLI is loaded by file path and driven against an in-memory fake board, so
nothing touches the host's config, SQLite store, repo discovery, state root, or
task workspaces.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CLI_PATH = ROOT / "skills" / "belphegor" / "scripts" / "belphegor.py"
RETIRED_LABELS = frozenset({"plan-first", "orchestrator", "worktree", "scratch", "direct"})

# ``belphegor.runtime`` reads the webhook secret at import time; tests never use it.
os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor import jobs, kanban, liveness, runtime  # noqa: E402


def _load_cli_module():
    """Import the skill CLI as a fresh module without reading host config."""
    spec = importlib.util.spec_from_file_location("_belphegor_skill_cli_under_test", CLI_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"BELPHEGOR_REPO_ROOT": str(ROOT)}):
        spec.loader.exec_module(module)
    return module


class _FakeBoard:
    """Minimal board recording card/label writes."""

    def __init__(self) -> None:
        self.attached: list[tuple[str, str, str]] = []
        self.created: list[tuple[str, str, str, str]] = []
        self._boards = [{"id": "board-1", "name": "General", "url": "/kanban#board=board-1"}]
        self._columns = [{"id": "list-1", "name": "Backlog"}]

    def list_boards(self) -> list[dict]:
        return [dict(board) for board in self._boards]

    def board_snapshot(self, board_id: str) -> dict:
        return {
            "name": "General",
            "columns": [dict(column) for column in self._columns],
            "cards": [],
        }

    def create_card(self, board_id: str, list_id: str, title: str, description: str = "") -> dict:
        self.created.append((board_id, list_id, title, description))
        return {"id": "card-1", "title": title}

    def add_label(self, card_id: str, title: str, color: str) -> None:
        self.attached.append((card_id, title, color))

    @property
    def titles(self) -> list[str]:
        return [title for _card_id, title, _color in self.attached]


class _DeleteBoard(_FakeBoard):
    """Board fake with a configurable ``delete_card`` result or failure."""

    def __init__(self, result: bool = True, error: Exception | None = None) -> None:
        super().__init__()
        self.result = result
        self.error = error
        self.deleted: list[str] = []

    def delete_card(self, card_id: str) -> bool:
        self.deleted.append(card_id)
        if self.error is not None:
            raise self.error
        return self.result


class _FakeClient:
    """Stand-in for the CLI's ``BoardClient`` wrapper."""

    def __init__(self, board: _FakeBoard) -> None:
        self.board = board
        self.trigger_label = "agy"
        self.default_board_name = "General"
        self.public_url = "http://localhost:8787"
        self.closed = False

    def task_url(self, card_id: str) -> str:
        return f"http://localhost:8787/kanban?card={card_id}"

    def board_url(self, board_id: str) -> str:
        return f"/kanban#board={board_id}"

    def close(self) -> None:
        self.closed = True


class SkillCliCreateLabelsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()
        self.board = _FakeBoard()
        self.client = _FakeClient(self.board)
        patcher = mock.patch.object(self.module, "BoardClient", lambda: self.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _create(self, *argv: str) -> tuple[dict, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["belphegor.py", "create", *argv]),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            self.module.main()
        return json.loads(stdout.getvalue()), stderr.getvalue()

    def test_repo_attaches_repo_label_but_not_trigger(self) -> None:
        out, _stderr = self._create("Feature", "--repo", "clerk")
        self.assertEqual(self.board.titles, ["repo:clerk"])
        self.assertEqual(out["labels"], ["repo:clerk"])
        self.assertFalse(out["triggered"])

    def test_trigger_label_is_attached_only_with_trigger_flag(self) -> None:
        out, _stderr = self._create("Feature", "--repo", "clerk", "--trigger")
        self.assertEqual(self.board.titles, ["repo:clerk", "agy"])
        self.assertEqual(out["labels"], ["repo:clerk", "agy"])
        self.assertTrue(out["triggered"])

    def test_plain_card_attaches_no_labels(self) -> None:
        out, _stderr = self._create("Feature")
        self.assertEqual(self.board.titles, [])
        self.assertEqual(out["labels"], [])

    def test_workspace_flag_attaches_nothing(self) -> None:
        for workspace in ("worktree", "scratch"):
            with self.subTest(workspace=workspace):
                self.board.attached.clear()
                out, _stderr = self._create("Feature", "--workspace", workspace)
                self.assertEqual(self.board.titles, [])
                self.assertEqual(out["labels"], [])

    def test_mode_flags_attach_nothing(self) -> None:
        out, _stderr = self._create("Feature", "--plan-first", "--orchestrator")
        self.assertEqual(self.board.titles, [])
        self.assertEqual(out["labels"], [])

    def test_direct_and_just_do_it_attach_nothing_but_warn(self) -> None:
        out, stderr = self._create("Feature", "--direct", "--just-do-it")
        self.assertEqual(self.board.titles, [])
        self.assertEqual(out["labels"], [])
        self.assertIn("retired", stderr.lower())

    def test_retired_labels_are_never_attached(self) -> None:
        combos = (
            (),
            ("--repo", "clerk"),
            ("--trigger",),
            ("--workspace", "worktree"),
            ("--workspace", "scratch"),
            ("--plan-first",),
            ("--orchestrator",),
            ("--direct",),
            ("--just-do-it",),
            (
                "--repo",
                "clerk",
                "--trigger",
                "--workspace",
                "worktree",
                "--plan-first",
                "--orchestrator",
                "--direct",
                "--just-do-it",
            ),
        )
        for argv in combos:
            with self.subTest(argv=argv):
                self.board.attached.clear()
                self._create("Feature", *argv)
                self.assertFalse(set(self.board.titles) & RETIRED_LABELS)


class SkillCliDeleteTest(unittest.TestCase):
    """``delete`` goes through ``belphegor.kanban.delete_card``, not the provider.

    The service's guards, queue operations and artifact purge are patched so the
    test stays hermetic (no host state root, journal or task workspace touched)
    while still exercising the real dispatch, error mapping and success message.
    """

    def setUp(self) -> None:
        self.module = _load_cli_module()
        previous_board = runtime.BOARD
        self.addCleanup(setattr, runtime, "BOARD", previous_board)
        self.exit_error: SystemExit | None = None

    def _run(
        self, board: _FakeBoard, *, active_kind: str | None = None
    ) -> tuple[str, str]:
        client = _FakeClient(board)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(self.module, "BoardClient", lambda: client)
            )
            stack.enter_context(
                mock.patch.object(sys, "argv", ["belphegor.py", "delete", "c1"])
            )
            stack.enter_context(
                mock.patch.object(liveness, "active_kind", return_value=active_kind)
            )
            stack.enter_context(
                mock.patch.object(jobs, "has_claimed", return_value=False)
            )
            stack.enter_context(
                mock.patch.object(runtime, "has_procs", return_value=False)
            )
            stack.enter_context(mock.patch.object(jobs, "cancel_queued"))
            stack.enter_context(mock.patch.object(runtime, "take_steer"))
            stack.enter_context(mock.patch.object(runtime, "clear_cancel"))
            stack.enter_context(mock.patch.object(kanban, "invalidate"))
            self.purge = stack.enter_context(
                mock.patch.object(kanban, "_purge_card_artifacts")
            )
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    self.module.main()
                except SystemExit as exc:
                    self.exit_error = exc
        return stdout.getvalue(), stderr.getvalue()

    def test_delete_card_runs_the_guarded_service_and_purges(self) -> None:
        board = _DeleteBoard(result=True)

        out, _stderr = self._run(board)

        self.assertIsNone(self.exit_error)
        self.assertIs(runtime.BOARD, board)
        self.assertEqual(board.deleted, ["c1"])
        self.purge.assert_called_once_with("c1")
        self.assertIn("Deleted card c1", out)

    def test_missing_card_exits_non_zero_without_purging(self) -> None:
        board = _DeleteBoard(result=False)

        self._run(board)

        assert self.exit_error is not None
        self.assertNotEqual(self.exit_error.code, 0)
        self.assertIn("not found", str(self.exit_error))
        self.assertEqual(board.deleted, ["c1"])
        self.purge.assert_not_called()

    def test_busy_card_is_refused_before_deleting(self) -> None:
        board = _DeleteBoard(result=True)

        self._run(board, active_kind="run")

        assert self.exit_error is not None
        self.assertNotEqual(self.exit_error.code, 0)
        self.assertIn("stop the running turn", str(self.exit_error))
        self.assertEqual(board.deleted, [])
        self.purge.assert_not_called()

    def test_audited_card_is_refused_before_deleting(self) -> None:
        board = _DeleteBoard(result=True)

        self._run(board, active_kind="audit")

        assert self.exit_error is not None
        self.assertIn("audit is running", str(self.exit_error))
        self.assertEqual(board.deleted, [])
        self.purge.assert_not_called()

    def test_board_without_delete_support_explains_itself(self) -> None:
        self._run(_FakeBoard())

        assert self.exit_error is not None
        self.assertNotEqual(self.exit_error.code, 0)
        self.assertIn("does not support", str(self.exit_error))
        self.assertNotIn("not found", str(self.exit_error))

    def test_provider_default_not_implemented_maps_to_unsupported(self) -> None:
        board = _DeleteBoard(error=NotImplementedError("base provider"))

        self._run(board)

        assert self.exit_error is not None
        self.assertIn("does not support deleting cards", str(self.exit_error))
        self.assertEqual(board.deleted, ["c1"])
        self.purge.assert_not_called()


if __name__ == "__main__":
    unittest.main()
