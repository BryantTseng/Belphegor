"""Settings page: provider/model fallback configuration."""

TITLE = "Settings"
NAV = "settings"

BODY = """  <div class="card">
    <h2>Provider &amp; Model Fallback Settings</h2>
    <div class="hint" style="margin-bottom:12px;">
      Model fields accept a comma-separated fallback list (e.g. <code>openrouter/google/gemini-2.5-flash, openrouter/anthropic/claude-haiku-5.5</code>). On quota, rate-limit, or provider errors, the bridge automatically tries the next model in order.<br>
      Model fields are searchable: type to filter the catalog (prices shown inline), or enter any custom model id.
    </div>
    <form id="settings-form" onsubmit="return saveSettings(false)">
      <div class="form-grid">
        <div data-providers="all">
          <label for="KB_AGENT_PROVIDER">Agent Provider</label>
          <select id="KB_AGENT_PROVIDER" name="KB_AGENT_PROVIDER" onchange="onProviderChange()">
            <option value="opencode">opencode (OpenRouter / multi-provider)</option>
            <option value="agy">agy (Antigravity)</option>
            <option value="claude">claude (Claude Code)</option>
          </select>
        </div>
        <div data-providers="all">
          <label for="KB_MAX_CONCURRENT">Max Concurrent Runs</label>
          <input id="KB_MAX_CONCURRENT" name="KB_MAX_CONCURRENT" type="number" min="1" max="16" oninput="formDirty=true">
        </div>
        <div data-providers="all">
          <label for="KB_RUN_TIMEOUT">Run Timeout (seconds)</label>
          <input id="KB_RUN_TIMEOUT" name="KB_RUN_TIMEOUT" type="number" min="30" max="86400" oninput="formDirty=true">
        </div>

        <div data-providers="opencode">
          <label>OpenCode Primary Model(s)</label>
          <div class="model-stack" id="stack-KB_OPENCODE_MODEL"></div>
          <div class="row-actions" style="margin-top:6px;">
            <button type="button" class="mini" onclick="addFallback('KB_OPENCODE_MODEL')">+ Add fallback</button>
          </div>
          <div class="prices" id="prices-KB_OPENCODE_MODEL"></div>
        </div>
        <div data-providers="opencode">
          <label>OpenCode Worker Subagent Model</label>
          <div class="model-stack" id="stack-KB_WORKER_MODEL"></div>
          <div class="prices" id="prices-KB_WORKER_MODEL"></div>
        </div>
        <div data-providers="opencode">
          <label for="KB_OPENCODE_AGENT">OpenCode Agent Name (optional)</label>
          <input id="KB_OPENCODE_AGENT" name="KB_OPENCODE_AGENT" placeholder="build" oninput="formDirty=true">
        </div>

        <div data-providers="agy">
          <label>Agy Model(s)</label>
          <div class="model-stack" id="stack-KB_AGY_MODEL"></div>
          <div class="row-actions" style="margin-top:6px;">
            <button type="button" class="mini" onclick="addFallback('KB_AGY_MODEL')">+ Add fallback</button>
          </div>
        </div>
        <div data-providers="agy">
          <label for="KB_AGY_EFFORT">Agy Effort</label>
          <select id="KB_AGY_EFFORT" name="KB_AGY_EFFORT" onchange="formDirty=true">
            <option value="">(default)</option>
            <option value="minimal">minimal</option>
            <option value="low">low</option>
            <option value="medium">medium</option>
            <option value="high">high</option>
            <option value="max">max</option>
          </select>
        </div>

        <div data-providers="claude">
          <label>Claude Model(s)</label>
          <div class="model-stack" id="stack-KB_CLAUDE_MODEL"></div>
          <div class="row-actions" style="margin-top:6px;">
            <button type="button" class="mini" onclick="addFallback('KB_CLAUDE_MODEL')">+ Add fallback</button>
          </div>
        </div>

        <div data-providers="all">
          <label>Orchestrator Model(s)</label>
          <div class="model-stack" id="stack-KB_ORCHESTRATOR_MODEL"></div>
          <div class="row-actions" style="margin-top:6px;">
            <button type="button" class="mini" onclick="addFallback('KB_ORCHESTRATOR_MODEL')">+ Add fallback</button>
          </div>
          <div class="prices" id="prices-KB_ORCHESTRATOR_MODEL"></div>
        </div>
        <div data-providers="all">
          <label>Reviewer Subagent Model (read-only)</label>
          <div class="model-stack" id="stack-KB_REVIEWER_MODEL"></div>
          <div class="prices" id="prices-KB_REVIEWER_MODEL"></div>
        </div>
        <div data-providers="all">
          <label>Auditor Model(s)</label>
          <div class="model-stack" id="stack-KB_AUDITOR_MODEL"></div>
          <div class="row-actions" style="margin-top:6px;">
            <button type="button" class="mini" onclick="addFallback('KB_AUDITOR_MODEL')">+ Add fallback</button>
          </div>
          <div class="prices" id="prices-KB_AUDITOR_MODEL"></div>
        </div>
      </div>
      <div class="row-actions">
        <button type="submit" class="primary">Save Settings</button>
        <button type="button" onclick="saveSettings(true)">Save &amp; Restart Bridge</button>
        <span id="toast"></span>
      </div>
    </form>
  </div>
"""

SCRIPTS = ("/static/pages/settings.js",)
