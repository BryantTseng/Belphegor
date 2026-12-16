"""OpenCode (`opencode`) agent provider — multi-provider CLI runtime.

Runs `opencode run --format json` in headless mode on the host:
  - Streams OpenCode JSONL events (`step_start`, `text`, `tool_use`, `step_finish`, `error`)
    into `~/.local/share/belphegor/logs/<session>.jsonl` for tamper-proof auditing.
  - Persists session IDs (`ses_...`) via `--session <id>` for multi-turn card conversations.
  - Supports any provider configured in OpenCode, e.g.
    `BELPHEGOR_OPENCODE_MODEL=openrouter/<vendor>/<model>`. Provider credentials live in
    OpenCode's own configuration, not in the bridge environment.
  - `BELPHEGOR_ORCHESTRATOR_MODEL`, `BELPHEGOR_AUDITOR_MODEL`, `BELPHEGOR_WORKER_MODEL` and
    `BELPHEGOR_REVIEWER_MODEL` pin the coordinator, auditor, built-in subagent and
    read-only reviewer models independently (`BELPHEGOR_REVIEWER_MODEL` falls back to
    `BELPHEGOR_WORKER_MODEL`).
  - Uses `OPENCODE_CONFIG_CONTENT` to auto-allow tool execution headlessly in `run_task`
    and enforce strict read-only permissions (`edit`/`write`/`bash` denied) in `run_audit`.
    Those env files only take effect under a private server (`--standalone` or the
    bridge-managed `--server`), because the shared background service ignores
    `OPENCODE_CONFIG`/`OPENCODE_CONFIG_CONTENT`.
  - Starts one loopback `opencode serve` per task and streams its SSE reasoning/text/tool
    events into the in-memory live transcript store (`--server <url>`); if the server
    cannot start it falls back to `--standalone` with no live streaming.
  - Runs agent subprocesses in their own session (`start_new_session=True`) so Ctrl-C drains
    cleanly and forced stop kills the process group.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from belphegor.agent_prompts import REVIEWER_INSTRUCTIONS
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
    resolve_model_candidates,
)
from providers.common import OPENCODE_SECRET_KEYS as KB_SECRET_KEYS, PROGRESS_EVERY, SUBTASK_LIST, describe_tool, subagent_label
from providers.opencode_live import OpenCodeLiveServer, OpenCodeLiveStream, end_live_sessions
from providers.streaming import register_proc, stream_process
from providers.transcripts import iter_jsonl, parse_json_line

log = logging.getLogger("bridge.opencode")

# Cap `opencode session export` calls per parent task; local child logs are free.
MAX_CHILD_EXPORTS = 12

# OpenCode's built-in subagents (used by orchestrator cards) get their model
# from the agent config, not from `opencode run --model`.
WORKER_AGENTS = ("general", "explore")

# Baseline task permissions: allow every tool, and name the web tools
# explicitly because headless runs cannot answer their interactive prompts.
DEFAULT_TASK_PERMISSION = {
    "*": "allow",
    "webfetch": "allow",
    "websearch": "allow",
}

TASK_PERMISSION_CONFIG = json.dumps(
    {
        "$schema": "https://opencode.ai/config.json",
        "permission": dict(DEFAULT_TASK_PERMISSION),
        "providers": {
            "openrouter": {
                "models": {
                    "deepseek/deepseek-v4.1-flash": {
                        "body": {"provider": {"zdr": True}},
                    },
                },
            },
        },
    }
)

AUDIT_PERMISSION_CONFIG = json.dumps(
    {
        "$schema": "https://opencode.ai/config.json",
        "permission": {
            "*": "deny",
            "read": "allow",
            "glob": "allow",
            "grep": "allow",
            "list": "allow",
        },
    }
)


#: Reviewer permissions: read-only tools only, same canonical dict shape as the
#: auditor baseline (a list-style ``permissions`` key is not honoured reliably).
REVIEWER_PERMISSION = {
    "*": "deny",
    "read": "allow",
    "glob": "allow",
    "grep": "allow",
    "list": "allow",
}


_PERMISSION_PROMPT_RE = re.compile(
    r"Cancelled a request for input this run cannot answer:\s*(.+)",
    re.IGNORECASE,
)

#: A `STATUS:` control line marks a step as a candidate final report.
_STATUS_LINE_RE = re.compile(r"^\s*[*_`\"'>#]*\s*STATUS\s*:", re.IGNORECASE | re.MULTILINE)


def _format_error_message(detail: str) -> str:
    """Turn an OpenCode error detail into a user-facing message.

    Headless runs cannot answer interactive permission prompts, so OpenCode
    aborts with a "Cancelled a request for input" error.  Call that out with a
    concrete fix instead of dumping the raw error.
    """
    match = _PERMISSION_PROMPT_RE.search(detail or "")
    if match:
        tool = match.group(1).strip()
        return (
            f"⚠️ Blocked: the agent asked for interactive permission for `{tool}`. "
            "Headless runs cannot answer permission prompts. Allow it in the OpenCode "
            "config (for example `permission.webfetch`/`permission.websearch` = allow) "
            "or continue without that tool."
        )
    return f"⚠️ OpenCode ended with error:\n\n{detail}"


def _normalize_model_label(model: str | None) -> str | None:
    """Strip OpenCode's `openrouter/` routing prefix for cleaner card labels and pricing lookup."""
    if not model:
        return None
    m = model.strip()
    if m.lower().startswith("openrouter/"):
        m = m[len("openrouter/") :]
    return m or None


def _describe_tool(tool_name: str, state: dict) -> str:
    inp = state.get("input") or {}
    title = str(state.get("title") or "").strip()
    if title:
        return " ".join(title.split())[:80]
    detail = (
        inp.get("description")
        or inp.get("command")
        or inp.get("filePath")
        or inp.get("file_path")
        or inp.get("path")
        or inp.get("pattern")
        or inp.get("url")
        or ""
    )
    return describe_tool(tool_name, str(detail))


SUBAGENT_TOOL_NAMES = ("task", "subagent")


def _is_subagent_tool(tool_name: str) -> bool:
    return str(tool_name or "").strip().lower() in SUBAGENT_TOOL_NAMES


def _subagent_description(inp: dict) -> str:
    return str(
        inp.get("description")
        or inp.get("subagent_type")
        or inp.get("agent")
        or "subagent"
    ).strip()


def _subagent_type(inp: dict) -> str:
    return str(inp.get("subagent_type") or inp.get("agent") or "").strip()


def _subagent_label(inp: dict) -> str:
    role = _subagent_type(inp) or str(inp.get("description") or "").strip() or "subagent"
    desc = str(inp.get("description") or "").strip()
    return subagent_label(role, desc)


def _subagent_child_session_id(state: dict) -> str | None:
    """Extract the spawned child session id from tool metadata or output."""
    metadata = state.get("metadata")
    if isinstance(metadata, dict):
        inner = metadata.get("metadata")
        if isinstance(inner, dict):
            for key in ("sessionID", "session_id"):
                value = inner.get(key)
                if value:
                    return str(value).strip()
        for key in ("sessionID", "session_id"):
            if metadata.get(key):
                return str(metadata[key]).strip()
    inp = state.get("input")
    if isinstance(inp, dict):
        for key in ("sessionID", "session_id"):
            if inp.get(key):
                return str(inp[key]).strip()
    output = state.get("output")
    if isinstance(output, str):
        match = re.search(r"ses_[A-Za-z0-9]{10,}", output)
        if match:
            return match.group(0)
    return None


def _extract_error_text(ev: dict) -> str:
    err = ev.get("error")
    if isinstance(err, dict):
        data = err.get("data")
        if isinstance(data, dict) and data.get("message"):
            return str(data["message"])
        for k in ("message", "name", "detail"):
            if err.get(k):
                return str(err[k])
        return json.dumps(err)
    if isinstance(err, str) and err.strip():
        return err.strip()
    for k in ("message", "detail"):
        if ev.get(k):
            return str(ev[k])
    return "OpenCode returned an error event"


class OpenCodeAgent(AgentProvider):
    """Host-mode OpenCode CLI runtime (`opencode run --format json`)."""

    name = "opencode"

    def __init__(
        self,
        *,
        opencode_bin: str,
        model: str | None = None,
        agent_name: str | None = None,
        auditor_model: str | None = None,
        worker_model: str | None = None,
        reviewer_model: str | None = None,
        base_env: dict[str, str],
    ):
        self.opencode_bin = opencode_bin
        self.models = parse_model_list(model)
        self.model = self.models[0] if self.models else None
        self.agent_name = agent_name or None
        self.auditor_models = parse_model_list(auditor_model) or list(self.models)
        self.auditor_model = self.auditor_models[0] if self.auditor_models else None
        worker_models = parse_model_list(worker_model)
        self.worker_model = worker_models[0] if worker_models else None
        reviewer_models = parse_model_list(reviewer_model)
        self.reviewer_model = reviewer_models[0] if reviewer_models else self.worker_model
        self.base_env = dict(base_env or {})
        self.config_env = dict(base_env or {})

    def executables(self) -> list[str]:
        return [self.opencode_bin]

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "OpenCodeAgent":
        # Strip bridge-only secrets so agent subprocesses never inherit them,
        # while forwarding OpenCode configuration (provider keys live in OpenCode's config).
        base = {k: v for k, v in os.environ.items() if k not in KB_SECRET_KEYS}
        for key in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT"):
            if env.get(key):
                base[key] = env[key]
        opencode_bin = (
            env.get("BELPHEGOR_OPENCODE_BIN")
            or shutil.which("opencode")
            or "opencode"
        )
        agent = cls(
            opencode_bin=opencode_bin,
            model=env.get("BELPHEGOR_OPENCODE_MODEL"),
            agent_name=env.get("BELPHEGOR_OPENCODE_AGENT"),
            auditor_model=env.get("BELPHEGOR_AUDITOR_MODEL"),
            worker_model=env.get("BELPHEGOR_WORKER_MODEL"),
            reviewer_model=env.get("BELPHEGOR_REVIEWER_MODEL"),
            base_env=base,
        )
        agent.config_env = dict(env)
        return agent

    def _config_content(
        self,
        base: str | dict,
        phase: str | None = None,
    ) -> str:
        """Build OPENCODE_CONFIG_CONTENT, merging model pins into any agents."""
        cfg = json.loads(base) if isinstance(base, str) else dict(base)
        raw_agents = cfg.get("agents")
        agents = dict(raw_agents) if isinstance(raw_agents, dict) else {}
        cfg["agents"] = agents

        def merge_agent(name: str, updates: dict) -> None:
            existing = agents.get(name)
            merged = dict(existing) if isinstance(existing, dict) else {}
            merged.update(updates)
            agents[name] = merged

        if self.worker_model:
            for name in WORKER_AGENTS:
                merge_agent(name, {"model": self.worker_model})
        reviewer: dict = {
            "description": "Independent read-only reviewer for diffs and test results",
            "mode": "subagent",
            # Shared prompt: read-only, never runs commands, judges the diff plus
            # the verification receipt only. agent_prompts has no provider
            # imports, so reusing the constant here cannot create a circular import.
            "prompt": REVIEWER_INSTRUCTIONS.strip(),
            "permission": dict(REVIEWER_PERMISSION),
        }
        if self.reviewer_model:
            reviewer["model"] = self.reviewer_model
        merge_agent("reviewer", reviewer)
        return json.dumps(cfg)

    def _build_cmd(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        resume: bool = False,
        model: str | None = None,
        agent_name: str | None = None,
        server_url: str | None = None,
    ) -> list[str]:
        # OpenCode v2 only honours OPENCODE_CONFIG / OPENCODE_CONFIG_CONTENT in a
        # private server. Attached to the shared background service those vars are
        # ignored, silently dropping the reviewer subagent and the agent model
        # pins — so always run against a private server.
        #
        # ``--standalone`` lets the CLI own a throwaway server. When the bridge
        # started one itself (to stream live SSE events) it points the run at that
        # server instead; config handling is identical because the server inherited
        # the same env and workdir.
        if server_url:
            cmd = [self.opencode_bin, "run", "--server", server_url, "--format", "json"]
        else:
            cmd = [self.opencode_bin, "run", "--standalone", "--format", "json"]
        if resume and session_id:
            cmd += ["--session", session_id]
        if model:
            cmd += ["--model", model]
        if agent_name:
            cmd += ["--agent", agent_name]
        cmd.append(prompt)
        return cmd

    def _run_streaming(
        self,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
        timeout: int,
        procs: set,
        on_progress: Callable[[int, int, str], None] | None = None,
        on_session_id: Callable[[str], None] | None = None,
        on_subtask: Callable[[str, str, bool], None] | None = None,
        log_dir: Path | None = None,
        known_session_id: str | None = None,
        default_model: str | None = None,
        card_id: str | None = None,
    ) -> AgentResult:
        session_id = known_session_id
        log_file = None

        def open_log(sid: str) -> None:
            nonlocal log_file
            if log_file is None and log_dir and sid:
                log_dir.mkdir(parents=True, exist_ok=True)
                log_file = open(log_dir / f"{sid}.jsonl", "a", encoding="utf-8")

        def emit_subtask(label: str, done: bool) -> None:
            if not on_subtask or not label:
                return
            try:
                on_subtask(SUBTASK_LIST, label, done)
            except Exception:
                log.exception("on_subtask callback failed")

        if session_id and log_dir:
            open_log(session_id)

        with stream_process(
            cmd, cwd=cwd, env=env, timeout=timeout, procs=procs, card_id=card_id
        ) as sp:
            p, err, timed_out = sp.proc, sp.stderr, sp.timed_out

            started = time.time()
            steps = 0
            last_step: str | None = None
            step_idx = 0
            step_texts: dict[int, list[str]] = {}
            last_text_step: int | None = None
            all_texts: list[str] = []
            errors: list[str] = []
            detected_model: str | None = None
            saw_event = False
            stop_ticker = threading.Event()

            def ticker():
                while not stop_ticker.wait(PROGRESS_EVERY):
                    if on_progress:
                        try:
                            on_progress(int(time.time() - started), steps, last_step or "working…")
                        except Exception:
                            log.exception("on_progress failed")

            threading.Thread(target=ticker, daemon=True).start()

            try:
                assert p.stdout is not None
                for raw in p.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    ev = parse_json_line(line)
                    if ev is None:
                        continue
                    saw_event = True

                    sid = ev.get("sessionID") or ev.get("session_id")
                    if sid and not session_id:
                        session_id = str(sid)
                        open_log(session_id)
                        if on_session_id:
                            try:
                                on_session_id(session_id)
                            except Exception:
                                log.exception("on_session_id callback failed")
                    elif sid and log_file is None:
                        open_log(str(sid))

                    if log_file is not None:
                        log_file.write(line + "\n")
                        log_file.flush()

                    ev_type = str(ev.get("type") or "").strip().lower()
                    part = ev.get("part") if isinstance(ev.get("part"), dict) else {}

                    # Capture model name if reported in stream events.
                    for m_candidate in (
                        part.get("modelID"),
                        part.get("model"),
                        ev.get("modelID"),
                        ev.get("model"),
                    ):
                        if isinstance(m_candidate, str) and m_candidate.strip():
                            detected_model = m_candidate.strip()
                            break

                    if ev_type == "step_start":
                        step_idx += 1
                    elif ev_type == "text":
                        txt = part.get("text")
                        if isinstance(txt, str) and txt:
                            step_texts.setdefault(step_idx, []).append(txt)
                            all_texts.append(txt)
                            if txt.strip():
                                last_text_step = step_idx
                    elif ev_type == "tool_use":
                        steps += 1
                        tool_name = str(part.get("tool") or part.get("name") or "tool").strip()
                        state = part.get("state") if isinstance(part.get("state"), dict) else {}
                        last_step = _describe_tool(tool_name, state)
                        status = str(state.get("status") or "completed").lower()
                        done = status in ("completed", "done")
                        inp = state.get("input") if isinstance(state.get("input"), dict) else {}
                        tlow = tool_name.lower()
                        if _is_subagent_tool(tlow):
                            label = _subagent_label(inp)
                            child_sid = _subagent_child_session_id(state)
                            if child_sid:
                                log.debug(
                                    "opencode: subagent %r spawned child session %s",
                                    tlow,
                                    child_sid,
                                )
                            # A spawn is running until its tool state reports completion.
                            emit_subtask(label, False)
                            if done:
                                emit_subtask(label, True)
                        elif tlow == "todowrite":
                            todos = inp.get("todos")
                            if isinstance(todos, list):
                                for item in todos:
                                    if not isinstance(item, dict):
                                        continue
                                    content = str(item.get("content") or "").strip()
                                    if not content:
                                        continue
                                    istatus = str(item.get("status") or "").lower()
                                    emit_subtask(content[:160], istatus in ("completed", "done"))
                    elif ev_type == "error":
                        errors.append(_extract_error_text(ev))
                p.wait()
            finally:
                stop_ticker.set()
                if log_file:
                    log_file.close()

            if timed_out.is_set():
                raise subprocess.TimeoutExpired(cmd, timeout)

            model_label = _normalize_model_label(detected_model or default_model or self.model)

            if not saw_event and p.returncode != 0:
                err.seek(0)
                stderr_tail = err.read()[-2000:].strip()
                return AgentResult(
                    text=f"⚠️ OpenCode failed (exit {p.returncode}):\n\n```\n{stderr_tail}\n```",
                    session_id=session_id,
                    is_error=True,
                    model=model_label,
                )

            final_step_text = (
                "".join(step_texts.get(last_text_step, [])).strip()
                if last_text_step is not None
                else ""
            )
            # A late postscript (e.g. a background subagent finishing) also ends in
            # STATUS, so publish the longest STATUS step — but only when the final step
            # itself carries STATUS, leaving other turn shapes untouched.
            status_steps = [
                t
                for t in ("".join(parts).strip() for parts in step_texts.values())
                if t and _STATUS_LINE_RE.search(t)
            ]
            if not final_step_text:
                text = "".join(all_texts).strip()
            elif _STATUS_LINE_RE.search(final_step_text):
                text = max(status_steps, key=len) if status_steps else final_step_text
            else:
                text = final_step_text

            if errors:
                detail = "\n".join(errors)
                return AgentResult(
                    text=_format_error_message(detail),
                    session_id=session_id,
                    is_error=True,
                    model=model_label,
                )

            if p.returncode != 0 and not text:
                err.seek(0)
                stderr_tail = err.read()[-2000:].strip()
                return AgentResult(
                    text=f"⚠️ OpenCode failed (exit {p.returncode}):\n\n```\n{stderr_tail}\n```",
                    session_id=session_id,
                    is_error=True,
                    model=model_label,
                )

            return AgentResult(
                text=text or "(no output)",
                session_id=session_id,
                is_error=False,
                model=model_label,
            )

    def _task_config_content(self, existing: str | None = None, phase: str | None = None) -> str:
        """Merge task permissions + agent pins into a user config, falling back safely."""
        if existing:
            try:
                cfg = json.loads(existing)
            except (json.JSONDecodeError, TypeError, ValueError):
                log.warning(
                    "ignoring invalid OPENCODE_CONFIG_CONTENT; using default task config",
                    exc_info=True,
                )
            else:
                if isinstance(cfg, dict):
                    # Keep the task-permission baseline even when the user config
                    # omits or only partially sets it: headless runs cannot answer
                    # interactive permission prompts.
                    permission = cfg.get("permission")
                    if permission is None:
                        cfg["permission"] = dict(DEFAULT_TASK_PERMISSION)
                    elif isinstance(permission, dict):
                        # Respect an explicit deny-all baseline: never
                        # re-enable web tools the user meant to block.
                        if permission.get("*") != "deny":
                            for tool in DEFAULT_TASK_PERMISSION:
                                permission.setdefault(tool, "allow")
                    return self._config_content(cfg, phase)
                log.warning(
                    "ignoring non-object OPENCODE_CONFIG_CONTENT; using default task config"
                )
        return self._config_content(TASK_PERMISSION_CONFIG, phase)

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
        if resume:
            full_prompt = (
                f"<bridge_context>\n{system_instructions}\n</bridge_context>\n\n"
                f"{prompt}"
            )
        else:
            full_prompt = (
                f"<bridge_instructions>\n{system_instructions}\n</bridge_instructions>\n\n"
                f"{prompt}"
            )

        env = {**self.base_env, "GIT_TERMINAL_PROMPT": "0", **env_extra}
        content = self._task_config_content(env.get("OPENCODE_CONFIG_CONTENT"), phase)
        # Always pass config through the environment (never a per-session file) so
        # nothing is written inside the worktree or the log directory.
        env["OPENCODE_CONFIG_CONTENT"] = content
        candidates = resolve_model_candidates(model_override, self.models)
        attempt_session_id = session_id
        attempt_resume = resume
        last_res: AgentResult | None = None
        live_server: OpenCodeLiveServer | None = None
        live_stream: OpenCodeLiveStream | None = None
        touched_sessions: set[str] = set()
        run_env = env
        server_url: str | None = None
        try:
            # Start one private server for the whole task so SSE events can feed
            # the live transcript. Any failure falls back to the historical
            # ``--standalone`` path with no live streaming.
            try:
                live_server = OpenCodeLiveServer(
                    self.opencode_bin, cwd=cwd, env=env, log_dir=log_dir
                )
                if live_server.start():
                    server_url = live_server.url
                    run_env = live_server.env
                    if live_server.proc is not None:
                        # Register the server too so a forced stop/cancel takes
                        # down the private server along with the run process.
                        register_proc(procs, live_server.proc, task.id, None)
                    live_stream = OpenCodeLiveStream(
                        server_url, live_server.password, task_id=task.id
                    )
                    live_stream.start()
                else:
                    live_server = None
            except Exception:  # noqa: BLE001 - live streaming must never fail a run
                log.warning(
                    "OpenCode: live transcript setup failed; continuing without it",
                    exc_info=True,
                )
                if live_server is not None:
                    live_server.stop()
                live_server = None
                live_stream = None
                run_env = env
                server_url = None

            if attempt_session_id:
                touched_sessions.add(attempt_session_id)
                if live_stream is not None:
                    live_stream.track(attempt_session_id)

            for idx, effective_model in enumerate(candidates):
                if idx and cancelled is not None and cancelled():
                    # A stop landed between model-fallback attempts: return the
                    # failed attempt instead of spawning another agent process.
                    log.info("task %s: stop observed; skipping the model fallback", task.id)
                    assert last_res is not None
                    return last_res
                cmd = self._build_cmd(
                    full_prompt,
                    session_id=attempt_session_id,
                    resume=attempt_resume,
                    model=effective_model,
                    agent_name=self.agent_name,
                    server_url=server_url,
                )
                log.info(
                    "task %s: running opencode (%s%s) in %s",
                    task.id,
                    f"resume {attempt_session_id[:12]}" if attempt_resume and attempt_session_id else "new",
                    f", model={effective_model}" if effective_model else "",
                    cwd,
                )
                res = self._run_streaming(
                    cmd=cmd,
                    cwd=cwd,
                    env=run_env,
                    timeout=timeout,
                    procs=procs,
                    on_progress=on_progress,
                    on_session_id=on_session_id,
                    on_subtask=on_subtask,
                    log_dir=log_dir,
                    known_session_id=attempt_session_id if attempt_resume else None,
                    default_model=effective_model,
                    card_id=task.id,
                )
                if res.session_id:
                    touched_sessions.add(res.session_id)
                    if live_stream is not None:
                        live_stream.track(res.session_id)
                last_res = res
                if (
                    res.is_error
                    and idx + 1 < len(candidates)
                    and is_model_fallback_error(res.text)
                ):
                    next_model = candidates[idx + 1]
                    log.warning(
                        "task %s: opencode model %r failed; retrying with %r",
                        task.id,
                        effective_model or "default",
                        next_model or "default",
                    )
                    if res.session_id and self.extract_tool_calls(res.session_id, log_dir):
                        attempt_session_id = res.session_id
                        attempt_resume = True
                    continue
                return res
            assert last_res is not None
            return last_res
        finally:
            if live_stream is not None:
                live_stream.stop()
                touched_sessions.update(live_stream.sessions)
            end_live_sessions(touched_sessions)
            if live_server is not None:
                if live_server.proc is not None:
                    procs.discard(live_server.proc)
                live_server.stop()

    def run_audit(
        self,
        task: Task,
        auditor_prompt: str,
        dossier: str,
        cwd: Path,
        timeout: int,
        procs: set,
    ) -> str:
        full_prompt = (
            f"<auditor_instructions>\n{auditor_prompt}\n</auditor_instructions>\n\n"
            f"{dossier}"
        )
        env = {
            **self.base_env,
            "GIT_TERMINAL_PROMPT": "0",
            "OPENCODE_CONFIG_CONTENT": self._config_content(AUDIT_PERMISSION_CONFIG),
        }
        candidates: list[str | None] = list(self.auditor_models) or [None]
        last_res: AgentResult | None = None
        for idx, audit_model in enumerate(candidates):
            cmd = self._build_cmd(full_prompt, model=audit_model)
            res = self._run_streaming(
                cmd=cmd,
                cwd=cwd,
                env=env,
                timeout=timeout,
                procs=procs,
                default_model=audit_model,
            )
            last_res = res
            if (
                res.is_error
                and idx + 1 < len(candidates)
                and is_model_fallback_error(res.text)
            ):
                next_model = candidates[idx + 1]
                log.warning(
                    "task %s: opencode auditor model %r failed; retrying with %r",
                    task.id,
                    audit_model or "default",
                    next_model or "default",
                )
                continue
            return res.text
        assert last_res is not None
        return last_res.text

    def extract_tool_calls(self, session_id: str, log_dir: Path) -> list[str]:
        path = log_dir / f"{session_id}.jsonl"
        if not path.is_file():
            return []
        calls: list[str] = []
        for ev in iter_jsonl(path):
            if str(ev.get("type") or "").lower() != "tool_use":
                continue
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            tool_name = str(part.get("tool") or part.get("name") or "?").strip()
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            status = str(state.get("status") or "").lower()
            suffix = f" [{status}]" if status and status not in ("completed", "done") else ""
            calls.append(_describe_tool(tool_name, state) + suffix)
        return calls

    def _skills_from_log(self, path: Path) -> list[str]:
        """Collect completed `skill` tool ids from one OpenCode JSONL event log."""
        used: list[str] = []
        seen: set[str] = set()
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for raw in lines:
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            if str(ev.get("type") or "").lower() != "tool_use":
                continue
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            tool_name = str(part.get("tool") or part.get("name") or "").strip().lower()
            if tool_name != "skill":
                continue
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            status = str(state.get("status") or "").strip().lower()
            if status and status not in ("completed", "done"):
                continue
            inp = state.get("input") if isinstance(state.get("input"), dict) else {}
            skill = next(
                (str(inp[key]).strip() for key in ("id", "skill", "name") if inp.get(key)),
                "",
            )
            if skill and skill not in seen:
                seen.add(skill)
                used.append(skill)
        return used

    def _child_session_ids(self, session_id: str, log_dir: Path) -> list[str]:
        """Return subagent session ids referenced by a parent OpenCode JSONL log.

        Child sessions are not written to `log_dir`; their ids only appear inside
        the parent event stream (tool metadata, background jobs and output text).
        Reliable ids (structured metadata/jobs) are returned before ids harvested
        from free-form tool output, so export budgets are not starved by prose.
        """
        path = log_dir / f"{session_id}.jsonl"
        if not path.is_file():
            return []
        reliable: list[str] = []
        derived: list[str] = []
        reliable_seen: set[str] = set()
        derived_seen: set[str] = set()

        def add(value, bucket: list[str], seen: set[str]) -> None:
            cid = str(value or "").strip()
            if not cid or cid == session_id or not cid.startswith("ses_"):
                return
            if cid not in seen:
                seen.add(cid)
                bucket.append(cid)

        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for raw in lines:
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue

            if str(ev.get("type") or "").lower() == "background_wait":
                jobs = ev.get("jobs") if isinstance(ev.get("jobs"), list) else []
                for job in jobs:
                    if not isinstance(job, dict):
                        continue
                    kind = str(job.get("kind") or "").strip().lower()
                    if kind and kind != "subagent":
                        continue
                    add(job.get("id"), reliable, reliable_seen)

            if str(ev.get("type") or "").lower() != "tool_use":
                continue
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            state = part.get("state") if isinstance(part.get("state"), dict) else {}

            metadata = state.get("metadata")
            if isinstance(metadata, dict):
                inner = metadata.get("metadata")
                if isinstance(inner, dict):
                    add(inner.get("sessionID"), reliable, reliable_seen)
                    add(inner.get("session_id"), reliable, reliable_seen)
                add(metadata.get("sessionID"), reliable, reliable_seen)
                add(metadata.get("session_id"), reliable, reliable_seen)

            inp = state.get("input")
            if isinstance(inp, dict):
                add(inp.get("sessionID"), reliable, reliable_seen)
                add(inp.get("session_id"), reliable, reliable_seen)

            output = state.get("output")
            if isinstance(output, str):
                for match in re.finditer(r"ses_[A-Za-z0-9]{10,}", output):
                    add(match.group(0), derived, derived_seen)

        ids: list[str] = []
        seen: set[str] = set()
        for cid in reliable + derived:
            if cid not in seen:
                seen.add(cid)
                ids.append(cid)
        return ids

    def _session_export(self, session_id: str) -> dict | list | None:
        """Export one OpenCode session as JSON, or None when unavailable."""
        env = dict(self.base_env)
        if "PATH" not in env:
            env["PATH"] = os.environ.get("PATH", "")
        try:
            proc = subprocess.run(
                [self.opencode_bin, "session", "export", session_id],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout)
        except (json.JSONDecodeError, TypeError):
            return None

    @staticmethod
    def _skills_from_export(data: dict | list | None) -> list[str]:
        """Collect completed `skill` tool ids from an exported OpenCode session."""
        if isinstance(data, list):
            messages = data
        else:
            messages = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(messages, list):
            return []
        skills: list[str] = []
        seen: set[str] = set()
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, list) or not content:
                content = message.get("parts")
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict):
                    continue
                if str(item.get("type") or "").lower() not in ("tool", "tool_use"):
                    continue
                if str(item.get("name") or item.get("tool") or "").strip().lower() != "skill":
                    continue
                state = item.get("state") if isinstance(item.get("state"), dict) else {}
                status = str(state.get("status") or "").strip().lower()
                if status and status not in ("completed", "done"):
                    continue
                inp = state.get("input") if isinstance(state.get("input"), dict) else {}
                skill = next(
                    (str(inp[key]).strip() for key in ("id", "skill", "name") if inp.get(key)),
                    "",
                )
                if skill and skill not in seen:
                    seen.add(skill)
                    skills.append(skill)
        return skills

    def extract_skills_used(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> list[str]:
        """Return skill ids loaded via the `skill` tool (OpenCode v2 JSONL).

        Includes skills loaded by one level of child/subagent sessions, which are
        resolved from the parent log and either a local `<child>.jsonl` file or
        `opencode session export`.
        """
        path = log_dir / f"{session_id}.jsonl"
        if not path.is_file():
            return []
        used = self._skills_from_log(path)
        seen = set(used)
        exports_left = MAX_CHILD_EXPORTS
        cap_warned = False
        for child_id in self._child_session_ids(session_id, log_dir):
            child_path = log_dir / f"{child_id}.jsonl"
            if child_path.is_file():
                child_skills = self._skills_from_log(child_path)
            elif exports_left > 0:
                exports_left -= 1
                data = self._session_export(child_id)
                child_skills = self._skills_from_export(data) if data is not None else []
            else:
                if not cap_warned:
                    log.debug(
                        "OpenCode: child skill export cap (%d) reached; skipping remaining child sessions",
                        MAX_CHILD_EXPORTS,
                    )
                    cap_warned = True
                child_skills = []
            for skill in child_skills:
                if skill not in seen:
                    seen.add(skill)
                    used.append(skill)
        return used

    def extract_subagent_audits(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> list[SubagentAudit]:
        path = log_dir / f"{session_id}.jsonl"
        if not path.is_file():
            return []
        audits: list[SubagentAudit] = []
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if str(ev.get("type") or "").lower() != "tool_use":
                continue
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            tool_name = str(part.get("tool") or part.get("name") or "").strip().lower()
            if not _is_subagent_tool(tool_name):
                continue
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            inp = state.get("input") if isinstance(state.get("input"), dict) else {}
            call_id = str(part.get("callID") or part.get("id") or f"sub-{len(audits) + 1}")
            desc = _subagent_description(inp)
            stype = _subagent_type(inp)
            name = f"{desc} ({stype})" if stype and stype.lower() not in desc.lower() else desc
            prompt = str(inp.get("prompt") or "").strip()
            output = str(state.get("output") or "").strip()
            audits.append(
                SubagentAudit(
                    id=call_id,
                    name=name,
                    prompt=prompt[:800],
                    tool_calls=[],
                    final_report=output[:1500],
                )
            )
        return audits

    def extract_usage_summary(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> UsageSummary:
        path = log_dir / f"{session_id}.jsonl"
        if not path.is_file():
            return UsageSummary()

        by_model: dict[str, ModelUsage] = {}
        reported_cost = 0.0
        has_reported_cost = False
        default_m = _normalize_model_label(self.model) or "opencode"

        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if str(ev.get("type") or "").lower() != "step_finish":
                continue
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            raw_m = part.get("modelID") or part.get("model") or ev.get("modelID") or ev.get("model")
            m = _normalize_model_label(str(raw_m)) if raw_m else default_m
            m = m or default_m
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}

            inp_tok = int(tokens.get("input") or tokens.get("prompt") or 0)
            out_tok = int(tokens.get("output") or tokens.get("completion") or 0)
            cr_tok = int(cache.get("read") or tokens.get("cache_read") or 0)
            cw_tok = int(cache.get("write") or tokens.get("cache_write") or 0)

            u = by_model.setdefault(m, ModelUsage(model=m))
            u.input_tokens += inp_tok
            u.output_tokens += out_tok
            u.cache_read_tokens += cr_tok
            u.cache_write_tokens += cw_tok

            cost_val = part.get("cost")
            if isinstance(cost_val, (int, float)) and cost_val >= 0:
                has_reported_cost = True
                reported_cost += float(cost_val)
                u.reported_cost_usd = (u.reported_cost_usd or 0.0) + float(cost_val)

        models = list(by_model.values())
        est_parts = [estimate_model_cost_usd(u, env=self.base_env) for u in models]
        known_est = [c for c in est_parts if c is not None]
        estimated = round(sum(known_est), 6) if known_est else None
        return UsageSummary(
            models=models,
            subagent_models=[],
            reported_cost_usd=round(reported_cost, 6) if has_reported_cost else None,
            estimated_cost_usd=estimated,
            cost_note="reported by OpenCode" if has_reported_cost else "estimated via OpenRouter pricing",
        )

    def last_context_tokens(
        self, session_id: str, log_dir: Path | None = None, task_id: str | None = None
    ) -> int | None:
        if log_dir is None:
            return None
        path = log_dir / f"{session_id}.jsonl"
        try:
            if not path.is_file():
                return None
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

        last: int | None = None
        for raw in text.splitlines():
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict) or str(ev.get("type") or "").lower() != "step_finish":
                continue
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else ev.get("tokens")
            if not isinstance(tokens, dict):
                last = None
                continue
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}

            def _tok(value) -> int:
                try:
                    return int(value or 0)
                except (TypeError, ValueError):
                    return 0

            last = (
                _tok(tokens.get("input") or tokens.get("prompt"))
                + _tok(cache.get("read") or tokens.get("cache_read"))
                + _tok(cache.get("write") or tokens.get("cache_write"))
            )
        return last
