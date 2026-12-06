"""Pluggable access tools: registry filtering, validation, credentials, and prompt generation."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bridge  # noqa: E402
from tools import describe_access_tools, load_access_tools  # noqa: E402
from tools.aws import AwsElevatedTool, AwsTool  # noqa: E402
from tools.gh import GhTool  # noqa: E402

NO_AP = "/nonexistent/ap-bin"


def _env(**extra: str) -> dict[str, str]:
    env = {"AP_BIN": NO_AP, "BELPHEGOR_AWS_READONLY_PROFILES": "dev,stage"}
    env.update(extra)
    return env


class LoadAccessToolsTests(unittest.TestCase):
    def setUp(self):
        self.no_azure = mock.patch("tools.azure.AZURE_DIR", Path("/nonexistent/azure"))
        self.no_azure.start()
        self.gh_present = mock.patch.object(GhTool, "available", return_value=True)
        self.gh_present.start()

    def tearDown(self):
        self.no_azure.stop()
        self.gh_present.stop()

    def test_unset_enables_every_available_tool(self):
        self.assertEqual(sorted(load_access_tools(_env())), ["aws", "aws-elevated", "gh"])

    def test_bridge_tools_restricts_to_listed_tools(self):
        tools = load_access_tools(_env(BELPHEGOR_TOOLS="aws"))
        self.assertEqual(list(tools), ["aws"])

    def test_unavailable_tools_are_hidden(self):
        with mock.patch.object(GhTool, "available", return_value=False):
            tools = load_access_tools(_env(BELPHEGOR_TOOLS="gh,aws", BELPHEGOR_AWS_READONLY_PROFILES=""))
        self.assertEqual(tools, {})

    def test_unknown_names_in_bridge_tools_are_ignored(self):
        tools = load_access_tools(_env(BELPHEGOR_TOOLS="gh,kubectl"))
        self.assertEqual(list(tools), ["gh"])


class DescribeAccessToolsTests(unittest.TestCase):
    def test_reports_enabled_unavailable_and_disabled_tools(self):
        with mock.patch.object(GhTool, "available", return_value=True), mock.patch(
            "tools.azure.AZURE_DIR", Path("/nonexistent/azure")
        ):
            states = {t["kind"]: t for t in describe_access_tools(_env(BELPHEGOR_TOOLS="gh,azure,aws"))}
        self.assertEqual(states["gh"]["state"], "enabled")
        self.assertEqual(states["azure"]["state"], "unavailable")
        self.assertEqual(states["aws"]["state"], "enabled")
        self.assertEqual(states["aws"]["variants"], ["dev", "stage"])
        self.assertEqual(states["aws-elevated"]["state"], "disabled")


class AwsToolTests(unittest.TestCase):
    def test_readonly_profile_is_validated(self):
        tool = AwsTool(_env())
        self.assertIsNone(tool.validate("dev"))
        self.assertIn("not a READONLY profile", tool.validate("prod"))
        self.assertIn("needs a profile", tool.validate(""))

    def test_elevated_accepts_any_profile(self):
        tool = AwsElevatedTool(_env())
        self.assertIsNone(tool.validate("prod"))
        self.assertIn("needs a profile", tool.validate(""))

    def test_describe_lists_profiles(self):
        self.assertIn("profiles: dev, stage", AwsTool(_env()).describe())
        self.assertEqual(
            AwsElevatedTool(_env()).describe(),
            "aws-elevated:<profile> (write access, one run only; ask only when really needed)",
        )

    def test_describe_caps_profile_list(self):
        profiles = ",".join(f"p{i}" for i in range(1, 13))
        text = AwsTool(_env(BELPHEGOR_AWS_READONLY_PROFILES=profiles)).describe()
        self.assertIn("profiles: p1, p2, p3, p4, p5, p6, p7, p8, p9, p10", text)
        self.assertIn(", +2 more", text)
        self.assertNotIn("p11", text)

    def test_credentials_parse_export_and_region(self):
        export = "AWS_ACCESS_KEY_ID=AKIA\nAWS_SECRET_ACCESS_KEY=s3cr3t\nOTHER=x\n"
        results = [
            mock.Mock(stdout=export),
            mock.Mock(stdout="eu-west-1\n"),
        ]
        with mock.patch("tools.aws.subprocess.run", side_effect=results) as run:
            creds = AwsTool(_env()).credentials("dev", tempfile.gettempdir())
        self.assertEqual(creds["AWS_ACCESS_KEY_ID"], "AKIA")
        self.assertEqual(creds["AWS_REGION"], "eu-west-1")
        self.assertEqual(creds["AWS_DEFAULT_REGION"], "eu-west-1")
        self.assertNotIn("OTHER", creds)
        self.assertEqual(run.call_args_list[0].args[0][:3], ["aws", "--profile", "dev"])

    def test_credentials_reject_non_readonly_profile(self):
        with self.assertRaises(RuntimeError):
            AwsTool(_env()).credentials("prod", tempfile.gettempdir())


class BridgeIntegrationTests(unittest.TestCase):
    def test_normalize_rejects_disabled_tool(self):
        with mock.patch.dict(bridge.ENV, _env(BELPHEGOR_TOOLS="gh"), clear=True):
            item, err = bridge.normalize_access_item("aws:dev")
        self.assertIsNone(item)
        self.assertIn("unknown or disabled", err)

    def test_normalize_accepts_enabled_readonly_profile(self):
        with mock.patch.dict(bridge.ENV, _env(BELPHEGOR_TOOLS="aws"), clear=True):
            self.assertEqual(bridge.normalize_access_item("`AWS:dev`"), ("aws:dev", None))
            item, err = bridge.normalize_access_item("aws:prod")
        self.assertIsNone(item)
        self.assertIn("not a READONLY profile", err)

    def test_prompt_lists_only_enabled_tools(self):
        task = bridge.Task(id="1", title="t")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
            bridge.ENV, _env(BELPHEGOR_TOOLS="aws"), clear=True
        ), mock.patch.dict(bridge.ENV, {"BELPHEGOR_PROMPTS_FILE": str(Path(d) / "prompts.json")}):
            prompt = bridge.system_prompt(task, [], Path(d))
        self.assertIn("aws:<profile> (read-only; profiles: dev, stage)", prompt)
        self.assertNotIn("GitHub CLI", prompt)
        self.assertNotIn("gh pr create", prompt)

    def test_prompt_without_tools_says_so(self):
        task = bridge.Task(id="1", title="t")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
            bridge.ENV, _env(BELPHEGOR_TOOLS="kubectl"), clear=True
        ), mock.patch.dict(bridge.ENV, {"BELPHEGOR_PROMPTS_FILE": str(Path(d) / "prompts.json")}):
            prompt = bridge.system_prompt(task, [], Path(d))
        self.assertIn("No external access tools are enabled", prompt)


if __name__ == "__main__":
    unittest.main()
