#!/usr/bin/env python3
"""Parity harness for signed links, report pages/APIs and access/setup routes.

Starts ``belphegord`` over one isolated temp tree (board DB clone, shared state/
reports/repo fixtures/config) and the real Python handler in-process over a
second DB clone, sends the same fixed signed-link/report/access/setup requests
to both, and compares status, the small header subset (`Content-Type`,
`Content-Length`, `Cache-Control` presence and value) and raw body bytes/JSON
key order. Every POST also diffs the normalized SQLite board mutations
(comments, labels, card_labels, cards, attachments).

    python3 tools/parity/signed_reports_parity.py             # build + compare
    python3 tools/parity/signed_reports_parity.py --no-build  # reuse binary
    python3 tools/parity/signed_reports_parity.py --python-only

``--python-only`` starts no Rust server and pins every Python status/body shape
plus mask/secret expectations. Exit codes: 0 clean, 1 any diff, 2 setup failure.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Set the fixed secret before importing runtime/capture helpers.
FIXED_SECRET = "parity-signed-secret-4a"
os.environ["WEBHOOK_SECRET"] = FIXED_SECRET

import capture_goldens  # noqa: E402  (adds ROOT to sys.path)
import check_parity  # noqa: E402
import check_rust  # noqa: E402
import write_parity  # noqa: E402
from belphegor import approvals, intake, kanban, reports, runtime, verification  # noqa: E402
from belphegor.agent_output import PR_URL_RE  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from providers.sqlite import BuiltinBoard  # noqa: E402
from report.store import sign_report, verify_report_sig  # noqa: E402

PUBLIC_URL = "http://parity.example:8787"
TRIGGER_LABEL = "ai"
FIXED_NOW = capture_goldens.FIXED_NOW
DEFAULT_TIMEOUT = 10.0
TMP_MASK = "<tmp>"
CROSS_ORIGIN = "http://evil.example"
HEADER_SUBSET = ("content-type", "content-length", "cache-control")

# Fixture constants (all fixed ids/timestamps, mirroring capture_goldens shape).
DONE_LIST = "1700000000000000100"
SESSION_LABEL = "1700000000000000101"
SESSION_ID = "ses_parity_setup"

REPORT_RICH_CARD = "1700000000000000200"
REPORT_RICH_COMMENT = "1700000000000000201"
REPORT_RICH_PR_COMMENT = "1700000000000000202"
REPORT_SUBMIT_CARD = "1700000000000000203"
REPORT_SUBMIT_COMMENT = "1700000000000000204"
REPORT_PROCEED_CARD = "1700000000000000205"
REPORT_PROCEED_COMMENT = "1700000000000000206"
REPORT_DEFAULTS_CARD = "1700000000000000207"
REPORT_DEFAULTS_COMMENT = "1700000000000000208"
REPORT_FREE_CARD = "1700000000000000209"
REPORT_FREE_COMMENT = "1700000000000000210"
REPORT_DONE_CARD = "1700000000000000211"
REPORT_DONE_COMMENT = "1700000000000000212"
REPORT_AUDIT_CARD = "1700000000000000213"
REPORT_AUDIT_COMMENT = "1700000000000000214"
REPORT_CLOSED_CARD = "1700000000000000215"
REPORT_CLOSED_COMMENT = "1700000000000000216"
REPORT_CLOSED_NEWER = "1700000000000000217"
REPORT_API_CARD = "1700000000000000218"
REPORT_API_COMMENT = "1700000000000000219"
MISSING_COMMENT = "1700000000000000999"

ACCESS_APPROVE_CARD = "1700000000000000300"
ACCESS_APPROVE_COMMENT = "1700000000000000301"
ACCESS_DENY_CARD = "1700000000000000302"
ACCESS_DENY_COMMENT = "1700000000000000303"
ACCESS_STALE_CARD = "1700000000000000304"
ACCESS_STALE_COMMENT = "1700000000000000305"
ACCESS_STALE_NEWER = "1700000000000000306"
ACCESS_EMPTY_CARD = "1700000000000000307"
ACCESS_EMPTY_COMMENT = "1700000000000000308"
ACCESS_API_CARD = "1700000000000000309"
ACCESS_API_COMMENT = "1700000000000000310"
ACCESS_XLANG_CARD = "1700000000000000311"
ACCESS_XLANG_COMMENT = "1700000000000000312"

PROCEED_GET_CARD = "1700000000000000400"
PROCEED_GET_COMMENT = "1700000000000000401"
PROCEED_POST_CARD = "1700000000000000402"
PROCEED_POST_COMMENT = "1700000000000000403"
PROCEED_STALE_CARD = "1700000000000000404"
PROCEED_STALE_COMMENT = "1700000000000000405"
PROCEED_STALE_NEWER = "1700000000000000406"

SETUP_CARD = "1700000000000000500"
SETUP_INTAKE_COMMENT = "1700000000000000501"
SETUP_SESSION_CARD = "1700000000000000502"
WORKDIR_BOARD = "1700000000000000510"
WORKDIR_LIST = "1700000000000000511"
WORKDIR_CARD = "1700000000000000512"

RICH_MARKDOWN = """# Parity Report — ünïcode 日本語 😀

Summary with **bold**, *italic*, `inline <code> & "quotes"`, and a tricky backslash \\\\.

## Checklist
- first item
- second item with [inline link](https://example.com/docs?a=1&b=2)
- third with ![shot](https://example.com/pic.png)

1. ordered one
2. ordered two

| Metric | Value |
| --- | --- |
| bytes | 42 |
| note | <tag> & "quoted" |

Autolink: <https://example.com/auto>

```mermaid
graph TD;
  A-->B;
```

```svg
<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10" fill="#8A5A22"/></svg>
```

```svg
<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(2)</script><rect width="4" height="4"/></svg>
```

```svg
<svg><script>alert(3)</script>
```

Unicode: Ünïcode — 日本語 😀 & <escaped> "double" 'single' \\ slash.
"""

RICH_QUESTIONS = [
    {
        "id": "q1",
        "prompt": "Pick a theme **now**?",
        "multi": False,
        "options": [
            {"label": "Compact", "recommended": True},
            {"label": "Cozy", "recommended": False},
        ],
    },
    {
        "id": "q2",
        "prompt": "Which targets? [multi]",
        "multi": True,
        "options": [
            {"label": "Linux", "recommended": True},
            {"label": "macOS", "recommended": False},
            {"label": "Windows", "recommended": False},
        ],
    },
]

RICH_ATTACHMENTS = [
    {
        "name": "legacy-pic.png",
        "url": "https://legacy.example/attachments/1700000000000000015/download/legacy-pic.png",
        "mime": "image/png",
    },
    {
        "name": "native-note.txt",
        "url": "/api/kanban/attachment?id=1700000000000000015",
        "mime": "text/plain",
    },
    {
        "name": "native-pic.png",
        "url": "/api/kanban/attachment?id=1700000000000000015",
        "is_image": True,
    },
    {
        "name": "external.png",
        "url": "https://cdn.example.com/a.png",
        "mime": "image/png",
    },
    {
        "name": "legacy-no-mime.png",
        "url": "/attachments/1700000000000000015/download/x.png",
    },
]

RUNTIME_GLOBALS = (
    "BOARD",
    "AGENT",
    "TRIGGER_LABEL",
    "TASKS_ROOT",
    "STATE_ROOT",
    "REPORTS_DIR",
    "VERIFICATION_DIR",
    "REPOS_ROOT",
    "EXPLICIT_REPOS",
    "SECRET",
    "ENV",
    "CONFIG_FILE_PATH",
)
PYTHON_ENV_KEYS = {
    "WEBHOOK_SECRET": FIXED_SECRET,
    "BELPHEGOR_PUBLIC_URL": PUBLIC_URL,
    "BELPHEGOR_CONFIG_FILE": "",
    "BELPHEGOR_REPOS_ROOT": "",
    "BELPHEGOR_STATE_ROOT": "",
    "BELPHEGOR_TASKS_ROOT": "",
    "BELPHEGOR_AGENT_PROVIDER": "opencode",
    "BELPHEGOR_TRIGGER_LABEL": TRIGGER_LABEL,
    "BELPHEGOR_REPOS": "",
}


class SetupError(RuntimeError):
    """The harness could not build or start one of the servers (exit 2)."""


# --- fixture -----------------------------------------------------------------


def ts(second: int) -> str:
    return f"2026-01-01T00:00:{second:02d}Z"


def report_payload(task_id: str, comment_id: str, **fields) -> dict:
    payload = {
        "task_id": task_id,
        "comment_id": comment_id,
        "title": f"Report {task_id}",
        "status": "NEEDS_INPUT",
        "mode": "plan",
        "phase": "plan",
        "agent_name": "opencode",
        "model": "openrouter/test-model",
        "git_footer": "branch `feat/parity` · tree abc123",
        "saved_at": ts(30),
        "raw_markdown": "# Report\n\nBody.",
        "attachments": [],
        "questions": [],
        "pr_links": [],
        "followups": [],
        "pr_sync": {"last_checked_at": None, "last_error": None},
    }
    payload.update(fields)
    return payload


def write_report(reports_dir: Path, payload: dict, *, latest: bool = False) -> None:
    reports_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    (reports_dir / f"{payload['task_id']}_{payload['comment_id']}.json").write_text(
        text, encoding="utf-8"
    )
    if latest:
        (reports_dir / f"{payload['task_id']}_latest.json").write_text(
            text, encoding="utf-8"
        )


def build_shared_fixture(root: Path) -> dict:
    """Seed repos/config/state/reports and the two listener-side DB clones."""
    shared = root / "shared"
    repos = shared / "repos"
    for name in ("alpha", "beta"):
        (repos / name / ".git").mkdir(parents=True, exist_ok=True)
    (repos / "workdir" / "subrepo" / ".git").mkdir(parents=True, exist_ok=True)
    custom_repo = shared / "custom-repo"
    (custom_repo / ".git").mkdir(parents=True, exist_ok=True)
    not_a_repo = shared / "not-a-repo"
    not_a_repo.mkdir(parents=True, exist_ok=True)
    config_file = shared / "config.toml"
    config_file.write_text(
        '[tools.gh]\ndescription = "GitHub CLI"\nopens_pr = true\n\n'
        '[tools.deploy]\ndescription = "Deploy tool"\n',
        encoding="utf-8",
    )
    state_root = shared / "state"
    reports_dir = state_root / "reports"
    (state_root / "verification").mkdir(parents=True, exist_ok=True)
    (shared / "tasks").mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    fixture = capture_goldens.build_fixture(root / "fixture")
    fixture["board"].close()
    source_db = root / "fixture" / "board.sqlite3"
    python_db = root / "python" / "board.sqlite3"
    rust_db = root / "rust" / "board.sqlite3"
    write_parity.clone_db(source_db, python_db)
    write_parity.clone_db(source_db, rust_db)
    for db in (python_db, rust_db):
        seed_fixture_rows(db)

    # Reports directory files (identical shared files seen by both sides).
    rich = report_payload(
        REPORT_RICH_CARD,
        REPORT_RICH_COMMENT,
        title="Rich Report — ünïcode \"quoted\"",
        status="NEEDS_INPUT",
        mode="plan",
        agent_name="opencode",
        model="openrouter/test-model",
        raw_markdown=RICH_MARKDOWN,
        attachments=RICH_ATTACHMENTS,
        questions=RICH_QUESTIONS,
        pr_links=[
            {
                "url": "https://github.com/acme/widget/pull/41",
                "repo": "acme/widget",
                "number": 41,
                "state": "merged",
                "title": "Saved PR",
            }
        ],
        followups=["Write docs", {"text": "Trim CI"}],
        pr_sync={"last_checked_at": None, "last_error": None},
        saved_at=ts(30),
    )
    write_report(reports_dir, rich, latest=True)
    write_report(
        reports_dir,
        report_payload(
            REPORT_SUBMIT_CARD,
            REPORT_SUBMIT_COMMENT,
            title="Submit report",
            questions=RICH_QUESTIONS,
            raw_markdown="# Submit report\n\nChoose an option.",
        ),
    )
    write_report(
        reports_dir,
        report_payload(
            REPORT_PROCEED_CARD,
            REPORT_PROCEED_COMMENT,
            title="Proceed report",
            questions=RICH_QUESTIONS,
            raw_markdown="# Proceed report\n\nReady?",
        ),
    )
    write_report(
        reports_dir,
        report_payload(
            REPORT_DEFAULTS_CARD,
            REPORT_DEFAULTS_COMMENT,
            title="Defaults report",
            questions=RICH_QUESTIONS,
            raw_markdown="# Defaults report\n\nPick defaults.",
        ),
    )
    write_report(
        reports_dir,
        report_payload(
            REPORT_FREE_CARD,
            REPORT_FREE_COMMENT,
            title="Free reply report",
            status="NEEDS_INPUT",
            questions=[],
            raw_markdown="# Free reply\n\nNo questions here.",
        ),
    )
    write_report(
        reports_dir,
        report_payload(
            REPORT_DONE_CARD,
            REPORT_DONE_COMMENT,
            title="Done report",
            status="DONE",
            mode="implement",
            questions=[],
            raw_markdown="# Done report\n\n- all checks passed",
        ),
    )
    write_report(
        reports_dir,
        report_payload(
            REPORT_AUDIT_CARD,
            REPORT_AUDIT_COMMENT,
            title="Audit report",
            status="DONE",
            mode="implement",
            questions=[],
            raw_markdown="# Audit target\n\nReady for audit.",
        ),
    )
    write_report(
        reports_dir,
        report_payload(
            REPORT_CLOSED_CARD,
            REPORT_CLOSED_COMMENT,
            title="Closed report",
            questions=[],
            raw_markdown="# Closed report\n\nSuperseded.",
        ),
    )
    write_report(
        reports_dir,
        report_payload(
            REPORT_API_CARD,
            REPORT_API_COMMENT,
            title="API report",
            questions=RICH_QUESTIONS,
            raw_markdown="# API report\n\nAPI action target.",
        ),
    )
    (reports_dir / f"{REPORT_RICH_CARD}.prs.json").write_text(
        json.dumps(
            {
                "version": 1,
                "task_id": REPORT_RICH_CARD,
                "links": [
                    {
                        "url": "https://github.com/acme/widget/pull/42",
                        "repo": "acme/widget",
                        "branch": "fix/parity",
                        "state": "open",
                        "source": "gh",
                        "first_seen_at": "2026-01-01T00:00:03+00:00",
                        "announced": True,
                        "number": 42,
                    },
                    {
                        "url": "https://github.com/acme/widget/pull/41",
                        "repo": "acme/widget",
                        "branch": "main",
                        "state": "closed",
                        "source": "gh",
                        "first_seen_at": "2026-01-01T00:00:01+00:00",
                        "announced": True,
                        "number": 41,
                    },
                ],
                "last_checked_at": "2026-01-01T00:10:00+00:00",
                "last_error": None,
                "updated_at": "2026-01-01T00:10:00+00:00",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return {
        "shared": shared,
        "repos": repos,
        "custom_repo": custom_repo,
        "not_a_repo": not_a_repo,
        "config": config_file,
        "state_root": state_root,
        "reports_dir": reports_dir,
        "tasks_root": shared / "tasks",
        "python_db": python_db,
        "rust_db": rust_db,
        "board_id": fixture["board_id"],
    }


def _insert_card(conn, card_id, board_id, list_id, title, position, description=""):
    conn.execute(
        "INSERT INTO cards (id, board_id, list_id, title, description, position,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (card_id, board_id, list_id, title, description, position, FIXED_NOW, FIXED_NOW),
    )


def _insert_comment(conn, card_id, comment_id, body, second, author_kind="bot"):
    author = "you" if author_kind == "human" else "belphegor"
    conn.execute(
        "INSERT INTO comments (id, card_id, body_text, body_raw, author_kind,"
        " author_username, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (comment_id, card_id, body, body, author_kind, author, ts(second), ts(second)),
    )


def seed_fixture_rows(db: Path) -> None:
    """Add the report/access/proceed/setup cards, comments and Done list."""
    conn = sqlite3.connect(str(db))
    try:
        board_id = "1700000000000000001"
        todo = "1700000000000000002"
        conn.execute(
            "INSERT INTO lists (id, board_id, name, type, position, created_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (DONE_LIST, board_id, "Done", "closed", 196608.0, FIXED_NOW, FIXED_NOW),
        )
        conn.execute(
            "INSERT INTO labels (id, board_id, title, color, position, created_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                SESSION_LABEL,
                board_id,
                f"session:{SESSION_ID}",
                "9e9e9e",
                400000.0,
                FIXED_NOW,
                FIXED_NOW,
            ),
        )

        cards = [
            (REPORT_RICH_CARD, "Report rich card", 70000.0),
            (REPORT_SUBMIT_CARD, "Report submit card", 70001.0),
            (REPORT_PROCEED_CARD, "Report proceed card", 70002.0),
            (REPORT_DEFAULTS_CARD, "Report defaults card", 70003.0),
            (REPORT_FREE_CARD, "Report free card", 70004.0),
            (REPORT_DONE_CARD, "Report done card", 70005.0),
            (REPORT_AUDIT_CARD, "Report audit card", 70006.0),
            (REPORT_CLOSED_CARD, "Report closed card", 70007.0),
            (REPORT_API_CARD, "Report api card", 70008.0),
            (ACCESS_APPROVE_CARD, "Access approve card", 70010.0),
            (ACCESS_DENY_CARD, "Access deny card", 70011.0),
            (ACCESS_STALE_CARD, "Access stale card", 70012.0),
            (ACCESS_EMPTY_CARD, "Access empty card", 70013.0),
            (ACCESS_API_CARD, "Access api card", 70014.0),
            (ACCESS_XLANG_CARD, "Access xlang card", 70015.0),
            (PROCEED_GET_CARD, "Proceed get card", 70020.0),
            (PROCEED_POST_CARD, "Proceed post card", 70021.0),
            (PROCEED_STALE_CARD, "Proceed stale card", 70022.0),
            (SETUP_CARD, "Setup target card", 70030.0),
            (SETUP_SESSION_CARD, "Session setup card", 70031.0),
        ]
        for card_id, title, position in cards:
            _insert_card(conn, card_id, board_id, todo, title, position)
        conn.execute(
            "INSERT INTO card_labels (card_id, label_id, created_at) VALUES (?, ?, ?)",
            (SETUP_SESSION_CARD, SESSION_LABEL, FIXED_NOW),
        )

        # Workdir board: board name matches repos/workdir (a multi-repo workdir),
        # and the card title guesses `alpha` for the /setup default option.
        conn.execute(
            "INSERT INTO boards (id, name, position, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (WORKDIR_BOARD, "workdir", 131072.0, FIXED_NOW, FIXED_NOW),
        )
        conn.execute(
            "INSERT INTO lists (id, board_id, name, type, position, created_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (WORKDIR_LIST, WORKDIR_BOARD, "To-Do", "active", 65536.0, FIXED_NOW, FIXED_NOW),
        )
        _insert_card(
            conn, WORKDIR_CARD, WORKDIR_BOARD, WORKDIR_LIST, "Update alpha docs", 65536.0
        )

        _insert_comment(
            conn,
            REPORT_RICH_CARD,
            REPORT_RICH_COMMENT,
            "Report ready.\n\n---\n### 🔐 Access requested: `gh`, `deploy`\n\n"
            "_Why:_ Need to push the branch.",
            1,
        )
        _insert_comment(
            conn,
            REPORT_RICH_CARD,
            REPORT_RICH_PR_COMMENT,
            "🔗 Pull request: https://github.com/acme/widget/pull/42",
            2,
        )
        _insert_comment(
            conn, REPORT_SUBMIT_CARD, REPORT_SUBMIT_COMMENT, "Submit report ready.", 1
        )
        _insert_comment(
            conn, REPORT_PROCEED_CARD, REPORT_PROCEED_COMMENT, "Proceed report ready.", 1
        )
        _insert_comment(
            conn,
            REPORT_DEFAULTS_CARD,
            REPORT_DEFAULTS_COMMENT,
            "Defaults report ready.",
            1,
        )
        _insert_comment(
            conn, REPORT_FREE_CARD, REPORT_FREE_COMMENT, "Free reply report ready.", 1
        )
        _insert_comment(
            conn,
            REPORT_DONE_CARD,
            REPORT_DONE_COMMENT,
            "All done.\nSTATUS: DONE",
            1,
        )
        _insert_comment(
            conn,
            REPORT_AUDIT_CARD,
            REPORT_AUDIT_COMMENT,
            "Audit report ready.\nSTATUS: DONE",
            1,
        )
        _insert_comment(
            conn,
            REPORT_CLOSED_CARD,
            REPORT_CLOSED_COMMENT,
            "Superseded report.",
            1,
        )
        _insert_comment(
            conn,
            REPORT_CLOSED_CARD,
            REPORT_CLOSED_NEWER,
            "Please redo this.",
            2,
            author_kind="human",
        )
        _insert_comment(
            conn, REPORT_API_CARD, REPORT_API_COMMENT, "API report ready.", 1
        )

        _insert_comment(
            conn,
            ACCESS_APPROVE_CARD,
            ACCESS_APPROVE_COMMENT,
            "### 🔐 Access requested: `gh`, `deploy`\n\n_Why:_ Need repo access.",
            1,
        )
        _insert_comment(
            conn,
            ACCESS_DENY_CARD,
            ACCESS_DENY_COMMENT,
            "### 🔐 Access requested: `gh`\n\n_Why:_ Need repo read.",
            1,
        )
        _insert_comment(
            conn,
            ACCESS_STALE_CARD,
            ACCESS_STALE_COMMENT,
            "### 🔐 Access requested: `gh`\n\n_Why:_ Need repo read.",
            1,
        )
        _insert_comment(
            conn,
            ACCESS_STALE_CARD,
            ACCESS_STALE_NEWER,
            "approve gh",
            2,
            author_kind="human",
        )
        _insert_comment(
            conn,
            ACCESS_EMPTY_CARD,
            ACCESS_EMPTY_COMMENT,
            "### 🔐 Access requested: `unknown-tool`\n\n_Why:_ Nothing valid.",
            1,
        )
        _insert_comment(
            conn,
            ACCESS_API_CARD,
            ACCESS_API_COMMENT,
            "### 🔐 Access requested: `gh`\n\n_Why:_ API approval target.",
            1,
        )
        _insert_comment(
            conn,
            ACCESS_XLANG_CARD,
            ACCESS_XLANG_COMMENT,
            "### 🔐 Access requested: `gh`\n\n_Why:_ Cross-language accept.",
            1,
        )

        _insert_comment(
            conn, PROCEED_GET_CARD, PROCEED_GET_COMMENT, "Plan ready.", 1
        )
        _insert_comment(
            conn, PROCEED_POST_CARD, PROCEED_POST_COMMENT, "Plan ready.", 1
        )
        _insert_comment(
            conn, PROCEED_STALE_CARD, PROCEED_STALE_COMMENT, "Old plan.", 1
        )
        _insert_comment(
            conn,
            PROCEED_STALE_CARD,
            PROCEED_STALE_NEWER,
            "Later plan.",
            2,
            author_kind="human",
        )
        _insert_comment(
            conn,
            SETUP_CARD,
            SETUP_INTAKE_COMMENT,
            "### ⚙️ Configure this run\n\nPick a target.",
            1,
        )
        conn.commit()
    finally:
        conn.close()


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over the Python DB clone."""

    def __init__(
        self,
        db: Path,
        shared: dict,
        root: Path,
    ):
        self.db = db
        self.shared = shared
        self.root = root
        self.board: BuiltinBoard | None = None
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.saved_approval_base = ""
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.board = BuiltinBoard(
            self.db,
            self.db.parent / "attachments",
            public_url=PUBLIC_URL,
            trigger_label=TRIGGER_LABEL,
        )
        self.saved = {name: getattr(runtime, name) for name in RUNTIME_GLOBALS}
        self.saved_approval_base = approvals.APPROVAL_BASE
        env = dict(runtime.ENV)
        env.update(PYTHON_ENV_KEYS)
        env["BELPHEGOR_CONFIG_FILE"] = str(self.shared["config"])
        env["BELPHEGOR_REPOS_ROOT"] = str(self.shared["repos"])
        env["BELPHEGOR_STATE_ROOT"] = str(self.shared["state_root"])
        env["BELPHEGOR_TASKS_ROOT"] = str(self.shared["tasks_root"])
        runtime.BOARD = self.board
        runtime.AGENT = types.SimpleNamespace(name="opencode")
        runtime.TRIGGER_LABEL = TRIGGER_LABEL
        runtime.TASKS_ROOT = self.shared["tasks_root"]
        runtime.STATE_ROOT = self.shared["state_root"]
        runtime.REPORTS_DIR = self.shared["reports_dir"]
        runtime.VERIFICATION_DIR = self.shared["state_root"] / "verification"
        runtime.REPOS_ROOT = self.shared["repos"]
        runtime.EXPLICIT_REPOS = {}
        runtime.SECRET = FIXED_SECRET
        runtime.ENV = env
        runtime.CONFIG_FILE_PATH = self.shared["config"]
        approvals.APPROVAL_BASE = PUBLIC_URL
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
        approvals.APPROVAL_BASE = self.saved_approval_base
        kanban.invalidate()
        return False


class RustServer:
    """``belphegord`` on a free port over the Rust DB clone and shared files."""

    def __init__(self, root: Path, db: Path, shared: dict, verbose: bool = False):
        self.root = root
        self.db = db
        self.shared = shared
        self.verbose = verbose
        self.proc: subprocess.Popen | None = None
        self.tail: collections.deque[str] = collections.deque(maxlen=check_rust.LOG_TAIL)
        self.base_url = ""

    def __enter__(self) -> "RustServer":
        if not check_rust.BINARY.is_file():
            raise SetupError(f"binary missing: {check_rust.BINARY}")
        port = check_rust.free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        env = check_rust.server_env(self.root, self.db)
        env.update(
            {
                "WEBHOOK_SECRET": FIXED_SECRET,
                "BELPHEGOR_PUBLIC_URL": PUBLIC_URL,
                "BELPHEGOR_APPROVAL_BASE": PUBLIC_URL,
                "BELPHEGOR_CONFIG_FILE": str(self.shared["config"]),
                "BELPHEGOR_REPOS_ROOT": str(self.shared["repos"]),
                "BELPHEGOR_STATE_ROOT": str(self.shared["state_root"]),
                "BELPHEGOR_TASKS_ROOT": str(self.shared["tasks_root"]),
                "BELPHEGOR_BOARD_ATTACHMENTS": str(self.root / "attachments"),
                "BELPHEGOR_AGENT_PROVIDER": "opencode",
                "BELPHEGOR_TRIGGER_LABEL": TRIGGER_LABEL,
            }
        )
        self.proc = subprocess.Popen(
            [str(check_rust.BINARY), "--bind", "127.0.0.1", "--port", str(port)],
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


# --- HTTP and comparison ------------------------------------------------------


def request(
    base_url: str,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    url = base_url.rstrip("/") + path
    req_headers = {"Accept": "text/html,application/json"}
    if headers:
        req_headers.update(headers)
    if body is None and method == "GET":
        data = None
    else:
        data = body or b""
    req = urllib.request.Request(
        url, data=data, method=method, headers=req_headers
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status, raw, resp_headers = response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        status, raw, resp_headers = exc.code, exc.read(), exc.headers
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "headers": {}, "body": b"", "error": str(exc)}
    return {
        "status": status,
        "headers": {name.lower(): value for name, value in resp_headers.items()},
        "body": raw,
        "error": None,
    }


def mask_response(response: dict, root: str) -> dict:
    raw = str(root)
    return {
        "status": response["status"],
        "headers": {
            name: value.replace(raw, TMP_MASK)
            for name, value in response["headers"].items()
            if name in HEADER_SUBSET
        },
        "body": response["body"].replace(raw.encode(), TMP_MASK.encode()),
        "error": None
        if response["error"] is None
        else response["error"].replace(raw, TMP_MASK),
    }


def body_first_diff(left: bytes, right: bytes) -> list[str]:
    if left == right:
        return []
    index = next(
        (
            i
            for i, (a, b) in enumerate(zip(left, right))
            if a != b
        ),
        min(len(left), len(right)),
    )
    return [
        f"body {len(left)} != {len(right)} bytes, first diff at {index}: "
        f"{left[index:index + 120]!r} != {right[index:index + 120]!r}"
    ]


def diff_answers(python: dict, rust: dict, root: str) -> list[str]:
    diffs: list[str] = []
    for side, response in (("python", python), ("rust", rust)):
        if response["error"]:
            diffs.append(f"{side}: {response['error']}")
    if diffs:
        return diffs
    left, right = mask_response(python, root), mask_response(rust, root)
    if left["status"] != right["status"]:
        diffs.append(f"status: {left['status']!r} != {right['status']!r}")
    for name in HEADER_SUBSET:
        a, b = left["headers"].get(name), right["headers"].get(name)
        if a != b:
            diffs.append(f"header {name}: {a!r} != {b!r}")
    diffs.extend(body_first_diff(left["body"], right["body"]))
    return diffs


def secret_leaks(response: dict, secret: str) -> list[str]:
    needle = secret.encode()
    leaks = []
    if needle in response["body"]:
        leaks.append("response body contains WEBHOOK_SECRET")
    for name, value in response["headers"].items():
        if secret in value:
            leaks.append(f"response header {name} contains WEBHOOK_SECRET")
    return leaks


# --- fixture state snapshots --------------------------------------------------


def _mask_ts(value):
    if isinstance(value, str) and re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$",
        value,
    ):
        return check_parity.TIMESTAMP_MASK
    return value


def snapshot_board(db: Path) -> dict:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        cards = [
            {
                "id": row["id"],
                "board_id": row["board_id"],
                "list_id": row["list_id"],
                "title": row["title"],
                "description": row["description"],
                "position": row["position"],
                "updated_at": check_parity.TIMESTAMP_MASK,
            }
            for row in conn.execute(
                "SELECT id, board_id, list_id, title, description, position, updated_at"
                " FROM cards ORDER BY id"
            )
        ]
        comments = [
            {
                "seq": row["seq"],
                "id": check_parity.ID_MASK,
                "card_id": row["card_id"],
                "body_text": row["body_text"],
                "body_raw": row["body_raw"],
                "author_kind": row["author_kind"],
                "author_username": row["author_username"],
                "created_at": check_parity.TIMESTAMP_MASK,
                "updated_at": check_parity.TIMESTAMP_MASK,
            }
            for row in conn.execute(
                "SELECT seq, id, card_id, body_text, body_raw, author_kind,"
                " author_username, created_at, updated_at FROM comments ORDER BY seq"
            )
        ]
        labels = [
            {
                "id": check_parity.ID_MASK,
                "board_id": row["board_id"],
                "title": row["title"],
                "color": row["color"],
                "position": row["position"],
                "created_at": check_parity.TIMESTAMP_MASK,
                "updated_at": check_parity.TIMESTAMP_MASK,
            }
            for row in conn.execute(
                "SELECT id, board_id, title, color, position, created_at, updated_at"
                " FROM labels ORDER BY board_id, title"
            )
        ]
        card_labels = [
            {
                "card_id": row["card_id"],
                "label_title": row["label_title"],
                "created_at": check_parity.TIMESTAMP_MASK,
            }
            for row in conn.execute(
                "SELECT cl.card_id, l.title AS label_title, cl.created_at"
                " FROM card_labels cl JOIN labels l ON l.id = cl.label_id"
                " ORDER BY cl.card_id, l.title"
            )
        ]
        attachments = [
            {
                "id": row["id"],
                "card_id": row["card_id"],
                "name": row["name"],
                "kind": row["kind"],
                "url": row["url"],
                "mime_type": row["mime_type"],
                "size_bytes": row["size_bytes"],
                "created_at": _mask_ts(row["created_at"]),
            }
            for row in conn.execute(
                "SELECT id, card_id, name, kind, url, mime_type, size_bytes,"
                " created_at FROM attachments ORDER BY id"
            )
        ]
    finally:
        conn.close()
    return {
        "cards": cards,
        "comments": comments,
        "labels": labels,
        "card_labels": card_labels,
        "attachments": attachments,
    }


def diff_snapshots(python: dict, rust: dict) -> list[str]:
    diffs: list[str] = []
    for name in python:
        if python[name] != rust.get(name):
            diffs.append(f"board {name}: mutation mismatch")
            diffs.extend(
                "  " + line
                for line in check_parity.compare(python[name], rust.get(name))
            )
    return diffs


# --- cases --------------------------------------------------------------------


def url_to_path(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def qs_edit(path: str, updates: dict[str, str | None]) -> str:
    parts = urllib.parse.urlsplit(path)
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    out: list[tuple[str, str]] = []
    for key, value in pairs:
        if key in updates:
            if updates[key] is not None:
                out.append((key, str(updates[key])))
        else:
            out.append((key, value))
    for key, value in updates.items():
        if value is not None and not any(k == key for k, _ in out):
            out.append((key, str(value)))
    query = urllib.parse.urlencode(out)
    return parts.path + (f"?{query}" if query else "")


def form_body(pairs: list[tuple[str, str]] | dict[str, str]) -> bytes:
    return urllib.parse.urlencode(pairs).encode("utf-8")


def json_body(payload: dict) -> bytes:
    return json.dumps(payload).encode("utf-8")


def make_cases(fixture: dict) -> list[dict]:
    """Build the ordered fixed cases using Python's own link generators."""
    custom = fixture["custom_repo"]
    not_repo = fixture["not_a_repo"]
    cases: list[dict] = []

    def add(
        name: str,
        method: str,
        path: str,
        *,
        expect: int,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        no_write: bool = False,
        contains: tuple[str, ...] = (),
        json_keys: tuple[str, ...] | None = None,
        verify=None,
    ) -> None:
        cases.append(
            {
                "name": name,
                "method": method,
                "path": path,
                "body": body,
                "headers": headers,
                "expect": expect,
                "no_write": no_write,
                "contains": contains,
                "json_keys": json_keys,
                "verify": verify,
            }
        )

    report_rich = url_to_path(
        reports.report_url(REPORT_RICH_CARD, REPORT_RICH_COMMENT)
    )
    report_submit = url_to_path(
        reports.report_url(REPORT_SUBMIT_CARD, REPORT_SUBMIT_COMMENT)
    )
    report_proceed = url_to_path(
        reports.report_url(REPORT_PROCEED_CARD, REPORT_PROCEED_COMMENT)
    )
    report_defaults = url_to_path(
        reports.report_url(REPORT_DEFAULTS_CARD, REPORT_DEFAULTS_COMMENT)
    )
    report_free = url_to_path(
        reports.report_url(REPORT_FREE_CARD, REPORT_FREE_COMMENT)
    )
    report_done = url_to_path(
        reports.report_url(REPORT_DONE_CARD, REPORT_DONE_COMMENT)
    )
    report_audit = url_to_path(
        reports.report_url(REPORT_AUDIT_CARD, REPORT_AUDIT_COMMENT)
    )
    report_closed = url_to_path(
        reports.report_url(REPORT_CLOSED_CARD, REPORT_CLOSED_COMMENT)
    )
    report_missing = url_to_path(
        reports.report_url(REPORT_RICH_CARD, MISSING_COMMENT)
    )

    def access_link(task, comment, action, items):
        return url_to_path(approvals.access_link(task, comment, action, items))

    access_approve_get = access_link(
        ACCESS_APPROVE_CARD, ACCESS_APPROVE_COMMENT, "approve", ["gh", "deploy"]
    )
    access_deny_get = access_link(
        ACCESS_DENY_CARD, ACCESS_DENY_COMMENT, "deny", ["gh"]
    )
    access_stale = access_link(
        ACCESS_STALE_CARD, ACCESS_STALE_COMMENT, "approve", ["gh"]
    )
    access_empty = access_link(
        ACCESS_EMPTY_CARD, ACCESS_EMPTY_COMMENT, "approve", []
    )
    access_not_requested = access_link(
        ACCESS_APPROVE_CARD, ACCESS_APPROVE_COMMENT, "approve", ["other"]
    )
    access_bad_action = access_link(
        ACCESS_APPROVE_CARD, ACCESS_APPROVE_COMMENT, "frobnicate", ["gh"]
    )

    def proceed_path(task, comment):
        query = urllib.parse.urlencode(
            {
                "t": task,
                "c": comment,
                "s": approvals.sign_proceed(task, comment),
            }
        )
        return f"/proceed?{query}"

    proceed_get = proceed_path(PROCEED_GET_CARD, PROCEED_GET_COMMENT)
    proceed_post = proceed_path(PROCEED_POST_CARD, PROCEED_POST_COMMENT)
    proceed_stale = proceed_path(PROCEED_STALE_CARD, PROCEED_STALE_COMMENT)

    def setup_path(task):
        return url_to_path(intake.setup_link(task))

    setup_main = setup_path(SETUP_CARD)
    setup_session = setup_path(SETUP_SESSION_CARD)
    setup_workdir = setup_path(WORKDIR_CARD)

    # ---- /access -------------------------------------------------------------
    add("access_get_malformed", "GET", "/access?t=x", expect=400, contains=("malformed",))
    add(
        "access_post_malformed",
        "POST",
        "/access?t=x",
        expect=400,
        body=b"",
        contains=("malformed",),
        no_write=True,
    )
    add(
        "access_get_bad_sig",
        "GET",
        qs_edit(access_approve_get, {"s": "deadbeef"}),
        expect=403,
        contains=("signature",),
    )
    add(
        "access_post_bad_sig",
        "POST",
        qs_edit(access_approve_get, {"s": "deadbeef"}),
        expect=403,
        body=b"",
        no_write=True,
    )
    add(
        "access_get_bad_action",
        "GET",
        access_bad_action,
        expect=403,
        contains=("signature",),
    )
    add(
        "access_get_stale",
        "GET",
        access_stale,
        expect=409,
        contains=("Already answered",),
    )
    add(
        "access_post_stale",
        "POST",
        access_stale,
        expect=409,
        body=b"",
        no_write=True,
    )
    add(
        "access_post_no_items",
        "POST",
        access_empty,
        expect=400,
        body=b"",
        contains=("No access items were requested.",),
        no_write=True,
    )
    add(
        "access_post_not_requested",
        "POST",
        access_not_requested,
        expect=400,
        body=b"",
        contains=("These items were not part of the request: other.",),
        no_write=True,
    )
    add(
        "access_get_confirm",
        "GET",
        access_approve_get,
        expect=200,
        contains=("Grant access for task #", "opencode"),
    )
    add(
        "access_post_approve",
        "POST",
        access_approve_get,
        expect=200,
        body=b"",
        contains=("Approved: gh, deploy",),
    )
    add(
        "access_get_answered",
        "GET",
        access_approve_get,
        expect=409,
        contains=("Already answered",),
    )
    add(
        "access_get_deny_confirm",
        "GET",
        access_deny_get,
        expect=200,
        contains=("Deny access for task #",),
    )
    add(
        "access_post_deny",
        "POST",
        access_deny_get,
        expect=200,
        body=b"",
        contains=("Denied: gh",),
    )

    # ---- /proceed ------------------------------------------------------------
    add("proceed_get_malformed", "GET", "/proceed?t=x", expect=400, contains=("malformed",))
    add(
        "proceed_post_malformed",
        "POST",
        "/proceed?t=x",
        expect=400,
        body=b"",
        contains=("malformed",),
        no_write=True,
    )
    add(
        "proceed_get_bad_sig",
        "GET",
        qs_edit(proceed_get, {"s": "deadbeef"}),
        expect=403,
        contains=("signature",),
    )
    add(
        "proceed_post_bad_sig",
        "POST",
        qs_edit(proceed_get, {"s": "deadbeef"}),
        expect=403,
        body=b"",
        no_write=True,
    )
    add("proceed_get_stale", "GET", proceed_stale, expect=409, contains=("Already answered",))
    add(
        "proceed_post_stale",
        "POST",
        proceed_stale,
        expect=409,
        body=b"",
        no_write=True,
    )
    add(
        "proceed_get_confirm",
        "GET",
        proceed_get,
        expect=200,
        contains=("Implement task #", "opencode"),
    )
    add(
        "proceed_post",
        "POST",
        proceed_post,
        expect=200,
        body=b"",
        contains=("Starting implementation",),
    )

    # ---- /setup --------------------------------------------------------------
    add(
        "setup_get_bad_sig",
        "GET",
        qs_edit(setup_main, {"s": "deadbeef"}),
        expect=403,
        contains=("signature",),
    )
    add(
        "setup_get_missing_sig",
        "GET",
        qs_edit(setup_main, {"s": None}),
        expect=403,
        contains=("signature",),
    )
    add(
        "setup_post_bad_sig",
        "POST",
        qs_edit(setup_main, {"s": "deadbeef"}),
        expect=403,
        body=b"",
        no_write=True,
    )
    add(
        "setup_get_active_session",
        "GET",
        setup_session,
        expect=409,
        contains=("already has an active session",),
    )
    add(
        "setup_post_active_session",
        "POST",
        setup_session,
        expect=409,
        body=form_body({"repo": "alpha"}),
        no_write=True,
    )
    add(
        "setup_get_form",
        "GET",
        setup_main,
        expect=200,
        contains=(
            "None — board default target",
            "alpha (",
            "beta (",
            "custom_path",
            "Save &amp; Start Opencode",
        ),
    )
    add(
        "setup_get_workdir_form",
        "GET",
        setup_workdir,
        expect=200,
        contains=('value="alpha" selected', "workdir"),
    )
    add(
        "setup_post_unknown_repo",
        "POST",
        setup_main,
        expect=400,
        body=form_body({"repo": "nope"}),
        contains=("Unknown repository: &#x27;nope&#x27;",),
        no_write=True,
    )
    add(
        "setup_post_bad_custom_path",
        "POST",
        setup_main,
        expect=400,
        body=form_body({"custom_path": str(not_repo)}),
        contains=("Custom path is not a git repository",),
        no_write=True,
    )
    add(
        "setup_post_valid_repo",
        "POST",
        setup_main,
        expect=200,
        body=form_body({"repo": "alpha"}),
        contains=("Configured: repo `alpha`",),
    )
    add(
        "setup_post_custom_path",
        "POST",
        setup_main,
        expect=200,
        body=form_body({"custom_path": str(custom)}),
        contains=("Configured: custom repository",),
    )
    add(
        "setup_post_board_default",
        "POST",
        setup_main,
        expect=200,
        body=form_body({"repo": ""}),
        contains=("Configured: board default target",),
    )

    # ---- /report GET/POST ----------------------------------------------------
    add(
        "report_get_malformed",
        "GET",
        "/report?t=1700000000000000200&c=1700000000000000201",
        expect=400,
        contains=("malformed",),
    )
    add(
        "report_post_malformed",
        "POST",
        "/report?t=1700000000000000200&c=1700000000000000201",
        expect=400,
        body=b"",
        contains=("malformed",),
        no_write=True,
    )
    add(
        "report_get_bad_sig",
        "GET",
        qs_edit(report_rich, {"s": "deadbeef"}),
        expect=403,
        contains=("signature",),
    )
    add(
        "report_post_bad_sig",
        "POST",
        qs_edit(report_rich, {"s": "deadbeef"}),
        expect=403,
        body=b"",
        no_write=True,
    )
    add(
        "report_get_missing",
        "GET",
        report_missing,
        expect=404,
        contains=("Report not found",),
    )
    add(
        "report_post_missing",
        "POST",
        report_missing,
        expect=404,
        body=form_body({"action": "submit"}),
        no_write=True,
    )
    add(
        "report_get_closed",
        "GET",
        report_closed,
        expect=200,
        contains=("already been answered or superseded",),
    )
    add(
        "report_post_closed",
        "POST",
        report_closed,
        expect=409,
        body=form_body({"action": "submit"}),
        contains=("already been answered or superseded",),
        no_write=True,
    )
    add(
        "report_get_open_rich",
        "GET",
        report_rich,
        expect=200,
        contains=(
            "Rich Report",
            "Pull requests",
            "Follow-ups",
            "Attachments &amp; Visuals",
            "Recommended",
            "mermaid-wrap",
            "data:image/svg+xml;base64,",
            "Submit Answers Only",
        ),
    )
    add(
        "report_post_submit",
        "POST",
        report_submit,
        expect=200,
        body=form_body(
            [
                ("action", "submit"),
                ("q1", "Compact"),
                ("q2", "Linux"),
                ("q2", "macOS"),
                ("q1_note", "note"),
            ]
        ),
        contains=("Reply posted to the board", "Action status"),
    )
    add(
        "report_post_proceed",
        "POST",
        report_proceed,
        expect=200,
        body=form_body(
            [
                ("action", "proceed"),
                ("q1", "Compact"),
                ("q2", "Linux"),
            ]
        ),
        contains=("Reply posted to the board", "Action status"),
    )
    add(
        "report_post_proceed_defaults",
        "POST",
        report_defaults,
        expect=200,
        body=form_body({"action": "proceed_defaults"}),
        contains=("Reply posted to the board", "Action status"),
    )
    add(
        "report_post_free_reply",
        "POST",
        report_free,
        expect=200,
        body=form_body({"action": "free_reply", "free_reply_text": "looks good"}),
        contains=("Reply posted to the board", "Action status"),
    )
    add(
        "report_post_mark_done",
        "POST",
        report_done,
        expect=200,
        body=form_body({"action": "mark_done"}),
        contains=("Card moved to Done.", "Action status"),
    )
    add(
        "report_post_audit",
        "POST",
        report_audit,
        expect=200,
        body=form_body({"action": "audit"}),
        contains=("Audit requested.", "Action status"),
    )

    # ---- /api/kanban/report --------------------------------------------------
    add(
        "api_report_detail_rich",
        "GET",
        f"/api/kanban/report?card_id={REPORT_RICH_CARD}&comment_id={REPORT_RICH_COMMENT}",
        expect=200,
        json_keys=("report", "url"),
        verify=verify_rich_detail,
    )
    add(
        "api_report_summary_rich",
        "GET",
        f"/api/kanban/report?card_id={REPORT_RICH_CARD}",
        expect=200,
        json_keys=("report",),
        verify=verify_rich_summary,
    )
    add(
        "api_report_detail_missing",
        "GET",
        f"/api/kanban/report?card_id={REPORT_RICH_CARD}&comment_id={MISSING_COMMENT}",
        expect=404,
        json_keys=("error",),
        contains=("report not found",),
    )
    add(
        "api_report_detail_bad_id",
        "GET",
        "/api/kanban/report?card_id=bad%2Fid&comment_id=c1",
        expect=400,
        json_keys=("error",),
        contains=("invalid task_id",),
    )
    add(
        "api_report_submit_200",
        "POST",
        "/api/kanban/report",
        expect=200,
        body=json_body(
            {
                "card_id": REPORT_API_CARD,
                "comment_id": REPORT_API_COMMENT,
                "action": "submit",
                "answers": {"q1": "Compact"},
            }
        ),
        json_keys=("ok", "flash"),
        contains=("Reply posted to the board",),
    )
    add(
        "api_report_closed_409",
        "POST",
        "/api/kanban/report",
        expect=409,
        body=json_body(
            {
                "card_id": REPORT_CLOSED_CARD,
                "comment_id": REPORT_CLOSED_COMMENT,
                "action": "free_reply",
                "reply_text": "x",
            }
        ),
        json_keys=("error",),
        contains=("already been answered or superseded",),
        no_write=True,
    )
    add(
        "api_report_invalid_action_400",
        "POST",
        "/api/kanban/report",
        expect=400,
        body=json_body(
            {
                "card_id": REPORT_RICH_CARD,
                "comment_id": REPORT_RICH_COMMENT,
                "action": "bogus",
            }
        ),
        json_keys=("error",),
        contains=("invalid action",),
        no_write=True,
    )
    add(
        "api_report_missing_card_id_400",
        "POST",
        "/api/kanban/report",
        expect=400,
        body=json_body({}),
        json_keys=("error",),
        contains=("task_id is required",),
        no_write=True,
    )
    add(
        "api_report_cross_origin_403",
        "POST",
        "/api/kanban/report",
        expect=403,
        body=json_body(
            {
                "card_id": REPORT_RICH_CARD,
                "comment_id": REPORT_RICH_COMMENT,
                "action": "submit",
            }
        ),
        headers={"Origin": CROSS_ORIGIN},
        json_keys=("error",),
        contains=("cross-origin writes are not allowed",),
        no_write=True,
    )

    # ---- /api/kanban/access --------------------------------------------------
    add(
        "api_access_missing_card_400",
        "POST",
        "/api/kanban/access",
        expect=400,
        body=json_body({"comment_id": ACCESS_APPROVE_COMMENT, "action": "approve"}),
        json_keys=("error",),
        contains=("card_id is required",),
        no_write=True,
    )
    add(
        "api_access_bad_items_400",
        "POST",
        "/api/kanban/access",
        expect=400,
        body=json_body(
            {
                "card_id": ACCESS_APPROVE_CARD,
                "comment_id": ACCESS_APPROVE_COMMENT,
                "action": "approve",
                "items": "gh",
            }
        ),
        json_keys=("error",),
        contains=("items must be a list",),
        no_write=True,
    )
    add(
        "api_access_no_items_400",
        "POST",
        "/api/kanban/access",
        expect=400,
        body=json_body(
            {
                "card_id": ACCESS_EMPTY_CARD,
                "comment_id": ACCESS_EMPTY_COMMENT,
                "action": "approve",
            }
        ),
        json_keys=("error",),
        contains=("No access items were requested.",),
        no_write=True,
    )
    add(
        "api_access_not_requested_400",
        "POST",
        "/api/kanban/access",
        expect=400,
        body=json_body(
            {
                "card_id": ACCESS_API_CARD,
                "comment_id": ACCESS_API_COMMENT,
                "action": "approve",
                "items": ["other"],
            }
        ),
        json_keys=("error",),
        contains=("These items were not part of the request: other.",),
        no_write=True,
    )
    add(
        "api_access_stale_409",
        "POST",
        "/api/kanban/access",
        expect=409,
        body=json_body(
            {
                "card_id": ACCESS_STALE_CARD,
                "comment_id": ACCESS_STALE_COMMENT,
                "action": "approve",
            }
        ),
        json_keys=("error",),
        contains=("already answered or superseded",),
        no_write=True,
    )
    add(
        "api_access_cross_origin_403",
        "POST",
        "/api/kanban/access",
        expect=403,
        body=json_body(
            {
                "card_id": ACCESS_APPROVE_CARD,
                "comment_id": ACCESS_APPROVE_COMMENT,
                "action": "approve",
            }
        ),
        headers={"Origin": CROSS_ORIGIN},
        json_keys=("error",),
        contains=("cross-origin writes are not allowed",),
        no_write=True,
    )
    add(
        "api_access_approve_200",
        "POST",
        "/api/kanban/access",
        expect=200,
        body=json_body(
            {
                "card_id": ACCESS_API_CARD,
                "comment_id": ACCESS_API_COMMENT,
                "action": "approve",
            }
        ),
        json_keys=("ok", "flash"),
        contains=("Access approved: gh.",),
    )

    return cases


def verify_rich_detail(response: dict) -> list[str]:
    try:
        payload = json.loads(response["body"])
    except (ValueError, UnicodeDecodeError) as exc:
        return [f"json parse failed: {exc}"]
    diffs: list[str] = []
    report = payload.get("report") if isinstance(payload, dict) else None
    if not isinstance(report, dict):
        return ["$.report missing"]
    if list(payload.keys()) != ["report", "url"]:
        diffs.append(f"top-level keys: {list(payload.keys())}")
    if list(report.keys()) != [
        "task_id",
        "comment_id",
        "title",
        "status",
        "mode",
        "phase",
        "agent_name",
        "model",
        "git_footer",
        "saved_at",
        "body_html",
        "attachments",
        "questions",
        "pr_links",
        "pr_sync",
        "followups",
        "still_open",
        "access",
    ]:
        diffs.append(f"report keys: {list(report.keys())}")
    if report.get("still_open") is not True:
        diffs.append("still_open should be true (PR announcement tolerated)")
    if report.get("access") != {
        "items": ["gh", "deploy"],
        "reason": "Need to push the branch.",
        "still_open": True,
    }:
        diffs.append(f"access: {report.get('access')!r}")
    urls = [link.get("url") for link in report.get("pr_links", [])]
    if urls != [
        "https://github.com/acme/widget/pull/41",
        "https://github.com/acme/widget/pull/42",
    ]:
        diffs.append(f"pr_links: {urls!r}")
    if report.get("pr_sync") != {
        "last_checked_at": "2026-01-01T00:10:00+00:00",
        "last_error": None,
    }:
        diffs.append(f"pr_sync: {report.get('pr_sync')!r}")
    if report.get("followups") != ["Write docs", "Trim CI"]:
        diffs.append(f"followups: {report.get('followups')!r}")
    atts = report.get("attachments")
    if not isinstance(atts, list) or len(atts) != 5:
        diffs.append(f"attachments count: {atts!r}")
    else:
        if atts[0].get("url") != "/api/kanban/attachment?id=1700000000000000015&inline=1":
            diffs.append(f"legacy attachment url: {atts[0]!r}")
        if atts[1].get("url") != "/api/kanban/attachment?id=1700000000000000015":
            diffs.append(f"native non-image url: {atts[1]!r}")
        if atts[2].get("url") != "/api/kanban/attachment?id=1700000000000000015&inline=1":
            diffs.append(f"native image url: {atts[2]!r}")
        if atts[3].get("url") != "https://cdn.example.com/a.png":
            diffs.append(f"external url: {atts[3]!r}")
    q = report.get("questions")
    if not isinstance(q, list) or len(q) != 2 or q[1].get("multi") is not True:
        diffs.append(f"questions: {q!r}")
    if "data:image/svg+xml;base64," not in str(report.get("body_html")):
        diffs.append("body_html missing valid svg data URI")
    if "<script>alert(2)</script>" in str(report.get("body_html")):
        diffs.append("active SVG script leaked into body_html")
    if not str(payload.get("url", "")).startswith(f"{PUBLIC_URL}/report?"):
        diffs.append(f"url base: {payload.get('url')!r}")
    return diffs


def verify_rich_summary(response: dict) -> list[str]:
    try:
        payload = json.loads(response["body"])
    except (ValueError, UnicodeDecodeError) as exc:
        return [f"json parse failed: {exc}"]
    report = payload.get("report") if isinstance(payload, dict) else None
    if not isinstance(report, dict):
        return ["$.report missing"]
    diffs: list[str] = []
    if list(report.keys()) != ["comment_id", "title", "status", "saved_at"]:
        diffs.append(f"summary keys: {list(report.keys())}")
    if report.get("comment_id") != REPORT_RICH_COMMENT:
        diffs.append(f"comment_id: {report.get('comment_id')!r}")
    if report.get("status") != "NEEDS_INPUT":
        diffs.append(f"status: {report.get('status')!r}")
    return diffs


# --- checking -----------------------------------------------------------------


def verify_reference(case: dict, response: dict) -> list[str]:
    diffs: list[str] = []
    if response["error"]:
        return [f"python: {response['error']}"]
    if response["status"] != case["expect"]:
        diffs.append(
            f"python status {response['status']!r} != expected {case['expect']!r}"
        )
    text = response["body"].decode("utf-8", "replace")
    for expected in case.get("contains", ()):
        if expected not in text:
            diffs.append(f"python body missing {expected!r}")
    if case.get("json_keys") is not None:
        try:
            payload = json.loads(response["body"])
        except (ValueError, UnicodeDecodeError) as exc:
            diffs.append(f"python body not JSON: {exc}")
        else:
            keys = list(payload.keys()) if isinstance(payload, dict) else None
            if keys != list(case["json_keys"]):
                diffs.append(f"python JSON keys: {keys!r} != {list(case['json_keys'])!r}")
    verify = case.get("verify")
    if verify is not None:
        diffs.extend(f"python {line}" for line in verify(response))
    diffs.extend(secret_leaks(response, FIXED_SECRET))
    return diffs


def emit(name: str, diffs: list[str]) -> int:
    if not diffs:
        print(f"OK {name}", flush=True)
        return 0
    print(f"DIFF {name}", flush=True)
    for line in diffs:
        print(f"  {line}", flush=True)
    return 1


def run_python_only(cases: list[dict], base_url: str, root: str) -> int:
    failed = 0
    for case in cases:
        response = request(
            base_url,
            case["method"],
            case["path"],
            case["body"],
            case.get("headers"),
        )
        diffs = verify_reference(case, response)
        if not diffs:
            masked = mask_response(response, root)
            if mask_response(
                {
                    "status": masked["status"],
                    "headers": masked["headers"],
                    "body": masked["body"],
                    "error": masked["error"],
                },
                root,
            ) != masked:
                diffs.append("mask is not idempotent")
            if root.encode() in masked["body"]:
                diffs.append("masked body still contains temp root")
        failed += emit(case["name"], diffs)
    failed += emit("python_crypto_vectors", python_crypto_vectors())
    total = len(cases) + 1
    print(
        f"signed reports parity: {total - failed}/{total} cases OK (python-only)"
    )
    return 1 if failed else 0


def run_compare(
    cases: list[dict],
    python_url: str,
    rust_url: str,
    python_db: Path,
    rust_db: Path,
    root: str,
) -> int:
    failed = 0
    for case in cases:
        py_before = snapshot_board(python_db) if case["method"] == "POST" else None
        rs_before = snapshot_board(rust_db) if case["method"] == "POST" else None
        python = request(
            python_url,
            case["method"],
            case["path"],
            case["body"],
            case.get("headers"),
        )
        rust = request(
            rust_url,
            case["method"],
            case["path"],
            case["body"],
            case.get("headers"),
        )
        diffs = verify_reference(case, python)
        if not diffs:
            diffs = diff_answers(python, rust, root)
        if case["method"] == "POST":
            py_after = snapshot_board(python_db)
            rs_after = snapshot_board(rust_db)
            diffs.extend(diff_snapshots(py_after, rs_after))
            if case.get("no_write"):
                if py_after != py_before:
                    diffs.append("python wrote on a no-write case")
                if rs_after != rs_before:
                    diffs.append("rust wrote on a no-write case")
        failed += emit(case["name"], diffs)

    # Cross-language link checks (Python-generated link accepted by Rust, bad rejected).
    failed += emit(
        "xlang_python_links_on_rust",
        cross_language_links(python_url, rust_url),
    )
    failed += emit(
        "xlang_rust_report_url_verified_by_python",
        verify_rust_report_url(python_url, rust_url),
    )

    # Rust crypto integration test (present in this tree).
    tar = ROOT / "rust" / "tests" / "signed_crypto.rs"
    if tar.is_file():
        failed += emit("rust_crypto_test", run_rust_crypto(tar))
        total = len(cases) + 3
    else:
        print("SKIP rust_crypto_test: rust/tests/signed_crypto.rs not present", flush=True)
        total = len(cases) + 2
    print(f"signed reports parity: {total - failed}/{total} cases OK")
    return 1 if failed else 0


# --- cross-language crypto ----------------------------------------------------


def _py_sign_access(secret: str, task: str, comment: str, action: str, items: list[str]) -> str:
    msg = f"{task}|{comment}|{action}|{','.join(items)}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def _py_sign_proceed(secret: str, task: str, comment: str) -> str:
    msg = f"{task}|{comment}|proceed"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def _py_sign_setup(secret: str, task: str) -> str:
    msg = f"setup|{task}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def python_crypto_vectors() -> list[str]:
    """Check Python's own crypto vectors against the fixed integration corpus."""
    secret = "s3cr3t"
    expected = {
        "REPORT_SIG": sign_report(secret, "t 1/ü", "c-2"),
        "ACCESS_SIG": _py_sign_access(secret, "task 1", "comment-9", "approve", ["gh", "deploy"]),
        "PROCEED_SIG": _py_sign_proceed(secret, "task 1", "plan-7"),
        "SETUP_SIG": _py_sign_setup(secret, "task 1"),
    }
    payload = {
        "tree": "abc123",
        "checks": [["cargo test", "ok"], ["lint", "0 warnings"]],
        "at": "2026-01-02T03:04:05+00:00",
        "clean": False,
    }
    expected["PAYLOAD_SIG"] = verification._signature(secret, payload)
    diffs: list[str] = []
    if not verify_report_sig(secret, "t 1/ü", "c-2", expected["REPORT_SIG"]):
        diffs.append("verify_report_sig rejected its own signature")
    if expected["REPORT_SIG"] != "3a0fb48a14cbe176b8f1375b033a7161":
        diffs.append(f"report vector changed: {expected['REPORT_SIG']}")
    if expected["ACCESS_SIG"] != "87c378c222b2908d4220acc6975adcdd":
        diffs.append(f"access vector changed: {expected['ACCESS_SIG']}")
    if expected["PROCEED_SIG"] != "f3dc858b7cf3aa596d5eb7c5c2401c8a":
        diffs.append(f"proceed vector changed: {expected['PROCEED_SIG']}")
    if expected["SETUP_SIG"] != "9f71bc6df523c98d622cef33deecfcfa":
        diffs.append(f"setup vector changed: {expected['SETUP_SIG']}")
    if expected["PAYLOAD_SIG"] != "9d9a859eea9b71963f1762b5fbd0c4aa6974dca9b248fdd11901f811b1cd16e1":
        diffs.append(f"receipt vector changed: {expected['PAYLOAD_SIG']}")
    return diffs


def run_rust_crypto(test_file: Path) -> list[str]:
    diffs = python_crypto_vectors()
    source = test_file.read_text(encoding="utf-8")
    expected = {
        "report": sign_report("s3cr3t", "t 1/ü", "c-2"),
        "access": _py_sign_access("s3cr3t", "task 1", "comment-9", "approve", ["gh", "deploy"]),
        "proceed": _py_sign_proceed("s3cr3t", "task 1", "plan-7"),
        "setup": _py_sign_setup("s3cr3t", "task 1"),
    }
    payload = {
        "tree": "abc123",
        "checks": [["cargo test", "ok"], ["lint", "0 warnings"]],
        "at": "2026-01-02T03:04:05+00:00",
        "clean": False,
    }
    expected["receipt"] = verification._signature("s3cr3t", payload)
    for label, vector in expected.items():
        if vector not in source:
            diffs.append(f"Python {label} vector {vector} is not covered by {test_file.name}")
    if shutil.which("cargo") is None:
        diffs.append("cargo not found; cannot run signed_crypto test")
        return diffs
    proc = subprocess.run(
        [
            "cargo",
            "test",
            "--manifest-path",
            str(ROOT / "rust" / "Cargo.toml"),
            "--test",
            "signed_crypto",
            "--",
            "--nocapture",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        tail = (proc.stdout + proc.stderr).splitlines()[-30:]
        diffs.append(f"cargo test signed_crypto exited {proc.returncode}")
        diffs.extend("  " + line for line in tail)
    return diffs


def cross_language_links(python_url: str, rust_url: str) -> list[str]:
    """Python-generated signed links are accepted (and bad ones rejected) by Rust."""
    checks = [
        (
            "report",
            url_to_path(reports.report_url(REPORT_RICH_CARD, REPORT_RICH_COMMENT)),
            200,
            url_to_path(reports.report_url(REPORT_CLOSED_CARD, REPORT_CLOSED_COMMENT)),
            200,
        ),
        (
            "access",
            url_to_path(
                approvals.access_link(
                    ACCESS_XLANG_CARD,
                    ACCESS_XLANG_COMMENT,
                    "approve",
                    ["gh"],
                )
            ),
            200,
            url_to_path(
                approvals.access_link(
                    ACCESS_EMPTY_CARD, ACCESS_EMPTY_COMMENT, "approve", []
                )
            ),
            200,
        ),
        (
            "setup",
            url_to_path(intake.setup_link(SETUP_CARD)),
            200,
            url_to_path(intake.setup_link(WORKDIR_CARD)),
            200,
        ),
    ]
    query = urllib.parse.urlencode(
        {
            "t": PROCEED_GET_CARD,
            "c": PROCEED_GET_COMMENT,
            "s": approvals.sign_proceed(PROCEED_GET_CARD, PROCEED_GET_COMMENT),
        }
    )
    checks.append(("proceed", f"/proceed?{query}", 200, None, None))
    diffs: list[str] = []
    for name, path, expect, alt_path, alt_expect in checks:
        py = request(python_url, "GET", path)
        rs = request(rust_url, "GET", path)
        if py["status"] != expect:
            diffs.append(f"{name}: python status {py['status']} != {expect}")
        if rs["status"] != expect:
            diffs.append(f"{name}: rust status {rs['status']} != {expect}")
        # Error case: tampered signature must be rejected (403) on Rust.
        bad = qs_edit(path, {"s": "deadbeef"})
        rs_bad = request(rust_url, "GET", bad)
        if rs_bad["status"] != 403:
            diffs.append(f"{name}: rust bad signature status {rs_bad['status']} != 403")
        if alt_path is not None:
            rs_alt = request(rust_url, "GET", alt_path)
            if rs_alt["status"] != alt_expect:
                diffs.append(f"{name}: rust alt status {rs_alt['status']} != {alt_expect}")
    return diffs


def verify_rust_report_url(python_url: str, rust_url: str) -> list[str]:
    path = (
        f"/api/kanban/report?card_id={REPORT_RICH_CARD}"
        f"&comment_id={REPORT_RICH_COMMENT}"
    )
    py = request(python_url, "GET", path)
    rs = request(rust_url, "GET", path)
    diffs: list[str] = []
    if py["status"] != 200:
        return [f"python status {py['status']} != 200"]
    if rs["status"] != 200:
        return [f"rust status {rs['status']} != 200"]
    try:
        py_payload = json.loads(py["body"])
        rs_payload = json.loads(rs["body"])
    except (ValueError, UnicodeDecodeError) as exc:
        return [f"json parse failed: {exc}"]
    py_url = py_payload.get("url")
    rs_url = rs_payload.get("url")
    expected_url = reports.report_url(REPORT_RICH_CARD, REPORT_RICH_COMMENT)
    if py_url != expected_url:
        diffs.append(f"python url: {py_url!r} != {expected_url!r}")
    if rs_url != py_url:
        diffs.append(f"rust url: {rs_url!r} != python {py_url!r}")
    if isinstance(rs_url, str):
        parsed = urllib.parse.urlsplit(rs_url)
        params = urllib.parse.parse_qs(parsed.query)
        sig = (params.get("s") or [""])[0]
        if not verify_report_sig(
            FIXED_SECRET, REPORT_RICH_CARD, REPORT_RICH_COMMENT, sig
        ):
            diffs.append(f"python verify_report_sig rejected rust signature {sig!r}")
        if sign_report(FIXED_SECRET, REPORT_RICH_CARD, REPORT_RICH_COMMENT) != sig:
            diffs.append("rust report signature differs from Python sign_report")
    return diffs


# --- main ---------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare signed link pages (/access, /proceed, /setup, /report) and "
            "report/access JSON APIs on the Python handler and belphegord."
        )
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python side and check masks",
    )
    parser.add_argument("--verbose", action="store_true", help="stream the server's output")
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "signed_reports_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(
                    f"signed_reports_parity: cargo build failed (exit {code})",
                    file=sys.stderr,
                )
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"signed_reports_parity: binary missing: {check_rust.BINARY}",
                file=sys.stderr,
            )
            return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-signed-reports-parity-") as tmp_name:
        tmp = Path(tmp_name).resolve()
        try:
            fixture = build_shared_fixture(tmp)
            with PythonServer(
                fixture["python_db"], fixture, tmp
            ) as python:
                cases = make_cases(fixture)
                root = str(tmp)
                if args.python_only:
                    return run_python_only(cases, python.base_url, root)
                with RustServer(
                    tmp / "rust", fixture["rust_db"], fixture, verbose=args.verbose
                ) as rust:
                    return run_compare(
                        cases,
                        python.base_url,
                        rust.base_url,
                        fixture["python_db"],
                        fixture["rust_db"],
                        root,
                    )
        except SetupError as exc:
            print(f"signed_reports_parity: {exc}", file=sys.stderr)
            return 2
        except Exception as exc:
            print(f"signed_reports_parity: setup failed: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
