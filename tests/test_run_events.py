"""Tests for the append-only run journal."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb_agent import run_events  # noqa: E402


class TestRunEvents(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.patch = mock.patch.object(run_events, "_state_root", return_value=self.root)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self._tmp.cleanup()

    def test_append_read_cursor_and_finish(self):
        run_id = run_events.start_run("card-1", "ses_abc", "opencode", model="m", cwd="/tmp/w")
        self.assertTrue(run_id.startswith("card-1/ses_abc/"))

        self.assertTrue(run_events.append(run_id, "step", text="hello"))
        self.assertTrue(run_events.append(run_id, "step", text="world"))
        events = run_events.read_events(run_id)
        self.assertEqual([e["type"] for e in events], ["run.started", "step", "step"])
        self.assertEqual([e["seq"] for e in events], [1, 2, 3])

        after = run_events.read_events(run_id, after=1)
        self.assertEqual([e["seq"] for e in after], [2, 3])
        self.assertEqual(after[0]["text"], "hello")

        self.assertTrue(run_events.finish_run(run_id, "DONE", model="m2", git_footer="commit abc"))
        events = run_events.read_events(run_id, after=3)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "DONE")
        self.assertEqual(events[0]["git_footer"], "commit abc")

        runs = run_events.list_runs("card-1")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["run_id"], run_id)
        self.assertEqual(runs[0]["status"], "DONE")
        self.assertEqual(runs[0]["model"], "m2")

    def test_multiple_runs_are_newest_first(self):
        first = run_events.start_run("card-2", "ses_one", "claude")
        run_events.finish_run(first, "DONE")
        second = run_events.start_run("card-2", "ses_two", "claude")
        run_events.finish_run(second, "NEEDS_INPUT")
        runs = run_events.list_runs("card-2")
        self.assertEqual([r["run_id"] for r in runs], [second, first])
        self.assertEqual([r["status"] for r in runs], ["NEEDS_INPUT", "DONE"])

    def test_concurrent_appends_get_unique_sequences(self):
        run_id = run_events.start_run("card-3", "ses_thread", "opencode")
        errors: list[Exception] = []

        def worker():
            try:
                for _ in range(10):
                    run_events.append(run_id, "ping")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        events = run_events.read_events(run_id)
        seqs = [e["seq"] for e in events]
        self.assertEqual(len(seqs), len(set(seqs)))
        self.assertEqual(seqs, list(range(1, 102)))

    def test_files_are_private_and_inputs_are_safe(self):
        run_id = run_events.start_run("../../card", "../ses", "opencode")
        events_path = next((self.root / "runs").glob("*/**/events.jsonl"))
        meta_path = events_path.parent / "meta.json"
        self.assertEqual(stat.S_IMODE(events_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(meta_path.stat().st_mode), 0o600)
        self.assertNotIn("..", str(events_path))
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["task_id"], "../../card")
        self.assertEqual(meta["session_id"], "../ses")

    def test_unknown_run_is_safe(self):
        self.assertEqual(run_events.read_events("missing/run"), [])
        self.assertEqual(run_events.list_runs("missing"), [])
        self.assertFalse(run_events.append("missing/run", "x"))


if __name__ == "__main__":
    unittest.main()
