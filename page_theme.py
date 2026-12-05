"""Shared theme tokens for standalone pages.

The values here mirror the ``:root`` palette in ``console/static/console.css`` so
standalone pages (the report page and the signed access/setup pages) render with
the same look as the console without linking the console stylesheet. Linking it
would pull in global element selectors (``body``, ``button``, ``input``, ...) and
collide with each standalone page's own layout.
"""

from __future__ import annotations

THEME_TOKENS: dict[str, str] = {
    "bg": "#0d1117",
    "card": "#161b22",
    "border": "#30363d",
    "text": "#e6edf3",
    "muted": "#8b949e",
    "accent": "#58a6ff",
    "green": "#3fb950",
    "yellow": "#d29922",
    "red": "#f85149",
    "danger": "#f87171",
    "input": "#0b0f14",
    "mono": "ui-monospace, SFMono-Regular, Menlo, monospace",
    "hover": "#1f2937",
}

BODY_FONT = '-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif'

PRIMARY_BG = "#1f6feb"
PRIMARY_BORDER = "#388bfd"
CONTROL_BG = "#21262d"


def theme_css(*, indent: str = "", separator: str = "\n") -> str:
    """Render the shared tokens as CSS custom-property declarations.

    Each declaration is emitted as ``--name: value;`` prefixed with ``indent`` and
    joined with ``separator``. Callers can build a multi-line ``:root`` block
    (the default) or a compact one-line block by passing a space separator.
    """

    return separator.join(
        f"{indent}--{name}: {value};" for name, value in THEME_TOKENS.items()
    )
