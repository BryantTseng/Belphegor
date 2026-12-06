#!/usr/bin/env python3
"""One-shot migration from the legacy kb-agent env file to Belphegor TOML.

Legacy ``KB_*`` (and older ``BRIDGE_*``) env keys are normalized to the
canonical ``BELPHEGOR_*`` keys before they are looked up in
:data:`settings_schema.SETTINGS_BY_KEY`. The tool is intentionally
conservative and safe to run more than once:

* known settings keep their native TOML type (numbers, booleans, arrays);
* secret settings move to the private ``[secrets]`` table;
* unknown keys are preserved under ``[extra]`` with their original names;
* the rendered TOML is parsed and flattened again before anything is written;
* the source env and any replaced output get timestamped 0600 backups;
* an identical output is a no-op (no write, no backup);
* errors and reports contain counts and paths only, never values.

The default source is the pre-rename ``~/.config/kb-agent/env`` and the default
output is the new ``~/.config/belphegor/config.toml``.

Usage:
  python3 migrate_to_toml.py [--path ENV] [--output CONFIG]
                             [--dry-run] [--force] [--check]
                             [--to-env] [--write-env-shim]
"""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

import config
from settings_schema import (
    SETTINGS_BY_KEY,
    decode_setting_value,
    encode_setting_value,
    toml_key_for,
    toml_section_for,
)

DEFAULT_ENV_PATH = "~/.config/kb-agent/env"
DEFAULT_CONFIG_PATH = "~/.config/belphegor/config.toml"


class MigrationError(Exception):
    """Raised when a migration cannot proceed safely."""


def _resolve_source(path: Path) -> Path:
    source = Path(path).expanduser()
    if source.is_symlink():
        source = Path(os.path.realpath(source))
    return source


def _normalized_values(values: dict[str, str]) -> dict[str, str]:
    """Map legacy ``KB_*``/``BRIDGE_*`` keys to canonical ``BELPHEGOR_*`` keys.

    A canonical key always wins over its legacy alias, regardless of the order
    in which the two appear.
    """
    normalized: dict[str, str] = {}
    for key, raw in values.items():
        canonical = config.canonical_env_key(key)
        if canonical != key:
            normalized.setdefault(canonical, raw)
        else:
            normalized[canonical] = raw
    return normalized


def build_config_data(values: dict[str, str]) -> dict[str, Any]:
    """Map flat env-style values to a native TOML config mapping."""
    data: dict[str, Any] = {"config_version": config.CONFIG_VERSION}
    for key, raw in _normalized_values(values).items():
        setting = SETTINGS_BY_KEY.get(key)
        if setting is not None:
            section = toml_section_for(key)
            toml_key = toml_key_for(key)
            if section is None or toml_key is None:
                continue
            try:
                native = encode_setting_value(setting, raw)
            except ValueError as exc:
                raise MigrationError(str(exc)) from None
            data.setdefault(section, {})[toml_key] = native
        else:
            data.setdefault("extra", {})[key] = raw
    return data


def _count_values(values: dict[str, str]) -> dict[str, int]:
    counts = {"known": 0, "secrets": 0, "extras": 0, "derived": 0}
    for key in _normalized_values(values):
        setting = SETTINGS_BY_KEY.get(key)
        if setting is None:
            counts["extras"] += 1
        elif toml_section_for(key) is None:
            counts["derived"] += 1
        elif setting.secret:
            counts["secrets"] += 1
            counts["known"] += 1
        else:
            counts["known"] += 1
    return counts


def _normalize(key: str, raw: str) -> str:
    key = config.canonical_env_key(key)
    setting = SETTINGS_BY_KEY.get(key)
    if setting is None or toml_section_for(key) is None:
        return raw
    try:
        native = encode_setting_value(setting, raw)
        return decode_setting_value(setting, native)
    except ValueError:
        return raw


def _verify_round_trip(values: dict[str, str], flat: dict[str, str]) -> None:
    expected: dict[str, str] = {}
    for key, raw in _normalized_values(values).items():
        setting = SETTINGS_BY_KEY.get(key)
        if setting is not None and toml_section_for(key) is None:
            continue
        expected[key] = _normalize(key, raw)

    missing = [key for key in expected if key not in flat]
    changed = [
        key
        for key, value in expected.items()
        if key in flat and _normalize(key, flat[key]) != value
    ]
    if missing or changed:
        raise MigrationError(
            "round-trip verification failed "
            f"({len(missing)} missing, {len(changed)} changed); nothing written"
        )


def migrate(
    env_path: Path | str,
    output_path: Path | str,
    *,
    dry_run: bool = False,
    force: bool = False,
    write_env_shim: bool = False,
) -> dict[str, Any]:
    """Migrate one env file to TOML and return a value-free report."""
    source = _resolve_source(Path(env_path))
    if not source.is_file():
        raise MigrationError(f"env file not found: {source}")

    values = config.load_env_file(source)
    data = build_config_data(values)
    text = config.render_config(data)

    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise MigrationError(f"generated TOML was invalid: {exc}") from None
    _verify_round_trip(values, config.flatten_config(parsed))

    output = Path(output_path).expanduser()
    if output.is_symlink():
        output = Path(os.path.realpath(output))
    exists = output.is_file()
    existing = output.read_text(encoding="utf-8", errors="replace") if exists else None
    changed = existing != text
    counts = _count_values(values)
    result: dict[str, Any] = {
        "path": str(output),
        "env_path": str(source),
        "changed": changed,
        "exists": exists,
        "dry_run": bool(dry_run),
        "env_backup": None,
        "output_backup": None,
        "shim": None,
        **counts,
    }

    if not changed:
        if write_env_shim:
            if not dry_run:
                if source.exists():
                    result["env_backup"] = str(config.backup_file(source))
                config.export_env(output, source)
                result["shim"] = str(source)
        return result

    if dry_run:
        result["needs_force"] = exists and not force
        return result
    if exists and not force:
        raise MigrationError(f"output exists and differs; use --force: {output}")

    if source.exists():
        result["env_backup"] = str(config.backup_file(source))
    if exists:
        result["output_backup"] = str(config.backup_file(output))
    config.write_config_atomic(output, text)

    if write_env_shim:
        config.export_env(output, source)
        result["shim"] = str(source)
    return result


def check_config(
    output_path: Path | str,
    env_path: Path | str | None = None,
) -> dict[str, Any]:
    """Validate a TOML config (or an in-memory migration) without writing."""
    output = Path(output_path).expanduser()
    source_path = "config"
    if output.is_file():
        data = config.load_config_file(output)
        path = str(output)
    else:
        source = _resolve_source(Path(env_path)) if env_path is not None else None
        if source is None or not source.is_file():
            raise MigrationError("no config file and no env file to check")
        values = config.load_env_file(source)
        data = build_config_data(values)
        rendered = config.render_config(data)
        try:
            data = tomllib.loads(rendered)
        except tomllib.TOMLDecodeError as exc:
            raise MigrationError(f"generated TOML was invalid: {exc}") from None
        path = str(source)
        source_path = "env"

    flat = config.flatten_config(data)
    known = 0
    secrets = 0
    extras = 0
    for key in flat:
        setting = SETTINGS_BY_KEY.get(key)
        if setting is None:
            extras += 1
        elif toml_section_for(key) is None:
            continue
        elif setting.secret:
            secrets += 1
            known += 1
        else:
            known += 1
    return {
        "path": path,
        "source": source_path,
        "known": known,
        "secrets": secrets,
        "extras": extras,
        "config_version": config.config_version_of(data),
    }


def to_env(
    config_path_value: Path | str,
    env_path: Path | str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reverse migration: write a legacy env file (with backup) from TOML."""
    source = Path(config_path_value).expanduser()
    if not source.is_file():
        raise MigrationError(f"config file not found: {source}")
    data = config.load_config_file(source)
    flat = config.flatten_config(data)

    target = Path(env_path).expanduser()
    result: dict[str, Any] = {
        "path": str(target),
        "config_path": str(source),
        "count": len(flat),
        "dry_run": bool(dry_run),
        "backup": None,
    }
    if dry_run:
        return result
    if target.exists():
        result["backup"] = str(config.backup_file(target))
    config.export_env(source, target)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate Belphegor config from env to TOML (values are never printed)."
    )
    parser.add_argument("--path", default=DEFAULT_ENV_PATH, help="legacy env file")
    parser.add_argument("--output", default=DEFAULT_CONFIG_PATH, help="TOML config file")
    parser.add_argument("--dry-run", action="store_true", help="report without writing")
    parser.add_argument("--force", action="store_true", help="replace a differing output")
    parser.add_argument("--check", action="store_true", help="validate and report counts only")
    parser.add_argument("--to-env", action="store_true", help="write legacy env from TOML")
    parser.add_argument(
        "--write-env-shim",
        action="store_true",
        help="also write a generated legacy env compatibility shim",
    )
    args = parser.parse_args(argv)

    try:
        if args.to_env:
            result = to_env(args.output, args.path, dry_run=args.dry_run)
            if args.dry_run:
                print(
                    f"env: {result['count']} value(s) would be written "
                    f"({result['path']}); dry run, nothing written"
                )
            else:
                print(f"env: {result['count']} value(s) written ({result['path']})")
                if result["backup"]:
                    print(f"env backup: {result['backup']}")
            return 0

        if args.check:
            report = check_config(args.output, args.path)
            print(
                "config check: "
                f"{report['known']} setting(s), {report['secrets']} secret(s), "
                f"{report['extras']} extra(s), version {report['config_version']} "
                f"({report['path']})"
            )
            return 0

        result = migrate(
            args.path,
            args.output,
            dry_run=args.dry_run,
            force=args.force,
            write_env_shim=args.write_env_shim,
        )
        known = int(result["known"]) - int(result["secrets"])
        if not result["changed"]:
            print(f"config: no changes needed ({result['path']})")
            if result["shim"]:
                print(f"env shim: {result['shim']}")
            return 0
        if args.dry_run:
            print(
                f"config: {known} setting(s), {result['secrets']} secret(s), "
                f"{result['extras']} extra(s) would migrate ({result['path']}); "
                "dry run, nothing written"
            )
            return 0
        print(
            f"config: migrated {known} setting(s), {result['secrets']} secret(s), "
            f"{result['extras']} extra(s) ({result['path']})"
        )
        if result["env_backup"]:
            print(f"env backup: {result['env_backup']}")
        if result["output_backup"]:
            print(f"config backup: {result['output_backup']}")
        if result["shim"]:
            print(f"env shim: {result['shim']}")
        return 0
    except (MigrationError, config.ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
