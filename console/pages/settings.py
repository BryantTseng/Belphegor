"""Settings page: every non-secret Belphegor setting, schema-driven."""

from __future__ import annotations

import html
from collections.abc import Sequence

from settings_schema import (
    SETTINGS_GROUPS,
    Setting,
    group_settings,
    toml_key_for,
    toml_section_for,
)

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


def _readonly_ref(setting: Setting) -> str:
    section = toml_section_for(setting.key)
    key = toml_key_for(setting.key)
    if section is None or key is None:
        return setting.key
    return f"[{section}] {key}"


def _readonly_section(settings: Sequence[Setting]) -> str | None:
    return next(
        (s for s in (toml_section_for(item.key) for item in settings) if s is not None),
        None,
    )


def _readonly_hint(section: str | None) -> str:
    if section is None:
        return (
            "Derived at runtime; edit the config file above and restart the bridge"
            " to change them."
        )
    return (
        f"Set in <code>[{_escape(section)}]</code> of the config file above; "
        "edit it and restart the bridge to change them."
    )


def _readonly_block(settings: Sequence[Setting]) -> str:
    settings = tuple(settings)
    if not settings:
        return ""
    section = _readonly_section(settings)
    suffix = (
        "set in config.toml" if section is not None else "derived at runtime"
    )
    rows = []
    for setting in settings:
        default = _escape(setting.default)
        shown = default if setting.default else "(empty)"
        rows.append(
            f"""            <div class="ro-row">
              <span class="ro-label">{_escape(setting.label)}</span>
              <span class="ro-value" id="ro-{setting.key}" data-default="{default}">{shown}</span>
              <code class="ro-key">{_escape(_readonly_ref(setting))}</code>
            </div>"""
        )
    return f"""        <details class="readonly-block">
          <summary>Read-only values ({len(settings)}) — {suffix}</summary>
          <div class="settings-note">{_readonly_hint(section)}</div>
          <div class="ro-grid">
{chr(10).join(rows)}
          </div>
        </details>"""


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
          shows whether each value is present. Edit the config file above and restart the bridge to change one.
        </div>
        <div class="secret-grid">
{chr(10).join(rows)}
        </div>
      </div>"""


def _group_card(group_id: str, title: str, description: str) -> str:
    if group_id == "secrets":
        return _secrets_html()
    settings = group_settings(group_id)
    editable = tuple(s for s in settings if not s.read_only and not s.secret)
    readonly = tuple(s for s in settings if s.read_only)
    parts = [
        f'      <div class="card" data-group="{group_id}">',
        f"        <h2>{_escape(title)}</h2>",
        f'        <div class="settings-note">{_escape(description)}</div>',
    ]
    if editable:
        fields = "\n".join(_field_html(s) for s in editable)
        parts.append(f'        <div class="form-grid">\n{fields}\n        </div>')
    block = _readonly_block(readonly)
    if block:
        parts.append(block)
    parts.append("      </div>")
    return "\n".join(parts)


def _build_body() -> str:
    cards = "\n".join(
        _group_card(group_id, title, description)
        for group_id, title, description in SETTINGS_GROUPS
    )
    return f"""  <div class="card">
    <h2>Settings</h2>
    <div class="settings-note">
      <p><strong>Editable</strong> fields are written to config.toml by the buttons below.
      <strong>Read-only</strong> values (lockout-risk, board/label names, derived values)
      are listed at the bottom of their card with their effective value and config.toml key;
      edit the file above and restart.</p>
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
