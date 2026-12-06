"""Planka v2 board provider implementation.

Connects Belphegor to a self-hosted Planka v2 instance (with live WebSocket UI updates,
PostgreSQL persistence, native Markdown comments, and outbound webhooks).

Design choices tailored for Planka:
- Uses `X-Api-Key` authentication (separate optional `PLANKA_BOT_API_KEY` for a dedicated
  `viewer` + `canComment=true` bot user, falling back to a `🤖 Bridge` prefix if omitted).
- Stores `session:<uuid>` as an invisible Markdown HTML comment (`<!-- agy-session:<uuid> -->`)
  at the end of the card description so Planka's board label picker stays uncluttered with only
  status/access labels (`agy`, `audited`, `audit:*`, `access:*`).
- Maps hex colors to Planka's named label color palette automatically.
"""

from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from providers import Attachment, BoardProvider, Comment, Label, Task, WebhookEvent

log = logging.getLogger("bridge.planka")

PLANKA_EVENTS = ["cardCreate", "cardUpdate", "cardLabelCreate", "cardLabelDelete", "commentCreate"]
SESSION_TAG_RE = re.compile(r"\n*<!--\s*(?:agy|claude|opencode|kanban)-session:([A-Za-z0-9._-]+)\s*-->\s*$")
SESSION_TAG_ANYWHERE_RE = re.compile(r"<!--\s*(?:agy|claude|opencode|kanban)-session:[A-Za-z0-9._-]+\s*-->")
# How long an edit's own cardUpdate webhook is ignored (covers delivery delay,
# including the admin-key fallback where the doer is not the bot user).
SUPPRESSED_UPDATE_TTL_SECONDS = 10.0

# Map bridge hex colors to Planka v2 Label.COLORS
HEX_TO_PLANKA_COLOR = {
    "4caf50": "fresh-salad",     # audited
    "e53935": "berry-red",       # audit:*
    "7e57c2": "lilac-eyes",      # access:*
    "9e9e9e": "muddy-grey",      # session:* / scratch
    "4f7cff": "lagoon-blue",     # agy trigger / worktree
    "fbc02d": "egg-yellow",      # plan-first
    "1e88e5": "antique-blue",    # repo:*
    "fb8c00": "pumpkin-orange",  # in-place
    "ff9800": "pumpkin-orange",  # audit-request (on-demand audit trigger)
    "43a047": "sunny-grass",     # direct
    "00acc1": "turquoise-sea",   # model:*
    "ad1457": "pink-tulip",      # just-do-it
}


def _planka_color(color: str) -> str:
    c = (color or "").strip().lstrip("#").lower()
    if c in HEX_TO_PLANKA_COLOR:
        return HEX_TO_PLANKA_COLOR[c]
    if "-" in c:
        return c  # already a Planka named color
    return "lagoon-blue"


def _safe_filename(name: str, fallback: str = "file") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._")
    return cleaned[:100] or fallback


def _attachment_size(data: dict) -> int:
    """Return an attachment's byte size from Planka v2 ``data``.

    Planka v2 exposes the size as ``data.size``; older payloads used
    ``data.sizeInBytes``. Malformed/missing values resolve to ``0``.
    """
    if not isinstance(data, dict):
        return 0
    for key in ("size", "sizeInBytes"):
        value = data.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def _encode_multipart(
    fields: list[tuple[str, str]],
    file_field: str,
    filename: str,
    content_type: str,
    data: bytes,
) -> tuple[bytes, str]:
    """Build a multipart/form-data body with text fields first (required by Sails/Skipper)."""
    boundary = f"----KanbanBridge{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, val in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{val}\r\n"
            ).encode("utf-8")
        )
    safe_fn = filename.replace('"', "_").replace("\r", "").replace("\n", "")
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_fn}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(data)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# Lists of this name are created (or repaired) as `closed`, so cards in them count as completed.
DONE_LIST_NAMES = {"done"}
# Lists retired from the standard board. They are hidden from board listings and
# snapshots defensively so a failed deletion cannot resurrect them in the native
# `/kanban` UI. Their cards are excluded from snapshots as well (see
# `board_snapshot`), keeping every returned `list_id` backed by a visible column.
RETIRED_LIST_NAMES = frozenset({"auditing", "flagged"})
MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024

# Raster image types the native board may render inline; SVG/HTML stay downloads.
INLINE_IMAGE_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
)


def _is_inline_image(mime: str, image_data: Any = None) -> bool:
    """True only for raster images the board serves inline (never SVG/HTML)."""
    base = str(mime or "").lower().split(";")[0].strip()
    if base:
        return base in INLINE_IMAGE_TYPES
    return bool(image_data)


# Captured once so an injected transport (tests/embedders patching
# ``urllib.request.urlopen``) is honoured; production uses the no-redirect opener.
_STDLIB_URLOPEN = urllib.request.urlopen


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the ``X-Api-Key`` header is never forwarded to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_attachment(req: urllib.request.Request):
    """Open an attachment request without following redirects (3xx -> ``ValueError``)."""
    transport = urllib.request.urlopen
    if transport is not _STDLIB_URLOPEN:
        return transport(req, timeout=60)
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        resp = opener.open(req, timeout=60)
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            raise ValueError("attachment redirected") from None
        raise
    if resp is None:
        raise ValueError("attachment redirected")
    return resp


class PlankaBoard(BoardProvider):
    name = "planka"
    webhook_path = "/planka"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        webhook_secret: str,
        webhook_url: str,
        bot_api_key: str | None = None,
        bot_username: str = "bridge",
        bot_marker: str = "🤖 Bridge",
        reconcile_interval: int = 60,
        api_base: str | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_url = (api_base or self.base_url).rstrip("/") + "/api"
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.webhook_url = webhook_url
        self.bot_api_key = bot_api_key or None
        self.bot_username = bot_username
        self.bot_marker = bot_marker
        self.reconcile_interval = reconcile_interval
        self._bot_user_id: str | None = None
        self._self_username: str | None = None
        self._self_username_resolved = False
        self._suppressed_updates: dict[str, list[float]] = {}
        self._suppressed_updates_lock = threading.Lock()

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "PlankaBoard":
        port = int(env.get("BELPHEGOR_PORT", "8787"))
        bot_user = env.get("BOT_USERNAME", "bridge")
        public_url = env.get("PLANKA_URL", "http://localhost:8787/board")
        return cls(
            base_url=public_url,
            api_base="http://127.0.0.1:3000",
            api_key=env["PLANKA_API_KEY"],
            webhook_secret=env["WEBHOOK_SECRET"],
            webhook_url=env.get("PLANKA_WEBHOOK_URL") or f"http://127.0.0.1:{port}/planka",
            bot_api_key=env.get("PLANKA_BOT_API_KEY"),
            bot_username=bot_user,
            bot_marker=env.get("BOT_MARKER", f"🤖 {bot_user.capitalize()}"),
            reconcile_interval=int(env.get("BELPHEGOR_RECONCILE_EVERY", "60")),
        )

    # ---------- low-level HTTP ----------

    def _api(self, method: str, path: str, body=None, api_key: str | None = None):
        req = urllib.request.Request(
            self.api_url + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "X-Api-Key": api_key or self.api_key,
                "Content-Type": "application/json",
            },
        )
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read()
                return json.loads(raw, strict=False) if raw else None
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt == 3:
                    raise
                time.sleep(0.5 * 2**attempt)

    def _mark_update_suppressed(self, task_id: str) -> None:
        """Remember that the next cardUpdate webhook for this card is our own."""
        now = time.monotonic()
        tid = str(task_id)
        with self._suppressed_updates_lock:
            for key in list(self._suppressed_updates):
                fresh = [
                    ts
                    for ts in self._suppressed_updates[key]
                    if now - ts < SUPPRESSED_UPDATE_TTL_SECONDS
                ]
                if fresh:
                    self._suppressed_updates[key] = fresh
                else:
                    del self._suppressed_updates[key]
            self._suppressed_updates.setdefault(tid, []).append(now)

    def _consume_suppressed_update(self, task_id: str) -> bool:
        """Consume one pending self-edit webhook for this card, if any."""
        now = time.monotonic()
        tid = str(task_id)
        with self._suppressed_updates_lock:
            stamps = [
                ts
                for ts in self._suppressed_updates.get(tid, [])
                if now - ts < SUPPRESSED_UPDATE_TTL_SECONDS
            ]
            if not stamps:
                self._suppressed_updates.pop(tid, None)
                return False
            stamps.pop(0)
            if stamps:
                self._suppressed_updates[tid] = stamps
            else:
                self._suppressed_updates.pop(tid, None)
            return True

    def _format_bot_text(self, md_text: str) -> str:
        if self.bot_api_key:
            return md_text
        return f"**{self.bot_marker}**\n\n{md_text}"

    def _resolve_bot_user_id(self) -> str | None:
        if self._bot_user_id:
            return self._bot_user_id
        if not self.bot_api_key:
            return None
        try:
            data = self._api("GET", "/users/me", api_key=self.bot_api_key) or {}
            uid = (data.get("item") or {}).get("id")
            if uid:
                self._bot_user_id = str(uid)
        except Exception:
            log.warning("could not resolve Planka bot user ID", exc_info=True)
        return self._bot_user_id

    def _resolve_self_username(self) -> str | None:
        """Return the human/admin username for the default API key, cached.

        Returns None when the lookup is unavailable (e.g. a minimal Planka token),
        warning once so card details still load and the UI can fall back to `!is_bot`.
        """
        if self._self_username_resolved:
            return self._self_username
        self._self_username_resolved = True
        try:
            data = self._api("GET", "/users/me") or {}
            username = (data.get("item") or {}).get("username")
            if username:
                self._self_username = str(username)
        except Exception:
            log.warning("could not resolve Planka viewer username", exc_info=True)
        return self._self_username

    def _get_board_bundle(self, board_id: str) -> dict:
        return self._api("GET", f"/boards/{board_id}") or {}

    def _build_task(
        self,
        card: dict,
        board_labels_by_id: dict[str, dict],
        card_label_ids: list[str],
        lists_by_id: dict[str, dict],
        board_name: str = "",
    ) -> Task:
        raw_desc = card.get("description") or ""
        labels: list[Label] = []
        for lid in card_label_ids:
            lbl = board_labels_by_id.get(str(lid))
            if lbl and lbl.get("name"):
                labels.append(
                    Label(id=str(lbl["id"]), title=lbl["name"], color=lbl.get("color") or "")
                )

        m = SESSION_TAG_RE.search(raw_desc)
        if m:
            session_id = m.group(1)
            desc_clean = raw_desc[: m.start()].rstrip()
            if not any(l.title.startswith("session:") for l in labels):
                labels.append(Label(id="__desc_session__", title=f"session:{session_id}", color="muddy-grey"))
        else:
            desc_clean = raw_desc.strip()

        lst = lists_by_id.get(str(card.get("listId") or "")) or {}
        list_name = (lst.get("name") or "").strip().lower()
        is_done = list_name == "done" or lst.get("type") == "closed"

        return Task(
            id=str(card["id"]),
            title=card.get("name") or "",
            description_text=desc_clean,
            project_id=str(card.get("boardId") or ""),
            project_name=board_name,
            done=is_done,
            index=str(card["id"])[-4:],
            labels=labels,
        )

    def _to_comment(self, raw: dict, users_by_id: dict[str, dict]) -> Comment:
        text = (raw.get("text") or "").strip()
        uid = str(raw.get("userId") or "")
        user = users_by_id.get(uid) or {}
        username = user.get("username") or user.get("name") or ""
        return Comment(
            id=str(raw["id"]),
            body_text=text,
            body_raw=text,
            author_username=username,
            created_at=str(raw.get("createdAt") or ""),
        )

    # ---------- BoardProvider methods ----------

    def _close_done_lists(self) -> None:
        """Repair Done lists created as `active` (e.g. by older `create_board` calls) so cards in them complete."""
        proj_data = self._api("GET", "/projects") or {}
        for b in (proj_data.get("included") or {}).get("boards") or []:
            bid = str(b["id"])
            lists = (self._get_board_bundle(bid).get("included") or {}).get("lists") or []
            for lst in lists:
                if (lst.get("name") or "").strip().lower() in DONE_LIST_NAMES and lst.get("type") == "active":
                    try:
                        self._api("PATCH", f"/lists/{lst['id']}", {"type": "closed"})
                        log.info("set Done list %s on Planka board %s (%s) to closed", lst["id"], bid, b.get("name"))
                    except urllib.error.HTTPError as e:
                        log.warning("could not close Done list %s on board %s: %s", lst["id"], bid, e)

    def ensure_setup(self) -> None:
        # 1. Ensure global Planka webhook pointing to our listener exists with current events
        webhooks = (self._api("GET", "/webhooks") or {}).get("items") or []
        desired_events = ",".join(PLANKA_EVENTS)
        existing_hook = None
        for h in webhooks:
            url = h.get("url") or ""
            if url == self.webhook_url:
                existing_hook = h
            elif url.endswith("/planka") and ":8787/" in url:
                self._api("DELETE", f"/webhooks/{h['id']}")
                log.info("removed old Planka webhook %s", url)
        if existing_hook is None:
            self._api(
                "POST",
                "/webhooks",
                {
                    "name": "belphegor",
                    "url": self.webhook_url,
                    "accessToken": self.webhook_secret,
                    "events": desired_events,
                },
            )
            log.info("registered Planka webhook %s", self.webhook_url)
        elif set(existing_hook.get("events") or []) != set(PLANKA_EVENTS):
            self._api("PATCH", f"/webhooks/{existing_hook['id']}", {"events": desired_events})
            log.info("updated Planka webhook events -> %s", desired_events)

        self._close_done_lists()

        # 2. Ensure bot user has editor membership on every board (so moves, checklists,
        # labels, and comments all appear as the bot in Planka's Actions feed).
        bot_uid = self._resolve_bot_user_id()
        if not bot_uid:
            return
        proj_data = self._api("GET", "/projects") or {}
        boards = (proj_data.get("included") or {}).get("boards") or []
        for b in boards:
            bid = str(b["id"])
            bundle = self._get_board_bundle(bid)
            memberships = (bundle.get("included") or {}).get("boardMemberships") or []
            bot_m = next((m for m in memberships if str(m.get("userId")) == bot_uid), None)
            if bot_m is None:
                try:
                    self._api(
                        "POST",
                        f"/boards/{bid}/board-memberships",
                        {"userId": bot_uid, "role": "editor"},
                    )
                    log.info("added bot user %s (editor) to Planka board %s (%s)", self.bot_username, bid, b.get("name"))
                except urllib.error.HTTPError as e:
                    if e.code != 409:  # already member
                        log.warning("could not add bot to board %s: %s", bid, e)
            elif bot_m.get("role") != "editor":
                try:
                    self._api(
                        "PATCH",
                        f"/board-memberships/{bot_m['id']}",
                        {"role": "editor"},
                    )
                    log.info("upgraded bot user %s to editor on Planka board %s (%s)", self.bot_username, bid, b.get("name"))
                except urllib.error.HTTPError as e:
                    log.warning("could not upgrade bot role on board %s: %s", bid, e)

    def list_boards(self) -> list[dict[str, Any]]:
        proj_data = self._api("GET", "/projects") or {}
        boards = (proj_data.get("included") or {}).get("boards") or []
        out: list[dict[str, Any]] = []
        for b in boards:
            bid = str(b["id"])
            bundle = self._get_board_bundle(bid)
            item = bundle.get("item") or b
            bname = item.get("name") or bid
            inc = bundle.get("included") or {}
            lists = sorted(
                [
                    l
                    for l in (inc.get("lists") or [])
                    if l.get("type") in ("active", "closed")
                    and l.get("name")
                    and str(l["name"]).strip().lower() not in RETIRED_LIST_NAMES
                ],
                key=lambda l: l.get("position") or 0,
            )
            list_names = [str(l["name"]).strip() for l in lists]
            active_list_ids = {str(l["id"]) for l in lists}
            cards = [
                c
                for c in (inc.get("cards") or [])
                if str(c.get("listId") or "") in active_list_ids
            ]
            out.append(
                {
                    "id": bid,
                    "name": bname,
                    "url": f"{self.base_url}/boards/{bid}",
                    "columns": list_names,
                    "card_count": len(cards),
                }
            )
        return out

    def create_board(self, name: str, columns: list[str]) -> dict[str, Any]:
        projects = (self._api("GET", "/projects") or {}).get("items") or []
        if not projects:
            raise RuntimeError("no Planka project exists to create the board in")
        project_id = str(projects[0]["id"])
        created = self._api(
            "POST",
            f"/projects/{project_id}/boards",
            {"name": name, "position": 65536},
        )
        bid = str((created or {}).get("item", {}).get("id") or "")
        if not bid:
            raise RuntimeError(f"Planka did not return an id for board {name!r}")
        for i, col in enumerate(columns, start=1):
            list_type = "closed" if col.strip().lower() in DONE_LIST_NAMES else "active"
            self._api(
                "POST",
                f"/boards/{bid}/lists",
                {"type": list_type, "name": col, "position": i * 65536},
            )
        return {
            "id": bid,
            "name": name,
            "url": f"{self.base_url}/boards/{bid}",
            "columns": list(columns),
            "card_count": 0,
        }

    def get_task(self, task_id: str) -> Task:
        data = self._api("GET", f"/cards/{task_id}") or {}
        card = data["item"]
        board_id = str(card["boardId"])
        board = self._get_board_bundle(board_id)
        board_name = (board.get("item") or {}).get("name") or ""
        inc = board.get("included") or {}
        labels_by_id = {str(l["id"]): l for l in (inc.get("labels") or [])}
        lists_by_id = {str(l["id"]): l for l in (inc.get("lists") or [])}
        card_label_ids = [
            str(cl["labelId"])
            for cl in ((data.get("included") or {}).get("cardLabels") or [])
            if str(cl.get("cardId")) == str(card["id"])
        ]
        return self._build_task(card, labels_by_id, card_label_ids, lists_by_id, board_name=board_name)

    def list_triggered_tasks(self, trigger_label: str) -> list[Task]:
        out: list[Task] = []
        proj_data = self._api("GET", "/projects") or {}
        boards = (proj_data.get("included") or {}).get("boards") or []
        for b in boards:
            bundle = self._get_board_bundle(str(b["id"]))
            board_name = (bundle.get("item") or {}).get("name") or b.get("name") or ""
            inc = bundle.get("included") or {}
            labels_by_id = {str(l["id"]): l for l in (inc.get("labels") or [])}
            lists_by_id = {str(l["id"]): l for l in (inc.get("lists") or [])}
            cl_by_card: dict[str, list[str]] = {}
            for cl in inc.get("cardLabels") or []:
                cl_by_card.setdefault(str(cl["cardId"]), []).append(str(cl["labelId"]))
            for card in inc.get("cards") or []:
                lst = lists_by_id.get(str(card.get("listId") or "")) or {}
                if lst.get("type") in ("archive", "trash"):
                    continue
                task = self._build_task(
                    card, labels_by_id, cl_by_card.get(str(card["id"]), []), lists_by_id, board_name=board_name
                )
                if trigger_label in task.label_titles:
                    out.append(task)
        return out

    def get_comments(self, task_id: str) -> list[Comment]:
        data = self._api("GET", f"/cards/{task_id}/comments") or {}
        items = data.get("items") or []
        users_by_id = {str(u["id"]): u for u in ((data.get("included") or {}).get("users") or [])}
        # Sort oldest -> newest deterministically
        items_sorted = sorted(items, key=lambda c: (c.get("createdAt") or "", int(c["id"])))
        return [self._to_comment(c, users_by_id) for c in items_sorted]

    def post_comment(self, task_id: str, md_text: str) -> Comment:
        data = self._api(
            "POST",
            f"/cards/{task_id}/comments",
            {"text": self._format_bot_text(md_text)},
            api_key=self.bot_api_key,
        )
        raw = data["item"]
        return Comment(
            id=str(raw["id"]),
            body_text=(raw.get("text") or "").strip(),
            body_raw=(raw.get("text") or "").strip(),
            author_username=self.bot_username if self.bot_api_key else "",
            created_at=str(raw.get("createdAt") or ""),
        )

    def edit_comment(self, task_id: str, comment_id: str, md_text: str) -> None:
        self._api(
            "PATCH",
            f"/comments/{comment_id}",
            {"text": self._format_bot_text(md_text)},
            api_key=self.bot_api_key,
        )

    def delete_comment(self, task_id: str, comment_id: str) -> None:
        try:
            self._api("DELETE", f"/comments/{comment_id}", api_key=self.bot_api_key)
        except urllib.error.HTTPError:
            pass

    def publish(self, task_id: str, placeholder_id: str, md_text: str) -> None:
        try:
            self.edit_comment(task_id, placeholder_id, md_text)
        except urllib.error.HTTPError:
            log.warning("card %s: editing comment %s failed; posting a new one", task_id, placeholder_id)
            self.post_comment(task_id, md_text)
            self.delete_comment(task_id, placeholder_id)

    def post_user_comment(self, task_id: str, text: str) -> None:
        self._api("POST", f"/cards/{task_id}/comments", {"text": text})

    def _get_or_create_label(self, board_id: str, title: str, color: str) -> dict:
        bundle = self._get_board_bundle(board_id)
        labels = (bundle.get("included") or {}).get("labels") or []
        for l in labels:
            if l.get("name") == title:
                return l
        max_pos = max((l.get("position") or 0 for l in labels), default=0)
        res = self._api(
            "POST",
            f"/boards/{board_id}/labels",
            {"name": title, "color": _planka_color(color), "position": max_pos + 65536},
            api_key=self.bot_api_key,
        )
        return res["item"]

    def add_label(self, task_id: str, title: str, color: str) -> None:
        card = (self._api("GET", f"/cards/{task_id}") or {})["item"]
        lbl = self._get_or_create_label(str(card["boardId"]), title, color)
        try:
            self._api(
                "POST",
                f"/cards/{task_id}/card-labels",
                {"labelId": str(lbl["id"])},
                api_key=self.bot_api_key,
            )
        except urllib.error.HTTPError as e:
            if e.code != 409:  # already attached
                raise

    def attach_session_label(
        self, task_id: str, session_id: str, prefix: str, color: str, provider: str = "agy"
    ) -> None:
        """Store session ID as an invisible Markdown comment in card description."""
        card = (self._api("GET", f"/cards/{task_id}") or {})["item"]
        desc = (card.get("description") or "").rstrip()
        desc = SESSION_TAG_RE.sub("", desc).rstrip()
        marker = provider if provider in ("agy", "claude", "opencode", "kanban") else "kanban"
        tag = f"<!-- {marker}-session:{session_id} -->"
        new_desc = f"{desc}\n\n{tag}" if desc else tag
        self._api("PATCH", f"/cards/{task_id}", {"description": new_desc}, api_key=self.bot_api_key)

    def remove_labels(self, task: Task, predicate: Callable[[str], bool]) -> None:
        for l in task.labels:
            if l.id == "__desc_session__":
                continue
            if predicate(l.title):
                try:
                    self._api(
                        "DELETE",
                        f"/cards/{task.id}/card-labels/labelId:{l.id}",
                        api_key=self.bot_api_key,
                    )
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise

    def move_to(self, task: Task, bucket_name: str) -> bool:
        try:
            bundle = self._get_board_bundle(task.project_id)
            lists = (bundle.get("included") or {}).get("lists") or []
            target = bucket_name.strip().lower()
            lst = next(
                (
                    l
                    for l in lists
                    if l.get("type") in ("active", "closed")
                    and (l.get("name") or "").strip().lower() == target
                ),
                None,
            )
            if not lst:
                return False
            self._api(
                "PATCH",
                f"/cards/{task.id}",
                {"listId": str(lst["id"]), "position": 65536},
                api_key=self.bot_api_key,
            )
            return True
        except urllib.error.HTTPError as e:
            log.warning("card %s: moving to %r failed: %s", task.id, bucket_name, e)
            return False

    def current_bucket(self, task: Task) -> str | None:
        card = (self._api("GET", f"/cards/{task.id}") or {}).get("item")
        if not card:
            return None
        bundle = self._get_board_bundle(str(card["boardId"]))
        lists = (bundle.get("included") or {}).get("lists") or []
        lst = next((l for l in lists if str(l["id"]) == str(card.get("listId"))), None)
        return (lst.get("name") or "").strip().lower() if lst else None

    def task_url(self, task_id: str) -> str:
        return f"{self.base_url}/cards/{task_id}"

    def is_from_bot(self, comment: Comment, doer_username: str | None = None) -> bool:
        if self.bot_marker in comment.body_raw or "🤖 Claude" in comment.body_raw:
            return True
        authors = {comment.author_username, doer_username}
        return bool(self.bot_api_key) and self.bot_username in authors

    def sync_checklist(
        self,
        task_id: str,
        list_name: str,
        items: list[tuple[str, bool]],
        *,
        replace: bool = False,
    ) -> None:
        """Create or update a native Planka Task List (`showOnFrontOfCard=True`) on a card.

        By default (`replace=False`) the sync is append/update-only: matching items are
        updated and new items are added, but items already on the card are left untouched.
        With `replace=True` the passed `items` are authoritative: any existing item whose
        normalized text is not present is deleted, and an empty `items` clears the list.
        """
        if not items and not replace:
            return
        data = self._api("GET", f"/cards/{task_id}") or {}
        inc = data.get("included") or {}
        task_lists = inc.get("taskLists") or []
        tasks = inc.get("tasks") or []

        target_name = list_name.strip() or "Tasks"
        tl = next(
            (t for t in task_lists if (t.get("name") or "").strip().lower() == target_name.lower()),
            None,
        )
        if tl is None:
            if not items:
                # replace-clear for a list that does not exist yet: nothing to do
                # (never create an empty list).
                return
            max_pos = max((t.get("position") or 0 for t in task_lists), default=0)
            tl = self._api(
                "POST",
                f"/cards/{task_id}/task-lists",
                {
                    "name": target_name[:128],
                    "position": max_pos + 65536,
                    "showOnFrontOfCard": True,
                },
                api_key=self.bot_api_key,
            )["item"]
        tl_id = str(tl["id"])

        existing_items = [t for t in tasks if str(t.get("taskListId")) == tl_id]
        by_norm = {(t.get("name") or "").strip().lower(): t for t in existing_items}
        max_item_pos = max((t.get("position") or 0 for t in existing_items), default=0)

        if replace:
            incoming = {raw.strip()[:1024].lower() for raw, _ in items if raw.strip()}
            for t in existing_items:
                norm = (t.get("name") or "").strip().lower()
                if norm not in incoming:
                    tid = t.get("id")
                    if tid:
                        self._api("DELETE", f"/tasks/{tid}", api_key=self.bot_api_key)
                    by_norm.pop(norm, None)

        for raw_name, is_done in items:
            name = raw_name.strip()[:1024]
            if not name:
                continue
            cur = by_norm.get(name.lower())
            if cur is not None:
                if bool(cur.get("isCompleted")) != bool(is_done):
                    self._api(
                        "PATCH",
                        f"/tasks/{cur['id']}",
                        {"isCompleted": bool(is_done)},
                        api_key=self.bot_api_key,
                    )
            else:
                max_item_pos += 65536
                created = self._api(
                    "POST",
                    f"/task-lists/{tl_id}/tasks",
                    {"name": name, "position": max_item_pos, "isCompleted": bool(is_done)},
                    api_key=self.bot_api_key,
                )["item"]
                by_norm[name.lower()] = created

    def open_checklist_items(
        self, task_id: str, exclude_lists: set[str] | None = None
    ) -> list[str]:
        data = self._api("GET", f"/cards/{task_id}") or {}
        inc = data.get("included") or {}
        tasks = inc.get("tasks") or []
        skip = {n.strip().lower() for n in exclude_lists} if exclude_lists else set()
        list_name_by_id = {
            str(tl["id"]): (tl.get("name") or "").strip().lower()
            for tl in inc.get("taskLists") or []
            if tl.get("id") is not None
        }
        return [
            (t.get("name") or "").strip()
            for t in tasks
            if not t.get("isCompleted")
            and list_name_by_id.get(str(t.get("taskListId")), "") not in skip
        ]

    def complete_checklists(
        self, task_id: str, list_names: set[str] | None = None
    ) -> int:
        """Mark incomplete items completed in matching task lists (or all lists if None)."""
        data = self._api("GET", f"/cards/{task_id}") or {}
        inc = data.get("included") or {}
        task_lists = inc.get("taskLists") or []
        tasks = inc.get("tasks") or []
        if not tasks:
            return 0
        norm_targets = {n.strip().lower() for n in list_names} if list_names is not None else None
        list_name_by_id = {
            str(tl["id"]): (tl.get("name") or "").strip().lower()
            for tl in task_lists
            if tl.get("id") is not None
        }
        updated = 0
        for item in tasks:
            if bool(item.get("isCompleted")):
                continue
            if norm_targets is not None:
                lname = list_name_by_id.get(str(item.get("taskListId")), "")
                if lname not in norm_targets:
                    continue
            self._api(
                "PATCH",
                f"/tasks/{item['id']}",
                {"isCompleted": True},
                api_key=self.bot_api_key,
            )
            updated += 1
        return updated

    @property
    def _internal_root(self) -> str:
        """Planka's internal API origin, i.e. ``api_url`` without the trailing ``/api``."""
        return self.api_url.removesuffix("/api")

    def _internal_attachment_url(self, raw_url: str) -> str:
        """Rewrite a Planka attachment path/URL onto the internal host (keep path & query).

        Card attachment payloads may carry absolute URLs on a public hostname that does
        not resolve from the bridge host; only the path/query matters for the download.
        Returns an empty string when there is no path, so callers never fetch a bare host.
        """
        parsed = urllib.parse.urlparse(raw_url or "")
        if not parsed.path:
            return ""
        # The public URL may be mounted under a path prefix (e.g. ``/board``), but the
        # internal Planka origin serves attachments at the root. Strip that prefix so we
        # do not request ``/board/attachments/...`` from the internal host (HTTP 404).
        prefix = urllib.parse.urlparse(self.base_url).path.rstrip("/")
        path = parsed.path
        if prefix and (path == prefix or path.startswith(prefix + "/")):
            path = path[len(prefix):]
        if not path:
            return ""
        url = f"{self._internal_root}{path}"
        if parsed.query:
            url += f"?{parsed.query}"
        return url

    def _rewrite_local_url(self, raw_url: str) -> str:
        """Rewrite a Planka attachment URL onto self.base_url (preserving path & query)."""
        parsed = urllib.parse.urlparse(raw_url)
        if not parsed.path:
            return raw_url
        base = urllib.parse.urlparse(self.base_url)
        return urllib.parse.urlunparse(
            (base.scheme, base.netloc, parsed.path, parsed.params, parsed.query, "")
        )

    def sync_attachments_in(
        self, task_id: str, dest_dir: Path, max_bytes: int = MAX_ATTACHMENT_BYTES
    ) -> list[Attachment]:
        """Download Planka card file attachments into `dest_dir` and return attachment metadata."""
        data = self._api("GET", f"/cards/{task_id}") or {}
        raw_atts = (data.get("included") or {}).get("attachments") or []
        if not raw_atts:
            return []

        results: list[Attachment] = []
        for att in raw_atts:
            aid = str(att.get("id") or "")
            name = str(att.get("name") or "attachment").strip() or "attachment"
            kind = str(att.get("type") or "file").lower()
            adata = att.get("data") or {}
            url = str(adata.get("url") or "")
            if kind == "link":
                results.append(Attachment(id=aid, name=name, kind="link", url=url))
                continue
            if kind != "file" or not url:
                continue

            size_bytes = _attachment_size(adata)
            mime_type = str(adata.get("mimeType") or "")
            is_image = _is_inline_image(mime_type, adata.get("image"))
            if size_bytes > max_bytes:
                log.warning("card %s: skipping attachment %s (%s, %d bytes > limit)", task_id, aid, name, size_bytes)
                results.append(
                    Attachment(
                        id=aid,
                        name=name,
                        kind="file",
                        url=url,
                        mime_type=mime_type,
                        size_bytes=size_bytes,
                        is_image=is_image,
                        local_path=None,
                    )
                )
                continue

            # Preserve extension from download URL or display name so viewers detect images/PDFs
            url_name = Path(urllib.parse.unquote(urllib.parse.urlparse(url).path)).name
            ext = Path(url_name).suffix or Path(name).suffix
            base_stem = Path(name).stem if Path(name).suffix else name
            fname = f"{aid[-6:]}-{_safe_filename(base_stem, 'attachment')}{ext}"
            dest_dir.mkdir(parents=True, exist_ok=True)
            local_path = dest_dir / fname

            if not (local_path.exists() and local_path.stat().st_size > 0 and (not size_bytes or local_path.stat().st_size == size_bytes)):
                dl_url = self._internal_attachment_url(url)
                dl_parsed = urllib.parse.urlparse(dl_url)
                root = urllib.parse.urlparse(self._internal_root)
                if (
                    not dl_url
                    or dl_parsed.scheme not in ("http", "https")
                    or root.scheme not in ("http", "https")
                    or not root.netloc
                    or dl_parsed.hostname != root.hostname
                    or dl_parsed.port != root.port
                ):
                    log.warning(
                        "card %s: attachment %s (%s) has no valid internal URL; skipping",
                        task_id,
                        aid,
                        name,
                    )
                    local_path = None  # type: ignore[assignment]
                else:
                    req = urllib.request.Request(
                        dl_url,
                        headers={"X-Api-Key": self.api_key},
                        method="GET",
                    )
                    try:
                        with _open_attachment(req) as resp:
                            final = urllib.parse.urlparse(resp.geturl() or dl_url)
                            if final.hostname != root.hostname or final.port != root.port:
                                raise ValueError("attachment redirected off the configured Planka host")
                            content = resp.read(max_bytes + 1)
                            if len(content) > max_bytes:
                                log.warning("card %s: attachment %s exceeded %d bytes; skipping", task_id, aid, max_bytes)
                                local_path = None  # type: ignore[assignment]
                            else:
                                tmp_path = local_path.with_suffix(local_path.suffix + ".part")
                                tmp_path.write_bytes(content)
                                tmp_path.replace(local_path)
                                size_bytes = len(content)
                    except Exception:
                        log.warning("card %s: downloading attachment %s (%s) failed", task_id, aid, name, exc_info=True)
                        local_path = None  # type: ignore[assignment]

            results.append(
                Attachment(
                    id=aid,
                    name=name,
                    kind="file",
                    url=url,
                    mime_type=mime_type,
                    size_bytes=size_bytes,
                    is_image=is_image,
                    local_path=local_path,
                )
            )
        return results

    def upload_attachment(
        self,
        task_id: str,
        file_path: Path,
        name: str | None = None,
        *,
        as_user: bool = False,
    ) -> Attachment | None:
        """Upload `file_path` onto a Planka card.

        By default the bot user (`editor` role) owns the upload; ``as_user=True``
        uses the human user's API key so the attachment is attributed to them.
        """
        if not file_path.is_file():
            return None
        raw = file_path.read_bytes()
        display_name = (name or file_path.name).strip()[:128] or file_path.name[:128]
        mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        body, content_type = _encode_multipart(
            fields=[("type", "file"), ("name", display_name)],
            file_field="file",
            filename=file_path.name,
            content_type=mime_type,
            data=raw,
        )
        api_key = self.api_key if as_user else (self.bot_api_key or self.api_key)
        headers = {
            "X-Api-Key": api_key,
            "Content-Type": content_type,
        }
        req = urllib.request.Request(
            f"{self.api_url}/cards/{task_id}/attachments",
            data=body,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read())
        item = payload.get("item") or {}
        adata = item.get("data") or {}
        return Attachment(
            id=str(item.get("id") or ""),
            name=str(item.get("name") or display_name),
            kind="file",
            url=str(adata.get("url") or ""),
            mime_type=str(adata.get("mimeType") or mime_type),
            size_bytes=_attachment_size(adata) or len(raw),
            is_image=_is_inline_image(mime_type, adata.get("image")),
            local_path=file_path,
        )

    # ---------- board API (React /kanban frontend) ----------

    def _build_card_dict(
        self,
        card: dict,
        labels_by_id: dict[str, dict],
        card_label_ids: list[str],
        lists_by_id: dict[str, dict],
    ) -> dict[str, Any]:
        """Map a raw Planka card into the provider-agnostic frontend card shape."""
        raw_desc = card.get("description") or ""
        m = SESSION_TAG_RE.search(raw_desc)
        if m:
            session_id: str | None = m.group(1)
            description = raw_desc[: m.start()].rstrip()
        else:
            session_id = None
            description = raw_desc.strip()

        labels: list[dict[str, str]] = []
        seen: set[str] = set()
        for lid in card_label_ids:
            key = str(lid)
            if key in seen:
                continue
            seen.add(key)
            lbl = labels_by_id.get(key)
            if lbl and lbl.get("name"):
                labels.append(
                    {
                        "id": str(lbl.get("id") or key),
                        "title": str(lbl["name"]),
                        "color": str(lbl.get("color") or ""),
                    }
                )

        lst = lists_by_id.get(str(card.get("listId") or "")) or {}
        list_name = str(lst.get("name") or "").strip()
        done = list_name.lower() in DONE_LIST_NAMES or lst.get("type") == "closed"
        card_id = str(card.get("id") or "")
        return {
            "id": card_id,
            "title": card.get("name") or "",
            "description": description,
            "comment_count": int(card.get("commentsTotal") or 0),
            "list_id": str(card.get("listId") or ""),
            "list_name": list_name,
            "position": card.get("position"),
            "index": card_id[-4:],
            "done": done,
            "has_session": bool(session_id),
            "session_id": session_id,
            "labels": labels,
        }

    def board_snapshot(self, board_id: str) -> dict[str, Any]:
        """Return columns and cards for a board in the frontend's snapshot shape."""
        bid = str(board_id or "").strip()
        if not bid:
            raise ValueError("board_id is required")
        bundle = self._get_board_bundle(bid) or {}
        item = bundle.get("item") or {}
        inc = bundle.get("included") or {}

        # Retired Auditing/Flagged columns stay hidden even if a failed deletion
        # left them behind. Their cards are intentionally excluded from the
        # snapshot too (they are filtered out below because their list is no
        # longer in `lists_by_id`), so no card ever references a column the UI
        # does not render.
        lists = [
            l
            for l in (inc.get("lists") or [])
            if l.get("name")
            and l.get("type") in ("active", "closed")
            and str(l["name"]).strip().lower() not in RETIRED_LIST_NAMES
        ]
        lists.sort(key=lambda l: (l.get("position") or 0, str(l.get("id") or "")))
        lists_by_id = {str(l["id"]): l for l in lists}
        labels_by_id = {str(l["id"]): l for l in (inc.get("labels") or [])}
        # Expose every board label (used or not) so the create-card picker can
        # offer the full palette, sorted case-insensitively by title.
        board_labels = [
            {
                "id": str(l.get("id") or ""),
                "title": str(l.get("name") or ""),
                "color": str(l.get("color") or ""),
            }
            for l in (inc.get("labels") or [])
            if l.get("name")
        ]
        board_labels.sort(key=lambda l: l["title"].lower())

        cl_by_card: dict[str, list[str]] = {}
        for cl in inc.get("cardLabels") or []:
            cl_by_card.setdefault(str(cl.get("cardId")), []).append(str(cl.get("labelId")))

        order = {str(l["id"]): i for i, l in enumerate(lists)}
        cards: list[dict[str, Any]] = []
        for card in inc.get("cards") or []:
            lid = str(card.get("listId") or "")
            if lid not in lists_by_id:
                continue
            cards.append(
                self._build_card_dict(
                    card, labels_by_id, cl_by_card.get(str(card.get("id")), []), lists_by_id
                )
            )
        cards.sort(
            key=lambda c: (
                order.get(c["list_id"], 0),
                c.get("position") or 0,
                c["id"],
            )
        )

        return {
            "id": str(item.get("id") or bid),
            "name": item.get("name") or "",
            "columns": [
                {"id": str(l["id"]), "name": str(l["name"]), "type": str(l.get("type") or "active")}
                for l in lists
            ],
            "labels": board_labels,
            "cards": cards,
        }

    def card_detail(self, task_id: str) -> dict[str, Any]:
        """Return one card with rendered comments, checklists, and attachments."""
        tid = str(task_id or "").strip()
        if not tid:
            raise ValueError("task_id is required")
        data = self._api("GET", f"/cards/{tid}") or {}
        raw = data.get("item") or {}
        if not raw:
            raise ValueError(f"card {tid} not found")
        inc = data.get("included") or {}

        board_id = str(raw.get("boardId") or "")
        bundle = self._get_board_bundle(board_id) if board_id else {}
        binc = (bundle or {}).get("included") or {}
        lists_by_id = {str(l["id"]): l for l in (binc.get("lists") or [])}
        labels_by_id = {str(l["id"]): l for l in (binc.get("labels") or [])}

        card_label_ids = [
            str(cl.get("labelId"))
            for cl in (inc.get("cardLabels") or [])
            if str(cl.get("cardId")) == tid
        ]
        if not card_label_ids:
            card_label_ids = [
                str(cl.get("labelId"))
                for cl in (binc.get("cardLabels") or [])
                if str(cl.get("cardId")) == tid
            ]

        try:
            from report.markdown import markdown_to_html
        except Exception:  # noqa: BLE001 - description falls back to plain text
            markdown_to_html = None  # type: ignore[assignment]

        card = self._build_card_dict(raw, labels_by_id, card_label_ids, lists_by_id)
        card["body_html"] = (
            markdown_to_html(card.get("description") or "") if markdown_to_html else ""
        )

        comments: list[dict[str, Any]] = []
        self_username = self._resolve_self_username()
        try:
            for c in self.get_comments(tid):
                is_bot = bool(self.is_from_bot(c))
                comments.append(
                    {
                        "id": c.id,
                        "author": c.author_username,
                        "is_bot": is_bot,
                        "is_self": (
                            c.author_username == self_username
                            if self_username and c.author_username
                            else None
                        ),
                        "body_text": c.body_text,
                        "body_html": markdown_to_html(c.body_text) if markdown_to_html else "",
                        "created_at": c.created_at,
                    }
                )
        except Exception:
            log.warning("card %s: loading comments failed", tid, exc_info=True)

        task_lists = inc.get("taskLists") or []
        tasks = inc.get("tasks") or []
        checklists: list[dict[str, Any]] = []
        for tl in sorted(task_lists, key=lambda t: (t.get("position") or 0, str(t.get("id") or ""))):
            tl_id = str(tl.get("id") or "")
            items = [
                {
                    "id": str(t.get("id") or ""),
                    "text": t.get("name") or "",
                    "done": bool(t.get("isCompleted")),
                }
                for t in tasks
                if str(t.get("taskListId") or "") == tl_id
            ]
            checklists.append({"name": tl.get("name") or "", "items": items})

        attachments: list[dict[str, Any]] = []
        for att in inc.get("attachments") or []:
            aid = str(att.get("id") or "")
            adata = att.get("data") or {}
            mime = str(adata.get("mimeType") or "")
            attachments.append(
                {
                    "id": aid,
                    "name": att.get("name") or "",
                    "is_image": _is_inline_image(mime, adata.get("image")),
                    "size_bytes": _attachment_size(adata),
                    "url": f"/api/kanban/attachment?id={urllib.parse.quote(aid, safe='')}",
                }
            )

        card["comments"] = comments
        card["checklists"] = checklists
        card["attachments"] = attachments
        return {"card": card, "session_id": card.get("session_id")}

    def create_card(
        self, board_id: str, list_id: str, title: str, description: str = ""
    ) -> dict[str, Any]:
        """Create a card in a list and return it in the frontend card shape."""
        bid = str(board_id or "").strip()
        lid = str(list_id or "").strip()
        if not bid or not lid:
            raise ValueError("board_id and list_id are required")
        name = str(title or "").strip()
        if not name:
            raise ValueError("card title is required")

        bundle = self._get_board_bundle(bid) or {}
        inc = bundle.get("included") or {}
        lists_by_id = {str(l["id"]): l for l in (inc.get("lists") or [])}
        existing = [
            c for c in (inc.get("cards") or []) if str(c.get("listId") or "") == lid
        ]
        max_pos = max((c.get("position") or 0 for c in existing), default=0)
        position = (max_pos + 1) if existing else 65536
        payload: dict[str, Any] = {"type": "project", "name": name, "position": position}
        if description:
            payload["description"] = description
        created = self._api(
            "POST",
            f"/lists/{lid}/cards",
            payload,
            api_key=self.bot_api_key,
        ) or {}
        raw = created.get("item") or {}
        if not raw:
            raise RuntimeError("Planka did not return the created card")
        return self._build_card_dict(raw, {}, [], lists_by_id)

    def move_card(self, task_id: str, list_id: str, position: float | None = None) -> bool:
        """Move a card to another list (optionally to a specific position)."""
        tid = str(task_id or "").strip()
        lid = str(list_id or "").strip()
        if not tid or not lid:
            raise ValueError("task_id and list_id are required")
        payload: dict[str, Any] = {
            "listId": lid,
            "position": 65536 if position is None else position,
        }
        try:
            self._api("PATCH", f"/cards/{tid}", payload, api_key=self.bot_api_key)
            return True
        except urllib.error.HTTPError as e:
            log.warning("card %s: moving to list %s failed: %s", tid, lid, e)
            return False

    def edit_card(
        self,
        task_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Edit a card's title/description while preserving its session tag.

        A description edit strips any session tag pasted into the new text and
        re-appends the card's existing tag exactly once (tag-only when the new
        body is empty).
        """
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
            payload["name"] = name
        if description is not None:
            if not isinstance(description, str):
                raise TypeError("card description must be a string")
            raw = (self._api("GET", f"/cards/{tid}") or {}).get("item") or {}
            old = raw.get("description") or ""
            match = SESSION_TAG_RE.search(old)
            clean = SESSION_TAG_ANYWHERE_RE.sub("", description).rstrip()
            if match:
                tag = match.group(0).strip()
                payload["description"] = f"{clean}\n\n{tag}" if clean else tag
            else:
                payload["description"] = clean
        if not payload:
            raise ValueError("title or description is required")
        # Planka emits a cardUpdate webhook for this PATCH. When the bot key is
        # set the doer check already filters it; only the admin-key fallback
        # needs suppression, and marking it otherwise would risk eating a
        # genuine same-card update inside the TTL if the webhook is lost.
        if not self.bot_api_key:
            self._mark_update_suppressed(tid)
        try:
            updated = self._api(
                "PATCH", f"/cards/{tid}", payload, api_key=self.bot_api_key
            ) or {}
        except Exception:
            if not self.bot_api_key:
                with self._suppressed_updates_lock:
                    self._suppressed_updates.pop(tid, None)
            raise
        return updated.get("item") or {}

    def attachment_bytes(
        self, attachment_id: str, max_bytes: int = MAX_ATTACHMENT_BYTES
    ) -> tuple[bytes, str, str] | None:
        """Download an attachment from the internal Planka host (bounded, no redirects off-host)."""
        aid = str(attachment_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", aid):
            raise ValueError("invalid attachment id")
        internal_root = self._internal_root
        base = urllib.parse.urlparse(internal_root)
        if base.scheme not in ("http", "https") or not base.netloc:
            raise ValueError("invalid Planka API URL")

        url = f"{internal_root}/attachments/{aid}/download/{aid}"
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("refusing non-http(s) attachment URL")
        if parsed.hostname != base.hostname or parsed.port != base.port:
            raise ValueError("attachment URL is not on the configured Planka host")

        req = urllib.request.Request(url, headers={"X-Api-Key": self.api_key}, method="GET")
        try:
            with _open_attachment(req) as resp:
                final = urllib.parse.urlparse(resp.geturl() or url)
                if final.hostname != base.hostname or final.port != base.port:
                    raise ValueError("attachment redirected off the configured Planka host")
                content = resp.read(max_bytes + 1)
                if len(content) > max_bytes:
                    raise ValueError("attachment exceeds the maximum allowed size")
                content_type = (
                    resp.headers.get("Content-Type")
                    or mimetypes.guess_type(aid)[0]
                    or "application/octet-stream"
                )
                filename = aid
                cd = resp.headers.get("Content-Disposition") or ""
                fm = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", cd, re.I)
                if fm:
                    filename = urllib.parse.unquote(fm.group(1).strip())
                return content, content_type, filename
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def parse_webhook(self, headers: dict[str, str], body: bytes) -> WebhookEvent | None:
        auth = headers.get("authorization", "")
        token = auth.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token, self.webhook_secret):
            raise PermissionError("invalid Planka webhook accessToken")

        payload = json.loads(body)
        ev = payload.get("event") or ""
        data = payload.get("data") or {}
        item = data.get("item") or {}
        user = payload.get("user") or {}
        doer = user.get("username") or user.get("name")

        if ev == "commentCreate":
            card_id = item.get("cardId")
            if not card_id:
                return None
            text = (item.get("text") or "").strip()
            return WebhookEvent(
                event_type="task.comment.created",
                task_id=str(card_id),
                comment=Comment(
                    id=str(item.get("id", "")),
                    body_text=text,
                    body_raw=text,
                    author_username=doer or "",
                ),
                doer_username=doer,
            )
        if ev in ("cardLabelCreate", "cardLabelDelete"):
            if self.bot_api_key and doer == self.bot_username:
                return None
            card_id = item.get("cardId")
            return WebhookEvent(event_type="task.updated", task_id=str(card_id), doer_username=doer) if card_id else None
        if ev == "cardCreate":
            card_id = item.get("id")
            return WebhookEvent(event_type="task.created", task_id=str(card_id), doer_username=doer) if card_id else None
        if ev == "cardUpdate":
            card_id = item.get("id")
            if card_id and self._consume_suppressed_update(str(card_id)):
                return None
            if self.bot_api_key and doer == self.bot_username:
                return None
            return WebhookEvent(event_type="task.updated", task_id=str(card_id), doer_username=doer) if card_id else None
        return None
