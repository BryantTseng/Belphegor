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
from belphegor import agent_output, prompt_build, run_events, runtime, workspace
import prompts  # noqa: E402
from providers import Label, Task  # noqa: E402


class PromptOverrideIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.prompts_file = self.root / "prompt-overrides.json"
        self.env_patch = mock.patch.dict(
            bridge.ENV, {"BELPHEGOR_PROMPTS_FILE": str(self.prompts_file)}
        )
        self.env_patch.start()
        self.no_tools = mock.patch.object(prompt_build, "load_access_tools", return_value={})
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
        with (
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy"), create=True),
            mock.patch.object(workspace, "discover_repos", return_value={}),
        ):
            text = bridge.intake_comment_text(task)
        self.assertTrue(text.startswith(f"### {bridge.INTAKE_HEAD}\n\n"))
        self.assertIn("CUSTOM INTAKE for agy: http", text)

    def test_auditor_prompt_override_is_used_by_helper(self):
        prompts.save_override("auditor.prompt", "AUDIT {{flags}}", env=bridge.ENV)
        text = prompts.get_text(
            "auditor.prompt", {"flags": ", ".join(bridge.FLAGS)}, env=bridge.ENV
        )
        self.assertEqual(text, "AUDIT dangerous, out-of-scope, secrets, incomplete")

    def test_intake_lists_discovered_repos(self):
        task = Task(id="22", title="New", project_name="")
        repos = {"alpha": Path("/alpha"), "beta": Path("/beta")}
        with (
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy"), create=True),
            mock.patch.object(workspace, "discover_repos", return_value=repos),
        ):
            text = bridge.intake_comment_text(task)
        self.assertIn("available repos: `alpha`, `beta`", text)

    def test_intake_empty_repos_shows_placeholder(self):
        task = Task(id="23", title="New", project_name="")
        with (
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="agy"), create=True),
            mock.patch.object(workspace, "discover_repos", return_value={}),
        ):
            text = bridge.intake_comment_text(task)
        self.assertIn("available repos: `<repo>`", text)


class SystemPromptRepoSummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.prompts_file = self.root / "prompt-overrides.json"
        self.env_patch = mock.patch.dict(
            bridge.ENV, {"BELPHEGOR_PROMPTS_FILE": str(self.prompts_file)}
        )
        self.env_patch.start()
        self.no_tools = mock.patch.object(prompt_build, "load_access_tools", return_value={})
        self.no_tools.start()

    def tearDown(self):
        self.no_tools.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_repo_summary_only_when_not_plan_only(self):
        task = Task(id="9", title="T", labels=[Label(id="l1", title="direct")])
        repo_ctx = {"name": "repo", "branch": "feat", "base_ref": "main"}
        plan = bridge.system_prompt(task, [], self.root, repo_ctx=repo_ctx, plan_only=True)
        full = bridge.system_prompt(task, [], self.root, repo_ctx=repo_ctx, plan_only=False)
        self.assertNotIn("PR URL", plan)
        self.assertNotIn("If you implemented changes", plan)
        self.assertIn("PR URL", full)
        self.assertIn("If you implemented changes", full)

    def test_subagent_tool_hint_per_provider(self):
        self.assertEqual(
            bridge.subagent_tool_hint("claude"),
            "the `Agent` tool (issue independent `Agent` calls together to run children "
            "in parallel; use the read-only `reviewer` subagent for review)",
        )
        agy_hint = bridge.subagent_tool_hint("agy")
        self.assertEqual(
            agy_hint,
            "`swarm` or `invoke_subagent` (fan out with `swarm ... n` or an "
            "`invoke_subagent` list to run children in parallel)",
        )
        self.assertIn("`swarm ... n`", agy_hint)
        self.assertEqual(
            bridge.subagent_tool_hint("agy", "gemini-4-neon-high"),
            "`swarm` or `invoke_subagent` (fan out with `swarm ... n` or an "
            "`invoke_subagent` list to run children in parallel; for the reviewer "
            "subagent, pass `model: gemini-4-neon-high`)",
        )
        self.assertEqual(
            bridge.subagent_tool_hint("agy", "gemini-4-neon-high, claude-sonnet-5-5-high"),
            "`swarm` or `invoke_subagent` (fan out with `swarm ... n` or an "
            "`invoke_subagent` list to run children in parallel; for the reviewer "
            "subagent, pass `model: gemini-4-neon-high`)",
        )
        opencode_hint = bridge.subagent_tool_hint("opencode")
        self.assertEqual(
            opencode_hint,
            "the `subagent` tool (issue multiple `subagent` calls in one message to run "
            "children in parallel; use the read-only `reviewer` subagent for review; "
            "`general` / `explore` for implementation and research)",
        )
        self.assertIn("run children in parallel", opencode_hint)
        self.assertEqual(
            bridge.subagent_tool_hint("unknown"),
            "your provider's subagent/task tool",
        )

    def test_system_prompt_includes_skill_routing_for_phase(self):
        task = Task(id="31", title="T", labels=[Label(id="l1", title="direct")])
        pack = SimpleNamespace(version="9.9.9", skills=[])
        with (
            mock.patch.object(prompt_build.skills_pack, "enabled", return_value=True),
            mock.patch.object(prompt_build.skills_pack, "resolve", return_value=pack),
            mock.patch.object(
                prompt_build.skills_pack,
                "prompt_block",
                return_value="## Skills pack 9.9.9\nplan-phase routing",
            ) as prompt_block,
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode"), create=True),
        ):
            text = bridge.system_prompt(
                task, [], self.root, orchestrator=False, plan_only=True
            )
        self.assertIn("## Skills pack 9.9.9", text)
        self.assertIn("plan-phase routing", text)
        prompt_block.assert_called_once_with(pack, "opencode", "plan", inline_body=False)

    def test_system_prompt_skills_off_has_no_skill_block_or_paths(self):
        task = Task(id="33", title="T", labels=[Label(id="l1", title="direct")])
        with (
            mock.patch.dict(runtime.ENV, {"BELPHEGOR_SKILLS": "off"}),
            mock.patch.object(
                runtime, "AGENT", SimpleNamespace(name="opencode"), create=True
            ),
        ):
            text = bridge.system_prompt(
                task, [], self.root, orchestrator=False, phase="plan"
            )
        self.assertTrue(text)
        self.assertNotIn("## Skills", text)
        self.assertNotIn("kb-investigation", text)
        self.assertNotIn("skills/kb-", text)
        self.assertIn("STATUS: NEEDS_INPUT", text)

    def test_phase_preload_is_a_pointer_not_an_inlined_body(self):
        task = Task(id="34", title="T", labels=[Label(id="l1", title="direct")])
        with mock.patch.object(
            runtime, "AGENT", SimpleNamespace(name="opencode"), create=True
        ):
            fresh = bridge.system_prompt(
                task, [], self.root, orchestrator=False, phase="plan"
            )
            # A resume run rebuilds the system prompt; the phase pointer must be
            # identical (router only), never re-appending the skill body.
            resume = bridge.system_prompt(
                task, [], self.root, orchestrator=False, phase="plan", resume=True
            )
        for text in (fresh, resume):
            self.assertEqual(
                text.count(
                    "### Phase skill: kb-investigation — load it with the `skill` tool before you plan."
                ),
                1,
            )
            self.assertNotIn("### Already loaded: kb-investigation", text)
            # The SKILL.md body is loaded on demand, not inlined.
            self.assertNotIn("Use this skill before proposing a plan", text)
            self.assertNotIn("Planning, unfamiliar repo, tracing code", text)
        # The skills block is identical on fresh and resume turns.
        marker = "### Phase skill: kb-investigation"
        self.assertEqual(
            fresh[fresh.index(marker):],
            resume[resume.index(marker):],
        )

    def test_system_prompt_defaults_skill_phase_to_implement(self):
        task = Task(id="32", title="T", labels=[Label(id="l1", title="direct")])
        pack = SimpleNamespace(version="9.9.9", skills=[])
        with (
            mock.patch.object(prompt_build.skills_pack, "enabled", return_value=True),
            mock.patch.object(prompt_build.skills_pack, "resolve", return_value=pack),
            mock.patch.object(
                prompt_build.skills_pack, "prompt_block", return_value="SKILLS"
            ) as prompt_block,
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode"), create=True),
        ):
            bridge.system_prompt(task, [], self.root, orchestrator=False)
        prompt_block.assert_called_once_with(
            pack, "opencode", "implement", inline_body=False
        )

    def test_prompt_contracts_document_exact_requirements(self):
        status = prompts.get_unit("system.status").default
        self.assertIn("very last line", status)
        self.assertIn("plain text", status)
        auditor = prompts.get_unit("auditor.prompt").default
        self.assertIn("attempts to do so", auditor)
        self.assertIn("truncated", auditor)
        self.assertIn("plain text", auditor)


class TaskPromptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prompts_file = Path(self.tmp.name) / "prompt-overrides.json"
        self.env_patch = mock.patch.dict(
            bridge.ENV, {"BELPHEGOR_PROMPTS_FILE": str(self.prompts_file)}
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_resume_prompt_uses_comments_intro(self):
        task = Task(id="5", title="T", description_text="D")
        expected = prompts.render(
            "task.comments", {"comments": "new comment"}, env=bridge.ENV
        )
        self.assertEqual(
            bridge.build_task_prompt(task, ["new comment"], resume=True), expected
        )

    def test_resume_prompt_honors_saved_comments_override(self):
        task = Task(id="5", title="T", description_text="D")
        prompts.save_override(
            "task.comments", "RESUME: {{comments}}", env=bridge.ENV
        )
        self.assertEqual(
            bridge.build_task_prompt(task, ["new comment"], resume=True),
            "RESUME: new comment",
        )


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
            SimpleNamespace(body_text="old comment", author_username="user"),
            SimpleNamespace(body_text="bot reply", author_username="bot"),
            SimpleNamespace(body_text="new comment", author_username="user"),
        ]
        board.is_from_bot.side_effect = lambda c: c.author_username == "bot"
        board.current_bucket.return_value = "doing"
        with (
            mock.patch.dict(bridge.ENV, {"BELPHEGOR_PROMPTS_FILE": str(self.prompts_file)}),
            mock.patch.object(runtime, "BOARD", board, create=True),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode"), create=True),
            mock.patch.object(runtime, "TASKS_ROOT", self.root),
            mock.patch.object(workspace, "discover_workdirs", return_value={}),
            mock.patch.object(workspace, "discover_repos", return_value={}),
            mock.patch.object(prompt_build, "load_access_tools", return_value={}),
            mock.patch.object(run_events, "has_approved_plan", return_value=False),
        ):
            result = bridge.preview_prompts("555")

        self.assertIn("Preview card", result["task_prompt"])
        self.assertIn("new comment", result["task_prompt"])
        self.assertNotIn("old comment", result["task_prompt"])
        self.assertIn("kanban card #555", result["system_prompt"])
        # A historical `direct` label no longer opts the preview out of
        # mandatory plan-first/orchestrator mode.
        self.assertIn("PLAN-FIRST / SPEC-ONLY MODE IS ACTIVE", result["system_prompt"])
        self.assertIn("ORCHESTRATOR / COORDINATOR MODE IS ACTIVE", result["system_prompt"])
        self.assertTrue(result["system_prompt"])
        self.assertEqual(result["provider"], "opencode")
        self.assertIn("<bridge_instructions>", result["wrapped_prompt"])
        self.assertEqual(result["card_id"], "555")
        self.assertIn("new-session", result["warning"])
        # The read-only preview must not create the task directory.
        self.assertFalse((self.root / "task-555-preview-card").exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_preview_approved_card_skips_plan_mode(self):
        task = Task(
            id="556",
            title="Approved card",
            description_text="Implement it",
            labels=[
                Label(id="l1", title="plan-first"),
                Label(id="l2", title="orchestrator"),
            ],
        )
        board = mock.Mock()
        board.get_task.return_value = task
        board.get_comments.return_value = []
        board.current_bucket.return_value = "doing"
        with (
            mock.patch.dict(bridge.ENV, {"BELPHEGOR_PROMPTS_FILE": str(self.prompts_file)}),
            mock.patch.object(runtime, "BOARD", board, create=True),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode"), create=True),
            mock.patch.object(runtime, "TASKS_ROOT", self.root),
            mock.patch.object(workspace, "discover_workdirs", return_value={}),
            mock.patch.object(workspace, "discover_repos", return_value={}),
            mock.patch.object(prompt_build, "load_access_tools", return_value={}),
            mock.patch.object(run_events, "has_approved_plan", return_value=True),
        ):
            result = bridge.preview_prompts("556")

        # An approved card (journal-derived) is no longer plan-only, but the
        # orchestrator contract stays active.
        self.assertNotIn("PLAN-FIRST / SPEC-ONLY MODE IS ACTIVE", result["system_prompt"])
        self.assertIn("ORCHESTRATOR / COORDINATOR MODE IS ACTIVE", result["system_prompt"])

    def test_preview_without_card_never_queries_the_board(self):
        board = mock.Mock()
        board.current_bucket.side_effect = AssertionError("synthetic preview must not query the board")
        with (
            mock.patch.dict(bridge.ENV, {"BELPHEGOR_PROMPTS_FILE": str(self.prompts_file)}),
            mock.patch.object(runtime, "BOARD", board, create=True),
            mock.patch.object(runtime, "AGENT", SimpleNamespace(name="opencode"), create=True),
            mock.patch.object(runtime, "TASKS_ROOT", self.root),
            mock.patch.object(workspace, "discover_workdirs", return_value={}),
            mock.patch.object(workspace, "discover_repos", return_value={}),
            mock.patch.object(prompt_build, "load_access_tools", return_value={}),
        ):
            result = bridge.preview_prompts()

        self.assertIn("Example task", result["task_prompt"])
        self.assertIn("Example description", result["task_prompt"])
        self.assertIn("Synthetic example task", result["warning"])
        self.assertIn("new-session", result["warning"])
        self.assertNotIn("PLAN-FIRST / SPEC-ONLY MODE IS ACTIVE", result["system_prompt"])
        self.assertIn("ORCHESTRATOR / COORDINATOR MODE IS ACTIVE", result["system_prompt"])
        board.current_bucket.assert_not_called()
        board.get_task.assert_not_called()
        board.get_comments.assert_not_called()


class SkillsFooterTests(unittest.TestCase):
    def test_footer_reports_none_and_used_skills(self):
        self.assertEqual(agent_output.skills_footer([]), "\n\n*Skills used: none*")
        self.assertEqual(
            agent_output.skills_footer(["a", "b"]), "\n\n*Skills used: a, b*"
        )

    def test_filter_skills_used_keeps_only_pack_skills(self):
        pack = SimpleNamespace(names=lambda: ["a", "b"])
        self.assertEqual(
            agent_output.filter_skills_used(
                ["a", "belphegor", "b", "diagram-design", "a"], pack
            ),
            ["a", "b"],
        )
        self.assertEqual(agent_output.filter_skills_used(["a"], None), [])

    def test_filter_skills_used_supports_legacy_skills_attribute(self):
        pack = SimpleNamespace(skills=[SimpleNamespace(name="a"), SimpleNamespace(name="b")])
        self.assertEqual(agent_output.filter_skills_used(["b", "c"], pack), ["b"])


if __name__ == "__main__":
    unittest.main()
