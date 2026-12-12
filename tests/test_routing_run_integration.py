"""End-to-end routing + PR-link integration for ``runner.run_task``.

Mocks the board and agent provider only; report persistence, summary
formatting, and PR-link sidecars stay real so the wiring is exercised.
"""

from __future__ import annotations

import contextlib
import json
import os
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

from providers import AgentResult, Comment, Task  # noqa: E402

from belphegor import runner, runtime, task_model  # noqa: E402
from belphegor.agent_output import FOLLOWUPS_LIST_NAME, SUBTASK_LIST_NAME  # noqa: E402
from belphegor.agent_output import link_still_open  # noqa: E402

PR_URL = "https://github.com/acme/widget/pull/42"


def pr_link(url: str = PR_URL) -> dict:
    return {
        "url": url,
        "repo": "acme/widget",
        "branch": "kanban/t1-fix",
        "state": "open",
        "source": "gh",
    }


class FakeBoard:
    """Minimal BoardProvider surface used by ``run_task``."""

    name = "fake-board"

    def __init__(
        self,
        *,
        open_items: tuple[str, ...] = (),
        non_followup_items: tuple[str, ...] | None = None,
        non_subtask_items: tuple[str, ...] | None = None,
        checklist_error: Exception | None = None,
        bot_comments: tuple[Comment, ...] = (),
        checklists: dict[str, list[tuple[str, bool]]] | None = None,
    ) -> None:
        self.open_items = list(open_items)
        self.non_followup_items = (
            list(open_items) if non_followup_items is None else list(non_followup_items)
        )
        self.non_subtask_items = (
            list(open_items) if non_subtask_items is None else list(non_subtask_items)
        )
        self.checklist_error = checklist_error
        self.published: list[tuple[str, str, str]] = []
        self.comments: list[str] = []
        self.completed: list[set[str]] = []
        self.bot_comments = list(bot_comments)
        self.bot_comment_ids = {c.id for c in self.bot_comments}
        self.labels: list[str] = []
        self.checklist_calls: list[tuple[str, list[tuple[str, bool]], bool]] = []
        # When provided, checklist reads/writes are stateful instead of fixed.
        self.checklists = (
            None
            if checklists is None
            else {
                name: [[text, bool(done)] for text, done in items]
                for name, items in checklists.items()
            }
        )

    def get_comments(self, task_id: str) -> list[Comment]:
        return list(self.bot_comments)

    def is_from_bot(self, comment: Comment) -> bool:
        return getattr(comment, "id", None) in self.bot_comment_ids

    def open_checklist_items(self, task_id: str, exclude_lists: set[str] | None = None) -> list[str]:
        if self.checklist_error is not None:
            raise self.checklist_error
        skip = {name.strip().lower() for name in (exclude_lists or ())}
        if self.checklists is not None:
            return [
                text
                for name, items in self.checklists.items()
                if name.strip().lower() not in skip
                for text, done in items
                if not done
            ]
        if FOLLOWUPS_LIST_NAME.lower() in skip:
            return list(self.non_followup_items)
        if SUBTASK_LIST_NAME.lower() in skip:
            return list(self.non_subtask_items)
        return list(self.open_items)

    def complete_checklists(self, task_id: str, list_names: set[str] | None = None) -> int:
        self.completed.append(set(list_names or ()))
        return 0

    def sync_checklist(
        self,
        task_id: str,
        name: str,
        items: list[tuple[str, bool]],
        *,
        replace: bool = False,
    ) -> None:
        self.checklist_calls.append((name, list(items), replace))
        if self.checklists is None:
            return
        current = self.checklists.setdefault(name, [])
        if replace:
            current[:] = [[text, bool(done)] for text, done in items]
            return
        for text, done in items:
            for row in current:
                if row[0] == text:
                    row[1] = bool(done)
                    break
            else:
                current.append([text, bool(done)])

    def sync_attachments_in(self, task_id: str, dest_dir: Path, max_bytes: int = 0) -> list:
        return []

    def remove_labels(self, task: Task, predicate) -> None:
        return None

    def add_label(self, task_id: str, title: str, color: str = "") -> None:
        self.labels.append(title)

    def attach_session_label(self, *args, **kwargs) -> None:
        return None

    def get_task(self, task_id: str) -> Task:
        return Task(id=task_id, title="Test card")

    def publish(self, task_id: str, comment_id: str, text: str) -> None:
        self.published.append((task_id, comment_id, text))

    def post_comment(self, task_id: str, text: str) -> None:
        self.comments.append(text)


class FakeAgent:
    name = "test-agent"

    def __init__(self, text: str | tuple[str, ...], *, is_error: bool = False) -> None:
        self.texts = [text] if isinstance(text, str) else list(text)
        self.is_error = is_error
        self.calls: list[dict] = []

    def agent_workdir(self, cwd: Path) -> Path:
        return cwd

    def run_task(self, **kwargs) -> AgentResult:
        self.calls.append(kwargs)
        index = min(len(self.calls) - 1, len(self.texts) - 1)
        return AgentResult(
            text=self.texts[index],
            session_id=f"sess-{len(self.calls)}",
            is_error=self.is_error,
            model=None,
        )

    def extract_skills_used(self, *args, **kwargs) -> list[str]:
        return []


class Harness:
    """Runs ``run_task`` with the board, provider, and side effects patched."""

    def __init__(
        self,
        *,
        text: str | tuple[str, ...],
        open_items: tuple[str, ...] = (),
        non_followup_items: tuple[str, ...] | None = None,
        non_subtask_items: tuple[str, ...] | None = None,
        links: tuple[dict, ...] = (),
        errors: tuple[str, ...] = (),
        is_error: bool = False,
        save_report_error: Exception | None = None,
        checklist_error: Exception | None = None,
        journal_id: str | None = None,
        append_error: Exception | None = None,
        repo_ctx: dict | None = None,
        granted: tuple[str, ...] = (),
        bot_comments: tuple[Comment, ...] = (),
        commits_ahead: int | None = 1,
        gh_available: bool = True,
        checklists: dict[str, list[tuple[str, bool]]] | None = None,
    ) -> None:
        self.text = text
        self.journal_id = journal_id
        self.append_error = append_error
        self.journal_events: list[str] = []
        self.finish_run = mock.Mock(wraps=runner.run_events.finish_run)
        self.links = list(links)
        self.errors = list(errors)
        self.is_error = is_error
        self.save_report_error = save_report_error
        self.repo_ctx = repo_ctx
        self.granted = list(granted)
        self.commits_ahead = commits_ahead
        self.gh_available = gh_available
        self.board = FakeBoard(
            open_items=open_items,
            non_followup_items=non_followup_items,
            non_subtask_items=non_subtask_items,
            checklist_error=checklist_error,
            bot_comments=bot_comments,
            checklists=checklists,
        )
        self.agent = FakeAgent(text, is_error=is_error)
        self.move = mock.Mock(return_value=True)
        self.notify = mock.Mock()
        self.announce = mock.Mock()
        self.commit_run = mock.Mock(return_value="")
        self.reports_dir: Path | None = None
        self.task = Task(id="t1", title="Test card")

    def _record_journal_event(self, run_id: str, event_type: str, **fields) -> bool:
        if self.append_error is not None:
            raise self.append_error
        self.journal_events.append(event_type)
        return True

    def _install(self, stack: contextlib.ExitStack, workspace_dir: Path) -> None:
        stack.enter_context(mock.patch.object(runtime, "BOARD", self.board))
        stack.enter_context(mock.patch.object(runtime, "AGENT", self.agent))
        stack.enter_context(
            mock.patch.object(runtime, "RUN_SLOTS", SimpleNamespace(release=lambda: None))
        )
        stack.enter_context(mock.patch.object(runner.kanban, "move_to", self.move))
        stack.enter_context(
            mock.patch.object(
                runner.workspace,
                "ensure_task_workspace",
                return_value=(workspace_dir, self.repo_ctx),
            )
        )
        stack.enter_context(
            mock.patch.object(runner.workspace, "commits_ahead", return_value=self.commits_ahead)
        )
        stack.enter_context(
            mock.patch.object(
                runner,
                "load_access_tools",
                return_value={"gh": SimpleNamespace(opens_pr=True)} if self.gh_available else {},
            )
        )
        stack.enter_context(
            mock.patch.object(
                runner.approvals,
                "load_access_tools",
                return_value={"gh": SimpleNamespace(opens_pr=True)} if self.gh_available else {},
            )
        )
        stack.enter_context(mock.patch.object(runner.workspace, "_ensure_git_exclude", lambda *a: None))
        stack.enter_context(mock.patch.object(runner.workspace, "commit_run", self.commit_run))
        stack.enter_context(mock.patch.object(runner.workspace, "announce_pr_links", self.announce))
        stack.enter_context(
            mock.patch.object(runner.approvals, "credentials_for", return_value=({}, []))
        )
        stack.enter_context(mock.patch.object(runner.prompt_build, "system_prompt", return_value=""))
        stack.enter_context(mock.patch.object(runner.notifications, "notify", self.notify))
        stack.enter_context(
            mock.patch.object(
                runner.pr_links,
                "collect_pr_links",
                return_value=(list(self.links), list(self.errors)),
            )
        )
        stack.enter_context(
            mock.patch.object(
                runner,
                "report_link",
                return_value="http://reports.test/r?t=t1&c=c1",
            )
        )
        stack.enter_context(mock.patch.object(runner.run_events, "start_run", return_value=self.journal_id))
        runs_root = workspace_dir.parent / "runs"
        if self.journal_id:
            (runs_root / self.journal_id).mkdir(parents=True, exist_ok=True)
        stack.enter_context(
            mock.patch.object(
                runner.run_events,
                "_runs_root",
                return_value=runs_root,
            )
        )
        stack.enter_context(
            mock.patch.object(
                runner.run_events, "append", side_effect=self._record_journal_event
            )
        )
        stack.enter_context(
            mock.patch.object(runner.run_events, "finish_run", self.finish_run)
        )
        if self.save_report_error is not None:
            stack.enter_context(
                mock.patch.object(runner, "save_report", side_effect=self.save_report_error)
            )

    def run(self, *, plan_only: bool = False, plan_approved: bool = False) -> "Harness":
        tmp = tempfile.TemporaryDirectory()
        self._tmpdir = tmp
        root = Path(tmp.name)
        workspace_dir = root / "workspace"
        workspace_dir.mkdir()
        self.reports_dir = root / "reports"
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(runtime, "REPORTS_DIR", self.reports_dir))
            self._install(stack, workspace_dir)
            runner.run_task(
                self.task,
                "t1",
                None,
                True,
                "test prompt",
                False,
                self.granted,
                Comment(id="c1", body_text=""),
                plan_only=plan_only,
                plan_approved=plan_approved,
            )
        return self

    def latest_report(self) -> dict:
        assert self.reports_dir is not None
        path = self.reports_dir / "t1_latest.json"
        return json.loads(path.read_text(encoding="utf-8"))

    @property
    def published(self) -> str:
        return self.board.published[-1][2]

    @property
    def final_bucket(self) -> str:
        return self.move.call_args.args[1]


class RoutingIntegrationTests(unittest.TestCase):
    def test_done_with_open_followups_goes_to_need_action(self):
        result = Harness(
            text="All work is done.\n\nSTATUS: DONE",
            open_items=("Merge the PR",),
            non_followup_items=(),
            non_subtask_items=("Merge the PR",),
        ).run()

        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn("⏸️ Card stays in Need Action", result.published)
        self.assertIn("_(Follow-ups)_", result.published)
        self.assertIn("**Follow-ups**", result.published)
        self.assertIn("- Merge the PR", result.published)
        self.assertEqual(result.latest_report()["followups"], ["Merge the PR"])

    def test_done_with_open_followups_keeps_the_report_comment_actionable(self):
        result = Harness(
            text="All work is done.\n\nSTATUS: DONE",
            open_items=("Merge the PR",),
            non_followup_items=(),
            non_subtask_items=("Merge the PR",),
        ).run()

        # Exactly one canonical comment: the notice is folded into it instead of
        # being posted as a newer comment that would close the report link.
        self.assertEqual(len(result.board.published), 1)
        self.assertEqual(result.board.comments, [])
        self.assertIn("⏸️ Card stays in Need Action", result.published)

        comments = [Comment(id="c1", body_text=result.published)]
        self.assertTrue(link_still_open(comments, "c1"))
        self.assertTrue(
            link_still_open(
                [*comments, Comment(id="pr", body_text=f"🔗 Pull request: {PR_URL}")],
                "c1",
            )
        )
        from belphegor import reports as reports_module

        with mock.patch.object(runtime, "REPORTS_DIR", result.reports_dir), mock.patch.object(
            runtime,
            "BOARD",
            SimpleNamespace(get_comments=lambda _task_id: comments),
        ):
            detail = reports_module.report_detail("t1", "c1")
        self.assertTrue(detail["still_open"])

    def test_unreadable_checklist_goes_to_need_action(self):
        result = Harness(
            text="All done.\n\nSTATUS: DONE",
            checklist_error=RuntimeError("board read failed"),
        ).run()

        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn("could not be read", result.published)
        self.assertEqual(result.latest_report()["status"], "DONE")

    def test_done_with_any_open_non_followup_item_goes_to_need_action(self):
        result = Harness(
            text="Finished.\n\nSTATUS: DONE",
            open_items=("Write integration tests",),
        ).run()

        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn("Write integration tests", result.published)
        self.assertEqual(result.board.comments, [])

    def test_clean_done_goes_to_pending(self):
        result = Harness(text="All clean.\n\nSTATUS: DONE").run()

        # Main replaced the Pending column with review-in-Need-Action; routing
        # keeps speaking in Pending terms through the runtime alias.
        self.assertEqual(runtime.BUCKET_PENDING, runtime.BUCKET_NEEDS_ACTION)
        self.assertEqual(result.final_bucket, runtime.BUCKET_PENDING)
        self.assertFalse(any("⏸️" in c for c in result.board.comments))

    def test_needs_input_with_pr_still_goes_to_need_action(self):
        result = Harness(
            text="Please review the plan.\n\nSTATUS: NEEDS_INPUT",
            links=(pr_link(),),
        ).run()

        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn(PR_URL, result.published)

    def test_missing_status_goes_to_need_action(self):
        result = Harness(text="I forgot the status line.").run()

        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)

    def test_interim_then_final_report_publishes_only_the_final_turn(self):
        result = Harness(
            text=(
                "Still integrating.\n\nThe reviewer is still running.",
                "All done.\n\nSTATUS: DONE",
            )
        ).run()

        self.assertEqual(len(result.agent.calls), 2)
        self.assertTrue(result.agent.calls[1]["resume"])
        self.assertEqual(result.agent.calls[1]["session_id"], "sess-1")
        self.assertIn("interim", result.agent.calls[1]["prompt"].lower())
        self.assertEqual(len(result.board.published), 1)
        self.assertIn("All done.", result.published)
        self.assertNotIn("Still integrating.", result.published)
        self.assertNotIn("⚠️ The agent ended its turn", result.published)
        self.assertEqual(result.latest_report()["status"], "DONE")

    def test_reviewer_handoff_sentence_triggers_one_retry(self):
        handoff = (
            "Integrator committed `85f3893` (tree `a56bd45`) with **1700 passed, 0 failed** "
            "(1001 subtests). Sending the combined diff to the read-only reviewer."
        )
        result = Harness(
            text=(handoff, "Verified by the reviewer.\n\nSTATUS: DONE")
        ).run()

        self.assertEqual(len(result.agent.calls), 2)
        self.assertIn("Verified by the reviewer.", result.published)
        self.assertNotIn("Sending the combined diff", result.published)

    def test_reviewer_handoff_in_earlier_paragraph_does_not_retry(self):
        result = Harness(
            text=(
                "Sending the combined diff to the read-only reviewer.\n\n"
                "Verified by the reviewer: PASS.\n\nSTATUS: DONE"
            )
        ).run()

        self.assertEqual(len(result.agent.calls), 1)
        self.assertIn("Verified by the reviewer: PASS.", result.published)
        self.assertNotIn(runner.INTERIM_WARNING, result.published)
        self.assertEqual(result.latest_report()["status"], "DONE")

    def test_interim_twice_publishes_the_retry_with_a_warning(self):
        result = Harness(text=("Integrating.", "Reviewer is still running.")).run()

        self.assertEqual(len(result.agent.calls), 2)
        self.assertIn("Reviewer is still running.", result.published)
        self.assertIn(runner.INTERIM_WARNING, result.published)
        self.assertEqual(result.latest_report()["status"], "NEEDS_INPUT")
        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)

    def test_plan_only_missing_status_is_not_retried(self):
        result = Harness(text="Gathering context.").run(plan_only=True)

        self.assertEqual(len(result.agent.calls), 1)
        self.assertNotIn(runner.INTERIM_WARNING, result.published)
        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)

    def test_malformed_status_goes_to_need_action(self):
        result = Harness(text="Work\n\nSTATUS: MAYBE").run()

        self.assertEqual(len(result.agent.calls), 1)
        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)

    def test_handoff_plus_malformed_status_does_not_retry(self):
        result = Harness(
            text=(
                "Sending the combined diff to the read-only reviewer.\n\n"
                "Verified by the reviewer: PASS.\n\nSTATUS: MAYBE"
            )
        ).run()

        self.assertEqual(len(result.agent.calls), 1)
        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)

    def test_provider_error_goes_to_need_action(self):
        result = Harness(
            text="Partial output\n\nSTATUS: DONE",
            is_error=True,
        ).run()

        self.assertEqual(len(result.agent.calls), 1)
        self.assertEqual(result.final_bucket, runtime.BUCKET_NEEDS_ACTION)


class BranchDirectiveIntegrationTests(unittest.TestCase):
    """`BRANCH:` directives rename the worktree branch before the git footer."""

    def _worktree_ctx(self, branch: str = "kanban/t1-fix") -> dict:
        return {
            "name": "widget",
            "branch": branch,
            "base_ref": "origin/main",
            "repo_path": Path("/tmp/widget"),
            "worktree": Path("/tmp/widget-wt"),
            "mode": runtime.WORKTREE_LABEL,
        }

    def _git(self, ctx: dict):
        def fake_git(cwd, *args):
            if args[:3] == ("rev-parse", "--abbrev-ref", "HEAD"):
                return ctx["branch"]
            return ""

        return fake_git

    def _rename(self, ctx: dict):
        def fake_rename(task, cwd, repo_ctx, slug):
            old = repo_ctx["branch"]
            repo_ctx["branch"] = slug
            return {
                "ok": True,
                "changed": True,
                "branch": slug,
                "old": old,
                "reason": "",
                "changed_repos": [repo_ctx["name"]],
            }

        return fake_rename

    def test_plan_branch_directive_renames_and_is_stripped(self):
        ctx = self._worktree_ctx("wip-ab12cd34")
        rename = mock.Mock(side_effect=self._rename(ctx))
        harness = Harness(
            text="Plan ready.\n\nBRANCH: fix-attachment-preview\n\nSTATUS: NEEDS_INPUT",
            repo_ctx=ctx,
            journal_id="t1/run1",
        )
        with mock.patch.object(
            runner.workspace, "rename_task_branch", rename
        ), mock.patch.object(runner.workspace, "git", self._git(ctx)):
            harness.run(plan_only=True)

        rename.assert_called_once()
        self.assertEqual(rename.call_args.args[3], "fix-attachment-preview")
        self.assertNotIn("BRANCH:", harness.published)
        self.assertNotIn("BRANCH:", harness.latest_report()["raw_markdown"])
        self.assertIn("🌿 Branch renamed to `fix-attachment-preview`.", harness.published)
        # The git footer already reflects the renamed branch.
        self.assertIn("branch `fix-attachment-preview`", harness.published)
        self.assertIn("branch.renamed", harness.journal_events)
        self.assertEqual(harness.latest_report()["status"], "NEEDS_INPUT")
        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)

    def test_approved_plan_on_placeholder_uses_the_title_slug(self):
        ctx = self._worktree_ctx(task_model.branch_placeholder("t1"))
        rename = mock.Mock(side_effect=self._rename(ctx))
        harness = Harness(text="Implementing now.\n\nSTATUS: NEEDS_INPUT", repo_ctx=ctx)
        with mock.patch.object(
            runner.workspace, "rename_task_branch", rename
        ), mock.patch.object(runner.workspace, "git", self._git(ctx)):
            harness.run(plan_approved=True)

        rename.assert_called_once()
        # Harness card title is "Test card".
        self.assertEqual(rename.call_args.args[3], "test-card")
        self.assertIn("🌿 Branch renamed to `test-card`.", harness.published)

    def test_idempotent_rename_is_a_silent_noop(self):
        ctx = self._worktree_ctx("fix-attachment-preview")
        rename = mock.Mock(
            return_value={
                "ok": True,
                "changed": False,
                "branch": "fix-attachment-preview",
                "old": "fix-attachment-preview",
                "reason": None,
                "changed_repos": [],
            }
        )
        harness = Harness(
            text="Plan ready.\n\nBRANCH: fix-attachment-preview\n\nSTATUS: NEEDS_INPUT",
            repo_ctx=ctx,
            journal_id="t1/run1",
        )
        with mock.patch.object(
            runner.workspace, "rename_task_branch", rename
        ), mock.patch.object(runner.workspace, "git", self._git(ctx)):
            harness.run(plan_only=True)

        rename.assert_called_once()
        self.assertEqual(rename.call_args.args[3], "fix-attachment-preview")
        # The directive is still stripped, and a no-op rename is never reported
        # as a failure (or announced as a change).
        self.assertNotIn("BRANCH:", harness.published)
        self.assertNotIn("⚠️ Branch not renamed", harness.published)
        self.assertNotIn("🌿 Branch renamed", harness.published)
        self.assertNotIn("branch.renamed", harness.journal_events)
        self.assertEqual(harness.latest_report()["status"], "NEEDS_INPUT")
        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)

    def test_scratch_turn_strips_the_directive_without_renaming(self):
        rename = mock.Mock()
        harness = Harness(
            text="Plan ready.\n\nBRANCH: fix-thing\n\nSTATUS: NEEDS_INPUT",
            repo_ctx=None,
        )
        with mock.patch.object(runner.workspace, "rename_task_branch", rename):
            harness.run(plan_only=True)

        rename.assert_not_called()
        self.assertNotIn("BRANCH:", harness.published)
        self.assertNotIn("⚠️ Branch not renamed", harness.published)
        self.assertEqual(harness.latest_report()["status"], "NEEDS_INPUT")
        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)

    def test_rename_failure_warns_and_keeps_the_plan_status(self):
        ctx = self._worktree_ctx("wip-ab12cd34")
        rename = mock.Mock(
            return_value={
                "ok": False,
                "changed": False,
                "branch": "wip-ab12cd34",
                "old": "wip-ab12cd34",
                "reason": "branch already pushed",
                "changed_repos": [],
            }
        )
        harness = Harness(
            text="Plan.\n\nBRANCH: fix-attachment-preview\n\nSTATUS: NEEDS_INPUT",
            repo_ctx=ctx,
        )
        with mock.patch.object(
            runner.workspace, "rename_task_branch", rename
        ), mock.patch.object(runner.workspace, "git", self._git(ctx)):
            harness.run(plan_only=True)

        rename.assert_called_once()
        self.assertIn("⚠️ Branch not renamed: branch already pushed.", harness.published)
        self.assertNotIn("BRANCH:", harness.published)
        self.assertEqual(harness.latest_report()["status"], "NEEDS_INPUT")
        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)


class MermaidReportWarningTests(unittest.TestCase):
    """Mermaid fences are warned about on the journal, before ``run.finished``."""

    MERMAID_REPLY = (
        "The request path:\n\n"
        "```mermaid\nflowchart LR\n  A[client] --> B[service]\n```\n\n"
        "STATUS: DONE"
    )

    def test_mermaid_fence_warns_once_before_finishing_the_run(self):
        harness = Harness(text=self.MERMAID_REPLY, journal_id="t1/run1")
        with self.assertLogs("bridge", level="WARNING") as captured:
            harness.run()

        mermaid_warnings = [line for line in captured.output if "mermaid fence" in line]
        self.assertEqual(len(mermaid_warnings), 1)
        # The warning event must precede the terminal event so readers that
        # stop at ``run.finished`` still see it.
        self.assertEqual(harness.journal_events, ["report_warning", "run.finished"])
        harness.finish_run.assert_called_once()
        # The report content is untouched by the warning.
        self.assertIn("```mermaid", harness.latest_report()["raw_markdown"])
        self.assertIn("```mermaid", harness.published)

    def test_journal_append_failure_does_not_break_the_run(self):
        harness = Harness(
            text=self.MERMAID_REPLY,
            journal_id="t1/run1",
            append_error=RuntimeError("journal unavailable"),
        )
        with self.assertLogs("bridge", level="WARNING") as captured:
            harness.run()

        self.assertTrue(
            any("appending report warning" in line for line in captured.output)
        )
        self.assertEqual(harness.journal_events, [])
        harness.finish_run.assert_called_once()
        self.assertEqual(harness.latest_report()["status"], "DONE")
        self.assertIn("```mermaid", harness.published)


class PrLinkIntegrationTests(unittest.TestCase):
    def test_pr_links_are_saved_and_rendered_once(self):
        result = Harness(
            text="Opened the PR.\n\nSTATUS: DONE",
            links=(pr_link(),),
        ).run()

        self.assertEqual(result.final_bucket, runtime.BUCKET_PENDING)
        self.assertIn("🔗 **Pull requests**", result.published)
        self.assertEqual(result.published.count("🔗 **Pull requests**"), 1)
        self.assertEqual(result.published.count(PR_URL), 1)

        report = result.latest_report()
        self.assertEqual([item["url"] for item in report["pr_links"]], [PR_URL])
        self.assertIn("last_checked_at", report["pr_sync"])

        # The consolidated summary is the canonical comment; no per-PR spam.
        self.assertFalse(any("🔗 Pull request:" in c for c in result.board.comments))
        result.announce.assert_not_called()

    def test_report_save_failure_keeps_pr_block_in_fallback_reply(self):
        result = Harness(
            text="Opened the PR.\n\nSTATUS: DONE",
            links=(pr_link(),),
            save_report_error=RuntimeError("disk full"),
        ).run()

        self.assertIn("🔗 **Pull requests**", result.published)
        self.assertIn(PR_URL, result.published)
        self.assertEqual(result.final_bucket, runtime.BUCKET_PENDING)

    def test_pr_sync_errors_are_recorded_in_report(self):
        result = Harness(
            text="Done.\n\nSTATUS: DONE",
            errors=("gh pr list failed (exit 1: not logged in)",),
        ).run()

        self.assertIn(
            "not logged in", result.latest_report()["pr_sync"]["last_error"]
        )


class ReportSidecarMergeTests(unittest.TestCase):
    def test_report_detail_merges_late_sidecar_links(self):
        from belphegor import pr_links, reports

        late_url = "https://github.com/acme/widget/pull/99"
        with tempfile.TemporaryDirectory() as tmp:
            reports_dir = Path(tmp)
            (reports_dir / "t1_c1.json").write_text(
                json.dumps(
                    {
                        "task_id": "t1",
                        "comment_id": "c1",
                        "title": "Test card",
                        "status": "DONE",
                        "raw_markdown": "Done.",
                        "pr_links": [{"url": PR_URL, "repo": "acme/widget", "number": 42}],
                        "pr_sync": {"last_checked_at": "2026-01-01T00:00:00+00:00"},
                        "followups": [],
                    }
                ),
                encoding="utf-8",
            )
            board = SimpleNamespace(get_comments=lambda _task_id: [])
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(runtime, "REPORTS_DIR", reports_dir))
                stack.enter_context(mock.patch.object(runtime, "BOARD", board))
                pr_links.save_pr_link_state(
                    "t1",
                    [{"url": late_url, "repo": "acme/widget", "number": 99}],
                    last_checked_at="2026-02-02T00:00:00+00:00",
                    last_error=None,
                )
                detail = reports.report_detail("t1", "c1")

        self.assertEqual([link["url"] for link in detail["pr_links"]], [PR_URL, late_url])
        self.assertEqual(detail["pr_links"][0]["number"], 42)
        self.assertEqual(detail["pr_sync"]["last_checked_at"], "2026-02-02T00:00:00+00:00")

    def test_report_page_merges_late_sidecar_links(self):
        import report
        from belphegor import pr_links

        late_url = "https://github.com/acme/widget/pull/99"
        with tempfile.TemporaryDirectory() as tmp:
            reports_dir = Path(tmp)
            with mock.patch.object(runtime, "REPORTS_DIR", reports_dir):
                pr_links.save_pr_link_state(
                    "t1",
                    [{"url": late_url, "repo": "acme/widget", "number": 99}],
                    last_checked_at="2026-02-02T00:00:00+00:00",
                    last_error=None,
                )
                page = report.render_report_page(
                    {
                        "task_id": "t1",
                        "title": "Test card",
                        "status": "DONE",
                        "raw_markdown": "Done.",
                        "questions": [],
                        "pr_links": [{"url": PR_URL, "repo": "acme/widget", "number": 42}],
                        "pr_sync": {"last_checked_at": "2026-01-01T00:00:00+00:00"},
                    },
                    card_url="http://localhost:3000/cards/t1",
                    still_open=True,
                )

        self.assertIn(PR_URL, page)
        self.assertIn(late_url, page)
        self.assertIn("acme/widget #99", page)


def fake_git(branch: str = "kanban/t1-fix", *, status: str = "", heads: tuple[str, ...] = ()):
    """Deterministic ``workspace.git`` stub; ``heads`` yields before/after HEADs."""
    head_queue = list(heads) or ["sha-head"]

    def _git(cwd, *args):
        if args[:3] == ("rev-parse", "--abbrev-ref", "HEAD"):
            return branch
        if args[:3] == ("rev-parse", "--short", "HEAD"):
            return "abc1234"
        if args[:2] == ("rev-parse", "HEAD"):
            return head_queue.pop(0) if len(head_queue) > 1 else head_queue[0]
        if args[:2] == ("rev-parse", "--short"):
            return "base123"
        if args[:2] == ("status", "--porcelain"):
            return status
        return ""

    return _git


def worktree_ctx(branch: str = "kanban/t1-fix") -> dict:
    return {
        "name": "widget",
        "branch": branch,
        "base_ref": "origin/main",
        "repo_path": Path("/tmp/widget"),
        "worktree": Path("/tmp/widget-wt"),
        "mode": runtime.WORKTREE_LABEL,
    }


class PlanWriteGuardTests(unittest.TestCase):
    """Plan turns must not change tracked files or commit anything."""

    def test_plan_turn_tracked_change_needs_action_and_hides_proceed(self):
        harness = Harness(text="Plan ready.\n\nSTATUS: DONE", repo_ctx=worktree_ctx())
        with mock.patch.object(
            runner.workspace, "git", fake_git(status=" M src/app.py")
        ):
            harness.run(plan_only=True)

        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn(
            "🚧 Plan turn changed tracked files; review before implementing.",
            harness.published,
        )
        # The plan was rejected, so no "Ready to implement?" link may appear.
        self.assertNotIn("Ready to implement?", harness.published)
        self.assertEqual(harness.latest_report()["status"], "NEEDS_INPUT")
        harness.commit_run.assert_not_called()

    def test_plan_turn_new_commit_needs_action(self):
        harness = Harness(text="Plan.\n\nSTATUS: DONE", repo_ctx=worktree_ctx())
        with mock.patch.object(
            runner.workspace, "git", fake_git(heads=("before", "after"))
        ):
            harness.run(plan_only=True)

        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn("🚧 Plan turn changed tracked files", harness.published)
        self.assertNotIn("Ready to implement?", harness.published)

    def test_clean_plan_turn_is_unchanged(self):
        harness = Harness(text="Plan.\n\nSTATUS: NEEDS_INPUT", repo_ctx=worktree_ctx())
        with mock.patch.object(runner.workspace, "git", fake_git()):
            harness.run(plan_only=True)

        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertNotIn("🚧 Plan turn changed tracked files", harness.published)
        self.assertIn("Ready to implement?", harness.published)
        self.assertEqual(harness.latest_report()["status"], "NEEDS_INPUT")

    def test_scratch_plan_turn_never_commits(self):
        harness = Harness(text="Plan.\n\nSTATUS: NEEDS_INPUT", repo_ctx=None)
        with mock.patch.object(runner.workspace, "git", fake_git()):
            harness.run(plan_only=True)

        harness.commit_run.assert_not_called()
        self.assertNotIn("🚧 Plan turn changed tracked files", harness.published)


class ProtectedBranchGuardTests(unittest.TestCase):
    def test_protected_live_branch_needs_action(self):
        harness = Harness(
            text="Done.\n\nSTATUS: DONE",
            repo_ctx=worktree_ctx("main"),
            commits_ahead=0,
        )
        with mock.patch.object(runner.workspace, "git", fake_git("main")):
            harness.run()

        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn(
            "🚧 Worktree is on protected branch `main`; refusing to publish.",
            harness.published,
        )
        self.assertEqual(harness.latest_report()["status"], "NEEDS_INPUT")

    def test_multi_repo_protected_live_branch_needs_action(self):
        multi = {
            "name": "workdir",
            "branch": "main",
            "base_ref": "origin/main",
            "multi_repo": True,
            "repos": [
                {"name": "a", "branch": "main", "worktree": Path("/tmp/a"), "base_ref": "origin/main"},
                {"name": "b", "branch": "main", "worktree": Path("/tmp/b"), "base_ref": "origin/main"},
            ],
        }
        harness = Harness(
            text="Done.\n\nSTATUS: DONE", repo_ctx=multi, commits_ahead=0
        )
        with mock.patch.object(runner.workspace, "git", fake_git("main")):
            harness.run()

        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn("protected branch `main`", harness.published)


class NeverPushedDoneTests(unittest.TestCase):
    def test_granted_gh_with_commits_and_no_pr_needs_action(self):
        harness = Harness(
            text="Done.\n\nSTATUS: DONE",
            repo_ctx=worktree_ctx(),
            commits_ahead=2,
            granted=("gh",),
        )
        with mock.patch.object(runner.workspace, "git", fake_git()):
            harness.run()

        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn(
            "🚧 Not finished yet: 2 commit(s) not pushed and no PR; push and open the PR.",
            harness.published,
        )
        self.assertEqual(harness.latest_report()["status"], "NEEDS_INPUT")

    def test_auto_gh_request_still_fires_first(self):
        harness = Harness(
            text="Done.\n\nSTATUS: DONE",
            repo_ctx=worktree_ctx(),
            commits_ahead=2,
        )
        with mock.patch.object(runner.workspace, "git", fake_git()):
            harness.run()

        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn("🔐 Access requested:", harness.published)
        self.assertNotIn("commit(s) not pushed and no PR", harness.published)

    def test_known_unpushed_count_keeps_the_existing_gate(self):
        harness = Harness(
            text="Done.\n\nSTATUS: DONE",
            repo_ctx=worktree_ctx(),
            commits_ahead=1,
            granted=("gh",),
        )
        with mock.patch.object(runner.workspace, "git", fake_git()), mock.patch.object(
            runner.workspace, "unpushed_commits", return_value=3
        ):
            harness.run()

        self.assertEqual(harness.final_bucket, runtime.BUCKET_NEEDS_ACTION)
        self.assertIn("3 unpushed commit(s); push before finishing", harness.published)
        self.assertNotIn("commit(s) not pushed and no PR", harness.published)


class MergeFollowupTests(unittest.TestCase):
    def _followups(self, harness: Harness) -> list[list]:
        return harness.board.checklists[FOLLOWUPS_LIST_NAME]

    def test_agent_merge_item_is_checked_and_canonical_added(self):
        harness = Harness(
            text="Opened the PR.\n\nSTATUS: DONE",
            links=(pr_link(),),
            checklists={FOLLOWUPS_LIST_NAME: [("Merge the PR", False)]},
        ).run()

        followups = self._followups(harness)
        self.assertIn(["Merge the PR", True], followups)
        self.assertIn(["Merge PR #42", False], followups)
        self.assertEqual(harness.latest_report()["followups"], ["Merge PR #42"])
        self.assertIn("⏸️ Card stays in Need Action", harness.published)
        self.assertIn("- Merge PR #42", harness.published)

    def test_number_is_derived_from_the_pr_url(self):
        # pr_link() intentionally has a URL but no `number` key.
        result = Harness(
            text="Opened the PR.\n\nSTATUS: DONE",
            links=(pr_link(),),
            checklists={FOLLOWUPS_LIST_NAME: [("Merge the PR", False)]},
        ).run()

        self.assertIn(["Merge PR #42", False], self._followups(result))

    def test_unparseable_link_leaves_the_agent_item_untouched(self):
        link = {"url": "https://example.test/not-a-pr", "state": "open", "source": "gh"}
        result = Harness(
            text="Done.\n\nSTATUS: DONE",
            links=(link,),
            checklists={FOLLOWUPS_LIST_NAME: [("Merge the PR", False)]},
        ).run()

        self.assertEqual(self._followups(result), [["Merge the PR", False]])
        self.assertEqual(result.board.checklist_calls, [])

    def test_merged_pr_checks_the_canonical_item(self):
        merged = {**pr_link(), "state": "merged"}
        harness = Harness(
            text="Done.\n\nSTATUS: DONE",
            links=(merged,),
            checklists={FOLLOWUPS_LIST_NAME: [("Merge the PR", False)]},
        ).run()

        followups = self._followups(harness)
        self.assertIn(["Merge the PR", True], followups)
        self.assertIn(["Merge PR #42", True], followups)
        self.assertEqual(harness.latest_report()["followups"], [])
        self.assertEqual(harness.final_bucket, runtime.BUCKET_PENDING)
        self.assertNotIn("⏸️ Card stays in Need Action", harness.published)

    def test_agent_merge_item_is_untouched_without_a_link(self):
        harness = Harness(
            text="Done.\n\nSTATUS: DONE",
            checklists={FOLLOWUPS_LIST_NAME: [("Merge the PR", False)]},
        ).run()

        self.assertEqual(self._followups(harness), [["Merge the PR", False]])
        self.assertEqual(harness.board.checklist_calls, [])
        self.assertIn("⏸️ Card stays in Need Action", harness.published)
        self.assertIn("- Merge the PR", harness.published)


if __name__ == "__main__":
    unittest.main()
