#!/usr/bin/env python3
"""Safe CLI for operating the built-in local kanban board from agent sessions.

Reads ``~/.config/belphegor/config.toml`` (never prints secrets) and opens the
built-in SQLite board provider directly, so the bridge does not need to be
running. It lives at ``<repo>/scripts/belphegor.py`` and locates the checkout
from its own location, so it works when run in place or through the
``~/workspace/belphegor`` symlink. Enforces the Belphegor safety guardrails in
code:
  - Refuses to add/remove ``access:*`` or ``session:*`` labels.
  - Refuses to post ``approve`` / ``deny`` comments.
  - Preserves ``<!-- <provider>-session:... -->`` footers when editing card descriptions.
  - Never attaches the trigger label (``BELPHEGOR_TRIGGER_LABEL``) unless ``--trigger`` / ``--confirm-trigger`` is passed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

SESSION_TAG_RE = re.compile(
    r"\n*<!--\s*(?:agy|claude|opencode|kanban)-session:([A-Za-z0-9._-]+)\s*-->\s*$"
)
APPROVE_RE = re.compile(r"^\s*(approve|deny)\b", re.I)


def _repo_root() -> Path:
    """Locate the Belphegor checkout so ``providers``/``config`` import cleanly."""
    here = Path(__file__).resolve()
    candidates: list[Path] = []
    env_root = os.environ.get("BELPHEGOR_REPO_ROOT") or os.environ.get("BELPHEGOR_ROOT")
    if env_root:
        candidates.append(Path(env_root).expanduser())
    candidates.extend((here.parent, *here.parents))
    cwd = Path.cwd()
    candidates.extend((cwd, *cwd.parents))
    # Default install location, used when the CLI runs from outside the checkout.
    candidates.append(Path.home() / "workspace" / "belphegor")
    seen: set[Path] = set()
    for parent in candidates:
        if parent in seen:
            continue
        seen.add(parent)
        if (parent / "providers" / "sqlite.py").is_file():
            return parent
    # Default layout: <repo>/scripts/belphegor.py
    return here.parents[1]


REPO_ROOT = _repo_root()
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class BoardClient:
    """Thin wrapper around the built-in provider with URL/health helpers."""

    def __init__(self) -> None:
        from config import load_config_env
        from providers.sqlite import BuiltinBoard

        self.env = load_config_env()
        self.board = BuiltinBoard.from_env(self.env)
        self.board.ensure_setup()
        self.public_url = (
            self.env.get("BELPHEGOR_PUBLIC_URL")
            or getattr(self.board, "public_url", "")
            or ""
        ).rstrip("/")
        self.trigger_label = (
            self.env.get("BELPHEGOR_TRIGGER_LABEL")
            or getattr(self.board, "trigger_label", "ai")
            or "ai"
        )
        self.default_board_name = getattr(self.board, "board_name", "General") or "General"
        self.bridge_port = int(self.env.get("BELPHEGOR_PORT", "8787") or 8787)
        self.db_path = getattr(self.board, "db_path", None)

    def close(self) -> None:
        close = getattr(self.board, "close", None)
        if callable(close):
            close()

    def task_url(self, card_id: str) -> str:
        url = self.board.task_url(str(card_id))
        if url.startswith("/") and self.public_url:
            return self.public_url + url
        return url

    def board_url(self, board_id: str) -> str:
        base = self.public_url
        if base:
            return f"{base}/kanban#board={board_id}"
        return f"/kanban#board={board_id}"


def _board_meta(client: BoardClient, board_arg: str | None) -> dict:
    boards = client.board.list_boards()
    if not boards:
        raise SystemExit("No boards found.")
    if board_arg:
        wanted = board_arg.strip().lower()
        for board in boards:
            if str(board.get("id")) == board_arg or str(board.get("name") or "").lower() == wanted:
                return board
        raise SystemExit(f"Board not found: {board_arg!r}")
    for preferred in (
        client.default_board_name.lower(),
        "general",
        "scratch",
        client.trigger_label.lower(),
        "ai",
    ):
        for board in boards:
            if str(board.get("name") or "").lower() == preferred:
                return board
    return boards[0]


def _snapshot(client: BoardClient, board_arg: str | None) -> tuple[dict, dict]:
    meta = _board_meta(client, board_arg)
    return meta, client.board.board_snapshot(str(meta["id"]))


def _resolve_list(snapshot: dict, name: str) -> dict:
    wanted = name.strip().lower()
    for column in snapshot.get("columns") or []:
        if str(column.get("name") or "").strip().lower() == wanted:
            return column
    available = ", ".join(str(c.get("name") or "") for c in snapshot.get("columns") or [])
    raise SystemExit(f"List {name!r} not found. Available: {available}")


def cmd_health(client: BoardClient, args) -> None:
    boards = client.board.list_boards()
    location = f", db={client.db_path}" if client.db_path else ""
    print(f"Board: ok (builtin{location}, boards={len(boards)})")
    bridge_status = "down"
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{client.bridge_port}/health", timeout=3
        ) as response:
            bridge_status = response.read().decode("utf-8").strip()
    except Exception as exc:  # noqa: BLE001 - health is best-effort
        bridge_status = f"unreachable ({exc})"
    print(f"Bridge: {bridge_status}")


def cmd_boards(client: BoardClient, args) -> None:
    boards = client.board.list_boards()
    if args.json:
        print(json.dumps(boards, indent=2))
        return
    if not boards:
        print("No boards found.")
        return
    for board in boards:
        bid = str(board.get("id"))
        url = board.get("url") or client.board_url(bid)
        print(f"- {board.get('name') or bid}  (id: {bid})  {url}")


def cmd_board(client: BoardClient, args) -> None:
    meta, snapshot = _snapshot(client, args.board)
    columns = snapshot.get("columns") or []
    cards = snapshot.get("cards") or []
    cards_by_list: dict[str, list[dict]] = {}
    for card in cards:
        cards_by_list.setdefault(str(card.get("list_id")), []).append(card)

    if args.json:
        out = {
            "board": {
                "id": str(meta["id"]),
                "name": snapshot.get("name") or meta.get("name") or "",
                "url": meta.get("url") or client.board_url(str(meta["id"])),
            },
            "lists": [],
        }
        for column in columns:
            lid = str(column.get("id"))
            out["lists"].append(
                {
                    "id": lid,
                    "name": column.get("name") or "",
                    "type": column.get("type"),
                    "cards": [
                        {
                            "id": str(card.get("id")),
                            "name": card.get("title") or "",
                            "labels": [
                                str(label.get("title") or "")
                                for label in card.get("labels") or []
                                if label.get("title")
                            ],
                            "has_session": bool(card.get("has_session")),
                            "url": client.task_url(str(card.get("id"))),
                        }
                        for card in cards_by_list.get(lid, [])
                    ],
                }
            )
        print(json.dumps(out, indent=2))
        return

    print(f"Board: {snapshot.get('name') or meta.get('name') or meta['id']}  ({meta.get('url') or client.board_url(str(meta['id']))})\n")
    for column in columns:
        lid = str(column.get("id"))
        column_cards = cards_by_list.get(lid, [])
        print(f"## {column.get('name')} ({len(column_cards)})  [list:{lid}]")
        if not column_cards:
            print("  (empty)")
        for card in column_cards:
            labels = [
                str(label.get("title") or "")
                for label in card.get("labels") or []
                if label.get("title")
            ]
            tag_str = f"  [{', '.join(labels)}]" if labels else ""
            session = " (session)" if card.get("has_session") else ""
            print(f"  - {card.get('id')}  {card.get('title') or ''}{tag_str}{session}")
        print()


def cmd_show(client: BoardClient, args) -> None:
    detail = client.board.card_detail(args.card_id)
    card = detail.get("card") or {}
    labels = [
        str(label.get("title") or "")
        for label in card.get("labels") or []
        if label.get("title")
    ]
    comments = card.get("comments") or []
    checklists = card.get("checklists") or []

    if args.json:
        print(
            json.dumps(
                {
                    "id": str(card.get("id") or args.card_id),
                    "name": card.get("title") or "",
                    "list": card.get("list_name") or "",
                    "labels": labels,
                    "has_session": bool(card.get("has_session")),
                    "description": card.get("description") or "",
                    "url": client.task_url(str(card.get("id") or args.card_id)),
                    "checklists": checklists,
                    "comments": [
                        {
                            "id": str(comment.get("id")),
                            "author": comment.get("author") or "?",
                            "createdAt": comment.get("created_at"),
                            "text": comment.get("body_text") or "",
                        }
                        for comment in comments
                    ],
                },
                indent=2,
            )
        )
        return

    card_id = str(card.get("id") or args.card_id)
    print(f"# {card.get('title')}  (id: {card_id})")
    print(f"URL:     {client.task_url(card_id)}")
    print(f"List:    {card.get('list_name') or '?'}")
    print(f"Labels:  {', '.join(labels) or '(none)'}")
    print(f"Session: {'attached' if card.get('has_session') else 'none'}")
    description = (card.get("description") or "").strip()
    if description:
        print(f"\n## Description\n{description}")
    if checklists:
        print("\n## Checklists")
        for checklist in checklists:
            items = checklist.get("items") or []
            done_n = sum(1 for item in items if item.get("done"))
            print(f"### {checklist.get('name')} ({done_n}/{len(items)})")
            for item in items:
                mark = "x" if item.get("done") else " "
                print(f"  - [{mark}] {item.get('text')}  [item:{item.get('id')}]")
    print(f"\n## Comments ({len(comments)})")
    for comment in comments:
        print(
            f"\n[{comment.get('author') or '?'} @ {comment.get('created_at') or ''}]\n"
            f"{(comment.get('body_text') or '').strip()}"
        )


def cmd_create(client: BoardClient, args) -> None:
    board_arg = args.board
    if not board_arg and args.repo:
        # If a board matching --repo exists, route the card there automatically.
        boards = client.board.list_boards()
        if any(
            str(board.get("name") or "").lower() == args.repo.strip().lower()
            for board in boards
        ):
            board_arg = args.repo.strip()

    meta, snapshot = _snapshot(client, board_arg)
    column = _resolve_list(snapshot, args.list)
    created = client.board.create_card(
        str(meta["id"]),
        str(column["id"]),
        args.title,
        args.desc or "",
    )
    card_id = str(created.get("id") or "")
    if not card_id:
        raise SystemExit("The board provider did not return a card id.")

    def attach(label_name: str, color: str) -> None:
        client.board.add_label(card_id, label_name, color)

    attached: list[str] = []
    # Workspace is decided by the board type at run time (repo/workdir board ->
    # isolated worktree, general board -> scratch dir), so no workspace label is
    # attached here. ``--workspace`` is accepted for back-compat only.
    if args.repo:
        repo_label = f"repo:{args.repo.strip().lower()}"
        attach(repo_label, "antique-blue")
        attached.append(repo_label)

    if args.direct or args.just_do_it:
        print(
            "warning: --direct/--just-do-it are retired and ignored; every run is "
            "plan-first + orchestrated.",
            file=sys.stderr,
        )
    # Mode/workspace are implicit at run time; no plan-first/orchestrator labels.
    if args.trigger:
        attach(client.trigger_label, "lagoon-blue")
        attached.append(client.trigger_label)

    print(
        json.dumps(
            {
                "id": card_id,
                "name": created.get("title") or args.title,
                "list": column.get("name"),
                "labels": attached,
                "triggered": bool(args.trigger),
                "url": client.task_url(card_id),
            },
            indent=2,
        )
    )


def cmd_move(client: BoardClient, args) -> None:
    task = client.board.get_task(args.card_id)
    snapshot = client.board.board_snapshot(str(task.project_id or ""))
    column = _resolve_list(snapshot, args.list)
    move_card = getattr(client.board, "move_card", None)
    if callable(move_card):
        ok = bool(move_card(args.card_id, str(column["id"])))
    else:
        ok = bool(client.board.move_to(task, str(column.get("name") or args.list)))
    if not ok:
        raise SystemExit(f"Could not move card {args.card_id} to {column.get('name')!r}")
    print(f"Moved card {args.card_id} -> {column.get('name')}")


def cmd_edit(client: BoardClient, args) -> None:
    if args.title is None and args.desc is None:
        raise SystemExit("Nothing to update (pass --title and/or --desc).")
    description = args.desc
    if description is not None:
        # Strip any session tag the caller pasted; the provider re-appends the
        # existing footer so it is never duplicated or lost.
        description = SESSION_TAG_RE.sub("", description).rstrip()
    client.board.edit_card(args.card_id, title=args.title, description=description)
    print(f"Updated card {args.card_id}")


def cmd_comment(client: BoardClient, args) -> None:
    text = args.text.strip()
    if not text:
        raise SystemExit("Comment text cannot be empty.")
    if APPROVE_RE.match(text):
        raise SystemExit("Refused: agents may never post 'approve' or 'deny' access decisions.")
    comment = client.board.post_comment(args.card_id, text)
    print(f"Posted comment {comment.id} on card {args.card_id}")


def cmd_label(client: BoardClient, args) -> None:
    name = args.label.strip()
    lower = name.lower()
    if lower.startswith(("access:", "session:")):
        raise SystemExit(f"Refused: agents may never modify {name!r} labels.")
    if (
        args.action == "add"
        and lower == client.trigger_label.lower()
        and not args.confirm_trigger
    ):
        raise SystemExit(
            f"Refused: adding {client.trigger_label!r} starts a real billed/quota run. "
            "Pass --confirm-trigger only if the user explicitly asked to start the card."
        )

    task = client.board.get_task(args.card_id)
    present = name in task.label_titles
    if args.action == "add":
        client.board.add_label(args.card_id, name, "lagoon-blue")
        print(f"Added label {name!r} to card {args.card_id}")
        return
    if not present:
        raise SystemExit(f"Label {name!r} not found on card {args.card_id}")
    client.board.remove_labels(task, lambda title: title == name)
    print(f"Removed label {name!r} from card {args.card_id}")


def cmd_delete(client: BoardClient, args) -> None:
    # Route through the guarded service so the CLI gets exactly the drawer's
    # behaviour: live/plan/audit/claimed cards are refused, a queued card is
    # drained, and the workspace/journal/report/verification purge runs. The
    # service reads ``runtime.BOARD``, so hand it the CLI's configured board.
    from belphegor import kanban, runtime

    runtime.BOARD = client.board
    try:
        kanban.delete_card(args.card_id)
    except kanban.CardBusy as exc:
        raise SystemExit(str(exc) or "card is busy") from None
    except KeyError:
        raise SystemExit(f"Card {args.card_id} not found") from None
    except ValueError as exc:
        raise SystemExit(str(exc) or "could not delete card") from None
    print(f"Deleted card {args.card_id}")


def _find_checklist(checklists: list[dict], name_or_id: str) -> dict | None:
    key = name_or_id.strip().lower()
    return next(
        (
            checklist
            for checklist in checklists
            if str(checklist.get("id")) == name_or_id
            or str(checklist.get("name") or "").strip().lower() == key
        ),
        None,
    )


def _find_checklist_item(
    checklists: list[dict], name_or_id: str
) -> tuple[dict, dict] | None:
    key = name_or_id.strip().lower()
    for checklist in checklists:
        for item in checklist.get("items") or []:
            if str(item.get("id")) == name_or_id or str(
                item.get("text") or ""
            ).strip().lower() == key:
                return checklist, item
    return None


def cmd_checklist(client: BoardClient, args) -> None:
    detail = client.board.card_detail(args.card_id)
    checklists = (detail.get("card") or {}).get("checklists") or []
    action = args.action

    if action == "add-list":
        raise SystemExit(
            "The built-in provider cannot create an empty checklist; add its first "
            f"item with: checklist {args.card_id} add <item> --list {args.target!r}"
        )

    if action == "add":
        list_name = args.list_name or "Tasks"
        client.board.sync_checklist(
            args.card_id,
            list_name,
            [(args.target, bool(args.done))],
            replace=False,
        )
        print(
            f"Added checklist item {args.target!r} to {list_name!r} "
            f"(done={bool(args.done)})"
        )
        return

    if action in ("check", "uncheck", "delete-item"):
        found = _find_checklist_item(checklists, args.target)
        if not found:
            raise SystemExit(f"Checklist item not found: {args.target!r}")
        checklist, item = found
        items = [
            (str(entry.get("text") or ""), bool(entry.get("done")))
            for entry in checklist.get("items") or []
        ]
        if action == "delete-item":
            items = [
                (text, done)
                for text, done in items
                if text.strip().lower() != str(item.get("text") or "").strip().lower()
            ]
            client.board.sync_checklist(
                args.card_id, str(checklist.get("name") or "Tasks"), items, replace=True
            )
            print(f"Deleted checklist item {item.get('id')}")
            return
        want_done = action == "check"
        items = [
            (text, want_done if text.strip().lower() == str(item.get("text") or "").strip().lower() else done)
            for text, done in items
        ]
        client.board.sync_checklist(
            args.card_id, str(checklist.get("name") or "Tasks"), items, replace=True
        )
        print(
            f"{'Checked' if want_done else 'Unchecked'} item {item.get('text')!r}"
        )
        return

    if action == "delete-list":
        checklist = _find_checklist(checklists, args.target)
        if not checklist:
            raise SystemExit(f"Checklist not found: {args.target!r}")
        for method_name in ("delete_checklist", "delete_checklist_list"):
            method = getattr(client.board, method_name, None)
            if callable(method):
                method(args.card_id, str(checklist.get("name") or args.target))
                print(f"Deleted checklist {checklist.get('name')!r}")
                return
        raise SystemExit(
            "The built-in provider cannot delete a checklist. Clear its items with "
            f"`checklist {args.card_id} delete-item <item>` instead."
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Safe CLI for operating the local built-in kanban board."
    )
    parser.add_argument("--board", help="Board ID or name (defaults to 'General')")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health", help="Check the local board store and bridge /health")

    p_boards = sub.add_parser("boards", help="List all boards")
    p_boards.add_argument("--json", action="store_true")

    p_board = sub.add_parser("board", help="List columns and cards")
    p_board.add_argument("--json", action="store_true")

    p_show = sub.add_parser("show", help="Show card details, checklists, and comments")
    p_show.add_argument("card_id")
    p_show.add_argument("--json", action="store_true")

    p_create = sub.add_parser("create", help="Create a card (defaults to Backlog, no trigger)")
    p_create.add_argument("title")
    p_create.add_argument("--desc", default="")
    p_create.add_argument("--list", default="Backlog")
    p_create.add_argument("--repo", help="Attach repo:<name> label (e.g. clerk, dotfiles)")
    p_create.add_argument(
        "--workspace",
        choices=["worktree", "scratch"],
        help="No-op: workspace is decided by the board "
        "(repo board -> worktree, general board -> scratch)",
    )
    p_create.add_argument(
        "--plan-first",
        action="store_true",
        help="No-op: every card is plan-first + orchestrated",
    )
    p_create.add_argument(
        "--direct",
        action="store_true",
        help="Deprecated/no-op: every card is plan-first + orchestrated",
    )
    p_create.add_argument(
        "--just-do-it",
        action="store_true",
        help="Deprecated/no-op: every card is plan-first + orchestrated",
    )
    p_create.add_argument(
        "--orchestrator",
        action="store_true",
        help="No-op: every card is plan-first + orchestrated",
    )
    p_create.add_argument(
        "--trigger",
        action="store_true",
        help="Attach the configured trigger label to start a run",
    )

    p_move = sub.add_parser("move", help="Move a card to a column by name")
    p_move.add_argument("card_id")
    p_move.add_argument("list")

    p_edit = sub.add_parser(
        "edit", help="Edit a card title/description (preserves session metadata)"
    )
    p_edit.add_argument("card_id")
    p_edit.add_argument("--title")
    p_edit.add_argument("--desc")

    p_comment = sub.add_parser("comment", help="Post a comment on a card")
    p_comment.add_argument("card_id")
    p_comment.add_argument("text")

    p_label = sub.add_parser("label", help="Add or remove a non-access label on a card")
    p_label.add_argument("card_id")
    p_label.add_argument("action", choices=["add", "remove"])
    p_label.add_argument("label")
    p_label.add_argument("--confirm-trigger", action="store_true")

    p_checklist = sub.add_parser("checklist", help="Manage checklists on a card")
    p_checklist.add_argument("card_id")
    p_checklist.add_argument(
        "action",
        choices=["add-list", "add", "check", "uncheck", "delete-item", "delete-list"],
    )
    p_checklist.add_argument("target", help="Checklist name/ID or item text/ID")
    p_checklist.add_argument(
        "--list", dest="list_name", help="Checklist name/ID when using 'add' (default: Tasks)"
    )
    p_checklist.add_argument(
        "--done", action="store_true", help="Mark newly added item completed"
    )

    p_delete = sub.add_parser(
        "delete",
        help="Permanently delete a card, its workspace, journal, reports and files",
        description=(
            "Same guard and full purge as the drawer's Delete: a live, planned, "
            "audited or claimed card is refused and a queued card is drained. The "
            "CLI process sees journal-backed runs but not the bridge's in-memory "
            "queue claim, so stop a just-queued card first when the bridge is busy."
        ),
    )
    p_delete.add_argument("card_id")

    args = parser.parse_args()
    client = BoardClient()
    try:
        {
            "health": cmd_health,
            "boards": cmd_boards,
            "board": cmd_board,
            "show": cmd_show,
            "create": cmd_create,
            "move": cmd_move,
            "edit": cmd_edit,
            "comment": cmd_comment,
            "label": cmd_label,
            "checklist": cmd_checklist,
            "delete": cmd_delete,
        }[args.cmd](client, args)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    finally:
        client.close()


if __name__ == "__main__":
    main()
