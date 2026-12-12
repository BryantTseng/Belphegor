"""Prompt registry and override store: defaults, rendering, persistence, caps."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import prompts  # noqa: E402


class PromptRegistryTests(unittest.TestCase):
    def test_expected_units_and_groups(self):
        ids = {u.id for u in prompts.units()}
        for unit_id in (
            "system.identity",
            "system.workspace",
            "system.standalone",
            "system.limits",
            "system.plan_first",
            "system.orchestrator",
            "system.access_granted",
            "system.access_request",
            "system.access_none",
            "system.checklist",
            "system.attachments",
            "system.report",
            "system.status",
            "system.card_extra",
            "system.repo_summary",
            "task.header",
            "task.comments",
            "task.attachments_intro",
            "auditor.prompt",
            "intake.body",
        ):
            self.assertIn(unit_id, ids)
        groups = {u.group for u in prompts.units()}
        self.assertEqual(groups, {"agent", "task", "roles"})
        self.assertTrue(prompts.get_unit("system.status").structural)

    def test_defaults_only_use_declared_placeholders(self):
        for unit in prompts.units():
            with self.subTest(unit=unit.id):
                found = set(prompts.PLACEHOLDER_RE.findall(unit.default))
                self.assertLessEqual(found, set(unit.placeholders))

    def test_get_unit_unknown_raises(self):
        with self.assertRaises(KeyError):
            prompts.get_unit("nope")

    def test_intake_body_excludes_detection_heading(self):
        unit = prompts.get_unit("intake.body")
        self.assertNotIn("### ⚙️ Configure this run", unit.default)
        self.assertIn("{{setup_link}}", unit.default)

    def test_access_request_asks_before_privileged_actions(self):
        unit = prompts.get_unit("system.access_request")
        text = unit.default
        # Ask up front, not after doing the credentialed work.
        self.assertIn("BEFORE the first privileged action", text)
        self.assertIn("Only these items may be used.", prompts.get_unit("system.access_granted").default)
        # The wire format: items only on the ACCESS_REQUEST line, reason on the next.
        self.assertIn("ACCESS_REQUEST: <comma-separated items>", text)
        self.assertIn("the one-line reason on the next line", text)
        # Privileged commands require a matching grant; otherwise request + stop.
        for cmd in ("git push", "gh", "aws", "az", "deploy/credentialed"):
            self.assertIn(cmd, text)
        self.assertIn("STATUS: NEEDS_INPUT", text)
        # The reason grammar is a single plain sentence after the marker line,
        # and the bridge reads that line rather than the report paragraph.
        self.assertIn("exactly one plain sentence on the line after `ACCESS_REQUEST:`", text)
        self.assertIn("the bridge reads that line, not the report paragraph", text)
        self.assertIn("never a table row, SVG/XML, code block, or image", text)
        # Unprivileged work stays allowed.
        self.assertIn(
            "Local edits, commits, tests, and builds are allowed without access.", text
        )
        self.assertIn("Never rely on ambient host credentials", text)
        self.assertIn("never ask the user to paste secrets", text)
        # The headless tool-permission caveat is still present.
        self.assertIn("not `access:*` items", text)
        self.assertEqual(unit.placeholders, ("access_items",))

    def test_access_granted_names_only_listed_items(self):
        unit = prompts.get_unit("system.access_granted")
        self.assertIn("Access currently granted for this run: {{granted}}.", unit.default)
        self.assertIn("Only these items may be used.", unit.default)
        self.assertEqual(unit.placeholders, ("granted",))

    def test_repo_summary_makes_push_and_pr_agent_work(self):
        unit = prompts.get_unit("system.repo_summary")
        text = unit.default
        # Push/PR are the agent's job, not a human-only follow-up.
        self.assertIn("Pushing the feature branch and opening the PR are YOUR job", text)
        self.assertIn("NOT human-only work", text)
        # Without gh, request it and stop so the user can approve.
        self.assertIn("ACCESS_REQUEST: gh", text)
        self.assertIn("item names only on that line", text)
        self.assertIn("reason on the next line", text)
        self.assertIn("STATUS: NEEDS_INPUT", text)
        self.assertIn(
            "never list pushing, opening, or merging the PR as a `CHECKLIST: Follow-ups` item",
            text,
        )
        self.assertIn("The bridge owns the canonical `Merge PR #N` Follow-up", text)
        # A DONE run with unpushed commits is not finished: a merge/rebase must
        # be pushed before reporting DONE, or the bridge keeps the card pending.
        self.assertIn("A merge or rebase is not done until it is pushed", text)
        self.assertIn("run `git push`", text)
        self.assertIn("gh pr view --json mergeable,mergeStateStatus", text)
        self.assertIn(
            "The bridge keeps the card in **Need Action** while commits are unpushed or "
            "tracked files are uncommitted",
            text,
        )
        self.assertIn("push before reporting `STATUS: DONE`", text)
        # Existing completion contract is preserved.
        self.assertIn("Never merge, deploy, restart services, or configure secrets yourself", text)
        self.assertIn("PR_URL: <url>", text)
        self.assertIn("one `PR_URL: <url>` line per PR", text)
        self.assertEqual(unit.placeholders, ())

    def test_checklist_reserves_the_merge_followup_for_the_bridge(self):
        text = prompts.get_unit("system.checklist").default
        self.assertIn("The bridge owns the canonical `Merge PR #N` Follow-up", text)
        self.assertIn("never add pushing, opening, or merging the PR", text)
        self.assertIn("an open `Follow-ups` item keeps the card in Need Action", text)
        self.assertNotIn("merge the PR,", text)
        # Reserved checklist names stay reserved.
        self.assertIn("`Subagents & Tasks`", text)
        self.assertIn("`Follow-ups`", text)


class PromptRenderingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {"BELPHEGOR_PROMPTS_FILE": str(Path(self.tmp.name) / "prompt-overrides.json")}

    def tearDown(self):
        self.tmp.cleanup()

    def test_placeholders_are_substituted_in_one_pass(self):
        out = prompts.render("system.identity", {"task_id": "{{nested}}"}, env=self.env)
        self.assertIn("kanban card #{{nested}}", out)
        self.assertNotIn("{{task_id}}", out)

    def test_missing_value_becomes_empty(self):
        out = prompts.render("system.identity", {}, env=self.env)
        self.assertIn("kanban card # through", out)

    def test_default_used_until_overridden(self):
        self.assertIn("{{task_id}}", prompts.get_unit("system.identity").default)
        self.assertIn("kanban card #7 through", prompts.render("system.identity", {"task_id": "7"}, env=self.env))

    def test_orchestrator_prompt_forwards_skill_names_to_subagents(self):
        out = prompts.render(
            "system.orchestrator",
            {"subagent_hint": "a subagent"},
            env=self.env,
        )
        # The child contract (folded into one bullet) carries the skill names so
        # fresh child sessions get the routing they would otherwise miss.
        self.assertIn("every child prompt states its goal", out)
        self.assertIn("the relevant skill names", out)
        self.assertIn('"edit only these files"', out)
        self.assertNotIn("ECC", out)

    def test_plan_first_frames_the_decision(self):
        text = prompts.get_unit("system.plan_first").default
        self.assertIn("options you considered", text)
        self.assertIn("trade-offs", text)
        self.assertIn("out of scope", text)
        self.assertIn("risks", text)
        self.assertIn("acceptance criteria", text)
        # A plan turn that edits tracked files is rejected, not approved.
        self.assertIn("A plan turn that changes tracked files is rejected", text)
        self.assertIn("write only the report", text)

    def test_report_prompt_makes_diagrams_first_class(self):
        text = prompts.get_unit("system.report").default
        self.assertIn("Diagrams are a first-class report tool", text)
        self.assertIn("when one clarifies architecture, flow, sequence", text)
        self.assertIn("single self-contained `<svg>`", text)
        self.assertIn("`xmlns`", text)
        self.assertIn("`viewBox`", text)
        self.assertIn("no `<script>`", text)
        self.assertNotIn("```mermaid", text)
        self.assertNotIn("```diagram-design", text)
        self.assertIn("Never use `mermaid`/`diagram-design` fences", text)
        self.assertIn("clear short labels", text)
        self.assertNotIn("`kb-diagram`", text)
        self.assertNotIn("`diagram-design` skill", text)
        self.assertIn("render inline", text)
        self.assertIn("Limitations / not verified", text)
        self.assertIn("Attachment vs fenced block", text)

    def test_report_prompt_teaches_report_writing_best_practices(self):
        text = prompts.get_unit("system.report").default
        self.assertIn("Answer first", text)
        self.assertIn("Right-size to the decision", text)
        self.assertIn("Progressive disclosure", text)
        self.assertIn("Evidence over narrative", text)
        self.assertIn("no fixed length cap", text)
        self.assertIn("self-edit", text.lower())

    def test_plan_first_tables_only_for_comparison(self):
        text = prompts.get_unit("system.plan_first").default
        self.assertIn("only when comparing files or options", text)
        self.assertIn("otherwise short bullets", text)

    def test_questions_prompt_is_recommendation_first(self):
        text = prompts.get_unit("system.questions").default
        self.assertIn("recommendation-first", text)
        self.assertIn("ask only when the answer changes the plan or unblocks access", text.lower())
        self.assertIn("`QUESTIONS:` block contract", text)
        self.assertIn("the plural `QUESTIONS:`", text)
        self.assertIn("at least 2 spaces", text)
        self.assertIn("[recommended]", text)
        self.assertIn("[multi]", text)
        self.assertIn("Never use numbered prose questions", text)

    def test_orchestrator_prompt_defines_fanout_contract(self):
        unit = prompts.get_unit("system.orchestrator")
        text = unit.default
        self.assertIn("at least two independent workstreams", text)
        self.assertIn("3+ files or 2+ modules", text)
        self.assertIn("single child for small", text)
        self.assertIn("Exactly one writer per file", text)
        self.assertIn("implementation children must not edit them", text)
        self.assertIn("must not run `git commit`", text)
        self.assertIn("Research/explore children stay read-only", text)
        self.assertIn("It alone may edit reserved files and commit", text)
        self.assertIn("runs the full relevant test suite once", text)
        self.assertIn("re-runs only the **affected** checks", text)
        self.assertIn("the full suite only when the tree changed materially", text)
        self.assertIn("machine-readable line", text)
        self.assertIn("VERIFICATION:", text)
        self.assertIn('{"checks": [["pytest -q", "142 passed, 0 failed"]', text)
        self.assertIn("max ~12 checks", text)
        self.assertIn("bridge stamps and validates the tree sha itself", text)
        self.assertIn("never invent a tree hash", text)
        self.assertIn("Reviewer aggregation gate", text)
        self.assertIn("one-line verdict per workstream", text)
        self.assertIn("hand the read-only `reviewer`", text)
        self.assertIn("`VERIFICATION:` receipt, and the combined diff", text)
        # The reviewer cannot compute the tree sha (no shell), so the diff it is
        # handed must be labelled with the receipt's sha by the orchestrator.
        self.assertIn("under a header naming that receipt's short tree sha", text)
        self.assertIn("## Diff for tree <tree-sha>", text)
        self.assertIn("a header naming another tree is a stale hand-off", text)
        self.assertIn("act on FAIL", text)
        self.assertIn("at most two fix rounds total", text)
        self.assertIn("`VERIFICATION:` is the only admissible proof", text)
        self.assertIn("a reviewer PASS without it is not a verdict", text)
        self.assertIn("You still never edit code", text)
        self.assertIn("A clean bridge-stamped receipt for unchanged bytes is valid evidence", text)
        self.assertIn("do not re-run those checks", text)
        self.assertEqual(unit.placeholders, ("subagent_hint",))

    def test_orchestrator_prompt_has_no_interim_final_message(self):
        text = prompts.get_unit("system.orchestrator").default
        # The last message is published at once, so an interim note becomes the report.
        self.assertIn("It is posted to the card immediately", text)
        self.assertIn("there is no interim status", text)
        self.assertIn('"sending to reviewer"', text)
        self.assertIn("wait for it to finish", text)
        self.assertIn("exactly one `STATUS:` line", text)

    def test_orchestrator_prompt_always_plans_and_blocks_instead_of_editing(self):
        text = prompts.get_unit("system.orchestrator").default
        low = text.lower()
        # Planning comes first in every orchestrated run.
        self.assertRegex(low, r"always plan.*first")
        self.assertIn("never edit", low)
        self.assertIn("blocked", low)
        self.assertIn("needs_input", low)
        # The old "last resort, edit it yourself" escape hatch is gone.
        self.assertNotIn("last resort", low)


class PromptStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state" / "prompt-overrides.json"
        self.env = {"BELPHEGOR_PROMPTS_FILE": str(self.path)}

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_get_reset_one_unit(self):
        prompts.save_override("system.identity", "Custom {{task_id}} prompt", env=self.env)
        self.assertEqual(prompts.get_text("system.identity", {"task_id": "9"}, env=self.env), "Custom 9 prompt")
        payload = prompts.get_unit_payload("system.identity", env=self.env)
        self.assertTrue(payload["is_overridden"])
        self.assertEqual(payload["text"], "Custom {{task_id}} prompt")
        prompts.reset_override("system.identity", env=self.env)
        self.assertFalse(prompts.get_unit_payload("system.identity", env=self.env)["is_overridden"])
        self.assertIn("headless bridge", prompts.get_text("system.identity", env=self.env))

    def test_reset_all_overrides(self):
        prompts.save_override("system.identity", "one", env=self.env)
        prompts.save_override("system.status", "two", env=self.env)
        prompts.reset_all(env=self.env)
        units = {u["id"]: u for u in prompts.list_units(env=self.env)}
        self.assertFalse(units["system.identity"]["is_overridden"])
        self.assertFalse(units["system.status"]["is_overridden"])

    def test_per_card_extras_save_and_delete(self):
        self.assertEqual(prompts.get_card_extra("42", env=self.env), "")
        prompts.set_card_extra("42", "Focus on the CLI.", env=self.env)
        self.assertEqual(prompts.get_card_extra("42", env=self.env), "Focus on the CLI.")
        self.assertIn("42", prompts.list_cards(env=self.env))
        prompts.set_card_extra("42", "   \n", env=self.env)
        self.assertEqual(prompts.get_card_extra("42", env=self.env), "")

    def test_unknown_placeholder_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            prompts.save_override("system.identity", "Hello {{not_declared}}", env=self.env)
        self.assertIn("unknown placeholder", str(ctx.exception))
        self.assertFalse(self.path.exists())

    def test_case_wrong_or_malformed_placeholders_rejected(self):
        for text in ("Hello {{Task_ID}}", "Hello {{1st}}", "Hello {{not-declared}}"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    prompts.save_override("system.identity", text, env=self.env)

    def test_declared_placeholder_accepted(self):
        prompts.save_override("system.identity", "Hello {{ task_id }}", env=self.env)
        self.assertEqual(prompts.get_text("system.identity", {"task_id": "3"}, env=self.env), "Hello 3")

    def test_api_unit_payload_shape(self):
        units = {u["id"]: u for u in prompts.list_units(env=self.env)}
        payload = units["system.identity"]
        for key in (
            "id",
            "group",
            "title",
            "description",
            "placeholders",
            "default_text",
            "text",
            "is_overridden",
            "structural",
        ):
            self.assertIn(key, payload)
        self.assertFalse(payload["is_overridden"])
        self.assertEqual(payload["text"], payload["default_text"])
        prompts.save_override("system.identity", "Custom", env=self.env)
        payload = prompts.get_unit_payload("system.identity", env=self.env)
        self.assertTrue(payload["is_overridden"])
        self.assertEqual(payload["text"], "Custom")

    def test_unit_size_cap(self):
        with self.assertRaises(ValueError):
            prompts.save_override("system.identity", "x" * (prompts.MAX_UNIT_BYTES + 1), env=self.env)

    def test_corrupt_json_falls_back_to_defaults(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertLogs("bridge.prompts", level="WARNING"):
            text = prompts.get_text("system.identity", {"task_id": "1"}, env=self.env)
        self.assertIn("kanban card #1 through", text)

    def test_atomic_write_is_private_and_leaves_no_tmp(self):
        prompts.save_override("system.identity", "Custom {{task_id}}", env=self.env)
        self.assertTrue(self.path.exists())
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600)
        leftovers = [p.name for p in self.path.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["overrides"]["system.identity"], "Custom {{task_id}}")

    def test_explicit_file_path_wins(self):
        self.assertEqual(prompts.store_path(self.env), self.path)

    def test_state_root_fallback_path(self):
        env = {"BELPHEGOR_STATE_ROOT": self.tmp.name}
        self.assertEqual(
            prompts.store_path(env),
            Path(self.tmp.name) / "prompt-overrides.json",
        )

    def test_hot_reload_after_save(self):
        self.assertIn("headless bridge", prompts.render("system.identity", {"task_id": "1"}, env=self.env))
        prompts.save_override("system.identity", "Hot {{task_id}}", env=self.env)
        self.assertEqual(prompts.render("system.identity", {"task_id": "1"}, env=self.env), "Hot 1")

    def test_total_store_cap(self):
        # 8 near-limit units exceed the 512 KiB store cap.
        chunk = "y" * (prompts.MAX_UNIT_BYTES - 10)
        units_to_fill = [
            "system.repo_summary",
            "system.standalone",
            "system.access_none",
            "system.checklist",
            "system.report",
            "system.status",
            "task.attachments_intro",
            "auditor.prompt",
        ]
        with self.assertRaises(ValueError):
            for unit_id in units_to_fill:
                prompts.save_override(unit_id, chunk, env=self.env)


if __name__ == "__main__":
    unittest.main()
