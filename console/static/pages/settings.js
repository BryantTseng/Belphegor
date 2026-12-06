"use strict";

/* Settings: provider + model fallback configuration. */
let formDirty = false;
let orModels = [];
let agyModels = [];
let opencodeModels = [];
let currentSettings = {};
let catalogMeta = {};
let catalogFetchedAt = 0;
let catalogRetryAttempt = 0;
let catalogRetryDeadline = 0;
let catalogRetryTimer = null;
let catalogFetchPromise = null;

const CATALOG_RETRY_WINDOW_MS = 90000;
const CATALOG_RETRY_DELAYS_MS = [1000, 2000, 4000, 8000];

const MODEL_FIELDS = [
  "BELPHEGOR_OPENCODE_MODEL",
  "BELPHEGOR_WORKER_MODEL",
  "BELPHEGOR_REVIEWER_MODEL",
  "BELPHEGOR_ORCHESTRATOR_MODEL",
  "BELPHEGOR_AUDITOR_MODEL",
  "BELPHEGOR_AGY_MODEL",
  "BELPHEGOR_CLAUDE_MODEL",
];
const SINGLE_MODEL_FIELDS = new Set(["BELPHEGOR_WORKER_MODEL", "BELPHEGOR_REVIEWER_MODEL"]);

const STATIC_CATALOGS = {
  opencode: [
    "opencode-go/deepseek-v4.1-flash",
    "opencode/deepseek-v4.1-flash",
  ],
  agy: [
    "gemini-4-neon-high",
    "gemini-4-neon-xhigh",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-high",
    "gemini-4-carbon-low",
    "gemini-4-argon-medium",
    "gemini-4-argon-high",
    "gemini-4-argon-low",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-argon",
    "gemini-3.8-flash-high",
    "gemini-3.8-flash-medium",
    "gemini-3.8-flash-low",
    "claude-opus-5-5-low",
    "claude-opus-5-5-medium",
    "claude-opus-5-5-high",
    "claude-sonnet-5-5-low",
    "claude-sonnet-5-5-medium",
    "claude-sonnet-5-5-high",
    "gpt-oss-120b-medium",
  ],
  claude: [
    "claude-sonnet-4-6",
    "claude-opus-4-6",
    "claude-haiku-4-5",
    "sonnet",
    "opus",
    "haiku",
  ],
};

function getFieldProvider(field) {
  if (field === "BELPHEGOR_AGY_MODEL") return "agy";
  if (field === "BELPHEGOR_CLAUDE_MODEL") return "claude";
  if (field === "BELPHEGOR_OPENCODE_MODEL" || field === "BELPHEGOR_WORKER_MODEL") return "opencode";
  return document.getElementById("BELPHEGOR_AGENT_PROVIDER").value || "opencode";
}

function valueMatchesProvider(val, prov) {
  if (!val) return true;
  if (prov === "opencode") return val.includes("/") || !val.includes("gemini-4-");
  return !val.startsWith("openrouter/");
}

function buildOptionsForField(field, selectedValues) {
  const prov = getFieldProvider(field);
  const opts = [];
  const seen = new Set();

  function addOpt(val, label) {
    if (!val || seen.has(val)) return;
    seen.add(val);
    opts.push({ val, label: label || val });
  }

  for (const v of selectedValues) {
    if (valueMatchesProvider(v, prov)) addOpt(v, v);
  }
  if (prov === "opencode") {
    const priceByOpenrouterId = new Map(orModels.map(m => [m.openrouter_id, m]));
    for (const m of opencodeModels) {
      const priced = priceByOpenrouterId.get(m.id);
      const label = priced
        ? `${m.id} ($${priced.input_per_m}/M in · $${priced.output_per_m}/M out)`
        : (m.label || m.id);
      addOpt(m.id, label);
    }
    for (const m of orModels) {
      addOpt(m.openrouter_id, `${m.openrouter_id} ($${m.input_per_m}/M in · $${m.output_per_m}/M out)`);
    }
    for (const v of STATIC_CATALOGS.opencode) addOpt(v, v);
  } else if (prov === "agy") {
    for (const m of agyModels) {
      addOpt(m.id, m.label ? `${m.id} — ${m.label}` : m.id);
    }
    for (const v of STATIC_CATALOGS.agy) addOpt(v, v);
  } else {
    for (const v of (STATIC_CATALOGS[prov] || [])) addOpt(v, v);
  }
  return opts;
}

/* --- Searchable model combobox --------------------------------------------
   The native <select> was replaced by a free-text input + filtered listbox so
   the ~2000-entry catalog can be searched. The input's value is the stored
   model id; unknown ids are allowed. Filtering is client-side over the cached
   catalog, with a debounced server `?q=` fallback when nothing matches. */

function comboMatches(field, query, currentValues) {
  const opts = [{ val: "", label: "(unset / default)" }].concat(buildOptionsForField(field, currentValues));
  const tokens = String(query || "").trim().toLowerCase().split(/\s+/).filter(Boolean);
  const matched = tokens.length
    ? opts.filter(o => {
        const hay = (o.val + " " + o.label).toLowerCase();
        return tokens.every(t => hay.indexOf(t) !== -1);
      })
    : opts;
  return { matches: matched.slice(0, 100), truncated: matched.length > 100 };
}

function comboOptionHtml(o, idx) {
  const m = String(o.label).match(/^(.*) \(\$([^()]*)\)$/);
  const inner = m
    ? `${Console.escapeHtml(m[1])} <span class="combo-price">($${Console.escapeHtml(m[2])})</span>`
    : Console.escapeHtml(o.label);
  return `<div class="combo-option" role="option" data-index="${idx}" data-val="${Console.escapeHtml(o.val)}">${inner}</div>`;
}

function renderComboOptions(input, opts, truncated) {
  const list = input.parentElement.querySelector(".combo-list");
  if (!list) return;
  list.dataset.active = "-1";
  const html = opts.map(comboOptionHtml);
  if (!opts.length) html.push('<div class="combo-empty">No matches</div>');
  else if (truncated) html.push('<div class="combo-empty">Showing first 100 matches…</div>');
  list.innerHTML = html.join("");
}

function catalogIsPending(prov) {
  const meta = catalogMeta[prov];
  if (!meta) return false;
  // A default catalog is only "warming up" when the provider binary exists.
  // With no binary, the static defaults are final and must not trigger polling.
  return !!meta.refreshing || (meta.source === "default" && meta.available === true);
}

function renderCatalogHint(input, prov, matchCount) {
  const list = input.parentElement.querySelector(".combo-list");
  if (!list || matchCount > 2 || !catalogIsPending(prov)) return;
  list.insertAdjacentHTML(
    "beforeend",
    '<div class="combo-empty combo-loading">Loading model catalog…</div>'
  );
}

function renderComboList(input, queryOverride, skipRemote) {
  const field = input.getAttribute("data-model-field");
  const list = input.parentElement.querySelector(".combo-list");
  if (!list) return;
  const query = queryOverride == null ? (input.value || "") : queryOverride;
  input._comboQuery = query;
  // Exclude the focused input itself so the transient query text is not treated
  // as a committed value (which would always "match" and defeat remote search).
  const { matches, truncated } = comboMatches(field, query, readModelFieldValues(field, input));
  renderComboOptions(input, matches, truncated);
  const realMatchCount = matches.filter(function (o) { return o.val; }).length;
  renderCatalogHint(input, getFieldProvider(field), realMatchCount);
  // Invalidate any pending/in-flight remote request for this input, then only
  // fall back to the server when the local catalog produced no matches.
  clearTimeout(input._comboRemoteTimer);
  const seq = (input._comboSeq || 0) + 1;
  input._comboSeq = seq;
  if (!matches.length && !skipRemote) maybeRemoteComboSearch(input, field, query, seq);
}

function refreshOpenCombos() {
  const active = document.activeElement;
  if (!active || !active.classList || !active.classList.contains("combo-input")) return;
  if (!active._comboOpen) return;
  renderComboList(active, active._comboQuery == null ? "" : active._comboQuery, true);
}

function filterCatalogModels(models, query) {
  const needle = String(query || "").toLowerCase();
  return (models || [])
    .filter(function (m) {
      return String(m.id || "").toLowerCase().indexOf(needle) !== -1;
    })
    .slice(0, 50);
}

function maybeRemoteComboSearch(input, field, query, seq) {
  // list_pricing_models matches against the unprefixed id, so drop any
  // "openrouter/" prefix before hitting the server.
  const q = String(query || "").trim().replace(/^openrouter\//, "");
  if (q.length < 2) return;
  const prov = getFieldProvider(field);
  // Claude's catalog is small and fully cached client-side.
  if (prov !== "opencode" && prov !== "agy") return;
  input._comboRemoteTimer = setTimeout(function () {
    Console.fetchJSON("/api/models?q=" + encodeURIComponent(q) + "&limit=50").then(function (data) {
      if (input._comboSeq !== seq || !input.isConnected) return; // stale response
      if (data.opencode_models) opencodeModels = data.opencode_models;
      if (data.agy_models) agyModels = data.agy_models;
      if (data.catalogs) catalogMeta = data.catalogs;
      catalogFetchedAt = Date.now();
      refreshOpenCombos(); // a freshly loaded catalog may replace stale seed rows
      if (prov === "agy") {
        const agyOpts = filterCatalogModels(data.agy_models || agyModels, q).map(function (m) {
          return { val: m.id, label: m.label ? `${m.id} — ${m.label}` : m.id };
        });
        if (agyOpts.length) renderComboOptions(input, agyOpts, false);
        return;
      }
      const seen = new Set();
      const opts = [];
      for (const m of filterCatalogModels(data.opencode_models || opencodeModels, q)) {
        if (seen.has(m.id)) continue;
        seen.add(m.id);
        opts.push({ val: m.id, label: m.label || m.id });
      }
      for (const m of (data.models || [])) {
        if (seen.has(m.openrouter_id)) continue;
        seen.add(m.openrouter_id);
        opts.push({ val: m.openrouter_id, label: `${m.openrouter_id} ($${m.input_per_m}/M in · $${m.output_per_m}/M out)` });
      }
      if (opts.length) renderComboOptions(input, opts, false);
    }).catch(function () {});
  }, 200);
}

function openCombo(input) {
  input._comboOpen = true;
  input.setAttribute("aria-expanded", "true");
  const list = input.parentElement.querySelector(".combo-list");
  if (list) list.classList.remove("hidden");
}

function closeCombo(input) {
  input._comboOpen = false;
  input.setAttribute("aria-expanded", "false");
  const list = input.parentElement.querySelector(".combo-list");
  if (list) list.classList.add("hidden");
}

function setComboActive(list, options, idx) {
  options.forEach(function (o, i) { o.classList.toggle("active", i === idx); });
  list.dataset.active = String(idx);
  if (options[idx]) options[idx].scrollIntoView({ block: "nearest" });
}

function selectComboOption(input, val) {
  input.value = val == null ? "" : val;
  formDirty = true;
  closeCombo(input);
  updateLivePrices(input.getAttribute("data-model-field"));
}

function renderModelField(field, values) {
  const stack = document.getElementById("stack-" + field);
  if (!stack) return;
  const prov = getFieldProvider(field);
  const filtered = values.filter(v => valueMatchesProvider(v, prov));
  const list = filtered.length ? filtered : [""];
  const allowMulti = !SINGLE_MODEL_FIELDS.has(field);

  const html = list.map((val, idx) => {
    const rmBtn = (allowMulti && idx > 0)
      ? `<button type="button" class="mini danger" onclick="removeFallback('${field}', ${idx})">×</button>`
      : "";
    return `<div class="model-row">
      <div class="combo">
        <input class="combo-input" type="text" role="combobox" aria-expanded="false" data-model-field="${field}" autocomplete="off" spellcheck="false" value="${Console.escapeHtml(val)}" placeholder="(unset / default) — type to search">
        <div class="combo-list hidden" role="listbox"></div>
      </div>
      ${rmBtn}
    </div>`;
  }).join("");
  // Only rebuild rows when the row HTML changes (add/remove fallback); typing
  // re-renders just the .combo-list so the input keeps focus and caret.
  if (stack.dataset.rendered !== html) {
    stack.dataset.rendered = html;
    stack.innerHTML = html;
  }
  updateLivePrices(field);
}

function readModelFieldValues(field, skipEl) {
  const inputs = document.querySelectorAll(`.combo-input[data-model-field="${field}"]`);
  return Array.from(inputs)
    .filter(el => el !== skipEl)
    .map(el => el.value.trim())
    .filter(Boolean);
}

function bindComboEvents() {
  document.addEventListener("focusin", function (e) {
    const input = e.target.closest && e.target.closest(".combo-input");
    if (!input) return;
    openCombo(input);
    renderComboList(input, ""); // on focus, show the catalog rather than filter by the current value
    // Refresh stale catalogs in the background (~5 min) so a seed served right
    // after a bridge restart does not stick around for the whole session.
    if (Date.now() - catalogFetchedAt > 300000) loadModelSuggestions();
  });
  document.addEventListener("input", function (e) {
    const input = e.target.closest && e.target.closest(".combo-input");
    if (!input) return;
    formDirty = true;
    openCombo(input);
    renderComboList(input);
    updateLivePrices(input.getAttribute("data-model-field"));
  });
  document.addEventListener("keydown", function (e) {
    const input = e.target.closest && e.target.closest(".combo-input");
    if (!input) return;
    const list = input.parentElement.querySelector(".combo-list");
    if (!list) return;
    const open = !list.classList.contains("hidden");
    const options = Array.from(list.querySelectorAll(".combo-option"));
    let active = parseInt(list.dataset.active || "-1", 10);
    if (e.key === "ArrowDown") {
      if (!open) return; // don't act on stale options in a hidden list
      e.preventDefault();
      active = options.length ? Math.min(active + 1, options.length - 1) : -1;
      setComboActive(list, options, active);
    } else if (e.key === "ArrowUp") {
      if (!open) return;
      e.preventDefault();
      active = Math.max(active - 1, 0);
      setComboActive(list, options, active);
    } else if (e.key === "Enter") {
      // Never let a model field trigger the form's implicit submit.
      e.preventDefault();
      if (open && active >= 0 && options[active]) {
        selectComboOption(input, options[active].getAttribute("data-val"));
      }
    } else if (e.key === "Escape") {
      e.preventDefault();
      closeCombo(input); // keeps typed text
    } else if (e.key === "Tab") {
      closeCombo(input); // accepts typed text
    }
  });
  // A second click on an already-focused input fires no focusin, so reopen here.
  document.addEventListener("click", function (e) {
    const input = e.target.closest && e.target.closest(".combo-input");
    if (!input) return;
    const list = input.parentElement.querySelector(".combo-list");
    if (!list || !list.classList.contains("hidden")) return;
    openCombo(input);
    renderComboList(input, "");
  });
  document.addEventListener("mousedown", function (e) {
    const opt = e.target.closest && e.target.closest(".combo-option");
    if (!opt) return;
    e.preventDefault(); // avoid blurring the input before the selection lands
    const combo = opt.closest(".combo");
    const input = combo && combo.querySelector(".combo-input");
    if (input) selectComboOption(input, opt.getAttribute("data-val"));
  });
  document.addEventListener("blur", function (e) {
    const input = e.target.closest && e.target.closest(".combo-input");
    if (!input) return;
    setTimeout(function () {
      if (document.activeElement !== input) closeCombo(input);
    }, 150);
  }, true);
}

function addFallback(field) {
  formDirty = true;
  const vals = readModelFieldValues(field);
  vals.push("");
  renderModelField(field, vals);
}

function removeFallback(field, idx) {
  formDirty = true;
  const stack = document.getElementById("stack-" + field);
  const vals = Array.from(stack.querySelectorAll(".combo-input")).map(s => s.value.trim());
  vals.splice(idx, 1);
  renderModelField(field, vals.filter((v, i) => v || i === 0));
}

function updateLivePrices(field) {
  const box = document.getElementById("prices-" + field);
  if (!box) return;
  if (getFieldProvider(field) !== "opencode") {
    box.innerHTML = "";
    return;
  }
  const vals = readModelFieldValues(field);
  const byId = new Map(orModels.map(m => [m.openrouter_id, m]));
  box.innerHTML = vals.map(v => {
    const info = byId.get(v);
    const rate = info ? `$${info.input_per_m}/M in · $${info.output_per_m}/M out` : "no cached price";
    return `<span class="price-tag"><strong>${Console.escapeHtml(v)}</strong>: ${rate}</span>`;
  }).join("");
}

function updateProviderVisibility() {
  const prov = document.getElementById("BELPHEGOR_AGENT_PROVIDER").value || "opencode";
  for (const el of document.querySelectorAll("[data-providers]")) {
    const allowed = el.getAttribute("data-providers").split(",");
    el.classList.toggle("hidden", !allowed.includes("all") && !allowed.includes(prov));
  }
}

function onProviderChange() {
  formDirty = true;
  updateProviderVisibility();
  renderModelField("BELPHEGOR_ORCHESTRATOR_MODEL", readModelFieldValues("BELPHEGOR_ORCHESTRATOR_MODEL"));
  renderModelField("BELPHEGOR_REVIEWER_MODEL", readModelFieldValues("BELPHEGOR_REVIEWER_MODEL"));
  renderModelField("BELPHEGOR_AUDITOR_MODEL", readModelFieldValues("BELPHEGOR_AUDITOR_MODEL"));
}

function effectiveModelValues(field) {
  const stack = document.getElementById("stack-" + field);
  const stored = currentSettings[field] || "";
  const fallback = (stack && stack.getAttribute("data-default")) || "";
  return Console.parseList(stored === "" && fallback ? fallback : stored);
}

function applySettings(settings) {
  currentSettings = settings || {};
  if (formDirty) return;
  const form = document.getElementById("settings-form");
  if (form) {
    for (const el of form.querySelectorAll("[name]")) {
      const key = el.name;
      if (!(key in currentSettings)) continue;
      const stored = currentSettings[key] || "";
      const fallback = el.getAttribute("data-default") || "";
      if (el.type === "checkbox") {
        // An absent env entry means "use the effective default".
        el.checked = (stored === "" ? fallback : stored) === "1";
      } else if (el.tagName === "SELECT") {
        const hasEmpty = Array.from(el.options).some(function (o) { return o.value === ""; });
        el.value = stored === "" && !hasEmpty ? fallback : stored;
      } else {
        el.value = stored === "" ? fallback : stored;
      }
    }
  }
  updateProviderVisibility();
  for (const f of MODEL_FIELDS) {
    renderModelField(f, effectiveModelValues(f));
  }
}

async function loadSettingsMeta() {
  const meta = await Console.fetchJSON("/api/settings/meta");
  const values = meta.values || {};
  for (const [key, val] of Object.entries(values)) {
    const el = document.getElementById("ro-" + key);
    if (el) el.value = val == null ? "" : String(val);
  }
  const secrets = meta.secrets || {};
  for (const [key, isSet] of Object.entries(secrets)) {
    const el = document.getElementById("secret-" + key);
    if (!el) continue;
    el.textContent = isSet ? "Set" : "Not set";
    el.classList.toggle("set", !!isSet);
  }
  const pathEl = document.getElementById("settings-config-path") ||
    document.getElementById("settings-env-path");
  if (pathEl) pathEl.textContent = meta.config_path || meta.env_path || "";
  return meta;
}

async function loadSettings() {
  let settings;
  try {
    settings = await Console.fetchJSON("/api/settings");
  } catch (e) {
    Console.setToast("Failed to load settings: " + e.message, true);
    return;
  }
  applySettings(settings);
  try {
    await loadSettingsMeta();
  } catch (e) {
    Console.setToast("Failed to load settings metadata: " + e.message, true);
  }
}

function updateModelCaches(data) {
  orModels = data.models || [];
  agyModels = data.agy_models || [];
  opencodeModels = data.opencode_models || [];
  catalogMeta = data.catalogs || {};
  catalogFetchedAt = Date.now();
  refreshOpenCombos(); // update a currently open picker without waiting for a blur
}

function fetchModelsData() {
  if (catalogFetchPromise) return catalogFetchPromise;
  catalogFetchPromise = Console.fetchJSON("/api/models?limit=2000").then(function (data) {
    catalogFetchPromise = null;
    updateModelCaches(data);
    if (!formDirty) {
      for (const f of MODEL_FIELDS) {
        renderModelField(f, effectiveModelValues(f));
      }
    }
    return data;
  }, function (err) {
    catalogFetchPromise = null;
    throw err;
  });
  return catalogFetchPromise;
}

function catalogsArePending() {
  return Object.keys(catalogMeta).some(function (prov) {
    return catalogIsPending(prov);
  });
}

function resetCatalogRetry() {
  catalogRetryAttempt = 0;
  catalogRetryDeadline = 0;
  if (catalogRetryTimer) {
    clearTimeout(catalogRetryTimer);
    catalogRetryTimer = null;
  }
}

function scheduleCatalogRetry() {
  if (catalogRetryTimer || catalogFetchPromise) return;
  const now = Date.now();
  if (!catalogRetryDeadline) catalogRetryDeadline = now + CATALOG_RETRY_WINDOW_MS;
  const remaining = catalogRetryDeadline - now;
  if (remaining <= 0) return; // bounded: stop polling ~90s after the first retry
  const delay = Math.min(CATALOG_RETRY_DELAYS_MS[catalogRetryAttempt] || 8000, remaining);
  catalogRetryAttempt += 1;
  catalogRetryTimer = setTimeout(function () {
    catalogRetryTimer = null;
    loadModelSuggestions();
  }, delay);
}

async function loadModelSuggestions() {
  try {
    await fetchModelsData();
  } catch (_) {
    // Network/HTTP failure: keep retrying within the same bounded window.
    scheduleCatalogRetry();
    return;
  }
  if (catalogsArePending()) scheduleCatalogRetry();
  else resetCatalogRetry(); // catalogs are real; stop backing off
}

async function saveSettings(andRestart) {
  const form = document.getElementById("settings-form");
  const payload = { restart: !!andRestart, settings: {} };
  for (const el of form.elements) {
    if (!el.name) continue;
    payload.settings[el.name] = el.type === "checkbox"
      ? (el.checked ? "1" : "0")
      : el.value;
  }
  for (const f of MODEL_FIELDS) {
    payload.settings[f] = readModelFieldValues(f).join(", ");
  }
  try {
    const result = await Console.fetchJSON("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    formDirty = false;
    const restartKeys = (result && result.restart_keys) || [];
    if (andRestart) {
      Console.setToast("Settings saved. Restarting bridge...", false);
    } else if (result && result.restart_required) {
      Console.setToast(
        "Settings saved. Restart bridge to apply: " + restartKeys.join(", "),
        false
      );
    } else {
      Console.setToast("Settings saved to config.toml.", false);
    }
    if (!andRestart) await loadSettings();
  } catch (e) {
    Console.setToast(e.message, true);
  }
  return false;
}

function bindStandardFieldEvents() {
  const handler = function (e) {
    const el = e.target;
    if (!el || !el.name) return;
    if (el.classList && el.classList.contains("combo-input")) return;
    formDirty = true;
    const wrap = el.closest && el.closest("[data-setting-key]");
    if (wrap) wrap.classList.add("dirty");
  };
  document.addEventListener("input", handler);
  document.addEventListener("change", handler);
}

document.addEventListener("DOMContentLoaded", function () {
  bindComboEvents();
  bindStandardFieldEvents();
  loadSettings().then(loadModelSuggestions);
});
Console.setPageRefresh(loadSettings);
