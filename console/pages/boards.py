"""Boards page: board/workspace mapping and board creation."""

TITLE = "Boards"
NAV = "boards"

BODY = """  <div class="card">
    <h2>Boards &amp; Workspaces</h2>
    <div class="hint mb-10" id="boards-hint">
      Boards matching a repo directory name run in isolated git worktrees; other boards (e.g. General) run standalone scratch tasks.
    </div>
    <div class="table-wrap">
      <table class="board-table">
        <thead>
          <tr><th>Board</th><th>Mode</th><th>Target Directory</th><th>Columns</th><th>Cards</th></tr>
        </thead>
        <tbody id="boards-body">
          <tr><td colspan="5" class="hint">Loading boards...</td></tr>
        </tbody>
      </table>
    </div>
    <div class="hint" id="unlinked-repos" style="margin-top:10px;"></div>

    <h3 style="margin-top:18px;">New Board</h3>
    <div class="hint" style="margin-bottom:8px;">
      A repo board creates a git repo named after the board in the repos root (or clones the URL) and runs tasks in isolated worktrees; a scratch board only adds the board and runs tasks directly in the tasks root.
    </div>
    <div class="board-create">
      <select id="new-board-mode">
        <option value="worktree">Repo — isolated git worktrees</option>
        <option value="scratch">General scratch (no repo)</option>
      </select>
      <input id="new-board-name" placeholder="board-name" pattern="[a-z0-9][a-z0-9._-]*" autocomplete="off">
      <input id="new-board-url" placeholder="Git remote URL (optional)" autocomplete="off">
      <button type="button" class="primary" onclick="createBoard()">Create Board</button>
    </div>
    <div class="hint" id="new-board-status" style="margin-top:8px;"></div>
  </div>
"""

SCRIPTS = ("/static/pages/boards.js",)
