"""Tests for git-derived build metadata in version.py."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import version  # noqa: E402

VERSION_PY = Path(version.__file__).resolve()


def _fake_run(*outputs):
    """Return a ``subprocess.run`` stand-in yielding ``outputs`` in order.

    An entry that is an exception instance is raised instead of returned.
    """

    remaining = iter(outputs)

    def run(_cmd, **_kwargs):
        item = next(remaining)
        if isinstance(item, BaseException):
            raise item
        return SimpleNamespace(stdout=item)

    return run


def _load_version_module():
    """Import version.py as a fresh module without touching this repo's git."""
    spec = importlib.util.spec_from_file_location("_version_under_test", VERSION_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestComposeVersion(unittest.TestCase):
    def test_base_only_without_metadata_is_unchanged(self):
        self.assertEqual(version.compose_version("1.2.3", None, None), "1.2.3")

    def test_existing_build_metadata_unchanged_without_metadata(self):
        self.assertEqual(
            version.compose_version("1.2.3+build.5", None, None),
            "1.2.3+build.5",
        )

    def test_sha_without_count_falls_back_to_base(self):
        self.assertEqual(version.compose_version("1.2.3", None, "48a6007"), "1.2.3")

    def test_count_without_sha_falls_back_to_base(self):
        self.assertEqual(version.compose_version("1.2.3", 199, None), "1.2.3")

    def test_count_and_sha_append_build_metadata(self):
        self.assertEqual(
            version.compose_version("1.2.3", 199, "48a6007"),
            "1.2.3+build.199.48a6007",
        )

    def test_zero_count_is_kept(self):
        self.assertEqual(
            version.compose_version("1.2.3", 0, "abc1234"),
            "1.2.3+build.0.abc1234",
        )

    def test_dirty_appends_marker(self):
        self.assertEqual(
            version.compose_version("1.2.3", 12, "abc1234", dirty=True),
            "1.2.3+build.12.abc1234.dirty",
        )

    def test_explicit_clean_has_no_dirty_marker(self):
        self.assertEqual(
            version.compose_version("1.2.3", 12, "abc1234", dirty=False),
            "1.2.3+build.12.abc1234",
        )

    def test_prerelease_is_preserved(self):
        self.assertEqual(
            version.compose_version("2.0.0-rc.1", 7, "abcdef1"),
            "2.0.0-rc.1+build.7.abcdef1",
        )

    def test_existing_build_metadata_is_replaced_not_duplicated(self):
        self.assertEqual(
            version.compose_version("2.0.0-rc.1+build.5", 7, "abcdef1"),
            "2.0.0-rc.1+build.7.abcdef1",
        )

    def test_existing_build_metadata_replaced_when_dirty(self):
        self.assertEqual(
            version.compose_version("1.2.3+build.5", 7, "abcdef1", dirty=True),
            "1.2.3+build.7.abcdef1.dirty",
        )

    def test_composed_values_are_valid_semver(self):
        values = [
            version.compose_version("1.2.3", 199, "48a6007"),
            version.compose_version("2.0.0-rc.1", 12, "abc1234", dirty=True),
            version.compose_version("1.2.3+build.5", 7, "abcdef1"),
        ]
        for value in values:
            with self.subTest(value=value):
                self.assertTrue(version.is_valid_version(value))


class TestRuntimeVersion(unittest.TestCase):
    def test_no_metadata_falls_back_to_base(self):
        self.assertEqual(version._runtime_version("0.1.0", None), "0.1.0")

    def test_metadata_is_composed_onto_base(self):
        self.assertEqual(
            version._runtime_version("0.1.0", (199, "48a6007", False)),
            "0.1.0+build.199.48a6007",
        )

    def test_dirty_metadata_is_composed_onto_base(self):
        self.assertEqual(
            version._runtime_version("0.1.0", (199, "48a6007", True)),
            "0.1.0+build.199.48a6007.dirty",
        )


class TestBuildMetadataEnabled(unittest.TestCase):
    def test_default_is_enabled(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(version._build_metadata_enabled())

    def test_disabled_values_are_case_insensitive(self):
        for value in ("off", "OFF", "Off", "0", "false", "False", "no", "NO"):
            with self.subTest(value=value):
                self.assertFalse(version._build_metadata_enabled(value))

    def test_surrounding_whitespace_is_ignored(self):
        self.assertFalse(version._build_metadata_enabled("  off  "))

    def test_other_values_keep_metadata_enabled(self):
        for value in ("", "on", "1", "true", "yes"):
            with self.subTest(value=value):
                self.assertTrue(version._build_metadata_enabled(value))


class TestGitBuildMetadata(unittest.TestCase):
    def test_reads_count_sha_and_clean_tree(self):
        with mock.patch.object(
            version.subprocess,
            "run",
            side_effect=_fake_run("199\n", "48a6007\n", ""),
        ) as run:
            result = version._git_build_metadata(Path("/some/repo"))
        self.assertEqual(result, (199, "48a6007", False))
        self.assertEqual(run.call_count, 3)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["timeout"], 2)
            self.assertTrue(call.kwargs["capture_output"])
            self.assertTrue(call.kwargs["text"])
            self.assertEqual(call.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")

    def test_detects_dirty_worktree(self):
        with mock.patch.object(
            version.subprocess,
            "run",
            side_effect=_fake_run("199\n", "48a6007\n", " M version.py\n"),
        ):
            self.assertEqual(
                version._git_build_metadata(Path("/some/repo")),
                (199, "48a6007", True),
            )

    def test_whitespace_only_status_is_clean(self):
        with mock.patch.object(
            version.subprocess,
            "run",
            side_effect=_fake_run("199\n", "48a6007\n", "  \n\t\n"),
        ):
            self.assertEqual(
                version._git_build_metadata(Path("/some/repo")),
                (199, "48a6007", False),
            )

    def test_missing_git_returns_none(self):
        with mock.patch.object(
            version.subprocess, "run", side_effect=FileNotFoundError("git")
        ):
            self.assertIsNone(version._git_build_metadata(Path("/some/repo")))

    def test_timeout_returns_none(self):
        with mock.patch.object(
            version.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd="git", timeout=2),
        ):
            self.assertIsNone(version._git_build_metadata(Path("/some/repo")))

    def test_nonzero_exit_returns_none(self):
        with mock.patch.object(
            version.subprocess,
            "run",
            side_effect=subprocess.CalledProcessError(returncode=128, cmd=["git"]),
        ):
            self.assertIsNone(version._git_build_metadata(Path("/some/repo")))

    def test_unparseable_count_returns_none(self):
        with mock.patch.object(
            version.subprocess,
            "run",
            side_effect=_fake_run("not-a-count\n", "48a6007\n", ""),
        ):
            self.assertIsNone(version._git_build_metadata(Path("/some/repo")))

    def test_empty_sha_returns_none(self):
        with mock.patch.object(
            version.subprocess,
            "run",
            side_effect=_fake_run("199\n", "\n", ""),
        ):
            self.assertIsNone(version._git_build_metadata(Path("/some/repo")))


class TestImportComposition(unittest.TestCase):
    def test_import_composes_metadata_at_import(self):
        with mock.patch.dict(os.environ, {"BELPHEGOR_VERSION_BUILD": "on"}):
            with mock.patch.object(
                version.subprocess,
                "run",
                side_effect=_fake_run("42\n", "abc1234\n", ""),
            ):
                module = _load_version_module()
        self.assertEqual(
            module.VERSION,
            version.compose_version(module.BASE_VERSION, 42, "abc1234"),
        )
        self.assertEqual(module.VERSION, module.__version__)

    def test_import_without_git_falls_back_to_base(self):
        with mock.patch.object(
            version.subprocess, "run", side_effect=FileNotFoundError("git")
        ):
            module = _load_version_module()
        self.assertEqual(module.VERSION, module.BASE_VERSION)

    def test_kill_switch_disables_metadata_at_import(self):
        with mock.patch.dict(os.environ, {"BELPHEGOR_VERSION_BUILD": "off"}):
            with mock.patch.object(
                version.subprocess,
                "run",
                side_effect=AssertionError("git must not run when disabled"),
            ):
                module = _load_version_module()
        self.assertEqual(module.VERSION, module.BASE_VERSION)

    def test_legacy_kb_kill_switch_still_disables_metadata(self):
        with mock.patch.dict(os.environ, {"KB_VERSION_BUILD": "off"}, clear=True):
            with mock.patch.object(
                version.subprocess,
                "run",
                side_effect=AssertionError("git must not run when disabled"),
            ):
                module = _load_version_module()
        self.assertEqual(module.VERSION, module.BASE_VERSION)

    def test_canonical_kill_switch_wins_over_legacy(self):
        with mock.patch.dict(
            os.environ,
            {"BELPHEGOR_VERSION_BUILD": "off", "KB_VERSION_BUILD": "on"},
            clear=True,
        ):
            with mock.patch.object(
                version.subprocess,
                "run",
                side_effect=AssertionError("git must not run when disabled"),
            ):
                module = _load_version_module()
        self.assertEqual(module.VERSION, module.BASE_VERSION)


if __name__ == "__main__":
    unittest.main()
