//! Console page shell, byte-identical to `console/layout.py` and
//! `console/pages/*.py`.
//!
//! Pages are reached through `routes::fallback`, so axum's implicit
//! `HEAD`-serves-`GET` rule cannot apply, and they carry Python's `_send_html`
//! headers (`belphegor/web/server.py:201-213`): content type and content length,
//! no `Cache-Control`.

use std::path::Path;

/// `console/layout.py:8-16`: (nav key, href, label); the order is the nav order.
const NAV_ITEMS: [(&str, &str, &str); 7] = [
    ("kanban", "/kanban", "Board"),
    ("boards", "/boards", "Workspaces"),
    ("tools", "/tools", "Tools"),
    ("tasks", "/tasks", "Tasks"),
    ("settings", "/settings", "Settings"),
    ("prompts", "/prompts", "Prompts"),
    ("logs", "/logs", "Logs"),
];

/// `console/layout.py:34-72` with the per-page values interpolated.
const SHELL: &str = r##"<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#D8D1C3">
<title>Belphegor Console · {title}</title>
<script src="/static/theme.js"></script>
<link rel="stylesheet" href="/static/console.css">
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/static/favicon.ico" sizes="any">
<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
<link rel="manifest" href="/static/site.webmanifest">
</head>
<body data-page="{active}">
<div class="wrap">
  <header>
    <div class="header-main">
      <h1>Belphegor Console <span id="version-pill" class="pill" title="Belphegor version">v{version}</span> <span id="status-pill" class="pill ok">Online</span></h1>
      <div class="hint" id="subtitle">Loading status...</div>
      <nav class="nav">{nav}</nav>
    </div>
    <button id="theme-toggle" class="theme-toggle" type="button" aria-label="Switch to dark theme" aria-pressed="false" title="Switch color theme">
      <svg class="icon-sun" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true" focusable="false">
        <circle cx="12" cy="12" r="4.2"></circle>
        <path d="M12 2.4v2.2M12 19.4v2.2M2.4 12h2.2M19.4 12h2.2M5.2 5.2l1.6 1.6M17.2 17.2l1.6 1.6M18.8 5.2l-1.6 1.6M6.8 17.2l-1.6 1.6"></path>
      </svg>
      <svg class="icon-moon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">
        <path d="M20.4 14.2A8.6 8.6 0 0 1 9.8 3.6a8.6 8.6 0 1 0 10.6 10.6z"></path>
      </svg>
    </button>
  </header>
  <main>
{body}
  </main>
</div>
<script src="/static/common.js" defer></script>
{scripts}</body>
</html>
"##;

/// Linked by `/kanban` only once a Vite build exists (`console/pages/kanban.py:19-25`).
const KANBAN_CSS_LINK: &str =
    "  <link rel=\"stylesheet\" href=\"/static/kanban/assets/app.css\">\n";

struct Page {
    title: &'static str,
    /// `data-page` value; the nav item with this key gets `class="active"`.
    nav: &'static str,
    body: &'static str,
    scripts: &'static [&'static str],
}

/// Page registry from `console/__init__.py:17-25`, keyed by path without the slash.
static PAGES: [(&str, Page); 7] = [
    (
        "kanban",
        Page {
            title: "Board",
            nav: "kanban",
            body: KANBAN_BODY,
            scripts: &["/static/pages/kanban.js"],
        },
    ),
    (
        "boards",
        Page {
            title: "Boards",
            nav: "boards",
            body: BOARDS_BODY,
            scripts: &["/static/pages/boards.js"],
        },
    ),
    (
        "tools",
        Page {
            title: "Tools",
            nav: "tools",
            body: TOOLS_BODY,
            scripts: &["/static/pages/tools.js"],
        },
    ),
    (
        "tasks",
        Page {
            title: "Tasks",
            nav: "tasks",
            body: TASKS_BODY,
            scripts: &["/static/pages/tasks.js"],
        },
    ),
    (
        "settings",
        Page {
            title: "Settings",
            nav: "settings",
            body: SETTINGS_BODY,
            scripts: &["/static/pages/settings.js"],
        },
    ),
    (
        "prompts",
        Page {
            title: "Prompts",
            nav: "prompts",
            body: PROMPTS_BODY,
            scripts: &["/static/pages/prompts.js"],
        },
    ),
    (
        "logs",
        Page {
            title: "Logs",
            nav: "logs",
            body: LOGS_BODY,
            scripts: &["/static/pages/logs.js"],
        },
    ),
];

/// Render the console page for a request path, or `None` when the path is not a
/// console page. `version` is read per request so tests stay stable.
pub fn document(path: &str, version: &str, static_dir: &Path) -> Option<String> {
    let name = path.strip_prefix('/')?;
    let (name, page) = PAGES.iter().find(|(key, _)| *key == name)?;
    let body = if *name == "kanban" && static_dir.join("kanban/assets/app.css").is_file() {
        format!("{KANBAN_CSS_LINK}{}", page.body)
    } else {
        page.body.to_string()
    };
    let scripts: String = page
        .scripts
        .iter()
        .map(|src| format!("<script src=\"{src}\" defer></script>\n"))
        .collect();
    // Placeholders are filled with plain replacements because `format!` needs a
    // literal; `{body}`/`{scripts}` go last since only the shell uses them.
    Some(
        SHELL
            .replace("{title}", page.title)
            .replace("{active}", page.nav)
            .replace("{version}", version)
            .replace("{nav}", &nav_html(page.nav))
            .replace("{body}", &body)
            .replace("{scripts}", &scripts),
    )
}

/// `<a>` list from `console/layout.py:19-24`, active item first-class.
fn nav_html(active: &str) -> String {
    NAV_ITEMS
        .iter()
        .map(|(key, href, label)| {
            let class = if *key == active {
                " class=\"active\""
            } else {
                ""
            };
            format!("<a href=\"{href}\"{class}>{label}</a>")
        })
        .collect()
}

const KANBAN_BODY: &str = r#"  <div class="kb-board-shell">
    <div id="board-root">
      <div class="kb-boot">Loading board…</div>
    </div>
  </div>
"#;

const BOARDS_BODY: &str = r#"  <div class="card">
    <h2>Boards &amp; Workspaces</h2>
    <div class="hint mb-10" id="boards-hint">
      Boards matching a repo directory name run in isolated git worktrees; other boards (e.g. General) run standalone scratch tasks.
    </div>
    <div class="table-wrap">
      <table class="board-table">
        <thead>
          <tr><th>Board</th><th>Mode</th><th>Target Directory</th><th>Columns</th><th>Cards</th></tr>
        </thead>
        <tbody id="boards-body">
          <tr><td colspan="5" class="hint">Loading boards...</td></tr>
        </tbody>
      </table>
    </div>
    <div class="hint" id="unlinked-repos" style="margin-top:10px;"></div>

    <h3 style="margin-top:18px;">New Board</h3>
    <div class="hint" style="margin-bottom:8px;">
      A repo board creates a git repo named after the board in the repos root (or clones the URL) and runs tasks in isolated worktrees; a scratch board only adds the board and runs tasks directly in the tasks root.
    </div>
    <div class="board-create">
      <select id="new-board-mode">
        <option value="worktree">Repo — isolated git worktrees</option>
        <option value="scratch">General scratch (no repo)</option>
      </select>
      <input id="new-board-name" placeholder="board-name" pattern="[a-z0-9][a-z0-9._-]*" autocomplete="off">
      <input id="new-board-url" placeholder="Git remote URL (optional)" autocomplete="off">
      <button type="button" class="primary" onclick="createBoard()">Create Board</button>
    </div>
    <div class="hint" id="new-board-status" style="margin-top:8px;"></div>
  </div>
"#;

const TOOLS_BODY: &str = r#"  <div class="card">
    <h2>External tools</h2>
    <div class="hint mb-10">
      Tools are declared in <code>~/.config/belphegor/config.toml</code> under <code>[tools.&lt;name&gt;]</code> and requested by agents with <code>ACCESS_REQUEST:</code>. Nothing is built in, and no tool is offered until it is declared.
    </div>
    <div class="table-wrap">
      <table class="board-table">
        <thead>
          <tr><th>Kind</th><th>Status</th><th>Details</th></tr>
        </thead>
        <tbody id="tools-body">
          <tr><td colspan="3" class="hint">Loading tools...</td></tr>
        </tbody>
      </table>
    </div>
    <details style="margin-top:14px;">
      <summary>How to declare a tool</summary>
      <div class="hint" style="margin:10px 0 0 0; line-height:1.6;">
        Add one <code>[tools.&lt;name&gt;]</code> table per tool. The table name is what agents request, <code>check</code> decides whether it is available here, and <code>env</code> values may be literals, <code>~/paths</code>, or <code>cmd:&lt;shell&gt;</code>.
      </div>
      <pre style="margin-top:10px;"><code>[tools.gh]
description = "GitHub CLI as the user"
check = "gh auth status"
env = { GH_TOKEN = "cmd:gh auth token" }
opens_pr = true

[tools.aws-dev]
description = "AWS CLI for the dev account"
check = "aws sts get-caller-identity"
env = { AWS_PROFILE = "dev" }</code></pre>
      <div class="hint" style="margin-top:10px;">
        Save the file. The bridge reloads on config save, and the tool appears here and in the agent prompt.
      </div>
    </details>
  </div>
"#;

const TASKS_BODY: &str = r#"  <div class="card">
    <h2>Task Directories <span class="pill" id="tasks-total">-</span></h2>
    <div class="hint mb-10" id="tasks-root">Loading tasks root...</div>
    <div class="table-wrap">
      <table class="board-table">
        <thead>
          <tr><th>Directory</th><th>Size</th><th>Modified</th><th>Actions</th></tr>
        </thead>
        <tbody id="tasks-body">
          <tr><td colspan="4" class="hint">Loading task directories...</td></tr>
        </tbody>
      </table>
    </div>
    <div class="row-actions">
      <button type="button" class="danger" onclick="deleteAllTasks()">Delete All Task Directories</button>
      <span class="hint">Deletion is permanent and cannot be undone. Directories owned by an active run are protected.</span>
    </div>
  </div>
"#;

/// Generated from `console/pages/settings.py:261` (`BODY`): the exact bytes
/// between the shell's `<main>` and its `\n  </main>`, so the trailing newline
/// belongs to [`SHELL`]. Refresh with
/// `python3 -c "import console; p=console.render('settings'); print(p.split('<main>\n',1)[1].rsplit('\n  </main>',1)[0], end='')"`
/// (before `route_gates.py --capture`).
const SETTINGS_BODY: &str = include_str!("../assets/settings.html");

const PROMPTS_BODY: &str = r#"  <div class="card">
    <h2>Prompt Editor</h2>
    <div class="hint" style="margin-bottom:12px;">
      Every block of text the bridge sends to an agent lives here. Edits are saved to the overrides file and
      apply to the next run automatically (no restart). Use <code>{{name}}</code> placeholders where available;
      unknown placeholders are rejected. Store: <code id="prompt-store-path">loading…</code>
    </div>
    <div class="prompts-layout">
      <div class="prompt-list" id="prompt-list"></div>
      <div class="prompt-editor">
        <h3 id="prompt-title">Loading…</h3>
        <div class="hint" id="prompt-description"></div>
        <div class="chips" id="prompt-placeholders"></div>
        <textarea id="prompt-text" spellcheck="false" placeholder="Select a prompt unit on the left."></textarea>
        <div class="row-actions">
          <button type="button" class="primary" onclick="savePrompt()">Save</button>
          <button type="button" onclick="resetPrompt()">Reset to default</button>
          <button type="button" class="mini" onclick="showDefaultPrompt()">Show default</button>
          <span class="hint" id="prompt-meta"></span>
        </div>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>Preview Assembled Prompt</h2>
    <div class="hint mb-10">
      Read-only assembly of a <strong>new-session</strong> prompt (resume runs receive only new comments;
      inbound attachments and container workdir mapping are not included). Leave the card id empty for a
      synthetic example task. Previews never post, move, or create anything.
    </div>
    <div class="row-actions mb-10">
      <input id="preview-card-id" type="text" placeholder="Card id (optional)" style="max-width:240px;">
      <button type="button" onclick="previewPrompts()">Preview</button>
      <span class="hint" id="preview-status"></span>
    </div>
    <div id="preview-warning" class="hint err" style="display:none;"></div>
    <h4>System instructions</h4>
    <pre id="preview-system" class="prompt-preview"></pre>
    <h4>Task prompt</h4>
    <pre id="preview-task" class="prompt-preview"></pre>
    <div id="preview-wrapped-wrap">
      <h4>Provider-wrapped prompt <span class="hint" id="preview-provider"></span></h4>
      <pre id="preview-wrapped" class="prompt-preview"></pre>
    </div>
    <div class="row-actions" style="margin-top:12px;">
      <button type="button" class="danger" onclick="resetAllPrompts()">Reset all overrides</button>
      <span class="hint">Per-card extras are deleted separately below.</span>
    </div>
  </div>

  <div class="card">
    <h2>Per-card Instructions</h2>
    <div class="hint mb-10">
      Extra instructions appended to a single card's system prompt, before the status line.
      Saving blank/whitespace text deletes the entry.
    </div>
    <div class="row-actions mb-10">
      <input id="card-extra-id" type="text" placeholder="Card id" style="max-width:240px;">
      <button type="button" onclick="loadCardExtra()">Load</button>
      <button type="button" class="primary" onclick="saveCardExtra()">Save</button>
      <button type="button" class="danger" onclick="deleteCardExtra()">Delete</button>
      <span class="hint" id="card-extra-status"></span>
    </div>
    <textarea id="card-extra-text" class="prompt-extra" spellcheck="false" placeholder="Extra instructions for this card…"></textarea>
    <h4>Stored card ids</h4>
    <div id="card-extra-list" class="chips"></div>
  </div>
"#;

const LOGS_BODY: &str = r#"  <div class="card">
    <h2>Recent Session Logs</h2>
    <div class="logs-layout">
      <div class="log-list" id="log-list"></div>
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <span class="hint" id="log-title">Select a session log to inspect</span>
          <button type="button" onclick="reloadSelectedLog()">Reload Tail</button>
        </div>
        <pre id="log-content">(no log selected)</pre>
      </div>
    </div>
  </div>
"#;
