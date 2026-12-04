"""Board page: native React kanban board (built from ``frontend/``).

The page body is a mount point only; the prebuilt React bundle in
``console/static/kanban`` renders the board, drawer, activity tree and
transcript against the ``/api/kanban/*`` endpoints. Existing console pages stay
vanilla; this is the only React page.

Rebuild the bundle with ``cd frontend && npm ci && npm run build``.
"""

from pathlib import Path

TITLE = "Board"
NAV = "kanban"

_STATIC_KANBAN = Path(__file__).resolve().parent.parent / "static" / "kanban"
_CSS_HREF = "/static/kanban/assets/app.css"

# Only link the stylesheet once a build exists; the page still renders (with a
# plain fallback) before the first ``npm run build``.
_CSS_LINK = (
    f'  <link rel="stylesheet" href="{_CSS_HREF}">\n'
    if (_STATIC_KANBAN / "assets" / "app.css").is_file()
    else ""
)

BODY = f"""{_CSS_LINK}  <div class="kb-board-shell">
    <div id="board-root">
      <div class="kb-boot">Loading board…</div>
    </div>
  </div>
"""

SCRIPTS = ("/static/pages/kanban.js",)
