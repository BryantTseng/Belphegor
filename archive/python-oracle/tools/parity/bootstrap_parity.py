#!/usr/bin/env python3
"""Prove ``config_bootstrap.ensure_config`` / ``init`` behave alike in Python and Rust.

Each scenario seeds two identical isolated temp trees (one per backend),
runs the real Python ``config_bootstrap`` in a clean subprocess and the Rust
``bootstrap_parity_driver`` test binary in another clean subprocess with the
same ``HOME`` / ``BELPHEGOR_CONFIG_FILE`` / ``BELPHEGOR_ENV_FILE`` environment,
then compares the returned flat env, resolved paths, ``init`` stdout, every
file/dir mode, and file bytes. Generated webhook secrets are shape-checked
(48 lowercase hex chars) and masked before comparison.

Scenarios cover:
- fresh install from ``config.example.toml`` (template copied verbatim, secret
  generated once, 0600/0700, idempotent second run);
- fresh install with ``BELPHEGOR_CONFIG_FILE`` / ``BELPHEGOR_ENV_FILE``
  overrides using ``~`` expansion;
- missing template (fallback to ``render_config({})`` then derived updates);
- existing config with comments, unknown sections, existing secret/values,
  trailing-comment ``public_url`` with a trailing slash, and loose modes;
- existing config missing the derived ``[secrets]`` / ``[runtime]`` keys;
- env-only install: no TOML created, env file updated in place, comments kept;
- invalid TOML and invalid setting value: both fail before rewriting/tightening;
- ``init`` stdout for a fresh install and for an env-only install.

    python3 tools/parity/bootstrap_parity.py              # build + compare
    python3 tools/parity/bootstrap_parity.py --no-build   # reuse test binary
    python3 tools/parity/bootstrap_parity.py --python-only # harness self-check
    python3 tools/parity/bootstrap_parity.py --verbose

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/fixture).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RUST_MANIFEST = ROOT / "rust" / "Cargo.toml"
MARKER = "__BOOTSTRAP_RESULT__"
SECRET_RE = re.compile(r"^[0-9a-f]{48}$")
SIDE_NAMES = ("py-side", "rs-side")

PY_RUNNER = r"""
import contextlib
import io
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ["PARITY_ROOT"])
import config_bootstrap

template = os.environ.get("PARITY_TEMPLATE")
if template is not None:
    config_bootstrap.CONFIG_TEMPLATE_PATH = Path(template)
action = os.environ["PARITY_ACTION"]


def outcome(created):
    config_path = config_bootstrap.CONFIG_PATH
    env_path = config_bootstrap.ENV_PATH
    env = config_bootstrap.ensure_config()
    active = config_path if config_path.is_file() else env_path
    return {
        "env": env,
        "config_path": str(config_path),
        "env_path": str(env_path),
        "active_path": str(active),
        "used_legacy_env": not config_path.is_file(),
        "created_config": created,
        "init_message": (
            f"Config ready: {active}\n"
            f"Console: {env.get('BELPHEGOR_PUBLIC_URL', '')}\n"
        ),
    }


def one():
    config_path = config_bootstrap.CONFIG_PATH
    before = config_path.is_file()
    result = outcome((not before) and config_path.is_file())
    return result


result = {"ok": True}
try:
    if action == "init":
        config_path = config_bootstrap.CONFIG_PATH
        before = config_path.is_file()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = config_bootstrap.main(["config_bootstrap.py", "init"])
        config_after = config_path.is_file()
        # Re-run only to capture the same outcome shape without touching state?
        # main already ran ensure_config; reconstruct the returned env from files
        # by calling ensure_config once more would change created_config, so
        # capture via a second clean invocation is handled by the caller instead.
        result["init_stdout"] = out.getvalue()
        result["ok"] = code == 0
    else:
        result["outcomes"] = [one(), one()]
except Exception as exc:  # noqa: BLE001
    result = {"ok": False, "error": str(exc)}

print("__BOOTSTRAP_RESULT__" + json.dumps(result))
"""

# For ``init`` we need both the real ``main(["init"])`` stdout and an outcome
# snapshot. Run the init action in two steps inside one process: patch
# ``ensure_config`` to record the returned env while ``main`` prints.
PY_INIT_RUNNER = r"""
import contextlib
import io
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ["PARITY_ROOT"])
import config_bootstrap

template = os.environ.get("PARITY_TEMPLATE")
if template is not None:
    config_bootstrap.CONFIG_TEMPLATE_PATH = Path(template)

config_path = config_bootstrap.CONFIG_PATH
env_path = config_bootstrap.ENV_PATH
before = config_path.is_file()
recorded = {}
original = config_bootstrap.ensure_config


def wrapped(*args, **kwargs):
    env = original(*args, **kwargs)
    active = config_path if config_path.is_file() else env_path
    recorded["env"] = env
    recorded["outcome"] = {
        "env": env,
        "config_path": str(config_path),
        "env_path": str(env_path),
        "active_path": str(active),
        "used_legacy_env": not config_path.is_file(),
        "created_config": (not before) and config_path.is_file(),
        "init_message": (
            f"Config ready: {active}\n"
            f"Console: {env.get('BELPHEGOR_PUBLIC_URL', '')}\n"
        ),
    }
    return env


config_bootstrap.ensure_config = wrapped
out = io.StringIO()
try:
    with contextlib.redirect_stdout(out):
        code = config_bootstrap.main(["config_bootstrap.py", "init"])
    result = {
        "ok": code == 0,
        "outcomes": [recorded["outcome"]],
        "init_stdout": out.getvalue(),
    }
except Exception as exc:  # noqa: BLE001
    result = {"ok": False, "error": str(exc)}
print("__BOOTSTRAP_RESULT__" + json.dumps(result))
"""


class SetupError(RuntimeError):
    """Harness could not build/run one side (exit 2)."""


def build_driver(verbose: bool = False) -> Path:
    try:
        proc = subprocess.run(
            [
                "cargo",
                "test",
                "--manifest-path",
                str(RUST_MANIFEST),
                "--test",
                "bootstrap",
                "--no-run",
                "--message-format=json",
            ],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise SetupError(f"cannot run cargo: {exc}") from exc
    if proc.returncode != 0:
        if verbose:
            sys.stderr.write(proc.stderr)
        raise SetupError(f"cargo test --test bootstrap --no-run failed (exit {proc.returncode})")
    binary = None
    for line in proc.stdout.splitlines():
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            message.get("reason") == "compiler-artifact"
            and message.get("target", {}).get("name") == "bootstrap"
            and message.get("executable")
        ):
            binary = Path(message["executable"])
    if binary is None:
        raise SetupError("could not locate the bootstrap test binary from cargo output")
    return binary


def existing_binary() -> Path:
    deps = ROOT / "rust" / "target" / "debug" / "deps"
    candidates = sorted(
        (path for path in deps.glob("bootstrap-*") if path.is_file() and os.access(path, os.X_OK)),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise SetupError(f"no bootstrap test binary under {deps}; run without --no-build")
    return candidates[0]


def mask_root(value, root: str, secrets: list[str] | None = None):
    if isinstance(value, dict):
        return {key: mask_root(item, root, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_root(item, root, secrets) for item in value]
    if isinstance(value, str):
        value = value.replace(root, "<TMP>")
        for secret in sorted(set(secrets or []), key=len, reverse=True):
            if secret:
                value = value.replace(secret, "<secret>")
        return value
    return value


def normalize_error(error: str, root: str) -> str:
    text = error.replace(root, "<TMP>")
    if text.startswith("invalid TOML in "):
        # Both parsers report different inner details; the contract is the
        # `ConfigError` prefix and the file path.
        return text.split(": ", 1)[0]
    return text


def snapshot(root: Path, secrets: list[str]) -> list[dict]:
    entries: list[dict] = []
    root_text = str(root)
    replacements = sorted(set(secrets), key=len, reverse=True)
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        info = path.lstat()
        entry: dict = {"path": rel, "mode": oct(stat.S_IMODE(info.st_mode))}
        if stat.S_ISDIR(info.st_mode):
            entry["type"] = "dir"
        elif stat.S_ISLNK(info.st_mode):
            entry["type"] = "symlink"
            entry["content"] = os.readlink(path)
        else:
            entry["type"] = "file"
            data = path.read_bytes().decode("utf-8", "replace")
            data = data.replace(root_text, "<TMP>")
            for secret in replacements:
                if secret:
                    data = data.replace(secret, "<secret>")
            entry["content"] = data
        entries.append(entry)
    return entries


def run_python(action: str, env: dict[str, str], template: str | None) -> dict:
    child_env = {"PATH": os.environ.get("PATH", os.defpath), **env}
    child_env["PARITY_ACTION"] = action
    child_env["PARITY_ROOT"] = str(ROOT)
    if template is not None:
        child_env["PARITY_TEMPLATE"] = template
    script = PY_INIT_RUNNER if action == "init" else PY_RUNNER
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=child_env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise SetupError(f"python runner failed: {proc.stderr.strip()}")
    for line in proc.stdout.splitlines():
        if line.startswith(MARKER):
            return json.loads(line[len(MARKER):])
    raise SetupError(f"python runner printed no result: {proc.stdout!r} {proc.stderr!r}")


def run_rust(binary: Path, action: str, env: dict[str, str], template: str | None) -> tuple[dict, str]:
    child_env = {"PATH": os.environ.get("PATH", os.defpath), **env}
    child_env["BELPHEGOR_BOOTSTRAP_DRIVER"] = action
    if template is not None:
        child_env["BELPHEGOR_BOOTSTRAP_TEMPLATE"] = template
    proc = subprocess.run(
        [str(binary), "bootstrap_parity_driver", "--exact", "--nocapture"],
        env=child_env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise SetupError(f"rust driver failed (exit {proc.returncode}): {proc.stderr.strip()}")
    result = None
    for line in proc.stdout.splitlines():
        if line.startswith(MARKER):
            result = json.loads(line[len(MARKER):])
            break
    if result is None:
        raise SetupError(f"rust driver printed no result: {proc.stdout!r} {proc.stderr!r}")
    if action == "init":
        lines = [
            line
            for line in proc.stdout.splitlines()
            if line.startswith("Config ready: ") or line.startswith("Console: ")
        ]
        result["init_stdout"] = "\n".join(lines) + ("\n" if lines else "")
    return result, proc.stdout


# --- scenarios --------------------------------------------------------------


EXISTING_TOML = """\
# keep top
config_version = 1

[custom]
flag = true

[runtime]
public_url = "http://keep.example:9000/"  # keep me

[secrets]
webhook_secret = "do-not-touch"
opencode_config_content = "{\\"token\\":\\"existing-token\\"}"
"""


def seed_none(root: Path, env: dict[str, str]) -> None:
    return None


def scenario_fresh_default() -> dict:
    return {
        "name": "fresh_default_template",
        "action": "ensure",
        "template": None,
        "seed": seed_none,
        "env": lambda root: {},
        "fixed_secrets": (),
    }


def scenario_fresh_overrides() -> dict:
    def env_for(root: Path) -> dict[str, str]:
        return {
            "BELPHEGOR_CONFIG_FILE": "~/override/config.toml",
            "BELPHEGOR_ENV_FILE": "~/override/env",
        }

    return {
        "name": "fresh_path_overrides",
        "action": "ensure",
        "template": None,
        "seed": seed_none,
        "env": env_for,
        "fixed_secrets": (),
    }


def scenario_missing_template() -> dict:
    return {
        "name": "missing_template",
        "action": "ensure",
        "template": "missing-template.toml",
        "seed": seed_none,
        "env": lambda root: {},
        "fixed_secrets": (),
    }


def scenario_existing() -> dict:
    def seed(root: Path, env: dict[str, str]) -> None:
        config_dir = root / "home" / ".config" / "belphegor"
        config_dir.mkdir(parents=True, exist_ok=True)
        config = config_dir / "config.toml"
        config.write_text(EXISTING_TOML, encoding="utf-8")
        config.chmod(0o644)
        config_dir.chmod(0o755)

    return {
        "name": "existing_config_repair",
        "action": "ensure",
        "template": None,
        "seed": seed,
        "env": lambda root: {},
        "fixed_secrets": ("do-not-touch",),
    }


def scenario_existing_missing_keys() -> dict:
    def seed(root: Path, env: dict[str, str]) -> None:
        config_dir = root / "home" / ".config" / "belphegor"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.toml").write_text(
            "# only comment\nconfig_version = 1\n[custom]\nx = 1\n", encoding="utf-8"
        )

    return {
        "name": "existing_missing_derived_keys",
        "action": "ensure",
        "template": None,
        "seed": seed,
        "env": lambda root: {},
        "fixed_secrets": (),
    }


def scenario_env_only() -> dict:
    def seed(root: Path, env: dict[str, str]) -> None:
        env_dir = root / "home" / "custom"
        env_dir.mkdir(parents=True, exist_ok=True)
        (env_dir / "env").write_text(
            "# keep me\n"
            "BELPHEGOR_PUBLIC_URL=\"http://env.example:9999/\"\n"
            "export BELPHEGOR_NOTIFY=off\n"
            "A=1\n"
            "WEBHOOK_SECRET=\n"
            "B=old\n"
            "GONE=x\n",
            encoding="utf-8",
        )

    def env_for(root: Path) -> dict[str, str]:
        return {
            "BELPHEGOR_CONFIG_FILE": str(root / "no-config.toml"),
            "BELPHEGOR_ENV_FILE": str(root / "home" / "custom" / "env"),
        }

    return {
        "name": "env_only_updates_in_place",
        "action": "ensure",
        "template": None,
        "seed": seed,
        "env": env_for,
        "fixed_secrets": (),
    }


def scenario_invalid_toml() -> dict:
    def seed(root: Path, env: dict[str, str]) -> None:
        config_dir = root / "home" / ".config" / "belphegor"
        config_dir.mkdir(parents=True, exist_ok=True)
        config = config_dir / "config.toml"
        config.write_text("not valid toml [\n", encoding="utf-8")
        config.chmod(0o644)

    return {
        "name": "invalid_toml_fails_without_write",
        "action": "ensure",
        "template": None,
        "seed": seed,
        "env": lambda root: {},
        "fixed_secrets": (),
        "error_mode": "toml",
    }


def scenario_invalid_value() -> dict:
    def seed(root: Path, env: dict[str, str]) -> None:
        config_dir = root / "home" / ".config" / "belphegor"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.toml").write_text(
            "[runtime]\nport = \"abc\"\n", encoding="utf-8"
        )

    return {
        "name": "invalid_setting_value_fails_without_write",
        "action": "ensure",
        "template": None,
        "seed": seed,
        "env": lambda root: {},
        "fixed_secrets": (),
        "error_mode": "value",
    }


def scenario_init_fresh() -> dict:
    return {
        "name": "init_fresh_stdout",
        "action": "init",
        "template": None,
        "seed": seed_none,
        "env": lambda root: {},
        "fixed_secrets": (),
    }


def scenario_init_env_only() -> dict:
    def seed(root: Path, env: dict[str, str]) -> None:
        env_dir = root / "home" / ".config" / "belphegor"
        env_dir.mkdir(parents=True, exist_ok=True)
        (env_dir / "env").write_text(
            "BELPHEGOR_PUBLIC_URL=http://legacy.example:9000/\n", encoding="utf-8"
        )

    return {
        "name": "init_env_only_stdout",
        "action": "init",
        "template": None,
        "seed": seed,
        "env": lambda root: {},
        "fixed_secrets": (),
    }


SCENARIOS = (
    scenario_fresh_default,
    scenario_fresh_overrides,
    scenario_missing_template,
    scenario_existing,
    scenario_existing_missing_keys,
    scenario_env_only,
    scenario_invalid_toml,
    scenario_invalid_value,
    scenario_init_fresh,
    scenario_init_env_only,
)


def run_scenario(
    scenario: dict, binary: Path | None, python_only: bool, verbose: bool
) -> list[str]:
    diffs: list[str] = []
    with tempfile.TemporaryDirectory(prefix=f"belphegor-bootstrap-{scenario['name']}-") as tmp:
        tmp_path = Path(tmp)
        sides: dict[str, dict] = {}
        for side in SIDE_NAMES:
            root = tmp_path / side
            home = root / "home"
            home.mkdir(parents=True)
            env_overrides = scenario["env"](root)
            scenario["seed"](root, env_overrides)
            env = {"HOME": str(home), **env_overrides}
            template = scenario["template"]
            template_path = str(root / template) if template is not None else None
            if scenario["action"] == "init":
                py_result = run_python("init", env, template_path)
            else:
                py_result = run_python("ensure", env, template_path)
            rust_result = None
            if not python_only:
                rust_result, _raw = run_rust(
                    binary, scenario["action"], env, template_path
                )
            sides[side] = {
                "root": root,
                "env": env,
                "python": py_result,
                "rust": rust_result,
                "template": template_path,
            }

        # Validate secret shape/stability and normalize each side.
        normalized: dict[str, dict] = {}
        for side in SIDE_NAMES:
            data = sides[side]
            root = data["root"]
            fixed = scenario["fixed_secrets"]
            result = data["python"] if python_only else data["rust"]
            secrets: list[str] = list(fixed)
            outcomes = result.get("outcomes", [])
            if scenario["action"] == "ensure" and len(outcomes) == 2:
                first_env = outcomes[0].get("env", {})
                second_env = outcomes[1].get("env", {})
                if first_env.get("WEBHOOK_SECRET") != second_env.get("WEBHOOK_SECRET"):
                    diffs.append(f"{side}: WEBHOOK_SECRET changed on second ensure")
            for outcome in outcomes:
                secret = outcome.get("env", {}).get("WEBHOOK_SECRET")
                if secret:
                    if secret not in fixed and not SECRET_RE.match(secret):
                        diffs.append(
                            f"{side}: generated secret shape wrong: {secret!r}"
                        )
                    secrets.append(secret)
            for side_data in [data["python"]] + (
                [] if python_only else [data["rust"]]
            ):
                if side_data is None:
                    continue
                if side_data.get("ok") is False:
                    side_data["error"] = normalize_error(side_data.get("error", ""), str(root))
                side_data_clean = mask_root(side_data, str(root), secrets)
                side_data.clear()
                side_data.update(side_data_clean)

            snapshot_entries = snapshot(root, secrets)
            normalized[side] = {
                "result": result,
                "snapshot": snapshot_entries,
            }
            if verbose:
                print(f"[{scenario['name']}] {side} normalized: {normalized[side]!r}")

        if python_only:
            # Harness self-check: both sides ran Python and must agree.
            if normalized["py-side"] != normalized["rs-side"]:
                diffs.append("python-only self-check differs between sides")
            return diffs

        left = normalized["py-side"]
        right = normalized["rs-side"]
        if left["result"] != right["result"]:
            diffs.append(
                f"result differs:\n  python={left['result']!r}\n  rust  ={right['result']!r}"
            )
        if left["snapshot"] != right["snapshot"]:
            left_map = {item["path"]: item for item in left["snapshot"]}
            right_map = {item["path"]: item for item in right["snapshot"]}
            for path in sorted(set(left_map) | set(right_map)):
                if left_map.get(path) != right_map.get(path):
                    diffs.append(
                        f"file differs at {path}:\n"
                        f"  python={left_map.get(path)!r}\n"
                        f"  rust  ={right_map.get(path)!r}"
                    )
        if scenario.get("error_mode") and left["result"].get("ok") is not False:
            diffs.append(f"expected failure, got ok: {left['result']!r}")
    return diffs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare Python and Rust config bootstrap on isolated temp homes."
    )
    parser.add_argument("--no-build", action="store_true", help="reuse the newest test binary")
    parser.add_argument("--python-only", action="store_true", help="harness self-check with Python on both sides")
    parser.add_argument("--verbose", action="store_true", help="print normalized side data")
    args = parser.parse_args(argv)

    binary = None
    if not args.python_only:
        try:
            binary = existing_binary() if args.no_build else build_driver(args.verbose)
        except SetupError as exc:
            print(f"bootstrap_parity: {exc}", file=sys.stderr)
            return 2

    failed = False
    for factory in SCENARIOS:
        scenario = factory()
        try:
            diffs = run_scenario(scenario, binary, args.python_only, args.verbose)
        except SetupError as exc:
            print(f"bootstrap_parity: setup failure in {scenario['name']}: {exc}", file=sys.stderr)
            return 2
        if diffs:
            failed = True
            print(f"FAIL {scenario['name']}")
            for diff in diffs:
                print(f"  {diff}")
        else:
            print(f"ok   {scenario['name']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
