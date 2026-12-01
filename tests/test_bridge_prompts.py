"""Bridge integration: prompt overrides, card extras, intake/auditor, preview."""

from __future__ import annotations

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

import bridge  # noqa: E402
import prompts  # noqa: E402
from providers import Label, Task  # noqa: E402


class PromptOverrideIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.prompts_file = self.root / "prompt-overrides.json"
        self.env_patch = mock.patch.dict(
            bridge.ENV, {"KB_PROMPTS_FILE": str(self.prompts_file)}
        )
        self.env_patch.start()
        self.no_tools = mock.patch.object(bridge, "load_access_tools", return_value={})
        self.no_tools.start()

    def tearDown(self):
        self.no_tools.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_system_prompt_uses_saved_override(self):
        prompts.save_override("system.identity", "IDENTITY FOR {{task_id}}", env=bridge.ENV)
        task = Task(id="17", title="T", labels=[Label(id="l1", title="direct")])
        text = bridge.system_prompt(task, [], self.root)
        self.assertIn("IDENTITY FOR 17", text)
        self.assertNotIn("through a headless bridge", text)

    def test_card_extra_appended_only_for_that_card(self):
        prompts.set_card_extra("17", "Focus only on the CLI.", env=bridge.ENV)
        one = Task(id="17", title="T", labels=[Label(id="l1", title="direct")])
        two = Task(id="18", title="T", labels=[Label(id="l1", title="direct")])
        p1 = bridge.system_prompt(one, [], self.root)
        p2 = bridge.system_prompt(two, [], self.root)
        self.assertIn("## Card-specific instructions", p1)
        self.assertIn("Focus only on the CLI.", p1)
        self.assertNotIn("Focus only on the CLI.", p2)
        self.assertNotIn("## Card-specific instructions", p2)

    def test_intake_heading_stays_unchanged_with_override(self):
        prompts.save_override(
            "intake.body", "CUSTOM INTAKE for {{agent}}: {{setup_link}}", env=bridge.ENV
        )
        task = Task(id="21", title="New", project_name="")
        with mock.patch.object(bridge, "AGENT", SimpleNamespace(name="agy"), create=True):
            text = bridge.intake_comment_text(task)
        self.assertTrue(text.startswith(f"### {bridge.INTAKE_HEAD}\n\n"))
        self.assertIn("CUSTOM INTAKE for agy: http", text)

    def test_auditor_prompt_override_is_used_by_helper(self):
        prompts.save_override("auditor.prompt", "AUDIT {{flags}}", env=bridge.ENV)
        text = prompts.get_text(
            "auditor.prompt", {"flags": ", ".join(bridge.FLAGS)}, env=bridge.ENV
        )
        self.assertEqual(text, "AUDIT dangerous, out-of-scope, secrets, incomplete")


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.prompts_file = self.root / "prompt-overrides.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_preview_returns_prompts_without_creating_dirs(self):
        task = Task(
            id="555",
            title="Preview card",
            description_text="Do a thing",
            labels=[Label(id="l1", title="direct"), Label(id="l2", title="scratch")],
        )
        board = mock.Mock()
        board.get_task.return_value = task
        board.get_comments.return_value = [
            SimpleNamespace(body_text="please add tests", author_username="user"),
        ]
        board.is_from_bot.return_value = False
        board.current_bucket.return_value = "doing"
        with (
            mock.patch.dict(bridge.ENV, {"KB_PROMPTS_FILE": str(self.prompts_file)}),
            mock.patch.object(bridge, "BOARD", board, create=True),
            mock.patch.object(bridge, "AGENT", SimpleNamespace(name="opencode"), create=True),
            mock.patch.object(bridge, "TASKS_ROOT", self.root),
            mock.patch.object(bridge, "discover_workdirs", return_value={}),
            mock.patch.object(bridge, "discover_repos", return_value={}),
            mock.patch.object(bridge, "load_access_tools", return_value={}),
        ):
            result = bridge.preview_prompts("555")

        self.assertIn("Preview card", result["task_prompt"])
        self.assertIn("please add tests", result["task_prompt"])
        self.assertIn("kanban card #555", result["system_prompt"])
        self.assertTrue(result["system_prompt"])
        self.assertEqual(result["provider"], "opencode")
        self.assertIn("<bridge_instructions>", result["wrapped_prompt"])
        self.assertEqual(result["card_id"], "555")
        self.assertIsNone(result["warning"])
        # The read-only preview must not create the task directory.
        self.assertFalse((self.root / "task-555-preview-card").exists())
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
