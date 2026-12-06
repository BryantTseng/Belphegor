"""Tests for the card drawer's workspace/dirty metadata (real temp git repos)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor import kanban, runtime, workspace  # noqa: E402


CARD_ID = "1796564041185019383"
CLEAN_SUMMARY = {"modified": 0, "added": 0, "deleted": 0, "untracked": 0}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@kanban.local",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


class TestKanbanWorkspace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patch = mock.patch.object(runtime, "TASKS_ROOT", self.root)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _repo(self, name: str, files: dict[str, str] | None = None) -> Path:
        """Create a committed git repo at ``TASKS_ROOT/name``."""
        repo = self.root / name
        repo.mkdir(parents=True)
        _git(repo, "init", "-q")
        for rel, body in (files or {"README.md": "hello\n"}).items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "init")
        return repo

    @staticmethod
    def _card(*labels: str) -> dict:
        return {
            "id": CARD_ID,
            "title": "Dirty card",
            "labels": [{"title": label} for label in labels],
        }

    def test_clean_tree_is_not_dirty(self):
        repo = self._repo(f"task-{CARD_ID}-clean")

        out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertEqual(out["mode"], "scratch")
        self.assertEqual(out["path"], str(repo))
        self.assertFalse(out["dirty"])
        self.assertEqual(out["dirty_count"], 0)
        self.assertEqual(out["dirty_files"], [])
        self.assertEqual(out["dirty_summary"], CLEAN_SUMMARY)
        self.assertTrue(out["branch"])
        self.assertTrue(out["head"])

    def test_modified_added_deleted_and_untracked_are_classified(self):
        repo = self._repo(
            f"task-{CARD_ID}-dirty",
            {"tracked.txt": "one\n", "removed.txt": "gone\n"},
        )
        (repo / "tracked.txt").write_text("two\n")
        (repo / "removed.txt").unlink()
        (repo / "new.txt").write_text("new\n")
        (repo / "staged.txt").write_text("staged\n")
        _git(repo, "add", "staged.txt")

        out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertTrue(out["dirty"])
        self.assertEqual(out["dirty_count"], 4)
        self.assertEqual(
            out["dirty_summary"],
            {"modified": 1, "added": 1, "deleted": 1, "untracked": 1},
        )
        self.assertCountEqual(
            out["dirty_files"],
            ["tracked.txt", "removed.txt", "new.txt", "staged.txt"],
        )
        self.assertEqual(out["dirty_count"], sum(out["dirty_summary"].values()))

    def test_dirty_files_are_capped_at_eight(self):
        repo = self._repo(f"task-{CARD_ID}-many")
        for i in range(12):
            (repo / f"untracked-{i:02d}.txt").write_text("x\n")

        out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertTrue(out["dirty"])
        self.assertEqual(out["dirty_count"], 12)
        self.assertEqual(len(out["dirty_files"]), 8)

    def test_bridge_created_dirs_are_excluded_and_not_counted(self):
        repo = self._repo(f"task-{CARD_ID}-excluded")
        workspace._ensure_git_exclude(repo, ".agents/")
        workspace._ensure_git_exclude(repo, ".kanban-attachments/")
        (repo / ".agents").mkdir()
        (repo / ".agents" / "SKILL.md").write_text("# skill\n")
        (repo / ".kanban-attachments").mkdir()
        (repo / ".kanban-attachments" / "attachment.bin").write_bytes(b"x")

        out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertFalse(out["dirty"])
        self.assertEqual(out["dirty_count"], 0)
        self.assertEqual(out["dirty_files"], [])
        self.assertEqual(out["dirty_summary"], CLEAN_SUMMARY)

    def test_bridge_created_dirs_are_filtered_even_without_a_git_exclude(self):
        repo = self._repo(f"task-{CARD_ID}-unexcluded")
        (repo / ".agents").mkdir()
        (repo / ".agents" / "SKILL.md").write_text("# skill\n")
        (repo / ".kanban-attachments").mkdir()
        (repo / ".kanban-attachments" / "attachment.bin").write_bytes(b"x")

        out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertFalse(out["dirty"])
        self.assertEqual(out["dirty_count"], 0)
        self.assertEqual(out["dirty_files"], [])
        self.assertEqual(out["dirty_summary"], CLEAN_SUMMARY)

    def test_worktree_mode_prefers_the_real_worktree_over_a_stale_scratch_dir(self):
        self._repo(f"task-{CARD_ID}-stale", {"stale.txt": "a\n"})
        real = self._repo(f"belphegor-task-{CARD_ID}-real", {"real.txt": "a\n"})
        (real / "real.txt").write_text("changed\n")

        out = kanban._workspace_for(self._card("worktree"), CARD_ID)

        self.assertEqual(out["mode"], "worktree")
        self.assertEqual(out["path"], str(real))
        self.assertTrue(out["dirty"])
        self.assertEqual(out["dirty_count"], 1)
        self.assertEqual(out["dirty_files"], ["real.txt"])

    def test_scratch_mode_prefers_the_scratch_dir_over_a_worktree_dir(self):
        stale = self._repo(f"belphegor-task-{CARD_ID}-old", {"old.txt": "a\n"})
        (stale / "old.txt").write_text("changed\n")
        real = self._repo(f"task-{CARD_ID}-real", {"real.txt": "a\n"})

        out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertEqual(out["mode"], "scratch")
        self.assertEqual(out["path"], str(real))
        self.assertFalse(out["dirty"])

    def test_multi_repo_umbrella_aggregates_dirty_state(self):
        umbrella = self.root / f"belphegor-task-{CARD_ID}-multi"
        umbrella.mkdir()
        alpha = self._repo(f"belphegor-task-{CARD_ID}-multi/alpha", {"a.txt": "a\n"})
        beta = self._repo(f"belphegor-task-{CARD_ID}-multi/beta", {"b.txt": "b\n"})
        (alpha / "a.txt").write_text("changed\n")
        (beta / "new.txt").write_text("new\n")

        out = kanban._workspace_for(self._card("worktree"), CARD_ID)

        self.assertEqual(out["path"], str(umbrella))
        self.assertTrue(out["dirty"])
        self.assertEqual(out["dirty_count"], 2)
        self.assertCountEqual(out["dirty_files"], ["alpha/a.txt", "beta/new.txt"])
        self.assertEqual(
            out["dirty_summary"],
            {"modified": 1, "added": 0, "deleted": 0, "untracked": 1},
        )
        self.assertTrue(out["branch"])

    def test_non_git_directory_reports_unknown_state(self):
        (self.root / f"task-{CARD_ID}-plain").mkdir()

        out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertIsNone(out["dirty"])
        self.assertEqual(out["dirty_count"], 0)
        self.assertEqual(out["dirty_files"], [])
        self.assertEqual(out["dirty_summary"], CLEAN_SUMMARY)
        self.assertIsNone(out["branch"])
        self.assertIsNone(out["head"])

    def test_missing_workspace_reports_unknown_state(self):
        out = kanban._workspace_for(self._card("worktree"), CARD_ID)

        self.assertIsNotNone(out)
        self.assertIsNone(out["path"])
        self.assertIsNone(out["dirty"])
        self.assertEqual(out["dirty_count"], 0)

    def test_filenames_with_spaces_quotes_and_utf8_are_preserved(self):
        repo = self._repo(f"task-{CARD_ID}-names", {"old name.txt": "one\n"})
        _git(repo, "mv", "old name.txt", "new name.txt")
        (repo / 'quote"d name.txt').write_text("x\n")
        (repo / "naïve-文件.txt").write_text("y\n")

        out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertEqual(out["dirty_count"], 3)
        self.assertCountEqual(
            out["dirty_files"],
            ["new name.txt", 'quote"d name.txt', "naïve-文件.txt"],
        )
        self.assertEqual(
            out["dirty_summary"],
            {"modified": 1, "added": 0, "deleted": 0, "untracked": 2},
        )

    def test_non_utf8_filename_still_counts_as_dirty(self):
        repo = self._repo(f"task-{CARD_ID}-bad-name")
        raw_path = os.fsencode(repo) + b"/bad-\xff.txt"
        fd = os.open(raw_path, os.O_CREAT | os.O_WRONLY, 0o644)
        os.close(fd)

        out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertTrue(out["dirty"])
        self.assertEqual(out["dirty_count"], 1)
        self.assertEqual(len(out["dirty_files"]), 1)
        self.assertIn("bad-", out["dirty_files"][0])
        self.assertIn("\ufffd", out["dirty_files"][0])
        self.assertEqual(out["dirty_summary"]["untracked"], 1)

    def test_git_status_failure_reports_unknown_state(self):
        self._repo(f"task-{CARD_ID}-fail")
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if "status" in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: boom")
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(kanban.subprocess, "run", side_effect=fake_run):
            out = kanban._workspace_for(self._card("scratch"), CARD_ID)

        self.assertIsNone(out["dirty"])
        self.assertEqual(out["dirty_count"], 0)
        self.assertEqual(out["dirty_files"], [])
        self.assertEqual(out["dirty_summary"], CLEAN_SUMMARY)

    def test_resolved_workdir_dir_beats_a_stale_other_repo_dir(self):
        repos_root = self.root / "repos"
        repos_root.mkdir()
        clerk = repos_root / "clerk"
        clerk.mkdir()
        _git(clerk, "init", "-q")
        stale = self._repo(f"aaa-task-{CARD_ID}-stale", {"stale.txt": "a\n"})
        (stale / "stale.txt").write_text("changed\n")
        real = self._repo(f"clerk-task-{CARD_ID}-real", {"real.txt": "a\n"})
        (real / "real.txt").write_text("changed\n")

        with mock.patch.object(runtime, "REPOS_ROOT", repos_root):
            out = kanban._workspace_for(self._card("repo:clerk", "worktree"), CARD_ID)

        self.assertEqual(out["path"], str(real))
        self.assertEqual(out["dirty_files"], ["real.txt"])

    def test_invalid_card_id_returns_none(self):
        self.assertIsNone(kanban._workspace_for({}, "../bad"))


if __name__ == "__main__":
    unittest.main()
