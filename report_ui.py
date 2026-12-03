"""Interactive HTML report & Q&A page helpers for kb-agent."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Serialize SVG/XML without ``ns0:`` prefixes so the data-URI renders as SVG.
ET.register_namespace("", "http://www.w3.org/2000/svg")
ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")


_QUESTIONS_HEAD_RE = re.compile(r"^QUESTIONS?$", re.I)
# Bullet / numbered / lettered marker; indentation is interpreted relative to
# the owning question (options must be deeper than their question).
_Q_MARKER_RE = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?:(?P<bullet>[-*])|(?P<number>\d+)[.)]|(?P<alpha>[A-Za-z])[.)])"
    r"\s+(?P<text>.+?)\s*$"
)
# ``Q1:`` / ``Question 2:`` style question markers (optional shorthand).
_Q_LABEL_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:Q(?:uestion)?\s*(?P<number>\d+))\s*[:.)]\s*(?P<text>.+?)\s*$",
    re.I,
)
# Back-compat names: questions and options share the same marker grammar now.
_Q_ITEM_RE = _Q_MARKER_RE
_Q_OPT_RE = _Q_MARKER_RE
_REC_TAG_RE = re.compile(r"\s*[\[(]\s*recommended\s*[\])]\s*$", re.I)
_MULTI_TAG_RE = re.compile(r"\s*[\[(]\s*multi(?:-select)?\s*[\])]\s*", re.I)


def _is_questions_header(line: str) -> bool:
    """Return True for ``QUESTIONS:`` and common Markdown variants.

    Accepts singular/plural, blockquotes, Markdown headings, emphasis/backtick
    wrappers, an optional trailing colon, and surrounding whitespace, but only
    when the whole line is the header (never prose that merely mentions it).
    """
    s = line.expandtabs(4).strip()
    while s.startswith(">"):
        s = s[1:].lstrip()
    s = re.sub(r"^#{1,6}\s*", "", s)
    # Strip wrappers and a trailing colon in any order (e.g. **QUESTIONS:** or
    # **QUESTIONS**: both normalize to QUESTIONS).
    for _ in range(4):
        before = s
        s = s.strip()
        s = s.strip("*_`").strip()
        if s.endswith(":"):
            s = s[:-1].rstrip()
        s = s.strip("*_`").strip()
        if s == before:
            break
    return bool(_QUESTIONS_HEAD_RE.match(s))


def _marker_info(line: str) -> tuple[int, str, str] | None:
    """Parse a bullet/number/letter marker into ``(indent, kind, text)``."""
    m = _Q_MARKER_RE.match(line)
    if not m:
        return None
    indent = len(m.group("indent").expandtabs(4))
    if m.group("bullet"):
        kind = "bullet"
    elif m.group("number"):
        kind = "number"
    else:
        kind = "alpha"
    return indent, kind, m.group("text")


def _add_question(parsed: list[dict[str, Any]], text: str) -> None:
    raw_q = text.strip()
    multi = bool(_MULTI_TAG_RE.search(raw_q))
    prompt = _MULTI_TAG_RE.sub(" ", raw_q).strip()
    parsed.append(
        {
            "id": f"q{len(parsed) + 1}",
            "prompt": prompt,
            "options": [],
            "multi": multi,
        }
    )


def _add_option(parsed: list[dict[str, Any]], text: str) -> None:
    raw_opt = text.strip()
    rec = bool(_REC_TAG_RE.search(raw_opt))
    label = _REC_TAG_RE.sub("", raw_opt).strip()
    parsed[-1]["options"].append({"label": label, "recommended": rec})


def _parse_questions_block(
    lines: list[str], start: int
) -> tuple[list[dict[str, Any]], int]:
    """Parse the body after a ``QUESTIONS`` header; return ``(questions, end)``."""
    parsed: list[dict[str, Any]] = []
    q_indent = 0
    bullet_questions = False
    last_was_blank = True
    last_kind = ""
    j = start
    while j < len(lines):
        line = lines[j]
        if not line.strip():
            last_was_blank = True
            j += 1
            continue
        stripped = line.strip()
        # A new header or a non-questions heading ends the block.
        if _is_questions_header(line) or re.match(r"^#{1,6}\s", stripped):
            break
        if stripped.upper().startswith("STATUS:"):
            break

        label = _Q_LABEL_RE.match(line)
        if label:
            _add_question(parsed, label.group("text"))
            q_indent = len(label.group("indent").expandtabs(4))
            last_kind = "question"
            last_was_blank = False
            j += 1
            continue

        info = _marker_info(line)
        if info:
            indent, kind, content = info
            if not parsed:
                # The first marker must look like a question, not an option.
                if kind == "alpha":
                    break
                is_question = True
                if kind == "bullet":
                    bullet_questions = True
            elif kind == "alpha":
                is_question = False
            elif kind == "number":
                is_question = indent <= q_indent
            elif bullet_questions:
                is_question = indent <= q_indent
            else:
                # Bullets after a numbered question are options even at column 0.
                is_question = False

            if is_question:
                _add_question(parsed, content)
                q_indent = indent
                last_kind = "question"
            else:
                _add_option(parsed, content)
                last_kind = "option"
            last_was_blank = False
            j += 1
            continue

        # Simple wrapped prompt continuation (only directly after the prompt,
        # before any options, and never after a blank line).
        if (
            parsed
            and last_kind == "question"
            and not parsed[-1]["options"]
            and not last_was_blank
            and len(line) > len(line.lstrip())
            and (len(line) - len(line.lstrip())) > q_indent
        ):
            q = parsed[-1]
            q["prompt"] = f"{q['prompt']} {stripped}".strip()
            q["multi"] = q["multi"] or bool(_MULTI_TAG_RE.search(q["prompt"]))
            q["prompt"] = _MULTI_TAG_RE.sub(" ", q["prompt"]).strip()
            j += 1
            continue
        break
    return parsed, j


def extract_questions(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract a ``QUESTIONS:`` block from an agent reply.

    Format::

        QUESTIONS:
        1. Question prompt?
           - Option A [recommended]
           - Option B
        2. Multi-select question? [multi]
           - Choice 1
           - Choice 2

    Header/option parsing is deliberately tolerant of real agent output
    (``QUESTION:``, ``## QUESTIONS:``, ``**QUESTIONS:**``, missing colon,
    tabs, numbered/lettered options, and unindented bullet options after a
    numbered question) while still keeping the canonical format exact.

    Returns ``(cleaned_text, questions)``.
    """
    raw_lines = text.splitlines()
    lines = [line.expandtabs(4) for line in raw_lines]
    kept: list[str] = []
    questions: list[dict[str, Any]] = []
    i = 0
    while i < len(lines):
        if _is_questions_header(lines[i]):
            parsed, j = _parse_questions_block(lines, i + 1)
            if parsed:
                questions.extend(parsed)
                i = j
                continue
        kept.append(raw_lines[i])
        i += 1
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return cleaned, questions


def sign_report(secret: str, task_id: str, comment_id: str) -> str:
    """Return an HMAC-SHA256 signature for a task report URL."""
    msg = f"report|{task_id}|{comment_id}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def verify_report_sig(secret: str, task_id: str, comment_id: str, sig: str) -> bool:
    """Constant-time verification of a report URL signature."""
    expected = sign_report(secret, task_id, comment_id)
    return hmac.compare_digest(sig or "", expected)


def report_link(base_url: str, secret: str, task_id: str, comment_id: str) -> str:
    """Build a signed ``/report?...`` URL."""
    q = urllib.parse.urlencode(
        {
            "t": task_id,
            "c": comment_id,
            "s": sign_report(secret, task_id, comment_id),
        }
    )
    return f"{base_url.rstrip('/')}/report?{q}"


def save_report(reports_dir: Path, report: dict[str, Any]) -> Path:
    """Persist a structured report JSON file for ``task_id`` + ``comment_id``."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    task_id = str(report["task_id"])
    comment_id = str(report["comment_id"])
    payload = {
        **report,
        "saved_at": report.get("saved_at") or datetime.now(timezone.utc).isoformat(),
    }
    path = reports_dir / f"{task_id}_{comment_id}.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    latest = reports_dir / f"{task_id}_latest.json"
    latest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def load_report(reports_dir: Path, task_id: str, comment_id: str = "") -> dict[str, Any] | None:
    """Load a saved report JSON by ``task_id`` and optional ``comment_id``.

    A specific ``comment_id`` never falls back to ``{task_id}_latest.json``: an
    exact link to a missing/pruned report must 404 instead of silently showing
    a different report. The latest fallback is only for links without a
    comment id.
    """
    if not reports_dir.exists():
        return None
    if comment_id:
        candidates = [reports_dir / f"{task_id}_{comment_id}.json"]
    else:
        candidates = [reports_dir / f"{task_id}_latest.json"]
    for p in candidates:
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
    return None


def _fence_marker(line: str) -> str | None:
    """Return the fence marker (``` or ~~~) if ``line`` is a fence line, else None."""
    s = line.strip()
    if s.startswith("```"):
        return "```"
    if s.startswith("~~~"):
        return "~~~"
    return None


def ensure_balanced_fences(text: str) -> str:
    """Append a matching closing fence when ``text`` ends inside an open block.

    Planka renders everything after an unterminated fence as literal code, so
    this guards the auto-appended report link / git footer from being swallowed
    into a dangling ```mermaid (or other) code block. Only the opener's own
    marker closes the block (a ``` line does not close a ~~~ block).
    """
    open_marker: str | None = None
    for line in text.splitlines():
        m = _fence_marker(line)
        if m is None:
            continue
        if open_marker is None:
            open_marker = m
        elif m == open_marker:
            open_marker = None
    if open_marker:
        return text.rstrip() + "\n" + open_marker
    return text


def format_planka_summary(
    reply: str,
    questions: list[dict[str, Any]],
    url: str,
    status: str,
    *,
    long_line_threshold: int = 24,
) -> str:
    """Build a concise Planka comment that links to the full report.

    Short replies without ``QUESTIONS:`` are kept inline with a compact report link.
    Long replies or replies with ``QUESTIONS:`` are reduced to just the report link
    (the bridge appends the access / proceed / attachment footers afterwards) so the
    Planka modal stays scannable and the full text lives on the report page.
    """
    lines = reply.splitlines()
    is_long = len(lines) > long_line_threshold or len(reply) > 1400
    if not questions and not is_long:
        return ensure_balanced_fences(
            f"{reply.rstrip()}\n\n[📊 Open Report]({url})" if reply.strip() else f"[📊 Open Report]({url})"
        )

    if questions:
        return ensure_balanced_fences(
            f"👉 **[📝 Open Report & Answer Questions ({len(questions)})]({url})**"
        )
    if status == "DONE":
        return ensure_balanced_fences(f"👉 **[📊 Open Full Report & Review Actions]({url})**")
    return ensure_balanced_fences(f"👉 **[📊 Open Full Report]({url})**")


# ---------- lightweight, offline, XSS-safe Markdown -> HTML ----------

_SAFE_LINK_RE = re.compile(r"^(?:https?://|file://|/|#)", re.I)
_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")

# Fenced ```svg / ```diagram-design blocks are rasterized into
# ``data:image/svg+xml;base64,…`` URIs and rendered via ``<img>``. An SVG loaded
# through ``<img>`` runs in secure static mode (no scripts, no external fetches)
# and, because the block is validated as strict XML, trailing HTML / foreign
# content cannot break out of the element the way inline SVG could.
_MAX_DIAGRAM_BYTES = 2 * 1024 * 1024
_SVG_LOCAL_ATTR_RE = re.compile(r"on\w+", re.I)
_SVG_NS = "http://www.w3.org/2000/svg"
# Element local names removed (with their subtrees) from the payload.
_DROP_SVG_TAGS = ("script", "foreignobject")


def _local_name(name: str) -> str:
    """Return the local (namespace-stripped) name of an XML tag/attribute."""
    return name.rsplit("}", 1)[-1] if isinstance(name, str) else ""


def _ensure_svg_namespace(root: ET.Element) -> None:
    """Namespace a bare SVG tree so it renders when loaded through ``<img>``.

    XML parsed without ``xmlns`` yields elements in no namespace; browsers may
    then render the image blank. Rewrite un-namespaced tags into the SVG
    namespace (the default namespace is registered, so serialization emits
    ``<svg xmlns="…">`` rather than an ``ns0:`` prefix).
    """
    for el in root.iter():
        tag = el.tag
        if isinstance(tag, str) and not tag.startswith("{"):
            el.tag = f"{{{_SVG_NS}}}{tag}"


def _harden_svg_tree(root: ET.Element) -> None:
    """Defense-in-depth: drop active content from the serialized markup.

    Removes ``<script>`` / ``<foreignObject>`` elements (with their subtrees),
    event-handler attributes, and any ``href``/``src`` that is not a bare
    ``#fragment``. The ``<img>`` sandbox already blocks script execution; this
    only ensures the payload cannot carry an obvious active payload if reused
    elsewhere. Geometry / ``style`` / presentation attributes are left intact.
    """
    for el in root.iter():
        for name in list(el.attrib):
            local = _local_name(name).lower()
            if _SVG_LOCAL_ATTR_RE.fullmatch(local):
                del el.attrib[name]
                continue
            if local in ("href", "src"):
                value = html.unescape(el.attrib[name])
                value = re.sub(r"[\x00-\x20]+", "", value)
                if not value.startswith("#"):
                    del el.attrib[name]
    for parent in list(root.iter()):
        for child in list(parent):
            if _local_name(child.tag).lower() in _DROP_SVG_TAGS:
                parent.remove(child)


def _diagram_img_src(text: str) -> str | None:
    """Return a ``data:image/svg+xml;base64,…`` src for a fenced SVG block.

    The block is parsed as strict XML (not HTML), so markup trailing the
    ``<svg>`` root, foreign-content breakout, and malformed input are all
    rejected. Returns ``None`` when the input is too large, has no SVG element,
    is not well-formed XML, nests too deeply, or has a non-``svg`` root, so the
    caller can fall back to escaped code.
    """
    if len(text) > _MAX_DIAGRAM_BYTES:
        return None
    start = re.search(r"<svg\b", text, re.I)
    if not start:
        return None
    end = text.lower().rfind("</svg")
    if end < start.start():
        return None
    tail = re.match(r"</svg\b[^>]*>", text[end:], re.I)
    if not tail:
        return None
    candidate = text[start.start():end] + tail.group(0)
    try:
        root = ET.fromstring(candidate)
        if _local_name(root.tag).lower() != "svg":
            return None
        _ensure_svg_namespace(root)
        _harden_svg_tree(root)
        svg_bytes = ET.tostring(root, encoding="utf-8")
    except (ET.ParseError, RecursionError):
        return None
    return "data:image/svg+xml;base64," + base64.b64encode(svg_bytes).decode("ascii")


def _render_inline(text: str) -> str:
    """Escape HTML and render inline code, links, bold, and italic safely."""
    tokens: list[str] = []

    def _stash(html_snippet: str) -> str:
        idx = len(tokens)
        tokens.append(html_snippet)
        return f"\x00TOK{idx}\x00"

    def _code_sub(m: re.Match) -> str:
        return _stash(f"<code>{html.escape(m.group(1))}</code>")

    def _link_sub(m: re.Match) -> str:
        label = html.escape(m.group(1))
        href = m.group(2).strip()
        if not _SAFE_LINK_RE.match(href):
            return label
        return _stash(f'<a href="{html.escape(href, quote=True)}" target="_blank" rel="noopener">{label}</a>')

    work = _INLINE_CODE_RE.sub(_code_sub, text)
    work = _INLINE_LINK_RE.sub(_link_sub, work)
    work = html.escape(work)
    work = _BOLD_RE.sub(r"<strong>\1</strong>", work)
    work = _ITALIC_RE.sub(r"<em>\1</em>", work)
    for idx, tok in enumerate(tokens):
        work = work.replace(f"\x00TOK{idx}\x00", tok)
    return work


def _is_table_sep(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    cells = [c.strip() for c in stripped.strip("|").split("|")]
    return bool(cells) and all(re.match(r"^:?-{2,}:?$", c) for c in cells)


def _split_table_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def markdown_to_html(md: str) -> str:
    """Convert Markdown (headings, tables, lists, code blocks, quotes) to safe HTML."""
    lines = md.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            lang = stripped[3:].strip()
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1  # consume closing ```
            code_body = "\n".join(code_lines)
            if lang.lower() == "mermaid":
                out.append(
                    '<div class="mermaid-wrap">'
                    f'<pre class="mermaid">{html.escape(code_body)}</pre>'
                    "</div>"
                )
            elif lang.lower() in ("svg", "diagram-design"):
                src = _diagram_img_src(code_body)
                if src:
                    out.append(
                        '<div class="diagram-wrap">'
                        f'<img class="diagram-img" alt="diagram" src="{src}">'
                        "</div>"
                    )
                else:
                    cls = f' class="lang-{html.escape(lang)}"' if lang else ""
                    out.append(f"<pre><code{cls}>{html.escape(code_body)}</code></pre>")
            else:
                cls = f' class="lang-{html.escape(lang)}"' if lang else ""
                out.append(f"<pre><code{cls}>{html.escape(code_body)}</code></pre>")
            continue

        # Horizontal rule
        if re.match(r"^(?:---|\*\*\*|___)\s*$", stripped):
            out.append("<hr>")
            i += 1
            continue

        # Headings
        hm = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if hm:
            lvl = len(hm.group(1))
            out.append(f"<h{lvl}>{_render_inline(hm.group(2))}</h{lvl}>")
            i += 1
            continue

        # Markdown table
        if "|" in stripped and i + 1 < len(lines) and _is_table_sep(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(_split_table_row(lines[i]))
                i += 1
            ths = "".join(f"<th>{_render_inline(h)}</th>" for h in headers)
            trs = []
            for r in rows:
                padded = r + [""] * max(0, len(headers) - len(r))
                tds = "".join(f"<td>{_render_inline(c)}</td>" for c in padded[: len(headers)])
                trs.append(f"<tr>{tds}</tr>")
            out.append(f'<div class="table-wrap"><table><thead><tr>{ths}</tr></thead><tbody>{"".join(trs)}</tbody></table></div>')
            continue

        # Blockquote
        if stripped.startswith(">"):
            qlines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                qlines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            out.append(f"<blockquote>{_render_inline(' '.join(qlines))}</blockquote>")
            continue

        # Unordered / ordered list
        if re.match(r"^(?:[-*]|\d+[.)])\s+", stripped):
            ordered = bool(re.match(r"^\d+[.)]\s+", stripped))
            tag = "ol" if ordered else "ul"
            items: list[str] = []
            while i < len(lines):
                s = lines[i].strip()
                m = re.match(r"^(?:\d+[.)]|[-*])\s+(.+)$", s)
                if not m:
                    break
                items.append(f"<li>{_render_inline(m.group(1))}</li>")
                i += 1
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue

        # Paragraph
        plines: list[str] = []
        while i < len(lines):
            s = lines[i].strip()
            if (
                not s
                or s.startswith("```")
                or s.startswith("#")
                or s.startswith(">")
                or re.match(r"^(?:---|\*\*\*|___)\s*$", s)
                or re.match(r"^(?:[-*]|\d+[.)])\s+", s)
                or ("|" in s and i + 1 < len(lines) and _is_table_sep(lines[i + 1]))
            ):
                break
            plines.append(s)
            i += 1
        out.append(f"<p>{_render_inline(' '.join(plines))}</p>")

    return "\n".join(out)


def format_qa_reply(questions: list[dict[str, Any]], form: dict[str, list[str]]) -> str:
    """Format submitted form answers into a clean numbered Planka user comment."""
    action = (form.get("action") or ["submit"])[0]
    if action == "proceed_defaults":
        lines = ["Proceeding with recommended defaults:"]
        for idx, q in enumerate(questions, 1):
            recs = [o["label"] for o in q.get("options", []) if o.get("recommended")]
            if recs:
                lines.append(f"{idx}. {', '.join(recs)}")
        if len(lines) == 1:
            return "proceed"
        return "\n".join(lines)

    if action == "free_reply":
        note = (form.get("free_reply_text") or [""])[0].strip()
        return note or "proceed"

    lines: list[str] = []
    for idx, q in enumerate(questions, 1):
        qid = q["id"]
        chosen = [v.strip() for v in form.get(qid, []) if v.strip()]
        custom = (form.get(f"{qid}_note") or [""])[0].strip()
        ans_parts = []
        if chosen:
            ans_parts.append(", ".join(chosen))
        if custom:
            ans_parts.append(custom)
        if ans_parts:
            lines.append(f"{idx}. {' — '.join(ans_parts)}")
    if not lines:
        return "proceed"
    return "\n".join(lines)


def render_report_page(
    report: dict[str, Any],
    *,
    card_url: str,
    still_open: bool,
    flash: str = "",
) -> str:
    """Render the interactive HTML Task Report & Q&A page."""
    title = str(report.get("title") or f"Task #{report.get('task_id', '')}")
    status = str(report.get("status") or "NEEDS_INPUT")
    mode = str(report.get("mode") or "")
    agent_name = str(report.get("agent_name") or "Agent")
    model = str(report.get("model") or "")
    git_footer = str(report.get("git_footer") or "")
    raw_md = str(report.get("raw_markdown") or "")
    questions = report.get("questions") or []

    badge_cls = "badge-done" if status == "DONE" else "badge-input"
    badge_txt = "Ready for Review" if status == "DONE" else "Needs Your Input"

    meta_bits = [f'<span class="badge {badge_cls}">{html.escape(badge_txt)}</span>']
    if mode:
        meta_bits.append(f'<span class="pill">{html.escape(mode)}</span>')
    if model:
        meta_bits.append(f'<span class="pill">{html.escape(agent_name)} · {html.escape(model)}</span>')
    if git_footer:
        meta_bits.append(f'<span class="pill">{html.escape(git_footer)}</span>')

    flash_html = f'<div class="flash">{html.escape(flash)} You can close this tab.</div>' if flash else ""
    close_script = (
        "<script>setTimeout(() => { try { window.close(); } catch (_) {} }, 1500);</script>"
        if flash
        else ""
    )
    body_html = markdown_to_html(raw_md)
    attachments = report.get("attachments") or []
    att_html = ""
    if attachments:
        cards = []
        for att in attachments:
            name = str(att.get("name") or "attachment")
            aurl = str(att.get("url") or "")
            is_img = bool(re.search(r"\.(?:png|jpe?g|gif|webp|svg)$", name, re.I))
            if is_img and aurl:
                cards.append(
                    f'<figure class="att-card">'
                    f'<a href="{html.escape(aurl, quote=True)}" target="_blank" rel="noopener">'
                    f'<img src="{html.escape(aurl, quote=True)}" alt="{html.escape(name, quote=True)}" loading="lazy">'
                    f"</a><figcaption>{html.escape(name)}</figcaption></figure>"
                )
            elif aurl:
                cards.append(
                    f'<a class="pill" href="{html.escape(aurl, quote=True)}" target="_blank" rel="noopener">📎 {html.escape(name)}</a>'
                )
        if cards:
            att_html = f'<div class="att-section"><h3>Attachments &amp; Visuals</h3><div class="att-grid">{"".join(cards)}</div></div>'

    # Interactive Q&A / Review panel
    if not still_open:
        panel_html = (
            '<div class="panel muted-panel">'
            "<h3>Action status</h3>"
            "<p>This report has already been answered or superseded by a newer comment.</p>"
            f'<p><a class="btn-link" href="{html.escape(card_url, quote=True)}">Back to card</a></p>'
            "</div>"
        )
    elif questions:
        q_cards: list[str] = []
        for idx, q in enumerate(questions, 1):
            qid = html.escape(q["id"])
            qprompt = _render_inline(q["prompt"])
            opts = q.get("options") or []
            multi = bool(q.get("multi"))
            inp_type = "checkbox" if multi else "radio"
            has_rec = any(o.get("recommended") for o in opts)
            opt_html: list[str] = []
            for o_idx, opt in enumerate(opts):
                checked = " checked" if (opt.get("recommended") or (not has_rec and o_idx == 0 and not multi)) else ""
                rec_badge = ' <span class="rec-tag">Recommended</span>' if opt.get("recommended") else ""
                val = html.escape(opt["label"], quote=True)
                opt_html.append(
                    f'<label class="opt">'
                    f'<input type="{inp_type}" name="{qid}" value="{val}"{checked}>'
                    f'<span>{_render_inline(opt["label"])}{rec_badge}</span>'
                    f"</label>"
                )
            placeholder = "Your answer..." if not opts else "Optional note or override..."
            opt_html.append(
                f'<input class="note-input" type="text" name="{qid}_note" placeholder="{placeholder}">'
            )
            q_cards.append(
                f'<div class="q-card">'
                f'<div class="q-title"><span class="q-num">{idx}</span><div>{qprompt}</div></div>'
                f'<div class="q-opts">{"".join(opt_html)}</div>'
                f"</div>"
            )
        panel_html = (
            '<form method="post" class="panel">'
            "<h3>Your Decisions</h3>"
            + "".join(q_cards)
            + '<div class="actions">'
            + '<button type="submit" name="action" value="submit" class="btn-primary">Submit Answers &amp; Resume</button>'
            + '<button type="submit" name="action" value="proceed_defaults" class="btn-secondary">Proceed with Defaults</button>'
            + "</div></form>"
        )
    elif status == "DONE":
        panel_html = (
            '<form method="post" class="panel">'
            "<h3>Review Actions</h3>"
            '<textarea name="free_reply_text" rows="3" placeholder="Optional feedback or follow-up instructions..."></textarea>'
            '<div class="actions">'
            '<button type="submit" name="action" value="free_reply" class="btn-primary">Post Follow-up</button>'
            '<button type="submit" name="action" value="audit" class="btn-secondary">🔍 Send to Auditing</button>'
            '<button type="submit" name="action" value="mark_done" class="btn-success">✅ Mark Done</button>'
            "</div></form>"
        )
    else:
        panel_html = (
            '<form method="post" class="panel">'
            "<h3>Reply &amp; Resume</h3>"
            '<p class="panel-hint">No structured <code>QUESTIONS:</code> block was found in this report, '
            "so there are no quick options. Reply below and the agent will resume.</p>"
            '<textarea name="free_reply_text" rows="4" placeholder="Type your reply (or leave blank to proceed)..."></textarea>'
            '<div class="actions">'
            '<button type="submit" name="action" value="free_reply" class="btn-primary">Send Reply &amp; Resume</button>'
            "</div></form>"
        )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} — Report</title>
<style>
  :root {{
    --bg: #151822; --surface: #1e2331; --card: #252b3b; --border: #333b50;
    --text: #e8ecf4; --muted: #9aa4bd; --accent: #5b82ff; --green: #2ea043;
    --amber: #d29922;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font: 15px/1.6 system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }}
  .wrap {{ max-width: 1180px; margin: 0 auto; padding: 1.5rem; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 1rem;
            padding-bottom: 1rem; border-bottom: 1px solid var(--border); margin-bottom: 1.5rem; }}
  h1 {{ margin: 0 0 .5rem; font-size: 1.35rem; }}
  .meta {{ display: flex; flex-wrap: wrap; gap: .45rem; align-items: center; }}
  .badge, .pill {{ font-size: .78rem; padding: .2rem .55rem; border-radius: 999px; font-weight: 600; }}
  .badge-input {{ background: rgba(210,153,34,.18); color: #f2c96d; border: 1px solid rgba(210,153,34,.4); }}
  .badge-done {{ background: rgba(46,160,67,.18); color: #6fe387; border: 1px solid rgba(46,160,67,.4); }}
  .pill {{ background: var(--card); color: var(--muted); border: 1px solid var(--border); font-weight: 500; }}
  .btn-link {{ color: #9cb6ff; text-decoration: none; font-weight: 600; white-space: nowrap; }}
  .grid {{ display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(320px, 1fr); gap: 1.5rem; align-items: start; }}
  @media (max-width: 900px) {{ .grid {{ grid-template-columns: 1fr; }} }}
  .report-body {{ background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 1.4rem 1.6rem; overflow-x: auto; }}
  .report-body h1, .report-body h2 {{ font-size: 1.15rem; margin: 1.2rem 0 .5rem; border-bottom: 1px solid var(--border); padding-bottom: .25rem; }}
  .report-body h3, .report-body h4 {{ font-size: 1rem; margin: 1rem 0 .4rem; color: #c7d5ff; }}
  .report-body h1:first-child, .report-body h2:first-child {{ margin-top: 0; }}
  .report-body p {{ margin: .55rem 0; }}
  .report-body ul, .report-body ol {{ margin: .5rem 0; padding-left: 1.4rem; }}
  .report-body li {{ margin: .25rem 0; }}
  .report-body code {{ background: #10131c; padding: .12rem .35rem; border-radius: 4px; font-size: .88em; }}
  .report-body pre {{ background: #10131c; padding: .85rem 1rem; border-radius: 8px; overflow-x: auto; border: 1px solid var(--border); }}
  .report-body pre code {{ background: none; padding: 0; }}
  .report-body blockquote {{ margin: .6rem 0; padding: .4rem .9rem; border-left: 3px solid var(--accent); background: rgba(91,130,255,.08); color: var(--muted); }}
  .report-body hr {{ border: 0; border-top: 1px solid var(--border); margin: 1rem 0; }}
  .table-wrap {{ overflow-x: auto; margin: .75rem 0; }}
  table {{ width: 100%; border-collapse: collapse; font-size: .9rem; }}
  th, td {{ text-align: left; padding: .5rem .65rem; border: 1px solid var(--border); vertical-align: top; }}
  th {{ background: var(--card); color: #d6e0ff; font-weight: 600; }}
  .panel {{ position: sticky; top: 1rem; background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 1.25rem; }}
  .panel h3 {{ margin: 0 0 1rem; font-size: 1.05rem; }}
  .panel-hint {{ color: var(--muted); font-size: .88rem; margin: -.35rem 0 .75rem; }}
  .q-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: .85rem; margin-bottom: .85rem; }}
  .q-title {{ display: flex; gap: .6rem; align-items: flex-start; font-weight: 600; margin-bottom: .55rem; }}
  .q-num {{ flex: 0 0 auto; width: 1.5rem; height: 1.5rem; border-radius: 999px; background: var(--accent); color: #fff;
            display: inline-grid; place-items: center; font-size: .8rem; }}
  .q-opts {{ display: flex; flex-direction: column; gap: .4rem; }}
  .opt {{ display: flex; gap: .5rem; align-items: flex-start; cursor: pointer; padding: .35rem .45rem; border-radius: 6px; }}
  .opt:hover {{ background: rgba(255,255,255,.04); }}
  .opt input {{ margin-top: .25rem; }}
  .rec-tag {{ font-size: .72rem; background: rgba(46,160,67,.2); color: #7ee787; padding: .08rem .4rem; border-radius: 999px; margin-left: .35rem; }}
  .note-input, textarea {{ width: 100%; margin-top: .35rem; padding: .55rem .65rem; border-radius: 8px;
                           border: 1px solid var(--border); background: #10131c; color: var(--text); font: inherit; }}
  .actions {{ display: flex; flex-wrap: wrap; gap: .6rem; margin-top: 1rem; }}
  button {{ font: inherit; font-weight: 600; padding: .6rem 1rem; border: 0; border-radius: 8px; cursor: pointer; color: #fff; }}
  .btn-primary {{ background: var(--accent); }}
  .btn-secondary {{ background: #374057; }}
  .btn-success {{ background: var(--green); }}
  .flash {{ background: rgba(46,160,67,.18); border: 1px solid rgba(46,160,67,.45); color: #8af09e;
            padding: .75rem 1rem; border-radius: 10px; margin-bottom: 1rem; }}
  .mermaid-wrap {{ background: #10131c; border: 1px solid var(--border); border-radius: 10px; padding: .9rem; margin: .85rem 0; overflow-x: auto; }}
  .mermaid-wrap pre.mermaid {{ background: none; border: 0; margin: 0; padding: 0; }}
  .diagram-wrap {{ background: #10131c; border: 1px solid var(--border); border-radius: 10px; padding: .9rem; margin: .85rem 0; overflow-x: auto; }}
  .diagram-wrap img {{ max-width: 100%; height: auto; display: block; }}
  .att-section {{ margin-top: 1.25rem; padding-top: 1rem; border-top: 1px solid var(--border); }}
  .att-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: .85rem; margin-top: .6rem; }}
  .att-card {{ margin: 0; background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: .5rem; }}
  .att-card img {{ width: 100%; height: auto; border-radius: 6px; display: block; }}
  .att-card figcaption {{ font-size: .8rem; color: var(--muted); margin-top: .35rem; word-break: break-word; }}
  /* Click-to-zoom lightbox for embedded diagrams / mermaid / attachment images. */
  .diagram-img, .mermaid-wrap svg, .att-card img {{ cursor: zoom-in; }}
  .diagram-img:hover, .mermaid-wrap svg:hover, .att-card img:hover {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
  #lightbox {{ position: fixed; inset: 0; z-index: 1000; display: none; overflow: hidden;
               background: rgba(5, 7, 12, .9); -webkit-backdrop-filter: blur(2px); backdrop-filter: blur(2px); touch-action: none; }}
  #lightbox.open {{ display: block; }}
  #lightbox-stage {{ position: absolute; inset: 0; display: grid; place-items: center; cursor: grab; }}
  #lightbox-stage.dragging {{ cursor: grabbing; }}
  #lightbox-stage img, #lightbox-stage svg {{ max-width: 92vw; max-height: 88vh; transform-origin: center center;
               user-select: none; -webkit-user-drag: none; background: #fff; border-radius: 8px; }}
  #lightbox-close {{ position: absolute; top: 1rem; right: 1.2rem; z-index: 2; font-size: 1.5rem; line-height: 1;
               width: 2.6rem; height: 2.6rem; padding: 0; color: #fff; cursor: pointer; border-radius: 50%;
               background: rgba(255, 255, 255, .12); border: 1px solid rgba(255, 255, 255, .28); }}
  #lightbox-close:hover {{ background: rgba(255, 255, 255, .24); }}
  #lightbox-hint {{ position: absolute; bottom: 1rem; left: 50%; transform: translateX(-50%); z-index: 2;
               color: #cbd4ea; font-size: .82rem; padding: .35rem .8rem; border-radius: 999px;
               background: rgba(0, 0, 0, .45); pointer-events: none; white-space: nowrap; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>{html.escape(title)}</h1>
      <div class="meta">{"".join(meta_bits)}</div>
    </div>
    <a class="btn-link" href="{html.escape(card_url, quote=True)}">← Back to Planka card</a>
  </header>
  {flash_html}
  <div class="grid">
    <section class="report-body">{body_html}{att_html}</section>
    <aside>{panel_html}</aside>
  </div>
</div>
<script type="module">
  if (document.querySelector('.mermaid')) {{
    try {{
      const {{ default: mermaid }} = await import('https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs');
      mermaid.initialize({{ startOnLoad: false, theme: 'dark' }});
      await mermaid.run({{ querySelector: '.mermaid' }});
    }} catch (_) {{ /* offline fallback: raw <pre class="mermaid"> stays visible */ }}
  }}

  // ---- click-to-zoom lightbox for diagrams & attachment images ----
  (() => {{
    const overlay = document.getElementById('lightbox');
    const stage = document.getElementById('lightbox-stage');
    if (!overlay || !stage) return;
    const hitSelector = '.diagram-img, .mermaid-wrap svg, .att-card img';
    let scale = 1, tx = 0, ty = 0, dragging = false, moved = false, startX = 0, startY = 0;

    const apply = () => {{
      stage.style.transform = 'translate(' + tx + 'px,' + ty + 'px) scale(' + scale + ')';
    }};
    const open = (node) => {{
      stage.replaceChildren();
      if (node.tagName && node.tagName.toLowerCase() === 'svg') {{
        stage.appendChild(node.cloneNode(true));
      }} else {{
        const img = document.createElement('img');
        img.src = node.currentSrc || node.src;   // read the clicked node's own src
        img.alt = node.alt || 'diagram';
        stage.appendChild(img);
      }}
      scale = 1; tx = 0; ty = 0; apply();
      overlay.classList.add('open');
    }};
    const close = () => {{
      overlay.classList.remove('open');
      stage.replaceChildren();
    }};

    // Delegated on document: mermaid SVGs and re-rendered content need no rebinding.
    document.addEventListener('click', (e) => {{
      const hit = e.target.closest ? e.target.closest(hitSelector) : null;
      if (hit && !overlay.contains(hit)) {{
        e.preventDefault();   // don't follow the attachment <a> wrapper
        e.stopPropagation();
        open(hit);
        return;
      }}
      if (overlay.classList.contains('open') && (e.target === overlay || e.target === stage)) {{
        close();
      }}
    }}, true);

    document.addEventListener('keydown', (e) => {{
      if (e.key === 'Escape' && overlay.classList.contains('open')) close();
    }});

    overlay.addEventListener('click', (e) => {{
      if (e.target.closest && e.target.closest('#lightbox-close')) close();
    }});

    overlay.addEventListener('wheel', (e) => {{
      if (!overlay.classList.contains('open')) return;
      e.preventDefault();
      scale = Math.min(8, Math.max(.2, scale * (e.deltaY < 0 ? 1.15 : 1 / 1.15)));
      apply();
    }}, {{ passive: false }});

    stage.addEventListener('click', (e) => {{
      if (!overlay.classList.contains('open')) return;
      if (moved) {{ moved = false; return; }}   // a pan, not a tap
      scale = scale > 1.05 ? 1 : 2;             // fit <-> ~2x
      tx = 0; ty = 0; apply();
    }});

    stage.addEventListener('mousedown', (e) => {{
      dragging = true; moved = false;
      startX = e.clientX - tx; startY = e.clientY - ty;
      stage.classList.add('dragging');
      e.preventDefault();
    }});
    window.addEventListener('mousemove', (e) => {{
      if (!dragging) return;
      tx = e.clientX - startX; ty = e.clientY - startY;
      if (Math.abs(tx) > 3 || Math.abs(ty) > 3) moved = true;
      apply();
    }});
    window.addEventListener('mouseup', () => {{
      dragging = false;
      stage.classList.remove('dragging');
    }});
  }})();
</script>
<div id="lightbox" class="lightbox" role="dialog" aria-modal="true" aria-label="Diagram viewer">
  <button id="lightbox-close" type="button" aria-label="Close">&times;</button>
  <div id="lightbox-stage"></div>
  <div id="lightbox-hint">Scroll to zoom · drag to pan · Esc to close</div>
</div>
{close_script}
</body>
</html>"""
