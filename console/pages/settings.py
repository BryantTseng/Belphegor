"""Settings page: every non-secret Belphegor setting, schema-driven."""

from __future__ import annotations

import html

from settings_schema import SETTINGS_GROUPS, Setting, group_settings

TITLE = "Settings"
NAV = "settings"


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _providers(setting: Setting) -> str:
    return setting.provider or "all"


def _restart_badge(setting: Setting) -> str:
    if not setting.restart:
        return ""
    return '<span class="restart-badge">restart required</span>'


def _help_html(setting: Setting) -> str:
    if not setting.help:
        return ""
    return f'<div class="field-help">{_escape(setting.help)}</div>'


def _readonly_html(setting: Setting) -> str:
    key = setting.key
    return f"""        <div data-providers="{_providers(setting)}">
          <label for="ro-{key}">{_escape(setting.label)}</label>
          <input id="ro-{key}" class="readonly-input" disabled>
          <div class="field-help">Edit config.toml shown above and restart to change.</div>
        </div>"""


def _control_html(setting: Setting) -> str:
    key = setting.key
    default_attr = f' data-default="{_escape(setting.default)}"'
    if setting.kind == "select":
        options = []
        for choice in setting.choices:
            label = choice if choice else "(default)"
            options.append(f'<option value="{_escape(choice)}">{_escape(label)}</option>')
        return (
            f'<select id="{key}" name="{key}"{default_attr} onchange="formDirty=true">'
            + "".join(options)
            + "</select>"
        )
    if setting.kind == "bool":
        return (
            f'<input id="{key}" name="{key}" type="checkbox" value="1"'
            f'{default_attr} onchange="formDirty=true">'
        )
    if setting.kind in ("int", "float"):
        attrs = []
        if setting.minimum is not None:
            attrs.append(f'min="{setting.minimum:g}"')
        if setting.maximum is not None:
            attrs.append(f'max="{setting.maximum:g}"')
        step = "1" if setting.kind == "int" else "any"
        attrs.append(f'step="{step}"')
        placeholder = (
            f' placeholder="{_escape(setting.placeholder)}"'
            if setting.placeholder
            else ""
        )
        return (
            f'<input id="{key}" name="{key}" type="number" {" ".join(attrs)}'
            f'{default_attr}{placeholder} oninput="formDirty=true">'
        )
    if setting.kind == "json":
        return (
            f'<textarea id="{key}" name="{key}" rows="3" spellcheck="false"'
            f'{default_attr} '
            f'placeholder="{_escape(setting.placeholder or "{}")}" '
            'oninput="formDirty=true"></textarea>'
        )
    placeholder = (
        f' placeholder="{_escape(setting.placeholder)}"'
        if setting.placeholder
        else ""
    )
    return (
        f'<input id="{key}" name="{key}" type="text" autocomplete="off" '
        f'spellcheck="false"{default_attr}{placeholder} oninput="formDirty=true">'
    )


def _standard_html(setting: Setting) -> str:
    key = setting.key
    if setting.read_only:
        return _readonly_html(setting)
    if setting.advanced:
        return f"""        <div data-providers="{_providers(setting)}" data-setting-key="{key}">
          <details class="advanced">
            <summary>{_escape(setting.label)} {_restart_badge(setting)}</summary>
            {_control_html(setting)}
            {_help_html(setting)}
          </details>
        </div>"""
    return f"""        <div data-providers="{_providers(setting)}" data-setting-key="{key}">
          <label for="{key}">{_escape(setting.label)} {_restart_badge(setting)}</label>
          {_control_html(setting)}
          {_help_html(setting)}
        </div>"""


def _model_html(setting: Setting) -> str:
    key = setting.key
    single = setting.single or setting.kind == "model"
    default = setting.default
    add_button = ""
    if not single:
        add_button = (
            '          <div class="row-actions" style="margin-top:6px;">\n'
            f'            <button type="button" class="mini" onclick="addFallback(\'{key}\')">'
            "+ Add fallback</button>\n"
            "          </div>\n"
        )
    return f"""        <div data-providers="{_providers(setting)}" data-setting-key="{key}">
          <label>{_escape(setting.label)} {_restart_badge(setting)}</label>
          <div class="model-stack" id="stack-{key}" data-default="{_escape(default)}"></div>
{add_button}          <div class="prices" id="prices-{key}"></div>
          {_help_html(setting)}
        </div>"""


def _field_html(setting: Setting) -> str:
    if setting.kind in ("model", "models"):
        return _model_html(setting)
    return _standard_html(setting)


def _secrets_html() -> str:
    rows = []
    for setting in group_settings("secrets"):
        key = setting.key
        rows.append(
            f"""          <div class="secret-row">
            <span class="secret-key">{_escape(setting.label)}</span>
            <span id="secret-{key}" class="secret-badge">…</span>
          </div>"""
        )
    return f"""      <div class="card" data-group="secrets">
        <h2>Secrets</h2>
        <div class="settings-note">
          Secret values are never read, displayed, or accepted here. The badge only
          shows whether each value is present. Edit config.toml shown above and restart the bridge to change one.
        </div>
        <div class="secret-grid">
{chr(10).join(rows)}
        </div>
      </div>"""


def _group_card(group_id: str, title: str, description: str) -> str:
    if group_id == "secrets":
        return _secrets_html()
    fields = "\n".join(_field_html(s) for s in group_settings(group_id))
    return f"""      <div class="card" data-group="{group_id}">
        <h2>{_escape(title)}</h2>
        <div class="settings-note">{_escape(description)}</div>
        <div class="form-grid">
{fields}
        </div>
      </div>"""


def _build_body() -> str:
    cards = "\n".join(
        _group_card(group_id, title, description)
        for group_id, title, description in SETTINGS_GROUPS
    )
    return f"""  <div class="card">
    <h2>Settings</h2>
    <div class="settings-note">
      <p><strong>Editable</strong> fields are written to config.toml by the buttons below.
      <strong>Read-only</strong> fields (lockout-risk, board/label names, derived values)
      and <strong>secrets</strong> are display-only — edit config.toml and restart.</p>
      <p>Configuration file: <span id="settings-config-path">~/.config/belphegor/config.toml</span></p>
    </div>
  </div>
  <form id="settings-form" onsubmit="return saveSettings(false)" style="display:grid;gap:18px;">
{cards}
    <div class="card">
      <div class="row-actions" style="margin-top:0;">
        <button type="submit" class="primary">Save Settings</button>
        <button type="button" onclick="saveSettings(true)">Save &amp; Restart Bridge</button>
        <span id="toast"></span>
      </div>
    </div>
  </form>"""


BODY = _build_body()

SCRIPTS = ("/static/pages/settings.js",)
