"""TOML configuration for Belphegor (Python 3.11+, stdlib only).

The bridge reads ``~/.config/belphegor/config.toml`` when it exists. The file is
private (``0600`` inside a ``0700`` directory) and holds every setting the old
env file used to hold, including a dedicated ``[secrets]`` table. Process
environment values still fill gaps so tests and one-off overrides keep working,
but the TOML file is authoritative.

Installs that predate the rename keep working: when the new path is absent the
legacy ``~/.config/kb-agent/config.toml`` (and its ``env`` sibling) is used
instead. ``BELPHEGOR_CONFIG_FILE`` / ``BELPHEGOR_ENV_FILE`` still win over both.

``BELPHEGOR_*`` environment keys are canonical; legacy ``KB_*`` keys keep
working as an input fallback (see :func:`load_config_env`).

This module deliberately has no third-party dependencies: :mod:`tomllib` is used
for reading and a small hand-written writer emits stable, readable TOML.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any, Mapping

from settings_schema import (
    SETTINGS,
    SETTINGS_BY_KEY,
    SETTINGS_BY_TOML,
    Setting,
    decode_setting_value,
    encode_setting_value,
    toml_key_for,
    toml_section_for,
)

CONFIG_VERSION = 1
DEFAULT_CONFIG_PATH = Path("~/.config/belphegor/config.toml")
DEFAULT_ENV_PATH = Path("~/.config/belphegor/env")
# Pre-rename installs: read these only when the new default is absent.
LEGACY_CONFIG_PATH = Path("~/.config/kb-agent/config.toml")
LEGACY_ENV_PATH = Path("~/.config/kb-agent/env")

# Sections are always emitted in this order so diffs stay small.
SECTION_ORDER: tuple[str, ...] = (
    "runtime",
    "models",
    "board",
    "tools",
    "paths",
    "containers",
    "skills",
    "pricing",
    "secrets",
    "extra",
)

_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class ConfigError(Exception):
    """Raised when a configuration file cannot be read or validated."""


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def _source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


CANONICAL_ENV_PREFIX = "BELPHEGOR_"
_LEGACY_ENV_PREFIXES: tuple[str, ...] = ("KB_", "BRIDGE_")


def canonical_env_key(key: str) -> str:
    """Return the canonical ``BELPHEGOR_*`` form of a legacy env key.

    ``BELPHEGOR_*`` keys pass through unchanged; ``KB_*`` and ``BRIDGE_*``
    prefixes are rewritten to ``BELPHEGOR_*``. Any other key is returned as-is.
    """
    if key.startswith(CANONICAL_ENV_PREFIX):
        return key
    for prefix in _LEGACY_ENV_PREFIXES:
        if key.startswith(prefix):
            return CANONICAL_ENV_PREFIX + key[len(prefix):]
    return key


def _alias_legacy_env(values: Mapping[str, str]) -> dict[str, str]:
    """Alias every legacy ``KB_*`` key to ``BELPHEGOR_*`` (new keys win)."""
    result = dict(values)
    for key, value in values.items():
        canonical = canonical_env_key(key)
        if key.startswith("KB_") and canonical != key:
            result.setdefault(canonical, value)
    return result


def _resolve_existing(primary: Path, legacy: Path) -> Path:
    """Prefer ``primary`` when it exists, else ``legacy`` when it exists, else ``primary``."""
    primary_path = Path(os.path.expanduser(str(primary)))
    legacy_path = Path(os.path.expanduser(str(legacy)))
    if primary_path.is_file():
        return primary_path
    if legacy_path.is_file():
        return legacy_path
    return primary_path


def config_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the active TOML path.

    Resolution order: ``BELPHEGOR_CONFIG_FILE`` (or legacy ``KB_CONFIG_FILE``)
    override -> ``~/.config/belphegor/config.toml`` if it exists -> legacy
    ``~/.config/kb-agent/config.toml`` if it exists -> the new default path.
    """
    source = _source(env)
    raw = str(source.get("BELPHEGOR_CONFIG_FILE", "") or "").strip()
    if not raw:
        raw = str(source.get("KB_CONFIG_FILE", "") or "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    return _resolve_existing(DEFAULT_CONFIG_PATH, LEGACY_CONFIG_PATH)


def legacy_env_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the legacy env-file path (``KEY=VALUE`` fallback for TOML).

    Resolution order: ``BELPHEGOR_ENV_FILE`` (or legacy ``KB_ENV_FILE``)
    override -> ``~/.config/belphegor/env`` if it exists -> legacy
    ``~/.config/kb-agent/env`` if it exists -> the new default path.
    """
    source = _source(env)
    raw = str(source.get("BELPHEGOR_ENV_FILE", "") or "").strip()
    if not raw:
        raw = str(source.get("KB_ENV_FILE", "") or "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    return _resolve_existing(DEFAULT_ENV_PATH, LEGACY_ENV_PATH)


# ---------------------------------------------------------------------------
# Legacy env parser (single consolidated implementation)
# ---------------------------------------------------------------------------


def _strip_env_value(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    if text.startswith('"'):
        out: list[str] = []
        index = 1
        while index < len(text):
            char = text[index]
            if char == "\\" and index + 1 < len(text):
                nxt = text[index + 1]
                if nxt in ('"', "\\"):
                    out.append(nxt)
                    index += 2
                    continue
                out.append(char)
                index += 1
                continue
            if char == '"':
                return "".join(out)
            out.append(char)
            index += 1
        return "".join(out)
    if text.startswith("'"):
        end = text.find("'", 1)
        return text[1:end] if end != -1 else text[1:]
    # Unquoted values may be followed by an inline comment: KEY=value  # note
    return re.split(r"\s+#", text, maxsplit=1)[0].strip()


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a legacy ``KEY=VALUE`` env file; later entries win.

    Handles an optional leading ``export``, single- and double-quoted values,
    inline `` # comment`` on unquoted values, CRLF line endings, and UTF-8
    replacement for unreadable bytes. A missing file yields ``{}``.
    """
    env_path = Path(path)
    if not env_path.is_file():
        return {}
    try:
        text = env_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_LINE_RE.match(line)
        if not match:
            continue
        values[match.group(1)] = _strip_env_value(match.group(2))
    return values


# ---------------------------------------------------------------------------
# TOML reading / flattening
# ---------------------------------------------------------------------------


def load_config_file(path: Path) -> dict[str, object]:
    """Load a TOML config file, returning ``{}`` when it does not exist."""
    config_file = Path(path)
    if not config_file.is_file():
        return {}
    try:
        with config_file.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_file}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"could not read {config_file}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"invalid TOML in {config_file}: expected a table")
    return data


def _extra_value(value: object) -> str:
    return str(value)


def flatten_config(data: dict) -> dict[str, str]:
    """Map a parsed TOML config back to flat env-style keys."""
    flat: dict[str, str] = {}
    for section, table in data.items():
        if section == "config_version" or not isinstance(table, dict):
            continue
        if section == "extra":
            for key, value in table.items():
                flat[str(key)] = _extra_value(value)
            continue
        for key, value in table.items():
            setting = SETTINGS_BY_TOML.get((str(section), str(key)))
            if setting is None:
                continue
            try:
                flat[setting.key] = decode_setting_value(setting, value)
            except (TypeError, ValueError):
                raise ConfigError(
                    f"invalid value for [{section}] {key} in config"
                ) from None
    if not flat.get("PLANKA_URL", "").strip():
        public_url = (
            flat.get("BELPHEGOR_PUBLIC_URL", "").strip()
            or flat.get("KB_PUBLIC_URL", "").strip()
        )
        if public_url:
            flat["PLANKA_URL"] = public_url.rstrip("/") + "/board"
    return flat


def read_config_values(path: Path | None = None) -> dict[str, str]:
    """Return flat values from just the TOML file (no ``os.environ`` merge)."""
    config_file = Path(path) if path is not None else config_path()
    return flatten_config(load_config_file(config_file))


def load_config_env(
    env: Mapping[str, str] | None = None,
    path: Path | None = None,
) -> dict[str, str]:
    """Return the effective configuration as a flat env-style mapping.

    * When ``config.toml`` exists it is authoritative; process env only fills
      keys the file does not define.
    * Otherwise the legacy env file is read first and process env overlays it,
      preserving the pre-TOML behavior (and test injection).
    * Legacy ``KB_*`` process keys are aliased to ``BELPHEGOR_*`` before the
      TOML flat map is merged; an explicitly set ``BELPHEGOR_*`` key always wins.

    ``BELPHEGOR_CONFIG_FILE`` and ``BELPHEGOR_ENV_FILE`` are always included and
    reflect the paths actually resolved (override, new default, or legacy
    fallback). A missing config is not an error; malformed TOML raises
    :class:`ConfigError`.
    """
    source = _alias_legacy_env(_source(env))
    config_file = Path(path) if path is not None else config_path(source)
    env_file = legacy_env_path(source)

    if config_file.is_file():
        result = source
        result.update(flatten_config(load_config_file(config_file)))
    else:
        result = _alias_legacy_env(load_env_file(env_file))
        result.update(source)

    if not result.get("PLANKA_URL", "").strip():
        public_url = (
            result.get("BELPHEGOR_PUBLIC_URL", "").strip()
            or result.get("KB_PUBLIC_URL", "").strip()
        )
        if public_url:
            result["PLANKA_URL"] = public_url.rstrip("/") + "/board"
    result["BELPHEGOR_CONFIG_FILE"] = str(config_file)
    result["BELPHEGOR_ENV_FILE"] = str(env_file)
    return result


# ---------------------------------------------------------------------------
# TOML writing
# ---------------------------------------------------------------------------


def _toml_string(value: object) -> str:
    text = str(value)
    out: list[str] = ['"']
    for char in text:
        if char == "\\":
            out.append("\\\\")
        elif char == '"':
            out.append('\\"')
        elif char == "\b":
            out.append("\\b")
        elif char == "\t":
            out.append("\\t")
        elif char == "\n":
            out.append("\\n")
        elif char == "\f":
            out.append("\\f")
        elif char == "\r":
            out.append("\\r")
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append(f"\\u{ord(char):04X}")
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def _toml_key(key: str) -> str:
    return key if _BARE_KEY_RE.match(key) else _toml_string(key)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_string(item) for item in value) + "]"
    if isinstance(value, dict):
        raise ValueError("nested TOML tables are not supported")
    return _toml_string(value)


def _comment_text(text: str) -> str:
    return " ".join(str(text).split())


def _ordered_items(section: str, table: dict) -> list[tuple[str, object]]:
    items: list[tuple[str, object]] = []
    seen: set[str] = set()
    if section != "extra":
        for setting in SETTINGS:
            if toml_section_for(setting.key) != section:
                continue
            key = toml_key_for(setting.key)
            if key is None or key not in table:
                continue
            items.append((key, table[key]))
            seen.add(key)
    for key, value in table.items():
        if key not in seen:
            items.append((key, value))
    return items


def render_config(data: dict) -> str:
    """Render a parsed config mapping as deterministic, readable TOML."""
    version = int(data.get("config_version", CONFIG_VERSION))
    lines: list[str] = [f"config_version = {version}", ""]
    for section in SECTION_ORDER:
        table = data.get(section)
        if not isinstance(table, dict) or not table:
            continue
        lines.append(f"[{section}]")
        for key, value in _ordered_items(section, table):
            setting = SETTINGS_BY_TOML.get((section, str(key)))
            if setting is not None and setting.help:
                lines.append("# " + _comment_text(setting.help))
            lines.append(f"{_toml_key(str(key))} = {_toml_value(value)}")
        lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"


def config_version_of(data: dict) -> int:
    """Return the integer config version (defaults to :data:`CONFIG_VERSION`)."""
    try:
        return int(data.get("config_version", CONFIG_VERSION))
    except (TypeError, ValueError):
        raise ConfigError("config_version must be an integer") from None


def _private_dir(path: Path) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass


def _resolved_target(path: Path) -> Path:
    target = Path(path).expanduser()
    if target.is_symlink():
        target = Path(os.path.realpath(target))
    return target


def write_config_atomic(path: Path, text: str) -> Path:
    """Atomically write ``text`` to ``path`` with mode 0600 and parent 0700."""
    target = _resolved_target(path)
    _private_dir(target)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def _backup_path(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak.{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak.{stamp}.{counter}")
        counter += 1
    return candidate


def backup_file(path: Path) -> Path:
    """Create a timestamped mode-0600 backup of ``path`` (follows symlinks)."""
    target = _resolved_target(path)
    data = target.read_bytes()
    backup = _backup_path(target)
    fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            backup.unlink()
        except OSError:
            pass
        raise
    return backup


# ---------------------------------------------------------------------------
# Updating an existing config without rewriting it
# ---------------------------------------------------------------------------


def _default_config_data() -> dict[str, object]:
    data: dict[str, object] = {"config_version": CONFIG_VERSION}
    for setting in SETTINGS:
        section = toml_section_for(setting.key)
        key = toml_key_for(setting.key)
        if section is None or key is None:
            continue
        try:
            native = encode_setting_value(setting, setting.default)
        except ValueError:
            native = setting.default
        data.setdefault(section, {})[key] = native
    return data


def _seed_from_legacy_env(data: dict[str, object], env_path: Path) -> None:
    """Merge a legacy env file into freshly created TOML config data.

    Legacy ``KB_*`` keys are aliased to ``BELPHEGOR_*``; a canonical key always
    wins over its legacy alias regardless of the order the two appear in.
    """
    if not env_path.is_file():
        return
    values = load_env_file(env_path)
    # Process legacy aliases first, then canonical keys, so canonical wins even
    # when the legacy line comes later in the file.
    ordered: dict[str, str] = {
        key: value
        for key, value in values.items()
        if canonical_env_key(key) != key
    }
    ordered.update(
        (key, value)
        for key, value in values.items()
        if canonical_env_key(key) == key
    )
    for raw_key, raw in ordered.items():
        key = canonical_env_key(raw_key)
        setting = SETTINGS_BY_KEY.get(key)
        if setting is None:
            data.setdefault("extra", {})[raw_key] = raw
            continue
        section = toml_section_for(key)
        toml_key = toml_key_for(key)
        if section is None or toml_key is None:
            continue
        try:
            native = encode_setting_value(setting, raw)
        except ValueError:
            continue
        data.setdefault(section, {})[toml_key] = native


def _validate_update(
    key: str,
    raw: object,
    allow_secret: bool = False,
) -> tuple[Setting, object]:
    setting = SETTINGS_BY_KEY.get(key)
    if setting is None:
        raise ValueError(f"unknown setting {key!r}")
    if setting.group == "derived" and toml_section_for(key) is None:
        raise ValueError(f"setting {key!r} is derived and cannot be persisted")
    if setting.secret and not allow_secret:
        raise ValueError(f"setting {key!r} is secret and cannot be updated here")
    text = str(raw if raw is not None else "")
    if "\n" in text or "\r" in text:
        raise ValueError(f"setting {key!r} must be single-line")
    return setting, encode_setting_value(setting, text)


def _section_span(lines: list[str], section: str) -> tuple[int, int] | None:
    start: int | None = None
    for index, line in enumerate(lines):
        match = _SECTION_RE.match(line.rstrip("\r\n"))
        if match and match.group(1).strip() == section:
            start = index
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if _SECTION_RE.match(lines[index].rstrip("\r\n")):
            end = index
            break
    return start, end


def _trailing_comment(line: str) -> str:
    in_double = False
    in_single = False
    escaped = False
    for index, char in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char == "#":
            return line[index:].rstrip()
    return ""


def _update_toml_text(text: str, section: str, key: str, value_text: str) -> str:
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    span = _section_span(lines, section)

    if span is None:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
        if lines and lines[-1].strip():
            lines.append(newline)
        lines.append(f"[{section}]{newline}")
        lines.append(f"{key} = {value_text}{newline}")
        return "".join(lines)

    start, end = span
    key_re = re.compile(rf'^\s*(?:{re.escape(key)}|"{re.escape(key)}")\s*=')
    for index in range(start + 1, end):
        content = lines[index].rstrip("\r\n")
        if not key_re.match(content):
            continue
        comment = _trailing_comment(content)
        if comment:
            before = content[: content.find(comment)]
            spacing = before[len(before.rstrip()):]
            suffix = f"{spacing}{comment}"
        else:
            suffix = ""
        lines[index] = f"{key} = {value_text}{suffix}{newline}"
        return "".join(lines)

    insert_at = end
    while insert_at - 1 > start and not lines[insert_at - 1].strip():
        insert_at -= 1
    if insert_at > 0 and not lines[insert_at - 1].endswith(("\n", "\r")):
        lines[insert_at - 1] += newline
    lines.insert(insert_at, f"{key} = {value_text}{newline}")
    return "".join(lines)


def update_config(
    path: Path,
    updates: Mapping[str, str],
    *,
    create_if_missing: bool = True,
    allow_secret: bool = False,
) -> dict[str, str]:
    """Apply validated env-key updates to a TOML config, preserving layout.

    Unknown keys always raise :class:`ValueError`. True derived keys raise too;
    explicitly mapped derived-group keys such as the Planka admin inputs are
    allowed. Secret keys raise unless ``allow_secret`` is true (used for
    internal secret generation). When the file is absent it is created from
    schema defaults plus ``updates``.
    """
    config_file = Path(path).expanduser()
    parsed: list[tuple[Setting, object]] = [
        (setting, native)
        for key, raw in updates.items()
        for setting, native in [_validate_update(key, raw, allow_secret)]
    ]

    if not config_file.is_file():
        if not create_if_missing:
            raise FileNotFoundError(config_file)
        data = _default_config_data()
        _seed_from_legacy_env(data, legacy_env_path())
        for setting, native in parsed:
            section = toml_section_for(setting.key)
            key = toml_key_for(setting.key)
            assert section is not None and key is not None
            data.setdefault(section, {})[key] = native
        write_config_atomic(config_file, render_config(data))
        return {setting.key: decode_setting_value(setting, native) for setting, native in parsed}

    text = config_file.read_text(encoding="utf-8", errors="replace")
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_file}: {exc}") from exc

    updated_text = text
    for setting, native in parsed:
        section = toml_section_for(setting.key)
        key = toml_key_for(setting.key)
        assert section is not None and key is not None
        updated_text = _update_toml_text(
            updated_text, section, key, _toml_value(native)
        )

    try:
        tomllib.loads(updated_text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"internal TOML update produced invalid output: {exc}") from exc

    if updated_text != text:
        write_config_atomic(config_file, updated_text)
    return {setting.key: decode_setting_value(setting, native) for setting, native in parsed}


# ---------------------------------------------------------------------------
# Optional legacy env export (rollback / compatibility)
# ---------------------------------------------------------------------------


def _format_env_value(value: str) -> str:
    text = str(value).replace("\r", "\\r").replace("\n", "\\n")
    if any(char in text for char in (' ', "#", '"', "'")):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def export_env(
    config_file: Path | None = None,
    env_file: Path | None = None,
) -> Path:
    """Write a legacy env shim generated from the TOML config (0600)."""
    source = Path(config_file) if config_file is not None else config_path()
    target = Path(env_file).expanduser() if env_file is not None else legacy_env_path()
    flat = flatten_config(load_config_file(source))

    lines = ["# generated from config.toml; do not edit"]
    seen: set[str] = set()
    for setting in SETTINGS:
        if setting.key not in flat:
            continue
        lines.append(f"{setting.key}={_format_env_value(flat[setting.key])}")
        seen.add(setting.key)
    for key, value in flat.items():
        if key not in seen:
            lines.append(f"{key}={_format_env_value(value)}")
    write_config_atomic(target, "\n".join(lines) + "\n")
    return target


__all__ = [
    "CONFIG_VERSION",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_ENV_PATH",
    "LEGACY_CONFIG_PATH",
    "LEGACY_ENV_PATH",
    "ConfigError",
    "backup_file",
    "canonical_env_key",
    "config_path",
    "config_version_of",
    "export_env",
    "flatten_config",
    "legacy_env_path",
    "load_config_env",
    "load_config_file",
    "load_env_file",
    "read_config_values",
    "render_config",
    "update_config",
    "write_config_atomic",
]
