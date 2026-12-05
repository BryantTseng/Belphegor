"""``QUESTIONS:`` block extraction helpers for agent replies."""

from __future__ import annotations

import re
from typing import Any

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


_PROSE_QUESTION_LIMIT = 500


def _prose_question(
    lines: list[str], start: int
) -> tuple[dict[str, Any] | None, int]:
    """Return a single free-text question when a header is followed by prose.

    ``QUESTIONS:`` is occasionally followed by a plain paragraph instead of a
    bullet/numbered list (a free-text ask). In that case the paragraph becomes
    one question with no options. Leading blank lines are skipped and the
    paragraph ends at a blank line, heading, another ``QUESTIONS`` header, or a
    ``STATUS:`` line. If a list marker appears, return ``(None, start)`` so the
    normal numbered/bulleted parser keeps handling the block unchanged.
    """
    j = start
    while j < len(lines) and not lines[j].strip():
        j += 1
    if j >= len(lines):
        return None, j

    para: list[str] = []
    while j < len(lines):
        raw = lines[j]
        stripped = raw.strip()
        if not stripped:
            break
        if _is_questions_header(raw) or re.match(r"^#{1,6}\s", stripped):
            break
        if stripped.upper().startswith("STATUS:"):
            break
        if _Q_LABEL_RE.match(raw) or _marker_info(raw):
            # Markers mean this block is a normal list, not loose prose.
            return None, start
        para.append(stripped)
        j += 1

    text = re.sub(r"\s+", " ", " ".join(para)).strip()
    if not text:
        return None, j
    if "?" not in text:
        # An intro paragraph with no question (e.g. "Here is some context.")
        # followed by a blank line and a real marker list is not a free-text
        # question; let the normal parser handle the list instead.
        k = j
        while k < len(lines) and not lines[k].strip():
            k += 1
        if k < len(lines) and (_Q_LABEL_RE.match(lines[k]) or _marker_info(lines[k])):
            return None, start
    if len(text) > _PROSE_QUESTION_LIMIT:
        text = text[: _PROSE_QUESTION_LIMIT - 1].rstrip() + "…"
    return {"id": "q1", "prompt": text, "options": [], "multi": False}, j


def _parse_questions_block(
    lines: list[str], start: int
) -> tuple[list[dict[str, Any]], int]:
    """Parse the body after a ``QUESTIONS`` header; return ``(questions, end)``."""
    prose_question, prose_end = _prose_question(lines, start)
    if prose_question is not None:
        return [prose_question], prose_end

    parsed: list[dict[str, Any]] = []
    q_indent = 0
    bullet_questions = False
    last_was_blank = True
    last_kind = ""
    j = start
    # A header may be followed by an intro paragraph before the actual marker
    # list (the prose path declines those blocks). Skip that leading prose so
    # the list is still parsed instead of silently dropped.
    while j < len(lines):
        line = lines[j]
        if not line.strip():
            j += 1
            continue
        stripped = line.strip()
        if _is_questions_header(line) or re.match(r"^#{1,6}\s", stripped):
            return [], j
        if stripped.upper().startswith("STATUS:"):
            return [], j
        if _Q_LABEL_RE.match(line) or _marker_info(line):
            break
        j += 1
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
