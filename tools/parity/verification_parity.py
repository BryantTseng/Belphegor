#!/usr/bin/env python3
"""Pin the verification receipt contract for the Rust port.

Captures a deterministic fixture from the Python oracle
(:mod:`belphegor.verification`) covering reply parsing, prompt blocks, filename
sanitization, canonical signed envelopes/save bytes, and git tree hashes across
a fixed sequence of working-tree mutations (tracked edits, untracked files and
modes, symlink targets, ignored files, and bounded large-file reads).

The Rust integration test ``rust/tests/verification.rs`` reads the same fixture
and replays every case against ``belphegord::verification``. This script
compares the stored fixture with a fresh Python capture and runs that Rust test.

    python3 tools/parity/verification_parity.py            # check + cargo test
    python3 tools/parity/verification_parity.py --capture  # (re)capture fixture
    python3 tools/parity/verification_parity.py --python-only
    python3 tools/parity/verification_parity.py --no-cargo

Exit codes: 0 clean, 1 fixture mismatch or Rust test failure, 2 setup failure.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from belphegor import verification  # noqa: E402
from belphegor.verification import Receipt  # noqa: E402

FIXTURE = ROOT / "rust" / "tests" / "fixtures" / "verification_parity.json"
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
GIT_IDENTITY = [
    "-c",
    "user.name=Belphegor Tests",
    "-c",
    "user.email=belphegor-tests@example.invalid",
    "-c",
    "commit.gpgsign=false",
]
OVERSIZE_LIMIT = verification._UNTRACKED_READ_LIMIT
OVERSIZE_SIZE = OVERSIZE_LIMIT + 4096


class SetupError(RuntimeError):
    """The fixture or toolchain could not be prepared (exit 2)."""


def git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", *GIT_IDENTITY, *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise SetupError(f"git {' '.join(args)} failed: {result.stderr.strip()}")


def init_repo(path: Path) -> None:
    path.mkdir(parents=True)
    git(path, "init", "-q")
    (path / "tracked.txt").write_text("original\n", encoding="utf-8")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-q", "-m", "initial")


def tree_checkpoint(repo: Path, name: str) -> tuple[str, dict]:
    info = verification._tree_digest(repo)
    if info is None:
        raise SetupError(f"tree_digest returned None at checkpoint {name}")
    tree, clean = info
    return name, {"hash": tree, "clean": clean}


def build_tree_cases() -> tuple[list[str], dict[str, dict]]:
    order: list[str] = []
    expected: dict[str, dict] = {}

    with tempfile.TemporaryDirectory(prefix="belphegor-verification-parity-") as tmp:
        repo = Path(tmp) / "repo"
        init_repo(repo)

        def checkpoint(name: str) -> None:
            key, value = tree_checkpoint(repo, name)
            order.append(key)
            expected[key] = value

        checkpoint("clean_base")
        (repo / "tracked.txt").write_text("modified\n", encoding="utf-8")
        checkpoint("tracked_modified")
        (repo / "tracked.txt").write_text("second dirty\n", encoding="utf-8")
        checkpoint("tracked_modified_again")
        (repo / "notes.txt").write_text("first draft\n", encoding="utf-8")
        checkpoint("untracked_added")
        (repo / "notes.txt").write_text("second draft\n", encoding="utf-8")
        checkpoint("untracked_rewritten")

        script = repo / "run.sh"
        script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        script.chmod(0o644)
        checkpoint("untracked_mode_644")
        script.chmod(0o755)
        checkpoint("untracked_mode_755")

        (repo / "alpha.txt").write_text("same bytes\n", encoding="utf-8")
        (repo / "beta.txt").write_text("same bytes\n", encoding="utf-8")
        link = repo / "latest.txt"
        link.symlink_to("alpha.txt")
        checkpoint("symlink_alpha")
        link.unlink()
        link.symlink_to("beta.txt")
        checkpoint("symlink_beta")

        (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-q", "-m", "ignore")
        checkpoint("ignored_before")
        (repo / "ignored.txt").write_text("ignored content\n", encoding="utf-8")
        checkpoint("ignored_after")

        other = Path(tmp) / "not-a-repo"
        other.mkdir()
        if verification.tree_hash(other) is not None:
            raise SetupError("tree_hash unexpectedly succeeded outside a repo")

        big_repo = Path(tmp) / "big"
        init_repo(big_repo)
        big = big_repo / "big.bin"
        with big.open("wb") as handle:
            handle.write(b"HEADMARK")
            handle.seek(OVERSIZE_SIZE - 8)
            handle.write(b"TAILMARK")
        checkpoint_big = tree_checkpoint(big_repo, "oversize_initial")
        order.append(checkpoint_big[0])
        expected[checkpoint_big[0]] = checkpoint_big[1]
        with big.open("r+b") as handle:
            handle.seek(OVERSIZE_SIZE - 4)
            handle.write(b"tail")
        checkpoint_tail = tree_checkpoint(big_repo, "oversize_tail_changed")
        order.append(checkpoint_tail[0])
        expected[checkpoint_tail[0]] = checkpoint_tail[1]
        with big.open("r+b") as handle:
            handle.seek(0)
            handle.write(b"head")
        checkpoint_head = tree_checkpoint(big_repo, "oversize_head_changed")
        order.append(checkpoint_head[0])
        expected[checkpoint_head[0]] = checkpoint_head[1]

    return order, expected


def parse_cases() -> list[dict]:
    checks = [["cmd-%02d" % i, "result-%02d" % i] for i in range(verification.MAX_CHECKS + 5)]
    long_command = "c" * (verification.CHECK_TEXT_LIMIT + 50)
    long_result = "r" * (verification.CHECK_TEXT_LIMIT + 50)
    replies = [
        'Done.\nVERIFICATION: [["python -m pytest -q", "12 passed"], ["ruff check .", "clean"]]\n',
        'VERIFICATION: {"tree": "agent-supplied-deadbeef", "checks": [{"command": "python -m pytest -q", "result": "12 passed"}]}',
        'All good.\n\n```json\nVERIFICATION: {"checks": [["pytest -q", "ok"]]}\n```\n',
        '`VERIFICATION: [["pytest -q", "ok"]]`',
        'VERIFICATION: [["pytest -q", "ok"]]```',
        "no receipt here",
        "",
        "VERIFICATION:",
        "VERIFICATION: not json",
        "VERIFICATION: []",
        'VERIFICATION: {"checks": []}',
        'VERIFICATION: {"checks": "not-a-list"}',
        'VERIFICATION: {"checks": [["pytest -q", 3]]}',
        'VERIFICATION: [{"command": "pytest -q"}]',
        'VERIFICATION: [["only-one"]]',
        'VERIFICATION: ["a", "b"]',
        "VERIFICATION: " + json.dumps(checks),
        "VERIFICATION: " + json.dumps([[long_command, long_result]]),
        # Only the first VERIFICATION: line counts, even when malformed.
        'VERIFICATION: bad\nVERIFICATION: [["pytest -q", "ok"]]',
        # Trailing malformed entries past the 12-check clamp are ignored.
        "VERIFICATION: " + json.dumps(
            [["cmd", "ok"]] * verification.MAX_CHECKS + [["bad"]]
        ),
        # Unicode, embedded newlines, whitespace and backticks around the line.
        '  `` VERIFICATION:  [["line1\\nline2", "résumé 😀"]] ``  ',
        'VERIFICATION: {"checks": [{"command": "a\\r\\nb", "result": "x\\u2028y"}]}',
    ]
    out = []
    for reply in replies:
        parsed = verification.parse_reply(reply)
        out.append(
            {
                "reply": reply,
                "checks": None if parsed is None else [[c, r] for c, r in parsed],
            }
        )
    return out


def prompt_cases() -> list[dict]:
    receipts = [
        Receipt(
            tree="abc123def456",
            checks=(
                ("python -m pytest -q", "12 passed"),
                ("ruff check .", "clean"),
            ),
            at="2026-01-02T03:04:05+00:00",
            clean=True,
        ),
        Receipt(
            tree="abc123def456",
            checks=(("python -m pytest -q", "12 passed"),),
            at="2026-01-02T03:04:05+00:00",
            clean=False,
        ),
        Receipt(
            tree="000000000000",
            checks=(
                ("echo one\r\necho two", "line one\u2028line two"),
                ("unicode 工具", "é😀"),
            ),
            at="2026-01-02T03:04:05+00:00",
            clean=True,
        ),
        Receipt(
            tree="000000000000",
            checks=(),
            at="2026-01-02T03:04:05+00:00",
            clean=True,
        ),
    ]
    out = []
    for receipt in receipts:
        out.append(
            {
                "receipt": {
                    "tree": receipt.tree,
                    "checks": [[c, r] for c, r in receipt.checks],
                    "at": receipt.at,
                    "clean": receipt.clean,
                },
                "block": receipt.prompt_block(),
            }
        )
    return out


def save_cases() -> list[dict]:
    receipts = [
        (
            "unsigned_clean",
            "task-123",
            None,
            Receipt(
                tree="abc123def456",
                checks=(("python -m pytest -q", "12 passed"),),
                at="2026-01-02T03:04:05+00:00",
                clean=True,
            ),
        ),
        (
            "unsigned_dirty_empty_checks",
            "../../etc/passwd",
            None,
            Receipt(
                tree="deadbeef0000",
                checks=(),
                at="2026-01-02T03:04:05+00:00",
                clean=False,
            ),
        ),
        (
            "signed_basic",
            "task-123",
            "s3cr3t",
            Receipt(
                tree="abc123",
                checks=(("cargo test", "ok"), ("lint", "0 warnings")),
                at="2026-01-02T03:04:05+00:00",
                clean=False,
            ),
        ),
        (
            "signed_unicode_controls",
            "tâche/é 😀",
            "s3cr3t",
            Receipt(
                tree="é😀工具",
                checks=(
                    ("line1\nline2\t\"quoted\"\\", "résumé 😀"),
                    ("cmd", "ok\u0001"),
                ),
                at="2026-01-02T03:04:05+00:00",
                clean=True,
            ),
        ),
    ]
    out = []
    with tempfile.TemporaryDirectory(prefix="belphegor-verification-save-") as tmp:
        for name, task_id, secret, receipt in receipts:
            root = Path(tmp) / name
            path = verification.save(root, task_id, receipt, secret=secret)
            out.append(
                {
                    "name": name,
                    "task_id": task_id,
                    "secret": secret,
                    "receipt": {
                        "tree": receipt.tree,
                        "checks": [[c, r] for c, r in receipt.checks],
                        "at": receipt.at,
                        "clean": receipt.clean,
                    },
                    "filename": path.name,
                    "mode": format(stat.S_IMODE(path.stat().st_mode), "04o"),
                    "bytes": path.read_text(encoding="utf-8"),
                    "sig": (
                        None
                        if secret is None
                        else verification._signature(
                            secret, verification._receipt_payload(receipt)
                        )
                    ),
                }
            )
    return out


def filename_cases() -> list[dict]:
    task_ids = [
        "task-1.a_b",
        "a/b\\c d",
        "",
        ".",
        "..",
        "../../etc/passwd",
        "é😀工具",
        "../",
        "x" * 128,
        "x" * 129,
        "x" * 200,
        "task\nnewline\ttab",
    ]
    return [
        {"task_id": task_id, "filename": verification._receipt_filename(task_id)}
        for task_id in task_ids
    ]


def build_fixture() -> dict:
    tree_order, tree_checkpoints = build_tree_cases()
    return {
        "fixed_now_epoch": int(FIXED_NOW.timestamp()),
        "fixed_now_iso": verification._utc_timestamp(FIXED_NOW),
        "parse_reply": parse_cases(),
        "prompt_blocks": prompt_cases(),
        "filenames": filename_cases(),
        "saves": save_cases(),
        "tree_sequence": tree_order,
        "tree_checkpoints": tree_checkpoints,
    }


def compare_fixture(stored: dict, fresh: dict) -> list[str]:
    if stored == fresh:
        return []
    diffs: list[str] = []

    def walk(left, right, path: str) -> None:
        if len(diffs) >= 12:
            return
        if type(left) is not type(right):
            diffs.append(f"{path}: stored {left!r} != fresh {right!r}")
            return
        if isinstance(left, dict):
            for key in sorted(set(left) | set(right)):
                if key not in left:
                    diffs.append(f"{path}.{key}: missing in stored")
                elif key not in right:
                    diffs.append(f"{path}.{key}: missing in fresh")
                else:
                    walk(left[key], right[key], f"{path}.{key}")
        elif isinstance(left, list):
            if len(left) != len(right):
                diffs.append(f"{path}: length {len(left)} != {len(right)}")
            for index, (a, b) in enumerate(zip(left, right)):
                walk(a, b, f"{path}[{index}]")
        elif left != right:
            diffs.append(f"{path}: stored {left!r} != fresh {right!r}")

    walk(stored, fresh, "$")
    return diffs


def run_cargo_test() -> list[str]:
    if shutil.which("cargo") is None:
        return ["cargo not found on PATH"]
    proc = subprocess.run(
        [
            "cargo",
            "test",
            "--manifest-path",
            str(ROOT / "rust" / "Cargo.toml"),
            "--test",
            "verification",
            "--",
            "--nocapture",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return []
    tail = (proc.stdout + proc.stderr).splitlines()[-40:]
    return [f"cargo test verification exited {proc.returncode}"] + [
        "  " + line for line in tail
    ]


def emit(name: str, diffs: list[str]) -> int:
    if not diffs:
        print(f"OK {name}", flush=True)
        return 0
    print(f"DIFF {name}", flush=True)
    for line in diffs:
        print(f"  {line}", flush=True)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Capture/check verification parity fixtures and run the Rust test."
    )
    parser.add_argument(
        "--capture",
        action="store_true",
        help="rewrite rust/tests/fixtures/verification_parity.json",
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="do not run the Rust integration test",
    )
    parser.add_argument(
        "--no-cargo",
        action="store_true",
        help="alias for --python-only",
    )
    args = parser.parse_args(argv)

    try:
        fresh = build_fixture()
    except SetupError as exc:
        print(f"verification_parity: {exc}", file=sys.stderr)
        return 2

    if args.capture:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(
            json.dumps(fresh, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(f"captured {FIXTURE.relative_to(ROOT)}")
        return 0

    if not FIXTURE.is_file():
        print(f"verification_parity: missing fixture {FIXTURE}", file=sys.stderr)
        return 2
    try:
        stored = json.loads(FIXTURE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"verification_parity: cannot read fixture: {exc}", file=sys.stderr)
        return 2

    failed = emit("python_fixture_matches", compare_fixture(stored, fresh))
    if not args.python_only and not args.no_cargo:
        failed += emit("rust_verification_test", run_cargo_test())
    print(f"verification parity: {'FAIL' if failed else 'OK'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
