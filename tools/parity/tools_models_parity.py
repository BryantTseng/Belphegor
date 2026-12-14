#!/usr/bin/env python3
"""Prove ``/api/tools`` and ``/api/models`` answer alike on Python and Rust.

Seeds four independent scenarios, each in its own temp tree both backends read:
(1) ``empty`` -- a config with no ``[tools]``, no pricing cache and no opencode
binary in PATH; (2) ``one_tool`` -- one enabled ``[tools.gh]`` entry, a fresh
seeded ``openrouter-pricing-cache.json`` with canonical and bare-slug model
rates, and a temp-bin fake ``opencode`` emitting a fixture catalog (including
CR/blank/no-slash lines) that fails if invoked more than once per server; (3)
``unavailable_tool`` -- one declared tool whose ``check = "false"``, a nonempty
array description that Python renders with ``str()``, plus retired/invalid
entries that must be skipped; (4) ``inline_tools`` -- a top-level inline
``tools = { zeta = ..., alpha = ... }`` table whose source order (zeta, alpha)
must survive instead of sorting alphabetically. Each scenario runs the real
Python handler in-process over the shared config/env and ``belphegord`` with
the same controlled env. Only the scenario temp root (``<tmp>``) and
``catalogs.opencode.fetched_at`` (``<fetched_at>``) are masked; everything else,
including raw JSON key order and separators, is diffed exactly.

    python3 tools/parity/tools_models_parity.py              # build + compare
    python3 tools/parity/tools_models_parity.py --no-build   # reuse the binary
    python3 tools/parity/tools_models_parity.py --python-only # harness self-check

``--python-only`` starts no Rust side: it pins every case's Python status and
shape and proves the mask erases the seeded root and fetched-at timestamp, so
the fixture and normalizer can be verified while the Rust routes are missing.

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
import providers.pricing as providers_pricing  # noqa: E402
import ui_backend.catalog as ui_catalog  # noqa: E402
from belphegor import runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402

TOOLS_PATH = "/api/tools"
MODELS_PATH = "/api/models"
DEFAULT_TIMEOUT = 10.0

TMP_MASK = "<tmp>"
FETCHED_AT_MASK = "<fetched_at>"
_RAW_FETCHED_AT_RE = re.compile(r'("fetched_at"\s*:\s*)-?\d+')
_CATALOG_GLOBALS = (
    "_opencode_models_cache",
    "_opencode_models_refreshing",
    "_opencode_models_retry_after",
)

PRICING_FETCHED_AT = 1_700_000_000
PRICING_CACHE_TTL = "1000000000000"
OPENCODE_MODEL_TIMEOUT = "5"
OPENCODE_OUTPUT = (
    "openrouter/google/gemini-2.5-flash\n"
    "opencode-go/deepseek-v4.1-flash\n"
    "\r\r"
    "opencode/deepseek-v4.1-flash\n"
    "no-slash-line\n"
    "\n"
)
OPENCODE_MODELS = [
    {
        "id": "openrouter/google/gemini-2.5-flash",
        "label": "openrouter/google/gemini-2.5-flash",
    },
    {
        "id": "opencode-go/deepseek-v4.1-flash",
        "label": "opencode-go/deepseek-v4.1-flash",
    },
    {
        "id": "opencode/deepseek-v4.1-flash",
        "label": "opencode/deepseek-v4.1-flash",
    },
]
DEFAULT_OPENCODE_MODELS = [
    {
        "id": "opencode-go/deepseek-v4.1-flash",
        "label": "opencode-go/deepseek-v4.1-flash",
    },
    {
        "id": "opencode/deepseek-v4.1-flash",
        "label": "opencode/deepseek-v4.1-flash",
    },
]
PRICING_MODELS = {
    "google/gemini-2.5-pro": [1.25e-6, 10.0e-6, 0.31e-6, 0.0],
    "gemini-2.5-pro": [9.0e-6, 99.0e-6, 0.5e-6, 0.0],  # bare-slug alias, other rates
    "google/gemini-2.5-flash": [0.3e-6, 2.5e-6, 0.075e-6, 0.0],
    "anthropic/claude-sonnet-4": [3.0e-6, 15.0e-6, 0.3e-6, 0.0],
    "openai/gpt-5": [1.25e-6, 10.0e-6, 0.125e-6, 0.0],
}

EMPTY_TOML = "# no tools declared\n"

ONE_TOOL_TOML = """\
[tools.gh]
description = "GitHub CLI as the user"
check = "true"
"""

UNAVAILABLE_TOOL_TOML = """\
[tools]
enabled = true
aws_readonly_profiles = "dev"
ap_bin = "gh"
bad = "not a table"

[tools.gh]
description = "GitHub CLI as the user"
check = "false"

[tools."Bad Kind"]
description = "invalid kind"
check = "true"

[tools.array]
description = ["x"]
check = "true"
"""

INLINE_TOOLS_TOML = """\
tools = { zeta = { description = "Zeta", check = "true" }, alpha = { description = "Alpha", check = "true" } }
"""

EXPECTED_TOOLS = {
    "empty": [],
    "one_tool": [
        {
            "kind": "gh",
            "description": "GitHub CLI as the user",
            "state": "enabled",
        }
    ],
    "unavailable_tool": [
        {
            "kind": "gh",
            "description": "GitHub CLI as the user",
            "state": "unavailable",
        },
        {
            "kind": "array",
            "description": "['x']",
            "state": "enabled",
        },
    ],
    "inline_tools": [
        {
            "kind": "zeta",
            "description": "Zeta",
            "state": "enabled",
        },
        {
            "kind": "alpha",
            "description": "Alpha",
            "state": "enabled",
        },
    ],
}

# Model counts for the seeded one-tool fixture; every other scenario has none.
ONE_TOOL_MODEL_COUNTS = {
    MODELS_PATH: 4,
    MODELS_PATH + "?q=gemini": 2,
    MODELS_PATH + "?q=%20GEMINI%20": 2,
    MODELS_PATH + "?q=missing": 0,
    MODELS_PATH + "?limit=1": 1,
    MODELS_PATH + "?limit=0": 1,
    MODELS_PATH + "?limit=-5": 1,
    MODELS_PATH + "?limit=2001": 4,
    MODELS_PATH + "?limit=abc": 4,
    MODELS_PATH + "?limit=3.5": 4,
    MODELS_PATH + "?q=gemini&q=claude": 2,
    MODELS_PATH + "?limit=1&limit=2": 1,
    MODELS_PATH + "?q=&q=gemini": 2,
    MODELS_PATH + "?limit=&limit=2": 2,
    MODELS_PATH + "?q=&limit=": 4,
}


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- mask --------------------------------------------------------------------


def mask_string(value: str, roots: tuple[str, ...]) -> str:
    """Replace each seeded scenario root with ``<tmp>``."""
    for root in roots:
        value = value.replace(root, TMP_MASK)
    return value


def mask_raw(raw: str, roots: tuple[str, ...]) -> str:
    """Mask roots and ``fetched_at`` integers in a raw JSON body."""
    masked = mask_string(raw, roots)
    return _RAW_FETCHED_AT_RE.sub(
        lambda match: match.group(1) + json.dumps(FETCHED_AT_MASK), masked
    )


def normalize(payload, roots: tuple[str, ...], path: tuple[str, ...] = ()):
    """Mask roots and ``catalogs.opencode.fetched_at``; all else stays exact."""
    if isinstance(payload, dict):
        return {
            key: (
                FETCHED_AT_MASK
                if path == ("catalogs", "opencode")
                and key == "fetched_at"
                and isinstance(value, int)
                and not isinstance(value, bool)
                else normalize(value, roots, path + (key,))
            )
            for key, value in payload.items()
        }
    if isinstance(payload, list):
        return [normalize(item, roots, path) for item in payload]
    if isinstance(payload, str):
        return mask_string(payload, roots)
    return payload


def diff_bodies(python_raw: str, rust_raw: str, roots: tuple[str, ...]) -> list[str]:
    """Diff the masked raw bodies: order, separators and values all matter."""
    left = mask_raw(python_raw, roots)
    right = mask_raw(rust_raw, roots)
    if left == right:
        return []
    index = next(
        (i for i, (a, b) in enumerate(zip(left, right)) if a != b),
        min(len(left), len(right)),
    )
    return [
        f"raw body: byte {index}: {left[index:index + 60]!r} != {right[index:index + 60]!r}"
    ]


# --- fixture -----------------------------------------------------------------


def scenario_env(tree: Path, extra: dict[str, str]) -> dict[str, str]:
    """The one isolated env map both sides get; ``{root}`` means the tree."""
    (tree / "home").mkdir(parents=True, exist_ok=True)
    (tree / "bin").mkdir(parents=True, exist_ok=True)
    (tree / "state").mkdir(parents=True, exist_ok=True)
    env = check_rust.server_env(tree, tree / "board.sqlite3")
    env.update(
        {
            "PATH": str(tree / "bin"),
            "HOME": str(tree / "home"),
            "BELPHEGOR_CONFIG_FILE": str(tree / "config.toml"),
            "BELPHEGOR_ENV_FILE": str(
                tree / "home" / ".config" / "belphegor" / "env"
            ),
            "BELPHEGOR_BOARD_DB": str(tree / "board.sqlite3"),
            "BELPHEGOR_STATE_ROOT": str(tree / "state"),
            "BELPHEGOR_PRICING_URL": "off",
            "BELPHEGOR_PRICING_CACHE_TTL": PRICING_CACHE_TTL,
            "BELPHEGOR_MODEL_CATALOG_TIMEOUT": OPENCODE_MODEL_TIMEOUT,
        }
    )
    for key, value in extra.items():
        env[key] = value.replace("{root}", str(tree))
    return env


def write_pricing_cache(tree: Path) -> None:
    state = tree / "state"
    state.mkdir(parents=True, exist_ok=True)
    payload = {"fetched_at": PRICING_FETCHED_AT, "models": PRICING_MODELS}
    (state / "openrouter-pricing-cache.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


def write_fake_opencode(tree: Path) -> None:
    """Write a temp-bin ``opencode`` that fails if invoked more than once."""
    path = tree / "bin" / "opencode"
    path.parent.mkdir(parents=True, exist_ok=True)
    counter = str(tree / "state" / "opencode-invocations")
    escaped = (
        OPENCODE_OUTPUT.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    script = (
        "#!/bin/sh\n"
        f'counter="{counter}.$PPID"\n'
        'if [ -e "$counter" ]; then\n'
        '  echo "opencode invoked more than once" >&2\n'
        "  exit 1\n"
        "fi\n"
        ': > "$counter"\n'
        f"printf '{escaped}'\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def scenarios() -> list[dict]:
    """The four scenarios; each config is written before either server starts."""
    return [
        {
            "name": "empty",
            "toml": EMPTY_TOML,
            "env": {},
            "models": False,
        },
        {
            "name": "one_tool",
            "toml": ONE_TOOL_TOML,
            "env": {"BELPHEGOR_OPENCODE_BIN": "{root}/bin/opencode"},
            "models": True,
        },
        {
            "name": "unavailable_tool",
            "toml": UNAVAILABLE_TOOL_TOML,
            "env": {},
            "models": False,
        },
        {
            "name": "inline_tools",
            "toml": INLINE_TOOLS_TOML,
            "env": {},
            "models": False,
        },
    ]


def seed_scenario(tree: Path, scenario: dict) -> tuple[Path, dict[str, str]]:
    """Write the scenario's config/fixtures and return its path and env map."""
    tree.mkdir(parents=True, exist_ok=True)
    (tree / "home").mkdir(parents=True, exist_ok=True)
    config_path = tree / "config.toml"
    config_path.write_text(scenario["toml"], encoding="utf-8")
    if scenario.get("models"):
        write_pricing_cache(tree)
        write_fake_opencode(tree)
    return config_path, scenario_env(tree, scenario["env"])


# --- requests ----------------------------------------------------------------


def request_cases() -> list[dict]:
    """The seventeen requests; ``expect`` is the Python status each must answer."""
    return [
        {"path": TOOLS_PATH, "expect": 200},
        {"path": MODELS_PATH, "expect": 200},
        {"path": MODELS_PATH + "?q=gemini", "expect": 200},
        {"path": MODELS_PATH + "?q=%20GEMINI%20", "expect": 200},
        {"path": MODELS_PATH + "?q=missing", "expect": 200},
        {"path": MODELS_PATH + "?limit=1", "expect": 200},
        {"path": MODELS_PATH + "?limit=0", "expect": 200},
        {"path": MODELS_PATH + "?limit=-5", "expect": 200},
        {"path": MODELS_PATH + "?limit=2001", "expect": 200},
        {"path": MODELS_PATH + "?limit=abc", "expect": 200},
        {"path": MODELS_PATH + "?limit=3.5", "expect": 200},
        {"path": MODELS_PATH + "?q=gemini&q=claude", "expect": 200},
        {"path": MODELS_PATH + "?limit=1&limit=2", "expect": 200},
        {"path": MODELS_PATH + "?q=&q=gemini", "expect": 200},
        {"path": MODELS_PATH + "?limit=&limit=2", "expect": 200},
        {"path": MODELS_PATH + "?q=&limit=", "expect": 200},
        # A repeat proves both sides reuse the loaded catalog instead of re-running
        # the fake opencode binary (which fails on a second invocation).
        {"path": MODELS_PATH, "expect": 200},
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


def reset_python_caches() -> None:
    """Drop process-wide catalog/pricing state so scenarios cannot leak."""
    ui_catalog._opencode_models_cache = None
    ui_catalog._opencode_models_refreshing = False
    ui_catalog._opencode_models_retry_after = 0.0
    providers_pricing._pricing_mem_cache = None


class PythonServer:
    """The real Python handler in-process over the scenario's config and env."""

    def __init__(self, config_path: Path, env: dict[str, str]):
        self.config_path = config_path
        self.env = env
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.saved_env: dict[str, str | None] = {}
        self.saved_catalog: dict[str, object] = {}
        self.saved_pricing_cache: object = None
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.saved = {
            name: getattr(runtime, name) for name in ("CONFIG_FILE_PATH", "ENV")
        }
        keys = sorted(
            set(self.env)
            | {key for key in os.environ if key.startswith("BELPHEGOR_")}
        )
        self.saved_env = {key: os.environ.get(key) for key in keys}
        self.saved_catalog = {
            name: getattr(ui_catalog, name) for name in _CATALOG_GLOBALS
        }
        self.saved_pricing_cache = providers_pricing._pricing_mem_cache

        runtime.CONFIG_FILE_PATH = self.config_path
        runtime.ENV = config_mod.load_config_env(self.env, path=self.config_path)
        for key in keys:
            os.environ.pop(key, None)
        os.environ.update(self.env)
        reset_python_caches()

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
        for name, value in self.saved_catalog.items():
            setattr(ui_catalog, name, value)
        providers_pricing._pricing_mem_cache = self.saved_pricing_cache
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


def diff_reference(case: dict, python: dict, scenario_name: str) -> list[str]:
    """Pin the Python status and the scenario's fixture shape."""
    if python["error"]:
        return [f"python: {python['error']}"]
    if python["status"] != case["expect"]:
        return [f"python status: {case['expect']!r} != {python['status']!r}"]
    body = python["body"]
    if case["path"] == TOOLS_PATH:
        expected = EXPECTED_TOOLS[scenario_name]
        if body != expected:
            return [f"python tools: {expected!r} != {body!r}"]
        return []
    if not isinstance(body, dict) or set(body) != {
        "models",
        "opencode_models",
        "catalogs",
    }:
        return [f"python models payload keys: {body!r}"]
    diffs: list[str] = []
    expected_count = (
        ONE_TOOL_MODEL_COUNTS[case["path"]]
        if scenario_name == "one_tool"
        else 0
    )
    models = body.get("models")
    if not isinstance(models, list):
        diffs.append(f"python models: expected a list, got {models!r}")
    elif len(models) != expected_count:
        diffs.append(f"python models count: {expected_count} != {len(models)}")
    expected_opencode = (
        OPENCODE_MODELS if scenario_name == "one_tool" else DEFAULT_OPENCODE_MODELS
    )
    if body.get("opencode_models") != expected_opencode:
        diffs.append("python opencode_models mismatch")
    catalogs = body.get("catalogs")
    catalog = (
        catalogs.get("opencode") if isinstance(catalogs, dict) else None
    )
    if not isinstance(catalog, dict):
        diffs.append("python catalogs.opencode missing")
    else:
        expected_catalog = {
            "source": "binary" if scenario_name == "one_tool" else "default",
            "refreshing": False,
            "available": scenario_name == "one_tool",
            "count": len(expected_opencode),
        }
        if set(catalog) != set(expected_catalog) | {"fetched_at"}:
            diffs.append(f"python catalogs.opencode keys: {sorted(catalog)}")
        for key, expected in expected_catalog.items():
            if catalog.get(key) != expected:
                diffs.append(
                    f"python catalogs.opencode.{key}: "
                    f"{expected!r} != {catalog.get(key)!r}"
                )
        fetched = catalog.get("fetched_at")
        if scenario_name == "one_tool":
            if not isinstance(fetched, int) or isinstance(fetched, bool) or fetched <= 0:
                diffs.append(
                    f"python catalogs.opencode.fetched_at: "
                    f"expected positive int, got {fetched!r}"
                )
        elif fetched is not None:
            diffs.append(
                f"python catalogs.opencode.fetched_at: "
                f"expected None, got {fetched!r}"
            )
    return diffs


def diff_answers(python: dict, rust: dict, roots: tuple[str, ...]) -> list[str]:
    """Diff one request pair: status, parsed JSON, key order, then raw body."""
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
    diffs.extend(
        check_parity.compare_key_order(
            check_parity.key_order(left), check_parity.key_order(right)
        )
    )
    diffs.extend(diff_bodies(python["raw"], rust["raw"], roots))
    return diffs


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
    scenario_name: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, int]:
    """Send every case to both URLs; return (ok, total)."""
    ok = 0
    for case in cases:
        path = case["path"]
        python = request(python_url, path, timeout)
        diffs = diff_reference(case, python, scenario_name)
        rust = request(rust_url, path, timeout)
        if not diffs:
            diffs = diff_answers(python, rust, roots)
        if not _emit(path, diffs):
            ok += 1
    return ok, len(cases)


def run_python_only(
    python_url: str,
    cases: list[dict],
    roots: tuple[str, ...],
    scenario_name: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, int]:
    """Pin Python status/shape and prove the masks erase their targets."""
    ok = 0
    for case in cases:
        path = case["path"]
        python = request(python_url, path, timeout)
        diffs = diff_reference(case, python, scenario_name)
        if python["raw"] is not None:
            masked_raw = mask_raw(python["raw"], roots)
            diffs.extend(
                f"masked raw still contains {root!r}"
                for root in roots
                if root in masked_raw
            )
            if _RAW_FETCHED_AT_RE.search(python["raw"]) and _RAW_FETCHED_AT_RE.search(
                masked_raw
            ):
                diffs.append("fetched_at survived raw masking")
            if python["body"] is not None:
                once = normalize(python["body"], roots)
                if normalize(once, roots) != once:
                    diffs.append("normalize is not idempotent")
        if not _emit(path, diffs):
            ok += 1
    return ok, len(cases)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare /api/tools and /api/models on Python and belphegord."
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
                    "tools_models_parity: cargo not found on PATH; install Rust or "
                    "pass --no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(
                    f"tools_models_parity: cargo build failed (exit {code})",
                    file=sys.stderr,
                )
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"tools_models_parity: binary missing: {check_rust.BINARY}",
                file=sys.stderr,
            )
            return 2

    with tempfile.TemporaryDirectory(
        prefix="belphegor-tools-models-parity-"
    ) as tmp_name:
        base = Path(tmp_name).resolve()
        cases = request_cases()
        ok = total = 0
        for scenario in scenarios():
            tree = base / scenario["name"]
            config_path, env_map = seed_scenario(tree, scenario)
            roots = (str(tree),)
            try:
                with PythonServer(config_path, env_map) as python:
                    if args.python_only:
                        scenario_ok, scenario_total = run_python_only(
                            python.base_url,
                            cases,
                            roots,
                            scenario["name"],
                        )
                    else:
                        with RustServer(env_map, verbose=args.verbose) as rust:
                            scenario_ok, scenario_total = run_compare(
                                python.base_url,
                                rust.base_url,
                                cases,
                                roots,
                                scenario["name"],
                            )
            except SetupError as exc:
                print(f"tools_models_parity: {exc}", file=sys.stderr)
                return 2
            ok += scenario_ok
            total += scenario_total
        suffix = " (python-only)" if args.python_only else ""
        print(f"tools_models parity: {ok}/{total} requests OK{suffix}")
        return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
