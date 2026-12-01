"""Fake-$HOME rehearsal for migrate.sh's workspace symlink guard (B1).

The test runs ``migrate.sh --dry-run`` only, with a stub ``systemctl``/``curl``
and a temporary HOME, so no live service or real config is touched.
"""

from __future__ import annotations

import os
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


class TestMigrateShWorkspaceGuard(unittest.TestCase):
    def test_reached_through_workspace_symlink_does_not_self_link(self):
        if os.uname().sysname != "Linux":
            self.skipTest("migrate.sh supports Linux/systemd only")
        self.assertTrue(SCRIPT.is_file())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bindir = root / "bin"
            bindir.mkdir(parents=True)
            (home / "workspace").mkdir(parents=True)
            legacy_cfg = home / ".config" / "kanban-bridge"
            legacy_cfg.mkdir(parents=True)
            env_file = legacy_cfg / "env"
            env_file.write_text(
                "BRIDGE_PORT=8787\nBRIDGE_PUBLIC_URL=http://localhost:8787\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)

            workspace_link = home / "workspace" / "kb-agent"
            workspace_link.symlink_to(REPO)

            _write_exe(
                bindir / "systemctl",
                "#!/bin/sh\n"
                'case "$*" in\n'
                '  *"is-active --quiet kanban-bridge"*) exit 0 ;;\n'
                '  *"is-active --quiet kb-agent"*) exit 1 ;;\n'
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            _write_exe(bindir / "curl", "#!/bin/sh\nexit 0\n")

            env = dict(os.environ)
            env["HOME"] = str(home)
            env["PATH"] = f"{bindir}:{env['PATH']}"
            proc = subprocess.run(
                [str(workspace_link / "migrate.sh"), "--dry-run"],
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Workspace link already points at the repo", proc.stdout)
            self.assertIn("[dry-run] mkdir -p", proc.stdout)
            self.assertNotIn("Repointed " + str(workspace_link), proc.stdout)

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


if __name__ == "__main__":
    unittest.main()
