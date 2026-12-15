"""Tests for the root bump_version.py CLI.

Every test writes to a temporary directory and passes ``--path``/an explicit
path, so the real repository VERSION is never modified.
"""

from __future__ import annotations

import contextlib
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bump_version  # noqa: E402
from bump_version import BumpError, bump, read_base, write_version  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def write_text(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def run_main(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = bump_version.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def temp_version_file(text: str = "1.2.3\n") -> tuple[tempfile.TemporaryDirectory, Path]:
    tmp = tempfile.TemporaryDirectory()
    path = Path(tmp.name) / "VERSION"
    write_text(path, text)
    return tmp, path


class TestBump(unittest.TestCase):
    def test_patch_minor_major_from_plain_base(self):
        self.assertEqual(bump("1.2.3", "patch"), "1.2.4")
        self.assertEqual(bump("1.2.3", "minor"), "1.3.0")
        self.assertEqual(bump("1.2.3", "major"), "2.0.0")

    def test_bump_drops_prerelease_and_build_metadata(self):
        base = "1.2.3-rc.1+build.5"
        self.assertEqual(bump(base, "patch"), "1.2.4")
        self.assertEqual(bump(base, "minor"), "1.3.0")
        self.assertEqual(bump(base, "major"), "2.0.0")

    def test_bump_zeroes_lower_components(self):
        self.assertEqual(bump("0.0.9", "minor"), "0.1.0")
        self.assertEqual(bump("0.9.9", "major"), "1.0.0")

    def test_bump_rejects_invalid_base(self):
        with self.assertRaises(BumpError) as ctx:
            bump("1.2", "patch")
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_bump_rejects_unknown_part(self):
        with self.assertRaises(BumpError) as ctx:
            bump("1.2.3", "huge")
        self.assertEqual(ctx.exception.exit_code, 2)


class TestReadBase(unittest.TestCase):
    def test_reads_and_strips_whitespace(self):
        tmp, path = temp_version_file("  1.2.3-rc.1+build.5\n\n")
        self.addCleanup(tmp.cleanup)
        self.assertEqual(read_base(path), "1.2.3-rc.1+build.5")

    def test_missing_file_is_a_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            with self.assertRaises(BumpError) as ctx:
                read_base(path)
            self.assertEqual(ctx.exception.exit_code, 1)
            self.assertIn("not found", str(ctx.exception))

    def test_empty_file_is_rejected(self):
        tmp, path = temp_version_file("  \n\t\n")
        self.addCleanup(tmp.cleanup)
        with self.assertRaises(BumpError) as ctx:
            read_base(path)
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_invalid_content_is_rejected(self):
        tmp, path = temp_version_file("not-a-version\n")
        self.addCleanup(tmp.cleanup)
        with self.assertRaises(BumpError) as ctx:
            read_base(path)
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertIn("invalid version", str(ctx.exception))

    def test_non_utf8_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_bytes(b"\xff\xfe")
            with self.assertRaises(BumpError) as ctx:
                read_base(path)
            self.assertEqual(ctx.exception.exit_code, 1)


class TestWriteVersion(unittest.TestCase):
    def test_writes_exactly_one_trailing_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            write_version(path, "1.2.3")
            self.assertEqual(path.read_bytes(), b"1.2.3\n")

    def test_normalizes_extra_whitespace_to_one_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            write_version(path, "  2.0.0-rc.1\n\n")
            self.assertEqual(path.read_bytes(), b"2.0.0-rc.1\n")

    def test_leaves_no_temporary_files_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            write_version(path, "1.2.3")
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name != "VERSION"]
            self.assertEqual(leftovers, [])

    def test_preserves_existing_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            path.write_text("1.2.3\n", encoding="utf-8")
            os.chmod(path, 0o640)
            write_version(path, "1.2.4")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
            self.assertEqual(path.read_bytes(), b"1.2.4\n")

    def test_rejects_invalid_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            with self.assertRaises(BumpError) as ctx:
                write_version(path, "1.2")
            self.assertEqual(ctx.exception.exit_code, 2)
            self.assertFalse(path.exists())


class TestCliBump(unittest.TestCase):
    def test_patch_updates_file_and_prints_old_to_new(self):
        tmp, path = temp_version_file("1.2.3\n")
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["patch", "--path", str(path)])
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "1.2.3 -> 1.2.4")
        self.assertEqual(path.read_bytes(), b"1.2.4\n")

    def test_minor_and_major_from_prerelease_build(self):
        tmp, path = temp_version_file("1.2.3-rc.1+build.5\n")
        self.addCleanup(tmp.cleanup)

        code, out, err = run_main(["minor", "--path", str(path)])
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "1.2.3-rc.1+build.5 -> 1.3.0")
        self.assertEqual(path.read_bytes(), b"1.3.0\n")

        code, out, err = run_main(["major", "--path", str(path)])
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "1.3.0 -> 2.0.0")
        self.assertEqual(path.read_bytes(), b"2.0.0\n")

    def test_dry_run_does_not_modify_file(self):
        tmp, path = temp_version_file("1.2.3\n")
        self.addCleanup(tmp.cleanup)
        before = path.read_bytes()

        code, out, err = run_main(["--dry-run", "patch", "--path", str(path)])

        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "1.2.3 -> 1.2.4 (dry run)")
        self.assertEqual(path.read_bytes(), before)

    def test_missing_file_returns_one_with_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "VERSION"
            code, out, err = run_main(["patch", "--path", str(path)])
            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertIn("not found", err)
            self.assertNotIn("Traceback", err)

    def test_invalid_current_content_returns_two_without_traceback(self):
        tmp, path = temp_version_file("nonsense\n")
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["patch", "--path", str(path)])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("invalid version", err)
        self.assertNotIn("Traceback", err)

    def test_requires_part_or_set(self):
        tmp, path = temp_version_file()
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["--path", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("patch/minor/major", err)
        self.assertEqual(path.read_bytes(), b"1.2.3\n")

    def test_rejects_part_and_set_together(self):
        tmp, path = temp_version_file()
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["patch", "--set", "2.0.0", "--path", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("not both", err)
        self.assertEqual(path.read_bytes(), b"1.2.3\n")


class TestCliSet(unittest.TestCase):
    def test_set_valid_version(self):
        tmp, path = temp_version_file("1.2.3\n")
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["--set", "2.0.0", "--path", str(path)])
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "1.2.3 -> 2.0.0")
        self.assertEqual(path.read_bytes(), b"2.0.0\n")

    def test_set_prerelease_is_allowed(self):
        tmp, path = temp_version_file("1.2.3\n")
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["--set", "2.0.0-rc.1", "--path", str(path)])
        self.assertEqual(code, 0, err)
        self.assertEqual(path.read_bytes(), b"2.0.0-rc.1\n")

    def test_set_equal_is_rejected(self):
        tmp, path = temp_version_file("1.2.3\n")
        self.addCleanup(tmp.cleanup)
        before = path.read_bytes()
        code, out, err = run_main(["--set", "1.2.3", "--path", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("no-op", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(path.read_bytes(), before)

    def test_set_equal_prerelease_is_rejected(self):
        tmp, path = temp_version_file("1.2.3-rc.1\n")
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["--set", "1.2.3-rc.1", "--path", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("no-op", err)

    def test_set_invalid_is_rejected(self):
        tmp, path = temp_version_file("1.2.3\n")
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["--set", "1.2", "--path", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("invalid --set", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(path.read_bytes(), b"1.2.3\n")

    def test_set_core_downgrade_is_rejected(self):
        tmp, path = temp_version_file("2.0.0\n")
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["--set", "1.9.9", "--path", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("downgrade", err)
        self.assertEqual(path.read_bytes(), b"2.0.0\n")

    def test_set_patch_downgrade_is_rejected(self):
        tmp, path = temp_version_file("1.2.3\n")
        self.addCleanup(tmp.cleanup)
        code, out, err = run_main(["--set", "1.2.2", "--path", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("downgrade", err)
        self.assertEqual(path.read_bytes(), b"1.2.3\n")

    def test_set_dry_run_does_not_modify_file(self):
        tmp, path = temp_version_file("1.2.3\n")
        self.addCleanup(tmp.cleanup)
        before = path.read_bytes()
        code, out, err = run_main(
            ["--set", "3.0.0", "--dry-run", "--path", str(path)]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "1.2.3 -> 3.0.0 (dry run)")
        self.assertEqual(path.read_bytes(), before)


class TestDefaultPath(unittest.TestCase):
    def test_default_path_points_at_repo_version(self):
        self.assertEqual(
            bump_version.DEFAULT_VERSION_PATH, ROOT / "VERSION"
        )
        self.assertEqual(read_base(bump_version.DEFAULT_VERSION_PATH),
                         (ROOT / "VERSION").read_text(encoding="utf-8").strip())


if __name__ == "__main__":
    unittest.main()
