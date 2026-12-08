"""Verification receipts for reusing a green test run on an unchanged tree.

A receipt records the checks an agent ran together with a *bridge-computed*
hash of the working tree.  On a later turn the bridge can hand the agent the
receipt, so checks whose commands and inputs did not change are not re-run.

The tree hash is authoritative and is never taken from agent output: it is
derived from ``git rev-parse HEAD^{tree}`` plus ``git status --porcelain`` so
both committed and uncommitted/untracked state participate.  Ignored files are
excluded by git itself.

The module is intentionally self-contained (stdlib only, no ``runtime`` or
provider imports) so it can be used from the run loop without import cycles.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

VERIFICATION_PREFIX = "VERIFICATION:"
MAX_CHECKS = 12
CHECK_TEXT_LIMIT = 200

_TREE_LEN = 12
_SAFE_TASK_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
)


def _one_line(text: str) -> str:
    """Flatten embedded newlines so each check stays on one prompt bullet."""
    return " ".join(text.splitlines())


@dataclass(frozen=True)
class Receipt:
    """A green verification run bound to one exact working tree."""

    tree: str
    checks: tuple[tuple[str, str], ...]
    at: str

    def prompt_block(self) -> str:
        """Render this receipt as a compact markdown block for the agent prompt."""
        if not self.checks:
            return ""
        lines = [
            f"### Verification receipt (tree {self.tree})",
            "",
            f"Captured: {self.at}",
            "",
        ]
        lines.extend(
            f"- `{_one_line(command)}` -> {_one_line(result)}"
            for command, result in self.checks
        )
        lines.extend(
            [
                "",
                "These results are valid for this exact tree. Do not re-run a check whose "
                "command and inputs are unchanged; re-run only if files changed, a check is "
                "missing, or a failure needs reproducing. Re-emit an updated "
                "`VERIFICATION:` line after any new run.",
            ]
        )
        return "\n".join(lines)


def _run_git(
    args: list[str], cwd: Path, *, text: bool = True
) -> subprocess.CompletedProcess | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=text,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc


def tree_hash(cwd: Path) -> str | None:
    """Return a short hash of the working tree at ``cwd``, or ``None``.

    The hash covers the committed tree plus every non-ignored working-tree
    change (tracked modifications and untracked files).  It returns ``None``
    outside a git repository or when either git command fails.
    """
    head = _run_git(["rev-parse", "HEAD^{tree}"], cwd)
    if head is None:
        return None
    tree_sha = head.stdout.strip()
    if not tree_sha:
        return None
    status = _run_git(
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd,
        text=False,
    )
    if status is None:
        return None
    digest = hashlib.sha256()
    digest.update(tree_sha.encode("utf-8"))
    digest.update(b"\0")
    digest.update(status.stdout)
    return digest.hexdigest()[:_TREE_LEN]


def _receipt_entries(data: object) -> list[object] | None:
    if isinstance(data, dict):
        entries = data.get("checks")
    else:
        entries = data
    if not isinstance(entries, (list, tuple)):
        return None
    return list(entries)


def _check_pair(entry: object) -> tuple[str, str] | None:
    if isinstance(entry, dict):
        command = entry.get("command")
        result = entry.get("result")
    elif isinstance(entry, (list, tuple)) and len(entry) == 2:
        command, result = entry
    else:
        return None
    if not isinstance(command, str) or not isinstance(result, str):
        return None
    return command[:CHECK_TEXT_LIMIT], result[:CHECK_TEXT_LIMIT]


def _verification_payload(reply: str) -> str | None:
    for raw_line in reply.splitlines():
        line = raw_line.strip().lstrip("`").strip()
        if not line.startswith(VERIFICATION_PREFIX):
            continue
        payload = line[len(VERIFICATION_PREFIX) :].strip().rstrip("`").rstrip()
        return payload
    return None


def parse_reply(reply: str) -> tuple[tuple[str, str], ...] | None:
    """Parse the first ``VERIFICATION:`` line from an agent reply.

    Accepts either ``{"checks": [["cmd", "result"], ...]}`` or
    ``[{"command": ..., "result": ...}, ...]``.  A self-supplied ``tree`` key
    is ignored because the bridge computes the authoritative tree hash.
    Returns ``None`` for missing blocks, malformed JSON, empty checks, or
    non-string entries; otherwise clamps to :data:`MAX_CHECKS` and truncates
    each side to :data:`CHECK_TEXT_LIMIT`.
    """
    if not isinstance(reply, str):
        return None
    payload = _verification_payload(reply)
    if payload is None:
        return None
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    entries = _receipt_entries(data)
    if not entries:
        return None
    checks: list[tuple[str, str]] = []
    for entry in entries[:MAX_CHECKS]:
        pair = _check_pair(entry)
        if pair is None:
            return None
        checks.append(pair)
    return tuple(checks)


def _utc_timestamp(now: datetime | None) -> str:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)
    return moment.isoformat(timespec="seconds")


def capture(reply: str, cwd: Path, now: datetime | None = None) -> Receipt | None:
    """Build a receipt from an agent reply and the tree at ``cwd``.

    Returns ``None`` when the reply has no valid verification block or when
    ``cwd`` is not a usable git working tree.
    """
    checks = parse_reply(reply)
    if checks is None:
        return None
    tree = tree_hash(cwd)
    if tree is None:
        return None
    return Receipt(tree=tree, checks=checks, at=_utc_timestamp(now))


def _receipt_filename(task_id: str) -> str:
    safe = "".join(ch if ch in _SAFE_TASK_CHARS else "_" for ch in task_id)
    if not safe or safe in {".", ".."}:
        safe = "task"
    # Keep well below common NAME_MAX limits while preserving readable ids.
    safe = safe[:128]
    return f"{safe}.json"


def save(root: Path, task_id: str, receipt: Receipt) -> Path:
    """Persist ``receipt`` atomically under ``root`` and return its path.

    The task id is sanitised so it can never escape ``root``.  The file is
    created with mode ``0600``.
    """
    root.mkdir(parents=True, exist_ok=True)
    path = root / _receipt_filename(task_id)
    payload = {
        "tree": receipt.tree,
        "checks": [[command, result] for command, result in receipt.checks],
        "at": receipt.at,
    }
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(root)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _load_checks(raw: object) -> tuple[tuple[str, str], ...] | None:
    if not isinstance(raw, (list, tuple)):
        return None
    checks: list[tuple[str, str]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return None
        command, result = item
        if not isinstance(command, str) or not isinstance(result, str):
            return None
        checks.append((command, result))
    return tuple(checks)


def load(root: Path, task_id: str, cwd: Path) -> Receipt | None:
    """Load a receipt for ``task_id`` if it is valid for the current tree.

    Returns ``None`` when the file is missing or corrupt, when the schema is
    invalid, or when the stored tree no longer matches ``cwd`` (stale).
    """
    path = root / _receipt_filename(task_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    tree = raw.get("tree")
    at = raw.get("at")
    checks = _load_checks(raw.get("checks"))
    if not isinstance(tree, str) or not tree or not isinstance(at, str) or checks is None:
        return None
    receipt = Receipt(tree=tree, checks=checks, at=at)
    if receipt.tree != tree_hash(cwd):
        return None
    return receipt


def prompt_block(receipt: Receipt | None) -> str:
    """Return the markdown prompt block for ``receipt`` (``""`` when ``None``)."""
    if receipt is None:
        return ""
    return receipt.prompt_block()
