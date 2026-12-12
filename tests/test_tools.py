"""Declarative access tools: config loading, availability, credentials, prompts."""

from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from belphegor import prompt_build, runtime  # noqa: E402
from providers import Task  # noqa: E402
from tools import (  # noqa: E402
    Tool,
    declared_access_tools,
    describe_access_tools,
    load_access_tools,
)

TOOLS_TOML = """
[tools.gh]
description = "GitHub CLI as the user"
check = "true"
env = { GH_TOKEN = "cmd:printf tok" }
opens_pr = true

[tools.deploy]
description = "Deploy CLI, one run only"
check = "false"
one_run = true
"""


def _config(directory: Path, body: str) -> dict[str, str]:
    path = directory / "config.toml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return {"BELPHEGOR_CONFIG_FILE": str(path)}


class LoadAccessToolsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_declared_available_tool_is_loaded(self):
        env = _config(self.tmp, TOOLS_TOML)
        tools = load_access_tools(env)
        self.assertEqual(list(tools), ["gh"])
        self.assertEqual(tools["gh"].description, "GitHub CLI as the user")
        self.assertTrue(tools["gh"].opens_pr)

    def test_failing_check_is_unavailable(self):
        env = _config(self.tmp, TOOLS_TOML)
        tools = load_access_tools(env)
        self.assertNotIn("deploy", tools)
        states = {t["kind"]: t["state"] for t in describe_access_tools(env)}
        self.assertEqual(states, {"gh": "enabled", "deploy": "unavailable"})

    def test_invalid_and_scalar_entries_are_skipped(self):
        env = _config(
            self.tmp,
            """
            [tools]
            not-a-table = "x"

            [tools.gh]
            description = "GitHub CLI as the user"

            [tools.Bad]
            description = "uppercase kind"
            """,
        )
        with self.assertLogs("bridge.tools", level="WARNING") as logs:
            tools = load_access_tools(env)
        self.assertEqual(list(tools), ["gh"])
        self.assertEqual(len(logs.output), 2)

    def test_empty_or_missing_config_yields_no_tools(self):
        self.assertEqual(load_access_tools({"BELPHEGOR_CONFIG_FILE": str(self.tmp / "missing.toml")}), {})
        empty = _config(self.tmp, "")
        self.assertEqual(load_access_tools(empty), {})
        self.assertEqual(describe_access_tools(empty), [])

    def test_retired_settings_keys_are_ignored_silently(self):
        env = _config(
            self.tmp,
            """
            [tools]
            enabled = "gh"
            ap_bin = "~/.cargo/bin/ap"
            aws_readonly_profiles = ""
            """,
        )
        with self.assertNoLogs("bridge.tools", level="WARNING"):
            self.assertEqual(load_access_tools(env), {})

    def test_invalid_toml_never_crashes(self):
        path = self.tmp / "config.toml"
        path.write_text("[tools.gh\n", encoding="utf-8")
        with self.assertLogs("bridge.tools", level="WARNING"):
            self.assertEqual(load_access_tools({"BELPHEGOR_CONFIG_FILE": str(path)}), {})

    def test_declared_tools_ignore_check_availability(self):
        env = _config(self.tmp, TOOLS_TOML)
        declared = declared_access_tools(env)
        self.assertEqual(list(declared), ["gh", "deploy"])
        self.assertTrue(declared["deploy"].one_run)
        self.assertNotIn("deploy", load_access_tools(env))


class ToolDescribeTests(unittest.TestCase):
    def test_entry_is_kind_and_description(self):
        self.assertEqual(Tool("gh", "GitHub CLI").describe(), "gh (GitHub CLI)")

    def test_empty_description_renders_just_the_kind(self):
        self.assertEqual(Tool("deploy").describe(), "deploy")


class ToolCredentialsTests(unittest.TestCase):
    def test_cmd_env_is_captured_and_stripped(self):
        tool = Tool("gh", env={"GH_TOKEN": "cmd:printf 'tok\\n'"})
        self.assertEqual(tool.credentials("/tmp/run"), {"GH_TOKEN": "tok"})

    def test_failing_cmd_includes_stderr(self):
        tool = Tool("gh", env={"GH_TOKEN": "cmd:printf boom >&2; exit 3"})
        with self.assertRaises(RuntimeError) as ctx:
            tool.credentials("/tmp/run")
        self.assertIn("boom", str(ctx.exception))

    def test_tmpdir_and_home_expansion(self):
        tool = Tool(
            "azure",
            env={"AZURE_CONFIG_DIR": "{tmpdir}/azure", "HOME_CFG": "~/bel"},
        )
        creds = tool.credentials("/tmp/run")
        self.assertEqual(creds["AZURE_CONFIG_DIR"], "/tmp/run/azure")
        self.assertEqual(creds["HOME_CFG"], str(Path("~/bel").expanduser()))

    def test_env_var_expansion(self):
        with mock.patch.dict(os.environ, {"BEL_TEST_DIR": "/tmp/bel"}):
            tool = Tool("x", env={"PATH_HINT": "$BEL_TEST_DIR/sub"})
        self.assertEqual(tool.credentials("/tmp/run")["PATH_HINT"], "/tmp/bel/sub")


class PromptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.task = Task(id="1", title="t")

    def _prompt(self, config: dict[str, str]) -> str:
        env = {
            **config,
            "BELPHEGOR_PROMPTS_FILE": str(self.tmp / "prompts.json"),
        }
        with mock.patch.dict(runtime.ENV, env, clear=True):
            return prompt_build.system_prompt(self.task, [], self.tmp)

    def test_declared_tool_is_listed_in_the_prompt(self):
        prompt = self._prompt(_config(self.tmp, TOOLS_TOML))
        self.assertIn("gh (GitHub CLI as the user)", prompt)
        self.assertNotIn("deploy (Deploy CLI", prompt)

    def test_no_tools_says_so(self):
        prompt = self._prompt(_config(self.tmp, ""))
        self.assertIn("No external access tools are enabled", prompt)


class NormalizeAccessItemTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = _config(Path(tmp.name), TOOLS_TOML)
        p = mock.patch.dict(runtime.ENV, self.env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def test_declared_bare_kind_is_accepted(self):
        from belphegor import approvals

        self.assertEqual(approvals.normalize_access_item("`GH`"), ("gh", None))

    def test_variant_form_is_rejected(self):
        from belphegor import approvals

        item, err = approvals.normalize_access_item("gh:work")
        self.assertIsNone(item)
        self.assertIn("bare tool kinds", err)

    def test_undeclared_kind_is_rejected(self):
        from belphegor import approvals

        item, err = approvals.normalize_access_item("kubectl")
        self.assertIsNone(item)
        self.assertIn("unknown or disabled", err)


if __name__ == "__main__":
    unittest.main()
