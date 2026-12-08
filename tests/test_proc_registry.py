"""Tests for the per-card process registry and the runtime steering/cancel state.

Covers ``providers.common.ProcRegistry`` (card-scoped kill, TERM->KILL
escalation, container stop, discard) and the ``belphegor.runtime`` helpers other
workstreams code against (register/kill procs, steering inbox, cancel flags).
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

from belphegor import runtime  # noqa: E402
from providers import common  # noqa: E402
from providers.common import ProcRegistry  # noqa: E402
from providers.streaming import stream_process  # noqa: E402


class FakeProc:
    """Minimal stand-in for ``subprocess.Popen``."""

    def __init__(self, pid: int, *, exits_on_term: bool = False):
        self.pid = pid
        self.exits_on_term = exits_on_term
        self.exited = False
        self.terminated = False
        self.killed = False

    def poll(self):
        return 0 if self.exited else None

    def terminate(self):
        self.terminated = True
        if self.exits_on_term:
            self.exited = True

    def kill(self):
        self.killed = True
        self.exited = True


def _signal_effect(*procs: FakeProc):
    """os.killpg side effect that marks fakes exited when SIGTERM lands."""

    def apply(pid, sig):
        for proc in procs:
            if proc.pid != pid:
                continue
            if sig == common.signal.SIGTERM and proc.exits_on_term:
                proc.exited = True
            elif sig == common.signal.SIGKILL:
                proc.exited = True

    return apply


class ProcRegistryTests(unittest.TestCase):
    def test_add_len_contains_and_discard(self):
        reg = ProcRegistry()
        a, b = FakeProc(101), FakeProc(102)
        reg.add(a, card_id="A")
        reg.add(b, card_id="B")
        self.assertEqual(len(reg), 2)
        self.assertIn(a, reg)
        self.assertIn(b, reg)
        self.assertEqual(set(reg), {a, b})

        reg.discard(a)
        self.assertEqual(len(reg), 1)
        self.assertNotIn(a, reg)
        self.assertIn(b, reg)

        # Unknown / already-removed processes are safe no-ops.
        reg.discard(a)
        reg.discard(FakeProc(999))
        self.assertEqual(len(reg), 1)

    def test_kill_card_signals_only_that_card(self):
        reg = ProcRegistry()
        a, b = FakeProc(201, exits_on_term=True), FakeProc(202, exits_on_term=True)
        reg.add(a, card_id="A")
        reg.add(b, card_id="B")
        with mock.patch.object(common.os, "killpg") as killpg:
            killpg.side_effect = _signal_effect(a, b)
            signalled = reg.kill_card("A", grace=0.01)
        self.assertEqual(signalled, 1)
        signalled_pids = {call.args[0] for call in killpg.call_args_list}
        self.assertEqual(signalled_pids, {201})
        self.assertTrue(a.exited)
        self.assertFalse(b.exited)
        # B was never touched and is still tracked.
        self.assertIn(b, reg)

    def test_kill_card_isolated_per_card_id(self):
        reg = ProcRegistry()
        a1, a2 = FakeProc(301, exits_on_term=True), FakeProc(302, exits_on_term=True)
        other = FakeProc(303, exits_on_term=True)
        reg.add(a1, card_id="A")
        reg.add(a2, card_id="A")
        reg.add(other, card_id="OTHER")
        with mock.patch.object(common.os, "killpg") as killpg:
            killpg.side_effect = _signal_effect(a1, a2, other)
            self.assertEqual(reg.kill_card("A", grace=0.01), 2)
        signalled_pids = {call.args[0] for call in killpg.call_args_list}
        self.assertEqual(signalled_pids, {301, 302})
        self.assertFalse(other.exited)

    def test_kill_card_escalates_to_sigkill(self):
        reg = ProcRegistry()
        stuck = FakeProc(401)  # never exits on its own
        reg.add(stuck, card_id="A")
        with mock.patch.object(common.os, "killpg") as killpg:
            killpg.side_effect = _signal_effect(stuck)
            self.assertEqual(reg.kill_card("A", grace=0.05), 1)
        signals = [call.args[1] for call in killpg.call_args_list]
        self.assertEqual(
            signals, [common.signal.SIGTERM, common.signal.SIGKILL]
        )
        self.assertEqual({call.args[0] for call in killpg.call_args_list}, {401})

    def test_kill_card_skips_sigkill_after_clean_exit(self):
        reg = ProcRegistry()
        polite = FakeProc(402, exits_on_term=True)
        reg.add(polite, card_id="A")
        with mock.patch.object(common.os, "killpg") as killpg:
            killpg.side_effect = _signal_effect(polite)
            reg.kill_card("A", grace=0.05)
        signals = [call.args[1] for call in killpg.call_args_list]
        self.assertEqual(signals, [common.signal.SIGTERM])

    def test_kill_card_runs_docker_kill_for_containers(self):
        reg = ProcRegistry()
        proc = FakeProc(501, exits_on_term=True)
        reg.add(proc, card_id="A", container="belphegor-under-test")
        with mock.patch.object(common.os, "killpg") as killpg, mock.patch.object(
            common.subprocess, "run"
        ) as run:
            killpg.side_effect = _signal_effect(proc)
            self.assertEqual(reg.kill_card("A", grace=0.01), 1)
        run.assert_called_once_with(
            ["docker", "kill", "belphegor-under-test"], capture_output=True
        )

    def test_kill_card_unknown_id_is_safe(self):
        reg = ProcRegistry()
        reg.add(FakeProc(601), card_id="A")
        self.assertEqual(reg.kill_card("missing"), 0)
        self.assertEqual(reg.kill_card(None), 0)

    def test_kill_card_swallows_process_lookup_error(self):
        reg = ProcRegistry()
        proc = FakeProc(701)
        reg.add(proc, card_id="A")
        with mock.patch.object(common.os, "killpg") as killpg:
            killpg.side_effect = ProcessLookupError
            self.assertEqual(reg.kill_card("A", grace=0.01), 1)

    def test_legacy_plain_set_still_accepted_by_stream_process(self):
        plain: set = set()
        with stream_process(
            ["true"], cwd=ROOT, env=dict(os.environ), timeout=10, procs=plain
        ) as sp:
            self.assertIn(sp.proc, plain)
            sp.proc.wait(timeout=10)
        self.assertEqual(plain, set())


class RuntimeSteeringTests(unittest.TestCase):
    def setUp(self):
        for card in ("card-a", "card-b"):
            runtime.take_steer(card)
            runtime.clear_cancel(card)
        for proc in list(runtime._procs):
            runtime._procs.discard(proc)

    def test_procs_registry_is_proc_registry(self):
        self.assertIsInstance(runtime._procs, ProcRegistry)

    def test_register_and_kill_card_procs(self):
        a, b = FakeProc(801, exits_on_term=True), FakeProc(802, exits_on_term=True)
        runtime.register_proc("card-a", a, container=None)
        runtime.register_proc("card-b", b)
        try:
            with mock.patch.object(common.os, "killpg") as killpg:
                killpg.side_effect = _signal_effect(a, b)
                self.assertEqual(runtime.kill_card_procs("card-a"), 1)
            self.assertEqual(
                {call.args[0] for call in killpg.call_args_list}, {801}
            )
            self.assertIn(b, runtime._procs)
        finally:
            runtime.unregister_proc("card-a", a)
            runtime.unregister_proc("card-b", b)
        self.assertEqual(len(runtime._procs), 0)

    def test_has_procs_tracks_registration_per_card(self):
        proc = FakeProc(811)
        self.assertFalse(runtime.has_procs("card-a"))
        runtime.register_proc("card-a", proc)
        try:
            self.assertTrue(runtime.has_procs("card-a"))
            self.assertFalse(runtime.has_procs("card-b"))
            self.assertFalse(runtime.has_procs(None))
        finally:
            runtime.unregister_proc("card-a", proc)
        self.assertFalse(runtime.has_procs("card-a"))

    def test_register_unknown_and_unregister_foreign_is_safe(self):
        unattributed = FakeProc(901)
        runtime.register_proc(None, unattributed)
        self.assertEqual(runtime.kill_card_procs(None), 0)
        runtime.unregister_proc("card-a", unattributed)
        self.assertEqual(len(runtime._procs), 0)
        runtime.unregister_proc("card-a", FakeProc(902))
        self.assertEqual(len(runtime._procs), 0)

    def test_steer_queue_peek_take_drain(self):
        runtime.queue_steer("card-a", "c1", "first")
        runtime.queue_steer("card-a", "c2", "second")
        runtime.queue_steer("card-b", "c3", "other card")
        self.assertEqual(
            runtime.peek_steer("card-a"),
            [
                {"comment_id": "c1", "text": "first"},
                {"comment_id": "c2", "text": "second"},
            ],
        )
        # peek must not drain.
        self.assertEqual(len(runtime.peek_steer("card-a")), 2)
        drained = runtime.take_steer("card-a")
        self.assertEqual([item["comment_id"] for item in drained], ["c1", "c2"])
        self.assertEqual(runtime.peek_steer("card-a"), [])
        self.assertEqual(runtime.take_steer("card-a"), [])
        # Other cards keep their own inbox.
        self.assertEqual(len(runtime.peek_steer("card-b")), 1)

    def test_steer_unknown_card_is_safe(self):
        self.assertEqual(runtime.peek_steer("nope"), [])
        self.assertEqual(runtime.take_steer("nope"), [])
        self.assertEqual(runtime.peek_steer(None), [])

    def test_steer_without_a_comment_id_is_stored_as_empty(self):
        runtime.queue_steer("card-a", None, "no id yet")
        try:
            self.assertEqual(
                runtime.peek_steer("card-a"), [{"comment_id": "", "text": "no id yet"}]
            )
        finally:
            runtime.take_steer("card-a")

    def test_take_steer_only_drains_the_delivered_items(self):
        first = {"comment_id": "c1", "text": "first"}
        second = {"comment_id": "c2", "text": "second"}
        runtime.queue_steer("card-a", "c1", "first")
        runtime.queue_steer("card-a", "c2", "second")

        drained = runtime.take_steer("card-a", [first])

        self.assertEqual(drained, [first])
        # A steer queued while the turn was still starting stays for the next one.
        self.assertEqual(runtime.peek_steer("card-a"), [second])
        runtime.take_steer("card-a")

    def test_cancel_set_reason_clear(self):
        self.assertFalse(runtime.is_cancelled("card-a"))
        self.assertIsNone(runtime.cancel_reason("card-a"))
        runtime.cancel_card("card-a")
        self.assertTrue(runtime.is_cancelled("card-a"))
        self.assertEqual(runtime.cancel_reason("card-a"), "steer")
        runtime.cancel_card("card-b", reason="stop")
        self.assertEqual(runtime.cancel_reason("card-b"), "stop")
        runtime.clear_cancel("card-a")
        self.assertFalse(runtime.is_cancelled("card-a"))
        self.assertIsNone(runtime.cancel_reason("card-a"))
        # Unknown ids never raise.
        runtime.clear_cancel("missing")
        runtime.cancel_card(None)
        self.assertFalse(runtime.is_cancelled("missing"))
        self.assertIsNone(runtime.cancel_reason(None))

    def test_cancel_then_steer_are_independent(self):
        runtime.cancel_card("card-a")
        runtime.queue_steer("card-a", "c1", "text")
        self.assertEqual(runtime.cancel_reason("card-a"), "steer")
        self.assertEqual(len(runtime.peek_steer("card-a")), 1)
        runtime.clear_cancel("card-a")
        self.assertEqual(len(runtime.peek_steer("card-a")), 1)


if __name__ == "__main__":
    unittest.main()
