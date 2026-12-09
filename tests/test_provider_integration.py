"""Cross-provider workdir/backlog/subagent audits and orchestrator mode."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers import (
    Attachment,
    ModelUsage,
    Task,
    estimate_model_cost_usd,
    format_usage_summary,
)
from providers.claude import ClaudeAgent


class TestCrossPlatformWorkdirBacklogAndSubagentAudits(unittest.TestCase):
    def test_agent_workdir_for_claude_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            scratch = root / "scratch"
            scratch.mkdir()

            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-q", "-m", "init"],
                cwd=repo,
                check=True,
            )
            wt = root / "wt"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "feat/wt", str(wt)], capture_output=True, check=True)

            claude_host = ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={})
            self.assertEqual(claude_host.agent_workdir(scratch), scratch)

            claude_docker = ClaudeAgent(claude_bin=sys.executable, mode="docker", base_env={})
            self.assertEqual(claude_docker.agent_workdir(scratch), Path("/work"))
            self.assertEqual(claude_docker.agent_workdir(wt), wt)

    def test_docker_workdir_mapping_for_inbound_and_outbound_attachments(self):
        import os

        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cwd = root / "task"
            (cwd / "out").mkdir(parents=True)
            (cwd / ".kanban-attachments").mkdir(parents=True)
            chart = cwd / "out" / "chart.png"
            chart.write_bytes(b"\x89PNGDATA")
            inbound = cwd / ".kanban-attachments" / "123456-spec.png"
            inbound.write_bytes(b"\x89PNGIN")
            outside = root / "secret.txt"
            outside.write_text("nope", encoding="utf-8")

            # Container path `/work/out/chart.png` maps cleanly to host `cwd/out/chart.png`
            res, err = bridge.resolve_attachable_path("/work/out/chart.png", cwd, agent_cwd=Path("/work"))
            self.assertIsNone(err)
            self.assertEqual(res, chart)

            # Traversal climbing out of `/work` is still rejected
            res, err = bridge.resolve_attachable_path("/work/../secret.txt", cwd, agent_cwd=Path("/work"))
            self.assertIsNone(res)
            self.assertIsNotNone(err)

            # Inbound prompt block renders `/work/.kanban-attachments/...` in Docker mode
            block = bridge.format_inbound_attachments(
                [Attachment(id="1", name="spec.png", kind="file", is_image=True, size_bytes=6, local_path=inbound)],
                host_cwd=cwd,
                agent_cwd=Path("/work"),
            )
            self.assertIn("`/work/.kanban-attachments/123456-spec.png`", block)

    def test_backlog_parking_ignores_cards_in_backlog(self):
        import os
        from unittest import mock

        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge
        from belphegor import runtime

        t = Task(id="7", title="Draft", project_id="b1")
        fake_backlog = mock.Mock(current_bucket=mock.Mock(return_value="backlog"))
        with mock.patch.object(runtime, "BOARD", fake_backlog, create=True):
            self.assertTrue(bridge.is_parked_in_backlog(t))
            self.assertFalse(bridge.needs_work(t))
        fake_todo = mock.Mock(current_bucket=mock.Mock(return_value="to-do"))
        with mock.patch.object(runtime, "BOARD", fake_todo, create=True):
            self.assertFalse(bridge.is_parked_in_backlog(t))

    def test_claude_subagent_audit_extraction_separates_parent_and_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "tu_parent", "name": "Read", "input": {"file_path": "/work/a.py"}},
                            {
                                "type": "tool_use",
                                "id": "tu_sub",
                                "name": "Agent",
                                "input": {
                                    "description": "Audit deps",
                                    "subagent_type": "Explore",
                                    "prompt": "Check Cargo.toml for risky deps",
                                },
                            },
                        ]
                    },
                },
                {
                    "type": "assistant",
                    "parent_tool_use_id": "tu_sub",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "tu_child_1", "name": "Bash", "input": {"command": "cargo tree"}},
                        ]
                    },
                },
                {
                    "type": "user",
                    "parent_tool_use_id": "tu_sub",
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "tu_child_1", "is_error": True},
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_sub",
                                "content": [{"type": "text", "text": "No risky deps found."}],
                            }
                        ]
                    },
                },
            ]
            (log_dir / "sess-sub.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")

            agent = ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={}, state_root=log_dir / "state")
            parent_calls = agent.extract_tool_calls("sess-sub", log_dir)
            self.assertEqual(len(parent_calls), 2)
            self.assertFalse(any("cargo tree" in c for c in parent_calls))

            subs = agent.extract_subagent_audits("sess-sub", log_dir)
            self.assertEqual(len(subs), 1)
            self.assertEqual(subs[0].name, "Audit deps (Explore)")
            self.assertEqual(subs[0].prompt, "Check Cargo.toml for risky deps")
            self.assertEqual(len(subs[0].tool_calls), 1)
            self.assertIn("- Bash [ERROR/DENIED]:", subs[0].tool_calls[0])
            self.assertEqual(subs[0].final_report, "No risky deps found.")

    def test_claude_model_detection_and_reported_cost_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = [
                {
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "model": "claude-sonnet-4-6",
                        "content": [{"type": "text", "text": "Working"}],
                        "usage": {"input_tokens": 1000, "output_tokens": 200},
                    },
                },
                {
                    "type": "assistant",
                    "parent_tool_use_id": "tu_sub",
                    "message": {
                        "id": "m2",
                        "model": "claude-haiku-4-5-20251001",
                        "content": [{"type": "text", "text": "Subagent"}],
                        "usage": {"input_tokens": 500, "output_tokens": 100},
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "Done.\nSTATUS: DONE",
                    "total_cost_usd": 0.0425,
                    "modelUsage": {
                        "claude-sonnet-4-6": {
                            "inputTokens": 1000,
                            "outputTokens": 200,
                            "cacheReadInputTokens": 4000,
                            "costUSD": 0.04,
                        },
                        "claude-haiku-4-5-20251001": {
                            "inputTokens": 500,
                            "outputTokens": 100,
                            "costUSD": 0.0025,
                        },
                    },
                },
            ]
            fake_cmd = [sys.executable, "-c", "print(" + repr("\n".join(json.dumps(e) for e in events)) + ")"]
            agent = ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={}, state_root=log_dir / "state")
            res = agent._run_streaming(
                cmd=fake_cmd,
                cwd=log_dir,
                env={},
                timeout=30,
                procs=set(),
                log_path=log_dir / "s-cost.jsonl",
                session_id="s-cost",
            )
            # Parent model is sonnet (not overridden by subagent haiku)
            self.assertEqual(res.model, "claude-sonnet-4-6")

            summary = agent.extract_usage_summary("s-cost", log_dir)
            self.assertAlmostEqual(summary.reported_cost_usd or 0.0, 0.0425, places=6)
            md = format_usage_summary(summary)
            self.assertIn("💰 **Estimated Cost:** **$0.0425**", md)
            self.assertIn("`claude-sonnet-4-6`", md)
            self.assertIn("reported by Claude Code", md)

    def test_openrouter_pricing_6hr_cache_and_slug_matching(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            env = {"BELPHEGOR_STATE_ROOT": str(state_root)}
            fetch_count = 0
            sample_payload = {
                "data": [
                    {
                        "id": "google/gemini-4-hydrogen",
                        "pricing": {"prompt": "0.0000015", "completion": "0.0000075", "input_cache_read": "0.000000075"},
                    },
                    {
                        "id": "anthropic/claude-sonnet-4.6:batch",
                        "pricing": {"prompt": "0.0000015", "completion": "0.0000075"},
                    },
                    {
                        "id": "anthropic/claude-sonnet-4.6",
                        "pricing": {"prompt": "0.000003", "completion": "0.000015", "input_cache_read": "0.0000003"},
                    },
                    {
                        "id": "anthropic/claude-haiku-4.5",
                        "pricing": {"prompt": "0.000001", "completion": "0.000005", "input_cache_read": "0.0000001"},
                    },
                ]
            }

            def fake_fetch(url: str) -> dict:
                nonlocal fetch_count
                fetch_count += 1
                return sample_payload

            # First call fetches & writes disk cache
            c1 = estimate_model_cost_usd(
                ModelUsage(model="gemini-4-hydrogen-medium", input_tokens=1_000_000, output_tokens=1_000_000),
                env=env,
                now=1000.0,
                fetcher=fake_fetch,
            )
            self.assertAlmostEqual(c1 or 0.0, 9.0, places=6)
            self.assertEqual(fetch_count, 1)

            # Second call within 6 hours hits disk cache (no refetch) and matches dot/hyphen & date suffix
            c2 = estimate_model_cost_usd(
                ModelUsage(model="claude-sonnet-4-6", input_tokens=1_000_000, output_tokens=0),
                env=env,
                now=1000.0 + 3600.0,
                fetcher=fake_fetch,
            )
            self.assertAlmostEqual(c2 or 0.0, 3.0, places=6)  # NOT 1.5 (:batch ignored!)
            self.assertEqual(fetch_count, 1)

            c3 = estimate_model_cost_usd(
                ModelUsage(model="claude-haiku-4-5-20251001", input_tokens=1_000_000, output_tokens=0),
                env=env,
                now=1000.0 + 3600.0,
                fetcher=fake_fetch,
            )
            self.assertAlmostEqual(c3 or 0.0, 1.0, places=6)
            self.assertEqual(fetch_count, 1)

            # After 6 hours (21600s), cache expires and refetches
            c4 = estimate_model_cost_usd(
                ModelUsage(model="claude-sonnet-4-6", input_tokens=1_000_000, output_tokens=0),
                env=env,
                now=1000.0 + 6 * 3600 + 5,
                fetcher=fake_fetch,
            )
            self.assertAlmostEqual(c4 or 0.0, 3.0, places=6)
            self.assertEqual(fetch_count, 2)

            # If refetch fails later, stale cache is still used gracefully
            def fail_fetch(url: str) -> dict:
                raise RuntimeError("offline")

            c5 = estimate_model_cost_usd(
                ModelUsage(model="claude-sonnet-4-6", input_tokens=1_000_000, output_tokens=0),
                env=env,
                now=1000.0 + 20 * 3600,
                fetcher=fail_fetch,
            )
            self.assertAlmostEqual(c5 or 0.0, 3.0, places=6)

    def test_pricing_url_blank_uses_openrouter_and_off_disables(self):
        from unittest import mock
        from providers import _load_openrouter_pricing

        with tempfile.TemporaryDirectory() as tmp:
            calls: list[str] = []

            def fetch(url: str) -> dict:
                calls.append(url)
                return {"data": []}

            with mock.patch("providers.pricing._pricing_mem_cache", None):
                _load_openrouter_pricing(
                    {"BELPHEGOR_STATE_ROOT": tmp, "BELPHEGOR_PRICING_URL": ""}, fetcher=fetch
                )
            self.assertEqual(calls, ["https://openrouter.ai/api/v1/models"])

            calls.clear()
            with mock.patch("providers.pricing._pricing_mem_cache", None):
                _load_openrouter_pricing(
                    {"BELPHEGOR_STATE_ROOT": tmp, "BELPHEGOR_PRICING_URL": "off"}, fetcher=fetch
                )
            self.assertEqual(calls, [])

    def test_invalid_pricing_cache_ttl_does_not_raise(self):
        from unittest import mock
        from providers import _load_openrouter_pricing

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "BELPHEGOR_STATE_ROOT": tmp,
                "BELPHEGOR_PRICING_URL": "off",
                "BELPHEGOR_PRICING_CACHE_TTL": "not-a-number",
            }
            with mock.patch("providers.pricing._pricing_mem_cache", None):
                self.assertEqual(_load_openrouter_pricing(env), {})

    def test_pricing_cache_ttl_fallbacks(self):
        from providers import PRICING_CACHE_TTL, _pricing_cache_ttl

        for invalid in ("", "abc", "-5"):
            with self.subTest(value=invalid):
                self.assertEqual(
                    _pricing_cache_ttl({"BELPHEGOR_PRICING_CACHE_TTL": invalid}),
                    PRICING_CACHE_TTL,
                )
        self.assertEqual(_pricing_cache_ttl({"BELPHEGOR_PRICING_CACHE_TTL": "0"}), 0)
        self.assertEqual(_pricing_cache_ttl({"BELPHEGOR_PRICING_CACHE_TTL": "123"}), 123)
        self.assertEqual(_pricing_cache_ttl({}), PRICING_CACHE_TTL)

    def test_count_pricing_models_dedupes_slug_aliases(self):
        from providers import _count_pricing_models

        rate = (0.0, 0.0, 0.0, 0.0)
        self.assertEqual(_count_pricing_models({"a/x": rate, "x": rate}), 1)
        self.assertEqual(_count_pricing_models({"a/x": rate, "b/x": rate, "x": rate}), 2)
        self.assertEqual(_count_pricing_models({"custom-model": rate}), 1)
        self.assertEqual(_count_pricing_models({}), 0)

class TestOrchestratorMode(unittest.TestCase):
    def test_is_orchestrator_and_system_prompt(self):
        import os
        from types import SimpleNamespace
        from unittest import mock

        from providers import Label

        os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
        import bridge
        from belphegor import runtime

        plain = Task(id="1", title="Normal task", labels=[Label(id="l1", title="direct")])
        jdi = Task(id="3", title="Quick job", labels=[Label(id="l1", title="direct"), Label(id="l3", title="just-do-it")])
        orch = Task(
            id="2",
            title="Big refactor",
            labels=[Label(id="l1", title="direct"), Label(id="l2", title="orchestrator")],
        )
        # Orchestrator is mandatory on every card; `just-do-it` no longer
        # disables it (the label is retired and ignored).
        self.assertTrue(bridge.is_orchestrator(plain))
        self.assertTrue(bridge.is_orchestrator(jdi))
        self.assertTrue(bridge.is_orchestrator(orch))
        self.assertIsNone(bridge._default_orchestrator_model("claude", {}))
        self.assertIsNone(bridge._default_orchestrator_model("opencode", {"BELPHEGOR_ORCHESTRATOR_MODEL": ""}))
        self.assertIsNone(bridge._default_orchestrator_model("claude", {"BELPHEGOR_ORCHESTRATOR_MODEL": "   "}))
        self.assertEqual(
            bridge._default_orchestrator_model("claude", {"BELPHEGOR_ORCHESTRATOR_MODEL": "opus"}),
            "opus",
        )
        self.assertEqual(
            bridge._default_orchestrator_model("opencode", {"BELPHEGOR_ORCHESTRATOR_MODEL": "custom-orch"}),
            "custom-orch",
        )

        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            with mock.patch.dict(
                bridge.ENV,
                {"BELPHEGOR_PROMPTS_FILE": str(cwd / "prompt-overrides.json")},
            ):
                p_plain = bridge.system_prompt(plain, [], cwd, orchestrator=False)
                with mock.patch.object(
                    runtime, "AGENT", SimpleNamespace(name="claude"), create=True
                ):
                    p_orch = bridge.system_prompt(orch, [], cwd, orchestrator=True)
                self.assertNotIn("ORCHESTRATOR / COORDINATOR MODE IS ACTIVE", p_plain)
                self.assertIn("ORCHESTRATOR / COORDINATOR MODE IS ACTIVE", p_orch)
                self.assertIn("`Agent` tool", p_orch)

                # Diagram policy: diagrams are a first-class report tool in the
                # single supported format — one self-contained inline SVG block.
                p_plan = bridge.system_prompt(plain, [], cwd, plan_only=True)
                for prompt in (p_plan, p_plain):
                    self.assertIn("first-class", prompt)
                    self.assertIn("kb-diagram", prompt)
                    self.assertIn("```svg", prompt)
                    self.assertIn("single self-contained `<svg>`", prompt)
                    self.assertNotIn("```mermaid", prompt)
                    self.assertNotIn("```diagram-design", prompt)

    def test_system_prompt_passes_derived_phase_to_skills_pack(self):
        from types import SimpleNamespace
        from unittest import mock

        from providers import Label

        import bridge
        from belphegor import prompt_build, runtime

        task = Task(id="9", title="T", labels=[Label(id="l1", title="direct")])
        pack = SimpleNamespace(version="9.9.9")
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(
                    bridge.ENV,
                    {"BELPHEGOR_PROMPTS_FILE": str(Path(tmp) / "prompt-overrides.json")},
                ),
                mock.patch.object(prompt_build.skills_pack, "enabled", return_value=True),
                mock.patch.object(prompt_build.skills_pack, "resolve", return_value=pack),
                mock.patch.object(
                    prompt_build.skills_pack, "prompt_block", return_value="SKILLS"
                ) as prompt_block,
                mock.patch.object(
                    runtime, "AGENT", SimpleNamespace(name="opencode"), create=True
                ),
            ):
                bridge.system_prompt(task, [], Path(tmp), plan_only=True, orchestrator=False)
                prompt_block.assert_called_once_with(
                    pack, "opencode", "plan", inline_body=False
                )
                prompt_block.reset_mock()
                bridge.system_prompt(
                    task, [], Path(tmp), phase="review", orchestrator=False
                )
                prompt_block.assert_called_once_with(
                    pack, "opencode", "review", inline_body=False
                )

    def test_model_override_for_claude(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "work"
            cwd.mkdir()

            claude = ClaudeAgent(
                claude_bin="/usr/local/bin/claude",
                mode="docker",
                state_root=tmp_path / "state",
                model="sonnet",
                base_env={},
            )
            task = Task(id="10", title="Orch card")
            docker_cmd = claude._build_docker_cmd(
                task=task,
                session_id="11111111-2222-3333-4444-555555555555",
                prompt="Plan and delegate",
                system_instructions="Be coordinator.",
                resume=False,
                cwd=cwd,
                env_extra={},
                run_token="tok",
                tmp_dir=tmp_path,
                container_name="kanban-task-10-abcd",
                model_override="opus",
            )
            idx = docker_cmd.index("--model")
            self.assertEqual(docker_cmd[idx + 1], "opus")

            host_cmd = claude._build_host_cmd(
                session_id="11111111-2222-3333-4444-555555555555",
                prompt="Plan and delegate",
                system_instructions="Be coordinator.",
                resume=False,
                model_override="opus",
            )
            self.assertEqual(host_cmd[host_cmd.index("--model") + 1], "opus")


if __name__ == "__main__":
    unittest.main()
