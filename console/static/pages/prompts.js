"use strict";

/* Prompts: edit registry units in the textarea editor, preview assembled
   prompts, and manage per-card extra instructions. */
let promptUnits = [];
let promptCards = {};
let promptStorePath = "";
let currentPromptId = null;
let promptDirty = false;

const PROMPT_GROUPS = [
  ["agent", "Agent system instructions"],
  ["task", "Task prompt"],
  ["roles", "Roles (auditor / intake)"],
];

function promptById(id) {
  for (const u of promptUnits) {
    if (u.id === id) return u;
  }
  return null;
}

function markPromptDirty(dirty) {
  promptDirty = !!dirty;
  const meta = document.getElementById("prompt-meta");
  if (meta && currentPromptId) {
    const u = promptById(currentPromptId);
    const ta = document.getElementById("prompt-text");
    const chars = ta ? ta.value.length : 0;
    const state = promptDirty ? " · unsaved changes" : (u && u.is_overridden ? " · customized" : " · default");
    meta.textContent = chars + " chars" + state;
  }
}

function renderPromptList() {
  const box = document.getElementById("prompt-list");
  if (!box) return;
  const byGroup = {};
  for (const u of promptUnits) {
    (byGroup[u.group] = byGroup[u.group] || []).push(u);
  }
  const html = [];
  for (const group of PROMPT_GROUPS) {
    const items = byGroup[group[0]] || [];
    if (!items.length) continue;
    html.push('<div class="prompt-group-title">' + Console.escapeHtml(group[1]) + "</div>");
    for (const u of items) {
      const active = u.id === currentPromptId ? " active" : "";
      const badge = u.is_overridden ? '<span class="prompt-badge">customized</span>' : "";
      const structural = u.structural ? ' <span class="prompt-badge struct">structural</span>' : "";
      html.push(
        '<button type="button" class="prompt-item' + active + '" data-id="' +
        Console.escapeHtml(u.id) + '" onclick="selectPrompt(this.getAttribute(\'data-id\'))">' +
        '<span class="prompt-item-title">' + Console.escapeHtml(u.title) + "</span>" +
        badge + structural +
        '<span class="prompt-item-id">' + Console.escapeHtml(u.id) + "</span>" +
        "</button>"
      );
    }
  }
  box.innerHTML = html.join("");
}

function renderPromptEditor() {
  const u = promptById(currentPromptId);
  if (!u) return;
  document.getElementById("prompt-title").textContent = u.title + " ( " + u.id + " )";
  document.getElementById("prompt-description").textContent = u.description || "";
  const chips = document.getElementById("prompt-placeholders");
  if (u.placeholders && u.placeholders.length) {
    chips.innerHTML = u.placeholders.map(function (p) {
      return '<span class="prompt-chip">{{' + Console.escapeHtml(p) + "}}</span>";
    }).join("");
  } else {
    chips.innerHTML = '<span class="hint">No placeholders.</span>';
  }
  const ta = document.getElementById("prompt-text");
  ta.value = u.text;
  ta.disabled = false;
  markPromptDirty(false);
}

function selectPrompt(id) {
  if (promptDirty && !confirm("Discard unsaved changes to this prompt?")) return;
  currentPromptId = id;
  renderPromptList();
  renderPromptEditor();
}

function updatePromptMeta() {
  markPromptDirty(true);
}

async function loadPrompts(force) {
  try {
    const data = await Console.fetchJSON("/api/prompts");
    promptUnits = data.units || [];
    promptCards = data.cards || {};
    promptStorePath = data.path || "";
    const pathEl = document.getElementById("prompt-store-path");
    if (pathEl) pathEl.textContent = promptStorePath || "(default)";
    if (!currentPromptId && promptUnits.length) {
      currentPromptId = promptUnits[0].id;
    }
    if (promptDirty && !force) {
      renderPromptList();
    } else {
      if (currentPromptId) {
        const ta = document.getElementById("prompt-text");
        if (!ta || !promptDirty) {
          renderPromptList();
          renderPromptEditor();
        }
      }
    }
    renderCardExtraList();
  } catch (e) {
    Console.setToast("Failed to load prompts: " + e.message, true);
  }
}

async function savePrompt() {
  const u = promptById(currentPromptId);
  const ta = document.getElementById("prompt-text");
  if (!u || !ta) return;
  try {
    const data = await Console.fetchJSON("/api/prompts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: u.id, text: ta.value }),
    });
    const updated = data.unit;
    promptUnits = promptUnits.map(function (x) { return x.id === updated.id ? updated : x; });
    promptDirty = false;
    renderPromptList();
    renderPromptEditor();
    Console.setToast("Saved " + updated.id + ".", false);
  } catch (e) {
    Console.setToast(e.message, true);
  }
}

async function resetPrompt() {
  const u = promptById(currentPromptId);
  if (!u) return;
  if (!confirm("Reset " + u.id + " to its built-in default?")) return;
  try {
    const data = await Console.fetchJSON("/api/prompts/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: u.id }),
    });
    promptUnits = data.units || promptUnits;
    promptCards = data.cards || promptCards;
    promptDirty = false;
    renderPromptList();
    renderPromptEditor();
    Console.setToast("Reset " + u.id + ".", false);
  } catch (e) {
    Console.setToast(e.message, true);
  }
}

function showDefaultPrompt() {
  const u = promptById(currentPromptId);
  if (!u) return;
  if (!confirm("Replace the editor contents with the built-in default? (You still need to Save.)")) return;
  document.getElementById("prompt-text").value = u.default_text;
  markPromptDirty(true);
}

async function previewPrompts() {
  const cardEl = document.getElementById("preview-card-id");
  const cardId = cardEl ? cardEl.value.trim() : "";
  const status = document.getElementById("preview-status");
  if (status) status.textContent = "Loading…";
  try {
    const q = cardId ? "?card_id=" + encodeURIComponent(cardId) : "";
    const data = await Console.fetchJSON("/api/prompts/preview" + q);
    document.getElementById("preview-system").textContent = data.system_prompt || "";
    document.getElementById("preview-task").textContent = data.task_prompt || "";
    const wrapped = document.getElementById("preview-wrapped");
    const wrapBox = document.getElementById("preview-wrapped-wrap");
    const provider = document.getElementById("preview-provider");
    if (data.wrapped_prompt) {
      wrapped.textContent = data.wrapped_prompt;
      wrapBox.style.display = "";
      if (provider) provider.textContent = "(" + (data.provider || "agent") + ")";
    } else {
      wrapped.textContent = "";
      wrapBox.style.display = "none";
    }
    const warn = document.getElementById("preview-warning");
    if (data.warning) {
      warn.textContent = data.warning;
      warn.style.display = "";
    } else {
      warn.textContent = "";
      warn.style.display = "none";
    }
    if (status) status.textContent = data.card_title ? "Card: " + data.card_title : "";
  } catch (e) {
    if (status) status.textContent = "";
    Console.setToast(e.message, true);
  }
}

function renderCardExtraList() {
  const box = document.getElementById("card-extra-list");
  if (!box) return;
  const ids = Object.keys(promptCards || {}).sort();
  if (!ids.length) {
    box.innerHTML = '<span class="hint">No per-card extras stored.</span>';
    return;
  }
  box.innerHTML = ids.map(function (id) {
    return '<button type="button" class="prompt-chip" data-card-id="' +
      Console.escapeHtml(id) + '" onclick="fillCardExtra(this.getAttribute(\'data-card-id\'))">' +
      Console.escapeHtml(id) + "</button>";
  }).join("");
}

function fillCardExtra(id) {
  const el = document.getElementById("card-extra-id");
  if (el) el.value = id;
  loadCardExtra();
}

function loadCardExtra() {
  const idEl = document.getElementById("card-extra-id");
  const ta = document.getElementById("card-extra-text");
  const status = document.getElementById("card-extra-status");
  const id = idEl ? idEl.value.trim() : "";
  if (!id) {
    Console.setToast("Enter a card id first.", true);
    return;
  }
  ta.value = Object.prototype.hasOwnProperty.call(promptCards, id) ? promptCards[id] : "";
  if (status) status.textContent = ta.value ? "Loaded stored extra." : "No extra stored for this card.";
}

async function saveCardExtra() {
  const idEl = document.getElementById("card-extra-id");
  const ta = document.getElementById("card-extra-text");
  const id = idEl ? idEl.value.trim() : "";
  if (!id) {
    Console.setToast("Enter a card id first.", true);
    return;
  }
  try {
    const data = await Console.fetchJSON("/api/prompts/card", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ card_id: id, text: ta.value }),
    });
    promptCards = data.cards || {};
    renderCardExtraList();
    document.getElementById("card-extra-status").textContent =
      ta.value.trim() ? "Saved extra for " + id + "." : "Deleted extra for " + id + ".";
    Console.setToast("Card instructions updated.", false);
  } catch (e) {
    Console.setToast(e.message, true);
  }
}

async function deleteCardExtra() {
  const idEl = document.getElementById("card-extra-id");
  const ta = document.getElementById("card-extra-text");
  const id = idEl ? idEl.value.trim() : "";
  if (!id) {
    Console.setToast("Enter a card id first.", true);
    return;
  }
  if (!confirm("Delete the stored extra instructions for card " + id + "?")) return;
  try {
    const data = await Console.fetchJSON("/api/prompts/card", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ card_id: id, text: "" }),
    });
    promptCards = data.cards || {};
    ta.value = "";
    renderCardExtraList();
    document.getElementById("card-extra-status").textContent = "Deleted extra for " + id + ".";
    Console.setToast("Card instructions deleted.", false);
  } catch (e) {
    Console.setToast(e.message, true);
  }
}

async function resetAllPrompts() {
  if (!confirm("Reset every prompt override to its built-in default? Per-card extras are not touched.")) return;
  try {
    const data = await Console.fetchJSON("/api/prompts/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ all: true }),
    });
    promptUnits = data.units || promptUnits;
    promptCards = data.cards || promptCards;
    promptDirty = false;
    renderPromptList();
    renderPromptEditor();
    renderCardExtraList();
    Console.setToast("All prompt overrides reset.", false);
  } catch (e) {
    Console.setToast(e.message, true);
  }
}

document.addEventListener("DOMContentLoaded", function () {
  const ta = document.getElementById("prompt-text");
  if (ta) {
    ta.addEventListener("input", updatePromptMeta);
  }
  loadPrompts(true);
});
Console.setPageRefresh(loadPrompts);
