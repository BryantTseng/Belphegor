"""Guard the build-id plumbing that lets a long-lived /kanban tab notice updates.

The console ships a prebuilt, committed bundle, so an open tab keeps running old
JavaScript until it reloads. The bridge hashes ``console/static/kanban/app.js``
and exposes it as ``build_id`` on ``/api/kanban/board``; the frontend adopts the
first id it sees and flags later mismatches. This test pins the markers in the
sources and (after a rebuild) in the committed bundle.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_build_id`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

BUILD_INFO_PY = ROOT / "belphegor" / "build_info.py"
KANBAN_PY = ROOT / "belphegor" / "kanban.py"
SERVER_PY = ROOT / "belphegor" / "web" / "server.py"
SRC = ROOT / "frontend" / "src"
BUILD_WATCH_TS = SRC / "buildWatch.ts"
UPDATE_BANNER_TSX = SRC / "components" / "UpdateBanner.tsx"
BUNDLE_JS = ROOT / "console" / "static" / "kanban" / "app.js"

# `board.build_id` style property access, not just the word in a comment.
_BUILD_ID_ACCESS_RE = re.compile(r"\.build_id\b")


def _read(path: Path) -> str:
    if not path.is_file():
        raise AssertionError(f"missing expected file {path}")
    return path.read_text(encoding="utf-8")


def _frontend_sources() -> list[Path]:
    return sorted(
        path
        for path in SRC.rglob("*")
        if path.suffix in {".ts", ".tsx"} and path.is_file()
    )


class TestBuildIdSourceMarkers(unittest.TestCase):
    def test_backend_hashes_the_committed_bundle(self) -> None:
        source = _read(BUILD_INFO_PY)
        self.assertRegex(source, r"\bBUNDLE\s*=")
        self.assertRegex(source, r"def build_id\(")
        self.assertIn("sha256", source)

    def test_board_payload_wires_build_id(self) -> None:
        # Either the snapshot builder or the HTTP route may stamp it; both are
        # valid as long as /api/kanban/board returns it.
        self.assertRegex(
            _read(KANBAN_PY) + _read(SERVER_PY),
            r"build_id",
            "neither belphegor/kanban.py nor the board route stamps build_id",
        )

    def test_frontend_adopts_and_compares_build_ids(self) -> None:
        source = _read(BUILD_WATCH_TS)
        self.assertRegex(source, r"export function nextBuildState\(")
        self.assertIn("seen", source)
        self.assertIn("stale", source)

    def test_frontend_consumes_the_board_build_id(self) -> None:
        consumers = [
            path
            for path in _frontend_sources()
            if _BUILD_ID_ACCESS_RE.search(path.read_text(encoding="utf-8"))
        ]
        self.assertTrue(
            consumers,
            "no frontend source reads `build_id` from the board payload",
        )

    def test_update_banner_copy_and_dismissal_key(self) -> None:
        banner = _read(UPDATE_BANNER_TSX)
        self.assertIn("Board updated", banner)
        self.assertIn("Reload", banner)

        sources = "\n".join(path.read_text(encoding="utf-8") for path in _frontend_sources())
        self.assertIn("kb.build.dismissed", sources)

    def test_visibility_state_triggers_a_build_check(self) -> None:
        sources = "\n".join(path.read_text(encoding="utf-8") for path in _frontend_sources())
        self.assertIn(
            "visibilityState",
            sources,
            "no frontend source checks document.visibilityState when the tab "
            "returns to the foreground",
        )


class TestBuildIdBundleMarkers(unittest.TestCase):
    """The committed bundle must be rebuilt before these pass."""

    def test_committed_bundle_ships_the_update_banner_and_build_id(self) -> None:
        bundle = _read(BUNDLE_JS)
        for marker in (
            "build_id",
            "kb.build.dismissed",
            "Board updated",
            "visibilityState",
            "Reload",
        ):
            with self.subTest(marker=marker):
                self.assertIn(
                    marker,
                    bundle,
                    f"committed app.js is missing {marker!r}; rebuild the "
                    "frontend bundle",
                )


if __name__ == "__main__":
    unittest.main()
