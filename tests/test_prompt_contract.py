"""End-to-end prompt contract: size, section order, and the bridge DONE gate.

These tests render the real ``system_prompt`` (no mocked prompt bodies) so a
future edit that re-inflates the prompt, moves the status contract, or drops a
wire marker fails here instead of at run time.
"""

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

import bridge  # noqa: E402
import prompts  # noqa: E402
from belphegor import prompt_build, runner, runtime, workspace  # noqa: E402
from belphegor.agent_output import StatusQuality  # noqa: E402
from belphegor.routing import (  # noqa: E402
    COLUMN_PENDING,
    RunSignals,
    decide_target_column,
)
from providers import Label, Task  # noqa: E402
from tools.gh import GhTool  # noqa: E402

#: Hard ceiling for the bridge system prompt (both phases). PR #143's guardrail
#: wording alone took origin/main's plan prompt to ~14.0k; the interim-turn rule
#: on this branch brings plan to ~14.4k (implement ~13.9k). The ceiling stays
#: just above that so small clarifications still fit.
MAX_SYSTEM_PROMPT_CHARS = 14_600


def _skills_block(text: str) -> str:
    """Return only the ``## Skills`` .. access-list slice of a prompt."""
    start = text.index("## Skills")
    end = text.index("\n\nAccess currently granted", start)
    return text[start:end]


class PromptContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env_patch = mock.patch.dict(
            bridge.ENV,
            {"BELPHEGOR_PROMPTS_FILE": str(self.root / "prompt-overrides.json")},
        )
        self.env_patch.start()
        # A real access tool (offline) so the hint/access list is exercised.
        self.tools_patch = mock.patch.object(
            prompt_build, "load_access_tools", return_value={"gh": GhTool({})}
        )
        self.tools_patch.start()
        self.agent_patch = mock.patch.object(
            runtime, "AGENT", SimpleNamespace(name="opencode"), create=True
        )
        self.agent_patch.start()
        self.task = Task(id="42", title="T", labels=[Label(id="l1", title="direct")])
        self.repo_ctx = {"name": "repo", "branch": "feat", "base_ref": "main"}

    def tearDown(self):
        self.agent_patch.stop()
        self.tools_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def plan_prompt(self, **kwargs) -> str:
        # Every card is orchestrated in production, so the realistic prompt
        # includes the orchestrator unit (the largest single block).
        kwargs.setdefault("orchestrator", True)
        return bridge.system_prompt(
            self.task,
            [],
            self.root,
            repo_ctx=self.repo_ctx,
            plan_only=True,
            **kwargs,
        )

    def implement_prompt(self, **kwargs) -> str:
        kwargs.setdefault("orchestrator", True)
        return bridge.system_prompt(
            self.task,
            [],
            self.root,
            repo_ctx=self.repo_ctx,
            plan_only=False,
            **kwargs,
        )

    # ------------------------------------------------------------- size

    def test_both_workspaces_ban_host_mutation(self):
        for repo_ctx in (self.repo_ctx, None):
            with self.subTest(repo_ctx=bool(repo_ctx)):
                text = bridge.system_prompt(
                    self.task, [], self.root, repo_ctx=repo_ctx, plan_only=False
                )
                self.assertIn("Never mutate the host", text)
                self.assertIn("STATUS: NEEDS_INPUT", text)

    def test_system_prompt_stays_under_the_size_ceiling(self):
        plan = self.plan_prompt()
        implement = self.implement_prompt()
        self.assertLessEqual(len(plan), MAX_SYSTEM_PROMPT_CHARS)
        self.assertLessEqual(len(implement), MAX_SYSTEM_PROMPT_CHARS)
        # A large prompt is what buries the markers in the first place.
        self.assertGreater(len(plan), 8_000)
        self.assertGreater(len(implement), 8_000)

    # -------------------------------------------------------- section order

    def test_questions_grammar_precedes_plan_first(self):
        plan = self.plan_prompt()
        grammar = plan.index("`QUESTIONS:` block contract")
        self.assertLess(grammar, plan.index("PLAN-FIRST"))
        # The grammar itself is the full wire format, not a cross-reference.
        block = plan[grammar : plan.index("PLAN-FIRST")]
        self.assertIn("1. Short question?", block)
        self.assertIn("[recommended]", block)
        self.assertIn("at least 2 spaces", block)

    def test_status_contract_is_the_last_block(self):
        for text in (self.plan_prompt(), self.implement_prompt()):
            status = prompts.get_text("system.status", env=bridge.ENV)
            self.assertTrue(text.rstrip().endswith(status.rstrip()))
            self.assertGreater(text.index(status.rstrip()), text.index("Report formatting"))

    def test_identity_no_longer_hardcodes_needs_input(self):
        identity = prompts.get_unit("system.identity").default
        self.assertNotIn("End with `STATUS: NEEDS_INPUT`", identity)
        self.assertIn("End with the matching `STATUS:` line", identity)
        # Plan-first owns its own END THIS TURN line; nothing else may repeat it.
        self.assertEqual(self.plan_prompt().count("End with `STATUS: NEEDS_INPUT`"), 0)

    def test_identity_web_tools_are_best_effort(self):
        identity = prompts.get_unit("system.identity").default
        # Providers may allow web tools, so the prompt must not deny them.
        self.assertNotIn("no web search/fetch", identity)
        self.assertIn("web tools are best-effort", identity)
        self.assertIn("use them only if already allowed", identity)
        self.assertIn("never wait for a permission prompt", identity)

    def test_guardrails_reject_plan_writes_and_leave_merge_to_the_bridge(self):
        plan = self.plan_prompt()
        self.assertIn("A plan turn that changes tracked files is rejected", plan)
        implement = self.implement_prompt()
        self.assertIn("The bridge owns the canonical `Merge PR #N` Follow-up", implement)
        self.assertIn("never list pushing, opening, or merging the PR", implement)
        self.assertNotIn("Once the PR is open, re-send", implement)

    # ------------------------------------------------------------ markers

    def test_access_request_gh_is_rare(self):
        implement = self.implement_prompt()
        self.assertGreaterEqual(implement.count("ACCESS_REQUEST: gh"), 1)
        self.assertLessEqual(implement.count("ACCESS_REQUEST: gh"), 2)

    def test_plan_and_implement_scope_push_duty(self):
        plan = self.plan_prompt()
        implement = self.implement_prompt()
        push_duty = "Pushing the feature branch and opening the PR are YOUR job"
        merge_rule = "A merge or rebase is not done until it is pushed"

        self.assertIn("Plan turn:", plan)
        self.assertNotIn(push_duty, plan)
        self.assertNotIn(merge_rule, plan)
        self.assertNotIn("PR_URL: <url>", plan)

        self.assertIn("PR_URL:", implement)
        self.assertIn(push_duty, implement)
        self.assertIn(merge_rule, implement)
        self.assertNotIn("Plan turn:", implement)

    # ------------------------------------------------------- branch naming

    def test_branch_naming_unit_is_registered(self):
        unit = prompts.get_unit("system.branch_naming")
        self.assertEqual(unit.group, "agent")
        self.assertEqual(unit.title, "Branch naming")
        self.assertIn("system.branch_naming", {u.id for u in prompts.units()})
        # Concise enough that it stays a one-bullet clarification.
        self.assertLessEqual(len(unit.default), 450)
        self.assertIn("`wip-<hash>`", unit.default)
        self.assertIn("`BRANCH: <kebab-slug>`", unit.default)
        self.assertIn("`a-z0-9-`", unit.default)
        self.assertIn("<=48 chars", unit.default)
        self.assertIn("before `STATUS:`", unit.default)

    def test_plan_prompt_requires_branch_emission(self):
        plan = self.plan_prompt()
        unit_text = prompts.get_text("system.branch_naming", env=bridge.ENV)
        # The plan turn carries the naming contract verbatim, plus the explicit
        # closing-bullet requirement.
        self.assertIn(unit_text, plan)
        self.assertIn("emit one `BRANCH: <kebab-slug>` line", plan)
        self.assertIn("BRANCH:", plan)
        # The plan/implement split stays: no push/PR duty leaks into the plan turn.
        self.assertNotIn("PR_URL: <url>", plan)

    # -------------------------------------------------------------- skills

    def test_skills_block_is_provider_neutral_and_phase_independent(self):
        for label, make in (
            ("plan", lambda resume: self.plan_prompt(resume=resume)),
            ("implement", lambda resume: self.implement_prompt(resume=resume)),
        ):
            fresh = make(False)
            resume = make(True)
            block = _skills_block(fresh)
            with self.subTest(phase=label):
                # One provider-neutral pointer, identical on fresh and resume turns.
                self.assertEqual(fresh.count("## Skills"), 1)
                self.assertEqual(block, _skills_block(resume))
                self.assertIn("Your provider exposes skills", block)
                self.assertIn("`skill` tool", block)
                # No phase router and no in-tree skill names.
                self.assertNotIn("### Phase skill:", block)
                self.assertNotIn("### Already loaded:", block)
                for name in ("kb-investigation", "kb-verification", "kb-diagram"):
                    self.assertNotIn(name, block)
                self.assertNotIn("skills/kb-", block)
                # The skill body is discovered by the provider, never inlined.
                self.assertNotIn("## When to use", block)
        # Plan and implement prompts share the same skills block.
        self.assertEqual(
            _skills_block(self.plan_prompt()),
            _skills_block(self.implement_prompt()),
        )


class UnpushedCommitsTests(unittest.TestCase):
    """``workspace.unpushed_commits`` never trusts a base branch as upstream."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.origin = self.root / "origin.git"
        self._git(self.root, "init", "--bare", "-b", "main", str(self.origin))
        self.clone = self.root / "clone"
        self._git(self.root, "clone", str(self.origin), str(self.clone))
        self._git(self.clone, "checkout", "-b", "main")
        self._commit("base", "base.txt")

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, cwd: Path, *args: str) -> str:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "T",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "T",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(self.root),
        }
        out = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        return out.stdout.strip()

    def _commit(self, message: str, name: str) -> None:
        (self.clone / name).write_text(message, encoding="utf-8")
        self._git(self.clone, "add", name)
        self._git(self.clone, "commit", "-m", message)

    def test_matching_upstream_counts_only_the_branch_tip(self):
        self._git(self.clone, "checkout", "-b", "feat")
        self._commit("feat work", "feat.txt")
        self._git(self.clone, "push", "-u", "origin", "feat")
        self._commit("fixup one", "one.txt")
        self._commit("fixup two", "two.txt")

        self.assertEqual(workspace.unpushed_commits(self.clone, "feat"), 2)

    def test_upstream_pointing_at_main_still_counts_the_branch_remote(self):
        self._git(self.clone, "push", "-u", "origin", "main")
        self._git(self.clone, "checkout", "-b", "feat")
        self._commit("already pushed", "pushed.txt")
        self._git(self.clone, "push", "-u", "origin", "feat")
        # A task branch misconfigured to track main must not mark every commit
        # on the branch as unpushed.
        self._git(self.clone, "branch", "--set-upstream-to=origin/main", "feat")
        self._commit("local only", "local.txt")

        self.assertEqual(workspace.unpushed_commits(self.clone, "feat"), 1)

    def test_never_pushed_branch_is_unknown(self):
        self._git(self.clone, "checkout", "-b", "local-only")
        self._commit("unpublished", "unpublished.txt")

        self.assertIsNone(workspace.unpushed_commits(self.clone, "local-only"))

    def test_bad_path_is_unknown_not_an_exception(self):
        self.assertIsNone(
            workspace.unpushed_commits(self.root / "does-not-exist", "main")
        )


class TrackedDirtyLinesTests(unittest.TestCase):
    """The DONE gate ignores untracked artifacts but never tracked edits."""

    def test_empty_or_missing_output_is_clean(self):
        self.assertFalse(runner._tracked_dirty_lines(""))
        self.assertFalse(runner._tracked_dirty_lines(None))

    def test_untracked_artifacts_never_block(self):
        self.assertFalse(runner._tracked_dirty_lines("?? screenshot.png"))
        self.assertFalse(
            runner._tracked_dirty_lines("?? a.png\n?? mockup.svg\n?? .kanban-generated/x")
        )

    def test_modified_tracked_file_is_dirty(self):
        self.assertTrue(runner._tracked_dirty_lines(" M file.py"))
        # A staged modification is still unfinished work.
        self.assertTrue(runner._tracked_dirty_lines("M  file.py"))

    def test_deletion_mixed_with_untracked_is_dirty(self):
        self.assertTrue(runner._tracked_dirty_lines(" D old.py\n?? a.png"))

    def test_blank_and_whitespace_lines_are_ignored(self):
        self.assertFalse(runner._tracked_dirty_lines("\n  \n\t\n"))

    def test_default_gate_signals_stay_pending(self):
        # Plan-only runs are exempt by never setting the gate facts; unknown
        # unpushed count and no dirty flag route a clean DONE to Pending.
        decision = decide_target_column(
            RunSignals(status="DONE", status_quality=StatusQuality.OK)
        )
        self.assertEqual(decision.column, COLUMN_PENDING)


class ReplyContractRecapTests(unittest.TestCase):
    def test_recap_is_appended_after_the_verification_receipt(self):
        source = Path(runner.__file__).read_text(encoding="utf-8")
        receipt = source.index("injecting verification receipt failed")
        append = source.index("run_prompt = f\"{run_prompt}\\n\\n{REPLY_CONTRACT_RECAP}\"")
        self.assertLess(receipt, append)
        self.assertIn("STATUS: DONE", runner.REPLY_CONTRACT_RECAP)
        self.assertIn("QUESTIONS:", runner.REPLY_CONTRACT_RECAP)
        self.assertIn("ACCESS_REQUEST:", runner.REPLY_CONTRACT_RECAP)


if __name__ == "__main__":
    unittest.main()
