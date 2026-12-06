"""Regression guard for the served-bundle build identity.

`kb_agent.build_info.build_id()` is the cache-busting identity the native
/kanban board polls for. It must be stable while ``app.js`` is unchanged, track
content changes, and never raise once a bundle disappears (a mid-flight rebuild
unlinks the file briefly).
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

MODULE = "kb_agent.build_info"
BUNDLE_REL = Path("console") / "static" / "kanban" / "app.js"


class TestBuildInfo(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-build-info-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _fresh(self, content: str | None = None) -> tuple[object, Path]:
        """Reload the module (clearing its memo) then point BUNDLE at a temp file.

        There is no reset helper, so ``importlib.reload`` is the documented way
        to drop the module-level ``(mtime_ns, size)`` cache. The reload must
        happen *before* patching ``BUNDLE``: reload re-executes the module and
        would otherwise overwrite a patched path with the real bundle.
        """
        module = importlib.reload(importlib.import_module(MODULE))
        self.addCleanup(importlib.reload, module)

        bundle = self.tmp / "app.js"
        if content is not None:
            bundle.write_text(content, encoding="utf-8")
        patcher = mock.patch.object(module, "BUNDLE", bundle)
        patcher.start()
        self.addCleanup(patcher.stop)
        return module, bundle

    def test_bundle_points_at_the_committed_app_js(self) -> None:
        # The default target must stay the real served bundle (ROOT is the repo).
        module = importlib.reload(importlib.import_module(MODULE))
        self.addCleanup(importlib.reload, module)
        self.assertEqual(Path(module.BUNDLE).resolve(), (ROOT / BUNDLE_REL).resolve())

    def test_is_stable_across_calls_and_is_a_12_hex_digest(self) -> None:
        module, _ = self._fresh("console.log('one');\n")

        first = module.build_id()
        second = module.build_id()

        self.assertEqual(first, second)
        self.assertRegex(first, r"^[0-9a-f]{12}$")

    def test_changes_when_bundle_content_changes(self) -> None:
        module, bundle = self._fresh("console.log('one');\n")
        before = module.build_id()

        # Different size + content guarantees the (mtime_ns, size) key moves
        # even on a filesystem with coarse mtime resolution.
        bundle.write_text("console.log('two, and longer');\n", encoding="utf-8")
        after = module.build_id()

        self.assertNotEqual(before, after)
        self.assertRegex(after, r"^[0-9a-f]{12}$")

    def test_last_value_survives_the_bundle_disappearing(self) -> None:
        module, bundle = self._fresh("console.log('one');\n")
        before = module.build_id()

        bundle.unlink()

        self.assertEqual(module.build_id(), before)

    def test_returns_empty_string_when_never_computed(self) -> None:
        module, _ = self._fresh()  # no file created, fresh memo

        self.assertEqual(module.build_id(), "")


if __name__ == "__main__":
    unittest.main()
