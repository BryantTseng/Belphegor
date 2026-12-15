"""Protected-branch guardrails: the helper and the rename refusal."""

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

from belphegor import runtime, workspace  # noqa: E402
from providers import Task  # noqa: E402


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class IsProtectedBranchTests(unittest.TestCase):
    def test_default_and_trunk_branches_are_protected(self):
        for name in ("main", "Master", "trunk", "HEAD", "detached", " main "):
            with self.subTest(name=name):
                self.assertTrue(workspace.is_protected_branch(name))

    def test_task_branches_are_not_protected(self):
        for name in ("kanban/t1-fix", "wip-ab12cd34", "fix-main-thing", "", None):
            with self.subTest(name=name):
                self.assertFalse(workspace.is_protected_branch(name))


class RenameProtectedBranchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "test@local")
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "init")
        patcher = mock.patch.object(
            runtime, "AGENT", SimpleNamespace(name="test-agent"), create=True
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_rename_is_refused_on_a_protected_live_branch(self):
        task = Task(id="t1", title="Anything")
        ctx = {
            "name": "repo",
            "repo_path": self.repo,
            "branch": "main",
            "base_ref": "main",
            "mode": runtime.WORKTREE_LABEL,
        }

        result = workspace.rename_task_branch(task, self.repo, ctx, "fix-thing")

        self.assertFalse(result["ok"])
        self.assertFalse(result["changed"])
        self.assertEqual(result["reason"], "live branch is protected")
        self.assertEqual(_git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")


if __name__ == "__main__":
    unittest.main()
