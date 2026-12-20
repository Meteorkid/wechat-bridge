"""Codex CLI adapter using `codex exec --json` and `codex exec resume --json`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from .base import AgentAdapter, AgentEvent, AgentRequest, AgentResult, EventCallback

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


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


def _split_media(media_paths: tuple[Path, ...]) -> tuple[list[Path], list[Path]]:
    images, others = [], []
    for p in media_paths:
        if p.suffix.lower() in _IMAGE_EXTS:
            images.append(p)
        else:
            others.append(p)
    return images, others


def _format_prompt(prompt: str, other_files: list[Path]) -> str:
    if not other_files:
        return prompt
    listing = "\n".join(f"- {p}" for p in other_files)
    return f"{prompt}\n\n[Attached local files]\n{listing}"


class CodexAdapter(AgentAdapter):
    """Wraps Codex CLI non-interactive exec/resume with safe sandbox defaults."""

    name = "codex"

    def __init__(self, *, binary: str = "codex", model: str = "") -> None:
        self.binary = binary
        self.model = model
        self._lock = threading.Lock()
        self._active: dict[str, subprocess.Popen[str]] = {}

    def build_command(self, req: AgentRequest, last_msg_file: Path) -> tuple[list[str], str]:
        images, others = _split_media(req.media_paths)
        prompt = _format_prompt(req.prompt, others)
        sandbox = "workspace-write" if req.mode == "rw" else "read-only"
        if req.session_id:
            # Verified against codex-cli 0.177.3: `exec resume` does NOT accept -C or -s.
            cmd = [self.binary, "exec", "resume", "--json", "--skip-git-repo-check"]
            cmd.extend(["-c", f'sandbox_mode="{sandbox}"'])
            if req.mode == "rw":
                cmd.extend(["-c", 'approvals_reviewer="auto_review"'])
            if self.model:
                cmd.extend(["-m", self.model])
            for img in images:
                cmd.extend(["-i", str(img)])
            cmd.extend(["-o", str(last_msg_file), req.session_id, prompt])
        else:
            cmd = [self.binary, "exec", "--json", "--skip-git-repo-check", "-C", str(req.cwd), "-s", sandbox]
            if req.mode == "rw":
                cmd.append("--approve-for-me")
            if self.model:
                cmd.extend(["-m", self.model])
            for img in images:
                cmd.extend(["-i", str(img)])
            cmd.extend(["-o", str(last_msg_file), prompt])
        return cmd, prompt

    def send(
        self,
        req: AgentRequest,
        *,
        on_event: EventCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> AgentResult:
        emit = on_event or (lambda _ev: None)
        fd, last_msg_path_str = tempfile.mkstemp(prefix="wb-codex-last-", suffix=".txt")
        os.close(fd)
        last_msg_file = Path(last_msg_path_str)
        cmd, _ = self.build_command(req, last_msg_file)
        session_id = req.session_id
        final_messages: list[str] = []
        other_messages: list[str] = []
        fatal_error = ""
        stderr_lines: list[str] = []
        cancelled = False
        timed_out = False

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(req.cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            last_msg_file.unlink(missing_ok=True)
            return AgentResult(ok=False, text="", session_id=session_id, error=f"failed to start codex: {exc}")

        with self._lock:
            self._active[req.session_key] = proc

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            for line in proc.stderr:
                stderr_lines.append(line.rstrip())
                if len(stderr_lines) > 40:
                    stderr_lines.pop(0)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        deadline = time.monotonic() + req.timeout_secs
        watcher_stop = threading.Event()

        def _watch() -> None:
            nonlocal cancelled, timed_out
            while not watcher_stop.wait(0.2):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    _terminate_proc_group(proc, close_pipes=False)
                    return
                if time.monotonic() >= deadline:
                    timed_out = True
                    _terminate_proc_group(proc, close_pipes=False)
                    return

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_type = ev.get("type")
                if ev_type == "thread.started" and ev.get("thread_id"):
                    session_id = str(ev["thread_id"])
                elif ev_type == "item.completed":
                    item = ev.get("item")
                    if not isinstance(item, dict):
                        continue
                    item_type = item.get("type")
                    if item_type == "agent_message":
                        text = str(item.get("text") or "")
                        if text:
                            if item.get("phase") == "final_answer":
                                final_messages.append(text)
                            else:
                                other_messages.append(text)
                            emit(AgentEvent(kind="text_delta", text=text))
                    elif item_type == "command_execution":
                        cmd_str = str(item.get("command") or "")
                        emit(AgentEvent(kind="tool", tool_name="shell", text=cmd_str[:120]))
                    # NOTE: item.type == "error" can carry non-fatal config warnings.
                elif ev_type in ("turn.failed", "error"):
                    err_obj = ev.get("error") or ev.get("message") or ""
                    fatal_error = (
                        str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj) or fatal_error
                    )
            proc.wait(timeout=10)
        except Exception as exc:
            fatal_error = fatal_error or str(exc)
            _terminate_proc_group(proc)
        finally:
            watcher_stop.set()
            watcher.join(timeout=2)
            stderr_thread.join(timeout=2)
            _close_pipes(proc)
            with self._lock:
                self._active.pop(req.session_key, None)

        file_text = ""
        try:
            file_text = last_msg_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
        finally:
            last_msg_file.unlink(missing_ok=True)

        if cancelled:
            return AgentResult(ok=False, text="", session_id=session_id, cancelled=True, error="cancelled")
        if timed_out:
            return AgentResult(ok=False, text="", session_id=session_id, error=f"timeout after {req.timeout_secs}s")

        text = "\n\n".join(final_messages).strip() or file_text or "\n\n".join(other_messages).strip()
        if proc.returncode != 0 or (fatal_error and not text):
            detail = fatal_error or ("\n".join(stderr_lines[-5:]) if stderr_lines else f"exit {proc.returncode}")
            return AgentResult(ok=False, text=text, session_id=session_id, error=detail)
        return AgentResult(ok=True, text=text, session_id=session_id)

    def reset_session(self, session_key: str) -> None:
        with self._lock:
            proc = self._active.get(session_key)
        if proc is not None:
            _terminate_proc_group(proc)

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
            procs = list(self._active.values())
        for proc in procs:
            _terminate_proc_group(proc)
