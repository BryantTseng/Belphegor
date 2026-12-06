"""Planka attachment downloads must use the internal API host, not the public URL."""

from __future__ import annotations

import io
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers.planka import (
    MAX_ATTACHMENT_BYTES,
    PlankaBoard,
    _NoRedirectHandler,
    _attachment_size,
    _open_attachment,
)


PUBLIC_URL = "http://btsg-wsl.local:8787/board"
INTERNAL_URL = "http://127.0.0.1:3000"


def _board(**overrides) -> PlankaBoard:
    kwargs = dict(
        base_url=PUBLIC_URL,
        api_base=INTERNAL_URL,
        api_key="secret-key",
        webhook_url="http://127.0.0.1:8787/planka",
        webhook_secret="sec",
        bot_api_key="bot-key",
        bot_username="agy",
    )
    kwargs.update(overrides)
    return PlankaBoard(**kwargs)


def _card_with_attachment(url: str, *, size: int = 8, mime: str = "image/png") -> dict:
    return {
        "included": {
            "attachments": [
                {
                    "id": "att1",
                    "name": "Badge",
                    "type": "file",
                    "data": {
                        "url": url,
                        "mimeType": mime,
                        "size": size,
                        "image": {"width": 1, "height": 1},
                    },
                }
            ]
        }
    }


class FakeResponse:
    """Minimal attachment response used by the patched opener."""

    def __init__(self, payload: bytes = b"", headers: dict | None = None, url: str = ""):
        self._buf = io.BytesIO(payload)
        self.headers = headers or {}
        self._url = url

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def geturl(self) -> str:
        return self._url


class TestAttachmentBytes(unittest.TestCase):
    def test_uses_internal_host_when_base_url_is_public(self):
        board = _board()
        seen: list = []

        def fake_open(req):
            seen.append(req)
            return FakeResponse(
                b"payload",
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Disposition": 'attachment; filename="report.pdf"',
                },
                url=req.full_url,
            )

        with mock.patch("providers.planka._open_attachment", side_effect=fake_open):
            result = board.attachment_bytes("att1")

        self.assertIsNotNone(result)
        assert result is not None
        content, content_type, filename = result
        self.assertEqual(content, b"payload")
        self.assertEqual(content_type, "application/pdf")
        self.assertEqual(filename, "report.pdf")

        self.assertEqual(len(seen), 1)
        req = seen[0]
        self.assertEqual(req.full_url, f"{INTERNAL_URL}/attachments/att1/download/att1")
        self.assertNotIn("btsg-wsl.local", req.full_url)
        self.assertEqual(req.headers.get("X-api-key"), "secret-key")

    def test_off_host_final_url_is_rejected(self):
        board = _board()

        def fake_open(req):
            return FakeResponse(b"payload", url="http://evil.example/attachments/att1/download/att1")

        with mock.patch("providers.planka._open_attachment", side_effect=fake_open):
            with self.assertRaises(ValueError):
                board.attachment_bytes("att1")

    def test_id_validation_rejects_traversal_and_urls(self):
        board = _board()
        for bad in ("../etc/passwd", "a/b", "http://evil.example/x", "att 1", "", ".."):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    board.attachment_bytes(bad)

    def test_missing_attachment_returns_none(self):
        board = _board()

        def fake_open(req):
            raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

        with mock.patch("providers.planka._open_attachment", side_effect=fake_open):
            self.assertIsNone(board.attachment_bytes("att1"))

    def test_size_cap_is_enforced(self):
        board = _board()
        self.assertEqual(MAX_ATTACHMENT_BYTES, 100 * 1024 * 1024)

        def fake_open(req):
            return FakeResponse(b"x" * 11, url=req.full_url)

        with mock.patch("providers.planka._open_attachment", side_effect=fake_open):
            with self.assertRaises(ValueError):
                board.attachment_bytes("att1", max_bytes=10)


class TestNoRedirectOpener(unittest.TestCase):
    def test_redirect_request_is_refused(self):
        handler = _NoRedirectHandler()
        self.assertIsNone(
            handler.redirect_request(
                mock.Mock(), None, 302, "Found", {}, "http://evil.example/steal"
            )
        )

    def test_302_raises_value_error_without_following_redirect(self):
        board = _board()
        redirect_target = "http://evil.example/steal"
        seen: list = []

        class FakeOpener:
            def open(self, req, timeout=60):
                seen.append(req)
                raise urllib.error.HTTPError(
                    req.full_url,
                    302,
                    "Found",
                    {"Location": redirect_target},
                    None,
                )

        with mock.patch("urllib.request.build_opener", return_value=FakeOpener()):
            with self.assertRaisesRegex(ValueError, "redirected"):
                board.attachment_bytes("att1")

        # Only the original internal request is issued: the API key is never
        # forwarded to the redirect target.
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].full_url, f"{INTERNAL_URL}/attachments/att1/download/att1")
        self.assertEqual(seen[0].headers.get("X-api-key"), "secret-key")
        self.assertNotIn("evil.example", seen[0].full_url)
        self.assertNotIn(redirect_target, [r.full_url for r in seen])

    def test_none_response_from_opener_is_treated_as_redirect(self):
        req = mock.Mock()
        req.full_url = f"{INTERNAL_URL}/attachments/att1/download/att1"

        class FakeOpener:
            def open(self, request, timeout=60):
                return None

        with mock.patch("urllib.request.build_opener", return_value=FakeOpener()):
            with self.assertRaisesRegex(ValueError, "redirected"):
                _open_attachment(req)


class TestInternalAttachmentUrl(unittest.TestCase):
    def test_preserves_path_and_query_and_strips_host(self):
        board = _board()
        raw = (
            "http://btsg-wsl.local:8787/attachments/att1/download/"
            "file%20one.png?download=true"
        )
        self.assertEqual(
            board._internal_attachment_url(raw),
            f"{INTERNAL_URL}/attachments/att1/download/file%20one.png?download=true",
        )

    def test_strips_public_base_path_prefix(self):
        board = _board()
        raw = (
            "http://btsg-wsl.local:8787/board/attachments/att1/download/"
            "file%20one.png?download=true"
        )
        self.assertEqual(
            board._internal_attachment_url(raw),
            f"{INTERNAL_URL}/attachments/att1/download/file%20one.png?download=true",
        )

    def test_root_based_base_url_keeps_path_unchanged(self):
        board = _board(base_url="http://btsg-wsl.local:8787")
        self.assertEqual(
            board._internal_attachment_url(
                "http://btsg-wsl.local:8787/attachments/att1/download/badge.png"
            ),
            f"{INTERNAL_URL}/attachments/att1/download/badge.png",
        )

    def test_partial_segment_prefix_is_not_stripped(self):
        board = _board()
        raw = "http://btsg-wsl.local:8787/boardroom/attachments/att1/download/badge.png"
        self.assertEqual(
            board._internal_attachment_url(raw),
            f"{INTERNAL_URL}/boardroom/attachments/att1/download/badge.png",
        )

    def test_trailing_slash_base_url_still_strips_prefix(self):
        board = _board(base_url="http://btsg-wsl.local:8787/board/")
        self.assertEqual(
            board._internal_attachment_url(
                "http://btsg-wsl.local:8787/board/attachments/att1/download/badge.png"
            ),
            f"{INTERNAL_URL}/attachments/att1/download/badge.png",
        )

    def test_already_internal_url_is_returned_unchanged(self):
        board = _board()
        raw = f"{INTERNAL_URL}/attachments/att1/download/att1"
        self.assertEqual(board._internal_attachment_url(raw), raw)

    def test_path_only_input(self):
        board = _board()
        self.assertEqual(
            board._internal_attachment_url("/attachments/att1/download/att1"),
            f"{INTERNAL_URL}/attachments/att1/download/att1",
        )

    def test_pathless_urls_are_rejected(self):
        board = _board()
        for raw in ("", "http://evil.example", "http://evil.example?x=1", "?x=1"):
            with self.subTest(raw=raw):
                self.assertEqual(board._internal_attachment_url(raw), "")

    def test_pathless_url_is_not_fetched(self):
        board = _board()
        board._api = lambda method, path, payload=None, *, api_key=None: (  # type: ignore[method-assign]
            _card_with_attachment("http://evil.example")
        )

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("providers.planka._open_attachment") as opened, mock.patch(
                "urllib.request.build_opener"
            ) as build:
                attachments = board.sync_attachments_in("c1", Path(tmp))

            self.assertEqual(len(attachments), 1)
            self.assertIsNone(attachments[0].local_path)
            opened.assert_not_called()
            build.assert_not_called()


class TestSyncAttachmentsIn(unittest.TestCase):
    def test_downloads_from_internal_host_despite_public_base_url(self):
        board = _board()
        public_attachment_url = (
            "http://btsg-wsl.local:8787/attachments/att1/download/badge.png"
        )
        board._api = lambda method, path, payload=None, *, api_key=None: (  # type: ignore[method-assign]
            _card_with_attachment(public_attachment_url)
        )
        seen: list = []

        def fake_open(req):
            seen.append(req)
            return FakeResponse(b"\x89PNGDATA", url=req.full_url)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("providers.planka._open_attachment", side_effect=fake_open):
                attachments = board.sync_attachments_in("c1", Path(tmp))

            self.assertEqual(len(attachments), 1)
            att = attachments[0]
            self.assertIsNotNone(att.local_path)
            assert att.local_path is not None
            self.assertEqual(att.local_path.read_bytes(), b"\x89PNGDATA")

        self.assertEqual(len(seen), 1)
        self.assertEqual(
            seen[0].full_url,
            f"{INTERNAL_URL}/attachments/att1/download/badge.png",
        )
        self.assertNotIn("btsg-wsl.local", seen[0].full_url)
        self.assertEqual(seen[0].headers.get("X-api-key"), "secret-key")

    def test_downloads_public_url_with_board_prefix(self):
        board = _board()
        board._api = lambda method, path, payload=None, *, api_key=None: (  # type: ignore[method-assign]
            _card_with_attachment(
                "http://btsg-wsl.local:8787/board/attachments/att1/download/badge.png"
            )
        )
        seen: list = []

        def fake_open(req):
            seen.append(req)
            return FakeResponse(b"\x89PNGDATA", url=req.full_url)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("providers.planka._open_attachment", side_effect=fake_open):
                attachments = board.sync_attachments_in("c1", Path(tmp))

            self.assertEqual(len(attachments), 1)
            att = attachments[0]
            self.assertIsNotNone(att.local_path)
            assert att.local_path is not None
            self.assertEqual(att.local_path.read_bytes(), b"\x89PNGDATA")

        self.assertEqual(len(seen), 1)
        self.assertEqual(
            seen[0].full_url,
            f"{INTERNAL_URL}/attachments/att1/download/badge.png",
        )
        self.assertNotIn("/board/attachments", seen[0].full_url)
        self.assertNotIn("btsg-wsl.local", seen[0].full_url)
        self.assertEqual(seen[0].headers.get("X-api-key"), "secret-key")

    def test_skips_off_host_redirect(self):
        board = _board()
        board._api = lambda method, path, payload=None, *, api_key=None: (  # type: ignore[method-assign]
            _card_with_attachment(
                "http://btsg-wsl.local:8787/attachments/att1/download/badge.png"
            )
        )

        def fake_open(req):
            return FakeResponse(
                b"\x89PNGDATA",
                url="http://evil.example/attachments/att1/download/badge.png",
            )

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("providers.planka._open_attachment", side_effect=fake_open):
                attachments = board.sync_attachments_in("c1", Path(tmp))

            self.assertEqual(len(attachments), 1)
            self.assertIsNone(attachments[0].local_path)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_skips_when_no_redirect_opener_raises(self):
        board = _board()
        board._api = lambda method, path, payload=None, *, api_key=None: (  # type: ignore[method-assign]
            _card_with_attachment(
                "http://btsg-wsl.local:8787/attachments/att1/download/badge.png"
            )
        )

        def fake_open(req):
            raise ValueError("attachment redirected")

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("providers.planka._open_attachment", side_effect=fake_open):
                attachments = board.sync_attachments_in("c1", Path(tmp))

            self.assertEqual(len(attachments), 1)
            self.assertIsNone(attachments[0].local_path)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_size_field_over_limit_skips_download(self):
        board = _board()
        board._api = lambda method, path, payload=None, *, api_key=None: (  # type: ignore[method-assign]
            _card_with_attachment(
                "http://btsg-wsl.local:8787/attachments/att1/download/badge.png",
                size=999,
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("providers.planka._open_attachment") as opened:
                attachments = board.sync_attachments_in("c1", Path(tmp), max_bytes=10)

            self.assertEqual(len(attachments), 1)
            self.assertIsNone(attachments[0].local_path)
            self.assertEqual(attachments[0].size_bytes, 999)
            opened.assert_not_called()
            self.assertEqual(list(Path(tmp).iterdir()), [])


class TestAttachmentSize(unittest.TestCase):
    def test_prefers_v2_size_key(self):
        self.assertEqual(_attachment_size({"size": 15352, "sizeInBytes": 1}), 15352)

    def test_falls_back_to_legacy_size_in_bytes(self):
        self.assertEqual(_attachment_size({"sizeInBytes": 4096}), 4096)

    def test_numeric_string_is_accepted(self):
        self.assertEqual(_attachment_size({"size": "2048"}), 2048)

    def test_missing_or_malformed_values_resolve_to_zero(self):
        for data in ({}, {"size": None}, {"size": "abc"}, {"size": {}}, None, []):
            with self.subTest(data=data):
                self.assertEqual(_attachment_size(data), 0)


if __name__ == "__main__":
    unittest.main()
