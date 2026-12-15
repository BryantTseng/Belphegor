"""Fake-$HOME smoke tests for install.sh (Rust daemon installer).

The script must work from a clean HOME with no python3/uv: it builds the
release binary with cargo, installs ``~/.local/bin/belphegord``, runs
``belphegord --init-config``, links the repo, installs/enables the systemd
unit, leaves existing configs and provider skill directories untouched.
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
REQUIRED_FILES = (
    "install.sh",
    "belphegor.service",
    "config.example.toml",
    "rust/Cargo.toml",
    "rust/Cargo.lock",
)

# The installed binary fake: behaves like `belphegord --init-config` (creates a
# private config only when absent) and records every invocation.
FAKE_BELPHEGORD = """#!/bin/sh
printf '%s\\n' "$*" >> "$HOME/stub-belphegord.log"
if [ "${1:-}" = "--init-config" ]; then
  cfg="${BELPHEGOR_CONFIG_FILE:-$HOME/.config/belphegor/config.toml}"
  if [ ! -f "$cfg" ]; then
    dir="$(dirname "$cfg")"
    mkdir -p "$dir"
    chmod 700 "$dir"
    {
      printf '# Belphegor configuration (the only file you edit).\\n'
      printf 'config_version = 1\\n\\n[secrets]\\n'
      printf 'webhook_secret = "stubsecret"\\n'
    } > "$cfg"
    chmod 600 "$cfg"
  fi
fi
exit 0
"""

FAKE_CARGO = f"""#!/bin/sh
printf '%s\\n' "$*" >> "$HOME/stub-cargo.log"
if [ "$1" != "build" ]; then
  echo "unexpected cargo args: $*" >&2
  exit 1
fi
mkdir -p target/release
cat > target/release/belphegord <<'BELPHEGORD_EOF'
{FAKE_BELPHEGORD}BELPHEGORD_EOF
chmod +x target/release/belphegord
"""


def _write_exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(stat.S_IRWXU)


def _make_fixture(root: Path) -> Path:
    """Minimal repo copy: install.sh needs these files but not the full tree."""
    src = root / "repo"
    src.mkdir()
    for name in REQUIRED_FILES:
        target = src / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            (REPO / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    (src / "install.sh").chmod(stat.S_IRWXU)
    (src / "belphegor.service").write_text(
        "[Service]\nExecStart=%h/.local/bin/belphegord\n", encoding="utf-8"
    )
    return src


def _write_stubs(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    _write_exe(bindir / "cargo", FAKE_CARGO)
    _write_exe(
        bindir / "systemctl",
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$HOME/stub-systemctl.log\"\nexit 0\n",
    )
    # The installer must never need or call these.
    for name in ("python3", "uv"):
        _write_exe(
            bindir / name,
            f"#!/bin/sh\nprintf 'called\\n' >> \"$HOME/forbidden-{name}.log\"\nexit 99\n",
        )


def _env_for(home: Path, bindir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    for key in ("BELPHEGOR_CONFIG_FILE", "BELPHEGOR_ENV_FILE"):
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
        self.binary = self.home / ".local" / "bin" / "belphegord"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.src / "install.sh")],
            env=env or _env_for(self.home, self.bindir),
            text=True,
            capture_output=True,
            timeout=60,
        )

    def _assert_no_python_or_uv(self):
        for name in ("python3", "uv"):
            self.assertFalse(
                (self.home / f"forbidden-{name}.log").exists(),
                f"install.sh invoked {name}",
            )
        script = (self.src / "install.sh").read_text(encoding="utf-8")
        self.assertNotIn("config_bootstrap.py", script)

    def test_fresh_install_builds_installs_and_bootstraps(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self._assert_no_python_or_uv()

        # cargo built the locked release daemon and the binary was installed 0755.
        self.assertEqual(
            (self.home / "stub-cargo.log").read_text(encoding="utf-8").splitlines(),
            ["build --release --locked"],
        )
        self.assertTrue(self.binary.is_file())
        self.assertEqual(stat.S_IMODE(self.binary.stat().st_mode), 0o755)
        self.assertIn("stub-belphegord.log", self.binary.read_text(encoding="utf-8"))
        self.assertEqual(
            (self.home / "stub-belphegord.log").read_text(encoding="utf-8").splitlines(),
            ["--init-config"],
        )

        # --init-config created the private config via the installed binary.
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

        # Unit copied and enabled; symlink points at the repo.
        self.assertTrue(self.unit.is_file())
        self.assertEqual(
            self.unit.read_text(encoding="utf-8"),
            "[Service]\nExecStart=%h/.local/bin/belphegord\n",
        )
        self.assertEqual(
            (self.home / "stub-systemctl.log").read_text(encoding="utf-8").splitlines(),
            ["--user daemon-reload", "--user enable belphegor.service"],
        )
        link = self.home / "workspace" / "belphegor"
        self.assertTrue(link.is_symlink())
        self.assertEqual(Path(os.path.realpath(link)), Path(os.path.realpath(self.src)))
        self.assertIn("belphegord", proc.stdout)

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
        self.assertEqual(
            (self.home / "stub-belphegord.log").read_text(encoding="utf-8").splitlines(),
            ["--init-config", "--init-config"],
        )
        self._assert_no_python_or_uv()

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
        self.assertFalse((self.home / ".config" / "opencode" / "skills").exists())

        script = (self.src / "install.sh").read_text(encoding="utf-8")
        self.assertNotIn("remove_stale_skill_links", script)
        self.assertNotIn("points_into_repo_skills", script)
        self.assertNotIn(".claude/skills", script)
        self.assertNotIn(".config/opencode/skills", script)
        self.assertNotIn("workspace/.claude/skills", script)

    def test_missing_cargo_fails_cleanly(self):
        root = Path(self.tmp.name)
        empty_bin = root / "no-cargo-bin"
        empty_bin.mkdir()
        dirname = shutil.which("dirname")
        self.assertIsNotNone(dirname)
        (empty_bin / "dirname").symlink_to(dirname)
        env = _env_for(self.home, self.bindir)
        env["PATH"] = str(empty_bin)

        proc = subprocess.run(
            ["/bin/bash", str(self.src / "install.sh")],
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("cargo not found", proc.stderr)
        self.assertFalse(self.binary.exists())
        self.assertFalse(self.config.exists())
        self.assertFalse(self.unit.exists())


if __name__ == "__main__":
    unittest.main()
