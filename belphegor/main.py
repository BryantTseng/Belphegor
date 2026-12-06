"""Process entrypoint: provider setup, HTTP servers, signals, and auto-reload.

Extracted from ``bridge.py``; logging, signal handling, and exit-code-3 reload
behaviour are unchanged.
"""

from __future__ import annotations

import ast
import logging
import signal
import sys
import threading
import time
from pathlib import Path

from http.server import ThreadingHTTPServer

from planka_stack import bring_up as bring_up_planka
from providers import find_missing_executables, load_agent_provider, load_board_provider
from version import VERSION

from belphegor import jobs, runner, runtime, workspace
from belphegor.lifecycle import describe_jobs, force_stop, reconcile_loop
from belphegor.web.proxy import ProxyHandler
from belphegor.web.server import Handler

log = logging.getLogger("bridge")


def watched_sources() -> list[Path]:
    root = Path(__file__).resolve().parents[1]
    files = [root / "bridge.py"]
    for name in ("ui.py", "report_ui.py", "settings_schema.py", "version.py"):
        path = root / name
        if path.is_file():
            files.append(path)
    for pkg in ("providers", "tools", "ui_backend", "report"):
        pkg_dir = root / pkg
        if pkg_dir.is_dir():
            files.extend(sorted(pkg_dir.glob("*.py")))
    belphegor_dir = root / "belphegor"
    if belphegor_dir.is_dir():
        files.extend(sorted(belphegor_dir.rglob("*.py")))
    console_dir = root / "console"
    if console_dir.is_dir():
        files.extend(sorted(console_dir.rglob("*.py")))
    version_file = root / "VERSION"
    if version_file.is_file():
        files.append(version_file)
    return files


def changed_sources_are_valid(paths: list[Path]) -> bool:
    """Return True when every changed Python source still parses.

    Only ``*.py`` files are syntax-checked; other watched files (the root
    ``VERSION`` file) carry data rather than Python and are always accepted.
    A bad Python source is logged and reported as invalid so the caller keeps
    the running version instead of reloading.
    """
    for p in paths:
        if p.suffix != ".py":
            continue
        try:
            ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError as e:
            log.error("%s changed but doesn't parse (%s); keeping running version", p.name, e)
            return False
    return True


def snapshot_mtimes() -> dict[Path, float]:
    out: dict[Path, float] = {}
    for p in watched_sources():
        try:
            out[p] = p.stat().st_mtime
        except OSError:
            pass
    return out


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not runtime.CONFIG_FILE_PATH.is_file() and runtime.ENV_FILE_PATH.is_file():
        log.warning(
            "using legacy env config %s; run install.sh or migrate_to_toml.py to create %s",
            runtime.ENV_FILE_PATH,
            runtime.CONFIG_FILE_PATH,
        )
    runtime.TASKS_ROOT.mkdir(parents=True, exist_ok=True)
    runtime.REPOS_ROOT.mkdir(parents=True, exist_ok=True)
    runtime.LOGS_DIR.mkdir(parents=True, exist_ok=True)

    runtime.AGENT = load_agent_provider(runtime.AGENT_NAME, runtime.ENV)
    required = runtime.AGENT.executables()
    if runtime.BOARD_NAME == "planka":
        required.append(runtime.ENV.get("BELPHEGOR_CONTAINER_CLI") or "docker")
    for exe in find_missing_executables(required):
        log.error(
            "required executable not found: %s (cards will fail until it is installed or its path is set in ~/.config/belphegor/config.toml)",
            exe,
        )

    if runtime.BOARD_NAME == "planka":
        try:
            runtime.ENV.update(bring_up_planka(runtime.CONFIG_FILE_PATH))
        except Exception:
            log.exception("Planka setup failed")
            raise SystemExit(1)

    runtime.BOARD = load_board_provider(runtime.BOARD_NAME, runtime.ENV)

    # Queue workers dispatch through `runner.handle`; bind it before the HTTP
    # server or reconcile loop can enqueue anything.
    jobs.configure(runner.handle)

    proxy = None
    if runtime.AGENT.needs_auth_proxy:
        if not runtime.CLAUDE_OAUTH_TOKEN:
            log.error("CLAUDE_OAUTH_TOKEN missing from config.toml; auth proxy will return 401")
        proxy = ThreadingHTTPServer(("0.0.0.0", runtime.PROXY_PORT), ProxyHandler)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()

    server = ThreadingHTTPServer((runtime.BIND, runtime.PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=reconcile_loop, daemon=True).start()

    log.info(
        "listening on %s:%s | version=%s | board=%s | agent=%s | trigger=%s | max_concurrent=%s | timeout=%ss | repos=%s",
        runtime.BIND,
        runtime.PORT,
        VERSION,
        runtime.BOARD.name,
        runtime.AGENT.name,
        runtime.TRIGGER_LABEL,
        runtime.MAX_CONCURRENT,
        runtime.RUN_TIMEOUT,
        ",".join(sorted(workspace.discover_repos())) or "none",
    )

    runtime.SHUTDOWN_STATE["reason"] = "stop"
    runtime.SHUTDOWN_STATE["last_signal"] = 0.0

    def on_signal(signum, frame):
        now = time.time()
        if now - runtime.SHUTDOWN_STATE["last_signal"] < 1.5:
            return  # one Ctrl-C can arrive twice (terminal + uv forwarding it)
        runtime.SHUTDOWN_STATE["last_signal"] = now
        if not runtime.SHUTDOWN.is_set():
            runtime.SHUTDOWN.set()
            active = runtime.active_jobs()
            if active:
                log.info(
                    "shutting down: letting %s finish. Press Ctrl-C again to stop them now.",
                    describe_jobs(active),
                )
        else:
            runtime.FORCE.set()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    mtimes = snapshot_mtimes()
    while True:
        time.sleep(1)
        if runtime.FORCE.is_set():
            force_stop()
            break
        if runtime.SHUTDOWN.is_set():
            if not runtime.active_jobs():
                break
            continue

        current = snapshot_mtimes()
        if current == mtimes:
            continue
        changed = [p for p, t in current.items() if mtimes.get(p) != t]
        mtimes = current
        if not changed_sources_are_valid(changed):
            continue

        runtime.SHUTDOWN_STATE["reason"] = "reload"
        runtime.SHUTDOWN.set()
        active = runtime.active_jobs()
        log.info(
            "source changed (%s): reloading%s",
            ", ".join(p.name for p in changed),
            f" after {describe_jobs(active)} finish" if active else "",
        )

    server.shutdown()
    if proxy:
        proxy.shutdown()
    log.info("bridge stopped (%s)", runtime.SHUTDOWN_STATE["reason"])
    sys.exit(runtime.EXIT_RELOAD if runtime.SHUTDOWN_STATE["reason"] == "reload" else 0)


if __name__ == "__main__":
    main()
