"use strict";

/* Logs: recent session log list + tail viewer. */
let selectedSession = null;

async function loadLogs() {
  try {
    const data = await Console.fetchJSON("/api/logs");
    renderLogList(data.recent_logs || []);
  } catch (e) {
    const el = document.getElementById("log-list");
    if (el) el.innerHTML = `<div class="log-item">Failed to load logs: ${Console.escapeHtml(e.message)}</div>`;
  }
}

function renderLogList(logs) {
  const listEl = document.getElementById("log-list");
  listEl.innerHTML = logs.map(l => {
    const dt = new Date(l.mtime * 1000).toLocaleString();
    const kb = (l.size_bytes / 1024).toFixed(1);
    const cls = selectedSession === l.session_id ? "log-item active" : "log-item";
    return `<div class="${cls}" data-sid="${Console.escapeHtml(l.session_id)}">
      <div>${Console.escapeHtml(l.session_id)}</div>
      <div class="log-meta">${dt} · ${kb} KB</div>
    </div>`;
  }).join("") || '<div class="log-item">No session logs found</div>';
  listEl.querySelectorAll("[data-sid]").forEach(el => {
    el.addEventListener("click", function () { selectLog(el.dataset.sid); });
  });
}

async function selectLog(sid) {
  selectedSession = sid;
  await reloadSelectedLog();
  await loadLogs();
}

async function reloadSelectedLog() {
  if (!selectedSession) return;
  document.getElementById("log-title").textContent = "Session: " + selectedSession;
  try {
    const data = await Console.fetchJSON(`/api/logs?id=${encodeURIComponent(selectedSession)}&tail=200`);
    document.getElementById("log-content").textContent = (data.lines || []).join("\n") || "(empty log)";
  } catch (e) {
    document.getElementById("log-content").textContent = "Error: " + e.message;
  }
}

document.addEventListener("DOMContentLoaded", loadLogs);
Console.setPageRefresh(loadLogs);
