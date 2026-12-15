"""Regression guard for the served-bundle build identity.

`belphegor.build_info.build_id()` is the cache-busting identity the native
/kanban board polls for. It must be stable while ``app.js`` and the extracted
stylesheet are unchanged, track content changes in either file, and never raise
once an input disappears (a mid-flight rebuild unlinks files briefly).
"""

from __future__ import annotations

import importlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Allow both ``python3 -m unittest tests.test_build_info`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

MODULE = "belphegor.build_info"
BUNDLE_REL = Path("console") / "static" / "kanban" / "app.js"
STYLES_REL = Path("console") / "static" / "kanban" / "assets" / "app.css"


class TestBuildInfo(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-build-info-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _fresh(
        self, js: str | None = None, css: str | None = None
    ) -> tuple[object, Path, Path]:
        """Reload the module (clearing its memo) then point both inputs at temp files.

        There is no reset helper, so ``importlib.reload`` is the documented way
        to drop the module-level ``(mtime_ns, size)`` cache. The reload must
        happen *before* patching the paths: reload re-executes the module and
        would otherwise overwrite a patched path with the real bundle.
        """
        module = importlib.reload(importlib.import_module(MODULE))
        self.addCleanup(importlib.reload, module)

        bundle = self.tmp / "app.js"
        styles = self.tmp / "assets" / "app.css"
        styles.parent.mkdir(parents=True, exist_ok=True)
        if js is not None:
            bundle.write_text(js, encoding="utf-8")
        if css is not None:
            styles.write_text(css, encoding="utf-8")
        for name, path in (("BUNDLE", bundle), ("STYLES", styles)):
            patcher = mock.patch.object(module, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        return module, bundle, styles

    def test_inputs_point_at_the_committed_bundle_and_stylesheet(self) -> None:
        # The default targets must stay the real served files (ROOT is the repo).
        module = importlib.reload(importlib.import_module(MODULE))
        self.addCleanup(importlib.reload, module)
        self.assertEqual(Path(module.BUNDLE).resolve(), (ROOT / BUNDLE_REL).resolve())
        self.assertEqual(Path(module.STYLES).resolve(), (ROOT / STYLES_REL).resolve())
        self.assertEqual(
            tuple(Path(path).resolve() for path in module.INPUTS),
            ((ROOT / BUNDLE_REL).resolve(), (ROOT / STYLES_REL).resolve()),
        )

    def test_is_stable_across_calls_and_is_a_12_hex_digest(self) -> None:
        module, _, _ = self._fresh("console.log('one');\n", "body{color:red}\n")

        first = module.build_id()
        second = module.build_id()

        self.assertEqual(first, second)
        self.assertRegex(first, r"^[0-9a-f]{12}$")

    def test_changes_when_bundle_content_changes(self) -> None:
        module, bundle, _ = self._fresh(
            "console.log('one');\n", "body{color:red}\n"
        )
        before = module.build_id()

        # Different size + content guarantees the (mtime_ns, size) key moves
        # even on a filesystem with coarse mtime resolution.
        bundle.write_text("console.log('two, and longer');\n", encoding="utf-8")
        after = module.build_id()

        self.assertNotEqual(before, after)
        self.assertRegex(after, r"^[0-9a-f]{12}$")

    def test_changes_when_only_the_stylesheet_changes(self) -> None:
        js = "console.log('one');\n"
        module, bundle, styles = self._fresh(js, "body{color:red}\n")
        before = module.build_id()

        # app.js untouched: a CSS-only rebuild must still invalidate the tab.
        styles.write_text("body{color:blue, and longer}\n", encoding="utf-8")
        self.assertEqual(bundle.read_text(encoding="utf-8"), js)
        after = module.build_id()

        self.assertNotEqual(before, after)
        self.assertRegex(after, r"^[0-9a-f]{12}$")

    def test_last_value_survives_the_bundle_disappearing(self) -> None:
        module, bundle, _ = self._fresh(
            "console.log('one');\n", "body{color:red}\n"
        )
        before = module.build_id()

        bundle.unlink()

        self.assertEqual(module.build_id(), before)

    def test_last_value_survives_the_stylesheet_disappearing(self) -> None:
        module, _, styles = self._fresh(
            "console.log('one');\n", "body{color:red}\n"
        )
        before = module.build_id()

        styles.unlink()

        self.assertEqual(module.build_id(), before)

    def test_returns_empty_string_when_never_computed(self) -> None:
        module, _, _ = self._fresh()  # no files created, fresh memo

        self.assertEqual(module.build_id(), "")

    def test_returns_empty_string_when_one_input_has_never_existed(self) -> None:
        module, _, _ = self._fresh("console.log('one');\n")  # stylesheet absent

        self.assertEqual(module.build_id(), "")


if __name__ == "__main__":
    unittest.main()
