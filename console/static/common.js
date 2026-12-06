"use strict";

/* Shared console helpers + header/status refresh for every page. */
(function () {
  function fmtDur(sec) {
    if (sec == null) return "-";
    if (sec < 60) return sec + "s";
    if (sec < 3600) return Math.floor(sec / 60) + "m " + (sec % 60) + "s";
    return Math.floor(sec / 3600) + "h " + Math.floor((sec % 3600) / 60) + "m";
  }

  function fmtBytes(n) {
    if (n == null || isNaN(n)) return "-";
    n = Number(n);
    if (n < 1024) return n + " B";
    const units = ["KB", "MB", "GB", "TB"];
    let v = n / 1024, i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return v.toFixed(1) + " " + units[i];
  }

  function fmtTime(sec) {
    if (sec == null) return "-";
    return new Date(sec * 1000).toLocaleString();
  }

  function setToast(msg, isErr) {
    let el = document.getElementById("toast");
    if (!el) {
      // Pages without an inline #toast get a floating one.
      el = document.getElementById("toast-float");
      if (!el) {
        el = document.createElement("div");
        el.id = "toast-float";
        document.body.appendChild(el);
      }
    }
    el.textContent = msg;
    el.className = isErr ? "err" : "";
    if (el.id === "toast-float") {
      el.style.display = "block";
      clearTimeout(el._hideTimer);
      el._hideTimer = setTimeout(function () { el.style.display = "none"; }, 6000);
    }
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  }

  function parseList(val) {
    if (!val) return [];
    return String(val).split(",").map(s => s.trim()).filter(Boolean);
  }

  async function fetchJSON(url, opts) {
    const res = await fetch(url, opts);
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!res.ok) {
      const msg = (data && data.error) || res.statusText || "Request failed";
      throw new Error(msg);
    }
    return data;
  }

  function postJSON(url, data) {
    return fetchJSON(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
  }

  // Fetch a JSON list, clear the container, then let the page render it.
  // Table bodies get a full-width error row; other containers get an error block.
  async function loadTable(opts) {
    const options = opts || {};
    const body = typeof options.tbody === "string"
      ? document.getElementById(options.tbody)
      : options.tbody;
    if (!body) {
      console.warn("loadTable: container not found", options.tbody || options.url);
      return;
    }
    try {
      const data = await fetchJSON(options.url);
      body.innerHTML = "";
      return await options.render(data);
    } catch (e) {
      const label = escapeHtml(options.errorLabel || "Failed to load");
      const message = escapeHtml(String(e && e.message ? e.message : e));
      if (body.tagName === "TBODY") {
        body.innerHTML =
          `<tr><td colspan="${options.colspan || 1}" class="error">${label}: ${message}</td></tr>`;
      } else {
        body.innerHTML = `<div class="error">${label}: ${message}</div>`;
      }
    }
  }

  const statusListeners = [];

  function onStatus(fn) {
    statusListeners.push(fn);
  }

  let currentStatus = null;
  let pageRefresh = null;

  function setPageRefresh(fn) {
    pageRefresh = fn;
  }

  async function refreshStatus() {
    try {
      const data = await fetchJSON("/api/status");
      currentStatus = data;
      const pill = document.getElementById("status-pill");
      if (pill) {
        pill.textContent = data.shutting_down ? "Draining..." : "Online";
        pill.className = "pill " + (data.shutting_down ? "warn" : "ok");
      }
      const subtitle = document.getElementById("subtitle");
      if (subtitle) {
        const version = data.version ? ` · v${data.version}` : "";
        subtitle.textContent =
          `Board: ${data.board} · Trigger: ${data.trigger_label} · Agent: ${data.agent}${version}`;
      }
      const link = document.getElementById("planka-link");
      const boardUrl = data.board_url || data.planka_url;
      if (link && boardUrl) link.href = boardUrl;
      for (const fn of statusListeners) {
        try { fn(data); } catch (e) { console.error(e); }
      }
    } catch (e) {
      setToast("Failed to load status: " + e.message, true);
    }
  }

  // Header "Refresh" re-runs the status refresh plus the current page's loader.
  async function refreshAll(force) {
    await refreshStatus();
    if (pageRefresh) {
      try { await pageRefresh(force); } catch (e) { console.error(e); }
    }
  }

  async function serviceAction(action) {
    if (action === "stop" && !confirm("Stop Belphegor cleanly after active runs finish?")) return;
    try {
      const data = await fetchJSON("/api/service", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action }),
      });
      setToast(data.message || "OK", false);
      setTimeout(function () { refreshAll(true); }, 1500);
    } catch (e) {
      setToast(e.message, true);
    }
  }

  function markActiveNav() {
    const path = (location.pathname.replace(/\/+$/, "") || "/");
    document.querySelectorAll("nav.nav a").forEach(function (a) {
      const href = a.getAttribute("href");
      if (href === path) a.classList.add("active");
      else if (!(path === "/ui" && href === "/")) a.classList.remove("active");
    });
  }

  window.Console = {
    fmtDur: fmtDur,
    fmtBytes: fmtBytes,
    fmtTime: fmtTime,
    setToast: setToast,
    escapeHtml: escapeHtml,
    parseList: parseList,
    fetchJSON: fetchJSON,
    postJSON: postJSON,
    loadTable: loadTable,
    onStatus: onStatus,
    setPageRefresh: setPageRefresh,
    refreshStatus: refreshStatus,
    refreshAll: refreshAll,
    serviceAction: serviceAction,
    get status() { return currentStatus; },
  };

  document.addEventListener("DOMContentLoaded", function () {
    markActiveNav();
    refreshStatus();
    setInterval(refreshStatus, 5000);
  });
})();
