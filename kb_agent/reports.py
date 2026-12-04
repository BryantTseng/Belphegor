"""Saved run-report page and Q&A form handling (extracted from bridge.py)."""

from __future__ import annotations

import html
import urllib.parse

from report_ui import (
    format_qa_reply,
    load_report,
    render_report_page,
    verify_report_sig,
)

from kb_agent import approvals, jobs, runtime
from kb_agent.agent_output import _report_still_open


def handle_report_click(method: str, query: str, post_body: bytes = b"") -> tuple[int, str]:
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

    comments = runtime.BOARD.get_comments(task_id)
    still_open = _report_still_open(comments, comment_id)
    card_url = runtime.BOARD.task_url(task_id)

    if method == "GET":
        return 200, render_report_page(report, card_url=card_url, still_open=still_open)

    if not still_open:
        return 409, render_report_page(report, card_url=card_url, still_open=False)

    form = urllib.parse.parse_qs(post_body.decode("utf-8", errors="replace"), keep_blank_values=True)
    action = (form.get("action") or ["submit"])[0]
    if action == "mark_done":
        task = runtime.BOARD.get_task(task_id)
        if runtime.BOARD.move_to(task, "done"):
            runtime.BOARD.post_comment(task_id, "✅ _Moved to Done._")
            flash = "Card moved to Done."
        else:
            flash = "Could not find a Done list on this board."
        return 200, render_report_page(report, card_url=card_url, still_open=False, flash=flash)

    if action == "audit":
        task = runtime.BOARD.get_task(task_id)
        if runtime.BOARD.move_to(task, runtime.BUCKET_AUDITING):
            jobs.enqueue(task_id)
            flash = "Card moved to Auditing — audit started."
        else:
            flash = "Could not find an Auditing list on this board."
        return 200, render_report_page(report, card_url=card_url, still_open=False, flash=flash)

    reply_text = format_qa_reply(report.get("questions") or [], form)
    runtime.BOARD.post_user_comment(task_id, reply_text)
    jobs.enqueue(task_id)
    return 200, render_report_page(
        report,
        card_url=card_url,
        still_open=False,
        flash="Reply posted to Planka — agent will resume shortly.",
    )
