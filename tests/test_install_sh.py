"""Fake-$HOME checks for install.sh's legacy-config guard.

``install.sh`` must keep refusing to bootstrap over a legacy install (and point
users at ``migrate_to_belphegor.sh``), but the ``migrate.sh`` hand-off needs an
explicit opt-in: ``BELPHEGOR_ALLOW_LEGACY_CONFIG=1``. The opt-in keeps using the
intermediate ``~/.config/kb-agent`` dir so the follow-up migration still sees a
single real config directory.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(stat.S_IRWXU)


def _make_fixture(root: Path) -> Path:
    """Minimal repo copy: install.sh needs these files but not the full tree."""
    src = root / "repo"
    src.mkdir()
    (src / "install.sh").write_text(
        (REPO / "install.sh").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (src / "install.sh").chmod(stat.S_IRWXU)
    for name in ("config.example.toml", "config_bootstrap.py", "migrate_to_toml.py"):
        (src / name).write_text("", encoding="utf-8")
    (src / "belphegor.service").write_text("[Service]\n", encoding="utf-8")
    skill = src / "skills" / "belphegor"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    return src


def _write_stubs(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    # Python is only used for the version gate and config bootstrap here.
    _write_exe(bindir / "python3", "#!/bin/sh\nexit 0\n")
    _write_exe(bindir / "uv", "#!/bin/sh\nexit 0\n")
    _write_exe(bindir / "systemctl", "#!/bin/sh\nexit 0\n")


def _env_for(home: Path, bindir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env.pop("BELPHEGOR_ALLOW_LEGACY_CONFIG", None)
    return env


class TestInstallShLegacyGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.bindir = root / "bin"
        self.src = _make_fixture(root)
        _write_stubs(self.bindir)

        # Intermediate state left by migrate.sh: a real ~/.config/kb-agent plus
        # the ~/.config/kanban-bridge compat symlink pointing at it.
        self.legacy_cfg = self.home / ".config" / "kb-agent"
        self.legacy_cfg.mkdir(parents=True)
        self.config = self.legacy_cfg / "config.toml"
        self.config.write_text("[runtime]\nport = 8787\n", encoding="utf-8")
        os.chmod(self.config, 0o600)
        (self.home / ".config" / "kanban-bridge").symlink_to(self.legacy_cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, allow: bool) -> subprocess.CompletedProcess:
        env = _env_for(self.home, self.bindir)
        if allow:
            env["BELPHEGOR_ALLOW_LEGACY_CONFIG"] = "1"
        return subprocess.run(
            ["bash", str(self.src / "install.sh")],
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )

    def test_default_refuses_and_points_at_migration(self):
        proc = self._run(allow=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Run the migration scripts instead", proc.stderr)
        self.assertFalse((self.home / ".config" / "belphegor").exists())
        self.assertFalse(
            (self.home / ".config" / "systemd" / "user" / "belphegor.service").exists()
        )

    def test_default_refuses_for_kb_agent_only(self):
        (self.home / ".config" / "kanban-bridge").unlink()
        proc = self._run(allow=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Run the Belphegor migration script instead", proc.stderr)
        self.assertTrue(self.config.is_file())

    def test_opt_in_proceeds_and_keeps_intermediate_config(self):
        proc = self._run(allow=True)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("BELPHEGOR_ALLOW_LEGACY_CONFIG=1", proc.stderr)
        self.assertIn("using intermediate config", proc.stderr)
        # The real config is untouched and the new dir was not pre-created.
        self.assertTrue(self.config.is_file())
        self.assertFalse((self.home / ".config" / "belphegor").exists())
        # A unit was installed, so the chain does not end with no service.
        self.assertTrue(
            (self.home / ".config" / "systemd" / "user" / "belphegor.service").is_file()
        )


if __name__ == "__main__":
    unittest.main()
