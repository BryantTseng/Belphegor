"""Planka attachment downloads must use the internal API host, not the public URL."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers.planka import MAX_ATTACHMENT_BYTES, PlankaBoard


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


class FakeResponse:
    """Minimal urlopen() response used by the attachment reader."""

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

        def fake_urlopen(req, timeout=60):
            seen.append(req)
            return FakeResponse(
                b"payload",
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Disposition": 'attachment; filename="report.pdf"',
                },
                url=req.full_url,
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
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

    def test_off_host_redirect_is_rejected(self):
        board = _board()

        def fake_urlopen(req, timeout=60):
            return FakeResponse(b"payload", url="http://evil.example/attachments/att1/download/att1")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(ValueError):
                board.attachment_bytes("att1")

    def test_id_validation_rejects_traversal_and_urls(self):
        board = _board()
        for bad in ("../etc/passwd", "a/b", "http://evil.example/x", "att 1", "", ".."):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    board.attachment_bytes(bad)

    def test_missing_attachment_returns_none(self):
        import urllib.error

        board = _board()

        def fake_urlopen(req, timeout=60):
            raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertIsNone(board.attachment_bytes("att1"))

    def test_size_cap_is_enforced(self):
        board = _board()
        self.assertEqual(MAX_ATTACHMENT_BYTES, 25 * 1024 * 1024)

        def fake_urlopen(req, timeout=60):
            return FakeResponse(b"x" * 11, url=req.full_url)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(ValueError):
                board.attachment_bytes("att1", max_bytes=10)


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

    def test_path_only_input(self):
        board = _board()
        self.assertEqual(
            board._internal_attachment_url("/attachments/att1/download/att1"),
            f"{INTERNAL_URL}/attachments/att1/download/att1",
        )

    def test_empty_path_is_returned_unchanged(self):
        board = _board()
        self.assertEqual(board._internal_attachment_url(""), "")


class TestSyncAttachmentsIn(unittest.TestCase):
    def test_downloads_from_internal_host_despite_public_base_url(self):
        board = _board()
        public_attachment_url = (
            "http://btsg-wsl.local:8787/attachments/att1/download/badge.png"
        )
        board._api = lambda method, path, payload=None, *, api_key=None: {  # type: ignore[method-assign]
            "included": {
                "attachments": [
                    {
                        "id": "att1",
                        "name": "Badge",
                        "type": "file",
                        "data": {
                            "url": public_attachment_url,
                            "mimeType": "image/png",
                            "sizeInBytes": 8,
                            "image": {"width": 1, "height": 1},
                        },
                    }
                ]
            }
        }
        seen: list = []

        def fake_urlopen(req, timeout=60):
            seen.append(req)
            return FakeResponse(b"\x89PNGDATA", url=req.full_url)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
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


if __name__ == "__main__":
    unittest.main()
