"""Planka stack for Belphegor.

The only file a user edits is ~/.config/belphegor/config.toml. Everything Planka
needs (compose env, board, bot user, lists, labels) is derived from it. Installs
that predate the rename keep using ~/.config/kb-agent/config.toml when the new
path does not exist yet.

The bridge serves the console at BELPHEGOR_PUBLIC_URL and Planka under /board on the
same host and port. Planka itself listens only on 127.0.0.1.

CLI:
  python3 planka_stack.py init   create or repair config.toml and derive planka.env
  python3 planka_stack.py up     start Planka, wait for it, provision the board (idempotent)
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import config as config_mod
from settings_schema import toml_key_for, toml_section_for

log = logging.getLogger("planka_stack")

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = config_mod.config_path()
ENV_PATH = config_mod.legacy_env_path()  # back-compat alias; legacy env file
PLANKA_ENV_PATH = Path("~/.config/belphegor/planka.env").expanduser()
LEGACY_PLANKA_ENV_PATH = Path("~/.config/kb-agent/planka.env").expanduser()
LEGACY_HOST_ENV_PATH = ROOT / "planka" / ".env"
COMPOSE_FILE = ROOT / "planka" / "docker-compose.yml"
CONFIG_TEMPLATE_PATH = ROOT / "config.example.toml"

PLANKA_HOST = "127.0.0.1"
PLANKA_PORT = 3000
PLANKA_PATH = "/board"
PLANKA_INTERNAL_URL = f"http://{PLANKA_HOST}:{PLANKA_PORT}"
DB_PORT = 5433
DEFAULT_BELPHEGOR_PORT = 8787
DEFAULT_PUBLIC_URL = f"http://localhost:{DEFAULT_BELPHEGOR_PORT}"
DEFAULT_BOARD_NAME = "General"


def resolve_planka_env(path: Path | None = None) -> Path:
    """Return the ``planka.env`` path to read and write.

    An explicit ``path`` always wins. Otherwise prefer the new
    ``~/.config/belphegor/planka.env`` when it exists, fall back to a
    pre-rename ``~/.config/kb-agent/planka.env`` when that still exists, and
    default to the new path for fresh installs.

    When neither file exists yet but the active ``config.toml`` still resolves
    to the pre-rename directory (the ``migrate.sh`` intermediate state), keep
    ``planka.env`` beside that config instead of creating an empty
    ``~/.config/belphegor`` that would confuse ``migrate_to_belphegor.sh``.
    """
    if path is not None:
        return Path(path).expanduser()
    if PLANKA_ENV_PATH.is_file():
        return PLANKA_ENV_PATH
    if LEGACY_PLANKA_ENV_PATH.is_file():
        return LEGACY_PLANKA_ENV_PATH
    try:
        active_config = Path(config_mod.config_path())
    except Exception:
        active_config = None
    if active_config is not None and active_config.is_file():
        active_dir = active_config.parent
        if active_dir != PLANKA_ENV_PATH.parent:
            return active_dir / "planka.env"
    return PLANKA_ENV_PATH


BOARD_LISTS: list[tuple[str, str]] = [
    ("Backlog", "active"),
    ("To-Do", "active"),
    ("Queue", "active"),
    ("Planning", "active"),
    ("Need Action", "active"),
    ("Doing", "active"),
    ("Done", "closed"),
]

# Columns retired from the standard board. Existing boards are migrated lazily:
# their cards are moved to Need Action before the now-empty lists are deleted.
RETIRED_LIST_NAMES = frozenset({"auditing", "flagged"})

_LIST_POSITION_STEP = 65536
_MAX_LIST_SHIFTS = 8
_STANDARD_LIST_NAMES = [name.strip().lower() for name, _ in BOARD_LISTS]

_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def is_planka_path(path: str) -> bool:
    return path == PLANKA_PATH or path.startswith(PLANKA_PATH + "/")


def upstream_target(target: str) -> str:
    """Planka serves from the root; strip the /board prefix, keeping the query string."""
    parts = urllib.parse.urlsplit(target)
    rest = parts.path[len(PLANKA_PATH):] or "/"
    return urllib.parse.urlunsplit(("", "", rest, parts.query, ""))


def read_env(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE env file (planka.env and legacy files).

    Legacy ``KB_*`` (and older ``BRIDGE_*``) keys are aliased to their canonical
    ``BELPHEGOR_*`` form when that key is absent, so env-only installs that
    predate the rename still resolve. A canonical key always wins.
    """
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = _LINE_RE.match(line)
        if m:
            out[m.group(1)] = _unquote(m.group(2))
    for key in list(out):
        canonical = config_mod.canonical_env_key(key)
        if canonical != key:
            out.setdefault(canonical, out[key])
    return out


def read_config_env(path: Path | None = None) -> dict[str, str]:
    """Return the flat KEY=value view of config.toml (with legacy fallback).

    Process environment is deliberately ignored here: ``ensure_config`` must
    inspect persisted config/legacy files, not ambient secrets that would mask
    a needed legacy migration.
    """
    return config_mod.load_config_env(
        env={}, path=Path(path) if path is not None else None
    )


def _config_set_values(
    config_path: Path,
    updates: dict[str, str | None],
) -> None:
    """Merge values into config.toml, preserving comments and unknown keys.

    ``config.update_config`` normally rejects secrets; ``allow_secret=True`` is
    the narrow setup/migration path used here (minted Planka keys, generated
    passwords). Derived values without a TOML location are skipped.
    """
    persistable: dict[str, str] = {}
    for env_key, value in updates.items():
        if value is None:
            continue
        if toml_section_for(env_key) is None or toml_key_for(env_key) is None:
            # Derived values (PLANKA_URL, BELPHEGOR_APPROVAL_BASE, ...) are computed.
            continue
        persistable[env_key] = value
    if not persistable:
        return
    config_mod.update_config(Path(config_path), persistable, allow_secret=True)


def _unquote(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    return s


def _quote(value: str) -> str:
    if value and any(ch in value for ch in " #\"'$`\\"):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def set_env(path: Path, updates: dict[str, str | None]) -> None:
    """Set KEY=value lines in place, preserving everything else. None removes the key."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        m = _LINE_RE.match(line)
        if m and m.group(1) in updates:
            key = m.group(1)
            seen.add(key)
            if updates[key] is not None:
                out.append(f"{key}={_quote(updates[key])}")
            continue
        out.append(line)
    out += [f"{k}={_quote(v)}" for k, v in updates.items() if v is not None and k not in seen]
    _write_private(path, "\n".join(out) + "\n")


def write_planka_env(env: dict[str, str], path: Path | None = None) -> None:
    target = resolve_planka_env(path)
    pw = env["PLANKA_DB_PASSWORD"]
    entries = [
        ("POSTGRES_DB", "planka"),
        ("POSTGRES_USER", "postgres"),
        ("POSTGRES_PASSWORD", pw),
        ("DATABASE_URL", f"postgresql://postgres:{pw}@{PLANKA_HOST}:{DB_PORT}/planka"),
        ("SECRET_KEY", env["PLANKA_SECRET_KEY"]),
        ("HOST", PLANKA_HOST),
        ("PORT", str(PLANKA_PORT)),
        ("BASE_URL", env["PLANKA_URL"]),
        ("TRUST_PROXY", "false"),
        ("SWAGGER_EXPOSED", "true"),
        ("OUTGOING_BLOCKED_HOSTS", ""),
    ]
    for key, env_key in (
        ("DEFAULT_ADMIN_EMAIL", "PLANKA_ADMIN_EMAIL"),
        ("DEFAULT_ADMIN_PASSWORD", "PLANKA_ADMIN_PASSWORD"),
        ("DEFAULT_ADMIN_NAME", "PLANKA_ADMIN_NAME"),
        ("DEFAULT_ADMIN_USERNAME", "PLANKA_ADMIN_USERNAME"),
    ):
        if env.get(env_key):
            entries.append((key, env[env_key]))
    _write_private(target, "".join(f"{k}={_quote(v)}\n" for k, v in entries))


def _derive_updates(
    env: dict[str, str],
    legacy_planka: dict[str, str],
    legacy_host: dict[str, str],
) -> dict[str, str | None]:
    """Generate missing secrets and derive the public/Planka URLs."""
    updates: dict[str, str | None] = {}
    if not env.get("WEBHOOK_SECRET"):
        updates["WEBHOOK_SECRET"] = secrets.token_hex(24)
    if not env.get("PLANKA_DB_PASSWORD"):
        updates["PLANKA_DB_PASSWORD"] = legacy_planka.get("POSTGRES_PASSWORD") or secrets.token_hex(20)
    if not env.get("PLANKA_SECRET_KEY"):
        updates["PLANKA_SECRET_KEY"] = legacy_planka.get("SECRET_KEY") or secrets.token_hex(32)

    if env.get("BELPHEGOR_PUBLIC_URL"):
        public = env["BELPHEGOR_PUBLIC_URL"]
    elif env.get("BELPHEGOR_APPROVAL_BASE"):
        public = env["BELPHEGOR_APPROVAL_BASE"]
    elif legacy_host.get("KANBAN_HOST"):
        port = env.get("BELPHEGOR_PORT") or str(DEFAULT_BELPHEGOR_PORT)
        public = f"http://{legacy_host['KANBAN_HOST']}:{port}"
    else:
        public = DEFAULT_PUBLIC_URL
    public = public.rstrip("/")
    updates["BELPHEGOR_PUBLIC_URL"] = public
    updates["PLANKA_URL"] = public + PLANKA_PATH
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


def ensure_config(
    config_path: Path = CONFIG_PATH,
    planka_env_path: Path | None = None,
    legacy_host_env_path: Path = LEGACY_HOST_ENV_PATH,
    *,
    legacy_env_path: Path | None = None,
) -> dict[str, str]:
    """Create or repair config.toml (or the legacy env), derive planka.env.

    A legacy install with no config.toml keeps using the env file until the user
    explicitly migrates. Only a truly fresh install (neither file exists) gets a
    new config.toml copied from the template. ``planka_env_path`` is resolved
    with :func:`resolve_planka_env` so a pre-rename install updates its existing
    ``~/.config/kb-agent/planka.env``.
    """
    path = Path(config_path)
    planka_env = resolve_planka_env(planka_env_path)
    legacy_env = Path(legacy_env_path) if legacy_env_path is not None else ENV_PATH
    legacy_planka = read_env(planka_env)
    legacy_host = read_env(legacy_host_env_path)

    if not path.is_file() and legacy_env.is_file():
        env = read_env(legacy_env)
        updates = _derive_updates(env, legacy_planka, legacy_host)
        set_env(legacy_env, updates)
        env = _apply_updates(read_env(legacy_env), updates)
        write_planka_env(env, planka_env)
        log.info("using legacy env config %s", legacy_env)
        return env

    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
        if CONFIG_TEMPLATE_PATH.is_file():
            _write_private(path, CONFIG_TEMPLATE_PATH.read_text(encoding="utf-8"))
        else:
            _write_private(path, config_mod.render_config({}))
        log.info("created %s", path)

    env = read_config_env(path)
    updates = _derive_updates(env, legacy_planka, legacy_host)
    _config_set_values(path, updates)
    env = _apply_updates(read_config_env(path), updates)
    write_planka_env(env, planka_env)
    return env


def _compose(cli: str, *args: str) -> None:
    if not shutil.which(cli):
        raise RuntimeError(f"{cli!r} is not on PATH; Planka needs a compose-capable container CLI")
    subprocess.run([cli, "compose", "-f", str(COMPOSE_FILE), *args], check=True)


def start_stack(cli: str = "docker", timeout: float = 180) -> None:
    _compose(cli, "up", "-d")
    deadline = time.monotonic() + timeout
    url = f"http://{PLANKA_HOST}:{PLANKA_PORT}/"
    while True:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status == 200:
                    return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError(f"Planka did not become ready at {url} within {timeout:.0f}s")
        time.sleep(2)


class PlankaApi:
    def __init__(self, base: str):
        self.base = base.rstrip("/") + "/api"

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        key: str | None = None,
        bearer: str | None = None,
    ) -> Any:
        headers = {"Content-Type": "application/json"}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        elif key:
            headers["X-Api-Key"] = key
        req = urllib.request.Request(
            self.base + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def key_valid(self, key: str) -> bool:
        if not key:
            return False
        try:
            self.call("GET", "/users/me", key=key)
            return True
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return False
            raise


def _mint_admin_key(api: PlankaApi, env: dict[str, str]) -> str:
    email = env.get("PLANKA_ADMIN_EMAIL", "")
    password = env.get("PLANKA_ADMIN_PASSWORD", "")
    if not email or not password:
        raise RuntimeError(
            "PLANKA_ADMIN_EMAIL and PLANKA_ADMIN_PASSWORD must be set in config.toml "
            "for first-time Planka setup"
        )
    tok = api.call("POST", "/access-tokens", {"emailOrUsername": email, "password": password})["item"]
    me = api.call("GET", "/users/me", bearer=tok)["item"]
    return api.call("POST", f"/users/{me['id']}/api-key", bearer=tok)["included"]["apiKey"]


def _find_or_create_board(api: PlankaApi, key: str, name: str) -> str:
    projects = api.call("GET", "/projects", key=key) or {}
    for b in (projects.get("included") or {}).get("boards") or []:
        if b.get("name") == name:
            return str(b["id"])
    proj = next((p for p in projects.get("items") or [] if p.get("name") == name), None)
    if proj is None:
        proj = api.call(
            "POST",
            "/projects",
            {"type": "shared", "name": name, "description": f"Kanban board for {name} agent tasks"},
            key=key,
        )["item"]
    board = api.call("POST", f"/projects/{proj['id']}/boards", {"name": name, "position": 65536}, key=key)["item"]
    log.info("created Planka board %s", name)
    return str(board["id"])


def _int_position(column: dict[str, Any] | None) -> int | None:
    """Return a column's integer position, or ``None`` when it is unusable."""
    if not isinstance(column, dict):
        return None
    try:
        return int(column.get("position"))
    except (TypeError, ValueError):
        return None


def _standard_columns(columns: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map lower-cased standard column names to their payloads."""
    by_name: dict[str, dict[str, Any]] = {}
    for column in columns or []:
        name = (column.get("name") or "").strip().lower()
        if name in _STANDARD_LIST_NAMES:
            by_name[name] = column
    return by_name


def _nearest_standard(
    by_name: dict[str, dict[str, Any]], index: int, *, before: bool
) -> tuple[int | None, dict[str, Any] | None]:
    """Return the nearest existing standard column before/after ``index``."""
    indices = (
        range(index - 1, -1, -1)
        if before
        else range(index + 1, len(_STANDARD_LIST_NAMES))
    )
    for i in indices:
        column = by_name.get(_STANDARD_LIST_NAMES[i])
        if column is not None:
            return i, column
    return None, None


def _free_position_between(low: int, high: int, occupied: set[int]) -> int | None:
    """Return a free integer strictly inside ``(low, high)``, if one exists."""
    if high - low <= 1:
        return None
    inside = sorted(position for position in occupied if low < position < high)
    points = [low, *inside, high]
    for left, right in zip(points, points[1:]):
        if right - left >= 2:
            return (left + right) // 2
    return None


def _free_position_after(low: int, occupied: set[int]) -> int:
    """Return the first free position at least one step above ``low``."""
    candidate = low + _LIST_POSITION_STEP
    while candidate in occupied:
        candidate += _LIST_POSITION_STEP
    return candidate


def _shift_standard_right(
    api: PlankaApi,
    key: str,
    columns: list[dict[str, Any]],
    by_name: dict[str, dict[str, Any]],
    index: int,
    low: int,
    *,
    board_name: str = "",
    depth: int = 0,
) -> bool:
    """Move one standard column right, cascading through packed successors.

    The new position is chosen from all occupied positions (including custom
    columns), stays after ``low`` and before the column's next standard
    neighbour, and never duplicates another column's position.
    """
    if depth > len(_STANDARD_LIST_NAMES):
        return False
    column = by_name.get(_STANDARD_LIST_NAMES[index])
    if column is None:
        return False
    col_pos = _int_position(column)
    floor = max(low, col_pos) if col_pos is not None else low
    next_index, next_col = _nearest_standard(by_name, index, before=False)
    next_pos = _int_position(next_col)

    def allowed_positions() -> set[int]:
        occupied = {p for p in (_int_position(c) for c in columns) if p is not None}
        if col_pos is not None:
            occupied.discard(col_pos)
        return occupied

    candidate: int | None = None
    if next_pos is not None:
        if next_pos - floor > 1:
            candidate = _free_position_between(floor, next_pos, allowed_positions())
        if candidate is None and next_index is not None:
            if not _shift_standard_right(
                api,
                key,
                columns,
                by_name,
                next_index,
                floor,
                board_name=board_name,
                depth=depth + 1,
            ):
                return False
            next_pos = _int_position(next_col)
            if next_pos is not None and next_pos - floor > 1:
                candidate = _free_position_between(floor, next_pos, allowed_positions())
    else:
        candidate = _free_position_after(floor, allowed_positions())

    if candidate is None:
        return False
    if col_pos is not None and candidate <= col_pos:
        candidate = _free_position_after(max(floor, col_pos), allowed_positions())

    list_id = str(column.get("id") or "")
    if not list_id:
        log.warning(
            "cannot shift Planka list %s on board %s to make room (missing id)",
            column.get("name") or "?",
            board_name or "?",
        )
        return False
    api.call("PATCH", f"/lists/{list_id}", {"position": candidate}, key=key)
    column["position"] = candidate
    log.info(
        "shifted Planka list %s on board %s to position=%s to make room",
        column.get("name") or "?",
        board_name or "?",
        candidate,
    )
    return True


def _migrate_pending_list(
    api: PlankaApi, key: str, lists: list[dict[str, Any]], board_name: str = ""
) -> bool:
    """Rename a legacy Pending list to Planning in place, preserving cards and order.

    Mutates the matching list dict so a repeated call on the same payload is a
    no-op. Returns ``False`` when the board still has both Planning and Pending
    (manual cleanup required), ``True`` otherwise.
    """
    lists_by_name = {(l.get("name") or "").strip().lower(): l for l in lists if l.get("name")}
    if "pending" not in lists_by_name:
        return True
    if "planning" in lists_by_name:
        log.warning(
            "Planka board%s has both Planning and Pending lists; remove Pending manually",
            f" {board_name!r}" if board_name else "",
        )
        return False
    pending = lists_by_name["pending"]
    # Ignore Pending's stale position and choose a destination that leaves room
    # for Queue while respecting every existing column, custom ones included.
    others = [column for column in lists if column is not pending]
    by_name = _standard_columns(others)
    occupied = {p for p in (_int_position(c) for c in others) if p is not None}
    todo = _int_position(by_name.get("to-do"))
    planning_index = _STANDARD_LIST_NAMES.index("planning")
    _, before_col = _nearest_standard(by_name, planning_index, before=True)
    after_index, after_col = _nearest_standard(by_name, planning_index, before=False)
    before = _int_position(before_col)
    after = _int_position(after_col)
    position: int | None = None
    if todo is None:
        position = 3 * _LIST_POSITION_STEP
        while position in occupied:
            position += _LIST_POSITION_STEP
    else:
        base = max(todo, before if before is not None else todo)
        if after is not None and after > base:
            position = _free_position_between(base, after, occupied)
            if position is None and after_index is not None:
                if _shift_standard_right(
                    api,
                    key,
                    others,
                    by_name,
                    after_index,
                    base,
                    board_name=board_name,
                ):
                    after = _int_position(by_name.get(_STANDARD_LIST_NAMES[after_index]))
                    occupied = {
                        p for p in (_int_position(c) for c in others) if p is not None
                    }
                    if after is not None and after > base:
                        position = _free_position_between(base, after, occupied)
        if position is None:
            position = _free_position_after(base, occupied)
    assert position is not None
    api.call("PATCH", f"/lists/{pending['id']}", {"name": "Planning", "position": position}, key=key)
    pending["name"] = "Planning"
    pending["position"] = position
    log.info(
        "renamed Planka list Pending -> Planning%s (position=%s)",
        f" on {board_name!r}" if board_name else "",
        position,
    )
    return True


def _list_insert_position(columns: list[dict[str, Any]], index: int) -> int:
    """Return a position that sorts ``BOARD_LISTS[index]`` between its neighbours.

    Existing columns keep their positions; the missing column is placed after
    its nearest existing predecessor and before its nearest existing successor
    (a midpoint when both exist). Otherwise it falls back to one step past the
    predecessor, one step before the successor, or ``idx * 65536``.
    """
    positions: dict[str, int] = {}
    for column in columns or []:
        name = (column.get("name") or "").strip().lower()
        if not name:
            continue
        position = _int_position(column)
        if position is not None:
            positions[name] = position
    before = next(
        (positions[n] for n in reversed(_STANDARD_LIST_NAMES[:index]) if n in positions),
        None,
    )
    after = next(
        (positions[n] for n in _STANDARD_LIST_NAMES[index + 1 :] if n in positions),
        None,
    )
    if before is not None and after is not None and after > before:
        free = _free_position_between(before, after, set(positions.values()))
        return free if free is not None else (before + after) // 2
    if before is not None:
        return before + _LIST_POSITION_STEP
    if after is not None:
        return after - _LIST_POSITION_STEP
    return (index + 1) * _LIST_POSITION_STEP


def _insert_position_with_room(
    api: PlankaApi,
    key: str,
    board_id: str,
    board_name: str,
    columns: list[dict[str, Any]],
    index: int,
    name: str,
) -> int:
    """Return a unique insert position, shifting successors when no gap exists.

    Position selection considers every column (custom ones included): a free
    integer is preferred inside the two standard neighbours, and a successor is
    only moved once no free integer gap remains.
    """
    for _ in range(_MAX_LIST_SHIFTS):
        by_name = _standard_columns(columns)
        occupied = {p for p in (_int_position(c) for c in columns) if p is not None}
        _, before_col = _nearest_standard(by_name, index, before=True)
        after_index, after_col = _nearest_standard(by_name, index, before=False)
        before_pos = _int_position(before_col)
        after_pos = _int_position(after_col)
        if before_pos is None and after_pos is None:
            position = (index + 1) * _LIST_POSITION_STEP
            while position in occupied:
                position += _LIST_POSITION_STEP
            return position
        if before_pos is None:
            position = after_pos - _LIST_POSITION_STEP
            while position in occupied:
                position -= _LIST_POSITION_STEP
            return position
        if after_pos is None:
            return _free_position_after(before_pos, occupied)
        position = _free_position_between(before_pos, after_pos, occupied)
        if position is not None:
            return position
        if after_index is None or not _shift_standard_right(
            api,
            key,
            columns,
            by_name,
            after_index,
            before_pos,
            board_name=board_name,
        ):
            break
    occupied = {p for p in (_int_position(c) for c in columns) if p is not None}
    position = (max(occupied) if occupied else 0) + _LIST_POSITION_STEP
    while position in occupied:
        position += _LIST_POSITION_STEP
    log.warning(
        "board %s: no gap for list %s; using fallback position=%s",
        board_name or board_id,
        name,
        position,
    )
    return position


def _ensure_board_lists(
    api: PlankaApi,
    key: str,
    board_id: str,
    board_name: str,
    lists: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Create any missing standard column on one board, preserving existing order.

    Returns the board's column payloads including any column created here, so
    callers (e.g. retirement) see the lists this call just added.
    """
    columns = list(lists or [])
    existing = {(l.get("name") or "").strip().lower() for l in columns if l.get("name")}
    for index, (name, list_type) in enumerate(BOARD_LISTS):
        if name.strip().lower() in existing:
            continue
        position = _insert_position_with_room(
            api, key, board_id, board_name, columns, index, name
        )
        response = api.call(
            "POST",
            f"/boards/{board_id}/lists",
            {"name": name, "type": list_type, "position": position},
            key=key,
        )
        created = response.get("item") if isinstance(response, dict) else None
        if isinstance(created, dict) and created.get("name"):
            columns.append(created)
        else:
            columns.append({"name": name, "position": position})
        existing.add(name.strip().lower())
        log.info(
            "created Planka list %s on board %s (position=%s)",
            name,
            board_name or board_id,
            position,
        )
    return columns


def _retire_lists(
    api: PlankaApi,
    key: str,
    board_id: str,
    board_name: str,
    lists: list[dict[str, Any]],
    cards: list[dict[str, Any]] | None,
) -> None:
    """Migrate away from the retired Auditing/Flagged columns, then delete them.

    Every card in a retired list is moved to Need Action first; a list is only
    deleted once all of its cards moved successfully, so a failed PATCH keeps
    the list (and its cards) for the next run. Deleting is tolerated with a 404
    and re-running is a no-op once the lists are gone. ``cards`` may be ``None``
    when the board bundle did not include them, in which case they are fetched.
    """
    retired = {
        str(column.get("id") or ""): column
        for column in lists or []
        if (column.get("name") or "").strip().lower() in RETIRED_LIST_NAMES
    }
    if not retired:
        return

    need_action = next(
        (
            column
            for column in lists or []
            if (column.get("name") or "").strip().lower() == "need action"
        ),
        None,
    )
    need_action_id = str((need_action or {}).get("id") or "")
    if not need_action_id:
        log.warning(
            "board %s: no Need Action list, skipping Auditing/Flagged retirement",
            board_name or board_id,
        )
        return

    if cards is None:
        try:
            bundle = api.call("GET", f"/boards/{board_id}", key=key) or {}
        except Exception:
            log.warning(
                "board %s: could not load cards, leaving Auditing/Flagged lists in place",
                board_name or board_id,
                exc_info=True,
            )
            return
        cards = (bundle.get("included") or {}).get("cards") if isinstance(bundle, dict) else []
    card_list = list(cards or [])

    for list_id, column in retired.items():
        if not list_id:
            continue
        name = str(column.get("name") or "?")
        moved = True
        for card in card_list:
            if str(card.get("listId") or "") != list_id:
                continue
            card_id = str(card.get("id") or "")
            if not card_id:
                moved = False
                continue
            try:
                api.call(
                    "PATCH",
                    f"/cards/{card_id}",
                    {"listId": need_action_id, "position": _LIST_POSITION_STEP},
                    key=key,
                )
            except Exception:
                log.warning(
                    "board %s: moving card %s out of retired list %s failed; keeping the list",
                    board_name or board_id,
                    card_id,
                    name,
                    exc_info=True,
                )
                moved = False
                break
        if not moved:
            continue
        try:
            api.call("DELETE", f"/lists/{list_id}", key=key)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                log.warning(
                    "board %s: deleting retired list %s failed: %s",
                    board_name or board_id,
                    name,
                    e,
                )
            continue
        except Exception:
            log.warning(
                "board %s: deleting retired list %s failed",
                board_name or board_id,
                name,
                exc_info=True,
            )
            continue
        log.info(
            "deleted retired Planka list %s on board %s",
            name,
            board_name or board_id,
        )


def provision(env: dict[str, str]) -> dict[str, str]:
    """Idempotently create the admin key, bot user, board, memberships, lists, and labels."""
    api = PlankaApi(PLANKA_INTERNAL_URL)
    admin_key = env.get("PLANKA_API_KEY", "")
    if not api.key_valid(admin_key):
        admin_key = _mint_admin_key(api, env)
    admin_id = str(api.call("GET", "/users/me", key=admin_key)["item"]["id"])

    board_name = env.get("PLANKA_BOARD_NAME") or DEFAULT_BOARD_NAME
    bot_name = env.get("BOT_USERNAME") or "agy"
    trigger = env.get("BELPHEGOR_TRIGGER_LABEL") or bot_name

    users = (api.call("GET", "/users", key=admin_key) or {}).get("items") or []
    bot = next((u for u in users if u.get("username") == bot_name), None)
    if bot is None:
        pw = "KanbanBot!" + secrets.token_hex(12) + "9aZ"
        bot = api.call(
            "POST",
            "/users",
            {
                "email": f"{bot_name}@kanban.local",
                "password": pw,
                "role": "boardUser",
                "name": board_name,
                "username": bot_name,
            },
            key=admin_key,
        )["item"]
    bot_id = str(bot["id"])
    bot_key = env.get("PLANKA_BOT_API_KEY", "")
    if not api.key_valid(bot_key):
        bot_key = api.call("POST", f"/users/{bot_id}/api-key", key=admin_key)["included"]["apiKey"]

    bid = _find_or_create_board(api, admin_key, board_name)
    bundle = api.call("GET", f"/boards/{bid}", key=admin_key) or {}
    inc = bundle.get("included") or {}

    members = inc.get("boardMemberships") or []
    for uid in (admin_id, bot_id):
        m = next((m for m in members if str(m.get("userId")) == uid), None)
        if m is None:
            api.call("POST", f"/boards/{bid}/board-memberships", {"userId": uid, "role": "editor"}, key=admin_key)
        elif m.get("role") != "editor":
            api.call("PATCH", f"/board-memberships/{m['id']}", {"role": "editor"}, key=admin_key)

    # Migrate legacy Pending columns to Planning in place on every board
    # (the configured board first, then the rest), preserving cards and order.
    primary_lists = inc.get("lists") or []
    board_lists: dict[str, tuple[str, list[dict[str, Any]]]] = {
        bid: (board_name, primary_lists)
    }
    board_cards: dict[str, list[dict[str, Any]] | None] = {bid: inc.get("cards")}
    projects = api.call("GET", "/projects", key=admin_key) or {}
    for other in (projects.get("included") or {}).get("boards") or []:
        other_id = str(other.get("id") or "")
        if not other_id or other_id in board_lists:
            continue
        other_bundle = api.call("GET", f"/boards/{other_id}", key=admin_key) or {}
        other_inc = other_bundle.get("included") or {}
        board_lists[other_id] = (str(other.get("name") or ""), other_inc.get("lists") or [])
        board_cards[other_id] = other_inc.get("cards")

    for other_id, (other_name, other_lists) in board_lists.items():
        _migrate_pending_list(api, admin_key, other_lists, other_name)

    # Create any missing standard column on every board (primary included,
    # exactly once) before retirement (Need Action must exist first) and the
    # primary board's labels.
    ensured_lists: dict[str, list[dict[str, Any]]] = {}
    for other_id, (other_name, other_lists) in board_lists.items():
        ensured_lists[other_id] = _ensure_board_lists(
            api, admin_key, other_id, other_name, other_lists
        )

    # Retire the old Auditing/Flagged columns: move their cards to Need Action,
    # then delete the now-empty lists. Idempotent; a failure is logged and never
    # aborts provisioning.
    for other_id, (other_name, _other_lists) in board_lists.items():
        try:
            _retire_lists(
                api,
                admin_key,
                other_id,
                other_name,
                ensured_lists.get(other_id) or [],
                board_cards.get(other_id),
            )
        except Exception:
            log.warning(
                "board %s: retiring Auditing/Flagged lists failed",
                other_name or other_id,
                exc_info=True,
            )

    default_labels = [
        (trigger, "lagoon-blue"),
        ("plan-first", "egg-yellow"),
        ("direct", "sunny-grass"),
        ("orchestrator", "lilac-eyes"),
        ("just-do-it", "pink-tulip"),
        ("worktree", "lagoon-blue"),
        ("scratch", "muddy-grey"),
    ]
    existing_labels = {l.get("name") for l in inc.get("labels") or [] if l.get("name")}
    for idx, (name, color) in enumerate(default_labels, start=1):
        if name not in existing_labels:
            api.call("POST", f"/boards/{bid}/labels", {"name": name, "color": color, "position": idx * 65536}, key=admin_key)

    log.info("Planka board %s ready (bot=%s, trigger=%s)", board_name, bot_name, trigger)
    return {"PLANKA_API_KEY": admin_key, "PLANKA_BOT_API_KEY": bot_key}


def bring_up(
    config_path: Path = CONFIG_PATH,
    *,
    legacy_env_path: Path | None = None,
) -> dict[str, str]:
    """Used by the bridge on startup and by `up`. Returns the full env after provisioning."""
    legacy_env = Path(legacy_env_path) if legacy_env_path is not None else ENV_PATH
    env = ensure_config(config_path, legacy_env_path=legacy_env)
    start_stack(env.get("BELPHEGOR_CONTAINER_CLI") or "docker")
    keys = provision(env)
    if Path(config_path).is_file():
        _config_set_values(config_path, keys)
    else:
        set_env(legacy_env, keys)
    env.update(keys)
    return env


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "init":
        env = ensure_config()
        active = CONFIG_PATH if CONFIG_PATH.is_file() else ENV_PATH
        print(f"Config ready: {active}")
        print(f"Console: {env['BELPHEGOR_PUBLIC_URL']}   Planka: {env['PLANKA_URL']}")
        return 0
    if cmd == "up":
        env = bring_up()
        print(f"Planka: {env['PLANKA_URL']}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
