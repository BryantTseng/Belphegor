"""Model fallback list parsing and resolution."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers import (
    Task,
)


class TestModelFallbackList(unittest.TestCase):
    def test_parse_and_resolve_model_candidates(self):
        from providers import is_model_fallback_error, parse_model_list, resolve_model_candidates

        self.assertEqual(parse_model_list(None), [])
        self.assertEqual(
            parse_model_list(" openrouter/google/gemini-2.5-flash , , openrouter/anthropic/claude-haiku-5.5, openrouter/google/gemini-2.5-flash "),
            ["openrouter/google/gemini-2.5-flash", "openrouter/anthropic/claude-haiku-5.5"],
        )
        self.assertEqual(
            resolve_model_candidates("m_override, m1", ["m1", "m2"]),
            ["m_override", "m1", "m2"],
        )
        self.assertEqual(
            resolve_model_candidates(None, [], include_none=True),
            [None],
        )

        self.assertTrue(is_model_fallback_error("429 RESOURCE_EXHAUSTED: Quota exceeded"))
        self.assertTrue(is_model_fallback_error("OpenRouter: No allowed providers for this model"))
        self.assertTrue(is_model_fallback_error("Rate limit exceeded"))
        self.assertFalse(is_model_fallback_error("SyntaxError: unexpected EOF while parsing"))

    def test_opencode_falls_back_on_quota_error_and_stops_on_non_model_error(self):
        from unittest import mock
        from providers import AgentResult
        from providers.opencode import OpenCodeAgent

        agent = OpenCodeAgent(
            opencode_bin="opencode",
            model="openrouter/google/gemini-2.5-flash, openrouter/anthropic/claude-haiku-5.5",
            auditor_model="openrouter/google/gemini-2.5-pro, openrouter/z-ai/glm-5.3",
            worker_model="openrouter/mistralai/devstral-2512, openrouter/google/gemini-2.5-flash",
            base_env={},
        )
        self.assertEqual(agent.model, "openrouter/google/gemini-2.5-flash")
        self.assertEqual(
            agent.models,
            ["openrouter/google/gemini-2.5-flash", "openrouter/anthropic/claude-haiku-5.5"],
        )
        self.assertEqual(agent.worker_model, "openrouter/mistralai/devstral-2512")

        seen_models: list[str | None] = []

        def fake_streaming(**kwargs):
            m = kwargs.get("default_model")
            seen_models.append(m)
            if m == "openrouter/google/gemini-2.5-flash":
                return AgentResult(
                    text="⚠️ OpenCode ended with error:\n\n429 RESOURCE_EXHAUSTED: quota exceeded",
                    is_error=True,
                    model=m,
                )
            return AgentResult(text="done", session_id="ses_2", is_error=False, model=m)

        with tempfile.TemporaryDirectory() as tmp:
            t = Task(id="c1", title="Test")
            with mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming):
                res = agent.run_task(
                    task=t,
                    session_id=None,
                    prompt="hi",
                    system_instructions="sys",
                    resume=False,
                    cwd=Path(tmp),
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=Path(tmp),
                    timeout=30,
                    procs=set(),
                )
        self.assertFalse(res.is_error)
        self.assertEqual(res.text, "done")
        self.assertEqual(
            seen_models,
            ["openrouter/google/gemini-2.5-flash", "openrouter/anthropic/claude-haiku-5.5"],
        )

        # Non-model errors should NOT trigger fallback
        seen_non_model: list[str | None] = []

        def fake_non_model_err(**kwargs):
            m = kwargs.get("default_model")
            seen_non_model.append(m)
            return AgentResult(text="⚠️ OpenCode failed: permission denied", is_error=True, model=m)

        with tempfile.TemporaryDirectory() as tmp:
            t = Task(id="c2", title="Test2")
            with mock.patch.object(agent, "_run_streaming", side_effect=fake_non_model_err):
                res2 = agent.run_task(
                    task=t,
                    session_id=None,
                    prompt="hi",
                    system_instructions="sys",
                    resume=False,
                    cwd=Path(tmp),
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=Path(tmp),
                    timeout=30,
                    procs=set(),
                )
        self.assertTrue(res2.is_error)
        self.assertEqual(seen_non_model, ["openrouter/google/gemini-2.5-flash"])

        # Auditor fallback
        seen_audit: list[str | None] = []

        def fake_audit(**kwargs):
            m = kwargs.get("default_model")
            seen_audit.append(m)
            if m == "openrouter/google/gemini-2.5-pro":
                return AgentResult(text="429 rate limit exceeded", is_error=True, model=m)
            return AgentResult(text="AUDIT_PASS", is_error=False, model=m)

        with tempfile.TemporaryDirectory() as tmp:
            t = Task(id="c3", title="Audit")
            with mock.patch.object(agent, "_run_streaming", side_effect=fake_audit):
                out = agent.run_audit(t, "audit", "dossier", Path(tmp), 30, set())
        self.assertEqual(out, "AUDIT_PASS")
        self.assertEqual(seen_audit, ["openrouter/google/gemini-2.5-pro", "openrouter/z-ai/glm-5.3"])

    def test_stop_between_model_fallback_attempts_skips_the_next_attempt(self):
        from unittest import mock
        from providers import AgentResult
        from providers.opencode import OpenCodeAgent

        agent = OpenCodeAgent(
            opencode_bin="opencode",
            model="openrouter/google/gemini-2.5-flash, openrouter/anthropic/claude-haiku-5.5",
            base_env={},
        )
        seen: list[str | None] = []
        cancelled = {"value": False}

        def fake_streaming(**kwargs):
            seen.append(kwargs.get("default_model"))
            # The user stops the turn right after this attempt fails.
            cancelled["value"] = True
            return AgentResult(text="429 rate limit exceeded", is_error=True)

        with tempfile.TemporaryDirectory() as tmp:
            t = Task(id="c4", title="Stopped")
            with mock.patch.object(agent, "_run_streaming", side_effect=fake_streaming):
                res = agent.run_task(
                    task=t,
                    session_id=None,
                    prompt="hi",
                    system_instructions="sys",
                    resume=False,
                    cwd=Path(tmp),
                    env_extra={},
                    on_progress=None,
                    on_session_id=None,
                    log_dir=Path(tmp),
                    timeout=30,
                    procs=set(),
                    cancelled=lambda: cancelled["value"],
                )

        # A stop never spawns a second agent process for the same turn.
        self.assertTrue(res.is_error)
        self.assertEqual(seen, ["openrouter/google/gemini-2.5-flash"])


if __name__ == "__main__":
    unittest.main()
