"""Unit tests for the standalone attachment preview renderer."""

from __future__ import annotations

import html
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

from belphegor.web import attachment_preview  # noqa: E402


class TestIsTextPreviewType(unittest.TestCase):
    def test_textish_types_get_a_preview(self):
        for mime in (
            "application/json",
            "application/xml",
            "application/javascript",
            "application/x-yaml",
            "text/csv",
            "text/markdown",
            "text/x-python",
            "text/csv; charset=utf-8",
            "application/json; charset=utf-8",
        ):
            with self.subTest(mime=mime):
                self.assertTrue(attachment_preview.is_text_preview_type(mime))

    def test_native_and_binary_types_do_not(self):
        for mime in (
            "",
            "text/plain",
            "text/plain; charset=utf-8",
            "image/png",
            "application/pdf",
            "application/octet-stream",
            "application/zip",
        ):
            with self.subTest(mime=mime):
                self.assertFalse(attachment_preview.is_text_preview_type(mime))


class TestPreviewText(unittest.TestCase):
    def test_decodes_utf8(self):
        text, truncated = attachment_preview.preview_text("héllo".encode("utf-8"))
        self.assertEqual(text, "héllo")
        self.assertFalse(truncated)

    def test_invalid_utf8_is_replaced(self):
        text, truncated = attachment_preview.preview_text(b"ok \xff done")
        self.assertEqual(text, "ok \ufffd done")
        self.assertFalse(truncated)

    def test_truncation_caps_characters_and_flags(self):
        text, truncated = attachment_preview.preview_text(b"a" * 100, max_chars=10)
        self.assertEqual(text, "a" * 10)
        self.assertTrue(truncated)

    def test_exact_cap_is_not_truncated(self):
        text, truncated = attachment_preview.preview_text(b"abcd", max_chars=4)
        self.assertEqual(text, "abcd")
        self.assertFalse(truncated)

    def test_zero_cap(self):
        text, truncated = attachment_preview.preview_text(b"abc", max_chars=0)
        self.assertEqual(text, "")
        self.assertTrue(truncated)

    def test_default_cap_is_large_but_bounded(self):
        self.assertEqual(attachment_preview.MAX_PREVIEW_CHARS, 200_000)
        payload = ("x" * (attachment_preview.MAX_PREVIEW_CHARS + 5)).encode("utf-8")
        text, truncated = attachment_preview.preview_text(payload)
        self.assertTrue(truncated)
        self.assertEqual(len(text), attachment_preview.MAX_PREVIEW_CHARS)


class TestHumanSize(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(attachment_preview.human_size(0), "0 B")
        self.assertEqual(attachment_preview.human_size(1023), "1023 B")
        self.assertEqual(attachment_preview.human_size(2048), "2.0 KB")
        self.assertEqual(attachment_preview.human_size(5 * 1024 * 1024), "5.0 MB")

    def test_negative_and_invalid(self):
        self.assertEqual(attachment_preview.human_size(-5), "0 B")
        self.assertEqual(attachment_preview.human_size("nope"), "0 B")


class TestRenderPreviewPage(unittest.TestCase):
    URL = "/api/kanban/attachment?id=att1&download=1"

    def _render(self, **overrides):
        kwargs = {
            "name": "notes.txt",
            "mime": "text/plain",
            "size_bytes": 12,
            "download_url": self.URL,
            "text": None,
        }
        kwargs.update(overrides)
        return attachment_preview.render_preview_page(**kwargs)

    def test_binary_page_has_download_link_and_no_pre(self):
        page = self._render(name="archive.bin", mime="application/octet-stream")

        self.assertEqual(page.count("<title>"), 1)
        self.assertIn("<title>archive.bin</title>", page)
        self.assertIn("application/octet-stream", page)
        self.assertIn("12 B", page)
        self.assertIn("No inline preview", page)
        self.assertNotIn("<pre>", page)
        self.assertIn(
            'href="/api/kanban/attachment?id=att1&amp;download=1"', page
        )
        self.assertIn('<meta name="viewport"', page)

    def test_text_page_escapes_content(self):
        page = self._render(text="<script>alert(1)</script>")

        self.assertIn("<pre>&lt;script&gt;alert(1)&lt;/script&gt;</pre>", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertNotIn("<script", page)

    def test_truncated_text_shows_note(self):
        page = self._render(text="abc", truncated=True)
        self.assertIn("Preview truncated", page)

    def test_filename_is_escaped_everywhere(self):
        name = "<script>alert('x')</script>.html"
        page = self._render(name=name)

        self.assertNotIn("<script>alert", page)
        self.assertNotIn("<script", page)
        self.assertIn(html.escape(name), page)
        self.assertEqual(page.count("<title>"), 1)

    def test_title_is_unique_per_attachment(self):
        first = self._render(name="first.txt")
        second = self._render(name="second.txt")
        self.assertIn("<title>first.txt</title>", first)
        self.assertNotIn("<title>second.txt</title>", first)
        self.assertIn("<title>second.txt</title>", second)

    def test_missing_values_still_render(self):
        page = attachment_preview.render_preview_page(
            name="", mime="", size_bytes=0, download_url=""
        )
        self.assertIn("<title>attachment</title>", page)
        self.assertIn("application/octet-stream", page)

    def test_page_uses_shared_theme_tokens(self):
        page = self._render()
        self.assertIn("--md-surface", page)
        self.assertIn("--bg:", page)
        self.assertIn("@media (prefers-color-scheme: dark)", page)


if __name__ == "__main__":
    unittest.main()
