"""cwd/PWD environment pinning for spawned agent processes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers.agy import AgyAgent
from providers.claude import ClaudeAgent


class TestCwdEnvPinning(unittest.TestCase):
    """`Popen(cwd=...)` must also rewrite `PWD` so agents resolve the task worktree.

    Regression for card #1919730183070287226: OpenCode honors `process.env.PWD`, so a
    child spawned with `cwd=<worktree>` but an inherited `PWD=<bridge systemd cwd>`
    resolved (and committed to) the live clone instead of the isolated worktree.
    """

    def test_cwd_env_pins_pwd_and_drops_oldpwd(self):
        from providers import cwd_env

        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp).resolve()
            src = {"PWD": "/home/btsg/workspace/dotfiles", "OLDPWD": "/old", "PATH": "/usr/bin"}
            out = cwd_env(src, worktree)
            self.assertEqual(out["PWD"], str(worktree))
            self.assertNotIn("OLDPWD", out)
            self.assertEqual(out["PATH"], "/usr/bin")
            # Caller's dict is left untouched.
            self.assertEqual(src["PWD"], "/home/btsg/workspace/dotfiles")
            self.assertIn("OLDPWD", src)

    def test_all_agent_providers_spawn_with_pwd_pinned_to_cwd(self):
        import io
        from unittest import mock

        from providers.agy import AgyAgent
        from providers.claude import ClaudeAgent
        from providers.opencode import OpenCodeAgent

        class RecordingPopen:
            last_env: dict | None = None

            def __init__(self, cmd, cwd=None, env=None, **kwargs):
                type(self).last_env = dict(env or {})
                self.pid = 424242
                self.returncode = 0
                self.stdout = io.StringIO("")
                self.stdin = None

            def wait(self, *a, **k):
                return 0

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp).resolve()
            stale = {
                "PWD": "/home/btsg/workspace/belphegor",
                "OLDPWD": "/home/btsg/workspace/dotfiles",
            }
            agents = [
                AgyAgent(agy_bin=sys.executable, base_env={}),
                ClaudeAgent(claude_bin=sys.executable, mode="host", base_env={}),
                OpenCodeAgent(opencode_bin=sys.executable, base_env={}),
            ]
            for agent in agents:
                RecordingPopen.last_env = None
                with mock.patch("subprocess.Popen", RecordingPopen):
                    agent._run_streaming(
                        cmd=[sys.executable, "-c", "pass"],
                        cwd=cwd,
                        env=dict(stale),
                        timeout=30,
                        procs=set(),
                    )
                assert RecordingPopen.last_env is not None
                self.assertEqual(RecordingPopen.last_env["PWD"], str(cwd), agent.name)
                self.assertNotIn("OLDPWD", RecordingPopen.last_env, agent.name)

    def test_opencode_run_streaming_child_sees_worktree_pwd(self):
        from providers.opencode import OpenCodeAgent

        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp).resolve()
            child = (
                "import json, os; print(json.dumps({'type': 'text', 'part': "
                "{'text': os.environ.get('PWD', '') + '|' + os.getcwd()}}))"
            )
            agent = OpenCodeAgent(opencode_bin=sys.executable, base_env={})
            res = agent._run_streaming(
                cmd=[sys.executable, "-c", child],
                cwd=worktree,
                env={
                    "PWD": "/home/btsg/workspace/belphegor",
                    "OLDPWD": "/home/btsg/workspace/dotfiles",
                },
                timeout=30,
                procs=set(),
            )
            self.assertFalse(res.is_error)
            seen_pwd, seen_cwd = res.text.split("|", 1)
            self.assertEqual(seen_pwd, str(worktree))
            self.assertEqual(Path(seen_cwd).resolve(), worktree)


if __name__ == "__main__":
    unittest.main()
