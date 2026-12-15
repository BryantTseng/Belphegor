"""Tests for the standard board columns, including the Queue column."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

import settings_schema  # noqa: E402
from belphegor import overview, runtime  # noqa: E402


class StandardColumnsTests(unittest.TestCase):
    def test_standard_columns_are_the_seven_active_pipeline_columns(self):
        self.assertEqual(
            overview.STANDARD_COLUMNS,
            ["Backlog", "To-Do", "Queue", "Need Action", "Planning", "Doing", "Done"],
        )

    def test_need_action_sits_between_queue_and_planning(self):
        self.assertEqual(
            overview.STANDARD_COLUMNS[:5],
            ["Backlog", "To-Do", "Queue", "Need Action", "Planning"],
        )

    def test_runtime_bucket_queue_defaults_to_queue(self):
        self.assertEqual(runtime.BUCKET_QUEUE, "queue")


class QueueSettingTests(unittest.TestCase):
    def test_queue_bucket_maps_to_board_toml_key(self):
        setting = settings_schema.SETTINGS_BY_KEY["BELPHEGOR_QUEUE_BUCKET"]
        self.assertEqual(setting.default, "queue")
        self.assertTrue(setting.read_only)
        self.assertEqual(setting.group, "board")
        self.assertEqual(settings_schema.toml_section_for("BELPHEGOR_QUEUE_BUCKET"), "board")
        self.assertEqual(settings_schema.toml_key_for("BELPHEGOR_QUEUE_BUCKET"), "queue_bucket")
        self.assertIs(
            settings_schema.SETTINGS_BY_TOML[("board", "queue_bucket")], setting
        )
        self.assertEqual(
            settings_schema.env_key_for_toml("board", "queue_bucket"), "BELPHEGOR_QUEUE_BUCKET"
        )


if __name__ == "__main__":
    unittest.main()
