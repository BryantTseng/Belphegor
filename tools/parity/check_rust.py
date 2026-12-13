#!/usr/bin/env python3
"""Replay the frozen goldens against a freshly built ``belphegord``.

Starts the Rust binary on a free loopback port over the same seeded fixture the
goldens were captured from, isolates it from the host config/home, waits for
``/health``, then runs :mod:`check_parity` in-process. The server is always
stopped and the temp tree removed; the exit code is the checker's.

    python3 tools/parity/check_rust.py            # build + replay
    python3 tools/parity/check_rust.py --no-build # replay an existing binary
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BINARY = ROOT / "rust" / "target" / "debug" / "belphegord"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import capture_goldens  # noqa: E402  (seeds the fixture, adds ROOT to sys.path)
import check_parity  # noqa: E402
import version  # noqa: E402  (repo-root module: the Python backend's version)

READY_TIMEOUT = 10.0
LOG_TAIL = 40


def version_mismatch(served: str, expected: str, built: bool) -> str | None:
    """Message for a ``/health`` version mismatch; a warning when not built."""
    if served == expected:
        return None
    prefix = "version mismatch" if built else "warning: version mismatch"
    return f"{prefix}: /health {served!r} != version.VERSION {expected!r}"


def fetch_version(base_url: str) -> str:
    """Return the ``version`` field of a ready server's ``/health``."""
    with urllib.request.urlopen(base_url + "/health", timeout=1.0) as response:
        return json.load(response)["version"]


def free_port() -> int:
    """Return a loopback port nothing holds right now (bind-and-release)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def server_env(tmp: Path, db: Path) -> dict[str, str]:
    """Minimal env: fixture DB, no host config, scrubbed HOME, no host BELPHEGOR_*."""
    home = tmp / "home"
    home.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        # A path that never exists: force defaults instead of the host config.
        "BELPHEGOR_CONFIG_FILE": str(tmp / "missing.toml"),
        "BELPHEGOR_BOARD_DB": str(db),
    }


def wait_ready(base_url: str, proc: subprocess.Popen) -> bool:
    """Poll ``/health`` until 200, the process exits, or the deadline passes."""
    deadline = time.monotonic() + READY_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base_url + "/health", timeout=1.0) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.1)
    return False


def build(manifest: Path) -> int:
    try:
        return subprocess.run(["cargo", "build", "--manifest-path", str(manifest)]).returncode
    except OSError as exc:
        print(f"check_rust: cannot run cargo: {exc}", file=sys.stderr)
        return 2


def quit_server(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run belphegord on the parity fixture and replay the goldens."
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--goldens",
        type=Path,
        default=check_parity.DEFAULT_GOLDENS,
        help="golden directory",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="stream the server's output"
    )
    args = parser.parse_args(argv)

    if not args.no_build:
        if shutil.which("cargo") is None:
            print(
                "check_rust: cargo not found on PATH; install Rust or pass --no-build "
                "with an existing binary",
                file=sys.stderr,
            )
            return 2
        code = build(ROOT / "rust" / "Cargo.toml")
        if code != 0:
            print(f"check_rust: cargo build failed (exit {code})", file=sys.stderr)
            return 2
    if not BINARY.is_file():
        print(f"check_rust: binary missing: {BINARY}", file=sys.stderr)
        return 2

    goldens = sorted(args.goldens.glob("*.json"))
    if not goldens:
        print(f"check_rust: no golden files in {args.goldens}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="belphegor-rust-parity-") as tmp_name:
        tmp = Path(tmp_name)
        fixture = capture_goldens.build_fixture(tmp / "fixture")
        fixture["board"].close()
        env = server_env(tmp, tmp / "fixture" / "board.sqlite3")
        port = free_port()
        base_url = f"http://127.0.0.1:{port}"

        proc = subprocess.Popen(
            [str(BINARY), "--bind", "127.0.0.1", "--port", str(port)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        tail: collections.deque[str] = collections.deque(maxlen=LOG_TAIL)

        def pump() -> None:
            for line in proc.stdout or ():
                tail.append(line.rstrip())
                if args.verbose:
                    print(line, end="", file=sys.stderr)

        threading.Thread(target=pump, daemon=True).start()
        try:
            if not wait_ready(base_url, proc):
                print(
                    f"check_rust: belphegord not ready at {base_url} "
                    f"within {READY_TIMEOUT:.0f}s (exit {proc.poll()})",
                    file=sys.stderr,
                )
                for line in tail:
                    print(f"  {line}", file=sys.stderr)
                return 2

            if message := version_mismatch(
                fetch_version(base_url), version.VERSION, not args.no_build
            ):
                print(f"check_rust: {message}", file=sys.stderr)
                if not args.no_build:
                    return 2

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = check_parity.main(
                    ["--base-url", base_url, "--goldens", str(args.goldens)]
                )
            sys.stdout.write(output.getvalue())
            ok = sum(
                1
                for line in output.getvalue().splitlines()
                if line.startswith("OK ")
            )
            print(f"parity: {ok}/{len(goldens)} goldens OK ({base_url})")
            return code
        finally:
            quit_server(proc)


if __name__ == "__main__":
    raise SystemExit(main())
