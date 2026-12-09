"""Guard the run-affiliation badges in the native /kanban Agents view.

The React sources and the prebuilt, committed Vite bundle must both keep the
run-badge markers, otherwise a source-only change (or a stale bundle) would
silently drop the run chips/legend from the shipped board. These checks read
files directly; they do not need a network or a Node.js toolchain.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_run_badges`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
BUNDLE_CSS = ROOT / "console" / "static" / "kanban" / "assets" / "app.css"
AGENT_GRAPH = ROOT / "frontend" / "src" / "AgentGraph.tsx"
ACTIVITY_TREE = ROOT / "frontend" / "src" / "ActivityTree.tsx"
BUNDLE_JS = ROOT / "console" / "static" / "kanban" / "app.js"

CSS_MARKERS = ("kb-run-chip", "kb-run-legend", "kb-transcript-run-intent", "kb-sr-only")
JS_MARKERS = ("kb-run-legend", "Unattributed")
TREE_A11Y_MARKERS = ("kb-sr-only",)


def _read(path: Path) -> str:
    if not path.is_file():
        raise AssertionError(f"missing expected file {path}")
    return path.read_text(encoding="utf-8")


class TestRunBadgeMarkers(unittest.TestCase):
    def assert_markers(self, path: Path, markers: tuple[str, ...]) -> None:
        text = _read(path)
        for marker in markers:
            self.assertIn(
                marker,
                text,
                f"{path.relative_to(ROOT)} lost the run-badge marker {marker!r}",
            )

    def test_source_css_keeps_run_badge_styles(self) -> None:
        self.assert_markers(BOARD_CSS, CSS_MARKERS)

    def test_committed_bundle_css_keeps_run_badge_styles(self) -> None:
        self.assert_markers(BUNDLE_CSS, CSS_MARKERS)

    def test_agent_graph_source_keeps_run_legend(self) -> None:
        self.assert_markers(AGENT_GRAPH, JS_MARKERS)

    def test_committed_bundle_js_keeps_run_legend(self) -> None:
        self.assert_markers(BUNDLE_JS, JS_MARKERS)

    def test_activity_tree_source_keeps_a11y_marker(self) -> None:
        self.assert_markers(ACTIVITY_TREE, TREE_A11Y_MARKERS)

    def test_committed_bundle_js_keeps_tree_a11y_marker(self) -> None:
        self.assert_markers(BUNDLE_JS, TREE_A11Y_MARKERS)


if __name__ == "__main__":
    unittest.main()
