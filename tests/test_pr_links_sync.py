"""Focused tests for the persisted PR-link data layer and late-PR sync."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

from belphegor import pr_links, runtime  # noqa: E402


def res(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def pr(url, repo="acme/widget", branch="kanban/x", state="open", source="gh", **extra):
    return {
        "url": url,
        "repo": repo,
        "branch": branch,
        "state": state,
        "source": source,
        **extra,
    }


class FakeGh:
    """Deterministic stand-in for ``pr_links.subprocess.run`` (no network)."""

    def __init__(
        self,
        *,
        head="kanban/abc123-fix",
        origin="git@github.com:acme/widget.git",
        remotes=None,
        local_kanban=(),
        worktrees=(),
        rows=None,
        gh_returncode=0,
        gh_stderr="",
    ):
        self.head = head
        self.origin = origin
        self.remotes = remotes or f"origin\t{origin} (fetch)\norigin\t{origin} (push)\n"
        self.local_kanban = list(local_kanban)
        self.worktrees = list(worktrees)
        self.rows = rows
        self.gh_returncode = gh_returncode
        self.gh_stderr = gh_stderr
        self.calls: list[list[str]] = []
        self.gh_calls: list[list[str]] = []
        self.last_env = None
        self._counter = 0

    def __call__(self, cmd, cwd=None, capture_output=True, text=True, timeout=None, env=None):
        cmd = list(cmd)
        self.calls.append(cmd)
        self.last_env = env
        if cmd[0] == "git":
            sub = cmd[3]
            if sub == "config":
                return res(stdout=self.origin)
            if sub == "remote":
                return res(stdout=self.remotes)
            if sub == "rev-parse":
                return res(stdout=self.head)
            if sub == "for-each-ref":
                return res(stdout="\n".join(self.local_kanban))
            if sub == "worktree":
                return res(stdout=self._worktree_porcelain())
            return res()
        if cmd[:2] == ["gh", "pr"]:
            self.gh_calls.append(cmd)
            if self.gh_returncode:
                return res(self.gh_returncode, "", self.gh_stderr)
            head = cmd[cmd.index("--head") + 1]
            if self.rows is not None:
                items = self.rows.get(head, [])
            else:
                self._counter += 1
                items = [
                    {
                        "url": f"https://github.com/acme/widget/pull/{self._counter}",
                        "headRefName": head,
                        "state": "OPEN",
                        "createdAt": "2026-01-01T00:00:00Z",
                    }
                ]
            return res(stdout=json.dumps(items))
        if cmd[:3] == ["gh", "repo", "view"]:
            return res(1, "", "not found")
        return res()

    def _worktree_porcelain(self) -> str:
        blocks = []
        for path, branch in self.worktrees:
            lines = [f"worktree {path}", "HEAD 0000000000000000000000000000000000000000"]
            lines.append(f"branch refs/heads/{branch}" if branch else "detached")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks) + ("\n" if blocks else "")

    def heads(self) -> set[str]:
        return {cmd[cmd.index("--head") + 1] for cmd in self.gh_calls}

    def repos(self) -> set[str]:
        return {cmd[cmd.index("--repo") + 1] for cmd in self.gh_calls}


class TempState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.reports = self.root / "reports"
        self.tasks = self.root / "tasks"
        self.tasks.mkdir()
        for patcher in (
            mock.patch.object(runtime, "REPORTS_DIR", self.reports),
            mock.patch.object(runtime, "TASKS_ROOT", self.tasks),
            mock.patch.object(pr_links, "RETRY_DELAY_SECONDS", 0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class TestNormalization(unittest.TestCase):
    def test_strips_query_fragment_and_trailing_punctuation(self):
        self.assertEqual(
            pr_links.normalize_pr_url("https://github.com/o/r/pull/5?diff=split#discussion"),
            "https://github.com/o/r/pull/5",
        )
        self.assertEqual(
            pr_links.normalize_pr_url("(https://github.com/o/r/pull/5),"),
            "https://github.com/o/r/pull/5",
        )
        self.assertEqual(
            pr_links.normalize_pr_url("http://GitHub.com/o/r/pull/0005"),
            "http://github.com/o/r/pull/5",
        )

    def test_ghes_url_with_path_prefix(self):
        self.assertEqual(
            pr_links.normalize_pr_url("https://ghe.example.com/github/org/repo/pull/7"),
            "https://ghe.example.com/github/org/repo/pull/7",
        )

    def test_non_pr_urls_are_rejected(self):
        self.assertIsNone(pr_links.normalize_pr_url("https://github.com/o/r/issues/5"))
        self.assertIsNone(pr_links.normalize_pr_url("not a url"))
        self.assertIsNone(pr_links.normalize_pr_url(""))

    def test_find_pr_urls_in_prose(self):
        text = (
            "Opened PR_URL: https://github.com/o/r/pull/5.\n"
            "Also see <https://github.com/o/r/pull/55> and https://github.com/o/r/pull/5 again"
        )
        self.assertEqual(
            pr_links.find_pr_urls(text),
            ["https://github.com/o/r/pull/5", "https://github.com/o/r/pull/55"],
        )


class TestExactUrlDedupe(unittest.TestCase):
    def test_pull_5_and_pull_55_are_distinct(self):
        merged = pr_links.merge_links(
            [pr("https://github.com/o/r/pull/5")],
            [pr("https://github.com/o/r/pull/55")],
        )
        self.assertEqual(
            {item["url"] for item in merged},
            {"https://github.com/o/r/pull/5", "https://github.com/o/r/pull/55"},
        )

    def test_variants_of_same_url_collapse(self):
        merged = pr_links.merge_links(
            [pr("https://github.com/o/r/pull/5?foo=1", first_seen_at="2026-01-02T00:00:00+00:00")],
            [pr("https://github.com/o/r/pull/5#c", first_seen_at="2026-01-01T00:00:00+00:00")],
        )
        self.assertEqual([item["url"] for item in merged], ["https://github.com/o/r/pull/5"])
        self.assertEqual(merged[0]["first_seen_at"], "2026-01-01T00:00:00+00:00")

    def test_merge_preserves_pr_number(self):
        merged = pr_links.merge_links(
            [pr("https://github.com/o/r/pull/5", number=5)],
            [pr("https://github.com/o/r/pull/5")],
        )
        self.assertEqual(merged[0]["number"], 5)


class TestCollectCandidates(TempState):
    def _collect(self, fake, repo_ctx, reply="", cwd=None):
        with mock.patch.object(pr_links.subprocess, "run", fake):
            return pr_links.collect_pr_links("abc123", repo_ctx, cwd or self.root, reply)

    def test_queries_head_run_worktree_and_legacy_branches(self):
        task_dir = self.root / "repo-task-abc123-fix-login"
        task_dir.mkdir()
        fake = FakeGh(
            worktrees=[(str(task_dir), "fix-login")],
            local_kanban=["fix-login-extra", "kanban/abc123-old"],
        )
        links, errors = self._collect(
            fake, {"branch": "kanban/abc123-run"}, cwd=task_dir
        )
        self.assertEqual(errors, [])
        self.assertTrue(links)
        self.assertEqual(
            fake.heads(),
            {
                "kanban/abc123-fix",
                "kanban/abc123-run",
                "fix-login",
                "kanban/abc123-old",
            },
        )

    def test_other_cards_worktree_with_same_slug_is_not_queried(self):
        other = self.root / "repo-task-zzz999-fix-login"
        other.mkdir()
        fake = FakeGh(worktrees=[(str(other), "fix-login")])
        links, errors = self._collect(fake, None)
        self.assertEqual(errors, [])
        self.assertTrue(links)
        self.assertNotIn("fix-login", fake.heads())

    def test_multi_repo_sub_worktree_branch_is_detected(self):
        umbrella = self.root / "suite-task-abc123-fix-login"
        sub = umbrella / "api"
        sub.mkdir(parents=True)
        fake = FakeGh(worktrees=[(str(sub), "fix-login-3")])
        links, errors = self._collect(fake, None, cwd=sub)
        self.assertEqual(errors, [])
        self.assertTrue(links)
        self.assertIn("fix-login-3", fake.heads())

    def test_without_task_dir_only_legacy_kanban_branches_are_returned(self):
        fake = FakeGh(local_kanban=["kanban/abc123-old", "unrelated"])
        links, errors = self._collect(fake, {"branch": "kanban/abc123-run"})
        self.assertEqual(errors, [])
        self.assertTrue(links)
        heads = fake.heads()
        self.assertIn("kanban/abc123-old", heads)
        self.assertNotIn("unrelated", heads)

    def test_detached_head_is_skipped_but_run_branch_kept(self):
        fake = FakeGh(head="HEAD")
        _links, errors = self._collect(fake, {"branch": "kanban/abc123-run"})
        self.assertEqual(errors, [])
        self.assertNotIn("HEAD", fake.heads())
        self.assertIn("kanban/abc123-run", fake.heads())

    def test_multi_repo_ctx_queries_each_worktree(self):
        sub_a = self.root / "a"
        sub_b = self.root / "b"
        (sub_a / ".git").mkdir(parents=True)
        (sub_b / ".git").mkdir(parents=True)
        fake = FakeGh(head="kanban/abc123-a")
        repo_ctx = {
            "multi_repo": True,
            "branch": "kanban/abc123-run",
            "repos": [
                {"name": "a", "worktree": sub_a, "branch": "kanban/abc123-a"},
                {"name": "b", "worktree": sub_b, "branch": "kanban/abc123-b"},
            ],
        }
        with mock.patch.object(
            pr_links, "_current_branch", side_effect=lambda path, env=None: (
                "kanban/abc123-a" if path == sub_a else "kanban/abc123-b"
            )
        ):
            links, errors = self._collect(fake, repo_ctx)
        self.assertEqual(errors, [])
        self.assertTrue(links)
        self.assertIn("kanban/abc123-a", fake.heads())
        self.assertIn("kanban/abc123-b", fake.heads())

    def test_reply_markers_are_collected_even_without_gh(self):
        fake = FakeGh(gh_returncode=1, gh_stderr="no auth")
        links, errors = self._collect(
            fake, None, reply="Done. PR_URL: https://github.com/o/r/pull/9."
        )
        self.assertEqual([item["source"] for item in links], ["reply"])
        self.assertEqual(links[0]["url"], "https://github.com/o/r/pull/9")
        self.assertEqual(links[0]["number"], 9)
        self.assertTrue(errors)


class TestGhExecution(TempState):
    def test_ghes_remote_uses_host_qualified_repo(self):
        fake = FakeGh(origin="git@ghe.example.com:org/repo.git")
        with mock.patch.object(pr_links.subprocess, "run", fake):
            links, errors = pr_links.list_branch_prs(self.root, "kanban/x")
        self.assertEqual(errors, [])
        self.assertEqual(fake.repos(), {"ghe.example.com/org/repo"})
        self.assertEqual(links[0]["repo"], "org/repo")

    def test_fork_and_upstream_heads_are_detected(self):
        fake = FakeGh(
            origin="git@github.com:alice/widget.git",
            remotes=(
                "origin\tgit@github.com:alice/widget.git (fetch)\n"
                "upstream\tgit@github.com:bob/widget.git (fetch)\n"
            ),
        )
        with mock.patch.object(pr_links.subprocess, "run", fake):
            pr_links.collect_pr_links("abc123", {"branch": "kanban/x"}, self.root, "")
        self.assertIn("kanban/x", fake.heads())
        self.assertIn("alice:kanban/x", fake.heads())
        self.assertIn("alice/widget", fake.repos())
        self.assertIn("bob/widget", fake.repos())

    def test_fork_remote_owner_uses_owner_prefixed_head(self):
        fake = FakeGh(
            origin="git@github.com:acme/widget.git",
            remotes=(
                "origin\tgit@github.com:acme/widget.git (fetch)\n"
                "fork\tgit@github.com:alice/widget.git (fetch)\n"
            ),
        )
        with mock.patch.object(pr_links.subprocess, "run", fake):
            pr_links.collect_pr_links("abc123", {"branch": "kanban/x"}, self.root, "")
        self.assertIn("alice:kanban/x", fake.heads())
        self.assertEqual(fake.repos(), {"acme/widget"})

    def test_gh_token_from_run_env_is_forwarded(self):
        fake = FakeGh()
        token = "ghp_" + "a" * 30
        with mock.patch.object(pr_links.subprocess, "run", fake):
            pr_links.list_branch_prs(self.root, "kanban/x", env={"GH_TOKEN": token})
        self.assertEqual(fake.last_env.get("GH_TOKEN"), token)

    def test_gh_failure_retries_and_records_redacted_error(self):
        token = "ghp_" + "b" * 30
        fake = FakeGh(gh_returncode=1, gh_stderr=f"not logged in for token {token}")
        with mock.patch.object(pr_links.subprocess, "run", fake):
            links, errors = pr_links.list_branch_prs(
                self.root, "kanban/x", repo="acme/widget", env={"GH_TOKEN": token}
            )
        self.assertEqual(links, [])
        self.assertEqual(len(fake.gh_calls), 2)
        self.assertTrue(errors and "not logged in" in errors[0])
        self.assertNotIn(token, " ".join(errors))
        self.assertIn("***", errors[0])

    def test_missing_repo_is_an_actionable_error(self):
        fake = FakeGh(origin="")
        with mock.patch.object(pr_links.subprocess, "run", fake):
            _links, errors = pr_links.collect_pr_links(
                "abc123", None, self.root, ""
            )
        self.assertTrue(any("could not detect" in err for err in errors))


class TestSidecar(TempState):
    def test_atomic_write_mode_and_roundtrip(self):
        path = pr_links.save_pr_links(
            "t1", [pr("https://github.com/o/r/pull/5", announced=True)]
        )
        self.assertEqual(path, self.reports / "t1.prs.json")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["links"][0]["url"], "https://github.com/o/r/pull/5")
        self.assertEqual([item["url"] for item in pr_links.load_pr_links("t1")],
                         ["https://github.com/o/r/pull/5"])
        self.assertEqual(
            [p.name for p in self.reports.iterdir() if p.name.endswith(".tmp")], []
        )

    def test_backward_compatible_bare_list_payload(self):
        self.reports.mkdir(parents=True)
        (self.reports / "t2.prs.json").write_text(
            json.dumps([{"url": "https://github.com/o/r/pull/7"}]), encoding="utf-8"
        )
        links = pr_links.load_pr_links("t2")
        self.assertEqual(links[0]["url"], "https://github.com/o/r/pull/7")
        self.assertTrue(links[0]["announced"])

    def test_corrupt_sidecar_is_ignored(self):
        self.reports.mkdir(parents=True)
        (self.reports / "t3.prs.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(pr_links.load_pr_links("t3"), [])


class TestLateSync(TempState):
    def test_should_sync_honours_interval(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        pr_links.save_pr_link_state(
            "t1", [], last_checked_at=now.isoformat(timespec="seconds")
        )
        self.assertFalse(pr_links.should_sync("t1", now=now + timedelta(seconds=60), interval=900))
        self.assertTrue(pr_links.should_sync("t1", now=now + timedelta(seconds=901), interval=900))
        self.assertTrue(pr_links.should_sync("t1", now=now + timedelta(seconds=1), interval=0))

    def test_sync_is_throttled_then_forced(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        link = pr("https://github.com/o/r/pull/5")
        with mock.patch.object(pr_links, "collect_pr_links", return_value=([link], [])) as collect:
            first = pr_links.sync_pr_links("t1", cwd=self.root, now=now, interval=900)
            second = pr_links.sync_pr_links(
                "t1", cwd=self.root, now=now + timedelta(seconds=60), interval=900
            )
            third = pr_links.sync_pr_links(
                "t1", cwd=self.root, now=now + timedelta(seconds=61), interval=900, force=True
            )
        self.assertEqual([item["url"] for item in first], [link["url"]])
        self.assertEqual([item["url"] for item in second], [link["url"]])
        self.assertEqual([item["url"] for item in third], [link["url"]])
        self.assertEqual(collect.call_count, 2)
        self.assertEqual(pr_links.load_pr_links("t1")[0]["url"], link["url"])

    def test_sync_records_errors_without_raising(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        with mock.patch.object(
            pr_links, "collect_pr_links", side_effect=RuntimeError("boom")
        ):
            self.assertEqual(pr_links.sync_pr_links("t1", cwd=self.root, now=now), [])
        self.assertIn("boom", pr_links.load_pr_link_state("t1")["last_error"])

    def test_stale_helper_skips_done_and_backlog(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        tasks = [
            SimpleNamespace(id="done1", done=True),
            SimpleNamespace(id="backlog1", done=False),
            SimpleNamespace(id="do1", done=False),
        ]
        buckets = {"done1": "done", "backlog1": "backlog", "do1": "doing"}
        link = pr("https://github.com/o/r/pull/5")
        with mock.patch.object(pr_links, "collect_pr_links", return_value=([link], [])) as collect:
            result = pr_links.sync_stale_pr_links(
                tasks,
                now=now,
                force=True,
                bucket_of=lambda task: buckets[task.id],
                cwd_of=lambda task: self.root,
            )
        self.assertEqual(set(result), {"do1"})
        self.assertEqual(collect.call_count, 1)

    def test_stale_helper_never_raises(self):
        task = SimpleNamespace(id="do1", done=False)
        with mock.patch.object(
            pr_links, "sync_pr_links", side_effect=RuntimeError("boom")
        ):
            self.assertEqual(pr_links.sync_stale_pr_links([task], force=True, cwd_of=lambda t: self.root), {})


if __name__ == "__main__":
    unittest.main()
