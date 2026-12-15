"""Tests for journal-aware card liveness and startup orphan cleanup."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from belphegor import activity, jobs, kanban, lifecycle, liveness, run_events, runtime  # noqa: E402


class _FakeBoard:
    """Minimal board provider shaped like the pieces kanban reads."""

    def board_snapshot(self, board_id):
        return {
            "id": board_id,
            "columns": [
                {"id": "l1", "name": "To-Do"},
                {"id": "l4", "name": "Planning"},
            ],
            "cards": [
                {"id": "c9", "title": "Card", "list_id": "l1", "list_name": "To-Do"}
            ],
        }

    def card_detail(self, card_id):
        return {
            "card": {"id": card_id, "title": "Card", "list_name": "To-Do"},
            "session_id": "ses-plan",
        }


class LivenessTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.patches = [
            mock.patch.object(runtime, "STATE_ROOT", self.root),
            mock.patch.object(runtime, "TASKS_ROOT", self.root / "tasks"),
            mock.patch.object(runtime, "_active", {}),
        ]
        for patch in self.patches:
            patch.start()
        liveness.reset_cache()
        kanban.invalidate()

    def tearDown(self):
        liveness.reset_cache()
        for patch in reversed(self.patches):
            patch.stop()
        self._tmp.cleanup()


class TestActiveKinds(LivenessTestCase):
    def test_unfinished_journal_run_activates_card_without_map_entry(self):
        run_events.start_run("card-js", "ses-1", "opencode", kind="implement")

        self.assertEqual(liveness.active_kinds(), {"card-js": "run"})
        self.assertEqual(liveness.active_kind("card-js"), "run")
        self.assertIsNone(liveness.active_kind("other-card"))

    def test_journal_kind_mapping_covers_plan_audit_and_everything_else(self):
        run_events.start_run("card-plan", "ses-p", "opencode", kind="plan")
        run_events.start_run("card-audit", "ses-a", "opencode", kind="audit")
        for kind in ("resume", "follow-up", "implement", None):
            run_events.start_run(f"card-{kind}", "ses-x", "opencode", kind=kind)

        kinds = liveness.active_kinds()

        self.assertEqual(kinds["card-plan"], "plan")
        self.assertEqual(kinds["card-audit"], "audit")
        for kind in ("resume", "follow-up", "implement", "None"):
            self.assertEqual(kinds[f"card-{kind}"], "run")

    def test_finished_journal_run_is_not_active(self):
        run_id = run_events.start_run("card-done", "ses-d", "opencode")
        run_events.finish_run(run_id, "DONE")

        self.assertEqual(liveness.active_kinds(), {})

    def test_map_entry_wins_over_journal(self):
        run_events.start_run("card-both", "ses-b", "opencode", kind="plan")
        with mock.patch.object(runtime, "_active", {"card-both": "audit"}):
            liveness.reset_cache()
            self.assertEqual(liveness.active_kind("card-both"), "audit")

    def test_expired_journal_run_is_ignored(self):
        old = time.time() - (runtime.RUN_TIMEOUT + liveness.STALE_GRACE_SECONDS + 60)
        fake_time = types.SimpleNamespace(
            time=lambda: old, gmtime=time.gmtime, strftime=time.strftime
        )
        with mock.patch.object(run_events, "time", fake_time):
            run_events.start_run("card-stale", "ses-s", "opencode")
        liveness.reset_cache()

        self.assertEqual(liveness.active_kinds(), {})

    def test_run_inside_the_stale_window_still_counts(self):
        recent = time.time() - (runtime.RUN_TIMEOUT + liveness.STALE_GRACE_SECONDS) / 2
        fake_time = types.SimpleNamespace(
            time=lambda: recent, gmtime=time.gmtime, strftime=time.strftime
        )
        with mock.patch.object(run_events, "time", fake_time):
            run_events.start_run("card-recent", "ses-r", "opencode")
        liveness.reset_cache()

        self.assertEqual(liveness.active_kind("card-recent"), "run")

    def test_missing_started_ts_is_treated_as_stale(self):
        session = self.root / "runs" / "card-nots" / "ses-nots"
        session.mkdir(parents=True)
        record = {
            "seq": 1,
            "run_id": "card-nots/ses-nots/r1",
            "type": "run.started",
            "task_id": "card-nots",
            "session_id": "ses-nots",
            "agent": "claude",
        }
        (session / "events.jsonl").write_text(
            json.dumps(record) + "\n", encoding="utf-8"
        )
        liveness.reset_cache()

        self.assertEqual(liveness.active_kinds(), {})

    def test_journal_scan_failure_degrades_to_map_only(self):
        with (
            mock.patch.object(
                run_events, "unfinished_runs", side_effect=RuntimeError("boom")
            ),
            mock.patch.object(runtime, "_active", {"card-map": "run"}),
            self.assertLogs("bridge.liveness", level="WARNING"),
        ):
            liveness.reset_cache()
            self.assertEqual(liveness.active_kinds(), {"card-map": "run"})

    def test_journal_scan_is_cached(self):
        with mock.patch.object(run_events, "unfinished_runs", return_value=[]) as scan:
            liveness.reset_cache()
            liveness.active_kinds()
            liveness.active_kinds()
            self.assertEqual(scan.call_count, 1)

            liveness.reset_cache()
            liveness.active_kinds()
            self.assertEqual(scan.call_count, 2)

    def test_no_state_root_is_safe(self):
        with mock.patch.object(runtime, "STATE_ROOT", self.root / "missing"):
            liveness.reset_cache()
            self.assertEqual(liveness.active_kinds(), {})
            self.assertIsNone(liveness.active_kind("card-x"))
            self.assertEqual(run_events.finish_orphan_runs(), 0)


class TestUnfinishedRuns(LivenessTestCase):
    def test_reads_unfinished_runs_from_meta(self):
        started = run_events.start_run("card-meta", "ses-m", "opencode", kind="plan")
        finished = run_events.start_run("card-meta", "ses-m", "opencode")
        run_events.finish_run(finished, "DONE")

        runs = run_events.unfinished_runs()

        self.assertEqual([run["run_id"] for run in runs], [started])
        self.assertEqual(runs[0]["task_id"], "card-meta")
        self.assertEqual(runs[0]["kind"], "plan")
        self.assertEqual(runs[0]["status"], "running")
        self.assertIsInstance(runs[0]["started_ts"], float)

    def test_falls_back_to_events_when_meta_is_missing(self):
        session = self.root / "runs" / "legacy-card" / "legacy-session"
        session.mkdir(parents=True)
        records = [
            {
                "seq": 1,
                "ts": 1000.0,
                "run_id": "legacy-card/legacy-session/r1",
                "type": "run.started",
                "task_id": "legacy-card",
                "session_id": "legacy-session",
                "kind": "implement",
            }
        ]
        (session / "events.jsonl").write_text(
            "\n".join(json.dumps(record) for record in records) + "\n",
            encoding="utf-8",
        )

        runs = run_events.unfinished_runs()

        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["run_id"], "legacy-card/legacy-session/r1")
        self.assertEqual(runs[0]["kind"], "implement")
        self.assertEqual(runs[0]["started_ts"], 1000.0)


class TestFinishOrphanRuns(LivenessTestCase):
    def test_startup_closes_orphans_and_is_idempotent(self):
        plan_run = run_events.start_run("card-1", "ses-1", "opencode", kind="plan")
        run_run = run_events.start_run("card-2", "ses-2", "opencode")

        closed = run_events.finish_orphan_runs()

        self.assertEqual(closed, 2)
        statuses = {
            run["run_id"]: run["status"]
            for run in run_events.list_runs("card-1") + run_events.list_runs("card-2")
        }
        self.assertEqual(statuses, {plan_run: "interrupted", run_run: "interrupted"})
        self.assertEqual(run_events.unfinished_runs(), [])
        self.assertEqual(liveness.active_kinds(), {})

        for run_id in (plan_run, run_run):
            events = run_events.read_events(run_id)
            self.assertEqual([event["seq"] for event in events], [1, 2])
            self.assertEqual(events[-1]["type"], "run.finished")
            self.assertEqual(events[-1]["status"], "interrupted")

        self.assertEqual(run_events.finish_orphan_runs(), 0)

    def test_does_not_close_a_run_the_current_process_considers_active(self):
        run_events.start_run("card-live", "ses-live", "opencode")

        with mock.patch.object(runtime, "_active", {"card-live": "run"}):
            self.assertEqual(run_events.finish_orphan_runs(), 0)

        self.assertEqual(len(run_events.unfinished_runs()), 1)

    def test_does_not_double_finish_a_run_finished_during_the_scan(self):
        run_id = run_events.start_run("card-race", "ses-race", "opencode")
        run_events.finish_run(run_id, "DONE")

        stale = [
            {
                "run_id": run_id,
                "task_id": "card-race",
                "kind": None,
                "started_ts": time.time(),
                "status": "running",
            }
        ]
        with mock.patch.object(run_events, "unfinished_runs", return_value=stale):
            self.assertEqual(run_events.finish_orphan_runs(), 0)

        events = run_events.read_events(run_id)
        finished = [event["status"] for event in events if event["type"] == "run.finished"]
        self.assertEqual(finished, ["DONE"])

    @staticmethod
    def _recovery_env():
        board = types.SimpleNamespace(
            list_triggered_tasks=lambda label: [], is_from_bot=lambda comment: False
        )
        agent = types.SimpleNamespace(force_cleanup=lambda: None)
        return (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(runtime, "AGENT", agent),
        )

    def test_skips_a_run_that_becomes_active_during_the_scan(self):
        run_id = run_events.start_run("card-new", "ses-new", "opencode")
        candidate = {
            "run_id": run_id,
            "task_id": "card-new",
            "kind": None,
            "started_ts": time.time(),
            "status": "running",
        }

        def scan(*_args, **_kwargs):
            # A webhook-started run acquires its slot and writes its journal
            # while the orphan scan is in progress.
            runtime._active["card-new"] = "run"
            return [candidate]

        with mock.patch.object(run_events, "unfinished_runs", side_effect=scan):
            self.assertEqual(run_events.finish_orphan_runs(), 0)

        runtime._active.pop("card-new", None)
        self.assertEqual(
            [run["run_id"] for run in run_events.unfinished_runs()], [run_id]
        )

    def test_recover_interrupted_closes_orphans_when_startup_opt_in(self):
        run_id = run_events.start_run("card-r", "ses-r", "opencode")
        board_patch, agent_patch = self._recovery_env()

        with board_patch, agent_patch:
            lifecycle.recover_interrupted(close_orphans=True)

        self.assertEqual(run_events.list_runs("card-r")[0]["status"], "interrupted")
        self.assertEqual(run_events.unfinished_runs(), [])

    def test_recover_interrupted_default_never_closes_live_journals(self):
        run_id = run_events.start_run("card-keep", "ses-keep", "opencode")
        board_patch, agent_patch = self._recovery_env()

        with board_patch, agent_patch:
            lifecycle.recover_interrupted()

        self.assertEqual(
            [run["run_id"] for run in run_events.unfinished_runs()], [run_id]
        )
        self.assertEqual(run_events.list_runs("card-keep")[0]["status"], "running")

    def test_orphan_cleanup_survives_a_broken_runs_tree(self):
        runs_root = self.root / "runs"
        runs_root.mkdir()
        (runs_root / "card-bad").write_text("not a directory", encoding="utf-8")

        self.assertEqual(run_events.finish_orphan_runs(), 0)


class TestAgreement(LivenessTestCase):
    def test_board_card_and_activity_agree_on_journal_liveness(self):
        run_events.start_run("c9", "ses-plan", "opencode", kind="plan")
        board = _FakeBoard()
        node = {
            "id": "ses-plan",
            "parent_id": None,
            "name": "main session",
            "kind": "main",
            "state": "idle",
            "model": None,
            "started_at": None,
            "ended_at": None,
            "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
            "cost_usd": None,
            "has_transcript": True,
            "available": True,
        }

        with (
            mock.patch.object(runtime, "BOARD", board),
            mock.patch.object(jobs, "is_busy", return_value=False),
            mock.patch.object(activity, "_oc_build", return_value=([node], True)),
        ):
            kanban.invalidate()
            card = kanban.board("b1")["cards"][0]
            detail = kanban.card("c9")
            out = activity.build_activity("c9", "ses-plan", "opencode", task_id="c9")

        self.assertEqual(card["active"], "plan")
        self.assertEqual(card["list_name"], "Planning")
        self.assertEqual(detail["card"]["active"], "plan")
        self.assertEqual(
            [run["kind"] for run in detail["runs"] if run.get("active")], ["plan"]
        )
        self.assertEqual(activity._active_jobs().get("c9"), "plan")
        self.assertEqual(out["nodes"][0]["state"], "running")
        self.assertEqual(out["runs"][0]["status"], "running")


if __name__ == "__main__":
    unittest.main()
