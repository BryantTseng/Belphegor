"""Pure parsing/formatting helpers for agent output."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from providers import Comment


ACCESS_REQUEST_RE = re.compile(r"^\s*ACCESS_REQUEST:\s*(.+?)\s*$", re.M)
DONE_CMD_RE = re.compile(
    r"^\s*(?:please\s+)?(?:mark\s+(?:this\s+)?(?:card\s+)?(?:as\s+)?)?(?:move\s+(?:this\s+)?(?:card\s+)?to\s+)?(done|close)\s*[.!]?\s*$",
    re.I,
)
_CHECKLIST_HEAD_RE = re.compile(r"^\s*CHECKLIST:\s*(.+?)\s*$")
_CHECKLIST_ITEM_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$")
_ATTACH_LINE_RE = re.compile(r"^\s*ATTACH:\s*(.+?)\s*$")
BRANCH_LINE_RE = re.compile(r"^\s*BRANCH:\s*(\S+)\s*$", re.I)

ATTACHMENTS_DIR_NAME = ".kanban-attachments"
_FORBIDDEN_ATTACH_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx")
_FORBIDDEN_ATTACH_NAMES = {".env", ".netrc", "credentials", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"}

# GitHub.com and GitHub Enterprise (`https://<host>/<owner>/<repo>/pull/<n>`).
# The trailing lookahead keeps `.../pull/12.` or `.../pull/12/files` from
# leaking into a match while still allowing the canonical PR URL itself.
PR_URL_RE = re.compile(
    r"https://(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}"
    r"(?::\d+)?/[^\s/]+/[^\s/]+/pull/\d+(?![\w/-])"
)

SUBTASK_LIST_NAME = "Subagents & Tasks"
FOLLOWUPS_LIST_NAME = "Follow-ups"
RESERVED_CHECKLIST_NAMES = (SUBTASK_LIST_NAME, FOLLOWUPS_LIST_NAME)
_RESERVED_CHECKLIST_NAMES_LOWER = frozenset(name.lower() for name in RESERVED_CHECKLIST_NAMES)

_STATUS_TOKEN_MAP = {"DONE": "DONE", "NEEDS_INPUT": "NEEDS_INPUT", "BLOCKED": "NEEDS_INPUT"}
# Match a status line even when the agent wraps it in markdown (bold, quotes,
# backticks, a blockquote) or leaves a trailing period.
_STATUS_LINE_RE = re.compile(
    r"""^\s*
        [*_`"'>#]*\s*
        STATUS\s*:\s*
        [*_`"']*
        (?P<token>[A-Za-z_]+)
        [*_`"'.]*
        \s*$""",
    re.I | re.X,
)
_STATUS_PREFIX_RE = re.compile(r"""^\s*[*_`"'>#]*\s*STATUS\s*:""", re.I)
_FENCE_LINE_RE = re.compile(r"^\s*```[\w-]*\s*$")


class StatusQuality(str, Enum):
    """How confidently the trailing ``STATUS:`` line was parsed."""

    OK = "ok"
    MISSING = "missing"
    MALFORMED = "malformed"


@dataclass(frozen=True)
class StatusParse:
    """Full result of :func:`parse_status_detail`."""

    body: str
    status: str
    quality: StatusQuality
    raw_status: str = ""


def extract_attachments(text: str) -> tuple[str, list[tuple[str, str | None]]]:
    """Extract `ATTACH: <path>` or `ATTACH: <path> | <name>` directives outside fenced code blocks."""
    lines = text.splitlines()
    kept: list[str] = []
    out: list[tuple[str, str | None]] = []
    in_fence = False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            kept.append(line)
            continue
        if not in_fence:
            m = _ATTACH_LINE_RE.match(line)
            if m:
                raw = m.group(1).strip()
                if "|" in raw:
                    path_part, name_part = raw.split("|", 1)
                    disp = name_part.strip() or None
                else:
                    path_part, disp = raw, None
                path_part = path_part.strip().strip("`'\"<>")
                if path_part:
                    out.append((path_part, disp))
                    continue
        kept.append(line)
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return cleaned, out


def extract_branch_directive(text: str) -> tuple[str, str | None]:
    """Extract a `BRANCH: <slug>` directive outside fenced code blocks.

    Every matching directive line is removed from the returned text, while the
    rest of the reply is preserved verbatim. Plan revisions may repeat the
    directive, so the last valid slug wins.
    """
    lines = text.splitlines()
    kept: list[str] = []
    slug: str | None = None
    in_fence = False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            kept.append(line)
            continue
        if not in_fence:
            m = BRANCH_LINE_RE.match(line)
            if m:
                slug = m.group(1)
                continue
        kept.append(line)
    return "\n".join(kept), slug


def resolve_attachable_path(
    raw_path: str,
    cwd: Path,
    session_id: str | None = None,
    agent_cwd: Path | None = None,
    *,
    max_bytes: int,
) -> tuple[Path | None, str | None]:
    """Validate an agent-requested `ATTACH:` path against workspace/session-brain boundaries.

    When `agent_cwd` differs from host `cwd` (e.g. Docker container sees `/work`), paths inside
    `agent_cwd` are mapped back onto host `cwd` before resolving and enforcing workspace boundaries.
    """
    p_str = raw_path.strip()
    if p_str.startswith("file://"):
        p_str = p_str[len("file://") :]
    p = Path(p_str).expanduser()
    if p.is_absolute() and agent_cwd is not None:
        # Lexically normalize before checking container prefix so `/work/../etc/passwd` cannot escape.
        norm_p = Path(os.path.normpath(str(p)))
        norm_agent = Path(os.path.normpath(str(agent_cwd)))
        if norm_agent != cwd.resolve():
            try:
                rel = norm_p.relative_to(norm_agent)
                p = cwd / rel
            except ValueError:
                pass
    if not p.is_absolute():
        p = cwd / p
    try:
        resolved = p.resolve(strict=True)
    except FileNotFoundError:
        return None, f"`{raw_path}`: file not found"
    except Exception as e:
        return None, f"`{raw_path}`: invalid path ({e})"
    if not resolved.is_file():
        return None, f"`{raw_path}`: not a regular file"

    allowed_roots = [cwd.resolve()]
    if session_id and re.fullmatch(r"[A-Za-z0-9._-]+", session_id):
        brain_root = (Path.home() / ".gemini" / "antigravity-cli" / "brain" / session_id).resolve()
        if brain_root.exists():
            allowed_roots.append(brain_root)

    if not any(resolved == r or r in resolved.parents for r in allowed_roots):
        return None, f"`{raw_path}`: outside allowed workspace"
    if ".git" in resolved.parts:
        return None, f"`{raw_path}`: files inside `.git` cannot be attached"

    lower_name = resolved.name.lower()
    if (
        lower_name in _FORBIDDEN_ATTACH_NAMES
        or lower_name.startswith(".env.")
        or lower_name.endswith(_FORBIDDEN_ATTACH_SUFFIXES)
    ):
        return None, f"`{resolved.name}`: sensitive file type blocked"

    size = resolved.stat().st_size
    if size > max_bytes:
        return None, f"`{resolved.name}`: exceeds {max_bytes // (1024 * 1024)} MB limit"
    return resolved, None


def format_inbound_attachments(
    attachments: list,
    host_cwd: Path | None = None,
    agent_cwd: Path | None = None,
    *,
    intro: str,
) -> str:
    """Render a compact prompt block listing downloaded card attachments and links."""
    if not attachments:
        return ""
    lines = []
    host_root = host_cwd.resolve() if host_cwd is not None else None
    for att in attachments:
        if att.kind == "link":
            lines.append(f"- [link] {att.name}: {att.url}")
        elif att.local_path is not None:
            display_path = att.local_path
            if host_root is not None and agent_cwd is not None and agent_cwd != host_root:
                try:
                    display_path = agent_cwd / att.local_path.resolve().relative_to(host_root)
                except ValueError:
                    pass
            kind_tag = "image" if att.is_image else (att.mime_type or "file")
            size_kb = max(1, (att.size_bytes + 1023) // 1024) if att.size_bytes else 0
            size_note = f", {size_kb} KB" if size_kb else ""
            lines.append(f"- `{display_path}` ({att.name}; {kind_tag}{size_note})")
        else:
            lines.append(f"- {att.name} (could not be downloaded / exceeds size limit)")
    return intro + "\n" + "\n".join(lines)


def filter_skills_used(skills: list[str], pack=None) -> list[str]:
    """Deduplicate reported skills, preserving order.

    ``pack`` is accepted for backwards compatibility only and ignored: the
    bridge no longer gates skills through an in-tree pack, so whatever the
    provider reports is kept.
    """
    kept: list[str] = []
    seen: set[str] = set()
    for skill in skills:
        name = str(skill or "").strip()
        if name and name not in seen:
            seen.add(name)
            kept.append(name)
    return kept


def skills_footer(skills: list[str]) -> str:
    """Report which skills the agent loaded (report-only, never gates status)."""
    used = filter_skills_used(skills)[:12]
    if not used:
        return "\n\n*Skills used: none*"
    return "\n\n*Skills used: " + ", ".join(used) + "*"


def _is_ignorable_status_trailer(line: str) -> bool:
    """Blank lines and stray markdown fences may follow the status line."""
    return not line.strip() or bool(_FENCE_LINE_RE.match(line))


def _strip_status_body(lines: list[str]) -> str:
    """Join body lines, dropping a dangling fence opened only to wrap the status."""
    body_lines = list(lines)
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()
    fence_count = sum(1 for line in body_lines if _FENCE_LINE_RE.match(line))
    if fence_count % 2 == 1 and body_lines and _FENCE_LINE_RE.match(body_lines[-1]):
        body_lines.pop()
        while body_lines and not body_lines[-1].strip():
            body_lines.pop()
    return "\n".join(body_lines).rstrip()


def parse_status_detail(text: str) -> StatusParse:
    """Locate the last ``STATUS:`` line and report quality explicitly.

    Tolerates markdown wrappers (bold, quotes, backticks, blockquotes) around
    the line/token and trailing fences, but requires the status token to be one
    of ``DONE`` / ``NEEDS_INPUT`` / ``BLOCKED``. ``BLOCKED`` maps to
    ``NEEDS_INPUT`` while ``raw_status`` preserves the original token.
    """
    lines = text.splitlines()
    idx = next(
        (i for i in range(len(lines) - 1, -1, -1) if _STATUS_PREFIX_RE.match(lines[i])),
        None,
    )
    if idx is None:
        return StatusParse(text, "NEEDS_INPUT", StatusQuality.MISSING)

    match = _STATUS_LINE_RE.match(lines[idx])
    trailing_ok = all(_is_ignorable_status_trailer(line) for line in lines[idx + 1 :])
    body = _strip_status_body(lines[:idx])
    if match is None or not trailing_ok:
        return StatusParse(body, "NEEDS_INPUT", StatusQuality.MALFORMED)

    raw = match.group("token").upper()
    mapped = _STATUS_TOKEN_MAP.get(raw)
    if mapped is None:
        return StatusParse(body, "NEEDS_INPUT", StatusQuality.MALFORMED, raw)
    return StatusParse(body, mapped, StatusQuality.OK, raw)


def parse_status(text: str) -> tuple[str, str, StatusQuality]:
    """Return ``(body, status, quality)`` for the last status line."""
    parsed = parse_status_detail(text)
    return parsed.body, parsed.status, parsed.quality


def split_status(text: str) -> tuple[str, str]:
    """Strip the trailing status line (backwards-compatible wrapper).

    Missing or malformed statuses still report ``NEEDS_INPUT`` here so
    historical callers keep working; new code should use
    :func:`parse_status` / :func:`parse_status_detail` to see the quality and
    let :mod:`belphegor.routing` make the routing decision.
    """
    parsed = parse_status_detail(text)
    return parsed.body, parsed.status


def extract_checklists(text: str) -> tuple[str, list[tuple[str, list[tuple[str, bool]]]]]:
    """Extract `CHECKLIST: <name>` blocks with `- [x]` / `- [ ]` items from an agent reply.

    Returns `(cleaned_text, [(list_name, [(item_text, is_completed), ...]), ...])`.
    """
    lines = text.splitlines()
    kept: list[str] = []
    checklists: list[tuple[str, list[tuple[str, bool]]]] = []
    i = 0
    while i < len(lines):
        hm = _CHECKLIST_HEAD_RE.match(lines[i])
        if hm:
            name = hm.group(1).strip()
            items: list[tuple[str, bool]] = []
            j = i + 1
            while j < len(lines):
                im = _CHECKLIST_ITEM_RE.match(lines[j])
                if im:
                    items.append((im.group(2).strip(), im.group(1).lower() == "x"))
                    j += 1
                elif not lines[j].strip() and j + 1 < len(lines) and _CHECKLIST_ITEM_RE.match(lines[j + 1]):
                    j += 1
                else:
                    break
            checklists.append((name, items))
            i = j
            continue
        kept.append(lines[i])
        i += 1
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return cleaned, checklists


def _is_reserved_checklist(name: str) -> bool:
    """True for bridge-reserved lists, which must stay append-only.

    ``Subagents & Tasks`` carries live subagent tracking; ``Follow-ups`` is the
    human-only checklist (merge, deploy, restart, configure secrets).
    """
    return name.strip().lower() in _RESERVED_CHECKLIST_NAMES_LOWER


def first_paragraph(md_text: str) -> str:
    text = re.sub(r"[`*_#>]", "", md_text).strip()
    return text.split("\n\n")[0][:400]


_PR_LINK_COMMENT_RE = re.compile(
    r"\s*(?:🔗\s*)?pull request:\s*(?P<url>\S+)\s*",
    re.I,
)


def _is_pr_link_comment(comment: Comment) -> bool:
    """True only for the bridge's exact ``🔗 Pull request: <url>`` announcement.

    Some board providers prefix bot comments with a ``**<marker>**`` line, so
    strip at most one such marker line before matching the announcement itself.
    """
    body = getattr(comment, "body_raw", "") or getattr(comment, "body_text", "") or ""
    body = re.sub(r"^\s*\*\*[^*\n]{1,80}\*\*\s*\n+", "", body, count=1)
    m = _PR_LINK_COMMENT_RE.fullmatch(body)
    return bool(m and PR_URL_RE.fullmatch(m.group("url")))


def link_still_open(
    comments: list[Comment], comment_id: str, *, allow_pr_links: bool = True
) -> bool:
    """Return whether a signed link still points at an unanswered comment.

    ``announce_pr_links()`` posts PR-link comments after a report/request, so
    the target stays answerable when it is the newest comment or every newer
    comment is just one of those announcements. Any other newer comment (a
    newer report, the user's answer, an agent status) closes it.
    """
    if not comments:
        return False
    if not comment_id:
        return True
    idx = next((i for i, c in enumerate(comments) if c.id == comment_id), None)
    if idx is None:
        return False
    if not allow_pr_links:
        return idx == len(comments) - 1
    return all(_is_pr_link_comment(c) for c in comments[idx + 1 :])


def _report_still_open(comments: list[Comment], comment_id: str) -> bool:
    """Return whether a report link still points at an unanswered report."""
    return link_still_open(comments, comment_id)
