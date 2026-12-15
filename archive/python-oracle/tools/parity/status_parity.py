#!/usr/bin/env python3
"""Prove ``GET /api/status`` answers alike on Python and Rust.

Seeds one temp tree per scenario (config.toml, env file paths, ``repos/`` with
several ``.git`` repos, a dot dir that must be ignored, plain dirs, extra repos
via ``BELPHEGOR_REPOS``, and a pricing cache in ``state/``), starts the real
Python handler in-process over that tree and ``belphegord`` with the same env,
then sends ``GET /api/status`` to both. Only ``uptime_sec``,
``pricing.cache_age_sec``, ``pricing.cache_fetched_at`` and ``+build.*`` metadata
inside ``version`` are masked; paths and every other value compare exactly.
Status, the selected headers, ordered key structure and parsed JSON body are
diffed.

    python3 tools/parity/status_parity.py              # build + compare
    python3 tools/parity/status_parity.py --no-build   # reuse the binary
    python3 tools/parity/status_parity.py --python-only # harness self-check

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/server not
ready).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

os.environ.setdefault("WEBHOOK_SECRET", "parity-bootstrap")

import check_parity  # noqa: E402
import check_rust  # noqa: E402
import config as config_mod  # noqa: E402
from belphegor import runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from providers import pricing as pricing_mod  # noqa: E402

STATUS_PATH = "/api/status"
DEFAULT_TIMEOUT = 10.0
HEADER_SUBSET = check_parity.HEADER_SUBSET

STATUS_KEYS = [
    "ok",
    "board",
    "agent",
    "version",
    "trigger_label",
    "max_concurrent",
    "run_timeout",
    "shutting_down",
    "uptime_sec",
    "active_jobs",
    "repos",
    "board_url",
    "config_path",
    "env_path",
    "pricing",
]
PRICING_KEYS = [
    "cached_models_count",
    "cache_age_sec",
    "cache_fetched_at",
    "cache_stale",
    "configured",
]
CONFIGURED_KEYS = [
    "BELPHEGOR_OPENCODE_MODEL",
    "BELPHEGOR_WORKER_MODEL",
    "BELPHEGOR_REVIEWER_MODEL",
    "BELPHEGOR_ORCHESTRATOR_MODEL",
    "BELPHEGOR_AUDITOR_MODEL",
    "BELPHEGOR_CLAUDE_MODEL",
]
MODEL_KEYS = ["model", "input_per_m", "output_per_m", "cache_read_per_m"]
CLOCK_KEYS = {"uptime_sec", "cache_age_sec", "cache_fetched_at"}
BUILD_RE = re.compile(r"\+build\.[0-9A-Za-z.-]+")
ID_MASK = check_parity.ID_MASK
BUILD_MASK = check_parity.BUILD_MASK

RUNTIME_GLOBALS = (
    "CONFIG_FILE_PATH",
    "ENV_FILE_PATH",
    "ENV",
    "BOARD",
    "AGENT",
    "AGENT_NAME",
    "TRIGGER_LABEL",
    "MAX_CONCURRENT",
    "RUN_TIMEOUT",
    "REPOS_ROOT",
    "EXPLICIT_REPOS",
    "STATE_ROOT",
    "START_TIME",
)

MODEL_TABLE = {
    "google/gemini-2.5-flash": [0.3e-6, 2.5e-6, 0.075e-6, 0.0],
    "gemini-2.5-flash": [0.3e-6, 2.5e-6, 0.075e-6, 0.0],
    "anthropic/claude-haiku-5.5": [0.1e-6, 0.5e-6, 0.0, 0.0],
    "bare-unique": [1e-6, 2e-6, 3e-6, 0.0],
}


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- mask --------------------------------------------------------------------


def normalize(payload):
    """Mask clock values and version build metadata only; paths stay exact."""
    if isinstance(payload, dict):
        out = {}
        for key, value in payload.items():
            if key in CLOCK_KEYS:
                out[key] = ID_MASK if value not in (None, "") else value
            elif key == "version" and isinstance(value, str):
                out[key] = BUILD_RE.sub(BUILD_MASK, value)
            else:
                out[key] = normalize(value)
        return out
    if isinstance(payload, list):
        return [normalize(item) for item in payload]
    return payload


# --- fixture -----------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _fake_repo(path: Path) -> None:
    (path / ".git").mkdir(parents=True, exist_ok=True)


def _seed_pricing_cache(tree: Path, mode: str) -> None:
    path = tree / "state" / "openrouter-pricing-cache.json"
    if mode == "missing":
        return
    if mode == "corrupt":
        _write(path, "not json\n")
        return
    fetched_at = int(time.time()) - 5 if mode == "fresh" else 1_700_000_000
    _write(path, json.dumps({"fetched_at": fetched_at, "models": MODEL_TABLE}))


def seed_scenario(tree: Path, name: str) -> tuple[Path, dict[str, str], dict]:
    """Write one scenario's tree and return config path, env and expectations."""
    tree = Path(tree).resolve()
    for sub in ("home", "state", "tasks", "repos", "elsewhere"):
        (tree / sub).mkdir(parents=True, exist_ok=True)
    repos = tree / "repos"
    for repo in ("alpha", "Charlie", "zeta", ".hidden"):
        _fake_repo(repos / repo)
    (repos / "plain").mkdir()
    _write(repos / "notes.txt", "not a repo\n")
    extra_repo = tree / "elsewhere" / "beta"
    extra_repo.mkdir()
    config_path = tree / "config.toml"
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tree / "home"),
        "WEBHOOK_SECRET": "parity-bootstrap",
        "BELPHEGOR_CONFIG_FILE": str(config_path),
        "BELPHEGOR_ENV_FILE": str(tree / "home" / ".config" / "belphegor" / "env"),
        "BELPHEGOR_BOARD_DB": str(tree / "board.sqlite3"),
        "BELPHEGOR_BOARD_ATTACHMENTS": str(tree / "attachments"),
        "BELPHEGOR_STATE_ROOT": str(tree / "state"),
        "BELPHEGOR_TASKS_ROOT": str(tree / "tasks"),
        "BELPHEGOR_REPOS_ROOT": str(repos),
        "BELPHEGOR_REPOS": f"beta={extra_repo}",
        "BELPHEGOR_PRICING_URL": "off",
    }
    expected = {
        "agent": "opencode",
        "trigger_label": "ai",
        "max_concurrent": 2,
        "run_timeout": 3600,
        "repos": ["alpha", "beta", "charlie", "zeta"],
        "config_path": str(config_path),
        "env_path": env["BELPHEGOR_ENV_FILE"],
        "cached_models_count": 0,
        "cache_stale": False,
        "cache_response": "none",
        "models": {field: [] for field in CONFIGURED_KEYS},
    }

    if name == "toml":
        _seed_pricing_cache(tree, "fresh")
        env.update(
            {
                "BELPHEGOR_TRIGGER_LABEL": "ignored",
                "BELPHEGOR_MAX_CONCURRENT": "9",
                "BELPHEGOR_RUN_TIMEOUT": "999",
                "BELPHEGOR_OPENCODE_MODEL": (
                    "openrouter/google/gemini-2.5-flash, openrouter/missing"
                ),
                "BELPHEGOR_REVIEWER_MODEL": (
                    "openrouter/anthropic/claude-haiku-5.5"
                ),
            }
        )
        _write(
            config_path,
            '[runtime]\nmax_concurrent = 4\nrun_timeout = 90\n'
            'agent_provider = "opencode"\n'
            '[board]\ntrigger_label = "triage"\n'
            '[pricing]\ncache_ttl = 600\nurl = "off"\n',
        )
        expected.update(
            {
                "trigger_label": "triage",
                "max_concurrent": 4,
                "run_timeout": 90,
                "cached_models_count": 3,
                "cache_stale": False,
                "cache_response": "some",
                "models": {
                    **expected["models"],
                    "BELPHEGOR_OPENCODE_MODEL": [
                        "openrouter/google/gemini-2.5-flash",
                        "openrouter/missing",
                    ],
                    "BELPHEGOR_REVIEWER_MODEL": [
                        "openrouter/anthropic/claude-haiku-5.5"
                    ],
                },
            }
        )
    elif name == "env":
        _seed_pricing_cache(tree, "missing")
        env.pop("BELPHEGOR_ENV_FILE")
        env.update(
            {
                "BELPHEGOR_TRIGGER_LABEL": "env-triage",
                "BELPHEGOR_MAX_CONCURRENT": "3",
                "BELPHEGOR_RUN_TIMEOUT": "600",
                "BELPHEGOR_AGENT_PROVIDER": "claude",
                "BELPHEGOR_OPENCODE_MODEL": "openrouter/google/gemini-2.5-flash",
            }
        )
        expected.update(
            {
                "agent": "claude",
                "trigger_label": "env-triage",
                "max_concurrent": 3,
                "run_timeout": 600,
                "env_path": str(tree / "home" / ".config" / "belphegor" / "env"),
                "models": {
                    **expected["models"],
                    "BELPHEGOR_OPENCODE_MODEL": [
                        "openrouter/google/gemini-2.5-flash"
                    ],
                },
            }
        )
    elif name == "toml_overrides":
        _seed_pricing_cache(tree, "stale")
        env.update(
            {
                "BELPHEGOR_TRIGGER_LABEL": "env-label",
                "BELPHEGOR_MAX_CONCURRENT": "9",
                "BELPHEGOR_RUN_TIMEOUT": "999",
                "BELPHEGOR_OPENCODE_MODEL": "openrouter/google/gemini-2.5-flash",
            }
        )
        _write(
            config_path,
            '[runtime]\nmax_concurrent = 5\nrun_timeout = 120\n'
            'agent_provider = "opencode"\n'
            '[board]\ntrigger_label = "toml-label"\n'
            '[models]\nopencode = "openrouter/anthropic/claude-haiku-5.5"\n'
            'reviewer = "openrouter/google/gemini-2.5-flash-high"\n'
            '[pricing]\ncache_ttl = 100\nurl = "off"\n',
        )
        expected.update(
            {
                "trigger_label": "toml-label",
                "max_concurrent": 5,
                "run_timeout": 120,
                "cached_models_count": 3,
                "cache_stale": True,
                "cache_response": "some",
                "models": {
                    **expected["models"],
                    "BELPHEGOR_OPENCODE_MODEL": [
                        "openrouter/anthropic/claude-haiku-5.5"
                    ],
                    "BELPHEGOR_REVIEWER_MODEL": [
                        "openrouter/google/gemini-2.5-flash-high"
                    ],
                },
            }
        )
    elif name == "corrupt_cache":
        _seed_pricing_cache(tree, "corrupt")
        _write(
            config_path,
            '[runtime]\nmax_concurrent = 2\nrun_timeout = 3600\n'
            'agent_provider = "opencode"\n'
            '[board]\ntrigger_label = "ai"\n'
            '[pricing]\ncache_ttl = 0\nurl = "off"\n',
        )
        expected.update(
            {
                "cached_models_count": 0,
                "cache_stale": True,
                "cache_response": "some",
            }
        )
    else:
        raise SetupError(f"unknown scenario: {name}")
    return config_path, env, expected


SCENARIOS = ("toml", "env", "toml_overrides", "corrupt_cache")


# --- requests ----------------------------------------------------------------


def request(base_url: str, path: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Fetch one path verbatim; keep status, header subset and parsed JSON."""
    url = base_url.rstrip("/") + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            status, body, headers_in = response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        status, body, headers_in = exc.code, exc.read(), exc.headers
    except (urllib.error.URLError, OSError) as exc:
        return {
            "status": None,
            "body": None,
            "headers": {},
            "error": str(exc),
        }
    headers = {
        name: (headers_in.get(name, "") if headers_in else "")
        for name in HEADER_SUBSET
    }
    try:
        return {
            "status": status,
            "body": json.loads(body),
            "headers": headers,
            "error": None,
        }
    except (ValueError, UnicodeDecodeError) as exc:
        return {
            "status": status,
            "body": None,
            "headers": headers,
            "error": f"body is not JSON: {exc}: {body[:200]!r}",
        }


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over one scenario's tree and env."""

    def __init__(self, config_path: Path, env: dict[str, str]):
        self.config_path = Path(config_path)
        self.env = dict(env)
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.saved_env: dict[str, str | None] = {}
        self.saved_shutdown = False
        self.saved_active: dict[str, str] = {}
        self.saved_pricing_cache = None
        self.saved_pricing_log_level = logging.NOTSET
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        keys = sorted(
            set(self.env)
            | {key for key in os.environ if key.startswith("BELPHEGOR_")}
            | {"HOME", "WEBHOOK_SECRET"}
        )
        self.saved_env = {key: os.environ.get(key) for key in keys}
        for key in keys:
            os.environ.pop(key, None)
        os.environ.update(self.env)

        self.saved = {name: getattr(runtime, name) for name in RUNTIME_GLOBALS}
        self.saved_shutdown = runtime.SHUTDOWN.is_set()
        self.saved_active = dict(runtime._active)
        self.saved_pricing_cache = pricing_mod._pricing_mem_cache
        pricing_mod._pricing_mem_cache = None
        self.saved_pricing_log_level = pricing_mod.log.level
        pricing_mod.log.setLevel(logging.CRITICAL + 1)

        runtime.ENV = config_mod.load_config_env(self.env)
        runtime.CONFIG_FILE_PATH = config_mod.config_path(runtime.ENV)
        runtime.ENV_FILE_PATH = config_mod.legacy_env_path(runtime.ENV)
        runtime.REPOS_ROOT = Path(
            runtime.ENV.get("BELPHEGOR_REPOS_ROOT", "~/workspace/belphegor/repos")
        ).expanduser()
        runtime.EXPLICIT_REPOS = runtime._parse_repos(
            runtime.ENV.get("BELPHEGOR_REPOS", "")
        )
        runtime.STATE_ROOT = Path(
            runtime.ENV.get("BELPHEGOR_STATE_ROOT", "~/.local/share/belphegor")
        ).expanduser()
        runtime.AGENT_NAME = runtime.ENV.get("BELPHEGOR_AGENT_PROVIDER", "opencode")
        runtime.TRIGGER_LABEL = runtime.ENV.get("BELPHEGOR_TRIGGER_LABEL", "ai")
        runtime.MAX_CONCURRENT = int(
            runtime.ENV.get("BELPHEGOR_MAX_CONCURRENT", "2")
        )
        runtime.RUN_TIMEOUT = int(runtime.ENV.get("BELPHEGOR_RUN_TIMEOUT", "3600"))
        runtime.BOARD = types.SimpleNamespace(name="builtin")
        runtime.AGENT = types.SimpleNamespace(name=runtime.AGENT_NAME)
        runtime.START_TIME = time.time()
        runtime.SHUTDOWN.clear()
        runtime._active.clear()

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
        runtime._active.clear()
        runtime._active.update(self.saved_active)
        if self.saved_shutdown:
            runtime.SHUTDOWN.set()
        else:
            runtime.SHUTDOWN.clear()
        for name, value in self.saved.items():
            setattr(runtime, name, value)
        pricing_mod._pricing_mem_cache = self.saved_pricing_cache
        pricing_mod.log.setLevel(self.saved_pricing_log_level)
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


class RustServer:
    """A fresh ``belphegord`` on a free port with the same controlled env."""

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


def _header(value) -> str:
    return " ".join(str(value or "").lower().split())


def reference_diffs(response: dict, expected: dict) -> list[str]:
    """The Python side must match the scenario's pinned contract."""
    if response["error"]:
        return [f"python: {response['error']}"]
    if response["status"] != 200:
        return [f"python status: 200 != {response['status']!r}"]
    diffs: list[str] = []
    for name in HEADER_SUBSET:
        value = response["headers"].get(name, "")
        if name == "Content-Type" and value != "application/json; charset=utf-8":
            diffs.append(f"python header {name}: {value!r}")
        if name == "Cache-Control" and value != "no-store":
            diffs.append(f"python header {name}: {value!r}")
    body = response["body"]
    if not isinstance(body, dict):
        return diffs + ["python body is not an object"]
    if list(body) != STATUS_KEYS:
        diffs.append(f"python keys: {list(body)!r} != {STATUS_KEYS!r}")
    if body.get("ok") is not True or body.get("board") != "builtin":
        diffs.append(f"python ok/board: {body.get('ok')!r}/{body.get('board')!r}")
    if body.get("agent") != expected["agent"]:
        diffs.append(f"python agent: {body.get('agent')!r}")
    if not isinstance(body.get("version"), str) or not body["version"]:
        diffs.append(f"python version: {body.get('version')!r}")
    for key in ("trigger_label", "max_concurrent", "run_timeout"):
        if body.get(key) != expected[key]:
            diffs.append(f"python {key}: {body.get(key)!r} != {expected[key]!r}")
    if body.get("shutting_down") is not False:
        diffs.append(f"python shutting_down: {body.get('shutting_down')!r}")
    if not isinstance(body.get("uptime_sec"), int) or body["uptime_sec"] < 0:
        diffs.append(f"python uptime_sec: {body.get('uptime_sec')!r}")
    if body.get("active_jobs") != {}:
        diffs.append(f"python active_jobs: {body.get('active_jobs')!r}")
    if body.get("repos") != expected["repos"]:
        diffs.append(f"python repos: {body.get('repos')!r} != {expected['repos']!r}")
    if body.get("board_url") != "/kanban":
        diffs.append(f"python board_url: {body.get('board_url')!r}")
    for key in ("config_path", "env_path"):
        if body.get(key) != expected[key]:
            diffs.append(f"python {key}: {body.get(key)!r} != {expected[key]!r}")
    pricing = body.get("pricing")
    if not isinstance(pricing, dict):
        return diffs + ["python pricing is not an object"]
    if list(pricing) != PRICING_KEYS:
        diffs.append(f"python pricing keys: {list(pricing)!r} != {PRICING_KEYS!r}")
    if pricing.get("cached_models_count") != expected["cached_models_count"]:
        diffs.append(
            "python cached_models_count: "
            f"{pricing.get('cached_models_count')!r} != "
            f"{expected['cached_models_count']!r}"
        )
    if pricing.get("cache_stale") is not expected["cache_stale"]:
        diffs.append(
            f"python cache_stale: {pricing.get('cache_stale')!r} != "
            f"{expected['cache_stale']!r}"
        )
    for key in ("cache_age_sec", "cache_fetched_at"):
        value = pricing.get(key)
        if expected["cache_response"] == "some":
            if not isinstance(value, int):
                diffs.append(f"python {key}: {value!r} is not an int")
        elif value is not None:
            diffs.append(f"python {key}: {value!r} is not null")
    configured = pricing.get("configured")
    if not isinstance(configured, dict) or list(configured) != CONFIGURED_KEYS:
        diffs.append(
            "python configured keys: "
            f"{list(configured) if isinstance(configured, dict) else configured!r}"
        )
        return diffs
    for field in CONFIGURED_KEYS:
        items = configured.get(field)
        if not isinstance(items, list):
            diffs.append(f"python configured[{field}]: {items!r}")
            continue
        models = []
        for item in items:
            if not isinstance(item, dict) or list(item) != MODEL_KEYS:
                diffs.append(
                    f"python model keys: "
                    f"{list(item) if isinstance(item, dict) else item!r}"
                )
                break
            models.append(item.get("model"))
        if models != expected["models"][field]:
            diffs.append(
                f"python configured[{field}]: {models!r} != "
                f"{expected['models'][field]!r}"
            )
    return diffs


def diff_answers(python: dict, rust: dict) -> list[str]:
    """Diff one response pair: status, headers subset, key order, body."""
    diffs: list[str] = []
    for side, result in (("python", python), ("rust", rust)):
        if result["error"]:
            diffs.append(f"{side}: {result['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    for name in HEADER_SUBSET:
        left = python["headers"].get(name, "")
        right = rust["headers"].get(name, "")
        if _header(left) != _header(right):
            diffs.append(f"header {name}: {left!r} != {right!r}")
    diffs.extend(
        check_parity.compare_key_order(
            check_parity.key_order(python["body"]),
            check_parity.key_order(rust["body"]),
        )
    )
    diffs.extend(
        check_parity.compare(
            normalize(python["body"]), normalize(rust["body"])
        )
    )
    return diffs


def _emit(name: str, diffs: list[str]) -> bool:
    if not diffs:
        print(f"OK {name}")
        return False
    print(f"DIFF {name}")
    for line in diffs:
        print(f"  {line}")
    return True


def run_compare(
    scenarios: dict[str, tuple[dict[str, str], dict]],
    timeout: float = DEFAULT_TIMEOUT,
) -> int:
    failed = 0
    for name in SCENARIOS:
        env, expected = scenarios[name]
        try:
            with PythonServer(
                Path(env["BELPHEGOR_CONFIG_FILE"]), env
            ) as python, RustServer(env) as rust:
                left = request(python.base_url, STATUS_PATH, timeout)
                diffs = reference_diffs(left, expected)
                if not diffs:
                    right = request(rust.base_url, STATUS_PATH, timeout)
                    diffs = diff_answers(left, right)
        except SetupError:
            raise
        failed += _emit(name, diffs)
    print(f"status parity: {len(SCENARIOS) - failed}/{len(SCENARIOS)} scenarios OK")
    return 1 if failed else 0


def run_python_only(scenarios: dict[str, tuple[dict[str, str], dict]]) -> int:
    failed = 0
    sample = {
        "config_path": "/tmp/kept",
        "uptime_sec": 7,
        "pricing": {"cache_age_sec": 3, "cache_fetched_at": 1},
        "version": "1.2.3+build.4.abc123",
    }
    expected_sample = {
        "config_path": "/tmp/kept",
        "uptime_sec": ID_MASK,
        "pricing": {"cache_age_sec": ID_MASK, "cache_fetched_at": ID_MASK},
        "version": f"1.2.3{BUILD_MASK}",
    }
    if normalize(sample) != expected_sample or normalize(expected_sample) != expected_sample:
        failed += _emit("mask", [f"unexpected normalize: {normalize(sample)!r}"])
    else:
        print("OK mask")
    for name in SCENARIOS:
        env, expected = scenarios[name]
        try:
            with PythonServer(
                Path(env["BELPHEGOR_CONFIG_FILE"]), env
            ) as python:
                response = request(python.base_url, STATUS_PATH)
        except SetupError:
            raise
        diffs = reference_diffs(response, expected)
        if not diffs:
            normalized = normalize(response["body"])
            if normalize(normalized) != normalized:
                diffs.append("normalize is not idempotent")
            if normalized.get("config_path") != expected["config_path"]:
                diffs.append("config_path was masked")
        failed += _emit(name, diffs)
    print(
        f"status parity: {len(SCENARIOS) + 1 - failed}/{len(SCENARIOS) + 1} "
        "checks OK (python-only)"
    )
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare GET /api/status on Python and belphegord."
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
                    "status_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(f"status_parity: cargo build failed (exit {code})", file=sys.stderr)
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"status_parity: binary missing: {check_rust.BINARY}",
                file=sys.stderr,
            )
            return 2

    try:
        with tempfile.TemporaryDirectory(prefix="belphegor-status-parity-") as tmp:
            root = Path(tmp).resolve()
            scenarios = {}
            for name in SCENARIOS:
                config_path, env, expected = seed_scenario(root / name, name)
                scenarios[name] = (env, expected)
            if args.python_only:
                return run_python_only(scenarios)
            return run_compare(scenarios)
    except SetupError as exc:
        print(f"status_parity: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
