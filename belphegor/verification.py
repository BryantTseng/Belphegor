"""Verification receipts for reusing a green test run on an unchanged tree.

A receipt records the checks an agent ran together with a *bridge-computed*
hash of the working tree.  On a later turn the bridge can hand the agent the
receipt, so checks whose commands and inputs did not change are not re-run.

The tree hash is authoritative and is never taken from agent output.  It is a
SHA-256 over four byte-exact inputs, truncated to the first 12 hex characters:

1. the committed tree sha from ``git rev-parse HEAD^{tree}``;
2. the ``git status --porcelain=v1 -z --untracked-files=all`` bytes;
3. the tracked working-tree delta from
   ``git diff HEAD --binary --no-color --no-ext-diff`` (binary-safe, so an
   edit to an already-modified file changes the digest);
4. a digest of every untracked, non-ignored path from
   ``git ls-files -o --exclude-standard -z``: each entry contributes its
   relative path, its ``lstat`` mode bits, and either its file bytes (regular
   files, read in bounded windows), its link target string (symlinks, read
   with ``os.readlink`` instead of following the link), or a marker.  A
   directory contributes its sorted files the same way.

Ignored files are excluded by git itself.  Because the digest covers file
contents *and* mode/symlink state, editing an already-modifiable or
already-untracked file, ``chmod``-ing an untracked script, or repointing an
untracked symlink invalidates an old receipt; reverting to the same content
and state reproduces the same digest.  Reads are bounded
(:data:`_UNTRACKED_READ_LIMIT`, :data:`_UNTRACKED_FILE_LIMIT`) so a
pathological tree cannot stall the bridge.

Receipts may optionally be HMAC-signed (see :func:`save` / :func:`load`) so a
shell-capable agent cannot hand-write a green receipt.

The module is intentionally self-contained (stdlib only, no ``runtime`` or
provider imports) so it can be used from the run loop without import cycles.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

VERIFICATION_PREFIX = "VERIFICATION:"
MAX_CHECKS = 12
CHECK_TEXT_LIMIT = 200

_TREE_LEN = 12
_GIT_TIMEOUT = 10
_UNTRACKED_READ_LIMIT = 8 * 1024 * 1024
_UNTRACKED_FILE_LIMIT = 5000
_SAFE_TASK_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
)

log = logging.getLogger("bridge.verification")


def _one_line(text: str) -> str:
    """Flatten embedded newlines so each check stays on one prompt bullet."""
    return " ".join(text.splitlines())


@dataclass(frozen=True)
class Receipt:
    """A green verification run bound to one exact working tree."""

    tree: str
    checks: tuple[tuple[str, str], ...]
    at: str
    clean: bool = False

    def prompt_block(self) -> str:
        """Render this receipt as a compact markdown block for the agent prompt."""
        if not self.checks:
            return ""
        state = "clean" if self.clean else "dirty (results are provisional)"
        lines = [
            f"### Verification receipt (tree {self.tree})",
            "",
            f"Captured: {self.at}",
            f"Working tree: {state}",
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
            timeout=_GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc


def _relative_bytes(path: Path, base: Path) -> bytes:
    rel = path.relative_to(base)
    return str(rel).encode("utf-8", "surrogateescape")


def _update_untracked_meta(digest, rel: bytes, mode: int) -> None:
    """Fold one untracked entry's relative path and ``lstat`` mode into ``digest``."""
    digest.update(rel)
    digest.update(b"\0")
    digest.update(str(mode).encode("ascii"))
    digest.update(b"\0")


def _update_regular_digest(digest, path: Path) -> None:
    """Fold a regular file's bytes into ``digest`` without unbounded reads.

    Files up to :data:`_UNTRACKED_READ_LIMIT` contribute their bytes.  Larger
    files contribute their size plus a head and a tail window of that size,
    which is deterministic, distinguishes both ends of the file, and never
    reads the whole file.
    """
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size <= _UNTRACKED_READ_LIMIT:
            digest.update(handle.read(size))
            digest.update(b"\0")
            return
        window = _UNTRACKED_READ_LIMIT
        digest.update(str(size).encode("ascii"))
        digest.update(b"\0")
        digest.update(handle.read(window))
        handle.seek(-window, os.SEEK_END)
        digest.update(handle.read(window))
    digest.update(b"\0")


def _untracked_digest(cwd: Path) -> bytes | None:
    """Digest every untracked, non-ignored path's mode, target, and bytes.

    Each entry contributes its relative path, its ``lstat`` mode bits, and
    either its file bytes (regular files, read in bounded windows), its link
    target string (symlinks, via ``os.readlink``), or a marker.  At most
    :data:`_UNTRACKED_FILE_LIMIT` entries are processed; the remainder are
    folded in as a ``truncated`` marker carrying the omitted count.

    Returns ``None`` when git fails or a listed path cannot be read.
    """
    listing = _run_git(
        ["ls-files", "-o", "--exclude-standard", "-z"], cwd, text=False
    )
    if listing is None:
        return None
    digest = hashlib.sha256()
    entries = sorted(part for part in listing.stdout.split(b"\0") if part)
    omitted = max(0, len(entries) - _UNTRACKED_FILE_LIMIT)
    for raw in entries[:_UNTRACKED_FILE_LIMIT]:
        rel = os.fsdecode(raw)
        target = cwd / rel
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            # Vanished between listing and read; include a marker so the
            # digest still distinguishes "present" from "absent".
            digest.update(raw)
            digest.update(b"\0missing\0")
            continue
        except OSError:
            return None
        try:
            if stat.S_ISLNK(info.st_mode):
                _update_untracked_meta(digest, raw, info.st_mode)
                digest.update(
                    os.readlink(target).encode("utf-8", "surrogateescape")
                )
                digest.update(b"\0")
            elif stat.S_ISDIR(info.st_mode):
                _update_untracked_meta(digest, raw, info.st_mode)
                files = sorted(
                    (path for path in target.rglob("*") if path.is_file()),
                    key=lambda path: str(path.relative_to(cwd)),
                )
                for path in files:
                    file_info = os.lstat(path)
                    _update_untracked_meta(
                        digest, _relative_bytes(path, cwd), file_info.st_mode
                    )
                    if stat.S_ISLNK(file_info.st_mode):
                        digest.update(
                            os.readlink(path).encode("utf-8", "surrogateescape")
                        )
                        digest.update(b"\0")
                    else:
                        _update_regular_digest(digest, path)
            elif stat.S_ISREG(info.st_mode):
                _update_untracked_meta(digest, raw, info.st_mode)
                _update_regular_digest(digest, target)
            else:
                _update_untracked_meta(digest, raw, info.st_mode)
                digest.update(b"nonregular\0")
        except OSError:
            return None
    if omitted:
        digest.update(b"\0truncated\0")
        digest.update(str(omitted).encode("ascii"))
        digest.update(b"/")
        digest.update(str(len(entries)).encode("ascii"))
    return digest.digest()


def _tree_digest(cwd: Path) -> tuple[str, bool] | None:
    """Return ``(tree_hash, clean)`` for ``cwd``, or ``None`` on git failure."""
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
    diff = _run_git(
        ["diff", "HEAD", "--binary", "--no-color", "--no-ext-diff"],
        cwd,
        text=False,
    )
    if diff is None:
        return None
    untracked = _untracked_digest(cwd)
    if untracked is None:
        return None
    digest = hashlib.sha256()
    digest.update(tree_sha.encode("utf-8"))
    digest.update(b"\0")
    digest.update(status.stdout)
    digest.update(b"\0")
    digest.update(diff.stdout)
    digest.update(b"\0")
    digest.update(untracked)
    return digest.hexdigest()[:_TREE_LEN], not status.stdout


def tree_hash(cwd: Path) -> str | None:
    """Return a short content-aware hash of the working tree at ``cwd``.

    The hash covers the committed tree, the tracked-vs-``HEAD`` delta
    (including binary content), and the modes, link targets, and contents of
    untracked, non-ignored files.  It returns ``None`` outside a git
    repository or when any git command fails.
    """
    info = _tree_digest(cwd)
    return None if info is None else info[0]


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
    info = _tree_digest(cwd)
    if info is None:
        return None
    tree, clean = info
    return Receipt(tree=tree, checks=checks, at=_utc_timestamp(now), clean=clean)


def _receipt_filename(task_id: str) -> str:
    safe = "".join(ch if ch in _SAFE_TASK_CHARS else "_" for ch in task_id)
    if not safe or safe in {".", ".."}:
        safe = "task"
    # Keep well below common NAME_MAX limits while preserving readable ids.
    safe = safe[:128]
    return f"{safe}.json"


def _receipt_payload(receipt: Receipt) -> dict:
    return {
        "tree": receipt.tree,
        "checks": [[command, result] for command, result in receipt.checks],
        "at": receipt.at,
        "clean": receipt.clean,
    }


def _canonical_bytes(payload: dict) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _signature(secret: str, payload: dict) -> str:
    return hmac.new(
        secret.encode("utf-8"), _canonical_bytes(payload), hashlib.sha256
    ).hexdigest()


def save(
    root: Path, task_id: str, receipt: Receipt, *, secret: str | None = None
) -> Path:
    """Persist ``receipt`` atomically under ``root`` and return its path.

    The task id is sanitised so it can never escape ``root``.  The file is
    created with mode ``0600``.  When ``secret`` is given the document is
    HMAC-signed so a hand-written receipt cannot pass :func:`load`.
    """
    root.mkdir(parents=True, exist_ok=True)
    path = root / _receipt_filename(task_id)
    payload = _receipt_payload(receipt)
    document: dict = payload
    if secret is not None:
        document = {"payload": payload, "sig": _signature(secret, payload)}
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(root)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2)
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
    for item in list(raw)[:MAX_CHECKS]:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return None
        command, result = item
        if not isinstance(command, str) or not isinstance(result, str):
            return None
        checks.append((command[:CHECK_TEXT_LIMIT], result[:CHECK_TEXT_LIMIT]))
    return tuple(checks)


def _verified_payload(raw: object, secret: str | None) -> dict | None:
    """Return the receipt payload from a stored document, or ``None``.

    With a secret, only a correctly signed envelope is accepted; an unsigned
    legacy file or a bad/missing signature is rejected.
    """
    if not isinstance(raw, dict):
        return None
    if secret is None:
        return raw
    payload = raw.get("payload")
    signature = raw.get("sig")
    if not isinstance(payload, dict) or not isinstance(signature, str):
        return None
    try:
        expected = _signature(secret, payload)
    except (TypeError, ValueError):
        return None
    if not hmac.compare_digest(expected, signature):
        return None
    return payload


def load(
    root: Path, task_id: str, cwd: Path, *, secret: str | None = None
) -> Receipt | None:
    """Load a receipt for ``task_id`` if it is valid for the current tree.

    Returns ``None`` when the file is missing or corrupt, when the schema is
    invalid, when a requested signature cannot be verified, or when the stored
    tree no longer matches ``cwd`` (stale).
    """
    path = root / _receipt_filename(task_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    data = _verified_payload(raw, secret)
    if data is None:
        return None
    tree = data.get("tree")
    at = data.get("at")
    clean = data.get("clean")
    checks = _load_checks(data.get("checks"))
    if (
        not isinstance(tree, str)
        or not tree
        or not isinstance(at, str)
        or not isinstance(clean, bool)
        or checks is None
    ):
        return None
    info = _tree_digest(cwd)
    if info is None or info[0] != tree:
        return None
    return Receipt(tree=tree, checks=checks, at=at, clean=clean)


def clear(root: Path, task_id: str) -> bool:
    """Remove the stored receipt for ``task_id`` from ``root``.

    Returns ``True`` when a receipt file was removed and ``False`` when there
    was nothing to remove.  Best effort: a missing file is ignored and any
    other ``OSError`` is logged instead of raised, so card cleanup can call
    this unconditionally.
    """
    path = Path(root) / _receipt_filename(str(task_id or ""))
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        log.warning("verification: could not remove receipt %s", path, exc_info=True)
        return False
    return True


def prompt_block(receipt: Receipt | None) -> str:
    """Return the markdown prompt block for ``receipt`` (``""`` when ``None``)."""
    if receipt is None:
        return ""
    return receipt.prompt_block()
