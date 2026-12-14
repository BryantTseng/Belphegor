#!/usr/bin/env python3
"""Prove a write endpoint behaves identically on Python and Rust.

Seeds the parity fixture (:mod:`capture_goldens`), clones its SQLite file twice
with SQLite's backup API (one DB per backend), inserts one footer card directly
into both clones, starts the real Python handler in-process over the first copy
and ``belphegord`` over the second, then sends the same
``POST /api/kanban/comments``, ``POST /api/kanban/move``,
``POST /api/kanban/cards``, ``POST /api/kanban/edit``,
``POST /api/kanban/labels``, ``POST /api/kanban/links`` and
``POST /api/kanban/attachments`` requests to both.
For every case it compares the
HTTP status and normalized JSON body, then the rows the backend actually wrote
(ids and timestamps masked) plus the table count: ``comments`` for the comment
group, the whole ``cards`` table for the move and edit groups, ``cards`` plus
``card_labels`` for the create group,
``labels``/``card_labels``/``label_cards`` for the label group, the whole
``card_links`` table for the link group, and the whole ``attachments`` table
plus the files in each side's attachments directory for the upload group. The edit group
also asserts the ``updated_at`` bump on the raw rows and that the footer card's
session footer survives the edit in both DBs. One cross-origin request per group proves both answer 403 and neither
writes; one chunked request with no ``Content-Length`` proves both read an empty
body (Python reads the declared length only), answer 400, and write nothing.

    python3 tools/parity/write_parity.py            # build + compare
    python3 tools/parity/write_parity.py --no-build # reuse the binary

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/server not ready).
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import shutil
import socket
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

import capture_goldens  # noqa: E402  (seeds the fixture, adds ROOT to sys.path)
import check_parity  # noqa: E402
import check_rust  # noqa: E402
from belphegor import kanban, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from providers.sqlite import BuiltinBoard  # noqa: E402

COMMENTS_PATH = "/api/kanban/comments"
MOVE_PATH = "/api/kanban/move"
CARDS_PATH = "/api/kanban/cards"
EDIT_PATH = "/api/kanban/edit"
LABELS_PATH = "/api/kanban/labels"
LINKS_PATH = "/api/kanban/links"
ATTACHMENTS_PATH = "/api/kanban/attachments"
DEFAULT_TIMEOUT = 10.0
CROSS_ORIGIN = "http://evil.example"
# In neither fixture; the unknown-card cases in both groups must never resolve.
UNKNOWN_CARD = "1700000000000000999"
# In neither fixture: an unknown list must reject, an unknown label is a title.
UNKNOWN_LIST = "1700000000000000998"
UNKNOWN_LABEL = "1700000000000000997"
UNKNOWN_CARD_ERROR = f"card {UNKNOWN_CARD} not found"
# `_kanban_error` answers a `KeyError` with `str(exc)`, and `str()` of a
# `KeyError("label … not found")` keeps the quotes.
UNKNOWN_LABEL_ERROR = f"'label {UNKNOWN_LABEL} not found'"
# Inserted into both clones after the clone, never into `build_fixture` (whose
# shape and counts the read goldens freeze): the only card whose description
# ends with a session footer, so the edit group can prove the footer survives.
FOOTER_CARD = "1700000000000000900"
FOOTER_SESSION = "ses_fixture123"
FOOTER_TAG = f"<!-- opencode-session:{FOOTER_SESSION} -->"
FOOTER_BODY = "new body"
# A second board, its list and one card, seeded into both clones after the clone
# (never into `build_fixture`, whose shape the read goldens freeze): the only
# card outside the fixture board, so the link group can prove "cross board".
FOREIGN_BOARD = "1700000000000000910"
FOREIGN_LIST = "1700000000000000911"
FOREIGN_CARD = "1700000000000000912"
# Every card-link column, in table order: a link write must land exactly these.
LINK_COLUMNS = ("blocker_id", "blocked_id", "created_at")
# Every comment column, in table order: the diff shows exactly what was written.
COMMENT_COLUMNS = (
    "seq",
    "id",
    "card_id",
    "body_text",
    "body_raw",
    "author_kind",
    "author_username",
    "created_at",
    "updated_at",
)
# Every card column: a move must touch `list_id`/`position`/`updated_at` and
# nothing else.
CARD_COLUMNS = (
    "id",
    "board_id",
    "list_id",
    "title",
    "description",
    "position",
    "created_at",
    "updated_at",
)
# Every board-label column: a label write must land the exact title/color/
# position and leave every other row alone.
LABEL_COLUMNS = (
    "id",
    "board_id",
    "title",
    "color",
    "position",
    "created_at",
    "updated_at",
)
# Every attachment column, in table order: an upload must land exactly these.
ATTACHMENT_COLUMNS = (
    "id",
    "card_id",
    "name",
    "kind",
    "url",
    "mime_type",
    "size_bytes",
    "storage_path",
    "created_at",
)
RUNTIME_GLOBALS = (
    "BOARD",
    "AGENT",
    "TRIGGER_LABEL",
    "TASKS_ROOT",
    "STATE_ROOT",
    "REPOS_ROOT",
    "EXPLICIT_REPOS",
    # Pinned to ATTACHMENT_LIMIT for the upload group, restored on exit.
    "MAX_ATTACHMENT_BYTES",
)


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- requests ----------------------------------------------------------------


def _case(
    name: str,
    payload: dict | None,
    raw: bytes | None,
    status: int,
    *,
    path: str = COMMENTS_PATH,
    **extra,
) -> dict:
    body = raw if raw is not None else json.dumps(payload).encode("utf-8")
    return {"name": name, "path": path, "body": body, "expect": status, **extra}


def request_cases(card_id: str) -> list[dict]:
    """The fixed comment cases: one write and the three rejections Python makes."""
    return [
        _case("valid_comment", {"card_id": card_id, "text": "hello"}, None, 200),
        _case("missing_text", {"card_id": card_id}, None, 400),
        _case("unknown_card", {"card_id": UNKNOWN_CARD, "text": "hello"}, None, 400),
        _case("malformed_json", None, b"{not json", 400),
    ]


def chunked_case(card_id: str) -> dict:
    """A valid comment sent chunked, with no `Content-Length` at all.

    Python reads `Content-Length` and nothing else (`server.py:419`), so it sees
    an empty body, parses `{}`, and rejects the comment; the same must hold here.
    """
    return _case(
        "chunked_body",
        {"card_id": card_id, "text": "hello"},
        None,
        400,
        chunked=True,
        error="card_id and text are required",
    )


def cross_origin_case(card_id: str) -> dict:
    """A valid comment carrying a foreign Origin: rejected before any write."""
    return _case(
        "cross_origin",
        {"card_id": card_id, "text": "hello"},
        None,
        403,
        origin=CROSS_ORIGIN,
    )


POSITION_ERROR = "position must be a finite non-negative number"


def move_cases(card_id: str, other_card: str, list_id: str) -> list[dict]:
    """Two real moves and the rejections `/api/kanban/move` must answer alike.

    The first move carries an explicit `position`, the second omits it so the
    provider's default (`65536`) shows up in the stored row; the two bad
    positions, the unknown card (`{"ok": true, "result": false}` with no write)
    and the cross-origin move must leave both tables untouched.
    """
    return [
        _case(
            "valid_move",
            {"card_id": card_id, "list_id": list_id, "position": 1.5},
            None,
            200,
            path=MOVE_PATH,
        ),
        _case(
            "default_position_move",
            {"card_id": other_card, "list_id": list_id},
            None,
            200,
            path=MOVE_PATH,
        ),
        _case(
            "negative_position",
            {"card_id": card_id, "list_id": list_id, "position": -1},
            None,
            400,
            path=MOVE_PATH,
            error=POSITION_ERROR,
        ),
        _case(
            "non_numeric_position",
            {"card_id": card_id, "list_id": list_id, "position": "abc"},
            None,
            400,
            path=MOVE_PATH,
            error=POSITION_ERROR,
        ),
        _case(
            "move_unknown_card",
            {"card_id": UNKNOWN_CARD, "list_id": list_id, "position": 1.0},
            None,
            200,
            path=MOVE_PATH,
        ),
        _case(
            "move_cross_origin",
            {"card_id": other_card, "list_id": list_id, "position": 7.0},
            None,
            403,
            path=MOVE_PATH,
            origin=CROSS_ORIGIN,
            no_write=True,
        ),
    ]


TITLE_ERROR = "board_id, list_id and title are required"
UNKNOWN_LIST_ERROR = "list does not belong to the requested board"


def create_cases(board_id: str, list_id: str) -> list[dict]:
    """Three real creates plus every rejection `/api/kanban/cards` makes.

    ``valid_create`` carries a description and the fixture's existing ``bug``
    label (the shape the UI sends), ``minimal_create`` only the required fields,
    and ``unknown_label`` an id no label has: Python treats label entries as
    titles, so it creates a label with that title instead of rejecting. The
    created cards land in the empty To-Do list after the moves, so positions are
    deterministic. The last case is the no-write probe.
    """
    return [
        _case(
            "valid_create",
            {
                "board_id": board_id,
                "list_id": list_id,
                "title": "Labeled card",
                "description": "hello **parity**",
                "labels": [{"title": "bug", "color": "ff0000"}],
            },
            None,
            200,
            path=CARDS_PATH,
            mask=mask_created_card,
        ),
        _case(
            "minimal_create",
            {"board_id": board_id, "list_id": list_id, "title": "Minimal card"},
            None,
            200,
            path=CARDS_PATH,
            mask=mask_created_card,
        ),
        _case(
            "missing_title",
            {"board_id": board_id, "list_id": list_id, "description": "no title"},
            None,
            400,
            path=CARDS_PATH,
            error=TITLE_ERROR,
        ),
        _case(
            "labels_not_a_list",
            {
                "board_id": board_id,
                "list_id": list_id,
                "title": "Bad labels",
                "labels": "bug",
            },
            None,
            400,
            path=CARDS_PATH,
            error="labels must be a list",
        ),
        _case(
            "unknown_list",
            {"board_id": board_id, "list_id": UNKNOWN_LIST, "title": "Unknown list"},
            None,
            400,
            path=CARDS_PATH,
            error=UNKNOWN_LIST_ERROR,
        ),
        _case(
            "unknown_label",
            {
                "board_id": board_id,
                "list_id": list_id,
                "title": "Unknown label",
                "labels": [UNKNOWN_LABEL],
            },
            None,
            200,
            path=CARDS_PATH,
            mask=mask_created_card,
        ),
        _case(
            "create_cross_origin",
            {"board_id": board_id, "list_id": list_id, "title": "Cross origin"},
            None,
            403,
            path=CARDS_PATH,
            origin=CROSS_ORIGIN,
            no_write=True,
        ),
    ]


def mask_created_card(body):
    """Mask the ids a fresh card and its labels got; every other field is exact.

    Card ids, ``index`` (the id's last four digits) and label ids are generated
    per backend, so they can never match; title, description, list, position,
    labels' titles/colors, ``body_html`` and the counts still must.
    """
    card = body.get("card") if isinstance(body, dict) else None
    if not isinstance(card, dict):
        return body
    card["id"] = check_parity.ID_MASK
    card["index"] = check_parity.ID_MASK
    for label in card.get("labels") or []:
        if isinstance(label, dict):
            label["id"] = check_parity.ID_MASK
    return body


EDIT_FIELDS_ERROR = "title or description is required"
TITLE_TYPE_ERROR = "title must be a string"
# ``kanban.edit_card`` rejects a longer description (belphegor/kanban.py:569).
DESCRIPTION_LIMIT = 20000
DESCRIPTION_ERROR = "description is too long"


def edit_cases(card_id: str) -> list[dict]:
    """Four real edits plus every rejection `/api/kanban/edit` makes.

    ``card_id`` is the fixture's third card: the one card the harness never
    moves, because a move into an action column enqueues a run whose ``runs``
    entry would then show up in the edit response. Edits run last, so every
    other row is final and only this card's title/description may change. The
    title-only case pins that an omitted field is left alone; the
    description-only case pins the same for the title. ``title: 12`` is a real
    case because the route coerces nothing: a non-string title is a 400, never
    ``str()``. ``edit_footer_preserved`` edits :data:`FOOTER_CARD`, the extra
    card seeded into both clones, whose row description ends with a session
    footer: Python re-attaches that footer, so the response keeps its session
    entry and both DBs must store the footer back. ``bumps`` marks the first
    edit of a card, where `updated_at` must leave the fixture timestamp (a
    later edit in the same second legitimately reuses the second-precision
    stamp). The last five cases are rejections that must not touch the table,
    the cross-origin one included.
    """
    return [
        _case(
            "edit_title",
            {"card_id": card_id, "title": "Edited title"},
            None,
            200,
            path=EDIT_PATH,
            bumps=[card_id],
        ),
        _case(
            "edit_description",
            {"card_id": card_id, "description": "hello **edited**"},
            None,
            200,
            path=EDIT_PATH,
        ),
        _case(
            "edit_both",
            {"card_id": card_id, "title": "Both fields", "description": "both **fields**"},
            None,
            200,
            path=EDIT_PATH,
        ),
        _case(
            "edit_footer_preserved",
            {"card_id": FOOTER_CARD, "description": FOOTER_BODY},
            None,
            200,
            path=EDIT_PATH,
            verify=footer_session_entry,
            bumps=[FOOTER_CARD],
        ),
        _case(
            "edit_no_fields",
            {"card_id": card_id},
            None,
            400,
            path=EDIT_PATH,
            error=EDIT_FIELDS_ERROR,
            no_write=True,
        ),
        _case(
            "edit_title_not_a_string",
            {"card_id": card_id, "title": 12},
            None,
            400,
            path=EDIT_PATH,
            error=TITLE_TYPE_ERROR,
            no_write=True,
        ),
        _case(
            "edit_description_too_long",
            {"card_id": card_id, "description": "x" * (DESCRIPTION_LIMIT + 1)},
            None,
            400,
            path=EDIT_PATH,
            error=DESCRIPTION_ERROR,
            no_write=True,
        ),
        _case(
            "edit_unknown_card",
            {"card_id": UNKNOWN_CARD, "title": "Ghost"},
            None,
            400,
            path=EDIT_PATH,
            error=UNKNOWN_CARD_ERROR,
            no_write=True,
        ),
        _case(
            "edit_cross_origin",
            {"card_id": card_id, "title": "Cross origin"},
            None,
            403,
            path=EDIT_PATH,
            origin=CROSS_ORIGIN,
            no_write=True,
        ),
    ]


LABEL_ACTION_ERROR = "action must be 'add' or 'remove'"
LABEL_FIELDS_ERROR = "title or color is required"
LABEL_ID_ERROR = "label_id is required"
BRIDGE_LABEL_ERROR = "bridge-managed labels cannot be edited from the board"


def mask_label_ids(body):
    """Mask the ids an auto-created label got; titles, colors and counts stay exact.

    Only the label entries of the returned card are masked: the card itself is a
    fixture row (its id is the same on both sides) and so are the labels that
    already existed. ``urgent`` is minted per backend, so its id can never match.
    """
    card = body.get("card") if isinstance(body, dict) else None
    if not isinstance(card, dict):
        return body
    for label in card.get("labels") or []:
        if isinstance(label, dict):
            label["id"] = check_parity.ID_MASK
    return body


def label_cases(card_id: str, bug_label: str, trigger_label: str) -> list[dict]:
    """Every label write and refusal `/api/kanban/labels` makes.

    ``card_id`` is the fixture's third card, the one no move enqueued, so the
    returned card envelope keeps ``runs: []`` and ``workspace: null``. The two
    ids come from the fixture snapshot: ``bug`` (the label the first card
    carries) and the trigger label, which the bridge owns. ``add_new_label``
    mints ``urgent`` per backend, so its response masks the label ids; the other
    answers echo fixture ids and compare exactly.

    Order matters: ``bug`` is still named "bug" when ``remove_label`` runs, then
    renamed, then deleted, and every rejection names a label that still exists.
    The five rejections plus the cross-origin probe must not touch a table.
    """
    return [
        _case(
            "add_existing_label",
            {"card_id": card_id, "title": "bug"},
            None,
            200,
            path=LABELS_PATH,
        ),
        _case(
            "add_new_label",
            {"card_id": card_id, "title": "urgent", "color": "#00ff00"},
            None,
            200,
            path=LABELS_PATH,
            mask=mask_label_ids,
        ),
        _case(
            "remove_label",
            {"card_id": card_id, "title": "bug", "action": "remove"},
            None,
            200,
            path=LABELS_PATH,
            mask=mask_label_ids,
        ),
        _case(
            "edit_label_title_color",
            {
                "action": "edit",
                "label_id": bug_label,
                "title": "defect",
                "color": "#112233",
            },
            None,
            200,
            path=LABELS_PATH,
        ),
        _case(
            "edit_missing_label_id",
            {"action": "delete"},
            None,
            400,
            path=LABELS_PATH,
            error=LABEL_ID_ERROR,
            no_write=True,
        ),
        _case(
            "edit_no_fields",
            {"action": "edit", "label_id": bug_label},
            None,
            400,
            path=LABELS_PATH,
            error=LABEL_FIELDS_ERROR,
            no_write=True,
        ),
        _case(
            "bad_action",
            {"card_id": card_id, "title": "x", "action": "frobnicate"},
            None,
            400,
            path=LABELS_PATH,
            error=LABEL_ACTION_ERROR,
            no_write=True,
        ),
        _case(
            "bridge_managed_label",
            {"action": "edit", "label_id": trigger_label, "title": "renamed"},
            None,
            400,
            path=LABELS_PATH,
            error=BRIDGE_LABEL_ERROR,
            no_write=True,
        ),
        _case(
            "unknown_label_id",
            {"action": "delete", "label_id": UNKNOWN_LABEL},
            None,
            404,
            path=LABELS_PATH,
            error=UNKNOWN_LABEL_ERROR,
            no_write=True,
        ),
        _case(
            "delete_label",
            {"action": "delete", "label_id": bug_label},
            None,
            200,
            path=LABELS_PATH,
        ),
        _case(
            "label_cross_origin",
            {"card_id": card_id, "title": "cross"},
            None,
            403,
            path=LABELS_PATH,
            origin=CROSS_ORIGIN,
            no_write=True,
        ),
    ]


LINK_ERROR = "invalid request"
UNKNOWN_LINK_ERROR = "unknown card"
SELF_LINK_ERROR = "self link"
CROSS_BOARD_ERROR = "cross board"
CYCLE_ERROR = "cycle"


def link_cases(blocked_card: str, blocker_card: str, foreign_card: str) -> list[dict]:
    """Every link write and refusal `/api/kanban/links` makes.

    ``/api/kanban/links`` adds/removes one edge and answers the refreshed card
    of ``card_id`` (the blocked side), so the body diff covers its
    ``blocked_by``/``blocks`` arrays; both cards are fixture rows, so their ids
    stay exact. The 200 answers reuse ``mask_label_ids`` only because the label
    group left a per-backend ``urgent`` label on the echoed card.

    Order matters: the add is removed again, then re-added for the cycle probe
    (A blocks B, then B blocks A is a 409 and must store nothing), so the group
    ends with exactly one row. The six refusals plus the cross-origin probe must
    not touch the table.
    """
    return [
        _case(
            "add_blocker",
            {"card_id": blocked_card, "blocker_id": blocker_card, "action": "add"},
            None,
            200,
            path=LINKS_PATH,
            mask=mask_label_ids,
        ),
        _case(
            "remove_blocker",
            {"card_id": blocked_card, "blocker_id": blocker_card, "action": "remove"},
            None,
            200,
            path=LINKS_PATH,
            mask=mask_label_ids,
        ),
        _case(
            "self_link",
            {"card_id": blocked_card, "blocker_id": blocked_card, "action": "add"},
            None,
            409,
            path=LINKS_PATH,
            error=SELF_LINK_ERROR,
            no_write=True,
        ),
        _case(
            "cross_board",
            {"card_id": blocked_card, "blocker_id": foreign_card, "action": "add"},
            None,
            409,
            path=LINKS_PATH,
            error=CROSS_BOARD_ERROR,
            no_write=True,
        ),
        _case(
            "add_cycle_first",
            {"card_id": blocked_card, "blocker_id": blocker_card, "action": "add"},
            None,
            200,
            path=LINKS_PATH,
            mask=mask_label_ids,
        ),
        _case(
            "cycle_rejected",
            {"card_id": blocker_card, "blocker_id": blocked_card, "action": "add"},
            None,
            409,
            path=LINKS_PATH,
            error=CYCLE_ERROR,
            no_write=True,
        ),
        _case(
            "link_unknown_card",
            {"card_id": UNKNOWN_CARD, "blocker_id": blocker_card, "action": "add"},
            None,
            404,
            path=LINKS_PATH,
            error=UNKNOWN_LINK_ERROR,
            no_write=True,
        ),
        _case(
            "missing_action",
            {"card_id": blocked_card, "blocker_id": blocker_card},
            None,
            400,
            path=LINKS_PATH,
            error=LINK_ERROR,
            no_write=True,
        ),
        _case(
            "invalid_action",
            {"card_id": blocked_card, "blocker_id": blocker_card, "action": "frobnicate"},
            None,
            400,
            path=LINKS_PATH,
            error=LINK_ERROR,
            no_write=True,
        ),
        _case(
            "link_cross_origin",
            {"card_id": blocked_card, "blocker_id": blocker_card, "action": "add"},
            None,
            403,
            path=LINKS_PATH,
            origin=CROSS_ORIGIN,
            no_write=True,
        ),
    ]


# The harness pins the cap on both sides (1 MiB, see `ATTACHMENT_LIMIT_MB`), so
# the oversize case is cheap instead of a 100 MiB body.
ATTACHMENT_LIMIT_MB = 1
ATTACHMENT_LIMIT = ATTACHMENT_LIMIT_MB * 1024 * 1024
ATTACHMENT_FIELDS_ERROR = "card_id, name and file data are required"
OVERSIZE_ERROR = (
    f"attachment exceeds the maximum allowed size ({ATTACHMENT_LIMIT} bytes)"
)
CROSS_ORIGIN_ERROR = "cross-origin writes are not allowed"
# A real 1x1 PNG: its magic bytes are what make both sides store image/png.
PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000"
    "000d4944415478da63fccfc0500f000485018084a98c210000000049454e44ae426082"
)
# No useful suffix and no image magic bytes: both sides must fall back to
# application/octet-stream instead of guessing a type.
BLOB_BYTES = b"\x00\x01\x02\x03parity blob\x00\xff"
PASTE_BYTES = b"hello paste\n"
# A fourth upload: 19-digit ids are nanosecond stamps, so every id minted in a
# run starts with the same two digits and two of these files share one
# `<id[:2]>` prefix dir. The second payload keeps the four rows distinct.
SECOND_PASTE_BYTES = b"second paste\n"
ATTACHMENT_PAYLOADS = (PNG_BYTES, BLOB_BYTES, PASTE_BYTES, SECOND_PASTE_BYTES)
ATTACHMENT_FILE_HASHES = tuple(
    hashlib.sha256(raw).hexdigest() for raw in ATTACHMENT_PAYLOADS
)
# The id-free form of a `storage_path` that points at the stored file: the
# absolute prefix is per run and the id (and its two-digit dir) per backend.
STORAGE_PATH_MASK = "<attachments>/<id[:2]>/<id>"


def _upload_path(card_id: str, name: str | None) -> str:
    """The route takes both fields as query parameters, not in the body."""
    params = {"card_id": card_id}
    if name is not None:
        params["name"] = name
    return f"{ATTACHMENTS_PATH}?{urllib.parse.urlencode(params)}"


def attachment_cases(card_id: str) -> list[dict]:
    """Every upload and refusal `POST /api/kanban/attachments` makes.

    The body is the raw file (the route reads `Content-Length` bytes and never
    parses JSON), so each case carries its own `content_type`. The four real
    uploads exercise the three ways a type is decided: a real PNG by its suffix,
    an unknown binary by the sniffing fallback, and two extensionless pastes
    whose type comes from `Content-Type` (the route appends the guessed suffix,
    so `paste` is stored as `paste.txt`); the two pastes also prove two files
    share one `<id[:2]>` dir. The rest are refusals that must store no row and
    leave no file behind: `oversize_upload` declares a `Content-Length` one byte
    over the pinned 1 MiB cap and sends no body, because the route rejects on
    the declared length before it reads anything.
    """
    return [
        _case(
            "upload_png",
            None,
            PNG_BYTES,
            200,
            path=_upload_path(card_id, "shot.png"),
            content_type="image/png",
            mask=mask_attachment,
        ),
        _case(
            "upload_binary",
            None,
            BLOB_BYTES,
            200,
            path=_upload_path(card_id, "blob.bin"),
            content_type="application/octet-stream",
            mask=mask_attachment,
        ),
        _case(
            "upload_extensionless",
            None,
            PASTE_BYTES,
            200,
            path=_upload_path(card_id, "paste"),
            content_type="text/plain",
            mask=mask_attachment,
        ),
        _case(
            # Two uploads land in one `<id[:2]>` dir: ids are nanosecond stamps,
            # so every id minted in this run shares its leading digits.
            "upload_second_paste",
            None,
            SECOND_PASTE_BYTES,
            200,
            path=_upload_path(card_id, "paste-two"),
            content_type="text/plain",
            mask=mask_attachment,
        ),
        _case(
            "oversize_upload",
            None,
            b"",
            413,
            path=_upload_path(card_id, "big.bin"),
            content_type="application/octet-stream",
            declared_length=ATTACHMENT_LIMIT + 1,
            error=OVERSIZE_ERROR,
            no_write=True,
        ),
        _case(
            "upload_missing_name",
            None,
            PNG_BYTES,
            400,
            path=_upload_path(card_id, None),
            content_type="image/png",
            error=ATTACHMENT_FIELDS_ERROR,
            no_write=True,
        ),
        _case(
            "upload_missing_data",
            None,
            b"",
            400,
            path=_upload_path(card_id, "empty.txt"),
            content_type="text/plain",
            error=ATTACHMENT_FIELDS_ERROR,
            no_write=True,
        ),
        _case(
            "upload_unknown_card",
            None,
            PNG_BYTES,
            400,
            path=_upload_path(UNKNOWN_CARD, "shot.png"),
            content_type="image/png",
            error=UNKNOWN_CARD_ERROR,
            no_write=True,
        ),
        _case(
            "upload_cross_origin",
            None,
            PNG_BYTES,
            403,
            path=_upload_path(card_id, "shot.png"),
            content_type="image/png",
            origin=CROSS_ORIGIN,
            error=CROSS_ORIGIN_ERROR,
            no_write=True,
        ),
    ]


def mask_attachment(body):
    """Mask the attachment id the backend minted, including the one in its url.

    Name, `is_image` and `size_bytes` stay exact: they are the contract the
    upload must get right, while the id (and so the url) is per backend.
    """
    attachment = body.get("attachment") if isinstance(body, dict) else None
    if not isinstance(attachment, dict):
        return body
    attachment_id = str(attachment.get("id", ""))
    attachment["id"] = check_parity.ID_MASK
    if attachment_id:
        attachment["url"] = str(attachment.get("url", "")).replace(
            attachment_id, check_parity.ID_MASK
        )
    return body


def seed_footer_card(db: Path, board_id: str, list_id: str) -> None:
    """Insert the footer card into one clone, after the clone.

    ``capture_goldens.build_fixture`` stays untouched: the read goldens freeze
    its three-card shape. Both clones get the same row, so every group's row
    diff still compares like with like. The position sits past every fixture and
    create position in Doing, so no list's ``MAX(position)+1`` moves.
    """
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "INSERT INTO cards (id, board_id, list_id, title, description,"
            " position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                FOOTER_CARD,
                board_id,
                list_id,
                "Session card",
                f"refer to the plan\n\n{FOOTER_TAG}",
                80000.0,
                capture_goldens.FIXED_NOW,
                capture_goldens.FIXED_NOW,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def seed_foreign_card(db: Path) -> None:
    """Insert a second board, one list and one card into one clone.

    Same reasoning as :func:`seed_footer_card`: the read goldens freeze the
    fixture's single-board shape, so the cross-board probe gets its own board
    here. Both clones get the same rows, so the whole-table diffs still see like
    with like and the card id stays comparable between backends.
    """
    conn = sqlite3.connect(str(db))
    try:
        now = capture_goldens.FIXED_NOW
        conn.execute(
            "INSERT INTO boards (id, name, position, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (FOREIGN_BOARD, "Foreign", 65536.0, now, now),
        )
        conn.execute(
            "INSERT INTO lists (id, board_id, name, type, position, created_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (FOREIGN_LIST, FOREIGN_BOARD, "To-Do", "active", 65536.0, now, now),
        )
        conn.execute(
            "INSERT INTO cards (id, board_id, list_id, title, description,"
            " position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (FOREIGN_CARD, FOREIGN_BOARD, FOREIGN_LIST, "Foreign card", "",
             65536.0, now, now),
        )
        conn.commit()
    finally:
        conn.close()


def footer_session_entry(response: dict) -> list[str]:
    """The footer edit is answered with the card's session entry still attached.

    ``response`` is the normalized body, so the footer's own session id is
    already masked to ``<id>``; the exact id is asserted on both stored rows.
    """
    body = response.get("body") if isinstance(response.get("body"), dict) else {}
    expected = {
        "session_id": check_parity.ID_MASK,
        "kind": "session",
        "status": "attached",
        "active": False,
    }
    runs = body.get("runs")
    if not isinstance(runs, list) or expected not in runs:
        return [f"$.runs must carry the session entry {expected!r}: {runs!r}"]
    card = body.get("card")
    description = card.get("description") if isinstance(card, dict) else None
    if description != FOOTER_BODY:
        return [f"$.card.description: {description!r} != {FOOTER_BODY!r}"]
    return []


def _normalized(status: int, raw: bytes) -> dict:
    """Normalize one raw response body the way `check_parity` compares it."""
    try:
        return {"status": status, "body": check_parity.normalize(json.loads(raw)), "invalid": None}
    except (ValueError, UnicodeDecodeError) as exc:
        return {"status": status, "body": None, "invalid": f"{exc}: {raw[:200]!r}"}


def _raw_post(
    base_url: str,
    case: dict,
    headers: list[str],
    body: bytes,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """POST over a raw socket and normalize the answer.

    `urllib` cannot send some of the framings this harness must prove (an
    unframed chunked body, a declared oversize body it would abort on).
    """
    url = urllib.parse.urlsplit(base_url.rstrip("/") + case["path"])
    head = "".join(
        [
            f"POST {case['path']} HTTP/1.1\r\n",
            f"Host: {url.netloc}\r\n",
            *headers,
            "Connection: close\r\n\r\n",
        ]
    ).encode("ascii")
    try:
        with socket.create_connection((url.hostname, url.port), timeout=timeout) as conn:
            conn.sendall(head + body)
            raw = b""
            while chunk := conn.recv(65536):
                raw += chunk
    except OSError as exc:
        return {"status": None, "body": None, "invalid": f"request failed: {exc}"}
    header, _, payload = raw.partition(b"\r\n\r\n")
    try:
        status = int(header.split(b"\r\n", 1)[0].split(b" ", 2)[1])
    except (IndexError, ValueError) as exc:
        return {"status": None, "body": None, "invalid": f"{exc}: {raw[:200]!r}"}
    return _normalized(status, payload)


def send_chunked(base_url: str, case: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """POST a chunked body over a raw socket, so no `Content-Length` is sent.

    `urllib` refuses to send an unframed body, and the framing is the point here.
    """
    framed = b"%x\r\n%s\r\n0\r\n\r\n" % (len(case["body"]), case["body"])
    return _raw_post(
        base_url,
        case,
        [
            "Content-Type: application/json\r\n",
            "Accept: application/json\r\n",
            "Transfer-Encoding: chunked\r\n",
        ],
        framed,
        timeout,
    )


def send_declared(base_url: str, case: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """POST a declared `Content-Length` over the cap, with no body on the wire.

    The route rejects on the declared length alone; sending a real 1 MiB body
    would make the client abort with a broken pipe once the server answers
    first, and the unread body would earn an RST that can eat the 413.
    """
    return _raw_post(
        base_url,
        case,
        [
            f"Content-Type: {case.get('content_type', 'application/octet-stream')}\r\n",
            f"Content-Length: {case['declared_length']}\r\n",
        ],
        b"",
        timeout,
    )


def send_request(base_url: str, case: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Send one case and return its status plus the normalized JSON body."""
    if case.get("chunked"):
        return send_chunked(base_url, case, timeout)
    if case.get("declared_length") is not None:
        return send_declared(base_url, case, timeout)
    headers = {
        "Content-Type": case.get("content_type", "application/json"),
        "Accept": "application/json",
    }
    if case.get("origin"):
        headers["Origin"] = case["origin"]
    request = urllib.request.Request(
        base_url.rstrip("/") + case["path"],
        data=case["body"],
        method=case.get("method", "POST"),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "body": None, "invalid": f"request failed: {exc}"}
    result = _normalized(status, raw)
    if case.get("mask"):
        result["body"] = case["mask"](result["body"])
    return result


def diff_case(case: dict, python: dict, rust: dict) -> list[str]:
    """Diff one case: Python against its own contract, then Rust against Python."""
    diffs: list[str] = []
    if python["status"] != case["expect"]:
        diffs.append(
            f"python status {python['status']!r} != expected {case['expect']!r}"
        )
    expected_error = case.get("error")
    if expected_error and (python["body"] or {}).get("error") != expected_error:
        diffs.append(f"python error != {expected_error!r}")
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    for side, response in (("python", python), ("rust", rust)):
        if response["invalid"]:
            diffs.append(f"diff: {side} body: {response['invalid']}")
    if not python["invalid"] and not rust["invalid"]:
        diffs.extend(check_parity.compare(python["body"], rust["body"]))
    verify = case.get("verify")
    if verify is not None:
        for side, response in (("python", python), ("rust", rust)):
            diffs.extend(f"{side} {line}" for line in verify(response))
    return diffs


def _report(name: str, diffs: list[str], stream) -> int:
    if diffs:
        print(f"DIFF {name}", file=stream)
        for line in diffs:
            print(f"  {line}", file=stream)
        return 1
    print(f"OK {name}", file=stream)
    return 0


def check_cases(
    cases: list[dict],
    python_url: str,
    rust_url: str,
    timeout: float = DEFAULT_TIMEOUT,
    stream=sys.stdout,
    *,
    state=None,
    timestamps=None,
) -> int:
    """Send every case to both servers; print OK/DIFF; return the diff count.

    ``state`` (when given) returns both backends' tables as
    ``{name: (count, rows)}``, compared after every case; a case marked
    ``no_write`` must leave them untouched. ``timestamps`` (when given) returns
    each backend's raw ``{card_id: updated_at}``, read before and after a case
    marked ``bumps`` so a missing or unexpected bump is a diff.
    """
    failed = 0
    for case in cases:
        before = state() if state is not None else None
        stamps = timestamps() if timestamps is not None else None
        diffs = diff_case(
            case,
            send_request(python_url, case, timeout),
            send_request(rust_url, case, timeout),
        )
        if state is not None:
            after = state()
            diffs.extend(diff_tables(*after))
            if case.get("no_write"):
                for side, (was, now) in zip(("python", "rust"), zip(before, after)):
                    if was != now:
                        diffs.append(f"{side} wrote on a {case['expect']}")
        if timestamps is not None and case.get("bumps"):
            diffs.extend(diff_bumps(stamps, timestamps(), case["bumps"]))
        failed += _report(case["name"], diffs, stream)
    return failed


# --- SQLite rows -------------------------------------------------------------


def clone_db(source: Path, target: Path) -> None:
    """Copy a live SQLite DB with the backup API (never a raw file copy)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def normalize_row(row: dict) -> dict:
    """Mask the per-run comment id and timestamps; keep everything else exact."""
    masked = {name: row[name] for name in COMMENT_COLUMNS}
    masked["id"] = check_parity.ID_MASK
    return check_parity.normalize(masked)


def normalize_card_row(row: dict) -> dict:
    """Mask only the volatile `updated_at`; ids, lists and positions stay exact."""
    masked = {name: row[name] for name in CARD_COLUMNS}
    masked["updated_at"] = check_parity.TIMESTAMP_MASK
    return masked


def read_comments(db: Path, card_id: str) -> tuple[int, list[dict]]:
    """Return the whole-table comment count and this card's normalized rows."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT {', '.join(COMMENT_COLUMNS)} FROM comments"
            " WHERE card_id = ? ORDER BY seq",
            (str(card_id),),
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
    finally:
        conn.close()
    return int(total), [normalize_row(dict(row)) for row in rows]


def read_cards(db: Path) -> tuple[int, list[dict]]:
    """Return the whole-table card count and every normalized card row."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT {', '.join(CARD_COLUMNS)} FROM cards ORDER BY id"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    finally:
        conn.close()
    return int(total), [normalize_card_row(dict(row)) for row in rows]


def normalize_created_card_row(row: dict) -> dict:
    """Mask a created card's generated id and both timestamps."""
    masked = {name: row[name] for name in CARD_COLUMNS}
    masked["id"] = check_parity.ID_MASK
    masked["created_at"] = check_parity.TIMESTAMP_MASK
    masked["updated_at"] = check_parity.TIMESTAMP_MASK
    return masked


def read_created_cards(db: Path) -> tuple[int, list[dict]]:
    """Return every card, ordered by list/position (ids are masked per backend)."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT {', '.join(CARD_COLUMNS)} FROM cards"
            " ORDER BY list_id, position, title"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    finally:
        conn.close()
    return int(total), [normalize_created_card_row(dict(row)) for row in rows]


def normalize_card_label_row(row: dict) -> dict:
    """Mask both generated ids and the timestamp; the titles name the row."""
    return {
        "card_id": check_parity.ID_MASK,
        "label_id": check_parity.ID_MASK,
        "created_at": check_parity.TIMESTAMP_MASK,
        "card_title": row["card_title"],
        "label_title": row["label_title"],
    }


def read_card_labels(db: Path) -> tuple[int, list[dict]]:
    """Return every label link, titled by the card and label it joins."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT cl.card_id, cl.label_id, cl.created_at,
                   cards.title AS card_title, labels.title AS label_title
            FROM card_labels cl
            JOIN cards ON cards.id = cl.card_id
            JOIN labels ON labels.id = cl.label_id
            ORDER BY card_title, label_title
            """
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM card_labels").fetchone()[0]
    finally:
        conn.close()
    return int(total), [normalize_card_label_row(dict(row)) for row in rows]


def normalize_label_row(row: dict) -> dict:
    """Mask the per-run id and timestamps; title, color and position stay exact."""
    masked = {name: row[name] for name in LABEL_COLUMNS}
    masked["id"] = check_parity.ID_MASK
    masked["created_at"] = check_parity.TIMESTAMP_MASK
    masked["updated_at"] = check_parity.TIMESTAMP_MASK
    return masked


def read_labels(db: Path) -> tuple[int, list[dict]]:
    """Return the whole-table label count and every normalized label row.

    Ordered by title, so an auto-created label and a rename show up where a
    reader looks for them; `position` is still a column, so a wrong one diffs.
    """
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT {', '.join(LABEL_COLUMNS)} FROM labels ORDER BY title"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0]
    finally:
        conn.close()
    return int(total), [normalize_label_row(dict(row)) for row in rows]


def normalize_card_link_row(row: dict) -> dict:
    """Mask only `created_at`; both card ids stay exact (all are fixture rows)."""
    masked = {name: row[name] for name in LINK_COLUMNS}
    masked["created_at"] = check_parity.TIMESTAMP_MASK
    return masked


def read_card_links(db: Path) -> tuple[int, list[dict]]:
    """Return the whole-table link count and every normalized link row."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT {', '.join(LINK_COLUMNS)} FROM card_links"
            " ORDER BY blocker_id, blocked_id"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM card_links").fetchone()[0]
    finally:
        conn.close()
    return int(total), [normalize_card_link_row(dict(row)) for row in rows]


def stored_attachment_path(row: dict) -> Path:
    """The row's `storage_path` as a path (one place for the contract check)."""
    return Path(str(row["storage_path"]))


def storage_path_points_at_file(path: Path, attachment_id: str) -> bool:
    """The row must point at `<...>/attachments/<id[:2]>/<id>`, absolutely."""
    return (
        path.is_absolute()
        and path.name == attachment_id
        and path.parent.name == attachment_id[:2]
        and path.parent.parent.name == "attachments"
    )


def normalize_attachment_row(row: dict) -> dict:
    """Mask the minted id and the id inside its path; keep the rest exact.

    `name`, `kind`, `mime_type` and `size_bytes` are what an upload must get
    right; the id suffix inside `url` (empty for a stored upload) is masked with
    the id. `storage_path` must be the absolute `<attachments>/<id[:2]>/<id>` the
    file was written to, so only the per-run prefix and the id are masked: a
    relative or differently laid-out path stays visible as a DIFF instead of
    hiding behind a whole-path mask. :func:`attachment_storage_paths` asserts
    that contract on both sides' raw rows.
    """
    masked = {name: row[name] for name in ATTACHMENT_COLUMNS}
    attachment_id = str(row["id"])
    masked["id"] = check_parity.ID_MASK
    masked["url"] = str(row["url"]).replace(attachment_id, check_parity.ID_MASK)
    masked["storage_path"] = (
        STORAGE_PATH_MASK
        if storage_path_points_at_file(stored_attachment_path(row), attachment_id)
        else check_parity.normalize(str(row["storage_path"]))
    )
    masked["created_at"] = check_parity.TIMESTAMP_MASK
    return masked


def read_attachments(db: Path) -> tuple[int, list[dict]]:
    """Return the whole-table attachment count and every normalized row.

    Ordered by the two columns a writer decides, never by the per-backend id.
    """
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT {', '.join(ATTACHMENT_COLUMNS)} FROM attachments"
            " ORDER BY card_id, name"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0]
    finally:
        conn.close()
    return int(total), [normalize_attachment_row(dict(row)) for row in rows]


def _octal_mode(path: Path) -> str:
    """`0o700`-style mode string for a file or directory."""
    return oct(path.stat().st_mode & 0o777)


def scan_attachment_files(directory: Path) -> list[dict]:
    """Every stored file as id-free evidence: payload hash, modes and layout.

    Ids are minted per backend, so only what the contract fixes is kept: the
    bytes (`sha256`), the file mode, the `0700` mode of its `<id[:2]>` dir and of
    the attachments root, whether the file sits one directory deep under the
    root named after its own two-character prefix, and whether its prefix dir
    holds more than one file. A missing root scans empty.
    """
    rows: list[dict] = []
    if not directory.is_dir():
        return rows
    root_mode = _octal_mode(directory)
    files = [path for path in directory.rglob("*") if path.is_file()]
    per_dir = collections.Counter(path.parent for path in files)
    for path in files:
        rows.append(
            {
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "mode": _octal_mode(path),
                "dir_mode": _octal_mode(path.parent),
                "root_mode": root_mode,
                "layout": path.parent.parent == directory
                and path.parent.name == path.name[:2],
                "shared_prefix": per_dir[path.parent] > 1,
            }
        )
    return sorted(
        rows,
        key=lambda row: (row["sha256"], row["mode"], row["dir_mode"], row["layout"]),
    )


def read_attachment_files(db: Path) -> tuple[int, list[dict]]:
    """Return the files in the attachments dir beside the DB (`<db>/../attachments`).

    Both backends resolve that default the same way, which is why the scan can
    be a group table: it is diffed after every case and is part of the no-write
    probes, so a refused upload that still drops a file is a DIFF.
    """
    rows = scan_attachment_files(db.parent / "attachments")
    return len(rows), rows


def attachment_files(python_db: Path, rust_db: Path) -> list[str]:
    """Both sides stored the four uploads, 0600, under 0700 dirs.

    The table diff only proves the sides agree; this pins the contract: the real
    payload bytes, file mode 0600, attachments root and prefix dir 0700, one
    prefix directory per file, and at least one prefix dir holding two files
    (ids are 19-digit nanosecond stamps, so every id minted in a run shares the
    leading two digits — a rejection that leaks a file would break the list).
    """
    expected = sorted((digest, "0o600") for digest in ATTACHMENT_FILE_HASHES)
    diffs: list[str] = []
    for side, db in (("python", python_db), ("rust", rust_db)):
        rows = scan_attachment_files(db.parent / "attachments")
        stored = [(row["sha256"], row["mode"]) for row in rows]
        if stored != expected:
            diffs.append(f"{side} files: {stored!r} != {expected!r}")
        if not all(row["layout"] for row in rows):
            diffs.append(f"{side} files are not stored as <id[:2]>/<id>: {rows!r}")
        if not rows or any(
            row["root_mode"] != "0o700" or row["dir_mode"] != "0o700" for row in rows
        ):
            diffs.append(f"{side} attachments dirs are not 0700: {rows!r}")
        if not any(row["shared_prefix"] for row in rows):
            diffs.append(f"{side} uploads did not share an <id[:2]> dir: {rows!r}")
    return diffs


def attachment_storage_paths(python_db: Path, rust_db: Path) -> list[str]:
    """Every raw `attachments` row points at the file it stored, on both sides.

    The masked table diff cannot assert this: the run prefix differs per backend
    and the id is masked, so only a raw read proves `storage_path` is absolute
    and ends with `attachments/<id[:2]>/<id>` (a relative path or a path spliced
    onto the wrong directory would leave the file orphaned).
    """
    diffs: list[str] = []
    for side, db in (("python", python_db), ("rust", rust_db)):
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, storage_path FROM attachments ORDER BY card_id, name"
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            attachment_id = str(row["id"])
            path = Path(str(row["storage_path"]))
            if not storage_path_points_at_file(path, attachment_id):
                diffs.append(
                    f"{side} {attachment_id} storage_path: {row['storage_path']!r} "
                    "is not absolute <attachments>/<id[:2]>/<id>"
                )
    return diffs


def read_updated_at(db: Path) -> dict[str, str]:
    """Every card's raw `updated_at`, unmasked: a bump is visible only here."""
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute("SELECT id, updated_at FROM cards").fetchall()
    finally:
        conn.close()
    return {str(card_id): str(stamp) for card_id, stamp in rows}


def read_description(db: Path, card_id: str) -> str:
    """One card's stored description, unmasked: the footer must survive exactly."""
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT description FROM cards WHERE id = ?", (card_id,)
        ).fetchone()
    finally:
        conn.close()
    return "" if row is None else str(row[0])


def footer_rows(python_db: Path, rust_db: Path) -> list[str]:
    """Both DBs kept the edited footer card's session footer, byte for byte."""
    expected = f"{FOOTER_BODY}\n\n{FOOTER_TAG}"
    return [
        f"{side} description: {stored!r} != {expected!r}"
        for side, db in (("python", python_db), ("rust", rust_db))
        if (stored := read_description(db, FOOTER_CARD)) != expected
    ]


def diff_bumps(before, after, bumped: list[str]) -> list[str]:
    """`updated_at` must move for the edited card and stay put for every other.

    Both backends store second-precision stamps, so this is asserted on the
    first edit of a card: a later edit in the same second reuses its stamp.
    """
    diffs: list[str] = []
    for side, was, now in zip(("python", "rust"), before, after):
        for card in bumped:
            if now.get(card) == was.get(card):
                diffs.append(
                    f"{side} {card} updated_at was not bumped: "
                    f"{now.get(card)!r} == {was.get(card)!r}"
                )
        for card, stamp in was.items():
            if card not in bumped and now.get(card) != stamp:
                diffs.append(
                    f"{side} {card} updated_at changed: {stamp!r} -> {now.get(card)!r}"
                )
    return diffs


def diff_state(table: str, python, rust) -> list[str]:
    """Diff one table as both backends stored it: row count, then rows."""
    (python_total, python_rows), (rust_total, rust_rows) = python, rust
    diffs: list[str] = []
    if python_total != rust_total:
        diffs.append(f"{table} row count: {python_total} != {rust_total}")
    diffs.extend(check_parity.compare(python_rows, rust_rows))
    return diffs


def diff_tables(python: dict, rust: dict) -> list[str]:
    """Diff every table a group tracks, one `diff_state` call per table."""
    return [
        line
        for name, rows in python.items()
        for line in diff_state(name, rows, rust[name])
    ]


def diff_comments(python: tuple[int, list[dict]], rust: tuple[int, list[dict]]) -> list[str]:
    """Diff the comment rows both backends wrote: table count, then rows."""
    return diff_state("comments", python, rust)


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over its own fixture copy."""

    def __init__(self, db: Path, attachments: Path, root: Path):
        self.db = db
        self.attachments = attachments
        self.root = root
        self.board: BuiltinBoard | None = None
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.board = BuiltinBoard(
            self.db,
            self.attachments,
            public_url=capture_goldens.PUBLIC_URL,
            trigger_label=capture_goldens.TRIGGER_LABEL,
        )
        self.saved = {name: getattr(runtime, name) for name in RUNTIME_GLOBALS}
        runtime.BOARD = self.board
        runtime.AGENT = types.SimpleNamespace(name="opencode")
        runtime.TRIGGER_LABEL = capture_goldens.TRIGGER_LABEL
        runtime.TASKS_ROOT = self.root / "tasks"
        runtime.STATE_ROOT = self.root / "state"
        runtime.REPOS_ROOT = self.root / "repos"
        runtime.EXPLICIT_REPOS = {}
        # The upload group pins the cap so its oversize body stays cheap.
        runtime.MAX_ATTACHMENT_BYTES = ATTACHMENT_LIMIT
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
        kanban.invalidate()
        return False


class RustServer:
    """``belphegord`` on a free port, isolated from the host config and home."""

    def __init__(self, env_root: Path, db: Path, verbose: bool = False):
        self.env_root = env_root
        self.db = db
        self.verbose = verbose
        self.proc: subprocess.Popen | None = None
        self.tail: collections.deque[str] = collections.deque(maxlen=check_rust.LOG_TAIL)
        self.base_url = ""

    def __enter__(self) -> "RustServer":
        if not check_rust.BINARY.is_file():
            raise SetupError(f"binary missing: {check_rust.BINARY}")
        port = check_rust.free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        env = check_rust.server_env(self.env_root, self.db)
        # Same cap as the in-process Python side, so the oversize case is 1 MiB.
        env["BELPHEGOR_MAX_ATTACHMENT_MB"] = str(ATTACHMENT_LIMIT_MB)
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


# --- runner ------------------------------------------------------------------


def endpoint_groups(
    card_id: str,
    other_card: str,
    doing: str,
    board_id: str,
    todo: str,
    edit_card: str,
    labels: dict[str, str],
    foreign_card: str = FOREIGN_CARD,
) -> list[dict]:
    """One group per write endpoint: its cases, tables and row checks.

    Creates run after the moves, so they add cards with generated ids to the
    list the moves emptied; edits run next, on the card no move enqueued plus
    the footer card seeded into both clones, so the whole-table diff sees only
    those two cards' title/description change. Labels run next, on that same
    untouched card, and diff the board labels they add/rename/delete; links run
    next because they need the final graph state, and diff the whole
    ``card_links`` table. Uploads run last: they write no card row, and their
    group compares the ``attachments`` table plus the files each backend stored
    beside its DB. ``checks`` are group-level assertions on the raw rows the
    masked diffs hide.
    """
    return [
        {
            "cases": request_cases(card_id)
            + [cross_origin_case(card_id), chunked_case(card_id)],
            "tables": {"comments": lambda db: read_comments(db, card_id)},
        },
        {
            "cases": move_cases(card_id, other_card, doing),
            "tables": {"cards": read_cards},
        },
        {
            "cases": create_cases(board_id, todo),
            "tables": {
                "created_cards": read_created_cards,
                "card_labels": read_card_labels,
            },
        },
        {
            # Same whole-table view as a create: ids and timestamps masked, so
            # the edited card's title/description/list/position must still match;
            # `bumps`/`footer_rows` read the raw rows the mask hides.
            "cases": edit_cases(edit_card),
            "tables": {"edited_cards": read_created_cards},
            "checks": {"footer_rows": footer_rows},
        },
        {
            # `label_cards` is here because add/remove answer with the whole card
            # envelope: a label write that also touched its card row is a DIFF.
            # The create-card mask is required: by now the created cards carry
            # per-backend ids, and the titles/positions still compare exactly.
            "cases": label_cases(
                edit_card, labels["bug"], labels[capture_goldens.TRIGGER_LABEL]
            ),
            "tables": {
                "labels": read_labels,
                "card_labels": read_card_labels,
                "label_cards": read_created_cards,
            },
        },
        {
            # The edge table only: both card ids are fixture rows (one seeded
            # foreign board), so only `created_at` is masked and the response's
            # `blocked_by`/`blocks` arrays compare exactly in the body diff.
            "cases": link_cases(edit_card, card_id, foreign_card),
            "tables": {"card_links": read_card_links},
        },
        {
            # Uploads run last: they write no card row, so the earlier groups'
            # final state is untouched. The files beside each DB are a table
            # too, so a refused upload that leaks one is a no-write DIFF, and
            # `attachment_layout` pins bytes/mode/dirs beyond side parity while
            # `attachment_storage` proves each raw row points at its file.
            "cases": attachment_cases(edit_card),
            "tables": {
                "attachments": read_attachments,
                "attachment_files": read_attachment_files,
            },
            "checks": {
                "attachment_layout": attachment_files,
                "attachment_storage": attachment_storage_paths,
            },
        },
    ]


def run(
    python_url: str,
    rust_url: str,
    python_db: Path,
    rust_db: Path,
    card_id: str,
    other_card: str,
    doing: str,
    board_id: str,
    todo: str,
    edit_card: str,
    labels: dict[str, str],
    timeout: float = DEFAULT_TIMEOUT,
    stream=sys.stdout,
    *,
    foreign_card: str = FOREIGN_CARD,
) -> int:
    """Compare every case, then the tables each group left in both clones."""
    failed = 0
    reports = 0
    for group in endpoint_groups(
        card_id, other_card, doing, board_id, todo, edit_card, labels, foreign_card
    ):
        tables = group["tables"]

        def state(tables=tables) -> tuple[dict, dict]:
            return (
                {name: read(python_db) for name, read in tables.items()},
                {name: read(rust_db) for name, read in tables.items()},
            )

        def stamps() -> tuple[dict, dict]:
            return read_updated_at(python_db), read_updated_at(rust_db)

        failed += check_cases(
            group["cases"],
            python_url,
            rust_url,
            timeout,
            stream,
            state=state,
            timestamps=stamps,
        )
        python, rust = state()
        for name in tables:
            failed += _report(
                f"{name}_rows", diff_state(name, python[name], rust[name]), stream
            )
        for name, check in group.get("checks", {}).items():
            failed += _report(name, check(python_db, rust_db), stream)
        reports += len(group["cases"]) + len(tables) + len(group.get("checks", {}))

    print(f"write_parity: {reports - failed} OK, {failed} DIFF", file=stream)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare POST /api/kanban/comments, POST /api/kanban/move, "
            "POST /api/kanban/cards, POST /api/kanban/edit, "
            "POST /api/kanban/labels, POST /api/kanban/links and "
            "POST /api/kanban/attachments on the Python handler and belphegord: "
            "HTTP answer plus the rows and files actually written."
        )
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument("--verbose", action="store_true", help="stream the server's output")
    args = parser.parse_args(argv)

    if not args.no_build:
        if shutil.which("cargo") is None:
            print(
                "write_parity: cargo not found on PATH; install Rust or pass --no-build "
                "with an existing binary",
                file=sys.stderr,
            )
            return 2
        code = check_rust.build(ROOT / "rust" / "Cargo.toml")
        if code != 0:
            print(f"write_parity: cargo build failed (exit {code})", file=sys.stderr)
            return 2
    if not check_rust.BINARY.is_file():
        print(f"write_parity: binary missing: {check_rust.BINARY}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-write-parity-") as tmp_name:
        tmp = Path(tmp_name)
        fixture = capture_goldens.build_fixture(tmp / "fixture")
        board_id = fixture["board_id"]
        card_id, other_card = fixture["card_ids"][:2]
        edit_card = fixture["card_ids"][2]
        snapshot = fixture["board"].board_snapshot(board_id)
        lists = {column["name"]: column["id"] for column in snapshot["columns"]}
        labels = {label["title"]: label["id"] for label in snapshot["labels"]}
        fixture["board"].close()
        source = tmp / "fixture" / "board.sqlite3"
        python_db = tmp / "python" / "board.sqlite3"
        rust_db = tmp / "rust" / "board.sqlite3"
        clone_db(source, python_db)
        clone_db(source, rust_db)
        # The footer card goes into both clones (never `build_fixture`), so the
        # edit group can assert the session footer Python re-attaches.
        seed_footer_card(python_db, board_id, lists["Doing"])
        seed_footer_card(rust_db, board_id, lists["Doing"])
        # A second board with one card, so the link group has a real foreign card.
        seed_foreign_card(python_db)
        seed_foreign_card(rust_db)
        try:
            with PythonServer(
                python_db, tmp / "python" / "attachments", tmp / "python"
            ) as python, RustServer(tmp / "rust", rust_db, args.verbose) as rust:
                return run(
                    python.base_url,
                    rust.base_url,
                    python_db,
                    rust_db,
                    card_id,
                    other_card,
                    lists["Doing"],
                    board_id,
                    lists["To-Do"],
                    edit_card,
                    labels,
                )
        except SetupError as exc:
            print(f"write_parity: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
