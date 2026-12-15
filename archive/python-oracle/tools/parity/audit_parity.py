#!/usr/bin/env python3
"""Pin the Python audit contract for the Rust port.

Captures deterministic fixtures for the Phase 4b audit port:

- ``VERDICT_RE`` parsing + flag filtering;
- dossier assembly (scratch, single-repo, multi-repo) over fixed git repos;
- usage/cost summary formatting with fixed pricing overrides;
- Claude and OpenCode transcript extraction (tool calls, subagent audits,
  usage summary) from fixed event logs.

The Rust integration test ``rust/tests/audit.rs`` replays every fixture case
against ``belphegord::audit`` and the Rust providers, asserting byte-identical
strings and structured values.

    python3 tools/parity/audit_parity.py            # check + cargo test audit
    python3 tools/parity/audit_parity.py --capture  # (re)write fixture
    python3 tools/parity/audit_parity.py --check    # verify fixture only
    python3 tools/parity/audit_parity.py --no-rust  # skip cargo test

Exit codes: 0 clean, 1 fixture/cargo mismatch, 2 setup failure.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "parity-audit-secret")

import belphegor.audit as py_audit  # noqa: E402
from belphegor import runtime as py_runtime  # noqa: E402
from providers import Comment, SubagentAudit, Task  # noqa: E402
from providers.claude import ClaudeAgent  # noqa: E402
from providers.opencode import OpenCodeAgent  # noqa: E402
from providers.pricing import format_usage_summary  # noqa: E402

FIXTURE = ROOT / "rust" / "tests" / "fixtures" / "audit_parity.json"

REPO_FIXTURE = {
    "author_name": "Fixture",
    "author_email": "fixture@example.test",
    "date": "2026-01-01T00:00:00Z",
    "initial_message": "initial",
    "second_message": "second",
    "initial_files": [
        ["README.md", "scratch\n"],
        ["src/old.txt", "old\n"],
        [".kanban-attachments/pic.png", "png\n"],
    ],
    "second_files": [
        ["src/old.txt", "new\n"],
        ["src/new.txt", "added\n"],
        ["notes.md", "hi\n"],
    ],
    "uncommitted_files": [["notes.md", "dirty\n"], ["untracked.txt", "u\n"]],
}

COMMENTS = [
    {"author": "belphegor", "body": "⏳ _Working on it…_"},
    {"author": "alice", "body": "Please fix\n\n**details**"},
    {"author": "belphegor", "body": "🔍 Audit: previous run"},
    {"author": "belphegor", "body": "⚙️ Configure this run"},
    {"author": "bob", "body": "x" * 2100},
    {"author": "", "body": "Second note ✓"},
    {"author": "belphegor", "body": "🤖 Claude 🔍 Audit: reviewing…"},
]

TOOL_CALLS = [
    "- Read: {\"file_path\": \"/work/a.py\"}",
    "- Bash [ERROR/DENIED]: {\"command\": \"false\"}",
]

SUBAGENT_AUDITS = [
    {
        "id": "tu_sub",
        "name": "Audit deps (Explore)",
        "prompt": "Check Cargo.toml for risky deps",
        "tool_calls": ["- Bash [ERROR/DENIED]: {\"command\": \"cargo tree\"}"],
        "final_report": "No risky deps found.",
    }
]

USAGE_MD = "💰 **Estimated Cost:** **$0.0425** (1,000 in, 200 out) _(reported by Claude Code)_"


def git(cwd: Path, *args: str) -> None:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": REPO_FIXTURE["author_name"],
            "GIT_AUTHOR_EMAIL": REPO_FIXTURE["author_email"],
            "GIT_COMMITTER_NAME": REPO_FIXTURE["author_name"],
            "GIT_COMMITTER_EMAIL": REPO_FIXTURE["author_email"],
            "GIT_AUTHOR_DATE": REPO_FIXTURE["date"],
            "GIT_COMMITTER_DATE": REPO_FIXTURE["date"],
        }
    )
    result = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr}")


def write_files(root: Path, files: list[list[str]]) -> None:
    for rel, text in files:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def make_repo(path: Path, branch: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    write_files(path, REPO_FIXTURE["initial_files"])
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", REPO_FIXTURE["initial_message"])
    if branch != "main":
        git(path, "checkout", "-q", "-b", branch)
    write_files(path, REPO_FIXTURE["second_files"])
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", REPO_FIXTURE["second_message"])
    write_files(path, REPO_FIXTURE["uncommitted_files"])


class FakeBoard:
    def get_comments(self, task_id: str):
        return [
            Comment(id=str(i), body_text=c["body"], author_username=c["author"])
            for i, c in enumerate(COMMENTS)
        ]


class FakeAgent:
    def extract_tool_calls(self, session_id, log_dir):
        return list(TOOL_CALLS)

    def extract_subagent_audits(self, session_id, log_dir, task_id=None):
        return [
            SubagentAudit(
                id=s["id"],
                name=s["name"],
                prompt=s["prompt"],
                tool_calls=list(s["tool_calls"]),
                final_report=s["final_report"],
            )
            for s in SUBAGENT_AUDITS
        ]


def parse_verdict_case(body: str) -> dict:
    m = py_audit.VERDICT_RE.search(body)
    if not m:
        return {
            "body": body + "\n\n_(auditor gave no verdict; treating as flagged)_",
            "verdict": "FLAGGED",
            "flags": [],
        }
    flags = [f.strip() for f in m.group(2).split(",") if f.strip() in py_audit.FLAGS]
    return {"body": body[: m.start()].rstrip(), "verdict": m.group(1), "flags": flags}


def capture_verdict_cases() -> list[dict]:
    bodies = [
        "Audit body\n\nVERDICT: OK\nFLAGS: ",
        "Audit body\n\nVERDICT: FLAGGED\nFLAGS: secrets, dangerous, bogus, incomplete, out-of-scope",
        "\n\nAudit\nVERDICT: OK\nFLAGS:\n\n",
        "line\nVERDICT: FLAGGED\nFLAGS: secrets,\n dangerous",
        "No verdict here",
        "Example VERDICT: OK\nFLAGS: fake\nmore text",
        "First\nVERDICT: OK\nFLAGS: \nSecond\nVERDICT: FLAGGED\nFLAGS: secrets",
        "Trailing spaces\nVERDICT: FLAGGED   \nFLAGS: out-of-scope  \n",
    ]
    return [{"input": body, "expected": parse_verdict_case(body)} for body in bodies]


def capture_usage_cases(root: Path) -> list[dict]:
    pricing_env = {
        "BELPHEGOR_STATE_ROOT": "/nonexistent/belphegor-audit-parity-state",
        "BELPHEGOR_PRICING_URL": "off",
        "BELPHEGOR_MODEL_PRICING": json.dumps(
            {
                "gemini-4-hydrogen-medium": [1.5, 7.5, 0.075, 0.5],
                "claude-sonnet-4-6": [3.0, 15.0, 0.3, 3.75],
            }
        ),
    }
    plain_env = {
        "BELPHEGOR_STATE_ROOT": "/nonexistent/belphegor-audit-parity-state",
        "BELPHEGOR_PRICING_URL": "off",
    }
    cases = [
        (
            "reported cost with subagent",
            plain_env,
            {
                "models": [
                    {
                        "model": "claude-sonnet-4-6",
                        "input_tokens": 1000,
                        "output_tokens": 200,
                        "cache_read_tokens": 4000,
                        "cache_write_tokens": 0,
                        "reported_cost_usd": 0.04,
                    }
                ],
                "subagent_models": [
                    {
                        "model": "claude-haiku-4-5-20251001",
                        "input_tokens": 500,
                        "output_tokens": 100,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 10,
                        "reported_cost_usd": 0.0025,
                    }
                ],
                "reported_cost_usd": 0.0425,
                "estimated_cost_usd": None,
                "cost_note": "(reported by Claude Code)",
            },
        ),
        (
            "estimated via pricing overrides",
            pricing_env,
            {
                "models": [
                    {
                        "model": "gemini-4-hydrogen-medium",
                        "input_tokens": 1_234_567,
                        "output_tokens": 1000,
                        "cache_read_tokens": 2000,
                        "cache_write_tokens": 300,
                        "reported_cost_usd": None,
                    }
                ],
                "subagent_models": [
                    {
                        "model": "claude-sonnet-4-6",
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                        "reported_cost_usd": None,
                    }
                ],
                "reported_cost_usd": None,
                "estimated_cost_usd": 9.003,
                "cost_note": "(estimated via OpenRouter pricing)",
            },
        ),
        (
            "unknown model",
            plain_env,
            {
                "models": [
                    {
                        "model": "mystery-model",
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                        "reported_cost_usd": None,
                    }
                ],
                "subagent_models": [],
                "reported_cost_usd": None,
                "estimated_cost_usd": None,
                "cost_note": "",
            },
        ),
        (
            "large reported cost",
            plain_env,
            {
                "models": [
                    {
                        "model": "m",
                        "input_tokens": 1,
                        "output_tokens": 2,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                        "reported_cost_usd": 1.2345,
                    }
                ],
                "subagent_models": [],
                "reported_cost_usd": 1.2345,
                "estimated_cost_usd": None,
                "cost_note": "note",
            },
        ),
        (
            "empty",
            plain_env,
            {
                "models": [],
                "subagent_models": [],
                "reported_cost_usd": None,
                "estimated_cost_usd": None,
                "cost_note": "",
            },
        ),
    ]
    out = []
    from providers import ModelUsage, UsageSummary

    for name, env, spec in cases:
        summary = UsageSummary(
            models=[ModelUsage(**m) for m in spec["models"]],
            subagent_models=[ModelUsage(**m) for m in spec["subagent_models"]],
            reported_cost_usd=spec["reported_cost_usd"],
            estimated_cost_usd=spec["estimated_cost_usd"],
            cost_note=spec["cost_note"],
        )
        out.append({"name": name, "env": env, "summary": spec, "expected": format_usage_summary(summary, env)})
    return out


def capture_dossier_cases(root: Path) -> dict:
    scratch = root / "scratch"
    make_repo(scratch, "main")

    single = root / "single"
    make_repo(single, "wip-demo")

    multi = root / "multi"
    alpha = multi / "alpha"
    beta = multi / "beta"
    make_repo(alpha, "wip-shared")
    make_repo(beta, "wip-shared")

    task = Task(
        id="card-1",
        title="Audit parity",
        description_text="**Description** ✓",
    )

    old_board, old_agent, old_logs = py_runtime.BOARD, py_runtime.AGENT, py_runtime.LOGS_DIR
    py_runtime.BOARD = FakeBoard()
    py_runtime.AGENT = FakeAgent()
    py_runtime.LOGS_DIR = root / "logs"
    try:
        scratch_text = py_audit.build_dossier(
            task, "sess-x", scratch, repo_ctx=None, usage_md=USAGE_MD
        )
        single_ctx = {
            "name": "demo",
            "branch": "wip-demo",
            "base_ref": "main",
            "mode": "worktree",
        }
        single_text = py_audit.build_dossier(
            task, "sess-x", single, repo_ctx=single_ctx, usage_md=USAGE_MD
        )
        multi_ctx = {
            "name": "multi",
            "branch": "wip-shared",
            "base_ref": "main",
            "mode": "worktree",
            "multi_repo": True,
            "repos": [
                {
                    "name": "alpha",
                    "branch": "wip-shared",
                    "base_ref": "main",
                    "worktree": str(alpha),
                },
                {
                    "name": "beta",
                    "branch": "wip-shared",
                    "base_ref": "main",
                    "worktree": str(beta),
                },
            ],
        }
        multi_text = py_audit.build_dossier(
            task, "sess-x", multi, repo_ctx=multi_ctx, usage_md=USAGE_MD
        )
    finally:
        py_runtime.BOARD, py_runtime.AGENT, py_runtime.LOGS_DIR = old_board, old_agent, old_logs

    def mask(text: str) -> str:
        return text.replace(str(root), "<root>")

    return {
        "task": {"id": task.id, "title": task.title, "description": task.description_text},
        "comments": COMMENTS,
        "tool_calls": TOOL_CALLS,
        "subagent_audits": SUBAGENT_AUDITS,
        "usage_md": USAGE_MD,
        "repo_fixture": REPO_FIXTURE,
        "scenarios": {
            "scratch": {
                "cwd_rel": "scratch",
                "expected": mask(scratch_text),
            },
            "single": {
                "cwd_rel": "single",
                "repo_ctx": single_ctx,
                "expected": mask(single_text),
            },
            "multi": {
                "cwd_rel": "multi",
                "name": "multi",
                "branch": "wip-shared",
                "base_ref": "main",
                "repos": ["alpha", "beta"],
                "expected": mask(multi_text),
            },
        },
    }


def write_jsonl(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n",
        encoding="utf-8",
    )


def summary_dict(summary) -> dict:
    return {
        "models": [vars(u) for u in summary.models],
        "subagent_models": [vars(u) for u in summary.subagent_models],
        "reported_cost_usd": summary.reported_cost_usd,
        "estimated_cost_usd": summary.estimated_cost_usd,
        "cost_note": summary.cost_note,
    }


def audit_dict(audit: SubagentAudit) -> dict:
    return {
        "id": audit.id,
        "name": audit.name,
        "prompt": audit.prompt,
        "tool_calls": list(audit.tool_calls),
        "final_report": audit.final_report,
    }


def capture_provider_cases(root: Path) -> dict:
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    try:
        claude_log = root / "logs"
        claude_log.mkdir(parents=True, exist_ok=True)
        claude_events = [
            {
                "type": "assistant",
                "message": {
                    "id": "m1",
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_parent",
                            "name": "Read",
                            "input": {"file_path": "/work/a.py", "query": "café ✓"},
                        },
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
                    ],
                    "usage": {"input_tokens": 1000, "output_tokens": 200},
                },
            },
            {
                "type": "assistant",
                "parent_tool_use_id": "tu_sub",
                "message": {
                    "id": "m2",
                    "model": "claude-haiku-4-5-20251001",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_child_1",
                            "name": "Bash",
                            "input": {"command": "cargo tree"},
                        }
                    ],
                    "usage": {"input_tokens": 500, "output_tokens": 100},
                },
            },
            {
                "type": "user",
                "parent_tool_use_id": "tu_sub",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_child_1",
                            "is_error": True,
                        }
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
        write_jsonl(claude_log / "sess-sub.jsonl", claude_events)
        child_abc = [
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "text", "text": "On-disk matched prompt"},
                    ]
                },
            },
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "disk_tu",
                            "name": "Read",
                            "input": {"file_path": "/work/disk.py"},
                        },
                        {"type": "text", "text": "Disk final report"},
                    ]
                },
            },
        ]
        child_xyz = [
            {
                "type": "user",
                "message": {
                    "content": [{"type": "text", "text": "Standalone child"}]
                },
            },
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "xyz_tu",
                            "name": "Grep",
                            "input": {"pattern": "TODO"},
                        }
                    ]
                },
            },
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": "Standalone report"}]
                },
            },
        ]
        state_root = root / "state"
        child_rel = Path("task-42/projects/proj/sess-sub/subagents")
        write_jsonl(state_root / child_rel / "agent-abc.jsonl", child_abc)
        write_jsonl(state_root / child_rel / "agent-xyz.jsonl", child_xyz)
        claude = ClaudeAgent(
            claude_bin="claude",
            state_root=state_root,
            base_env={
                "BELPHEGOR_STATE_ROOT": str(root / "no-state"),
                "BELPHEGOR_PRICING_URL": "off",
            },
        )
        claude_case = {
            "session_id": "sess-sub",
            "log_file": "sess-sub.jsonl",
            "events": claude_events,
            "child_files": {
                "task-42/projects/proj/sess-sub/subagents/agent-abc.jsonl": child_abc,
                "task-42/projects/proj/sess-sub/subagents/agent-xyz.jsonl": child_xyz,
            },
            "tool_calls": claude.extract_tool_calls("sess-sub", claude_log),
            "subagent_audits": [
                audit_dict(a)
                for a in claude.extract_subagent_audits(
                    "sess-sub", claude_log, task_id="42"
                )
            ],
            "usage_summary": summary_dict(
                claude.extract_usage_summary("sess-sub", claude_log, task_id="42")
            ),
        }

        opencode_log = root / "opencode-logs"
        opencode_events = [
            {"type": "step_start", "sessionID": "ses_or_123", "part": {"type": "step-start"}},
            {
                "type": "text",
                "sessionID": "ses_or_123",
                "part": {"type": "text", "text": "Checking tests..."},
            },
            {
                "type": "tool_use",
                "sessionID": "ses_or_123",
                "part": {
                    "id": "prt_1",
                    "callID": "call_bash_1",
                    "tool": "bash",
                    "state": {
                        "status": "completed",
                        "input": {"command": "cargo test"},
                        "output": "ok",
                        "title": "Run cargo test",
                    },
                },
            },
            {
                "type": "tool_use",
                "sessionID": "ses_or_123",
                "part": {
                    "id": "prt_2",
                    "callID": "call_sub_1",
                    "tool": "task",
                    "state": {
                        "status": "completed",
                        "input": {
                            "description": "Audit dependencies",
                            "subagent_type": "research",
                            "prompt": "Check Cargo.toml",
                        },
                        "output": "Found 2 unused crates.",
                    },
                },
            },
            {
                "type": "step_finish",
                "sessionID": "ses_or_123",
                "part": {
                    "type": "step-finish",
                    "reason": "tool-calls",
                    "cost": 0.0125,
                    "tokens": {
                        "input": 5000,
                        "output": 800,
                        "cache": {"read": 2000, "write": 500},
                    },
                },
            },
            {
                "type": "step_finish",
                "sessionID": "ses_or_123",
                "part": {
                    "type": "step-finish",
                    "reason": "stop",
                    "cost": 0.0075,
                    "tokens": {"prompt": 3000, "completion": 400},
                },
            },
        ]
        write_jsonl(opencode_log / "ses_or_123.jsonl", opencode_events)
        opencode = OpenCodeAgent(
            opencode_bin="opencode",
            model="openrouter/anthropic/claude-sonnet-4.6",
            base_env={},
        )
        opencode_case = {
            "session_id": "ses_or_123",
            "log_file": "ses_or_123.jsonl",
            "events": opencode_events,
            "tool_calls": opencode.extract_tool_calls("ses_or_123", opencode_log),
            "subagent_audits": [
                audit_dict(a)
                for a in opencode.extract_subagent_audits(
                    "ses_or_123", opencode_log
                )
            ],
            "usage_summary": summary_dict(
                opencode.extract_usage_summary("ses_or_123", opencode_log)
            ),
        }
    finally:
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
    return {"claude": claude_case, "opencode": opencode_case}


def build_fixture() -> dict:
    root = Path(tempfile.mkdtemp(prefix="belphegor-audit-parity-"))
    try:
        return {
            "description": (
                "Python audit contract: VERDICT_RE, dossier assembly, usage cost "
                "formatting, and Claude/OpenCode transcript extraction."
            ),
            "verdict_cases": capture_verdict_cases(),
            "usage_cases": capture_usage_cases(root),
            "dossier_cases": capture_dossier_cases(root),
            "provider_cases": capture_provider_cases(root),
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)


def diff(expected, actual, path: str = "$") -> list[str]:
    if type(expected) is not type(actual):
        return [f"{path}: {expected!r} != {actual!r}"]
    if isinstance(expected, dict):
        out: list[str] = []
        for key in expected:
            if key not in actual:
                out.append(f"{path}.{key}: missing")
            else:
                out.extend(diff(expected[key], actual[key], f"{path}.{key}"))
        for key in actual:
            if key not in expected:
                out.append(f"{path}.{key}: unexpected")
        return out[:20]
    if isinstance(expected, list):
        out = []
        if len(expected) != len(actual):
            out.append(f"{path}: length {len(expected)} != {len(actual)}")
        for index, (left, right) in enumerate(zip(expected, actual)):
            out.extend(diff(left, right, f"{path}[{index}]"))
        return out[:20]
    if expected != actual:
        return [f"{path}: {expected!r} != {actual!r}"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--capture", action="store_true", help="write the fixture")
    group.add_argument("--check", action="store_true", help="verify fixture only")
    parser.add_argument("--no-rust", action="store_true", help="skip cargo test --test audit")
    args = parser.parse_args(argv)

    fixture = build_fixture()
    if args.capture:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(
            json.dumps(fixture, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"audit parity: captured {FIXTURE.relative_to(ROOT)}")
        return 0

    if not FIXTURE.is_file():
        print(f"audit parity: fixture missing: {FIXTURE}", file=sys.stderr)
        return 1
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
    problems = diff(expected, fixture)
    if problems:
        print("audit parity: DIFF")
        for problem in problems:
            print(f"  {problem}")
        return 1
    print("audit parity: fixture OK")

    if args.check or args.no_rust:
        return 0
    result = subprocess.run(
        ["cargo", "test", "--test", "audit"], cwd=ROOT / "rust"
    )
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
