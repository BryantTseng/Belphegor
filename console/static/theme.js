"use strict";

/* Light/dark theme bootstrap for the console.

   Loaded from <head> as a classic (blocking) script so the theme is applied
   before the stylesheet paints. The stored choice wins; without one the OS
   preference decides and keeps deciding until the user picks a theme. */
(function () {
  var STORAGE_KEY = "belphegor.theme";
  var THEME_COLORS = { light: "#E2E1EB", dark: "#241F1B" };

  function readStored() {
    try {
      var value = window.localStorage.getItem(STORAGE_KEY);
      return value === "light" || value === "dark" ? value : null;
    } catch (_) {
      // Private mode / blocked storage: behave as if nothing was stored.
      return null;
    }
  }

  function writeStored(theme) {
    try {
      if (theme === null) window.localStorage.removeItem(STORAGE_KEY);
      else window.localStorage.setItem(STORAGE_KEY, theme);
    } catch (_) {
      // Ignore quota/security errors; the in-memory choice still applies.
    }
  }

  function systemTheme() {
    try {
      if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
        return "dark";
      }
    } catch (_) {
      // No matchMedia support: fall back to light.
    }
    return "light";
  }

  function resolve() {
    return readStored() || systemTheme();
  }

  function apply(theme) {
    var root = document.documentElement;
    root.setAttribute("data-theme", theme);
    root.style.colorScheme = theme;

    var meta = document.querySelector('meta[name="theme-color"]');
    if (!meta) {
      meta = document.createElement("meta");
      meta.setAttribute("name", "theme-color");
      (document.head || root).appendChild(meta);
    }
    meta.setAttribute("content", THEME_COLORS[theme] || THEME_COLORS.light);

    try {
      window.dispatchEvent(new CustomEvent("belphegor:theme", { detail: { theme: theme } }));
    } catch (_) {
      // Very old engines: theming still applied, listeners just miss the event.
    }
  }

  function get() {
    return resolve();
  }

  // set("light"|"dark") stores an explicit choice; set(null) returns to system.
  function set(theme) {
    if (theme === null || theme === undefined) {
      writeStored(null);
    } else if (theme === "light" || theme === "dark") {
      writeStored(theme);
    } else {
      return get();
    }
    var next = resolve();
    apply(next);
    return next;
  }

  function toggle() {
    return set(get() === "dark" ? "light" : "dark");
  }

  function reset() {
    return set(null);
  }

  // First paint: apply immediately (this script lives in <head>).
  apply(resolve());

  // Follow OS changes only while the user has not made an explicit choice.
  try {
    var query = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
    if (query) {
      var onSystemChange = function () {
        if (readStored() === null) apply(systemTheme());
      };
      if (query.addEventListener) query.addEventListener("change", onSystemChange);
      else if (query.addListener) query.addListener(onSystemChange);
    }
  } catch (_) {
    // matchMedia is optional; the resolved theme is already correct.
  }

  window.belphegorTheme = { get: get, set: set, toggle: toggle, reset: reset };
})();
