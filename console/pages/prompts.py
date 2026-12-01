"""Prompts page: view and hot-edit every prompt unit plus per-card extras."""

TITLE = "Prompts"
NAV = "prompts"

BODY = """  <div class="card">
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
    <div class="hint" style="margin-bottom:10px;">
      Read-only assembly of a <strong>new-session</strong> prompt (resume runs receive only new comments;
      inbound attachments and container workdir mapping are not included). Leave the card id empty for a
      synthetic example task. Previews never post, move, or create anything.
    </div>
    <div class="row-actions" style="margin-bottom:10px;">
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
    <div class="hint" style="margin-bottom:10px;">
      Extra instructions appended to a single card's system prompt, before the status line.
      Saving blank/whitespace text deletes the entry.
    </div>
    <div class="row-actions" style="margin-bottom:10px;">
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
"""

SCRIPTS = ("/static/pages/prompts.js",)
