#!/usr/bin/env python3
"""Pin the Python run journal contract for the Rust port.

The scenario runs against the real :mod:`belphegor.run_events` inside a private
temporary state root and exercises all five journal event types:

``run.started``, ``run.interrupt`` (reason ``steer``), ``branch.renamed``,
``report_warning`` and ``run.finished``.  A second run is left unfinished so
``unfinished_runs`` and ``finish_orphan_runs`` are covered as well.

Every volatile value is masked before capture: ``run_id`` becomes
``"<run_id>"`` and every timestamp field becomes ``"<ts>"``.  Sequence numbers
are file order (each session has its own ``events.jsonl`` starting at 1), so
they are deterministic and never masked.  Object key order is preserved and
recorded separately, which keeps the fixture exact without depending on hash
seeds.

    python3 tools/parity/journal_parity.py            # (re)capture fixture
    python3 tools/parity/journal_parity.py --check    # verify fixture
    python3 tools/parity/journal_parity.py --capture  # explicit capture

Exit codes: 0 clean, 1 fixture mismatch.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from belphegor import run_events, runtime  # noqa: E402

FIXTURE = ROOT / "rust" / "tests" / "fixtures" / "journal_parity.json"

TASK_ID = "card-journal"
RUN1_SESSION = "sess-journal-1"
RUN2_SESSION = "sess-journal-2"
TIME_KEYS = {
    "ts",
    "started_ts",
    "ended_ts",
    "started_at",
    "ended_at",
    "created_at",
    "updated_at",
}


def mask(value, key: str = ""):
    """Mask ids/timestamps recursively; everything else compares exactly."""
    if isinstance(value, dict):
        return {name: mask(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [mask(item) for item in value]
    if key == "run_id":
        return "<run_id>"
    if key in TIME_KEYS or key.startswith("ended_"):
        return "<ts>"
    return value


def event_lines(run_id: str) -> list[str]:
    """Normalized ``events.jsonl`` lines, one string per event (with newline)."""
    lines = []
    path = run_events._events_path(run_id)
    if path is None or not path.is_file():
        return lines
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.strip():
            lines.append(json.dumps(mask(json.loads(raw)), ensure_ascii=False) + "\n")
    return lines


def event_key_order(lines: list[str]) -> list[list[str]]:
    return [list(json.loads(line).keys()) for line in lines]


def mode_of(path: Path) -> str:
    return format(path.stat().st_mode & 0o777, "04o")


def session_snapshot(run_id: str) -> dict:
    directory = run_events._run_dir(run_id)
    assert directory is not None
    lines = event_lines(run_id)
    meta_path = directory / "meta.json"
    return {
        "events_jsonl": lines,
        "event_key_order": event_key_order(lines),
        "event_types": [json.loads(line)["type"] for line in lines],
        "meta_json": mask(json.loads(meta_path.read_text(encoding="utf-8"))),
        "read_events_after_0": mask(run_events.read_events(run_id, after=0)),
        "file_modes": {
            "events": mode_of(directory / "events.jsonl"),
            "meta": mode_of(meta_path),
            "session_dir": mode_of(directory),
        },
    }


def build_fixture() -> dict:
    """Capture with the temp root alive for the whole scenario."""
    saved_root = runtime.STATE_ROOT
    saved_cache = dict(run_events._SEQ_CACHE)
    tmp = Path(tempfile.mkdtemp(prefix="belphegor-journal-parity-"))
    try:
        runtime.STATE_ROOT = tmp / "state"
        run1 = run_events.start_run(
            TASK_ID,
            RUN1_SESSION,
            "opencode",
            model="parity/model",
            cwd="/work/project",
            label="Plan: **journal parity**",
            kind="implement",
            trigger="label",
            comment_id="comment-42",
        )
        run_events.append(run1, "run.interrupt", reason="steer")
        run_events.append(
            run1,
            "branch.renamed",
            old="wip-1a2b3c4d",
            new="journal-parity",
            repos=["repo-alpha"],
        )
        run_events.append(
            run1, "report_warning", message="Report has 1 unresolved question"
        )
        run_events.finish_run(
            run1,
            "DONE",
            model="parity/model-final",
            git_footer="commit abc1234",
            summary="Journal parity fixture finished.",
        )
        time.sleep(0.002)
        run2 = run_events.start_run(
            TASK_ID,
            RUN2_SESSION,
            "opencode",
            model="parity/model",
            cwd="/work/project",
            label="Orphan run",
            kind="plan",
            trigger="comment",
        )

        run1_snapshot = session_snapshot(run1)
        run2_before = session_snapshot(run2)
        unfinished_before = mask(run_events.unfinished_runs())
        list_before = mask(run_events.list_runs(TASK_ID))

        closed = run_events.finish_orphan_runs()
        closed_again = run_events.finish_orphan_runs()

        run2_after = session_snapshot(run2)
        unfinished_after = mask(run_events.unfinished_runs())
        list_after = mask(run_events.list_runs(TASK_ID))
    finally:
        runtime.STATE_ROOT = saved_root
        run_events._SEQ_CACHE.clear()
        run_events._SEQ_CACHE.update(saved_cache)
        shutil.rmtree(tmp, ignore_errors=True)

    all_types = {
        event["type"]
        for snapshot in (run1_snapshot, run2_before, run2_after)
        for event in map(json.loads, snapshot["events_jsonl"])
    }
    assert all_types == {
        "run.started",
        "run.interrupt",
        "branch.renamed",
        "report_warning",
        "run.finished",
    }, all_types

    return {
        "description": (
            "Python belphegor.run_events journal contract. Timestamps and run ids "
            "are masked; seq and key order are exact. run2 is closed by "
            "finish_orphan_runs after the before/after snapshots are taken."
        ),
        "task_id": TASK_ID,
        "masked_keys": sorted(TIME_KEYS | {"run_id"}),
        "event_types": sorted(all_types),
        "scenario": {
            "run1": {
                "session_id": RUN1_SESSION,
                "start": {
                    "agent": "opencode",
                    "model": "parity/model",
                    "cwd": "/work/project",
                    "label": "Plan: **journal parity**",
                    "kind": "implement",
                    "trigger": "label",
                    "comment_id": "comment-42",
                },
                "appends": [
                    {"type": "run.interrupt", "fields": {"reason": "steer"}},
                    {
                        "type": "branch.renamed",
                        "fields": {
                            "old": "wip-1a2b3c4d",
                            "new": "journal-parity",
                            "repos": ["repo-alpha"],
                        },
                    },
                    {
                        "type": "report_warning",
                        "fields": {"message": "Report has 1 unresolved question"},
                    },
                ],
                "finish": {
                    "status": "DONE",
                    "model": "parity/model-final",
                    "git_footer": "commit abc1234",
                    "summary": "Journal parity fixture finished.",
                },
            },
            "run2": {
                "session_id": RUN2_SESSION,
                "start": {
                    "agent": "opencode",
                    "model": "parity/model",
                    "cwd": "/work/project",
                    "label": "Orphan run",
                    "kind": "plan",
                    "trigger": "comment",
                },
                "left_unfinished": True,
            },
        },
        "runs": {
            "run1": run1_snapshot,
            "run2_before_orphan": run2_before,
            "run2_after_orphan": run2_after,
        },
        "unfinished_runs_before_orphan": unfinished_before,
        "list_runs_before_orphan": list_before,
        "finish_orphan_runs_count": closed,
        "finish_orphan_runs_count_second_sweep": closed_again,
        "unfinished_runs_after_orphan": unfinished_after,
        "list_runs_after_orphan": list_after,
    }


def diff(expected, actual, path: str = "$") -> list[str]:
    """Human-readable structural diff (first twenty mismatches)."""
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
    group.add_argument("--check", action="store_true", help="verify the fixture")
    args = parser.parse_args(argv)

    fixture = build_fixture()
    event_count = sum(
        len(item["events_jsonl"]) for item in fixture["runs"].values()
    )
    if args.check:
        if not FIXTURE.is_file():
            print(f"journal parity: fixture missing: {FIXTURE}", file=sys.stderr)
            return 1
        expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
        problems = diff(expected, fixture)
        if problems:
            print("journal parity: DIFF")
            for problem in problems:
                print(f"  {problem}")
            return 1
        print(
            "journal parity: OK "
            f"({event_count} journal events, 5 event types, "
            f"finish_orphan_runs={fixture['finish_orphan_runs_count']})"
        )
        return 0

    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(
        json.dumps(fixture, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(
        f"journal parity: captured {FIXTURE.relative_to(ROOT)} "
        f"({event_count} journal events, 5 event types)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
