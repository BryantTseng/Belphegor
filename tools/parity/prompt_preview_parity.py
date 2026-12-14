#!/usr/bin/env python3
"""Prove ``GET /api/prompts`` and ``GET /api/prompts/preview`` answer alike.

Seeds independent temp trees both backends read: one prompt store with a
``system.identity`` override and two per-card extras (in a non-sorted order),
a fixed-id SQLite board (from ``capture_goldens.build_fixture``) whose first
card carries ``access:gh`` plus legacy labels, an old user comment, a bot
comment and a new pending user comment, a seeded git repo so the approved-plan
card previews a worktree with ``system.repo_summary``, and an ``implement`` run
journal for the approved card. Scenarios: ``opencode`` and ``claude`` (agent
provider wrapper) with the seeded store, and ``corrupt_store`` with a broken
JSON store falling back to defaults.

Only ISO timestamps are masked (``<timestamp>``); paths, ids, build/version and
temp roots stay exact because both backends share the same temp tree and fixed
ids. Status, selected headers (``Content-Type``, ``Cache-Control``), parsed JSON
with ordered keys, and the raw body are diffed.

    python3 tools/parity/prompts_parity.py              # build + compare
    python3 tools/parity/prompts_parity.py --no-build   # reuse the binary
    python3 tools/parity/prompts_parity.py --python-only # harness self-check

Exit codes: 0 clean, 1 any diff, 2 setup failure.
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
import types
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

# ``runtime`` indexes WEBHOOK_SECRET at import; a scenario replaces
# ``runtime.ENV`` before any request is served.
os.environ.setdefault("WEBHOOK_SECRET", "parity-bootstrap")

import capture_goldens  # noqa: E402
import check_parity  # noqa: E402
import check_rust  # noqa: E402
import config as config_mod  # noqa: E402
from belphegor import run_events, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from providers.sqlite import BuiltinBoard  # noqa: E402

PROMPTS_PATH = "/api/prompts"
PREVIEW_PATH = "/api/prompts/preview"
DEFAULT_TIMEOUT = 10.0
HEADER_SUBSET = ("Content-Type", "Cache-Control")

# Fixed ids seeded by capture_goldens.build_fixture and our own extra card data.
CARD_MAIN = "1700000000000000006"
CARD_SECOND = "1700000000000000007"
CARD_APPROVED = "1700000000000000008"
CARD_MISSING = "1700000000000000999"
SYNTHETIC_CARD_ID = "123"
UNIT_COUNT = 24
RUN_TIMEOUT = 7200

PROMPTS_KEYS = ["path", "units", "cards"]
UNIT_KEYS = [
    "id",
    "group",
    "title",
    "description",
    "placeholders",
    "default_text",
    "text",
    "is_overridden",
    "structural",
]
PREVIEW_KEYS = [
    "system_prompt",
    "task_prompt",
    "card_extra",
    "provider",
    "wrapped_prompt",
    "card_id",
    "card_title",
    "warning",
]

OVERRIDE_TEXT = "PARITY IDENTITY for {{task_id}}"
CARD_EXTRAS = {
    CARD_SECOND: "Second card extra.",
    CARD_MAIN: "Main card extra.",
}
PENDING_COMMENT = "new pending parity note"
CORRUPT_STORE_TEXT = "{not json"

CONFIG_TOML = """\
[runtime]
agent_provider = "{provider}"
run_timeout = {run_timeout}
max_concurrent = 2
notify = "off"
"""

TIMESTAMP_MASK = "<timestamp>"
# ISO timestamp style from check_parity, applied to string values and raw bodies.
_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
)

RUNTIME_GLOBALS = (
    "CONFIG_FILE_PATH",
    "ENV_FILE_PATH",
    "ENV",
    "BOARD",
    "AGENT",
    "AGENT_NAME",
    "TASKS_ROOT",
    "STATE_ROOT",
    "REPOS_ROOT",
    "EXPLICIT_REPOS",
    "RUN_TIMEOUT",
)


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- mask --------------------------------------------------------------------


def mask_string(value: str) -> str:
    """Replace ISO timestamps only; every other character stays exact."""
    return _TIMESTAMP_RE.sub(TIMESTAMP_MASK, value)


def mask_raw(raw: str) -> str:
    """Mask timestamps in a raw JSON body without re-encoding it."""
    return mask_string(raw)


def normalize(payload):
    """Mask timestamps in string values; every key, value and order stays exact."""
    if isinstance(payload, dict):
        return {key: normalize(value) for key, value in payload.items()}
    if isinstance(payload, list):
        return [normalize(item) for item in payload]
    if isinstance(payload, str):
        return mask_string(payload)
    return payload


def diff_bodies(python_raw: str, rust_raw: str) -> list[str]:
    """Diff the masked raw bodies: order, separators and values all matter."""
    left = mask_raw(python_raw)
    right = mask_raw(rust_raw)
    if left == right:
        return []
    index = next(
        (i for i, (a, b) in enumerate(zip(left, right)) if a != b),
        min(len(left), len(right)),
    )
    return [
        f"raw body: byte {index}: {left[index:index + 60]!r} != {right[index:index + 60]!r}"
    ]


def _header(value) -> str:
    return " ".join(str(value or "").lower().split())


# --- fixture -----------------------------------------------------------------


def scenario_env(tree: Path) -> dict[str, str]:
    """The one env map both sides get over the shared temp tree."""
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tree / "home"),
        "WEBHOOK_SECRET": "parity-bootstrap",
        "BELPHEGOR_CONFIG_FILE": str(tree / "config.toml"),
        "BELPHEGOR_ENV_FILE": str(tree / "home" / ".config" / "belphegor" / "env"),
        "BELPHEGOR_BOARD_DB": str(tree / "board.sqlite3"),
        "BELPHEGOR_BOARD_ATTACHMENTS": str(tree / "attachments"),
        "BELPHEGOR_STATE_ROOT": str(tree / "state"),
        "BELPHEGOR_TASKS_ROOT": str(tree / "tasks"),
        "BELPHEGOR_REPOS_ROOT": str(tree / "repos"),
        "BELPHEGOR_PROMPTS_FILE": str(tree / "state" / "prompt-overrides.json"),
        "BELPHEGOR_RUN_TIMEOUT": str(RUN_TIMEOUT),
    }


def scenarios() -> list[dict]:
    """The three scenarios; each tree is seeded before either server starts."""
    return [
        {"name": "opencode", "provider": "opencode", "store": "seeded"},
        {"name": "claude", "provider": "claude", "store": "seeded"},
        {"name": "corrupt_store", "provider": "opencode", "store": "corrupt"},
    ]


def _seed_git_repo(path: Path) -> None:
    """Seed an empty main-branch repo so the approved card previews a worktree."""
    path.mkdir(parents=True, exist_ok=True)
    init = subprocess.run(
        ["git", "init", "-q", "-b", "main", str(path)],
        capture_output=True,
        text=True,
    )
    if init.returncode != 0:
        raise SetupError(f"git init failed: {init.stderr.strip() or init.stdout.strip()}")
    commit = subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.name=parity",
            "-c",
            "user.email=parity@local",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-qm",
            "parity seed",
        ],
        capture_output=True,
        text=True,
    )
    if commit.returncode != 0:
        raise SetupError(
            f"git commit failed: {commit.stderr.strip() or commit.stdout.strip()}"
        )


def _seed_journal(tree: Path, card_id: str) -> None:
    """Seed an implement run journal so has_approved_plan(card_id) is true."""
    slug = run_events._slug(card_id, "task")
    session = "ses_parity"
    run_id = f"{slug}/{session}/20260101T000000Z-aaaaaaaa"
    started = {
        "seq": 1,
        "ts": 1700000000.0,
        "run_id": run_id,
        "type": "run.started",
        "task_id": card_id,
        "session_id": session,
        "agent": "opencode",
        "model": None,
        "cwd": None,
        "label": "parity",
        "kind": "implement",
        "trigger": None,
        "comment_id": None,
    }
    finished = {
        "seq": 2,
        "ts": 1700000001.0,
        "run_id": run_id,
        "type": "run.finished",
        "task_id": card_id,
        "session_id": session,
        "status": "done",
        "summary": "parity seed",
    }
    path = tree / "state" / "runs" / slug / session / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(started, sort_keys=True)
        + "\n"
        + json.dumps(finished, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )


def _seed_store(tree: Path, store_mode: str) -> None:
    path = tree / "state" / "prompt-overrides.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if store_mode == "seeded":
        payload = {
            "version": 1,
            "overrides": {"system.identity": OVERRIDE_TEXT},
            "cards": dict(CARD_EXTRAS),
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
    else:
        path.write_text(CORRUPT_STORE_TEXT, encoding="utf-8")


def seed_scenario(tree: Path, scenario: dict) -> tuple[Path, dict[str, str]]:
    """Write the scenario's config/fixtures and return its path and env map."""
    tree = Path(tree).resolve()
    tree.mkdir(parents=True, exist_ok=True)
    (tree / "home").mkdir(parents=True, exist_ok=True)
    (tree / "state").mkdir(parents=True, exist_ok=True)
    (tree / "tasks").mkdir(parents=True, exist_ok=True)
    (tree / "repos").mkdir(parents=True, exist_ok=True)
    config_path = tree / "config.toml"
    config_path.write_text(
        CONFIG_TOML.format(provider=scenario["provider"], run_timeout=RUN_TIMEOUT),
        encoding="utf-8",
    )

    fixture = capture_goldens.build_fixture(tree)
    board = fixture["board"]
    try:
        if fixture["card_ids"] != [CARD_MAIN, CARD_SECOND, CARD_APPROVED]:
            raise SetupError(f"fixture card ids changed: {fixture['card_ids']}")
        with mock.patch("providers.sqlite._now", lambda: "2026-01-01T00:00:01Z"):
            for label in ("access:gh", "direct", "worktree", "scratch"):
                board.add_label(CARD_MAIN, label, "888888")
            board.post_user_comment(CARD_MAIN, PENDING_COMMENT)
    finally:
        board.close()

    _seed_store(tree, scenario["store"])
    _seed_journal(tree, CARD_APPROVED)
    _seed_git_repo(tree / "repos" / "parity")
    return config_path, scenario_env(tree)


# --- requests ----------------------------------------------------------------


def request_cases() -> list[dict]:
    """The eight requests per scenario; ``expect`` is the Python status."""
    return [
        {"path": PROMPTS_PATH, "expect": 200},
        {"path": f"{PREVIEW_PATH}?card_id={CARD_MAIN}", "expect": 200},
        {"path": f"{PREVIEW_PATH}?card_id={CARD_APPROVED}", "expect": 200},
        {"path": PREVIEW_PATH, "expect": 200},
        {"path": PREVIEW_PATH + "?card_id=", "expect": 200},
        {"path": PREVIEW_PATH + "?card_id=bad%20id", "expect": 400},
        {"path": f"{PREVIEW_PATH}?card_id={CARD_MISSING}", "expect": 400},
        # A repeat proves both sides answer the same thing twice in a row.
        {"path": PROMPTS_PATH, "expect": 200},
    ]


def request(base_url: str, path: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Fetch one path verbatim and keep status, headers, parsed body and raw."""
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
            "raw": None,
            "headers": {},
            "error": str(exc),
        }
    raw = body.decode("utf-8", "replace")
    headers = {
        name: (headers_in.get(name, "") if headers_in else "")
        for name in HEADER_SUBSET
    }
    try:
        return {
            "status": status,
            "body": json.loads(raw),
            "raw": raw,
            "headers": headers,
            "error": None,
        }
    except ValueError as exc:
        return {
            "status": status,
            "body": None,
            "raw": raw,
            "headers": headers,
            "error": f"body is not JSON: {exc}: {raw[:200]!r}",
        }


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over the scenario's tree and env."""

    def __init__(self, tree: Path, config_path: Path, env: dict[str, str]):
        self.tree = Path(tree).resolve()
        self.config_path = Path(config_path)
        self.env = env
        self.board: BuiltinBoard | None = None
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.saved_env: dict[str, str | None] = {}
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.board = BuiltinBoard(
            self.env["BELPHEGOR_BOARD_DB"],
            self.env["BELPHEGOR_BOARD_ATTACHMENTS"],
            public_url=capture_goldens.PUBLIC_URL,
            trigger_label=capture_goldens.TRIGGER_LABEL,
        )
        self.saved = {name: getattr(runtime, name) for name in RUNTIME_GLOBALS}
        keys = sorted(
            set(self.env)
            | {key for key in os.environ if key.startswith("BELPHEGOR_")}
        )
        self.saved_env = {key: os.environ.get(key) for key in keys}

        runtime.CONFIG_FILE_PATH = self.config_path
        runtime.ENV = config_mod.load_config_env(self.env, path=self.config_path)
        runtime.ENV_FILE_PATH = Path(self.env["BELPHEGOR_ENV_FILE"])
        for key in keys:
            os.environ.pop(key, None)
        os.environ.update(self.env)
        agent_name = runtime.ENV.get("BELPHEGOR_AGENT_PROVIDER", "opencode")
        runtime.BOARD = self.board
        # Match the real providers: only ClaudeAgent carries max_turns (100).
        runtime.AGENT = types.SimpleNamespace(
            name=agent_name, max_turns=100 if agent_name == "claude" else None
        )
        runtime.AGENT_NAME = agent_name
        runtime.TASKS_ROOT = Path(self.env["BELPHEGOR_TASKS_ROOT"])
        runtime.STATE_ROOT = Path(self.env["BELPHEGOR_STATE_ROOT"])
        runtime.REPOS_ROOT = Path(self.env["BELPHEGOR_REPOS_ROOT"])
        runtime.EXPLICIT_REPOS = {}
        runtime.RUN_TIMEOUT = int(
            runtime.ENV.get("BELPHEGOR_RUN_TIMEOUT", str(RUN_TIMEOUT))
        )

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
        if self.board is not None:
            self.board.close()
        for name, value in self.saved.items():
            setattr(runtime, name, value)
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


def _wrapped(provider: str, system_prompt: str, task_prompt: str) -> str:
    if provider == "opencode":
        return (
            f"<bridge_instructions>\n{system_prompt}\n</bridge_instructions>\n\n{task_prompt}"
        )
    if provider == "claude":
        return (
            "[claude --append-system-prompt]\n"
            f"{system_prompt}\n\n"
            "[claude -p prompt]\n"
            f"{task_prompt}"
        )
    return f"{system_prompt}\n\n{task_prompt}"


def _scenario_provider(scenario_name: str, body: dict) -> str:
    if scenario_name == "claude":
        return "claude"
    return str(body.get("provider") or "opencode")


def _prompts_diffs(body, scenario_name: str) -> list[str]:
    if not isinstance(body, dict):
        return [f"python prompts: expected an object, got {type(body).__name__}"]
    diffs: list[str] = []
    if list(body) != PROMPTS_KEYS:
        diffs.append(f"python prompts keys: {list(body)!r} != {PROMPTS_KEYS!r}")
    if not str(body.get("path") or "").endswith("/state/prompt-overrides.json"):
        diffs.append(f"python prompts path: {body.get('path')!r}")
    units = body.get("units")
    if not isinstance(units, list):
        diffs.append(f"python units: expected a list, got {type(units).__name__}")
        return diffs
    if len(units) != UNIT_COUNT:
        diffs.append(f"python units count: {len(units)} != {UNIT_COUNT}")
    for unit in units:
        if not isinstance(unit, dict) or list(unit) != UNIT_KEYS:
            diffs.append(f"python unit keys: {list(unit) if isinstance(unit, dict) else unit!r}")
            break
    identity = next(
        (unit for unit in units if isinstance(unit, dict) and unit.get("id") == "system.identity"),
        None,
    )
    if identity is None:
        diffs.append("python system.identity unit missing")
        return diffs
    if scenario_name == "corrupt_store":
        if body.get("cards") != {}:
            diffs.append(f"python cards: expected {{}}, got {body.get('cards')!r}")
        if identity.get("is_overridden") is not False:
            diffs.append("python system.identity must not be overridden with corrupt store")
        if identity.get("text") != identity.get("default_text"):
            diffs.append("python corrupt store must fall back to default_text")
    else:
        if body.get("cards") != CARD_EXTRAS or list(body.get("cards") or {}) != list(CARD_EXTRAS):
            diffs.append(f"python cards: {body.get('cards')!r}")
        if identity.get("is_overridden") is not True:
            diffs.append("python system.identity must be overridden")
        if identity.get("text") != OVERRIDE_TEXT:
            diffs.append(f"python system.identity text: {identity.get('text')!r}")
    return diffs


def _preview_synthetic_diffs(body: dict, scenario_name: str) -> list[str]:
    diffs: list[str] = []
    if body.get("card_id") != SYNTHETIC_CARD_ID:
        diffs.append(f"python synthetic card_id: {body.get('card_id')!r}")
    if body.get("card_title") != "Example task":
        diffs.append(f"python synthetic card_title: {body.get('card_title')!r}")
    task_prompt = str(body.get("task_prompt") or "")
    if "# Example task" not in task_prompt or "Example description" not in task_prompt:
        diffs.append("python synthetic task_prompt missing example header/description")
    warning = str(body.get("warning") or "")
    if "Synthetic example task" not in warning or "new-session" not in warning:
        diffs.append(f"python synthetic warning: {warning!r}")
    provider = _scenario_provider(scenario_name, body)
    if body.get("provider") != provider:
        diffs.append(f"python provider: {provider!r} != {body.get('provider')!r}")
    if body.get("wrapped_prompt") != _wrapped(
        provider, str(body.get("system_prompt") or ""), task_prompt
    ):
        diffs.append("python synthetic wrapped_prompt mismatch")
    return diffs


def _preview_main_diffs(body: dict, scenario_name: str) -> list[str]:
    diffs: list[str] = []
    seeded = scenario_name != "corrupt_store"
    provider = _scenario_provider(scenario_name, body)
    system_prompt = str(body.get("system_prompt") or "")
    task_prompt = str(body.get("task_prompt") or "")
    if body.get("card_id") != CARD_MAIN or body.get("card_title") != "First card":
        diffs.append(
            f"python main card: {body.get('card_id')!r} / {body.get('card_title')!r}"
        )
    if "# First card" not in task_prompt or "hello **world**" not in task_prompt:
        diffs.append("python main task_prompt missing title/description")
    if PENDING_COMMENT not in task_prompt:
        diffs.append("python main task_prompt missing pending comment")
    for stale in ("a human note", "a bot note"):
        if stale in task_prompt:
            diffs.append(f"python main task_prompt leaked {stale!r}")
    if seeded:
        if not system_prompt.startswith(f"PARITY IDENTITY for {CARD_MAIN}"):
            diffs.append("python main system_prompt missing seeded identity override")
    elif f"kanban card #{CARD_MAIN}" not in system_prompt:
        diffs.append("python main system_prompt missing default identity")
    for expected in (
        "PLAN-FIRST / SPEC-ONLY MODE IS ACTIVE",
        "ORCHESTRATOR / COORDINATOR MODE IS ACTIVE",
        "Access currently granted for this run: gh.",
        "standalone task directory",
    ):
        if expected not in system_prompt:
            diffs.append(f"python main system_prompt missing {expected!r}")
    if "If you implemented changes" in system_prompt:
        diffs.append("python main plan preview must not include repo_summary")
    expected_extra = CARD_EXTRAS[CARD_MAIN] if seeded else ""
    if body.get("card_extra") != expected_extra:
        diffs.append(f"python main card_extra: {body.get('card_extra')!r}")
    if expected_extra:
        if f"## Card-specific instructions\n\n{expected_extra}" not in system_prompt:
            diffs.append("python main system_prompt missing card extra wrapper")
    elif "## Card-specific instructions" in system_prompt:
        diffs.append("python main system_prompt unexpectedly has card extra wrapper")
    if body.get("provider") != provider:
        diffs.append(f"python provider: {provider!r} != {body.get('provider')!r}")
    if body.get("wrapped_prompt") != _wrapped(provider, system_prompt, task_prompt):
        diffs.append("python main wrapped_prompt mismatch")
    warning = str(body.get("warning") or "")
    if "new-session" not in warning or "Synthetic" in warning:
        diffs.append(f"python main warning: {warning!r}")
    return diffs


def _preview_approved_diffs(body: dict, scenario_name: str) -> list[str]:
    diffs: list[str] = []
    provider = _scenario_provider(scenario_name, body)
    system_prompt = str(body.get("system_prompt") or "")
    task_prompt = str(body.get("task_prompt") or "")
    if body.get("card_id") != CARD_APPROVED or body.get("card_title") != "Third card":
        diffs.append(
            f"python approved card: {body.get('card_id')!r} / {body.get('card_title')!r}"
        )
    if "# Third card" not in task_prompt or "doing" not in task_prompt:
        diffs.append("python approved task_prompt missing title/description")
    if "PLAN-FIRST / SPEC-ONLY MODE IS ACTIVE" in system_prompt:
        diffs.append("python approved preview must not be plan-only")
    for expected in (
        "You are working inside an isolated `git worktree` of repository `parity`",
        "feature branch `wip-",
        "branched from `main`",
        "If you implemented changes",
        "PR_URL",
    ):
        if expected not in system_prompt:
            diffs.append(f"python approved system_prompt missing {expected!r}")
    if body.get("card_extra") != "":
        diffs.append(f"python approved card_extra: {body.get('card_extra')!r}")
    if body.get("provider") != provider:
        diffs.append(f"python provider: {provider!r} != {body.get('provider')!r}")
    if body.get("wrapped_prompt") != _wrapped(provider, system_prompt, task_prompt):
        diffs.append("python approved wrapped_prompt mismatch")
    warning = str(body.get("warning") or "")
    if "new-session" not in warning or "Synthetic" in warning:
        diffs.append(f"python approved warning: {warning!r}")
    return diffs


def diff_reference(case: dict, python: dict, scenario_name: str) -> list[str]:
    """The Python answer must be the pinned status and fixture shape."""
    if python["error"]:
        return [f"python: {python['error']}"]
    if python["status"] != case["expect"]:
        return [f"python status: {case['expect']!r} != {python['status']!r}"]
    body = python["body"]
    parsed = urllib.parse.urlsplit(case["path"])
    if parsed.path == PROMPTS_PATH:
        return _prompts_diffs(body, scenario_name)
    qs = urllib.parse.parse_qs(parsed.query)
    card_id = (qs.get("card_id") or [""])[0].strip()
    if card_id == "":
        if not isinstance(body, dict):
            return [f"python preview: expected an object, got {type(body).__name__}"]
        diffs = (
            [f"python preview keys: {list(body)!r} != {PREVIEW_KEYS!r}"]
            if list(body) != PREVIEW_KEYS
            else []
        )
        diffs.extend(_preview_synthetic_diffs(body, scenario_name))
        return diffs
    if card_id == CARD_MISSING:
        expected = {"error": f"card {CARD_MISSING} not found"}
        return [] if body == expected else [f"python error body: {body!r} != {expected!r}"]
    if card_id not in (CARD_MAIN, CARD_APPROVED):
        expected = {"error": "invalid task id"}
        return [] if body == expected else [f"python error body: {body!r} != {expected!r}"]
    if not isinstance(body, dict):
        return [f"python preview: expected an object, got {type(body).__name__}"]
    diffs = (
        [f"python preview keys: {list(body)!r} != {PREVIEW_KEYS!r}"]
        if list(body) != PREVIEW_KEYS
        else []
    )
    if card_id == CARD_MAIN:
        diffs.extend(_preview_main_diffs(body, scenario_name))
    else:
        diffs.extend(_preview_approved_diffs(body, scenario_name))
    return diffs


def diff_answers(python: dict, rust: dict) -> list[str]:
    """Diff one request pair: status, selected headers, ordered JSON, raw body."""
    diffs: list[str] = []
    for side, result in (("python", python), ("rust", rust)):
        if result["error"]:
            diffs.append(f"{side}: {result['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    for name in HEADER_SUBSET:
        left = _header((python.get("headers") or {}).get(name))
        right = _header((rust.get("headers") or {}).get(name))
        if left != right:
            diffs.append(f"header {name}: {left!r} != {right!r}")
    left_body = normalize(python["body"])
    right_body = normalize(rust["body"])
    diffs.extend(check_parity.compare(left_body, right_body))
    # compare() sorts keys, so a pure reordering needs the ordered walk too.
    diffs.extend(
        check_parity.compare_key_order(
            check_parity.key_order(left_body), check_parity.key_order(right_body)
        )
    )
    diffs.extend(diff_bodies(python["raw"], rust["raw"]))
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
            diffs = diff_answers(python, rust)
        if not _emit(path, diffs):
            ok += 1
    return ok, len(cases)


def run_python_only(
    python_url: str,
    cases: list[dict],
    scenario_name: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, int]:
    """Pin every Python status/shape and prove timestamp masking is idempotent."""
    ok = 0
    for case in cases:
        path = case["path"]
        python = request(python_url, path, timeout)
        diffs = diff_reference(case, python, scenario_name)
        if python["raw"] is not None:
            masked = mask_raw(python["raw"])
            if mask_raw(masked) != masked:
                diffs.append("raw mask is not idempotent")
            if _TIMESTAMP_RE.search(python["raw"]) and _TIMESTAMP_RE.search(masked):
                diffs.append("timestamp survived raw masking")
            if python["body"] is not None:
                once = normalize(python["body"])
                if normalize(once) != once:
                    diffs.append("normalize is not idempotent")
        if not _emit(path, diffs):
            ok += 1
    return ok, len(cases)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare /api/prompts/preview (and GET /api/prompts) on Python and belphegord."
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
                    "prompts_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(
                    f"prompts_parity: cargo build failed (exit {code})",
                    file=sys.stderr,
                )
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"prompts_parity: binary missing: {check_rust.BINARY}", file=sys.stderr
            )
            return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-prompts-parity-") as tmp_name:
        base = Path(tmp_name).resolve()
        cases = request_cases()
        ok = total = 0
        for scenario in scenarios():
            tree = base / scenario["name"]
            try:
                config_path, env_map = seed_scenario(tree, scenario)
                with PythonServer(tree, config_path, env_map) as python:
                    if args.python_only:
                        scenario_ok, scenario_total = run_python_only(
                            python.base_url, cases, scenario["name"]
                        )
                    else:
                        with RustServer(env_map, verbose=args.verbose) as rust:
                            scenario_ok, scenario_total = run_compare(
                                python.base_url,
                                rust.base_url,
                                cases,
                                scenario["name"],
                            )
            except SetupError as exc:
                print(f"prompts_parity: {exc}", file=sys.stderr)
                return 2
            ok += scenario_ok
            total += scenario_total
        suffix = " (python-only)" if args.python_only else ""
        print(f"prompt preview parity: {ok}/{total} requests OK{suffix}")
        return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
