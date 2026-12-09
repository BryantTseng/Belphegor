"""Claude Code (`claude`) agent provider.

Supports two execution modes configured via `BELPHEGOR_CLAUDE_MODE`:
  - `docker` (default): Runs each turn in a fresh `belphegor:latest` container with only
    the task directory (`/work`) and per-task Claude state mounted. The real `CLAUDE_OAUTH_TOKEN`
    never enters the container—each run gets an ephemeral per-run secret valid only at the
    bridge's local auth proxy (`BELPHEGOR_PROXY_PORT`, default 8788).
  - `host`: Runs the host `claude` CLI directly in `cwd` (no Docker container or auth proxy;
    uses your local Claude login with bridge secrets stripped from the environment).

In both modes:
  - Streams Claude `stream-json` events into `~/.local/share/belphegor/logs/<session>.jsonl`
    for tamper-proof auditing.
  - Runs the read-only auditor on the host with `--allowedTools Read,Grep,Glob`.
  - Runs agent subprocesses in their own session (`start_new_session=True`) so first Ctrl-C
    drains cleanly and second Ctrl-C kills the process group / container cleanly.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

import skills_pack
from providers import (
    AgentProvider,
    AgentResult,
    ModelUsage,
    SubagentAudit,
    Task,
    UsageSummary,
    estimate_model_cost_usd,
    is_model_fallback_error,
    parse_model_list,
    register_proxy_token,
    resolve_model_candidates,
    unregister_proxy_token,
)
from providers.common import CLAUDE_SECRET_KEYS as KB_SECRET_KEYS, PROGRESS_EVERY, SUBTASK_LIST, describe_tool, subagent_label
from providers.streaming import stream_process
from providers.transcripts import format_tool_call, iter_jsonl, parse_json_line

try:  # The live store is shared with the web transcript UI.
    from belphegor.live_transcript import STORE
except Exception:  # pragma: no cover - module arrives with the streaming feature
    STORE = None

log = logging.getLogger("bridge.claude")


def _live_store():
    """Return the shared live-transcript store, retrying the import lazily."""
    global STORE
    if STORE is None:
        try:
            from belphegor.live_transcript import STORE as _store

            STORE = _store
        except Exception:
            return None
    return STORE


class _ClaudeStreamTracker:
    """Map Claude Code `stream_event` partial deltas onto the shared live store.

    Kept independent of the subprocess plumbing so the delta mapping is unit-testable.
    Entries are buffered until the Claude session id is known, then flushed in order.
    """

    _DELTA_KINDS = {
        "thinking_delta": ("reasoning", "thinking"),
        "text_delta": ("text", "text"),
        "input_json_delta": ("tool", "partial_json"),
    }

    def __init__(
        self,
        store,
        *,
        session_id: str | None = None,
        card_id: str | None = None,
        agent: str = "claude",
    ):
        self.store = store
        self.agent = agent
        self.card_id = str(card_id) if card_id is not None else None
        self.session_id: str | None = None
        self.message_id: str | None = None
        self._pending: list[dict] = []
        self._blocks: dict[object, tuple[str, str, str | None]] = {}
        self._fallback_keys: dict[object, str] = {}
        self._fallback_counter = 0
        if session_id:
            self.begin(session_id)

    def begin(self, session_id: str | None) -> None:
        if not session_id:
            return
        sid = str(session_id)
        if self.session_id == sid:
            return
        self.session_id = sid
        if self.store is None:
            self._pending.clear()
            return
        try:
            self.store.begin(sid, node_id=sid, card_id=self.card_id, agent=self.agent)
        except Exception:
            log.warning("live transcript begin failed", exc_info=True)
        pending, self._pending = self._pending, []
        for args in pending:
            self._append(args)

    def handle(self, ev: dict) -> None:
        if self.store is None:
            return
        event = ev.get("event")
        if not isinstance(event, dict):
            return
        cid = ev.get("session_id")
        if cid and not self.session_id:
            self.begin(str(cid))
        etype = event.get("type")
        if etype == "message_start":
            message = event.get("message")
            mid = str((message or {}).get("id") or "") if isinstance(message, dict) else ""
            self.message_id = mid or None
            self._fallback_keys.clear()
        elif etype == "content_block_start":
            self._on_start(event)
        elif etype == "content_block_delta":
            self._on_delta(event)
        elif etype == "content_block_stop":
            self._on_stop(event)

    def close(self) -> None:
        for index in list(self._blocks):
            self._on_stop({"index": index})

    def _block_key(self, index) -> str:
        if self.message_id:
            return f"{self.message_id}:{index}"
        return self._fallback_key(index)

    def _fallback_key(self, index) -> str:
        key = self._fallback_keys.get(index)
        if key is None:
            self._fallback_counter += 1
            key = f"{self.agent}:{self._fallback_counter}"
            self._fallback_keys[index] = key
        return key

    def _on_start(self, event: dict) -> None:
        index = event.get("index")
        block = event.get("content_block")
        if not isinstance(block, dict):
            return
        btype = str(block.get("type") or "")
        tool: str | None = None
        if btype == "tool_use":
            tid = str(block.get("id") or "").strip()
            key = f"tool:{tid}" if tid else self._fallback_key(index)
            kind = "tool"
            tool = str(block.get("name") or "").strip() or None
        elif btype == "thinking":
            key, kind = self._block_key(index), "reasoning"
        elif btype == "text":
            key, kind = self._block_key(index), "text"
        else:
            return
        self._blocks[index] = (key, kind, tool)
        self._emit(key, kind, tool=tool, status="streaming")

    def _on_delta(self, event: dict) -> None:
        index = event.get("index")
        delta = event.get("delta")
        if not isinstance(delta, dict):
            return
        mapping = self._DELTA_KINDS.get(str(delta.get("type") or ""))
        if mapping is None:
            return
        kind, field = mapping
        piece = delta.get(field)
        if not isinstance(piece, str) or not piece:
            return
        block = self._blocks.get(index)
        if block is None:
            # Tolerate a delta that arrives without a preceding start event.
            key = self._block_key(index)
            block = (key, kind, None)
            self._blocks[index] = block
            self._emit(key, kind, status="streaming")
        key, block_kind, tool = block
        self._emit(key, block_kind, delta=piece, tool=tool)

    def _on_stop(self, event: dict) -> None:
        block = self._blocks.pop(event.get("index"), None)
        if block is None:
            return
        key, kind, tool = block
        self._emit(key, kind, tool=tool, done=True)

    def _emit(
        self,
        key: str,
        kind: str,
        *,
        delta: str = "",
        text: str | None = None,
        tool: str | None = None,
        status: str | None = None,
        done: bool | None = None,
        replace: bool = False,
    ) -> None:
        if self.store is None:
            return
        args = {
            "key": key,
            "kind": kind,
            "delta": delta,
            "text": text,
            "tool": tool,
            "status": status,
            "done": done,
            "replace": replace,
        }
        if self.session_id:
            self._append(args)
        else:
            self._pending.append(args)

    def _append(self, args: dict) -> None:
        if self.store is None or not self.session_id:
            return
        try:
            self.store.append(self.session_id, **args)
        except Exception:
            log.warning("live transcript append failed", exc_info=True)


def _describe_tool(item: dict) -> str:
    inp = item.get("input") or {}
    detail = (
        inp.get("description")
        or inp.get("file_path")
        or inp.get("pattern")
        or inp.get("command")
        or inp.get("url")
        or ""
    )
    return describe_tool(str(item.get("name") or "?"), str(detail))


def _resolve_parent_git(repo_dir: Path) -> Path | None:
    dot_git = repo_dir / ".git"
    if not dot_git.is_file():
        return None
    try:
        line = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        if line.startswith("gitdir:"):
            gitdir = Path(line.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (repo_dir / gitdir).resolve()
            # gitdir is typically <repo>/.git/worktrees/<name>; mount <repo>/.git
            parent_git = gitdir.parent.parent if gitdir.parent.name == "worktrees" else gitdir
            if parent_git.is_dir():
                return parent_git
    except OSError:
        pass
    return None


def _worktree_git_mount(cwd: Path) -> tuple[str, list[str]]:
    """Detect if `cwd` is a git worktree (or umbrella dir of worktrees) pointing to external parent repos.

    Returns `(container_workdir, extra_mounts)`:
      - Regular directory / standalone repo: `("/work", ["-v", f"{cwd}:/work", "-w", "/work"])`
      - Git worktree(s): mounts `cwd` at its exact host path AND mounts each parent repo's `.git`
        directory at its exact host path so `git status`/`commit`/`diff` work seamlessly inside
        the container without broken absolute `gitdir:` pointers.
    """
    parent_gits: list[Path] = []
    direct = _resolve_parent_git(cwd)
    if direct is not None:
        parent_gits.append(direct)
    elif cwd.is_dir():
        for child in sorted(cwd.iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                pg = _resolve_parent_git(child)
                if pg is not None and pg not in parent_gits:
                    parent_gits.append(pg)
    if parent_gits:
        host_cwd = str(cwd.resolve())
        mounts = ["-v", f"{host_cwd}:{host_cwd}"]
        for pg in parent_gits:
            mounts.extend(["-v", f"{pg}:{pg}"])
        mounts.extend(["-w", host_cwd])
        return host_cwd, mounts
    return "/work", ["-v", f"{cwd}:/work", "-w", "/work"]


def _claude_project_slug(path_str: str) -> str:
    """Claude Code stores per-project transcripts under `~/.claude/projects/<slug>/`."""
    return path_str.replace("/", "-")


def _skills_override(env: dict[str, str]) -> Path | None:
    """Return an explicit `BELPHEGOR_SKILLS_DIR` override, when it points at a real directory."""
    cand = env.get("BELPHEGOR_SKILLS_DIR")
    if not cand:
        return None
    path = Path(cand).expanduser()
    return path if path.is_dir() else None


class ClaudeAgent(AgentProvider):
    name = "claude"

    def __init__(
        self,
        claude_bin: str,
        mode: str = "docker",
        agent_image: str = "belphegor:latest",
        state_root: Path | None = None,
        max_turns: int = 100,
        proxy_port: int = 8788,
        proxy_url: str | None = None,
        docker_net: str | None = None,
        docker_user: str | None = None,
        model: str | None = None,
        auditor_model: str | None = None,
        reviewer_model: str | None = None,
        base_env: dict[str, str] | None = None,
    ):
        self.claude_bin = claude_bin
        self.mode = (mode or "docker").strip().lower()
        if self.mode not in ("docker", "host"):
            raise ValueError(f"Invalid BELPHEGOR_CLAUDE_MODE {mode!r}; expected 'docker' or 'host'")
        self.needs_auth_proxy = self.mode == "docker"
        self.agent_image = agent_image
        self.state_root = state_root or Path("~/.local/share/belphegor").expanduser()
        self.max_turns = max_turns
        self.proxy_port = proxy_port
        # Default to host networking on Linux (works reliably with rootless Docker),
        # and host.docker.internal bridge networking on macOS / Docker Desktop.
        self.docker_net = (docker_net or ("bridge" if sys.platform == "darwin" else "host")).strip().lower()
        if proxy_url:
            self.proxy_url = proxy_url.rstrip("/")
        elif self.docker_net == "host":
            self.proxy_url = f"http://127.0.0.1:{proxy_port}"
        else:
            self.proxy_url = f"http://host.docker.internal:{proxy_port}"
        # On Linux rootless Docker, --user 0:0 maps to host UID 1000 so files created in
        # bind-mounted task dirs are owned cleanly by the host user.
        self.docker_user = docker_user
        self.models = parse_model_list(model)
        self.model = self.models[0] if self.models else None
        self.auditor_models = parse_model_list(auditor_model) or list(self.models)
        self.auditor_model = self.auditor_models[0] if self.auditor_models else None
        reviewer_models = parse_model_list(reviewer_model)
        self.reviewer_model = reviewer_models[0] if reviewer_models else None
        self.base_env = {
            k: v for k, v in (base_env or os.environ).items() if k not in KB_SECRET_KEYS
        }
        self.config_env = dict(base_env or {})

    def executables(self) -> list[str]:
        return [self.claude_bin] + (["docker"] if self.mode == "docker" else [])

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "ClaudeAgent":
        claude_bin = (
            env.get("CLAUDE_BIN")
            or shutil.which("claude")
            or str(Path("~/.local/bin/claude").expanduser())
        )
        return cls(
            claude_bin=claude_bin,
            mode=env.get("BELPHEGOR_CLAUDE_MODE", "docker"),
            agent_image=env.get("BELPHEGOR_AGENT_IMAGE", "belphegor:latest"),
            state_root=Path(env.get("BELPHEGOR_STATE_ROOT", "~/.local/share/belphegor")).expanduser(),
            max_turns=int(env.get("BELPHEGOR_MAX_TURNS", "100")),
            proxy_port=int(env.get("BELPHEGOR_PROXY_PORT", "8788")),
            proxy_url=env.get("BELPHEGOR_PROXY_URL"),
            docker_net=env.get("BELPHEGOR_DOCKER_NET"),
            docker_user=env.get("BELPHEGOR_DOCKER_USER"),
            model=env.get("BELPHEGOR_CLAUDE_MODEL"),
            auditor_model=env.get("BELPHEGOR_AUDITOR_MODEL"),
            reviewer_model=env.get("BELPHEGOR_REVIEWER_MODEL"),
            base_env=env,
        )

    def _agents_json(self) -> str:
        # Only the bridge-owned read-only reviewer lives here now: the core
        # skills pack is projected through the mounted skills directory, and
        # host skills are out of scope.
        agents: dict[str, dict] = {}
        spec = {
            "description": "Independent read-only reviewer for diffs and test results",
            # Same contract as every other provider: read-only, no shell, never
            # runs a command, and fails closed on a missing/dirty/stale receipt.
            # skills_pack has no provider imports, so this reuse is cycle-free.
            "prompt": skills_pack.REVIEWER_INSTRUCTIONS.strip(),
            "tools": ["Read", "Grep", "Glob"],
        }
        if self.reviewer_model:
            spec["model"] = self.reviewer_model
        agents["reviewer"] = spec
        return json.dumps(agents)

    def _reviewer_agents_json(self) -> str:
        return self._agents_json()

    def _claude_state_dir(self, task: Task, session_id: str, container_workdir: str) -> Path:
        """Per-task Claude config/transcripts, mounted into the container as ~/.claude."""
        d = self.state_root / "state" / f"task-{task.id}"
        slug = _claude_project_slug(container_workdir)
        projects = d / "projects" / slug
        projects.mkdir(parents=True, exist_ok=True)
        # Migrate any host-era or prior workdir transcript so --resume works seamlessly.
        target = projects / f"{session_id}.jsonl"
        if not target.exists():
            for root in (d / "projects", Path("~/.claude/projects").expanduser()):
                if not root.is_dir():
                    continue
                for old in root.glob(f"*/{session_id}.jsonl"):
                    if old.resolve() != target.resolve():
                        shutil.copy2(old, target)
                        return d
        return d

    def _run_streaming(
        self,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
        timeout: int,
        procs: set,
        stdin_text: str | None = None,
        on_progress: Callable[[int, int, str], None] | None = None,
        on_subtask: Callable[[str, str, bool], None] | None = None,
        log_path: Path | None = None,
        container: str | None = None,
        session_id: str | None = None,
        default_model: str | None = None,
        card_id: str | None = None,
    ) -> AgentResult:
        # Only normal task turns carry a session id; audits intentionally stay off the
        # live transcript so they never mix with the card's streaming output.
        _store = _live_store()
        tracker = (
            _ClaudeStreamTracker(_store, session_id=session_id, card_id=card_id)
            if _store is not None and session_id
            else None
        )
        log_file = None
        if log_path:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_file = open(log_path, "a", encoding="utf-8")

        def emit_subtask(item_text: str, is_completed: bool) -> None:
            if on_subtask and item_text:
                try:
                    on_subtask(SUBTASK_LIST, item_text, is_completed)
                except Exception:
                    log.warning("on_subtask callback failed", exc_info=True)

        with stream_process(
            cmd,
            cwd=cwd,
            env=env,
            timeout=timeout,
            procs=procs,
            stdin_text=stdin_text,
            container=container,
            card_id=card_id,
        ) as sp:
            p, err, timed_out = sp.proc, sp.stderr, sp.timed_out

            started = time.time()
            steps = 0
            last_step: str | None = None
            result_ev: dict | None = None
            detected_model: str | None = default_model or self.model
            subagent_by_id: dict[str, str] = {}  # tool_use_id -> item label
            subtask_state: dict[str, bool] = {}  # item_text -> is_completed
            stop_ticker = threading.Event()

            def track_subtask(label: str, done: bool) -> None:
                if subtask_state.get(label) == done:
                    return
                subtask_state[label] = done
                emit_subtask(label, done)

            def ticker():
                while not stop_ticker.wait(PROGRESS_EVERY):
                    try:
                        on_progress(int(time.time() - started), steps, last_step or "starting")
                    except Exception:
                        log.warning("progress update failed", exc_info=True)

            if on_progress:
                threading.Thread(target=ticker, daemon=True).start()

            try:
                assert p.stdout is not None
                for line in p.stdout:
                    if log_file:
                        log_file.write(line)
                        log_file.flush()
                    ev = parse_json_line(line)
                    if ev is None:
                        continue
                    ev_type = ev.get("type")
                    if ev_type == "assistant":
                        msg = ev.get("message") or {}
                        if not ev.get("parent_tool_use_id") and msg.get("model"):
                            detected_model = str(msg["model"]).strip()
                        for item in msg.get("content") or []:
                            if item.get("type") == "tool_use":
                                steps += 1
                                last_step = _describe_tool(item)
                                tname = str(item.get("name") or "")
                                inp = item.get("input") or {}
                                tid = str(item.get("id") or "")
                                if tname in ("Agent", "Task"):
                                    desc = str(inp.get("description") or "").strip()
                                    stype = str(inp.get("subagent_type") or "").strip()
                                    label = subagent_label(stype or desc or "subagent", desc[:120])
                                    if tid:
                                        subagent_by_id[tid] = label
                                    track_subtask(label, False)
                                elif tname == "TodoWrite":
                                    for todo in inp.get("todos") or []:
                                        content = str(todo.get("content") or "").strip()
                                        if content:
                                            track_subtask(content[:160], str(todo.get("status") or "").lower() == "completed")
                    elif ev_type == "user":
                        for item in (ev.get("message") or {}).get("content") or []:
                            if item.get("type") == "tool_result":
                                tid = str(item.get("tool_use_id") or "")
                                if tid in subagent_by_id and not item.get("is_error"):
                                    track_subtask(subagent_by_id.pop(tid), True)
                    elif ev_type == "stream_event":
                        if tracker is not None and not ev.get("parent_tool_use_id"):
                            tracker.handle(ev)
                    elif ev_type == "system":
                        cid = str(ev.get("session_id") or "")
                        if tracker is not None and cid:
                            tracker.begin(cid)
                    elif ev_type == "result":
                        result_ev = ev
                p.wait()
            finally:
                stop_ticker.set()
                if tracker is not None:
                    tracker.close()
                if log_file:
                    log_file.close()

            if timed_out.is_set():
                raise subprocess.TimeoutExpired(cmd, timeout)

            if result_ev is None:
                err.seek(0)
                stderr_tail = err.read()[-2000:].strip()
                return AgentResult(
                    text=f"⚠️ Claude failed (exit {p.returncode}):\n\n```\n{stderr_tail}\n```",
                    session_id=session_id,
                    is_error=True,
                    model=detected_model,
                )

            if not detected_model and isinstance(result_ev.get("modelUsage"), dict):
                mu_keys = [str(k).strip() for k in result_ev["modelUsage"].keys() if k]
                if mu_keys:
                    detected_model = mu_keys[0]

            text = (result_ev.get("result") or "").strip()
            subtype = result_ev.get("subtype", "success")
            is_err = bool(result_ev.get("is_error"))
            if subtype != "success":
                return AgentResult(
                    text=f"⚠️ Claude stopped early ({subtype}).\n\n{text}".strip(),
                    session_id=session_id,
                    is_error=True,
                    model=detected_model,
                )
            if is_err:
                return AgentResult(
                    text=f"⚠️ Claude ended with an error:\n\n{text}",
                    session_id=session_id,
                    is_error=True,
                    model=detected_model,
                )
            return AgentResult(
                text=text or "(no output)",
                session_id=session_id,
                is_error=False,
                model=detected_model,
            )

    def _build_docker_cmd(
        self,
        task: Task,
        session_id: str,
        prompt: str,
        system_instructions: str,
        resume: bool,
        cwd: Path,
        env_extra: dict[str, str],
        run_token: str,
        tmp_dir: Path,
        container_name: str,
        model_override: str | None = None,
    ) -> list[str]:
        container_workdir, work_mounts = _worktree_git_mount(cwd)
        state_dir = self._claude_state_dir(task, session_id, container_workdir)

        container_env: dict[str, str] = {
            "CLAUDE_CODE_OAUTH_TOKEN": run_token,
            "ANTHROPIC_BASE_URL": self.proxy_url,
            "GIT_TERMINAL_PROMPT": "0",
        }
        extra_mounts: list[str] = []
        for k, v in env_extra.items():
            if k == "AZURE_CONFIG_DIR":
                extra_mounts += ["-v", f"{v}:/home/agent/.azure"]
            elif k == "CARGO_TARGET_DIR":
                # Host Cargo target paths don't apply unless mounted; skip in container mode.
                continue
            else:
                container_env[k] = v

        env_file = tmp_dir / "env"
        env_file.write_text("".join(f"{k}={v}\n" for k, v in container_env.items()), encoding="utf-8")
        env_file.chmod(0o600)

        cmd = ["docker", "run", "--rm", "-i", "--name", container_name]
        if self.docker_net == "host":
            cmd += ["--net=host"]
        else:
            cmd += ["--add-host", "host.docker.internal:host-gateway"]
        if self.docker_user:
            cmd += ["--user", self.docker_user]

        # Shared skills must be mounted *after* the state_dir mount so the nested
        # bind (state_dir:/home/agent/.claude then skills:/home/agent/.claude/skills)
        # lands inside the mounted config dir instead of being shadowed. The
        # first-party core pack is a single read-only bind; `BELPHEGOR_SKILLS_DIR` is an
        # explicit override only (host skills are otherwise out of scope).
        skills_mounts: list[str] = []
        skills_dir = None
        if skills_pack.enabled(self.config_env):
            skills_dir = _skills_override({**self.base_env, **env_extra})
            if skills_dir is None:
                try:
                    pack = skills_pack.resolve(self.config_env)
                    if pack is not None:
                        skills_dir = skills_pack.skills_dir(pack)
                except Exception:  # noqa: BLE001 - the skill pack must never break a task
                    log.warning(
                        "Claude: failed to resolve skills pack; continuing without it",
                        exc_info=True,
                    )
        if skills_dir is not None:
            skills_mounts = ["-v", f"{skills_dir}:/home/agent/.claude/skills:ro"]

        cmd += [
            "--env-file",
            str(env_file),
            *work_mounts,
            "-v",
            f"{state_dir}:/home/agent/.claude",
            *skills_mounts,
            *extra_mounts,
            self.agent_image,
            "claude",
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--max-turns",
            str(self.max_turns),
            "--permission-mode",
            "bypassPermissions",
            "--append-system-prompt",
            system_instructions,
            "--agents",
            self._reviewer_agents_json(),
        ]
        effective_model = model_override or self.model
        if effective_model:
            cmd += ["--model", effective_model]
        cmd += ["--resume", session_id] if resume else ["--session-id", session_id]
        return cmd

    def _build_host_cmd(
        self,
        session_id: str,
        prompt: str,
        system_instructions: str,
        resume: bool,
        model_override: str | None = None,
    ) -> list[str]:
        cmd = [
            self.claude_bin,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--max-turns",
            str(self.max_turns),
            "--permission-mode",
            "bypassPermissions",
            "--append-system-prompt",
            system_instructions,
            "--agents",
            self._reviewer_agents_json(),
        ]
        effective_model = model_override or self.model
        if effective_model:
            cmd += ["--model", effective_model]
        cmd += ["--resume", session_id] if resume else ["--session-id", session_id]
        return cmd

    def run_task(
        self,
        task: Task,
        session_id: str | None,
        prompt: str,
        system_instructions: str,
        resume: bool,
        cwd: Path,
        env_extra: dict[str, str],
        on_progress: Callable[[int, int, str], None] | None,
        on_session_id: Callable[[str], None] | None,
        log_dir: Path,
        timeout: int,
        procs: set,
        on_subtask: Callable[[str, str, bool], None] | None = None,
        model_override: str | None = None,
        phase: str | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> AgentResult:
        # `phase` only affects prompt pre-loading; the skills mount is static.
        sid = session_id or str(uuid.uuid4())
        if not resume and on_session_id:
            on_session_id(sid)

        log_path = log_dir / f"{sid}.jsonl"
        candidates = resolve_model_candidates(model_override, self.models)
        last_res: AgentResult | None = None

        try:
            for idx, effective_model in enumerate(candidates):
                if idx and cancelled is not None and cancelled():
                    # A stop landed between model-fallback attempts: return the
                    # failed attempt instead of spawning another agent process.
                    log.info("task %s: stop observed; skipping the model fallback", task.id)
                    assert last_res is not None
                    return last_res
                if self.mode == "host":
                    cmd = self._build_host_cmd(sid, prompt, system_instructions, resume, model_override=effective_model)
                    env = {**self.base_env, "GIT_TERMINAL_PROMPT": "0", **env_extra}
                    log.info("task %s: running claude (host, %s) in %s", task.id, "resume" if resume else "new", cwd)
                    res = self._run_streaming(
                        cmd=cmd,
                        cwd=cwd,
                        env=env,
                        timeout=timeout,
                        procs=procs,
                        on_progress=on_progress,
                        on_subtask=on_subtask,
                        log_path=log_path,
                        session_id=sid,
                        default_model=effective_model,
                        card_id=task.id,
                    )
                else:
                    run_token = secrets.token_urlsafe(32)
                    container = f"kanban-task-{task.id}-{run_token[:8].lower()}"
                    with tempfile.TemporaryDirectory() as tmp:
                        cmd = self._build_docker_cmd(
                            task=task,
                            session_id=sid,
                            prompt=prompt,
                            system_instructions=system_instructions,
                            resume=resume,
                            cwd=cwd,
                            env_extra=env_extra,
                            run_token=run_token,
                            tmp_dir=Path(tmp),
                            container_name=container,
                            model_override=effective_model,
                        )
                        log.info(
                            "task %s: running claude (docker:%s, %s) in %s",
                            task.id,
                            container,
                            "resume" if resume else "new",
                            cwd,
                        )
                        register_proxy_token(run_token, task.id)
                        try:
                            res = self._run_streaming(
                                cmd=cmd,
                                cwd=cwd,
                                env=self.base_env,
                                timeout=timeout,
                                procs=procs,
                                on_progress=on_progress,
                                on_subtask=on_subtask,
                                log_path=log_path,
                                container=container,
                                session_id=sid,
                                default_model=effective_model,
                                card_id=task.id,
                            )
                        finally:
                            unregister_proxy_token(run_token)
                last_res = res
                if (
                    res.is_error
                    and idx + 1 < len(candidates)
                    and is_model_fallback_error(res.text)
                ):
                    next_model = candidates[idx + 1]
                    log.warning(
                        "task %s: claude model %r failed; retrying with %r",
                        task.id,
                        effective_model or "default",
                        next_model or "default",
                    )
                    continue
                return res
            assert last_res is not None
            return last_res
        finally:
            store = _live_store()
            if store is not None:
                try:
                    store.end(sid)
                except Exception:
                    log.warning("live transcript end failed", exc_info=True)

    def run_audit(
        self,
        task: Task,
        auditor_prompt: str,
        dossier: str,
        cwd: Path,
        timeout: int,
        procs: set,
    ) -> str:
        base_cmd = [
            self.claude_bin,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--allowedTools",
            "Read,Grep,Glob",
            "--append-system-prompt",
            auditor_prompt,
        ]
        candidates: list[str | None] = list(self.auditor_models) or [None]
        last_res: AgentResult | None = None
        for idx, audit_model in enumerate(candidates):
            cmd = list(base_cmd)
            if audit_model:
                cmd += ["--model", audit_model]
            res = self._run_streaming(
                cmd=cmd,
                cwd=cwd,
                env={**self.base_env, "GIT_TERMINAL_PROMPT": "0"},
                timeout=timeout,
                procs=procs,
                stdin_text=dossier,
            )
            last_res = res
            if (
                res.is_error
                and idx + 1 < len(candidates)
                and is_model_fallback_error(res.text)
            ):
                next_model = candidates[idx + 1]
                log.warning(
                    "task %s: claude auditor model %r failed; retrying with %r",
                    task.id,
                    audit_model or "default",
                    next_model or "default",
                )
                continue
            return res.text
        assert last_res is not None
        return last_res.text

    def agent_workdir(self, cwd: Path) -> Path:
        if self.mode == "docker":
            workdir, _ = _worktree_git_mount(cwd)
            return Path(workdir)
        return cwd

    def _project_roots(self, task_id: str | None = None) -> list[Path]:
        """Return existing Claude project roots (host + Docker state), newest layout first."""
        roots = [Path("~/.claude/projects").expanduser()]
        if task_id:
            roots.append(self.state_root / "state" / f"task-{task_id}" / "projects")
            # Legacy layout kept for compatibility with older state dirs.
            roots.append(self.state_root / f"task-{task_id}" / "projects")
        return [root for root in roots if root.is_dir()]

    def _subagent_transcript_files(
        self, session_id: str, task_id: str | None = None
    ) -> list[Path]:
        """Return `agent-*.jsonl` transcripts spawned by the given parent session."""
        files: list[Path] = []
        seen: set[Path] = set()
        for base in self._project_roots(task_id):
            for candidate in base.glob(f"*/{session_id}/subagents/agent-*.jsonl"):
                try:
                    resolved = candidate.resolve()
                except (OSError, RuntimeError):
                    resolved = candidate
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(candidate)
        return files

    def _transcript_files(self, session_id: str, log_dir: Path, task_id: str | None = None) -> list[Path]:
        files: list[Path] = []
        primary = log_dir / f"{session_id}.jsonl"
        if primary.exists():
            files.append(primary)
        host_projects = Path("~/.claude/projects").expanduser()
        if host_projects.is_dir():
            files.extend(host_projects.glob(f"*/{session_id}.jsonl"))
        if task_id and self.state_root.is_dir():
            task_proj = self.state_root / f"task-{task_id}" / "projects"
            if task_proj.is_dir():
                files.extend(task_proj.glob(f"*/{session_id}.jsonl"))
        return files

    @staticmethod
    def _extract_result_text(raw_content) -> str:
        if isinstance(raw_content, str):
            return raw_content.strip()
        if isinstance(raw_content, list):
            parts: list[str] = []
            for blk in raw_content:
                if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                    parts.append(str(blk["text"]))
                elif isinstance(blk, str):
                    parts.append(blk)
            return "\n".join(parts).strip()
        return ""

    def extract_tool_calls(self, session_id: str, log_dir: Path) -> list[str]:
        files = self._transcript_files(session_id, log_dir)
        if not files:
            return ["(session transcript not found)"]

        calls: list[tuple[str, str, str]] = []
        errors: set[str] = set()
        for f in files:
            for entry in iter_jsonl(f):
                # Tool calls executed inside a child subagent belong under that subagent, not parent.
                if entry.get("parent_tool_use_id"):
                    continue
                content = (entry.get("message") or {}).get("content")
                if not isinstance(content, list):
                    continue
                for item in content:
                    if item.get("type") == "tool_use":
                        calls.append(
                            (
                                str(item.get("id") or ""),
                                str(item.get("name") or "?"),
                                json.dumps(item.get("input") or {}, ensure_ascii=False)[:800],
                            )
                        )
                    elif item.get("type") == "tool_result" and item.get("is_error"):
                        errors.add(str(item.get("tool_use_id") or ""))

        unique: dict[str, tuple[str, str]] = {}
        order: list[str] = []
        for cid, name, inp in calls:
            if cid not in unique:
                order.append(cid)
            unique[cid] = (name, inp)

        if not order:
            return ["(no tool calls recorded)"]
        return [format_tool_call(unique[cid][0], unique[cid][1], cid in errors) for cid in order]

    def extract_skills_used(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> list[str]:
        """Return skill ids loaded via Claude's `Skill` tool across all transcripts."""
        files = self._transcript_files(session_id, log_dir, task_id=task_id)
        seen_files: set[Path] = set()
        for f in files:
            try:
                seen_files.add(f.resolve())
            except (OSError, RuntimeError):
                continue
        for f in self._subagent_transcript_files(session_id, task_id=task_id):
            try:
                resolved = f.resolve()
            except (OSError, RuntimeError):
                resolved = f
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            files.append(f)

        skill_calls: list[tuple[str, str]] = []
        errors: set[str] = set()
        for f in files:
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                message = entry.get("message")
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if not isinstance(content, list):
                    continue
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "tool_use":
                        if str(item.get("name") or "").strip().lower() != "skill":
                            continue
                        inp = item.get("input") if isinstance(item.get("input"), dict) else {}
                        skill = next(
                            (
                                str(inp[key]).strip().lstrip("/")
                                for key in ("skill", "name", "id", "command")
                                if inp.get(key)
                            ),
                            "",
                        )
                        if skill:
                            skill_calls.append((str(item.get("id") or ""), skill))
                    elif item.get("type") == "tool_result" and item.get("is_error"):
                        errors.add(str(item.get("tool_use_id") or ""))

        used: list[str] = []
        seen: set[str] = set()
        for call_id, skill in skill_calls:
            if call_id and call_id in errors:
                continue
            if skill not in seen:
                seen.add(skill)
                used.append(skill)
        return used

    def extract_subagent_audits(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> list[SubagentAudit]:
        files = self._transcript_files(session_id, log_dir, task_id=task_id)
        if not files:
            return []

        order: list[str] = []
        meta: dict[str, tuple[str, str]] = {}  # tool_use_id -> (name, prompt)
        reports: dict[str, str] = {}
        child_calls: dict[str, list[tuple[str, str, str]]] = {}
        child_errors: dict[str, set[str]] = {}

        for f in files:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                content = (entry.get("message") or {}).get("content")
                if not isinstance(content, list):
                    continue
                parent_tid = str(entry.get("parent_tool_use_id") or "")
                if parent_tid:
                    for item in content:
                        if item.get("type") == "tool_use":
                            child_calls.setdefault(parent_tid, []).append(
                                (
                                    str(item.get("id") or ""),
                                    str(item.get("name") or "?"),
                                    json.dumps(item.get("input") or {}, ensure_ascii=False)[:800],
                                )
                            )
                        elif item.get("type") == "tool_result" and item.get("is_error"):
                            child_errors.setdefault(parent_tid, set()).add(str(item.get("tool_use_id") or ""))
                else:
                    for item in content:
                        if item.get("type") == "tool_use" and item.get("name") in ("Agent", "Task"):
                            tid = str(item.get("id") or "")
                            if not tid:
                                continue
                            inp = item.get("input") or {}
                            desc = str(inp.get("description") or inp.get("subagent_type") or "subagent").strip()
                            stype = str(inp.get("subagent_type") or "").strip()
                            label = desc + (f" ({stype})" if stype and stype.lower() not in desc.lower() else "")
                            prompt = str(inp.get("prompt") or desc).strip()[:2000]
                            if tid not in meta:
                                order.append(tid)
                            meta[tid] = (label[:160], prompt)
                        elif item.get("type") == "tool_result":
                            tid = str(item.get("tool_use_id") or "")
                            if tid in meta:
                                txt = self._extract_result_text(item.get("content"))
                                if txt:
                                    reports[tid] = txt[:2500]

        # Also check on-disk Claude subagent JSONL files (Docker state_root or host ~/.claude)
        # when child tool calls weren't streamed with parent_tool_use_id.
        sub_dirs: list[Path] = []
        for sf in self._subagent_transcript_files(session_id, task_id=task_id):
            sub_dirs.append(sf.parent)
        # Keep the legacy session-agnostic lookup for callers that only know the task.
        for base in self._project_roots(task_id):
            sub_dirs.extend(base.glob("*/subagents"))
        seen_subfiles: set[Path] = set()
        for sdir in sub_dirs:
            for sf in sorted(sdir.glob("agent-*.jsonl")):
                rpath = sf.resolve()
                if rpath in seen_subfiles:
                    continue
                seen_subfiles.add(rpath)
                sid_key = f"file:{sf.stem}"
                s_calls: list[tuple[str, str, str]] = []
                s_errs: set[str] = set()
                s_prompt = ""
                s_report = ""
                for line in sf.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = entry.get("message") or {}
                    role = msg.get("role") or entry.get("type")
                    content = msg.get("content")
                    if role == "user" and not s_prompt:
                        s_prompt = self._extract_result_text(content)[:2000]
                    if isinstance(content, list):
                        for item in content:
                            if item.get("type") == "tool_use":
                                s_calls.append(
                                    (
                                        str(item.get("id") or ""),
                                        str(item.get("name") or "?"),
                                        json.dumps(item.get("input") or {}, ensure_ascii=False)[:800],
                                    )
                                )
                            elif item.get("type") == "tool_result" and item.get("is_error"):
                                s_errs.add(str(item.get("tool_use_id") or ""))
                            elif role == "assistant" and item.get("type") == "text" and item.get("text"):
                                s_report = str(item["text"]).strip()[:2500]
                    elif role == "assistant" and isinstance(content, str) and content.strip():
                        s_report = content.strip()[:2500]

                # Match to an existing parent Agent/Task call without child_calls if prompts align
                matched_tid = None
                for tid in order:
                    if not child_calls.get(tid) and s_prompt and meta[tid][1] and (
                        s_prompt[:120] in meta[tid][1] or meta[tid][1][:120] in s_prompt
                    ):
                        matched_tid = tid
                        break
                if matched_tid:
                    child_calls[matched_tid] = s_calls
                    child_errors[matched_tid] = s_errs
                    if s_report and not reports.get(matched_tid):
                        reports[matched_tid] = s_report
                elif s_calls or s_report:
                    order.append(sid_key)
                    meta[sid_key] = (sf.stem, s_prompt)
                    child_calls[sid_key] = s_calls
                    child_errors[sid_key] = s_errs
                    if s_report:
                        reports[sid_key] = s_report

        audits: list[SubagentAudit] = []
        for tid in order:
            name, prompt = meta[tid]
            errs = child_errors.get(tid, set())
            unique_c: dict[str, tuple[str, str]] = {}
            c_order: list[str] = []
            for cid, cname, cinp in child_calls.get(tid, []):
                if cid not in unique_c:
                    c_order.append(cid)
                unique_c[cid] = (cname, cinp)
            formatted_calls = [
                f"- {unique_c[cid][0]}{' [ERROR/DENIED]' if cid in errs else ''}: {unique_c[cid][1]}"
                for cid in c_order
            ]
            audits.append(
                SubagentAudit(
                    id=tid,
                    name=name,
                    prompt=prompt,
                    tool_calls=formatted_calls,
                    final_report=reports.get(tid, ""),
                )
            )
        return audits

    def extract_usage_summary(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> UsageSummary:
        primary = log_dir / f"{session_id}.jsonl"
        files = [primary] if primary.exists() else self._transcript_files(session_id, log_dir, task_id=task_id)
        if not files:
            return UsageSummary()

        reported_total = 0.0
        has_reported = False
        result_by_model: dict[str, ModelUsage] = {}
        # Keep the LAST assistant event per message.id so streaming updates don't undercount output_tokens.
        latest_by_msg_id: dict[str, tuple[bool, str, dict]] = {}
        anon_msgs: list[tuple[bool, str, dict]] = []

        for f in files:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ev_type = ev.get("type")
                if ev_type == "result":
                    if ev.get("total_cost_usd") is not None:
                        reported_total += float(ev["total_cost_usd"])
                        has_reported = True
                    mu = ev.get("modelUsage")
                    if isinstance(mu, dict):
                        for mname, info in mu.items():
                            if not isinstance(info, dict):
                                continue
                            m = str(mname).strip() or "claude"
                            u = result_by_model.setdefault(m, ModelUsage(model=m))
                            u.input_tokens += int(info.get("inputTokens") or 0)
                            u.output_tokens += int(info.get("outputTokens") or 0)
                            u.cache_read_tokens += int(info.get("cacheReadInputTokens") or 0)
                            u.cache_write_tokens += int(info.get("cacheCreationInputTokens") or 0)
                            if info.get("costUSD") is not None:
                                u.reported_cost_usd = (u.reported_cost_usd or 0.0) + float(info["costUSD"])
                elif ev_type == "assistant":
                    msg = ev.get("message") or {}
                    usage = msg.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    is_sub = bool(ev.get("parent_tool_use_id"))
                    m = str(msg.get("model") or self.model or "claude").strip() or "claude"
                    mid = str(msg.get("id") or "")
                    if mid:
                        latest_by_msg_id[mid] = (is_sub, m, usage)
                    else:
                        anon_msgs.append((is_sub, m, usage))

        parent_by_model: dict[str, ModelUsage] = {}
        sub_by_model: dict[str, ModelUsage] = {}
        for is_sub, m, usage in list(latest_by_msg_id.values()) + anon_msgs:
            bucket = sub_by_model if is_sub else parent_by_model
            u = bucket.setdefault(m, ModelUsage(model=m))
            u.input_tokens += int(usage.get("input_tokens") or 0)
            u.output_tokens += int(usage.get("output_tokens") or 0)
            u.cache_read_tokens += int(usage.get("cache_read_input_tokens") or 0)
            u.cache_write_tokens += int(usage.get("cache_creation_input_tokens") or 0)

        if result_by_model:
            models = list(result_by_model.values())
            sub_models: list[ModelUsage] = []
        else:
            models = list(parent_by_model.values())
            sub_models = list(sub_by_model.values())

        if has_reported:
            return UsageSummary(
                models=models,
                subagent_models=sub_models,
                reported_cost_usd=reported_total,
                cost_note="(reported by Claude Code)",
            )

        est_parts = [estimate_model_cost_usd(u, env=self.base_env) for u in models + sub_models]
        known = [c for c in est_parts if c is not None]
        est_total = sum(known) if known else None
        return UsageSummary(
            models=models,
            subagent_models=sub_models,
            estimated_cost_usd=est_total,
            cost_note="(estimated via OpenRouter pricing)" if est_total is not None else "",
        )

    def force_cleanup(self) -> None:
        if self.mode != "docker":
            return
        res = subprocess.run(
            ["docker", "ps", "-q", "--filter", "name=kanban-task-"],
            capture_output=True,
            text=True,
        )
        leftovers = res.stdout.split()
        if leftovers:
            subprocess.run(["docker", "kill", *leftovers], capture_output=True)
            log.info("killed %d leftover agent containers", len(leftovers))
