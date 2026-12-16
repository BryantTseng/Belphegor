"""User-interrupt behavior for the run loop: reply, journal, routing, steering.

Covers interrupt-with-message (``steer``) and a plain ``stop`` at the routing,
prompt-assembly, ``handle`` and ``run_task`` levels. The board and the agent
provider are faked; prompt assembly stays real so the steering block is the one
the agent actually receives.
"""

from __future__ import annotations

import contextlib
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

from providers import AgentResult, Comment, Label, Task  # noqa: E402

from belphegor import prompt_build, routing, runner, runtime, session_rotation  # noqa: E402
from belphegor.agent_output import StatusQuality  # noqa: E402

STEER_REPLY = "⏹ Interrupted by user. Continuing with your message."
STOP_REPLY = "⏹ Interrupted by user."


def steer_entry(comment_id: str, text: str) -> dict:
    return {"comment_id": comment_id, "text": text}


def session_task(*labels: str) -> Task:
    return Task(
        id="t1",
        title="Test card",
        labels=[Label(id=str(i), title=t) for i, t in enumerate(labels)],
    )


class SteeredPromptTests(unittest.TestCase):
    def test_resume_prompt_starts_with_the_steering_block(self):
        task = session_task()
        prompt = prompt_build.build_task_prompt(
            task, ["older note"], resume=True, steer=["stop the deploy"]
        )

        self.assertTrue(prompt.startswith(prompt_build.STEER_HEADER))
        self.assertIn("- stop the deploy", prompt)
        self.assertIn(prompt_build.STEER_FOOTER, prompt)
        self.assertIn("older note", prompt)
        self.assertEqual(prompt.count("stop the deploy"), 1)

    def test_resume_prompt_with_steer_and_no_pending_comments(self):
        prompt = prompt_build.build_task_prompt(session_task(), [], resume=True, steer=["go on"])

        self.assertTrue(prompt.startswith(prompt_build.STEER_HEADER))
        self.assertNotIn("Comments from the user", prompt)

    def test_new_session_prompt_keeps_header_then_steer_then_comments(self):
        task = session_task()
        prompt = prompt_build.build_task_prompt(
            task, ["older note"], steer=["multiline one\nmultiline two"]
        )

        self.assertTrue(prompt.startswith("# Test card"))
        self.assertIn(prompt_build.STEER_HEADER, prompt)
        self.assertIn("- multiline one\n- multiline two", prompt)
        self.assertLess(prompt.index(prompt_build.STEER_HEADER), prompt.index("older note"))

    def test_no_steer_prompt_is_unchanged(self):
        task = session_task()

        self.assertEqual(
            prompt_build.build_task_prompt(task, ["note"], resume=True),
            prompt_build.build_task_prompt(task, ["note"], resume=True, steer=[]),
        )
        self.assertEqual(
            prompt_build.build_task_prompt(task, ["note"]),
            prompt_build.build_task_prompt(task, ["note"], steer=None),
        )


class InterruptRoutingTests(unittest.TestCase):
    def test_steer_keeps_the_card_where_it_is(self):
        decision = routing.decide_target_column(
            routing.RunSignals(status="NEEDS_INPUT", cancel_reason="steer")
        )

        self.assertEqual(decision.column, routing.COLUMN_UNCHANGED)
        self.assertIn("interrupted by user", decision.reason)

    def test_plain_stop_routes_to_need_action_with_a_note(self):
        decision = routing.decide_target_column(
            routing.RunSignals(status="NEEDS_INPUT", cancel_reason="stop")
        )

        self.assertEqual(decision.column, routing.COLUMN_NEED_ACTION)
        self.assertIn("stopped by user", decision.reason)

    def test_cancel_outranks_provider_error(self):
        decision = routing.decide_target_column(
            routing.RunSignals(
                status="NEEDS_INPUT", provider_error=True, cancel_reason="steer"
            )
        )

        self.assertEqual(decision.column, routing.COLUMN_UNCHANGED)

    def test_clean_done_is_still_pending(self):
        decision = routing.decide_target_column(
            routing.RunSignals(
                status="DONE",
                status_quality=StatusQuality.OK,
                raw_status="DONE",
            )
        )

        self.assertEqual(decision.column, routing.COLUMN_PENDING)


class FakeBoard:
    """Minimal BoardProvider surface used by ``run_task``."""

    name = "fake-board"

    def __init__(self, bot_comments: tuple[Comment, ...] = ()) -> None:
        self.published: list[tuple[str, str, str]] = []
        self.comments: list[str] = []
        self.bot_comments = list(bot_comments)
        self.bot_comment_ids = {c.id for c in self.bot_comments}
        self.labels: list[str] = []
        self.session_attachments: list[tuple[str, str, str]] = []
        self.cleared_sessions: list[tuple[str, str | None]] = []

    def get_comments(self, task_id: str) -> list[Comment]:
        return list(self.bot_comments)

    def is_from_bot(self, comment: Comment) -> bool:
        return getattr(comment, "id", None) in self.bot_comment_ids

    def open_checklist_items(self, task_id: str, exclude_lists=None) -> list[str]:
        return []

    def complete_checklists(self, task_id: str, list_names=None) -> int:
        return 0

    def sync_checklist(self, task_id: str, name: str, items) -> None:
        return None

    def sync_attachments_in(self, task_id: str, dest_dir: Path, max_bytes: int = 0) -> list:
        return []

    def remove_labels(self, task: Task, predicate) -> None:
        return None

    def add_label(self, task_id: str, title: str, color: str = "") -> None:
        self.labels.append(title)

    def attach_session_label(
        self, task_id, session_id, prefix, color, provider="opencode"
    ) -> None:
        self.session_attachments.append((task_id, session_id, provider))

    def clear_session_label(self, task_id, provider=None) -> None:
        self.cleared_sessions.append((task_id, provider))

    def edit_comment(self, *args, **kwargs) -> None:
        return None

    def get_task(self, task_id: str) -> Task:
        return Task(id=task_id, title="Test card")

    def publish(self, task_id: str, comment_id: str, text: str) -> None:
        self.published.append((task_id, comment_id, text))

    def post_comment(self, task_id: str, text: str) -> None:
        self.comments.append(text)


class FakeAgent:
    name = "test-agent"

    def __init__(
        self,
        text: str,
        *,
        is_error: bool = False,
        raises: Exception | None = None,
        on_run=None,
        context_tokens: int | None = None,
    ):
        self.text = text
        self.is_error = is_error
        self.raises = raises
        self.on_run = on_run
        self.context_tokens = context_tokens
        self.context_queries: list[tuple[str, object, object]] = []
        self.prompts: list[str] = []

    def agent_workdir(self, cwd: Path) -> Path:
        return cwd

    def last_context_tokens(self, session_id, log_dir=None, task_id=None) -> int | None:
        self.context_queries.append((session_id, log_dir, task_id))
        return self.context_tokens

    def run_task(self, **kwargs) -> AgentResult:
        self.prompts.append(kwargs.get("prompt", ""))
        if self.on_run is not None:
            self.on_run()
        if self.raises is not None:
            raise self.raises
        return AgentResult(
            text=self.text, session_id="sess-1", is_error=self.is_error, model=None
        )

    def extract_skills_used(self, *args, **kwargs) -> list[str]:
        return []


class RunTaskHarness:
    """Runs ``run_task`` with the board, provider and side effects patched."""

    def __init__(
        self,
        *,
        text: str = "All work is done.\n\nSTATUS: DONE",
        is_error: bool = False,
        raises: Exception | None = None,
        cancel_reason: str = "",
        cancel_before: str = "",
        cancel_after_routing: str = "",
        consume_steer: list[dict] | None = None,
        new_session: bool = False,
        session_id: str | None = "sess-1",
        resume: bool | None = None,
        context_tokens: int | None = None,
        rotate_tokens: int = 0,
        state_root: Path | None = None,
    ) -> None:
        self.text = text
        self.is_error = is_error
        self.raises = raises
        self.cancel_reason = cancel_reason
        self.cancel_before = cancel_before
        self.consume_steer = consume_steer
        self.new_session = new_session
        self.session_id = session_id
        self.resume = (not new_session) if resume is None else resume
        self.rotate_tokens = rotate_tokens
        self.state_root = state_root
        self.board = FakeBoard()
        # A cancel "landing mid-run" only becomes visible once the provider has
        # been entered; `cancel_before` models one that is already pending when
        # the turn starts.
        self.cancel_state: dict[str, str] = {"reason": cancel_before} if cancel_before else {}
        self.agent = FakeAgent(
            text,
            is_error=is_error,
            raises=raises,
            on_run=self._cancel_mid_run,
            context_tokens=context_tokens,
        )
        self.cancel_after_routing = cancel_after_routing
        self.move = mock.Mock(return_value=True)
        if cancel_after_routing:
            # Models a stop landing after the run's last cancellation check,
            # while it is routing/publishing its normal result.
            def move(task, bucket):
                if bucket == runtime.BUCKET_PENDING:
                    self.cancel_state["reason"] = cancel_after_routing
                return True

            self.move.side_effect = move
        self.notify = mock.Mock()
        self.finish_run = mock.Mock(return_value=True)
        self.journal_events: list[tuple[str, dict]] = []
        self.is_cancelled = mock.Mock(side_effect=lambda *a: bool(self.cancel_state))
        self.reason_of = mock.Mock(side_effect=lambda *a: self.cancel_state.get("reason"))
        self.clear_cancel = mock.Mock(side_effect=lambda *a: self.cancel_state.clear())
        self.take_steer = mock.Mock()
        self.cancel_queued = mock.Mock(return_value=False)

    def _cancel_mid_run(self) -> None:
        if self.cancel_reason:
            self.cancel_state["reason"] = self.cancel_reason

    def _record_event(self, run_id: str, event_type: str, **fields) -> bool:
        self.journal_events.append((event_type, fields))
        return True

    def run(self) -> "RunTaskHarness":
        task = Task(id="t1", title="Test card")
        with contextlib.ExitStack() as stack:
            tmp = stack.enter_context(tempfile.TemporaryDirectory())
            workspace_dir = Path(tmp) / "workspace"
            workspace_dir.mkdir()
            stack.enter_context(mock.patch.object(runtime, "BOARD", self.board))
            stack.enter_context(mock.patch.object(runtime, "AGENT", self.agent))
            stack.enter_context(
                mock.patch.object(
                    runtime,
                    "STATE_ROOT",
                    self.state_root or (Path(tmp) / "state"),
                    create=True,
                )
            )
            stack.enter_context(
                mock.patch.object(
                    runtime,
                    "CONTEXT_ROTATE_TOKENS",
                    self.rotate_tokens,
                    create=True,
                )
            )
            stack.enter_context(
                mock.patch.object(runtime, "RUN_SLOTS", SimpleNamespace(release=mock.Mock()))
            )
            stack.enter_context(mock.patch.object(runtime, "REPORTS_DIR", Path(tmp) / "reports"))
            stack.enter_context(mock.patch.object(runner.kanban, "move_to", self.move))
            stack.enter_context(mock.patch.object(runner.notifications, "notify", self.notify))
            stack.enter_context(
                mock.patch.object(
                    runner.workspace,
                    "ensure_task_workspace",
                    return_value=(workspace_dir, None),
                )
            )
            stack.enter_context(mock.patch.object(runner.workspace, "_ensure_git_exclude", lambda *a: None))
            stack.enter_context(mock.patch.object(runner.workspace, "commit_run", return_value=""))
            stack.enter_context(
                mock.patch.object(runner.approvals, "credentials_for", return_value=({}, []))
            )
            stack.enter_context(mock.patch.object(runner.prompt_build, "system_prompt", return_value=""))
            stack.enter_context(mock.patch.object(runner, "save_report"))
            stack.enter_context(mock.patch.object(runner, "report_link", return_value=""))
            stack.enter_context(
                mock.patch.object(
                    runner.pr_links, "collect_pr_links", return_value=([], [])
                )
            )
            stack.enter_context(
                mock.patch.object(runner.pr_links, "save_pr_link_state", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(runner, "load_access_tools", return_value={})
            )
            stack.enter_context(mock.patch.object(runner.run_events, "start_run", return_value="run-1"))
            stack.enter_context(
                mock.patch.object(runner.run_events, "append", side_effect=self._record_event)
            )
            stack.enter_context(
                mock.patch.object(runner.run_events, "finish_run", self.finish_run)
            )
            stack.enter_context(
                mock.patch.object(runtime, "is_cancelled", self.is_cancelled, create=True)
            )
            stack.enter_context(
                mock.patch.object(runtime, "cancel_reason", self.reason_of, create=True)
            )
            stack.enter_context(
                mock.patch.object(runtime, "clear_cancel", self.clear_cancel, create=True)
            )
            stack.enter_context(
                mock.patch.object(runtime, "take_steer", self.take_steer, create=True)
            )
            stack.enter_context(
                mock.patch.object(runner.jobs, "cancel_queued", self.cancel_queued)
            )
            runner.run_task(
                task,
                "t1",
                self.session_id,
                self.new_session,
                "test prompt",
                self.resume,
                [],
                Comment(id="c1", body_text=""),
                run_kind="follow-up",
                consume_steer=self.consume_steer,
            )
        return self

    @property
    def published(self) -> str:
        return self.board.published[-1][2]

    @property
    def finished_status(self) -> str:
        return self.finish_run.call_args.args[1]


class RunTaskInterruptTests(unittest.TestCase):
    def test_steer_cancel_publishes_the_exact_reply_and_journals_it(self):
        result = RunTaskHarness(cancel_reason="steer").run()

        self.assertEqual(result.published, STEER_REPLY)
        self.assertEqual(len(result.board.published), 1)
        self.assertIn(("run.interrupt", {"reason": "steer"}), result.journal_events)
        # Interrupt-with-message never routes the card: the only move is the
        # early "now running" move into Doing.
        self.assertEqual(
            [call.args[1] for call in result.move.call_args_list],
            [runtime.BUCKET_DOING],
        )
        result.notify.assert_not_called()
        result.clear_cancel.assert_called_once_with("t1")

    def test_steer_cancel_is_not_a_failure(self):
        result = RunTaskHarness(cancel_reason="steer", is_error=True).run()

        self.assertEqual(result.published, STEER_REPLY)
        self.assertEqual(result.finished_status, "NEEDS_INPUT")
        self.assertNotIn("⚠️", result.published)

    def test_steer_cancel_overrides_the_generic_error_reply(self):
        with self.assertLogs("bridge", level="ERROR"):
            result = RunTaskHarness(
                cancel_reason="steer", raises=RuntimeError("provider died")
            ).run()

        self.assertEqual(result.published, STEER_REPLY)
        self.assertEqual(result.finished_status, "NEEDS_INPUT")

    def test_plain_stop_routes_to_need_action_with_a_note(self):
        result = RunTaskHarness(cancel_reason="stop").run()

        self.assertEqual(result.published, STOP_REPLY)
        self.assertEqual(result.move.call_args.args[1], runtime.BUCKET_NEEDS_ACTION)
        self.assertTrue(
            any("Stopped by user" in text for text in result.board.comments),
            result.board.comments,
        )
        self.assertIn(("run.interrupt", {"reason": "stop"}), result.journal_events)
        result.clear_cancel.assert_called_once_with("t1")

    def test_uncancelled_run_behaves_as_before(self):
        result = RunTaskHarness().run()

        self.assertIn("All work is done.", result.published)
        self.assertNotIn("Interrupted by user", result.published)
        self.assertFalse(any(t == "run.interrupt" for t, _ in result.journal_events))
        self.assertEqual(result.move.call_args.args[1], runtime.BUCKET_PENDING)
        self.assertEqual(result.finished_status, "DONE")

    def test_steering_text_is_drained_after_the_provider_accepts_the_prompt(self):
        item = steer_entry("c9", "keep going")
        result = RunTaskHarness(consume_steer=[item]).run()

        result.take_steer.assert_called_once_with("t1", [item])
        self.assertEqual(len(result.agent.prompts), 1)
        # The reply-contract recap is appended after the receipt on every run.
        self.assertTrue(
            result.agent.prompts[0].startswith("test prompt\n\nReply contract recap:")
        )

    def test_runs_without_steering_do_not_touch_the_inbox(self):
        result = RunTaskHarness().run()

        result.take_steer.assert_not_called()

    # ------------------------------------------------ pre-provider cancellation

    def test_stop_before_the_provider_call_never_starts_it(self):
        result = RunTaskHarness(cancel_before="stop").run()

        self.assertEqual(result.agent.prompts, [])
        self.assertEqual(result.published, STOP_REPLY)
        self.assertEqual(result.finished_status, "NEEDS_INPUT")
        self.assertEqual(result.move.call_args.args[1], runtime.BUCKET_NEEDS_ACTION)
        self.assertIn(("run.interrupt", {"reason": "stop"}), result.journal_events)
        result.clear_cancel.assert_called_once_with("t1")

    def test_stop_observed_mid_setup_drops_the_queued_follow_up(self):
        result = RunTaskHarness(cancel_before="stop").run()

        # A stop cancels everything: no forced rerun and no steering text may
        # survive it, or the card would come back to life in Doing.
        result.take_steer.assert_called_once_with("t1")
        result.cancel_queued.assert_called_once_with("t1")

    def test_stale_steer_flag_does_not_abort_the_turn_that_delivers_it(self):
        item = steer_entry("c9", "ship it")
        result = RunTaskHarness(cancel_before="steer", consume_steer=[item]).run()

        self.assertEqual(len(result.agent.prompts), 1)
        self.assertIn("Reply contract recap:", result.agent.prompts[0])
        self.assertIn("All work is done.", result.published)
        self.assertFalse(any(t == "run.interrupt" for t, _ in result.journal_events))
        result.take_steer.assert_called_once_with("t1", [item])

    def test_cancel_after_routing_does_not_survive_the_turn(self):
        result = RunTaskHarness(cancel_after_routing="stop").run()

        # The turn itself routed normally, so it must not look interrupted...
        self.assertIn("All work is done.", result.published)
        self.assertFalse(any(t == "run.interrupt" for t, _ in result.journal_events))
        # ...and the late flag must not abort the user's next comment turn.
        result.clear_cancel.assert_called_with("t1")
        self.assertEqual(result.cancel_state, {})

    def test_provider_failure_keeps_the_steering_text_queued(self):
        item = steer_entry("c9", "ship it")
        with self.assertLogs("bridge", level="ERROR"):
            result = RunTaskHarness(
                consume_steer=[item], raises=RuntimeError("provider died")
            ).run()

        # The provider never accepted the prompt, so the text must stay queued
        # for the next turn instead of being dropped.
        result.take_steer.assert_not_called()
        self.assertIn("Bridge error", result.published)


class SessionRotationTests(unittest.TestCase):
    """Automatic rotation after a completed turn exceeds the context budget."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _load(self, task_id: str = "t1"):
        with mock.patch.object(runtime, "STATE_ROOT", self.root, create=True):
            return session_rotation.load_handoff(task_id)

    def _record(self, **kwargs) -> None:
        with mock.patch.object(runtime, "STATE_ROOT", self.root, create=True):
            session_rotation.record_handoff("t1", **kwargs)

    def test_over_threshold_records_handoff_and_clears_session_label(self):
        result = RunTaskHarness(
            rotate_tokens=100,
            context_tokens=150,
            state_root=self.root,
        ).run()

        handoff = self._load()
        self.assertIsInstance(handoff, dict)
        self.assertEqual(handoff["old_session_id"], "sess-1")
        self.assertEqual(handoff["context_tokens"], 150)
        self.assertEqual(handoff["provider"], "test-agent")
        self.assertEqual(result.board.cleared_sessions, [("t1", "test-agent")])
        self.assertIn(
            (
                "session.rotated",
                {
                    "old_session_id": "sess-1",
                    "context_tokens": 150,
                    "provider": "test-agent",
                },
            ),
            result.journal_events,
        )
        self.assertEqual(result.finished_status, "DONE")

    def test_zero_rotation_threshold_disables_rotation(self):
        result = RunTaskHarness(
            rotate_tokens=0,
            context_tokens=999999,
            state_root=self.root,
        ).run()

        self.assertIsNone(self._load())
        self.assertEqual(result.board.cleared_sessions, [])
        self.assertEqual(result.agent.context_queries, [])
        self.assertFalse(any(t == "session.rotated" for t, _ in result.journal_events))

    def test_below_threshold_does_not_rotate(self):
        result = RunTaskHarness(
            rotate_tokens=100,
            context_tokens=50,
            state_root=self.root,
        ).run()

        self.assertIsNone(self._load())
        self.assertEqual(result.board.cleared_sessions, [])
        self.assertEqual(len(result.agent.context_queries), 1)
        self.assertFalse(any(t == "session.rotated" for t, _ in result.journal_events))

    def test_unavailable_context_size_does_not_rotate(self):
        result = RunTaskHarness(
            rotate_tokens=100,
            context_tokens=None,
            state_root=self.root,
        ).run()

        self.assertIsNone(self._load())
        self.assertEqual(result.board.cleared_sessions, [])
        self.assertFalse(any(t == "session.rotated" for t, _ in result.journal_events))

    def test_handoff_is_cleared_after_new_session_is_attached(self):
        self._record(
            provider="test-agent", old_session_id="old-sess", context_tokens=200
        )
        result = RunTaskHarness(
            new_session=True, session_id=None, state_root=self.root
        ).run()

        self.assertIsNone(self._load())
        self.assertEqual(
            result.board.session_attachments, [("t1", "sess-1", "test-agent")]
        )

    def test_failed_new_session_start_preserves_the_handoff(self):
        self._record(
            provider="test-agent", old_session_id="old-sess", context_tokens=200
        )
        with self.assertLogs("bridge", level="ERROR"):
            result = RunTaskHarness(
                new_session=True,
                session_id=None,
                raises=RuntimeError("provider died"),
                state_root=self.root,
            ).run()

        handoff = self._load()
        self.assertIsInstance(handoff, dict)
        self.assertEqual(handoff["old_session_id"], "old-sess")
        self.assertEqual(result.board.session_attachments, [])
        self.assertEqual(result.board.cleared_sessions, [])


class FakeHandleBoard:
    """Board surface used by ``handle`` only."""

    name = "fake-board"

    def __init__(self, task: Task, comments: list[Comment]) -> None:
        self.task = task
        self.comments_log = list(comments)
        self.posted: list[str] = []
        self.published: list[tuple[str, str, str]] = []

    def get_task(self, task_id: str) -> Task:
        return self.task

    def get_comments(self, task_id: str) -> list[Comment]:
        return list(self.comments_log)

    def is_from_bot(self, comment: Comment) -> bool:
        return getattr(comment, "id", "").startswith("bot")

    def current_bucket(self, task: Task) -> str:
        return "doing"

    def post_comment(self, task_id: str, text: str) -> Comment:
        self.posted.append(text)
        return Comment(id="ph1", body_text=text)

    def publish(self, task_id: str, comment_id: str, text: str) -> None:
        self.published.append((task_id, comment_id, text))

    def remove_labels(self, task: Task, predicate) -> None:
        return None

    def add_label(self, task_id: str, title: str, color: str = "") -> None:
        return None


class HandleSteerTests(unittest.TestCase):
    """``handle`` must deliver steering text once, as a resume turn."""

    def _run_handle(
        self,
        *,
        comments: list[Comment],
        peek: list[dict],
        with_session: bool = True,
        late_steer: dict | None = None,
    ) -> tuple[dict, mock.Mock, mock.Mock]:
        labels = [runtime.TRIGGER_LABEL] + (["session:sess-1"] if with_session else [])
        task = session_task(*labels)
        board = FakeHandleBoard(task, comments)
        run_calls: list[dict] = []
        # The first read happens before the run slot is held; anything a user
        # posts while this turn waits (late_steer) only shows up afterwards.
        reads = {"n": 0}

        def get_comments(_task_id: str) -> list[Comment]:
            reads["n"] += 1
            if reads["n"] == 1 or late_steer is None:
                return list(comments)
            return list(comments) + [
                Comment(id=late_steer["comment_id"], body_text=late_steer["text"])
            ]

        board.get_comments = get_comments

        peeks = {"n": 0}

        def peek_steer(_task_id: str) -> list[dict]:
            peeks["n"] += 1
            if peeks["n"] == 1 or late_steer is None:
                return list(peek)
            return [*peek, late_steer]

        def fake_run_task(task, task_id, session_id, new_session, prompt, resume, *a, **kw):
            run_calls.append(
                {
                    "session_id": session_id,
                    "new_session": new_session,
                    "prompt": prompt,
                    "resume": resume,
                    "consume_steer": kw.get("consume_steer"),
                }
            )

        real_build = prompt_build.build_task_prompt
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(runtime, "BOARD", board))
            stack.enter_context(
                mock.patch.object(runtime, "AGENT", SimpleNamespace(name="test-agent"))
            )
            stack.enter_context(mock.patch.object(runner, "needs_intake", return_value=False))
            stack.enter_context(mock.patch.object(runner, "is_plan_first", return_value=False))
            stack.enter_context(
                mock.patch.object(runner.jobs, "acquire_slot", return_value=Comment(id="ph1", body_text=""))
            )
            stack.enter_context(mock.patch.object(runner.jobs, "finish_job"))
            stack.enter_context(mock.patch.object(runner.kanban, "move_to"))
            stack.enter_context(mock.patch.object(runner, "run_task", side_effect=fake_run_task))
            stack.enter_context(
                mock.patch.object(runtime, "peek_steer", side_effect=peek_steer, create=True)
            )
            stack.enter_context(mock.patch.object(runtime, "take_steer", create=True))
            build = stack.enter_context(
                mock.patch.object(runner.prompt_build, "build_task_prompt", side_effect=real_build)
            )
            runner.handle("t1")

        self.assertTrue(run_calls, "handle did not start a run")
        return run_calls[0], build, board

    def test_steer_text_reaches_the_prompt_exactly_once(self):
        call, build, _board = self._run_handle(
            comments=[Comment(id="c9", body_text="ship the fix")],
            peek=[steer_entry("c9", "ship the fix")],
        )

        kwargs = build.call_args.kwargs
        self.assertEqual(kwargs["steer"], ["ship the fix"])
        self.assertEqual(build.call_args.args[1], [])
        self.assertTrue(kwargs["resume"])
        self.assertEqual(call["prompt"].count("ship the fix"), 1)
        self.assertEqual(call["prompt"].count("The user interrupted the previous turn"), 1)
        self.assertTrue(call["resume"])
        self.assertTrue(call["consume_steer"])

    def test_steer_without_a_comment_id_is_still_delivered_once(self):
        # The board did not report the created comment's id, so the same text
        # also shows up in `pending`; it must still be delivered exactly once.
        call, build, _board = self._run_handle(
            comments=[Comment(id="c9", body_text="ship the fix")],
            peek=[steer_entry("", "ship the fix")],
        )

        self.assertEqual(build.call_args.kwargs["steer"], ["ship the fix"])
        self.assertEqual(build.call_args.args[1], [])
        self.assertEqual(call["prompt"].count("ship the fix"), 1)
        self.assertTrue(call["resume"])

    def test_steer_without_an_id_keeps_unrelated_pending_comments(self):
        call, build, _board = self._run_handle(
            comments=[
                Comment(id="c8", body_text="older context"),
                Comment(id="c9", body_text="ship the fix"),
            ],
            peek=[steer_entry("", "ship the fix")],
        )

        self.assertEqual(build.call_args.args[1], ["older context"])
        self.assertEqual(call["prompt"].count("ship the fix"), 1)
        self.assertEqual(call["prompt"].count("older context"), 1)

    def test_missed_comment_scan_does_not_duplicate_a_queued_steer(self):
        # The steer was queued while this turn waited for a slot: it is not in
        # the prompt yet, so the "missed comments" catch-up must not absorb it
        # (the inbox item still delivers it on the next turn).
        call, _build, _board = self._run_handle(
            comments=[Comment(id="c7", body_text="older context")],
            peek=[],
            late_steer=steer_entry("c9", "ship it now"),
        )

        self.assertIn("older context", call["prompt"])
        self.assertEqual(call["prompt"].count("ship it now"), 0)
        self.assertIsNone(call["consume_steer"])

    def test_steer_forces_a_resume_turn_without_pending_comments(self):
        call, build, _board = self._run_handle(
            comments=[],
            peek=[steer_entry("c9", "keep going")],
        )

        self.assertFalse(call["new_session"])
        self.assertTrue(call["resume"])
        self.assertEqual(build.call_args.kwargs["steer"], ["keep going"])
        self.assertIn("keep going", call["prompt"])

    def test_steer_without_a_session_still_reaches_the_new_prompt(self):
        call, build, _board = self._run_handle(
            comments=[],
            peek=[steer_entry("c9", "start here")],
            with_session=False,
        )

        self.assertTrue(call["new_session"])
        self.assertFalse(call["resume"])
        self.assertTrue(call["prompt"].startswith("# Test card"))
        self.assertIn("start here", call["prompt"])
        self.assertEqual(build.call_args.kwargs["steer"], ["start here"])


if __name__ == "__main__":
    unittest.main()
