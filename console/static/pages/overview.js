"use strict";

/* Overview: render the four stat cards from the slim /api/status payload.
   Its data loader is the shared status refresh, so Console.refreshAll() (header
   Refresh) already re-renders this page via onStatus - no page-specific hook. */
Console.onStatus(function (data) {
  const jobs = Object.entries(data.active_jobs || {});
  const active = document.getElementById("stat-active");
  if (!active) return;
  active.textContent = `${jobs.length} / ${data.max_concurrent}`;
  document.getElementById("stat-active-detail").textContent =
    jobs.length ? jobs.map(([id, kind]) => `${id} (${kind})`).join(", ") : "Idle";
  document.getElementById("stat-provider").textContent = `${data.agent} (${data.trigger_label})`;
  document.getElementById("stat-repos").textContent =
    "Repos: " + (data.repos && data.repos.length ? data.repos.join(", ") : "none");

  const renderPricing = () => {
    const pricing = data.pricing || {};
    const modelFields = {
      opencode: "BELPHEGOR_OPENCODE_MODEL",
      agy: "BELPHEGOR_AGY_MODEL",
      claude: "BELPHEGOR_CLAUDE_MODEL",
    };
    const configured = pricing.configured || {};
    const firstModel = (field) => {
      const items = configured[field];
      return items && items.length ? items[0] : null;
    };
    let entry = firstModel(modelFields[data.agent]);
    if (!entry) {
      for (const field of Object.values(modelFields)) {
        entry = firstModel(field);
        if (entry) break;
      }
    }
    const pricingEl = document.getElementById("stat-pricing");
    const pricingHintEl = document.getElementById("stat-pricing-hint");
    if (!pricingEl || !pricingHintEl) return;

    const fmtRate = (v) => Number(Number(v).toFixed(3)).toString();
    if (entry && entry.input_per_m != null && entry.output_per_m != null) {
      pricingEl.textContent =
        `$${fmtRate(entry.input_per_m)}/M in · $${fmtRate(entry.output_per_m)}/M out`;
    } else {
      pricingEl.textContent = "No cached price";
    }

    const modelName = entry ? entry.model : "no model configured";
    let pricingHint = modelName;
    if (pricing.cache_age_sec != null) {
      pricingHint += ` · ${pricing.cached_models_count || 0} models cached` +
        ` · ${Console.fmtDur(pricing.cache_age_sec)} ago`;
    } else {
      pricingHint += " · no pricing cache";
    }
    if (pricing.cache_stale) pricingHint += " · stale";
    pricingHintEl.textContent = pricingHint;
  };
  renderPricing();

  document.getElementById("stat-uptime").textContent = Console.fmtDur(data.uptime_sec);
  const configPathEl = document.getElementById("stat-config-path") ||
    document.getElementById("stat-env-path");
  if (configPathEl) configPathEl.textContent = data.config_path || data.env_path || "";
});
