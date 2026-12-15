"""Tests for multi-board routing, board-aware intake, and dashboard overview."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

import bridge  # noqa: E402
from belphegor import run_events, runtime, task_model, workspace
from providers import Label, Task  # noqa: E402


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@local"], check=True, capture_output=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


class _FakeBoard:
    """Minimal board recording label mutations for intake/routing tests."""

    def __init__(self, task: Task, bucket: str = "to-do"):
        self.labels = {l.title.strip().lower(): l.title for l in task.labels}
        self._task = task
        self._bucket = bucket

    def current_bucket(self, task: Task) -> str:
        return self._bucket

    def add_label(self, task_id: str, title: str, color: str) -> None:
        self.labels[title.strip().lower()] = title

    def remove_labels(self, task: Task, predicate) -> None:
        for key in [k for k, v in self.labels.items() if predicate(v)]:
            del self.labels[key]

    def get_task(self, task_id: str) -> Task:
        return Task(
            id=self._task.id,
            title=self._task.title,
            project_name=self._task.project_name,
            labels=[Label(id=str(i), title=v) for i, v in enumerate(self.labels.values())],
        )


class TestMultiBoardRouting(unittest.TestCase):
    def setUp(self):
        self.repos = {"clerk": Path("/tmp/repos/clerk"), "dotfiles": Path("/tmp/repos/dotfiles")}
        self.workdirs = {k: [(k, v)] for k, v in self.repos.items()}
        self.mock_board = SimpleNamespace(
            current_bucket=lambda t: "to-do",
            list_boards=lambda: [],
        )
        self.mock_agent = SimpleNamespace(name="opencode")
        # Approval is journal-derived; keep these routing tests independent of
        # any real run journal on disk.
        self._approval = mock.patch.object(
            run_events, "has_approved_plan", return_value=False
        )
        self._approval.start()
        self.addCleanup(self._approval.stop)

    def test_repo_board_infers_worktree_and_skips_workspace_intake(self):
        task = Task(
            id="c1",
            title="Fix bug",
            project_name="clerk",
            labels=[Label(id="1", title="ai"), Label(id="2", title="direct")],
        )
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", self.mock_board, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            self.assertEqual(bridge.workspace_mode_of(task), "worktree")
            rname, rpath = bridge.resolve_repo(task)
            self.assertEqual(rname, "clerk")
            self.assertEqual(rpath, self.repos["clerk"])
            self.assertFalse(bridge.needs_intake(task))

    def test_general_board_infers_scratch(self):
        task = Task(
            id="c2",
            title="Quick note about clerk",
            project_name="General",
            labels=[Label(id="1", title="ai"), Label(id="2", title="plan-first"), Label(id="3", title="repo:clerk")],
        )
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", self.mock_board, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            self.assertEqual(bridge.workspace_mode_of(task), "scratch")
            self.assertEqual(bridge.resolve_workdir(task), (None, []))
            self.assertFalse(bridge.needs_intake(task))

    def test_explicit_labels_override_board_inference(self):
        task_scratch_on_repo = Task(
            id="c3",
            title="Scratch on clerk",
            project_name="clerk",
            labels=[Label(id="1", title="scratch"), Label(id="2", title="direct")],
        )
        task_inplace_on_repo = Task(
            id="c4",
            title="In-place on clerk",
            project_name="clerk",
            labels=[Label(id="1", title="in-place"), Label(id="2", title="direct")],
        )
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", self.mock_board, create=True),
        ):
            self.assertEqual(bridge.workspace_mode_of(task_scratch_on_repo), "scratch")
            self.assertEqual(bridge.resolve_workdir(task_scratch_on_repo), (None, []))
            self.assertEqual(bridge.workspace_mode_of(task_inplace_on_repo), "in-place")
            self.assertEqual(bridge.resolve_workdir(task_inplace_on_repo)[0], "clerk")

    def test_missing_execution_mode_still_triggers_intake_with_board_hint(self):
        task = Task(id="c5", title="New feature", project_name="clerk", labels=[Label(id="1", title="ai")])
        with (
            tempfile.TemporaryDirectory() as prompt_dir,
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", self.mock_board, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
            mock.patch.dict(bridge.ENV, {"BELPHEGOR_PROMPTS_FILE": str(Path(prompt_dir) / "prompts.json")}),
        ):
            # Execution mode now defaults to plan-first, so a repo board needs no intake.
            self.assertFalse(bridge.needs_intake(task))
            self.assertEqual(bridge.execution_mode_of(task), "plan-first")
            txt = bridge.intake_comment_text(task)
            self.assertIn("Board Target:", txt)
            self.assertIn("clerk", txt)
            self.assertIn("worktree", txt)

    def test_unknown_workspace_still_triggers_intake(self):
        task = Task(id="c5b", title="New feature", project_name="", labels=[Label(id="1", title="ai")])
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", self.mock_board, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            self.assertIsNone(bridge.workspace_mode_of(task))
            self.assertTrue(bridge.needs_intake(task))

    def test_defaults_are_plan_first_and_orchestrated_without_labels(self):
        task = Task(id="c6", title="New feature", project_name="clerk", labels=[Label(id="1", title="ai")])
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            self.assertEqual(bridge.execution_mode_of(task), "plan-first")
            self.assertTrue(bridge.is_plan_first(task))
            self.assertTrue(bridge.is_orchestrator(task))
        titles = {t.lower() for t in fake.get_task(task.id).label_titles}
        self.assertNotIn("plan-first", titles)
        self.assertNotIn("orchestrator", titles)
        self.assertNotIn("worktree", titles)
        self.assertNotIn("scratch", titles)

    def test_just_do_it_repo_board_is_worktree_but_stays_plan_first_orchestrator(self):
        task = Task(
            id="c7",
            title="Quick fix",
            project_name="clerk",
            labels=[Label(id="1", title="ai"), Label(id="2", title="just-do-it")],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            self.assertEqual(bridge.workspace_mode_of(task), "worktree")
            # `just-do-it` is retired: it no longer opts out of plan-first/orchestrator.
            self.assertEqual(bridge.execution_mode_of(task), "plan-first")
            self.assertTrue(bridge.is_plan_first(task))
            self.assertTrue(bridge.is_orchestrator(task))
        titles = {t.lower() for t in fake.get_task(task.id).label_titles}
        self.assertIn("just-do-it", titles)
        self.assertNotIn("plan-first", titles)
        self.assertNotIn("orchestrator", titles)
        self.assertNotIn("worktree", titles)
        self.assertNotIn("direct", titles)

    def test_just_do_it_general_board_is_scratch_but_stays_plan_first(self):
        task = Task(
            id="c8",
            title="Quick note",
            project_name="General",
            labels=[Label(id="1", title="ai"), Label(id="2", title="just-do-it")],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            self.assertEqual(bridge.workspace_mode_of(task), "scratch")
            self.assertEqual(bridge.execution_mode_of(task), "plan-first")
            self.assertTrue(bridge.is_plan_first(task))
            self.assertTrue(bridge.is_orchestrator(task))
        titles = {t.lower() for t in fake.get_task(task.id).label_titles}
        self.assertIn("just-do-it", titles)
        self.assertNotIn("plan-first", titles)
        self.assertNotIn("orchestrator", titles)
        self.assertNotIn("worktree", titles)
        self.assertNotIn("scratch", titles)
        self.assertNotIn("direct", titles)

    def test_explicit_direct_is_ignored_and_does_not_add_labels(self):
        task = Task(
            id="c9",
            title="Just code it",
            project_name="clerk",
            labels=[Label(id="1", title="ai"), Label(id="2", title="direct")],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            self.assertEqual(bridge.execution_mode_of(task), "plan-first")
            self.assertTrue(bridge.is_plan_first(task))
            self.assertTrue(bridge.is_orchestrator(task))
        titles = {t.lower() for t in fake.get_task(task.id).label_titles}
        self.assertNotIn("plan-first", titles)
        self.assertNotIn("orchestrator", titles)
        # Historical mode labels are retained verbatim: nothing is auto-attached.
        self.assertIn("direct", titles)
        self.assertIn("ai", titles)

    def test_comment_reply_just_do_it_does_not_override_mode(self):
        task = Task(id="c10", title="Quick fix", project_name="clerk", labels=[Label(id="1", title="ai")])
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            remaining = bridge.apply_intake_reply(task, ["just-do-it"])
            self.assertEqual(remaining, ["just-do-it"])
            self.assertTrue(bridge.is_orchestrator(task))
            self.assertEqual(bridge.execution_mode_of(task), "plan-first")
            self.assertTrue(bridge.is_plan_first(task))
        titles = {t.lower() for t in fake.get_task(task.id).label_titles}
        self.assertNotIn("plan-first", titles)
        self.assertNotIn("orchestrator", titles)
        self.assertNotIn("worktree", titles)
        self.assertNotIn("direct", titles)

    def test_explicit_orchestrator_wins_over_just_do_it(self):
        task = Task(
            id="c11",
            title="Conflicting labels",
            labels=[Label(id="1", title="just-do-it"), Label(id="2", title="orchestrator")],
        )
        self.assertTrue(bridge.is_orchestrator(task))

    def test_just_do_it_never_disables_orchestrator(self):
        task = Task(
            id="c11b",
            title="Retired opt-out",
            labels=[Label(id="1", title="just-do-it")],
        )
        self.assertTrue(bridge.is_orchestrator(task))

    def test_plan_approval_keeps_labels_untouched(self):
        task = Task(
            id="c12",
            title="Approved plan",
            project_name="clerk",
            labels=[Label(id="1", title="plan-first")],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            self.assertTrue(bridge.is_plan_first(task))
            before = dict(fake.labels)
            # Approval is recorded in the run journal, not by swapping labels:
            # `plan-first` stays and `direct` is never attached.
            self.assertFalse(task_model.is_plan_first(task, approved=True))
            self.assertEqual(fake.labels, before)
        titles = {t.lower() for t in fake.get_task(task.id).label_titles}
        self.assertIn("plan-first", titles)
        self.assertNotIn("direct", titles)

    def test_is_plan_first_approved_flag_controls_mode(self):
        task = Task(
            id="c12b",
            title="Approved plan",
            project_name="clerk",
            labels=[Label(id="1", title="plan-first")],
        )

        def plan_first(approved: bool) -> bool:
            return task_model.is_plan_first(task, approved=approved)

        self.assertTrue(plan_first(False))
        self.assertFalse(plan_first(True))
        # Evaluating approval must not rewrite the card's labels.
        self.assertEqual({t.lower() for t in task.label_titles}, {"plan-first"})

    def test_attached_plan_first_label_is_inert(self):
        task = Task(
            id="c13",
            title="Direct opt-out",
            project_name="clerk",
            labels=[
                Label(id="1", title="ai"),
                Label(id="2", title="plan-first"),
                Label(id="3", title="direct"),
            ],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            self.assertEqual(bridge.execution_mode_of(task), "plan-first")
            self.assertTrue(bridge.is_plan_first(task))
        titles = {t.lower() for t in fake.get_task(task.id).label_titles}
        self.assertIn("plan-first", titles)
        self.assertIn("direct", titles)
        self.assertNotIn("orchestrator", titles)

    def test_intake_selection_attaches_repo_but_no_mode_labels(self):
        task = Task(
            id="c14",
            title="Direct setup",
            project_name="clerk",
            labels=[Label(id="1", title="ai"), Label(id="2", title="direct")],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            summary = bridge.apply_intake_selection(task, "clerk", "")
            self.assertIn("clerk", summary)
            titles = {t.lower() for t in fake.get_task(task.id).label_titles}
            self.assertIn("repo:clerk", titles)
            self.assertIn("direct", titles)
            self.assertNotIn("plan-first", titles)
            self.assertNotIn("orchestrator", titles)
            self.assertNotIn("worktree", titles)
            self.assertNotIn("scratch", titles)
            # Choosing the board default clears the repo target, adds no mode label.
            bridge.apply_intake_selection(task, "", "")
        titles = {t.lower() for t in fake.get_task(task.id).label_titles}
        self.assertNotIn("repo:clerk", titles)
        self.assertNotIn("plan-first", titles)
        self.assertNotIn("orchestrator", titles)
        self.assertNotIn("worktree", titles)
        self.assertNotIn("scratch", titles)

    def test_intake_reply_mode_word_not_first_stays_plan_first(self):
        task = Task(
            id="c15",
            title="Plan then implement",
            project_name="clerk",
            labels=[Label(id="1", title="ai"), Label(id="2", title="plan-first")],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            remaining = bridge.apply_intake_reply(task, ["plan it, then implement in clerk now"])
            self.assertIn("plan it, then implement in clerk now", remaining)
            after = fake.get_task(task.id)
            self.assertEqual(bridge.execution_mode_of(after), "plan-first")

    def test_intake_reply_prose_stays_plan_first(self):
        task = Task(
            id="c16",
            title="Please implement",
            project_name="clerk",
            labels=[Label(id="1", title="ai"), Label(id="2", title="plan-first")],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            remaining = bridge.apply_intake_reply(task, ["please implement"])
            self.assertEqual(remaining, ["please implement"])
            after = fake.get_task(task.id)
            self.assertEqual(bridge.execution_mode_of(after), "plan-first")

    def test_intake_reply_leading_direct_token_is_ignored(self):
        task = Task(
            id="c17",
            title="Direct now",
            project_name="clerk",
            labels=[Label(id="1", title="ai"), Label(id="2", title="plan-first")],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            # `direct` is retired and `worktree` is board-driven now: the repo
            # token still attaches its repo label, but no mode label is added.
            remaining = bridge.apply_intake_reply(task, ["direct clerk worktree"])
            self.assertEqual(remaining, ["direct clerk worktree"])
            self.assertNotIn("direct", {k.lower() for k in fake.labels})
            self.assertNotIn("worktree", {k.lower() for k in fake.labels})
            self.assertEqual(bridge.execution_mode_of(task), "plan-first")
            self.assertTrue(bridge.is_orchestrator(task))
            titles = {t.lower() for t in fake.get_task(task.id).label_titles}
            self.assertIn("repo:clerk", titles)
            self.assertIn("plan-first", titles)
            self.assertNotIn("orchestrator", titles)
            self.assertNotIn("direct", titles)
            self.assertNotIn("worktree", titles)

    def test_intake_reply_never_attaches_direct_label(self):
        task = Task(
            id="c18",
            title="Direct swap",
            project_name="clerk",
            labels=[Label(id="1", title="ai"), Label(id="2", title="plan-first")],
        )
        fake = _FakeBoard(task)
        with (
            mock.patch.object(workspace, "discover_repos", return_value=self.repos),
            mock.patch.object(workspace, "discover_workdirs", return_value=self.workdirs),
            mock.patch.object(runtime, "BOARD", fake, create=True),
            mock.patch.object(runtime, "AGENT", self.mock_agent, create=True),
        ):
            bridge.apply_intake_reply(task, ["direct"])
        titles = {t.lower() for t in fake.get_task(task.id).label_titles}
        self.assertIn("plan-first", titles)
        self.assertNotIn("direct", titles)


class TestBoardsOverview(unittest.TestCase):
    def test_boards_overview_maps_worktree_scratch_missing_cols_and_unlinked(self):
        workdirs = {
            "clerk": [("clerk", Path("/tmp/repos/clerk"))],
            "suite": [("api", Path("/tmp/repos/suite/api")), ("web", Path("/tmp/repos/suite/web"))],
        }
        fake_boards = [
            {
                "id": "b1",
                "name": "General",
                "url": "http://localhost:3000/boards/b1",
                "columns": list(bridge.STANDARD_COLUMNS),
                "card_count": 3,
            },
            {
                "id": "b2",
                "name": "clerk",
                "url": "http://localhost:3000/boards/b2",
                "columns": ["Backlog", "To-Do", "Doing", "Done"],
                "card_count": 5,
            },
        ]
        mock_board = SimpleNamespace(list_boards=lambda: fake_boards)
        with (
            mock.patch.object(workspace, "discover_workdirs", return_value=workdirs),
            mock.patch.object(runtime, "BOARD", mock_board, create=True),
        ):
            ov = bridge.boards_overview(force=True)
        self.assertIsNone(ov["error"])
        self.assertEqual(len(ov["boards"]), 2)
        self.assertEqual(ov["boards"][0]["mode"], "scratch")
        self.assertEqual(ov["boards"][0]["missing_columns"], [])
        self.assertEqual(ov["boards"][1]["mode"], "worktree")
        self.assertEqual(ov["boards"][1]["repo_name"], "clerk")
        self.assertEqual(ov["boards"][1]["repos"], ["clerk"])
        self.assertEqual(
            ov["boards"][1]["missing_columns"],
            ["Queue", "Need Action", "Planning"],
        )
        self.assertEqual(
            ov["unlinked_repos"],
            [{"name": "suite", "path": "/tmp/repos/suite", "repos": ["api", "web"]}],
        )

    def test_boards_overview_handles_provider_error(self):
        def boom():
            raise RuntimeError("planka down")

        mock_board = SimpleNamespace(list_boards=boom)
        with (
            mock.patch.object(workspace, "discover_repos", return_value={}),
            mock.patch.object(runtime, "BOARD", mock_board, create=True),
        ):
            ov = bridge.boards_overview(force=True)
        self.assertEqual(ov["boards"], [])
        self.assertIn("planka down", ov["error"])


class TestCreateBoardWorkspace(unittest.TestCase):
    def test_create_scratch_board_skips_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos_root = root / "repos"
            tasks_root = root / "tasks"
            tasks_root.mkdir()
            calls = []
            board = SimpleNamespace(
                list_boards=lambda: [],
                create_board=lambda name, columns: calls.append((name, columns)) or {"name": name},
            )
            with (
                mock.patch.object(runtime, "REPOS_ROOT", repos_root),
                mock.patch.object(runtime, "TASKS_ROOT", tasks_root),
                mock.patch.object(runtime, "BOARD", board, create=True),
            ):
                result = bridge.create_board_workspace("ideas", None, "scratch")
            self.assertFalse(repos_root.exists())
            self.assertEqual(calls, [("ideas", bridge.STANDARD_COLUMNS)])
            self.assertEqual(result["mode"], "scratch")
            self.assertEqual(result["path"], str(tasks_root))

    def test_create_scratch_board_rejects_existing_repo_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos_root = root / "repos"
            tasks_root = root / "tasks"
            (repos_root / "ideas").mkdir(parents=True)
            calls = []
            board = SimpleNamespace(
                list_boards=lambda: [],
                create_board=lambda name, columns: calls.append((name, columns)),
            )
            with (
                mock.patch.object(runtime, "REPOS_ROOT", repos_root),
                mock.patch.object(runtime, "TASKS_ROOT", tasks_root),
                mock.patch.object(runtime, "BOARD", board, create=True),
            ):
                with self.assertRaises(ValueError):
                    bridge.create_board_workspace("ideas", None, "scratch")
            self.assertEqual(calls, [])

    def test_create_board_rejects_unknown_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos_root = root / "repos"
            tasks_root = root / "tasks"
            calls = []
            board = SimpleNamespace(
                list_boards=lambda: [],
                create_board=lambda name, columns: calls.append((name, columns)),
            )
            with (
                mock.patch.object(runtime, "REPOS_ROOT", repos_root),
                mock.patch.object(runtime, "TASKS_ROOT", tasks_root),
                mock.patch.object(runtime, "BOARD", board, create=True),
            ):
                with self.assertRaises(ValueError):
                    bridge.create_board_workspace("ideas", None, "bogus")
            self.assertEqual(calls, [])

    def test_create_board_defaults_to_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos_root = root / "repos"
            tasks_root = root / "tasks"
            calls = []
            board = SimpleNamespace(
                list_boards=lambda: [],
                create_board=lambda name, columns: calls.append((name, columns)) or {"name": name},
            )
            with (
                mock.patch.object(runtime, "REPOS_ROOT", repos_root),
                mock.patch.object(runtime, "TASKS_ROOT", tasks_root),
                mock.patch.object(runtime, "BOARD", board, create=True),
            ):
                result = bridge.create_board_workspace("ideas", None)
            self.assertTrue((repos_root / "ideas" / ".git").exists())
            self.assertEqual(calls, [("ideas", bridge.STANDARD_COLUMNS)])
            self.assertEqual(result["mode"], "worktree")
            self.assertEqual(result["path"], str(repos_root / "ideas"))


class TestMultiRepoWorkdirWorktrees(unittest.TestCase):
    def test_discover_workdirs_and_create_umbrella_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos_root = root / "repos"
            tasks_root = root / "tasks"
            tasks_root.mkdir()
            _init_git_repo(repos_root / "clerk")
            _init_git_repo(repos_root / "suite" / "api")
            _init_git_repo(repos_root / "suite" / "web")

            with (
                mock.patch.object(runtime, "REPOS_ROOT", repos_root),
                mock.patch.object(runtime, "TASKS_ROOT", tasks_root),
                mock.patch.object(runtime, "EXPLICIT_REPOS", {}),
                mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode"), create=True),
            ):
                wds = workspace.discover_workdirs()
                self.assertEqual([n for n, _ in wds["clerk"]], ["clerk"])
                self.assertEqual([n for n, _ in wds["suite"]], ["api", "web"])

                t_single = Task(id="1001", title="Single fix", project_name="clerk")
                cwd_s, ctx_s = workspace.ensure_task_workspace(t_single)
                self.assertTrue((cwd_s / ".git").is_file())
                self.assertFalse(ctx_s.get("multi_repo", False))

                t_multi = Task(id="1002", title="Cross repo feature", project_name="suite")
                cwd_m, ctx_m = workspace.ensure_task_workspace(t_multi)
                self.assertTrue(ctx_m["multi_repo"])
                self.assertEqual([r["name"] for r in ctx_m["repos"]], ["api", "web"])
                self.assertTrue((cwd_m / "api" / ".git").is_file())
                self.assertTrue((cwd_m / "web" / ".git").is_file())


if __name__ == "__main__":
    unittest.main()
