#!/usr/bin/env python3
"""Capture/check Python oracle fixtures for the Rust lifecycle/intake/worktree port.

Generates deterministic JSON in ``rust/tests/fixtures/lifecycle_parity.json`` for
service-action messages, branch placeholders, intake reply parsing and
workspace-mode decisions. Rust integration tests
(``rust/tests/{lifecycle,intake,worktree}.rs``) pin the same vectors.

    python3 tools/parity/lifecycle_parity.py --capture
    python3 tools/parity/lifecycle_parity.py --check
    python3 tools/parity/lifecycle_parity.py --check --rust
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURE = ROOT / "rust" / "tests" / "fixtures" / "lifecycle_parity.json"


def oracle() -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        os.environ.update(
            {
                "WEBHOOK_SECRET": "parity-secret",
                "BELPHEGOR_CONFIG_FILE": str(root / "config.toml"),
                "BELPHEGOR_STATE_ROOT": str(root / "state"),
                "BELPHEGOR_TASKS_ROOT": str(root / "tasks"),
                "BELPHEGOR_REPOS_ROOT": str(root / "repos"),
                "BELPHEGOR_BOARD_DB": str(root / "board.sqlite3"),
                "BELPHEGOR_PUBLIC_URL": "http://example.test",
                "BELPHEGOR_NOTIFY": "off",
            }
        )
        (root / "tasks").mkdir()
        (root / "repos").mkdir()
        for name in ("clerk", "beta"):
            (root / "repos" / name / ".git").mkdir(parents=True)
        for name in ("api", "web"):
            (root / "repos" / "suite" / name / ".git").mkdir(parents=True)

        from belphegor import intake, runtime, task_model, workspace
        from providers import Label, Task

        service = {}
        for action, expected in (("restart", "Restarting Belphegor after active runs finish..."),
                                 ("stop", "Stopping Belphegor after active runs finish...")):
            runtime.SHUTDOWN.clear()
            runtime.SHUTDOWN_STATE["reason"] = "stop"
            message = runtime.request_service_action(action)
            assert message == expected
            service[action] = {
                "message": message,
                "reason": runtime.SHUTDOWN_STATE["reason"],
                "shutdown": runtime.SHUTDOWN.is_set(),
            }
        try:
            runtime.request_service_action("bogus")
            raise AssertionError("bogus action did not raise")
        except ValueError as err:
            service["bogus"] = str(err)

        placeholders = {
            task_id: task_model.branch_placeholder(task_id)
            for task_id in ("555", "card-1", "019383000001")
        }

        class FakeBoard:
            def __init__(self) -> None:
                self.labels: list[str] = ["ai"]

            def remove_labels(self, _task, predicate) -> None:
                self.labels = [label for label in self.labels if not predicate(label)]

            def add_label(self, _card_id, title, _color) -> None:
                if title not in self.labels:
                    self.labels.append(title)

        reply_cases = []
        for pending in (["`clerk`"], ["direct beta worktree"], ["please implement"]):
            board = FakeBoard()
            task = Task(id="c1", title="New", project_name="", labels=[Label(id="1", title="ai")])
            with (
                mock.patch.object(workspace, "discover_repos", return_value=workspace.discover_repos()),
                mock.patch.object(runtime, "BOARD", board),
            ):
                remaining = intake.apply_intake_reply(task, list(pending))
            reply_cases.append(
                {
                    "pending": pending,
                    "remaining": remaining,
                    "labels": sorted(board.labels),
                }
            )

        needs_intake = []
        for board_name, labels in (
            ("clerk", ["ai"]),
            ("suite", ["ai"]),
            ("", ["ai"]),
            ("General", ["ai"]),
            ("", ["repo:clerk"]),
            ("", ["ai", "session:ses_abc"]),
        ):
            task = Task(
                id="c1",
                title="T",
                project_name=board_name,
                labels=[Label(id=str(i), title=label) for i, label in enumerate(labels)],
            )
            with mock.patch.object(runtime, "BOARD", SimpleNamespace(is_from_bot=lambda _c: False)):
                values = task_model.needs_intake(
                    task,
                    require_intake=True,
                    session_of=lambda t: task_model.session_of(t, agent_name="opencode"),
                    workspace_mode_of=workspace.workspace_mode_of,
                    resolve_workdir=workspace.resolve_workdir,
                )
            needs_intake.append(
                {"board": board_name, "labels": labels, "needs_intake": bool(values)}
            )

        return {
            "service_actions": service,
            "branch_placeholders": placeholders,
            "intake_reply_cases": reply_cases,
            "needs_intake_cases": needs_intake,
        }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture", action="store_true", help="write the fixture")
    parser.add_argument("--check", action="store_true", help="compare against fixture")
    parser.add_argument("--rust", action="store_true", help="also run Rust parity tests")
    args = parser.parse_args()
    data = oracle()
    rendered = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    if args.capture:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(rendered, encoding="utf-8")
        print(f"captured {FIXTURE}")
        return 0
    if FIXTURE.exists():
        existing = FIXTURE.read_text(encoding="utf-8")
        if existing != rendered:
            print("fixture mismatch: rerun with --capture and verify the behavior change")
            return 1
        print(f"fixture OK: {FIXTURE}")
    elif not args.check:
        print(f"fixture missing: {FIXTURE}")
        return 1
    if args.rust:
        cmd = ["cargo", "test", "--test", "lifecycle", "--test", "intake", "--test", "worktree"]
        return subprocess.call(cmd, cwd=ROOT / "rust")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
