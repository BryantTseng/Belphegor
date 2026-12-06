"""Fake-$HOME rehearsals for migrate.sh.

The tests use stub ``systemctl``/``curl`` (and a stub ``install.sh`` for the
non-dry-run case) with a temporary HOME, so no live service, Docker, Planka, or
real config is touched.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "migrate.sh"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(stat.S_IRWXU)


def _write_stubs(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    _write_exe(
        bindir / "systemctl",
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"is-active --quiet belphegor.service"*) exit 1 ;;\n'
        '  *"is-active --quiet kanban-bridge"*) exit 0 ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n",
    )
    _write_exe(bindir / "curl", "#!/bin/sh\nexit 0\n")


def _env_for(home: Path, bindir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    return env


class TestMigrateShWorkspaceGuard(unittest.TestCase):
    def test_dry_run_through_workspace_symlink_does_not_self_link(self):
        if os.uname().sysname != "Linux":
            self.skipTest("migrate.sh supports Linux/systemd only")
        self.assertTrue(SCRIPT.is_file())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bindir = root / "bin"
            (home / "workspace").mkdir(parents=True)
            legacy_cfg = home / ".config" / "kanban-bridge"
            legacy_cfg.mkdir(parents=True)
            env_file = legacy_cfg / "env"
            env_file.write_text(
                "BRIDGE_PORT=9555\n"
                "BRIDGE_BIND=0.0.0.0\n"
                "BRIDGE_CONTAINER_CLI=nerdctl\n"
                "BRIDGE_PUBLIC_URL=http://localhost:9555\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)

            workspace_link = home / "workspace" / "kb-agent"
            workspace_link.symlink_to(REPO)
            _write_stubs(bindir)

            proc = subprocess.run(
                [str(workspace_link / "migrate.sh"), "--dry-run"],
                env=_env_for(home, bindir),
                text=True,
                capture_output=True,
                timeout=60,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Workspace link already points at the repo", proc.stdout)
            self.assertIn("[dry-run] mkdir -p", proc.stdout)
            self.assertNotIn("Repointed " + str(workspace_link), proc.stdout)
            # N9: legacy BRIDGE_* values feed the dry-run preview.
            self.assertIn("poll http://127.0.0.1:9555/health", proc.stdout)
            self.assertIn("nerdctl build -t kb-agent:latest", proc.stdout)
            # The TOML conversion is previewed but must not write in dry-run.
            self.assertIn("Migrating", proc.stdout)
            self.assertFalse((home / ".config" / "kb-agent" / "config.toml").exists())

            resolved = Path(os.path.realpath(workspace_link))
            self.assertEqual(resolved, REPO.resolve())
            self.assertNotEqual(resolved, workspace_link)
            # Traversing the link and creating repos/ must not raise ELOOP.
            repos_dir = workspace_link / "repos"
            created = not repos_dir.exists()
            repos_dir.mkdir(parents=True, exist_ok=True)
            self.assertTrue(repos_dir.is_dir())
            if created:
                repos_dir.rmdir()


class TestMigrateShReposMove(unittest.TestCase):
    def test_non_dry_run_moves_repos_and_runs_install(self):
        if os.uname().sysname != "Linux":
            self.skipTest("migrate.sh supports Linux/systemd only")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bindir = root / "bin"
            repo_copy = root / "repo-copy"
            shutil.copytree(
                REPO,
                repo_copy,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "repos"),
            )
            # Stub install.sh so no systemd unit/service or Planka is touched.
            _write_exe(
                repo_copy / "install.sh",
                '#!/bin/sh\nprintf "stub-install-ran\\n" > "$HOME/install-ran"\n',
            )

            (home / "workspace").mkdir(parents=True)
            (home / ".config" / "kanban-bridge").mkdir(parents=True)
            env_file = home / ".config" / "kanban-bridge" / "env"
            env_file.write_text(
                "BRIDGE_PORT=9555\nBRIDGE_PUBLIC_URL=http://localhost:9555\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)

            old_repos = home / "dotfiles" / "kanban-bridge" / "repos"
            (old_repos / "demo" / ".git").mkdir(parents=True)
            (old_repos / "demo" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
            (old_repos / ".hidden-entry").write_text("hidden\n")
            (home / "workspace" / "kanban-bridge").symlink_to(
                home / "dotfiles" / "kanban-bridge"
            )
            workspace_link = home / "workspace" / "kb-agent"
            workspace_link.symlink_to(repo_copy)
            _write_stubs(bindir)

            proc = subprocess.run(
                [str(workspace_link / "migrate.sh")],
                env=_env_for(home, bindir),
                text=True,
                capture_output=True,
                timeout=90,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            # B2: every entry (including hidden) moved into the new repos dir.
            new_repos = repo_copy / "repos"
            self.assertTrue((new_repos / "demo" / ".git" / "HEAD").is_file())
            self.assertTrue((new_repos / ".hidden-entry").is_file())
            self.assertEqual(
                (new_repos / "demo" / ".git" / "HEAD").read_text(), "ref: refs/heads/main\n"
            )
            self.assertFalse(old_repos.exists())
            # The service install step actually ran (stubbed).
            self.assertTrue((home / "install-ran").is_file())
            # The legacy env file was converted into the sectioned TOML config.
            new_config = home / ".config" / "kb-agent" / "config.toml"
            self.assertTrue(new_config.is_file())
            self.assertEqual(new_config.stat().st_mode & 0o777, 0o600)
            cfg_text = new_config.read_text(encoding="utf-8")
            self.assertIn("[runtime]", cfg_text)
            self.assertIn('public_url = "http://localhost:9555"', cfg_text)
            # Compat link now points at the new workspace.
            compat = home / "workspace" / "kanban-bridge"
            self.assertTrue(compat.is_symlink())
            self.assertEqual(Path(os.path.realpath(compat)), repo_copy.resolve())


if __name__ == "__main__":
    unittest.main()
