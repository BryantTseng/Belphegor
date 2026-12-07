"""Saved run-report page and Q&A form handling."""

from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any

from report.markdown import normalize_followups, normalize_pr_links
from report import (
    format_qa_reply,
    load_report,
    markdown_to_html,
    render_report_page,
    report_link,
    verify_report_sig,
)

from belphegor import approvals, jobs, kanban, pr_links, runtime
from belphegor.agent_output import _report_still_open

# Board ids (cards and comments) share one conservative grammar.
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# Legacy imported attachment URLs look like ``.../attachments/<id>/download/<name>``.
_ATTACHMENT_ID_RE = re.compile(r"/attachments/([^/]+)(?:/|$)")
# Native board attachment URLs look like ``/api/kanban/attachment?id=<id>``.
_NATIVE_ATTACHMENT_PATH = "/api/kanban/attachment"
_IMAGE_NAME_RE = re.compile(r"\.(?:png|jpe?g|gif|webp|svg)$", re.I)
# Keep in sync with providers/sqlite.py's inline raster allow-list: SVG stays a
# download unless its display name carries an image extension.
_RASTER_MIME_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
)
# A generic type carries no evidence about the bytes; reports written mid-rollout
# may still say ``application/octet-stream`` even for a real image.
_GENERIC_MIME_TYPES = frozenset({"", "application/octet-stream"})
_REPORT_ACTIONS = frozenset(
    {"submit", "proceed", "proceed_defaults", "free_reply", "mark_done", "audit"}
)
_CLOSED_MESSAGE = "This report has already been answered or superseded."


def validate_id(value: str, name: str) -> str:
    """Return a trimmed board id or raise ``ValueError`` when it is malformed."""
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{name} is required")
    if not _ID_RE.fullmatch(text):
        raise ValueError(f"invalid {name}")
    return text


def _report_questions(raw: Any) -> list[dict[str, Any]]:
    """Normalize stored question objects into the frontend's Q&A shape."""
    questions: list[dict[str, Any]] = []
    for q in raw or []:
        if not isinstance(q, dict):
            continue
        options: list[dict[str, Any]] = []
        for opt in q.get("options") or []:
            if isinstance(opt, dict):
                options.append(
                    {
                        "label": str(opt.get("label") or ""),
                        "recommended": bool(opt.get("recommended")),
                    }
                )
        questions.append(
            {
                "id": str(q.get("id") or ""),
                "prompt": str(q.get("prompt") or ""),
                "options": options,
                "multi": bool(q.get("multi")),
            }
        )
    return questions


def _attachment_id_from_url(url: str) -> str | None:
    """Return the attachment id embedded in a legacy or native attachment URL."""
    parsed = urllib.parse.urlsplit(url or "")
    match = _ATTACHMENT_ID_RE.search(parsed.path)
    if match:
        attachment_id = urllib.parse.unquote(match.group(1)).strip()
        return attachment_id if _ID_RE.fullmatch(attachment_id) else None
    if parsed.path == _NATIVE_ATTACHMENT_PATH:
        values = urllib.parse.parse_qs(parsed.query).get("id") or []
        attachment_id = str(values[0]).strip() if values else ""
        return attachment_id if _ID_RE.fullmatch(attachment_id) else None
    return None


def _probe_attachment_is_image(attachment_id: str) -> bool | None:
    """Ask the board whether an on-disk attachment is an image (best effort).

    Older/unsupported board providers have no ``attachment_is_image`` method;
    the lookup is defensive and never raises while rendering a saved report.
    """
    probe = getattr(runtime.BOARD, "attachment_is_image", None)
    if not callable(probe):
        return None
    try:
        result = probe(attachment_id)
    except Exception:
        return None
    return result if isinstance(result, bool) else None


def _attachment_api_url(url: str, is_image: bool) -> str:
    """Rewrite legacy imported attachment URLs onto the bridge attachment route.

    Native ``/api/kanban/attachment?id=<id>`` URLs are already served by the
    bridge: images get ``inline=1`` (preserving other query params/fragments),
    non-images stay untouched. External URLs are never given ``inline``.
    """
    parsed = urllib.parse.urlsplit(url or "")
    match = _ATTACHMENT_ID_RE.search(parsed.path)
    if match:
        attachment_id = urllib.parse.unquote(match.group(1)).strip()
        if not _ID_RE.fullmatch(attachment_id):
            return url
        query: dict[str, str] = {"id": attachment_id}
        if is_image:
            query["inline"] = "1"
        return f"/api/kanban/attachment?{urllib.parse.urlencode(query)}"
    if parsed.path != _NATIVE_ATTACHMENT_PATH or parsed.netloc:
        return url
    if not is_image:
        return url
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    normalized: list[tuple[str, str]] = []
    inline_seen = False
    for key, value in pairs:
        if key == "inline":
            if inline_seen:
                continue
            inline_seen = True
            normalized.append((key, "1"))
            continue
        normalized.append((key, value))
    if not inline_seen:
        normalized.append(("inline", "1"))
    query = urllib.parse.urlencode(normalized)
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment)
    )


def _mime_base(mime: Any) -> str:
    """Return a lowercased, parameter-free MIME type (``""`` when generic)."""
    base = str(mime or "").lower().split(";")[0].strip()
    return "" if base in _GENERIC_MIME_TYPES else base


def _report_attachments(raw: Any) -> list[dict[str, Any]]:
    """Normalize stored attachments and point them at the bridge download route.

    ``is_image`` is derived in order: explicit ``true`` -> raster ``mime`` ->
    display-name extension when both are absent -> read-time board lookup for
    legacy rows whose flag is ``false`` and carry no usable ``mime``. Generic
    MIME types (``application/octet-stream``) are treated as absent so the
    name probe and board lookup still run.
    """
    attachments: list[dict[str, Any]] = []
    for att in raw or []:
        if not isinstance(att, dict):
            continue
        name = str(att.get("name") or "attachment")
        url = str(att.get("url") or "")
        mime = str(att.get("mime") or att.get("mime_type") or "").strip()
        mime_base = _mime_base(mime)
        is_image = False
        if att.get("is_image") is True:
            is_image = True
        elif mime_base:
            is_image = mime_base in _RASTER_MIME_TYPES
        else:
            is_image = bool(_IMAGE_NAME_RE.search(name))
        if not is_image and not mime_base:
            attachment_id = _attachment_id_from_url(url)
            if attachment_id:
                probed = _probe_attachment_is_image(attachment_id)
                if probed:
                    is_image = True
        normalized_url = _attachment_api_url(url, is_image)
        item: dict[str, Any] = {
            "name": name,
            "url": normalized_url,
            "is_image": is_image,
        }
        if mime:
            item["mime"] = mime
        attachments.append(item)
    return attachments


def _report_pr_sync(raw: Any) -> dict[str, Any]:
    """Return saved PR-sync metadata as a dict (``{}`` for old reports)."""
    return dict(raw) if isinstance(raw, dict) else {}


def report_summary(task_id: str) -> dict[str, str] | None:
    """Return headline metadata for a card's most recent saved report."""
    task_id = validate_id(task_id, "task_id")
    report = load_report(runtime.REPORTS_DIR, task_id)
    if not report:
        return None
    return {
        "comment_id": str(report.get("comment_id") or ""),
        "title": str(report.get("title") or f"Task #{task_id}"),
        "status": str(report.get("status") or "NEEDS_INPUT"),
        "saved_at": str(report.get("saved_at") or ""),
    }


def _access_reason_from_body(body: str) -> str:
    """Return the reason rendered as ``_Why:_ ...`` in an access-request block."""
    for line in (body or "").splitlines():
        text = line.strip()
        if text.startswith("_Why:_"):
            return text[len("_Why:_") :].strip()
    return ""


def _report_access(
    report: dict[str, Any], comments: list[Any], comment_id: str, still_open: bool
) -> dict[str, Any] | None:
    """Return the pending access request advertised by a report, if any.

    Prefer metadata stored in the report; fall back to parsing the stored
    comment body for legacy reports saved before ``requested_access`` existed.
    """
    items: list[str] = []
    reason = ""

    stored = report.get("requested_access")
    if isinstance(stored, list):
        items = [str(i).strip() for i in stored if str(i).strip()]
    if items:
        reason = str(report.get("access_reason") or "").strip()

    if not items:
        target = next((c for c in comments if c.id == comment_id), None)
        body = (getattr(target, "body_text", "") or "") if target else ""
        if approvals.ACCESS_REQUEST_HEAD in body:
            raw = body.split(approvals.ACCESS_REQUEST_HEAD, 1)[1]
            items, _errors = approvals.parse_access_items(raw)
            reason = _access_reason_from_body(body)

    if not items:
        return None
    return {"items": items, "reason": reason, "still_open": still_open}


def report_detail(task_id: str, comment_id: str) -> dict[str, Any]:
    """Return the full saved report (rendered body, attachments, questions)."""
    task_id = validate_id(task_id, "task_id")
    comment_id = validate_id(comment_id, "comment_id")
    report = load_report(runtime.REPORTS_DIR, task_id, comment_id)
    if not report:
        raise LookupError("report not found")
    stored_comment_id = str(report.get("comment_id") or comment_id)
    comments = runtime.BOARD.get_comments(task_id)
    still_open = _report_still_open(comments, stored_comment_id)
    # The sidecar is the shared source of truth for late/manual PR syncs; merge
    # it in (saved report fields win on duplicates) so a console refetch shows
    # PRs discovered after the report was written.
    saved_pr_links = normalize_pr_links(report.get("pr_links"))
    pr_sync = _report_pr_sync(report.get("pr_sync"))
    try:
        sidecar = pr_links.load_pr_link_state(task_id)
    except Exception:
        sidecar = {"links": [], "last_checked_at": None, "last_error": None}
    merged_links: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for link in (*saved_pr_links, *normalize_pr_links(sidecar.get("links"))):
        if link["url"] in seen_urls:
            continue
        seen_urls.add(link["url"])
        merged_links.append(link)
    if sidecar.get("last_checked_at"):
        pr_sync = {
            "last_checked_at": sidecar.get("last_checked_at"),
            "last_error": sidecar.get("last_error"),
        }
    return {
        "task_id": str(report.get("task_id") or task_id),
        "comment_id": stored_comment_id,
        "title": str(report.get("title") or f"Task #{task_id}"),
        "status": str(report.get("status") or "NEEDS_INPUT"),
        "mode": str(report.get("mode") or ""),
        "phase": str(report.get("phase") or ""),
        "agent_name": str(report.get("agent_name") or ""),
        "model": str(report.get("model") or ""),
        "git_footer": str(report.get("git_footer") or ""),
        "saved_at": str(report.get("saved_at") or ""),
        "body_html": markdown_to_html(str(report.get("raw_markdown") or "")),
        "attachments": _report_attachments(report.get("attachments")),
        "questions": _report_questions(report.get("questions")),
        "pr_links": merged_links,
        "pr_sync": pr_sync,
        "followups": normalize_followups(report.get("followups")),
        "still_open": still_open,
        "access": _report_access(report, comments, stored_comment_id, still_open),
    }


def report_url(task_id: str, comment_id: str) -> str:
    """Return the signed standalone ``/report`` URL for a saved report."""
    task_id = validate_id(task_id, "task_id")
    comment_id = validate_id(comment_id, "comment_id")
    return report_link(approvals.APPROVAL_BASE, runtime.SECRET, task_id, comment_id)


def build_qa_form(
    action: str,
    answers: Any = None,
    reply_text: Any = None,
) -> dict[str, list[str]]:
    """Convert a JSON API request into the ``dict[str, list[str]]`` form shape."""
    action = str(action or "").strip()
    if action not in _REPORT_ACTIONS:
        raise ValueError("invalid action")

    form: dict[str, list[str]] = {}
    if answers is not None:
        if not isinstance(answers, dict):
            raise ValueError("answers must be an object")
        for key, value in answers.items():
            if not isinstance(key, str) or not key:
                raise ValueError("answers keys must be non-empty strings")
            if value is None:
                form[key] = []
            elif isinstance(value, str):
                form[key] = [value]
            elif isinstance(value, list) and all(
                isinstance(item, str) for item in value
            ):
                form[key] = list(value)
            elif isinstance(value, dict):
                # The native board's richer shape: {"selected": [...], "note": "..."}.
                selected = value.get("selected")
                note = value.get("note")
                if selected is None:
                    form[key] = []
                elif isinstance(selected, str):
                    form[key] = [selected]
                elif isinstance(selected, list) and all(
                    isinstance(item, str) for item in selected
                ):
                    form[key] = list(selected)
                else:
                    raise ValueError(
                        "answers selected values must be strings or string lists"
                    )
                if isinstance(note, str):
                    if note.strip():
                        form[f"{key}_note"] = [note]
                elif note is not None:
                    raise ValueError("answers note values must be strings")
            else:
                raise ValueError("answers values must be strings or string lists")

    # The transport-level action/reply always win over anything in ``answers``.
    form["action"] = [action]
    if action == "free_reply":
        form["free_reply_text"] = [str(reply_text or "")]
    return form


def apply_report_action(
    report: dict[str, Any],
    action: str,
    form: dict[str, list[str]],
    *,
    still_open: bool | None = None,
) -> tuple[int, str]:
    """Apply a report action and return ``(status, flash_or_error)``.

    Shared by the standalone HTML page and the native-board JSON API so both
    flows perform the same board mutations and emit identical flash strings.
    """
    task_id = str(report.get("task_id") or "")
    comment_id = str(report.get("comment_id") or "")
    if still_open is None:
        comments = runtime.BOARD.get_comments(task_id) if task_id else []
        still_open = _report_still_open(comments, comment_id)
    if not still_open:
        return 409, _CLOSED_MESSAGE

    if action == "mark_done":
        task = runtime.BOARD.get_task(task_id)
        if kanban.move_to(task, "done"):
            runtime.BOARD.post_comment(task_id, "✅ _Moved to Done._")
            return 200, "Card moved to Done."
        return 200, "Could not find a Done list on this board."

    if action == "audit":
        kanban.request_audit(task_id)
        return 200, "Audit requested."

    reply_text = format_qa_reply(report.get("questions") or [], form)
    runtime.BOARD.post_user_comment(task_id, reply_text)
    jobs.enqueue(task_id)
    return 200, "Reply posted to the board — agent will resume shortly."


def handle_report_click(
    method: str, query: str, post_body: bytes = b""
) -> tuple[int, str]:
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    try:
        task_id, comment_id, sig = q["t"], q.get("c", ""), q["s"]
    except KeyError:
        return 400, approvals.access_page("Bad link", "<p>This report link is malformed.</p>")

    if not verify_report_sig(runtime.SECRET, task_id, comment_id, sig):
        return 403, approvals.access_page("Invalid link", "<p>This report link's signature doesn't match.</p>")

    report = load_report(runtime.REPORTS_DIR, task_id, comment_id)
    if not report:
        return 404, approvals.access_page(
            "Report not found",
            f'<p>No saved report found for task #{html.escape(task_id)}.</p>'
            f'<p><a href="{runtime.BOARD.task_url(task_id)}">Back to the card</a></p>',
        )

    # Normalize attachments once so GET/409/POST renders all agree on the
    # derived `is_image` flag and the inline image URLs.
    report = dict(report)
    report["attachments"] = _report_attachments(report.get("attachments"))

    comments = runtime.BOARD.get_comments(task_id)
    still_open = _report_still_open(comments, comment_id)
    card_url = runtime.BOARD.task_url(task_id)

    if method == "GET":
        return 200, render_report_page(report, card_url=card_url, still_open=still_open)

    if not still_open:
        return 409, render_report_page(report, card_url=card_url, still_open=False)

    form = urllib.parse.parse_qs(
        post_body.decode("utf-8", errors="replace"), keep_blank_values=True
    )
    action = (form.get("action") or ["submit"])[0]
    _status, flash = apply_report_action(report, action, form, still_open=True)
    return 200, render_report_page(
        report,
        card_url=card_url,
        still_open=False,
        flash=flash,
    )
