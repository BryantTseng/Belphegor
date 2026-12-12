"""Fake-$HOME smoke tests for install.sh (fresh install path).

The script must work from a clean HOME: no legacy-config guard, no removed
migration helpers, a generated ``config.toml`` (0600 in a 0700 dir), the
systemd unit installed, and an existing config left untouched on re-run.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
COPIED_FILES = ("install.sh", "config.example.toml", "config_bootstrap.py", "settings_schema.py", "config.py")


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(stat.S_IRWXU)


def _make_fixture(root: Path) -> Path:
    """Minimal repo copy: install.sh needs these files but not the full tree."""
    src = root / "repo"
    src.mkdir()
    for name in COPIED_FILES:
        (src / name).write_text(
            (REPO / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    (src / "install.sh").chmod(stat.S_IRWXU)
    (src / "belphegor.service").write_text("[Service]\n", encoding="utf-8")
    return src


def _write_stubs(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    # Real python3 runs the version gate and config bootstrap; these two are
    # only probed/executed for side effects we do not need in a sandbox.
    _write_exe(bindir / "uv", "#!/bin/sh\nexit 0\n")
    _write_exe(bindir / "systemctl", "#!/bin/sh\nexit 0\n")


def _env_for(home: Path, bindir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    for key in (
        "BELPHEGOR_CONFIG_FILE",
        "BELPHEGOR_ENV_FILE",
    ):
        env.pop(key, None)
    return env


class TestInstallShFreshInstall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.bindir = root / "bin"
        self.src = _make_fixture(root)
        _write_stubs(self.bindir)
        self.config = self.home / ".config" / "belphegor" / "config.toml"
        self.unit = self.home / ".config" / "systemd" / "user" / "belphegor.service"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.src / "install.sh")],
            env=_env_for(self.home, self.bindir),
            text=True,
            capture_output=True,
            timeout=60,
        )

    def test_fresh_install_creates_config_and_unit(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

        self.assertTrue(self.config.is_file())
        raw = self.config.read_text(encoding="utf-8")
        self.assertTrue(
            raw.startswith("# Belphegor configuration (the only file you edit).")
        )
        self.assertIn("[secrets]", raw)
        self.assertIn('webhook_secret = "', raw)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE(self.config.parent.stat().st_mode), 0o700
        )

        self.assertTrue(self.unit.is_file())
        self.assertEqual(self.unit.read_text(encoding="utf-8"), "[Service]\n")

        link = self.home / "workspace" / "belphegor"
        self.assertTrue(link.is_symlink())
        self.assertEqual(Path(os.path.realpath(link)), Path(os.path.realpath(self.src)))

    def test_rerun_does_not_overwrite_existing_config(self):
        first = self._run()
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)

        marker = "# user marker: keep me\n"
        self.config.write_text(
            self.config.read_text(encoding="utf-8") + "\n" + marker,
            encoding="utf-8",
        )
        snapshot = self.config.read_text(encoding="utf-8")

        second = self._run()
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        self.assertEqual(self.config.read_text(encoding="utf-8"), snapshot)

    def test_pre_rename_config_dir_is_not_a_guard(self):
        legacy = self.home / ".config" / "kb-agent"
        legacy.mkdir(parents=True)
        (legacy / "config.toml").write_text(
            "[runtime]\nport = 8787\n", encoding="utf-8"
        )

        proc = self._run()

        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(self.config.is_file())
        self.assertEqual(
            (legacy / "config.toml").read_text(encoding="utf-8"),
            "[runtime]\nport = 8787\n",
        )

    def test_never_mutates_provider_skill_directories(self):
        # The installer must not create, symlink, copy, or clean any skill
        # directory. An existing link into this repo's own skill survives.
        repo_skill = self.src / "skills" / "belphegor"
        repo_skill.mkdir(parents=True)
        (repo_skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        skills_home = self.home / ".claude" / "skills"
        skills_home.mkdir(parents=True)
        link = skills_home / "belphegor"
        link.symlink_to(repo_skill)

        proc = self._run()

        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(link.is_symlink())
        self.assertEqual(
            Path(os.path.realpath(link)), Path(os.path.realpath(repo_skill))
        )

        script = (self.src / "install.sh").read_text(encoding="utf-8")
        self.assertNotIn("remove_stale_skill_links", script)
        self.assertNotIn("points_into_repo_skills", script)
        self.assertNotIn(".claude/skills", script)
        self.assertNotIn(".config/opencode/skills", script)
        self.assertNotIn("workspace/.claude/skills", script)


if __name__ == "__main__":
    unittest.main()
