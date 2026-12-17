//! Standalone report HTML page rendering.

use std::path::Path;

use serde_json::Value;

use crate::config::Config;
use crate::markdown::{
    html_escape, markdown_to_html, normalize_followups, normalize_pr_links, pr_link_label,
    render_inline,
};
use crate::page_theme::{BODY_FONT, FONT_FACE_CSS, THEME_COLOR_LIGHT, theme_css_all};
use crate::reports::{
    collapse_details_section, is_reader_first, report_attachments, strip_skills_footer,
};

const READER_FIRST_CSS: &str = concat!(
    "  .report-body details.kb-report-details { margin: .5rem 0 .75rem; }\n",
    "  .report-body details.kb-report-details > summary { cursor: pointer; color: var(--accent); font-weight: 600; }\n",
);

const TEMPLATE: &str = r####"<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>@@TITLE_ESC@@ — Report</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/static/favicon.ico" sizes="any">
<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
<link rel="manifest" href="/static/site.webmanifest">
<meta name="theme-color" content="@@THEME_COLOR@@">
<script src="/static/theme.js"></script>
<style>
@@FONT_FACE_CSS@@
@@THEME_CSS@@
  * { box-sizing: border-box; }
  body { margin: 0; font: 16px/1.5 @@BODY_FONT@@; background: var(--bg); color: var(--text); }
  .wrap { max-width: 1120px; margin: 0 auto; padding: 24px; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 1rem;
            background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 20px; margin-bottom: 20px; }
  .header-actions { display: flex; align-items: center; gap: .6rem; }
  .theme-toggle { display: inline-grid; place-items: center; width: 2rem; height: 2rem; padding: 0;
                   border-radius: 999px; background: var(--input); border: 1px solid var(--border);
                   color: var(--muted); cursor: pointer; }
  .theme-toggle:hover { border-color: var(--accent); color: var(--text); }
  .theme-toggle:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  .theme-toggle svg { width: 1.05rem; height: 1.05rem; }
  .theme-toggle .icon-moon { display: none; }
  .theme-toggle.is-dark .icon-sun { display: none; }
  .theme-toggle.is-dark .icon-moon { display: block; }
  h1 { margin: 0 0 .5rem; font-size: 1.25rem; }
  .meta { display: flex; flex-wrap: wrap; gap: .45rem; align-items: center; }
  .badge, .pill { font-size: .72rem; padding: 2px 9px; border-radius: 999px; font-weight: 600; }
  .badge-input { background: color-mix(in srgb, var(--yellow) 18%, transparent); color: var(--yellow); border: 1px solid color-mix(in srgb, var(--yellow) 45%, transparent); }
  .badge-done { background: color-mix(in srgb, var(--green) 18%, transparent); color: var(--green); border: 1px solid color-mix(in srgb, var(--green) 45%, transparent); }
  .pill { background: var(--input); color: var(--muted); border: 1px solid var(--border); font-weight: 500; }
  .btn-link { color: var(--accent); text-decoration: none; font-weight: 600; white-space: nowrap; }
  .grid { display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(280px, 1fr); gap: 20px; align-items: start; }
  @media (max-width: 900px) { .grid { grid-template-columns: 1fr; } }
  .report-body { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px;
                  overflow-x: auto; font-size: .86rem; line-height: 1.55; }
@@READER_FIRST_CSS@@  .report-body h1, .report-body h2 { font-size: 1.1rem; margin: 1rem 0 .45rem; border-bottom: 1px solid var(--border); padding-bottom: .2rem; }
  .report-body h3, .report-body h4 { font-size: .98rem; margin: .9rem 0 .35rem; }
  .report-body h1:first-child, .report-body h2:first-child { margin-top: 0; }
  .report-body p { margin: 0 0 .5rem; }
  .report-body ul, .report-body ol { margin: .5rem 0; padding-left: 1.4rem; }
  .report-body li { margin: .25rem 0; }
  .report-body a { color: var(--accent); }
  .report-body img { max-width: 100%; height: auto; border-radius: 6px; }
  .report-body code { font-family: var(--mono); background: var(--input); padding: 1px 4px; border-radius: 4px; font-size: .8em; }
  .report-body pre { background: var(--input); border: 1px solid var(--border); padding: 10px 12px; border-radius: 8px;
                      max-height: 420px; overflow: auto; }
  .report-body pre code { background: none; padding: 0; }
  .report-body blockquote { margin: .6rem 0; padding: .4rem .9rem; border-left: 3px solid var(--accent);
                             background: color-mix(in srgb, var(--md-primary) 8%, transparent); color: var(--muted); }
  .report-body hr { border: 0; border-top: 1px solid var(--border); margin: 1rem 0; }
  .table-wrap { overflow-x: auto; margin: .75rem 0; }
  table { width: 100%; border-collapse: collapse; font-size: .82rem; }
  th, td { text-align: left; padding: 6px 8px; border: 1px solid var(--border); vertical-align: top; }
  th { background: var(--input); font-weight: 600; }
  .panel { position: sticky; top: 1rem; background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px; }
  .panel.access-panel { position: static; margin-bottom: 14px; }
  .access-items { display: flex; flex-wrap: wrap; gap: .4rem; margin-bottom: .55rem; }
  .access-items code { background: var(--input); border: 1px solid var(--border); border-radius: 6px; padding: 1px 6px; font-family: var(--mono); font-size: .8rem; }
  .access-actions { display: flex; flex-wrap: wrap; gap: .5rem; margin-top: .75rem; }
  .access-actions form { margin: 0; }
  .panel h3 { margin: 0 0 .8rem; font-size: 1rem; }
  .panel-hint { color: var(--muted); font-size: .82rem; margin: -.25rem 0 .7rem; }
  .panel-hint.below-field { margin: .35rem 0 .7rem; }
  .q-card { background: var(--input); border: 1px solid var(--border); border-radius: 10px; padding: 10px; margin-bottom: 10px; }
  .q-title { display: flex; gap: .6rem; align-items: flex-start; font-weight: 600; margin-bottom: .5rem; }
  .q-num { flex: 0 0 auto; width: 1.4rem; height: 1.4rem; border-radius: 999px; background: var(--accent); color: var(--md-on-primary);
            display: inline-grid; place-items: center; font-size: .76rem; }
  .q-opts { display: flex; flex-direction: column; gap: .4rem; }
  .opt { display: flex; gap: .5rem; align-items: flex-start; cursor: pointer; padding: .35rem .45rem; border-radius: 6px; }
  .opt:hover { background: color-mix(in srgb, var(--md-on-surface) 6%, transparent); }
  .opt input { margin-top: 3px; }
  .opt input[type="radio"], .opt input[type="checkbox"] { width: auto; padding: 0; accent-color: var(--accent); }
  .rec-tag { font-size: .66rem; background: color-mix(in srgb, var(--green) 20%, transparent); color: var(--green); padding: 1px 6px;
              border-radius: 999px; margin-left: .35rem; font-weight: 600; }
  .note-input, textarea { width: 100%; margin-top: .3rem; background: var(--input); color: var(--text);
                           border: 1px solid var(--border); border-radius: 8px; padding: 7px 9px;
                           font: inherit; font-size: .82rem; }
  .note-input:focus, textarea:focus { outline: none; border-color: var(--accent); }
  .actions { display: flex; flex-wrap: wrap; gap: .6rem; margin-top: 1rem; }
  button { font: inherit; font-size: .88rem; font-weight: 500; padding: 8px 14px; border: 1px solid var(--border);
            border-radius: 8px; background: var(--input); color: var(--text); cursor: pointer; }
  button:hover { border-color: var(--accent); }
  button:focus-visible, a:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  .btn-primary { background: var(--md-primary); border-color: var(--md-primary); color: var(--md-on-primary); }
  .btn-secondary { background: var(--md-surface-container-high); }
  .btn-success { background: var(--green); border-color: var(--green); color: var(--md-on-primary); }
  .flash { margin-bottom: 14px; padding: 10px 14px; border-radius: 10px; border: 1px solid color-mix(in srgb, var(--green) 45%, transparent);
            background: color-mix(in srgb, var(--green) 18%, transparent); color: var(--green); font-size: .84rem; }
  .mermaid-wrap { background: var(--input); border: 1px solid var(--border); border-radius: 10px; padding: 10px; margin: .85rem 0; overflow-x: auto; }
  .mermaid-wrap pre.mermaid { background: none; border: 0; margin: 0; padding: 0; }
  .diagram-wrap { background: var(--input); border: 1px solid var(--border); border-radius: 10px; padding: 10px; margin: .85rem 0; overflow-x: auto; }
  .diagram-wrap img { max-width: 100%; height: auto; display: block; }
  .att-section, .pr-section, .followup-section { margin-top: 1.25rem; padding-top: 1rem; border-top: 1px solid var(--border); }
  .pr-section h3, .followup-section h3 { font-size: .95rem; margin: 0 0 .5rem; }
  .pr-list, .followup-list { margin: 0; padding-left: 1.3rem; }
  .pr-list li, .followup-list li { margin: .25rem 0; word-break: break-word; }
  .pr-list a { color: var(--accent); }
  .pr-state { margin-left: .4rem; padding: 0 .4rem; border: 1px solid var(--border); border-radius: 999px;
               color: var(--muted); font-size: .72rem; letter-spacing: .03em; }
  .pr-state-open { color: var(--green); border-color: color-mix(in srgb, var(--green) 45%, transparent); }
  .pr-branch { margin-left: .45rem; color: var(--muted); font-family: ui-monospace, monospace; font-size: .78rem; }
  .pr-more { margin-top: .4rem; }
  .pr-more summary { cursor: pointer; color: var(--muted); font-size: .84rem; }
  .att-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: 10px; margin-top: .6rem; }
  .att-card { margin: 0; background: var(--input); border: 1px solid var(--border); border-radius: 8px; padding: 8px; }
  .att-card img { width: 100%; height: auto; border-radius: 6px; display: block; }
  .att-card figcaption { font-size: .74rem; color: var(--muted); margin-top: 5px; word-break: break-word; }
  /* Click-to-zoom lightbox for body images, diagrams, mermaid and attachments.
     .report-body img also covers .diagram-wrap img (a descendant of the body). */
  .report-body img, .diagram-img, .mermaid-wrap svg, .att-card img { cursor: zoom-in; }
  .report-body img:hover, .diagram-img:hover, .mermaid-wrap svg:hover, .att-card img:hover { outline: 2px solid var(--accent); outline-offset: 2px; }
  #lightbox { position: fixed; inset: 0; z-index: 1000; display: none; overflow: hidden;
               background: color-mix(in srgb, var(--md-scrim) 90%, transparent);
               -webkit-backdrop-filter: blur(2px); backdrop-filter: blur(2px); touch-action: none; }
  #lightbox.open { display: block; }
  #lightbox-stage { position: absolute; inset: 0; display: grid; place-items: center; cursor: grab; }
  #lightbox-stage.dragging { cursor: grabbing; }
  #lightbox-stage img, #lightbox-stage svg { max-width: 92vw; max-height: 88vh; transform-origin: center center;
               user-select: none; -webkit-user-drag: none; background: #fff; border-radius: 8px; }
  /* The viewer is intentionally always dark: a fixed white matte keeps
     transparent PNGs/SVGs visible inside the always-black scrim, matching the
     board lightbox. The scrim itself stays the --md-scrim token. */
  #lightbox-close { position: absolute; top: 1rem; right: 1.2rem; z-index: 2; font-size: 1.5rem; line-height: 1;
               width: 2.6rem; height: 2.6rem; padding: 0; color: #fff; cursor: pointer; border-radius: 50%;
               background: rgba(255, 255, 255, .12); border: 1px solid rgba(255, 255, 255, .28); }
  #lightbox-close:hover { background: rgba(255, 255, 255, .24); }
  #lightbox-hint { position: absolute; bottom: 1rem; left: 50%; transform: translateX(-50%); z-index: 2;
               color: #fff; font-size: .82rem; padding: .35rem .8rem; border-radius: 999px;
               background: color-mix(in srgb, var(--md-scrim) 45%, transparent); pointer-events: none; white-space: nowrap; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>@@TITLE_ESC@@</h1>
      <div class="meta">@@META_BITS@@</div>
    </div>
    <div class="header-actions">
      <a class="btn-link" href="@@CARD_URL_ESC@@">← Back to card</a>
      <button id="report-theme-toggle" class="theme-toggle" type="button" aria-label="Switch to dark theme" aria-pressed="false">
        <svg class="icon-sun" viewBox="0 0 24 24" aria-hidden="true" focusable="false" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>
        <svg class="icon-moon" viewBox="0 0 24 24" aria-hidden="true" focusable="false" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3a7 7 0 0 0 9.79 9.79z"/></svg>
      </button>
    </div>
  </header>
  @@FLASH_HTML@@
  <div class="grid">
    <section class="report-body">@@BODY_HTML@@@@PR_HTML@@@@FOLLOWUP_HTML@@@@ATT_HTML@@</section>
    <aside>@@PANEL_HTML@@</aside>
  </div>
</div>
<script type="module">
  // ---- click-to-zoom lightbox for body images, diagrams & attachments ----
  // Registered before the Mermaid CDN import: a slow/offline CDN must not delay
  // zoom wiring (and a module's top-level await would otherwise block it).
  (() => {
    const overlay = document.getElementById('lightbox');
    const stage = document.getElementById('lightbox-stage');
    if (!overlay || !stage) return;
    const hitSelector = '.report-body img, .diagram-img, .mermaid-wrap svg, .att-card img';
    let scale = 1, tx = 0, ty = 0, dragging = false, moved = false;
    let startX = 0, startY = 0, originX = 0, originY = 0;

    const apply = () => {
      stage.style.transform = 'translate(' + tx + 'px,' + ty + 'px) scale(' + scale + ')';
    };
    const open = (node) => {
      stage.replaceChildren();
      if (node.tagName && node.tagName.toLowerCase() === 'svg') {
        stage.appendChild(node.cloneNode(true));
      } else {
        const img = document.createElement('img');
        img.src = node.currentSrc || node.src;   // read the clicked node's own src
        img.alt = node.alt || 'diagram';
        stage.appendChild(img);
      }
      scale = 1; tx = 0; ty = 0; apply();
      overlay.classList.add('open');
    };
    const close = () => {
      overlay.classList.remove('open');
      stage.replaceChildren();
    };

    // Delegated on document: mermaid SVGs and re-rendered content need no rebinding.
    document.addEventListener('click', (e) => {
      const hit = e.target.closest ? e.target.closest(hitSelector) : null;
      if (hit && !overlay.contains(hit)) {
        // Modified / middle clicks keep the anchor's native open-in-new-tab.
        if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        e.preventDefault();   // don't follow the attachment <a> wrapper
        e.stopPropagation();
        open(hit);
        return;
      }
      if (overlay.classList.contains('open') && (e.target === overlay || e.target === stage)) {
        close();
      }
    }, true);

    document.addEventListener('keydown', (e) => {
      if (!overlay.classList.contains('open')) return;
      if (e.key === 'Escape') { close(); return; }
      const tag = (e.target && e.target.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select' ||
          (e.target && e.target.isContentEditable)) return;
      if (e.key === '+' || e.key === '=' || e.key === '-' || e.key === '_') {
        e.preventDefault();
        const zoomIn = e.key === '+' || e.key === '=';
        scale = Math.min(8, Math.max(.2, scale * (zoomIn ? 1.15 : 1 / 1.15)));
        apply();
      } else if (e.key === '0') {
        e.preventDefault();
        scale = 1; tx = 0; ty = 0; apply();
      }
    });

    overlay.addEventListener('click', (e) => {
      if (e.target.closest && e.target.closest('#lightbox-close')) close();
    });

    overlay.addEventListener('wheel', (e) => {
      if (!overlay.classList.contains('open')) return;
      e.preventDefault();
      scale = Math.min(8, Math.max(.2, scale * (e.deltaY < 0 ? 1.15 : 1 / 1.15)));
      apply();
    }, { passive: false });

    stage.addEventListener('click', (e) => {
      if (!overlay.classList.contains('open')) return;
      if (moved) { moved = false; return; }   // a pan, not a tap
      scale = scale > 1.05 ? 1 : 2;             // fit <-> ~2x
      tx = 0; ty = 0; apply();
    });

    stage.addEventListener('mousedown', (e) => {
      dragging = true; moved = false;
      originX = e.clientX; originY = e.clientY;
      startX = e.clientX - tx; startY = e.clientY - ty;
      stage.classList.add('dragging');
      e.preventDefault();
    });
    window.addEventListener('mousemove', (e) => {
      if (!dragging) return;
      tx = e.clientX - startX; ty = e.clientY - startY;
      // Compare against the press origin: absolute tx/ty would stay "moved"
      // after any pan and permanently break the fit <-> 2x toggle.
      if (Math.abs(e.clientX - originX) > 3 || Math.abs(e.clientY - originY) > 3) moved = true;
      apply();
    });
    window.addEventListener('mouseup', () => {
      dragging = false;
      stage.classList.remove('dragging');
    });
  })();

  // ---- Ctrl/Cmd+Enter in a free-reply textarea sends the primary action ----
  // Delegated on document: the panel is static today, but this keeps working
  // if the report page ever re-renders its form. Plain Enter is untouched.
  document.addEventListener('keydown', (e) => {
    const el = e.target;
    if (!el || el.tagName !== 'TEXTAREA' || el.getAttribute('name') !== 'free_reply_text') return;
    if (e.key !== 'Enter' || !(e.ctrlKey || e.metaKey)) return;
    const form = el.form;
    if (!form) return;
    e.preventDefault();
    const primary = form.querySelector('button[name="action"][value="free_reply"]');
    // No primary free-reply button, no shortcut: falling back to a bare
    // requestSubmit() would post a blank `action=submit` on a future form.
    if (!primary) return;
    form.requestSubmit(primary);
  });

  // ---- theme toggle (mirrors console/static/theme.js) ----
  (() => {
    const btn = document.getElementById('report-theme-toggle');
    if (!btn) return;
    const sync = () => {
      const dark = document.documentElement.dataset.theme === 'dark';
      btn.setAttribute('aria-pressed', dark ? 'true' : 'false');
      btn.setAttribute('aria-label', dark ? 'Switch to light theme' : 'Switch to dark theme');
      btn.classList.toggle('is-dark', dark);
    };
    sync();
    btn.addEventListener('click', () => {
      if (window.belphegorTheme && typeof window.belphegorTheme.toggle === 'function') {
        window.belphegorTheme.toggle();
      } else {
        // Fallback when /static/theme.js did not load: mirror its contract.
        const root = document.documentElement;
        const next = root.dataset.theme === 'dark' ? 'light' : 'dark';
        root.dataset.theme = next;
        root.style.colorScheme = next;
        try { localStorage.setItem('belphegor.theme', next); } catch (_) {}
        window.dispatchEvent(new CustomEvent('belphegor:theme', {
          detail: { theme: next },
        }));
      }
      sync();
    });
    window.addEventListener('belphegor:theme', sync);
  })();

  if (document.querySelector('.mermaid')) {
    try {
      const { default: mermaid } = await import('https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs');
      const themeFor = () => (document.documentElement.dataset.theme === 'dark' ? 'dark' : 'default');
      mermaid.initialize({ startOnLoad: false, theme: themeFor() });
      const nodes = Array.from(document.querySelectorAll('pre.mermaid'));
      // Keep the original diagram source so a scheme change can re-render it.
      for (const node of nodes) {
        if (node.dataset.src === undefined) node.dataset.src = node.textContent;
      }
      const render = async () => {
        for (const node of nodes) {
          node.removeAttribute('data-processed');
          // The saved source is escaped text; use textContent so agent-authored
          // markdown cannot be re-parsed as HTML (and entities/`<br>` stay intact).
          node.textContent = node.dataset.src;
        }
        await mermaid.run({ querySelector: 'pre.mermaid' });
      };
      // Serialize renders and coalesce bursty theme events into one re-render.
      let chain = Promise.resolve();
      let queued = false;
      const queueRender = () => {
        if (queued) return;
        queued = true;
        chain = chain.then(() => {
          queued = false;
          mermaid.initialize({ startOnLoad: false, theme: themeFor() });
          return render();
        }).catch(() => {});
      };
      queueRender();
      window.addEventListener('belphegor:theme', queueRender);
    } catch (_) { /* offline fallback: raw <pre class="mermaid"> stays visible */ }
  }
</script>
<div id="lightbox" class="lightbox" role="dialog" aria-modal="true" aria-label="Diagram viewer">
  <button id="lightbox-close" type="button" aria-label="Close">&times;</button>
  <div id="lightbox-stage"></div>
  <div id="lightbox-hint">Scroll or +/- to zoom · drag to pan · Esc to close</div>
</div>
@@CLOSE_SCRIPT@@
</body>
</html>"####;

fn json_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

fn value_text(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(number) => number.to_string(),
        Value::String(text) => text.clone(),
        other => other.to_string(),
    }
}

fn str_truthy(value: Option<&Value>, default: &str) -> String {
    match value {
        Some(value) if json_truthy(value) => value_text(value),
        _ => default.to_string(),
    }
}

fn safe_sidecar_id(text: &str) -> bool {
    !text.is_empty()
        && text.len() <= 128
        && text
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

fn default_reports_dir() -> std::path::PathBuf {
    let raw = std::env::var("BELPHEGOR_STATE_ROOT")
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| "~/.local/share/belphegor".to_string());
    let expanded = if let Some(rest) = raw.strip_prefix("~/") {
        std::env::var("HOME")
            .map(|home| Path::new(&home).join(rest))
            .unwrap_or_else(|_| std::path::PathBuf::from(&raw))
    } else {
        std::path::PathBuf::from(&raw)
    };
    expanded.join("reports")
}

fn pr_number(link: &Value) -> Option<i64> {
    match link.get("number") {
        Some(Value::Number(number)) => number.as_i64(),
        Some(Value::String(text)) => {
            let trimmed = text.trim();
            if !trimmed.is_empty() && trimmed.bytes().all(|byte| byte.is_ascii_digit()) {
                trimmed.parse::<i64>().ok()
            } else {
                None
            }
        }
        _ => None,
    }
}

fn pr_sort_key(link: &Value) -> (u8, u8, i64) {
    let open = link
        .get("state")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_lowercase()
        == "open";
    let number = pr_number(link);
    (
        if open { 0 } else { 1 },
        if number.is_some() { 0 } else { 1 },
        -number.unwrap_or(0),
    )
}

fn pr_dedupe_key(link: &Value) -> String {
    let repo = link
        .get("repo")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let number = link.get("number").filter(|value| {
        !value.is_null() && !(matches!(value, Value::String(text) if text.is_empty()))
    });
    if !repo.is_empty()
        && let Some(number) = number
    {
        let number_text = match number {
            Value::String(text) => text.clone(),
            other => other.to_string(),
        };
        return format!("{repo}#{number_text}");
    }
    link.get("url")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string()
}

fn pr_anchor(link: &Value) -> String {
    let url = link.get("url").and_then(Value::as_str).unwrap_or("");
    format!(
        "<a href=\"{}\" target=\"_blank\" rel=\"noopener noreferrer\">{}</a>",
        html_escape(url),
        html_escape(&pr_link_label(link))
    )
}

fn merged_pr_links(report: &Value, reports_dir: Option<&Path>) -> Vec<Value> {
    let saved = normalize_pr_links(report.get("pr_links").unwrap_or(&Value::Null));
    let has_pr_sync = report
        .as_object()
        .is_some_and(|map| map.contains_key("pr_sync"));
    if !has_pr_sync {
        return saved;
    }
    let task_id = str_truthy(report.get("task_id"), "");
    let task_id = task_id.trim().to_string();
    if !safe_sidecar_id(&task_id) {
        return saved;
    }
    let owned;
    let dir = match reports_dir {
        Some(dir) => dir,
        None => {
            owned = default_reports_dir();
            owned.as_path()
        }
    };
    let sidecar = crate::reports::load_pr_link_state(dir, &task_id);
    let sidecar_links = normalize_pr_links(sidecar.get("links").unwrap_or(&Value::Null));
    let mut merged = saved.clone();
    let mut seen: Vec<String> = saved
        .iter()
        .filter_map(|link| link.get("url").and_then(Value::as_str).map(str::to_string))
        .collect();
    for link in sidecar_links {
        let Some(url) = link.get("url").and_then(Value::as_str) else {
            continue;
        };
        if seen.iter().any(|seen_url| seen_url == url) {
            continue;
        }
        seen.push(url.to_string());
        merged.push(link);
    }
    merged
}

fn is_attachment_image_name(name: &str) -> bool {
    let lower = name.to_lowercase();
    [".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"]
        .iter()
        .any(|ext| lower.ends_with(ext))
}

fn fence_open_line(stripped: &str) -> Option<(char, usize, &str)> {
    let ch = stripped.chars().next()?;
    if ch != '`' && ch != '~' {
        return None;
    }
    let count = stripped.chars().take_while(|c| *c == ch).count();
    if count < 3 {
        return None;
    }
    Some((ch, count, stripped[count..].trim()))
}

/// Standalone pages have no OpenUI renderer, so drop fenced ```openui blocks
/// instead of showing their DSL as a code block.
fn strip_openui_blocks(markdown: &str) -> String {
    let lines: Vec<&str> = markdown.lines().collect();
    let mut kept: Vec<&str> = Vec::new();
    let mut i = 0usize;
    while i < lines.len() {
        let Some((ch, count, info)) = fence_open_line(lines[i].trim()) else {
            kept.push(lines[i]);
            i += 1;
            continue;
        };
        let start = i;
        i += 1;
        while i < lines.len() {
            let stripped = lines[i].trim();
            let run = stripped.chars().take_while(|c| *c == ch).count();
            if run >= count && stripped[run..].trim().is_empty() {
                i += 1;
                break;
            }
            i += 1;
        }
        if !info.eq_ignore_ascii_case("openui") {
            kept.extend_from_slice(&lines[start..i]);
        }
    }
    kept.join("\n")
}

fn render_template(values: &[(&str, String)]) -> String {
    let mut out = String::with_capacity(TEMPLATE.len() + 2048);
    let mut rest = TEMPLATE;
    while let Some(pos) = rest.find("@@") {
        out.push_str(&rest[..pos]);
        let after = &rest[pos..];
        let Some(end) = after[2..].find("@@").map(|idx| idx + 4) else {
            out.push_str(after);
            return out;
        };
        let marker = &after[..end];
        if let Some((_, value)) = values.iter().find(|(key, _)| *key == marker) {
            out.push_str(value);
        } else {
            out.push_str(marker);
        }
        rest = &after[end..];
    }
    out.push_str(rest);
    out
}

/// Signed `/access` URLs for the standalone report page's pending request.
pub struct ReportAccessLinks {
    pub approve: String,
    pub deny: String,
}

/// Pending access request items and reason for a report, when still open.
pub(crate) fn pending_access(report: &Value, still_open: bool) -> Option<(Vec<String>, String)> {
    if !still_open {
        return None;
    }
    let mut items: Vec<String> = Vec::new();
    let mut reason = String::new();
    if let Some(access) = report.get("access").and_then(Value::as_object) {
        let open = access.get("still_open").is_none_or(json_truthy);
        if !open {
            return None;
        }
        if let Some(Value::Array(raw_items)) = access.get("items") {
            items = raw_items
                .iter()
                .map(|item| value_text(item).trim().to_string())
                .filter(|item| !item.is_empty())
                .collect();
        }
        reason = str_truthy(access.get("reason"), "");
    } else if let Some(Value::Array(raw_items)) = report.get("requested_access") {
        items = raw_items
            .iter()
            .map(|item| value_text(item).trim().to_string())
            .filter(|item| !item.is_empty())
            .collect();
        reason = str_truthy(report.get("access_reason"), "");
    }
    if items.is_empty() {
        None
    } else {
        Some((items, reason))
    }
}

fn fallback_attachment_url(url: &str, is_image: bool) -> String {
    if let Some(pos) = url.find("/attachments/") {
        let rest = &url[pos + "/attachments/".len()..];
        let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
        let id = &rest[..end];
        if !id.is_empty()
            && id
                .chars()
                .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
        {
            return if is_image {
                format!("/api/kanban/attachment?id={id}&inline=1")
            } else {
                format!("/api/kanban/attachment?id={id}")
            };
        }
    }
    if is_image && url.starts_with("/api/kanban/attachment?") {
        let (base, fragment) = match url.split_once('#') {
            Some((base, fragment)) => (base, Some(fragment)),
            None => (url, None),
        };
        let has_inline = base
            .split_once('?')
            .is_some_and(|(_, query)| query.split('&').any(|pair| pair == "inline=1"));
        if !has_inline {
            let sep = if base.contains('?') { '&' } else { '?' };
            let mut out = format!("{base}{sep}inline=1");
            if let Some(fragment) = fragment {
                out.push('#');
                out.push_str(fragment);
            }
            return out;
        }
    }
    url.to_string()
}

fn fallback_attachments(raw: Option<&Value>) -> Vec<Value> {
    let Some(Value::Array(items)) = raw else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for att in items {
        let Some(obj) = att.as_object() else {
            continue;
        };
        let name = str_truthy(obj.get("name"), "attachment");
        let url = str_truthy(obj.get("url"), "");
        let is_image =
            obj.get("is_image").is_some_and(json_truthy) || is_attachment_image_name(&name);
        let mut item = obj.clone();
        item.insert("name".into(), Value::String(name));
        item.insert(
            "url".into(),
            Value::String(fallback_attachment_url(&url, is_image)),
        );
        item.insert("is_image".into(), Value::Bool(is_image));
        out.push(Value::Object(item));
    }
    out
}

/// Render a report page for fixed inputs. The optional reports directory
/// controls sidecar loading for merged PR links.
pub fn render_report_page_with_dir(
    report: &Value,
    card_url: &str,
    still_open: bool,
    flash: &str,
    reports_dir: Option<&Path>,
) -> String {
    render_report_page_with_context(report, card_url, still_open, flash, reports_dir, None, None)
}

pub fn render_report_page_with_context(
    report: &Value,
    card_url: &str,
    still_open: bool,
    flash: &str,
    reports_dir: Option<&Path>,
    config: Option<&Config>,
    access_links: Option<&ReportAccessLinks>,
) -> String {
    let title = match report.get("title") {
        Some(value) if json_truthy(value) => value_text(value),
        _ => {
            let task_text = match report.get("task_id") {
                Some(value) => value_text(value),
                None => String::new(),
            };
            format!("Task #{task_text}")
        }
    };
    let status = str_truthy(report.get("status"), "NEEDS_INPUT");
    let mode = str_truthy(report.get("mode"), "");
    let agent_name = str_truthy(report.get("agent_name"), "Agent");
    let model = str_truthy(report.get("model"), "");
    let git_footer = str_truthy(report.get("git_footer"), "");
    let raw_md = strip_openui_blocks(&str_truthy(report.get("raw_markdown"), ""));
    let questions = report
        .get("questions")
        .filter(|value| json_truthy(value))
        .cloned()
        .unwrap_or(Value::Null);

    let badge_cls = if status == "DONE" {
        "badge-done"
    } else {
        "badge-input"
    };
    let badge_txt = if status == "DONE" {
        "Ready for Review"
    } else {
        "Needs Your Input"
    };
    let mut meta_bits = vec![format!(
        "<span class=\"badge {badge_cls}\">{}</span>",
        html_escape(badge_txt)
    )];
    if !mode.is_empty() {
        meta_bits.push(format!(
            "<span class=\"pill\">{}</span>",
            html_escape(&mode)
        ));
    }
    if !model.is_empty() {
        meta_bits.push(format!(
            "<span class=\"pill\">{} · {}</span>",
            html_escape(&agent_name),
            html_escape(&model)
        ));
    }
    if !git_footer.is_empty() {
        meta_bits.push(format!(
            "<span class=\"pill\">{}</span>",
            html_escape(&git_footer)
        ));
    }
    let meta_bits = meta_bits.concat();

    let flash_html = if flash.is_empty() {
        String::new()
    } else {
        format!(
            "<div class=\"flash\">{} You can close this tab.</div>",
            html_escape(flash)
        )
    };
    let close_script = if flash.is_empty() {
        String::new()
    } else {
        "<script>setTimeout(() => { try { window.close(); } catch (_) {} }, 1500);</script>"
            .to_string()
    };
    let reader_first = is_reader_first(report);
    let raw_body_html = markdown_to_html(strip_skills_footer(&raw_md));
    let body_html = if reader_first {
        collapse_details_section(&raw_body_html)
    } else {
        raw_body_html
    };
    let mut visible_prs: Vec<Value> = merged_pr_links(report, reports_dir)
        .into_iter()
        .filter(|link| {
            let url = link.get("url").and_then(Value::as_str).unwrap_or("");
            !raw_md.contains(url)
        })
        .collect();
    visible_prs.sort_by_key(pr_sort_key);
    let mut pr_links: Vec<Value> = Vec::new();
    let mut seen_keys: Vec<String> = Vec::new();
    for link in visible_prs {
        let key = pr_dedupe_key(&link);
        if seen_keys.iter().any(|seen| seen == &key) {
            continue;
        }
        seen_keys.push(key);
        pr_links.push(link);
    }
    let pr_html = if pr_links.is_empty() {
        String::new()
    } else {
        let primary = &pr_links[0];
        let mut meta = String::new();
        let state = primary
            .get("state")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !state.is_empty() {
            let mut state_cls: String = state
                .to_lowercase()
                .chars()
                .filter(|ch| {
                    ch.is_ascii_lowercase() || ch.is_ascii_digit() || *ch == '_' || *ch == '-'
                })
                .collect();
            if state_cls.is_empty() {
                state_cls.push_str("unknown");
            }
            meta.push_str(&format!(
                " <span class=\"pr-state pr-state-{}\">{}</span>",
                html_escape(&state_cls),
                html_escape(state)
            ));
        }
        let branch = primary
            .get("branch")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !branch.is_empty() {
            meta.push_str(&format!(
                " <span class=\"pr-branch\">{}</span>",
                html_escape(branch)
            ));
        }
        let mut html = format!(
            "<div class=\"pr-section\"><h3>🔗 Pull requests</h3><ul class=\"pr-list\"><li class=\"pr-primary\">{}{}</li></ul>",
            pr_anchor(primary),
            meta
        );
        let older = &pr_links[1..];
        if !older.is_empty() {
            let noun = if older.len() == 1 {
                "pull request"
            } else {
                "pull requests"
            };
            let older_items: String = older
                .iter()
                .map(|link| format!("<li>{}</li>", pr_anchor(link)))
                .collect();
            html.push_str(&format!(
                "<details class=\"pr-more\"><summary>{} older {}</summary><ul class=\"pr-list\">{}</ul></details>",
                older.len(),
                noun,
                older_items
            ));
        }
        html.push_str("</div>");
        html
    };

    let followups = normalize_followups(report.get("followups").unwrap_or(&Value::Null));
    let followup_html = if followups.is_empty() {
        String::new()
    } else {
        let items: String = followups
            .iter()
            .map(|item| format!("<li>{}</li>", html_escape(item)))
            .collect();
        format!(
            "<div class=\"followup-section\"><h3>Follow-ups</h3><ul class=\"followup-list\">{items}</ul></div>"
        )
    };

    let attachments = match config {
        Some(config) => report_attachments(config, report.get("attachments")),
        None => fallback_attachments(report.get("attachments")),
    };
    let mut att_html = String::new();
    if !attachments.is_empty() {
        let mut cards = Vec::new();
        for att in &attachments {
            let Some(obj) = att.as_object() else { continue };
            let name = str_truthy(obj.get("name"), "attachment");
            let aurl = str_truthy(obj.get("url"), "");
            let is_img =
                obj.get("is_image").is_some_and(json_truthy) || is_attachment_image_name(&name);
            if is_img && !aurl.is_empty() {
                cards.push(format!(
                    "<figure class=\"att-card\"><a href=\"{}\" target=\"_blank\" rel=\"noopener\"><img src=\"{}\" alt=\"{}\" loading=\"lazy\"></a><figcaption>{}</figcaption></figure>",
                    html_escape(&aurl),
                    html_escape(&aurl),
                    html_escape(&name),
                    html_escape(&name)
                ));
            } else if !aurl.is_empty() {
                cards.push(format!(
                    "<a class=\"pill\" href=\"{}\" target=\"_blank\" rel=\"noopener\">📎 {}</a>",
                    html_escape(&aurl),
                    html_escape(&name)
                ));
            }
        }
        if !cards.is_empty() {
            att_html = format!(
                "<div class=\"att-section\"><h3>Attachments &amp; Visuals</h3><div class=\"att-grid\">{}</div></div>",
                cards.concat()
            );
        }
    }

    let access_html = match pending_access(report, still_open) {
        Some((items, reason)) => {
            let chips: String = items
                .iter()
                .map(|item| format!("<code>{}</code>", html_escape(item)))
                .collect();
            let why = if reason.is_empty() {
                String::new()
            } else {
                format!("<p class=\"panel-hint\">Why: {}</p>", html_escape(&reason))
            };
            let approve_label = if items.len() == 1 {
                format!("Approve {}", html_escape(&items[0]))
            } else {
                "Approve all".to_string()
            };
            let controls = if let Some(links) = access_links {
                format!(
                    "<div class=\"access-actions\"><form method=\"post\" action=\"{}\"><button type=\"submit\" class=\"btn-primary\">{approve_label}</button></form><form method=\"post\" action=\"{}\"><button type=\"submit\">Deny</button></form></div>",
                    html_escape(&links.approve),
                    html_escape(&links.deny),
                )
            } else {
                format!(
                    "<form method=\"post\"><div class=\"access-actions\"><button type=\"submit\" name=\"action\" value=\"approve\" class=\"btn-primary\">{approve_label}</button><button type=\"submit\" name=\"action\" value=\"deny\">Deny</button></div></form>"
                )
            };
            format!(
                "<div class=\"panel access-panel\"><h3>🔐 Access requested</h3><div class=\"access-items\">{chips}</div>{why}{controls}</div>"
            )
        }
        None => String::new(),
    };

    let panel_html = if !still_open {
        format!(
            "<div class=\"panel muted-panel\"><h3>Action status</h3><p>This report has already been answered or superseded by a newer comment.</p><p><a class=\"btn-link\" href=\"{}\">Back to card</a></p></div>",
            html_escape(card_url)
        )
    } else if questions.as_array().is_some_and(|items| !items.is_empty()) {
        let qs = questions.as_array().unwrap();
        let mut q_cards: Vec<String> = Vec::new();
        for (idx, q) in qs.iter().enumerate() {
            let Some(qobj) = q.as_object() else { continue };
            let qid_raw = qobj.get("id").map(value_text).unwrap_or_default();
            let qid = html_escape(&qid_raw);
            let qprompt = render_inline(&qobj.get("prompt").map(value_text).unwrap_or_default());
            let opts = qobj
                .get("options")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let multi = qobj.get("multi").is_some_and(json_truthy);
            let inp_type = if multi { "checkbox" } else { "radio" };
            let has_rec = opts
                .iter()
                .any(|o| o.get("recommended").is_some_and(json_truthy));
            let mut opt_html: Vec<String> = Vec::new();
            for (o_idx, opt) in opts.iter().enumerate() {
                let recommended = opt.get("recommended").is_some_and(json_truthy);
                let checked = if recommended || (!has_rec && o_idx == 0 && !multi) {
                    " checked"
                } else {
                    ""
                };
                let rec_badge = if recommended {
                    " <span class=\"rec-tag\">Recommended</span>"
                } else {
                    ""
                };
                let label = opt.get("label").map(value_text).unwrap_or_default();
                let val = html_escape(&label);
                opt_html.push(format!(
                    "<label class=\"opt\"><input type=\"{inp_type}\" name=\"{qid}\" value=\"{val}\"{checked}><span>{}{rec_badge}</span></label>",
                    render_inline(&label)
                ));
            }
            let placeholder = if opts.is_empty() {
                "Your answer..."
            } else {
                "Optional note or override..."
            };
            opt_html.push(format!(
                "<input class=\"note-input\" type=\"text\" name=\"{qid}_note\" placeholder=\"{placeholder}\">"
            ));
            q_cards.push(format!(
                "<div class=\"q-card\"><div class=\"q-title\"><span class=\"q-num\">{}</span><div>{qprompt}</div></div><div class=\"q-opts\">{}</div></div>",
                idx + 1,
                opt_html.concat()
            ));
        }
        format!(
            "<form method=\"post\" class=\"panel\"><h3>Your Decisions</h3><p class=\"panel-hint\">Submitting answers does not approve implementation.</p>{}<div class=\"actions\"><button type=\"submit\" name=\"action\" value=\"submit\" class=\"btn-secondary\" style=\"order:2\">Submit Answers Only</button><button type=\"submit\" name=\"action\" value=\"proceed\" class=\"btn-primary\" style=\"order:1\">Approve &amp; Implement</button><button type=\"submit\" name=\"action\" value=\"proceed_defaults\" class=\"btn-secondary\" style=\"order:3\">Use Defaults &amp; Implement</button></div></form>",
            q_cards.concat()
        )
    } else if status == "DONE" {
        "<form method=\"post\" class=\"panel\"><h3>Review Actions</h3><textarea name=\"free_reply_text\" rows=\"3\" placeholder=\"Optional feedback or follow-up instructions...\"></textarea><p class=\"panel-hint below-field\">Ctrl/Cmd+Enter to send.</p><div class=\"actions\"><button type=\"submit\" name=\"action\" value=\"free_reply\" class=\"btn-primary\">Post Follow-up</button><button type=\"submit\" name=\"action\" value=\"audit\" class=\"btn-secondary\">🔍 Run Audit</button><button type=\"submit\" name=\"action\" value=\"mark_done\" class=\"btn-success\">✅ Mark Done</button></div></form>".to_string()
    } else {
        "<form method=\"post\" class=\"panel\"><h3>Reply &amp; Resume</h3><p class=\"panel-hint\">No structured <code>QUESTIONS:</code> block was found in this report, so there are no quick options. Reply below and the agent will resume.</p><textarea name=\"free_reply_text\" rows=\"4\" placeholder=\"Type your reply (or leave blank to proceed)...\"></textarea><p class=\"panel-hint below-field\">Ctrl/Cmd+Enter to send.</p><div class=\"actions\"><button type=\"submit\" name=\"action\" value=\"free_reply\" class=\"btn-primary\">Send Reply &amp; Resume</button></div></form>".to_string()
    };

    let values = vec![
        ("@@TITLE_ESC@@", html_escape(&title)),
        ("@@THEME_COLOR@@", THEME_COLOR_LIGHT.to_string()),
        ("@@FONT_FACE_CSS@@", FONT_FACE_CSS.to_string()),
        ("@@THEME_CSS@@", theme_css_all("  ")),
        ("@@BODY_FONT@@", BODY_FONT.to_string()),
        ("@@META_BITS@@", meta_bits),
        ("@@CARD_URL_ESC@@", html_escape(card_url)),
        ("@@FLASH_HTML@@", flash_html),
        (
            "@@READER_FIRST_CSS@@",
            if reader_first {
                READER_FIRST_CSS.to_string()
            } else {
                String::new()
            },
        ),
        ("@@BODY_HTML@@", body_html),
        ("@@PR_HTML@@", pr_html),
        ("@@FOLLOWUP_HTML@@", followup_html),
        ("@@ATT_HTML@@", att_html),
        ("@@PANEL_HTML@@", format!("{access_html}{panel_html}")),
        ("@@CLOSE_SCRIPT@@", close_script),
    ];
    render_template(&values)
}

pub fn render_report_page(report: &Value, card_url: &str, still_open: bool, flash: &str) -> String {
    render_report_page_with_dir(report, card_url, still_open, flash, None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn renders_questions_and_attachments() {
        let page = render_report_page(
            &json!({
                "task_id": "t1",
                "title": "Card 1",
                "status": "NEEDS_INPUT",
                "raw_markdown": "## TL;DR\nHello",
                "questions": [{
                    "id": "q1", "prompt": "Pick one",
                    "options": [{"label":"Alpha","recommended":true},{"label":"Beta","recommended":false}],
                    "multi": false
                }],
                "attachments": [{"name":"arch.png","url":"http://localhost:3000/att/arch.png"}]
            }),
            "http://localhost:3000/cards/t1",
            true,
            "",
        );
        assert!(page.contains("Approve &amp; Implement"));
        assert!(page.contains("Submit Answers Only"));
        assert!(page.contains("Use Defaults &amp; Implement"));
        assert!(page.contains("Submitting answers does not approve implementation."));
        assert!(page.contains("arch.png"));
        assert!(page.contains("Recommended"));
    }

    #[test]
    fn renders_pending_access_request_only_when_open() {
        let report = json!({
            "task_id": "t1",
            "title": "Card 1",
            "status": "NEEDS_INPUT",
            "raw_markdown": "Need access.",
            "questions": [],
            "access": {"items": ["gh"], "reason": "Need repo access.", "still_open": true}
        });
        let page = render_report_page(&report, "http://localhost/cards/t1", true, "");
        assert!(page.contains("Access requested"));
        assert!(page.contains("<code>gh</code>"));
        assert!(page.contains("Why: Need repo access."));
        assert!(page.contains("Approve gh"));
        assert!(page.contains(">Deny</button>"));

        let closed = render_report_page(&report, "http://localhost/cards/t1", false, "");
        assert!(!closed.contains("Access requested"));
        assert!(!closed.contains("Why: Need repo access."));

        let stale = json!({
            "task_id": "t1",
            "title": "Card 1",
            "status": "NEEDS_INPUT",
            "raw_markdown": "Need access.",
            "access": {"items": ["gh"], "reason": "Need repo access.", "still_open": false}
        });
        let stale_page = render_report_page(&stale, "http://localhost/cards/t1", true, "");
        assert!(!stale_page.contains("Access requested"));
    }

    #[test]
    fn renders_normalized_attachment_urls() {
        let dir = tempfile::tempdir().unwrap();
        let env = std::collections::HashMap::from([
            (
                "BELPHEGOR_BOARD_DB".to_string(),
                dir.path().join("board.sqlite3").display().to_string(),
            ),
            (
                "BELPHEGOR_STATE_ROOT".to_string(),
                dir.path().display().to_string(),
            ),
            (
                "BELPHEGOR_TASKS_ROOT".to_string(),
                dir.path().join("tasks").display().to_string(),
            ),
        ]);
        let config = Config::resolve(&env, &dir.path().join("absent.toml"));
        let report = json!({
            "task_id": "t1",
            "title": "Card 1",
            "status": "DONE",
            "raw_markdown": "Done.",
            "attachments": [
                {"name": "pic.png", "url": "/attachments/1700000000000000015/download/pic.png"}
            ]
        });
        for page in [
            render_report_page(&report, "http://localhost/cards/t1", true, ""),
            render_report_page_with_context(
                &report,
                "http://localhost/cards/t1",
                true,
                "",
                None,
                Some(&config),
                None,
            ),
        ] {
            assert!(
                page.contains("src=\"/api/kanban/attachment?id=1700000000000000015&amp;inline=1\"")
            );
            assert!(!page.contains("/attachments/"));
        }
    }

    #[test]
    fn single_pr_renders_primary_without_details() {
        let url = "https://github.com/o/r/pull/2";
        let page = render_report_page(
            &json!({
                "task_id": "t-pr-single",
                "title": "One PR",
                "status": "DONE",
                "raw_markdown": "Done.",
                "questions": [],
                "pr_links": [{"url": url, "repo": "o/r", "number": 2}]
            }),
            "http://localhost:3000/cards/t-pr-single",
            true,
            "",
        );
        assert!(page.contains("class=\"pr-primary\""));
        assert!(page.contains(&format!("href=\"{url}\"")));
        assert!(!page.contains("<details"));
    }

    #[test]
    fn many_prs_order_dedupe_and_collapse_older() {
        let page = render_report_page(
            &json!({
                "task_id": "t-pr-many",
                "title": "Many PRs",
                "status": "DONE",
                "raw_markdown": "Done.",
                "questions": [],
                "pr_links": [
                    {"url": "https://github.com/o/r/pull/1", "repo": "o/r", "number": 1, "state": "merged"},
                    {"url": "https://github.com/o/r/pull/9", "repo": "o/r", "number": 9, "state": "open", "branch": "fix-it"},
                    {"url": "https://github.com/o/r/pull/4", "repo": "o/r", "number": 4, "state": "merged"},
                    {"url": "https://github.com/o/r/pull/9?dup", "repo": "o/r", "number": 9, "state": "open"},
                    {"url": "https://github.com/o/r/compare/x", "repo": "o/r"}
                ]
            }),
            "http://localhost:3000/cards/t-pr-many",
            true,
            "",
        );
        assert!(page.contains("<li class=\"pr-primary\">"));
        assert!(page.contains("href=\"https://github.com/o/r/pull/9\""));
        assert!(!page.contains("pull/9?dup"));
        assert!(page.contains("<span class=\"pr-state pr-state-open\">open</span>"));
        assert!(page.contains("<span class=\"pr-branch\">fix-it</span>"));
        assert!(page.contains("<details class=\"pr-more\">"));
        assert!(page.contains("3 older pull requests"));
        assert!(page.find("pull/4") < page.find("pull/1"));
        assert!(page.find("pull/1") < page.find("/compare/x"));
    }

    #[test]
    fn pr_fields_are_html_escaped() {
        let page = render_report_page(
            &json!({
                "task_id": "t-pr-esc",
                "title": "Esc",
                "status": "DONE",
                "raw_markdown": "Done.",
                "questions": [],
                "pr_links": [
                    {"url": "https://github.com/o/r/pull/5", "repo": "o/r", "number": 5,
                     "state": "open<x>", "branch": "feat<&\"x>", "label": "<img src=x onerror=alert(1)>"}
                ]
            }),
            "http://localhost:3000/cards/t-pr-esc",
            true,
            "",
        );
        assert!(!page.contains("<img src=x"));
        assert!(page.contains("&lt;img src=x onerror=alert(1)&gt;"));
        assert!(page.contains("pr-state-openx"));
        assert!(page.contains("feat&lt;&amp;&quot;x&gt;"));
    }

    #[test]
    fn hides_legacy_skills_footer_in_body() {
        let page = render_report_page_with_dir(
            &json!({
                "task_id": "t1",
                "title": "Card 1",
                "status": "DONE",
                "raw_markdown": "## TL;DR\nHello\n\n*Skills used: none*"
            }),
            "http://localhost:3000/cards/t1",
            false,
            "",
            None,
        );
        assert!(page.contains("TL;DR"));
        assert!(!page.contains("Skills used"));
    }

    #[test]
    fn strips_openui_blocks_and_never_renders_glance() {
        let report = json!({
            "task_id": "t1",
            "title": "Card 1",
            "status": "DONE",
            "report_format": 2,
            "raw_markdown": "```openui\nroot = Report(\"Done\", \"DONE\", [summary])\nsummary = Summary(\"All good.\", \"ok\")\n```\n\n## TL;DR\nShort summary.\n\n## Details\nMore detail.\n\n```text\n```openui nested stays\n```"
        });
        let page = render_report_page(&report, "http://localhost/cards/t1", true, "");
        assert!(!page.contains("root = Report"));
        assert!(!page.contains("class=\"lang-openui\""));
        assert!(!page.contains("At a glance"));
        assert!(!page.contains("class=\"glance\""));
        assert!(page.contains("Short summary."));
        assert!(page.contains("More detail."));
        assert!(page.contains("<details class=\"kb-report-details\">"));
        assert!(page.contains("```openui nested stays"));
    }
}
