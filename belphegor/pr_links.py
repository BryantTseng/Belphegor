"""Persisted pull-request links for kanban tasks.

PR links are *data*: every link discovered from an agent reply or from the
GitHub CLI is persisted in a per-task sidecar
(``<REPORTS_DIR>/<task_id>.prs.json``) so later runs, the board reconcile loop,
and the console can all agree on which PRs belong to a card.

Design notes
------------
* URLs are host-agnostic: ``github.com`` and GitHub Enterprise hosts are both
  recognized, with or without a GHES path prefix.
* Deduplication is by *exact normalized URL* only.  Matching bare prose
  (``see PR #5``) never suppresses a canonical announcement.
* The module is intentionally decoupled from :mod:`belphegor.workspace` to keep
  the import graph acyclic; ``workspace`` imports this module, never the other
  way around.  ``runtime`` is only read lazily at call time so tests can patch
  ``runtime.REPORTS_DIR``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from belphegor import runtime

log = logging.getLogger("bridge")

# ---------------------------------------------------------------------------
# URL parsing / normalization
# ---------------------------------------------------------------------------

# Any http(s) token; validation happens in ``normalize_pr_url`` so prose
# punctuation (``(url),`` ``<url>``) is handled consistently.
_CANDIDATE_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)

# Matches ``[/prefix/]<owner>/<repo>/pull/<number>``; the prefix keeps GHES
# installations hosted under a sub-path working.
_PR_PATH_RE = re.compile(
    r"^(?P<prefix>/(?:[^/]+/)*?)(?P<owner>[^/]+)/(?P<repo>[^/]+)/pull/(?P<number>\d+)/?$"
)

_TRAILING_PUNCT = ".,;:!?)]}>\"'`"

# Marker used by ``workspace.announce_pr_links`` for canonical comments.
CANONICAL_PR_COMMENT_RE = re.compile(r"🔗\s*Pull request:\s*(\S+)", re.IGNORECASE)

_SECRET_RE = re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
_TOKEN_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")

GH_TIMEOUT_SECONDS = 30
GH_LIMIT = 100
RETRY_DELAY_SECONDS = 0.5
PR_SYNC_INTERVAL = int(runtime.ENV.get("BELPHEGOR_PR_SYNC_INTERVAL", "900"))


def parse_pr_url(url: str) -> dict[str, str] | None:
    """Return ``{host, owner, repo, number, url}`` for a pull-request URL, else ``None``."""
    raw = (url or "").strip().strip("<>`'\"(")
    raw = raw.rstrip(_TRAILING_PUNCT)
    if not raw:
        return None
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    match = _PR_PATH_RE.match(parts.path)
    if not match:
        return None
    host = parts.netloc.rsplit("@", 1)[-1].lower()
    owner = match.group("owner")
    repo = match.group("repo")
    if repo.lower().endswith(".git"):
        repo = repo[: -len(".git")]
    prefix = match.group("prefix")
    number = str(int(match.group("number")))
    normalized = f"{parts.scheme.lower()}://{host}{prefix}{owner}/{repo}/pull/{number}"
    return {"host": host, "owner": owner, "repo": repo, "number": number, "url": normalized}


def normalize_pr_url(url: str) -> str | None:
    """Normalize a PR URL (strip query/fragment/trailing punctuation) or ``None``."""
    parsed = parse_pr_url(url)
    return parsed["url"] if parsed else None


def find_pr_urls(text: str) -> list[str]:
    """Return unique normalized PR URLs found anywhere in ``text`` (order preserved)."""
    out: list[str] = []
    seen: set[str] = set()
    for match in _CANDIDATE_URL_RE.finditer(text or ""):
        normalized = normalize_pr_url(match.group(0))
        if normalized and normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return out


def pr_repo(url: str) -> str:
    """Return ``owner/repo`` for a PR URL (``""`` when it is not a PR URL)."""
    parsed = parse_pr_url(url)
    return f"{parsed['owner']}/{parsed['repo']}" if parsed else ""


# ---------------------------------------------------------------------------
# Link dict helpers
# ---------------------------------------------------------------------------

def _iso(moment: datetime | None = None) -> str:
    moment = moment or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _new_link(
    url: str,
    *,
    repo: str = "",
    branch: str = "",
    state: str = "",
    source: str = "gh",
    first_seen_at: datetime | None = None,
    announced: bool = False,
) -> dict[str, Any]:
    link: dict[str, Any] = {
        "url": url,
        "repo": repo,
        "branch": branch,
        "state": state,
        "source": source,
        "first_seen_at": _iso(first_seen_at),
        "announced": announced,
    }
    parsed = parse_pr_url(url)
    if parsed:
        link["number"] = int(parsed["number"])
    return link


def _earliest(left: str | None, right: str | None) -> str | None:
    if not left:
        return right
    if not right:
        return left
    ld, rd = _parse_iso(left), _parse_iso(right)
    if ld and rd:
        return left if ld <= rd else right
    return left


def merge_links(*groups: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Merge link dicts, deduping by normalized URL and preserving earliest sighting."""
    merged: dict[str, dict[str, Any]] = {}
    for group in groups:
        for link in group or []:
            if not isinstance(link, Mapping):
                continue
            url = normalize_pr_url(str(link.get("url") or ""))
            if not url:
                continue
            base = {
                "url": url,
                "repo": str(link.get("repo") or ""),
                "branch": str(link.get("branch") or ""),
                "state": str(link.get("state") or ""),
                "source": str(link.get("source") or "gh"),
                "first_seen_at": str(link.get("first_seen_at") or _iso()),
                "announced": bool(link.get("announced", False)),
            }
            number = link.get("number")
            if number not in (None, ""):
                try:
                    base["number"] = int(number)
                except (TypeError, ValueError):
                    base["number"] = number
            current = merged.get(url)
            if current is None:
                merged[url] = base
                continue
            for key in ("repo", "branch", "state", "source"):
                if base.get(key):
                    current[key] = base[key]
            if "number" in base:
                current["number"] = base["number"]
            current["first_seen_at"] = _earliest(
                current.get("first_seen_at"), base.get("first_seen_at")
            ) or _iso()
            current["announced"] = bool(current.get("announced")) or bool(base.get("announced"))
    return list(merged.values())


# ---------------------------------------------------------------------------
# Sidecar persistence
# ---------------------------------------------------------------------------

def _sidecar_path(task_id: str) -> Path:
    return Path(runtime.REPORTS_DIR) / f"{task_id}.prs.json"


def _coerce_state(payload: Any, task_id: str) -> dict[str, Any]:
    links: list[Any] = []
    last_checked_at = None
    last_error = None
    if isinstance(payload, list):
        # Legacy sidecar: a bare list of links that were already announced.
        links = [
            {**link, "announced": True}
            if isinstance(link, dict) and "announced" not in link
            else link
            for link in payload
        ]
    elif isinstance(payload, dict):
        raw_links = payload.get("links")
        if isinstance(raw_links, list):
            links = raw_links
        last_checked_at = payload.get("last_checked_at")
        last_error = payload.get("last_error")
    return {
        "task_id": task_id,
        "links": merge_links(links),
        "last_checked_at": last_checked_at if isinstance(last_checked_at, str) else None,
        "last_error": last_error if isinstance(last_error, str) else None,
    }


def load_pr_link_state(task_id: str) -> dict[str, Any]:
    """Load the sidecar state, tolerating both list (legacy) and dict payloads."""
    path = _sidecar_path(task_id)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _coerce_state(None, task_id)
    except (OSError, json.JSONDecodeError, TypeError):
        log.warning("task %s: unreadable PR link sidecar %s", task_id, path, exc_info=True)
        return _coerce_state(None, task_id)
    return _coerce_state(payload, task_id)


def load_pr_links(task_id: str) -> list[dict[str, Any]]:
    """Return the persisted PR links for ``task_id`` (empty when absent)."""
    return load_pr_link_state(task_id)["links"]


def _write_state(task_id: str, state: Mapping[str, Any]) -> Path:
    path = _sidecar_path(task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "task_id": task_id,
        "links": list(state.get("links") or []),
        "last_checked_at": state.get("last_checked_at"),
        "last_error": state.get("last_error"),
        "updated_at": _iso(),
    }
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def save_pr_links(task_id: str, links: Iterable[Mapping[str, Any]]) -> Path:
    """Persist ``links`` (merged with what is already stored) atomically at mode 0600."""
    state = load_pr_link_state(task_id)
    state["links"] = merge_links(state["links"], links)
    return _write_state(task_id, state)


def save_pr_link_state(
    task_id: str,
    links: Iterable[Mapping[str, Any]],
    *,
    last_checked_at: str | None = None,
    last_error: str | None = None,
) -> Path:
    """Persist links plus reconcile-throttle metadata."""
    state = load_pr_link_state(task_id)
    state["links"] = merge_links(state["links"], links)
    if last_checked_at is not None:
        state["last_checked_at"] = last_checked_at
    state["last_error"] = last_error
    return _write_state(task_id, state)


# ---------------------------------------------------------------------------
# GitHub CLI plumbing
# ---------------------------------------------------------------------------

def _secret_values(env: Mapping[str, str] | None) -> list[str]:
    values = []
    for key in _TOKEN_KEYS:
        value = (env or {}).get(key)
        if isinstance(value, str) and len(value) >= 8:
            values.append(value)
    return values


def _redact(text: str, env: Mapping[str, str] | None = None) -> str:
    out = _SECRET_RE.sub("***", text or "")
    for secret in _secret_values(env):
        out = out.replace(secret, "***")
    return out.strip()[:300]


def _gh_env(env: Mapping[str, str] | None) -> dict[str, str]:
    proc_env = dict(os.environ)
    for key in (*_TOKEN_KEYS, "GH_HOST"):
        value = (env or {}).get(key)
        if value:
            proc_env[key] = str(value)
    return proc_env


def _run(cmd: Sequence[str], cwd: Path, env: Mapping[str, str] | None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=GH_TIMEOUT_SECONDS,
        env=_gh_env(env),
    )


def _parse_remote_url(remote: str) -> dict[str, str] | None:
    """Parse an ssh/https git remote URL into ``{host, owner, repo, slug}``."""
    raw = (remote or "").strip()
    if not raw:
        return None
    host = ""
    path = ""
    if "://" in raw:
        parts = urllib.parse.urlsplit(raw)
        host = parts.netloc.rsplit("@", 1)[-1]
        path = parts.path
    elif re.match(r"^[^/@\s]+@[^:\s]+:", raw):
        host, _, path = raw.partition(":")
        host = host.split("@", 1)[-1]
    elif raw.startswith("/"):
        return None
    else:
        return None
    segments = [seg for seg in path.strip("/").split("/") if seg]
    if len(segments) < 2:
        return None
    repo = segments[-1]
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    owner = segments[-2]
    if not host or not owner or not repo:
        return None
    return {"host": host.lower(), "owner": owner, "repo": repo, "slug": f"{owner}/{repo}"}


def detect_repo_slug(cwd: Path | str, env: Mapping[str, str] | None = None) -> dict[str, str] | None:
    """Return ``{host, owner, repo, slug}`` for the repo at ``cwd`` (origin first)."""
    cwd = Path(cwd)
    try:
        res = _run(["git", "-C", str(cwd), "config", "--get", "remote.origin.url"], cwd, env)
        if res.returncode == 0 and res.stdout.strip():
            parsed = _parse_remote_url(res.stdout.strip())
            if parsed:
                return parsed
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        res = _run(
            ["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
            cwd,
            env,
        )
        if res.returncode == 0 and res.stdout.strip():
            slug = res.stdout.strip()
            owner, _, repo = slug.partition("/")
            if owner and repo:
                return {"host": "github.com", "owner": owner, "repo": repo, "slug": slug}
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _repo_arg(info: Mapping[str, str]) -> str:
    host = str(info.get("host") or "").lower()
    slug = str(info.get("slug") or "")
    if host and host not in ("github.com", "www.github.com"):
        return f"{host}/{slug}"
    return slug


def _remotes(cwd: Path, env: Mapping[str, str] | None) -> dict[str, dict[str, str]]:
    """Map remote name -> parsed GitHub repo info (best effort)."""
    out: dict[str, dict[str, str]] = {}
    try:
        res = _run(["git", "-C", str(cwd), "remote", "-v"], cwd, env)
    except (OSError, subprocess.TimeoutExpired):
        return out
    if res.returncode != 0:
        return out
    for line in res.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        name, url = fields[0], fields[1]
        if name in out:
            continue
        parsed = _parse_remote_url(url)
        if parsed:
            out[name] = parsed
    return out


def _current_branch(cwd: Path, env: Mapping[str, str] | None = None) -> str | None:
    try:
        res = _run(["git", "-C", str(cwd), "rev-parse", "--abbrev-ref", "HEAD"], cwd, env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    branch = res.stdout.strip() if res.returncode == 0 else ""
    if not branch or branch == "HEAD":
        return None
    return branch


def _expected_task_branches(cwd: Path, task_id: str, env: Mapping[str, str] | None = None) -> list[str]:
    """Return local branches that may carry this task's PR.

    Slug branch names no longer embed the card id, so a bare `<slug>` /
    `<slug>-<n>` ref is ambiguous: another card with the same title may own it.
    Candidates therefore come from `git worktree list --porcelain`, and only a
    worktree whose *path* contains this card's full id
    (`...-task-<task_id>-...`) qualifies — this also covers the repo itself
    when it is the task directory. Legacy `kanban/<id-tail>...` refs are still
    matched so older cards keep resolving their PRs. Never raises.
    """
    marker = f"-task-{task_id}-" if task_id else ""
    short = task_id[-6:] if len(task_id) > 6 else task_id
    legacy_prefix = f"kanban/{short}" if short else ""
    branches: list[str] = []

    if marker:
        try:
            res = _run(
                ["git", "-C", str(cwd), "worktree", "list", "--porcelain"], cwd, env
            )
        except (OSError, subprocess.TimeoutExpired):
            res = None
        if res is not None and res.returncode == 0:
            worktree_path = ""
            for line in res.stdout.splitlines():
                if line.startswith("worktree "):
                    worktree_path = line[len("worktree "):]
                elif line.startswith("branch "):
                    ref = line[len("branch "):].strip()
                    name = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
                    if name and name != "HEAD" and marker in worktree_path:
                        branches.append(name)
                    worktree_path = ""
                elif not line.strip():
                    worktree_path = ""

    if legacy_prefix:
        try:
            res = _run(
                ["git", "-C", str(cwd), "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
                cwd,
                env,
            )
        except (OSError, subprocess.TimeoutExpired):
            res = None
        if res is not None and res.returncode == 0:
            branches.extend(
                name
                for name in (line.strip() for line in res.stdout.splitlines())
                if name and name.startswith(legacy_prefix)
            )

    return _dedupe(branches)


def _parse_gh_rows(
    stdout: str, *, fallback_branch: str
) -> tuple[list[dict[str, Any]], str | None]:
    text = (stdout or "").strip()
    if not text:
        return [], None
    try:
        rows = json.loads(text)
    except json.JSONDecodeError:
        # Tolerate older/plain `gh ... -q .[].url` style output.
        urls = find_pr_urls(text)
        return [{"url": u, "headRefName": fallback_branch, "state": ""} for u in urls], (
            None if urls else "unparseable JSON from gh pr list"
        )
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return [], "unexpected JSON from gh pr list"
    return rows, None


def _query_prs(
    cwd: Path,
    branch: str,
    *,
    repo_info: Mapping[str, str],
    head: str | None = None,
    limit: int = GH_LIMIT,
    env: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run ``gh pr list`` for one branch; retry once, returning actionable errors."""
    branch = (branch or "").strip()
    if not branch or branch == "HEAD":
        return [], []
    head = (head or branch).strip()
    repo_arg = _repo_arg(repo_info)
    cmd = [
        "gh",
        "pr",
        "list",
        "--repo",
        repo_arg,
        "--head",
        head,
        "--state",
        "all",
        "--json",
        "url,headRefName,state,createdAt",
        "--limit",
        str(limit),
    ]
    last_error = ""
    for attempt in range(2):
        try:
            res = _run(cmd, cwd, env)
        except FileNotFoundError:
            return [], ["gh CLI not found; install `gh` to sync pull requests"]
        except subprocess.TimeoutExpired:
            last_error = f"timed out after {GH_TIMEOUT_SECONDS}s"
        except OSError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        else:
            if res.returncode == 0:
                rows, parse_error = _parse_gh_rows(res.stdout, fallback_branch=branch)
                if parse_error:
                    return [], [f"gh pr list {repo_arg} --head {head}: {parse_error}"]
                return rows, []
            detail = _redact(res.stderr or res.stdout, env)
            last_error = f"exit {res.returncode}" + (f": {detail}" if detail else "")
        if attempt == 0:
            time.sleep(RETRY_DELAY_SECONDS)
    return [], [f"gh pr list {repo_arg} --head {head} failed ({last_error})"]


def _rows_to_links(
    rows: Iterable[Mapping[str, Any]],
    *,
    repo: str,
    fallback_branch: str,
    source: str = "gh",
    first_seen_at: datetime | None = None,
    announced: bool = False,
) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        url = normalize_pr_url(str(row.get("url") or ""))
        if not url:
            continue
        links.append(
            _new_link(
                url,
                repo=repo,
                branch=str(row.get("headRefName") or fallback_branch or ""),
                state=str(row.get("state") or "").lower(),
                source=source,
                first_seen_at=first_seen_at,
                announced=announced,
            )
        )
    return merge_links(links)


def list_branch_prs(
    cwd: Path | str,
    branch: str,
    *,
    repo: str | None = None,
    limit: int = GH_LIMIT,
    env: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return ``(links, errors)`` for ``branch`` using ``gh pr list``."""
    cwd = Path(cwd)
    if not branch or branch == "HEAD":
        return [], []
    if repo:
        slug = repo.strip().strip("/")
        segments = slug.split("/")
        repo_info = {
            "host": segments[0] if len(segments) >= 3 else "github.com",
            "owner": segments[-2],
            "repo": segments[-1],
            "slug": "/".join(segments[-2:]),
        }
    else:
        repo_info = detect_repo_slug(cwd, env)  # type: ignore[assignment]
        if not repo_info:
            return [], [f"{cwd}: could not detect a GitHub repo (no usable origin remote)"]
    rows, errors = _query_prs(cwd, branch, repo_info=repo_info, limit=limit, env=env)
    links = _rows_to_links(rows, repo=repo_info["slug"], fallback_branch=branch)
    return links, errors


# ---------------------------------------------------------------------------
# Discovery during a run
# ---------------------------------------------------------------------------

def _dedupe(values: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        value = (value or "").strip()
        if value and value != "HEAD" and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _workspace_targets(
    repo_ctx: Mapping[str, Any] | None,
    cwd: Path | None,
    task_id: str,
    env: Mapping[str, str] | None,
) -> list[tuple[Path, list[str]]]:
    """Build ``(path, candidate-branches)`` pairs from repo ctx + live git state."""
    entries: list[tuple[Path, str | None]] = []
    if repo_ctx:
        repos = repo_ctx.get("repos") or []
        if repos:
            for entry in repos:
                raw_path = entry.get("worktree") or entry.get("repo_path")
                if raw_path:
                    entries.append((Path(raw_path), entry.get("branch")))
        else:
            entries.append((cwd or Path(str(repo_ctx.get("repo_path") or ".")), repo_ctx.get("branch")))
    if not entries and cwd is not None:
        entries.append((cwd, None))

    if cwd is not None and cwd.is_dir() and not (cwd / ".git").exists():
        # Multi-repo umbrella without its own .git: each sub-directory is a repo.
        for sub in sorted(cwd.iterdir()):
            if sub.is_dir() and (sub / ".git").exists():
                entries.append((sub, None))

    targets: list[tuple[Path, list[str]]] = []
    for path, ctx_branch in entries:
        if not path.is_dir():
            continue
        branches = _dedupe(
            [
                _current_branch(path, env) or "",
                str(ctx_branch or ""),
                *_expected_task_branches(path, task_id, env),
            ]
        )
        if branches:
            targets.append((path, branches))
    return targets


def _candidate_queries(
    path: Path,
    branches: Sequence[str],
    env: Mapping[str, str] | None,
) -> list[tuple[dict[str, str], str, str]]:
    """Return ``(repo_info, branch, head-spec)`` rows, including fork/upstream heads."""
    primary = detect_repo_slug(path, env)
    if not primary:
        return []
    remotes = _remotes(path, env)
    upstream = remotes.get("upstream")
    # A remote named ``upstream`` is the base repo, not a fork head.
    fork_owners = {
        info["owner"]
        for name, info in remotes.items()
        if name != "upstream" and info.get("owner") and info["owner"] != primary["owner"]
    }
    queries: list[tuple[dict[str, str], str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(info: Mapping[str, str], branch: str, head: str) -> None:
        key = (_repo_arg(info), branch, head)
        if key not in seen:
            seen.add(key)
            queries.append((dict(info), branch, head))

    for branch in branches:
        add(primary, branch, branch)
        for owner in sorted(fork_owners):
            add(primary, branch, f"{owner}:{branch}")
        if upstream and upstream.get("slug") and upstream["slug"] != primary["slug"]:
            add(upstream, branch, f"{primary['owner']}:{branch}")
            add(upstream, branch, branch)
    return queries


def collect_pr_links(
    task_id: str,
    repo_ctx: Mapping[str, Any] | None,
    cwd: Path | str | None,
    reply: str,
    *,
    started_at: datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Discover PR links from ``reply`` and candidate branches.

    Returns ``(links, errors)``.  Errors are short, actionable strings (tokens
    redacted) so a caller can surface them instead of silently reporting "no
    PRs".
    """
    cwd_path = Path(cwd) if cwd else None
    links: list[dict[str, Any]] = []
    errors: list[str] = []

    for url in find_pr_urls(reply or ""):
        links.append(
            _new_link(
                url,
                repo=pr_repo(url),
                source="reply",
                first_seen_at=started_at,
            )
        )

    targets = _workspace_targets(repo_ctx, cwd_path, task_id, env)
    if not targets:
        errors.append("no workspace/branch available to query for pull requests")

    for path, branches in targets:
        queries = _candidate_queries(path, branches, env)
        if not queries:
            errors.append(f"{path}: could not detect a GitHub repo (no usable origin remote)")
            continue
        for repo_info, branch, head in queries:
            rows, query_errors = _query_prs(
                path, branch, repo_info=repo_info, head=head, env=env
            )
            errors.extend(query_errors)
            links.extend(
                _rows_to_links(
                    rows,
                    repo=repo_info["slug"],
                    fallback_branch=branch,
                    source="gh",
                    first_seen_at=started_at,
                )
            )

    return merge_links(links), errors


# ---------------------------------------------------------------------------
# Late / manual PR reconciliation
# ---------------------------------------------------------------------------

def _infer_cwd(task_id: str) -> Path | None:
    tasks_root = Path(runtime.TASKS_ROOT)
    patterns = (f"*task-{task_id}-*", f"*task-{task_id}", f"task-{task_id}*")
    for pattern in patterns:
        for candidate in sorted(tasks_root.glob(pattern)):
            if candidate.is_dir():
                return candidate
    return None


def should_sync(
    task_id: str,
    *,
    now: datetime | None = None,
    interval: int | None = None,
    state: Mapping[str, Any] | None = None,
) -> bool:
    """Return ``True`` when the task's PR links are due for a reconcile check."""
    interval = PR_SYNC_INTERVAL if interval is None else int(interval)
    state = state if state is not None else load_pr_link_state(task_id)
    last = _parse_iso(state.get("last_checked_at"))
    if last is None:
        return True
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return (current - last).total_seconds() >= interval


def sync_pr_links(
    task_id: str,
    repo_ctx: Mapping[str, Any] | None = None,
    cwd: Path | str | None = None,
    *,
    force: bool = False,
    env: Mapping[str, str] | None = None,
    now: datetime | None = None,
    interval: int | None = None,
) -> list[dict[str, Any]]:
    """Pick up late/manual PRs for ``task_id`` and persist them.

    Throttled by ``PR_SYNC_INTERVAL`` (``BELPHEGOR_PR_SYNC_INTERVAL``); pass
    ``force=True`` to bypass.  Never raises: failures are recorded in the
    sidecar's ``last_error`` and the existing links are returned.
    """
    state = load_pr_link_state(task_id)
    if not force and not should_sync(task_id, now=now, interval=interval, state=state):
        return state["links"]

    current = now or datetime.now(timezone.utc)
    cwd_path = Path(cwd) if cwd else _infer_cwd(task_id)
    links: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        if cwd_path is None:
            errors.append("no task workspace found for PR sync")
        else:
            links, errors = collect_pr_links(
                task_id, repo_ctx, cwd_path, "", started_at=current, env=env
            )
    except Exception as exc:  # reconcile-loop safety: record, never raise
        log.warning("task %s: PR link sync failed", task_id, exc_info=True)
        errors = [f"{type(exc).__name__}: {exc}"]

    merged = merge_links(state["links"], links)
    try:
        save_pr_link_state(
            task_id,
            merged,
            last_checked_at=_iso(current),
            last_error="; ".join(errors) or None,
        )
    except Exception:
        log.warning("task %s: saving PR link sync state failed", task_id, exc_info=True)
    return merged


def sync_stale_pr_links(
    tasks: Iterable[Any],
    *,
    now: datetime | None = None,
    interval: int | None = None,
    force: bool = False,
    bucket_of: Callable[[Any], str | None] | None = None,
    cwd_of: Callable[[Any], Path | None] | None = None,
    repo_ctx_of: Callable[[Any], Mapping[str, Any] | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Reconcile helper: sync PR links for active, due tasks; never raises.

    Done cards and parked backlog cards are skipped.  Pass
    ``bucket_of`` (e.g. ``runtime.BOARD.current_bucket``) to honor those
    buckets without paying for a board lookup on every reconcile tick.
    Pending/Need Action/Doing stay eligible so late or manually opened PRs are
    still picked up after a run has finished.
    """
    skip_buckets = {"done", runtime.BUCKET_BACKLOG}
    results: dict[str, list[dict[str, Any]]] = {}
    for task in tasks or []:
        task_id = str(getattr(task, "id", "") or "")
        if not task_id or getattr(task, "done", False):
            continue
        try:
            if not force and not should_sync(task_id, now=now, interval=interval):
                continue
            if bucket_of is not None:
                bucket = (bucket_of(task) or "").strip().lower()
                if bucket in skip_buckets:
                    continue
            cwd = cwd_of(task) if cwd_of is not None else _infer_cwd(task_id)
            repo_ctx = repo_ctx_of(task) if repo_ctx_of is not None else None
            if cwd is None and repo_ctx is None:
                continue
            results[task_id] = sync_pr_links(
                task_id,
                repo_ctx=repo_ctx,
                cwd=cwd,
                force=True,
                env=env,
                now=now,
                interval=interval,
            )
        except Exception:
            log.warning("task %s: stale PR link sync failed", task_id, exc_info=True)
    return results
