"""Overview page: live status and at-a-glance stat cards."""

TITLE = "Overview"
NAV = "overview"

BODY = """  <div class="grid">
    <div class="card"><div class="stat-label">Active Runs</div><div class="stat-val" id="stat-active">-</div><div class="hint" id="stat-active-detail"></div></div>
    <div class="card"><div class="stat-label">Provider / Trigger</div><div class="stat-val" id="stat-provider">-</div><div class="hint" id="stat-repos"></div></div>
    <div class="card"><div class="stat-label">Model Pricing</div><div class="stat-val" id="stat-pricing">-</div><div class="hint" id="stat-pricing-hint"></div></div>
    <div class="card"><div class="stat-label">Uptime</div><div class="stat-val" id="stat-uptime">-</div><div class="hint" id="stat-config-path"></div></div>
  </div>
"""

SCRIPTS = ("/static/pages/overview.js",)
