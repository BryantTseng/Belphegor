#!/usr/bin/env python3
"""Pin Phase 5 runner-completion pure contracts for the Rust port.

Captures deterministic cases from the Python oracle:

* ``runner._access_reason`` for ACCESS_REQUEST "why" extraction;
* declarative access tools (`tools/__init__.py`): declared flags, credentials,
  `approvals.credentials_for` / `gh_fence_env` / `pr_access_tool`;
* workspace gate counts (`workspace.commits_ahead` / `unpushed_commits`) for a
  fixed local git scenario.

The Rust integration test ``rust/tests/runner_completion.rs`` reads the same
fixture. This script compares the stored fixture with a fresh Python capture and
runs that Rust test.

    python3 tools/parity/runner_completion_parity.py
    python3 tools/parity/runner_completion_parity.py --capture
    python3 tools/parity/runner_completion_parity.py --no-cargo
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from belphegor import approvals, runner  # noqa: E402
import tools  # noqa: E402

FIXTURE = ROOT / "rust" / "tests" / "fixtures" / "runner_completion.json"

FAKE_TOOLS = {
    "gh": type("T", (), {"kind": "gh", "opens_pr": True, "one_run": False})(),
    "gitlab": type("T", (), {"kind": "gitlab", "opens_pr": True, "one_run": False})(),
    "deploy": type("T", (), {"kind": "deploy", "opens_pr": False, "one_run": True})(),
}

TOOLS_TOML = """\
[tools.gh]
description = "GitHub CLI as the user"
check = "true"
env = { GH_TOKEN = "cmd:printf 'tok\\\\n'", GH_HOST = "cmd:printf boom >&2; exit 3" }
opens_pr = true

[tools.deploy]
description = "Deploy CLI, one run only"
check = "false"
env = { AZURE_CONFIG_DIR = "{tmpdir}/azure", HOME_CFG = "~/bel" }
one_run = true

[tools.gitlab]
description = "GitLab CLI"
check = "exit 1"
opens_pr = true

[tools.locked]
description = "No check needed"
env = { LITERAL = "value" }
"""


def access_reason_cases() -> list[dict]:
    replies = [
        "Intro prose that is not the reason.\n\nACCESS_REQUEST: gh\nPush the branch and open the PR.\n\nSTATUS: NEEDS_INPUT",
        "## TL;DR\nWe need gh to push the fix.\n\nACCESS_REQUEST: gh\n\nSTATUS: NEEDS_INPUT",
        "ACCESS_REQUEST: `gh`, deploy — deploy the stack\n\nSTATUS: NEEDS_INPUT",
        "Intro paragraph.\n\n## Details\nMore.\n\nSTATUS: NEEDS_INPUT",
        "```\nACCESS_REQUEST: gh\n```\n\nFirst real paragraph.",
        "**TL;DR:** Ship it.\n\nSTATUS: NEEDS_INPUT",
    ]
    out = []
    with mock.patch.object(approvals, "load_access_tools", return_value=FAKE_TOOLS):
        for reply in replies:
            marker = runner.ACCESS_REQUEST_RE.search(reply)
            out.append(
                {
                    "reply": reply,
                    "has_marker": marker is not None,
                    "reason": runner._access_reason(reply, marker),
                }
            )
    return out


def tool_cases() -> dict:
    with tempfile.TemporaryDirectory(prefix="belphegor-runner-completion-") as tmp:
        path = Path(tmp) / "config.toml"
        path.write_text(TOOLS_TOML, encoding="utf-8")
        env = {"BELPHEGOR_CONFIG_FILE": str(path)}
        with mock.patch.dict(os.environ, {"HOME": "/home/tester"}):
            declared = tools.declared_access_tools(env)
            available = tools.load_access_tools(env)
            creds_tool = declared["deploy"].credentials("/tmp/run")
            gh_tool = declared["gh"]
            try:
                gh_tool.credentials("/tmp/run")
                gh_error = None
            except RuntimeError as exc:
                gh_error = str(exc)
        with mock.patch.object(approvals, "load_access_tools", return_value=available):
            pr_tool = approvals.pr_access_tool(env)
            credentials, errors = approvals.credentials_for(
                ["deploy", "missing"], "/tmp/run"
            )
            fence_none = approvals.gh_fence_env([], "/tmp/run")
            fence_gh = approvals.gh_fence_env(["gh"], "/tmp/run")
            fence_other_pr = approvals.gh_fence_env(["gitlab"], "/tmp/run")
            fence_deploy = approvals.gh_fence_env(["deploy"], "/tmp/run")
        all_declared = {}
        for kind, tool in tools.declared_access_tools(env).items():
            all_declared[kind] = {
                "opens_pr": tool.opens_pr,
                "one_run": tool.one_run,
                "available": tool.available(),
            }
    return {
        "config_toml": TOOLS_TOML,
        "declared_flags": all_declared,
        "declared_order": list(all_declared),
        "available_order": list(available),
        "pr_tool": pr_tool,
        "deploy_credentials": creds_tool,
        "gh_error": gh_error,
        "credentials_env": credentials,
        "credentials_errors": errors,
        "fence_none": fence_none,
        "fence_gh": fence_gh,
        "fence_other_pr": fence_other_pr,
        "fence_deploy": fence_deploy,
    }


def git_gate_cases() -> dict:
    with tempfile.TemporaryDirectory(prefix="belphegor-gate-parity-") as tmp:
        root = Path(tmp)
        repo = root / "repo"
        repo.mkdir()
        remote = root / "remote.git"
        remote.mkdir()

        def git(path: Path, *args: str) -> str:
            return subprocess.run(
                ["git", "-c", "user.name=T", "-c", "user.email=t@e.test", *args],
                cwd=path,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        git(repo, "init", "-q", "-b", "main")
        git(repo, "commit", "-q", "--allow-empty", "-m", "base")
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "-b", "feature")
        git(repo, "commit", "-q", "--allow-empty", "-m", "one")
        git(repo, "commit", "-q", "--allow-empty", "-m", "two")
        never_pushed = {
            "commits_ahead_base": workspace_commits_ahead(repo, base),
            "commits_ahead_head": workspace_commits_ahead(repo, "HEAD"),
            "commits_ahead_missing": workspace_commits_ahead(repo, "no-such-ref"),
            "commits_ahead_blank": workspace_commits_ahead(repo, ""),
            "unpushed_never_pushed": workspace_unpushed(repo, "feature"),
        }
        git(remote, "init", "-q", "--bare")
        git(repo, "remote", "add", "origin", str(remote))
        git(repo, "push", "-q", "-u", "origin", "feature")
        git(repo, "commit", "-q", "--allow-empty", "-m", "local-only")
        pushed = {
            "unpushed_after_local_commit": workspace_unpushed(repo, "feature"),
        }
    return {"never_pushed": never_pushed, "pushed": pushed}


def workspace_commits_ahead(repo: Path, base: str | None) -> int | None:
    from belphegor import workspace

    return workspace.commits_ahead(repo, base)


def workspace_unpushed(repo: Path, branch: str | None) -> int | None:
    from belphegor import workspace

    return workspace.unpushed_commits(repo, branch)


def build_fixture() -> dict:
    return {
        "access_reasons": access_reason_cases(),
        "tools": tool_cases(),
        "git_gates": git_gate_cases(),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture", action="store_true")
    parser.add_argument("--no-cargo", action="store_true")
    args = parser.parse_args()
    fresh = build_fixture()
    if args.capture:
        FIXTURE.write_text(
            json.dumps(fresh, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(f"captured {FIXTURE.relative_to(ROOT)}")
        return 0
    if not FIXTURE.exists():
        print(f"missing fixture {FIXTURE.relative_to(ROOT)}; run with --capture")
        return 2
    stored = json.loads(FIXTURE.read_text(encoding="utf-8"))
    if stored != fresh:
        print("runner_completion fixture mismatch; re-run with --capture")
        return 1
    if not args.no_cargo:
        result = subprocess.run(
            ["cargo", "test", "--test", "runner_completion"],
            cwd=ROOT / "rust",
        )
        if result.returncode != 0:
            return 1
    print("runner completion parity: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
