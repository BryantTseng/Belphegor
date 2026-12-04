"""Settings read/validate/write helpers for the kb-agent Web UI."""

from __future__ import annotations

import json
import math
import re
import urllib.parse
from pathlib import Path
from typing import Any

import config as config_mod
from config import ConfigError
from version import VERSION as APP_VERSION
from settings_schema import (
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


def _read_config_values(config_path: Path) -> dict[str, str]:
    """Read the flat KEY=value view of config.toml; missing files yield {}."""
    try:
        return config_mod.read_config_values(Path(config_path))
    except (OSError, ValueError, ConfigError):
        return {}


def read_editable_settings(config_path: Path, env: dict[str, str]) -> dict[str, str]:
    """Read only allowlisted non-secret settings from config.toml (falling back to env)."""
    out = {k: str(env.get(k, "") or "").strip() for k in EDITABLE_SETTINGS_KEYS}
    for key, val in _read_config_values(config_path).items():
        if key in out:
            out[key] = val
    return out


def read_settings_values(config_path: Path, env: dict[str, str]) -> dict[str, str]:
    """Read every non-secret setting (editable + read-only) from config.toml over env.

    Secret values are never included. ``KB_CONFIG_FILE``, ``KB_ENV_FILE``, and
    ``PLANKA_URL`` are special-cased because they are derived rather than literal
    config entries.
    """
    out = {
        s.key: str(env.get(s.key, "") or "").strip()
        for s in SETTINGS
        if not s.secret
    }
    for key, val in _read_config_values(config_path).items():
        if key in out:
            out[key] = val
    out["KB_CONFIG_FILE"] = str(config_path)
    out["KB_VERSION"] = APP_VERSION
    out["KB_ENV_FILE"] = str(config_mod.legacy_env_path())
    planka_url = out.get("PLANKA_URL", "").strip()
    if not planka_url:
        base_url = (
            out.get("KB_PUBLIC_URL", "").strip()
            or out.get("KB_APPROVAL_BASE", "").strip()
        ).rstrip("/")
        planka_url = f"{base_url}/board" if base_url else ""
    out["PLANKA_URL"] = planka_url
    return out


def secret_status(config_path: Path, env: dict[str, str]) -> dict[str, bool]:
    """Return {secret_key: is_set}; secret values are never returned."""
    values = {
        s.key: str(env.get(s.key, "") or "").strip() for s in SECRET_SETTINGS
    }
    for key, val in _read_config_values(config_path).items():
        if key in values:
            values[key] = val
    return {key: bool(val.strip()) for key, val in values.items()}


def get_settings_meta(config_path: Path, env: dict[str, str]) -> dict[str, Any]:
    """Return the console settings payload: values, secret status, and restart keys."""
    return {
        "env_path": str(config_mod.legacy_env_path()),
        "config_path": str(config_path),
        "values": read_settings_values(config_path, env),
        "secrets": secret_status(config_path, env),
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


def update_config_file(config_path: Path, raw_updates: dict[str, Any]) -> dict[str, str]:
    """Validate and persist editable settings into config.toml.

    Secrets and read-only values are rejected by ``validate_settings_updates``;
    ``config.update_config`` rewrites the sectioned TOML atomically (0600).
    """
    updates = validate_settings_updates(raw_updates)
    config_mod.update_config(Path(config_path), updates)
    return updates


# Back-compat for callers that still use the old name.
update_env_file = update_config_file
