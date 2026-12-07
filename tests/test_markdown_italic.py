"""Word-bounded underscore italics (``_Why:_``) without eating snake_case."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from report.markdown import _render_inline, markdown_to_html  # noqa: E402


class UnderscoreItalicTests(unittest.TestCase):
    def test_why_prefix_renders_as_italics(self):
        self.assertEqual(
            markdown_to_html("_Why:_ push the branch"),
            "<p><em>Why:</em> push the branch</p>",
        )

    def test_why_prefix_inside_heading(self):
        self.assertEqual(
            markdown_to_html("### _Why:_ push the branch"),
            "<h3><em>Why:</em> push the branch</h3>",
        )

    def test_multiple_italic_spans_on_one_line(self):
        self.assertEqual(
            markdown_to_html("_one_ and _two_"),
            "<p><em>one</em> and <em>two</em></p>",
        )

    def test_snake_case_is_not_italic(self):
        out = markdown_to_html("Use snake_case_name here")
        self.assertNotIn("<em>", out)
        self.assertIn("snake_case_name", out)

    def test_double_underscore_is_not_italic(self):
        self.assertNotIn("<em>", markdown_to_html("__not italic__"))

    def test_bare_or_edge_underscores_are_not_italic(self):
        for text in ("_private", "private_", "a_b", "_", "__"):
            with self.subTest(text=text):
                self.assertNotIn("<em>", markdown_to_html(text))

    def test_italic_span_does_not_cross_lines(self):
        self.assertNotIn("<em>", _render_inline("_start\nend_"))

    def test_asterisk_italics_still_work(self):
        self.assertEqual(markdown_to_html("*italic*"), "<p><em>italic</em></p>")

    def test_underscores_inside_code_spans_stay_literal(self):
        self.assertEqual(markdown_to_html("`_Why:_`"), "<p><code>_Why:_</code></p>")

    def test_escaped_markup_inside_italic_is_not_live_html(self):
        out = markdown_to_html("_<script>alert(1)</script>_")
        self.assertNotIn("<script>", out)
        self.assertIn("<em>&lt;script&gt;alert(1)&lt;/script&gt;</em>", out)


if __name__ == "__main__":
    unittest.main()
