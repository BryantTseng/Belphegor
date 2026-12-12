"""Tools page: external tools declared in config.toml."""

TITLE = "Tools"
NAV = "tools"

BODY = """  <div class="card">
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
"""

SCRIPTS = ("/static/pages/tools.js",)
