"""Tests for bridge-computed verification receipts (``belphegor.verification``)."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from belphegor import verification  # noqa: E402
from belphegor.verification import Receipt  # noqa: E402

GIT_IDENTITY = [
    "-c",
    "user.name=Belphegor Tests",
    "-c",
    "user.email=belphegor-tests@example.invalid",
    "-c",
    "commit.gpgsign=false",
]


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *GIT_IDENTITY, *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    (path / "tracked.txt").write_text("original\n", encoding="utf-8")
    _git(path, "add", "tracked.txt")
    _git(path, "commit", "-q", "-m", "initial")
    return path


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    return _init_repo(tmp_path / "repo")


@pytest.fixture()
def other_dir(tmp_path: Path) -> Path:
    path = tmp_path / "not-a-repo"
    path.mkdir()
    return path


# ---------------------------------------------------------------------------
# parse_reply
# ---------------------------------------------------------------------------


def test_parse_reply_accepts_list_shape():
    reply = (
        'Done.\nVERIFICATION: [["python -m pytest -q", "12 passed"], '
        '["ruff check .", "clean"]]\n'
    )
    assert verification.parse_reply(reply) == (
        ("python -m pytest -q", "12 passed"),
        ("ruff check .", "clean"),
    )


def test_parse_reply_accepts_dict_shape_and_ignores_agent_tree():
    reply = (
        "VERIFICATION: "
        '{"tree": "agent-supplied-deadbeef", "checks": '
        '[{"command": "python -m pytest -q", "result": "12 passed"}]}'
    )
    checks = verification.parse_reply(reply)
    assert checks == (("python -m pytest -q", "12 passed"),)
    assert "agent-supplied" not in repr(checks)


def test_parse_reply_tolerates_fences_and_surrounding_backticks():
    fenced = 'All good.\n\n```json\nVERIFICATION: {"checks": [["pytest -q", "ok"]]}\n```\n'
    assert verification.parse_reply(fenced) == (("pytest -q", "ok"),)

    inline = '`VERIFICATION: [["pytest -q", "ok"]]`'
    assert verification.parse_reply(inline) == (("pytest -q", "ok"),)

    trailing = 'VERIFICATION: [["pytest -q", "ok"]]```'
    assert verification.parse_reply(trailing) == (("pytest -q", "ok"),)


@pytest.mark.parametrize(
    "reply",
    [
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
    ],
)
def test_parse_reply_rejects_garbage_and_empty(reply):
    assert verification.parse_reply(reply) is None


def test_parse_reply_clamps_check_count_and_truncates_text():
    entries = [["cmd-%02d" % i, "result-%02d" % i] for i in range(verification.MAX_CHECKS + 5)]
    checks = verification.parse_reply("VERIFICATION: " + json.dumps(entries))
    assert checks is not None
    assert len(checks) == verification.MAX_CHECKS
    assert checks[0] == ("cmd-00", "result-00")

    long_command = "c" * (verification.CHECK_TEXT_LIMIT + 50)
    long_result = "r" * (verification.CHECK_TEXT_LIMIT + 50)
    checks = verification.parse_reply(
        "VERIFICATION: " + json.dumps([[long_command, long_result]])
    )
    assert checks is not None
    command, result = checks[0]
    assert len(command) == verification.CHECK_TEXT_LIMIT
    assert len(result) == verification.CHECK_TEXT_LIMIT


# ---------------------------------------------------------------------------
# tree_hash
# ---------------------------------------------------------------------------


def test_tree_hash_is_stable_and_tracks_tracked_changes(repo: Path):
    first = verification.tree_hash(repo)
    assert first is not None
    assert len(first) == 12
    assert verification.tree_hash(repo) == first

    (repo / "tracked.txt").write_text("modified\n", encoding="utf-8")
    assert verification.tree_hash(repo) != first


def test_tree_hash_tracks_untracked_files_and_ignores_ignored_ones(repo: Path):
    baseline = verification.tree_hash(repo)
    assert baseline is not None

    (repo / "new-file.txt").write_text("new\n", encoding="utf-8")
    with_untracked = verification.tree_hash(repo)
    assert with_untracked is not None
    assert with_untracked != baseline

    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    before_ignored = verification.tree_hash(repo)

    (repo / "ignored.txt").write_text("ignored content\n", encoding="utf-8")
    assert verification.tree_hash(repo) == before_ignored


def test_tree_hash_changes_when_dirty_tracked_file_is_edited_again(repo: Path):
    tracked = repo / "tracked.txt"
    tracked.write_text("first dirty version\n", encoding="utf-8")
    first = verification.tree_hash(repo)
    assert first is not None

    tracked.write_text("second dirty version\n", encoding="utf-8")
    second = verification.tree_hash(repo)
    assert second is not None
    assert second != first


def test_tree_hash_changes_when_untracked_content_is_rewritten(repo: Path):
    untracked = repo / "notes.txt"
    untracked.write_text("first draft\n", encoding="utf-8")
    first = verification.tree_hash(repo)
    assert first is not None

    untracked.write_text("second draft\n", encoding="utf-8")
    second = verification.tree_hash(repo)
    assert second is not None
    assert second != first

    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    ignored = repo / "ignored.txt"
    ignored.write_text("first ignored version\n", encoding="utf-8")
    before_rewrite = verification.tree_hash(repo)
    ignored.write_text("second ignored version\n", encoding="utf-8")
    assert verification.tree_hash(repo) == before_rewrite


def test_tree_hash_returns_none_outside_a_repo(other_dir: Path):
    assert verification.tree_hash(other_dir) is None


def test_tree_hash_tracks_untracked_file_mode(repo: Path):
    script = repo / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    baseline_mode = stat.S_IMODE(script.stat().st_mode)
    baseline = verification.tree_hash(repo)
    assert baseline is not None
    assert verification.tree_hash(repo) == baseline

    # Toggle a permission bit so the change holds for any umask.
    script.chmod(baseline_mode ^ 0o100)
    executable = verification.tree_hash(repo)
    assert executable is not None
    assert executable != baseline

    script.chmod(baseline_mode)
    assert verification.tree_hash(repo) == baseline


def test_tree_hash_tracks_untracked_symlink_target(repo: Path):
    (repo / "alpha.txt").write_text("same bytes\n", encoding="utf-8")
    (repo / "beta.txt").write_text("same bytes\n", encoding="utf-8")
    link = repo / "latest.txt"
    link.symlink_to("alpha.txt")
    baseline = verification.tree_hash(repo)
    assert baseline is not None
    assert verification.tree_hash(repo) == baseline

    link.unlink()
    link.symlink_to("beta.txt")
    repointed = verification.tree_hash(repo)
    assert repointed is not None
    # Both targets hold identical bytes, so only the link target string (not
    # the followed content) can distinguish the two trees.
    assert repointed != baseline


def test_tree_hash_bounds_oversize_untracked_file_reads(repo: Path):
    limit = verification._UNTRACKED_READ_LIMIT
    size = limit + 4096
    big = repo / "big.bin"
    with big.open("wb") as handle:
        handle.write(b"HEADMARK")
        handle.seek(size - 8)
        handle.write(b"TAILMARK")

    first = verification.tree_hash(repo)
    assert first is not None
    assert verification.tree_hash(repo) == first

    with big.open("r+b") as handle:
        handle.seek(size - 4)
        handle.write(b"tail")
    tail_changed = verification.tree_hash(repo)
    assert tail_changed is not None
    assert tail_changed != first

    with big.open("r+b") as handle:
        handle.seek(0)
        handle.write(b"head")
    assert verification.tree_hash(repo) != tail_changed


def test_tree_hash_stays_stable_past_untracked_entry_cap(repo: Path, monkeypatch):
    monkeypatch.setattr(verification, "_UNTRACKED_FILE_LIMIT", 3)
    for index in range(6):
        (repo / f"many-{index}.txt").write_text(f"content-{index}\n", encoding="utf-8")

    first = verification.tree_hash(repo)
    assert first is not None
    assert verification.tree_hash(repo) == first

    # Raising the cap folds more entries in, proving the rest were replaced by
    # the truncated marker rather than skipped silently.
    monkeypatch.setattr(verification, "_UNTRACKED_FILE_LIMIT", 6)
    assert verification.tree_hash(repo) != first


# ---------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------


def test_capture_builds_receipt_with_bridge_tree_and_given_time(repo: Path):
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    receipt = verification.capture(
        'VERIFICATION: [["python -m pytest -q", "12 passed"]]',
        repo,
        now=now,
    )
    assert receipt is not None
    assert receipt.tree == verification.tree_hash(repo)
    assert receipt.checks == (("python -m pytest -q", "12 passed"),)
    assert receipt.at == "2026-01-02T03:04:05+00:00"


def test_capture_records_clean_and_dirty_state(repo: Path):
    reply = 'VERIFICATION: [["python -m pytest -q", "12 passed"]]'

    clean_receipt = verification.capture(reply, repo)
    assert clean_receipt is not None
    assert clean_receipt.clean is True

    (repo / "tracked.txt").write_text("dirty now\n", encoding="utf-8")
    dirty_receipt = verification.capture(reply, repo)
    assert dirty_receipt is not None
    assert dirty_receipt.clean is False
    assert dirty_receipt.tree != clean_receipt.tree


def test_capture_rejects_missing_block(repo: Path):
    assert verification.capture("no verification here", repo) is None


def test_capture_rejects_non_repo_tree(other_dir: Path):
    reply = 'VERIFICATION: [["python -m pytest -q", "12 passed"]]'
    assert verification.capture(reply, other_dir) is None


# ---------------------------------------------------------------------------
# save / load
# ---------------------------------------------------------------------------


def _receipt(repo: Path) -> Receipt:
    tree = verification.tree_hash(repo)
    assert tree is not None
    return Receipt(
        tree=tree,
        checks=(("python -m pytest -q", "12 passed"),),
        at="2026-01-02T03:04:05+00:00",
        clean=True,
    )


def test_save_load_round_trip_and_mode(repo: Path, tmp_path: Path):
    root = tmp_path / "receipts"
    receipt = _receipt(repo)

    path = verification.save(root, "task-123", receipt)

    assert path == root / "task-123.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert verification.load(root, "task-123", repo) == receipt

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {
        "tree": receipt.tree,
        "checks": [["python -m pytest -q", "12 passed"]],
        "at": "2026-01-02T03:04:05+00:00",
        "clean": True,
    }


def test_load_returns_none_when_tree_changes(repo: Path, tmp_path: Path):
    root = tmp_path / "receipts"
    verification.save(root, "task-123", _receipt(repo))
    assert verification.load(root, "task-123", repo) is not None

    (repo / "tracked.txt").write_text("changed after the run\n", encoding="utf-8")
    assert verification.load(root, "task-123", repo) is None


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        json.dumps([]),
        json.dumps({"tree": "abc", "at": "now"}),
        json.dumps({"tree": "abc", "at": "now", "checks": "nope"}),
        json.dumps({"tree": "abc", "at": "now", "checks": [["cmd", 7]]}),
        json.dumps({"tree": 7, "at": "now", "checks": [["cmd", "ok"]]}),
        json.dumps({"tree": "abc", "at": 7, "checks": [["cmd", "ok"]]}),
    ],
)
def test_load_returns_none_for_corrupt_or_invalid_file(repo: Path, tmp_path: Path, payload):
    root = tmp_path / "receipts"
    root.mkdir()
    (root / "task-123.json").write_text(payload, encoding="utf-8")
    assert verification.load(root, "task-123", repo) is None


def test_load_returns_none_for_missing_file(repo: Path, tmp_path: Path):
    assert verification.load(tmp_path / "receipts", "missing", repo) is None


def test_task_id_is_sanitised_and_cannot_escape_root(repo: Path, tmp_path: Path):
    root = tmp_path / "receipts"
    receipt = _receipt(repo)
    task_id = "../../etc/passwd"

    path = verification.save(root, task_id, receipt)

    assert path.parent == root
    assert "/" not in path.name
    assert not (tmp_path / "etc").exists()
    assert verification.load(root, task_id, repo) == receipt


def test_save_load_round_trips_clean_flag(repo: Path, tmp_path: Path):
    root = tmp_path / "receipts"
    reply = 'VERIFICATION: [["python -m pytest -q", "12 passed"]]'

    clean_receipt = verification.capture(reply, repo)
    assert clean_receipt is not None and clean_receipt.clean is True
    verification.save(root, "clean", clean_receipt)
    loaded_clean = verification.load(root, "clean", repo)
    assert loaded_clean == clean_receipt
    assert loaded_clean.clean is True

    (repo / "tracked.txt").write_text("dirty now\n", encoding="utf-8")
    dirty_receipt = verification.capture(reply, repo)
    assert dirty_receipt is not None and dirty_receipt.clean is False
    verification.save(root, "dirty", dirty_receipt)
    loaded_dirty = verification.load(root, "dirty", repo)
    assert loaded_dirty == dirty_receipt
    assert loaded_dirty.clean is False


def test_signed_receipt_loads_only_with_the_right_secret(repo: Path, tmp_path: Path):
    root = tmp_path / "receipts"
    receipt = _receipt(repo)

    path = verification.save(root, "task-123", receipt, secret="s3cret")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert set(stored) == {"payload", "sig"}

    assert verification.load(root, "task-123", repo, secret="s3cret") == receipt
    assert verification.load(root, "task-123", repo) is None
    assert verification.load(root, "task-123", repo, secret="wrong") is None


def test_signed_receipt_rejects_tampered_payload(repo: Path, tmp_path: Path):
    root = tmp_path / "receipts"
    path = verification.save(root, "task-123", _receipt(repo), secret="s3cret")

    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["payload"]["checks"] = [["python -m pytest -q", "0 passed"]]
    path.write_text(json.dumps(stored), encoding="utf-8")

    assert verification.load(root, "task-123", repo, secret="s3cret") is None


def test_secret_rejects_unsigned_legacy_file(repo: Path, tmp_path: Path):
    root = tmp_path / "receipts"
    receipt = _receipt(repo)
    verification.save(root, "task-123", receipt)

    assert verification.load(root, "task-123", repo, secret="s3cret") is None
    assert verification.load(root, "task-123", repo) == receipt


def test_load_rejects_non_bool_clean(repo: Path, tmp_path: Path):
    root = tmp_path / "receipts"
    root.mkdir()
    tree = verification.tree_hash(repo)
    assert tree is not None
    base = {
        "tree": tree,
        "at": "2026-01-02T03:04:05+00:00",
        "checks": [["python -m pytest -q", "12 passed"]],
    }
    for value in ("yes", 1, None):
        payload = dict(base, clean=value)
        (root / "task-123.json").write_text(json.dumps(payload), encoding="utf-8")
        assert verification.load(root, "task-123", repo) is None
    # A missing "clean" field is a legacy/unsigned receipt and is rejected too.
    (root / "task-123.json").write_text(json.dumps(base), encoding="utf-8")
    assert verification.load(root, "task-123", repo) is None


def test_load_clamps_oversize_checks_from_hand_written_file(repo: Path, tmp_path: Path):
    root = tmp_path / "receipts"
    root.mkdir()
    tree = verification.tree_hash(repo)
    assert tree is not None
    long_command = "c" * (verification.CHECK_TEXT_LIMIT + 40)
    long_result = "r" * (verification.CHECK_TEXT_LIMIT + 40)
    payload = {
        "tree": tree,
        "at": "2026-01-02T03:04:05+00:00",
        "clean": False,
        "checks": [
            [long_command, long_result]
            for _ in range(verification.MAX_CHECKS + 5)
        ],
    }
    (root / "task-123.json").write_text(json.dumps(payload), encoding="utf-8")

    receipt = verification.load(root, "task-123", repo)

    assert receipt is not None
    assert len(receipt.checks) == verification.MAX_CHECKS
    for command, result in receipt.checks:
        assert len(command) == verification.CHECK_TEXT_LIMIT
        assert len(result) == verification.CHECK_TEXT_LIMIT


# ---------------------------------------------------------------------------
# prompt_block
# ---------------------------------------------------------------------------


def test_prompt_block_is_empty_without_receipt():
    assert verification.prompt_block(None) == ""


def test_prompt_block_lists_checks_and_reuse_instruction():
    receipt = Receipt(
        tree="abc123def456",
        checks=(
            ("python -m pytest -q", "12 passed"),
            ("ruff check .", "clean"),
        ),
        at="2026-01-02T03:04:05+00:00",
        clean=True,
    )

    block = verification.prompt_block(receipt)

    assert block == receipt.prompt_block()
    assert "### Verification receipt (tree abc123def456)" in block
    assert "Captured: 2026-01-02T03:04:05+00:00" in block
    assert "Working tree: clean" in block
    assert "- `python -m pytest -q` -> 12 passed" in block
    assert "- `ruff check .` -> clean" in block
    assert "Do not re-run a check" in block
    assert "Re-emit an updated" in block
    assert "`VERIFICATION:`" in block


def test_prompt_block_marks_dirty_tree_as_provisional():
    receipt = Receipt(
        tree="abc123def456",
        checks=(("python -m pytest -q", "12 passed"),),
        at="2026-01-02T03:04:05+00:00",
        clean=False,
    )

    assert "Working tree: dirty (results are provisional)" in receipt.prompt_block()
