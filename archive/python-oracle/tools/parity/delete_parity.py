#!/usr/bin/env python3
"""Prove ``POST /api/kanban/delete`` and its artifact purge behave identically.

Seeds the parity fixture plus one target card (comment and attachment created
through the real Python provider), clones the SQLite file once per backend with
SQLite's backup API, rewrites each clone's attachment ``storage_path`` to its
own attachments directory, and seeds the same bridge-side artifacts on both
sides: reports (``<card>_latest.json``, ``<card>.prs.json``, an unrelated
report), verification receipts (the target's and an unrelated one), a prompt
store with the target's card extra, another card extra and a unit override, a
finished run journal for the target and an unrelated card, target and unrelated
task directories, and a session log that must survive.

Negative cases (missing card id, invalid id, unknown card, cross-origin,
chunked/no-length body) are sent to both backends first and must leave every
database table and file tree unchanged. The success case deletes the target
card on both; both sides' status and JSON body must match, all remaining tables
and the full relative file trees under ``state_root``, ``tasks_root`` and the
attachments directory must match, and the post-delete invariants are checked on
both sides: the target's rows and card-owned artifacts are gone while the
session log, unrelated files and other cards' artifacts remain and the prompt
store still has its expected content and ``0600`` mode.

    python3 tools/parity/delete_parity.py                # build + compare
    python3 tools/parity/delete_parity.py --no-build     # reuse the binary
    python3 tools/parity/delete_parity.py --python-only  # harness self-check

``--python-only`` starts no Rust side: it pins every Python status, checks the
same no-write and post-delete invariants, and is how the fixture is verified
while the Rust delete route is not present yet. Exit codes: 0 clean, 1 any
diff, 2 setup failure (cargo/binary/server/fixture).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

import capture_goldens  # noqa: E402  (sets ROOT on sys.path and WEBHOOK_SECRET)
import check_parity  # noqa: E402
import check_rust  # noqa: E402
import write_parity  # noqa: E402
import prompts  # noqa: E402
from attachment_parity import write_seed_file  # noqa: E402
from belphegor import kanban, liveness, run_events, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from providers.sqlite import BuiltinBoard  # noqa: E402

DELETE_PATH = "/api/kanban/delete"
DEFAULT_TIMEOUT = 10.0
CROSS_ORIGIN = write_parity.CROSS_ORIGIN
CROSS_ORIGIN_ERROR = write_parity.CROSS_ORIGIN_ERROR
UNKNOWN_CARD = write_parity.UNKNOWN_CARD
MISSING_ID_ERROR = "card_id is required"
INVALID_ID_ERROR = "invalid card_id"
UNKNOWN_CARD_ERROR = f"card {UNKNOWN_CARD} not found"

TARGET_TITLE = "Delete me"
TARGET_DESCRIPTION = "owned by the delete parity fixture"
TARGET_COMMENT = "delete this comment"
TARGET_ATTACHMENT_NAME = "target.txt"
TARGET_ATTACHMENT_BYTES = b"target attachment bytes\n"
# capture_goldens.build_fixture uploads this exact payload on the first card.
FIXTURE_ATTACHMENT_BYTES = b"hello attachment\n"

TARGET_EXTRA = "delete this card extra"
OTHER_EXTRA = "keep this card extra"
PROMPT_OVERRIDE_UNIT = "system.plan_summary"
PROMPT_OVERRIDE_TEXT = "Parity override that survives a card delete.\n"

TARGET_SESSION = "ses_target"
OTHER_SESSION = "ses_other"
SESSION_LOG_NAME = "ses_keep.jsonl"
SESSION_LOG_TEXT = '{"type":"session","text":"kept"}\n'
TARGET_TASK_DIRS = ("parity-repo-task-{cid}-wip", "task-{cid}-slug")
UNRELATED_TASK_DIR = "unrelated-dir"
ROOT_MASK = "<root>"
TREE_NAMES = ("state_tree", "tasks_tree", "attachments_tree")
RUNTIME_GLOBALS = (
    "BOARD",
    "AGENT",
    "TRIGGER_LABEL",
    "TASKS_ROOT",
    "STATE_ROOT",
    "LOGS_DIR",
    "REPORTS_DIR",
    "VERIFICATION_DIR",
    "REPOS_ROOT",
    "EXPLICIT_REPOS",
    "MAX_ATTACHMENT_BYTES",
)
ENV_KEYS = ("BELPHEGOR_STATE_ROOT", "BELPHEGOR_PROMPTS_FILE")


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- cases -------------------------------------------------------------------


def _case(name: str, payload: dict, status: int, **extra) -> dict:
    return {
        "name": name,
        "path": DELETE_PATH,
        "body": json.dumps(payload).encode("utf-8"),
        "expect": status,
        **extra,
    }


def expected_success_body(card_id: str) -> dict:
    return {"ok": True, "card_id": card_id, "deleted": True}


def verify_success_response(card_id: str):
    expected = expected_success_body(card_id)

    def verify(response: dict) -> list[str]:
        body = response.get("body")
        if body == expected:
            return []
        return [f"$.body: {body!r} != {expected!r}"]

    return verify


def request_cases(card_id: str) -> list[dict]:
    """The five no-write refusals followed by the one real delete.

    ``send_request`` in :mod:`write_parity` already knows how to send the raw
    chunked framing; Python reads no ``Content-Length`` as an empty body and
    answers the missing-id 400. The success body is pinned exactly on both
    sides; every refusal must leave DB rows and file trees untouched.
    """
    return [
        _case(
            "missing_card_id",
            {},
            400,
            error=MISSING_ID_ERROR,
            no_write=True,
        ),
        _case(
            "invalid_card_id",
            {"card_id": "bad/id"},
            400,
            error=INVALID_ID_ERROR,
            no_write=True,
        ),
        _case(
            "unknown_card",
            {"card_id": UNKNOWN_CARD},
            404,
            error=UNKNOWN_CARD_ERROR,
            no_write=True,
        ),
        _case(
            "cross_origin",
            {"card_id": card_id},
            403,
            origin=CROSS_ORIGIN,
            error=CROSS_ORIGIN_ERROR,
            no_write=True,
        ),
        _case(
            "chunked_no_length",
            {"card_id": card_id},
            400,
            chunked=True,
            error=MISSING_ID_ERROR,
            no_write=True,
        ),
        _case(
            "delete_card",
            {"card_id": card_id},
            200,
            verify=verify_success_response(card_id),
        ),
    ]


# --- fixtures and side layouts -----------------------------------------------


class Side:
    """One backend's isolated DB, attachment store and bridge state roots."""

    def __init__(self, name: str, root: Path):
        self.name = name
        self.root = Path(root).resolve()
        self.db = self.root / "board.sqlite3"
        self.attachments = self.root / "attachments"
        self.state = self.root / "state"
        self.tasks = self.root / "tasks"


def build_info(
    target_card: str,
    other_card: str,
    target_attachment: str,
    fixture_attachment: str,
) -> dict:
    """Every per-run id and expected artifact name both sides share."""
    target_slug = run_events._slug(target_card, "task")
    return {
        "target_card": target_card,
        "other_card": other_card,
        "target_attachment": target_attachment,
        "fixture_attachment": fixture_attachment,
        "target_slug": target_slug,
        "other_slug": run_events._slug(other_card, "task"),
        "target_session": TARGET_SESSION,
        "other_session": OTHER_SESSION,
        "target_task_dirs": tuple(
            pattern.format(cid=target_card) for pattern in TARGET_TASK_DIRS
        ),
        "session_log": SESSION_LOG_NAME,
        "prompt_override_unit": PROMPT_OVERRIDE_UNIT,
        "prompt_override_text": PROMPT_OVERRIDE_TEXT,
        "prompt_store_expected": {
            "version": 1,
            "overrides": {PROMPT_OVERRIDE_UNIT: PROMPT_OVERRIDE_TEXT},
            "cards": {other_card: OTHER_EXTRA},
        },
    }


def _ensure_dir(path: Path) -> None:
    """Create ``path`` and every missing parent as a private ``0700`` dir."""
    path = Path(path)
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir()
        os.chmod(directory, 0o700)
    os.chmod(path, 0o700)


def _write_private(path: Path, data: str | bytes) -> Path:
    path = Path(path)
    _ensure_dir(path.parent)
    raw = data.encode("utf-8") if isinstance(data, str) else data
    path.write_bytes(raw)
    os.chmod(path, 0o600)
    return path


def _journal_text(task_id: str, session: str) -> str:
    slug = run_events._slug(task_id, "task")
    run_id = f"{slug}/{session}/20260101T000000Z-aaaaaaaa"
    started = {
        "seq": 1,
        "ts": 1700000000.0,
        "run_id": run_id,
        "type": "run.started",
        "task_id": task_id,
        "session_id": session,
        "agent": "opencode",
        "model": None,
        "cwd": None,
        "label": "parity",
        "kind": "run",
        "trigger": None,
        "comment_id": None,
    }
    finished = {
        "seq": 2,
        "ts": 1700000001.0,
        "run_id": run_id,
        "type": "run.finished",
        "task_id": task_id,
        "session_id": session,
        "status": "done",
        "summary": "parity seed",
    }
    return (
        json.dumps(started, sort_keys=True)
        + "\n"
        + json.dumps(finished, sort_keys=True)
        + "\n"
    )


def seed_artifacts(side: Side, target_card: str, other_card: str) -> None:
    """Seed identical bridge-side files for the target and unrelated cards."""
    reports = side.state / "reports"
    verification = side.state / "verification"
    runs = side.state / "runs"
    logs = side.state / "logs"

    _write_private(
        reports / f"{target_card}_latest.json", '{"report": "target"}\n'
    )
    _write_private(
        reports / f"{target_card}.prs.json",
        json.dumps({"version": 1, "task_id": target_card, "links": []}) + "\n",
    )
    _write_private(
        reports / f"{other_card}_latest.json", '{"report": "other"}\n'
    )
    _write_private(
        verification / f"{target_card}.json", '{"receipt": "target"}\n'
    )
    _write_private(
        verification / f"{other_card}.json", '{"receipt": "other"}\n'
    )
    _write_private(logs / SESSION_LOG_NAME, SESSION_LOG_TEXT)

    target_slug = run_events._slug(target_card, "task")
    other_slug = run_events._slug(other_card, "task")
    _write_private(
        runs / target_slug / TARGET_SESSION / "events.jsonl",
        _journal_text(target_card, TARGET_SESSION),
    )
    _write_private(
        runs / other_slug / OTHER_SESSION / "events.jsonl",
        _journal_text(other_card, OTHER_SESSION),
    )

    for name in (
        f"parity-repo-task-{target_card}-wip",
        f"task-{target_card}-slug",
    ):
        _write_private(side.tasks / name / "file.txt", f"owned {name}\n")
    _write_private(
        side.tasks / UNRELATED_TASK_DIR / "keep.txt", "unrelated\n"
    )

    store_env = {"BELPHEGOR_STATE_ROOT": str(side.state)}
    prompts.save_override(
        PROMPT_OVERRIDE_UNIT, PROMPT_OVERRIDE_TEXT, env=store_env
    )
    prompts.set_card_extra(target_card, TARGET_EXTRA, env=store_env)
    prompts.set_card_extra(other_card, OTHER_EXTRA, env=store_env)


def mirror_attachments(
    source_db: Path, side_db: Path, side_attachments: Path
) -> None:
    """Copy every stored attachment into one side's own store and repoint rows.

    Both clones get their own copy of the bytes, and every row's absolute
    ``storage_path`` is rewritten to that copy: deleting one side can never
    unlink the other side's file, and each provider's store-boundary check sees
    a path inside its own attachments directory.
    """
    _ensure_dir(side_attachments)
    source = sqlite3.connect(str(source_db))
    source.row_factory = sqlite3.Row
    try:
        rows = source.execute(
            "SELECT id, storage_path FROM attachments WHERE kind = 'file'"
        ).fetchall()
    finally:
        source.close()
    updates: list[tuple[str, str]] = []
    for row in rows:
        raw_path = Path(str(row["storage_path"] or ""))
        if not raw_path.is_file():
            continue
        target = write_seed_file(
            side_attachments, str(row["id"]), raw_path.read_bytes()
        )
        updates.append((str(target), str(row["id"])))
    target = sqlite3.connect(str(side_db))
    try:
        target.executemany(
            "UPDATE attachments SET storage_path = ? WHERE id = ?", updates
        )
        target.commit()
    finally:
        target.close()


def prepare_case(tmp: Path) -> tuple[dict[str, Side], dict]:
    """Build the fixture + target card/comment/attachment and both side copies."""
    tmp = Path(tmp).resolve()
    fixture = capture_goldens.build_fixture(tmp / "fixture")
    board = fixture["board"]
    board_id = fixture["board_id"]
    other_card = fixture["card_ids"][0]
    try:
        columns = {
            column["name"]: column["id"]
            for column in board.board_snapshot(board_id)["columns"]
        }
        created = board.create_card(
            board_id, columns["To-Do"], TARGET_TITLE, TARGET_DESCRIPTION
        )
        target_card = str(created["id"])
        board.post_user_comment(target_card, TARGET_COMMENT)
        incoming = tmp / "incoming.txt"
        incoming.write_bytes(TARGET_ATTACHMENT_BYTES)
        attachment = board.upload_attachment(
            target_card, incoming, name=TARGET_ATTACHMENT_NAME
        )
        if attachment is None:
            raise SetupError("could not seed the target attachment")
        target_attachment = str(attachment.id)
    finally:
        board.close()

    source_db = tmp / "fixture" / "board.sqlite3"
    conn = sqlite3.connect(str(source_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, card_id, name FROM attachments"
        ).fetchall()
    finally:
        conn.close()
    fixture_attachment = next(
        (
            str(row["id"])
            for row in rows
            if str(row["card_id"]) == other_card
            and str(row["name"]) == "note.txt"
        ),
        None,
    )
    if fixture_attachment is None:
        raise SetupError("fixture note attachment missing")

    sides: dict[str, Side] = {}
    for name in ("python", "rust"):
        side = Side(name, tmp / name)
        write_parity.clone_db(source_db, side.db)
        mirror_attachments(source_db, side.db, side.attachments)
        seed_artifacts(side, target_card, other_card)
        sides[name] = side
    info = build_info(
        target_card, other_card, target_attachment, fixture_attachment
    )
    return sides, info


# --- snapshots, masking and diffs --------------------------------------------


def mask_root(value, root: Path | str):
    """Replace a side's absolute root in every string value with ``<root>``."""
    roots = {str(root), str(Path(root).resolve())}
    ordered = sorted(roots, key=len, reverse=True)
    if isinstance(value, dict):
        return {key: mask_root(item, root) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_root(item, root) for item in value]
    if isinstance(value, str):
        for raw in ordered:
            value = value.replace(raw, ROOT_MASK)
        return value
    return value


def normalize_rows(rows: list[dict], root: Path | str) -> list[dict]:
    return [mask_root(row, root) for row in rows]


def read_tables(db: Path, root: Path | str) -> dict[str, tuple[int, list[dict]]]:
    """Every non-internal SQLite table as ``(count, normalized rows)``."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        names = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master"
                " WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                " ORDER BY name"
            ).fetchall()
        ]
        tables: dict[str, tuple[int, list[dict]]] = {}
        for name in names:
            rows = [
                dict(row)
                for row in conn.execute(
                    f'SELECT * FROM "{name}" ORDER BY rowid'
                ).fetchall()
            ]
            normalized = normalize_rows(rows, root)
            tables[name] = (len(normalized), normalized)
    finally:
        conn.close()
    return tables


def scan_tree(root: Path) -> list[dict]:
    """Full relative tree: directories, files (mode, size, sha256), links."""
    root = Path(root)
    if not root.is_dir():
        return []
    rows: list[dict] = []
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        st = path.lstat()
        mode = oct(st.st_mode & 0o777)
        if path.is_symlink():
            rows.append(
                {
                    "path": rel,
                    "kind": "link",
                    "mode": mode,
                    "target": os.readlink(path),
                }
            )
        elif path.is_dir():
            rows.append({"path": rel, "kind": "dir", "mode": mode})
        else:
            rows.append(
                {
                    "path": rel,
                    "kind": "file",
                    "mode": mode,
                    "size": st.st_size,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
            )
    return sorted(rows, key=lambda row: row["path"])


def snapshot_side(side: Side) -> dict:
    """One backend's whole SQLite contents plus its three artifact trees."""
    return {
        "tables": read_tables(side.db, side.root),
        "state_tree": scan_tree(side.state),
        "tasks_tree": scan_tree(side.tasks),
        "attachments_tree": scan_tree(side.attachments),
    }


def diff_table_snapshots(left: dict, right: dict) -> list[str]:
    diffs: list[str] = []
    for name in sorted(set(left) | set(right)):
        if name not in left:
            diffs.append(f"table {name}: missing on left")
            continue
        if name not in right:
            diffs.append(f"table {name}: missing on right")
            continue
        diffs.extend(
            f"table {name}: {line}"
            for line in write_parity.diff_state(name, left[name], right[name])
        )
    return diffs


def diff_tree_snapshot(name: str, left: dict, right: dict) -> list[str]:
    if left[name] == right[name]:
        return []
    return [
        f"{name}: {line}"
        for line in check_parity.compare(left[name], right[name])
    ]


def diff_snapshots(left: dict, right: dict) -> list[str]:
    diffs = diff_table_snapshots(left["tables"], right["tables"])
    for name in TREE_NAMES:
        diffs.extend(diff_tree_snapshot(name, left, right))
    return diffs


# --- post-delete invariants --------------------------------------------------


def _target_state_path(path: str, info: dict) -> bool:
    target = info["target_card"]
    if path.startswith("reports/"):
        name = path[len("reports/") :]
        if name == f"{target}.prs.json":
            return True
        if name.startswith(f"{target}_") and name.endswith(".json"):
            return True
    if path == f"verification/{target}.json":
        return True
    slug = info["target_slug"]
    return path == f"runs/{slug}" or path.startswith(f"runs/{slug}/")


def _target_task_path(path: str, info: dict) -> bool:
    for name in info["target_task_dirs"]:
        if path == name or path.startswith(name + "/"):
            return True
    return False


def expected_final_tables(
    initial_tables: dict[str, tuple[int, list[dict]]], info: dict
) -> dict[str, tuple[int, list[dict]]]:
    target = info["target_card"]
    expected: dict[str, tuple[int, list[dict]]] = {}
    for name, (_count, rows) in initial_tables.items():
        if name == "cards":
            kept = [row for row in rows if row.get("id") != target]
        elif name in ("comments", "attachments", "card_labels", "checklists"):
            kept = [row for row in rows if row.get("card_id") != target]
        elif name == "card_links":
            kept = [
                row
                for row in rows
                if row.get("blocker_id") != target
                and row.get("blocked_id") != target
            ]
        else:
            kept = list(rows)
        expected[name] = (len(kept), kept)
    return expected


def expected_final_tree(
    initial_rows: list[dict], tree_name: str, info: dict
) -> list[dict]:
    if tree_name == "state_tree":
        return [
            row
            for row in initial_rows
            if not _target_state_path(row["path"], info)
        ]
    if tree_name == "tasks_tree":
        return [
            row
            for row in initial_rows
            if not _target_task_path(row["path"], info)
        ]
    target = info["target_attachment"]
    target_rel = f"{target[:2]}/{target}"
    rows = [row for row in initial_rows if row["path"] != target_rel]
    parent = target_rel.split("/", 1)[0]
    if any(row["path"] == parent for row in rows) and not any(
        row["path"].startswith(parent + "/") for row in rows
    ):
        rows = [row for row in rows if row["path"] != parent]
    return rows


def verify_prompt_store(side: Side, info: dict, *, label: str = "python") -> list[str]:
    path = side.state / "prompt-overrides.json"
    if not path.is_file():
        return [f"{label} prompt-overrides.json missing"]
    diffs: list[str] = []
    mode = oct(path.stat().st_mode & 0o777)
    if mode != "0o600":
        diffs.append(
            f"{label} prompt-overrides.json mode {mode} != 0o600"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        diffs.append(f"{label} prompt-overrides.json unreadable: {exc}")
        return diffs
    expected = info["prompt_store_expected"]
    if data != expected:
        diffs.extend(
            f"{label} prompt-overrides.json: {line}"
            for line in check_parity.compare(expected, data)[:20]
        )
    return diffs


def verify_final_snapshot(
    side_name: str,
    initial: dict,
    final: dict,
    info: dict,
) -> list[str]:
    """Exact post-delete contract: target gone, everything else untouched."""
    diffs = [
        f"{side_name}: {line}"
        for line in diff_table_snapshots(
            expected_final_tables(initial["tables"], info), final["tables"]
        )
    ]
    for tree_name in TREE_NAMES:
        initial_rows = initial[tree_name]
        expected_rows = expected_final_tree(initial_rows, tree_name, info)
        final_by_path = {
            row["path"]: row for row in final[tree_name]
        }
        expected_paths = {row["path"] for row in expected_rows}
        final_paths = set(final_by_path)
        for path in sorted(expected_paths - final_paths):
            diffs.append(f"{side_name} {tree_name}: missing {path}")
        for path in sorted(final_paths - expected_paths):
            diffs.append(f"{side_name} {tree_name}: unexpected {path}")
        for row in expected_rows:
            path = row["path"]
            if tree_name == "state_tree" and path == "prompt-overrides.json":
                continue
            actual = final_by_path.get(path)
            if actual is not None and actual != row:
                diffs.append(
                    f"{side_name} {tree_name}: {path} changed: {row!r} -> {actual!r}"
                )
    return diffs


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over one side's DB and artifact roots."""

    def __init__(self, side: Side):
        self.side = side
        self.board: BuiltinBoard | None = None
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.saved_env: dict[str, str | None] = {}
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.board = BuiltinBoard(
            self.side.db,
            self.side.attachments,
            public_url=capture_goldens.PUBLIC_URL,
            trigger_label=capture_goldens.TRIGGER_LABEL,
        )
        self.saved = {
            name: getattr(runtime, name) for name in RUNTIME_GLOBALS
        }
        self.saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        runtime.BOARD = self.board
        runtime.AGENT = types.SimpleNamespace(name="opencode")
        runtime.TRIGGER_LABEL = capture_goldens.TRIGGER_LABEL
        runtime.TASKS_ROOT = self.side.tasks
        runtime.STATE_ROOT = self.side.state
        runtime.LOGS_DIR = self.side.state / "logs"
        runtime.REPORTS_DIR = self.side.state / "reports"
        runtime.VERIFICATION_DIR = self.side.state / "verification"
        runtime.REPOS_ROOT = self.side.root / "repos"
        runtime.EXPLICIT_REPOS = {}
        runtime.MAX_ATTACHMENT_BYTES = write_parity.ATTACHMENT_LIMIT
        os.environ["BELPHEGOR_STATE_ROOT"] = str(self.side.state)
        os.environ["BELPHEGOR_PROMPTS_FILE"] = str(
            self.side.state / "prompt-overrides.json"
        )
        liveness.reset_cache()
        kanban.invalidate()
        self.server = web_server.DisconnectQuietHTTPServer(
            ("127.0.0.1", 0), web_server.Handler
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def __exit__(self, *_exc) -> bool:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.board is not None:
            self.board.close()
        for name, value in self.saved.items():
            setattr(runtime, name, value)
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        liveness.reset_cache()
        kanban.invalidate()
        return False


class RustServer:
    """``belphegord`` on a free port, isolated from host config and home."""

    def __init__(self, env_root: Path, side: Side, verbose: bool = False):
        self.env_root = env_root
        self.side = side
        self.verbose = verbose
        self.proc: subprocess.Popen | None = None
        self.tail: list[str] = []
        self.base_url = ""

    def __enter__(self) -> "RustServer":
        if not check_rust.BINARY.is_file():
            raise SetupError(f"binary missing: {check_rust.BINARY}")
        port = check_rust.free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        env = check_rust.server_env(self.env_root, self.side.db)
        env.update(
            {
                "BELPHEGOR_BOARD_ATTACHMENTS": str(self.side.attachments),
                "BELPHEGOR_STATE_ROOT": str(self.side.state),
                "BELPHEGOR_TASKS_ROOT": str(self.side.tasks),
                "BELPHEGOR_PROMPTS_FILE": str(
                    self.side.state / "prompt-overrides.json"
                ),
            }
        )
        self.proc = subprocess.Popen(
            [
                str(check_rust.BINARY),
                "--bind",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._pump, daemon=True).start()
        if not check_rust.wait_ready(self.base_url, self.proc):
            check_rust.quit_server(self.proc)
            raise SetupError(
                f"belphegord not ready at {self.base_url} within "
                f"{check_rust.READY_TIMEOUT:.0f}s (exit {self.proc.poll()}): "
                + " | ".join(self.tail)
            )
        return self

    def _pump(self) -> None:
        for line in self.proc.stdout or ():
            self.tail.append(line.rstrip())
            if self.verbose:
                print(line, end="", file=sys.stderr)

    def __exit__(self, *_exc) -> bool:
        if self.proc is not None:
            check_rust.quit_server(self.proc)
        return False


# --- runner ------------------------------------------------------------------


def _report(name: str, diffs: list[str], stream=sys.stdout) -> int:
    if not diffs:
        print(f"OK {name}", file=stream)
        return 0
    print(f"DIFF {name}", file=stream)
    for line in diffs:
        print(f"  {line}", file=stream)
    return 1


def _reference_diffs(case: dict, response: dict) -> list[str]:
    diffs: list[str] = []
    if response.get("invalid"):
        diffs.append(f"diff: python body: {response['invalid']}")
    if response["status"] != case["expect"]:
        diffs.append(
            f"python status {response['status']!r} != expected {case['expect']!r}"
        )
    expected_error = case.get("error")
    body = response.get("body")
    if expected_error and (
        not isinstance(body, dict) or body.get("error") != expected_error
    ):
        diffs.append(f"python error != {expected_error!r}")
    verify = case.get("verify")
    if verify is not None:
        diffs.extend(verify(response))
    return diffs


def run_compare(
    python_url: str,
    rust_url: str,
    sides: dict[str, Side],
    info: dict,
    timeout: float = DEFAULT_TIMEOUT,
    stream=sys.stdout,
) -> int:
    """Send every case to both servers and diff rows, trees and invariants."""
    python_side = sides["python"]
    rust_side = sides["rust"]
    python_initial = snapshot_side(python_side)
    rust_initial = snapshot_side(rust_side)
    checks = 0
    failed = 0
    checks += 1
    failed += _report(
        "initial_state",
        diff_snapshots(python_initial, rust_initial),
        stream,
    )
    cases = request_cases(info["target_card"])
    python_final = python_initial
    rust_final = rust_initial
    for case in cases:
        before_python = snapshot_side(python_side)
        before_rust = snapshot_side(rust_side)
        python_response = write_parity.send_request(
            python_url, case, timeout
        )
        rust_response = write_parity.send_request(rust_url, case, timeout)
        diffs = write_parity.diff_case(
            case, python_response, rust_response
        )
        after_python = snapshot_side(python_side)
        after_rust = snapshot_side(rust_side)
        if case.get("no_write"):
            for label, before, after in (
                ("python", before_python, after_python),
                ("rust", before_rust, after_rust),
            ):
                if before != after:
                    diffs.append(
                        f"{label} changed on rejected {case['name']}"
                    )
                    diffs.extend(diff_snapshots(before, after)[:20])
        checks += 1
        failed += _report(case["name"], diffs, stream)
        python_final = after_python
        rust_final = after_rust

    checks += 1
    failed += _report(
        "tables_after_delete",
        diff_table_snapshots(
            python_final["tables"], rust_final["tables"]
        ),
        stream,
    )
    for tree_name in TREE_NAMES:
        checks += 1
        failed += _report(
            f"{tree_name}_after_delete",
            diff_tree_snapshot(tree_name, python_final, rust_final),
            stream,
        )
    checks += 1
    failed += _report(
        "prompt_store",
        verify_prompt_store(python_side, info, label="python")
        + verify_prompt_store(rust_side, info, label="rust"),
        stream,
    )
    checks += 1
    failed += _report(
        "delete_invariants",
        verify_final_snapshot(
            "python", python_initial, python_final, info
        )
        + verify_final_snapshot("rust", rust_initial, rust_final, info),
        stream,
    )
    print(
        f"delete parity: {checks - failed}/{checks} checks OK",
        file=stream,
    )
    return 1 if failed else 0


def run_python_only(
    python_url: str,
    side: Side,
    info: dict,
    timeout: float = DEFAULT_TIMEOUT,
    stream=sys.stdout,
) -> int:
    """Pin every Python status and the same artifact invariants without Rust."""
    initial = snapshot_side(side)
    checks = 0
    failed = 0
    final = initial
    for case in request_cases(info["target_card"]):
        before = snapshot_side(side)
        response = write_parity.send_request(python_url, case, timeout)
        diffs = _reference_diffs(case, response)
        after = snapshot_side(side)
        if case.get("no_write") and before != after:
            diffs.append(f"python changed on rejected {case['name']}")
            diffs.extend(diff_snapshots(before, after)[:20])
        checks += 1
        failed += _report(case["name"], diffs, stream)
        final = after
    checks += 1
    failed += _report(
        "prompt_store",
        verify_prompt_store(side, info, label="python"),
        stream,
    )
    checks += 1
    failed += _report(
        "delete_invariants",
        verify_final_snapshot("python", initial, final, info),
        stream,
    )
    print(
        f"delete parity: {checks - failed}/{checks} checks OK (python-only)",
        file=stream,
    )
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare POST /api/kanban/delete on the Python handler and "
            "belphegord: response, rows, artifact files and purge invariants."
        )
    )
    parser.add_argument(
        "--no-build",
        action="store_true",
        help="reuse rust/target/debug/belphegord",
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python side and check its invariants",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="stream the server's output"
    )
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "delete_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(
                    f"delete_parity: cargo build failed (exit {code})",
                    file=sys.stderr,
                )
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"delete_parity: binary missing: {check_rust.BINARY}",
                file=sys.stderr,
            )
            return 2

    with tempfile.TemporaryDirectory(
        prefix="belphegor-delete-parity-"
    ) as tmp_name:
        tmp = Path(tmp_name).resolve()
        try:
            sides, info = prepare_case(tmp)
            if args.python_only:
                with PythonServer(sides["python"]) as python:
                    return run_python_only(
                        python.base_url, sides["python"], info
                    )
            with (
                PythonServer(sides["python"]) as python,
                RustServer(
                    tmp / "rust-env", sides["rust"], args.verbose
                ) as rust,
            ):
                return run_compare(
                    python.base_url,
                    rust.base_url,
                    sides,
                    info,
                )
        except SetupError as exc:
            print(f"delete_parity: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
