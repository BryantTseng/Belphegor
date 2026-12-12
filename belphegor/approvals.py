"""Signed access/proceed approval links and their confirm pages (extracted from bridge.py)."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import re
import urllib.parse

from page_theme import (
    BODY_FONT,
    FONT_FACE_CSS,
    THEME_COLOR,
    theme_css_all,
)
from providers import Comment, Task
from tools import load_access_tools

from belphegor import jobs, runtime
from belphegor.agent_output import link_still_open
from belphegor.task_model import ACCESS_PREFIX, latest_access_request

log = logging.getLogger("bridge")

ACCESS_COLOR = "7e57c2"
ACCESS_REQUEST_HEAD = "🔐 Access requested:"
APPROVE_RE = re.compile(r"^\s*(approve|deny)\b(.*)$", re.I | re.S)

# An access item token: optional backticks around `<kind>` or `<kind>:<variant>`.
# The inner body must start and end alphanumeric so trailing prose punctuation
# (`.`/`,`/`—`) is not swallowed into the kind.
_ACCESS_BODY = r"[A-Za-z0-9](?:[A-Za-z0-9_.\-]*[A-Za-z0-9])?"
_ACCESS_TOKEN_RE = re.compile(rf"`?({_ACCESS_BODY}(?::{_ACCESS_BODY})?)`?")
# Leading markdown/bold/emphasis noise left after the ACCESS_REQUEST marker.
_ACCESS_LEADING_RE = re.compile(r"^[\s*>_~]+")
# Characters that end a well-formed leading item list (prose starts here).
# A comma is handled separately because it continues the list.
_ACCESS_TERMINATORS = frozenset("\n\r.;!)]}(—–-")


def normalize_access_item(item: str) -> tuple[str | None, str | None]:
    item = item.strip().strip("`").lower()
    kind, sep, _variant = item.partition(":")
    if sep:
        return None, (
            f"`{item}`: access items are bare tool kinds; "
            f"`{kind}:<variant>` is not supported"
        )
    if kind not in load_access_tools(runtime.ENV):
        return None, f"`{item}`: unknown or disabled access type"
    return item, None


def _leading_access_items(raw: str) -> list[str] | None:
    """Return the leading comma-separated item tokens, or ``None`` if malformed.

    Trailing prose is ignored: the list ends at a newline, em dash, parenthesis,
    punctuation or end of string. An unexpected continuation (``"gh needs ..."``)
    means the text is not a leading item list, so ``None`` is returned.
    """
    text = _ACCESS_LEADING_RE.sub("", raw or "")
    tokens: list[str] = []
    pos = 0
    n = len(text)
    while True:
        m = _ACCESS_TOKEN_RE.match(text, pos)
        if not m:
            return tokens or None
        tokens.append(m.group(1))
        pos = m.end()
        j = pos
        while j < n and text[j] in " \t":
            j += 1
        if j < n and text[j] == ",":
            pos = j + 1
            while pos < n and text[pos] in " \t":
                pos += 1
            continue
        if j >= n or text[j] in _ACCESS_TERMINATORS:
            return tokens
        return None


def _scan_known_access_items(raw: str) -> tuple[list[str], list[str]]:
    """Fallback: find known tool kinds anywhere in ``raw`` (word-bounded)."""
    found: list[tuple[int, str]] = []
    for kind in load_access_tools(runtime.ENV):
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_:-]){re.escape(kind)}(?![A-Za-z0-9_-])", re.I
        )
        match = pattern.search(raw or "")
        if match:
            found.append((match.start(), kind))
    items: list[str] = []
    errors: list[str] = []
    for _pos, kind in sorted(found):
        item, err = normalize_access_item(kind)
        (errors.append(err) if err else items.append(item))
    return items, errors


def parse_access_items(raw: str) -> tuple[list[str], list[str]]:
    """Parse the remainder of an ``ACCESS_REQUEST:`` line into items/errors.

    Only the leading comma-separated list is parsed; trailing prose is ignored.
    Unknown or disabled tools become errors, never items. If the line does not
    start with an item list, known tool kinds are scanned from the whole text.
    """
    tokens = _leading_access_items(raw or "")
    if tokens:
        items: list[str] = []
        errors: list[str] = []
        for token in tokens:
            item, err = normalize_access_item(token)
            (errors.append(err) if err else items.append(item))
        return items, errors
    return _scan_known_access_items(raw or "")


def _has_item(granted: list[str] | tuple[str, ...] | None, item: str) -> bool:
    """True when ``item`` is in the granted access labels."""
    target = str(item).strip().strip("`").lower()
    for raw in granted or []:
        if str(raw).strip().strip("`").lower() == target:
            return True
    return False


def pr_access_tool(env) -> str | None:
    """Kind of the first declared+available tool with ``opens_pr = true``."""
    for kind, tool in load_access_tools(env).items():
        if getattr(tool, "opens_pr", False):
            return kind
    return None


def auto_pr_access_reason(
    item: str,
    *,
    status: str | None,
    plan_only: bool,
    has_repo: bool,
    commits_ahead: int | None,
    pr_present: bool,
    granted: list[str] | tuple[str, ...] | None,
    available: bool,
    prior_request: bool,
    branch: str | None,
) -> str | None:
    """Reason to auto-request ``item`` for an unpushed DONE implementation run.

    Returns ``None`` unless every gate passes: a clean ``DONE`` implementation
    run (not plan-only) on a repo, with commits ahead of the base branch, no PR
    yet, no grant for ``item``, the tool available on this machine, and no
    earlier automatic access request on the card.
    """
    if (status or "").strip().upper() != "DONE":
        return None
    if plan_only or not has_repo:
        return None
    if commits_ahead is None or commits_ahead <= 0:
        return None
    if pr_present:
        return None
    if _has_item(granted, item):
        return None
    if not available or prior_request:
        return None
    label = (branch or "").strip().strip("`") or "HEAD"
    noun = "commit" if commits_ahead == 1 else "commits"
    return f"Push `{label}` and open the PR for {commits_ahead} {noun}."


def has_prior_access_request(comments, item: str, *, is_from_bot) -> bool:
    """True if any bot access-request comment on the card already asked for ``item``.

    Scans every past request, not just the latest, so one automatic request per
    card cannot be duplicated by later runs.
    """
    target = str(item or "").strip().strip("`").lower()
    if not target:
        return False
    for comment in comments or []:
        try:
            if not is_from_bot(comment):
                continue
        except Exception:  # noqa: BLE001 - a bad predicate must not crash routing
            continue
        body = getattr(comment, "body_text", "") or ""
        if ACCESS_REQUEST_HEAD not in body:
            continue
        for remainder in body.split(ACCESS_REQUEST_HEAD)[1:]:
            items, _errors = parse_access_items(remainder)
            if any(str(i).strip().strip("`").lower() == target for i in items):
                return True
    return False


def apply_access_decisions(task: Task, comments: list[Comment], pending: list[str]) -> list[str]:
    notes: list[str] = []
    for text in pending:
        m = APPROVE_RE.match(text)
        if not m:
            continue
        action, rest = m.group(1).lower(), m.group(2)
        items = [i for i in re.split(r"[,\s]+", rest.strip()) if i] or latest_access_request(
            comments, is_from_bot=runtime.BOARD.is_from_bot, marker=ACCESS_REQUEST_HEAD
        )
        if action == "deny":
            notes.append(
                f"The user DENIED access: {', '.join(items) or 'the request'}. "
                "Continue without it or explain what you can't do."
            )
            continue
        granted, errors = [], []
        for raw in items:
            item, err = normalize_access_item(raw)
            if err:
                errors.append(err)
            else:
                runtime.BOARD.add_label(task.id, ACCESS_PREFIX + item, ACCESS_COLOR)
                granted.append(item)
        if granted:
            notes.append(f"The user APPROVED access: {', '.join(granted)}. It is available in this run.")
        if errors:
            notes.append("These approvals were rejected by the bridge: " + "; ".join(errors))
        log.info("task %s: access granted %s, rejected %s", task.id, granted, errors)
    return notes


APPROVAL_BASE = runtime.ENV.get("BELPHEGOR_APPROVAL_BASE") or runtime.ENV.get(
    "BELPHEGOR_PUBLIC_URL", f"http://localhost:{runtime.PORT}"
)


def sign_access(task_id: str, request_comment_id: str, action: str, items: list[str]) -> str:
    msg = f"{task_id}|{request_comment_id}|{action}|{','.join(items)}"
    return hmac.new(runtime.SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def access_link(task_id: str, request_comment_id: str, action: str, items: list[str]) -> str:
    q = urllib.parse.urlencode(
        {
            "t": task_id,
            "c": request_comment_id,
            "a": action,
            "i": ",".join(items),
            "s": sign_access(task_id, request_comment_id, action, items),
        }
    )
    return f"{APPROVAL_BASE}/access?{q}"


def access_request_block(
    task_id: str, request_comment_id: str, items: list[str], reason: str = ""
) -> str:
    links = [f"[✅ Approve all]({access_link(task_id, request_comment_id, 'approve', items)})"]
    if len(items) > 1:
        links += [
            f"[✅ Approve `{i}`]({access_link(task_id, request_comment_id, 'approve', [i])})"
            for i in items
        ]
    links.append(f"[❌ Deny]({access_link(task_id, request_comment_id, 'deny', items)})")
    # Keep the marker and the comma-separated item run on the same first line:
    # every parser (``parse_access_items``, ``latest_access_request``, …) reads
    # the remainder of the marker line, so the items must lead it.
    block = f"\n\n---\n### {ACCESS_REQUEST_HEAD} {', '.join(f'`{i}`' for i in items)}"
    normalized_reason = _normalize_access_reason(reason)
    if normalized_reason:
        block += f"\n\n_Why:_ {normalized_reason}"
    return (
        block
        + "\n\n"
        + " · ".join(links)
        + "\n\n*or reply `approve`, `approve <item>`, `deny`*"
    )


def _normalize_access_reason(reason: str) -> str:
    """Collapse whitespace and truncate an access reason to 300 characters."""
    return re.sub(r"\s+", " ", str(reason or "")).strip()[:300]


def request_still_open(task_id: str, request_comment_id: str) -> bool:
    comments = runtime.BOARD.get_comments(task_id)
    if not link_still_open(comments, request_comment_id):
        return False
    target = next((c for c in comments if c.id == request_comment_id), None)
    return bool(target and ACCESS_REQUEST_HEAD in target.body_text)


def _pending_request_items(task_id: str, request_comment_id: str) -> list[str]:
    """The items advertised by the access-request comment (empty when absent)."""
    comments = runtime.BOARD.get_comments(task_id)
    target = next((c for c in comments if c.id == request_comment_id), None)
    body = (getattr(target, "body_text", "") or "") if target else ""
    if ACCESS_REQUEST_HEAD not in body:
        return []
    raw = body.split(ACCESS_REQUEST_HEAD, 1)[1]
    items, _errors = parse_access_items(raw)
    return items


def decide_access(
    task_id: str,
    comment_id: str,
    action: str,
    items: list[str] | None = None,
) -> tuple[int, str]:
    """Approve or deny a pending access request. Returns ``(status, message)``.

    ``items`` defaults to the request's advertised items. Anything outside that
    advertised set is rejected so a tampered/stale caller cannot widen access.
    """
    action = str(action or "").strip().lower()
    if action not in ("approve", "deny"):
        return 400, "Unknown access action."

    pending = _pending_request_items(task_id, comment_id)
    if items is None:
        selected = pending
    else:
        selected = [
            str(i).strip().strip("`").lower() for i in items if str(i).strip()
        ]

    if not request_still_open(task_id, comment_id):
        return 409, "This request was already answered or superseded."
    if not selected:
        return 400, "No access items were requested."
    not_requested = [i for i in selected if i not in pending]
    if not_requested:
        return (
            400,
            "These items were not part of the request: " + ", ".join(not_requested) + ".",
        )

    runtime.BOARD.post_user_comment(task_id, f"{action} {' '.join(selected)}")
    jobs.enqueue(task_id)
    joined = ", ".join(selected)
    if action == "approve":
        return 200, f"Access approved: {joined}. The agent will resume shortly."
    return 200, f"Access denied: {joined}. The agent will continue shortly."


def _access_page_css() -> str:
    """Inline stylesheet for the standalone signed-link pages.

    Mirrors the console palette/typography/controls via ``page_theme`` so the
    access, proceed, and setup pages match the rest of the UI without linking
    ``console.css`` (its global element selectors would collide here).
    """

    primary_button = (
        "font:inherit;font-size:.88rem;font-weight:500;padding:8px 14px;"
        "border:1px solid var(--md-primary);border-radius:8px;background:var(--md-primary);"
        "color:var(--md-on-primary);cursor:pointer"
    )
    return (
        FONT_FACE_CSS
        + theme_css_all(indent="  ")
        + f"body{{font:16px/1.5 {BODY_FONT};background:var(--bg);color:var(--text);"
        "display:grid;place-items:center;min-height:100vh;margin:0;padding:24px;"
        "box-sizing:border-box}"
        "main{width:min(28rem,100%);padding:24px;background:var(--card);"
        "border:1px solid var(--border);border-radius:12px}"
        "h2{margin:0 0 12px;font-size:1.1rem}"
        "p{margin:.5rem 0}"
        "button{" + primary_button + "}"
        "button:hover{border-color:var(--accent)}"
        "button:focus-visible{outline:2px solid var(--accent);outline-offset:1px}"
        "a{color:var(--accent)}"
        "code{background:var(--input);padding:.1rem .3rem;border-radius:4px;"
        "font-family:var(--mono)}"
        "fieldset{border:1px solid var(--border);border-radius:8px;padding:.8rem 1rem;"
        "margin:0 0 1rem}"
        "legend{color:var(--muted)}"
        ".access-select,.access-input{width:100%;box-sizing:border-box;padding:7px 9px;"
        "border:1px solid var(--border);border-radius:8px;background:var(--input);"
        "color:var(--text);font:inherit;font-size:.88rem}"
        ".access-select{font-family:var(--mono)}"
        ".access-input{margin-top:.55rem}"
        ".access-select:focus,.access-input:focus{outline:none;border-color:var(--accent)}"
        ".access-note{color:var(--muted);font-size:.82rem}"
    )


def access_page(
    title: str,
    body: str,
    button: str | None = None,
    auto_close_url: str | None = None,
) -> str:
    form = (
        f'<form method="post"><button type="submit">{html.escape(button)}</button></form>'
        if button
        else ""
    )
    script = ""
    if auto_close_url:
        script = (
            "<script>setTimeout(() => {"
            " try { window.close(); } catch (_) {}"
            f" setTimeout(() => {{ if (!window.closed) location.replace({json.dumps(auto_close_url)}); }}, 250);"
            "}, 350);</script>"
        )
    return f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/static/favicon.ico" sizes="any">
<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
<link rel="manifest" href="/static/site.webmanifest">
<meta name="theme-color" content="{THEME_COLOR['light']}">
<title>{html.escape(title)}</title>
<script src="/static/theme.js"></script>
<style>{_access_page_css()}</style>
<main><h2>{html.escape(title)}</h2>{body}{form}</main>{script}"""


def handle_access_click(method: str, query: str) -> tuple[int, str]:
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    try:
        task_id, comment_id, action = q["t"], q["c"], q["a"]
        items = [i for i in q.get("i", "").split(",") if i]
    except KeyError:
        return 400, access_page("Bad link", "<p>This link is malformed.</p>")

    expected = sign_access(task_id, comment_id, action, items)
    if action not in ("approve", "deny") or not hmac.compare_digest(q.get("s", ""), expected):
        return 403, access_page("Invalid link", "<p>This link's signature doesn't match.</p>")

    back = f'<p><a href="{runtime.BOARD.task_url(task_id)}">Back to the task</a></p>'
    if not request_still_open(task_id, comment_id):
        return 409, access_page(
            "Already answered",
            "<p>This request was already answered or superseded.</p>" + back,
        )

    what = ", ".join(f"<code>{html.escape(i)}</code>" for i in items)
    if method == "GET":
        verb = "Grant" if action == "approve" else "Deny"
        return 200, access_page(
            f"{verb} access for task #{task_id}?",
            f"<p>{verb} {what} to {html.escape(runtime.AGENT.name)} for this task.</p>",
            button=f"{verb} access",
        )

    status, message = decide_access(task_id, comment_id, action, items or None)
    if status == 409:
        return 409, access_page(
            "Already answered",
            f"<p>{html.escape(message)}</p>" + back,
        )
    if status == 400:
        return 400, access_page(
            "Cannot grant access",
            f"<p>{html.escape(message)}</p>" + back,
        )
    done = "Approved" if action == "approve" else "Denied"
    return 200, access_page(
        f"{done}: {', '.join(items) or 'access request'}",
        "<p>The agent will continue shortly. Returning to card…</p>" + back,
        auto_close_url=runtime.BOARD.task_url(task_id),
    )


def sign_proceed(task_id: str, plan_comment_id: str) -> str:
    msg = f"{task_id}|{plan_comment_id}|proceed"
    return hmac.new(runtime.SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def proceed_block(task_id: str, plan_comment_id: str) -> str:
    q = urllib.parse.urlencode(
        {"t": task_id, "c": plan_comment_id, "s": sign_proceed(task_id, plan_comment_id)}
    )
    return (
        f"\n\n---\n**Ready to implement?** [🚀 Do it]({APPROVAL_BASE}/proceed?{q})\n\n"
        "*or reply `do it`*"
    )


def handle_proceed_click(method: str, query: str) -> tuple[int, str]:
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    try:
        task_id, comment_id = q["t"], q["c"]
    except KeyError:
        return 400, access_page("Bad link", "<p>This link is malformed.</p>")

    if not hmac.compare_digest(q.get("s", ""), sign_proceed(task_id, comment_id)):
        return 403, access_page("Invalid link", "<p>This link's signature doesn't match.</p>")

    back = f'<p><a href="{runtime.BOARD.task_url(task_id)}">Back to the task</a></p>'
    comments = runtime.BOARD.get_comments(task_id)
    if not link_still_open(comments, comment_id):
        return 409, access_page(
            "Already answered",
            "<p>This spec was already answered or superseded.</p>" + back,
        )

    if method == "GET":
        return 200, access_page(
            f"Implement task #{task_id}?",
            f"<p>{html.escape(runtime.AGENT.name)} will exit plan-only mode and implement the spec.</p>",
            button="Do it",
        )

    runtime.BOARD.post_user_comment(task_id, "do it")
    jobs.enqueue(task_id)
    return 200, access_page(
        "Starting implementation",
        "<p>The agent will start implementing shortly. Returning to card…</p>" + back,
        auto_close_url=runtime.BOARD.task_url(task_id),
    )


def credentials_for(items: list[str], tmpdir: str) -> tuple[dict[str, str], list[str]]:
    """Turn granted access items into env vars for the run. Returns (env, errors)."""
    env: dict[str, str] = {}
    errors: list[str] = []
    tools = load_access_tools(runtime.ENV)
    for item in items:
        kind = str(item).strip().strip("`").lower().partition(":")[0]
        try:
            tool = tools.get(kind)
            if tool is None:
                raise RuntimeError("disabled on this machine")
            env.update(tool.credentials(tmpdir))
        except Exception as e:
            errors.append(f"`{item}`: {getattr(e, 'stderr', '') or e}".strip()[:300])
    return env, errors


def gh_fence_env(granted: list[str], tmpdir: str) -> dict[str, str]:
    """Env that keeps ``gh`` unauthenticated unless a PR tool was granted.

    Returns ``{}`` when a ``gh`` grant (or a grant for any declared tool with
    ``opens_pr = true``) is present; otherwise points ``gh`` at the run's temp
    config dir with every token blanked so an ungranted run cannot reuse the
    host's ambient login. Uses the per-run tmp dir (no new config).
    """
    pr_kinds = {"gh"} | {
        kind
        for kind, tool in load_access_tools(runtime.ENV).items()
        if getattr(tool, "opens_pr", False)
    }
    for item in granted or []:
        if str(item).strip().strip("`").lower().partition(":")[0] in pr_kinds:
            return {}
    return {
        "GH_CONFIG_DIR": str(tmpdir),
        "GH_TOKEN": "",
        "GITHUB_TOKEN": "",
        "GH_ENTERPRISE_TOKEN": "",
    }
