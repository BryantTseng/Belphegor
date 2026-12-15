#!/usr/bin/env python3
"""Prove webhook catch-all parity between Python and belphegord.

Part 1 loads the shared branch fixture ``rust/tests/fixtures/webhook_cases.json``
and drives the real Python handler with a fake board provider, pinning the
401/400/503/200, event and bot-filter contract. Part 2 starts the real Python
handler and ``belphegord`` over the same temp tree and compares the built-in
provider path: unmatched POSTs (GET-only routes, console/static, unknown paths)
answer 200 empty, ``/board*`` POSTs still redirect, a claimed POST route still
reaches its handler, GET behavior is unchanged, and HEAD/PUT/PATCH/DELETE/
OPTIONS stay bare 404. Rust's seam branches are covered by ``cargo test --test
webhook``; the live comparison uses the built-in polling-only provider.

    python3 tools/parity/webhook_parity.py              # build + compare
    python3 tools/parity/webhook_parity.py --no-build   # reuse the binary
    python3 tools/parity/webhook_parity.py --python-only
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

os.environ.setdefault("WEBHOOK_SECRET", "parity-bootstrap")

import check_rust  # noqa: E402
import config as config_mod  # noqa: E402
from belphegor import jobs, kanban, runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402
from providers import Comment, WebhookEvent  # noqa: E402

FIXTURE = ROOT / "rust" / "tests" / "fixtures" / "webhook_cases.json"
DEFAULT_TIMEOUT = 10.0
HEADER_SUBSET = ("Content-Type", "Location", "Cache-Control")

RUNTIME_GLOBALS = (
    "ENV",
    "CONFIG_FILE_PATH",
    "ENV_FILE_PATH",
    "REPOS_ROOT",
    "EXPLICIT_REPOS",
    "STATE_ROOT",
    "AGENT_NAME",
    "TRIGGER_LABEL",
    "MAX_CONCURRENT",
    "RUN_TIMEOUT",
    "BOARD",
    "AGENT",
    "START_TIME",
)

WEBHOOK_POST_PATHS = (
    "/webhook",
    "/anything/else",
    "/health",
    "/api/status",
    "/api/tasks",
    "/api/logs",
    "/api/settings/meta",
    "/api/tools",
    "/api/models",
    "/api/prompts/preview",
    "/api/kanban/boards",
    "/api/kanban/board",
    "/api/kanban/card",
    "/api/kanban/activity",
    "/api/kanban/transcript",
    "/api/kanban/transcript/stream",
    "/api/kanban/attachment",
    "/access",
    "/proceed",
    "/setup",
    "/report",
    "/static/console.css",
    "/favicon.ico",
    "/kanban",
    "/",
    "/ui",
    "/api/does-not-exist",
)
BARE_METHOD_PATHS = (
    "/health",
    "/api/status",
    "/api/kanban/boards",
    "/api/does-not-exist",
    "/static/console.css",
)


class SetupError(Exception):
    """Setup failure (binary/server not ready), distinct from a parity diff."""


class _BoardStub:
    name = "builtin"

    def parse_webhook(self, headers, body):
        return None

    def is_from_bot(self, comment, doer_username=None):
        return False


class PythonServer:
    """The real Python handler in-process over one temp tree and env."""

    def __init__(self, env: dict[str, str]):
        self.env = dict(env)
        self.server = None
        self.base_url = ""
        self.saved: dict[str, object] = {}
        self.saved_env: dict[str, str | None] = {}
        self.saved_shutdown = False
        self.saved_active: dict[str, str] = {}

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
        runtime.ENV = config_mod.load_config_env(self.env)
        runtime.CONFIG_FILE_PATH = config_mod.config_path(runtime.ENV)
        runtime.ENV_FILE_PATH = config_mod.legacy_env_path(runtime.ENV)
        runtime.REPOS_ROOT = Path(
            self.env.get("BELPHEGOR_REPOS_ROOT", "~/workspace/belphegor/repos")
        ).expanduser()
        runtime.EXPLICIT_REPOS = runtime._parse_repos(
            runtime.ENV.get("BELPHEGOR_REPOS", "")
        )
        runtime.STATE_ROOT = Path(
            self.env.get("BELPHEGOR_STATE_ROOT", "~/.local/share/belphegor")
        ).expanduser()
        runtime.AGENT_NAME = runtime.ENV.get("BELPHEGOR_AGENT_PROVIDER", "opencode")
        runtime.TRIGGER_LABEL = runtime.ENV.get("BELPHEGOR_TRIGGER_LABEL", "ai")
        runtime.MAX_CONCURRENT = int(
            runtime.ENV.get("BELPHEGOR_MAX_CONCURRENT", "2")
        )
        runtime.RUN_TIMEOUT = int(runtime.ENV.get("BELPHEGOR_RUN_TIMEOUT", "3600"))
        runtime.BOARD = _BoardStub()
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


def seed_tree(tree: Path) -> dict[str, str]:
    """Write one scenario's tree and return its controlled env."""
    tree = Path(tree).resolve()
    for sub in ("home", "state", "tasks", "repos"):
        (tree / sub).mkdir(parents=True, exist_ok=True)
    config_path = tree / "config.toml"
    config_path.write_text(
        '[runtime]\nagent_provider = "opencode"\n[pricing]\nurl = "off"\n',
        encoding="utf-8",
    )
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tree / "home"),
        "WEBHOOK_SECRET": "parity-bootstrap",
        "BELPHEGOR_CONFIG_FILE": str(config_path),
        "BELPHEGOR_ENV_FILE": str(tree / "home" / ".config" / "belphegor" / "env"),
        "BELPHEGOR_BOARD_DB": str(tree / "board.sqlite3"),
        "BELPHEGOR_BOARD_ATTACHMENTS": str(tree / "attachments"),
        "BELPHEGOR_STATE_ROOT": str(tree / "state"),
        "BELPHEGOR_TASKS_ROOT": str(tree / "tasks"),
        "BELPHEGOR_REPOS_ROOT": str(tree / "repos"),
        "BELPHEGOR_PRICING_URL": "off",
    }


class _FixtureBoard:
    """Minimal provider stub driven by one fixture case."""

    name = "builtin"

    def __init__(self, case: dict):
        self.case = case
        self.seen_headers: dict[str, str] | None = None
        self.seen_body: bytes | None = None

    def parse_webhook(self, headers, body):
        self.seen_headers = dict(headers)
        self.seen_body = bytes(body)
        kind = self.case["parse"]
        if kind == "permission":
            raise PermissionError("bad signature")
        if kind == "error":
            raise RuntimeError("parse failed")
        if kind == "none":
            return None
        comment_data = self.case.get("comment")
        comment = None
        if isinstance(comment_data, dict):
            username = "bot" if comment_data["author_kind"] == "bot" else "alice"
            comment = Comment(
                id=comment_data["id"],
                body_text="",
                author_username=username,
            )
        return WebhookEvent(
            event_type=self.case["event_type"],
            task_id=self.case["task_id"],
            comment=comment,
            doer_username=self.case.get("doer_username"),
        )

    def is_from_bot(self, comment, doer_username=None):
        return comment.author_username == "bot"


class _Harness(web_server.Handler):
    """Drive one handler method with in-memory request/response streams."""

    def __init__(self, path: str, *, method: str = "POST", body: bytes = b"", headers=None):
        self.command = method
        self.path = path
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = str(value)
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status: int | None = None
        self.response_headers: dict[str, str] = {}

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key.lower()] = str(value)

    def end_headers(self):
        pass


def load_fixture() -> list[dict]:
    try:
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SetupError(f"cannot read fixture {FIXTURE}: {exc}") from exc
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise SetupError(f"fixture {FIXTURE} has no cases")
    return cases


def run_python_branch_cases(cases: list[dict]) -> int:
    """Drive the real Python do_POST handler over the fixture branch cases."""
    failed = 0
    for case in cases:
        name = case["name"]
        diffs: list[str] = []
        body = case["body"].encode("utf-8")
        headers = dict(case.get("headers", {}))
        headers["Host"] = "127.0.0.1:8787"
        headers["Content-Length"] = str(len(body))
        board = _FixtureBoard(case)
        previous_shutdown = runtime.SHUTDOWN.is_set()
        try:
            if case["shutting_down"]:
                runtime.SHUTDOWN.set()
            else:
                runtime.SHUTDOWN.clear()
            with (
                mock.patch.object(runtime, "BOARD", board),
                mock.patch.object(jobs, "enqueue") as enqueue,
                mock.patch.object(kanban, "invalidate") as invalidate,
                mock.patch.object(web_server.log, "exception"),
            ):
                handler = _Harness("/webhook", body=body, headers=headers)
                handler.do_POST()
            if handler.status != case["status"]:
                diffs.append(
                    f"python status: {case['status']!r} != {handler.status!r}"
                )
            if handler.wfile.getvalue():
                diffs.append(f"python response body: {handler.wfile.getvalue()!r}")
            if "content-type" in handler.response_headers:
                diffs.append(
                    "python content-type: "
                    f"{handler.response_headers['content-type']!r}"
                )
            seen_headers = board.seen_headers or {}
            if any(key != key.lower() for key in seen_headers):
                diffs.append(f"python headers not lowercased: {seen_headers!r}")
            for key, value in case.get("headers", {}).items():
                if seen_headers.get(key.lower()) != value:
                    diffs.append(
                        f"python header {key}: {seen_headers.get(key.lower())!r} "
                        f"!= {value!r}"
                    )
            if board.seen_body != body:
                diffs.append(
                    f"python body: {case['body']!r} != {board.seen_body!r}"
                )
            expected_enqueued = case["enqueued"]
            actual_enqueued = [call.args[0] for call in enqueue.call_args_list]
            if actual_enqueued != expected_enqueued:
                diffs.append(
                    f"python enqueue: {expected_enqueued!r} != {actual_enqueued!r}"
                )
            if invalidate.called != bool(expected_enqueued):
                diffs.append(
                    f"python invalidate: {invalidate.called!r} for {expected_enqueued!r}"
                )
        finally:
            if previous_shutdown:
                runtime.SHUTDOWN.set()
            else:
                runtime.SHUTDOWN.clear()
        failed += emit(f"branch {name}", diffs)
    print(
        f"webhook parity: {len(cases) - failed}/{len(cases)} "
        "Python branch cases OK"
    )
    return 1 if failed else 0


def live_requests() -> list[tuple[str, str, bytes, int, str]]:
    """(method, path, body, expected status, body kind) for the live contract."""
    cases: list[tuple[str, str, bytes, int, str]] = []
    for path in WEBHOOK_POST_PATHS:
        cases.append(("POST", path, b'{"event":"ignored"}', 200, "empty"))
    for path in ("/board", "/board/deep"):
        cases.append(("POST", path, b"{}", 302, "empty"))
    cases.append(("POST", "/api/kanban/cards", b"{}", 400, "json"))
    cases.append(("GET", "/health", b"", 200, "health"))
    cases.append(("GET", "/api/does-not-exist", b"", 404, "empty"))
    cases.append(("GET", "/", b"", 302, "empty"))
    for method in ("HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"):
        for path in BARE_METHOD_PATHS:
            cases.append((method, path, b"", 404, "empty"))
    return cases


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _header(value) -> str:
    return " ".join(str(value or "").lower().split())


def fetch(
    base_url: str,
    method: str,
    path: str,
    body: bytes,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    data = body if method in ("POST", "PUT", "PATCH") else None
    request = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=data,
        method=method,
        headers={"X-Signature": "parity"},
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            status, headers_in, payload = response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        headers_in = exc.headers if exc.headers else {}
        payload = exc.read()
    except (urllib.error.URLError, OSError) as exc:
        return {
            "status": None,
            "headers": {},
            "body": b"",
            "error": str(exc),
        }
    headers = {
        name: _header(headers_in.get(name, "")) for name in HEADER_SUBSET
    }
    return {"status": status, "headers": headers, "body": payload, "error": None}


def reference_diffs(response: dict, expected_status: int, kind: str) -> list[str]:
    if response["error"]:
        return [f"python: {response['error']}"]
    diffs: list[str] = []
    if response["status"] != expected_status:
        diffs.append(f"python status: {expected_status} != {response['status']!r}")
    if kind == "empty":
        if response["body"]:
            diffs.append(f"python body: {response['body'][:80]!r}")
        if response["headers"].get("Content-Type"):
            diffs.append(f"python content-type: {response['headers']['Content-Type']!r}")
    elif kind == "json":
        if not response["headers"].get("Content-Type", "").startswith(
            "application/json"
        ):
            diffs.append(
                f"python content-type: {response['headers'].get('Content-Type')!r}"
            )
        if not response["body"]:
            diffs.append("python json body is empty")
    elif kind == "health":
        if response["headers"].get("Content-Type") != "application/json; charset=utf-8":
            diffs.append(
                f"python content-type: {response['headers'].get('Content-Type')!r}"
            )
        if response["headers"].get("Cache-Control") != "no-store":
            diffs.append(
                f"python cache-control: {response['headers'].get('Cache-Control')!r}"
            )
        try:
            body = json.loads(response["body"])
        except ValueError as exc:
            diffs.append(f"python health body: {exc}")
        else:
            if body.get("ok") is not True or body.get("board") != "builtin":
                diffs.append(f"python health body: {body!r}")
    if expected_status == 302 and response["headers"].get("Location") != "/kanban":
        diffs.append(f"python location: {response['headers'].get('Location')!r}")
    return diffs


def compare_diffs(python: dict, rust: dict, expected_status: int, kind: str) -> list[str]:
    diffs: list[str] = []
    for side, result in (("python", python), ("rust", rust)):
        if result["error"]:
            diffs.append(f"{side}: {result['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"status: {python['status']!r} != {rust['status']!r}")
    for name in HEADER_SUBSET:
        left = python["headers"].get(name, "")
        right = rust["headers"].get(name, "")
        if left != right:
            diffs.append(f"header {name}: {left!r} != {right!r}")
    if kind == "health":
        try:
            left = json.loads(python["body"])
            right = json.loads(rust["body"])
        except ValueError as exc:
            diffs.append(f"health body: {exc}")
        else:
            for key in ("ok", "board", "agent"):
                if left.get(key) != right.get(key):
                    diffs.append(
                        f"health {key}: {left.get(key)!r} != {right.get(key)!r}"
                    )
            if sorted(left) != sorted(right):
                diffs.append(f"health keys: {sorted(left)!r} != {sorted(right)!r}")
    elif python["body"] != rust["body"]:
        diffs.append(
            f"body: {python['body'][:120]!r} != {rust['body'][:120]!r}"
        )
    return diffs


def emit(name: str, diffs: list[str]) -> int:
    if not diffs:
        print(f"OK {name}")
        return 0
    print(f"DIFF {name}")
    for line in diffs:
        print(f"  {line}")
    return 1


def run_live(env: dict[str, str], python_only: bool, verbose: bool) -> int:
    cases = live_requests()
    failed = 0
    with PythonServer(env) as python:
        rust = None if python_only else RustServer(env, verbose)
        try:
            if rust is not None:
                rust.__enter__()
            for method, path, body, expected_status, kind in cases:
                name = f"{method} {path}"
                left = fetch(python.base_url, method, path, body)
                diffs = reference_diffs(left, expected_status, kind)
                if not diffs and rust is not None:
                    right = fetch(rust.base_url, method, path, body)
                    diffs = compare_diffs(left, right, expected_status, kind)
                failed += emit(name, diffs)
        finally:
            if rust is not None:
                rust.__exit__()
    side = "python-only" if python_only else "python/rust"
    print(
        f"webhook parity: {len(cases) - failed}/{len(cases)} live cases OK ({side})"
    )
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare webhook catch-all behavior on Python and belphegord."
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python side and run the branch fixture",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="stream the server's output"
    )
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "webhook_parity: cargo not found on PATH; install Rust or pass "
                    "--no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(f"webhook_parity: cargo build failed (exit {code})", file=sys.stderr)
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"webhook_parity: binary missing: {check_rust.BINARY}",
                file=sys.stderr,
            )
            return 2

    try:
        cases = load_fixture()
        branch_code = run_python_branch_cases(cases)
        with tempfile.TemporaryDirectory(prefix="belphegor-webhook-parity-") as tmp:
            env = seed_tree(Path(tmp))
            live_code = run_live(env, args.python_only, args.verbose)
        return 1 if branch_code or live_code else 0
    except SetupError as exc:
        print(f"webhook_parity: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
