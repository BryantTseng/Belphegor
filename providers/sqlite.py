"""Built-in SQLite board provider.

Stores the board (boards, lists, cards, labels, comments, checklists,
attachments) in a single SQLite database and serves attachment bytes from a
local directory, so Belphegor needs no separate board server or container.

Design notes:
- Only the Python standard library is used (``sqlite3``, ``mimetypes``, ...).
- ``PRAGMA journal_mode=WAL`` + ``busy_timeout=5000`` + per-thread connections
  let the bridge, web handlers, and reconciler share the DB safely.
- Writes take an explicit ``BEGIN IMMEDIATE`` transaction.
- Positions are stored as ``REAL`` so callers can send any float ordering.
- The session ID lives in the card description as an invisible Markdown
  footer (``<!-- <provider>-session:<id> -->``). The provider synthesizes a
  ``session:<id>`` label for ``Task`` objects because
  ``belphegor.task_model.session_of`` reads labels.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from providers import Attachment, BoardProvider, Comment, Label, Task

log = logging.getLogger("bridge.builtin")

DONE_LIST_NAMES = {"done"}
RETIRED_LIST_NAMES = frozenset({"auditing", "flagged"})
MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024

# Standard provisioning, matching the current 7-column pipeline. Auditing and
# Flagged were retired; audits are now an on-demand card action.
STANDARD_COLUMNS: list[tuple[str, str]] = [
    ("Backlog", "active"),
    ("To-Do", "active"),
    ("Queue", "active"),
    ("Need Action", "active"),
    ("Planning", "active"),
    ("Doing", "active"),
    ("Done", "closed"),
]

# SQL fragment/parameters for the retired lists. Imported boards may still
# carry them until ensure_setup retires them; snapshots hide any leftovers.
_RETIRED_NAMES_SQL = "lower(trim(l.name)) IN ('auditing', 'flagged')"

# Bridge label colors are stored as raw hex, which keeps the built-in board
# independent of any named-color palette while the frontend accepts either.
# Seed set for new/backfilled boards: the trigger label (added by _default_labels)
# plus just-do-it. `repo:*`, `model:*`, and `audit*` labels are created on demand.
DEFAULT_LABEL_COLORS: list[tuple[str, str]] = [
    ("just-do-it", "ad1457"),
]

# Built-in labels that were retired from the seed set. Existing boards may still
# carry the label rows and card attachments; ensure_setup purges them so every
# boot/reconcile tick converges. The trigger label is never purged.
RETIRED_LABEL_NAMES: tuple[str, ...] = (
    "plan-first",
    "orchestrator",
    "worktree",
    "scratch",
    "direct",
)

INLINE_IMAGE_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
)

# Parse an optional trailing session footer. The provider prefix is kept
# permissive (agy/claude/opencode/kanban/imported providers), but the session
# id character set stays conservative for data compatibility.
SESSION_TAG_RE = re.compile(
    r"\n*<!--\s*[A-Za-z][A-Za-z0-9_-]{0,31}-session:([A-Za-z0-9._-]+)\s*-->\s*$"
)
SESSION_TAG_ANYWHERE_RE = re.compile(
    r"<!--\s*[A-Za-z][A-Za-z0-9_-]{0,31}-session:[A-Za-z0-9._-]+\s*-->"
)
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

_ID_LOCK = threading.Lock()
_LAST_ID = 0


def _new_id() -> str:
    """Return a 19-digit numeric id (newest ids sort after older ones)."""
    global _LAST_ID
    with _ID_LOCK:
        value = time.time_ns()
        if value <= _LAST_ID:
            value = _LAST_ID + 1
        _LAST_ID = value
        text = str(value)
        # time_ns() is 19 digits in the current era; degrade gracefully if a
        # platform clock returns something shorter/longer.
        while len(text) < 19:
            value *= 10
            text = str(value)
        if len(text) > 19:
            text = text[:19]
        return text


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_filename(name: str, fallback: str = "file") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._")
    return cleaned[:100] or fallback


def _is_inline_image(mime: str) -> bool:
    base = str(mime or "").lower().split(";")[0].strip()
    return base in INLINE_IMAGE_TYPES


def sniff_image_mime(head: bytes) -> str:
    """Return the raster image MIME type implied by a file header.

    Only the five inline-safe raster formats are recognised; SVG/HTML (and
    anything else) intentionally fall through to ``""`` so they can never be
    served as inline images.
    """
    data = bytes(head or b"")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if (
        len(data) >= 12
        and data[4:8] == b"ftyp"
        and data[8:12] in (b"avif", b"avis")
    ):
        return "image/avif"
    return ""


def _is_generic_mime(mime: str) -> bool:
    base = str(mime or "").lower().split(";")[0].strip()
    return not base or base == "application/octet-stream"


def _guess_mime_from_name(name: str | None) -> str:
    if not name:
        return ""
    try:
        guessed = mimetypes.guess_type(str(name))[0] or ""
    except (TypeError, ValueError):
        return ""
    # A binary/octet-stream guess carries no information (e.g. ``.bin``);
    # let the caller fall through to magic-byte sniffing instead.
    return "" if _is_generic_mime(guessed) else guessed


def _resolve_attachment_mime(
    name: str | None,
    stored: str | None,
    path: str | Path | None = None,
    head: bytes | None = None,
) -> str:
    """Resolve an attachment MIME type from the best available evidence.

    Order: an explicit stored type wins, then the source file suffix, then the
    file's magic bytes, then the (possibly extensionless) display name. The
    function stays pure: it never touches the filesystem, so callers pass the
    already-read header bytes when they want sniffing.
    """
    stored_text = str(stored or "").strip()
    if not _is_generic_mime(stored_text):
        return stored_text

    if path is not None:
        guessed = _guess_mime_from_name(str(path))
        if guessed:
            return guessed

    sniffed = sniff_image_mime(head or b"")
    if sniffed:
        return sniffed

    guessed = _guess_mime_from_name(name)
    if guessed:
        return guessed

    return "application/octet-stream"


def _attachment_limit() -> int:
    """Use the bridge's configured cap when the runtime has already loaded."""
    runtime = sys.modules.get("belphegor.runtime")
    try:
        value = int(getattr(runtime, "MAX_ATTACHMENT_BYTES", MAX_ATTACHMENT_BYTES))
    except (TypeError, ValueError):
        value = MAX_ATTACHMENT_BYTES
    return value if value > 0 else MAX_ATTACHMENT_BYTES


def _split_session(raw_desc: str | None) -> tuple[str, str | None]:
    raw = raw_desc or ""
    match = SESSION_TAG_RE.search(raw)
    if not match:
        return raw.strip(), None
    return raw[: match.start()].rstrip(), match.group(1)


def _strip_session_tags(text: str) -> str:
    return SESSION_TAG_ANYWHERE_RE.sub("", text or "").rstrip()


SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lists (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'active'
        CHECK (type IN ('active', 'closed', 'archive', 'trash')),
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lists_board ON lists(board_id, position, id);

CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    list_id TEXT NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cards_list ON cards(list_id, position, id);
CREATE INDEX IF NOT EXISTS idx_cards_board ON cards(board_id, position, id);

CREATE TABLE IF NOT EXISTS labels (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '',
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_labels_board_title
    ON labels(board_id, lower(title));
CREATE INDEX IF NOT EXISTS idx_labels_board ON labels(board_id, position, id);

CREATE TABLE IF NOT EXISTS card_labels (
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    label_id TEXT NOT NULL REFERENCES labels(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (card_id, label_id)
);
CREATE INDEX IF NOT EXISTS idx_card_labels_label ON card_labels(label_id);

CREATE TABLE IF NOT EXISTS comments (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    body_text TEXT NOT NULL DEFAULT '',
    body_raw TEXT NOT NULL DEFAULT '',
    author_kind TEXT NOT NULL DEFAULT 'bot'
        CHECK (author_kind IN ('bot', 'human')),
    author_username TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_card ON comments(card_id, created_at, seq);

CREATE TABLE IF NOT EXISTS checklists (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_checklists_card_name
    ON checklists(card_id, lower(name));
CREATE INDEX IF NOT EXISTS idx_checklists_card ON checklists(card_id, position, id);

CREATE TABLE IF NOT EXISTS checklist_items (
    id TEXT PRIMARY KEY,
    checklist_id TEXT NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0 CHECK (done IN (0, 1)),
    position REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checklist_items_list
    ON checklist_items(checklist_id, position, id);

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'file'
        CHECK (kind IN ('file', 'link')),
    url TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    storage_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attachments_card ON attachments(card_id, created_at, id);

CREATE TABLE IF NOT EXISTS card_links (
    blocker_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    blocked_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (blocker_id, blocked_id)
);
CREATE INDEX IF NOT EXISTS idx_card_links_blocked ON card_links(blocked_id);

CREATE TABLE IF NOT EXISTS board_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""


class BuiltinBoard(BoardProvider):
    """SQLite-backed board provider (`name = "builtin"`)."""

    name = "builtin"
    reconcile_interval = 60

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        attachments_dir: str | os.PathLike[str],
        public_url: str = "",
        *,
        board_name: str = "General",
        trigger_label: str = "ai",
        bot_username: str = "belphegor",
        user_username: str = "you",
        reconcile_interval: int = 60,
    ) -> None:
        self.db_path = Path(db_path).expanduser()
        self.attachments_dir = Path(attachments_dir).expanduser()
        self.public_url = (public_url or "").strip().rstrip("/")
        self.board_name = (board_name or "General").strip() or "General"
        self.trigger_label = trigger_label or "ai"
        self.bot_username = bot_username or "belphegor"
        self.user_username = user_username or "you"
        self.reconcile_interval = int(reconcile_interval or 60)

        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._init_lock = threading.Lock()

        self._ensure_directory(self.db_path.parent)
        self._ensure_directory(self.attachments_dir)

        with self._init_lock:
            conn = self._conn()
            conn.executescript(SCHEMA)
            now = _now()
            conn.execute(
                "INSERT OR IGNORE INTO board_meta(key, value) VALUES('schema_version', '1')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO board_meta(key, value) VALUES('created_at', ?)",
                (now,),
            )
            self._secure_db_files()

    # ------------------------------------------------------------------ env

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "BuiltinBoard":
        db_raw = (
            env.get("BELPHEGOR_BOARD_DB")
            or "~/.local/share/belphegor/board/board.sqlite3"
        ).strip()
        db_path = Path(db_raw).expanduser()
        att_raw = (env.get("BELPHEGOR_BOARD_ATTACHMENTS") or "").strip()
        attachments_dir = (
            Path(att_raw).expanduser() if att_raw else db_path.parent / "attachments"
        )
        public_url = (env.get("BELPHEGOR_PUBLIC_URL") or "").strip()
        if not public_url:
            public_url = f"http://localhost:{env.get('BELPHEGOR_PORT', '8787')}"
        return cls(
            db_path,
            attachments_dir,
            public_url=public_url,
            board_name=env.get("BELPHEGOR_DEFAULT_BOARD_NAME", "General"),
            trigger_label=env.get("BELPHEGOR_TRIGGER_LABEL", "ai"),
            bot_username=env.get("BOT_USERNAME", "belphegor"),
            reconcile_interval=int(env.get("BELPHEGOR_RECONCILE_EVERY", "60") or 60),
        )

    # ------------------------------------------------------------ plumbing

    @staticmethod
    def _ensure_directory(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path), timeout=5.0, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        self._secure_db_files()
        return conn

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
            self._connections.append(conn)
        return conn

    def _secure_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{self.db_path}{suffix}")
            try:
                if path.exists():
                    os.chmod(path, 0o600)
            except OSError:
                pass

    def close(self) -> None:
        """Close every connection opened by this provider (mainly for tests)."""
        for conn in list(self._connections):
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - best effort during shutdown
                pass
        self._connections.clear()
        self._local = threading.local()

    @contextmanager
    def _write(self, conn: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
        target = conn or self._conn()
        target.execute("BEGIN IMMEDIATE")
        try:
            yield target
        except BaseException:
            target.execute("ROLLBACK")
            raise
        else:
            target.execute("COMMIT")
            self._secure_db_files()

    # -------------------------------------------------------------- helpers

    def _public_base(self) -> str:
        base = self.public_url
        if base.endswith("/kanban"):
            base = base[: -len("/kanban")]
        return base

    def _task_url(self, task_id: str) -> str:
        base = self._public_base()
        return f"{base}/kanban#card={task_id}" if base else f"/kanban#card={task_id}"

    def _board_url(self, board_id: str) -> str:
        base = self._public_base()
        return f"{base}/kanban#board={board_id}" if base else f"/kanban#board={board_id}"

    def _card_row(self, conn: sqlite3.Connection, card_id: str) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT c.*, b.name AS board_name, l.name AS list_name, l.type AS list_type
            FROM cards c
            JOIN boards b ON b.id = c.board_id
            JOIN lists l ON l.id = c.list_id
            WHERE c.id = ?
            """,
            (str(card_id),),
        ).fetchone()

    def _label_dicts(self, conn: sqlite3.Connection, card_id: str) -> list[dict[str, str]]:
        rows = conn.execute(
            """
            SELECT lb.id, lb.title, lb.color
            FROM card_labels cl
            JOIN labels lb ON lb.id = cl.label_id
            WHERE cl.card_id = ?
            ORDER BY lb.position, lb.id
            """,
            (str(card_id),),
        ).fetchall()
        return [
            {
                "id": str(row["id"]),
                "title": row["title"] or "",
                "color": row["color"] or "",
            }
            for row in rows
        ]

    def _task_labels(self, conn: sqlite3.Connection, card_id: str) -> list[Label]:
        return [
            Label(id=item["id"], title=item["title"], color=item["color"])
            for item in self._label_dicts(conn, card_id)
        ]

    def _card_dict(
        self,
        row: sqlite3.Row,
        labels: list[dict[str, str]],
        comment_count: int = 0,
    ) -> dict[str, Any]:
        description, session_id = _split_session(row["description"])
        list_name = str(row["list_name"] or "").strip()
        done = (
            list_name.lower() in DONE_LIST_NAMES
            or str(row["list_type"] or "") == "closed"
        )
        card_id = str(row["id"])
        return {
            "id": card_id,
            "title": row["title"] or "",
            "description": description,
            "comment_count": int(comment_count or 0),
            "list_id": str(row["list_id"]),
            "list_name": list_name,
            "position": row["position"],
            "index": card_id[-4:],
            "done": done,
            "has_session": bool(session_id),
            "session_id": session_id,
            "labels": labels,
        }

    def _task_from_row(self, row: sqlite3.Row, labels: list[Label]) -> Task:
        description, session_id = _split_session(row["description"])
        if session_id and not any(
            label.title.startswith("session:") for label in labels
        ):
            labels = [
                *labels,
                Label(id="__desc_session__", title=f"session:{session_id}", color="9e9e9e"),
            ]
        list_name = str(row["list_name"] or "").strip().lower()
        done = list_name in DONE_LIST_NAMES or str(row["list_type"] or "") == "closed"
        card_id = str(row["id"])
        return Task(
            id=card_id,
            title=row["title"] or "",
            description_text=description,
            project_id=str(row["board_id"]),
            project_name=str(row["board_name"] or ""),
            done=done,
            index=card_id[-4:],
            labels=labels,
        )

    @staticmethod
    def _comment_from_row(row: sqlite3.Row) -> Comment:
        comment = Comment(
            id=str(row["id"]),
            body_text=(row["body_text"] or "").strip(),
            body_raw=row["body_raw"] or "",
            author_username=row["author_username"] or "",
            created_at=row["created_at"] or "",
        )
        # ``is_from_bot`` must use the stored kind, never body markers.
        setattr(comment, "_author_kind", str(row["author_kind"] or "bot"))
        return comment

    def _insert_comment(
        self,
        conn: sqlite3.Connection,
        card_id: str,
        comment_id: str,
        md_text: str,
        author_kind: str,
        author_username: str,
        *,
        created_at: str | None = None,
    ) -> None:
        now = created_at or _now()
        conn.execute(
            """
            INSERT INTO comments
                (id, card_id, body_text, body_raw, author_kind,
                 author_username, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                comment_id,
                str(card_id),
                md_text,
                md_text,
                author_kind,
                author_username,
                now,
                now,
            ),
        )

    def _ensure_card(self, conn: sqlite3.Connection, card_id: str) -> sqlite3.Row:
        row = self._card_row(conn, card_id)
        if row is None:
            raise ValueError(f"card {card_id} not found")
        return row

    # --------------------------------------------------------------- setup

    def _retire_lists(
        self, conn: sqlite3.Connection, board_id: str, now: str
    ) -> None:
        """Move cards out of retired lists, then delete those lists.

        Runs inside the caller's transaction. Requires a Need Action list; if
        it is missing the board is left untouched so cards are never dropped.
        """
        need_action = conn.execute(
            """
            SELECT l.id FROM lists l
            WHERE l.board_id = ? AND lower(trim(l.name)) = 'need action'
            """,
            (board_id,),
        ).fetchone()
        if need_action is None:
            return
        target_id = str(need_action["id"])
        retired = conn.execute(
            f"""
            SELECT l.id FROM lists l
            WHERE l.board_id = ? AND {_RETIRED_NAMES_SQL}
            """,
            (board_id,),
        ).fetchall()
        retired_ids = [str(row["id"]) for row in retired]
        if not retired_ids:
            return
        placeholders = ",".join("?" for _ in retired_ids)
        next_pos = conn.execute(
            "SELECT COALESCE(MAX(position), 0) FROM cards WHERE list_id = ?",
            (target_id,),
        ).fetchone()[0]
        cards = conn.execute(
            f"""
            SELECT id FROM cards
            WHERE list_id IN ({placeholders})
            ORDER BY position, id
            """,
            retired_ids,
        ).fetchall()
        for card in cards:
            next_pos += 65536
            conn.execute(
                """
                UPDATE cards
                SET list_id = ?, position = ?, updated_at = ?
                WHERE id = ?
                """,
                (target_id, next_pos, now, str(card["id"])),
            )
        conn.execute(
            f"DELETE FROM lists WHERE id IN ({placeholders})",
            retired_ids,
        )

    def _swap_planning_need_action(
        self, conn: sqlite3.Connection, board_id: str, now: str
    ) -> None:
        """Swap the Planning/Need Action positions on a legacy board.

        Older boards seed Planning before Need Action. The standard pipeline now
        puts Need Action first, so the two rows trade positions in place. The
        rows (and their ids) are preserved and nothing is created or deleted.
        Idempotent: once Need Action precedes Planning this is a no-op.
        """
        rows = conn.execute(
            """
            SELECT id, name, position FROM lists
            WHERE board_id = ? ORDER BY position, id
            """,
            (board_id,),
        ).fetchall()
        by_name = {str(row["name"]).strip().lower(): row for row in rows}
        planning = by_name.get("planning")
        need_action = by_name.get("need action")
        if planning is None or need_action is None:
            return
        planning_pos = float(planning["position"])
        need_action_pos = float(need_action["position"])
        if planning_pos >= need_action_pos:
            return
        conn.execute(
            "UPDATE lists SET position = ?, updated_at = ? WHERE id = ?",
            (need_action_pos, now, str(planning["id"])),
        )
        conn.execute(
            "UPDATE lists SET position = ?, updated_at = ? WHERE id = ?",
            (planning_pos, now, str(need_action["id"])),
        )

    def _default_labels(self) -> list[tuple[str, str]]:
        """Return the seed labels for a board: trigger label plus just-do-it."""
        return [(self.trigger_label, "4f7cff"), *DEFAULT_LABEL_COLORS]

    def _purge_retired_labels(self, conn: sqlite3.Connection) -> None:
        """Delete retired built-in labels from every board, idempotently.

        Boards seeded before the seed set shrank still carry these rows and
        their card attachments. The trigger label is never deleted even if it
        collides with a retired name, and unrelated labels are untouched.
        """
        trigger = str(self.trigger_label or "").strip().lower()
        names = tuple(name for name in RETIRED_LABEL_NAMES if name != trigger)
        if not names:
            return
        placeholders = ",".join("?" for _ in names)
        matching = f"lower(trim(labels.title)) IN ({placeholders})"
        conn.execute(
            f"DELETE FROM card_labels WHERE label_id IN (SELECT id FROM labels WHERE {matching})",
            names,
        )
        conn.execute(f"DELETE FROM labels WHERE {matching}", names)

    def _seed_labels(
        self,
        conn: sqlite3.Connection,
        board_id: str,
        now: str,
        default_labels: list[tuple[str, str]],
    ) -> None:
        """Add the standard workflow labels to a board, without duplicating any."""
        existing = {
            str(row["title"]).strip().lower()
            for row in conn.execute(
                "SELECT title FROM labels WHERE board_id = ?", (board_id,)
            ).fetchall()
        }
        position = int(
            conn.execute(
                "SELECT COALESCE(MAX(position), 0) FROM labels WHERE board_id = ?",
                (board_id,),
            ).fetchone()[0]
        )
        for title, color in default_labels:
            if title.strip().lower() in existing:
                continue
            position += 65536
            conn.execute(
                """
                INSERT INTO labels
                    (id, board_id, title, color, position, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (_new_id(), board_id, title, color, position, now, now),
            )

    def ensure_setup(self) -> None:
        """Idempotently seed the default board, standard columns, and labels."""
        default_labels = self._default_labels()
        with self._write() as conn:
            now = _now()
            board = conn.execute(
                "SELECT id FROM boards WHERE lower(name) = lower(?)",
                (self.board_name,),
            ).fetchone()
            if board is None:
                board_id = _new_id()
                board_pos = (
                    conn.execute(
                        "SELECT COALESCE(MAX(position), 0) + 65536 FROM boards"
                    ).fetchone()[0]
                )
                conn.execute(
                    """
                    INSERT INTO boards(id, name, position, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (board_id, self.board_name, board_pos, now, now),
                )
                for index, (name, list_type) in enumerate(STANDARD_COLUMNS, start=1):
                    conn.execute(
                        """
                        INSERT INTO lists
                            (id, board_id, name, type, position, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (_new_id(), board_id, name, list_type, index * 65536, now, now),
                    )
            else:
                board_id = str(board["id"])
                existing_columns = {
                    str(row["name"]).strip().lower()
                    for row in conn.execute(
                        "SELECT name FROM lists WHERE board_id = ?", (board_id,)
                    ).fetchall()
                }
                max_list_pos = (
                    conn.execute(
                        "SELECT COALESCE(MAX(position), 0) FROM lists WHERE board_id = ?",
                        (board_id,),
                    ).fetchone()[0]
                )
                for name, list_type in STANDARD_COLUMNS:
                    if name.strip().lower() in existing_columns:
                        continue
                    max_list_pos += 65536
                    conn.execute(
                        """
                        INSERT INTO lists
                            (id, board_id, name, type, position, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (_new_id(), board_id, name, list_type, max_list_pos, now, now),
                    )

            # Every board needs the workflow labels; boards created through the
            # UI (create_board) used to get none, which hid the label picker on
            # every card and made labels impossible to add. Backfill all boards.
            for row in conn.execute("SELECT id FROM boards").fetchall():
                board_row_id = str(row["id"])
                self._seed_labels(conn, board_row_id, now, default_labels)
                # Existing boards may still seed Planning before Need Action;
                # swap the two positions so every board converges on the new
                # pipeline order (idempotent, in place).
                self._swap_planning_need_action(conn, board_row_id, now)

            # Labels retired from the seed set may linger on existing boards and
            # cards; purge them on every setup/reconcile tick (idempotent).
            self._purge_retired_labels(conn)

            # Imported boards may still have the retired Auditing/Flagged
            # lists. Move their cards to Need Action and delete the lists.
            self._retire_lists(conn, board_id, now)

            # Never leave a list named Done as active: cards in it must count
            # as completed (`done` is derived from name/type, not a DB flag).
            conn.execute(
                """
                UPDATE lists
                SET type = 'closed', updated_at = ?
                WHERE lower(name) = 'done' AND type = 'active'
                """,
                (now,),
            )
        self._secure_db_files()

    # -------------------------------------------------------------- boards

    def list_boards(self) -> list[dict[str, Any]]:
        conn = self._conn()
        boards = conn.execute(
            "SELECT id, name FROM boards ORDER BY position, id"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for board in boards:
            board_id = str(board["id"])
            lists = conn.execute(
                f"""
                SELECT l.id, l.name FROM lists l
                WHERE l.board_id = ? AND l.type IN ('active', 'closed')
                  AND NOT ({_RETIRED_NAMES_SQL})
                ORDER BY l.position, l.id
                """,
                (board_id,),
            ).fetchall()
            card_count = conn.execute(
                f"""
                SELECT COUNT(*) FROM cards c
                JOIN lists l ON l.id = c.list_id
                WHERE c.board_id = ? AND l.type IN ('active', 'closed')
                  AND NOT ({_RETIRED_NAMES_SQL})
                """,
                (board_id,),
            ).fetchone()[0]
            out.append(
                {
                    "id": board_id,
                    "name": board["name"] or "",
                    "url": self._board_url(board_id),
                    "columns": [str(item["name"]) for item in lists],
                    "card_count": int(card_count or 0),
                }
            )
        return out

    def create_board(self, name: str, columns: list[str]) -> dict[str, Any]:
        board_name = str(name or "").strip()
        if not board_name:
            raise ValueError("board name is required")
        with self._write() as conn:
            now = _now()
            board_id = _new_id()
            board_pos = (
                conn.execute(
                    "SELECT COALESCE(MAX(position), 0) + 65536 FROM boards"
                ).fetchone()[0]
            )
            conn.execute(
                """
                INSERT INTO boards(id, name, position, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (board_id, board_name, board_pos, now, now),
            )
            clean_columns: list[str] = []
            for index, column in enumerate(columns or [], start=1):
                column_name = str(column or "").strip()
                if not column_name:
                    continue
                list_type = (
                    "closed"
                    if column_name.lower() in DONE_LIST_NAMES
                    else "active"
                )
                conn.execute(
                    """
                    INSERT INTO lists
                        (id, board_id, name, type, position, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (_new_id(), board_id, column_name, list_type, index * 65536, now, now),
                )
                clean_columns.append(column_name)
            self._seed_labels(
                conn,
                board_id,
                now,
                self._default_labels(),
            )
        return {
            "id": board_id,
            "name": board_name,
            "url": self._board_url(board_id),
            "columns": clean_columns,
            "card_count": 0,
        }

    # --------------------------------------------------------------- tasks

    def get_task(self, task_id: str) -> Task:
        tid = str(task_id or "").strip()
        if not _ID_RE.fullmatch(tid):
            raise ValueError("invalid task id")
        conn = self._conn()
        row = self._card_row(conn, tid)
        if row is None:
            raise ValueError(f"card {tid} not found")
        return self._task_from_row(row, self._task_labels(conn, tid))

    def list_triggered_tasks(self, trigger_label: str) -> list[Task]:
        wanted = str(trigger_label or "").strip()
        if not wanted:
            return []
        conn = self._conn()
        rows = conn.execute(
            """
            SELECT DISTINCT c.*, b.name AS board_name,
                   l.name AS list_name, l.type AS list_type
            FROM cards c
            JOIN boards b ON b.id = c.board_id
            JOIN lists l ON l.id = c.list_id
            JOIN card_labels cl ON cl.card_id = c.id
            JOIN labels lb ON lb.id = cl.label_id
            WHERE lower(lb.title) = lower(?)
              AND lb.board_id = c.board_id
              AND l.type NOT IN ('archive', 'trash')
            ORDER BY l.position, c.position, c.id
            """,
            (wanted,),
        ).fetchall()
        return [
            self._task_from_row(row, self._task_labels(conn, str(row["id"])))
            for row in rows
        ]

    # ------------------------------------------------------------ comments

    def get_comments(self, task_id: str) -> list[Comment]:
        conn = self._conn()
        rows = conn.execute(
            """
            SELECT * FROM comments
            WHERE card_id = ?
            ORDER BY created_at, seq
            """,
            (str(task_id or ""),),
        ).fetchall()
        return [self._comment_from_row(row) for row in rows]

    def post_comment(self, task_id: str, md_text: str) -> Comment:
        tid = str(task_id or "").strip()
        with self._write() as conn:
            self._ensure_card(conn, tid)
            comment_id = _new_id()
            self._insert_comment(
                conn,
                tid,
                comment_id,
                str(md_text or ""),
                "bot",
                self.bot_username,
            )
            row = conn.execute(
                "SELECT * FROM comments WHERE id = ?", (comment_id,)
            ).fetchone()
        return self._comment_from_row(row)

    def edit_comment(self, task_id: str, comment_id: str, md_text: str) -> None:
        tid = str(task_id or "").strip()
        cid = str(comment_id or "").strip()
        if not _ID_RE.fullmatch(cid):
            raise ValueError("invalid comment id")
        with self._write() as conn:
            cursor = conn.execute(
                """
                UPDATE comments
                SET body_text = ?, body_raw = ?, updated_at = ?
                WHERE id = ? AND card_id = ?
                """,
                (str(md_text or ""), str(md_text or ""), _now(), cid, tid),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"comment {cid} not found on card {tid}")

    def delete_comment(self, task_id: str, comment_id: str) -> None:
        with self._write() as conn:
            conn.execute(
                "DELETE FROM comments WHERE id = ? AND card_id = ?",
                (str(comment_id or ""), str(task_id or "")),
            )

    def delete_card(self, task_id: str) -> bool:
        """Delete a card together with its rows and attachment files.

        Card labels, comments, checklists and attachment rows go away through
        the schema's ``ON DELETE CASCADE``. Attachment files are collected
        inside the same transaction (before the row disappears) and unlinked
        only after it commits, so a failed delete never loses file bytes.
        Returns ``False`` when the card does not exist.
        """
        tid = str(task_id or "").strip()
        if not tid:
            raise ValueError("invalid card id")
        with self._write() as conn:
            rows = conn.execute(
                """
                SELECT storage_path FROM attachments
                WHERE card_id = ? AND storage_path != ''
                """,
                (tid,),
            ).fetchall()
            storage_paths = [str(row["storage_path"] or "") for row in rows]
            cursor = conn.execute("DELETE FROM cards WHERE id = ?", (tid,))
            deleted = cursor.rowcount > 0
        if not deleted:
            return False
        for storage_path in storage_paths:
            self._unlink_attachment_file(storage_path)
        return True

    # ------------------------------------------------------- card links

    @staticmethod
    def _link_done(list_name: str | None, list_type: str | None) -> bool:
        return (
            str(list_name or "").strip().lower() in DONE_LIST_NAMES
            or str(list_type or "") == "closed"
        )

    def add_card_link(self, blocker_id: str, blocked_id: str) -> None:
        """Record that ``blocked_id`` waits for ``blocker_id`` (idempotent).

        The cycle check reads inside the same write transaction as the insert,
        so two concurrent adds cannot store a cycle (e.g. A->B and B->A).
        """
        bid, did = str(blocker_id), str(blocked_id)
        with self._write() as conn:
            if conn.execute(
                """
                WITH RECURSIVE blockers(id) AS (
                    SELECT blocker_id FROM card_links WHERE blocked_id = ?
                    UNION
                    SELECT cl.blocker_id FROM card_links cl
                    JOIN blockers ON cl.blocked_id = blockers.id
                )
                SELECT 1 FROM blockers WHERE id = ?
                """,
                (bid, did),
            ).fetchone():
                raise ValueError("cycle")
            conn.execute(
                """
                INSERT OR IGNORE INTO card_links(blocker_id, blocked_id, created_at)
                VALUES(?, ?, ?)
                """,
                (bid, did, _now()),
            )

    def remove_card_link(self, blocker_id: str, blocked_id: str) -> bool:
        with self._write() as conn:
            cursor = conn.execute(
                "DELETE FROM card_links WHERE blocker_id = ? AND blocked_id = ?",
                (str(blocker_id), str(blocked_id)),
            )
            return cursor.rowcount > 0

    def card_links(self, card_id: str) -> list[dict[str, Any]]:
        """Every link touching ``card_id``, describing the card on the other end."""
        cid = str(card_id)
        rows = self._conn().execute(
            """
            SELECT cl.blocker_id, cl.blocked_id,
                   o.title, ol.name AS list_name, ol.type AS list_type
            FROM card_links cl
            JOIN cards o
              ON o.id = CASE WHEN cl.blocker_id = ? THEN cl.blocked_id
                             ELSE cl.blocker_id END
            JOIN lists ol ON ol.id = o.list_id
            WHERE cl.blocker_id = ? OR cl.blocked_id = ?
            ORDER BY cl.created_at, cl.blocker_id, cl.blocked_id
            """,
            (cid, cid, cid),
        ).fetchall()
        return [
            {
                "blocker_id": str(row["blocker_id"]),
                "blocked_id": str(row["blocked_id"]),
                "title": row["title"] or "",
                "list_name": str(row["list_name"] or ""),
                "done": self._link_done(row["list_name"], row["list_type"]),
            }
            for row in rows
        ]

    def unfinished_blockers(self, card_id: str) -> list[str]:
        rows = self._conn().execute(
            """
            SELECT cl.blocker_id, l.name AS list_name, l.type AS list_type
            FROM card_links cl
            JOIN cards c ON c.id = cl.blocker_id
            JOIN lists l ON l.id = c.list_id
            WHERE cl.blocked_id = ?
            ORDER BY cl.created_at, cl.blocker_id
            """,
            (str(card_id),),
        ).fetchall()
        return [
            str(row["blocker_id"])
            for row in rows
            if not self._link_done(row["list_name"], row["list_type"])
        ]

    def publish(self, task_id: str, placeholder_id: str, md_text: str) -> None:
        """Replace the placeholder comment body, keeping its id stable."""
        tid = str(task_id or "").strip()
        cid = str(placeholder_id or "").strip()
        now = _now()
        with self._write() as conn:
            self._ensure_card(conn, tid)
            if _ID_RE.fullmatch(cid):
                cursor = conn.execute(
                    """
                    UPDATE comments
                    SET body_text = ?, body_raw = ?, updated_at = ?
                    WHERE id = ? AND card_id = ?
                    """,
                    (str(md_text or ""), str(md_text or ""), now, cid, tid),
                )
                if cursor.rowcount:
                    return
            else:
                cid = _new_id()
            # The placeholder disappeared (or had a non-conforming id): keep
            # the requested id when possible so late links still resolve.
            try:
                self._insert_comment(
                    conn, tid, cid, str(md_text or ""), "bot", self.bot_username
                )
            except sqlite3.IntegrityError:
                self._insert_comment(
                    conn, tid, _new_id(), str(md_text or ""), "bot", self.bot_username
                )

    def post_user_comment(self, task_id: str, text: str) -> None:
        tid = str(task_id or "").strip()
        with self._write() as conn:
            self._ensure_card(conn, tid)
            self._insert_comment(
                conn,
                tid,
                _new_id(),
                str(text or ""),
                "human",
                self.user_username,
            )

    def is_from_bot(
        self, comment: Comment, doer_username: str | None = None
    ) -> bool:
        """Use the stored ``author_kind`` (never a body marker) to classify."""
        kind = getattr(comment, "_author_kind", None)
        if kind is None and comment.id:
            try:
                row = self._conn().execute(
                    "SELECT author_kind FROM comments WHERE id = ?",
                    (str(comment.id),),
                ).fetchone()
            except sqlite3.Error:
                row = None
            kind = row["author_kind"] if row is not None else None
        return str(kind or "").lower() == "bot"

    # --------------------------------------------------------------- labels

    def add_label(self, task_id: str, title: str, color: str) -> None:
        label_title = str(title or "").strip()
        if not label_title:
            return
        tid = str(task_id or "").strip()
        with self._write() as conn:
            card = self._ensure_card(conn, tid)
            board_id = str(card["board_id"])
            row = conn.execute(
                """
                SELECT id FROM labels
                WHERE board_id = ? AND lower(title) = lower(?)
                """,
                (board_id, label_title),
            ).fetchone()
            if row is None:
                now = _now()
                label_id = _new_id()
                max_pos = (
                    conn.execute(
                        "SELECT COALESCE(MAX(position), 0) + 65536 FROM labels WHERE board_id = ?",
                        (board_id,),
                    ).fetchone()[0]
                )
                conn.execute(
                    """
                    INSERT INTO labels
                        (id, board_id, title, color, position, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        label_id,
                        board_id,
                        label_title,
                        str(color or ""),
                        max_pos,
                        now,
                        now,
                    ),
                )
            else:
                label_id = str(row["id"])
            conn.execute(
                "INSERT OR IGNORE INTO card_labels(card_id, label_id, created_at) VALUES (?, ?, ?)",
                (tid, label_id, _now()),
            )

    def attach_session_label(
        self,
        task_id: str,
        session_id: str,
        prefix: str,
        color: str,
        provider: str = "opencode",
    ) -> None:
        """Persist the session ID as an invisible Markdown footer."""
        sid = str(session_id or "").strip()
        if not sid:
            return
        tid = str(task_id or "").strip()
        marker = (
            str(provider or "").strip()
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", str(provider or ""))
            else "kanban"
        )
        tag = f"<!-- {marker}-session:{sid} -->"
        with self._write() as conn:
            self._ensure_card(conn, tid)
            row = conn.execute(
                "SELECT description FROM cards WHERE id = ?", (tid,)
            ).fetchone()
            clean = _strip_session_tags(row["description"] or "")
            new_desc = f"{clean}\n\n{tag}" if clean else tag
            conn.execute(
                "UPDATE cards SET description = ?, updated_at = ? WHERE id = ?",
                (new_desc, _now(), tid),
            )

    def clear_session_label(
        self, task_id: str, provider: str | None = None
    ) -> None:
        """Remove the session footer from the card description (all providers when None)."""
        tid = str(task_id or "").strip()
        if not tid:
            return None
        marker: str | None = None
        if provider is not None:
            raw_marker = str(provider or "").strip()
            marker = (
                raw_marker
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", raw_marker)
                else "kanban"
            )
        tag_re = re.compile(
            r"(?:\n{2,})?<!--\s*([A-Za-z][A-Za-z0-9_-]{0,31})-session:[A-Za-z0-9._-]+\s*-->"
        )
        with self._write() as conn:
            row = conn.execute(
                "SELECT description FROM cards WHERE id = ?", (tid,)
            ).fetchone()
            if row is None:
                return None
            raw = row["description"] or ""

            def _drop(match: re.Match[str]) -> str:
                if marker is not None and match.group(1) != marker:
                    return match.group(0)
                return ""

            new_desc = tag_re.sub(_drop, raw).strip("\n")
            if new_desc == raw:
                return None
            conn.execute(
                "UPDATE cards SET description = ?, updated_at = ? WHERE id = ?",
                (new_desc, _now(), tid),
            )
        return None

    def remove_labels(
        self, task: Task, predicate: Callable[[str], bool]
    ) -> None:
        with self._write() as conn:
            for label in task.labels:
                if label.id == "__desc_session__":
                    continue
                if not predicate(label.title):
                    continue
                conn.execute(
                    "DELETE FROM card_labels WHERE card_id = ? AND label_id = ?",
                    (str(task.id), str(label.id)),
                )

    def label(self, label_id: str) -> dict[str, Any]:
        lid = str(label_id or "").strip()
        row = self._conn().execute(
            "SELECT id, title, color FROM labels WHERE id = ?", (lid,)
        ).fetchone()
        if row is None:
            raise KeyError(f"label {lid} not found")
        return {
            "id": str(row["id"]),
            "title": str(row["title"] or ""),
            "color": str(row["color"] or ""),
        }

    def edit_label(
        self, label_id: str, title: str | None = None, color: str | None = None
    ) -> dict[str, Any]:
        lid = str(label_id or "").strip()
        fields: dict[str, str] = {}
        with self._write() as conn:
            row = conn.execute(
                "SELECT board_id, title FROM labels WHERE id = ?", (lid,)
            ).fetchone()
            if row is None:
                raise KeyError(f"label {lid} not found")
            if title is not None:
                new_title = str(title).strip()
                # Case-only renames are legal; any other collision would hit
                # idx_labels_board_title, so report it as a clear ValueError.
                if new_title.lower() != str(row["title"] or "").strip().lower():
                    clash = conn.execute(
                        """
                        SELECT 1 FROM labels
                        WHERE board_id = ? AND id != ? AND lower(trim(title)) = ?
                        """,
                        (str(row["board_id"]), lid, new_title.lower()),
                    ).fetchone()
                    if clash is not None:
                        raise ValueError("a label with that name already exists")
                fields["title"] = new_title
            if color is not None:
                fields["color"] = str(color)
            if fields:
                fields["updated_at"] = _now()
                assignments = ", ".join(f"{name} = ?" for name in fields)
                conn.execute(
                    f"UPDATE labels SET {assignments} WHERE id = ?",
                    (*fields.values(), lid),
                )
        return self.label(lid)

    def delete_label(self, label_id: str) -> None:
        lid = str(label_id or "").strip()
        with self._write() as conn:
            exists = conn.execute(
                "SELECT 1 FROM labels WHERE id = ?", (lid,)
            ).fetchone()
            if exists is None:
                raise KeyError(f"label {lid} not found")
            # The schema cascades, but detaching explicitly mirrors the purge
            # helper and keeps the intent obvious.
            conn.execute("DELETE FROM card_labels WHERE label_id = ?", (lid,))
            conn.execute("DELETE FROM labels WHERE id = ?", (lid,))

    # ---------------------------------------------------------- list moves

    def move_to(self, task: Task, bucket_name: str) -> bool:
        target = str(bucket_name or "").strip().lower()
        if not target:
            return False
        conn = self._conn()
        row = conn.execute(
            """
            SELECT id FROM lists
            WHERE board_id = ? AND type IN ('active', 'closed')
              AND lower(name) = ?
            ORDER BY position, id
            LIMIT 1
            """,
            (str(task.project_id or ""), target),
        ).fetchone()
        if row is None:
            return False
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE cards SET list_id = ?, position = 65536, updated_at = ? WHERE id = ?",
                (str(row["id"]), _now(), str(task.id)),
            )
            return cursor.rowcount > 0

    def current_bucket(self, task: Task) -> str | None:
        conn = self._conn()
        row = conn.execute(
            """
            SELECT l.name FROM cards c
            JOIN lists l ON l.id = c.list_id
            WHERE c.id = ?
            """,
            (str(task.id),),
        ).fetchone()
        return str(row["name"] or "").strip().lower() if row is not None else None

    def task_url(self, task_id: str) -> str:
        return self._task_url(str(task_id or "").strip())

    # -------------------------------------------------------------- webhook

    def parse_webhook(self, headers: dict[str, str], body: bytes) -> None:
        """Polling-only provider: there are no inbound webhooks."""
        return None

    # ----------------------------------------------------------- checklists

    def _checklist_id(
        self, conn: sqlite3.Connection, card_id: str, list_name: str
    ) -> str | None:
        row = conn.execute(
            """
            SELECT id FROM checklists
            WHERE card_id = ? AND lower(name) = lower(?)
            """,
            (str(card_id), list_name),
        ).fetchone()
        return str(row["id"]) if row is not None else None

    def sync_checklist(
        self,
        task_id: str,
        list_name: str,
        items: list[tuple[str, bool]],
        *,
        replace: bool = False,
    ) -> None:
        """Create/update a named checklist with append/update-or-replace semantics."""
        if not items and not replace:
            return
        tid = str(task_id or "").strip()
        target_name = (str(list_name or "").strip() or "Tasks")[:128]
        with self._write() as conn:
            self._ensure_card(conn, tid)
            now = _now()
            checklist_id = self._checklist_id(conn, tid, target_name)
            if checklist_id is None:
                if not items:
                    return
                checklist_id = _new_id()
                max_pos = (
                    conn.execute(
                        "SELECT COALESCE(MAX(position), 0) + 65536 FROM checklists WHERE card_id = ?",
                        (tid,),
                    ).fetchone()[0]
                )
                conn.execute(
                    """
                    INSERT INTO checklists
                        (id, card_id, name, position, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (checklist_id, tid, target_name, max_pos, now, now),
                )

            existing = conn.execute(
                """
                SELECT * FROM checklist_items
                WHERE checklist_id = ?
                ORDER BY position, id
                """,
                (checklist_id,),
            ).fetchall()
            by_norm: dict[str, sqlite3.Row] = {}
            for item in existing:
                by_norm.setdefault(str(item["text"] or "").strip().lower(), item)
            max_item_pos = max(
                (float(item["position"] or 0) for item in existing), default=0.0
            )

            if replace:
                incoming = {
                    str(raw_name or "").strip()[:1024].lower()
                    for raw_name, _ in items
                    if str(raw_name or "").strip()
                }
                for item in existing:
                    norm = str(item["text"] or "").strip().lower()
                    if norm in incoming:
                        continue
                    conn.execute(
                        "DELETE FROM checklist_items WHERE id = ?",
                        (str(item["id"]),),
                    )
                    by_norm.pop(norm, None)

            for raw_name, is_done in items:
                name = str(raw_name or "").strip()[:1024]
                if not name:
                    continue
                key = name.lower()
                current = by_norm.get(key)
                if current is not None:
                    if bool(current["done"]) != bool(is_done):
                        conn.execute(
                            """
                            UPDATE checklist_items
                            SET done = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (1 if is_done else 0, now, str(current["id"])),
                        )
                    continue
                max_item_pos += 65536
                item_id = _new_id()
                conn.execute(
                    """
                    INSERT INTO checklist_items
                        (id, checklist_id, text, done, position, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        checklist_id,
                        name,
                        1 if is_done else 0,
                        max_item_pos,
                        now,
                        now,
                    ),
                )
                # Avoid adding a duplicate for repeated names in `items`.
                row = conn.execute(
                    "SELECT * FROM checklist_items WHERE id = ?", (item_id,)
                ).fetchone()
                if row is not None:
                    by_norm[key] = row

    def complete_checklists(
        self, task_id: str, list_names: set[str] | None = None
    ) -> int:
        tid = str(task_id or "").strip()
        targets = (
            {str(name or "").strip().lower() for name in list_names}
            if list_names is not None
            else None
        )
        with self._write() as conn:
            rows = conn.execute(
                """
                SELECT i.id, cl.name AS list_name
                FROM checklist_items i
                JOIN checklists cl ON cl.id = i.checklist_id
                WHERE cl.card_id = ? AND i.done = 0
                ORDER BY cl.position, i.position, i.id
                """,
                (tid,),
            ).fetchall()
            ids = [
                str(row["id"])
                for row in rows
                if targets is None or str(row["list_name"] or "").strip().lower() in targets
            ]
            if ids:
                now = _now()
                conn.executemany(
                    "UPDATE checklist_items SET done = 1, updated_at = ? WHERE id = ?",
                    [(now, item_id) for item_id in ids],
                )
            return len(ids)

    def open_checklist_items(
        self, task_id: str, exclude_lists: set[str] | None = None
    ) -> list[str]:
        skip = (
            {str(name or "").strip().lower() for name in exclude_lists}
            if exclude_lists
            else set()
        )
        conn = self._conn()
        rows = conn.execute(
            """
            SELECT i.text, cl.name AS list_name
            FROM checklist_items i
            JOIN checklists cl ON cl.id = i.checklist_id
            WHERE cl.card_id = ? AND i.done = 0
            ORDER BY cl.position, i.position, i.id
            """,
            (str(task_id or ""),),
        ).fetchall()
        return [
            str(row["text"] or "").strip()
            for row in rows
            if str(row["list_name"] or "").strip().lower() not in skip
        ]

    # ---------------------------------------------------------- attachments

    def _attachment_path(self, storage_path: str) -> Path:
        path = Path(storage_path or "")
        return path if path.is_absolute() else self.attachments_dir / path

    def _unlink_attachment_file(self, storage_path: str) -> None:
        """Delete one stored attachment file, refusing paths outside the store.

        A missing file is fine (already cleaned up or never written); any other
        ``OSError`` is logged at warning level so a delete never fails on it.
        Empty values and paths that resolve outside ``attachments_dir`` are
        skipped so a malformed row cannot remove an unrelated file.
        """
        raw = str(storage_path or "").strip()
        if not raw:
            return
        try:
            base = self.attachments_dir.resolve()
            path = self._attachment_path(raw).resolve()
        except (OSError, ValueError):
            log.warning("attachment cleanup: could not resolve %r", raw, exc_info=True)
            return
        if path == base or base not in path.parents:
            log.warning("attachment cleanup: refusing path outside %s: %s", base, path)
            return
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError:
            log.warning("attachment cleanup: could not remove %s", path, exc_info=True)
            return
        try:
            # Per-attachment prefix dirs usually hold siblings; rmdir is a no-op
            # (ENOTEMPTY) unless this attachment was the last one in it.
            path.parent.rmdir()
        except OSError:
            pass

    def _attachment_ui_url(self, attachment_id: str) -> str:
        return (
            "/api/kanban/attachment?id="
            + urllib.parse.quote(str(attachment_id), safe="")
        )

    def upload_attachment(
        self,
        task_id: str,
        file_path: Path,
        name: str | None = None,
        *,
        as_user: bool = False,
    ) -> Attachment | None:
        path = Path(file_path)
        if not path.is_file():
            return None
        raw = path.read_bytes()
        if len(raw) > _attachment_limit():
            log.warning(
                "card %s: attachment %s exceeds the configured size limit",
                task_id,
                path.name,
            )
            return None

        raw_name = str(name or path.name).replace("\\", "/").split("/")[-1].strip()
        display_name = (raw_name or path.name)[:128]
        mime_type = _resolve_attachment_mime(
            display_name, "", path=path, head=raw[:32]
        )
        attachment_id = _new_id()
        parent = self.attachments_dir / attachment_id[:2]
        self._ensure_directory(parent)
        final_path = parent / attachment_id
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{attachment_id}.", dir=parent)
        try:
            with os.fdopen(tmp_fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, final_path)
            os.chmod(final_path, 0o600)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        try:
            with self._write() as conn:
                self._ensure_card(conn, str(task_id or ""))
                conn.execute(
                    """
                    INSERT INTO attachments
                        (id, card_id, name, kind, url, mime_type,
                         size_bytes, storage_path, created_at)
                    VALUES (?, ?, ?, 'file', '', ?, ?, ?, ?)
                    """,
                    (
                        attachment_id,
                        str(task_id or ""),
                        display_name,
                        mime_type,
                        len(raw),
                        str(final_path),
                        _now(),
                    ),
                )
        except BaseException:
            try:
                final_path.unlink()
            except OSError:
                pass
            raise

        return Attachment(
            id=attachment_id,
            name=display_name,
            kind="file",
            url=self._attachment_ui_url(attachment_id),
            mime_type=mime_type,
            size_bytes=len(raw),
            is_image=_is_inline_image(mime_type),
            local_path=path,
        )

    def attachment_bytes(
        self, attachment_id: str, max_bytes: int | None = None
    ) -> tuple[bytes, str, str] | None:
        aid = str(attachment_id or "").strip()
        if not _ID_RE.fullmatch(aid):
            raise ValueError("invalid attachment id")
        conn = self._conn()
        row = conn.execute(
            "SELECT * FROM attachments WHERE id = ?", (aid,)
        ).fetchone()
        if row is None or str(row["kind"] or "") != "file":
            return None
        limit = max_bytes if max_bytes is not None else _attachment_limit()
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = MAX_ATTACHMENT_BYTES
        if int(row["size_bytes"] or 0) > limit:
            raise ValueError("attachment exceeds the maximum allowed size")
        path = self._attachment_path(str(row["storage_path"] or ""))
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if len(data) > limit:
            raise ValueError("attachment exceeds the maximum allowed size")
        mime_type = _resolve_attachment_mime(
            str(row["name"] or ""),
            str(row["mime_type"] or ""),
            head=data[:32],
        )
        filename = str(row["name"] or "") or aid
        return data, mime_type, filename

    def attachment_is_image(self, attachment_id: str) -> bool | None:
        """Best-effort inline-image check for an existing file attachment.

        Returns ``None`` when the id is unknown or the row is not a stored
        file; legacy rows with a generic MIME type are sniffed from a short
        header read so they classify correctly without loading the file.
        """
        aid = str(attachment_id or "").strip()
        if not _ID_RE.fullmatch(aid):
            raise ValueError("invalid attachment id")
        row = self._conn().execute(
            "SELECT * FROM attachments WHERE id = ?", (aid,)
        ).fetchone()
        if row is None or str(row["kind"] or "") != "file":
            return None
        stored = str(row["mime_type"] or "")
        head = b""
        if _is_generic_mime(stored):
            path = self._attachment_path(str(row["storage_path"] or ""))
            try:
                with path.open("rb") as handle:
                    head = handle.read(32)
            except OSError:
                head = b""
        mime_type = _resolve_attachment_mime(
            str(row["name"] or ""), stored, head=head
        )
        return _is_inline_image(mime_type)

    def sync_attachments_in(
        self,
        task_id: str,
        dest_dir: Path,
        max_bytes: int = MAX_ATTACHMENT_BYTES,
    ) -> list[Attachment]:
        conn = self._conn()
        rows = conn.execute(
            """
            SELECT * FROM attachments
            WHERE card_id = ?
            ORDER BY created_at, id
            """,
            (str(task_id or ""),),
        ).fetchall()
        if not rows:
            return []
        limit = int(max_bytes or MAX_ATTACHMENT_BYTES)
        dest = Path(dest_dir)
        results: list[Attachment] = []
        for row in rows:
            aid = str(row["id"])
            name = str(row["name"] or "attachment").strip() or "attachment"
            kind = str(row["kind"] or "file").lower()
            stored_mime = str(row["mime_type"] or "")
            size_bytes = int(row["size_bytes"] or 0)
            if kind == "link":
                results.append(
                    Attachment(
                        id=aid,
                        name=name,
                        kind="link",
                        url=str(row["url"] or ""),
                    )
                )
                continue
            if kind != "file":
                continue
            source = self._attachment_path(str(row["storage_path"] or ""))
            head = b""
            if _is_generic_mime(stored_mime) and source.is_file():
                try:
                    with source.open("rb") as handle:
                        head = handle.read(32)
                except OSError:
                    head = b""
            mime_type = _resolve_attachment_mime(
                name, stored_mime, path=source, head=head
            )
            is_image = _is_inline_image(mime_type)
            if size_bytes > limit:
                log.warning(
                    "card %s: skipping attachment %s (%s, %d bytes > limit)",
                    task_id,
                    aid,
                    name,
                    size_bytes,
                )
                results.append(
                    Attachment(
                        id=aid,
                        name=name,
                        kind="file",
                        url=self._attachment_ui_url(aid),
                        mime_type=mime_type,
                        size_bytes=size_bytes,
                        is_image=is_image,
                        local_path=None,
                    )
                )
                continue

            if not source.is_file():
                results.append(
                    Attachment(
                        id=aid,
                        name=name,
                        kind="file",
                        url=self._attachment_ui_url(aid),
                        mime_type=mime_type,
                        size_bytes=size_bytes,
                        is_image=is_image,
                        local_path=None,
                    )
                )
                continue

            url_name = name
            ext = Path(url_name).suffix or Path(name).suffix
            base_stem = Path(name).stem if Path(name).suffix else name
            filename = f"{aid[-6:]}-{_safe_filename(base_stem, 'attachment')}{ext}"
            dest.mkdir(parents=True, exist_ok=True, mode=0o700)
            local_path = dest / filename
            if not (
                local_path.is_file()
                and local_path.stat().st_size > 0
                and (not size_bytes or local_path.stat().st_size == size_bytes)
            ):
                tmp_path = local_path.with_suffix(local_path.suffix + ".part")
                try:
                    tmp_path.write_bytes(source.read_bytes())
                    os.chmod(tmp_path, 0o600)
                    os.replace(tmp_path, local_path)
                except OSError:
                    log.warning(
                        "card %s: copying attachment %s (%s) failed",
                        task_id,
                        aid,
                        name,
                        exc_info=True,
                    )
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                    local_path = None  # type: ignore[assignment]
            if local_path is not None:
                size_bytes = local_path.stat().st_size
            results.append(
                Attachment(
                    id=aid,
                    name=name,
                    kind="file",
                    url=self._attachment_ui_url(aid),
                    mime_type=mime_type,
                    size_bytes=size_bytes,
                    is_image=is_image,
                    local_path=local_path,
                )
            )
        return results

    # ---------------------------------------------------------- board UI API

    def _link_maps(
        self, conn: sqlite3.Connection, board_id: str
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        """Board-wide ``blocked_by``/``blocks`` maps keyed by card id."""
        bid = str(board_id or "").strip()
        blocked_by: dict[str, list[dict[str, Any]]] = {}
        blocks: dict[str, list[dict[str, Any]]] = {}
        for row in conn.execute(
            """
            SELECT cl.blocker_id, cl.blocked_id,
                   b.title AS blocker_title, bl.name AS blocker_list_name,
                   bl.type AS blocker_list_type,
                   d.title AS blocked_title, dl.name AS blocked_list_name,
                   dl.type AS blocked_list_type
            FROM card_links cl
            JOIN cards b ON b.id = cl.blocker_id
            JOIN lists bl ON bl.id = b.list_id
            JOIN cards d ON d.id = cl.blocked_id
            JOIN lists dl ON dl.id = d.list_id
            WHERE b.board_id = ? AND d.board_id = ?
            ORDER BY cl.created_at, cl.blocker_id, cl.blocked_id
            """,
            (bid, bid),
        ).fetchall():
            blocker = {
                "id": str(row["blocker_id"]),
                "title": row["blocker_title"] or "",
                "list_name": str(row["blocker_list_name"] or ""),
                "done": self._link_done(
                    row["blocker_list_name"], row["blocker_list_type"]
                ),
            }
            blocked = {
                "id": str(row["blocked_id"]),
                "title": row["blocked_title"] or "",
                "list_name": str(row["blocked_list_name"] or ""),
                "done": self._link_done(
                    row["blocked_list_name"], row["blocked_list_type"]
                ),
            }
            blocked_by.setdefault(blocked["id"], []).append(blocker)
            blocks.setdefault(blocker["id"], []).append(blocked)
        return blocked_by, blocks

    def board_snapshot(self, board_id: str) -> dict[str, Any]:
        bid = str(board_id or "").strip()
        if not bid:
            raise ValueError("board_id is required")
        conn = self._conn()
        board = conn.execute(
            "SELECT id, name FROM boards WHERE id = ?", (bid,)
        ).fetchone()
        if board is None:
            raise ValueError(f"board {bid} not found")

        columns = conn.execute(
            f"""
            SELECT l.id, l.name, l.type FROM lists l
            WHERE l.board_id = ? AND l.type IN ('active', 'closed')
              AND NOT ({_RETIRED_NAMES_SQL})
            ORDER BY l.position, l.id
            """,
            (bid,),
        ).fetchall()
        labels = conn.execute(
            """
            SELECT id, title, color FROM labels
            WHERE board_id = ?
            ORDER BY lower(title), id
            """,
            (bid,),
        ).fetchall()
        label_dicts = [
            {
                "id": str(row["id"]),
                "title": str(row["title"] or ""),
                "color": str(row["color"] or ""),
            }
            for row in labels
        ]

        cards = conn.execute(
            f"""
            SELECT c.*, b.name AS board_name,
                   l.name AS list_name, l.type AS list_type
            FROM cards c
            JOIN boards b ON b.id = c.board_id
            JOIN lists l ON l.id = c.list_id
            WHERE c.board_id = ? AND l.type IN ('active', 'closed')
              AND NOT ({_RETIRED_NAMES_SQL})
            ORDER BY l.position, l.id, c.position, c.id
            """,
            (bid,),
        ).fetchall()
        counts = {
            str(row["card_id"]): int(row["total"])
            for row in conn.execute(
                "SELECT card_id, COUNT(*) AS total FROM comments GROUP BY card_id"
            ).fetchall()
        }
        cards_out = [
            self._card_dict(
                row,
                self._label_dicts(conn, str(row["id"])),
                counts.get(str(row["id"]), 0),
            )
            for row in cards
        ]

        blocked_by, blocks = self._link_maps(conn, bid)
        for card_out in cards_out:
            card_out["blocked_by"] = blocked_by.get(str(card_out["id"]), [])
            card_out["blocks"] = blocks.get(str(card_out["id"]), [])

        return {
            "id": str(board["id"]),
            "name": board["name"] or "",
            "columns": [
                {
                    "id": str(row["id"]),
                    "name": str(row["name"] or ""),
                    "type": str(row["type"] or "active"),
                }
                for row in columns
            ],
            "labels": label_dicts,
            "cards": cards_out,
        }

    def card_detail(self, task_id: str) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        if not tid:
            raise ValueError("task_id is required")
        conn = self._conn()
        row = self._card_row(conn, tid)
        if row is None:
            raise ValueError(f"card {tid} not found")

        try:
            from report.markdown import markdown_to_html
        except Exception:  # noqa: BLE001 - description falls back to plain text
            markdown_to_html = None  # type: ignore[assignment]

        comment_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM comments WHERE card_id = ?", (tid,)
            ).fetchone()[0]
        )
        card = self._card_dict(
            row, self._label_dicts(conn, tid), comment_count=comment_count
        )
        card["body_html"] = (
            markdown_to_html(card.get("description") or "")
            if markdown_to_html
            else ""
        )

        comments: list[dict[str, Any]] = []
        for comment in self.get_comments(tid):
            is_bot = self.is_from_bot(comment)
            comments.append(
                {
                    "id": comment.id,
                    "author": comment.author_username,
                    "is_bot": is_bot,
                    "is_self": (not is_bot) if comment.author_username else None,
                    "body_text": comment.body_text,
                    "body_html": (
                        markdown_to_html(comment.body_text)
                        if markdown_to_html
                        else ""
                    ),
                    "created_at": comment.created_at,
                }
            )

        checklist_rows = conn.execute(
            """
            SELECT * FROM checklists
            WHERE card_id = ?
            ORDER BY position, id
            """,
            (tid,),
        ).fetchall()
        checklists: list[dict[str, Any]] = []
        for checklist in checklist_rows:
            items = conn.execute(
                """
                SELECT id, text, done FROM checklist_items
                WHERE checklist_id = ?
                ORDER BY position, id
                """,
                (str(checklist["id"]),),
            ).fetchall()
            checklists.append(
                {
                    "name": checklist["name"] or "",
                    "items": [
                        {
                            "id": str(item["id"]),
                            "text": item["text"] or "",
                            "done": bool(item["done"]),
                        }
                        for item in items
                    ],
                }
            )

        attachments: list[dict[str, Any]] = []
        for attachment in conn.execute(
            """
            SELECT id, name, mime_type, size_bytes, storage_path FROM attachments
            WHERE card_id = ?
            ORDER BY created_at, id
            """,
            (tid,),
        ).fetchall():
            aid = str(attachment["id"])
            stored_mime = str(attachment["mime_type"] or "")
            head = b""
            if _is_generic_mime(stored_mime):
                path = self._attachment_path(str(attachment["storage_path"] or ""))
                try:
                    with path.open("rb") as handle:
                        head = handle.read(32)
                except OSError:
                    head = b""
            mime_type = _resolve_attachment_mime(
                str(attachment["name"] or ""), stored_mime, head=head
            )
            attachments.append(
                {
                    "id": aid,
                    "name": attachment["name"] or "",
                    "is_image": _is_inline_image(mime_type),
                    "size_bytes": int(attachment["size_bytes"] or 0),
                    "url": self._attachment_ui_url(aid),
                }
            )

        card["comments"] = comments
        card["checklists"] = checklists
        card["attachments"] = attachments
        blocked_by, blocks = self._link_maps(conn, str(row["board_id"]))
        card["blocked_by"] = blocked_by.get(tid, [])
        card["blocks"] = blocks.get(tid, [])
        return {"card": card, "session_id": card.get("session_id")}

    def create_card(
        self, board_id: str, list_id: str, title: str, description: str = ""
    ) -> dict[str, Any]:
        bid = str(board_id or "").strip()
        lid = str(list_id or "").strip()
        if not bid or not lid:
            raise ValueError("board_id and list_id are required")
        name = str(title or "").strip()
        if not name:
            raise ValueError("card title is required")

        with self._write() as conn:
            target = conn.execute(
                "SELECT id, board_id FROM lists WHERE id = ?", (lid,)
            ).fetchone()
            if target is None or str(target["board_id"]) != bid:
                raise ValueError("list does not belong to the requested board")
            existing = conn.execute(
                "SELECT COUNT(*), MAX(position) FROM cards WHERE list_id = ?",
                (lid,),
            ).fetchone()
            if int(existing[0] or 0) > 0:
                position = float(existing[1] or 0) + 1
            else:
                position = 65536
            card_id = _new_id()
            now = _now()
            conn.execute(
                """
                INSERT INTO cards
                    (id, board_id, list_id, title, description, position,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    card_id,
                    bid,
                    lid,
                    name,
                    str(description or ""),
                    position,
                    now,
                    now,
                ),
            )
            row = self._card_row(conn, card_id)
        return self._card_dict(row, [])

    def move_card(
        self, task_id: str, list_id: str, position: float | None = None
    ) -> bool:
        tid = str(task_id or "").strip()
        lid = str(list_id or "").strip()
        if not tid or not lid:
            raise ValueError("task_id and list_id are required")
        try:
            target_position = 65536 if position is None else float(position)
        except (TypeError, ValueError):
            raise ValueError("position must be a number") from None
        with self._write() as conn:
            card = conn.execute(
                "SELECT board_id FROM cards WHERE id = ?", (tid,)
            ).fetchone()
            target = conn.execute(
                "SELECT board_id FROM lists WHERE id = ?", (lid,)
            ).fetchone()
            if card is None or target is None:
                return False
            if str(card["board_id"]) != str(target["board_id"]):
                return False
            cursor = conn.execute(
                "UPDATE cards SET list_id = ?, position = ?, updated_at = ? WHERE id = ?",
                (lid, target_position, _now(), tid),
            )
            return cursor.rowcount > 0

    def edit_card(
        self,
        task_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        if not tid:
            raise ValueError("task_id is required")
        payload: dict[str, Any] = {}
        if title is not None:
            if not isinstance(title, str):
                raise TypeError("card title must be a string")
            name = title.strip()
            if not name:
                raise ValueError("card title cannot be empty")
            payload["title"] = name
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM cards WHERE id = ?", (tid,)
            ).fetchone()
            if row is None:
                raise ValueError(f"card {tid} not found")
            if description is not None:
                if not isinstance(description, str):
                    raise TypeError("card description must be a string")
                old = row["description"] or ""
                match = SESSION_TAG_RE.search(old)
                clean = _strip_session_tags(description)
                if match:
                    tag = match.group(0).strip()
                    payload["description"] = f"{clean}\n\n{tag}" if clean else tag
                else:
                    payload["description"] = clean
            if not payload:
                raise ValueError("title or description is required")
            assignments = ", ".join(f"{key} = ?" for key in payload)
            values = list(payload.values()) + [_now(), tid]
            conn.execute(
                f"UPDATE cards SET {assignments}, updated_at = ? WHERE id = ?",
                values,
            )
            row = self._card_row(conn, tid)
        return {
            "id": str(row["id"]),
            "boardId": str(row["board_id"]),
            "listId": str(row["list_id"]),
            "name": row["title"] or "",
            "description": row["description"] or "",
            "position": row["position"],
        }


__all__ = [
    "BuiltinBoard",
    "DONE_LIST_NAMES",
    "MAX_ATTACHMENT_BYTES",
    "RETIRED_LIST_NAMES",
    "STANDARD_COLUMNS",
]
