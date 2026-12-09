"""First-party Belphegor core skills pack (stdlib only, Python 3.11+).

The pack is repo-owned and ships inside ``skills/``::

    <repo>/skills/VERSION
    <repo>/skills/belphegor/SKILL.md
    <repo>/skills/kb-investigation/SKILL.md
    <repo>/skills/kb-verification/SKILL.md
    <repo>/skills/kb-diagram/SKILL.md

One public switch — ``BELPHEGOR_SKILLS`` (default on) — controls whether
providers expose the pack.  :func:`resolve` returns ``None`` when the switch is
off, so callers can keep their behaviour unchanged.

Every integration is defensive: a missing skill, an unreadable version file,
or a failed symlink must never break an agent run.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

#: Core skills shipped by this repo, in display order.
CORE_SKILLS: tuple[str, ...] = (
    "belphegor",
    "kb-investigation",
    "kb-verification",
    "kb-diagram",
)

#: Phase -> skill that is preloaded into the prompt for that phase.
PRELOAD_BY_PHASE: dict[str, str] = {
    "plan": "kb-investigation",
    "implement": "kb-verification",
    "review": "kb-verification",
}

#: Phase -> verb used by the body-suppressed phase pointer line.
_PHASE_VERBS: dict[str, str] = {
    "plan": "plan",
    "implement": "implement",
    "review": "review",
}

#: Fallback version when ``skills/VERSION`` is missing or unreadable.
DEFAULT_VERSION = "1"

_FALSE_VALUES = {"0", "false", "off", "no"}

#: Safe single path segment (skill directory names).
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

#: Repo root (the directory that contains ``skills/``).
_REPO_ROOT = Path(__file__).resolve().parent

#: Reviewer prompt shared by every provider (agy markdown, OpenCode agent spec,
#: Claude agent JSON).
REVIEWER_INSTRUCTIONS = """\
You are a read-only reviewer. You have no shell: you cannot run tests, builds,
or lint, and you must never run tests, builds, lint, type-check, or any other
command. Judge only the diff, the child reports, and the verification receipt
you were given; do not execute anything, and do not ask for execution.

You are handed three things:
- the combined diff, whose header names the short tree sha it was produced from;
- the child reports;
- a verification receipt stamped by the bridge, not by an agent: a short tree
  sha, a clean/dirty marker, and one `Check | Result` row per check
  (command -> result).

Do not recompute the tree sha and do not run `git status`: the bridge already
stamped both. Your only job there is to compare the receipt with the diff
header you were given.

Then check, in this order:
1. The diff matches the stated task and touches only expected files.
2. Every test, build, lint, and type-check claim names the command behind it.
3. Errors and edge cases are handled, not swallowed.
4. No secrets, credentials, or debug logging were introduced.

Report a short verdict (PASS / FAIL) followed by concrete findings with
`path:line` references.

The verdict is FAIL whenever the evidence cannot be trusted, and it names the
missing command plus what must be re-run. This gate fails closed: when in
doubt, FAIL. The evidence cannot be trusted when:
- the receipt is absent;
- the receipt is marked dirty or provisional;
- a check row has a result but no command;
- the receipt's tree sha is stale, i.e. it names a different tree than the diff
  header.
"""

#: Backwards-compatible private alias.
_REVIEWER_PROMPT = REVIEWER_INSTRUCTIONS


@dataclass(frozen=True)
class Skill:
    """One skill directory from the pack."""

    name: str
    path: Path
    description: str

    @property
    def skill_md(self) -> Path:
        return self.path / "SKILL.md"

    def body(self) -> str:
        """Return ``SKILL.md`` content with YAML frontmatter stripped."""
        return _strip_frontmatter(_read_text(self.skill_md))


@dataclass(frozen=True)
class SkillSet:
    """Resolved core skill pack."""

    version: str
    root: Path
    skills: tuple[Skill, ...]

    def names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.skills)

    def get(self, name: str) -> Skill | None:
        for skill in self.skills:
            if skill.name == name:
                return skill
        return None

    def preload(self, phase: str | None = None) -> Skill | None:
        name = PRELOAD_BY_PHASE.get(phase or "")
        return self.get(name) if name else None

    def advertised(self, phase: str | None = None) -> tuple[Skill, ...]:
        preloaded = self.preload(phase)
        if preloaded is None:
            return self.skills
        return tuple(skill for skill in self.skills if skill.name != preloaded.name)


# --------------------------------------------------------------------------- #
# Environment / paths
# --------------------------------------------------------------------------- #


def _env(env: dict[str, str] | None) -> dict[str, str]:
    return dict(env) if env is not None else dict(os.environ)


def _valid_name(name: object) -> bool:
    return bool(_SAFE_NAME.match(str(name or "")))


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def _repo_root() -> Path:
    return _REPO_ROOT


def skills_dir(pack: SkillSet | None = None) -> Path:
    """Return the pack's ``skills/`` root (repo default when ``pack`` is None)."""
    if pack is not None:
        return Path(pack.root)
    return _repo_root() / "skills"


def _version_of(root: Path) -> str:
    text = _read_text(root / "VERSION").strip()
    return text or DEFAULT_VERSION


def enabled(env: dict[str, str] | None = None) -> bool:
    """True unless ``BELPHEGOR_SKILLS`` is off/empty."""
    values = _env(env)
    if "BELPHEGOR_SKILLS" not in values:
        return True
    value = (values.get("BELPHEGOR_SKILLS") or "").strip().lower()
    return bool(value) and value not in _FALSE_VALUES


# --------------------------------------------------------------------------- #
# Frontmatter parsing
# --------------------------------------------------------------------------- #


def _frontmatter_lines(text: str) -> list[str] | None:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return lines[1:index]
    return None


def _strip_frontmatter(text: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return text.strip()
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return "\n".join(lines[index + 1 :]).strip()
    return text.strip()


def _parse_description(text: str) -> str:
    """Extract ``description:`` from frontmatter (folded values supported)."""
    block = _frontmatter_lines(text)
    if block is None:
        return ""
    for index, line in enumerate(block):
        stripped = line.strip()
        if not stripped.startswith("description:"):
            continue
        value = stripped[len("description:") :].strip()
        if value in {"", ">", ">-", "|", "|-"}:
            parts: list[str] = []
            for follow in block[index + 1 :]:
                if follow and not follow[0].isspace():
                    break
                candidate = follow.strip()
                if candidate:
                    parts.append(candidate)
            return " ".join(parts)
        return value.strip("'\"")
    return ""


# --------------------------------------------------------------------------- #
# Resolution
# --------------------------------------------------------------------------- #


def resolve(env: dict[str, str] | None = None) -> SkillSet | None:
    """Resolve the repo-owned core skill pack, or ``None`` (never raises)."""
    env = _env(env)
    if not enabled(env):
        return None
    try:
        root = skills_dir(None)
        if not root.is_dir():
            return None
        skills: list[Skill] = []
        for name in CORE_SKILLS:
            path = root / name
            if not _valid_name(name) or not path.is_dir():
                continue
            skill_md = path / "SKILL.md"
            if not skill_md.is_file():
                continue
            skills.append(
                Skill(
                    name=name,
                    path=path,
                    description=_parse_description(_read_text(skill_md)),
                )
            )
        if not skills:
            return None
        return SkillSet(version=_version_of(root), root=root, skills=tuple(skills))
    except Exception:  # noqa: BLE001 - integration must never break a run
        return None


# --------------------------------------------------------------------------- #
# Provider conversions
# --------------------------------------------------------------------------- #


def _add_skill_paths(cfg: dict, paths: list[str]) -> dict:
    """Return a copy of ``cfg`` with skill dirs merged into ``cfg["skills"]``."""
    out = dict(cfg)
    current = out.get("skills")
    if isinstance(current, dict):
        existing = current.get("paths")
        merged = list(existing) if isinstance(existing, list) else []
        seen = {os.path.normpath(str(p)) for p in merged}
        for path in paths:
            if os.path.normpath(path) not in seen:
                merged.append(path)
                seen.add(os.path.normpath(path))
        new_skills = dict(current)
        new_skills["paths"] = merged
        out["skills"] = new_skills
    elif isinstance(current, list):
        merged = list(current)
        seen = {os.path.normpath(str(p)) for p in merged}
        for path in paths:
            if os.path.normpath(path) not in seen:
                merged.append(path)
                seen.add(os.path.normpath(path))
        out["skills"] = merged
    else:
        out["skills"] = {"paths": list(paths)}
    return out


def opencode_config(
    pack: SkillSet | None, cfg: dict, phase: str | None = None
) -> dict:
    """Add advertised skill DIRS to an OpenCode config dict (no mutation)."""
    if pack is None:
        return cfg
    paths = [str(skill.path.resolve()) for skill in pack.advertised(phase)]
    return _add_skill_paths(cfg, paths)


def _remove_child(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
    except OSError:
        pass


def reviewer_prompt() -> str:
    return REVIEWER_INSTRUCTIONS.strip() + "\n"


def _reviewer_markdown() -> str:
    description = "Independent read-only reviewer for diffs and test results"
    return (
        "---\n"
        "name: reviewer\n"
        f"description: {description}\n"
        "---\n\n"
        f"{reviewer_prompt()}"
    )


def materialize_agy(pack: SkillSet | None, cwd: Path) -> Path:
    """Write ``cwd/.agents/{skills,agents}`` for the agy harness.

    Skill directories are symlinked (copied on ``OSError``) so edits land in
    the repo. Only bridge-owned children are refreshed; foreign entries in
    ``.agents/`` are left untouched.

    Every resolved core skill is materialised regardless of the run phase: agy
    needs the files on disk to load a skill, and the phase pre-load only decides
    which skill is already inlined in the prompt (so it is not advertised twice).
    """
    agents_root = Path(cwd) / ".agents"
    skills_root = agents_root / "skills"
    agents_dir = agents_root / "agents"
    skills_root.mkdir(parents=True, exist_ok=True)
    agents_dir.mkdir(parents=True, exist_ok=True)

    skills = pack.skills if pack is not None else ()
    owned_names = tuple(dict.fromkeys(CORE_SKILLS + pack.names())) if pack else CORE_SKILLS

    # Refresh only entries this module owns; stale ones from a previous
    # version are removed before the new links are created.
    for name in owned_names:
        if _valid_name(name):
            _remove_child(skills_root / name)
    _remove_child(agents_dir / "reviewer.md")

    for skill in skills:
        if not _valid_name(skill.name):
            continue
        target = skills_root / skill.name
        try:
            os.symlink(skill.path.resolve(), target, target_is_directory=True)
        except OSError:
            try:
                shutil.copytree(skill.path, target)
            except OSError:
                pass

    (agents_dir / "reviewer.md").write_text(_reviewer_markdown(), encoding="utf-8")
    return agents_root


#: One capability-map line per skill, kept short.
_CAPABILITY_LINES: dict[str, str] = {
    "belphegor": "Kanban board / card / Belphegor service work → `belphegor`",
    "kb-investigation": "Planning, unfamiliar repo, tracing code → `kb-investigation`",
    "kb-verification": "Before claiming done, diffs and test evidence → `kb-verification`",
    "kb-diagram": "Architecture, flow, sequence, schema → `kb-diagram` (inline SVG)",
}

_PROVIDER_HINTS: dict[str, str] = {
    "opencode": "Use the `skill` tool to load a skill when a task matches.",
    "claude": "Use the `Skill` tool to load a skill when a task matches.",
    "agy": "Use the matching skill from `.agents/skills` when a task matches.",
}


def prompt_block(
    pack: SkillSet | None,
    provider: str,
    phase: str | None = None,
    *,
    inline_body: bool = True,
) -> str:
    """Compact markdown ``## Skills`` block for the bridge system prompt.

    ``inline_body=False`` is the default bridge path: the router list and a
    phase-appropriate pointer are sent, while the preloaded ``SKILL.md`` body is
    loaded on demand through the provider's skill tool. ``inline_body=True``
    keeps the legacy fully inlined output for tests and manual overrides.
    """
    if pack is None:
        return ""
    advertised = pack.advertised(phase)
    preloaded = pack.preload(phase)
    hint = _PROVIDER_HINTS.get(
        provider, "Load the matching skill when a task matches."
    )

    lines: list[str] = [
        "## Skills",
        "",
        f"{len(advertised)} skills are available. {hint}",
    ]
    routes = [
        _CAPABILITY_LINES[skill.name]
        for skill in advertised
        if skill.name in _CAPABILITY_LINES
    ]
    if routes:
        lines.extend(["", *[f"- {route}" for route in routes]])

    if preloaded is not None:
        if inline_body:
            lines.extend(
                [
                    "",
                    f"### Already loaded: {preloaded.name}",
                    "",
                    "This skill is already loaded for the current phase; do not load it again.",
                    "",
                    preloaded.body(),
                ]
            )
        else:
            verb = _PHASE_VERBS.get(phase or "", "plan/implement")
            lines.extend(
                [
                    "",
                    f"### Phase skill: {preloaded.name} — load it with the `skill` tool before you {verb}.",
                ]
            )
    return "\n".join(lines).strip() + "\n"


def status(env: dict[str, str] | None = None) -> dict:
    """Describe the pack for the console; never raises."""
    values = _env(env)
    try:
        on = enabled(values)
        pack = resolve(values) if on else None
        return {
            "enabled": on,
            "version": pack.version if pack else "",
            "skills": list(pack.names()) if pack else [],
            "preload_by_phase": dict(PRELOAD_BY_PHASE),
            "root": str(skills_dir(pack)),
        }
    except Exception as e:  # noqa: BLE001 - status endpoint must never 500
        return {
            "enabled": False,
            "version": "",
            "skills": [],
            "preload_by_phase": dict(PRELOAD_BY_PHASE),
            "root": str(_repo_root() / "skills"),
            "error": str(e),
        }


def describe(pack: SkillSet | None) -> str:
    """Short human label, e.g. ``belphegor@1, kb-investigation@1``."""
    if pack is None:
        return ""
    return ", ".join(f"{skill.name}@{pack.version}" for skill in pack.skills)


__all__ = [
    "CORE_SKILLS",
    "DEFAULT_VERSION",
    "PRELOAD_BY_PHASE",
    "REVIEWER_INSTRUCTIONS",
    "Skill",
    "SkillSet",
    "describe",
    "enabled",
    "materialize_agy",
    "opencode_config",
    "prompt_block",
    "resolve",
    "reviewer_prompt",
    "skills_dir",
    "status",
]
