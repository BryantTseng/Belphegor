"""Built-in Web Management UI and JSON API for kb-agent."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Iterable

from providers import (
    _count_pricing_models,
    _load_openrouter_pricing,
    _lookup_model_rates,
    _pricing_cache_path,
    _pricing_cache_ttl,
    parse_model_list,
)

# Back-compat: the single-page dashboard moved to the ``console`` package.
from console import DASHBOARD_HTML  # noqa: E402,F401
from settings_schema import (  # noqa: E402
    EDITABLE_SETTINGS_KEYS,
    RESTART_REQUIRED_KEYS,
    SECRET_SETTINGS,
    SETTINGS,
    SETTINGS_BY_KEY,
    Setting,
)

_ALLOWED_ACCESS_TOOLS = {"gh", "azure", "aws", "aws-elevated"}
_ECC_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def _strip_quotes(val: str) -> str:
    s = val.strip()
    if s.startswith('"'):
        # Find the closing quote, honoring backslash escapes, then ignore any
        # trailing whitespace/comment after it.
        i = 1
        while i < len(s):
            if s[i] == "\\":
                i += 2
                continue
            if s[i] == '"':
                inner = s[1:i]
                # _format_env_value escapes backslashes and double quotes.
                return re.sub(r'\\(["\\])', r"\1", inner)
            i += 1
    elif s.startswith("'"):
        end = s.find("'", 1)
        if end != -1:
            return s[1:end]
    # Unquoted values may be followed by an inline comment: KEY=value   # note
    return re.split(r"\s+#", s, maxsplit=1)[0].strip()


def _format_env_value(val: str) -> str:
    s = val.strip()
    if any(ch in s for ch in (" ", "#", '"', "'")):
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return s


def _read_env_file_values(env_path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from env_path; later entries win."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return values
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _ENV_LINE_RE.match(line)
        if not m:
            continue
        values[m.group(1)] = _strip_quotes(m.group(2))
    return values


def read_editable_settings(env_path: Path, env: dict[str, str]) -> dict[str, str]:
    """Read only allowlisted non-secret settings from env_path (falling back to env)."""
    out = {k: str(env.get(k, "") or "").strip() for k in EDITABLE_SETTINGS_KEYS}
    for key, val in _read_env_file_values(env_path).items():
        if key in out:
            out[key] = val
    return out


def read_settings_values(env_path: Path, env: dict[str, str]) -> dict[str, str]:
    """Read every non-secret setting (editable + read-only) from env_path over env.

    Secret values are never included. ``KB_ENV_FILE`` and ``PLANKA_URL`` are
    special-cased because they are derived rather than literal env entries.
    """
    out = {
        s.key: str(env.get(s.key, "") or "").strip()
        for s in SETTINGS
        if not s.secret
    }
    for key, val in _read_env_file_values(env_path).items():
        if key in out:
            out[key] = val
    out["KB_ENV_FILE"] = str(env_path)
    planka_url = out.get("PLANKA_URL", "").strip()
    if not planka_url:
        base_url = (
            out.get("KB_PUBLIC_URL", "").strip()
            or out.get("KB_APPROVAL_BASE", "").strip()
        ).rstrip("/")
        planka_url = f"{base_url}/board" if base_url else ""
    out["PLANKA_URL"] = planka_url
    return out


def secret_status(env_path: Path, env: dict[str, str]) -> dict[str, bool]:
    """Return {secret_key: is_set}; secret values are never returned."""
    values = {
        s.key: str(env.get(s.key, "") or "").strip() for s in SECRET_SETTINGS
    }
    for key, val in _read_env_file_values(env_path).items():
        if key in values:
            values[key] = val
    return {key: bool(val.strip()) for key, val in values.items()}


def get_settings_meta(env_path: Path, env: dict[str, str]) -> dict[str, Any]:
    """Return the console settings payload: values, secret status, and restart keys."""
    return {
        "env_path": str(env_path),
        "values": read_settings_values(env_path, env),
        "secrets": secret_status(env_path, env),
        "restart_keys": sorted(RESTART_REQUIRED_KEYS),
    }


def _validate_setting_value(setting: Setting, sval: str) -> str:
    """Validate/normalize one already-trimmed single-line value by schema kind."""
    key, kind = setting.key, setting.kind

    # Safe empty handling: clearing a text/path/url field with a non-empty
    # schema default restores that default instead of persisting "".
    if kind in ("text", "path", "url") and not sval and setting.default:
        return setting.default

    if key == "KB_ECC_VERSION":
        if not _ECC_VERSION_RE.match(sval):
            raise ValueError(
                "KB_ECC_VERSION must start with a letter/digit and contain only "
                "letters, digits, dots, underscores, or dashes"
            )
        return sval
    if key == "KB_ECC_SHA256":
        if sval and not _SHA256_RE.match(sval):
            raise ValueError("KB_ECC_SHA256 must be empty or 64 hexadecimal characters")
        return sval

    if kind == "select":
        lowered = sval.lower()
        if lowered not in setting.choices:
            shown = [c for c in setting.choices if c]
            suffix = " (or empty)" if "" in setting.choices else ""
            raise ValueError(f"{key} must be one of {shown}{suffix}")
        return lowered

    if kind == "bool":
        lowered = sval.lower()
        if lowered in ("1", "true", "yes", "on"):
            return "1"
        if lowered in ("", "0", "false", "no", "off"):
            return "0"
        raise ValueError(
            f"{key} must be a boolean (1/0, true/false, yes/no, on/off)"
        )

    if kind in ("int", "float"):
        if not sval:
            if setting.default == "":
                return ""
            raise ValueError(f"{key} is required")
        try:
            number = int(sval) if kind == "int" else float(sval)
        except ValueError as e:
            noun = "an integer" if kind == "int" else "a number"
            raise ValueError(f"{key} must be {noun}") from e
        if kind == "float" and not math.isfinite(number):
            raise ValueError(f"{key} must be a finite number")
        if setting.minimum is not None and number < setting.minimum:
            raise ValueError(
                f"{key} must be at least {setting.minimum:g}"
            )
        if setting.maximum is not None and number > setting.maximum:
            raise ValueError(
                f"{key} must be at most {setting.maximum:g}"
            )
        if kind == "float":
            if float(number).is_integer():
                return str(int(number))
            return str(number)
        return str(number)

    if kind == "url":
        if key == "KB_PRICING_URL" and sval.lower() in ("off", "none", "disabled"):
            return "off"
        if not sval:
            return ""
        parsed = urllib.parse.urlsplit(sval)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"{key} must be an http:// or https:// URL")
        return sval

    if kind == "path":
        if "\x00" in sval:
            raise ValueError(f"{key} must not contain null bytes")
        return sval

    if kind == "list":
        if key == "KB_TOOLS":
            items = [item.strip().lower() for item in sval.split(",") if item.strip()]
            invalid = [item for item in items if item not in _ALLOWED_ACCESS_TOOLS]
            if invalid:
                raise ValueError(
                    f"KB_TOOLS may only contain {sorted(_ALLOWED_ACCESS_TOOLS)}"
                )
            return ",".join(items)
        if key == "KB_REPOS":
            entries = [entry.strip() for entry in sval.split(",") if entry.strip()]
            for entry in entries:
                if "=" not in entry:
                    raise ValueError("KB_REPOS entries must be name=path")
                name, path = entry.split("=", 1)
                if not name.strip() or not path.strip():
                    raise ValueError("KB_REPOS entries must be name=path")
            return ",".join(entries)
        return sval

    if kind == "json":
        if not sval:
            return ""
        try:
            parsed = json.loads(sval)
        except ValueError as e:
            raise ValueError(f"{key} must be valid JSON") from e
        if key == "KB_MODEL_PRICING":
            if not isinstance(parsed, dict):
                raise ValueError("KB_MODEL_PRICING must be a JSON object")
            for model, rates in parsed.items():
                if not isinstance(model, str) or not isinstance(rates, list):
                    raise ValueError(
                        "KB_MODEL_PRICING values must be lists of 2-4 numbers"
                    )
                if not 2 <= len(rates) <= 4:
                    raise ValueError(
                        "KB_MODEL_PRICING values must be lists of 2-4 numbers"
                    )
                for rate in rates:
                    if isinstance(rate, bool) or not isinstance(rate, (int, float)):
                        raise ValueError(
                            "KB_MODEL_PRICING values must be lists of 2-4 numbers"
                        )
        return sval

    if kind == "model":
        if not sval:
            # Optional single-model fields (empty schema default) may be unset.
            if setting.default == "":
                return ""
            raise ValueError(f"{key} must be a single non-empty model id")
        if "," in sval:
            raise ValueError(f"{key} accepts a single model id, not a list")
        return sval

    if kind == "models":
        return sval

    # text and any unknown kind: single-line text is always acceptable.
    return sval


def validate_settings_updates(raw: dict[str, Any]) -> dict[str, str]:
    """Validate and normalize incoming settings updates."""
    updates: dict[str, str] = {}
    for key, val in raw.items():
        setting = SETTINGS_BY_KEY.get(key)
        if setting is None or setting.secret or setting.read_only:
            raise ValueError(f"Setting {key!r} is not editable via UI")
        sval = str(val if val is not None else "").strip()
        if "\n" in sval or "\r" in sval:
            raise ValueError(f"Setting {key!r} must be single-line")
        updates[key] = _validate_setting_value(setting, sval)
    return updates


def update_env_file(env_path: Path, raw_updates: dict[str, Any]) -> dict[str, str]:
    """Update allowlisted keys in env_path while preserving comments, order, and secrets."""
    updates = validate_settings_updates(raw_updates)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()

    seen: set[str] = set()
    new_lines: list[str] = []
    for line in existing_lines:
        m = _ENV_LINE_RE.match(line)
        if m and m.group(1) in updates:
            key = m.group(1)
            seen.add(key)
            new_lines.append(f"{key}={_format_env_value(updates[key])}")
        else:
            new_lines.append(line)

    for key in EDITABLE_SETTINGS_KEYS:
        if key in updates and key not in seen:
            new_lines.append(f"{key}={_format_env_value(updates[key])}")

    content = "\n".join(new_lines) + ("\n" if new_lines else "")
    tmp_path = env_path.with_suffix(".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp_path, env_path)
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass
    return updates


def get_pricing_overview(env: dict[str, str], settings: dict[str, str]) -> dict[str, Any]:
    """Return cached OpenRouter pricing info and per-1M rates for configured models."""
    table = _load_openrouter_pricing(env)
    cache_file = _pricing_cache_path(env)
    cache_age_sec: int | None = None
    cache_fetched_at: int | None = None
    if cache_file.is_file():
        fetched_at: float | None = None
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            raw_fetched_at = float(cached.get("fetched_at") or 0.0)
            if raw_fetched_at > 0:
                fetched_at = raw_fetched_at
        except (OSError, ValueError, TypeError):
            fetched_at = None
        if fetched_at is None:
            try:
                fetched_at = cache_file.stat().st_mtime
            except OSError:
                fetched_at = None
        if fetched_at is not None:
            cache_fetched_at = int(fetched_at)
            cache_age_sec = max(0, int(time.time() - fetched_at))

    ttl = _pricing_cache_ttl(env)
    cache_stale = cache_age_sec is not None and cache_age_sec >= ttl

    model_fields = (
        "KB_OPENCODE_MODEL",
        "KB_WORKER_MODEL",
        "KB_REVIEWER_MODEL",
        "KB_ORCHESTRATOR_MODEL",
        "KB_AUDITOR_MODEL",
        "KB_AGY_MODEL",
        "KB_CLAUDE_MODEL",
    )
    configured: dict[str, list[dict[str, Any]]] = {}
    for field in model_fields:
        items: list[dict[str, Any]] = []
        for model_name in parse_model_list(settings.get(field)):
            rates = _lookup_model_rates(model_name, table)
            items.append(
                {
                    "model": model_name,
                    "input_per_m": round(rates[0] * 1_000_000, 4) if rates else None,
                    "output_per_m": round(rates[1] * 1_000_000, 4) if rates else None,
                    "cache_read_per_m": round(rates[2] * 1_000_000, 4) if rates else None,
                }
            )
        configured[field] = items

    return {
        "cached_models_count": _count_pricing_models(table),
        "cache_age_sec": cache_age_sec,
        "cache_fetched_at": cache_fetched_at,
        "cache_stale": cache_stale,
        "configured": configured,
    }


def list_pricing_models(env: dict[str, str], query: str = "", limit: int = 2000) -> list[dict[str, Any]]:
    """Return searchable OpenRouter models with per-1M USD rates."""
    table = _load_openrouter_pricing(env)
    q = query.strip().lower()
    out: list[dict[str, Any]] = []
    for model_id in sorted(table):
        if "/" not in model_id:
            continue
        if q and q not in model_id:
            continue
        r = table[model_id]
        out.append(
            {
                "id": model_id,
                "openrouter_id": f"openrouter/{model_id}",
                "input_per_m": round(r[0] * 1_000_000, 4),
                "output_per_m": round(r[1] * 1_000_000, 4),
            }
        )
        if len(out) >= limit:
            break
    return out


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
    raw = env.get("KB_MODEL_CATALOG_TIMEOUT")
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
        opencode_bin = env.get("KB_OPENCODE_BIN") or shutil.which("opencode")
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
    opencode_available = bool(env.get("KB_OPENCODE_BIN") or shutil.which("opencode"))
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


def list_recent_logs(logs_dir: Path, limit: int = 30) -> list[dict[str, Any]]:
    """List recent session JSONL logs sorted newest-first."""
    if not logs_dir.is_dir():
        return []
    entries: list[tuple[float, Path]] = []
    try:
        for p in logs_dir.iterdir():
            if p.is_file() and p.suffix == ".jsonl":
                try:
                    entries.append((p.stat().st_mtime, p))
                except OSError:
                    continue
    except OSError:
        return []
    entries.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, Any]] = []
    for mtime, p in entries[:limit]:
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        out.append(
            {
                "session_id": p.stem,
                "size_bytes": size,
                "mtime": int(mtime),
            }
        )
    return out


_TASK_DIR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")


def _dir_size_bytes(path: Path) -> int:
    """Sum of file sizes under `path`, skipping symlinks/follow-links; never raises."""
    total = 0

    def _on_error(_exc: OSError) -> None:
        return

    try:
        for dirpath, dirnames, filenames in os.walk(path, onerror=_on_error, followlinks=False):
            # Never descend into symlinked directories (guard against cycles).
            dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
            for fname in filenames:
                fp = Path(dirpath) / fname
                if fp.is_symlink():
                    continue
                try:
                    total += fp.stat().st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def list_task_dirs(tasks_root: Path) -> dict[str, Any]:
    """Return the tasks root path (str), existence, total size, and per-child-dir sizes/mtimes."""
    root = tasks_root.expanduser()
    try:
        root_display = str(root.resolve())
    except OSError:
        root_display = str(root)
    result: dict[str, Any] = {
        "root": root_display,
        "exists": False,
        "total_bytes": 0,
        "count": 0,
        "dirs": [],
    }
    if not root.is_dir():
        return result
    result["exists"] = True
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return result

    dirs: list[dict[str, Any]] = []
    total = 0
    for child in children:
        try:
            if child.is_symlink():
                continue
            if child.is_dir():
                size = _dir_size_bytes(child)
                try:
                    mtime = int(child.stat().st_mtime)
                except OSError:
                    mtime = 0
                dirs.append({"name": child.name, "size_bytes": size, "mtime": mtime})
                total += size
            elif child.is_file():
                try:
                    total += child.stat().st_size
                except OSError:
                    pass
        except OSError:
            continue

    result["dirs"] = dirs
    result["count"] = len(dirs)
    result["total_bytes"] = total
    return result


def _git_worktree_mainrepo(target: Path) -> Path | None:
    """Return the main repo root for a git-worktree dir, or None; never raises.

    A linked worktree stores ``gitdir: <mainrepo>/.git/worktrees/<name>`` in its
    ``.git`` file, so the main repo is three parents above ``gitdir``.
    """
    try:
        git_file = target / ".git"
        if not git_file.is_file():
            return None
        content = git_file.read_text(encoding="utf-8", errors="replace").strip()
        if not content.startswith("gitdir:"):
            return None
        gitdir = Path(content.split(":", 1)[1].strip())
        if not gitdir.is_absolute():
            gitdir = (target / gitdir).resolve()
        if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
            return None
        return gitdir.parent.parent.parent
    except Exception:
        return None


def _prune_git_worktree(mainrepo: Path) -> None:
    """Best-effort `git worktree prune` for a main repo; never raises.

    Must run AFTER the worktree directory has been removed so prune can drop the
    now-dangling registration.
    """
    try:
        subprocess.run(
            ["git", "-C", str(mainrepo), "worktree", "prune"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except Exception:
        pass


def _remove_child_dir(root: Path, name: str) -> dict[str, Any]:
    """Delete an already-validated immediate child dir; capture mainrepo, rmtree, then prune."""
    target = (root / name).resolve()
    freed = _dir_size_bytes(target)
    mainrepo = _git_worktree_mainrepo(target)
    shutil.rmtree(target)
    if mainrepo is not None:
        _prune_git_worktree(mainrepo)
    return {"deleted": name, "path": str(target), "freed_bytes": freed}


def delete_task_dir(tasks_root: Path, name: str) -> dict[str, Any]:
    """Delete a single immediate child directory under the tasks root, with traversal guards."""
    raw = (name or "").strip()
    if not raw or raw in (".", "..") or not _TASK_DIR_NAME_RE.match(raw):
        raise ValueError("Invalid task directory name")
    root = tasks_root.expanduser().resolve()
    target = (root / raw).resolve()
    if target.parent != root:
        raise ValueError("Invalid task directory path")
    if not target.is_dir():
        raise FileNotFoundError(f"Task directory not found: {raw}")
    return _remove_child_dir(root, raw)


def delete_all_task_dirs(tasks_root: Path) -> dict[str, Any]:
    """Delete every immediate subdirectory under the tasks root (never the root itself)."""
    root = tasks_root.expanduser()
    try:
        root = root.resolve()
    except OSError:
        pass
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    freed = 0
    if not root.is_dir():
        return {"deleted": deleted, "freed_bytes": 0, "failed": failed}
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as e:
        return {"deleted": deleted, "freed_bytes": 0, "failed": [{"name": str(root), "error": str(e)}]}
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir():
                continue
        except OSError:
            continue
        try:
            res = _remove_child_dir(root, child.name)
            deleted.append(str(res["deleted"]))
            freed += int(res.get("freed_bytes") or 0)
        except Exception as e:
            failed.append({"name": child.name, "error": str(e)})
    return {"deleted": deleted, "freed_bytes": freed, "failed": failed}


def task_dir_conflicts_active(name: str, active_task_ids: Iterable[str]) -> bool:
    """True if `name` belongs to an in-flight task (`task-<id>` word-boundary match)."""
    n = str(name or "")
    for tid in active_task_ids:
        t = str(tid or "").strip()
        if not t:
            continue
        if re.search(rf"(?:^|-)task-{re.escape(t)}(?:-|$)", n):
            return True
    return False


def read_log_tail(logs_dir: Path, session_id: str, tail: int = 200) -> dict[str, Any]:
    """Safely read the last `tail` lines of a session log."""
    sid = (session_id or "").strip()
    if not sid or not _SAFE_SESSION_RE.match(sid):
        raise ValueError("Invalid session_id")
    path = (logs_dir / f"{sid}.jsonl").resolve()
    root = logs_dir.resolve()
    if root not in path.parents:
        raise ValueError("Invalid log path")
    if not path.is_file():
        raise FileNotFoundError(f"Log not found: {sid}")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    capped = max(1, min(1000, tail))
    return {
        "session_id": sid,
        "total_lines": total,
        "lines": lines[-capped:],
    }
