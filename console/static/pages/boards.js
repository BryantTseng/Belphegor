"use strict";

/* Boards: board/workspace mapping + board creation. */
async function loadBoards(force) {
  try {
    const bo = await Console.fetchJSON(force ? "/api/boards?force=1" : "/api/boards");
    renderBoards(bo);
  } catch (e) {
    const body = document.getElementById("boards-body");
    if (body) {
      body.innerHTML =
        `<tr><td colspan="5" class="col-warn">Failed to query boards: ${Console.escapeHtml(e.message)}</td></tr>`;
    }
  }
}

function renderBoards(bo) {
  const hint = document.getElementById("boards-hint");
  if (hint && bo.repos_root) {
    hint.innerHTML =
      `Boards matching a repo directory in <code>${Console.escapeHtml(bo.repos_root)}</code> run in isolated git <code>worktree</code>s; other boards run standalone <code>scratch</code> tasks in <code>${Console.escapeHtml(bo.tasks_root || "")}</code>. Standard columns: <code>${(bo.standard_columns || []).map(Console.escapeHtml).join(" · ")}</code>`;
  }

  const body = document.getElementById("boards-body");
  const boardsList = bo.boards || [];
  if (bo.error) {
    body.innerHTML = `<tr><td colspan="5" class="col-warn">Failed to query boards: ${Console.escapeHtml(bo.error)}</td></tr>`;
  } else if (!boardsList.length) {
    body.innerHTML = '<tr><td colspan="5" class="hint">No boards found</td></tr>';
  } else {
    const totalCols = (bo.standard_columns || []).length || 8;
    body.innerHTML = boardsList.map(b => {
      const isWt = b.mode === "worktree";
      const subRepos = b.repos || [];
      const wtLabel = subRepos.length > 1
        ? `worktree (${subRepos.length}: ${subRepos.map(Console.escapeHtml).join(", ")})`
        : "worktree repo";
      const badge = `<span class="badge ${isWt ? "worktree" : "scratch"}">${isWt ? wtLabel : "general scratch"}</span>`;
      const missing = b.missing_columns || [];
      const colCell = missing.length
        ? `<span class="col-warn">Missing: ${missing.map(Console.escapeHtml).join(", ")}</span>`
        : `<span class="col-ok">${b.columns.length}/${totalCols} OK</span>`;
      const link = (b.url && /^https?:\/\//i.test(b.url))
        ? `<a href="${Console.escapeHtml(b.url)}" target="_blank" rel="noopener">${Console.escapeHtml(b.name)}</a>`
        : Console.escapeHtml(b.name);
      return `<tr>
        <td>${link}</td>
        <td>${badge}</td>
        <td><code>${Console.escapeHtml(b.target_path || "")}</code></td>
        <td>${colCell}</td>
        <td>${b.card_count}</td>
      </tr>`;
    }).join("");
  }

  const unlinkedEl = document.getElementById("unlinked-repos");
  const unlinked = bo.unlinked_repos || [];
  if (unlinked.length) {
    unlinkedEl.innerHTML =
      "Repos without a matching board: " +
      unlinked.map(r => `<code>${Console.escapeHtml(r.name)}</code> (${Console.escapeHtml(r.path)})`).join(", ") +
      " — create a board with the same name and the 8 standard columns to route worktree tasks there.";
  } else {
    unlinkedEl.textContent = "";
  }
}

async function createBoard() {
  const nameEl = document.getElementById("new-board-name");
  const urlEl = document.getElementById("new-board-url");
  const statusEl = document.getElementById("new-board-status");
  const name = nameEl.value.trim();
  if (!name) {
    statusEl.textContent = "Board name is required.";
    statusEl.className = "col-warn";
    return;
  }
  statusEl.textContent = "Creating board...";
  statusEl.className = "hint";
  try {
    const data = await Console.fetchJSON("/api/boards", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, git_url: urlEl.value.trim() }),
    });
    statusEl.textContent = `Created board "${data.board.name}" at ${data.path}`;
    statusEl.className = "col-ok";
    nameEl.value = "";
    urlEl.value = "";
    await loadBoards(true);
  } catch (e) {
    statusEl.textContent = e.message;
    statusEl.className = "col-warn";
  }
}

document.addEventListener("DOMContentLoaded", () => loadBoards(false));
Console.setPageRefresh(loadBoards);
