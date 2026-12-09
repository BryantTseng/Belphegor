"""Source-only guard for the native in-drawer report panel.

Intentionally inspects frontend source, not the rebuilt bundle, so it passes
before the integrator regenerates ``console/static/kanban``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_report_panel`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)
from test_frontend_drawer_sheet import _media_blocks, _rule_body  # noqa: E402  (sibling)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
REPORT_PANEL = ROOT / "frontend" / "src" / "components" / "ReportPanel.tsx"
IMAGE_LIGHTBOX = ROOT / "frontend" / "src" / "components" / "ImageLightbox.tsx"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
REPORT_BADGE = ROOT / "frontend" / "src" / "reportBadge.ts"
UTILS = ROOT / "frontend" / "src" / "utils.ts"
API = ROOT / "frontend" / "src" / "api.ts"
TYPES = ROOT / "frontend" / "src" / "types.ts"
REPORT_PAGE = ROOT / "report" / "page.py"


def _normalized(body: str) -> str:
    return re.sub(r"\s+", "", body)


def _brace_body(css: str, header_pattern: str) -> str:
    """Raw body of the first block opened by ``header_pattern`` (brace matched)."""
    match = re.search(header_pattern, css)
    if match is None:
        raise AssertionError(f"block not found: {header_pattern}")
    start = match.end() - 1  # the header match ends on its opening brace
    depth = 0
    for index in range(start, len(css)):
        char = css[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return css[start + 1 : index]
    raise AssertionError(f"unbalanced block: {header_pattern}")


class TestReportPanelStyles(unittest.TestCase):
    def test_panel_is_a_centered_bottom_sheet(self) -> None:
        css = _normalized(BOARD_CSS.read_text(encoding="utf-8"))
        self.assertIn(
            ".kb-report-panel{position:fixed;left:0;right:0;top:0;bottom:0;margin:0auto;",
            css,
        )
        # Scoped to the report rule: .kb-drawer carries the same width, so a
        # file-global assertion would pass even if this panel lost its own.
        self.assertIn("width:min(78vw,1400px)", _rule_body(css, ".kb-report-panel"))
        self.assertIn("z-index:75", css)
        self.assertIn("animation:kb-report-in", css)

    def test_bottom_sheet_keyframes(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        self.assertIn("@keyframes kb-report-in", css)
        body = _normalized(_brace_body(css, r"@keyframes\s+kb-report-in\s*\{"))
        self.assertIn("transform:translateY(100%)", body)
        self.assertIn("transform:translateY(0)", body)
        self.assertNotIn("translateX", body)

    def test_narrow_screens_use_full_width(self) -> None:
        css = BOARD_CSS.read_text(encoding="utf-8")
        self.assertIn("@media (max-width: 1000px)", css)
        # The drawer has its own narrow-screen 100vw rule, so assert the media
        # block that actually covers the report panel, including its radius.
        blocks = [
            body
            for _start, body in _media_blocks(css, r"\(\s*max-width:\s*1000px\s*\)")
            if ".kb-report-panel" in body
        ]
        self.assertTrue(blocks, "no @media (max-width: 1000px) block covers .kb-report-panel")
        self.assertIn(
            ".kb-report-panel{width:100vw;border-radius:12px12px00;",
            re.sub(r"\s+", "", blocks[-1]),
        )


class TestReportPanelSource(unittest.TestCase):
    def test_panel_is_native_not_an_iframe(self) -> None:
        source = REPORT_PANEL.read_text(encoding="utf-8")
        self.assertNotIn("<iframe", source)
        self.assertIn("getReport", source)
        self.assertIn("useEscape", source)
        self.assertIn("submitReport", source)
        self.assertIn("SafeHtml", source)

    def test_panel_covers_every_report_action(self) -> None:
        source = REPORT_PANEL.read_text(encoding="utf-8")
        for action in (
            "submit",
            "proceed",
            "proceed_defaults",
            "free_reply",
            "audit",
            "mark_done",
        ):
            self.assertIn(f'"{action}"', source, f"missing report action {action}")

    def test_panel_requests_an_audit_without_a_column(self) -> None:
        source = REPORT_PANEL.read_text(encoding="utf-8")
        self.assertIn("🔍 Run Audit", source)
        self.assertNotIn("Send to Auditing", source)
        self.assertIn('runAction("audit")', source)

    def test_standalone_report_page_uses_run_audit(self) -> None:
        source = REPORT_PAGE.read_text(encoding="utf-8")
        self.assertIn('name="action" value="audit"', source)
        self.assertIn("🔍 Run Audit", source)
        self.assertNotIn("Send to Auditing", source)

    def test_drawer_opens_reports_from_links_and_header(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("reportLinkTarget", source)
        self.assertIn("📊 Report", source)
        self.assertIn("ReportPanel", source)

    def test_utils_exports_report_link_parser(self) -> None:
        source = UTILS.read_text(encoding="utf-8")
        self.assertIn("export function reportLinkTarget", source)
        self.assertIn('"/report"', source)

    def test_api_exposes_report_endpoints(self) -> None:
        source = API.read_text(encoding="utf-8")
        for symbol in ("getReportSummary", "getReport", "submitReport", "reportSummary"):
            self.assertIn(symbol, source, f"api.ts is missing {symbol}")

    def test_panel_renders_pr_links_and_followups(self) -> None:
        source = REPORT_PANEL.read_text(encoding="utf-8")
        self.assertIn("pr_links", source)
        self.assertIn("followups", source)
        self.assertIn("Pull requests", source)
        self.assertIn("Follow-ups", source)
        # Existing safe-href helper, no dangerouslySetInnerHTML for links.
        self.assertIn("safeUrl", source)
        self.assertNotIn("dangerouslySetInnerHTML", source)

    def test_panel_surfaces_pr_sync_errors(self) -> None:
        source = REPORT_PANEL.read_text(encoding="utf-8")
        self.assertIn("pr_sync", source)
        self.assertIn("last_error", source)

    def test_types_expose_pr_link_and_report_fields(self) -> None:
        source = TYPES.read_text(encoding="utf-8")
        self.assertIn("interface PrLink", source)
        for field in ("pr_links?", "pr_sync?", "followups?"):
            self.assertIn(field, source, f"types.ts is missing {field}")

    def test_attachment_images_use_thumbnails_with_a_fallback(self) -> None:
        source = REPORT_PANEL.read_text(encoding="utf-8")
        normalized = _normalized(source)
        for symbol in (
            "attachmentThumbUrl",
            "isImageAttachment",
            "ReportAttachmentCard",
        ):
            self.assertIn(symbol, normalized, f"ReportPanel.tsx is missing {symbol}")
        # Failed loads must fall back to the paperclip chip, not a broken <img>.
        self.assertIn("onError", normalized)
        self.assertIn("setFailed", normalized)
        # A module-level component owns the hook; .map itself stays hook-free.
        self.assertIn("functionReportAttachmentCard", normalized)

    def test_board_css_caps_attachment_thumbnail_height(self) -> None:
        css = _normalized(BOARD_CSS.read_text(encoding="utf-8"))
        match = re.search(r"\.kb-report-attachmentimg\{([^}]*)\}", css)
        self.assertIsNotNone(match, ".kb-report-attachment img rule is missing")
        rule = match.group(1) if match else ""
        self.assertIn("max-height:", rule)
        self.assertIn("object-fit:contain", rule)


class TestDrawerAuditButton(unittest.TestCase):
    """Audits are requested from the drawer, never by moving the card."""

    def test_api_posts_an_audit_request(self) -> None:
        source = API.read_text(encoding="utf-8")
        self.assertIn("export function requestAudit", source)
        self.assertIn('"/api/kanban/audit"', source)
        self.assertIn("card_id:cardId", _normalized(source))

    def test_drawer_header_and_details_expose_the_audit_button(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("🔍 Audit", source)
        self.assertIn("onAudit", source)
        self.assertIn("auditPending", source)
        self.assertIn("kb-audit-btn", source)
        normalized = _normalized(source)
        # Disabled while the request is in flight or an audit run is active.
        self.assertIn('status.kind==="audit"', normalized)
        self.assertIn("Auditing…", source)


class TestDrawerReportButton(unittest.TestCase):
    """The header Report action must stand out while Comments stays default."""

    def test_drawer_renders_prominent_report_button(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("kb-btn kb-btn-sm kb-report-btn", source)
        self.assertIn("<span>📊 Report</span>", source)

    def test_drawer_render_status_pill_from_report_summary(self) -> None:
        source = _normalized(CARD_DRAWER.read_text(encoding="utf-8"))
        self.assertIn('className="kb-report-state"', source)
        self.assertIn("reportBadgeState", source)
        self.assertIn("data-status={reportBadge.status}", source)
        self.assertIn("{reportBadge.text}", source)
        badge = REPORT_BADGE.read_text(encoding="utf-8")
        self.assertIn("Needs input", badge)
        self.assertIn("Review", badge)
        self.assertIn("Working…", badge)

    def test_report_button_keeps_opening_the_saved_report(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn("onClick={() => openReport(reportSummary.comment_id)}", source)

    def test_board_css_styles_report_button_and_pill(self) -> None:
        css = _normalized(BOARD_CSS.read_text(encoding="utf-8"))
        self.assertIn(".kb-report-btn{", css)
        self.assertIn(".kb-report-state{", css)
        self.assertIn('.kb-report-state[data-status="NEEDS_INPUT"]', css)
        self.assertIn('.kb-report-state[data-status="LIVE"]', css)
        self.assertIn('.kb-report-state[data-status="DONE"]', css)


class TestReportPanelImageZoom(unittest.TestCase):
    """Body images in the native report panel are zoomable (workstream B)."""

    def test_panel_wires_the_shared_lightbox(self) -> None:
        source = _normalized(REPORT_PANEL.read_text(encoding="utf-8"))
        self.assertIn("ImageLightbox", source)
        # The component itself owns the portal; ReportPanel only renders it.
        selector = _normalized(
            ".kb-markdown img, .kb-report-attachment img, .mermaid-wrap svg, .diagram-img"
        )
        self.assertIn(selector, source)
        # Modifier-clicks (open in new tab) must pass through to the link.
        self.assertIn("metaKey", source)
        self.assertIn("ctrlKey", source)
        self.assertIn("useEscape", source)

    def test_board_css_styles_the_lightbox(self) -> None:
        css = _normalized(BOARD_CSS.read_text(encoding="utf-8"))
        self.assertIn(".kb-lightbox{", css)
        self.assertIn("z-index:1500", css)
        self.assertIn("cursor:zoom-in", css)

    def test_image_lightbox_component_exists_and_portals(self) -> None:
        self.assertTrue(IMAGE_LIGHTBOX.is_file(), "ImageLightbox.tsx is missing")
        source = IMAGE_LIGHTBOX.read_text(encoding="utf-8")
        self.assertIn("createPortal", source)
        self.assertIn("useEscape", source)
        # TSX references the CSS class as a className token (no leading dot).
        self.assertIn("kb-lightbox-stage", _normalized(source))
        self.assertIn("Scroll to zoom", source)

    def test_standalone_report_page_lightbox_covers_body_images(self) -> None:
        source = REPORT_PAGE.read_text(encoding="utf-8")
        self.assertIn(".report-body img", source)


class TestReportReplyShortcut(unittest.TestCase):
    """Ctrl/Cmd+Enter sends a free reply from the panel and the standalone page."""

    HINT = "Ctrl/Cmd+Enter to send"

    def test_panel_uses_the_shared_helper(self) -> None:
        source = _normalized(REPORT_PANEL.read_text(encoding="utf-8"))
        self.assertIn("isModEnter,", source)
        # Both free-reply handlers must keep the in-flight guard: asserting the
        # count catches a regression where only one of them drops it.
        self.assertEqual(
            source.count("if(!isModEnter(event)||mutation.isPending)return;"),
            2,
            "both free-reply handlers need the isModEnter + isPending guard",
        )

    def test_both_panel_textareas_route_to_free_reply(self) -> None:
        source = _normalized(REPORT_PANEL.read_text(encoding="utf-8"))
        # DONE review and reply-and-resume each render one textarea.
        self.assertEqual(source.count('className="kb-report-textarea"'), 2)
        handlers = re.findall(r"onKeyDown=\{\(event\)=>\{([^}]*)\}", source)
        free_reply = [
            body
            for body in handlers
            if "isModEnter" in body and 'runAction("free_reply"' in body
        ]
        self.assertEqual(
            len(free_reply),
            2,
            "both report textareas need a Ctrl/Cmd+Enter -> free_reply handler",
        )

    def test_panel_shows_the_hint_next_to_both_primary_buttons(self) -> None:
        source = REPORT_PANEL.read_text(encoding="utf-8")
        self.assertEqual(
            source.count(self.HINT),
            2,
            "the shortcut hint should appear once per free-reply composer",
        )
        self.assertIn(f'<span className="kb-muted kb-small">{self.HINT}</span>', source)

    def test_report_page_handles_the_shortcut_for_free_replies(self) -> None:
        source = _normalized(REPORT_PAGE.read_text(encoding="utf-8"))
        self.assertIn("addEventListener('keydown'", source)
        marker = "getAttribute('name')!=='free_reply_text'"
        self.assertIn(marker, source)
        # Plain Enter keeps inserting newlines.
        guard = "if(e.key!=='Enter'||!(e.ctrlKey||e.metaKey))return;"
        self.assertIn(guard, source)
        self.assertIn('form.querySelector(\'button[name="action"][value="free_reply"]\')', source)
        self.assertIn("form.requestSubmit(", source)
        # Slice the delegated listener itself and check the order inside it: the
        # key modifier bail must run before preventDefault, or plain Enter stops
        # inserting newlines. A missing preventDefault would let the keystroke
        # through and submit twice.
        start = source.rfind("addEventListener('keydown'", 0, source.index(marker))
        self.assertGreaterEqual(start, 0, "free-reply keydown listener is missing")
        listener = source[start : source.index("form.requestSubmit(", start)]
        self.assertIn(guard, listener)
        self.assertIn("e.preventDefault();", listener)
        self.assertLess(
            listener.index(guard),
            listener.index("e.preventDefault();"),
            "the key modifier bail must run before e.preventDefault()",
        )

    def test_report_page_hints_follow_each_textarea(self) -> None:
        source = REPORT_PAGE.read_text(encoding="utf-8")
        self.assertEqual(source.count(self.HINT), 2)
        textareas = [m.end() for m in re.finditer(r'<textarea name="free_reply_text"', source)]
        hints = [
            m.start()
            for m in re.finditer(
                r'<p class="panel-hint below-field">Ctrl/Cmd\+Enter to send\.</p>', source
            )
        ]
        self.assertEqual(len(textareas), 2)
        self.assertEqual(len(hints), 2)
        for end in textareas:
            following = [h for h in hints if h > end]
            self.assertTrue(following, "no shortcut hint after the free-reply textarea")
            self.assertLess(following[0] - end, 400, "hint is not directly below its textarea")


if __name__ == "__main__":
    unittest.main()
