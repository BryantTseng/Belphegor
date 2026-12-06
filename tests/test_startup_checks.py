"""Startup checks for provider executables."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers import find_missing_executables  # noqa: E402
from providers.claude import ClaudeAgent  # noqa: E402
from providers.opencode import OpenCodeAgent  # noqa: E402


class FindMissingExecutablesTests(unittest.TestCase):
    def test_finds_commands_on_path(self):
        self.assertEqual(find_missing_executables(["sh"]), [])

    def test_reports_missing_command(self):
        self.assertEqual(find_missing_executables(["definitely-not-installed-xyz"]), ["definitely-not-installed-xyz"])

    def test_checks_absolute_paths_exist_and_are_executable(self):
        self.assertEqual(find_missing_executables(["/bin/sh"]), [])
        self.assertEqual(find_missing_executables(["/nonexistent/opencode"]), ["/nonexistent/opencode"])


class ProviderExecutableTests(unittest.TestCase):
    def test_opencode_reports_configured_binary(self):
        agent = OpenCodeAgent.from_env({"BELPHEGOR_OPENCODE_BIN": "/opt/opencode/bin/opencode"})
        self.assertEqual(agent.executables(), ["/opt/opencode/bin/opencode"])

    def test_claude_docker_mode_also_needs_docker(self):
        agent = ClaudeAgent.from_env({"CLAUDE_BIN": "/usr/bin/claude", "BELPHEGOR_CLAUDE_MODE": "docker"})
        self.assertEqual(agent.executables(), ["/usr/bin/claude", "docker"])

    def test_claude_host_mode_only_needs_claude(self):
        agent = ClaudeAgent.from_env({"CLAUDE_BIN": "/usr/bin/claude", "BELPHEGOR_CLAUDE_MODE": "host"})
        self.assertEqual(agent.executables(), ["/usr/bin/claude"])


if __name__ == "__main__":
    unittest.main()
