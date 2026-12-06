"""Generic Belphegor configuration bootstrap (stdlib only).

This is the Planka-free successor of the setup half of the old
``planka_stack.py``.  It owns exactly one thing: making sure the user has a
private, valid ``config.toml`` and the secrets the bridge needs to sign its
report/approval links.

It deliberately knows nothing about Planka: no database password, no Planka
secret key, no ``planka.env`` and no Planka URL are generated here.  Planka-only
configuration keys that already exist in a user's file are left untouched.

Resolution rules preserved from the old stack:

* ``~/.config/belphegor/config.toml`` is authoritative.  Legacy pre-rename
  ``~/.config/kb-agent/...`` paths keep working through :mod:`config`.
* A fresh install copies ``config.example.toml`` verbatim (comments survive),
  falls back to :func:`config.render_config` when the template is missing, and
  lands at mode ``0600`` inside a ``0700`` directory.
* A legacy env-only install is migrated in place: the env file keeps working
  and no TOML file is created until the user explicitly migrates.
* ``WEBHOOK_SECRET`` is generated once when missing and never overwritten.  It
  also signs report and approval links.
* ``BELPHEGOR_PUBLIC_URL`` is derived from an explicit public/approval base
  URL, a legacy ``KANBAN_HOST``, or ``http://localhost:8787``.  The obsolete
  ``BELPHEGOR_APPROVAL_BASE`` key is removed from the active env view.

CLI::

    python3 config_bootstrap.py init
"""

from __future__ import annotations

import logging
import os
import secrets
import sys
from pathlib import Path

try:  # imported as a normal module from the repository root
    import config as config_mod
    from settings_schema import toml_key_for, toml_section_for
except ImportError:  # pragma: no cover - only when executed from a strange cwd
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import config as config_mod  # type: ignore[no-redef]
    from settings_schema import toml_key_for, toml_section_for  # type: ignore[no-redef]

log = logging.getLogger("config_bootstrap")

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = config_mod.config_path()
ENV_PATH = config_mod.legacy_env_path()  # legacy KEY=VALUE fallback
LEGACY_HOST_ENV_PATH = ROOT / "planka" / ".env"
CONFIG_TEMPLATE_PATH = ROOT / "config.example.toml"

DEFAULT_BELPHEGOR_PORT = 8787
DEFAULT_PUBLIC_URL = f"http://localhost:{DEFAULT_BELPHEGOR_PORT}"

# Optional ``export`` prefix, quoted values and inline comments are handled by
# the shared helpers in :mod:`config`; this regex is only used to *edit* an env
# file in place without disturbing unrelated lines.
import re

_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


# ---------------------------------------------------------------------------
# Legacy env files
# ---------------------------------------------------------------------------


def read_env(path: Path) -> dict[str, str]:
    """Parse a ``KEY=VALUE`` env file into a flat mapping.

    Legacy ``KB_*``/``BRIDGE_*`` keys are aliased to their canonical
    ``BELPHEGOR_*`` form when that key is absent.  A canonical key always wins.
    Missing files yield ``{}``.
    """
    out: dict[str, str] = {}
    env_path = Path(path)
    if not env_path.is_file():
        return out
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _LINE_RE.match(line)
        if match:
            out[match.group(1)] = _unquote(match.group(2))
    for key in list(out):
        canonical = config_mod.canonical_env_key(key)
        if canonical != key:
            out.setdefault(canonical, out[key])
    return out


def read_config_env(path: Path | None = None) -> dict[str, str]:
    """Return the flat ``KEY=value`` view of config.toml (legacy fallback).

    Process environment is intentionally ignored: :func:`ensure_config` must
    inspect persisted files, not ambient secrets that could mask a needed
    legacy migration.
    """
    return config_mod.load_config_env(
        env={}, path=Path(path) if path is not None else None
    )


def _config_set_values(config_path: Path, updates: dict[str, str | None]) -> None:
    """Merge values into config.toml, preserving comments and unknown keys.

    Derivations without a TOML location (``PLANKA_URL`` and friends) are
    skipped.  ``allow_secret=True`` is the narrow setup path used to mint the
    webhook secret.
    """
    persistable: dict[str, str] = {}
    for env_key, value in updates.items():
        if value is None:
            continue
        if toml_section_for(env_key) is None or toml_key_for(env_key) is None:
            continue
        persistable[env_key] = value
    if not persistable:
        return
    config_mod.update_config(Path(config_path), persistable, allow_secret=True)


def _unquote(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _quote(value: str) -> str:
    if value and any(ch in value for ch in " #\"'$`\\"):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _write_private(path: Path, text: str) -> None:
    """Atomically write a private file (``0600``) inside a private dir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _secure_existing(path: Path) -> None:
    """Best-effort enforce ``0700`` parent / ``0600`` file permissions."""
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    try:
        if path.is_file():
            os.chmod(path, 0o600)
    except OSError:
        pass


def set_env(path: Path, updates: dict[str, str | None]) -> None:
    """Set ``KEY=value`` lines in place, preserving everything else.

    ``None`` removes the key.  The file is rewritten atomically at ``0600``.
    """
    path = Path(path)
    lines = (
        path.read_text(encoding="utf-8", errors="replace").splitlines()
        if path.is_file()
        else []
    )
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        match = _LINE_RE.match(line)
        if match and match.group(1) in updates:
            key = match.group(1)
            seen.add(key)
            if updates[key] is not None:
                out.append(f"{key}={_quote(updates[key])}")
            continue
        out.append(line)
    out.extend(
        f"{key}={_quote(value)}"
        for key, value in updates.items()
        if value is not None and key not in seen
    )
    _write_private(path, "\n".join(out) + "\n")


# ---------------------------------------------------------------------------
# Derivation
# ---------------------------------------------------------------------------


def _derive_updates(
    env: dict[str, str],
    legacy_host: dict[str, str],
) -> dict[str, str | None]:
    """Return the values this bootstrap owns.

    Only the webhook secret and the public URL are generated.  Planka-specific
    secrets (DB password, secret key, API keys) are intentionally *not* minted
    here; the Planka importer/removal path does not need them.
    """
    updates: dict[str, str | None] = {}
    if not env.get("WEBHOOK_SECRET"):
        updates["WEBHOOK_SECRET"] = secrets.token_hex(24)

    if env.get("BELPHEGOR_PUBLIC_URL"):
        public = env["BELPHEGOR_PUBLIC_URL"]
    elif env.get("BELPHEGOR_APPROVAL_BASE"):
        public = env["BELPHEGOR_APPROVAL_BASE"]
    elif legacy_host.get("KANBAN_HOST"):
        port = env.get("BELPHEGOR_PORT") or str(DEFAULT_BELPHEGOR_PORT)
        public = f"http://{legacy_host['KANBAN_HOST']}:{port}"
    else:
        public = DEFAULT_PUBLIC_URL
    updates["BELPHEGOR_PUBLIC_URL"] = public.rstrip("/")
    # The approval base was folded into the public URL above.  Remove the old
    # key from the in-memory view; TOML persistence cannot delete keys, and the
    # key is not mapped anyway.
    updates["BELPHEGOR_APPROVAL_BASE"] = None
    return updates


def _apply_updates(
    env: dict[str, str], updates: dict[str, str | None]
) -> dict[str, str]:
    for key, value in updates.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def ensure_config(
    path: Path | None = None,
    *,
    legacy_env_path: Path | None = None,
    legacy_host_env_path: Path | None = None,
) -> dict[str, str]:
    """Create or repair ``config.toml`` and return the effective flat env.

    A legacy install with no ``config.toml`` keeps using its env file until the
    user explicitly migrates.  Only a truly fresh install (neither file exists)
    gets a new TOML file copied from ``config.example.toml``.

    ``legacy_host_env_path`` defaults to the old ``planka/.env`` only to keep
    the historical ``KANBAN_HOST`` public-URL migration working; no Planka file
    is ever written.
    """
    config_path = Path(path) if path is not None else CONFIG_PATH
    legacy_env = (
        Path(legacy_env_path) if legacy_env_path is not None else ENV_PATH
    )
    legacy_host = read_env(
        Path(legacy_host_env_path)
        if legacy_host_env_path is not None
        else LEGACY_HOST_ENV_PATH
    )

    if not config_path.is_file() and legacy_env.is_file():
        env = read_env(legacy_env)
        updates = _derive_updates(env, legacy_host)
        set_env(legacy_env, updates)
        env = _apply_updates(read_env(legacy_env), updates)
        log.info("using legacy env config %s", legacy_env)
        return env

    if not config_path.is_file():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            config_path.parent.chmod(0o700)
        except OSError:
            pass
        if CONFIG_TEMPLATE_PATH.is_file():
            _write_private(
                config_path,
                CONFIG_TEMPLATE_PATH.read_text(encoding="utf-8"),
            )
        else:
            _write_private(config_path, config_mod.render_config({}))
        log.info("created %s", config_path)

    env = read_config_env(config_path)
    updates = _derive_updates(env, legacy_host)
    _config_set_values(config_path, updates)
    env = _apply_updates(read_config_env(config_path), updates)
    _secure_existing(config_path)
    return env


def main(argv: list[str]) -> int:
    """``init`` creates/repairs config; anything else prints usage."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    command = argv[1] if len(argv) > 1 else ""
    if command == "init":
        env = ensure_config()
        active = CONFIG_PATH if CONFIG_PATH.is_file() else ENV_PATH
        print(f"Config ready: {active}")
        print(f"Console: {env['BELPHEGOR_PUBLIC_URL']}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv))
