"""Provider-neutral unit tests for the shared agent-output parsers."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from belphegor.agent_output import (  # noqa: E402
    DONE_CMD_RE,
    extract_attachments,
    extract_branch_directive,
    extract_checklists,
    resolve_attachable_path,
)


class TestChecklistsAndDoneCommand(unittest.TestCase):
    def test_extract_checklists_strips_blocks_from_reply(self):
        raw = (
            "Summary of work.\n\n"
            "CHECKLIST: Implementation\n"
            "- [x] Add the parser\n"
            "- [X] Cover it with tests\n"
            "- [ ] Update the docs\n\n"
            "All ready for your review."
        )
        cleaned, checklists = extract_checklists(raw)
        self.assertEqual(
            checklists,
            [
                (
                    "Implementation",
                    [
                        ("Add the parser", True),
                        ("Cover it with tests", True),
                        ("Update the docs", False),
                    ],
                )
            ],
        )
        self.assertNotIn("CHECKLIST:", cleaned)
        self.assertNotIn("- [x]", cleaned)
        self.assertIn("Summary of work.", cleaned)
        self.assertIn("All ready for your review.", cleaned)

    def test_done_command_regex_accepts_phrases_and_rejects_prose(self):
        for ok_msg in (
            "done",
            "Done.",
            "mark done",
            "move to done",
            "please mark this card as done!",
            "close",
        ):
            self.assertIsNotNone(DONE_CMD_RE.match(ok_msg), f"should match: {ok_msg!r}")
        for no_msg in (
            "done with step 1, now add tests",
            "not done yet",
            "close the modal after click",
        ):
            self.assertIsNone(DONE_CMD_RE.match(no_msg), f"should NOT match: {no_msg!r}")


class TestBranchDirective(unittest.TestCase):
    def test_extracts_directive_outside_fences(self):
        raw = "Plan.\nBRANCH: fix-attachment-preview\nAfter."
        cleaned, slug = extract_branch_directive(raw)
        self.assertEqual(slug, "fix-attachment-preview")
        self.assertEqual(cleaned, "Plan.\nAfter.")
        self.assertNotIn("BRANCH:", cleaned)

    def test_fenced_occurrence_is_ignored_and_preserved(self):
        raw = (
            "Example:\n"
            "```markdown\n"
            "BRANCH: example-in-fence\n"
            "```\n"
            "BRANCH: real-slug\n"
            "Done."
        )
        cleaned, slug = extract_branch_directive(raw)
        self.assertEqual(slug, "real-slug")
        self.assertIn("BRANCH: example-in-fence", cleaned)
        self.assertNotIn("BRANCH: real-slug", cleaned)
        self.assertIn("Done.", cleaned)

    def test_multiple_occurrences_keep_the_last_and_strip_every_line(self):
        raw = "First.\nBRANCH: first-slug\nMiddle.\nBRANCH: second-slug\nEnd."
        cleaned, slug = extract_branch_directive(raw)
        self.assertEqual(slug, "second-slug")
        self.assertEqual(cleaned, "First.\nMiddle.\nEnd.")
        self.assertNotIn("BRANCH:", cleaned)

    def test_malformed_directive_is_ignored_and_preserved(self):
        raw = "Plan.\nBRANCH:\nBRANCH:   \nStatus."
        cleaned, slug = extract_branch_directive(raw)
        self.assertIsNone(slug)
        self.assertEqual(cleaned, raw)
        self.assertIn("BRANCH:", cleaned)

    def test_directive_is_case_insensitive(self):
        raw = "Plan.\nbranch: fix-it\nStatus."
        cleaned, slug = extract_branch_directive(raw)
        self.assertEqual(slug, "fix-it")
        self.assertEqual(cleaned, "Plan.\nStatus.")


class TestAttachments(unittest.TestCase):
    def test_extract_attachments_skips_fenced_blocks(self):
        raw = (
            "Here is the chart and example:\n\n"
            "```markdown\n"
            "ATTACH: example_inside_code_block.png\n"
            "```\n\n"
            "ATTACH: `out/diagram.png` | Architecture Diagram\n"
            "ATTACH: report.txt\n"
            "All done."
        )
        cleaned, specs = extract_attachments(raw)
        self.assertEqual(
            specs,
            [
                ("out/diagram.png", "Architecture Diagram"),
                ("report.txt", None),
            ],
        )
        self.assertIn("ATTACH: example_inside_code_block.png", cleaned)
        self.assertNotIn("ATTACH: report.txt", cleaned)
        self.assertIn("All done.", cleaned)

    def test_resolve_attachable_path_enforces_workspace_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cwd = root / "task"
            (cwd / "out").mkdir(parents=True)
            (cwd / ".git").mkdir()
            ok_file = cwd / "out" / "diagram.png"
            ok_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            (cwd / ".env").write_text("SECRET=1", encoding="utf-8")
            (cwd / "private.pem").write_text("key", encoding="utf-8")
            (cwd / ".git" / "config").write_text("git", encoding="utf-8")
            (root / "outside.txt").write_text("nope", encoding="utf-8")

            def resolve(raw: str):
                return resolve_attachable_path(raw, cwd, max_bytes=1024 * 1024)

            res, err = resolve("out/diagram.png")
            self.assertIsNone(err)
            self.assertEqual(res, ok_file)

            res, err = resolve(f"file://{ok_file}")
            self.assertIsNone(err)
            self.assertEqual(res, ok_file)

            for bad in ("../outside.txt", ".env", "private.pem", ".git/config", "missing.png"):
                res, err = resolve(bad)
                self.assertIsNone(res, f"should reject {bad}")
                self.assertIsNotNone(err, f"should explain why {bad} is rejected")


if __name__ == "__main__":
    unittest.main()
