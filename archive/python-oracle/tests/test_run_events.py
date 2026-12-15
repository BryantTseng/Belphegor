"""Tests for the append-only run journal."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from belphegor import run_events  # noqa: E402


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

    def test_run_identity_fields_round_trip(self):
        run_id = run_events.start_run(
            "card-id",
            "ses_id",
            "opencode",
            model="m",
            cwd="/tmp/w",
            label="Plan — Improve card",
            kind="plan",
            trigger="Please plan this",
            comment_id="cmt-1",
        )

        started = run_events.read_events(run_id)[0]
        self.assertEqual(started["label"], "Plan — Improve card")
        self.assertEqual(started["kind"], "plan")
        self.assertEqual(started["trigger"], "Please plan this")
        self.assertEqual(started["comment_id"], "cmt-1")

        runs = run_events.list_runs("card-id")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["label"], "Plan — Improve card")
        self.assertEqual(runs[0]["kind"], "plan")
        self.assertEqual(runs[0]["trigger"], "Please plan this")
        self.assertEqual(runs[0]["comment_id"], "cmt-1")
        self.assertIsNone(runs[0]["summary"])
        self.assertEqual(runs[0]["index"], 1)
        self.assertEqual(runs[0]["total"], 1)

        self.assertTrue(run_events.finish_run(run_id, "DONE", summary="Planned the card."))
        events = run_events.read_events(run_id)
        self.assertEqual(events[-1]["summary"], "Planned the card.")

        runs = run_events.list_runs("card-id")
        self.assertEqual(runs[0]["summary"], "Planned the card.")

        meta = json.loads(
            (self.root / "runs" / "card-id" / "ses_id" / "meta.json").read_text(encoding="utf-8")
        )
        entry = meta["runs"][0]
        self.assertEqual(entry["label"], "Plan — Improve card")
        self.assertEqual(entry["kind"], "plan")
        self.assertEqual(entry["trigger"], "Please plan this")
        self.assertEqual(entry["comment_id"], "cmt-1")
        self.assertEqual(entry["summary"], "Planned the card.")

    def test_index_and_total_follow_chronological_order(self):
        with mock.patch.object(
            run_events.time,
            "time",
            side_effect=[10.0, 10.1, 20.0, 20.1, 30.0, 30.1],
        ):
            first = run_events.start_run("card-order", "ses_a", "claude")
            second = run_events.start_run("card-order", "ses_b", "claude")
            third = run_events.start_run("card-order", "ses_c", "claude")

        runs = run_events.list_runs("card-order")
        self.assertEqual([r["run_id"] for r in runs], [third, second, first])
        self.assertEqual([r["index"] for r in runs], [3, 2, 1])
        self.assertEqual([r["total"] for r in runs], [3, 3, 3])

    def test_legacy_events_without_identity_keys_list_cleanly(self):
        legacy_dir = self.root / "runs" / "legacy-card" / "legacy-session"
        legacy_dir.mkdir(parents=True)
        records = [
            {
                "seq": 1,
                "ts": 1000.0,
                "run_id": "legacy-card/legacy-session/r1",
                "type": "run.started",
                "task_id": "legacy-card",
                "session_id": "legacy-session",
                "agent": "claude",
                "model": "m",
                "cwd": "/tmp/w",
            },
            {
                "seq": 2,
                "ts": 1001.0,
                "run_id": "legacy-card/legacy-session/r1",
                "type": "run.finished",
                "status": "DONE",
                "model": "m",
                "git_footer": None,
                "ended_at": 1001.0,
            },
        ]
        (legacy_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(record) for record in records) + "\n",
            encoding="utf-8",
        )

        runs = run_events.list_runs("legacy-card")
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual(run["status"], "DONE")
        self.assertIsNone(run["label"])
        self.assertIsNone(run["kind"])
        self.assertIsNone(run["trigger"])
        self.assertIsNone(run["comment_id"])
        self.assertIsNone(run["summary"])
        self.assertEqual(run["index"], 1)
        self.assertEqual(run["total"], 1)

    def test_list_runs_tolerates_missing_started_ts(self):
        legacy_dir = self.root / "runs" / "no-ts-card" / "ses-x"
        legacy_dir.mkdir(parents=True)
        record = {
            "seq": 1,
            "run_id": "no-ts-card/ses-x/r1",
            "type": "run.started",
            "task_id": "no-ts-card",
            "session_id": "ses-x",
            "agent": "claude",
        }
        (legacy_dir / "events.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")

        runs = run_events.list_runs("no-ts-card")
        self.assertEqual(len(runs), 1)
        self.assertIsNone(runs[0]["started_ts"])
        self.assertEqual(runs[0]["index"], 1)
        self.assertEqual(runs[0]["total"], 1)

    def test_unknown_run_is_safe(self):
        self.assertEqual(run_events.read_events("missing/run"), [])
        self.assertEqual(run_events.list_runs("missing"), [])
        self.assertFalse(run_events.append("missing/run", "x"))

    # ---- interrupt and staleness markers ---------------------------------

    def test_interrupt_event_marks_the_run_summary(self):
        run_id = run_events.start_run("card-int", "ses_i", "opencode")
        run_events.append(run_id, "run.interrupt", reason="steer")
        # Unrelated events must not touch the interrupt markers.
        run_events.append(run_id, "step", text="hello")
        run_events.finish_run(run_id, "NEEDS_INPUT")
        run = run_events.list_runs("card-int")[0]
        self.assertTrue(run["interrupted"])
        self.assertEqual(run["interrupt_reason"], "steer")
        self.assertFalse(run["stalled"])
        self.assertEqual(run["status"], "NEEDS_INPUT")
        # Interrupts never renumber runs.
        self.assertEqual(run["index"], 1)
        self.assertEqual(run["total"], 1)

    def test_stop_interrupt_reason_is_preserved(self):
        run_id = run_events.start_run("card-stop", "ses_s", "opencode")
        run_events.append(run_id, "run.interrupt", reason="stop")
        run = run_events.list_runs("card-stop")[0]
        self.assertTrue(run["interrupted"])
        self.assertEqual(run["interrupt_reason"], "stop")

    def test_runs_without_an_interrupt_are_not_marked(self):
        run_id = run_events.start_run("card-quiet", "ses_q", "opencode")
        run_events.finish_run(run_id, "DONE")
        run = run_events.list_runs("card-quiet")[0]
        self.assertFalse(run["interrupted"])
        self.assertIsNone(run["interrupt_reason"])

    def test_unfinished_stale_run_is_marked_stalled(self):
        old = time.time() - (run_events._run_timeout() + run_events.STALE_GRACE_SECONDS + 60)
        with mock.patch.object(run_events.time, "time", return_value=old):
            run_id = run_events.start_run("card-stale", "ses_s", "opencode")
        run = run_events.list_runs("card-stale")[0]
        self.assertTrue(run["stalled"])
        # The recorded status is left untouched; ``stalled`` carries liveness.
        self.assertEqual(run["status"], "running")
        self.assertIsNone(run["ended_ts"])
        run_events.finish_run(run_id, "interrupted")
        self.assertFalse(run_events.list_runs("card-stale")[0]["stalled"])

    def test_recent_unfinished_run_is_not_stalled(self):
        run_events.start_run("card-fresh", "ses_f", "opencode")
        self.assertFalse(run_events.list_runs("card-fresh")[0]["stalled"])

    # ---- has_approved_plan ----------------------------------------------

    def test_has_approved_plan_unknown_card_is_false(self):
        self.assertFalse(run_events.has_approved_plan("missing"))

    def test_has_approved_plan_true_when_a_summary_is_implement(self):
        with mock.patch.object(
            run_events,
            "list_runs",
            return_value=[{"kind": "plan"}, {"kind": "implement"}],
        ):
            self.assertTrue(run_events.has_approved_plan("card-1"))

    def test_has_approved_plan_false_without_an_implement_summary(self):
        with mock.patch.object(
            run_events,
            "list_runs",
            return_value=[{"kind": "plan"}, {"kind": "follow-up"}, {"kind": None}],
        ):
            self.assertFalse(run_events.has_approved_plan("card-1"))

    def test_has_approved_plan_false_when_list_runs_raises(self):
        with (
            mock.patch.object(
                run_events, "list_runs", side_effect=RuntimeError("journal unavailable")
            ),
            self.assertLogs("bridge.run_events", level="WARNING"),
        ):
            self.assertFalse(run_events.has_approved_plan("card-1"))

    def test_has_approved_plan_reads_implement_runs_from_the_journal(self):
        plan_run = run_events.start_run("card-j", "ses_j", "opencode", kind="plan")
        run_events.finish_run(plan_run, "NEEDS_INPUT", summary="Planned.")
        self.assertFalse(run_events.has_approved_plan("card-j"))

        implement_run = run_events.start_run("card-j", "ses_j", "opencode", kind="implement")
        run_events.finish_run(implement_run, "DONE", summary="Implemented.")
        self.assertTrue(run_events.has_approved_plan("card-j"))


if __name__ == "__main__":
    unittest.main()
