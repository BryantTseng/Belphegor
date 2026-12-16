"""Persistent session-rotation handoffs and their new-session prompt block."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

from belphegor import prompt_build, runtime, session_rotation  # noqa: E402
from providers import Task  # noqa: E402


class SessionRotationStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patch = mock.patch.object(runtime, "STATE_ROOT", self.root, create=True)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_record_load_clear_roundtrip_with_private_permissions(self):
        self.assertIsNone(session_rotation.load_handoff("t1"))

        session_rotation.record_handoff(
            "t1",
            provider="opencode",
            old_session_id="ses_old",
            context_tokens=160000,
        )

        handoff = session_rotation.load_handoff("t1")
        self.assertIsInstance(handoff, dict)
        self.assertEqual(handoff["provider"], "opencode")
        self.assertEqual(handoff["old_session_id"], "ses_old")
        self.assertEqual(handoff["context_tokens"], 160000)
        self.assertTrue(handoff["recorded_at"])

        handoff_dir = self.root / "handoffs"
        handoff_file = handoff_dir / "t1.json"
        self.assertEqual(stat.S_IMODE(handoff_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(handoff_dir.stat().st_mode), 0o700)

        session_rotation.clear_handoff("t1")
        self.assertIsNone(session_rotation.load_handoff("t1"))
        # Clearing an absent record is a quiet no-op.
        session_rotation.clear_handoff("t1")

    def test_invalid_task_id_is_a_noop(self):
        session_rotation.record_handoff("   ", old_session_id="x")
        self.assertIsNone(session_rotation.load_handoff("   "))
        session_rotation.clear_handoff("")

    def test_errors_never_raise(self):
        blocker = self.root / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        with mock.patch.object(runtime, "STATE_ROOT", blocker, create=True):
            with self.assertLogs("bridge.session_rotation", level="WARNING"):
                session_rotation.record_handoff("t1", old_session_id="s1")
            with self.assertLogs("bridge.session_rotation", level="WARNING"):
                self.assertIsNone(session_rotation.load_handoff("t1"))
            with self.assertLogs("bridge.session_rotation", level="WARNING"):
                session_rotation.clear_handoff("t1")


class HandoffPromptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.logs = self.root / "logs"
        self.logs.mkdir()
        patches = [
            mock.patch.object(runtime, "STATE_ROOT", self.root, create=True),
            mock.patch.object(runtime, "LOGS_DIR", self.logs, create=True),
            mock.patch.dict(
                runtime.ENV,
                {"BELPHEGOR_PROMPTS_FILE": str(self.root / "prompt-overrides.json")},
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def _task(self) -> Task:
        return Task(id="t1", title="Test card", description_text="Do the work")

    def test_new_session_prompt_includes_handoff_and_transcript_pointer(self):
        session_rotation.record_handoff(
            "t1",
            provider="opencode",
            old_session_id="ses_old",
            context_tokens=150000,
        )
        runs = [
            {
                "status": "DONE",
                "kind": "implement",
                "summary": "Finished previous work",
                "git_footer": "repo `demo` · branch `feat-x` · HEAD `abc123`",
            }
        ]
        prs = [{"url": "https://github.com/acme/demo/pull/7", "state": "open"}]
        with (
            mock.patch.object(prompt_build.run_events, "list_runs", return_value=runs),
            mock.patch.object(prompt_build.pr_links, "load_pr_links", return_value=prs),
        ):
            prompt = prompt_build.build_task_prompt(self._task(), ["hello from user"])

        self.assertIn("## Handoff from previous session", prompt)
        self.assertIn("context budget", prompt)
        self.assertIn("ses_old", prompt)
        self.assertIn("opencode", prompt)
        self.assertIn("150000", prompt)
        self.assertIn(str(self.logs / "ses_old.jsonl"), prompt)
        self.assertIn("search it selectively", prompt)
        self.assertIn("Finished previous work", prompt)
        self.assertIn("branch `feat-x`", prompt)
        self.assertIn("https://github.com/acme/demo/pull/7", prompt)
        self.assertIn("human conversation", prompt)
        self.assertIn("hello from user", prompt)
        self.assertLess(
            prompt.index("## Handoff from previous session"),
            prompt.index("Comments from the user"),
        )
        block = prompt[
            prompt.index("## Handoff from previous session") : prompt.index(
                "Comments from the user"
            )
        ].strip()
        self.assertLessEqual(len(block), 2000)

    def test_resumed_prompt_does_not_include_handoff(self):
        session_rotation.record_handoff(
            "t1",
            provider="opencode",
            old_session_id="ses_old",
            context_tokens=150000,
        )

        prompt = prompt_build.build_task_prompt(
            self._task(), ["new comment"], resume=True
        )

        self.assertNotIn("## Handoff from previous session", prompt)
        self.assertNotIn("ses_old", prompt)
        self.assertIn("new comment", prompt)

    def test_new_session_without_handoff_has_no_block(self):
        prompt = prompt_build.build_task_prompt(self._task(), ["hello"])

        self.assertNotIn("## Handoff from previous session", prompt)
        self.assertIn("# Test card", prompt)
        self.assertIn("hello", prompt)

    def test_handoff_block_is_capped_at_two_thousand_chars(self):
        session_rotation.record_handoff(
            "t1",
            provider="opencode",
            old_session_id="s" * 500,
            context_tokens=999999,
        )
        with (
            mock.patch.object(
                prompt_build.run_events,
                "list_runs",
                return_value=[
                    {
                        "status": "DONE",
                        "summary": "x" * 500,
                        "git_footer": "y" * 500,
                    }
                ],
            ),
            mock.patch.object(prompt_build.pr_links, "load_pr_links", return_value=[]),
        ):
            block = prompt_build.handoff_block(self._task())

        self.assertTrue(block.startswith("## Handoff from previous session"))
        self.assertLessEqual(len(block), 2000)


if __name__ == "__main__":
    unittest.main()
