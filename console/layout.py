"""Shared HTML document shell for the Belphegor console."""

from __future__ import annotations

from version import VERSION as APP_VERSION

# (nav key, href, label) - order defines the rendered navigation.
NAV_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("kanban", "/kanban", "Board"),
    ("boards", "/boards", "Workspaces"),
    ("tools", "/tools", "Tools"),
    ("tasks", "/tasks", "Tasks"),
    ("settings", "/settings", "Settings"),
    ("prompts", "/prompts", "Prompts"),
    ("logs", "/logs", "Logs"),
)


def _nav_html(active: str) -> str:
    links = []
    for key, href, label in NAV_ITEMS:
        cls = ' class="active"' if key == active else ""
        links.append(f'<a href="{href}"{cls}>{label}</a>')
    return "".join(links)


def page(*, title: str, active: str, body: str, scripts: tuple[str, ...]) -> str:
    """Return a full console HTML document for one page.

    ``body`` is the page-specific markup; ``scripts`` are extra static script
    paths loaded (classic, deferred) after the shared ``/static/common.js``.
    """
    scripts_html = "".join(f'<script src="{src}" defer></script>\n' for src in scripts)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#E2E1EB">
<title>Belphegor Console · {title}</title>
<script src="/static/theme.js"></script>
<link rel="stylesheet" href="/static/console.css">
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/static/favicon.ico" sizes="any">
<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
<link rel="manifest" href="/static/site.webmanifest">
</head>
<body data-page="{active}">
<div class="wrap">
  <header>
    <div class="header-main">
      <h1>Belphegor Console <span id="version-pill" class="pill" title="Belphegor version">v{APP_VERSION}</span> <span id="status-pill" class="pill ok">Online</span></h1>
      <div class="hint" id="subtitle">Loading status...</div>
      <nav class="nav">{_nav_html(active)}</nav>
    </div>
    <button id="theme-toggle" class="theme-toggle" type="button" aria-label="Switch to dark theme" aria-pressed="false" title="Switch color theme">
      <svg class="icon-sun" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true" focusable="false">
        <circle cx="12" cy="12" r="4.2"></circle>
        <path d="M12 2.4v2.2M12 19.4v2.2M2.4 12h2.2M19.4 12h2.2M5.2 5.2l1.6 1.6M17.2 17.2l1.6 1.6M18.8 5.2l-1.6 1.6M6.8 17.2l-1.6 1.6"></path>
      </svg>
      <svg class="icon-moon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">
        <path d="M20.4 14.2A8.6 8.6 0 0 1 9.8 3.6a8.6 8.6 0 1 0 10.6 10.6z"></path>
      </svg>
    </button>
  </header>
  <main>
{body}
  </main>
</div>
<script src="/static/common.js" defer></script>
{scripts_html}</body>
</html>
"""
