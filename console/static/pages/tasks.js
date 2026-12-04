"use strict";

/* Tasks: task directory sizes + deletion. */
let currentTaskDirs = [];

async function loadTasks(force) {
  await Console.loadTable({
    url: force ? "/api/tasks?force=1" : "/api/tasks",
    tbody: "tasks-body",
    colspan: 4,
    errorLabel: "Failed to load tasks",
    render: renderTasks,
  });
}

function renderTasks(to) {
  document.getElementById("tasks-total").textContent = Console.fmtBytes(to.total_bytes || 0);
  document.getElementById("tasks-root").innerHTML =
    `Root: <code>${Console.escapeHtml(to.root || "")}</code> · ${to.count || 0} dir(s)`;
  const body = document.getElementById("tasks-body");
  const taskDirs = to.dirs || [];
  currentTaskDirs = taskDirs;
  if (!to.exists) {
    body.innerHTML = `<tr><td colspan="4" class="col-warn">Tasks root not found: ${Console.escapeHtml(to.root || "")}</td></tr>`;
  } else if (!taskDirs.length) {
    body.innerHTML = '<tr><td colspan="4" class="hint">No task directories</td></tr>';
  } else {
    body.innerHTML = taskDirs.map((d, idx) => {
      const dt = Console.fmtTime(d.mtime);
      return `<tr>
        <td><code>${Console.escapeHtml(d.name)}</code></td>
        <td>${Console.fmtBytes(d.size_bytes)}</td>
        <td>${dt}</td>
        <td><button type="button" class="danger mini" onclick="deleteTaskByIndex(${idx})">Delete</button></td>
      </tr>`;
    }).join("");
  }
}

function deleteTaskByIndex(i) {
  const d = currentTaskDirs[i];
  if (d) deleteTask(d.name);
}

async function deleteTask(name) {
  if (!confirm(`Delete task directory '${name}'? This cannot be undone.`)) return;
  try {
    const data = await Console.postJSON("/api/tasks/delete", { name });
    Console.setToast(`Deleted ${name} (freed ${Console.fmtBytes(data.freed_bytes || 0)})`, false);
    await loadTasks(true);
  } catch (e) {
    Console.setToast(e.message, true);
  }
}

async function deleteAllTasks() {
  if (!confirm("Delete ALL task directories under the tasks root? This cannot be undone.")) return;
  try {
    const data = await Console.postJSON("/api/tasks/delete", { all: true });
    const n = (data.deleted || []).length;
    const nFailed = (data.failed || []).length;
    Console.setToast(
      `Deleted ${n} director${n === 1 ? "y" : "ies"} (freed ${Console.fmtBytes(data.freed_bytes || 0)})` +
      (nFailed ? ` (${nFailed} failed)` : ""),
      nFailed > 0,
    );
    await loadTasks(true);
  } catch (e) {
    Console.setToast(e.message, true);
  }
}

document.addEventListener("DOMContentLoaded", () => loadTasks(false));
Console.setPageRefresh(loadTasks);
