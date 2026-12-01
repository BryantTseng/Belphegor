"""Logs page: recent session logs and tail viewer."""

TITLE = "Logs"
NAV = "logs"

BODY = """  <div class="card">
    <h2>Recent Session Logs</h2>
    <div class="logs-layout">
      <div class="log-list" id="log-list"></div>
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <span class="hint" id="log-title">Select a session log to inspect</span>
          <button type="button" onclick="reloadSelectedLog()">Reload Tail</button>
        </div>
        <pre id="log-content">(no log selected)</pre>
      </div>
    </div>
  </div>
"""

SCRIPTS = ("/static/pages/logs.js",)
