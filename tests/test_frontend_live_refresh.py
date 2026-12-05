"""Regression guard for background-tab catch-up on the native /kanban board.

The board only polls (there is no WebSocket in the React app), so a tab that is
backgrounded keeps showing whatever it last fetched until the poll interval
elapses. Leaving TanStack Query's ``refetchOnWindowFocus`` at its default
(``true``) makes the board refresh the moment the tab becomes visible again.
This test protects that behaviour in both the React source and the committed
Vite bundle: disabling focus refetch, or forgetting to rebuild the bundle after
changing it, silently reintroduces the stale-background-tab bug.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_live_refresh`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

MAIN = ROOT / "frontend" / "src" / "main.tsx"
BUNDLE = ROOT / "console" / "static" / "kanban" / "app.js"

# Tolerate ``refetchOnWindowFocus: false`` and ``refetchOnWindowFocus:false``.
_DISABLED_FOCUS_REFETCH = re.compile(r"refetchOnWindowFocus\s*:\s*false")

_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)


class TestFrontendLiveRefresh(unittest.TestCase):
    def test_source_does_not_disable_focus_refetch(self) -> None:
        source = MAIN.read_text(encoding="utf-8")
        self.assertIsNone(
            _DISABLED_FOCUS_REFETCH.search(source),
            f"{MAIN.name} disables refetchOnWindowFocus, so a backgrounded tab "
            "will not catch up when it becomes visible again",
        )

    def test_source_keeps_short_stale_time_and_catch_up_comment(self) -> None:
        source = MAIN.read_text(encoding="utf-8")
        self.assertRegex(
            source,
            r"staleTime:\s*2_000",
            f"{MAIN.name} lost its 2s staleTime window",
        )
        comments = _COMMENT_RE.findall(source)
        self.assertTrue(
            any("focus" in comment.lower() for comment in comments),
            f"{MAIN.name} lost the comment explaining focus/visibility catch-up",
        )

    def test_committed_bundle_is_rebuilt_for_focus_refetch(self) -> None:
        bundle = BUNDLE.read_text(encoding="utf-8")
        self.assertNotIn(
            "refetchOnWindowFocus:!1",
            bundle,
            f"{BUNDLE.name} still ships the minified focus-refetch opt-out; "
            "rebuild the frontend bundle",
        )
        self.assertIn(
            "staleTime:2e3",
            bundle,
            f"{BUNDLE.name} is not the rebuilt app bundle (missing staleTime:2e3)",
        )


if __name__ == "__main__":
    unittest.main()
