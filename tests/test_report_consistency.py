"""Consistency contract for report summaries, Q&A replies, page, and prose questions."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from belphegor.runner import PLAN_APPROVE_RE
from report import (
    extract_questions,
    format_board_summary,
    format_qa_reply,
    markdown_to_html,
    render_report_page,
)
from report.markdown import _extract_excerpt


def _long_reply(tldr: str = "Ship the guarded change.", tail: int = 40) -> str:
    body = ["## TL;DR", tldr, "", "## Details"]
    body += [f"Detail line {i}." for i in range(tail)]
    return "\n".join(body)


def _questions(n: int) -> list[dict]:
    return [
        {
            "id": f"q{i}",
            "prompt": f"Question number {i}?",
            "options": [],
            "multi": False,
        }
        for i in range(1, n + 1)
    ]


class PlankaSummaryTests(unittest.TestCase):
    def test_short_reply_keeps_inline_text_and_link(self):
        out = format_board_summary("All good.", [], "http://r/1", "DONE")
        self.assertEqual(out, "All good.\n\n[📊 Open report](http://r/1)")

    def test_empty_reply_is_never_a_bare_link(self):
        url = "http://r/empty"
        out = format_board_summary("", [], url, "DONE")
        self.assertIn(f"[📊 Open report]({url})", out)
        self.assertNotEqual(out.strip(), f"[📊 Open report]({url})")
        self.assertIn("See the full report", out)

    def test_questions_branch_has_plain_header_previews_and_action(self):
        reply = "## TL;DR\nWe should ship the fix behind a flag.\n\n## Details\nLong detail."
        qs = _questions(2)
        out = format_board_summary(reply, qs, "http://r/2", "NEEDS_INPUT")

        lines = out.splitlines()
        # Plain-text header (not a link); blank line separates it from the excerpt.
        self.assertEqual(lines[0], "### 📊 Report ready — 2 questions")
        self.assertEqual(lines[1], "")
        # The TL;DR excerpt survives before the previews.
        self.assertEqual(lines[2], "We should ship the fix behind a flag.")
        self.assertEqual(lines[3], "")
        self.assertIn("- 1. Question number 1?", out)
        self.assertIn("- 2. Question number 2?", out)
        self.assertIn("[📝 Answer 2 questions](http://r/2)", out)
        # Excerpt precedes the numbered previews; details stay in the report.
        self.assertLess(
            out.index("We should ship the fix behind a flag."),
            out.index("- 1. Question number 1?"),
        )
        self.assertNotIn("Long detail.", out)
        self.assertNotIn("TL;DR", out)
        # The action link is preceded by a blank line.
        action = "[📝 Answer 2 questions](http://r/2)"
        self.assertEqual(lines[lines.index(action) - 1], "")
        # Not reduced to a bare link.
        self.assertNotEqual(out.strip(), action)

    def test_questions_branch_uses_singular_noun(self):
        out = format_board_summary("short reply", _questions(1), "http://r/12", "NEEDS_INPUT")
        self.assertEqual(
            out.splitlines()[0], "### 📊 Report ready — 1 question"
        )
        self.assertIn("[📝 Answer 1 question](http://r/12)", out)
        self.assertNotIn("1 questions", out)

    def test_questions_branch_shows_at_most_three_and_summarizes_rest(self):
        qs = _questions(5)
        out = format_board_summary(
            "## TL;DR\nFive decisions are needed.\n", qs, "http://r/3", "NEEDS_INPUT"
        )
        self.assertIn("- 1. Question number 1?", out)
        self.assertIn("- 2. Question number 2?", out)
        self.assertIn("- 3. Question number 3?", out)
        self.assertNotIn("- 4. Question number 4?", out)
        self.assertIn("- … and 2 more", out)
        self.assertIn("Answer 5 questions", out)

    def test_question_prompts_are_truncated(self):
        prompt = "A" * 200
        qs = [{"id": "q1", "prompt": prompt, "options": [], "multi": False}]
        out = format_board_summary("## TL;DR\nPick one.\n", qs, "http://r/4", "NEEDS_INPUT")
        self.assertNotIn(prompt, out)
        self.assertIn("…", out)

    def test_long_done_reply_uses_open_report_link(self):
        out = format_board_summary(_long_reply(), [], "http://r/5", "DONE")
        self.assertEqual(
            out,
            "### ✅ DONE — full report ready for review\n\n"
            "Ship the guarded change.\n\n"
            "[📊 Open report](http://r/5)",
        )
        # The TL;DR excerpt survives on the card; the body stays in the report.
        self.assertIn("Ship the guarded change.", out)
        self.assertNotIn("Detail line 0.", out)

    def test_long_not_done_reply_uses_plain_full_report_link(self):
        out = format_board_summary(_long_reply(), [], "http://r/6", "NEEDS_INPUT")
        self.assertEqual(
            out,
            "### 📄 Report ready\n\n"
            "Ship the guarded change.\n\n"
            "[📊 Open report](http://r/6)",
        )
        self.assertNotIn("Review Actions", out)
        self.assertIn("Ship the guarded change.", out)
        self.assertNotIn("Detail line 0.", out)

    def test_long_reply_falls_back_to_first_paragraph(self):
        reply = "Ship it now.\n\n" + "\n".join(f"Filler line {i}." for i in range(40))
        out = format_board_summary(reply, [], "http://r/7", "DONE")
        self.assertIn("Ship it now.", out)
        self.assertNotIn("Filler line 0.", out)
        self.assertIn("[📊 Open report](http://r/7)", out)

    def test_long_summary_never_leaves_fence_open(self):
        reply = _long_reply(tail=30) + "\n```mermaid\nflowchart LR\n A --> B"
        out = format_board_summary(reply, [], "http://r/8", "DONE")
        self.assertEqual(out.count("```") % 2, 0)
        self.assertIn("[📊 Open report](http://r/8)", out)

    def test_short_reply_with_open_fence_is_closed(self):
        # The short-reply branch embeds the raw reply, so a dangling fence must
        # still be closed around the appended report link.
        reply = "Here:\n```mermaid\nflowchart LR\n A --> B"
        out = format_board_summary(reply, [], "http://r/11", "DONE")
        self.assertEqual(out.count("```") % 2, 0)
        self.assertTrue(out.rstrip().endswith("```"))
        self.assertIn("[📊 Open report](http://r/11)", out)

    # ---- PR links & follow-ups (rendering workstream) --------------------

    def test_short_reply_appends_one_pr_block_before_report_link(self):
        pr = "https://github.com/o/r/pull/1"
        out = format_board_summary(
            "All good.", [], "http://r/pr", "DONE", pr_links=[pr]
        )
        self.assertIn("🔗 **Pull requests**", out)
        self.assertIn(f"- [{pr}]({pr})", out)
        self.assertEqual(out.count("🔗 **Pull requests**"), 1)
        self.assertLess(
            out.index("🔗 **Pull requests**"),
            out.index("[📊 Open report](http://r/pr)"),
        )

    def test_pr_bullet_uses_labelled_link_and_keeps_full_href(self):
        url = "https://github.com/o/r/pull/1"
        out = format_board_summary(
            "All good.",
            [],
            "http://r/label",
            "DONE",
            pr_links=[{"url": url, "repo": "o/r", "number": 1}],
        )
        self.assertIn(f"- [o/r #1]({url})", out)
        # The href is the full, untruncated URL.
        self.assertIn(f"]({url})", out)

    def test_pr_label_with_brackets_does_not_break_link_markup(self):
        url = "https://github.com/o/r/pull/2"
        out = format_board_summary(
            "All good.",
            [],
            "http://r/brackets",
            "DONE",
            pr_links=[{"url": url, "label": "fix [x] handler"}],
        )
        # Brackets are swapped for parentheses so the label stays intact…
        self.assertIn(f"- [fix (x) handler]({url})", out)
        # …and the renderer still emits both links with the full href.
        rendered = markdown_to_html(out)
        self.assertEqual(rendered.count("<a "), 2)
        self.assertIn(f'href="{url}"', rendered)
        self.assertIn(">fix (x) handler</a>", rendered)

    def test_long_report_keeps_every_pr_url_untruncated(self):
        links = [
            "https://github.enterprise.example.com/very/long/org/repo/pull/123",
            "https://github.com/o/r/pull/2",
            "https://github.com/o/r/pull/3",
        ]
        out = format_board_summary(
            _long_reply(), [], "http://r/long", "DONE", pr_links=links
        )
        for url in links:
            self.assertIn(f"]({url})", out)
        self.assertEqual(out.count("🔗 **Pull requests**"), 1)
        self.assertIn("[📊 Open report](http://r/long)", out)

    def test_question_summary_includes_pr_block_before_answer_link(self):
        pr = "https://github.enterprise.example.com/org/repo/pull/7"
        out = format_board_summary(
            "## TL;DR\nNeed a decision.\n",
            _questions(1),
            "http://r/q",
            "NEEDS_INPUT",
            pr_links=[pr],
        )
        self.assertIn("🔗 **Pull requests**", out)
        self.assertIn(f"]({pr})", out)
        self.assertLess(
            out.index("🔗 **Pull requests**"),
            out.index("[📝 Answer 1 question](http://r/q)"),
        )

    def test_followups_render_compactly_without_routing_change(self):
        out = format_board_summary(
            "## TL;DR\nDone.\n",
            [],
            "http://r/f",
            "DONE",
            followups=["Rotate the deploy key", {"text": "Backfill the index"}],
        )
        self.assertIn("**Follow-ups**", out)
        self.assertIn("- Rotate the deploy key", out)
        self.assertIn("- Backfill the index", out)
        self.assertIn("[📊 Open report](http://r/f)", out)

    def test_duplicate_pr_links_render_once(self):
        pr = "https://github.com/o/r/pull/5"
        out = format_board_summary(
            "All good.",
            [],
            "http://r/dup",
            "DONE",
            pr_links=[{"url": pr, "repo": "o/r", "number": 5}] * 2,
        )
        self.assertEqual(out.count(f"- [o/r #5]({pr})"), 1)
        self.assertEqual(out.count(f"]({pr})"), 1)

    def test_unsafe_pr_links_are_rejected(self):
        good = "https://github.com/o/r/pull/9"
        out = format_board_summary(
            "All good.",
            [],
            "http://r/safe",
            "DONE",
            pr_links=[
                "javascript:alert(1)",
                "file:///etc/passwd",
                "//evil.example/x",
                {"url": "data:text/html,<b>x</b>"},
                good,
            ],
        )
        self.assertNotIn("javascript:", out)
        self.assertNotIn("file://", out)
        self.assertNotIn("evil.example", out)
        self.assertNotIn("data:text/html", out)
        self.assertIn(f"]({good})", out)

    def test_every_long_report_keeps_open_report_action_and_balanced_fences(self):
        reply = _long_reply() + "\n```mermaid\nflowchart LR\n A --> B"
        for status in ("DONE", "NEEDS_INPUT"):
            with self.subTest(status=status):
                out = format_board_summary(reply, [], "http://r/fence", status)
                self.assertIn("[📊 Open report](http://r/fence)", out)
                self.assertEqual(out.count("```") % 2, 0)

    def test_empty_extras_leave_the_summary_unchanged(self):
        out = format_board_summary(
            "All good.", [], "http://r/none", "DONE", pr_links=(), followups=()
        )
        self.assertEqual(out, "All good.\n\n[📊 Open report](http://r/none)")


class ExcerptTests(unittest.TestCase):
    """``_extract_excerpt`` keeps the finding on the card without leaking markup."""

    def test_long_done_summary_carries_tldr_excerpt(self):
        out = format_board_summary(_long_reply(), [], "http://r/e1", "DONE")
        self.assertIn("Ship the guarded change.", out)
        self.assertLess(
            out.index("Ship the guarded change."),
            out.index("[📊 Open report](http://r/e1)"),
        )

    def test_long_needs_input_summary_falls_back_to_first_paragraph(self):
        reply = "First paragraph finding.\n\n" + "\n".join(
            f"Filler line {i}." for i in range(40)
        )
        out = format_board_summary(reply, [], "http://r/e2", "NEEDS_INPUT")
        self.assertEqual(
            out,
            "### 📄 Report ready\n\n"
            "First paragraph finding.\n\n"
            "[📊 Open report](http://r/e2)",
        )
        self.assertNotIn("Filler line 0.", out)

    def test_question_summary_includes_excerpt_before_previews(self):
        reply = "## TL;DR\nWe should ship the fix behind a flag.\n\n## Details\nLong detail."
        out = format_board_summary(reply, _questions(2), "http://r/e3", "NEEDS_INPUT")
        self.assertIn("We should ship the fix behind a flag.", out)
        self.assertLess(
            out.index("We should ship the fix behind a flag."),
            out.index("- 1. Question number 1?"),
        )
        self.assertNotIn("Long detail.", out)

    def test_excerpt_prefers_tldr_over_first_paragraph(self):
        reply = (
            "First paragraph that should not win.\n\n"
            "## TL;DR\n**Ship the guarded change.**\n\n## Details\nMore.\n"
        )
        self.assertEqual(_extract_excerpt(reply), "Ship the guarded change.")

    def test_excerpt_supports_inline_and_bold_markers(self):
        self.assertEqual(_extract_excerpt("TL;DR: inline summary."), "inline summary.")
        self.assertEqual(
            _extract_excerpt("**TL;DR:** bold summary."), "bold summary."
        )

    def test_excerpt_strips_bold_lead_in_without_dangling_markers(self):
        self.assertEqual(
            _extract_excerpt("**Done:** shipped the fix."), "Done: shipped the fix."
        )
        self.assertEqual(
            _extract_excerpt("**Shipped.** More detail follows."),
            "Shipped. More detail follows.",
        )

    def test_excerpt_ignores_tldr_inside_fenced_code(self):
        reply = "```\nTL;DR: fake from code\n```\n\nReal finding."
        self.assertEqual(_extract_excerpt(reply), "Real finding.")

    def test_excerpt_ignores_non_prose_inline_tldr(self):
        for inline in (
            '<div class="note"></div>',
            "![diagram](https://x.example/diagram.png)",
            "https://x.example/only-url",
        ):
            with self.subTest(inline=inline):
                reply = f"TL;DR: {inline}\n\nReal prose finding."
                excerpt = _extract_excerpt(reply)
                self.assertEqual(excerpt, "Real prose finding.")
                self.assertNotIn("<div", excerpt)
                self.assertNotIn("x.example", excerpt)

    def test_excerpt_never_returns_a_bare_tldr_label(self):
        reply = (
            "TL;DR:\n\n"
            "| File | Status |\n"
            "| --- | --- |\n"
            "| a.py | OK |\n\n"
            "## Details\n\n"
            "Later paragraph finding."
        )
        self.assertEqual(_extract_excerpt(reply), "Later paragraph finding.")

        no_prose = "TL;DR:\n\n| File | Status |\n| --- | --- |\n| a.py | OK |"
        self.assertEqual(_extract_excerpt(no_prose), "")

    def test_excerpt_takes_paragraph_after_bare_marker(self):
        reply = "Summary.\n\n## TL;DR\n\nA compact conclusion on the next line.\n\nDetails."
        self.assertEqual(_extract_excerpt(reply), "A compact conclusion on the next line.")

    def test_excerpt_is_capped_with_ellipsis(self):
        words = " ".join(["word"] * 200)
        excerpt = _extract_excerpt(words, limit=80)
        self.assertLessEqual(len(excerpt), 80)
        self.assertTrue(excerpt.endswith("…"))

    def test_excerpt_skips_fenced_code_and_tables(self):
        reply = (
            "```python\nprint('not prose')\n```\n\n"
            "| File | Status |\n"
            "| --- | --- |\n"
            "| a.py | OK |\n\n"
            "Actual prose finding.\n"
        )
        excerpt = _extract_excerpt(reply)
        self.assertEqual(excerpt, "Actual prose finding.")
        self.assertNotIn("```", excerpt)
        self.assertNotIn("|", excerpt)
        self.assertNotIn("not prose", excerpt)

    def test_excerpt_tilde_fence_is_skipped(self):
        reply = "~~~\ncode only\n~~~\n\nProse after the tilde fence."
        self.assertEqual(_extract_excerpt(reply), "Prose after the tilde fence.")

    def test_excerpt_drops_image_markup_and_link_targets(self):
        reply = (
            "![diagram](https://x.example/diagram.png)\n\n"
            "See [the release notes](https://x.example/notes) for the details."
        )
        excerpt = _extract_excerpt(reply)
        self.assertEqual(excerpt, "See the release notes for the details.")
        self.assertNotIn("![", excerpt)
        self.assertNotIn("x.example", excerpt)

    def test_excerpt_skips_html_only_lines_and_bare_urls(self):
        reply = (
            "<div class=\"note\"></div>\n\n"
            "https://x.example/only-url\n\n"
            "The real finding is here."
        )
        self.assertEqual(_extract_excerpt(reply), "The real finding is here.")

    def test_excerpt_returns_empty_without_usable_prose(self):
        for reply in ("", "   \n\n", "```\ncode\n```", "| a | b |\n| --- | --- |"):
            with self.subTest(reply=reply):
                self.assertEqual(_extract_excerpt(reply), "")

    def test_short_reply_stays_fully_inline(self):
        out = format_board_summary("All good.", [], "http://r/e4", "DONE")
        self.assertEqual(out, "All good.\n\n[📊 Open report](http://r/e4)")

    def test_empty_long_reply_uses_fallback_excerpt(self):
        reply = "```\n" + "\n".join(f"code line {i}" for i in range(30)) + "\n```"
        out = format_board_summary(reply, [], "http://r/e5", "DONE")
        self.assertEqual(
            out,
            "### ✅ DONE — full report ready for review\n\n"
            "See the full report for details.\n\n"
            "[📊 Open report](http://r/e5)",
        )
        self.assertNotIn("code line", out)


class QaReplyTests(unittest.TestCase):
    def setUp(self):
        self.qs = [
            {
                "id": "q1",
                "prompt": "Pick one",
                "options": [
                    {"label": "Alpha", "recommended": True},
                    {"label": "Beta", "recommended": False},
                ],
                "multi": False,
            },
            {"id": "q2", "prompt": "Notes?", "options": [], "multi": False},
        ]

    def test_proceed_returns_do_it_then_answers(self):
        out = format_qa_reply(
            self.qs, {"action": ["proceed"], "q1": ["Beta"], "q2_note": ["Ship it"]}
        )
        self.assertEqual(out, "do it\n\n1. Beta\n2. Ship it")

    def test_proceed_without_answers_is_still_do_it(self):
        self.assertEqual(format_qa_reply(self.qs, {"action": ["proceed"]}), "do it")

    def test_proceed_defaults_flips_plan_first(self):
        out = format_qa_reply(self.qs, {"action": ["proceed_defaults"]})
        lines = out.splitlines()
        self.assertEqual(lines[0], "do it")
        self.assertIn("Use defaults:", out)
        self.assertIn("1. Alpha", out)

    def test_proceed_defaults_without_recommendations(self):
        qs = [{"id": "q1", "prompt": "Free?", "options": [], "multi": False}]
        out = format_qa_reply(qs, {"action": ["proceed_defaults"]})
        self.assertEqual(out, "do it\n\nUse the recommended defaults.")

    def test_submit_is_explicit_and_never_approves(self):
        out = format_qa_reply(
            self.qs, {"action": ["submit"], "q1": ["Beta"], "q2_note": ["Ship it"]}
        )
        self.assertTrue(out.startswith("[bridge:answers]\n"))
        self.assertIn("1. Beta", out)
        self.assertIn("2. Ship it", out)
        for line in out.splitlines():
            self.assertIsNone(PLAN_APPROVE_RE.match(line), line)

    def test_submit_with_no_answers_says_no_changes(self):
        out = format_qa_reply(self.qs, {"action": ["submit"]})
        self.assertEqual(out, "[bridge:answers]\nNo changes.")
        for line in out.splitlines():
            self.assertIsNone(PLAN_APPROVE_RE.match(line), line)

    def test_submit_with_proceed_like_option_is_still_not_approval(self):
        qs = [
            {
                "id": "q1",
                "prompt": "Proceed?",
                "options": [{"label": "Proceed", "recommended": False}],
                "multi": False,
            }
        ]
        out = format_qa_reply(qs, {"action": ["submit"], "q1": ["Proceed"]})
        for line in out.splitlines():
            self.assertIsNone(PLAN_APPROVE_RE.match(line), line)

    def test_free_reply_blank_returns_continue(self):
        self.assertEqual(
            format_qa_reply(self.qs, {"action": ["free_reply"], "free_reply_text": ["  "]}),
            "continue",
        )

    def test_free_reply_returns_stripped_text(self):
        self.assertEqual(
            format_qa_reply(
                self.qs, {"action": ["free_reply"], "free_reply_text": ["  hello there  "]}
            ),
            "hello there",
        )


class ReportPageTests(unittest.TestCase):
    def _render(self, status: str, questions: list, raw: str = "## TL;DR\nHello") -> str:
        return render_report_page(
            {
                "task_id": "t1",
                "title": "Card",
                "status": status,
                "raw_markdown": raw,
                "questions": questions,
            },
            card_url="http://localhost/cards/t1",
            still_open=True,
        )

    def test_questions_form_has_three_explicit_actions_and_hint(self):
        page = self._render("NEEDS_INPUT", _questions(1))
        self.assertIn('value="proceed"', page)
        self.assertIn("Approve &amp; Implement", page)
        self.assertIn('value="submit"', page)
        self.assertIn("Submit Answers Only", page)
        self.assertIn('value="proceed_defaults"', page)
        self.assertIn("Use Defaults &amp; Implement", page)
        self.assertIn("Submitting answers does not approve implementation.", page)
        # The old ambiguous label is gone.
        self.assertNotIn("Submit Answers &amp; Resume", page)

    def test_submit_button_precedes_proceed_in_dom_for_enter_key_safety(self):
        page = self._render("NEEDS_INPUT", _questions(1))
        # The first submit button in the DOM is the non-approving action, so
        # pressing Enter in a note field cannot approve implementation.
        self.assertLess(page.index('value="submit"'), page.index('value="proceed"'))
        self.assertIn('style="order:1">Approve &amp; Implement', page)
        self.assertIn('style="order:2">Submit Answers Only', page)
        self.assertIn('style="order:3">Use Defaults &amp; Implement', page)

    def test_no_questions_free_reply_panel_still_works(self):
        page = self._render("NEEDS_INPUT", [])
        self.assertIn('name="free_reply_text"', page)
        self.assertIn('value="free_reply"', page)
        self.assertIn("No structured <code>QUESTIONS:</code> block was found", page)
        self.assertNotIn("Your Decisions", page)

    def test_done_panel_is_unchanged(self):
        page = self._render("DONE", [])
        self.assertIn("Review Actions", page)
        self.assertIn('value="audit"', page)
        self.assertIn('value="mark_done"', page)
        # Audits are requested on demand; there is no Auditing column to send to.
        self.assertIn("🔍 Run Audit", page)
        self.assertNotIn("Send to Auditing", page)
        self.assertIn("Mark Done", page)


class ProseQuestionsTests(unittest.TestCase):
    def test_prose_after_header_becomes_free_text_question(self):
        src = (
            "## TL;DR\nPlease choose.\n\n"
            "QUESTIONS:\n"
            "Which deployment should we target for the rollout?\n"
            "\n"
            "STATUS: NEEDS_INPUT\n"
        )
        cleaned, qs = extract_questions(src)
        self.assertEqual(len(qs), 1)
        self.assertEqual(
            qs[0]["prompt"], "Which deployment should we target for the rollout?"
        )
        self.assertEqual(qs[0]["options"], [])
        self.assertNotIn("Which deployment", cleaned)
        self.assertIn("STATUS: NEEDS_INPUT", cleaned)

    def test_prose_skips_leading_blank_lines(self):
        src = "QUESTIONS:\n\n\n   \nPick a database.\n\nSTATUS: NEEDS_INPUT\n"
        _, qs = extract_questions(src)
        self.assertEqual(len(qs), 1)
        self.assertEqual(qs[0]["prompt"], "Pick a database.")

    def test_prose_paragraph_is_joined_and_truncated(self):
        long_prose = " ".join(["word"] * 200)  # 999 chars
        src = f"QUESTIONS:\n{long_prose}\n\nSTATUS: NEEDS_INPUT\n"
        _, qs = extract_questions(src)
        self.assertEqual(len(qs), 1)
        self.assertLessEqual(len(qs[0]["prompt"]), 500)
        self.assertTrue(qs[0]["prompt"].endswith("…"))

    def test_intro_paragraph_before_marker_list_is_not_prose(self):
        src = (
            "QUESTIONS:\n"
            "Here is some context without a question mark.\n"
            "\n"
            "1. Which database?\n"
            "   - Postgres\n"
            "   - SQLite\n"
            "\n"
            "STATUS: NEEDS_INPUT\n"
        )
        cleaned, qs = extract_questions(src)
        self.assertEqual(len(qs), 1)
        self.assertEqual(qs[0]["prompt"], "Which database?")
        self.assertEqual([o["label"] for o in qs[0]["options"]], ["Postgres", "SQLite"])
        self.assertNotIn("Here is some context", cleaned)
        self.assertIn("STATUS: NEEDS_INPUT", cleaned)

    def test_prose_stops_at_heading(self):
        src = "QUESTIONS:\nWhich mode?\n## Notes\nSome notes here.\n"
        cleaned, qs = extract_questions(src)
        self.assertEqual(len(qs), 1)
        self.assertEqual(qs[0]["prompt"], "Which mode?")
        self.assertIn("## Notes", cleaned)
        self.assertIn("Some notes here.", cleaned)

    def test_prose_stops_at_next_questions_header(self):
        src = (
            "QUESTIONS:\nFirst free-form?\n"
            "QUESTIONS:\n1. Second numbered?\n   - Yes\n"
        )
        cleaned, qs = extract_questions(src)
        self.assertEqual(len(qs), 2)
        self.assertEqual(qs[0]["prompt"], "First free-form?")
        self.assertEqual(qs[1]["prompt"], "Second numbered?")
        self.assertEqual([o["label"] for o in qs[1]["options"]], ["Yes"])
        self.assertNotIn("First free-form?", cleaned)

    def test_empty_block_stays_empty(self):
        src = "QUESTIONS:\n\nSTATUS: NEEDS_INPUT\n"
        cleaned, qs = extract_questions(src)
        self.assertEqual(qs, [])
        self.assertIn("QUESTIONS:", cleaned)

    def test_numbered_and_bulleted_parsing_is_unchanged(self):
        src = (
            "QUESTIONS:\n"
            "1. Remove dead handlers?\n"
            "   - Remove both files [recommended]\n"
            "   - Keep and wire them\n"
            "\n"
            "QUESTIONS:\n"
            "- Second question?\n"
            "  - Alpha\n"
            "  - Beta\n"
        )
        _, qs = extract_questions(src)
        self.assertEqual([q["prompt"] for q in qs], ["Remove dead handlers?", "Second question?"])
        self.assertEqual(
            [o["label"] for o in qs[0]["options"]], ["Remove both files", "Keep and wire them"]
        )
        self.assertTrue(qs[0]["options"][0]["recommended"])
        self.assertEqual([o["label"] for o in qs[1]["options"]], ["Alpha", "Beta"])


if __name__ == "__main__":
    unittest.main()
