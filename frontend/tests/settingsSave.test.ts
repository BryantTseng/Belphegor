import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";

const settingsSource = readFileSync(
  new URL("../../console/static/pages/settings.js", import.meta.url),
  "utf8",
);

type Call = { url: string; method: string; body?: unknown; contentType?: string };

function loadSettingsSave(handler?: (call: Call) => unknown) {
  const calls: Call[] = [];
  const toasts: { message: string; isError: boolean }[] = [];
  const form = {
    elements: [
      { name: "BELPHEGOR_MAX_CONCURRENT", type: "number", value: "4" },
      { name: "BELPHEGOR_REQUIRE_INTAKE", type: "checkbox", checked: true },
    ],
    querySelectorAll: () => [],
  };
  const provider = { value: "opencode" };
  const document = {
    addEventListener: () => {},
    getElementById(id: string) {
      if (id === "settings-form") return form;
      if (id === "BELPHEGOR_AGENT_PROVIDER") return provider;
      return null;
    },
    querySelectorAll: () => [],
    activeElement: null,
  };
  const Console = {
    escapeHtml: (value: unknown) => String(value),
    parseList: (value: unknown) =>
      String(value || "")
        .split(",")
        .map((part) => part.trim())
        .filter(Boolean),
    async fetchJSON(url: string, opts?: { method?: string; headers?: Record<string, string>; body?: string }) {
      const call: Call = {
        url,
        method: (opts && opts.method) || "GET",
        body: opts && opts.body ? JSON.parse(opts.body) : undefined,
        contentType: opts && opts.headers && opts.headers["Content-Type"],
      };
      calls.push(call);
      if (handler) return handler(call);
      if (url === "/api/settings" && call.method === "POST") {
        return { ok: true, restart_required: false, restart_keys: [] };
      }
      if (url === "/api/service") return { ok: true };
      if (url === "/api/settings") return {};
      if (url === "/api/settings/meta") return { values: {}, secrets: {} };
      return {};
    },
    setToast(message: string, isError: boolean) {
      toasts.push({ message, isError });
    },
  };
  const sandbox = { Console, document, setTimeout, clearTimeout, console };
  runInNewContext(settingsSource, sandbox);
  return {
    saveSettings: (sandbox as { saveSettings: (andRestart: boolean) => Promise<boolean> }).saveSettings,
    calls,
    toasts,
  };
}

test("Save & Restart posts settings first, then requests the service restart", async () => {
  const { saveSettings, calls, toasts } = loadSettingsSave();

  assert.equal(await saveSettings(true), false);

  assert.deepEqual(
    calls.map((call) => `${call.method} ${call.url}`),
    ["POST /api/settings", "POST /api/service"],
  );
  const saveCall = calls[0];
  assert.equal(saveCall.contentType, "application/json");
  assert.equal((saveCall.body as { restart: boolean }).restart, true);

  const serviceCall = calls[1];
  assert.equal(serviceCall.contentType, "application/json");
  assert.deepEqual(serviceCall.body, { action: "restart" });

  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].isError, false);
  assert.match(toasts[0].message, /Settings saved\. Restarting bridge/);
});

test("plain Save never calls /api/service and reports saved", async () => {
  const { saveSettings, calls, toasts } = loadSettingsSave();

  assert.equal(await saveSettings(false), false);

  assert.equal(calls.some((call) => call.url === "/api/service"), false);
  const saveCall = calls.find((call) => call.url === "/api/settings" && call.method === "POST");
  assert.ok(saveCall);
  assert.equal(saveCall.method, "POST");
  assert.equal((saveCall.body as { restart: boolean }).restart, false);

  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].isError, false);
  assert.equal(toasts[0].message, "Settings saved.");
});

test("settings validation failure skips /api/service and only reports the error", async () => {
  const { saveSettings, calls, toasts } = loadSettingsSave((call) => {
    if (call.url === "/api/settings" && call.method === "POST") {
      throw new Error("Setting BELPHEGOR_MAX_CONCURRENT must be at least 1");
    }
    return {};
  });

  assert.equal(await saveSettings(true), false);

  assert.deepEqual(
    calls.map((call) => `${call.method} ${call.url}`),
    ["POST /api/settings"],
  );
  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].isError, true);
  assert.match(toasts[0].message, /must be at least 1/);
  assert.doesNotMatch(toasts[0].message, /saved|Restarting/i);
});

test("a restart request failure reports settings saved but not restarted", async () => {
  const { saveSettings, calls, toasts } = loadSettingsSave((call) => {
    if (call.url === "/api/settings" && call.method === "POST") {
      return { ok: true, restart_required: false, restart_keys: [] };
    }
    if (call.url === "/api/service") throw new Error("restart refused");
    return {};
  });

  assert.equal(await saveSettings(true), false);

  assert.deepEqual(
    calls.map((call) => `${call.method} ${call.url}`),
    ["POST /api/settings", "POST /api/service"],
  );
  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].isError, true);
  assert.match(toasts[0].message, /Settings saved/);
  assert.match(toasts[0].message, /restart request failed/i);
  assert.match(toasts[0].message, /restart refused/);
  assert.doesNotMatch(toasts[0].message, /Restarting bridge/);
});
