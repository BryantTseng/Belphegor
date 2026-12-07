"""Stashed inline tokens must resolve even when they nest (code inside links)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from belphegor import approvals  # noqa: E402
from report.markdown import markdown_to_html  # noqa: E402


class NestedTokenTests(unittest.TestCase):
    def test_code_span_inside_link_label_is_resolved(self):
        out = markdown_to_html("[✅ Approve `gh`](http://x/access?i=gh)")
        self.assertIn("<code>gh</code>", out)
        self.assertNotIn("TOK", out)
        self.assertNotIn("\x00", out)

    def test_access_block_has_no_placeholder_leak(self):
        block = approvals.access_request_block(
            "t1", "c1", ["gh", "aws:prod"], reason="Need to ship."
        )
        out = markdown_to_html(block)
        self.assertNotIn("TOK", out)
        self.assertNotIn("\x00", out)
        self.assertEqual(out.count("<code>gh</code>"), 2)  # heading + Approve button

    def test_code_span_inside_image_alt_is_resolved(self):
        out = markdown_to_html("![`alt`](https://example.com/a.png)")
        self.assertNotIn("TOK", out)
        self.assertNotIn("\x00", out)
        self.assertIn('src="https://example.com/a.png"', out)


if __name__ == "__main__":
    unittest.main()
