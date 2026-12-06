"""Model catalog discovery and caching for the Belphegor Web UI."""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from typing import Any

DEFAULT_AGY_MODELS: list[dict[str, str]] = [
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
    {"id": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (XHigh)"},
    {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
    {"id": "gemini-4-neon-low", "label": "Gemini 4 Neon (Low)"},
    {"id": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon (Medium)"},
    {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
    {"id": "gemini-4-carbon-low", "label": "Gemini 4 Carbon (Low)"},
    {"id": "gemini-4-argon-medium", "label": "Gemini 4 Argon (Medium)"},
    {"id": "gemini-4-argon-high", "label": "Gemini 4 Argon (High)"},
    {"id": "gemini-4-argon-low", "label": "Gemini 4 Argon (Low)"},
    {"id": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen (High)"},
    {"id": "gemini-4-hydrogen-xhigh", "label": "Gemini 4 Hydrogen (XHigh)"},
    {"id": "gemini-4-hydrogen-medium", "label": "Gemini 4 Hydrogen (Medium)"},
    {"id": "gemini-4-hydrogen-low", "label": "Gemini 4 Hydrogen (Low)"},
    {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)"},
    {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
    {"id": "gemini-pro-orchestrator-argon", "label": "Orchestrator (Argon)"},
    {"id": "gemini-3.8-flash-high", "label": "Gemini 3.8 Flash (High)"},
    {"id": "gemini-3.8-flash-medium", "label": "Gemini 3.8 Flash (Medium)"},
    {"id": "gemini-3.8-flash-low", "label": "Gemini 3.8 Flash (Low)"},
    {"id": "claude-opus-5-5-low", "label": "Claude Opus 5.5 (Low)"},
    {"id": "claude-opus-5-5-medium", "label": "Claude Opus 5.5 (Medium)"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
    {"id": "claude-sonnet-5-5-low", "label": "Claude Sonnet 5.5 (Low)"},
    {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)"},
    {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)"},
    {"id": "gpt-oss-120b-medium", "label": "GPT-OSS 120B (Medium)"},
]
_agy_models_cache: tuple[float, list[dict[str, str]]] | None = None
_agy_models_lock = threading.Lock()
_agy_models_refreshing = False
_agy_models_retry_after = 0.0

MODEL_CATALOG_TTL = 3600.0
MODEL_CATALOG_TIMEOUT_DEFAULT = 10.0
MODEL_CATALOG_TIMEOUT_MIN = 1.0
MODEL_CATALOG_TIMEOUT_MAX = 60.0
# Don't retry a failing catalog on every request; wait out a short backoff.
MODEL_CATALOG_FAILURE_BACKOFF = 30.0


def _model_catalog_timeout(env: dict[str, str]) -> float:
    """Bounded synchronous catalog-refresh timeout (seconds)."""
    raw = env.get("BELPHEGOR_MODEL_CATALOG_TIMEOUT")
    try:
        value = float(raw) if raw not in (None, "") else MODEL_CATALOG_TIMEOUT_DEFAULT
    except (TypeError, ValueError):
        value = MODEL_CATALOG_TIMEOUT_DEFAULT
    return max(MODEL_CATALOG_TIMEOUT_MIN, min(MODEL_CATALOG_TIMEOUT_MAX, value))


def _parse_agy_models(stdout: str) -> list[dict[str, str]]:
    parsed: list[dict[str, str]] = []
    for raw in stdout.splitlines():
        line = re.sub(r"\r.*?\r", "", raw).strip()
        if not line or line.startswith("Fetching "):
            continue
        m = re.match(r"^([a-z0-9][a-z0-9._-]+)\s{2,}(.+)$", line)
        if m:
            parsed.append({"id": m.group(1).strip(), "label": m.group(2).strip()})
    return parsed


def _parse_opencode_models(stdout: str) -> list[dict[str, str]]:
    parsed: list[dict[str, str]] = []
    for raw in stdout.splitlines():
        line = re.sub(r"\r.*?\r", "", raw).strip()
        if not line or "/" not in line:
            continue
        parsed.append({"id": line, "label": line})
    return parsed


def _fetch_models_sync(
    bin_path: str,
    parser: Any,
    timeout: float,
) -> list[dict[str, str]] | None:
    """Run `<bin> models` synchronously; return the parsed catalog or None on failure."""
    try:
        proc = subprocess.run(
            [bin_path, "models"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            parsed = parser(proc.stdout)
            if parsed:
                return parsed
    except Exception:
        pass
    return None


def _refresh_agy_models_bg(agy_bin: str) -> None:
    global _agy_models_cache, _agy_models_refreshing
    try:
        parsed = _fetch_models_sync(agy_bin, _parse_agy_models, 30)
        if parsed:
            with _agy_models_lock:
                _agy_models_cache = (time.time(), parsed)
    finally:
        with _agy_models_lock:
            _agy_models_refreshing = False


def _start_agy_refresh_bg(agy_bin: str, reserved: bool = False) -> None:
    global _agy_models_refreshing
    with _agy_models_lock:
        if not reserved:
            if _agy_models_refreshing:
                return
        _agy_models_refreshing = True
    threading.Thread(target=_refresh_agy_models_bg, args=(agy_bin,), daemon=True).start()


def list_agy_models(env: dict[str, str]) -> list[dict[str, str]]:
    """Return available `agy models`, refreshing synchronously on a cold/stale cache."""
    global _agy_models_cache, _agy_models_refreshing, _agy_models_retry_after
    now = time.time()
    with _agy_models_lock:
        cache = _agy_models_cache
        if cache and (now - cache[0]) < MODEL_CATALOG_TTL:
            return list(cache[1])
        agy_bin = env.get("AGY_BIN") or shutil.which("agy")
        if not agy_bin or _agy_models_refreshing or now < _agy_models_retry_after:
            return list(cache[1]) if cache else list(DEFAULT_AGY_MODELS)
        _agy_models_refreshing = True

    parsed = _fetch_models_sync(agy_bin, _parse_agy_models, _model_catalog_timeout(env))
    if parsed:
        with _agy_models_lock:
            _agy_models_cache = (time.time(), parsed)
            _agy_models_refreshing = False
            _agy_models_retry_after = 0.0
        return list(parsed)

    # Refresh failed: keep the last-known-good catalog; only fall back to the
    # hardcoded defaults when nothing has ever loaded successfully.
    with _agy_models_lock:
        _agy_models_retry_after = time.time() + MODEL_CATALOG_FAILURE_BACKOFF
        cache = _agy_models_cache
        retry_bg = cache is None
        if not retry_bg:
            _agy_models_refreshing = False
    if retry_bg:
        # Keep the in-progress flag set so a concurrent request can't start a
        # second refresh before the background thread takes over.
        _start_agy_refresh_bg(agy_bin, reserved=True)
    return list(cache[1]) if cache else list(DEFAULT_AGY_MODELS)


DEFAULT_OPENCODE_MODELS: list[dict[str, str]] = [
    {"id": "opencode-go/deepseek-v4.1-flash", "label": "opencode-go/deepseek-v4.1-flash"},
    {"id": "opencode/deepseek-v4.1-flash", "label": "opencode/deepseek-v4.1-flash"},
]
_opencode_models_cache: tuple[float, list[dict[str, str]]] | None = None
_opencode_models_lock = threading.Lock()
_opencode_models_refreshing = False
_opencode_models_retry_after = 0.0


def _refresh_opencode_models_bg(opencode_bin: str) -> None:
    global _opencode_models_cache, _opencode_models_refreshing
    try:
        parsed = _fetch_models_sync(opencode_bin, _parse_opencode_models, 60)
        if parsed:
            with _opencode_models_lock:
                _opencode_models_cache = (time.time(), parsed)
    finally:
        with _opencode_models_lock:
            _opencode_models_refreshing = False


def _start_opencode_refresh_bg(opencode_bin: str, reserved: bool = False) -> None:
    global _opencode_models_refreshing
    with _opencode_models_lock:
        if not reserved:
            if _opencode_models_refreshing:
                return
        _opencode_models_refreshing = True
    threading.Thread(
        target=_refresh_opencode_models_bg, args=(opencode_bin,), daemon=True
    ).start()


def list_opencode_models(env: dict[str, str]) -> list[dict[str, str]]:
    """Return available `opencode models`, refreshing synchronously on a cold/stale cache."""
    global _opencode_models_cache, _opencode_models_refreshing, _opencode_models_retry_after
    now = time.time()
    with _opencode_models_lock:
        cache = _opencode_models_cache
        if cache and (now - cache[0]) < MODEL_CATALOG_TTL:
            return list(cache[1])
        opencode_bin = env.get("BELPHEGOR_OPENCODE_BIN") or shutil.which("opencode")
        if not opencode_bin or _opencode_models_refreshing or now < _opencode_models_retry_after:
            return list(cache[1]) if cache else list(DEFAULT_OPENCODE_MODELS)
        _opencode_models_refreshing = True

    parsed = _fetch_models_sync(
        opencode_bin, _parse_opencode_models, _model_catalog_timeout(env)
    )
    if parsed:
        with _opencode_models_lock:
            _opencode_models_cache = (time.time(), parsed)
            _opencode_models_refreshing = False
            _opencode_models_retry_after = 0.0
        return list(parsed)

    # Refresh failed: keep the last-known-good catalog; only fall back to the
    # hardcoded defaults when nothing has ever loaded successfully.
    with _opencode_models_lock:
        _opencode_models_retry_after = time.time() + MODEL_CATALOG_FAILURE_BACKOFF
        cache = _opencode_models_cache
        retry_bg = cache is None
        if not retry_bg:
            _opencode_models_refreshing = False
    if retry_bg:
        # Keep the in-progress flag set so a concurrent request can't start a
        # second refresh before the background thread takes over.
        _start_opencode_refresh_bg(opencode_bin, reserved=True)
    return list(cache[1]) if cache else list(DEFAULT_OPENCODE_MODELS)


def _catalog_info(
    cache: tuple[float, list[dict[str, str]]] | None,
    default: list[dict[str, str]],
    refreshing: bool,
    available: bool,
    now: float,
) -> dict[str, Any]:
    if not cache:
        source = "default"
        models = default
    else:
        # A cache newer than the TTL was served straight from the binary; an
        # older one is the last-known-good copy kept after a failed refresh.
        source = "binary" if (now - cache[0]) < MODEL_CATALOG_TTL else "cache"
        models = cache[1]
    return {
        "source": source,
        "refreshing": bool(refreshing),
        "available": bool(available),
        "fetched_at": int(cache[0]) if cache else None,
        "count": len(models),
    }


def model_catalog_info(env: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Describe catalog provenance without triggering a refresh."""
    now = time.time()
    agy_available = bool(env.get("AGY_BIN") or shutil.which("agy"))
    opencode_available = bool(env.get("BELPHEGOR_OPENCODE_BIN") or shutil.which("opencode"))
    with _agy_models_lock:
        agy_cache = _agy_models_cache
        agy_refreshing = _agy_models_refreshing
    with _opencode_models_lock:
        opencode_cache = _opencode_models_cache
        opencode_refreshing = _opencode_models_refreshing
    return {
        "opencode": _catalog_info(
            opencode_cache,
            DEFAULT_OPENCODE_MODELS,
            opencode_refreshing,
            opencode_available,
            now,
        ),
        "agy": _catalog_info(
            agy_cache, DEFAULT_AGY_MODELS, agy_refreshing, agy_available, now
        ),
    }
