"""Guards that the thin compatibility facades stay in sync with their packages."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import report  # noqa: E402
import report_ui  # noqa: E402
import ui  # noqa: E402
import ui_backend  # noqa: E402


class TestReportUiFacade(unittest.TestCase):
    def test_report_ui_facade_matches_report_package(self):
        self.assertTrue(hasattr(report_ui, "__all__"))
        self.assertTrue(hasattr(report, "__all__"))
        self.assertEqual(set(report_ui.__all__), set(report.__all__))

        for name in report.__all__:
            self.assertTrue(hasattr(report, name), f"report missing {name}")
            self.assertTrue(hasattr(report_ui, name), f"report_ui missing {name}")

        # The facade re-exports the same objects, not copies.
        self.assertIs(report_ui.markdown_to_html, report.markdown_to_html)
        self.assertIs(report_ui.render_report_page, report.render_report_page)
        self.assertIs(report_ui.extract_questions, report.extract_questions)


class TestUiFacade(unittest.TestCase):
    def test_ui_facade_matches_ui_backend_package(self):
        self.assertTrue(hasattr(ui, "__all__"))
        self.assertTrue(hasattr(ui_backend, "__all__"))
        self.assertEqual(set(ui.__all__), set(ui_backend.__all__))

        for name in ui_backend.__all__:
            self.assertTrue(hasattr(ui_backend, name), f"ui_backend missing {name}")
            self.assertTrue(hasattr(ui, name), f"ui missing {name}")

        # The facade re-exports the same objects, not copies.
        self.assertIs(ui.list_task_dirs, ui_backend.list_task_dirs)
        self.assertIs(ui.get_settings_meta, ui_backend.get_settings_meta)
        self.assertIs(ui.list_pricing_models, ui_backend.list_pricing_models)


if __name__ == "__main__":
    unittest.main()
