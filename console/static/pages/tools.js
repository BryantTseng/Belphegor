"use strict";

/* Tools: external tools declared in config.toml. */
async function loadTools() {
  await Console.loadTable({
    url: "/api/tools",
    tbody: "tools-body",
    colspan: 3,
    errorLabel: "Failed to load tools",
    render: renderTools,
  });
}

function renderTools(toolsList) {
  const states = {
    enabled: '<span class="col-ok">Enabled</span>',
    unavailable: '<span class="col-warn">Not available on this machine</span>',
  };
  const body = document.getElementById("tools-body");
  const list = toolsList || [];
  body.innerHTML = list.length
    ? list.map(t => `<tr>
          <td><code>${Console.escapeHtml(t.kind)}</code></td>
          <td>${states[t.state] || Console.escapeHtml(t.state)}</td>
          <td>${Console.escapeHtml(t.description || "")}</td>
        </tr>`).join("")
    : `<tr><td colspan="3" class="hint">
          <div class="mb-10">No external tools declared</div>
          <pre><code>[tools.gh]
description = "GitHub CLI as the user"
check = "gh auth status"
env = { GH_TOKEN = "cmd:gh auth token" }
opens_pr = true</code></pre>
        </td></tr>`;
}

document.addEventListener("DOMContentLoaded", loadTools);
