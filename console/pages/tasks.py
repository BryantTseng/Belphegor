"""Tasks page: task directory sizes and deletion."""

TITLE = "Tasks"
NAV = "tasks"

BODY = """  <div class="card">
    <h2>Task Directories <span class="pill" id="tasks-total">-</span></h2>
    <div class="hint" id="tasks-root" style="margin-bottom:10px;">Loading tasks root...</div>
    <div style="overflow-x:auto;">
      <table class="board-table">
        <thead>
          <tr><th>Directory</th><th>Size</th><th>Modified</th><th>Actions</th></tr>
        </thead>
        <tbody id="tasks-body">
          <tr><td colspan="4" class="hint">Loading task directories...</td></tr>
        </tbody>
      </table>
    </div>
    <div class="row-actions">
      <button type="button" class="danger" onclick="deleteAllTasks()">Delete All Task Directories</button>
      <span class="hint">Deletion is permanent and cannot be undone. Directories owned by an active run are protected.</span>
    </div>
  </div>
"""

SCRIPTS = ("/static/pages/tasks.js",)
