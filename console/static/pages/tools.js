"use strict";

/* Tools: external access tool availability. */
async function loadTools() {
  try {
    const toolsList = await Console.fetchJSON("/api/tools");
    renderTools(toolsList);
  } catch (e) {
    const body = document.getElementById("tools-body");
    if (body) {
      body.innerHTML = `<tr><td colspan="3" class="col-warn">Failed to load tools: ${Console.escapeHtml(e.message)}</td></tr>`;
    }
  }
}

function renderTools(toolsList) {
  const states = {
    enabled: '<span class="col-ok">Enabled</span>',
    unavailable: '<span class="col-warn">Not available on this machine</span>',
    disabled: '<span class="hint">Disabled by KB_TOOLS</span>',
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
