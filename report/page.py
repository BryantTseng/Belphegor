"""Self-contained interactive HTML Task Report & Q&A page."""

from __future__ import annotations

import html
import re
from typing import Any

from page_theme import (
    BODY_FONT,
    FONT_FACE_CSS,
    THEME_COLOR,
    theme_css_all,
)
from report.markdown import (
    _render_inline,
    markdown_to_html,
    normalize_followups,
    normalize_pr_links,
    pr_link_label,
)

# Board/card ids are conservative; reject path-like ids before using them as a
# sidecar filename.
_SAFE_SIDECAR_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _merged_pr_links(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Merge saved report PR links with the per-task sidecar (late syncs).

    Kept lazy so the ``report`` package does not import ``belphegor`` at module
    load time. A missing/unreadable sidecar simply leaves the saved links.
    """
    saved = normalize_pr_links(report.get("pr_links"))
    # Only reports written by the current runner carry pr_sync; older reports
    # stay pure and never touch the sidecar directory.
    if "pr_sync" not in report:
        return saved
    task_id = str(report.get("task_id") or "").strip()
    if not _SAFE_SIDECAR_ID_RE.fullmatch(task_id):
        return saved
    try:
        from belphegor import pr_links

        sidecar = pr_links.load_pr_link_state(task_id)
    except Exception:
        return saved
    merged = list(saved)
    seen = {link["url"] for link in saved}
    for link in normalize_pr_links(sidecar.get("links")):
        if link["url"] in seen:
            continue
        seen.add(link["url"])
        merged.append(link)
    return merged


def render_report_page(
    report: dict[str, Any],
    *,
    card_url: str,
    still_open: bool,
    flash: str = "",
) -> str:
    """Render the interactive HTML Task Report & Q&A page."""
    title = str(report.get("title") or f"Task #{report.get('task_id', '')}")
    status = str(report.get("status") or "NEEDS_INPUT")
    mode = str(report.get("mode") or "")
    agent_name = str(report.get("agent_name") or "Agent")
    model = str(report.get("model") or "")
    git_footer = str(report.get("git_footer") or "")
    raw_md = str(report.get("raw_markdown") or "")
    questions = report.get("questions") or []

    badge_cls = "badge-done" if status == "DONE" else "badge-input"
    badge_txt = "Ready for Review" if status == "DONE" else "Needs Your Input"

    meta_bits = [f'<span class="badge {badge_cls}">{html.escape(badge_txt)}</span>']
    if mode:
        meta_bits.append(f'<span class="pill">{html.escape(mode)}</span>')
    if model:
        meta_bits.append(f'<span class="pill">{html.escape(agent_name)} · {html.escape(model)}</span>')
    if git_footer:
        meta_bits.append(f'<span class="pill">{html.escape(git_footer)}</span>')

    flash_html = f'<div class="flash">{html.escape(flash)} You can close this tab.</div>' if flash else ""
    close_script = (
        "<script>setTimeout(() => { try { window.close(); } catch (_) {} }, 1500);</script>"
        if flash
        else ""
    )
    body_html = markdown_to_html(raw_md)

    # Pull requests / follow-ups saved with the report. Links already visible in
    # the body are skipped so the standalone page never repeats them.
    pr_items = []
    for link in _merged_pr_links(report):
        url = link["url"]
        if url in raw_md:
            continue
        label = pr_link_label(link)
        pr_items.append(
            f'<li><a href="{html.escape(url, quote=True)}" target="_blank" '
            f'rel="noopener noreferrer">{html.escape(label)}</a></li>'
        )
    pr_html = ""
    if pr_items:
        pr_html = (
            '<div class="pr-section"><h3>🔗 Pull requests</h3>'
            f'<ul class="pr-list">{"".join(pr_items)}</ul></div>'
        )

    followups = normalize_followups(report.get("followups"))
    followup_html = ""
    if followups:
        items = "".join(f"<li>{html.escape(item)}</li>" for item in followups)
        followup_html = (
            '<div class="followup-section"><h3>Follow-ups</h3>'
            f'<ul class="followup-list">{items}</ul></div>'
        )

    attachments = report.get("attachments") or []
    att_html = ""
    if attachments:
        cards = []
        for att in attachments:
            name = str(att.get("name") or "attachment")
            aurl = str(att.get("url") or "")
            is_img = bool(att.get("is_image")) or bool(
                re.search(r"\.(?:png|jpe?g|gif|webp|svg)$", name, re.I)
            )
            if is_img and aurl:
                cards.append(
                    f'<figure class="att-card">'
                    f'<a href="{html.escape(aurl, quote=True)}" target="_blank" rel="noopener">'
                    f'<img src="{html.escape(aurl, quote=True)}" alt="{html.escape(name, quote=True)}" loading="lazy">'
                    f"</a><figcaption>{html.escape(name)}</figcaption></figure>"
                )
            elif aurl:
                cards.append(
                    f'<a class="pill" href="{html.escape(aurl, quote=True)}" target="_blank" rel="noopener">📎 {html.escape(name)}</a>'
                )
        if cards:
            att_html = f'<div class="att-section"><h3>Attachments &amp; Visuals</h3><div class="att-grid">{"".join(cards)}</div></div>'

    # Interactive Q&A / Review panel
    if not still_open:
        panel_html = (
            '<div class="panel muted-panel">'
            "<h3>Action status</h3>"
            "<p>This report has already been answered or superseded by a newer comment.</p>"
            f'<p><a class="btn-link" href="{html.escape(card_url, quote=True)}">Back to card</a></p>'
            "</div>"
        )
    elif questions:
        q_cards: list[str] = []
        for idx, q in enumerate(questions, 1):
            qid = html.escape(q["id"])
            qprompt = _render_inline(q["prompt"])
            opts = q.get("options") or []
            multi = bool(q.get("multi"))
            inp_type = "checkbox" if multi else "radio"
            has_rec = any(o.get("recommended") for o in opts)
            opt_html: list[str] = []
            for o_idx, opt in enumerate(opts):
                checked = " checked" if (opt.get("recommended") or (not has_rec and o_idx == 0 and not multi)) else ""
                rec_badge = ' <span class="rec-tag">Recommended</span>' if opt.get("recommended") else ""
                val = html.escape(opt["label"], quote=True)
                opt_html.append(
                    f'<label class="opt">'
                    f'<input type="{inp_type}" name="{qid}" value="{val}"{checked}>'
                    f'<span>{_render_inline(opt["label"])}{rec_badge}</span>'
                    f"</label>"
                )
            placeholder = "Your answer..." if not opts else "Optional note or override..."
            opt_html.append(
                f'<input class="note-input" type="text" name="{qid}_note" placeholder="{placeholder}">'
            )
            q_cards.append(
                f'<div class="q-card">'
                f'<div class="q-title"><span class="q-num">{idx}</span><div>{qprompt}</div></div>'
                f'<div class="q-opts">{"".join(opt_html)}</div>'
                f"</div>"
            )
        panel_html = (
            '<form method="post" class="panel">'
            "<h3>Your Decisions</h3>"
            '<p class="panel-hint">Submitting answers does not approve implementation.</p>'
            + "".join(q_cards)
            + '<div class="actions">'
            # DOM order puts plain submit first so Enter in a note field does
            # not approve; flex `order` still shows Approve & Implement first.
            + '<button type="submit" name="action" value="submit" class="btn-secondary" style="order:2">Submit Answers Only</button>'
            + '<button type="submit" name="action" value="proceed" class="btn-primary" style="order:1">Approve &amp; Implement</button>'
            + '<button type="submit" name="action" value="proceed_defaults" class="btn-secondary" style="order:3">Use Defaults &amp; Implement</button>'
            + "</div></form>"
        )
    elif status == "DONE":
        panel_html = (
            '<form method="post" class="panel">'
            "<h3>Review Actions</h3>"
            '<textarea name="free_reply_text" rows="3" placeholder="Optional feedback or follow-up instructions..."></textarea>'
            '<p class="panel-hint below-field">Ctrl/Cmd+Enter to send.</p>'
            '<div class="actions">'
            '<button type="submit" name="action" value="free_reply" class="btn-primary">Post Follow-up</button>'
            '<button type="submit" name="action" value="audit" class="btn-secondary">🔍 Run Audit</button>'
            '<button type="submit" name="action" value="mark_done" class="btn-success">✅ Mark Done</button>'
            "</div></form>"
        )
    else:
        panel_html = (
            '<form method="post" class="panel">'
            "<h3>Reply &amp; Resume</h3>"
            '<p class="panel-hint">No structured <code>QUESTIONS:</code> block was found in this report, '
            "so there are no quick options. Reply below and the agent will resume.</p>"
            '<textarea name="free_reply_text" rows="4" placeholder="Type your reply (or leave blank to proceed)..."></textarea>'
            '<p class="panel-hint below-field">Ctrl/Cmd+Enter to send.</p>'
            '<div class="actions">'
            '<button type="submit" name="action" value="free_reply" class="btn-primary">Send Reply &amp; Resume</button>'
            "</div></form>"
        )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} — Report</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/static/favicon.ico" sizes="any">
<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
<link rel="manifest" href="/static/site.webmanifest">
<meta name="theme-color" content="{THEME_COLOR['light']}">
<script src="/static/theme.js"></script>
<style>
{FONT_FACE_CSS}
{theme_css_all(indent='  ')}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font: 16px/1.5 {BODY_FONT}; background: var(--bg); color: var(--text); }}
  .wrap {{ max-width: 1120px; margin: 0 auto; padding: 24px; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 1rem;
            background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 20px; margin-bottom: 20px; }}
  .header-actions {{ display: flex; align-items: center; gap: .6rem; }}
  .theme-toggle {{ display: inline-grid; place-items: center; width: 2rem; height: 2rem; padding: 0;
                   border-radius: 999px; background: var(--input); border: 1px solid var(--border);
                   color: var(--muted); cursor: pointer; }}
  .theme-toggle:hover {{ border-color: var(--accent); color: var(--text); }}
  .theme-toggle:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 1px; }}
  .theme-toggle svg {{ width: 1.05rem; height: 1.05rem; }}
  .theme-toggle .icon-moon {{ display: none; }}
  .theme-toggle.is-dark .icon-sun {{ display: none; }}
  .theme-toggle.is-dark .icon-moon {{ display: block; }}
  h1 {{ margin: 0 0 .5rem; font-size: 1.25rem; }}
  .meta {{ display: flex; flex-wrap: wrap; gap: .45rem; align-items: center; }}
  .badge, .pill {{ font-size: .72rem; padding: 2px 9px; border-radius: 999px; font-weight: 600; }}
  .badge-input {{ background: color-mix(in srgb, var(--yellow) 18%, transparent); color: var(--yellow); border: 1px solid color-mix(in srgb, var(--yellow) 45%, transparent); }}
  .badge-done {{ background: color-mix(in srgb, var(--green) 18%, transparent); color: var(--green); border: 1px solid color-mix(in srgb, var(--green) 45%, transparent); }}
  .pill {{ background: var(--input); color: var(--muted); border: 1px solid var(--border); font-weight: 500; }}
  .btn-link {{ color: var(--accent); text-decoration: none; font-weight: 600; white-space: nowrap; }}
  .grid {{ display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(280px, 1fr); gap: 20px; align-items: start; }}
  @media (max-width: 900px) {{ .grid {{ grid-template-columns: 1fr; }} }}
  .report-body {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px;
                  overflow-x: auto; font-size: .86rem; line-height: 1.55; }}
  .report-body h1, .report-body h2 {{ font-size: 1.1rem; margin: 1rem 0 .45rem; border-bottom: 1px solid var(--border); padding-bottom: .2rem; }}
  .report-body h3, .report-body h4 {{ font-size: .98rem; margin: .9rem 0 .35rem; }}
  .report-body h1:first-child, .report-body h2:first-child {{ margin-top: 0; }}
  .report-body p {{ margin: 0 0 .5rem; }}
  .report-body ul, .report-body ol {{ margin: .5rem 0; padding-left: 1.4rem; }}
  .report-body li {{ margin: .25rem 0; }}
  .report-body a {{ color: var(--accent); }}
  .report-body img {{ max-width: 100%; height: auto; border-radius: 6px; }}
  .report-body code {{ font-family: var(--mono); background: var(--input); padding: 1px 4px; border-radius: 4px; font-size: .8em; }}
  .report-body pre {{ background: var(--input); border: 1px solid var(--border); padding: 10px 12px; border-radius: 8px;
                      max-height: 420px; overflow: auto; }}
  .report-body pre code {{ background: none; padding: 0; }}
  .report-body blockquote {{ margin: .6rem 0; padding: .4rem .9rem; border-left: 3px solid var(--accent);
                             background: color-mix(in srgb, var(--md-primary) 8%, transparent); color: var(--muted); }}
  .report-body hr {{ border: 0; border-top: 1px solid var(--border); margin: 1rem 0; }}
  .table-wrap {{ overflow-x: auto; margin: .75rem 0; }}
  table {{ width: 100%; border-collapse: collapse; font-size: .82rem; }}
  th, td {{ text-align: left; padding: 6px 8px; border: 1px solid var(--border); vertical-align: top; }}
  th {{ background: var(--input); font-weight: 600; }}
  .panel {{ position: sticky; top: 1rem; background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px; }}
  .panel h3 {{ margin: 0 0 .8rem; font-size: 1rem; }}
  .panel-hint {{ color: var(--muted); font-size: .82rem; margin: -.25rem 0 .7rem; }}
  .panel-hint.below-field {{ margin: .35rem 0 .7rem; }}
  .q-card {{ background: var(--input); border: 1px solid var(--border); border-radius: 10px; padding: 10px; margin-bottom: 10px; }}
  .q-title {{ display: flex; gap: .6rem; align-items: flex-start; font-weight: 600; margin-bottom: .5rem; }}
  .q-num {{ flex: 0 0 auto; width: 1.4rem; height: 1.4rem; border-radius: 999px; background: var(--accent); color: var(--md-on-primary);
            display: inline-grid; place-items: center; font-size: .76rem; }}
  .q-opts {{ display: flex; flex-direction: column; gap: .4rem; }}
  .opt {{ display: flex; gap: .5rem; align-items: flex-start; cursor: pointer; padding: .35rem .45rem; border-radius: 6px; }}
  .opt:hover {{ background: color-mix(in srgb, var(--md-on-surface) 6%, transparent); }}
  .opt input {{ margin-top: 3px; }}
  .opt input[type="radio"], .opt input[type="checkbox"] {{ width: auto; padding: 0; accent-color: var(--accent); }}
  .rec-tag {{ font-size: .66rem; background: color-mix(in srgb, var(--green) 20%, transparent); color: var(--green); padding: 1px 6px;
              border-radius: 999px; margin-left: .35rem; font-weight: 600; }}
  .note-input, textarea {{ width: 100%; margin-top: .3rem; background: var(--input); color: var(--text);
                           border: 1px solid var(--border); border-radius: 8px; padding: 7px 9px;
                           font: inherit; font-size: .82rem; }}
  .note-input:focus, textarea:focus {{ outline: none; border-color: var(--accent); }}
  .actions {{ display: flex; flex-wrap: wrap; gap: .6rem; margin-top: 1rem; }}
  button {{ font: inherit; font-size: .88rem; font-weight: 500; padding: 8px 14px; border: 1px solid var(--border);
            border-radius: 8px; background: var(--input); color: var(--text); cursor: pointer; }}
  button:hover {{ border-color: var(--accent); }}
  button:focus-visible, a:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 1px; }}
  .btn-primary {{ background: var(--md-primary); border-color: var(--md-primary); color: var(--md-on-primary); }}
  .btn-secondary {{ background: var(--md-surface-container-high); }}
  .btn-success {{ background: var(--green); border-color: var(--green); color: var(--md-on-primary); }}
  .flash {{ margin-bottom: 14px; padding: 10px 14px; border-radius: 10px; border: 1px solid color-mix(in srgb, var(--green) 45%, transparent);
            background: color-mix(in srgb, var(--green) 18%, transparent); color: var(--green); font-size: .84rem; }}
  .mermaid-wrap {{ background: var(--input); border: 1px solid var(--border); border-radius: 10px; padding: 10px; margin: .85rem 0; overflow-x: auto; }}
  .mermaid-wrap pre.mermaid {{ background: none; border: 0; margin: 0; padding: 0; }}
  .diagram-wrap {{ background: var(--input); border: 1px solid var(--border); border-radius: 10px; padding: 10px; margin: .85rem 0; overflow-x: auto; }}
  .diagram-wrap img {{ max-width: 100%; height: auto; display: block; }}
  .att-section, .pr-section, .followup-section {{ margin-top: 1.25rem; padding-top: 1rem; border-top: 1px solid var(--border); }}
  .pr-section h3, .followup-section h3 {{ font-size: .95rem; margin: 0 0 .5rem; }}
  .pr-list, .followup-list {{ margin: 0; padding-left: 1.3rem; }}
  .pr-list li, .followup-list li {{ margin: .25rem 0; word-break: break-word; }}
  .pr-list a {{ color: var(--accent); }}
  .att-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: 10px; margin-top: .6rem; }}
  .att-card {{ margin: 0; background: var(--input); border: 1px solid var(--border); border-radius: 8px; padding: 8px; }}
  .att-card img {{ width: 100%; height: auto; border-radius: 6px; display: block; }}
  .att-card figcaption {{ font-size: .74rem; color: var(--muted); margin-top: 5px; word-break: break-word; }}
  /* Click-to-zoom lightbox for body images, diagrams, mermaid and attachments.
     .report-body img also covers .diagram-wrap img (a descendant of the body). */
  .report-body img, .diagram-img, .mermaid-wrap svg, .att-card img {{ cursor: zoom-in; }}
  .report-body img:hover, .diagram-img:hover, .mermaid-wrap svg:hover, .att-card img:hover {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
  #lightbox {{ position: fixed; inset: 0; z-index: 1000; display: none; overflow: hidden;
               background: color-mix(in srgb, var(--md-scrim) 90%, transparent);
               -webkit-backdrop-filter: blur(2px); backdrop-filter: blur(2px); touch-action: none; }}
  #lightbox.open {{ display: block; }}
  #lightbox-stage {{ position: absolute; inset: 0; display: grid; place-items: center; cursor: grab; }}
  #lightbox-stage.dragging {{ cursor: grabbing; }}
  #lightbox-stage img, #lightbox-stage svg {{ max-width: 92vw; max-height: 88vh; transform-origin: center center;
               user-select: none; -webkit-user-drag: none; background: #fff; border-radius: 8px; }}
  /* The viewer is intentionally always dark: a fixed white matte keeps
     transparent PNGs/SVGs visible inside the always-black scrim, matching the
     board lightbox. The scrim itself stays the --md-scrim token. */
  #lightbox-close {{ position: absolute; top: 1rem; right: 1.2rem; z-index: 2; font-size: 1.5rem; line-height: 1;
               width: 2.6rem; height: 2.6rem; padding: 0; color: #fff; cursor: pointer; border-radius: 50%;
               background: rgba(255, 255, 255, .12); border: 1px solid rgba(255, 255, 255, .28); }}
  #lightbox-close:hover {{ background: rgba(255, 255, 255, .24); }}
  #lightbox-hint {{ position: absolute; bottom: 1rem; left: 50%; transform: translateX(-50%); z-index: 2;
               color: #fff; font-size: .82rem; padding: .35rem .8rem; border-radius: 999px;
               background: color-mix(in srgb, var(--md-scrim) 45%, transparent); pointer-events: none; white-space: nowrap; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>{html.escape(title)}</h1>
      <div class="meta">{"".join(meta_bits)}</div>
    </div>
    <div class="header-actions">
      <a class="btn-link" href="{html.escape(card_url, quote=True)}">← Back to card</a>
      <button id="report-theme-toggle" class="theme-toggle" type="button" aria-label="Switch to dark theme" aria-pressed="false">
        <svg class="icon-sun" viewBox="0 0 24 24" aria-hidden="true" focusable="false" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>
        <svg class="icon-moon" viewBox="0 0 24 24" aria-hidden="true" focusable="false" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3a7 7 0 0 0 9.79 9.79z"/></svg>
      </button>
    </div>
  </header>
  {flash_html}
  <div class="grid">
    <section class="report-body">{body_html}{pr_html}{followup_html}{att_html}</section>
    <aside>{panel_html}</aside>
  </div>
</div>
<script type="module">
  // ---- click-to-zoom lightbox for body images, diagrams & attachments ----
  // Registered before the Mermaid CDN import: a slow/offline CDN must not delay
  // zoom wiring (and a module's top-level await would otherwise block it).
  (() => {{
    const overlay = document.getElementById('lightbox');
    const stage = document.getElementById('lightbox-stage');
    if (!overlay || !stage) return;
    const hitSelector = '.report-body img, .diagram-img, .mermaid-wrap svg, .att-card img';
    let scale = 1, tx = 0, ty = 0, dragging = false, moved = false;
    let startX = 0, startY = 0, originX = 0, originY = 0;

    const apply = () => {{
      stage.style.transform = 'translate(' + tx + 'px,' + ty + 'px) scale(' + scale + ')';
    }};
    const open = (node) => {{
      stage.replaceChildren();
      if (node.tagName && node.tagName.toLowerCase() === 'svg') {{
        stage.appendChild(node.cloneNode(true));
      }} else {{
        const img = document.createElement('img');
        img.src = node.currentSrc || node.src;   // read the clicked node's own src
        img.alt = node.alt || 'diagram';
        stage.appendChild(img);
      }}
      scale = 1; tx = 0; ty = 0; apply();
      overlay.classList.add('open');
    }};
    const close = () => {{
      overlay.classList.remove('open');
      stage.replaceChildren();
    }};

    // Delegated on document: mermaid SVGs and re-rendered content need no rebinding.
    document.addEventListener('click', (e) => {{
      const hit = e.target.closest ? e.target.closest(hitSelector) : null;
      if (hit && !overlay.contains(hit)) {{
        // Modified / middle clicks keep the anchor's native open-in-new-tab.
        if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        e.preventDefault();   // don't follow the attachment <a> wrapper
        e.stopPropagation();
        open(hit);
        return;
      }}
      if (overlay.classList.contains('open') && (e.target === overlay || e.target === stage)) {{
        close();
      }}
    }}, true);

    document.addEventListener('keydown', (e) => {{
      if (!overlay.classList.contains('open')) return;
      if (e.key === 'Escape') {{ close(); return; }}
      const tag = (e.target && e.target.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select' ||
          (e.target && e.target.isContentEditable)) return;
      if (e.key === '+' || e.key === '=' || e.key === '-' || e.key === '_') {{
        e.preventDefault();
        const zoomIn = e.key === '+' || e.key === '=';
        scale = Math.min(8, Math.max(.2, scale * (zoomIn ? 1.15 : 1 / 1.15)));
        apply();
      }} else if (e.key === '0') {{
        e.preventDefault();
        scale = 1; tx = 0; ty = 0; apply();
      }}
    }});

    overlay.addEventListener('click', (e) => {{
      if (e.target.closest && e.target.closest('#lightbox-close')) close();
    }});

    overlay.addEventListener('wheel', (e) => {{
      if (!overlay.classList.contains('open')) return;
      e.preventDefault();
      scale = Math.min(8, Math.max(.2, scale * (e.deltaY < 0 ? 1.15 : 1 / 1.15)));
      apply();
    }}, {{ passive: false }});

    stage.addEventListener('click', (e) => {{
      if (!overlay.classList.contains('open')) return;
      if (moved) {{ moved = false; return; }}   // a pan, not a tap
      scale = scale > 1.05 ? 1 : 2;             // fit <-> ~2x
      tx = 0; ty = 0; apply();
    }});

    stage.addEventListener('mousedown', (e) => {{
      dragging = true; moved = false;
      originX = e.clientX; originY = e.clientY;
      startX = e.clientX - tx; startY = e.clientY - ty;
      stage.classList.add('dragging');
      e.preventDefault();
    }});
    window.addEventListener('mousemove', (e) => {{
      if (!dragging) return;
      tx = e.clientX - startX; ty = e.clientY - startY;
      // Compare against the press origin: absolute tx/ty would stay "moved"
      // after any pan and permanently break the fit <-> 2x toggle.
      if (Math.abs(e.clientX - originX) > 3 || Math.abs(e.clientY - originY) > 3) moved = true;
      apply();
    }});
    window.addEventListener('mouseup', () => {{
      dragging = false;
      stage.classList.remove('dragging');
    }});
  }})();

  // ---- Ctrl/Cmd+Enter in a free-reply textarea sends the primary action ----
  // Delegated on document: the panel is static today, but this keeps working
  // if the report page ever re-renders its form. Plain Enter is untouched.
  document.addEventListener('keydown', (e) => {{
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
  }});

  // ---- theme toggle (mirrors console/static/theme.js) ----
  (() => {{
    const btn = document.getElementById('report-theme-toggle');
    if (!btn) return;
    const sync = () => {{
      const dark = document.documentElement.dataset.theme === 'dark';
      btn.setAttribute('aria-pressed', dark ? 'true' : 'false');
      btn.setAttribute('aria-label', dark ? 'Switch to light theme' : 'Switch to dark theme');
      btn.classList.toggle('is-dark', dark);
    }};
    sync();
    btn.addEventListener('click', () => {{
      if (window.belphegorTheme && typeof window.belphegorTheme.toggle === 'function') {{
        window.belphegorTheme.toggle();
      }} else {{
        // Fallback when /static/theme.js did not load: mirror its contract.
        const root = document.documentElement;
        const next = root.dataset.theme === 'dark' ? 'light' : 'dark';
        root.dataset.theme = next;
        root.style.colorScheme = next;
        try {{ localStorage.setItem('belphegor.theme', next); }} catch (_) {{}}
        window.dispatchEvent(new CustomEvent('belphegor:theme', {{
          detail: {{ theme: next }},
        }}));
      }}
      sync();
    }});
    window.addEventListener('belphegor:theme', sync);
  }})();

  if (document.querySelector('.mermaid')) {{
    try {{
      const {{ default: mermaid }} = await import('https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs');
      const themeFor = () => (document.documentElement.dataset.theme === 'dark' ? 'dark' : 'default');
      mermaid.initialize({{ startOnLoad: false, theme: themeFor() }});
      const nodes = Array.from(document.querySelectorAll('pre.mermaid'));
      // Keep the original diagram source so a scheme change can re-render it.
      for (const node of nodes) {{
        if (node.dataset.src === undefined) node.dataset.src = node.textContent;
      }}
      const render = async () => {{
        for (const node of nodes) {{
          node.removeAttribute('data-processed');
          // The saved source is escaped text; use textContent so agent-authored
          // markdown cannot be re-parsed as HTML (and entities/`<br>` stay intact).
          node.textContent = node.dataset.src;
        }}
        await mermaid.run({{ querySelector: 'pre.mermaid' }});
      }};
      // Serialize renders and coalesce bursty theme events into one re-render.
      let chain = Promise.resolve();
      let queued = false;
      const queueRender = () => {{
        if (queued) return;
        queued = true;
        chain = chain.then(() => {{
          queued = false;
          mermaid.initialize({{ startOnLoad: false, theme: themeFor() }});
          return render();
        }}).catch(() => {{}});
      }};
      queueRender();
      window.addEventListener('belphegor:theme', queueRender);
    }} catch (_) {{ /* offline fallback: raw <pre class="mermaid"> stays visible */ }}
  }}
</script>
<div id="lightbox" class="lightbox" role="dialog" aria-modal="true" aria-label="Diagram viewer">
  <button id="lightbox-close" type="button" aria-label="Close">&times;</button>
  <div id="lightbox-stage"></div>
  <div id="lightbox-hint">Scroll or +/- to zoom · drag to pan · Esc to close</div>
</div>
{close_script}
</body>
</html>"""
