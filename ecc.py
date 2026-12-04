"""ECC harness pack support (stdlib only).

One public switch — ``KB_ECC=off|curated|all`` (default ``off``) — exposes an
unpacked "ECC" skills/agents package to the agent providers.  All provider
specific materialisation lives here so providers only ask for a dataclass.

Package layout (both for an unpacked ``KB_ECC_ROOT`` and an installed version)::

    <root>/VERSION
    <root>/.opencode/opencode.json
    <root>/.opencode/instructions/INSTRUCTIONS.md
    <root>/.opencode/prompts/agents/<name>.txt
    <root>/skills/<skill-name>/SKILL.md

When ``KB_ECC`` is unset/off, :func:`resolve` returns ``None`` and callers keep
their previous behaviour byte-for-byte.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("bridge.ecc")

DEFAULT_VERSION = "2.2.3"

#: Known-good tarball digests (verified unless ``KB_ECC_SHA256`` overrides).
KNOWN_SHA256: dict[str, str] = {
    "2.2.3": "6512a24f2eb370a9f4d49a9966ebb049a191948aeafe297f6340a3acbebc6e5d",
}

#: Refuse oversized downloads tarballs (zip-bomb / disk-fill guard).
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024

#: Safe single path segment (versions, agent names, skill directory names).
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

#: Skills curated for kb-agent runs (the full package is opt-in via ``KB_ECC=all``).
CURATED_SKILLS: tuple[str, ...] = (
    "tdd-workflow",
    "verification-loop",
    "security-review",
    "code-tour",
    "error-handling",
    "git-workflow",
    "github-ops",
    "api-design",
    "backend-patterns",
    "python-patterns",
    "python-testing",
    "postgres-patterns",
    "database-migrations",
    "docker-patterns",
    "deployment-patterns",
    "e2e-testing",
    "benchmark-methodology",
    "agent-self-evaluation",
    "context-budget",
    "codebase-onboarding",
    "architecture-decision-records",
    "plan-orchestrate",
    "strategic-compact",
    "fastapi-patterns",
    "agent-introspection-debugging",
    "frontend-patterns",
    "react-patterns",
    "golang-patterns",
    "golang-testing",
    "rust-patterns",
    "rust-testing",
    "java-coding-standards",
    "api-connector-builder",
)

_FALSE_VALUES = {"0", "false", "off", "no"}

#: Source tool names (OpenCode style) → provider equivalents.
_CLAUDE_TOOL_MAP = {
    "read": "Read",
    "grep": "Grep",
    "glob": "Glob",
    "bash": "Bash",
    "write": "Write",
    "edit": "Edit",
    "list": "Glob",
}

_AGY_TOOL_MAP = {
    "read": "view_file",
    "write": "write_to_file",
    "edit": "replace_file_content",
    "bash": "run_command",
    "grep": "grep_search",
    "glob": "find_by_name",
    "websearch": "search_web",
}

_AGY_READ_ONLY_TOOLS = ["view_file", "grep_search", "find_by_name"]

#: Specialist subagents worth naming in the (size-sensitive) bridge prompt.
_CORE_AGENTS: tuple[str, ...] = (
    "planner",
    "architect",
    "code-reviewer",
    "security-reviewer",
    "tdd-guide",
    "build-error-resolver",
    "refactor-cleaner",
    "database-reviewer",
    "e2e-runner",
)

#: ``(version, source)`` pairs already reported as missing, so repeated
#: :func:`resolve` calls in one run do not spam the log.
_WARNED_MISSING: set[tuple[str, str]] = set()

#: Serialises rebuilt/swap of the shared merged-skills directory (two bridge slots).
_MERGED_SKILLS_LOCK = threading.Lock()


@dataclass
class HarnessPack:
    version: str
    root: Path
    skills: tuple[Path, ...]
    agents: dict[str, dict]
    instructions: str


# --------------------------------------------------------------------------- #
# Environment / path resolution
# --------------------------------------------------------------------------- #


def _env(env: dict[str, str] | None) -> dict[str, str]:
    return dict(env) if env is not None else dict(os.environ)


def _valid_name(name: object) -> bool:
    return bool(_SAFE_NAME.match(str(name or "")))


def _validate_version(version: str) -> str:
    if not _valid_name(version):
        raise ValueError(f"invalid ECC version: {version!r}")
    return version


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def state_root(env: dict[str, str] | None = None) -> Path:
    return Path(_env(env).get("KB_STATE_ROOT") or "~/.local/share/kb-agent").expanduser()


def _mode(env: dict[str, str]) -> str:
    return "all" if (env.get("KB_ECC") or "").strip().lower() == "all" else "curated"


def enabled(env: dict[str, str] | None = None) -> bool:
    """True when ``KB_ECC`` is set to something other than off/false/0/no."""
    value = (_env(env).get("KB_ECC") or "").strip().lower()
    return bool(value) and value not in _FALSE_VALUES


def _is_package(root: Path) -> bool:
    return (
        root.is_dir()
        and (root / ".opencode" / "opencode.json").is_file()
        and (root / "VERSION").is_file()
    )


def _active_version(ecc_dir: Path) -> str | None:
    active = ecc_dir / "active"
    try:
        text = active.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def _locate(env: dict[str, str]) -> tuple[Path | None, str, str]:
    """Return ``(package_root, version, source)``; root is None when unavailable."""
    explicit = (env.get("KB_ECC_ROOT") or "").strip()
    if explicit:
        root = Path(explicit).expanduser()
        if _is_package(root):
            return root, _version_of(root, env), "env-root"
        log.warning("KB_ECC_ROOT %s is not an unpacked ECC package; ignoring", root)

    ecc_dir = state_root(env) / "ecc"
    version = _active_version(ecc_dir) or (env.get("KB_ECC_VERSION") or "").strip() or DEFAULT_VERSION
    _validate_version(version)
    root = ecc_dir / "versions" / version / "package"
    if _is_package(root):
        source = "active" if _active_version(ecc_dir) == version else "version"
        return root, _version_of(root, env) or version, source
    return None, version, "none"


def _version_of(root: Path, env: dict[str, str]) -> str:
    try:
        text = (root / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text or (env.get("KB_ECC_VERSION") or "").strip() or DEFAULT_VERSION


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _resolve_prompt(root: Path, name: str, raw: object) -> str:
    """Resolve an agent prompt: inline text or ``{file:...}`` reference."""
    prompt_file = root / ".opencode" / "prompts" / "agents" / f"{name}.txt"
    if _inside(prompt_file, root) and prompt_file.is_file():
        return _read_text(prompt_file)

    text = raw if isinstance(raw, str) else ""
    stripped = text.strip()
    if stripped.startswith("{file:") and stripped.endswith("}"):
        rel = stripped[len("{file:") : -1].strip().strip("'\"")
        for cand in (
            root / ".opencode" / rel,
            root / rel,
        ):
            if _inside(cand, root) and cand.is_file():
                return _read_text(cand)
        log.warning("ECC: ignored prompt file outside %s: %s", root, rel)
        return ""
    return text


def _load_agents(root: Path) -> dict[str, dict]:
    try:
        cfg = json.loads(_read_text(root / ".opencode" / "opencode.json") or "{}")
    except (ValueError, OSError):
        log.warning("ECC: could not parse %s", root / ".opencode" / "opencode.json")
        return {}
    raw = cfg.get("agent") if isinstance(cfg, dict) else None
    if not isinstance(raw, dict):
        return {}
    agents: dict[str, dict] = {}
    for name, entry in raw.items():
        if not _valid_name(name) or not isinstance(entry, dict):
            if not _valid_name(name):
                log.warning("ECC: ignoring agent with unsafe name %r", name)
            continue
        tools = entry.get("tools") if isinstance(entry.get("tools"), dict) else {}
        agent = {
            "description": str(entry.get("description") or ""),
            "mode": str(entry.get("mode") or "").strip().lower(),
            "prompt": _resolve_prompt(root, name, entry.get("prompt")),
            "tools": dict(tools),
            "read_only": not bool(tools.get("write") or tools.get("edit")),
        }
        if entry.get("model"):
            agent["model"] = str(entry["model"])
        agents[name] = agent
    return agents


def _select_skills(root: Path, mode: str) -> tuple[Path, ...]:
    base = root / "skills"
    if not base.is_dir():
        return ()
    available = {
        child.name: child
        for child in sorted(base.iterdir())
        if child.is_dir() and not child.name.startswith(".") and _valid_name(child.name)
    }
    if mode == "all":
        return tuple(available.values())
    return tuple(available[name] for name in CURATED_SKILLS if name in available)


def resolve(env: dict[str, str] | None = None) -> HarnessPack | None:
    """Resolve the configured ECC pack, or ``None`` (never raises)."""
    env = _env(env)
    if not enabled(env):
        return None
    try:
        root, version, source = _locate(env)
        if root is None:
            key = (version, source)
            if key not in _WARNED_MISSING:
                _WARNED_MISSING.add(key)
                log.warning(
                    "KB_ECC is enabled but no ECC package was found (version %s); continuing without it",
                    version,
                )
            return None
        skills = _select_skills(root, _mode(env))
        agents = _load_agents(root)
        instructions = _read_text(root / ".opencode" / "instructions" / "INSTRUCTIONS.md")
        log.info(
            "ECC %s loaded from %s (%s): %d skills, %d agents",
            version,
            root,
            source,
            len(skills),
            len(agents),
        )
        return HarnessPack(
            version=version,
            root=root,
            skills=skills,
            agents=agents,
            instructions=instructions,
        )
    except Exception:  # noqa: BLE001 - integration must never break a run
        log.warning("ECC: failed to resolve harness pack", exc_info=True)
        return None


# --------------------------------------------------------------------------- #
# Provider conversions
# --------------------------------------------------------------------------- #


def _add_skills(cfg: dict, paths: list[str]) -> None:
    current = cfg.get("skills")
    if isinstance(current, dict):
        existing = current.get("paths")
        merged = list(existing) if isinstance(existing, list) else []
        merged.extend(p for p in paths if p not in merged)
        current = dict(current)
        current["paths"] = merged
        cfg["skills"] = current
    elif isinstance(current, list):
        cfg["skills"] = current + [p for p in paths if p not in current]
    elif paths:
        cfg["skills"] = list(paths)


def _is_primary(name: str, spec: dict) -> bool:
    """Primary agents (notably OpenCode's built-in ``build``) must not be shadowed."""
    return spec.get("mode") == "primary" or name == "build"


def _opencode_permissions(spec: dict) -> list[dict]:
    """Translate ECC tool switches into OpenCode v2 permission rules.

    v2 defaults to allow, so read-only agents need explicit deny rules;
    agents that allow write/edit or bash keep those capabilities.
    """
    tools = spec.get("tools") or {}
    allow_edit = bool(tools.get("write") or tools.get("edit"))
    allow_shell = bool(tools.get("bash"))
    permissions: list[dict] = []
    if not allow_edit:
        permissions.append({"action": "edit", "resource": "*", "effect": "deny"})
    if not allow_shell:
        permissions.append({"action": "shell", "resource": "*", "effect": "deny"})
    return permissions


def opencode_config(pack: HarnessPack, base: dict) -> dict:
    """Merge a pack into an OpenCode config dict without mutating ``base``."""
    cfg = json.loads(json.dumps(base)) if base else {}

    _add_skills(cfg, [str(p.resolve()) for p in pack.skills])

    instructions_path = pack.root / ".opencode" / "instructions" / "INSTRUCTIONS.md"
    if instructions_path.is_file():
        current = cfg.get("instructions")
        if isinstance(current, list):
            entry = str(instructions_path.resolve())
            if entry not in current:
                current = current + [entry]
        else:
            current = [str(instructions_path.resolve())]
        cfg["instructions"] = current

    agents = cfg.get("agents")
    if not isinstance(agents, dict):
        agents = {}
    for name, spec in pack.agents.items():
        if name == "reviewer" or _is_primary(name, spec):
            continue
        entry = {
            "description": spec.get("description", ""),
            "mode": "subagent",
            "system": spec.get("prompt", ""),
            "permissions": _opencode_permissions(spec),
        }
        # OpenCode v2 requires a fully qualified ``provider/model``; a shorthand
        # (e.g. "sonnet") is treated as malformed and drops the whole agent.
        model = str(spec.get("model") or "").strip()
        if "/" in model:
            entry["model"] = model
        merged = dict(agents[name]) if isinstance(agents.get(name), dict) else {}
        merged.update(entry)
        agents[name] = merged
    cfg["agents"] = agents
    return cfg


def claude_agents(pack: HarnessPack) -> dict:
    """Convert pack agents to Claude Code ``--agents`` specs."""
    out: dict[str, dict] = {}
    for name, spec in pack.agents.items():
        if _is_primary(name, spec):
            continue
        if spec.get("read_only"):
            tools = ["Read", "Grep", "Glob"]
        else:
            tools = []
            for tool, on in (spec.get("tools") or {}).items():
                mapped = _CLAUDE_TOOL_MAP.get(str(tool).lower())
                if on and mapped and mapped not in tools:
                    tools.append(mapped)
        out[name] = {
            "description": spec.get("description", ""),
            "prompt": spec.get("prompt", ""),
            "tools": tools,
        }
    return out


def _symlink_or_copy(src: Path, dest: Path) -> None:
    """Materialise ``src`` at ``dest``.

    Always copies (never symlinks) so the result is self-contained: provider
    mounts (notably Claude's Docker ``/home/agent/.claude/skills`` bind mount)
    cannot see host-only paths.
    """
    if dest.exists() or dest.is_symlink():
        return
    if src.is_dir():
        shutil.copytree(src, dest, symlinks=False)
    else:
        shutil.copy2(src, dest)


def merged_skills_dir(
    pack: HarnessPack,
    base_dir: Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """Build a skills directory of curated ECC skills (plus optional base skills)."""
    _validate_version(pack.version)
    ecc_dir = state_root(env) / "ecc"
    target = ecc_dir / "merged" / pack.version / "skills"
    with _MERGED_SKILLS_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="skills-", dir=str(target.parent)))
        try:
            seen: set[str] = set()
            for skill in pack.skills:
                _symlink_or_copy(skill, tmp / skill.name)
                seen.add(skill.name)
            if base_dir is not None and Path(base_dir).is_dir():
                for child in sorted(Path(base_dir).iterdir()):
                    if not child.is_dir() or child.name.startswith(".") or child.name in seen:
                        continue
                    # The merged target lives inside ``ecc_dir``; copying it (or
                    # any other ECC state) would recurse into the tree we are
                    # building, so skip everything under the state directory.
                    if _inside(child, ecc_dir):
                        continue
                    _symlink_or_copy(child, tmp / child.name)
                    seen.add(child.name)
            if target.exists():
                backup = target.parent / f"{target.name}.old-{os.getpid()}"
                if backup.exists():
                    shutil.rmtree(backup, ignore_errors=True)
                target.rename(backup)
                try:
                    tmp.rename(target)
                except Exception:
                    backup.rename(target)
                    raise
                shutil.rmtree(backup, ignore_errors=True)
            elif target.is_symlink():
                target.unlink()
                tmp.rename(target)
            else:
                tmp.rename(target)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    return target


def _agy_model(model: str | None) -> str | None:
    if not model:
        return None
    low = model.lower()
    if "haiku" in low:
        return "flash"
    if "sonnet" in low or "opus" in low:
        return "pro"
    return model


def _agy_tools(spec: dict) -> list[str]:
    if spec.get("read_only"):
        return list(_AGY_READ_ONLY_TOOLS)
    tools: list[str] = []
    for tool, on in (spec.get("tools") or {}).items():
        mapped = _AGY_TOOL_MAP.get(str(tool).lower())
        if on and mapped and mapped not in tools:
            tools.append(mapped)
    return tools


def _agy_frontmatter(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def materialize_agy(pack: HarnessPack, cwd: Path) -> Path:
    """Write ``cwd/.agents/{skills,agents}`` for the agy nightly harness."""
    agents_root = Path(cwd) / ".agents"
    skills_dir = agents_root / "skills"
    agents_dir = agents_root / "agents"
    skills_dir.mkdir(parents=True, exist_ok=True)
    agents_dir.mkdir(parents=True, exist_ok=True)
    # Aggressive materialisation: clear bridge-owned contents so removed or
    # renamed agents/skills do not linger from a previous run.
    for owned in (skills_dir, agents_dir):
        for child in owned.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)

    for skill in pack.skills:
        if not _valid_name(skill.name):
            log.warning("ECC: ignoring skill with unsafe name %r", skill.name)
            continue
        _symlink_or_copy(skill, skills_dir / skill.name)

    for name, spec in pack.agents.items():
        if not _valid_name(name):
            log.warning("ECC: ignoring agent with unsafe name %r", name)
            continue
        if _is_primary(name, spec):
            continue
        tools = _agy_tools(spec)
        lines = ["---", f"name: {name}"]
        if spec.get("description"):
            lines.append(f"description: {_agy_frontmatter(spec['description'])}")
        model = _agy_model(spec.get("model"))
        if model:
            lines.append(f"model: {model}")
        if tools:
            lines.append("tools:")
            lines.extend(f"  - {tool}" for tool in tools)
        lines.extend(["---", "", str(spec.get("prompt") or "").rstrip(), ""])
        (agents_dir / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")
    return agents_root


def prompt_block(pack: HarnessPack, provider: str) -> str:
    """Short markdown hint appended to the bridge system prompt.

    Names skills and maps common task types to them. The agent-session prompt
    previously only mentioned subagents, so models never loaded ECC skills.
    """
    specialists = [name for name, spec in pack.agents.items() if not _is_primary(name, spec)]
    shortlist = [name for name in _CORE_AGENTS if name in specialists]
    remaining = len(specialists) - len(shortlist)
    if shortlist:
        names = ", ".join(shortlist)
        if remaining > 0:
            names += f", and {remaining} more"
    elif specialists:
        names = f"{len(specialists)} specialists"
    else:
        names = "none"

    available = {p.name for p in pack.skills}
    hints = {
        "opencode": "Use the `skill` tool",
        "claude": "Use the `Skill` tool",
        "agy": "Use the matching skill from `.agents/skills`",
    }
    hint = hints.get(provider, "Load the matching skill")
    usage = {
        "agy": "Use `invoke_subagent`/`swarm` to delegate to them.",
        "claude": "Use the `Agent` tool to delegate to them.",
        "opencode": "Use the `subagent` tool to delegate to them.",
    }.get(provider, "Use your provider's subagent tool to delegate to them.")

    # Each tuple is one compact line; a row is kept only when it has a usable skill.
    route_groups = (
        (
            ("New feature / bug fix / refactor", ("tdd-workflow",)),
            ("Multi-step plan or orchestration", ("plan-orchestrate",)),
        ),
        (
            ("Before final verification / PR", ("verification-loop",)),
            ("Auth, input handling, secrets, payments", ("security-review",)),
        ),
        (
            ("Python work", ("python-patterns",)),
            ("Python tests", ("python-testing",)),
            ("Go", ("golang-patterns", "golang-testing")),
            ("Rust", ("rust-patterns", "rust-testing")),
            ("Java", ("java-coding-standards",)),
        ),
        (
            ("React/frontend", ("react-patterns", "frontend-patterns")),
            ("API design", ("api-design",)),
            ("FastAPI", ("fastapi-patterns",)),
        ),
        (
            ("PostgreSQL/schema/migrations", ("postgres-patterns", "database-migrations")),
            ("Docker/deploy/E2E", ("docker-patterns", "deployment-patterns", "e2e-testing")),
        ),
        (
            ("Git history/PR cleanup", ("git-workflow",)),
            ("GitHub operations", ("github-ops",)),
        ),
        (
            ("Unfamiliar repo", ("codebase-onboarding",)),
            ("Context pressure", ("strategic-compact", "context-budget")),
        ),
    )
    routes: list[str] = []
    for group in route_groups:
        rows = []
        for label, choices in group:
            present = [name for name in choices if name in available]
            if present:
                rows.append(f"{label} → " + "/".join(f"`{name}`" for name in present))
        if rows:
            routes.append("- " + "; ".join(rows))

    skill_guidance = (
        "Load the matching skill before starting, and when delegating to subagents, "
        "name the matching skills in each child prompt (child sessions start with fresh context)"
    )
    if "verification-loop" in available:
        skill_guidance += (
            "; run `verification-loop` before final verification of any code change"
        )
    lines = [
        f"## ECC harness pack {pack.version}",
        "",
        f"{len(pack.skills)} skills are available. {hint} when a task matches:",
        skill_guidance + ".",
    ]
    if routes:
        lines.extend(["", *routes])
    lines.extend(
        [
            "",
            f"Specialist subagents: {names}. {usage}",
        ]
    )
    return "\n".join(lines)


def status(env: dict[str, str] | None = None) -> dict:
    env = _env(env)
    try:
        root, version, source = _locate(env) if enabled(env) else (None, DEFAULT_VERSION, "disabled")
        configured = root is not None
        skills = len(_select_skills(root, _mode(env))) if root else 0
        agents = len(_load_agents(root)) if root else 0
        instructions_bytes = 0
        if root:
            instructions_bytes = len(
                _read_text(root / ".opencode" / "instructions" / "INSTRUCTIONS.md")
            )
        return {
            "enabled": enabled(env),
            "configured": configured,
            "version": version,
            "source": source,
            "skills": skills,
            "agents": agents,
            "instructions_bytes": instructions_bytes,
            "state_root": str(state_root(env)),
        }
    except Exception as e:  # noqa: BLE001 - the status endpoint must never 500
        log.warning("ECC: status failed", exc_info=True)
        return {
            "enabled": enabled(env),
            "configured": False,
            "version": (env.get("KB_ECC_VERSION") or "").strip() or DEFAULT_VERSION,
            "source": "invalid",
            "skills": 0,
            "agents": 0,
            "instructions_bytes": 0,
            "state_root": str(state_root(env)),
            "error": str(e),
        }


# --------------------------------------------------------------------------- #
# Install / rollback
# --------------------------------------------------------------------------- #

_DOWNLOAD_URL = "https://registry.npmjs.org/ecc-universal/-/ecc-universal-{version}.tgz"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_extract(tarball: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tarball, "r:*") as tf:
        try:
            tf.extractall(dest, filter="data")
        except TypeError:  # Python < 3.12
            for member in tf.getmembers():
                name = member.name
                if name.startswith("/") or ".." in Path(name).parts or member.issym() or member.islnk():
                    raise ValueError(f"unsafe tar member: {name}")
            tf.extractall(dest)


def install(
    version: str | None = None,
    tarball: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """Install an ECC tarball (or download one) and mark it active."""
    env = _env(env)
    version = _validate_version((version or env.get("KB_ECC_VERSION") or DEFAULT_VERSION).strip())
    ecc_dir = state_root(env) / "ecc"
    versions_dir = ecc_dir / "versions"
    versions_dir.mkdir(parents=True, exist_ok=True)

    tmp_download: Path | None = None
    if tarball:
        src = Path(tarball).expanduser()
    else:
        url = _DOWNLOAD_URL.format(version=version)
        log.info("ECC: downloading %s", url)
        fd, tmp_name = tempfile.mkstemp(prefix="ecc-", suffix=".tgz")
        os.close(fd)
        tmp_download = Path(tmp_name)
        total = 0
        with urllib.request.urlopen(url, timeout=30) as resp, open(tmp_download, "wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise ValueError(
                        f"ECC tarball exceeds {MAX_DOWNLOAD_BYTES} bytes; refusing download"
                    )
                out.write(chunk)
        src = tmp_download

    staging: Path | None = None
    try:
        if src.stat().st_size > MAX_DOWNLOAD_BYTES:
            raise ValueError(
                f"ECC tarball exceeds {MAX_DOWNLOAD_BYTES} bytes; refusing to install"
            )
        digest = _sha256_file(src)
        expected = (env.get("KB_ECC_SHA256") or "").strip().lower()
        if not expected:
            expected = KNOWN_SHA256.get(version, "")
        if expected and digest.lower() != expected:
            raise ValueError(
                f"ECC tarball sha256 mismatch: expected {expected}, got {digest}"
            )

        # Extract and validate in a staging directory before touching the
        # installed version, so a bad tarball never destroys a working install.
        staging = Path(tempfile.mkdtemp(prefix=f".{version}-", dir=str(versions_dir)))
        _safe_extract(src, staging)
        package = staging / "package"
        if not _is_package(package):
            raise ValueError(f"ECC tarball has no package/VERSION: {src}")

        dest = versions_dir / version
        if dest.exists() or dest.is_symlink():
            backup = versions_dir / f".{version}.old-{os.getpid()}"
            if backup.exists() or backup.is_symlink():
                shutil.rmtree(backup, ignore_errors=True)
            dest.rename(backup)
            try:
                staging.rename(dest)
            except Exception:
                backup.rename(dest)
                raise
            shutil.rmtree(backup, ignore_errors=True)
        else:
            staging.rename(dest)
        staging = None
        package = dest / "package"

        previous = _active_version(ecc_dir)
        if previous and previous != version:
            (ecc_dir / "previous").write_text(previous + "\n", encoding="utf-8")

        (ecc_dir / "active").write_text(version + "\n", encoding="utf-8")
        (ecc_dir / "lock.json").write_text(
            json.dumps(
                {
                    "version": version,
                    "tarball_sha256": digest,
                    "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return package
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        if tmp_download is not None:
            tmp_download.unlink(missing_ok=True)


def rollback(env: dict[str, str] | None = None) -> Path:
    """Switch back to the version recorded in ``<state>/ecc/previous``."""
    env = _env(env)
    ecc_dir = state_root(env) / "ecc"
    try:
        previous = (ecc_dir / "previous").read_text(encoding="utf-8").strip()
    except OSError as e:
        raise ValueError("No ECC previous version recorded") from e
    if not previous:
        raise ValueError("No ECC previous version recorded")
    _validate_version(previous)
    package = ecc_dir / "versions" / previous / "package"
    if not _is_package(package):
        raise ValueError(f"Previous ECC version {previous} is not installed")
    current = _active_version(ecc_dir)
    if current and current != previous:
        (ecc_dir / "previous").write_text(current + "\n", encoding="utf-8")
    (ecc_dir / "active").write_text(previous + "\n", encoding="utf-8")
    return package


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage the ECC harness pack")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="show resolved pack status")
    p_install = sub.add_parser("install", help="install a pack version")
    p_install.add_argument("--version")
    p_install.add_argument("--tarball")
    sub.add_parser("rollback", help="revert to the previous version")
    args = parser.parse_args(argv)

    if args.command == "status":
        print(json.dumps(status(), indent=2))
        return 0
    if args.command == "install":
        package = install(version=args.version, tarball=args.tarball)
        print(f"Installed ECC pack at {package}")
        return 0
    if args.command == "rollback":
        package = rollback()
        print(f"Rolled back ECC pack to {package}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
