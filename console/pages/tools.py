"""Tools page: external access tools available to agents."""

TITLE = "Tools"
NAV = "tools"

BODY = """  <div class="card">
    <h2>External Access Tools</h2>
    <div class="hint" style="margin-bottom:10px;">
      Tools agents can request with <code>ACCESS_REQUEST:</code>. Limit them with <code>[tools] enabled</code> in config.toml; a tool is also unavailable here when its CLI or credentials are missing.
    </div>
    <div style="overflow-x:auto;">
      <table class="board-table">
        <thead>
          <tr><th>Tool</th><th>Status</th><th>Details</th></tr>
        </thead>
        <tbody id="tools-body">
          <tr><td colspan="3" class="hint">Loading tools...</td></tr>
        </tbody>
      </table>
    </div>
    <details style="margin-top:14px;">
      <summary>How to add a tool</summary>
      <ol class="hint" style="margin:10px 0 0 18px; line-height:1.6;">
        <li>Create <code>kb-agent/tools/&lt;name&gt;.py</code> with a subclass of <code>AccessTool</code>. Set <code>kind</code> (the item name) and <code>description</code>, implement <code>available()</code>, and implement <code>credentials(variant, tmpdir)</code> to return environment variables.</li>
        <li>Register the class in <code>_tool_classes()</code> in <code>tools/__init__.py</code>.</li>
        <li>Optional: list it in <code>[tools] enabled</code> (an array, in <code>~/.config/kb-agent/config.toml</code>). Unset means every available tool is offered.</li>
        <li>If agents run in Docker, install the CLI in <code>agent/Dockerfile</code> too, then rebuild the image.</li>
        <li>Save the file. The bridge reloads itself, and the tool appears here and in the agent prompt.</li>
      </ol>
      <pre style="margin-top:10px; overflow-x:auto;"><code>class KubectlTool(AccessTool):
    kind = "kubectl"
    description = "Kubernetes CLI for the staging cluster"

    def available(self) -> bool:
        return shutil.which("kubectl") is not None

    def credentials(self, variant: str, tmpdir: str) -> dict[str, str]:
        return {"KUBECONFIG": str(Path("~/.kube/config").expanduser())}</code></pre>
    </details>
  </div>
"""

SCRIPTS = ("/static/pages/tools.js",)
