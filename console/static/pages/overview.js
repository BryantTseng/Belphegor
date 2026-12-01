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

  const pricing = data.pricing || {};
  document.getElementById("stat-or").textContent =
    pricing.openrouter_key_configured ? "Key Configured" : "Key Not Set";
  document.getElementById("stat-pricing-cache").textContent =
    `${pricing.cached_models_count || 0} models cached` +
    (pricing.cache_age_sec != null ? ` (${Console.fmtDur(pricing.cache_age_sec)} ago)` : "");
  document.getElementById("stat-uptime").textContent = Console.fmtDur(data.uptime_sec);
  document.getElementById("stat-env-path").textContent = data.env_path || "";
});
