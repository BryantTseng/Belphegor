"""Offline rehearsals for migrate_to_belphegor.sh.

The dry-run path is exercised with a fake ``$HOME`` and stub
``systemctl``/``lsof``/``curl`` binaries, so no live unit, Planka container, or
real config is touched. The script must never print config values.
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
SCRIPT = REPO / "migrate_to_belphegor.sh"

SECRET = "sk-belphegor-test-secret"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(stat.S_IRWXU)


def _write_stubs(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    # The new unit is never active; the legacy one is, so the preflight port
    # check passes and the script previews stopping it.
    _write_exe(
        bindir / "systemctl",
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"is-active --quiet belphegor.service"*) exit 1 ;;\n'
        '  *"is-active --quiet kb-agent.service"*) exit 0 ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n",
    )
    # Port 8787 is free for the rehearsal.
    _write_exe(bindir / "lsof", "#!/bin/sh\nexit 1\n")
    _write_exe(bindir / "curl", "#!/bin/sh\nexit 0\n")


def _env_for(home: Path, bindir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    return env


class TestMigrateToBelphegorScript(unittest.TestCase):
    def test_script_exists(self) -> None:
        self.assertTrue(SCRIPT.is_file(), f"missing {SCRIPT}")

    def test_bash_syntax_check(self) -> None:
        proc = subprocess.run(
            ["bash", "-n", str(SCRIPT)],
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_help_exits_zero(self) -> None:
        proc = subprocess.run(
            [str(SCRIPT), "--help"], text=True, capture_output=True, timeout=60
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--dry-run", proc.stdout)
        self.assertIn("--no-start", proc.stdout)

    def test_dry_run_previews_without_touching_files_or_printing_secrets(self) -> None:
        if os.uname().sysname != "Linux":
            self.skipTest("migrate_to_belphegor.sh supports Linux/systemd only")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bindir = root / "bin"
            old_cfg = home / ".config" / "kb-agent"
            old_cfg.mkdir(parents=True)
            config = old_cfg / "config.toml"
            config.write_text(
                "# Belphegor configuration\n"
                "[runtime]\n"
                'state_root = "~/.local/share/kb-agent"\n'
                'repos_root = "~/workspace/kb-agent/repos"\n'
                'agent_image = "kb-agent:latest"\n'
                "[secrets]\n"
                f'openrouter_api_key = "{SECRET}"\n',
                encoding="utf-8",
            )
            os.chmod(config, 0o600)
            env_file = old_cfg / "env"
            env_file.write_text(
                "KB_PORT=8787\n"
                "KB_AGENT_IMAGE=kb-agent:latest\n"
                f"OPENROUTER_API_KEY={SECRET}\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)
            state = home / ".local" / "share" / "kb-agent"
            state.mkdir(parents=True)
            (state / "run.json").write_text("{}", encoding="utf-8")

            _write_stubs(bindir)
            before = {p: p.read_bytes() for p in (config, env_file)}

            proc = subprocess.run(
                [str(SCRIPT), "--dry-run"],
                cwd=REPO,
                env=_env_for(home, bindir),
                text=True,
                capture_output=True,
                timeout=120,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            output = proc.stdout + proc.stderr
            self.assertIn("Belphegor migration from kb-agent names", output)
            self.assertIn("[dry-run] mkdir -p", output)
            self.assertIn("[dry-run] systemctl --user start belphegor.service", output)
            self.assertIn("would rewrite", output)
            # Secrets are never printed, even in dry-run previews.
            self.assertNotIn(SECRET, output)
            self.assertNotIn("openrouter_api_key", output)
            # Nothing was migrated or written.
            self.assertFalse((home / ".config" / "belphegor").exists())
            self.assertFalse((home / ".local" / "share" / "belphegor").exists())
            for path, original in before.items():
                self.assertEqual(path.read_bytes(), original, path)


def _make_fixture_repo(root: Path) -> Path:
    """Minimal repo copy with install.sh stubbed out.

    Only the files the script preflights (plus ``config.py`` for ``config_get``)
    are needed; a real copy keeps the path-rewrite helpers runnable.
    """
    src = root / "repo"
    src.mkdir()
    shutil.copy2(REPO / "migrate_to_belphegor.sh", src / "migrate_to_belphegor.sh")
    os.chmod(src / "migrate_to_belphegor.sh", 0o755)
    shutil.copy2(REPO / "migrate_env_prefix.py", src / "migrate_env_prefix.py")
    shutil.copy2(REPO / "config.py", src / "config.py")
    shutil.copy2(REPO / "settings_schema.py", src / "settings_schema.py")
    for name in ("config_bootstrap.py", "migrate_to_toml.py", "config.example.toml"):
        (src / name).write_text("", encoding="utf-8")
    _write_exe(
        src / "install.sh",
        '#!/bin/sh\nprintf "stub-install-ran\\n" > "$HOME/install-ran"\n',
    )
    return src


def _write_intermediate_stubs(bindir: Path) -> None:
    """belphegor.service is running against the intermediate kb-agent config."""
    bindir.mkdir(parents=True, exist_ok=True)
    _write_exe(
        bindir / "systemctl",
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"is-active --quiet belphegor.service"*) exit 0 ;;\n'
        '  *"is-active --quiet kb-agent.service"*) exit 1 ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n",
    )
    _write_exe(bindir / "lsof", "#!/bin/sh\nexit 1\n")
    _write_exe(bindir / "curl", "#!/bin/sh\nexit 0\n")
    _write_exe(bindir / "docker", "#!/bin/sh\nexit 1\n")


class TestMigrateToBelphegorNonDryRun(unittest.TestCase):
    def test_intermediate_handoff_moves_rewrites_and_restarts(self):
        if os.uname().sysname != "Linux":
            self.skipTest("migrate_to_belphegor.sh supports Linux/systemd only")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bindir = root / "bin"
            src = _make_fixture_repo(root)
            _write_intermediate_stubs(bindir)

            (home / "workspace").mkdir(parents=True)
            old_cfg = home / ".config" / "kb-agent"
            old_cfg.mkdir(parents=True)
            config = old_cfg / "config.toml"
            config.write_text(
                "[runtime]\n"
                'public_url = "http://localhost:9555"\n'
                'state_root = "~/.local/share/kb-agent"\n'
                'repos_root = "~/workspace/kb-agent/repos"\n'
                "[containers]\n"
                'agent_image = "kb-agent:latest"\n'
                "[secrets]\n"
                f'openrouter_api_key = "{SECRET}"\n',
                encoding="utf-8",
            )
            os.chmod(config, 0o600)
            env_file = old_cfg / "env"
            env_file.write_text(
                "KB_PORT=9555\n"
                "KB_AGENT_IMAGE=kb-agent:latest\n"
                "KB_CONTAINER_CLI=docker\n"
                f"OPENROUTER_API_KEY={SECRET}\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)

            old_state = home / ".local" / "share" / "kb-agent"
            old_state.mkdir(parents=True)
            (old_state / "run.json").write_text("{}", encoding="utf-8")

            unit_dir = home / ".config" / "systemd" / "user"
            unit_dir.mkdir(parents=True)
            (unit_dir / "kb-agent.service").write_text("[Service]\n", encoding="utf-8")

            proc = subprocess.run(
                [str(src / "migrate_to_belphegor.sh")],
                cwd=src,
                env=_env_for(home, bindir),
                text=True,
                capture_output=True,
                timeout=120,
            )

            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, output)

            new_cfg = home / ".config" / "belphegor"
            self.assertTrue((new_cfg / "config.toml").is_file())
            self.assertTrue(old_cfg.is_symlink())
            migrated = (new_cfg / "config.toml").read_text(encoding="utf-8")
            self.assertIn("~/.local/share/belphegor", migrated)
            self.assertIn("~/workspace/belphegor/repos", migrated)
            self.assertIn("belphegor:latest", migrated)
            self.assertNotIn("kb-agent", migrated)

            backups = list(new_cfg.glob("config.toml.bak.*"))
            self.assertTrue(backups, output)
            self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
            self.assertIn("kb-agent", backups[0].read_text(encoding="utf-8"))

            self.assertTrue((home / ".local" / "share" / "belphegor" / "run.json").is_file())
            self.assertFalse(old_state.exists())

            ws_new = home / "workspace" / "belphegor"
            ws_old = home / "workspace" / "kb-agent"
            self.assertTrue(ws_new.is_symlink())
            self.assertEqual(Path(os.path.realpath(ws_new)), src.resolve())
            self.assertTrue(ws_old.is_symlink())
            self.assertEqual(Path(os.path.realpath(ws_old)), src.resolve())

            self.assertFalse((unit_dir / "kb-agent.service").exists())
            self.assertTrue((home / "install-ran").is_file())
            self.assertIn("Stopping belphegor.service (intermediate kb-agent install)", output)
            self.assertIn("Belphegor is healthy", output)
            # Secrets never reach stdout/stderr, even from rewrites/backups.
            self.assertNotIn(SECRET, output)
            self.assertNotIn("openrouter_api_key", output)


if __name__ == "__main__":
    unittest.main()
