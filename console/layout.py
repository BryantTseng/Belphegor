"""Shared HTML document shell for the Belphegor console."""

from __future__ import annotations

from version import VERSION as APP_VERSION

# (nav key, href, label) - order defines the rendered navigation.
NAV_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("overview", "/", "Overview"),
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
<title>Belphegor Console · {title}</title>
<link rel="stylesheet" href="/static/console.css">
</head>
<body data-page="{active}">
<div class="wrap">
  <header>
    <div class="header-main">
      <h1>Belphegor Console <span id="version-pill" class="pill" title="Belphegor version">v{APP_VERSION}</span> <span id="status-pill" class="pill ok">Online</span></h1>
      <div class="hint" id="subtitle">Loading status...</div>
      <nav class="nav">{_nav_html(active)}</nav>
    </div>
    <div class="actions">
      <a id="planka-link" href="/kanban" target="_blank" rel="noopener"><button type="button">Open Board</button></a>
      <button type="button" onclick="Console.refreshAll(true)">Refresh</button>
      <button type="button" class="primary" onclick="Console.serviceAction('restart')">Restart Bridge</button>
      <button type="button" class="danger" onclick="Console.serviceAction('stop')">Stop Bridge</button>
    </div>
  </header>
  <main>
{body}
  </main>
</div>
<script src="/static/common.js" defer></script>
{scripts_html}</body>
</html>
"""
