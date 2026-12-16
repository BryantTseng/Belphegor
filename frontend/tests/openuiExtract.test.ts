import test from "node:test";
import assert from "node:assert/strict";

import { extractOpenUiBlocks } from "../src/openui/extract.ts";

test("no OpenUI blocks leaves HTML unchanged", () => {
  const html = '<p>Report</p><pre><code class="lang-js">const x = 1;</code></pre>';
  assert.deepEqual(extractOpenUiBlocks(html), { blocks: [], html });
  assert.deepEqual(extractOpenUiBlocks(""), { blocks: [], html: "" });
});

test("extracts an OpenUI block and decodes Rust HTML entities", () => {
  const html =
    '<p>Before</p><pre><code class="lang-openui">root = Report(&quot;A &amp; B&quot;, &lt;ok&gt;, [])</code></pre><p>After</p>';
  assert.deepEqual(extractOpenUiBlocks(html), {
    blocks: ['root = Report("A & B", <ok>, [])'],
    html: "<p>Before</p><p>After</p>",
  });
});

test("decodes apostrophe entities and does not double-decode", () => {
  const html = '<pre><code class="lang-openui">it&#x27;s &amp;lt;fine&amp;gt;</code></pre>';
  assert.deepEqual(extractOpenUiBlocks(html), {
    blocks: ["it's &lt;fine&gt;"],
    html: "",
  });
});

test("extracts multiple OpenUI blocks and preserves surrounding HTML", () => {
  const html =
    '<pre><code class="lang-openui">root = Report(&quot;One&quot;, &quot;ok&quot;, [])</code></pre>' +
    "<p>Middle</p>" +
    '<pre><code class="lang-openui">root = Report(&quot;Two&quot;, &quot;warn&quot;, [])</code></pre>';
  assert.deepEqual(extractOpenUiBlocks(html), {
    blocks: [
      'root = Report("One", "ok", [])',
      'root = Report("Two", "warn", [])',
    ],
    html: "<p>Middle</p>",
  });
});

test("strips invalid OpenUI source from HTML so raw DSL never remains", () => {
  const html =
    '<p>Summary</p><pre><code class="lang-openui">not valid openui(</code></pre><p>Details</p>';
  assert.deepEqual(extractOpenUiBlocks(html), {
    blocks: ["not valid openui("],
    html: "<p>Summary</p><p>Details</p>",
  });
});

test("ignores pre blocks with other languages or classes", () => {
  const html =
    '<pre><code class="lang-openui2">x</code></pre>' +
    '<pre><code class="lang-json">{"a": 1}</code></pre>';
  assert.deepEqual(extractOpenUiBlocks(html), { blocks: [], html });
});
