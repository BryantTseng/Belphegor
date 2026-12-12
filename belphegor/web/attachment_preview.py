"""Self-contained preview pages for attachments the browser will not render.

The native board serves attachments from ``/api/kanban/attachment``. Raster
images, PDFs and plain text are sent inline with their real MIME type, and
active content (HTML/SVG) is sent inline under a sandbox CSP. Everything else
lands here: text-ish files (JSON, CSV, XML, source code, ...) get a read-only
preview, and binaries get a short "no inline preview" page with a download
button.

This module is deliberately dependency-free (stdlib plus ``page_theme``) so the
HTTP layer can import it without pulling in the rest of ``belphegor``. It emits
static HTML only: no scripts, no external resources beyond the shared fonts, and
every user-controlled value is escaped.
"""

from __future__ import annotations

import html

from page_theme import BODY_FONT, FONT_FACE_CSS, THEME_COLOR, theme_css_all

# Text-ish MIME types that browsers download instead of rendering. ``text/plain``
# is served inline directly and active content (HTML/SVG) is served inline under
# a sandbox CSP, so neither appears here. Any other ``text/*`` type also gets a
# preview page; see :func:`is_text_preview_type`.
TEXT_PREVIEW_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/x-javascript",
        "application/x-yaml",
        "application/yaml",
        "text/csv",
        "text/tab-separated-values",
        "text/markdown",
    }
)

# Character cap for a text preview. Big enough for real logs/CSV exports, small
# enough that the generated page stays cheap to build and render.
MAX_PREVIEW_CHARS = 200_000


def is_text_preview_type(mime: str) -> bool:
    """Return True when *mime* should get a ``<pre>``-based preview page."""

    base = str(mime or "").lower().split(";")[0].strip()
    if not base or base == "text/plain":
        # Plain text is served inline by the browser; nothing to wrap.
        return False
    return base in TEXT_PREVIEW_TYPES or base.startswith("text/")


def preview_text(data: bytes, max_chars: int = MAX_PREVIEW_CHARS) -> tuple[str, bool]:
    """Decode attachment bytes for display, returning ``(text, truncated)``.

    Invalid UTF-8 becomes U+FFFD instead of raising, so any byte sequence can be
    previewed. The text is capped at *max_chars* characters (not bytes).
    """

    if isinstance(data, str):
        text = data
    else:
        text = (data or b"").decode("utf-8", errors="replace")
    try:
        limit = max(0, int(max_chars))
    except (TypeError, ValueError):
        limit = MAX_PREVIEW_CHARS
    if len(text) > limit:
        return text[:limit], True
    return text, False


def human_size(size_bytes: int) -> str:
    """Format a byte count as a short human-readable string (e.g. ``1.4 MB``)."""

    try:
        value = max(0, int(size_bytes))
    except (TypeError, ValueError):
        value = 0
    if value < 1024:
        return f"{value} B"
    amount = value / 1024
    for unit in ("KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{value} B"  # unreachable; keeps type checkers happy


def _page_css() -> str:
    """Inline stylesheet built from the shared console theme tokens."""

    return (
        FONT_FACE_CSS
        + theme_css_all(indent="  ")
        + f"body{{margin:0;font:16px/1.5 {BODY_FONT};background:var(--bg);color:var(--text)}}"
        ".wrap{max-width:960px;margin:0 auto;padding:24px}"
        "header{display:flex;flex-wrap:wrap;gap:1rem;justify-content:space-between;"
        "align-items:flex-start;background:var(--card);border:1px solid var(--border);"
        "border-radius:12px;padding:16px 20px;margin-bottom:16px}"
        "h1{margin:0;font-size:1.15rem;line-height:1.35;word-break:break-word}"
        ".meta{display:flex;flex-wrap:wrap;gap:.4rem;margin-top:.55rem}"
        ".pill{background:var(--input);border:1px solid var(--border);border-radius:999px;"
        "padding:2px 9px;font-size:.72rem;color:var(--muted);font-family:var(--mono)}"
        ".download{display:inline-block;white-space:nowrap;text-decoration:none;"
        "font-size:.88rem;font-weight:500;padding:8px 14px;border:1px solid var(--md-primary);"
        "border-radius:8px;background:var(--md-primary);color:var(--md-on-primary)}"
        ".download:hover{filter:brightness(1.08)}"
        ".download:focus-visible,a:focus-visible{outline:2px solid var(--accent);outline-offset:1px}"
        ".note{color:var(--muted);font-size:.85rem;margin:0 0 12px}"
        "pre{margin:0;padding:14px;background:var(--input);border:1px solid var(--border);"
        "border-radius:10px;overflow:auto;font-family:var(--mono);font-size:.82rem;"
        "line-height:1.45;white-space:pre-wrap;word-break:break-word}"
    )


def render_preview_page(
    *,
    name: str,
    mime: str,
    size_bytes: int,
    download_url: str,
    text: str | None = None,
    truncated: bool = False,
) -> str:
    """Render the standalone preview page for one attachment.

    ``text`` is None for binaries (no inline preview) and a decoded string for
    text-ish types. ``download_url`` must already point at the forced-download
    variant of the attachment endpoint.
    """

    display_name = str(name or "attachment")
    display_mime = str(mime or "application/octet-stream")
    href = str(download_url or "")

    if text is None:
        body_html = (
            '<p class="note">No inline preview is available for this file type. '
            "Download it to open it with a local application.</p>"
        )
    else:
        truncated_html = (
            '<p class="note">Preview truncated — download the file to see all of it.</p>'
            if truncated
            else ""
        )
        body_html = f"{truncated_html}<pre>{html.escape(text)}</pre>"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(display_name)}</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/static/favicon.ico" sizes="any">
<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
<link rel="manifest" href="/static/site.webmanifest">
<meta name="theme-color" content="{THEME_COLOR['light']}">
<style>
{_page_css()}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>{html.escape(display_name)}</h1>
      <div class="meta">
        <span class="pill">{html.escape(display_mime)}</span>
        <span class="pill">{html.escape(human_size(size_bytes))}</span>
      </div>
    </div>
    <a class="download" href="{html.escape(href, quote=True)}">Download</a>
  </header>
  {body_html}
</div>
</body>
</html>
"""
