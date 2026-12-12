"""Tests for placeholder task worktree branches and safe branch renaming."""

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

from belphegor import pr_links, runtime, task_model, workspace  # noqa: E402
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


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class _WorkspaceCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.repos_root = root / "repos"
        self.tasks_root = root / "tasks"
        self.reports_root = root / "reports"
        self.tasks_root.mkdir()
        _init_git_repo(self.repos_root / "clerk")
        for patcher in (
            mock.patch.object(runtime, "REPOS_ROOT", self.repos_root),
            mock.patch.object(runtime, "TASKS_ROOT", self.tasks_root),
            mock.patch.object(runtime, "REPORTS_DIR", self.reports_root),
            mock.patch.object(runtime, "EXPLICIT_REPOS", {}),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="test-agent"), create=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class TestPlaceholderBranchNaming(_WorkspaceCase):
    def test_fresh_worktree_uses_the_placeholder_branch(self):
        task = Task(id="019383000001", title="WTF is dirty?", project_name="clerk")
        placeholder = task_model.branch_placeholder(task.id)

        cwd, ctx = workspace.ensure_task_workspace(task)

        self.assertRegex(ctx["branch"], r"^wip-[0-9a-f]{8}$")
        self.assertEqual(ctx["branch"], placeholder)
        self.assertEqual(_current_branch(cwd), placeholder)
        self.assertTrue(cwd.name.endswith(placeholder))
        self.assertTrue(task_model.is_placeholder_branch(ctx["branch"], task.id))

        preview_cwd, preview_ctx, warning = workspace.preview_workspace(task)
        self.assertIsNone(warning)
        self.assertEqual(preview_cwd, cwd)
        self.assertEqual(preview_ctx["branch"], placeholder)

    def test_same_title_cards_get_distinct_placeholders(self):
        first = Task(id="019383000002", title="WTF is dirty?", project_name="clerk")
        second = Task(id="019383000003", title="WTF is dirty?", project_name="clerk")

        cwd1, ctx1 = workspace.ensure_task_workspace(first)
        cwd2, ctx2 = workspace.ensure_task_workspace(second)

        self.assertNotEqual(ctx1["branch"], ctx2["branch"])
        self.assertNotEqual(cwd1, cwd2)
        self.assertTrue(task_model.is_placeholder_branch(ctx1["branch"], first.id))
        self.assertTrue(task_model.is_placeholder_branch(ctx2["branch"], second.id))

    def test_taken_placeholder_gets_a_numeric_suffix(self):
        task = Task(id="019383000004", title="Anything", project_name="clerk")
        placeholder = task_model.branch_placeholder(task.id)
        _git(self.repos_root / "clerk", "branch", placeholder)

        cwd, ctx = workspace.ensure_task_workspace(task)

        self.assertEqual(ctx["branch"], f"{placeholder}-2")
        self.assertEqual(_current_branch(cwd), f"{placeholder}-2")
        self.assertTrue(cwd.name.endswith(placeholder))
        self.assertTrue(task_model.is_placeholder_branch(ctx["branch"], task.id))

        _preview_cwd, preview_ctx, warning = workspace.preview_workspace(task)
        self.assertIsNone(warning)
        self.assertEqual(preview_ctx["branch"], f"{placeholder}-2")

    def test_multi_repo_worktrees_share_the_placeholder(self):
        _init_git_repo(self.repos_root / "suite" / "api")
        _init_git_repo(self.repos_root / "suite" / "web")
        task = Task(id="019383000010", title="Cross fix", project_name="suite")
        placeholder = task_model.branch_placeholder(task.id)

        cwd, ctx = workspace.ensure_task_workspace(task)

        self.assertTrue(ctx["multi_repo"])
        self.assertEqual(ctx["branch"], placeholder)
        self.assertEqual([r["branch"] for r in ctx["repos"]], [placeholder, placeholder])
        for name in ("api", "web"):
            self.assertEqual(_current_branch(cwd / name), placeholder)
        self.assertTrue(cwd.name.endswith(placeholder))

        preview_cwd, preview_ctx, warning = workspace.preview_workspace(task)
        self.assertIsNone(warning)
        self.assertEqual(preview_cwd, cwd)
        self.assertEqual(preview_ctx["branch"], placeholder)
        self.assertEqual(
            [r["branch"] for r in preview_ctx["repos"]], [placeholder, placeholder]
        )

    def test_preview_of_a_fresh_multi_repo_reports_the_placeholder(self):
        _init_git_repo(self.repos_root / "suite" / "api")
        _init_git_repo(self.repos_root / "suite" / "web")

        task = Task(id="019383000021", title="Fresh suite", project_name="suite")
        placeholder = task_model.branch_placeholder(task.id)
        cwd, ctx, warning = workspace.preview_workspace(task)

        self.assertIsNone(warning)
        self.assertEqual(ctx["branch"], placeholder)
        self.assertEqual([r["branch"] for r in ctx["repos"]], [placeholder, placeholder])
        self.assertFalse(cwd.exists())

    def test_multi_repo_reuses_legacy_branch_in_ctx_and_preview(self):
        _init_git_repo(self.repos_root / "suite" / "api")
        _init_git_repo(self.repos_root / "suite" / "web")
        task_id = "019383000020"
        umbrella = self.tasks_root / f"suite-task-{task_id}-legacy-title"
        umbrella.mkdir(parents=True)
        legacy = "kanban/000020-legacy"
        for name in ("api", "web"):
            source = self.repos_root / "suite" / name
            subprocess.run(
                ["git", "-C", str(source), "branch", legacy],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(source),
                    "worktree",
                    "add",
                    str(umbrella / name),
                    legacy,
                ],
                check=True,
                capture_output=True,
            )

        task = Task(id=task_id, title="Legacy title", project_name="suite")
        cwd, ctx = workspace.ensure_task_workspace(task)
        self.assertEqual(cwd, umbrella)
        self.assertEqual(ctx["branch"], legacy)
        self.assertEqual([r["branch"] for r in ctx["repos"]], [legacy, legacy])
        self.assertEqual(_current_branch(cwd / "api"), legacy)

        _pcwd, preview_ctx, warning = workspace.preview_workspace(task)
        self.assertIsNone(warning)
        self.assertEqual(preview_ctx["branch"], legacy)
        self.assertEqual([r["branch"] for r in preview_ctx["repos"]], [legacy, legacy])

    def test_pr_candidates_only_match_this_cards_worktrees(self):
        task_id = "019383abc123"
        repo = self.repos_root / f"repo-task-{task_id}-wtf-is-dirty"
        _init_git_repo(repo)
        subprocess.run(
            ["git", "-C", str(repo), "checkout", "-q", "-b", "wtf-is-dirty"],
            check=True,
            capture_output=True,
        )
        # A different card with the same title owns the -2 branch.
        other = self.repos_root / "repo-task-999999999999-wtf-is-dirty"
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "worktree",
                "add",
                "-q",
                "-b",
                "wtf-is-dirty-2",
                str(other),
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "branch", "kanban/abc123-old"],
            check=True,
            capture_output=True,
        )

        branches = pr_links._expected_task_branches(repo, task_id)

        self.assertEqual(set(branches), {"wtf-is-dirty", "kanban/abc123-old"})
        self.assertNotIn("wtf-is-dirty-2", branches)


class TestRenameTaskBranch(_WorkspaceCase):
    def _fresh_single(self, task_id="019383000100", title="Add login"):
        task = Task(id=task_id, title=title, project_name="clerk")
        cwd, ctx = workspace.ensure_task_workspace(task)
        return task, cwd, ctx

    def _fresh_multi(self, task_id="019383000110", title="Cross fix"):
        _init_git_repo(self.repos_root / "suite" / "api")
        _init_git_repo(self.repos_root / "suite" / "web")
        task = Task(id=task_id, title=title, project_name="suite")
        cwd, ctx = workspace.ensure_task_workspace(task)
        return task, cwd, ctx

    def test_rename_single_repo_changes_head_and_keeps_the_directory(self):
        task, cwd, ctx = self._fresh_single()
        old = ctx["branch"]

        result = workspace.rename_task_branch(task, cwd, ctx, "Add Login Page!")

        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        self.assertEqual(result["branch"], "add-login-page")
        self.assertEqual(result["old"], old)
        self.assertIsNone(result["reason"])
        self.assertEqual(result["changed_repos"], ["clerk"])
        self.assertEqual(_current_branch(cwd), "add-login-page")
        self.assertEqual(cwd.name, f"clerk-task-{task.id}-{old}")
        self.assertEqual(ctx["branch"], "add-login-page")

    def test_rename_multi_repo_renames_every_sub_repo(self):
        task, cwd, ctx = self._fresh_multi()
        old = ctx["branch"]

        result = workspace.rename_task_branch(task, cwd, ctx, "fix/cross thing")

        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        self.assertEqual(result["branch"], "fix/cross-thing")
        self.assertEqual(result["old"], old)
        self.assertEqual(result["changed_repos"], ["api", "web"])
        self.assertEqual([r["branch"] for r in ctx["repos"]], ["fix/cross-thing"] * 2)
        for name in ("api", "web"):
            self.assertEqual(_current_branch(cwd / name), "fix/cross-thing")

    def test_diverged_multi_repo_converges_on_the_target(self):
        task, cwd, ctx = self._fresh_multi(task_id="019383000130", title="Cross fix")
        placeholder = task_model.branch_placeholder(task.id)
        self.assertEqual(_current_branch(cwd / "api"), placeholder)
        self.assertEqual(_current_branch(cwd / "web"), placeholder)
        # A diverged card: the first sub-repo already sits on the target.
        _git(cwd / "api", "branch", "-m", placeholder, "fix-login")

        result = workspace.rename_task_branch(task, cwd, ctx, "fix-login")

        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        self.assertEqual(result["branch"], "fix-login")
        self.assertEqual(result["old"], placeholder)
        self.assertIsNone(result["reason"])
        self.assertEqual(result["changed_repos"], ["web"])
        for name in ("api", "web"):
            self.assertEqual(_current_branch(cwd / name), "fix-login")
        self.assertEqual(ctx["branch"], "fix-login")
        self.assertEqual([r["branch"] for r in ctx["repos"]], ["fix-login", "fix-login"])

        again = workspace.rename_task_branch(task, cwd, ctx, "fix-login")
        self.assertTrue(again["ok"])
        self.assertFalse(again["changed"])
        self.assertEqual(again["changed_repos"], [])

    def test_rename_collision_gets_a_numeric_suffix(self):
        task, cwd, ctx = self._fresh_single()
        _git(self.repos_root / "clerk", "branch", "fix-login")

        result = workspace.rename_task_branch(task, cwd, ctx, "fix login")

        self.assertTrue(result["ok"])
        self.assertEqual(result["branch"], "fix-login-2")
        self.assertEqual(_current_branch(cwd), "fix-login-2")

    def test_invalid_and_reserved_slugs_are_refused(self):
        task, cwd, ctx = self._fresh_single()
        old = ctx["branch"]

        for slug in ("main", "master", "origin/main", "HEAD", "   ", "!!!"):
            with self.subTest(slug=slug):
                result = workspace.rename_task_branch(task, cwd, ctx, slug)
                self.assertFalse(result["ok"])
                self.assertFalse(result["changed"])
                self.assertEqual(result["branch"], old)
                self.assertTrue(result["reason"])
                self.assertEqual(result["changed_repos"], [])
                self.assertEqual(_current_branch(cwd), old)
                self.assertEqual(ctx["branch"], old)

    def test_existing_pull_request_refuses_rename(self):
        task, cwd, ctx = self._fresh_single()
        old = ctx["branch"]
        pr_links.save_pr_links(
            task.id, [{"url": "https://github.com/o/r/pull/1", "repo": "o/r"}]
        )

        result = workspace.rename_task_branch(task, cwd, ctx, "fix-login")

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "a pull request already exists")
        self.assertEqual(_current_branch(cwd), old)
        self.assertEqual(ctx["branch"], old)

    def test_pushed_branch_refuses_rename(self):
        task, cwd, ctx = self._fresh_single()
        old = ctx["branch"]
        head = _git(self.repos_root / "clerk", "rev-parse", "HEAD")
        _git(
            self.repos_root / "clerk",
            "update-ref",
            f"refs/remotes/origin/{old}",
            head,
        )

        result = workspace.rename_task_branch(task, cwd, ctx, "fix-login")

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "branch already pushed")
        self.assertEqual(_current_branch(cwd), old)
        self.assertEqual(ctx["branch"], old)

    def test_second_identical_rename_is_idempotent(self):
        task, cwd, ctx = self._fresh_single()

        first = workspace.rename_task_branch(task, cwd, ctx, "fix-login")
        second = workspace.rename_task_branch(task, cwd, ctx, "fix-login")

        self.assertTrue(first["ok"])
        self.assertTrue(first["changed"])
        self.assertTrue(second["ok"])
        self.assertFalse(second["changed"])
        self.assertEqual(second["branch"], "fix-login")
        self.assertEqual(second["changed_repos"], [])
        self.assertEqual(_current_branch(cwd), "fix-login")

    def test_failure_rolls_back_already_renamed_repos(self):
        task, cwd, ctx = self._fresh_multi()
        old = ctx["branch"]
        # Corrupt the second worktree so its rename fails after the first one.
        (cwd / "web" / ".git").unlink()

        result = workspace.rename_task_branch(task, cwd, ctx, "fix-login")

        self.assertFalse(result["ok"])
        self.assertTrue(result["reason"])
        self.assertEqual(_current_branch(cwd / "api"), old)
        self.assertEqual(ctx["branch"], old)
        self.assertEqual([r["branch"] for r in ctx["repos"]], [old, old])

    def test_non_worktree_context_is_refused(self):
        task = Task(id="019383000120", title="Scratch", project_name="general")
        cwd, ctx = workspace.ensure_task_workspace(task)
        self.assertIsNone(ctx)

        result = workspace.rename_task_branch(task, cwd, ctx, "fix-login")

        self.assertFalse(result["ok"])
        self.assertFalse(result["changed"])
        self.assertEqual(result["reason"], "not a git worktree")
        self.assertEqual(result["changed_repos"], [])


if __name__ == "__main__":
    unittest.main()
