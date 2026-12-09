"""Source-only guard for the Ctrl/Cmd+Enter submit shortcut.

Covers the kanban comment composer (``CardDrawer``), the shared ``isModEnter``
helper, and its node unit test. Intentionally inspects frontend source, not the
rebuilt bundle, so it passes before the integrator regenerates
``console/static/kanban``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_comment_shortcut`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
CARD_DRAWER = ROOT / "frontend" / "src" / "CardDrawer.tsx"
UTILS = ROOT / "frontend" / "src" / "utils.ts"
SHORTCUT_TEST = ROOT / "frontend" / "tests" / "submitShortcut.test.ts"

HINT = "Ctrl/Cmd+Enter to send"


def _normalized(body: str) -> str:
    return re.sub(r"\s+", "", body)


class TestModEnterHelper(unittest.TestCase):
    def test_utils_exports_is_mod_enter(self) -> None:
        source = _normalized(UTILS.read_text(encoding="utf-8"))
        self.assertIn("exportfunctionisModEnter(", source)
        # Enter + (ctrlKey || metaKey) only: no shift/alt involvement.
        self.assertIn('event.key==="Enter"', source)
        self.assertIn("event.ctrlKey||event.metaKey", source)

    def test_node_unit_test_covers_ctrl_and_meta(self) -> None:
        self.assertTrue(SHORTCUT_TEST.is_file(), "frontend/tests/submitShortcut.test.ts is missing")
        source = SHORTCUT_TEST.read_text(encoding="utf-8")
        self.assertIn('from "../src/utils.ts"', source)
        self.assertIn("isModEnter", source)
        self.assertIn("ctrlKey: true", source)
        self.assertIn("metaKey: true", source)
        # Plain Enter and non-Enter keys must stay non-submitting.
        self.assertIn('key: "Enter", ctrlKey: false, metaKey: false', source)
        self.assertRegex(source, r'assert\.equal\(isModEnter\(\{[^}]*\}\), false\)')
        self.assertRegex(source, r'assert\.equal\(isModEnter\(\{[^}]*\}\), true\)')


class TestCommentComposerShortcut(unittest.TestCase):
    def test_drawer_routes_mod_enter_to_form_submit(self) -> None:
        source = _normalized(CARD_DRAWER.read_text(encoding="utf-8"))
        # Imported from the shared utils module.
        self.assertIn("isModEnter,", source)
        # The composer textarea (marked by its ref/aria-label) owns the handler,
        # which bails on plain keys and then submits its form. ``textareaRef`` is
        # shared with the description editor, so anchor on the last ref before
        # the comment textarea's aria-label.
        end = source.find('aria-label="Newcomment"')
        self.assertGreater(end, 0, "comment textarea aria-label is missing")
        start = source.rfind("ref={textareaRef}", 0, end)
        self.assertGreater(start, 0, "comment textarea ref is missing")
        textarea = source[start:end]
        self.assertIn("onKeyDown={(event)=>{", textarea)
        bail = "if(!isModEnter(event))return;"
        prevent = "event.preventDefault();"
        self.assertIn(bail, textarea)
        self.assertIn(prevent, textarea)
        self.assertIn("event.currentTarget.form?.requestSubmit()", textarea)
        # Order matters: a plain Enter (or Shift+Enter) must bail before
        # preventDefault runs, otherwise newlines stop working in the composer.
        # A regression that swaps these two statements fails here.
        self.assertLess(
            textarea.index(bail),
            textarea.index(prevent),
            "the isModEnter bail must run before event.preventDefault()",
        )

    def test_drawer_skips_submit_while_unavailable(self) -> None:
        source = _normalized(CARD_DRAWER.read_text(encoding="utf-8"))
        # Mirrors the primary button's disabled state, so the shortcut can never
        # fire a request the button would have blocked.
        self.assertIn(
            "if(busy||pending||interruptPending||!text.trim())return;",
            source,
        )

    def test_drawer_shows_the_shortcut_hint(self) -> None:
        source = CARD_DRAWER.read_text(encoding="utf-8")
        self.assertIn(HINT, source)
        # The hint lives in the composer tools row.
        self.assertIn(
            f'<span className="kb-muted kb-small">{HINT}</span>',
            source,
        )

    def test_composer_tools_row_wraps(self) -> None:
        css = _normalized(BOARD_CSS.read_text(encoding="utf-8"))
        match = re.search(r"\.kb-composer-tools\{([^}]*)\}", css)
        self.assertIsNotNone(match, ".kb-composer-tools rule is missing")
        self.assertIn("flex-wrap:wrap", match.group(1) if match else "")


if __name__ == "__main__":
    unittest.main()
