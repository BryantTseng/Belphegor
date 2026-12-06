"""Multi-page web console for Belphegor.

This package replaces the former single embedded ``DASHBOARD_HTML`` string with a
small multi-page site that shares one navigation shell, one stylesheet and one
common script. It is intentionally stdlib-only with no build step: pages are
plain f-strings and static assets are served straight from ``console/static``.

Importing this package is side-effect free apart from building the page string
for the back-compat ``DASHBOARD_HTML`` symbol.
"""

from __future__ import annotations

from . import layout
from .pages import boards, kanban, logs, prompts, settings, tasks, tools

# Registry of page name -> page module. Each module exposes TITLE, NAV, BODY and
# SCRIPTS (see console/layout.py).
PAGES = {
    "kanban": kanban,
    "boards": boards,
    "tools": tools,
    "tasks": tasks,
    "settings": settings,
    "prompts": prompts,
    "logs": logs,
}


def render(name: str) -> str:
    """Render a console page by name into a full HTML document."""
    try:
        page = PAGES[name]
    except KeyError:
        raise ValueError(f"Unknown console page: {name!r}") from None
    return layout.page(
        title=page.TITLE,
        active=page.NAV,
        body=page.BODY,
        scripts=page.SCRIPTS,
    )


# Back-compat: the old single-page dashboard symbol is now an alias for the Board
# page, which is the app entry point.
DASHBOARD_HTML = render("kanban")
