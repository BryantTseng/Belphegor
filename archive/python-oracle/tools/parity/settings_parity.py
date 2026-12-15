#!/usr/bin/env python3
"""Prove ``/api/settings`` and ``/api/settings/meta`` answer alike on Python and Rust.

Seeds two scenarios, each in its own temp tree both backends read: (1)
``defaults`` — a ``config.toml`` with ``[runtime]``, ``[models]``, ``[paths]``
and ``[pricing]`` values that partly conflict with env overrides, two env-only
keys, one value with surrounding whitespace and no secrets; (2) ``secrets`` —
one secret only in ``[secrets]``, the other only in the env map, and a
non-secret override that differs from (1). Each config file is written once,
before either side starts; the real Python handler then runs in-process over it
(``runtime.CONFIG_FILE_PATH``/``ENV``, ``os.environ`` for the env-file path) and
a fresh ``belphegord`` gets the same file and the same env map, because Rust
reads both once at startup.

Cases per scenario: ``GET /api/settings``, ``GET /api/settings/meta`` and one
repeat of ``/api/settings``. Both the parsed JSON (values and ordered keys) and
the raw bodies are diffed; only the scenario root (``<tmp>``) and the
``+build.<count>.<sha>[.dirty]`` version metadata (``<build>``) are masked, so
a changed value, a reordered key or a different separator still fails. Each
scenario also asserts that neither raw body contains either seeded secret.

    python3 tools/parity/settings_parity.py              # build + compare
    python3 tools/parity/settings_parity.py --no-build   # reuse the binary
    python3 tools/parity/settings_parity.py --python-only # harness self-check

``--python-only`` starts no Rust side: it pins every case's Python status,
prints the masked bodies and proves the mask erases the seeded root and the
build metadata, so the fixture and normalizer can be verified while the Rust
routes are still missing.

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/server not
ready).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

# ``runtime`` indexes WEBHOOK_SECRET at import; a host config normally supplies
# it, and a scenario replaces ``runtime.ENV`` before any request is served.
os.environ.setdefault("WEBHOOK_SECRET", "parity-bootstrap")

import check_parity  # noqa: E402
import check_rust  # noqa: E402
import config as config_mod  # noqa: E402
from belphegor import runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402

SETTINGS_PATH = "/api/settings"
META_PATH = "/api/settings/meta"
DEFAULT_TIMEOUT = 10.0

# The HTTP contract both backends answer with.
EDITABLE_COUNT = 30
VALUE_COUNT = 43
SECRET_COUNT = 2
RESTART_COUNT = 26

TMP_MASK = "<tmp>"
BUILD_MASK = "<build>"
_BUILD_RE = re.compile(r"\+build\.[0-9A-Za-z.-]+")
# Read by ``get_settings_meta`` through the no-argument ``legacy_env_path()``.
_ENV_KEYS = ("HOME", "BELPHEGOR_CONFIG_FILE", "BELPHEGOR_ENV_FILE")

DEFAULTS_TOML = """\
[runtime]
agent_provider = "claude"
max_concurrent = 5
run_timeout = 7200
notify = "off"

[models]
opencode = "openrouter/openai/gpt-5"
worker = "openrouter/openai/gpt-5-mini"
opencode_agent = "  build  "

[paths]
tasks_root = "{root}/tasks"
extra_repos = ["alpha={root}/repos/a"]

[pricing]
catalog_timeout = 12.5
cache_ttl = 3600
"""

SECRETS_TOML = """\
[runtime]
max_concurrent = 7
run_timeout = 7200

[models]
opencode_agent = "build"

[secrets]
webhook_secret = "toml-s3cret-token"
"""


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- mask --------------------------------------------------------------------


def mask_string(value: str, roots: tuple[str, ...]) -> str:
    """Replace each seeded root, then any ``+build.<count>.<sha>`` suffix."""
    for root in roots:
        value = value.replace(root, TMP_MASK)
    return _BUILD_RE.sub(BUILD_MASK, value)


def normalize(payload, roots: tuple[str, ...]):
    """Mask roots and build metadata; every value, key and key order stays exact."""
    if isinstance(payload, dict):
        return {key: normalize(value, roots) for key, value in payload.items()}
    if isinstance(payload, list):
        return [normalize(item, roots) for item in payload]
    if isinstance(payload, str):
        return mask_string(payload, roots)
    return payload


def diff_bodies(python_raw: str, rust_raw: str, roots: tuple[str, ...]) -> list[str]:
    """Diff the masked raw bodies: order, separators and values all matter."""
    left = mask_string(python_raw, roots)
    right = mask_string(rust_raw, roots)
    if left == right:
        return []
    index = next(
        (i for i, (a, b) in enumerate(zip(left, right)) if a != b),
        min(len(left), len(right)),
    )
    return [f"raw body: byte {index}: {left[index:index + 60]!r} != {right[index:index + 60]!r}"]


# --- fixture -----------------------------------------------------------------


def scenario_env(tree: Path, extra: dict[str, str]) -> dict[str, str]:
    """The one env map both sides get; ``{root}`` in an override means the tree."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tree / "home"),
        "BELPHEGOR_CONFIG_FILE": str(tree / "config.toml"),
        "BELPHEGOR_ENV_FILE": str(tree / "home" / ".config" / "belphegor" / "env"),
        "BELPHEGOR_BOARD_DB": str(tree / "board.sqlite3"),
        "BELPHEGOR_STATE_ROOT": str(tree / "state"),
    }
    for key, value in extra.items():
        env[key] = value.replace("{root}", str(tree))
    return env


def scenarios() -> list[dict]:
    """The two scenarios; each config file is written before either server starts."""
    return [
        {
            "name": "defaults",
            "toml": DEFAULTS_TOML,
            "env": {
                # Both conflict with the TOML values above: the file must win.
                "BELPHEGOR_MAX_CONCURRENT": "3",
                "BELPHEGOR_OPENCODE_MODEL": "openrouter/env/should-lose",
                "BELPHEGOR_REPOS_ROOT": "{root}/repos",  # env only
                "BELPHEGOR_MAX_ATTACHMENT_MB": "64",  # env only
            },
            "secrets": (),
        },
        {
            "name": "secrets",
            "toml": SECRETS_TOML,
            "env": {
                "BELPHEGOR_MAX_CONCURRENT": "3",  # TOML 7 must win
                "OPENCODE_CONFIG_CONTENT": '{"key": "env-s3cret-token"}',
            },
            # Only the tokens are checked: the env one is escaped inside JSON.
            "secrets": ("toml-s3cret-token", "env-s3cret-token"),
        },
    ]


def seed_scenario(tree: Path, scenario: dict) -> tuple[Path, dict[str, str]]:
    """Write the scenario's ``config.toml`` and return it with the shared env map."""
    (tree / "home").mkdir(parents=True, exist_ok=True)
    config_path = tree / "config.toml"
    config_path.write_text(
        scenario["toml"].replace("{root}", str(tree)), encoding="utf-8"
    )
    return config_path, scenario_env(tree, scenario["env"])


# --- requests ----------------------------------------------------------------


def request_cases() -> list[dict]:
    """The three requests; ``expect`` is the Python status each must answer."""
    return [
        {"path": SETTINGS_PATH, "expect": 200},
        {"path": META_PATH, "expect": 200},
        # A repeat proves both sides answer the same thing twice in a row.
        {"path": SETTINGS_PATH, "expect": 200},
    ]


def request(base_url: str, path: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Fetch one path verbatim and keep both the parsed body and the raw text."""
    url = base_url.rstrip("/") + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "body": None, "raw": None, "error": str(exc)}
    raw = body.decode("utf-8", "replace")
    try:
        return {"status": status, "body": json.loads(raw), "raw": raw, "error": None}
    except ValueError as exc:
        return {
            "status": status,
            "body": None,
            "raw": raw,
            "error": f"body is not JSON: {exc}: {raw[:200]!r}",
        }


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over the scenario's config and env."""

    def __init__(self, config_path: Path, env: dict[str, str]):
        self.config_path = config_path
        self.env = env
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.saved_env: dict[str, str | None] = {}
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.saved = {
            name: getattr(runtime, name) for name in ("CONFIG_FILE_PATH", "ENV")
        }
        self.saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        runtime.CONFIG_FILE_PATH = self.config_path
        runtime.ENV = config_mod.load_config_env(self.env, path=self.config_path)
        for key in _ENV_KEYS:
            os.environ[key] = self.env[key]
        self.server = web_server.DisconnectQuietHTTPServer(
            ("127.0.0.1", 0), web_server.Handler
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def __exit__(self, *_exc) -> bool:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        for name, value in self.saved.items():
            setattr(runtime, name, value)
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


class RustServer:
    """A fresh ``belphegord`` on a free port with the same config file and env."""

    def __init__(self, env: dict[str, str], verbose: bool = False):
        self.env = env
        self.verbose = verbose
        self.proc: subprocess.Popen | None = None
        self.tail: list[str] = []
        self.base_url = ""

    def __enter__(self) -> "RustServer":
        if not check_rust.BINARY.is_file():
            raise SetupError(f"binary missing: {check_rust.BINARY}")
        port = check_rust.free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        self.proc = subprocess.Popen(
            [str(check_rust.BINARY), "--bind", "127.0.0.1", "--port", str(port)],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._pump, daemon=True).start()
        if not check_rust.wait_ready(self.base_url, self.proc):
            check_rust.quit_server(self.proc)
            raise SetupError(
                f"belphegord not ready at {self.base_url} within "
                f"{check_rust.READY_TIMEOUT:.0f}s (exit {self.proc.poll()}): "
                + " | ".join(self.tail)
            )
        return self

    def _pump(self) -> None:
        for line in self.proc.stdout or ():
            self.tail.append(line.rstrip())
            if self.verbose:
                print(line, end="", file=sys.stderr)

    def __exit__(self, *_exc) -> bool:
        if self.proc is not None:
            check_rust.quit_server(self.proc)
        return False


# --- runner ------------------------------------------------------------------


def shape_diffs(path: str, body) -> list[str]:
    """Pin the fixed contract shape of the Python reference body."""
    if not isinstance(body, dict):
        return [f"$.body: expected an object, got {type(body).__name__}"]
    if path == SETTINGS_PATH:
        if len(body) != EDITABLE_COUNT:
            return [f"$.body: {len(body)} editable keys != {EDITABLE_COUNT}"]
        return []
    counts = {
        "values": len(body.get("values") or {}),
        "secrets": len(body.get("secrets") or {}),
        "restart_keys": len(body.get("restart_keys") or []),
    }
    expected = {
        "values": VALUE_COUNT,
        "secrets": SECRET_COUNT,
        "restart_keys": RESTART_COUNT,
    }
    diffs = [
        f"$.{name}: {counts[name]} != {expected[name]}"
        for name in expected
        if counts[name] != expected[name]
    ]
    if not all(isinstance(value, bool) for value in (body.get("secrets") or {}).values()):
        diffs.append("$.secrets: values must be booleans")
    return diffs


def diff_reference(case: dict, python: dict) -> list[str]:
    """The Python answer must be the pinned status, shape and JSON."""
    if python["error"]:
        return [f"python: {python['error']}"]
    if python["status"] != case["expect"]:
        return [f"python status: {case['expect']!r} != {python['status']!r}"]
    return shape_diffs(case["path"], python["body"])


def diff_answers(python: dict, rust: dict, roots: tuple[str, ...]) -> list[str]:
    """Diff one request pair: status, parsed JSON, key order, then the raw body."""
    diffs: list[str] = []
    for side, result in (("python", python), ("rust", rust)):
        if result["error"]:
            diffs.append(f"{side}: {result['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    left = normalize(python["body"], roots)
    right = normalize(rust["body"], roots)
    diffs.extend(check_parity.compare(left, right))
    # compare() sorts keys, so a pure reordering needs the ordered walk too.
    diffs.extend(
        check_parity.compare_key_order(
            check_parity.key_order(left), check_parity.key_order(right)
        )
    )
    diffs.extend(diff_bodies(python["raw"], rust["raw"], roots))
    return diffs


def check_secrets(answers: list[tuple[str, str]], secrets: tuple[str, ...]) -> list[str]:
    """Neither raw body may contain a seeded secret value."""
    return [
        f"{path}: leaked a secret value"
        for path, raw in answers
        for secret in secrets
        if secret in raw
    ]


def _emit(path: str, diffs: list[str]) -> bool:
    """Print one `OK`/`DIFF` line plus its diff lines; True when it differed."""
    if not diffs:
        print(f"OK {path}")
        return False
    print(f"DIFF {path}")
    for line in diffs:
        print(f"  {line}")
    return True


def run_compare(
    python_url: str,
    rust_url: str,
    cases: list[dict],
    roots: tuple[str, ...],
    secrets: tuple[str, ...] = (),
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, int, bool]:
    """Send every case to both URLs; return (ok, total, any secret leaked)."""
    failed = 0
    answers: list[tuple[str, str]] = []
    for case in cases:
        path = case["path"]
        python = request(python_url, path, timeout)
        diffs = diff_reference(case, python)
        rust = request(rust_url, path, timeout)
        if not diffs:
            diffs = diff_answers(python, rust, roots)
        for side in (python, rust):
            if side["raw"] is not None:
                answers.append((path, side["raw"]))
        failed += _emit(path, diffs)
    leaks = check_secrets(answers, secrets)
    if leaks:
        _emit("secret leak", leaks)
    return len(cases) - failed, len(cases), bool(leaks)


def run_python_only(
    python_url: str,
    cases: list[dict],
    roots: tuple[str, ...],
    secrets: tuple[str, ...] = (),
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, int, bool]:
    """Pin every Python status, print the masked bodies, prove the mask erases."""
    failed = 0
    answers: list[tuple[str, str]] = []
    for case in cases:
        path = case["path"]
        python = request(python_url, path, timeout)
        diffs = diff_reference(case, python)
        masked = ""
        if python["raw"] is not None:
            answers.append((path, python["raw"]))
            masked = mask_string(python["raw"], roots)
            diffs.extend(
                f"masked body still contains {root!r}"
                for root in roots
                if root in masked
            )
            if _BUILD_RE.search(python["raw"]) and _BUILD_RE.search(masked):
                diffs.append("build metadata survived masking")
            once = normalize(python["body"], roots)
            if normalize(once, roots) != once:
                diffs.append("normalize is not idempotent")
        failed += _emit(path, diffs)
        if masked:
            print(f"  {masked}")
    leaks = check_secrets(answers, secrets)
    if leaks:
        _emit("secret leak", leaks)
    return len(cases) - failed, len(cases), bool(leaks)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare /api/settings and /api/settings/meta on Python and belphegord."
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python side and check the mask",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="stream the server's output"
    )
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "settings_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(
                    f"settings_parity: cargo build failed (exit {code})",
                    file=sys.stderr,
                )
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"settings_parity: binary missing: {check_rust.BINARY}", file=sys.stderr
            )
            return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-settings-parity-") as tmp_name:
        base = Path(tmp_name).resolve()
        cases = request_cases()
        ok = total = 0
        leaked = False
        for scenario in scenarios():
            tree = base / scenario["name"]
            config_path, env_map = seed_scenario(tree, scenario)
            roots = (str(tree),)
            try:
                with PythonServer(config_path, env_map) as python:
                    if args.python_only:
                        scenario_ok, scenario_total, scenario_leak = run_python_only(
                            python.base_url, cases, roots, scenario["secrets"]
                        )
                    else:
                        with RustServer(env_map, verbose=args.verbose) as rust:
                            scenario_ok, scenario_total, scenario_leak = run_compare(
                                python.base_url,
                                rust.base_url,
                                cases,
                                roots,
                                scenario["secrets"],
                            )
            except SetupError as exc:
                print(f"settings_parity: {exc}", file=sys.stderr)
                return 2
            ok += scenario_ok
            total += scenario_total
            leaked = leaked or scenario_leak
        suffix = " (python-only)" if args.python_only else ""
        print(f"settings parity: {ok}/{total} requests OK{suffix}")
        return 1 if ok != total or leaked else 0


if __name__ == "__main__":
    raise SystemExit(main())
