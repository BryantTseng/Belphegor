"""Unit tests for report (interactive report & Q&A helpers)."""

import base64
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import report
from report.markdown import contains_mermaid_fence


class ReportUiTests(unittest.TestCase):
    def test_extract_questions_parses_options_recommended_multi_and_freetext(self):
        src = (
            "## TL;DR\nProposed plan.\n\n"
            "QUESTIONS:\n"
            "1. Remove dead handlers?\n"
            "   - Remove both files [recommended]\n"
            "   - Keep and wire them\n"
            "2. Extra checks to run? [multi]\n"
            "   - clippy\n"
            "   - fmt\n"
            "3. Any deployment notes?\n"
            "\nTrailing text."
        )
        cleaned, qs = report.extract_questions(src)
        self.assertNotIn("QUESTIONS:", cleaned)
        self.assertIn("## TL;DR", cleaned)
        self.assertIn("Trailing text.", cleaned)
        self.assertEqual(len(qs), 3)

        self.assertEqual(qs[0]["id"], "q1")
        self.assertFalse(qs[0]["multi"])
        self.assertEqual(
            qs[0]["options"],
            [
                {"label": "Remove both files", "recommended": True},
                {"label": "Keep and wire them", "recommended": False},
            ],
        )
        self.assertTrue(qs[1]["multi"])
        self.assertEqual(len(qs[1]["options"]), 2)
        self.assertEqual(qs[2]["options"], [])

    def test_extract_questions_keeps_multi_on_wrapped_prompt(self):
        src = (
            "QUESTIONS:\n"
            "1. Which checks should run? [multi]\n"
            "   and should they block?\n"
            "   - clippy\n"
            "   - fmt\n"
        )
        _, qs = report.extract_questions(src)
        self.assertEqual(len(qs), 1)
        self.assertTrue(qs[0]["multi"])
        self.assertEqual(qs[0]["prompt"], "Which checks should run? and should they block?")
        self.assertEqual([o["label"] for o in qs[0]["options"]], ["clippy", "fmt"])

    def test_extract_questions_tolerates_header_variants(self):
        variants = {
            "singular": "QUESTION:\n1. Question?\n   - Alpha\n   - Beta\n",
            "markdown heading": "## QUESTIONS:\n1. Question?\n   - Alpha\n   - Beta\n",
            "bold": "**QUESTIONS:**\n1. Question?\n   - Alpha\n   - Beta\n",
            "no colon": "QUESTIONS\n1. Question?\n   - Alpha\n   - Beta\n",
        }
        for name, src in variants.items():
            with self.subTest(name=name):
                cleaned, qs = report.extract_questions(src)
                self.assertEqual(len(qs), 1, name)
                self.assertEqual(qs[0]["prompt"], "Question?", name)
                self.assertEqual([o["label"] for o in qs[0]["options"]], ["Alpha", "Beta"], name)
                self.assertNotIn("Alpha", cleaned, name)

    def test_extract_questions_tolerates_option_marker_and_indent_variants(self):
        src = (
            "QUESTIONS:\n"
            "1. Numbered?\n"
            "   1. Option one\n"
            "   2) Option two\n"
            "2. One-space and tab?\n"
            " - One space\n"
            "\t- Tab indented\n"
        )
        _, qs = report.extract_questions(src)
        self.assertEqual(len(qs), 2)
        self.assertEqual([o["label"] for o in qs[0]["options"]], ["Option one", "Option two"])
        self.assertEqual([o["label"] for o in qs[1]["options"]], ["One space", "Tab indented"])

    def test_extract_questions_lettered_options(self):
        src = "QUESTIONS:\n1. Pick?\n   A) Alpha\n   b. Beta\n"
        _, qs = report.extract_questions(src)
        self.assertEqual(len(qs), 1)
        self.assertEqual([o["label"] for o in qs[0]["options"]], ["Alpha", "Beta"])

    def test_extract_questions_unindented_bullets_after_numbered_question(self):
        src = (
            "QUESTIONS:\n"
            "1. First?\n"
            "- Alpha [recommended]\n"
            "- Beta\n"
            "2. Second?\n"
            "* Gamma\n"
        )
        _, qs = report.extract_questions(src)
        self.assertEqual([q["prompt"] for q in qs], ["First?", "Second?"])
        self.assertEqual([o["label"] for o in qs[0]["options"]], ["Alpha", "Beta"])
        self.assertTrue(qs[0]["options"][0]["recommended"])
        self.assertEqual([o["label"] for o in qs[1]["options"]], ["Gamma"])

    def test_extract_questions_preserves_bullet_questions(self):
        src = (
            "QUESTIONS:\n"
            "- First question?\n"
            "  - Alpha\n"
            "  - Beta\n"
            "- Second question?\n"
            "  - Gamma\n"
        )
        _, qs = report.extract_questions(src)
        self.assertEqual([q["prompt"] for q in qs], ["First question?", "Second question?"])
        self.assertEqual([o["label"] for o in qs[0]["options"]], ["Alpha", "Beta"])
        self.assertEqual([o["label"] for o in qs[1]["options"]], ["Gamma"])

    def test_extract_questions_does_not_swallow_status_or_prose(self):
        src = (
            "QUESTIONS:\n"
            "1. Keep going?\n"
            "   - Yes\n"
            "\n"
            "Some trailing prose.\n"
            "STATUS: NEEDS_INPUT\n"
        )
        cleaned, qs = report.extract_questions(src)
        self.assertEqual(len(qs), 1)
        self.assertIn("Some trailing prose.", cleaned)
        self.assertIn("STATUS: NEEDS_INPUT", cleaned)

    def test_sign_and_verify_report_link(self):
        url = report.report_link("http://127.0.0.1:8787", "sec", "123", "456")
        self.assertIn("/report?", url)
        sig = url.split("s=")[-1]
        self.assertTrue(report.verify_report_sig("sec", "123", "456", sig))
        self.assertFalse(report.verify_report_sig("sec", "123", "999", sig))
        self.assertFalse(report.verify_report_sig("wrong", "123", "456", sig))

    def test_save_and_load_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "reports"
            report.save_report(
                rdir,
                {
                    "task_id": "t1",
                    "comment_id": "c1",
                    "title": "Test card",
                    "raw_markdown": "## TL;DR\nDone.",
                    "questions": [],
                },
            )
            loaded = report.load_report(rdir, "t1", "c1")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["title"], "Test card")
            latest = report.load_report(rdir, "t1")
            self.assertIsNotNone(latest)
            self.assertEqual(latest["comment_id"], "c1")

    def test_load_report_exact_miss_does_not_return_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "reports"
            report.save_report(
                rdir,
                {"task_id": "t1", "comment_id": "c1", "title": "Old", "questions": []},
            )
            self.assertIsNone(report.load_report(rdir, "t1", "missing"))
            self.assertEqual(report.load_report(rdir, "t1")["comment_id"], "c1")

    def test_format_board_summary_short_vs_questions_vs_long(self):
        short = report.format_board_summary("All good.", [], "http://r/1", "DONE")
        self.assertEqual(short, "All good.\n\n[📊 Open report](http://r/1)")

        qs = [{"id": "q1", "prompt": "Proceed with A?", "options": [], "multi": False}]
        with_q = report.format_board_summary("## TL;DR\nPlan.", qs, "http://r/2", "NEEDS_INPUT")
        lines = with_q.splitlines()
        # Plain-text header, then the excerpt, previews, and the action link.
        self.assertEqual(lines[0], "### 📊 Report ready — 1 question")
        self.assertEqual(lines[1], "")
        self.assertEqual(lines[2], "Plan.")
        self.assertEqual(lines[3], "")
        self.assertIn("- 1. Proceed with A?", with_q)
        self.assertIn("[📝 Answer 1 question](http://r/2)", with_q)
        # The excerpt survives before the previews; the marker itself does not.
        self.assertLess(with_q.index("Plan."), with_q.index("- 1. Proceed with A?"))
        self.assertNotIn("TL;DR", with_q)
        self.assertNotEqual(with_q.strip(), "[📝 Answer 1 question](http://r/2)")

        long_md = "Summary line.\n\n" + "\n".join(f"Line {i}" for i in range(40))
        long_sum = report.format_board_summary(long_md, [], "http://r/3", "DONE")
        self.assertEqual(
            long_sum,
            "### ✅ DONE — full report ready for review\n\n"
            "Summary line.\n\n"
            "[📊 Open report](http://r/3)",
        )
        # The first paragraph is the compact excerpt; later lines stay in the report.
        self.assertIn("Summary line.", long_sum)
        self.assertNotIn("Line 0", long_sum)
        self.assertLess(len(long_sum), len(long_md))

    def test_markdown_to_html_tables_mermaid_and_xss_escape(self):
        md = (
            "# Title <script>alert(1)</script>\n\n"
            "| File | Status |\n"
            "| --- | --- |\n"
            "| `a.py` | **OK** |\n\n"
            "```mermaid\nflowchart LR\n  A --> B\n```\n"
        )
        out = report.markdown_to_html(md)
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("<table>", out)
        self.assertIn("<code>a.py</code>", out)
        self.assertIn("<strong>OK</strong>", out)
        self.assertIn('<pre class="mermaid">', out)

    def test_markdown_to_html_renders_inline_image(self):
        md = "Screenshot: ![arch](/api/kanban/attachment?id=att1&inline=1)"
        out = report.markdown_to_html(md)
        self.assertIn("<img", out)
        self.assertIn('src="/api/kanban/attachment?id=att1&amp;inline=1"', out)
        self.assertIn('alt="arch"', out)
        self.assertIn('loading="lazy"', out)
        self.assertIn('decoding="async"', out)
        self.assertIn('referrerpolicy="no-referrer"', out)
        self.assertNotIn("![", out)

        remote = report.markdown_to_html("![logo](https://cdn.example.com/logo.png)")
        self.assertIn('<img src="https://cdn.example.com/logo.png" alt="logo"', remote)

    def test_markdown_to_html_rejects_unsafe_image_sources(self):
        cases = (
            ("javascript", "![js](javascript:alert(1))", "js"),
            ("data-svg", "![svg](data:image/svg+xml;base64,PHN2Zy8+)", "svg"),
            ("protocol-relative", "![pr](//evil.example/x.png)", "pr"),
            ("backslash-authority", "![bs](/\\evil.example/x.png)", "bs"),
        )
        for name, md, alt in cases:
            with self.subTest(name=name):
                out = report.markdown_to_html(md)
                self.assertNotIn("<img", out)
                self.assertNotIn("evil.example", out)
                self.assertIn(alt, out)

    def test_markdown_to_html_escapes_image_alt(self):
        out = report.markdown_to_html('![a "quote" <tag>](/img/x.png)')
        self.assertIn('alt="a &quot;quote&quot; &lt;tag&gt;"', out)
        self.assertNotIn("<tag>", out)

    def test_markdown_to_html_image_inside_code_stays_literal(self):
        out = report.markdown_to_html("`![x](/a.png)`")
        self.assertNotIn("<img", out)
        self.assertIn("![x](/a.png)", out)

    def test_markdown_to_html_autolinks_bare_pr_announcement(self):
        url = "https://github.com/BryantTseng/Belphegor/pull/39"
        out = report.markdown_to_html(f"🔗 Pull request: {url}")
        self.assertIn(
            f'<a href="{url}" target="_blank" rel="noopener">{url}</a>',
            out,
        )

    def test_markdown_to_html_autolink_escapes_query_string(self):
        out = report.markdown_to_html("https://x.example/p?b=1&c=2")
        self.assertIn('href="https://x.example/p?b=1&amp;c=2"', out)
        self.assertIn(">https://x.example/p?b=1&amp;c=2</a>", out)

    def test_markdown_to_html_autolink_skips_code_links_and_images(self):
        code = report.markdown_to_html("`https://x.example`")
        self.assertNotIn("<a ", code)
        self.assertIn("https://x.example", code)

        link = report.markdown_to_html("[label](https://x.example)")
        self.assertEqual(link.count("<a "), 1)
        self.assertIn(">label</a>", link)
        self.assertNotIn(">https://x.example</a>", link)

        image = report.markdown_to_html("![alt](https://cdn.example/x.png)")
        self.assertIn("<img", image)
        self.assertNotIn("<a ", image)

    def test_markdown_to_html_autolink_keeps_emphasis_wrappers(self):
        bold = report.markdown_to_html("**https://x.example**")
        self.assertIn("<strong><a ", bold)
        self.assertIn("</a></strong>", bold)

        italic = report.markdown_to_html("*https://x.example*")
        self.assertIn("<em><a ", italic)
        self.assertIn("</a></em>", italic)

    def test_markdown_to_html_autolink_trims_trailing_punctuation(self):
        out = report.markdown_to_html("https://x.example/a).")
        self.assertIn(
            '<a href="https://x.example/a" target="_blank" rel="noopener">'
            "https://x.example/a</a>).",
            out,
        )

        out = report.markdown_to_html(
            "https://x.example/a, https://x.example/b; https://x.example/c."
        )
        self.assertIn(">https://x.example/a</a>, ", out)
        self.assertIn(">https://x.example/b</a>; ", out)
        self.assertIn(">https://x.example/c</a>.</p>", out)

    def test_markdown_to_html_autolink_preserves_balanced_parens(self):
        out = report.markdown_to_html("https://en.wikipedia.org/wiki/Foo_(bar).")
        self.assertIn(
            'href="https://en.wikipedia.org/wiki/Foo_(bar)"',
            out,
        )
        self.assertIn(">https://en.wikipedia.org/wiki/Foo_(bar)</a>.", out)

    def test_markdown_to_html_autolink_rejects_unsafe_or_hostless_urls(self):
        for raw in (
            "javascript:alert(1)",
            "data:text/html,<b>x</b>",
            "file:///etc/passwd",
            "//evil.example/x",
            "https://",
            "https:///nohost",
        ):
            with self.subTest(raw=raw):
                out = report.markdown_to_html(raw)
                self.assertNotIn("<a ", out)

    def test_markdown_to_html_autolink_escapes_script_and_attributes(self):
        out = report.markdown_to_html(
            "https://x.example/<script>alert(1)</script>"
        )
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)
        self.assertEqual(out.count("<a "), 1)

        injected = report.markdown_to_html(
            'https://x.example/foo" onmouseover="alert(1)'
        )
        self.assertEqual(injected.count("<a "), 1)
        self.assertIn(
            '<a href="https://x.example/foo" target="_blank" rel="noopener">'
            "https://x.example/foo</a>",
            injected,
        )
        self.assertNotIn(' onmouseover="alert', injected)

    @staticmethod
    def _diagram_src(out: str) -> str | None:
        m = re.search(r'src="(data:image/svg\+xml;base64,[^"]+)"', out)
        return m.group(1) if m else None

    @staticmethod
    def _decode_svg(src: str) -> str:
        return base64.b64decode(src.split(",", 1)[1]).decode("utf-8")

    def test_markdown_to_html_inlines_fenced_svg_as_data_uri(self):
        md = (
            "Look:\n\n"
            '```svg\n<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
            '<circle cx="5" cy="5" r="4"/></svg>\n```\n'
        )
        out = report.markdown_to_html(md)
        self.assertIn('<div class="diagram-wrap">', out)
        self.assertIn('class="diagram-img"', out)
        self.assertNotIn("<pre><code", out)
        src = self._diagram_src(out)
        self.assertIsNotNone(src)
        svg = self._decode_svg(src)
        self.assertIn("<svg", svg)
        self.assertIn("circle", svg)

    def test_diagram_design_full_document_extracts_svg(self):
        doc = (
            "<!doctype html><html><head><style>body{}</style></head><body>"
            "<h1>Diagram</h1><script>alert('x')</script>"
            '<svg xmlns="http://www.w3.org/2000/svg"><rect width="20" height="20"/></svg>'
            "<p>footer</p></body></html>"
        )
        out = report.markdown_to_html(f"```diagram-design\n{doc}\n```\n")
        self.assertIn('<div class="diagram-wrap">', out)
        self.assertNotIn("<h1", out)
        self.assertNotIn("footer", out)
        self.assertNotIn("<script", out)
        svg = self._decode_svg(self._diagram_src(out))
        self.assertIn("<svg", svg)
        self.assertIn("rect", svg)

    def test_diagram_fence_rejects_trailing_html_breakout(self):
        # Trailing HTML / foreign-content child markup must never become live
        # page markup: either the XML parser rejects it (junk after the root) and
        # we fall back to escaped code, or it is sealed inside the data-URI image.
        variants = (
            '<svg></svg><form action="https://evil.example"><input name=pw></form></svg>',
            '<svg></svg><style>body{display:none}</style></svg>',
            '<svg><div><form action="https://evil.example"><input name="pw"/></form></div></svg>',
            '<svg><p>hi</p><form action="https://x"><input name="pw"/></form></svg>',
            '<svg><table><tr><td><form action="https://x"></form></td></tr></table></svg>',
        )
        for raw in variants:
            out = report.markdown_to_html(f"```svg\n{raw}\n```\n")
            self.assertNotIn("<form", out, raw)
            self.assertNotIn("<input", out, raw)
            self.assertNotIn("<style", out, raw)
            self.assertNotIn('action="', out, raw)

    def test_diagram_fence_neutralizes_active_content(self):
        # SVG-as-img cannot execute scripts or follow schemes; these asserts are
        # defense-in-depth on the decoded data-URI payload.
        raws = (
            "<svg><script>alert(1)</script></svg>",
            '<svg onload="alert(1)"><rect/></svg>',
            '<svg><a href="javascript:alert(1)"/></svg>',
            '<svg><a href="&#106;avascript:alert(1)"/></svg>',
            '<svg><a href="&#x6a;avascript:&#9;alert(1)"/></svg>',
            '<svg><a href="data:text/html,<b>x</b>"/></svg>',
        )
        for raw in raws:
            out = report.markdown_to_html(f"```svg\n{raw}\n```\n")
            src = self._diagram_src(out)
            if src is None:
                self.assertIn("<pre><code", out, raw)
                continue
            decoded = self._decode_svg(src).lower()
            for token in ("javascript:", "onload=", "data:text/html"):
                self.assertNotIn(token, decoded, f"{token!r} in {raw!r}")

    def test_diagram_img_src_preserves_safe_fragment_refs(self):
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10" role="img" aria-label="ok">'
            "<title>t</title><desc>d</desc>"
            '<defs><clipPath id="clip"><rect width="9" height="9"/></clipPath></defs>'
            '<rect width="9" height="9" clip-path="url(#clip)" style="fill:red"/>'
            '<use href="#clip"/></svg>'
        )
        src = report._diagram_img_src(svg)
        self.assertIsNotNone(src)
        self.assertTrue(src.startswith("data:image/svg+xml;base64,"))
        decoded = self._decode_svg(src)
        self.assertIn("<svg", decoded)
        self.assertIn('href="#clip"', decoded)
        self.assertIn('clip-path="url(#clip)"', decoded)
        self.assertIn('role="img"', decoded)
        self.assertIn("viewBox", decoded)
        self.assertIn('style="fill:red"', decoded)

    def test_diagram_img_src_rejects_bad_inputs(self):
        for text in ("no svg here <div>hi</div>", "<svg><rect/>", "<svg></svg><form></form></svg>"):
            self.assertIsNone(report._diagram_img_src(text), text)
        huge = "<svg>" + "x" * (2 * 1024 * 1024) + "</svg>"
        self.assertIsNone(report._diagram_img_src(huge))

    def test_diagram_img_src_adds_svg_namespace_when_missing(self):
        src = report._diagram_img_src('<svg viewBox="0 0 4 4"><rect width="4" height="4"/></svg>')
        self.assertIsNotNone(src)
        decoded = self._decode_svg(src)
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', decoded)
        self.assertIn("<svg", decoded)
        self.assertNotIn("ns0:", decoded)

    def test_diagram_payload_strips_script_and_foreignobject(self):
        raw = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            "<script>alert(1)</script>"
            '<foreignObject><div xmlns="http://www.w3.org/1999/xhtml">x</div></foreignObject>'
            '<rect width="4" height="4"/></svg>'
        )
        src = report._diagram_img_src(raw)
        self.assertIsNotNone(src)
        decoded = self._decode_svg(src).lower()
        self.assertNotIn("<script", decoded)
        self.assertNotIn("foreignobject", decoded)
        self.assertIn("rect", decoded)

    def test_diagram_fence_handles_deep_nesting_without_crashing(self):
        depth = 6000
        raw = "<svg>" + "<g>" * depth + "<rect/>" + "</g>" * depth + "</svg>"
        self.assertIsNone(report._diagram_img_src(raw))
        out = report.markdown_to_html(f"```svg\n{raw}\n```\n")
        # Must not raise; deep nesting falls back to escaped code (or inlines).
        self.assertTrue('<div class="diagram-wrap">' in out or "<pre><code" in out)
        self.assertNotIn("<script", out)
        self.assertNotIn("onload=", out)

    def test_diagram_fence_regressions_still_hold(self):
        single = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 4 4"><rect/></svg>'
        out_single = report.markdown_to_html(f"```svg\n{single}\n```\n")
        self.assertIn('<div class="diagram-wrap">', out_single)
        self.assertIn("data:image/svg+xml;base64,", out_single)

        nested = '<svg xmlns="http://www.w3.org/2000/svg"><svg><rect/></svg><circle/></svg>'
        out_nested = report.markdown_to_html(f"```svg\n{nested}\n```\n")
        self.assertIn('<div class="diagram-wrap">', out_nested)
        self.assertIn("data:image/svg+xml;base64,", out_nested)
        decoded = self._decode_svg(self._diagram_src(out_nested))
        self.assertEqual(decoded.count("<svg"), 2)

        out_bad = report.markdown_to_html("```svg\n<svg><rect/>\n```\n")
        self.assertIn("<pre><code", out_bad)
        self.assertNotIn("diagram-wrap", out_bad)

    def test_markdown_to_html_svg_fence_without_svg_falls_back(self):
        out = report.markdown_to_html("```svg\nnot really svg <div>hi</div>\n```\n")
        self.assertIn("<pre><code", out)
        self.assertNotIn("diagram-wrap", out)

    def test_markdown_to_html_mermaid_and_plain_code_unchanged(self):
        md = "```mermaid\nflowchart LR\n A-->B\n```\n\n```python\nprint('hi')\n```\n"
        out = report.markdown_to_html(md)
        self.assertIn('<pre class="mermaid">', out)
        self.assertIn('<pre><code class="lang-python">', out)
        self.assertNotIn("diagram-wrap", out)

    def test_format_qa_reply_and_render_report_page(self):
        qs = [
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
        reply = report.format_qa_reply(qs, {"action": ["submit"], "q1": ["Beta"], "q2_note": ["Ship it"]})
        self.assertEqual(reply, "[bridge:answers]\n1. Beta\n2. Ship it")

        defaults = report.format_qa_reply(qs, {"action": ["proceed_defaults"]})
        self.assertEqual(defaults.splitlines()[0], "do it")
        self.assertIn("Use defaults:", defaults)
        self.assertIn("1. Alpha", defaults)

        html_page = report.render_report_page(
            {
                "task_id": "t1",
                "title": "Card 1",
                "status": "NEEDS_INPUT",
                "raw_markdown": "## TL;DR\nHello",
                "questions": qs,
                "attachments": [{"name": "arch.png", "url": "http://localhost:3000/att/arch.png"}],
            },
            card_url="http://localhost:3000/cards/t1",
            still_open=True,
        )
        self.assertIn("Approve &amp; Implement", html_page)
        self.assertIn("Submit Answers Only", html_page)
        self.assertIn("Use Defaults &amp; Implement", html_page)
        self.assertIn("Submitting answers does not approve implementation.", html_page)
        self.assertIn("arch.png", html_page)
        self.assertIn("Recommended", html_page)

    def test_report_page_honours_is_image_over_display_name_extension(self):
        image_url = "/api/kanban/attachment?id=x&inline=1"
        escaped_src = image_url.replace("&", "&amp;")
        page = report.render_report_page(
            {
                "task_id": "t-img",
                "title": "Attachment image",
                "status": "DONE",
                "raw_markdown": "Done.",
                "questions": [],
                "attachments": [
                    {
                        "name": "Belphegor icon - dark demon red (512px)",
                        "is_image": True,
                        "url": image_url,
                    }
                ],
            },
            card_url="http://localhost:3000/cards/t-img",
            still_open=True,
        )
        self.assertIn("<img", page)
        self.assertIn(f'src="{escaped_src}"', page)
        self.assertIn("Belphegor icon - dark demon red (512px)", page)
        self.assertNotIn("📎", page)

    def test_report_page_renders_non_image_attachment_as_pill(self):
        page = report.render_report_page(
            {
                "task_id": "t-file",
                "title": "Attachment file",
                "status": "DONE",
                "raw_markdown": "Done.",
                "questions": [],
                "attachments": [
                    {
                        "name": "notes",
                        "is_image": False,
                        "url": "/api/kanban/attachment?id=y",
                    }
                ],
            },
            card_url="http://localhost:3000/cards/t-file",
            still_open=True,
        )
        self.assertIn("📎", page)
        self.assertNotIn("<img", page)

    def test_report_page_hints_when_needs_input_has_no_questions(self):
        page = report.render_report_page(
            {
                "task_id": "t2",
                "title": "Unstructured question",
                "status": "NEEDS_INPUT",
                "raw_markdown": "I need a decision.\n\nQUESTION:\n1. Which one?",
                "questions": [],
            },
            card_url="http://localhost:3000/cards/t2",
            still_open=True,
        )
        self.assertIn("panel-hint", page)
        self.assertIn("No structured <code>QUESTIONS:</code> block was found", page)
        self.assertIn("no quick options", page)
        self.assertIn('name="free_reply_text"', page)
        self.assertNotIn("Your Decisions", page)
        self.assertNotIn("Submit Answers", page)

    def test_format_board_summary_never_leaves_fence_open(self):
        reply = "\n".join(
            [
                "I inspected the screenshot and traced the signal-detection path.",
                "",
                "## TL;DR",
                "",
                "Nothing asks a strategy whether it wants to trade; a backend task "
                "evaluates every Active strategy on each closed candle and only "
                "emits a signal on a confirmed state transition.",
                "",
                "## How a signal is (or isn't) produced",
                "",
                "```mermaid",
                "flowchart LR",
                "  A --> B",
                "  B --> C",
                "  C --> D",
                "  D --> E",
                "```",
                "",
                "More detail after the diagram.",
                "One more trailing line.",
                "Extra detail line 1.",
                "Extra detail line 2.",
                "Extra detail line 3.",
                "Extra detail line 4.",
                "Extra detail line 5.",
                "Extra detail line 6.",
                "Extra detail line 7.",
                "Extra detail line 8.",
                "Extra detail line 9.",
                "Extra detail line 10.",
            ]
        )
        out = report.format_board_summary(reply, [], "http://r/9", "DONE")
        self.assertEqual(out.count("```") % 2, 0)
        self.assertGreater(out.index("Open report"), out.rfind("```"))

    def test_ensure_balanced_fences_closes_open_block(self):
        opened = report.ensure_balanced_fences("a\n```mermaid\nx")
        self.assertEqual(opened.count("```"), 2)
        self.assertTrue(opened.rstrip().endswith("```"))

        balanced = "a\n```\nb\n```\n"
        self.assertEqual(report.ensure_balanced_fences(balanced), balanced)

    def test_ensure_balanced_fences_uses_opening_marker(self):
        tilde = report.ensure_balanced_fences("a\n~~~mermaid\nx")
        self.assertTrue(tilde.rstrip().endswith("~~~"))
        self.assertFalse(tilde.rstrip().endswith("```"))

        backtick = report.ensure_balanced_fences("a\n```mermaid\nx")
        self.assertTrue(backtick.rstrip().endswith("```"))

    def test_format_board_summary_closes_tilde_fence(self):
        reply = "\n".join(
            [
                "I inspected the screenshot and traced the signal-detection path.",
                "",
                "## TL;DR",
                "",
                "Nothing asks a strategy whether it wants to trade; a backend task "
                "evaluates every Active strategy on each closed candle and only "
                "emits a signal on a confirmed state transition.",
                "",
                "## How a signal is (or isn't) produced",
                "",
                "~~~mermaid",
                "flowchart LR",
                "  A --> B",
                "  B --> C",
                "  C --> D",
                "  D --> E",
                "~~~",
                "",
                "More detail after the diagram.",
                "Extra detail line 1.",
                "Extra detail line 2.",
                "Extra detail line 3.",
                "Extra detail line 4.",
                "Extra detail line 5.",
                "Extra detail line 6.",
                "Extra detail line 7.",
                "Extra detail line 8.",
                "Extra detail line 9.",
                "Extra detail line 10.",
            ]
        )
        out = report.format_board_summary(reply, [], "http://r/10", "DONE")
        self.assertEqual(out.count("~~~") % 2, 0)
        self.assertGreater(out.index("Open report"), out.rfind("~~~"))


    def test_report_page_includes_lightbox_overlay_css_and_js(self):
        page = report.render_report_page(
            {
                "task_id": "t9",
                "title": "Zoom me",
                "status": "DONE",
                "raw_markdown": "## TL;DR\nDone.",
                "questions": [],
            },
            card_url="http://localhost:3000/cards/t9",
            still_open=True,
        )
        # Overlay markup (id/class/role) + hint line.
        self.assertIn('id="lightbox"', page)
        self.assertIn('class="lightbox"', page)
        self.assertIn('role="dialog"', page)
        self.assertIn('id="lightbox-stage"', page)
        self.assertIn('id="lightbox-close"', page)
        self.assertIn('id="lightbox-hint"', page)
        self.assertIn("Scroll or +/- to zoom", page)
        self.assertIn("Esc to close", page)
        # CSS block wiring.
        self.assertIn("#lightbox {", page)
        self.assertIn("#lightbox.open", page)
        self.assertIn("#lightbox-stage img", page)
        self.assertIn("cursor: zoom-in", page)
        # Delegated JS wiring, selector and Escape/close handlers.
        self.assertIn(".report-body img, .diagram-img, .mermaid-wrap svg, .att-card img", page)
        self.assertIn("addEventListener('keydown'", page)
        self.assertIn("=== 'Escape'", page)
        self.assertIn("wheel", page)
        # Existing mermaid + close behaviour preserved.
        self.assertIn("mermaid.initialize", page)

    def test_report_page_lightbox_click_guards_are_present(self):
        page = report.render_report_page(
            {
                "task_id": "t9-guards",
                "title": "Zoom guards",
                "status": "DONE",
                "raw_markdown": "Inline shot: ![arch](/api/kanban/attachment?id=att9&inline=1)",
                "questions": [],
            },
            card_url="http://localhost:3000/cards/t9-guards",
            still_open=True,
        )
        # Modified / middle clicks must fall through to the anchor's native
        # open-in-new-tab: the guard returns before preventDefault()/open().
        guard = "if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;"
        self.assertIn(guard, page)
        self.assertIn("e.button !== 0", page)
        for modifier in ("e.metaKey", "e.ctrlKey", "e.shiftKey", "e.altKey"):
            with self.subTest(modifier=modifier):
                self.assertIn(modifier, page)
        click_handler = page[
            page.index("document.addEventListener('click', (e) => {") : page.index("}, true);")
        ]
        self.assertIn(guard, click_handler)
        guard_pos = click_handler.index(guard)
        prevent_pos = click_handler.index("e.preventDefault()", guard_pos)
        open_pos = click_handler.index("open(hit);", prevent_pos)
        # Order inside the delegated handler: guard -> preventDefault -> open.
        self.assertLess(guard_pos, prevent_pos)
        self.assertLess(prevent_pos, open_pos)

    def test_report_page_lightbox_drag_uses_pointer_origin(self):
        page = report.render_report_page(
            {
                "task_id": "t9-drag",
                "title": "Zoom drag",
                "status": "DONE",
                "raw_markdown": "Inline shot: ![arch](/api/kanban/attachment?id=att9&inline=1)",
                "questions": [],
            },
            card_url="http://localhost:3000/cards/t9-drag",
            still_open=True,
        )
        # The pointer origin is recorded on mousedown and the pan flag compares
        # against it, so a pan cannot permanently disable the fit <-> 2x toggle.
        for needle in (
            "originX",
            "originY",
            "originX = e.clientX",
            "originY = e.clientY",
            "Math.abs(e.clientX - originX) > 3",
            "Math.abs(e.clientY - originY) > 3",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, page)
        moved_test = (
            "Math.abs(e.clientX - originX) > 3 || Math.abs(e.clientY - originY) > 3"
        )
        self.assertIn(moved_test, page)
        # Absolute offsets are not used as the drag test (regression lock).
        self.assertNotIn("Math.abs(tx) > 3", page)
        self.assertNotIn("Math.abs(ty) > 3", page)
        # Origin is recorded before the move handler evaluates it.
        self.assertLess(
            page.index("originX = e.clientX"), page.index(moved_test)
        )

    def test_report_body_images_are_zoomable_but_stay_classless(self):
        md = "Inline shot: ![arch](/api/kanban/attachment?id=att9&inline=1)"
        rendered = report.markdown_to_html(md)
        # report/markdown.py stays unchanged: plain body images carry no class.
        img_tag = rendered.split("<img", 1)[1].split(">", 1)[0]
        self.assertNotIn("class=", img_tag)
        page = report.render_report_page(
            {
                "task_id": "t9-img",
                "title": "Zoom body image",
                "status": "DONE",
                "raw_markdown": md,
                "questions": [],
            },
            card_url="http://localhost:3000/cards/t9-img",
            still_open=True,
        )
        # The page's lightbox covers plain body images (and diagrams inside it).
        self.assertIn(".report-body img", page)
        self.assertIn(".report-body img, .diagram-img, .mermaid-wrap svg, .att-card img", page)
        self.assertIn("/api/kanban/attachment?id=att9&amp;inline=1", page)
        # Keyboard zoom (+/-/0) alongside scroll and Esc.
        for needle in (
            "e.key === '+'",
            "e.key === '='",
            "e.key === '-'",
            "e.key === '_'",
            "e.key === '0'",
            "Math.min(8, Math.max(.2,",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, page)

    def test_report_page_renders_pull_requests_and_followups(self):
        url = "https://github.enterprise.example.com/org/repo/pull/7"
        page = report.render_report_page(
            {
                "task_id": "t-pr",
                "title": "PR card",
                "status": "DONE",
                "raw_markdown": "## TL;DR\nDone.",
                "questions": [],
                "pr_links": [{"url": url, "repo": "org/repo", "number": 7}],
                "followups": ["Rotate the deploy key"],
            },
            card_url="http://localhost:3000/cards/t-pr",
            still_open=True,
        )
        self.assertIn("🔗 Pull requests", page)
        self.assertIn(f'href="{url}"', page)
        self.assertIn('target="_blank"', page)
        self.assertIn('rel="noopener noreferrer"', page)
        self.assertIn("org/repo #7", page)
        self.assertIn("Follow-ups", page)
        self.assertIn("Rotate the deploy key", page)

    def test_report_page_rejects_unsafe_pr_links(self):
        good = "https://github.com/o/r/pull/8"
        page = report.render_report_page(
            {
                "task_id": "t-pr2",
                "title": "Unsafe PR",
                "status": "DONE",
                "raw_markdown": "Done.",
                "questions": [],
                "pr_links": ["javascript:alert(1)", good],
            },
            card_url="http://localhost:3000/cards/t-pr2",
            still_open=True,
        )
        self.assertNotIn("javascript:alert(1)", page)
        self.assertIn(f'href="{good}"', page)

    def test_report_page_does_not_duplicate_inline_pr_links(self):
        url = "https://github.com/o/r/pull/9"
        page = report.render_report_page(
            {
                "task_id": "t-pr3",
                "title": "Inline PR",
                "status": "DONE",
                "raw_markdown": f"See {url} for details.",
                "questions": [],
                "pr_links": [url],
            },
            card_url="http://localhost:3000/cards/t-pr3",
            still_open=True,
        )
        self.assertEqual(page.count(f'href="{url}"'), 1)
        self.assertNotIn("🔗 Pull requests", page)

    def test_report_page_renders_diagram_design_block_as_img(self):
        md = (
            "Here is a diagram:\n\n"
            "```diagram-design\n"
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20">'
            '<rect width="20" height="20"/></svg>\n'
            "```\n"
        )
        page = report.render_report_page(
            {
                "task_id": "t10",
                "title": "Diagram card",
                "status": "DONE",
                "raw_markdown": md,
                "questions": [],
            },
            card_url="http://localhost:3000/cards/t10",
            still_open=True,
        )
        self.assertIn('<div class="diagram-wrap">', page)
        self.assertIn('class="diagram-img"', page)
        self.assertIn("data:image/svg+xml;base64,", page)


class ContainsMermaidFenceTests(unittest.TestCase):
    """The runner warns on new mermaid fences without changing rendering."""

    def test_backtick_fence(self):
        self.assertTrue(
            contains_mermaid_fence("```mermaid\nflowchart LR\n  A --> B\n```\n")
        )

    def test_tilde_fence(self):
        self.assertTrue(contains_mermaid_fence("~~~mermaid\nflowchart LR\n~~~\n"))

    def test_uppercase_language_tag(self):
        self.assertTrue(contains_mermaid_fence("```MERMAID\nsequenceDiagram\n```\n"))

    def test_indented_fence_with_trailing_info(self):
        self.assertTrue(
            contains_mermaid_fence('  ```Mermaid title="diagram"\nflowchart LR\n```\n')
        )

    def test_longer_fence_runs(self):
        self.assertTrue(contains_mermaid_fence("````mermaid\nflowchart LR\n````\n"))

    def test_prose_mention_is_not_a_fence(self):
        self.assertFalse(
            contains_mermaid_fence(
                "The mermaid diagram below was replaced by an inline SVG render.\n"
                "See the mermaid section for history."
            )
        )

    def test_other_languages_are_not_flagged(self):
        self.assertFalse(contains_mermaid_fence("```svg\n<svg><rect/></svg>\n```\n"))
        self.assertFalse(
            contains_mermaid_fence("```diagram-design\n<svg><rect/></svg>\n```\n")
        )

    def test_mermaid_prefixed_language_is_not_flagged(self):
        self.assertFalse(contains_mermaid_fence("```mermaidjs\nflowchart LR\n```\n"))

    def test_existing_rendering_still_converts_mermaid(self):
        out = report.markdown_to_html("```mermaid\nflowchart LR\n A-->B\n```\n")
        self.assertIn('<pre class="mermaid">', out)


if __name__ == "__main__":
    unittest.main()
