"""Tests for slug-based task worktree branch naming."""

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

from belphegor import pr_links, runtime, workspace  # noqa: E402
from providers import Task  # noqa: E402


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@local"], check=True, capture_output=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


def _current_branch(path: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class TestSlugBranchNaming(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.repos_root = root / "repos"
        self.tasks_root = root / "tasks"
        self.tasks_root.mkdir()
        _init_git_repo(self.repos_root / "clerk")
        for patcher in (
            mock.patch.object(runtime, "REPOS_ROOT", self.repos_root),
            mock.patch.object(runtime, "TASKS_ROOT", self.tasks_root),
            mock.patch.object(runtime, "EXPLICIT_REPOS", {}),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="test-agent"), create=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_card_title_slug_branch_with_numeric_collision(self):
        first = Task(id="019383000001", title="WTF is dirty?", project_name="clerk")
        cwd1, ctx1 = workspace.ensure_task_workspace(first)
        self.assertEqual(ctx1["branch"], "wtf-is-dirty")
        self.assertEqual(_current_branch(cwd1), "wtf-is-dirty")
        self.assertEqual(cwd1.name, "clerk-task-019383000001-wtf-is-dirty")

        second = Task(id="019383000002", title="WTF is dirty?", project_name="clerk")
        cwd2, ctx2 = workspace.ensure_task_workspace(second)
        self.assertNotEqual(cwd1, cwd2)
        self.assertEqual(ctx2["branch"], "wtf-is-dirty-2")
        self.assertEqual(_current_branch(cwd2), "wtf-is-dirty-2")

    def test_preview_reports_slug_and_does_not_create_worktree(self):
        fresh = Task(id="019383000003", title="Preview only", project_name="clerk")
        cwd, ctx, warning = workspace.preview_workspace(fresh)
        self.assertIsNone(warning)
        self.assertEqual(ctx["branch"], "preview-only")
        self.assertFalse(cwd.exists())

        first = Task(id="019383000004", title="Shared title", project_name="clerk")
        workspace.ensure_task_workspace(first)
        second = Task(id="019383000005", title="Shared title", project_name="clerk")
        _, ctx2, warning2 = workspace.preview_workspace(second)
        self.assertIsNone(warning2)
        self.assertEqual(ctx2["branch"], "shared-title-2")

    def test_multi_repo_worktrees_share_the_slug_branch(self):
        _init_git_repo(self.repos_root / "suite" / "api")
        _init_git_repo(self.repos_root / "suite" / "web")

        first = Task(id="019383000010", title="Cross fix", project_name="suite")
        _cwd1, ctx1 = workspace.ensure_task_workspace(first)
        self.assertTrue(ctx1["multi_repo"])
        self.assertEqual(ctx1["branch"], "cross-fix")
        self.assertEqual([r["branch"] for r in ctx1["repos"]], ["cross-fix", "cross-fix"])

        second = Task(id="019383000011", title="Cross fix", project_name="suite")
        _cwd2, ctx2 = workspace.ensure_task_workspace(second)
        self.assertEqual(ctx2["branch"], "cross-fix-2")
        self.assertEqual([r["branch"] for r in ctx2["repos"]], ["cross-fix-2", "cross-fix-2"])

    def test_pr_candidates_recognize_slug_and_legacy_branches(self):
        repo = self.repos_root / "repo-task-019383abc123-wtf-is-dirty"
        _init_git_repo(repo)
        for branch in ("wtf-is-dirty", "wtf-is-dirty-2", "wtf-is-dirty-extra", "kanban/abc123-old"):
            subprocess.run(
                ["git", "-C", str(repo), "branch", branch],
                check=True,
                capture_output=True,
            )
        self.assertEqual(
            set(pr_links._expected_task_branches(repo, "019383abc123")),
            {"wtf-is-dirty", "wtf-is-dirty-2", "kanban/abc123-old"},
        )


if __name__ == "__main__":
    unittest.main()
