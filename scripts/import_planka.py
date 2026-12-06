#!/usr/bin/env python3
"""One-time Planka v2 -> SQLite importer.

This is a migration tool, not a board provider.  It talks to a running Planka
instance read-only, fetches every board/list/card/comment/checklist/attachment
and writes the result into the native SQLite board database.  Once the import
has been verified the Planka stack can be removed.

Usage::

    python3 scripts/import_planka.py --dry-run
    python3 scripts/import_planka.py --db ~/.local/share/belphegor/board/board.sqlite3
    python3 scripts/import_planka.py --replace
    python3 scripts/import_planka.py --resume

Credentials are read from ``~/.config/belphegor/config.toml`` (or the process
environment via :mod:`config`):

* ``PLANKA_URL`` (usually ``<public_url>/board``)
* ``PLANKA_API_KEY`` (admin key)
* ``PLANKA_BOT_API_KEY`` (optional; used only to classify bot comments)

Secrets are never printed.

Design notes
------------
* **IDs are preserved verbatim.** Every row is written with the Planka id and
  upserted with ``ON CONFLICT(...) DO UPDATE``.  ``INSERT OR REPLACE`` is never
  used because it would delete/recreate rows and break foreign keys.
* **Dry-run writes nothing.** It does not create the database, directories or
  attachment files.  Attachment bytes in a dry run are the sizes declared by
  Planka; a real run compares the bytes actually downloaded.
* **Attachments are bounded and atomic.** ``--max-attachment-bytes`` (100 MiB
  by default) caps each download; bytes are streamed into a sibling ``.part``
  file and moved into place with :func:`os.replace`.  A single HTTP failure
  (for example a 404 from Planka's file route) is skipped with a warning and
  the attachment row is kept without bytes; ``--strict-attachments`` aborts
  instead.
* **Old attachment links are rewritten at import time** to
  ``/api/kanban/attachment?id=<id>`` (plus ``&inline=1`` for raster images).
  This keeps migrated card descriptions and comments working without depending
  on the report-page rewrite.  Links that do not look like Planka attachments
  are left untouched.
* **The target database is opened through an optional adapter.** If a native
  ``providers/sqlite.py`` already exists and exposes a schema bootstrap, that
  schema is used; otherwise this script creates its own small canonical
  schema.  Table/column aliases let it survive minor naming differences.
* **Verification is mandatory for a real import.** Per-board source and
  destination counts are compared, ``PRAGMA integrity_check`` must return
  ``ok``, and any mismatch exits non-zero.
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # config.py is stdlib-only and owns legacy path resolution
    import config as config_mod
except Exception:  # pragma: no cover - defensive fallback for a detached copy
    config_mod = None  # type: ignore[assignment]

log = logging.getLogger("import_planka")

DEFAULT_MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024
DEFAULT_DB_NAME = "board.sqlite3"
DEFAULT_ATTACHMENTS_DIR = "attachments"
DEFAULT_PLANKA_API_URL = "http://127.0.0.1:3000"

SESSION_TAG_RE = re.compile(
    r"<!--\s*(?:agy|claude|opencode|kanban)-session:([A-Za-z0-9._-]+)\s*-->"
)
# Native Planka attachment URLs: [<origin>[/<prefix>]]/attachments/<id>/download/<name>
_ATTACHMENT_URL_RE = re.compile(
    r"(?P<url>"
    r"(?:https?://[^\s<>()\"']*)?"
    r"(?:/[^\s<>()\"'?#]*)?"
    r"/attachments/(?P<id>[^/\s<>()\"'?#]+)"
    r"(?:/download/[^\s<>()\"'?#]*)?"
    r")"
)
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_RASTER_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif"})
_RASTER_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
)
_LEGACY_BOT_MARKERS = ("🤖 Bridge", "🤖 Claude")

# ---------------------------------------------------------------------------
# Canonical schema (used only when providers/sqlite.py does not create one)
# ---------------------------------------------------------------------------

CANONICAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    position NUMERIC NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS lists (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL,
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'active',
    position NUMERIC NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL,
    list_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    position NUMERIC NOT NULL DEFAULT 0,
    session_id TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS labels (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL,
    name TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '',
    position NUMERIC NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS card_labels (
    card_id TEXT NOT NULL,
    label_id TEXT NOT NULL,
    PRIMARY KEY (card_id, label_id)
);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS comments (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL,
    user_id TEXT,
    author TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    is_bot INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS checklists (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL,
    name TEXT NOT NULL,
    position NUMERIC NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS checklist_items (
    id TEXT PRIMARY KEY,
    checklist_id TEXT NOT NULL,
    name TEXT NOT NULL,
    position NUMERIC NOT NULL DEFAULT 0,
    is_completed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'file',
    mime_type TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    is_image INTEGER NOT NULL DEFAULT 0,
    url TEXT NOT NULL DEFAULT '',
    path TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS lists_board_idx ON lists(board_id);
CREATE INDEX IF NOT EXISTS cards_board_idx ON cards(board_id);
CREATE INDEX IF NOT EXISTS cards_list_idx ON cards(list_id);
CREATE INDEX IF NOT EXISTS comments_card_idx ON comments(card_id);
CREATE INDEX IF NOT EXISTS checklists_card_idx ON checklists(card_id);
CREATE INDEX IF NOT EXISTS checklist_items_list_idx ON checklist_items(checklist_id);
CREATE INDEX IF NOT EXISTS attachments_card_idx ON attachments(card_id);
"""

# Logical entity -> table name candidates (first existing wins).
TABLE_CANDIDATES: dict[str, tuple[str, ...]] = {
    "boards": ("boards", "board"),
    "lists": ("lists", "board_lists", "columns"),
    "cards": ("cards", "board_cards"),
    "labels": ("labels", "board_labels"),
    "card_labels": ("card_labels", "cardlabels", "card_label"),
    "users": ("users", "board_users"),
    "comments": ("comments", "card_comments"),
    "checklists": ("checklists", "task_lists", "checklist_lists", "card_checklists"),
    "checklist_items": (
        "checklist_items",
        "checklist_tasks",
        "task_items",
        "checklist_entries",
        "tasks",
    ),
    "attachments": ("attachments", "card_attachments"),
    "metadata": ("metadata", "meta", "board_meta"),
}

# Logical column -> column name candidates.
COLUMN_CANDIDATES: dict[str, dict[str, tuple[str, ...]]] = {
    "boards": {
        "id": ("id",),
        "name": ("name", "title"),
        "position": ("position", "pos"),
        "created_at": ("created_at", "createdAt"),
        "updated_at": ("updated_at", "updatedAt"),
    },
    "lists": {
        "id": ("id",),
        "board_id": ("board_id", "boardId", "board"),
        "name": ("name", "title"),
        "type": ("type", "list_type", "listType"),
        "position": ("position", "pos"),
        "created_at": ("created_at", "createdAt"),
        "updated_at": ("updated_at", "updatedAt"),
    },
    "cards": {
        "id": ("id",),
        "board_id": ("board_id", "boardId", "board"),
        "list_id": ("list_id", "listId", "list"),
        "title": ("title", "name"),
        "description": ("description", "body"),
        "position": ("position", "pos"),
        "session_id": ("session_id", "sessionId"),
        "created_at": ("created_at", "createdAt"),
        "updated_at": ("updated_at", "updatedAt"),
    },
    "labels": {
        "id": ("id",),
        "board_id": ("board_id", "boardId", "board"),
        "name": ("name", "title"),
        "color": ("color", "colour"),
        "position": ("position", "pos"),
        "created_at": ("created_at", "createdAt"),
        "updated_at": ("updated_at", "updatedAt"),
    },
    "card_labels": {
        "card_id": ("card_id", "cardId", "card"),
        "label_id": ("label_id", "labelId", "label"),
        "created_at": ("created_at", "createdAt"),
    },
    "users": {
        "id": ("id",),
        "username": ("username", "user_name"),
        "name": ("name", "display_name", "displayName"),
        "email": ("email",),
    },
    "comments": {
        "id": ("id",),
        "card_id": ("card_id", "cardId", "card"),
        "user_id": ("user_id", "userId", "user"),
        "author": ("author", "author_username", "username"),
        "text": ("text", "body", "body_text", "content"),
        "body_raw": ("body_raw",),
        "is_bot": ("is_bot", "isBot", "bot"),
        "author_kind": ("author_kind",),
        "created_at": ("created_at", "createdAt"),
        "updated_at": ("updated_at", "updatedAt"),
    },
    "checklists": {
        "id": ("id",),
        "card_id": ("card_id", "cardId", "card"),
        "name": ("name", "title"),
        "position": ("position", "pos"),
        "created_at": ("created_at", "createdAt"),
        "updated_at": ("updated_at", "updatedAt"),
    },
    "checklist_items": {
        "id": ("id",),
        "checklist_id": (
            "checklist_id",
            "checklistId",
            "task_list_id",
            "taskListId",
            "list_id",
        ),
        "name": ("name", "text", "title", "content"),
        "position": ("position", "pos"),
        "is_completed": (
            "is_completed",
            "isCompleted",
            "completed",
            "done",
        ),
        "created_at": ("created_at", "createdAt"),
        "updated_at": ("updated_at", "updatedAt"),
    },
    "attachments": {
        "id": ("id",),
        "card_id": ("card_id", "cardId", "card"),
        "name": ("name", "filename", "file_name"),
        "kind": ("kind", "type"),
        "mime_type": ("mime_type", "mimeType", "content_type", "contentType"),
        "size_bytes": ("size_bytes", "size", "sizeInBytes", "bytes"),
        "is_image": ("is_image", "isImage", "image"),
        "url": ("url",),
        "path": ("path", "local_path", "file_path", "storage_path"),
        "created_at": ("created_at", "createdAt"),
        "updated_at": ("updated_at", "updatedAt"),
    },
    "metadata": {
        "key": ("key", "name"),
        "value": ("value",),
    },
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _position(value: Any, default: int | float = 0) -> int | float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return int(number) if number.is_integer() else number


def _timestamp(value: Any) -> str | None:
    text = _text(value).strip()
    return text or None


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _is_bridge_public_url(url: str) -> bool:
    """True when ``url`` is the bridge's public ``/board`` mount, not Planka."""
    parsed = urllib.parse.urlsplit(url or "")
    path = parsed.path.rstrip("/")
    try:
        port = parsed.port
    except ValueError:
        port = None
    return path == "/board" or path.endswith("/board") or port == 8787


def resolve_planka_api_url(
    configured_url: str, explicit: str | None = None
) -> str:
    """Return the Planka *API origin* to query.

    ``PLANKA_URL`` in config.toml is the public bridge URL
    (``http://host:8787/board``); Planka itself listens on
    ``http://127.0.0.1:3000``.  An explicit ``--planka-api`` /
    ``PLANKA_API_URL`` always wins.  Otherwise a bridge-style URL maps to the
    local Planka origin, and any other URL is used as configured.
    """
    chosen = _text(explicit).strip()
    if chosen:
        return chosen.rstrip("/")
    raw = _text(configured_url).strip()
    if not raw:
        return DEFAULT_PLANKA_API_URL
    if _is_bridge_public_url(raw):
        return DEFAULT_PLANKA_API_URL
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme and parsed.netloc:
        path = parsed.path.rstrip("/")
        if path.endswith("/api"):
            path = path[: -len("/api")]
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, path, "", "")
        ).rstrip("/")
    return raw.rstrip("/")



def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _is_raster(mime: str, name: str = "", image_data: Any = None) -> bool:
    base = _text(mime).lower().split(";")[0].strip()
    if base:
        return base in _RASTER_MIMES
    suffix = Path(name).suffix.lower()
    if suffix:
        return suffix in _RASTER_SUFFIXES
    return bool(image_data)


def _safe_filename(name: str, fallback: str = "attachment") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._")
    return cleaned[:120] or fallback


def _split_included(payload: Any) -> dict[str, list[dict[str, Any]]]:
    included = (payload or {}).get("included") if isinstance(payload, dict) else None
    out: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(included, dict):
        return out
    for key, value in included.items():
        if isinstance(value, list):
            out[key] = [item for item in value if isinstance(item, dict)]
    return out


# ---------------------------------------------------------------------------
# Planka HTTP client
# ---------------------------------------------------------------------------


class ImportError_(RuntimeError):
    """Raised for an expected import failure (bad credentials, missing data...)."""


class AttachmentDownloadError(ImportError_):
    """A single attachment could not be downloaded (skippable unless strict)."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class PlankaClient:
    """Minimal read-only Planka API client.

    The importer never imports :mod:`providers.planka`; this keeps the migration
    tool usable after the Planka provider is deleted.
    """

    def __init__(
        self,
        url: str,
        api_key: str,
        bot_api_key: str | None = None,
        *,
        public_url: str | None = None,
        timeout: float = 30.0,
        max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
    ) -> None:
        parsed = urllib.parse.urlsplit(url or "")
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ImportError_("PLANKA_API_URL must be an http(s) URL")
        path = parsed.path.rstrip("/")
        if path.endswith("/api"):
            self.api_base = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, path, "", "")
            )
        else:
            self.api_base = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, path + "/api", "", "")
            )
        public_parsed = urllib.parse.urlsplit(public_url or "")
        self.public_prefix = public_parsed.path.rstrip("/") if public_parsed.netloc else path
        self.origin = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, "", "", "")
        )
        self.api_key = api_key
        self.bot_api_key = bot_api_key or None
        self.bot_user: dict[str, Any] = {}
        self.timeout = timeout
        self.max_attachment_bytes = max_attachment_bytes

    # -- JSON API ---------------------------------------------------------

    def call(
        self,
        method: str,
        path: str,
        *,
        key: str | None = None,
        attempts: int = 3,
    ) -> Any:
        url = self.api_base + path
        headers = {
            "X-Api-Key": key or self.api_key,
            "Accept": "application/json",
        }
        body = None
        request = urllib.request.Request(
            url, method=method, data=body, headers=headers
        )
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                return json.loads(raw, strict=False) if raw else None
            except urllib.error.HTTPError as exc:
                last = exc
                if exc.code < 500 or attempt == attempts - 1:
                    raise ImportError_(
                        f"Planka {method} {path} failed with HTTP {exc.code}"
                    ) from None
                time.sleep(0.3 * 2**attempt)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = exc
                if attempt == attempts - 1:
                    raise ImportError_(
                        f"Planka {method} {path} failed: {exc}"
                    ) from None
                time.sleep(0.3 * 2**attempt)
        raise ImportError_(f"Planka {method} {path} failed: {last}")

    def users_me(self, key: str | None = None) -> dict[str, Any]:
        payload = self.call("GET", "/users/me", key=key) or {}
        item = payload.get("item") if isinstance(payload, dict) else None
        return item if isinstance(item, dict) else {}

    # -- Attachments ------------------------------------------------------

    def _download_url(self, attachment: dict[str, Any]) -> str:
        data = _as_mapping(attachment.get("data"))
        raw_url = _text(data.get("url"))
        parsed = urllib.parse.urlsplit(raw_url)
        path = parsed.path
        prefix = self.public_prefix
        if prefix and (path == prefix or path.startswith(prefix + "/")):
            path = path[len(prefix) :]
        if not path:
            aid = _text(attachment.get("id"))
            path = f"/attachments/{aid}/download/{aid}"
        if not path.startswith("/"):
            path = "/" + path
        url = self.origin + path
        if parsed.query:
            url += "?" + parsed.query
        # Only the configured Planka host may be contacted.
        final = urllib.parse.urlsplit(url)
        expect = urllib.parse.urlsplit(self.origin)
        if final.scheme not in ("http", "https") or final.netloc != expect.netloc:
            raise AttachmentDownloadError(
                f"attachment {_text(attachment.get('id'))!r} points off the Planka host"
            )
        return url

    def download_attachment(self, attachment: dict[str, Any]) -> bytes:
        url = self._download_url(attachment)
        declared = _attachment_declared_size(attachment)
        if declared > self.max_attachment_bytes:
            raise ImportError_(
                f"attachment {_text(attachment.get('id'))!r} declares {declared} bytes, "
                f"above --max-attachment-bytes={self.max_attachment_bytes}"
            )
        request = urllib.request.Request(
            url,
            headers={"X-Api-Key": self.api_key},
            method="GET",
        )
        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            response = opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise AttachmentDownloadError(
                    f"attachment {_text(attachment.get('id'))!r} redirected off-host"
                ) from None
            raise AttachmentDownloadError(
                f"attachment {_text(attachment.get('id'))!r} download failed with HTTP {exc.code}"
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AttachmentDownloadError(
                f"attachment {_text(attachment.get('id'))!r} download failed: {exc}"
            ) from None
        with response:
            content = response.read(self.max_attachment_bytes + 1)
        if len(content) > self.max_attachment_bytes:
            raise ImportError_(
                f"attachment {_text(attachment.get('id'))!r} exceeds "
                f"--max-attachment-bytes={self.max_attachment_bytes}"
            )
        return content


def _attachment_declared_size(attachment: dict[str, Any]) -> int:
    for source in (_as_mapping(attachment.get("data")), attachment):
        for key in ("size", "sizeInBytes", "size_bytes", "bytes"):
            value = source.get(key)
            if value is None:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return 0


# ---------------------------------------------------------------------------
# Source collection
# ---------------------------------------------------------------------------


@dataclass
class CardRecord:
    raw: dict[str, Any]
    label_ids: list[str] = field(default_factory=list)
    comments: list[dict[str, Any]] = field(default_factory=list)
    checklists: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    attachments: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class BoardRecord:
    raw: dict[str, Any]
    lists: list[dict[str, Any]] = field(default_factory=list)
    labels: list[dict[str, Any]] = field(default_factory=list)
    cards: list[CardRecord] = field(default_factory=list)
    users: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return _text(self.raw.get("id"))

    @property
    def name(self) -> str:
        return _text(self.raw.get("name"))

    def source_counts(self, *, dry_run: bool) -> dict[str, int]:
        cards = len(self.cards)
        comments = sum(len(card.comments) for card in self.cards)
        items = sum(len(card.items) for card in self.cards)
        attachments = sum(len(card.attachments) for card in self.cards)
        checklists = sum(len(card.checklists) for card in self.cards)
        skipped = 0 if dry_run else sum(
            1
            for card in self.cards
            for att in card.attachments
            if att.get("_skipped")
        )
        if dry_run:
            byte_count = sum(
                _attachment_declared_size(att)
                for card in self.cards
                for att in card.attachments
                if _text(att.get("type") or "file") != "link"
            )
        else:
            byte_count = sum(
                int(att.get("_downloaded_size") or 0)
                for card in self.cards
                for att in card.attachments
                if _text(att.get("_kind") or att.get("type") or "file") != "link"
            )
        return {
            "lists": len(self.lists),
            "labels": len(self.labels),
            "cards": cards,
            "comments": comments,
            "checklists": checklists,
            "checklist_items": items,
            "attachments": attachments,
            "attachments_skipped": skipped,
            "bytes": byte_count,
        }


def _fetch_boards(client: PlankaClient) -> list[dict[str, Any]]:
    payload = client.call("GET", "/projects") or {}
    included = _split_included(payload)
    boards = included.get("boards") or []
    if boards:
        return boards
    # Fallback for older/newer payload shapes.
    out: list[dict[str, Any]] = []
    for project in (payload.get("items") if isinstance(payload, dict) else None) or []:
        if not isinstance(project, dict):
            continue
        for board in project.get("boards") or []:
            if isinstance(board, dict):
                out.append(board)
    if out:
        return out
    if isinstance(payload, dict) and isinstance(payload.get("item"), dict):
        return [payload["item"]]
    return []


def _fetch_board_bundle(
    client: PlankaClient, board_id: str
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    payload = client.call("GET", f"/boards/{board_id}") or {}
    item = payload.get("item") if isinstance(payload, dict) else {}
    return (item if isinstance(item, dict) else {}, _split_included(payload))


def _collect_board(
    client: PlankaClient,
    board_summary: dict[str, Any],
    *,
    allowed_types: set[str],
    bot_username: str,
    bot_markers: Iterable[str],
    bot_user_id: str | None,
) -> BoardRecord:
    board_id = _text(board_summary.get("id"))
    if not board_id:
        raise ImportError_("a Planka board has no id")
    item, included = _fetch_board_bundle(client, board_id)
    raw = dict(board_summary)
    raw.update({k: v for k, v in item.items() if v is not None})

    users: dict[str, dict[str, Any]] = {}
    bot_user = getattr(client, "bot_user", {}) or {}
    if isinstance(bot_user, dict) and _text(bot_user.get("id")):
        users[_text(bot_user.get("id"))] = bot_user
    for user in included.get("users") or []:
        uid = _text(user.get("id"))
        if uid:
            users[uid] = user

    lists = [
        lst
        for lst in included.get("lists") or []
        if _text(lst.get("type") or "active") in allowed_types
    ]
    lists_by_id = {_text(lst.get("id")): lst for lst in lists if _text(lst.get("id"))}
    list_ids = set(lists_by_id)

    labels = [lbl for lbl in included.get("labels") or [] if _text(lbl.get("id"))]
    labels_by_id = {_text(lbl.get("id")): lbl for lbl in labels}

    card_labels: dict[str, list[str]] = {}
    for link in included.get("cardLabels") or []:
        card_id = _text(link.get("cardId"))
        label_id = _text(link.get("labelId"))
        if card_id and label_id:
            card_labels.setdefault(card_id, []).append(label_id)

    task_lists_by_card: dict[str, list[dict[str, Any]]] = {}
    tasks_by_list: dict[str, list[dict[str, Any]]] = {}
    attachments_by_card: dict[str, list[dict[str, Any]]] = {}

    def add_checklist_data(payload_included: dict[str, list[dict[str, Any]]]) -> None:
        for task_list in payload_included.get("taskLists") or []:
            tl_id = _text(task_list.get("id"))
            card_id = _text(task_list.get("cardId"))
            if tl_id and card_id:
                task_lists_by_card.setdefault(card_id, []).append(task_list)
        for task in payload_included.get("tasks") or []:
            tl_id = _text(task.get("taskListId"))
            if tl_id:
                tasks_by_list.setdefault(tl_id, []).append(task)
        for attachment in payload_included.get("attachments") or []:
            card_id = _text(attachment.get("cardId"))
            if card_id:
                attachments_by_card.setdefault(card_id, []).append(attachment)

    add_checklist_data(included)
    bundle_complete = (
        "taskLists" in included
        and "tasks" in included
        and "attachments" in included
        and all(_text(tl.get("cardId")) for tl in included.get("taskLists") or [])
    )

    raw_cards = [
        card
        for card in included.get("cards") or []
        if _text(card.get("listId")) in list_ids
    ]

    cards: list[CardRecord] = []
    for raw_card in raw_cards:
        card_id = _text(raw_card.get("id"))
        if not card_id:
            continue
        card_data = dict(raw_card)
        if not bundle_complete:
            detail = client.call("GET", f"/cards/{card_id}") or {}
            detail_item = detail.get("item") if isinstance(detail, dict) else None
            if isinstance(detail_item, dict):
                card_data.update(detail_item)
            detail_included = _split_included(detail)
            for user in detail_included.get("users") or []:
                uid = _text(user.get("id"))
                if uid:
                    users[uid] = user
            add_checklist_data(detail_included)

        comments_payload = client.call("GET", f"/cards/{card_id}/comments") or {}
        comment_items = (
            comments_payload.get("items")
            if isinstance(comments_payload, dict)
            else None
        ) or []
        comment_included = _split_included(comments_payload)
        for user in comment_included.get("users") or []:
            uid = _text(user.get("id"))
            if uid:
                users[uid] = user
        comments: list[dict[str, Any]] = []
        for comment in comment_items:
            if not isinstance(comment, dict):
                continue
            comment = dict(comment)
            user_id = _text(comment.get("userId"))
            embedded_user = _as_mapping(comment.get("user"))
            if embedded_user:
                uid = _text(embedded_user.get("id"))
                if uid:
                    users.setdefault(uid, embedded_user)
            author_user = users.get(user_id) or embedded_user
            author = (
                _text(author_user.get("username"))
                or _text(author_user.get("name"))
                or _text(comment.get("authorUsername"))
            )
            body = _text(comment.get("text") or comment.get("body"))
            is_bot = (
                (bool(user_id) and user_id == bot_user_id)
                or (bool(author) and author == bot_username)
                or any(marker and marker in body for marker in bot_markers)
            )
            comments.append(
                {
                    **comment,
                    "author": author,
                    "user_id": user_id,
                    "text": body,
                    "is_bot": is_bot,
                }
            )

        task_lists = task_lists_by_card.get(card_id, [])
        items: list[dict[str, Any]] = []
        for task_list in task_lists:
            items.extend(tasks_by_list.get(_text(task_list.get("id")), []))
        attachments = attachments_by_card.get(card_id, [])

        cards.append(
            CardRecord(
                raw=card_data,
                label_ids=list(dict.fromkeys(card_labels.get(card_id, []))),
                comments=comments,
                checklists=task_lists,
                items=items,
                attachments=attachments,
            )
        )

    return BoardRecord(raw=raw, lists=lists, labels=labels, cards=cards, users=users)


# ---------------------------------------------------------------------------
# SQLite schema adapter / writer
# ---------------------------------------------------------------------------


class Schema:
    """Resolve logical tables/columns and upsert rows against an existing schema."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.tables: dict[str, str | None] = {}
        self.columns: dict[str, dict[str, str]] = {}
        self._reload()

    def _reload(self) -> None:
        rows = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        existing = {_text(row[0]).lower(): _text(row[0]) for row in rows}
        self.tables = {}
        self.columns = {}
        for entity, candidates in TABLE_CANDIDATES.items():
            table = next((existing[c] for c in candidates if c in existing), None)
            self.tables[entity] = table
            if table is None:
                self.columns[entity] = {}
                continue
            info = self.conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            self.columns[entity] = {
                _text(row[1]).lower(): _text(row[1]) for row in info
            }

    def table(self, entity: str) -> str | None:
        return self.tables.get(entity)

    def column(self, entity: str, logical: str) -> str | None:
        columns = self.columns.get(entity) or {}
        for candidate in COLUMN_CANDIDATES[entity][logical]:
            actual = columns.get(candidate.lower())
            if actual:
                return actual
        return None

    def _mapped_row(self, entity: str, values: dict[str, Any]) -> dict[str, Any]:
        mapped: dict[str, Any] = {}
        for logical, value in values.items():
            if logical not in COLUMN_CANDIDATES[entity]:
                continue
            actual = self.column(entity, logical)
            if actual:
                mapped[actual] = value
        # Some native schemas store the bot flag as a kind rather than a bool.
        if entity == "comments":
            kind_column = self.column("comments", "author_kind")
            if kind_column and "is_bot" in values:
                mapped[kind_column] = "bot" if values.get("is_bot") else "human"
        return mapped

    def upsert(
        self,
        entity: str,
        values: dict[str, Any],
        *,
        conflict: tuple[str, ...] = ("id",),
    ) -> None:
        table = self.table(entity)
        if table is None:
            raise ImportError_(f"target database has no {entity} table")
        row = self._mapped_row(entity, values)
        if not row:
            return
        conflict_columns: list[str] = []
        for logical in conflict:
            actual = self.column(entity, logical)
            if actual is None:
                raise ImportError_(
                    f"target table {table!r} has no conflict column for {logical!r}"
                )
            conflict_columns.append(actual)
        columns = list(row)
        placeholders = ", ".join("?" for _ in columns)
        column_sql = ", ".join(f'"{column}"' for column in columns)
        conflict_sql = ", ".join(f'"{column}"' for column in conflict_columns)
        updates = [column for column in columns if column not in conflict_columns]
        if updates:
            update_sql = ", ".join(
                f'"{column}" = excluded."{column}"' for column in updates
            )
            sql = (
                f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholders}) '
                f"ON CONFLICT ({conflict_sql}) DO UPDATE SET {update_sql}"
            )
        else:
            sql = (
                f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholders}) '
                f"ON CONFLICT ({conflict_sql}) DO NOTHING"
            )
        self.conn.execute(sql, [row[column] for column in columns])

    def count(self, entity: str) -> int:
        table = self.table(entity)
        if table is None:
            return 0
        return int(self.conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])

    def existing_ids(
        self, entity: str, ids: Iterable[str], chunk_size: int = 500
    ) -> set[str]:
        table = self.table(entity)
        id_column = self.column(entity, "id")
        if table is None or id_column is None:
            return set()
        wanted = [str(i) for i in ids]
        found: set[str] = set()
        for start in range(0, len(wanted), chunk_size):
            chunk = wanted[start : start + chunk_size]
            if not chunk:
                continue
            placeholders = ", ".join("?" for _ in chunk)
            rows = self.conn.execute(
                f'SELECT "{id_column}" FROM "{table}" '
                f'WHERE "{id_column}" IN ({placeholders})',
                chunk,
            ).fetchall()
            found.update(_text(row[0]) for row in rows)
        return found


def _try_provider_schema(conn: sqlite3.Connection, db_path: Path) -> bool:
    """Optionally initialise a concurrently-added native provider schema.

    Nothing here is required: if ``providers/sqlite.py`` is absent or does not
    expose a recognised bootstrap hook, the importer creates its canonical
    schema instead.
    """
    try:
        module = importlib.import_module("providers.sqlite")
    except Exception:
        return False
    for name in (
        "ensure_schema",
        "init_schema",
        "create_schema",
        "initialize_schema",
        "init_db",
    ):
        function = getattr(module, name, None)
        if not callable(function):
            continue
        for args in ((conn,), (db_path,)):
            try:
                function(*args)
            except TypeError:
                continue
            except Exception:
                log.debug("provider schema hook %s failed", name, exc_info=True)
                return False
            return True
        return False
    for name in ("SCHEMA", "SCHEMA_SQL", "DDL"):
        schema = getattr(module, name, None)
        if isinstance(schema, str) and schema.strip():
            conn.executescript(schema)
            return True
    return False


def _open_database(db_path: Path) -> tuple[sqlite3.Connection, Schema]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        db_path.parent.chmod(0o700)
    except OSError:
        pass
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    _try_provider_schema(conn, db_path)
    schema = Schema(conn)
    if schema.table("boards") is None:
        conn.executescript(CANONICAL_SCHEMA)
        schema = Schema(conn)
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    return conn, schema


def _open_readonly(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    uri = f"file:{urllib.parse.quote(str(db_path))}?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return None


def _target_is_empty(db_path: Path) -> bool:
    conn = _open_readonly(db_path)
    if conn is None:
        return True
    try:
        schema = Schema(conn)
        for entity in ("boards", "lists", "cards", "labels", "comments", "checklists", "checklist_items", "attachments"):
            if schema.count(entity) > 0:
                return False
        return True
    finally:
        conn.close()


def _clear_target(schema: Schema) -> None:
    """Delete all board rows in child-first order (never drops the schema)."""
    for entity in (
        "attachments",
        "checklist_items",
        "checklists",
        "comments",
        "card_labels",
        "cards",
        "labels",
        "lists",
        "boards",
    ):
        table = schema.table(entity)
        if table:
            schema.conn.execute(f'DELETE FROM "{table}"')


# ---------------------------------------------------------------------------
# Attachment handling
# ---------------------------------------------------------------------------


def _store_attachment_bytes(
    attachments_dir: Path,
    attachment_id: str,
    name: str,
    content: bytes,
) -> Path:
    attachments_dir.mkdir(parents=True, exist_ok=True)
    try:
        attachments_dir.chmod(0o700)
    except OSError:
        pass
    safe_name = _safe_filename(name, "attachment")
    filename = f"{attachment_id}-{safe_name}"
    target = attachments_dir / filename
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", dir=str(attachments_dir)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def _prepare_attachments(
    client: PlankaClient,
    board: BoardRecord,
    *,
    attachments_dir: Path,
    resume: bool,
    dry_run: bool,
    strict: bool = False,
) -> None:
    """Download and attach byte/path metadata to each attachment dict.

    A single unreadable attachment (typically a 404 from Planka's file route)
    is skipped with a warning; the row is still imported with no storage path,
    so ``attachment_bytes`` returns ``None`` instead of breaking the whole
    migration.  ``strict=True`` restores the abort-on-first-failure behavior.
    """
    for card in board.cards:
        for attachment in card.attachments:
            kind = _text(attachment.get("type") or "file").lower()
            data = _as_mapping(attachment.get("data"))
            attachment["_kind"] = kind
            attachment["_mime"] = _text(data.get("mimeType"))
            attachment["_source_url"] = _text(data.get("url"))
            attachment["_is_image"] = _is_raster(
                attachment["_mime"], _text(attachment.get("name")), data.get("image")
            )
            attachment["_declared_size"] = _attachment_declared_size(attachment)
            attachment["_imported_size"] = attachment["_declared_size"]
            attachment["_downloaded_size"] = (
                attachment["_declared_size"] if kind != "link" else 0
            )
            attachment["_stored_size"] = attachment["_downloaded_size"]
            attachment["_skipped"] = False
            if kind == "link":
                continue
            if dry_run:
                continue
            attachment_id = _text(attachment.get("id"))
            name = _text(attachment.get("name") or attachment_id)
            existing = attachments_dir / f"{attachment_id}-{_safe_filename(name, 'attachment')}"
            if (
                resume
                and existing.is_file()
                and existing.stat().st_size > 0
                and (
                    attachment["_declared_size"] == 0
                    or existing.stat().st_size == attachment["_declared_size"]
                )
            ):
                size = existing.stat().st_size
                attachment["_imported_size"] = size
                attachment["_downloaded_size"] = size
                attachment["_stored_size"] = size
                attachment["_path"] = str(existing)
                continue
            try:
                content = client.download_attachment(attachment)
            except AttachmentDownloadError as exc:
                if strict:
                    raise
                log.warning("skipping attachment: %s", exc)
                attachment["_skipped"] = True
                attachment["_downloaded_size"] = 0
                attachment["_imported_size"] = 0
                # Keep Planka's declared size for the UI even though no bytes
                # could be read (the provider serves None for a missing file).
                attachment["_stored_size"] = attachment["_declared_size"]
                attachment["_path"] = ""
                continue
            target = _store_attachment_bytes(attachments_dir, attachment_id, name, content)
            attachment["_imported_size"] = len(content)
            attachment["_downloaded_size"] = len(content)
            attachment["_stored_size"] = len(content)
            attachment["_path"] = str(target)


def _rewrite_attachment_links(
    text: str, attachments_by_id: dict[str, dict[str, Any]]
) -> str:
    if not text or "/attachments/" not in text:
        return text

    def replace(match: re.Match[str]) -> str:
        raw_id = urllib.parse.unquote(match.group("id") or "")
        if not _SAFE_ID_RE.fullmatch(raw_id):
            return match.group(0)
        attachment = attachments_by_id.get(raw_id) or {}
        is_image = bool(attachment.get("_is_image"))
        if not attachment:
            suffix = Path(
                urllib.parse.urlsplit(match.group(0)).path
            ).suffix.lower()
            is_image = suffix in _RASTER_SUFFIXES
        query = {"id": raw_id}
        if is_image:
            query["inline"] = "1"
        return "/api/kanban/attachment?" + urllib.parse.urlencode(query)

    return _ATTACHMENT_URL_RE.sub(replace, text)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _write_board(
    conn: sqlite3.Connection,
    schema: Schema,
    board: BoardRecord,
    *,
    dry_run: bool,
) -> None:
    if dry_run:
        return
    board_id = board.id
    board_row = board.raw
    now = _now_iso()

    def created(value: Any) -> str:
        return _timestamp(value) or now

    schema.upsert(
        "boards",
        {
            "id": board_id,
            "name": board.name or board_id,
            "position": _position(board_row.get("position")),
            "created_at": created(board_row.get("createdAt")),
            "updated_at": created(board_row.get("updatedAt")),
        },
    )

    # The built-in schema classifies comments by author, not by a users table,
    # so only write users when the target actually has one.
    if schema.table("users") is not None:
        for user in board.users.values():
            uid = _text(user.get("id"))
            if not uid:
                continue
            schema.upsert(
                "users",
                {
                    "id": uid,
                    "username": _text(user.get("username")),
                    "name": _text(user.get("name")),
                    "email": _text(user.get("email")),
                },
            )

    for lst in board.lists:
        schema.upsert(
            "lists",
            {
                "id": _text(lst.get("id")),
                "board_id": board_id,
                "name": _text(lst.get("name")),
                "type": _text(lst.get("type") or "active"),
                "position": _position(lst.get("position")),
                "created_at": created(lst.get("createdAt")),
                "updated_at": created(lst.get("updatedAt")),
            },
        )

    for label in board.labels:
        schema.upsert(
            "labels",
            {
                "id": _text(label.get("id")),
                "board_id": board_id,
                "name": _text(label.get("name")),
                "color": _text(label.get("color")),
                "position": _position(label.get("position")),
                "created_at": created(label.get("createdAt")),
                "updated_at": created(label.get("updatedAt")),
            },
        )

    attachments_by_id: dict[str, dict[str, Any]] = {}
    for card in board.cards:
        for attachment in card.attachments:
            aid = _text(attachment.get("id"))
            if aid:
                attachments_by_id[aid] = attachment

    for card in board.cards:
        raw_card = card.raw
        card_id = _text(raw_card.get("id"))
        if not card_id:
            continue
        description = _text(raw_card.get("description"))
        description = _rewrite_attachment_links(description, attachments_by_id)
        session_match = SESSION_TAG_RE.search(description)
        schema.upsert(
            "cards",
            {
                "id": card_id,
                "board_id": board_id,
                "list_id": _text(raw_card.get("listId")),
                "title": _text(raw_card.get("name")),
                "description": description,
                "position": _position(raw_card.get("position")),
                "session_id": session_match.group(1) if session_match else None,
                "created_at": created(raw_card.get("createdAt")),
                "updated_at": created(raw_card.get("updatedAt")),
            },
        )
        for label_id in card.label_ids:
            schema.upsert(
                "card_labels",
                {
                    "card_id": card_id,
                    "label_id": label_id,
                    "created_at": now,
                },
                conflict=("card_id", "label_id"),
            )

        for comment in card.comments:
            body = _rewrite_attachment_links(_text(comment.get("text")), attachments_by_id)
            schema.upsert(
                "comments",
                {
                    "id": _text(comment.get("id")),
                    "card_id": card_id,
                    "user_id": _text(comment.get("user_id")) or None,
                    "author": _text(comment.get("author")),
                    "text": body,
                    "body_raw": body,
                    "is_bot": 1 if comment.get("is_bot") else 0,
                    "created_at": created(comment.get("createdAt")),
                    "updated_at": created(comment.get("updatedAt")),
                },
            )

        for checklist_index, checklist in enumerate(card.checklists):
            checklist_id = _text(checklist.get("id"))
            if not checklist_id:
                continue
            schema.upsert(
                "checklists",
                {
                    "id": checklist_id,
                    "card_id": card_id,
                    "name": _text(checklist.get("name")),
                    "position": _position(
                        checklist.get("position"),
                        (checklist_index + 1) * 65536,
                    ),
                    "created_at": created(checklist.get("createdAt")),
                    "updated_at": created(checklist.get("updatedAt")),
                },
            )

        for item_index, item in enumerate(card.items):
            checklist_id = _text(item.get("taskListId"))
            if not checklist_id:
                continue
            schema.upsert(
                "checklist_items",
                {
                    "id": _text(item.get("id")),
                    "checklist_id": checklist_id,
                    "name": _text(item.get("name")),
                    "position": _position(
                        item.get("position"), (item_index + 1) * 65536
                    ),
                    "is_completed": 1 if item.get("isCompleted") else 0,
                    "created_at": created(item.get("createdAt")),
                    "updated_at": created(item.get("updatedAt")),
                },
            )

        for attachment in card.attachments:
            aid = _text(attachment.get("id"))
            if not aid:
                continue
            kind = _text(attachment.get("_kind") or "file")
            canonical_url = f"/api/kanban/attachment?id={urllib.parse.quote(aid, safe='')}"
            schema.upsert(
                "attachments",
                {
                    "id": aid,
                    "card_id": card_id,
                    "name": _text(attachment.get("name") or aid),
                    "kind": kind,
                    "mime_type": _text(attachment.get("_mime")),
                    "size_bytes": int(
                        attachment.get("_stored_size")
                        if attachment.get("_stored_size") is not None
                        else attachment.get("_imported_size") or 0
                    ),
                    "is_image": 1 if attachment.get("_is_image") else 0,
                    "url": (
                        _text(attachment.get("_source_url"))
                        if kind == "link"
                        else canonical_url
                    ),
                    "path": _text(attachment.get("_path")),
                    "created_at": created(attachment.get("createdAt")),
                    "updated_at": created(attachment.get("updatedAt")),
                },
            )


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def _scoped_count(
    schema: Schema,
    entity: str,
    board_id: str,
    source_ids: list[str],
) -> int | None:
    """Count rows of ``entity`` belonging to one board.

    Returns ``None`` when the target schema cannot express the join; callers
    then fall back to checking that every source id exists.
    """
    table = schema.table(entity)
    if table is None:
        return 0
    cards = schema.table("cards")
    cards_board = schema.column("cards", "board_id") if cards else None
    cards_list = schema.column("cards", "list_id") if cards else None
    lists = schema.table("lists")
    lists_board = schema.column("lists", "board_id") if lists else None
    list_id_col = schema.column("lists", "id") if lists else None
    card_id_col = schema.column("cards", "id") if cards else None

    def card_join(alias: str) -> tuple[str, str, list[Any]] | None:
        if not cards or not card_id_col:
            return None
        if cards_board:
            return "", f'"{alias}"."{cards_board}" = ?', [board_id]
        if cards_list and lists and lists_board and list_id_col:
            join = (
                f' JOIN "{lists}" bl ON "{alias}"."{cards_list}" = bl."{list_id_col}"'
            )
            return join, f'bl."{lists_board}" = ?', [board_id]
        return None

    if entity == "cards":
        scope = card_join("cards")
        if scope is None:
            return None
        join, where, params = scope
        sql = f'SELECT COUNT(*) FROM "{table}" cards{join} WHERE {where}'
        return int(schema.conn.execute(sql, params).fetchone()[0])

    if entity in ("comments", "checklists", "attachments"):
        card_key = schema.column(entity, "card_id")
        if not card_key:
            return None
        scope = card_join("c")
        if scope is None:
            return None
        join, where, params = scope
        sql = (
            f'SELECT COUNT(*) FROM "{table}" t JOIN "{cards}" c '
            f'ON t."{card_key}" = c."{card_id_col}"{join} WHERE {where}'
        )
        return int(schema.conn.execute(sql, params).fetchone()[0])

    if entity == "checklist_items":
        item_key = schema.column(entity, "checklist_id")
        checklists = schema.table("checklists")
        checklist_key = (
            schema.column("checklists", "card_id") if checklists else None
        )
        checklist_id_col = schema.column("checklists", "id") if checklists else None
        if not (item_key and checklists and checklist_key and checklist_id_col):
            return None
        scope = card_join("c")
        if scope is None:
            return None
        join, where, params = scope
        sql = (
            f'SELECT COUNT(*) FROM "{table}" i '
            f'JOIN "{checklists}" ch ON i."{item_key}" = ch."{checklist_id_col}" '
            f'JOIN "{cards}" c ON ch."{checklist_key}" = c."{card_id_col}"'
            f"{join} WHERE {where}"
        )
        return int(schema.conn.execute(sql, params).fetchone()[0])

    return None


def _destination_counts(
    schema: Schema,
    board: BoardRecord,
) -> dict[str, int]:
    cards = len(board.cards)
    comments = sum(len(card.comments) for card in board.cards)
    items = sum(len(card.items) for card in board.cards)
    attachments = sum(len(card.attachments) for card in board.cards)

    counts: dict[str, int] = {}
    card_ids = [_text(card.raw.get("id")) for card in board.cards]
    comment_ids = [
        _text(comment.get("id")) for card in board.cards for comment in card.comments
    ]
    item_ids = [_text(item.get("id")) for card in board.cards for item in card.items]
    attachment_ids = [
        _text(att.get("id")) for card in board.cards for att in card.attachments
    ]

    def resolved(entity: str, source_ids: list[str]) -> int:
        scoped = _scoped_count(schema, entity, board.id, source_ids)
        if scoped is not None:
            return scoped
        return len(schema.existing_ids(entity, source_ids))

    counts["cards"] = resolved("cards", card_ids)
    counts["comments"] = resolved("comments", comment_ids)
    counts["checklist_items"] = resolved("checklist_items", item_ids)
    counts["attachments"] = resolved("attachments", attachment_ids)

    attachments_table = schema.table("attachments")
    size_column = schema.column("attachments", "size_bytes")
    path_column = schema.column("attachments", "path")
    kind_column = schema.column("attachments", "kind")
    if attachments_table and size_column:
        if schema.column("attachments", "card_id"):
            cards_table = schema.table("cards")
            card_id_col = schema.column("cards", "id") if cards_table else None
            card_board = schema.column("cards", "board_id") if cards_table else None
            if cards_table and card_id_col and card_board:
                join = (
                    f'FROM "{attachments_table}" t '
                    f'JOIN "{cards_table}" c ON t."{schema.column("attachments", "card_id")}" = c."{card_id_col}"'
                )
                where = f'c."{card_board}" = ?'
                params: list[Any] = [board.id]
                if path_column:
                    where += (
                        f' AND t."{path_column}" IS NOT NULL '
                        f'AND t."{path_column}" != \'\''
                    )
                row = schema.conn.execute(
                    f'SELECT COALESCE(SUM(t."{size_column}"), 0) {join} WHERE {where}',
                    params,
                ).fetchone()
                counts["bytes"] = int(row[0] or 0)
                if path_column:
                    skip_where = (
                        f'c."{card_board}" = ? AND '
                        f'(t."{path_column}" IS NULL OR t."{path_column}" = \'\')'
                    )
                    if kind_column:
                        skip_where += f' AND t."{kind_column}" != \'link\''
                    skipped = schema.conn.execute(
                        f'SELECT COUNT(*) {join} WHERE {skip_where}', params
                    ).fetchone()[0]
                    counts["attachments_skipped"] = int(skipped or 0)
            else:
                counts["bytes"] = sum(
                    int(att.get("_downloaded_size") or 0)
                    for card in board.cards
                    for att in card.attachments
                )
        else:
            counts["bytes"] = 0
    else:
        counts["bytes"] = 0
    counts.setdefault(
        "attachments_skipped",
        sum(
            1
            for card in board.cards
            for att in card.attachments
            if att.get("_skipped")
        ),
    )
    return counts


def _verify_board(
    schema: Schema,
    board: BoardRecord,
    source: dict[str, int],
) -> tuple[dict[str, int], list[str]]:
    destination = _destination_counts(schema, board)
    problems: list[str] = []
    for key in (
        "cards",
        "comments",
        "checklist_items",
        "attachments",
        "attachments_skipped",
        "bytes",
    ):
        if destination.get(key) != source.get(key):
            problems.append(
                f"{board.name or board.id}: {key} source={source.get(key)} "
                f"destination={destination.get(key)}"
            )
    # ID preservation is checked directly so a count cannot mask a swapped id.
    checks = {
        "cards": [_text(card.raw.get("id")) for card in board.cards],
        "comments": [
            _text(comment.get("id"))
            for card in board.cards
            for comment in card.comments
        ],
        "checklist_items": [
            _text(item.get("id")) for card in board.cards for item in card.items
        ],
        "attachments": [
            _text(att.get("id")) for card in board.cards for att in card.attachments
        ],
    }
    for entity, ids in checks.items():
        found = schema.existing_ids(entity, ids)
        missing = [value for value in ids if value not in found]
        if missing:
            problems.append(
                f"{board.name or board.id}: {len(missing)} {entity} id(s) missing "
                f"(first: {missing[0]})"
            )
    return destination, problems


# ---------------------------------------------------------------------------
# CLI orchestration
# ---------------------------------------------------------------------------


@dataclass
class ImportOptions:
    dry_run: bool = False
    db: Path | None = None
    attachments_dir: Path | None = None
    replace: bool = False
    resume: bool = False
    boards: list[str] = field(default_factory=list)
    json_output: bool = False
    max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES
    include_archive: bool = False
    include_trash: bool = False
    config: Path | None = None
    planka_api: str | None = None
    strict_attachments: bool = False


def _load_settings(config_path: Path | None) -> dict[str, str]:
    if config_mod is not None:
        env = dict(os.environ)
        if config_path is not None:
            env["BELPHEGOR_CONFIG_FILE"] = str(config_path)
        return config_mod.load_config_env(
            env=env, path=Path(config_path) if config_path is not None else None
        )
    # Minimal fallback: environment only.
    return dict(os.environ)


def _resolve_paths(options: ImportOptions) -> tuple[Path, Path]:
    settings = _load_settings(options.config)
    state_root = Path(
        os.path.expanduser(
            settings.get("BELPHEGOR_STATE_ROOT")
            or "~/.local/share/belphegor"
        )
    )
    configured_db = _text(settings.get("BELPHEGOR_BOARD_DB")).strip()
    default_db = (
        Path(os.path.expanduser(configured_db))
        if configured_db
        else state_root / "board" / DEFAULT_DB_NAME
    )
    db_path = Path(options.db).expanduser() if options.db is not None else default_db
    configured_attachments = _text(
        settings.get("BELPHEGOR_BOARD_ATTACHMENTS")
    ).strip()
    default_attachments = (
        Path(os.path.expanduser(configured_attachments))
        if configured_attachments
        else db_path.parent / DEFAULT_ATTACHMENTS_DIR
    )
    attachments_dir = (
        Path(options.attachments_dir).expanduser()
        if options.attachments_dir is not None
        else default_attachments
    )
    return db_path, attachments_dir


def _bot_settings(settings: dict[str, str]) -> tuple[str, tuple[str, ...]]:
    username = _text(settings.get("BOT_USERNAME") or "agy")
    marker = _text(settings.get("BOT_MARKER"))
    markers = set(_LEGACY_BOT_MARKERS)
    markers.add(f"🤖 {username.capitalize()}")
    if marker:
        markers.add(marker)
    return username, tuple(sorted(marker for marker in markers if marker))


def _board_selected(board: dict[str, Any], wanted: list[str]) -> bool:
    if not wanted:
        return True
    board_id = _text(board.get("id"))
    name = _text(board.get("name"))
    for value in wanted:
        if value in (board_id, name):
            return True
    return False


def _run(options: ImportOptions) -> tuple[int, dict[str, Any]]:
    db_path, attachments_dir = _resolve_paths(options)
    settings = _load_settings(options.config)
    configured_url = _text(settings.get("PLANKA_URL")).strip()
    explicit_api = (
        _text(options.planka_api).strip()
        or _text(settings.get("PLANKA_API_URL")).strip()
        or _text(os.environ.get("PLANKA_API_URL")).strip()
    )
    api_url = resolve_planka_api_url(configured_url, explicit_api)
    api_key = _text(settings.get("PLANKA_API_KEY"))
    bot_key = _text(settings.get("PLANKA_BOT_API_KEY")) or None
    if not configured_url and not explicit_api:
        raise ImportError_("PLANKA_URL (or --planka-api/PLANKA_API_URL) is not configured")
    if not api_key:
        raise ImportError_("PLANKA_API_KEY is not configured")

    if options.replace and options.resume:
        raise ImportError_("--replace and --resume are mutually exclusive")

    if not options.dry_run and not _target_is_empty(db_path) and not (
        options.replace or options.resume
    ):
        raise ImportError_(
            f"{db_path} already contains board data; pass --replace or --resume"
        )
    if options.dry_run and _target_is_empty(db_path) is False and not (
        options.replace or options.resume
    ):
        # A dry run never writes, so an existing target is only informational.
        log.info("%s already contains board data (dry run will not touch it)", db_path)

    client = PlankaClient(
        api_url,
        api_key,
        bot_key,
        public_url=configured_url or api_url,
        max_attachment_bytes=options.max_attachment_bytes,
    )

    bot_username, bot_markers = _bot_settings(settings)
    bot_user_id: str | None = None
    if bot_key:
        try:
            me = client.users_me(bot_key)
            bot_user_id = _text(me.get("id")) or None
            client.bot_user = me
        except ImportError_:
            log.warning("could not resolve the bot user; falling back to username/marker matching")

    allowed_types = {"active", "closed"}
    if options.include_archive:
        allowed_types.add("archive")
    if options.include_trash:
        allowed_types.add("trash")

    board_summaries = [
        board
        for board in _fetch_boards(client)
        if isinstance(board, dict) and _board_selected(board, options.boards)
    ]
    if not board_summaries:
        if options.boards:
            raise ImportError_(
                "no Planka board matched: " + ", ".join(options.boards)
            )
        raise ImportError_("Planka returned no boards")

    log.info(
        "importing %d board(s) from %s",
        len(board_summaries),
        urllib.parse.urlsplit(api_url).netloc or api_url,
    )

    boards: list[BoardRecord] = []
    for summary in board_summaries:
        boards.append(
            _collect_board(
                client,
                summary,
                allowed_types=allowed_types,
                bot_username=bot_username,
                bot_markers=bot_markers,
                bot_user_id=bot_user_id,
            )
        )

    # Download/copy attachments before any database write so a download failure
    # aborts cleanly.  Dry-run leaves the filesystem untouched.
    for board in boards:
        _prepare_attachments(
            client,
            board,
            attachments_dir=attachments_dir,
            resume=options.resume,
            dry_run=options.dry_run,
            strict=options.strict_attachments,
        )

    result: dict[str, Any] = {
        "dry_run": options.dry_run,
        "database": str(db_path),
        "attachments_dir": str(attachments_dir),
        "boards": [],
        "totals": {},
        "integrity": None,
        "ok": True,
    }
    totals = {
        "lists": 0,
        "labels": 0,
        "cards": 0,
        "comments": 0,
        "checklists": 0,
        "checklist_items": 0,
        "attachments": 0,
        "attachments_skipped": 0,
        "bytes": 0,
    }

    if options.dry_run:
        for board in boards:
            source = board.source_counts(dry_run=True)
            for key in totals:
                totals[key] += source.get(key, 0)
            result["boards"].append(
                {
                    "id": board.id,
                    "name": board.name,
                    "source": source,
                    "destination": None,
                    "ok": True,
                }
            )
        result["totals"] = totals
        return 0, result

    conn, schema = _open_database(db_path)
    try:
        if options.replace:
            _clear_target(schema)
        for board in boards:
            _write_board(conn, schema, board, dry_run=False)
        conn.commit()

        integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
        integrity = ", ".join(_text(row[0]) for row in integrity_rows)
        result["integrity"] = integrity
        if integrity.strip().lower() != "ok":
            result["ok"] = False
            log.error("PRAGMA integrity_check failed: %s", integrity)

        for board in boards:
            source = board.source_counts(dry_run=False)
            destination, problems = _verify_board(schema, board, source)
            ok = not problems
            result["boards"].append(
                {
                    "id": board.id,
                    "name": board.name,
                    "source": source,
                    "destination": destination,
                    "ok": ok,
                }
            )
            for key in totals:
                totals[key] += source.get(key, 0)
            for problem in problems:
                result["ok"] = False
                log.error("verification failed: %s", problem)
    finally:
        conn.close()

    result["totals"] = totals
    # Record the import provenance without touching board rows.
    try:
        conn = sqlite3.connect(db_path)
        schema = Schema(conn)
        if schema.table("metadata"):
            schema.upsert(
                "metadata",
                {"key": "import_source", "value": configured_url or api_url},
                conflict=("key",),
            )
            schema.upsert(
                "metadata",
                {"key": "imported_at", "value": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                conflict=("key",),
            )
            conn.commit()
        conn.close()
    except Exception:
        log.debug("could not record import metadata", exc_info=True)

    return (0 if result["ok"] else 1), result


def _print_result(result: dict[str, Any]) -> None:
    mode = "Dry run" if result["dry_run"] else "Import"
    print(f"{mode}: {result['database']}")
    print(f"Attachments: {result['attachments_dir']}")
    for board in result["boards"]:
        source = board["source"]
        print(
            f"  Board {board['name']!r} ({board['id']}): "
            f"cards={source['cards']} comments={source['comments']} "
            f"checklist_items={source['checklist_items']} "
            f"attachments={source['attachments']} "
            f"attachments_skipped={source.get('attachments_skipped', 0)} "
            f"bytes={source['bytes']}"
        )
        destination = board.get("destination")
        if destination:
            print(
                f"    verified: cards={destination['cards']} "
                f"comments={destination['comments']} "
                f"checklist_items={destination['checklist_items']} "
                f"attachments={destination['attachments']} "
                f"attachments_skipped={destination.get('attachments_skipped', 0)} "
                f"bytes={destination['bytes']}"
            )
    totals = result["totals"]
    print(
        "Totals: "
        + ", ".join(f"{key}={totals[key]}" for key in sorted(totals))
    )
    if result["integrity"] is not None:
        print(f"Integrity: {result['integrity']}")
    print("Result: " + ("OK" if result["ok"] else "FAILED"))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="import_planka.py",
        description=(
            "One-time Planka v2 -> native SQLite importer. Reads PLANKA_URL, "
            "PLANKA_API_KEY and (optionally) PLANKA_BOT_API_KEY from config.toml "
            "or the environment; never prints secret values."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and verify counts without writing the database or attachments",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="target SQLite database (default: <state_root>/board/board.sqlite3)",
    )
    parser.add_argument(
        "--attachments-dir",
        type=Path,
        default=None,
        help="attachment storage directory (default: <db parent>/attachments)",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="delete existing board rows before importing",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="keep existing rows/files and upsert only what is missing",
    )
    parser.add_argument(
        "--board",
        action="append",
        default=[],
        metavar="ID_OR_NAME",
        help="only import this board (repeatable)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="emit a machine-readable JSON summary on stdout",
    )
    parser.add_argument(
        "--max-attachment-bytes",
        type=int,
        default=DEFAULT_MAX_ATTACHMENT_BYTES,
        metavar="N",
        help="maximum bytes per attachment (default: 100 MiB)",
    )
    parser.add_argument(
        "--include-archive",
        action="store_true",
        help="also import lists of type 'archive'",
    )
    parser.add_argument(
        "--include-trash",
        action="store_true",
        help="also import lists of type 'trash'",
    )
    parser.add_argument(
        "--planka-api",
        default=None,
        metavar="URL",
        help=(
            "Planka API origin (for example http://127.0.0.1:3000); "
            "default: auto-detect from PLANKA_URL, mapping the bridge public "
            "/board URL to http://127.0.0.1:3000. Also PLANKA_API_URL."
        ),
    )
    parser.add_argument(
        "--strict-attachments",
        action="store_true",
        help="abort if any single attachment cannot be downloaded (default: skip it)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="config.toml to read instead of the default",
    )
    return parser


def _configure_logging() -> None:
    """Bind logging to the *current* stderr (tests redirect it per call)."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    parser = _build_parser()
    args = parser.parse_args(argv)
    options = ImportOptions(
        dry_run=args.dry_run,
        db=args.db,
        attachments_dir=args.attachments_dir,
        replace=args.replace,
        resume=args.resume,
        boards=list(args.board or []),
        json_output=args.json_output,
        max_attachment_bytes=max(0, int(args.max_attachment_bytes)),
        include_archive=args.include_archive,
        include_trash=args.include_trash,
        config=args.config,
        planka_api=args.planka_api,
        strict_attachments=args.strict_attachments,
    )
    try:
        code, result = _run(options)
    except ImportError_ as exc:
        print(f"error: {exc}", file=sys.stderr)
        if options.json_output:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1
    except Exception as exc:  # unexpected: keep the secret-free error surface
        print(f"error: import failed: {exc}", file=sys.stderr)
        if options.json_output:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1
    if options.json_output:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        _print_result(result)
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
