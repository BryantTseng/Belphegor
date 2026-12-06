"use strict";

/* Tools: external access tool availability. */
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
    disabled: '<span class="hint">Disabled by BELPHEGOR_TOOLS</span>',
  };
  const body = document.getElementById("tools-body");
  const list = toolsList || [];
  body.innerHTML = list.length
    ? list.map(t => {
        const details = [
          t.description,
          t.variants && t.variants.length ? "profiles: " + t.variants.join(", ") : "",
        ].filter(Boolean).join(" · ");
        return `<tr>
          <td><code>${Console.escapeHtml(t.kind)}</code></td>
          <td>${states[t.state] || Console.escapeHtml(t.state)}</td>
          <td>${Console.escapeHtml(details)}</td>
        </tr>`;
      }).join("")
    : '<tr><td colspan="3" class="hint">No access tools registered</td></tr>';
}

document.addEventListener("DOMContentLoaded", loadTools);
Console.setPageRefresh(loadTools);
