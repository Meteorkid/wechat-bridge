"""Antigravity CLI adapter using persistent `agy stream-json` sessions."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading
import time

from .base import AgentAdapter, AgentEvent, AgentRequest, AgentResult, EventCallback


def _close_pipes(proc: subprocess.Popen[str]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _terminate_proc_group(proc: subprocess.Popen[str], *, close_pipes: bool = True) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=2)
    if close_pipes:
        _close_pipes(proc)


def _format_prompt_with_media(prompt: str, media_paths: tuple[Path, ...]) -> str:
    # Official agy stream-json input only accepts `text` blocks.
    if not media_paths:
        return prompt
    listing = "\n".join(f"- {p}" for p in media_paths)
    return f"{prompt}\n\n[Attached local files — inspect with file tools]\n{listing}"


@dataclass
class _WarmWorker:
    proc: subprocess.Popen[str]
    cwd: Path
    mode: str
    conversation_id: str | None = None
    last_used: float = field(default_factory=time.monotonic)
    io_lock: threading.Lock = field(default_factory=threading.Lock)
    stderr_lines: list[str] = field(default_factory=list)


class AntigravityAdapter(AgentAdapter):
    """Keeps one warm `agy --input-format stream-json --output-format stream-json` per session key."""

    name = "antigravity"

    def __init__(self, *, binary: str = "agy", model: str = "", idle_secs: int = 600) -> None:
        self.binary = binary
        self.model = model
        self.idle_secs = idle_secs
        self._lock = threading.Lock()
        self._workers: dict[str, _WarmWorker] = {}

    def build_command(self, req: AgentRequest) -> list[str]:
        cmd = [self.binary, "--input-format", "stream-json", "--output-format", "stream-json"]
        if req.session_id:
            cmd.extend(["--conversation", req.session_id])
        if req.mode == "rw":
            cmd.extend(["--mode", "accept-edits"])
        else:
            cmd.append("--sandbox")
        if self.model:
            cmd.extend(["--model", self.model])
        return cmd

    def _reap_idle_locked(self) -> None:
        now = time.monotonic()
        stale_keys = [
            key
            for key, w in self._workers.items()
            if w.proc.poll() is not None or (now - w.last_used) > self.idle_secs
        ]
        for key in stale_keys:
            worker = self._workers.pop(key)
            _terminate_proc_group(worker.proc)

    def _spawn(self, req: AgentRequest) -> _WarmWorker:
        cmd = self.build_command(req)
        proc = subprocess.Popen(
            cmd,
            cwd=str(req.cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
        worker = _WarmWorker(proc=proc, cwd=req.cwd, mode=req.mode, conversation_id=req.session_id)

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            for line in proc.stderr:
                worker.stderr_lines.append(line.rstrip())
                if len(worker.stderr_lines) > 40:
                    worker.stderr_lines.pop(0)

        threading.Thread(target=_drain_stderr, daemon=True).start()
        return worker

    def _get_or_spawn(self, req: AgentRequest) -> _WarmWorker:
        with self._lock:
            self._reap_idle_locked()
            worker = self._workers.get(req.session_key)
            if worker is not None:
                if (
                    worker.proc.poll() is None
                    and worker.cwd == req.cwd
                    and worker.mode == req.mode
                    and (req.session_id is None or worker.conversation_id == req.session_id)
                ):
                    return worker
                self._workers.pop(req.session_key, None)
                _terminate_proc_group(worker.proc)
            worker = self._spawn(req)
            self._workers[req.session_key] = worker
            return worker

    def _drop_worker(self, session_key: str, worker: _WarmWorker, *, close_pipes: bool = True) -> None:
        with self._lock:
            if self._workers.get(session_key) is worker:
                self._workers.pop(session_key, None)
        _terminate_proc_group(worker.proc, close_pipes=close_pipes)

    def _run_turn(
        self,
        worker: _WarmWorker,
        req: AgentRequest,
        emit: EventCallback,
        cancel_event: threading.Event | None,
    ) -> tuple[AgentResult, bool]:
        """Run one turn on worker. Returns (result, crashed_before_result)."""
        payload = json.dumps(
            {
                "event": "user",
                "message": {"content": _format_prompt_with_media(req.prompt, req.media_paths)},
            },
            ensure_ascii=False,
        )
        cancelled = False
        timed_out = False
        deadline = time.monotonic() + req.timeout_secs
        watcher_stop = threading.Event()

        def _watch() -> None:
            nonlocal cancelled, timed_out
            while not watcher_stop.wait(0.2):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    self._drop_worker(req.session_key, worker, close_pipes=False)
                    return
                if time.monotonic() >= deadline:
                    timed_out = True
                    self._drop_worker(req.session_key, worker, close_pipes=False)
                    return

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
        conv_id = worker.conversation_id or req.session_id
        deltas: list[str] = []
        try:
            assert worker.proc.stdin is not None and worker.proc.stdout is not None
            worker.proc.stdin.write(payload + "\n")
            worker.proc.stdin.flush()
            for raw_line in worker.proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_name = ev.get("event")
                if ev.get("conversation_id"):
                    conv_id = str(ev["conversation_id"])
                    worker.conversation_id = conv_id
                if ev_name == "step_update":
                    step = ev.get("step_update") or {}
                    if step.get("conversation_id"):
                        conv_id = str(step["conversation_id"])
                        worker.conversation_id = conv_id
                    if step.get("step_type") == "agent_response" and step.get("text_delta"):
                        delta = str(step["text_delta"])
                        deltas.append(delta)
                        emit(AgentEvent(kind="text_delta", text=delta))
                    elif step.get("step_type") == "tool" and step.get("tool_name"):
                        emit(AgentEvent(kind="tool", tool_name=str(step["tool_name"])))
                elif ev_name == "result":
                    res = ev.get("result") or {}
                    if res.get("conversation_id"):
                        conv_id = str(res["conversation_id"])
                        worker.conversation_id = conv_id
                    worker.last_used = time.monotonic()
                    status = str(res.get("status") or "").upper()
                    response_text = str(res.get("response") or "".join(deltas)).strip()
                    if status == "SUCCESS":
                        return AgentResult(ok=True, text=response_text, session_id=conv_id), False
                    err = str(res.get("error") or f"agy status={status or 'UNKNOWN'}")
                    return AgentResult(ok=False, text=response_text, session_id=conv_id, error=err), False
        except (OSError, ValueError) as exc:
            if cancelled:
                return AgentResult(ok=False, text="", session_id=conv_id, cancelled=True, error="cancelled"), False
            if timed_out:
                return AgentResult(ok=False, text="", session_id=conv_id, error=f"timeout after {req.timeout_secs}s"), False
            return AgentResult(ok=False, text="", session_id=conv_id, error=f"agy stream error: {exc}"), True
        finally:
            watcher_stop.set()
            watcher.join(timeout=2)
            if cancelled or timed_out or worker.proc.poll() is not None:
                _close_pipes(worker.proc)

        if cancelled:
            return AgentResult(ok=False, text="", session_id=conv_id, cancelled=True, error="cancelled"), False
        if timed_out:
            return AgentResult(ok=False, text="", session_id=conv_id, error=f"timeout after {req.timeout_secs}s"), False
        err_tail = f" ({'; '.join(worker.stderr_lines[-3:])})" if worker.stderr_lines else ""
        return (
            AgentResult(
                ok=False,
                text="".join(deltas).strip(),
                session_id=conv_id,
                error=f"agy exited before result{err_tail}",
            ),
            True,
        )

    def send(
        self,
        req: AgentRequest,
        *,
        on_event: EventCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> AgentResult:
        emit = on_event or (lambda _ev: None)
        for attempt in range(2):
            try:
                worker = self._get_or_spawn(req)
            except OSError as exc:
                return AgentResult(ok=False, text="", session_id=req.session_id, error=f"failed to start agy: {exc}")
            with worker.io_lock:
                result, crashed = self._run_turn(worker, req, emit, cancel_event)
            if not crashed:
                return result
            self._drop_worker(req.session_key, worker)
            # Retry once when resuming a warm session crashed before emitting result.
            if attempt == 0 and result.session_id:
                req = AgentRequest(
                    session_key=req.session_key,
                    prompt=req.prompt,
                    cwd=req.cwd,
                    mode=req.mode,
                    session_id=result.session_id,
                    media_paths=req.media_paths,
                    timeout_secs=req.timeout_secs,
                )
                continue
            return result
        return AgentResult(ok=False, text="", session_id=req.session_id, error="agy crashed")

    def reset_session(self, session_key: str) -> None:
        with self._lock:
            worker = self._workers.pop(session_key, None)
        if worker is not None:
            _terminate_proc_group(worker.proc)

    def health(self) -> tuple[bool, str]:
        resolved = shutil.which(self.binary)
        if not resolved:
            return False, f"binary not found: {self.binary}"
        try:
            out = subprocess.run(
                [resolved, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            ver = (out.stdout or out.stderr).strip().splitlines()
            return (out.returncode == 0, ver[0] if ver else resolved)
        except Exception as exc:
            return False, f"probe error: {type(exc).__name__}"

    def close(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            _terminate_proc_group(worker.proc)
