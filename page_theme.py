"""Shared theme tokens and font faces for the standalone pages.

``THEME_SCHEMES`` mirrors the Material 3 (``--md-*`` "Autumn luxe") ``:root``
blocks in ``console/static/console.css``, in the same key order, so standalone
pages (the report page and the signed access/setup pages) render with the same
look as the console without linking the console stylesheet. Linking it would
pull in global element selectors (``body``, ``button``, ``input``, ...) and
collide with each standalone page's own layout.

Both the light and dark schemes are emitted: ``:root`` carries the light scheme,
``:root[data-theme="dark"]`` the dark one, plus a no-JS
``prefers-color-scheme`` fallback. The console's ``/static/theme.js`` flips the
``data-theme`` attribute before paint, so the standalone pages follow the same
stored/OS-driven preference.

Standalone pages are not covered by the console stylesheet, so they must also
emit ``FONT_FACE_CSS`` to get the self-hosted Noto Sans faces. The integrator
copies the woff2 files to ``console/static/fonts/``.

Importing this module has no side effects (no filesystem access, no HTML).
"""

from __future__ import annotations

# Ordered exactly like the ``:root`` blocks in ``console/static/console.css``:
# legacy aliases first, then the Material 3 color roles.
THEME_SCHEMES: dict[str, dict[str, str]] = {
    "light": {
        "bg": "var(--md-surface)",
        "card": "var(--md-surface-container-low)",
        "border": "var(--md-outline-variant)",
        "text": "var(--md-on-surface)",
        "muted": "var(--md-on-surface-variant)",
        "accent": "var(--md-primary)",
        "green": "#17662F",
        "yellow": "#7A4F00",
        "red": "#B3261E",
        "danger": "#B3261E",
        "input": "var(--md-surface-container-high)",
        "mono": "ui-monospace, SFMono-Regular, Menlo, monospace",
        "hover": "color-mix(in srgb, var(--md-primary) 8%, transparent)",
        "md-primary": "#8A5A22",
        "md-on-primary": "#FFF7EC",
        "md-primary-container": "#F0DCBE",
        "md-on-primary-container": "#2E2214",
        "md-secondary": "#7F7265",
        "md-on-secondary": "#FFF7EC",
        "md-secondary-container": "#E5DED4",
        "md-on-secondary-container": "#322D27",
        "md-tertiary": "#BF8440",
        "md-on-tertiary": "#241F19",
        "md-tertiary-container": "#F3D9B7",
        "md-on-tertiary-container": "#322D27",
        "md-error": "#B3261E",
        "md-on-error": "#FFFFFF",
        "md-error-container": "#F9DEDC",
        "md-on-error-container": "#410E0B",
        "md-surface": "#E2E1EB",
        "md-surface-dim": "#D5D4DF",
        "md-surface-container-lowest": "#F5F4F8",
        "md-surface-container-low": "#EBEAF1",
        "md-surface-container": "#E2E1EB",
        "md-surface-container-high": "#D8D7E2",
        "md-surface-container-highest": "#CECDD8",
        "md-on-surface": "#322D27",
        "md-on-surface-variant": "#5E564C",
        "md-outline": "#7F7265",
        "md-outline-variant": "#B4B3BF",
        "md-inverse-surface": "#322D27",
        "md-inverse-on-surface": "#E2E1EB",
        "md-inverse-primary": "#BF8440",
        "md-scrim": "#000000",
        "md-shadow": "#000000",
    },
    "dark": {
        "bg": "var(--md-surface)",
        "card": "var(--md-surface-container-low)",
        "border": "var(--md-outline-variant)",
        "text": "var(--md-on-surface)",
        "muted": "var(--md-on-surface-variant)",
        "accent": "var(--md-primary)",
        "green": "#3FB950",
        "yellow": "#D29922",
        "red": "#FF7B72",
        "danger": "#FFB4AB",
        "input": "var(--md-surface-container-high)",
        "mono": "ui-monospace, SFMono-Regular, Menlo, monospace",
        "hover": "color-mix(in srgb, var(--md-primary) 8%, transparent)",
        "md-primary": "#BF8440",
        "md-on-primary": "#241F19",
        "md-primary-container": "#5A3D17",
        "md-on-primary-container": "#F3D9B7",
        "md-secondary": "#AAAAAE",
        "md-on-secondary": "#241F19",
        "md-secondary-container": "#4A4540",
        "md-on-secondary-container": "#E2E1EB",
        "md-tertiary": "#E2E1EB",
        "md-on-tertiary": "#322D27",
        "md-tertiary-container": "#4A4540",
        "md-on-tertiary-container": "#E2E1EB",
        "md-error": "#FFB4AB",
        "md-on-error": "#690005",
        "md-error-container": "#93000A",
        "md-on-error-container": "#FFDAD6",
        "md-surface": "#241F1B",
        "md-surface-dim": "#1C1814",
        "md-surface-container-lowest": "#17130F",
        "md-surface-container-low": "#322D27",
        "md-surface-container": "#3A342D",
        "md-surface-container-high": "#443D35",
        "md-surface-container-highest": "#4F473E",
        "md-on-surface": "#E2E1EB",
        "md-on-surface-variant": "#AAAAAE",
        "md-outline": "#7F7265",
        "md-outline-variant": "#4F473E",
        "md-inverse-surface": "#E2E1EB",
        "md-inverse-on-surface": "#322D27",
        "md-inverse-primary": "#8A5A22",
        "md-scrim": "#000000",
        "md-shadow": "#000000",
    },
}

# Backwards-compatible alias for the default scheme.
THEME_TOKENS: dict[str, str] = THEME_SCHEMES["light"]

# Browser chrome / PWA address-bar color per scheme.
THEME_COLOR: dict[str, str] = {"light": "#E2E1EB", "dark": "#241F1B"}

BODY_FONT = '"Noto Sans", "Segoe UI", system-ui, -apple-system, sans-serif'

# Shared control colors as scheme-aware custom properties (kept for callers that
# still import them; new markup should use the ``var(--...)`` tokens directly).
PRIMARY_BG = "var(--md-primary)"
PRIMARY_BORDER = "var(--md-primary)"
CONTROL_BG = "var(--md-surface-container-high)"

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


def theme_css(
    scheme: str = "light", *, indent: str = "", separator: str = "\n"
) -> str:
    """Render one scheme's tokens as CSS custom-property declarations.

    Each declaration is emitted as ``--name: value;`` prefixed with ``indent`` and
    joined with ``separator``. Callers can build a multi-line block (the default)
    or a compact one-line block by passing a space separator. ``indent`` keeps
    its historical empty default; block emitters (``theme_css_all``) pass it
    explicitly.
    """

    return separator.join(
        f"{indent}--{name}: {value};"
        for name, value in THEME_SCHEMES[scheme].items()
    )


def theme_css_all(*, indent: str = "  ") -> str:
    """Render both schemes plus a no-JS ``prefers-color-scheme`` fallback.

    ``:root`` carries the light scheme, ``:root[data-theme="dark"]`` the dark
    one, and the media query covers browsers that never load ``theme.js`` (or
    whose user has not picked a scheme yet).
    """

    inner = indent + indent
    return "\n".join(
        (
            ":root {",
            f"{indent}color-scheme: light;",
            theme_css("light", indent=indent),
            "}",
            ':root[data-theme="dark"] {',
            f"{indent}color-scheme: dark;",
            theme_css("dark", indent=indent),
            "}",
            "@media (prefers-color-scheme: dark) {",
            "  :root:not([data-theme]) {",
            f"{inner}color-scheme: dark;",
            theme_css("dark", indent=inner),
            "  }",
            "}",
        )
    )
