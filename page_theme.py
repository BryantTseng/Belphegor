"""Shared theme tokens and font faces for the standalone pages.

``THEME_TOKENS`` mirrors the Material 3 (``--md-*`` "Urban slate") ``:root``
block in ``console/static/console.css``, in the same key order, so standalone
pages (the report page and the signed access/setup pages) render with the same
look as the console without linking the console stylesheet. Linking it would
pull in global element selectors (``body``, ``button``, ``input``, ...) and
collide with each standalone page's own layout.

Standalone pages are not covered by the console stylesheet, so they must also
emit ``FONT_FACE_CSS`` to get the self-hosted Noto Sans faces. The integrator
copies the woff2 files to ``console/static/fonts/``.

Importing this module has no side effects (no filesystem access, no HTML).
"""

from __future__ import annotations

# Ordered exactly like the ``:root`` block in ``console/static/console.css``:
# legacy aliases first, then the Material 3 color roles.
THEME_TOKENS: dict[str, str] = {
    "bg": "var(--md-surface)",
    "card": "var(--md-surface-container-low)",
    "border": "var(--md-outline-variant)",
    "text": "var(--md-on-surface)",
    "muted": "var(--md-on-surface-variant)",
    "accent": "var(--md-primary)",
    "green": "#3fb950",
    "yellow": "#d29922",
    "red": "#f85149",
    "danger": "#f87171",
    "input": "var(--md-surface-container-high)",
    "mono": "ui-monospace, SFMono-Regular, Menlo, monospace",
    "hover": "color-mix(in srgb, var(--md-primary) 8%, transparent)",
    "md-primary": "#a9bbd6",
    "md-on-primary": "#17273b",
    "md-primary-container": "#3a4c66",
    "md-on-primary-container": "#d6e3ff",
    "md-secondary": "#d8c3b5",
    "md-on-secondary": "#3c2e26",
    "md-secondary-container": "#54443b",
    "md-on-secondary-container": "#f4ded1",
    "md-tertiary": "#c3c7d1",
    "md-on-tertiary": "#2c3038",
    "md-tertiary-container": "#444851",
    "md-on-tertiary-container": "#e0e2ec",
    "md-error": "#ffb4ab",
    "md-on-error": "#690005",
    "md-error-container": "#93000a",
    "md-on-error-container": "#ffdad6",
    "md-surface": "#161211",
    "md-surface-dim": "#100d0c",
    "md-surface-container-lowest": "#0e0b0a",
    "md-surface-container-low": "#1d1817",
    "md-surface-container": "#221d1c",
    "md-surface-container-high": "#2d2725",
    "md-surface-container-highest": "#38312f",
    "md-on-surface": "#e9e6e7",
    "md-on-surface-variant": "#cac4c0",
    "md-outline": "#948a85",
    "md-outline-variant": "#4c4542",
    "md-inverse-surface": "#e9e6e7",
    "md-inverse-on-surface": "#322d2b",
    "md-inverse-primary": "#4f607c",
    "md-scrim": "#000000",
    "md-shadow": "#000000",
}

BODY_FONT = '"Noto Sans", "Segoe UI", system-ui, -apple-system, sans-serif'

PRIMARY_BG = "#a9bbd6"
PRIMARY_BORDER = "#a9bbd6"
CONTROL_BG = "#2d2725"

# Self-hosted Noto Sans (variable 100-900), split by unicode range exactly like
# ``frontend/src/styles/material3.css`` so latin-ext glyphs load only when
# needed. The woff2 files live in ``console/static/fonts/``.
FONT_FACE_CSS = """@font-face {
  font-family: "Noto Sans";
  font-style: normal;
  font-weight: 100 900;
  font-display: swap;
  src: url("/static/fonts/NotoSans-latin.woff2") format("woff2");
  unicode-range: U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC,
    U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215,
    U+FEFF, U+FFFD;
}
@font-face {
  font-family: "Noto Sans";
  font-style: normal;
  font-weight: 100 900;
  font-display: swap;
  src: url("/static/fonts/NotoSans-latin-ext.woff2") format("woff2");
  unicode-range: U+0100-02BA, U+02BD-02C5, U+02C7-02CC, U+02CE-02D7, U+02DD-02FF, U+0304,
    U+0308, U+0329, U+1D00-1DBF, U+1E00-1E9F, U+1EF2-1EFF, U+2020, U+20A0-20AB,
    U+20AD-20C4, U+2113, U+2C60-2C7F, U+A720-A7FF;
}"""


def font_face_css() -> str:
    """Return the two Noto Sans ``@font-face`` blocks (no surrounding style tag)."""

    return FONT_FACE_CSS


def theme_css(*, indent: str = "", separator: str = "\n") -> str:
    """Render the shared tokens as CSS custom-property declarations.

    Each declaration is emitted as ``--name: value;`` prefixed with ``indent`` and
    joined with ``separator``. Callers can build a multi-line ``:root`` block
    (the default) or a compact one-line block by passing a space separator.
    """

    return separator.join(
        f"{indent}--{name}: {value};" for name, value in THEME_TOKENS.items()
    )
