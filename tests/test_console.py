"""Unit tests for the multi-page belphegor console package."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import console  # noqa: E402
import version  # noqa: E402
from console.assets import resolve_static  # noqa: E402

# page name -> (active nav href, unique section marker)
PAGES = {
    "kanban": ("/kanban", 'id="board-root"'),
    "boards": ("/boards", 'id="boards-body"'),
    "tools": ("/tools", 'id="tools-body"'),
    "tasks": ("/tasks", 'id="tasks-body"'),
    "settings": ("/settings", 'id="settings-form"'),
    "prompts": ("/prompts", 'id="prompt-list"'),
    "logs": ("/logs", 'id="log-list"'),
}

ALL_NAV_HREFS = ["/kanban", "/boards", "/tools", "/tasks", "/settings", "/prompts", "/logs"]


class TestPageRendering(unittest.TestCase):
    def test_every_page_is_a_full_document_with_shared_shell(self):
        for name, (_href, marker) in PAGES.items():
            with self.subTest(page=name):
                html = console.render(name)
                self.assertTrue(html.startswith("<!doctype html>"))
                self.assertIn("<title>Belphegor Console", html)
                self.assertIn('href="/static/console.css"', html)
                self.assertIn('src="/static/common.js"', html)
                # Shared nav links are present on every page.
                for href in ALL_NAV_HREFS:
                    self.assertIn(f'href="{href}"', html)
                self.assertIn('class="nav"', html)
                # The version badge is rendered in the shared header.
                self.assertIn('id="version-pill"', html)
                self.assertIn(f"v{version.VERSION}", html)
                # The page's own section marker is present.
                self.assertIn(marker, html)

    def test_active_nav_link_is_highlighted(self):
        for name, (href, _marker) in PAGES.items():
            with self.subTest(page=name):
                html = console.render(name)
                self.assertIn(f'<a href="{href}" class="active">', html)

    def test_page_loads_its_own_script(self):
        for name in PAGES:
            with self.subTest(page=name):
                self.assertIn(f'src="/static/pages/{name}.js"', console.render(name))

    def test_tools_page_remains_in_registry_and_nav(self):
        self.assertIn("tools", console.PAGES)
        self.assertIn(("tools", "/tools", "Tools"), console.layout.NAV_ITEMS)
        html = console.render("tools")
        self.assertIn('id="tools-body"', html)
        self.assertIn("External tools", html)

    def test_unknown_page_raises(self):
        with self.assertRaises(ValueError):
            console.render("does-not-exist")


# The old ``DASHBOARD_HTML`` facade and the Overview page are both retired: the
# board is the entry point, so there is no back-compat symbol or overview page.


class TestResolveStatic(unittest.TestCase):
    def test_css_content_type(self):
        status, content_type, content = resolve_static("/static/console.css")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/css; charset=utf-8")
        self.assertIsInstance(content, str)
        self.assertIn("--bg", content)

    def test_js_content_type(self):
        status, content_type, content = resolve_static("/static/common.js")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/javascript; charset=utf-8")
        self.assertIsInstance(content, str)
        self.assertIn("Console", content)

    def test_nested_page_script_resolves(self):
        status, content_type, _content = resolve_static("/static/pages/kanban.js")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/javascript; charset=utf-8")

    def test_missing_file_is_404(self):
        status, _content_type, _content = resolve_static("/static/nope.css")
        self.assertEqual(status, 404)

    def test_traversal_attempts_are_rejected(self):
        for path in (
            "/static/../ui.py",
            "/static/..%2fui.py",
            "/static/%2e%2e/ui.py",
            "/static/../../etc/passwd",
            "/static//etc/passwd",
            "/static/pages/../../ui.py",
        ):
            with self.subTest(path=path):
                status, _content_type, _content = resolve_static(path)
                self.assertNotEqual(status, 200)
                self.assertEqual(status, 404)

    def test_directory_is_not_served(self):
        status, _content_type, _content = resolve_static("/static/pages")
        self.assertEqual(status, 404)

    def test_empty_path_is_404(self):
        self.assertEqual(resolve_static("/static/")[0], 404)


class TestConsoleSharedAssets(unittest.TestCase):
    """Pages share the small helpers and CSS tokens defined in common assets."""

    def test_common_js_exports_shared_helpers(self):
        status, _content_type, js = resolve_static("/static/common.js")
        self.assertEqual(status, 200)
        for helper in ("fmtTime", "loadTable", "postJSON"):
            with self.subTest(helper=helper):
                self.assertIn(helper, js)
        self.assertIn("window.Console", js)
        self.assertIn("class=\"error\"", js)

    def test_page_scripts_use_shared_helpers(self):
        expectations = {
            "boards": ("Console.loadTable", "Console.postJSON"),
            "tools": ("Console.loadTable",),
            "tasks": ("Console.loadTable", "Console.postJSON", "Console.fmtTime"),
            "logs": ("Console.loadTable", "Console.fmtTime"),
        }
        for page, needles in expectations.items():
            status, _content_type, js = resolve_static(f"/static/pages/{page}.js")
            self.assertEqual(status, 200)
            for needle in needles:
                with self.subTest(page=page, needle=needle):
                    self.assertIn(needle, js)

    def test_console_css_exposes_shared_tokens_and_classes(self):
        status, _content_type, css = resolve_static("/static/console.css")
        self.assertEqual(status, 200)
        for needle in (
            "--mono:", "--hover:", ".table-wrap", ".error", ".hint.err", ".mb-10",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, css)
        self.assertIn("font-family: var(--mono);", css)
        self.assertIn("background: var(--hover);", css)
        self.assertNotIn(
            "font-family: ui-monospace, SFMono-Regular, Menlo, monospace;", css
        )
        self.assertNotIn("background: #1f2937;", css)

    def test_table_pages_use_table_wrap(self):
        for page in ("boards", "tools", "tasks"):
            with self.subTest(page=page):
                html = console.render(page)
                self.assertIn('class="table-wrap"', html)
                self.assertNotIn('style="overflow-x:auto;"', html)


class TestSettingsCombobox(unittest.TestCase):
    """The Settings page model selectors are searchable comboboxes."""

    def test_settings_page_has_reviewer_model_field(self):
        html = console.render("settings")
        self.assertIn("BELPHEGOR_REVIEWER_MODEL", html)
        self.assertIn("Reviewer Subagent Model (read-only)", html)
        self.assertNotIn("addFallback('BELPHEGOR_REVIEWER_MODEL')", html)
        status, _content_type, js = resolve_static("/static/pages/settings.js")
        self.assertEqual(status, 200)
        self.assertIn("BELPHEGOR_REVIEWER_MODEL", js)
        self.assertIn(
            'SINGLE_MODEL_FIELDS = new Set(["BELPHEGOR_WORKER_MODEL", "BELPHEGOR_REVIEWER_MODEL"])',
            js,
        )

    def test_settings_js_ships_searchable_combobox(self):
        status, _content_type, js = resolve_static("/static/pages/settings.js")
        self.assertEqual(status, 200)
        self.assertIn("combo-input", js)
        self.assertIn("combo-list", js)
        self.assertIn(".combo-input", js)
        # readModelFieldValues reads the combobox inputs by data-model-field.
        self.assertIn("data-model-field", js)
        # The old <select> change handler is gone (no dangling inline references).
        self.assertNotIn("onModelSelectChange", js)
        # Debounced server-side fallback for ids missing from the cached catalog.
        self.assertIn("/api/models?q=", js)
        # OpenCode picker is sourced from the local `opencode models` catalog.
        self.assertIn("opencode_models", js)
        # The page consumes per-provider catalog metadata and retries while the
        # bridge is still warming up its real catalogs.
        self.assertIn("data.catalogs", js)
        self.assertIn("catalogMeta", js)
        self.assertIn("catalogRetryDeadline", js)
        self.assertIn("meta.available", js)
        self.assertIn("Loading model catalog", js)
        # Remote search merges the local opencode catalog with OpenRouter pricing.
        self.assertIn("opencode_models", js)
        self.assertNotIn("agy_models", js)

    def test_console_css_styles_combobox(self):
        status, _content_type, css = resolve_static("/static/console.css")
        self.assertEqual(status, 200)
        self.assertIn(".combo-option", css)
        self.assertIn(".combo-list", css)


class TestSettingsPageCoverage(unittest.TestCase):
    """The Settings page is schema-driven and exposes all non-secret settings."""

    def test_settings_page_has_all_group_titles(self):
        html = console.render("settings")
        for title in (
            "Runtime",
            "Provider &amp; Models",
            "Board &amp; Workflow",
            "Paths &amp; Storage",
            "Agent Limits",
            "Pricing &amp; Catalog",
            "Secrets",
            "Derived &amp; Setup",
        ):
            with self.subTest(title=title):
                self.assertIn(f"<h2>{title}</h2>", html)

    def test_settings_page_has_representative_editable_keys(self):
        html = console.render("settings")
        for key in (
            "BELPHEGOR_NOTIFY",
            "BELPHEGOR_REPOS",
            "BELPHEGOR_MAX_TURNS",
            "BELPHEGOR_MODEL_PRICING",
            "BELPHEGOR_REQUIRE_INTAKE",
            "BELPHEGOR_MAX_ATTACHMENT_MB",
        ):
            with self.subTest(key=key):
                self.assertIn(f'name="{key}"', html)

    def test_read_only_values_render_as_compact_summary(self):
        html = console.render("settings")
        # One collapsed block per group that contains read-only settings:
        # runtime, board, and derived.
        self.assertEqual(html.count('class="readonly-block"'), 3)
        # The old disabled input boxes are gone.
        self.assertNotIn("readonly-input", html)
        # Read-only values render as compact summary rows keyed by env var.
        self.assertIn('id="ro-BELPHEGOR_TRIGGER_LABEL"', html)
        self.assertIn('data-default="ai"', html)
        self.assertIn('id="ro-BELPHEGOR_JUST_DO_IT_LABEL"', html)
        self.assertIn('data-default="just-do-it"', html)
        self.assertIn("[board] trigger_label", html)
        self.assertIn("[board] queue_bucket", html)
        # Derived rows show the env key rather than a TOML path.
        self.assertIn("BELPHEGOR_VERSION", html)
        # Config-file pointers no longer say "shown above".
        self.assertNotIn("shown above", html)
        self.assertIn('id="settings-config-path"', html)
        self.assertIn("~/.config/belphegor/config.toml", html)
        # The Board card is a pure summary: no inputs, no form grid.
        board_card = html[
            html.index('data-group="board"'):html.index('data-group="paths"')
        ]
        self.assertNotIn("name=", board_card)
        self.assertNotIn("form-grid", board_card)
        self.assertEqual(board_card.count('class="ro-row"'), 8)
        # An empty schema default must render explicit text, never a blank box.
        self.assertIn('data-default=""', html)
        self.assertIn("(empty)", html)
        self.assertEqual(board_card.count("(empty)"), 1)
        # Hint text differentiates TOML-backed groups from the derived group.
        self.assertIn(
            "Derived at runtime; edit the config file above and restart the bridge"
            " to change them.",
            html,
        )
        self.assertEqual(
            html.count("edit it and restart the bridge to change them."), 2
        )
        # Runtime lockout rows name their TOML key too.
        self.assertIn("[runtime] port", html)
        self.assertNotIn('name="BELPHEGOR_PORT"', html)
        self.assertNotIn('name="BOT_USERNAME"', html)

    def test_secrets_are_status_only(self):
        html = console.render("settings")
        self.assertIn('id="secret-OPENROUTER_API_KEY"', html)
        self.assertIn('id="secret-OPENCODE_CONFIG_CONTENT"', html)
        self.assertIn("OpenCode Config JSON (may contain secrets)", html)
        self.assertIn('class="secret-badge"', html)
        self.assertIn(
            "Edit the config file above and restart the bridge to change one.",
            html,
        )
        self.assertNotIn('name="OPENROUTER_API_KEY"', html)
        self.assertNotIn('name="OPENCODE_CONFIG_CONTENT"', html)
        self.assertNotIn('name="WEBHOOK_SECRET"', html)

    def test_settings_page_exposes_schema_defaults_for_fallbacks(self):
        html = console.render("settings")
        self.assertIn('data-default="100"', html)
        self.assertIn(
            'id="stack-BELPHEGOR_OPENCODE_MODEL" '
            'data-default="openrouter/anthropic/claude-haiku-5.5"',
            html,
        )

    def test_settings_js_fetches_meta_and_serializes_checkboxes(self):
        status, _content_type, js = resolve_static("/static/pages/settings.js")
        self.assertEqual(status, 200)
        self.assertIn("/api/settings/meta", js)
        self.assertIn("meta.config_path", js)
        self.assertIn("Settings saved to config.toml.", js)
        self.assertIn('el.type === "checkbox"', js)
        self.assertIn("restart_keys", js)
        self.assertIn("restart_required", js)
        self.assertIn('classList.add("dirty")', js)
        # Standard text inputs use the schema default fallback; model fields
        # share the same logic via effectiveModelValues().
        self.assertIn("effectiveModelValues", js)
        self.assertIn('el.getAttribute("data-default")', js)
        self.assertIn('el.value = stored === "" ? fallback : stored;', js)
        # Read-only summary rows fall back to the schema default, then "(empty)".
        self.assertIn("el.textContent", js)
        self.assertIn("(empty)", js)

    def test_console_css_styles_settings_helpers(self):
        status, _content_type, css = resolve_static("/static/console.css")
        self.assertEqual(status, 200)
        for selector in (
            ".restart-badge",
            ".readonly-block",
            ".ro-row",
            ".ro-value",
            ".ro-key",
            ".ro-label",
            ".secret-badge",
            ".secret-badge.set",
            ".field-help",
            ".settings-note",
            "details.advanced",
            ".dirty",
        ):
            with self.subTest(selector=selector):
                self.assertIn(selector, css)
        self.assertNotIn(".readonly-input", css)


class TestPromptsConsole(unittest.TestCase):
    """The Prompts page ships the editor, preview, and per-card extras."""

    def test_prompts_page_has_editor_and_preview(self):
        html = console.render("prompts")
        self.assertIn('id="prompt-list"', html)
        self.assertIn('id="prompt-text"', html)
        self.assertIn('id="preview-card-id"', html)
        self.assertIn('id="card-extra-text"', html)
        self.assertIn('src="/static/pages/prompts.js"', html)

    def test_prompts_js_calls_api_and_uses_textarea(self):
        status, _content_type, js = resolve_static("/static/pages/prompts.js")
        self.assertEqual(status, 200)
        self.assertIn("/api/prompts", js)
        self.assertIn("/api/prompts/preview", js)
        self.assertIn("/api/prompts/card", js)
        self.assertIn("/api/prompts/reset", js)
        self.assertIn("textarea", js)
        self.assertIn("prompt-text", js)
        self.assertIn("Console.escapeHtml", js)

    def test_prompts_css_styles_layout_and_editor(self):
        status, _content_type, css = resolve_static("/static/console.css")
        self.assertEqual(status, 200)
        for cls in (".prompts-layout", ".prompt-list", ".prompt-item", ".prompt-preview"):
            self.assertIn(cls, css)
        self.assertIn("@media (max-width: 900px)", css)


if __name__ == "__main__":
    unittest.main()
