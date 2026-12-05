"""Lightweight, offline, XSS-safe Markdown -> HTML and Q&A reply formatting."""

from __future__ import annotations

import base64
import html
import re
import xml.etree.ElementTree as ET
from typing import Any

# Serialize SVG/XML without ``ns0:`` prefixes so the data-URI renders as SVG.
ET.register_namespace("", "http://www.w3.org/2000/svg")
ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")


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


_TLDR_LINE_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*\*|__)?\s*TL;DR\s*(?:\*\*|__)?\s*:?\s*(?P<inline>.*)$",
    re.I,
)
_FALLBACK_TLDR = "See the full report for details."


def _collapse_whitespace(text: str) -> str:
    """Collapse arbitrary whitespace (including newlines) into single spaces."""
    return re.sub(r"\s+", " ", text).strip()


def _strip_markdown_wrappers(text: str) -> str:
    """Strip leading blockquote/heading/emphasis wrappers from a summary line."""
    s = text.strip()
    while s.startswith(">"):
        s = s[1:].lstrip()
    s = re.sub(r"^#{1,6}\s*", "", s)
    s = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", s)
    for _ in range(4):
        before = s
        s = s.strip()
        s = s.strip("*_`").strip()
        if s == before:
            break
    return s


def _truncate(text: str, limit: int) -> str:
    """Truncate ``text`` to at most ``limit`` characters, ending with ``…``."""
    text = text.strip()
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _extract_tldr(reply: str, limit: int = 320) -> str:
    """Return a compact TL;DR paragraph from an agent reply.

    Prefers the paragraph after a ``## TL;DR`` line; otherwise the first
    non-empty paragraph. Wrappers are stripped, whitespace collapsed, and the
    result truncated with an ellipsis. Returns ``""`` when nothing is found.
    """
    lines = reply.splitlines()
    for idx, line in enumerate(lines):
        m = _TLDR_LINE_RE.match(line)
        if not m:
            continue
        inline = _strip_markdown_wrappers(m.group("inline"))
        if inline:
            return _truncate(_collapse_whitespace(inline), limit)
        para: list[str] = []
        for following in lines[idx + 1 :]:
            if not following.strip():
                if para:
                    break
                continue
            para.append(following.strip())
        text = _collapse_whitespace(_strip_markdown_wrappers(" ".join(para)))
        if text:
            return _truncate(text, limit)
        break

    para = []
    started = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if started:
                break
            continue
        para.append(stripped)
        started = True
    text = _collapse_whitespace(_strip_markdown_wrappers(" ".join(para)))
    return _truncate(text, limit) if text else ""


def format_planka_summary(
    reply: str,
    questions: list[dict[str, Any]],
    url: str,
    status: str,
    *,
    long_line_threshold: int = 24,
) -> str:
    """Build a concise Planka comment that never reduces content to a bare link.

    Short replies without ``QUESTIONS:`` are kept inline with a compact report
    link. Questions, or long reports, are summarized as a TL;DR plus an explicit
    action link so the Planka modal stays scannable while the full text lives on
    the report page.
    """
    is_long = len(reply.splitlines()) > long_line_threshold or len(reply) > 1400
    if not questions and not is_long:
        if not reply.strip():
            return ensure_balanced_fences(f"{_FALLBACK_TLDR}\n\n[📊 Open Report]({url})")
        return ensure_balanced_fences(f"{reply.rstrip()}\n\n[📊 Open Report]({url})")

    tldr = _extract_tldr(reply) or _FALLBACK_TLDR

    if questions:
        count = len(questions)
        noun = "question" if count == 1 else "questions"
        lines = [f"**Needs your input — {count} {noun}**", tldr]
        for idx, q in enumerate(questions[:3], 1):
            prompt = _truncate(_collapse_whitespace(str(q.get("prompt") or "")), 140)
            lines.append(f"- {idx}. {prompt}")
        if count > 3:
            lines.append(f"- … and {count - 3} more")
        lines.append(f"👉 **[📝 Answer {count} {noun}]({url})**")
        return ensure_balanced_fences("\n".join(lines))

    if status == "DONE":
        return ensure_balanced_fences(
            f"{tldr}\n\n👉 **[📊 Open Full Report & Review Actions]({url})**"
        )
    return ensure_balanced_fences(f"{tldr}\n\n👉 **[📊 Open Full Report]({url})**")


# ---------- lightweight, offline, XSS-safe Markdown -> HTML ----------

_SAFE_LINK_RE = re.compile(r"^(?:https?://|file://|/|#)", re.I)
_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_INLINE_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")

# Bare http(s) URLs are autolinked only after code spans, images, and explicit
# ``[label](url)`` links have been stashed as tokens, so none of those render
# twice. The character class deliberately excludes quotes, angle brackets, and
# Markdown emphasis/bracket characters; escaping only happens on the trimmed
# URL, before it is stashed, preserving the escape-first XSS model.
_AUTOLINK_RE = re.compile(r"https?://[^\s<>\"'`*|\[\]]+", re.I)
_AUTOLINK_HOST_RE = re.compile(r"^https?://[^/\s?#]+", re.I)
_AUTOLINK_TRAILING_PUNCT = ".,;:!?"
_AUTOLINK_BRACKET_PAIRS = {")": "(", "]": "[", "}": "{"}


def _trim_autolink(url: str) -> tuple[str, str]:
    """Split sentence punctuation and unmatched closing brackets off a URL.

    Balanced closers stay inside the URL so ``…/Foo_(bar)`` renders intact,
    while ``…/foo).`` leaves ``).`` outside the generated anchor. Returns the
    trimmed URL plus the trailing text to re-emit verbatim.
    """
    trimmed = url
    suffix = ""
    while trimmed:
        ch = trimmed[-1]
        if ch in _AUTOLINK_TRAILING_PUNCT:
            trimmed, suffix = trimmed[:-1], ch + suffix
            continue
        opener = _AUTOLINK_BRACKET_PAIRS.get(ch)
        if opener is not None and trimmed.count(ch) > trimmed.count(opener):
            trimmed, suffix = trimmed[:-1], ch + suffix
            continue
        break
    return trimmed, suffix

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


_SAFE_IMAGE_HTTP_RE = re.compile(r"^https?://", re.I)


def _safe_image_src(src: str) -> str | None:
    """Return an allowlisted image URL, or ``None`` when it must be dropped.

    Inline images are only rendered for ``http(s)://`` URLs and same-origin
    absolute paths (``/…``). Everything else — ``data:``, ``javascript:``,
    ``file:``, any other scheme, and protocol-relative ``//host`` references —
    is rejected so an image cannot become an XSS/exfiltration vector.

    Browsers fold ``\\`` into ``/`` before parsing http(s) URLs, so a path such
    as ``/\\evil.example/x.png`` would resolve to ``//evil.example/x.png``; it
    is rejected alongside ``//``. Control whitespace is rejected too because
    the URL parser strips it (``\\n//host`` would otherwise become
    protocol-relative).
    """
    candidate = src.strip()
    if not candidate or any(ch in candidate for ch in "\x00\t\r\n"):
        return None
    if _SAFE_IMAGE_HTTP_RE.match(candidate):
        return candidate
    if candidate.startswith("/") and not candidate.startswith(("//", "/\\")):
        return candidate
    return None


def _render_inline(text: str) -> str:
    """Escape HTML and render inline code, images, links, bold, and italic safely."""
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

    def _image_sub(m: re.Match) -> str:
        alt = m.group(1)
        src = _safe_image_src(m.group(2))
        if src is None:
            # Rejected source: keep only the (escaped) alt text, like bad links.
            return _stash(html.escape(alt, quote=True))
        return _stash(
            f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(alt, quote=True)}" '
            'loading="lazy" decoding="async" referrerpolicy="no-referrer">'
        )

    def _autolink_sub(m: re.Match) -> str:
        url, suffix = _trim_autolink(m.group(0))
        if not _AUTOLINK_HOST_RE.match(url):
            return m.group(0)
        escaped = html.escape(url, quote=True)
        return _stash(
            f'<a href="{escaped}" target="_blank" rel="noopener">{escaped}</a>'
        ) + suffix

    # Code spans first (so markdown syntax inside backticks stays literal),
    # then images, then links (an image's ``[alt](src)`` would otherwise be
    # consumed as a link), then bare URLs. Stashing each construct before the
    # next pass means an autolink never wraps already-rendered markup.
    work = _INLINE_CODE_RE.sub(_code_sub, text)
    work = _INLINE_IMAGE_RE.sub(_image_sub, work)
    work = _INLINE_LINK_RE.sub(_link_sub, work)
    work = _AUTOLINK_RE.sub(_autolink_sub, work)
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


def _numbered_answers(
    questions: list[dict[str, Any]], form: dict[str, list[str]]
) -> list[str]:
    """Format selected options and custom notes as numbered answer lines."""
    lines: list[str] = []
    for idx, q in enumerate(questions, 1):
        qid = q.get("id") or f"q{idx}"
        chosen = [_collapse_whitespace(v) for v in form.get(qid, []) if v.strip()]
        custom = _collapse_whitespace((form.get(f"{qid}_note") or [""])[0])
        parts: list[str] = []
        if chosen:
            parts.append(", ".join(chosen))
        if custom:
            parts.append(custom)
        if parts:
            lines.append(f"{idx}. {' — '.join(parts)}")
    return lines


def format_qa_reply(questions: list[dict[str, Any]], form: dict[str, list[str]]) -> str:
    """Format submitted form answers into a clean numbered Planka user comment.

    ``proceed`` and ``proceed_defaults`` explicitly approve implementation (the
    first line is ``do it``, which flips a plan-first card). ``submit`` only posts
    ``[bridge:answers]`` and must never look like an approval. ``free_reply``
    passes the user's text through, defaulting to ``continue`` (not an approval).
    """
    action = (form.get("action") or ["submit"])[0]

    if action == "proceed":
        answers = _numbered_answers(questions, form)
        if answers:
            return "do it\n\n" + "\n".join(answers)
        return "do it"

    if action == "proceed_defaults":
        lines: list[str] = []
        for idx, q in enumerate(questions, 1):
            recs = [o["label"] for o in q.get("options", []) if o.get("recommended")]
            if recs:
                lines.append(f"{idx}. {', '.join(recs)}")
        if lines:
            return "do it\n\nUse defaults:\n" + "\n".join(lines)
        return "do it\n\nUse the recommended defaults."

    if action == "free_reply":
        note = (form.get("free_reply_text") or [""])[0].strip()
        return note or "continue"

    answers = _numbered_answers(questions, form)
    body = "\n".join(answers) if answers else "No changes."
    return "[bridge:answers]\n" + body
