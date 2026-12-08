"""Google Antigravity CLI (`agy`) agent provider.

Runs headless `agy -p --output-format stream-json --sandbox` in each task's isolated
working directory (`~/workspace/kanban-tasks/task-<id>-<slug>/`).

- Uses `agy`'s built-in Linux kernel-namespace `--sandbox` so terminal commands stay
  contained to the task directory without copying OAuth tokens into containers.
- Strips all bridge secrets from the child environment and injects only user-approved
  access credentials (GH_TOKEN, AWS_*, AZURE_CONFIG_DIR).
- Captures `conversation_id` from the `init` NDJSON event and attaches it immediately
  via `on_session_id` so subsequent task comments resume with `--conversation <id>`.
- Streams every NDJSON event into a host-side audit log (`~/.local/share/belphegor/logs/`).
- Runs the auditor read-only (`--mode plan` without `--dangerously-skip-permissions`).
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
from providers.common import AGY_SECRET_KEYS as KB_SECRET_KEYS, PROGRESS_EVERY, SUBTASK_LIST, describe_tool
from providers.streaming import stream_process
from providers.transcripts import format_tool_call, iter_jsonl, parse_json_line

try:  # The live store is shared with the web transcript UI.
    from belphegor.live_transcript import STORE
except Exception:  # pragma: no cover - module arrives with the streaming feature
    STORE = None

log = logging.getLogger("bridge.agy")

BG_CMD_THRESHOLD_SEC = 2.0
NONZERO_EXIT_RE = re.compile(r"exited with code\s+(?!0\b)\d+", re.IGNORECASE)

# Fields agy may use to carry chain-of-thought text. Checked in priority order and
# only the first non-empty string is emitted, so duplicate aliases never double-count.
_AGY_REASONING_KEYS = (
    "reasoning_delta",
    "thought_delta",
    "thinking_delta",
    "reasoning_content",
    "thought",
    "reasoning",
)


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


def _agy_reasoning_delta(step_update: dict) -> str:
    """Return the first non-empty reasoning/thought string carried by a step update."""
    for key in _AGY_REASONING_KEYS:
        value = step_update.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _agy_text_delta(step_update: dict) -> str:
    value = step_update.get("text_delta")
    return value if isinstance(value, str) else ""


class _AgyStreamTracker:
    """Map agy `step_update` deltas onto the shared live store.

    Pure parsing logic (no subprocess) so streaming can be unit-tested; entries are
    buffered until the `conversation_id` is known and then flushed in order.
    """

    def __init__(self, store, *, card_id: str | None = None, agent: str = "agy"):
        self.store = store
        self.agent = agent
        self.card_id = str(card_id) if card_id is not None else None
        self.session_id: str | None = None
        self._pending: list[dict] = []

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
        etype = ev.get("event")
        if etype == "init":
            self.begin(ev.get("conversation_id") or ev.get("session_id"))
            return
        if etype == "result":
            payload = ev.get("result") if isinstance(ev.get("result"), dict) else ev
            self.begin(payload.get("conversation_id") or payload.get("session_id"))
            return
        if etype != "step_update":
            return
        su = ev.get("step_update")
        if not isinstance(su, dict):
            return
        self.begin(su.get("conversation_id") or su.get("session_id"))

        raw_idx = su.get("step_index")
        if raw_idx is None:
            raw_idx = su.get("sidx")
        try:
            sidx = int(raw_idx) if raw_idx is not None else 0
        except (TypeError, ValueError):
            sidx = 0
        state = str(su.get("state") or "").upper()
        done = state in ("DONE", "ERROR", "FAILED", "DENIED")
        status = state or None

        reasoning = _agy_reasoning_delta(su) or _agy_reasoning_delta(ev)
        if reasoning:
            self._emit(f"agy:{sidx}:reasoning", "reasoning", delta=reasoning, status=status, done=done)

        text = _agy_text_delta(su)
        if text:
            self._emit(f"agy:{sidx}:text", "text", delta=text, status=status, done=done)

        tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
        step_type = str(su.get("step_type") or "").lower()
        tname = str(su.get("tool_name") or tinfo.get("name") or "")
        if step_type in ("tool", "subagent") or tname:
            call_id = str(
                su.get("tool_call_id")
                or su.get("tool_use_id")
                or su.get("call_id")
                or tinfo.get("id")
                or tinfo.get("call_id")
                or ""
            )
            key = f"tool:{call_id}" if call_id else f"agy:{sidx}:tool"
            self._emit(key, "tool", tool=tname or None, status=status, done=done)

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


def _describe_tool(tool_name: str, params: dict | None) -> str:
    inp = params or {}
    detail = (
        inp.get("toolSummary")
        or inp.get("CommandLine")
        or inp.get("Path")
        or inp.get("TargetFile")
        or inp.get("Query")
        or inp.get("Pattern")
        or inp.get("url")
        or inp.get("command")
        or inp.get("file_path")
        or ""
    )
    return describe_tool(tool_name or "?", str(detail))


class AgyAgent(AgentProvider):
    name = "agy"
    needs_auth_proxy = False

    def __init__(
        self,
        agy_bin: str,
        model: str | None = None,
        effort: str | None = None,
        auditor_model: str | None = None,
        disable_slash_commands: bool = False,
        base_env: dict[str, str] | None = None,
    ):
        self.agy_bin = agy_bin
        self.models = parse_model_list(model)
        self.model = self.models[0] if self.models else None
        self.effort = effort or None
        self.auditor_models = parse_model_list(auditor_model) or list(self.models)
        self.auditor_model = self.auditor_models[0] if self.auditor_models else None
        self.disable_slash_commands = disable_slash_commands
        self.base_env = {
            k: v for k, v in (base_env or os.environ).items() if k not in KB_SECRET_KEYS
        }

    def executables(self) -> list[str]:
        return [self.agy_bin]

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "AgyAgent":
        agy_bin = env.get("AGY_BIN") or shutil.which("agy") or "/usr/bin/agy"
        return cls(
            agy_bin=agy_bin,
            model=env.get("BELPHEGOR_AGY_MODEL"),
            effort=env.get("BELPHEGOR_AGY_EFFORT"),
            auditor_model=env.get("BELPHEGOR_AUDITOR_MODEL"),
            disable_slash_commands=env.get("BELPHEGOR_AGY_DISABLE_SLASH_COMMANDS", "0") == "1",
            base_env=env,
        )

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
        buffered_lines: list[str] = []
        session_id = known_session_id
        log_file = None

        # Audits pass neither a card id nor a known session, so they stay off the
        # live transcript; normal task turns buffer deltas until init reveals the id.
        _store = _live_store()
        tracker = (
            _AgyStreamTracker(_store, card_id=card_id)
            if _store is not None and (card_id is not None or known_session_id)
            else None
        )
        if tracker is not None and known_session_id:
            tracker.begin(known_session_id)

        def emit_subtask(item_text: str, is_completed: bool) -> None:
            if on_subtask and item_text:
                try:
                    on_subtask(SUBTASK_LIST, item_text, is_completed)
                except Exception:
                    log.warning("on_subtask callback failed", exc_info=True)

        def open_log(sid: str):
            nonlocal log_file
            if log_dir and log_file is None:
                log_dir.mkdir(parents=True, exist_ok=True)
                log_file = open(log_dir / f"{sid}.jsonl", "a", encoding="utf-8")
                for line in buffered_lines:
                    log_file.write(line)
                buffered_lines.clear()
                log_file.flush()

        if session_id and log_dir:
            open_log(session_id)

        with stream_process(
            cmd, cwd=cwd, env=env, timeout=timeout, procs=procs, card_id=card_id
        ) as sp:
            p, err, timed_out = sp.proc, sp.stderr, sp.timed_out

            started = time.time()
            steps = 0
            last_step: str | None = None
            result_payload: dict | None = None
            step_texts: dict[int, list[str]] = {}
            completed_text_steps: set[int] = set()
            last_text_step: int | None = None
            max_step_index: int = -1
            subtask_lock = threading.Lock()
            open_subtasks: dict[str, bool] = {}  # item_text -> is_completed
            failed_subtasks: set[str] = set()
            swarm_members: dict[str, str] = {}   # roster name -> item_text
            workflow_steps: dict[int, str] = {}  # step_index -> item_text
            cmd_steps: dict[int, str] = {}       # step_index -> item_text
            cmd_timers: dict[int, threading.Timer] = {}
            stop_ticker = threading.Event()

            def track_subtask(label: str, done: bool) -> None:
                with subtask_lock:
                    if open_subtasks.get(label) == done:
                        return
                    open_subtasks[label] = done
                emit_subtask(label, done)

            def _format_subagent_label(role: str, ttype: str) -> str:
                r = (role or ttype or "subagent").strip()
                t = (ttype or "").strip()
                label = f"[subagent] {r}" + (f" ({t})" if t and t.lower() not in r.lower() else "")
                return label[:160]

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
                    elif log_dir:
                        buffered_lines.append(line)

                    ev = parse_json_line(line)
                    if ev is None:
                        continue

                    if tracker is not None:
                        tracker.handle(ev)

                    ev_type = ev.get("event")
                    if ev_type == "init":
                        cid = ev.get("conversation_id")
                        if cid and not session_id:
                            session_id = cid
                            open_log(cid)
                            if on_session_id:
                                try:
                                    on_session_id(cid)
                                except Exception:
                                    log.exception("on_session_id callback failed")
                    elif ev_type == "step_update":
                        su = ev.get("step_update") or {}
                        cid = su.get("conversation_id")
                        if cid and not session_id:
                            session_id = cid
                            open_log(cid)
                            if on_session_id:
                                try:
                                    on_session_id(cid)
                                except Exception:
                                    log.exception("on_session_id callback failed")
                        step_type = str(su.get("step_type") or "").lower()
                        tinfo = su.get("tool_info") or {}
                        tname = str(su.get("tool_name") or tinfo.get("name") or "")
                        params = tinfo.get("parameters") or {}
                        tstate = str(su.get("state") or "").upper()
                        sidx = int(su.get("step_index") or 0)

                        if step_type == "subagent" or tname in ("invoke_subagent", "browser_subagent"):
                            subagents = ((su.get("subagent_info") or {}).get("subagents") or [])
                            if tstate == "ACTIVE":
                                steps += 1
                                labels: list[str] = []
                                for sub in subagents:
                                    labels.append(
                                        _format_subagent_label(
                                            str(sub.get("role") or ""),
                                            str(sub.get("type_name") or ""),
                                        )
                                    )
                                if not labels:
                                    labels.append(
                                        _format_subagent_label(
                                            str(params.get("Role") or params.get("TaskName") or ""),
                                            str(params.get("TypeName") or ""),
                                        )
                                    )
                                last_step = labels[0]
                                for lbl in labels:
                                    track_subtask(lbl, False)
                        elif step_type == "tool" or tname in ("swarm", "run_workflow", "manage_subagents", "run_command"):
                            if tstate == "ACTIVE":
                                steps += 1
                                last_step = _describe_tool(tname or "?", params)
                                if tname == "swarm":
                                    act = str(params.get("action") or "").lower()
                                    if act == "add":
                                        base = str(params.get("name") or "worker").strip()
                                        model = str(params.get("model") or "").strip()
                                        tasks_arg = params.get("tasks") or []
                                        n_arg = int(params.get("n") or 1)
                                        count = len(tasks_arg) if isinstance(tasks_arg, list) and tasks_arg else n_arg
                                        names = [f"{base}-{i}" for i in range(1, count + 1)] if count > 1 else [base]
                                        for mname in names:
                                            label = f"[swarm] {mname}" + (f" ({model})" if model else "")
                                            swarm_members[mname] = label[:160]
                                            track_subtask(label[:160], False)
                                    elif act == "kill":
                                        mname = str(params.get("name") or "").strip()
                                        if mname in swarm_members:
                                            track_subtask(swarm_members[mname], True)
                                elif tname == "run_workflow":
                                    desc = str(params.get("Description") or "workflow").strip()
                                    label = f"[workflow] {desc[:120]}"
                                    workflow_steps[sidx] = label
                                    track_subtask(label, False)
                                elif tname == "run_command":
                                    raw_cmd = str(params.get("toolSummary") or params.get("CommandLine") or "command")
                                    cmd_label = f"[cmd] {' '.join(raw_cmd.split())[:120]}"
                                    cmd_steps[sidx] = cmd_label

                                    def _on_long_cmd(step_i: int = sidx, lbl: str = cmd_label) -> None:
                                        with subtask_lock:
                                            if step_i not in cmd_timers:
                                                return
                                        track_subtask(lbl, False)

                                    t = threading.Timer(BG_CMD_THRESHOLD_SEC, _on_long_cmd)
                                    t.daemon = True
                                    with subtask_lock:
                                        cmd_timers[sidx] = t
                                    t.start()
                            elif tstate in ("DONE", "ERROR", "FAILED", "DENIED"):
                                out_text = str(tinfo.get("output") or "")
                                if tname == "run_workflow" and sidx in workflow_steps:
                                    if "background" not in out_text.lower() and tstate == "DONE":
                                        track_subtask(workflow_steps[sidx], True)
                                elif tname == "run_command":
                                    with subtask_lock:
                                        t = cmd_timers.pop(sidx, None)
                                        if t is not None:
                                            t.cancel()
                                    raw_cmd = str(params.get("toolSummary") or params.get("CommandLine") or "command")
                                    cmd_label = cmd_steps.get(sidx) or f"[cmd] {' '.join(raw_cmd.split())[:120]}"
                                    dur = float(su.get("duration_seconds") or 0.0)
                                    if "background task" in out_text.lower():
                                        track_subtask(cmd_label, False)
                                    elif cmd_label in open_subtasks or dur >= BG_CMD_THRESHOLD_SEC:
                                        cmd_failed = tstate != "DONE" or bool(NONZERO_EXIT_RE.search(out_text))
                                        if cmd_failed:
                                            failed_subtasks.add(cmd_label)
                                            track_subtask(cmd_label, False)
                                        else:
                                            failed_subtasks.discard(cmd_label)
                                            track_subtask(cmd_label, True)
                                elif tname == "manage_subagents" and str(params.get("Action") or "").lower() == "kill_all":
                                    for lbl in list(open_subtasks):
                                        if lbl.startswith("[subagent]") and not open_subtasks[lbl]:
                                            track_subtask(lbl, True)
                        elif step_type == "agent_response":
                            if su.get("text_delta"):
                                delta = su["text_delta"]
                                step_texts.setdefault(sidx, []).append(delta)
                                if delta.strip():
                                    last_text_step = sidx
                            if isinstance(sidx, int) and str(su.get("state") or "").upper() == "DONE":
                                completed_text_steps.add(sidx)
                        if isinstance(sidx, int) and sidx > max_step_index:
                            max_step_index = sidx
                    elif ev_type == "result":
                        result_payload = ev.get("result") or ev
                        cid = result_payload.get("conversation_id")
                        if cid and not session_id:
                            session_id = cid
                            open_log(cid)
                            if on_session_id:
                                try:
                                    on_session_id(cid)
                                except Exception:
                                    log.exception("on_session_id callback failed")
                p.wait()
            finally:
                stop_ticker.set()
                with subtask_lock:
                    for t in cmd_timers.values():
                        t.cancel()
                    cmd_timers.clear()
                if log_file:
                    log_file.close()

            if timed_out.is_set():
                raise subprocess.TimeoutExpired(cmd, timeout)

            detected_model = self._detect_model(session_id) or default_model or self.model

            if result_payload is None:
                err.seek(0)
                stderr_tail = err.read()[-2000:].strip()
                return AgentResult(
                    text=f"⚠️ Agy failed (exit {p.returncode}):\n\n```\n{stderr_tail}\n```",
                    session_id=session_id,
                    is_error=True,
                    model=detected_model,
                )

            status = str(result_payload.get("status") or "SUCCESS").upper()
            # Use only the final agent_response step so intermediate background-wait chatter
            # (e.g. "Running cargo test... waiting for build to finish.") doesn't pollute the reply.
            final_step_text = "".join(step_texts.get(last_text_step, [])).strip() if last_text_step is not None else ""
            result_response = (result_payload.get("response") or "").strip()
            text = final_step_text or result_response
            denied = result_payload.get("denied_actions") or []
            err_msg = result_payload.get("error")

            # Workaround for an `agy --conversation` stream-json quirk: once an earlier turn
            # in a conversation fails, subsequent resumed turns can still emit status="ERROR"
            # with the stale error string even after the new turn streams a completed final
            # agent_response (state="DONE") and populates result.response.
            if (
                status != "SUCCESS"
                and known_session_id
                and last_text_step is not None
                and last_text_step in completed_text_steps
                and last_text_step == max_step_index
                and final_step_text
                and result_response
            ):
                log.warning(
                    "ignoring stale agy result status=%s on resumed session %s "
                    "(final agent_response step %d completed cleanly): %s",
                    status,
                    session_id or known_session_id,
                    last_text_step,
                    err_msg,
                )
                status = "SUCCESS"

            if status == "SUCCESS":
                # Any subagents, swarm workers, workflows, or background tasks launched during
                # a clean turn have finished by the time the turn ends; mark non-failed ones checked.
                for lbl, is_done in list(open_subtasks.items()):
                    if not is_done and lbl not in failed_subtasks:
                        track_subtask(lbl, True)

            if status != "SUCCESS":
                detail = err_msg or text or "(no details)"
                return AgentResult(
                    text=f"⚠️ Agy ended with status `{status}`:\n\n{detail}",
                    session_id=session_id,
                    is_error=True,
                    model=detected_model,
                )
            if denied and not text:
                names = ", ".join(d.get("display_name") or d.get("action") or "?" for d in denied)
                return AgentResult(
                    text=f"⚠️ Agy could not proceed because headless permissions denied: {names}.",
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
        # `phase` only affects prompt pre-loading; `.agents/skills` always holds
        # every core skill because agy loads them from disk.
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

        base_cmd = [
            self.agy_bin,
            "-p",
            full_prompt,
            "--output-format",
            "stream-json",
            "--sandbox",
            "--dangerously-skip-permissions",
        ]
        if self.disable_slash_commands:
            base_cmd.append("--disable-slash-commands")
        if resume and session_id:
            base_cmd += ["--conversation", session_id]

        # Build deduplicated model fallback chain so transient backend model-list
        # degradation (e.g. orchestrator model temporarily unrecognized) falls back
        # cleanly instead of failing the card.
        model_candidates = resolve_model_candidates(
            model_override, self.models, include_none=True
        )

        env = {**self.base_env, "GIT_TERMINAL_PROMPT": "0", **env_extra}
        log.info(
            "task %s: running agy (%s) in %s",
            task.id,
            f"resume {session_id[:8]}" if resume and session_id else "new",
            cwd,
        )
        res: AgentResult | None = None
        try:
            for idx, effective_model in enumerate(model_candidates):
                if idx and cancelled is not None and cancelled():
                    # A stop landed between model-fallback attempts: return the
                    # failed attempt instead of spawning another agent process.
                    log.info("task %s: stop observed; skipping the model fallback", task.id)
                    assert res is not None
                    return res
                cmd = list(base_cmd)
                if effective_model:
                    cmd += ["--model", effective_model]
                if self.effort:
                    cmd += ["--effort", self.effort]
                res = self._run_streaming(
                    cmd=cmd,
                    cwd=cwd,
                    env=env,
                    timeout=timeout,
                    procs=procs,
                    on_progress=on_progress,
                    on_session_id=on_session_id,
                    on_subtask=on_subtask,
                    log_dir=log_dir,
                    known_session_id=session_id if resume else None,
                    default_model=effective_model,
                    card_id=task.id,
                )
                if (
                    effective_model
                    and res.is_error
                    and "invalid model selection" in res.text.lower()
                    and idx + 1 < len(model_candidates)
                ):
                    next_model = model_candidates[idx + 1]
                    log.warning(
                        "task %s: agy rejected --model %r; retrying with %s",
                        task.id,
                        effective_model,
                        repr(next_model) if next_model else "default model",
                    )
                    continue
                return res
            assert res is not None
            return res
        finally:
            store = _live_store()
            if store is not None:
                end_sid = session_id or (res.session_id if res is not None else None)
                if end_sid:
                    try:
                        store.end(end_sid)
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
        full_prompt = (
            f"<auditor_instructions>\n{auditor_prompt}\n</auditor_instructions>\n\n"
            f"{dossier}"
        )
        # Read-only audit: --mode plan + --sandbox, NO --dangerously-skip-permissions.
        # Keep slash-command expansion enabled so --mode plan takes effect.
        base_cmd = [
            self.agy_bin,
            "-p",
            full_prompt,
            "--output-format",
            "stream-json",
            "--sandbox",
            "--mode",
            "plan",
        ]
        env = {**self.base_env, "GIT_TERMINAL_PROMPT": "0"}
        candidates: list[str | None] = list(self.auditor_models) or [None]
        last_res: AgentResult | None = None
        for idx, audit_model in enumerate(candidates):
            cmd = list(base_cmd)
            if audit_model:
                cmd += ["--model", audit_model]
            res = self._run_streaming(
                cmd=cmd,
                cwd=cwd,
                env=env,
                timeout=timeout,
                procs=procs,
                log_dir=None,
            )
            last_res = res
            if (
                res.is_error
                and idx + 1 < len(candidates)
                and is_model_fallback_error(res.text)
            ):
                next_model = candidates[idx + 1]
                log.warning(
                    "task %s: agy auditor model %r failed; retrying with %r",
                    task.id,
                    audit_model or "default",
                    next_model or "default",
                )
                continue
            return res.text
        assert last_res is not None
        return last_res.text

    def extract_tool_calls(self, session_id: str, log_dir: Path) -> list[str]:
        log_file = log_dir / f"{session_id}.jsonl"
        if not log_file.exists():
            return ["(session tool log not found)"]

        calls: dict[tuple[str, int], tuple[str, str, bool]] = {}
        order: list[tuple[str, int]] = []
        for ev in iter_jsonl(log_file):
            if ev.get("event") != "step_update":
                continue
            su = ev.get("step_update") or {}
            stype = str(su.get("step_type") or "").lower()
            if stype not in ("tool", "subagent"):
                continue
            cid = str(su.get("conversation_id") or session_id)
            idx = int(su.get("step_index") or 0)
            key = (cid, idx)
            tinfo = su.get("tool_info") or {}
            tname = su.get("tool_name") or tinfo.get("name") or stype or "?"
            raw_params = (
                su.get("subagent_info") if stype == "subagent" else tinfo.get("parameters")
            ) or {}
            params = json.dumps(raw_params, ensure_ascii=False)[:800]
            state = str(su.get("state") or "").upper()
            is_err = state in ("ERROR", "FAILED", "DENIED") or bool(su.get("error"))
            if key not in calls:
                order.append(key)
            prev_err = calls[key][2] if key in calls else False
            calls[key] = (tname, params, prev_err or is_err)

        if not order:
            return ["(no tool calls recorded)"]
        return [format_tool_call(calls[k][0], calls[k][1], calls[k][2]) for k in order]

    @staticmethod
    def _skill_from_call(tool_name: str, params) -> str:
        """Map one tool call to a skill id using the shared skill/read heuristics."""
        skill_tools = {"skill", "use_skill", "load_skill", "activate_skill"}
        read_tools = {"read", "read_file", "view", "view_file"}
        name = str(tool_name or "").strip().lower()
        if isinstance(params, str):
            params_text = params
            try:
                parsed = json.loads(params)
            except json.JSONDecodeError:
                parsed = None
        else:
            params_text = json.dumps(params or {}, ensure_ascii=False)
            parsed = params if isinstance(params, dict) else None

        if name in skill_tools and isinstance(parsed, dict):
            skill = next(
                (
                    str(parsed[key]).strip()
                    for key in ("skill", "name", "id")
                    if parsed.get(key)
                ),
                "",
            )
            if skill:
                return skill
        if name in read_tools:
            match = re.search(r"skills/([A-Za-z0-9._-]+)/SKILL\.md", params_text)
            if match:
                return match.group(1)
        return ""

    @classmethod
    def _skills_from_transcript(cls, tpath: Path) -> list[str]:
        """Collect skills from `PLANNER_RESPONSE.tool_calls` in an agy transcript."""
        skills: list[str] = []
        seen: set[str] = set()
        try:
            lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for line in lines:
            try:
                step = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(step, dict) or step.get("type") != "PLANNER_RESPONSE":
                continue
            calls = step.get("tool_calls")
            if not isinstance(calls, list):
                continue
            for call in calls:
                if not isinstance(call, dict):
                    continue
                status = str(call.get("status") or call.get("state") or "").upper()
                if status in ("ERROR", "FAILED", "DENIED") or call.get("error"):
                    continue
                skill = cls._skill_from_call(call.get("name"), call.get("args"))
                if skill and skill not in seen:
                    seen.add(skill)
                    skills.append(skill)
        return skills

    def _child_transcript_paths(self, session_id: str, log_dir: Path) -> list[Path]:
        """Return spawned subagent transcripts (children only, never the parent)."""
        paths: list[Path] = []
        seen: set[Path] = set()

        def add(candidate: Path | None) -> bool:
            if candidate is None:
                return False
            try:
                resolved = candidate.resolve()
            except (OSError, RuntimeError):
                resolved = candidate
            if resolved in seen:
                return False
            seen.add(resolved)
            paths.append(candidate)
            return True

        # The parent transcript is only a discovery seed; it is parsed separately.
        parent_tpath = self._transcript_path(session_id)
        if parent_tpath is not None:
            try:
                seen.add(parent_tpath.resolve())
            except (OSError, RuntimeError):
                seen.add(parent_tpath)

        log_file = log_dir / f"{session_id}.jsonl"
        if log_file.is_file():
            try:
                lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            for line in lines:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict) or ev.get("event") != "step_update":
                    continue
                su = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else {}
                stype = str(su.get("step_type") or "").lower()
                if stype == "subagent":
                    sinfo = su.get("subagent_info") if isinstance(su.get("subagent_info"), dict) else {}
                    subs = sinfo.get("subagents") if isinstance(sinfo.get("subagents"), list) else []
                    for sub in subs:
                        if not isinstance(sub, dict):
                            continue
                        cand: Path | None = None
                        log_uri = str(sub.get("log_uri") or "")
                        if log_uri.startswith("file://"):
                            candidate = Path(log_uri[len("file://") :])
                            if candidate.is_file():
                                cand = candidate
                        if cand is None and sub.get("conversation_id"):
                            cand = self._transcript_path(str(sub["conversation_id"]))
                        add(cand)
                elif str(su.get("tool_name") or "") == "swarm":
                    tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                    out_text = str(tinfo.get("output") or "")
                    for cid_m in re.finditer(
                        r'"conversation_id"\s*:\s*"([A-Za-z0-9._-]+)"', out_text
                    ):
                        add(self._transcript_path(cid_m.group(1)))

        # Recursively discover nested subagents/swarm workers referenced in transcripts.
        queue: list[Path] = []
        if parent_tpath is not None:
            queue.append(parent_tpath)
        queue.extend(paths)
        while queue:
            current = queue.pop(0)
            for _, _, child in self._discover_child_agents_in_transcript(current):
                if add(child):
                    queue.append(child)
        return paths

    def extract_skills_used(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> list[str]:
        """Return skills explicitly loaded or read from `.agents/skills`.

        Best effort: agy may also auto-apply skills without a visible tool call.
        Includes skills loaded by one level of spawned subagents.
        """
        log_file = log_dir / f"{session_id}.jsonl"
        if not log_file.is_file():
            return []
        used: list[str] = []
        seen: set[str] = set()
        try:
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for line in lines:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("event") != "step_update":
                continue
            su = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else {}
            if str(su.get("step_type") or "").lower() != "tool":
                continue
            state = str(su.get("state") or "").upper()
            if state in ("ERROR", "FAILED", "DENIED") or su.get("error"):
                continue
            tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            tool_name = str(su.get("tool_name") or tinfo.get("name") or "").strip().lower()
            params = tinfo.get("parameters")
            if params is None:
                params = su.get("parameters")
            skill = self._skill_from_call(tool_name, params)
            if skill and skill not in seen:
                seen.add(skill)
                used.append(skill)

        for tpath in self._child_transcript_paths(session_id, log_dir):
            for skill in self._skills_from_transcript(tpath):
                if skill not in seen:
                    seen.add(skill)
                    used.append(skill)
        return used

    def extract_subagent_audits(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> list[SubagentAudit]:
        log_file = log_dir / f"{session_id}.jsonl"
        if not log_file.exists():
            return []

        order: list[str] = []
        subs: dict[str, dict] = {}
        for line in log_file.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("event") != "step_update":
                continue
            su = ev.get("step_update") or {}
            if str(su.get("step_type") or "").lower() != "subagent":
                continue
            sidx = int(su.get("step_index") or 0)
            for idx, sub in enumerate((su.get("subagent_info") or {}).get("subagents") or []):
                cid = str(sub.get("conversation_id") or "")
                role = str(sub.get("role") or sub.get("type_name") or "subagent").strip()
                ttype = str(sub.get("type_name") or "").strip()
                key = cid or f"step:{sidx}:{idx}:{role}"
                # Upgrade placeholder step key once DONE provides conversation_id
                step_key = f"step:{sidx}:{idx}:{role}"
                if cid and step_key in subs and cid not in subs:
                    subs[cid] = subs.pop(step_key)
                    order = [cid if k == step_key else k for k in order]
                if key not in subs:
                    order.append(key)
                    subs[key] = {}
                entry = subs[key]
                entry["id"] = cid or key
                entry["role"] = role
                entry["type_name"] = ttype
                if sub.get("initial_prompt"):
                    entry["prompt"] = str(sub["initial_prompt"]).strip()[:2000]
                if sub.get("log_uri"):
                    entry["log_uri"] = str(sub["log_uri"])

        audits: list[SubagentAudit] = []
        for key in order:
            info = subs[key]
            role = info.get("role") or "subagent"
            ttype = info.get("type_name") or ""
            label = role + (f" ({ttype})" if ttype and ttype.lower() not in role.lower() else "")
            prompt = info.get("prompt") or ""

            log_uri = info.get("log_uri") or ""
            transcript_path: Path | None = None
            if log_uri.startswith("file://"):
                cand = Path(log_uri[len("file://") :])
                if cand.is_file():
                    transcript_path = cand
            if transcript_path is None and info.get("id") and not str(info["id"]).startswith("step:"):
                cand = (
                    Path.home()
                    / ".gemini"
                    / "antigravity-cli"
                    / "brain"
                    / str(info["id"])
                    / ".system_generated"
                    / "logs"
                    / "transcript.jsonl"
                )
                if cand.is_file():
                    transcript_path = cand

            tool_calls: list[str] = []
            final_report = ""
            if transcript_path is not None:
                steps_raw: list[dict] = []
                for tline in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        steps_raw.append(json.loads(tline))
                    except json.JSONDecodeError:
                        continue
                for i, st in enumerate(steps_raw):
                    if st.get("type") != "PLANNER_RESPONSE":
                        continue
                    next_err = (
                        i + 1 < len(steps_raw)
                        and str(steps_raw[i + 1].get("status") or "").upper() in ("ERROR", "FAILED", "DENIED")
                    )
                    for tc in st.get("tool_calls") or []:
                        tc_name = str(tc.get("name") or "?")
                        tc_args = tc.get("args") or {}
                        args_s = json.dumps(tc_args, ensure_ascii=False)[:800]
                        tool_calls.append(f"- {tc_name}{' [ERROR/DENIED]' if next_err else ''}: {args_s}")
                        if tc_name == "send_message" and tc_args.get("Message"):
                            msg = str(tc_args["Message"]).strip()
                            if len(msg) >= 2 and msg[0] == '"' and msg[-1] == '"':
                                try:
                                    msg = json.loads(msg)
                                except Exception:
                                    pass
                            final_report = str(msg).strip()[:2500]
                    if st.get("content") and not final_report:
                        final_report = str(st["content"]).strip()[:2500]

            audits.append(
                SubagentAudit(
                    id=str(info.get("id") or key),
                    name=label[:160],
                    prompt=prompt,
                    tool_calls=tool_calls,
                    final_report=final_report,
                )
            )
        return audits

    @staticmethod
    def _transcript_path(session_id: str | None) -> Path | None:
        if not session_id:
            return None
        cand = (
            Path.home()
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / session_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        return cand if cand.is_file() else None

    def _detect_model(self, session_id: str | None) -> str | None:
        tpath = self._transcript_path(session_id)
        if tpath is None:
            return None
        last_model: str | None = None
        for line in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                st = json.loads(line)
            except json.JSONDecodeError:
                continue
            if st.get("type") == "PLANNER_RESPONSE" and st.get("model"):
                last_model = str(st["model"]).strip()
        return last_model

    @staticmethod
    def _usage_from_transcript(tpath: Path) -> dict[str, ModelUsage]:
        by_model: dict[str, ModelUsage] = {}
        for line in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                st = json.loads(line)
            except json.JSONDecodeError:
                continue
            if st.get("type") != "PLANNER_RESPONSE":
                continue
            m = str(st.get("model") or "agy").strip() or "agy"
            u = by_model.setdefault(m, ModelUsage(model=m))
            u.input_tokens += int(st.get("input_tokens") or 0)
            u.output_tokens += int(st.get("output_tokens") or 0)
            u.cache_read_tokens += int(st.get("cache_read_tokens") or 0)
        return by_model

    @classmethod
    def _discover_child_agents_in_transcript(cls, tpath: Path) -> list[tuple[str, str, Path]]:
        """Discover spawned subagents and swarm workers referenced inside a `transcript.jsonl`.

        Returns `[(conversation_id, display_name, transcript_path), ...]`.
        """
        found: list[tuple[str, str, Path]] = []
        text = tpath.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            if "logAbsoluteUri" in line:
                for uri_m in re.finditer(r'file://([^"\\\s]+transcript\.jsonl)', line):
                    cand = Path(uri_m.group(1))
                    if cand.is_file():
                        # Try to pull conversation_id from brain/<cid>/.system_generated/...
                        cid = cand.parents[2].name if len(cand.parents) >= 3 else cand.stem
                        found.append((cid, f"subagent {cid[:8]}", cand))
            if '"status":"added"' in line or '\\"status\\":\\"added\\"' in line:
                try:
                    st = json.loads(line)
                    content = str(st.get("content") or "")
                except json.JSONDecodeError:
                    content = line
                for chunk in content.splitlines():
                    chunk = chunk.strip()
                    if not chunk.startswith("{"):
                        continue
                    try:
                        obj = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("status") != "added":
                        continue
                    workers = obj.get("workers") if isinstance(obj.get("workers"), list) else [obj]
                    for w in workers:
                        if not isinstance(w, dict):
                            continue
                        cid = str(w.get("conversation_id") or "").strip()
                        if not cid:
                            continue
                        cand = cls._transcript_path(cid)
                        if cand is not None:
                            wname = str(w.get("name") or cid[:8]).strip()
                            wmodel = str(w.get("model") or "").strip()
                            label = f"[swarm] {wname}" + (f" ({wmodel})" if wmodel else "")
                            found.append((cid, label, cand))
        return found

    def extract_usage_summary(
        self, session_id: str, log_dir: Path, task_id: str | None = None
    ) -> UsageSummary:
        parent_by_model: dict[str, ModelUsage] = {}
        tpath = self._transcript_path(session_id)
        if tpath is not None:
            parent_by_model = self._usage_from_transcript(tpath)

        log_file = log_dir / f"{session_id}.jsonl"
        sub_paths: list[Path] = []
        seen_sub_paths: set[Path] = set()
        if tpath is not None:
            seen_sub_paths.add(tpath.resolve())
            for _, _, cand in self._discover_child_agents_in_transcript(tpath):
                r = cand.resolve()
                if r not in seen_sub_paths:
                    seen_sub_paths.add(r)
                    sub_paths.append(r)

        if log_file.exists():
            last_result_usage: dict | None = None
            for line in log_file.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("event") == "result":
                    usage = (ev.get("result") or ev).get("usage")
                    if isinstance(usage, dict):
                        last_result_usage = usage
                elif ev.get("event") == "step_update":
                    su = ev.get("step_update") or {}
                    if str(su.get("step_type") or "").lower() == "subagent":
                        for sub in (su.get("subagent_info") or {}).get("subagents") or []:
                            luri = str(sub.get("log_uri") or "")
                            cand: Path | None = None
                            if luri.startswith("file://"):
                                p = Path(luri[len("file://") :])
                                if p.is_file():
                                    cand = p
                            if cand is None and sub.get("conversation_id"):
                                cand = self._transcript_path(str(sub["conversation_id"]))
                            if cand is not None:
                                r = cand.resolve()
                                if r not in seen_sub_paths:
                                    seen_sub_paths.add(r)
                                    sub_paths.append(r)
                    elif str(su.get("tool_name") or "") == "swarm":
                        out_text = str((su.get("tool_info") or {}).get("output") or "")
                        for cid_m in re.finditer(r'"conversation_id"\s*:\s*"([A-Za-z0-9._-]+)"', out_text):
                            cand = self._transcript_path(cid_m.group(1))
                            if cand is not None:
                                r = cand.resolve()
                                if r not in seen_sub_paths:
                                    seen_sub_paths.add(r)
                                    sub_paths.append(r)

            if not parent_by_model and last_result_usage:
                m = self.model or "agy"
                parent_by_model[m] = ModelUsage(
                    model=m,
                    input_tokens=int(last_result_usage.get("input_tokens") or 0),
                    output_tokens=int(last_result_usage.get("output_tokens") or 0),
                    cache_read_tokens=int(last_result_usage.get("cache_read_tokens") or 0),
                )

        # Recursively discover any nested grandchild subagents or swarm helper workers.
        sub_by_model: dict[str, ModelUsage] = {}
        queue_paths = list(sub_paths)
        while queue_paths:
            sp = queue_paths.pop(0)
            for m, u in self._usage_from_transcript(sp).items():
                dst = sub_by_model.setdefault(m, ModelUsage(model=m))
                dst.input_tokens += u.input_tokens
                dst.output_tokens += u.output_tokens
                dst.cache_read_tokens += u.cache_read_tokens
            for _, _, cand in self._discover_child_agents_in_transcript(sp):
                r = cand.resolve()
                if r not in seen_sub_paths:
                    seen_sub_paths.add(r)
                    queue_paths.append(r)

        models = list(parent_by_model.values())
        sub_models = list(sub_by_model.values())
        est_parts = [estimate_model_cost_usd(u, env=self.base_env) for u in models + sub_models]
        known = [c for c in est_parts if c is not None]
        est_total = sum(known) if known else None
        return UsageSummary(
            models=models,
            subagent_models=sub_models,
            estimated_cost_usd=est_total,
            cost_note="(estimated via OpenRouter pricing)" if est_total is not None else "",
        )
