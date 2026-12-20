"""Pure-Python long-poll daemon replacing shell hooks and external flock."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any

from .adapters.base import AgentAdapter, AgentRequest
from .config import BridgeConfig
from .ilink.service import ILinkService
from .ilink.store import file_lock, save_json_atomic
from .router import SessionRouter

MAX_PENDING_PER_USER = 5
MAX_DEFERRED_REPLIES = 50


@dataclass
class _MergedTurn:
    user_id: str
    context_token: str | None
    texts: list[str] = field(default_factory=list)
    media_paths: list[Path] = field(default_factory=list)
    key_base: str = ""
    first_seen: float = field(default_factory=time.monotonic)
    last_seen: float = field(default_factory=time.monotonic)

    def to_prompt(self) -> str:
        body = "\n".join(t for t in self.texts if t).strip()
        if body:
            return body
        if self.media_paths:
            return "请查看并分析我发来的附件。"
        return ""


@dataclass
class _ActiveRun:
    cancel_event: threading.Event
    thread: threading.Thread


class BridgeDaemon:
    """Single-process daemon for one WeChat account instance (data_dir-isolated)."""

    def __init__(
        self,
        config: BridgeConfig,
        service: ILinkService,
        adapters: dict[str, AgentAdapter],
        router: SessionRouter | None = None,
    ) -> None:
        self.config = config
        self.service = service
        self.adapters = adapters
        self.router = router or SessionRouter(config, service.store)
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._debounce: dict[str, _MergedTurn] = {}
        self._queues: dict[str, deque[_MergedTurn]] = {}
        self._active: dict[str, _ActiveRun] = {}
        self._latest_ctx: dict[str, str] = {}
        self._deferred_lock = self.service.store.deferred_replies_file.with_name(
            f"{self.service.store.deferred_replies_file.name}.lock"
        )

    def request_stop(self) -> None:
        self._stop.set()
        with self._state_lock:
            for run in self._active.values():
                run.cancel_event.set()

    def _touch_heartbeat(self) -> None:
        try:
            self.service.store.heartbeat_file.touch()
        except OSError:
            pass

    def _flush_commit_pending(self) -> bool:
        path = self.service.store.commit_pending_file
        if not path.exists():
            return True
        try:
            with path.open(encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, ValueError):
            quarantine = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
            try:
                path.replace(quarantine)
            except OSError:
                path.unlink(missing_ok=True)
            return True
        if not isinstance(payload, dict):
            path.unlink(missing_ok=True)
            return True
        if self.service.commit(payload):
            path.unlink(missing_ok=True)
            return True
        return False

    def _commit_after_queue(self, commit_block: dict[str, Any]) -> None:
        if not commit_block:
            return
        save_json_atomic(self.service.store.commit_pending_file, commit_block)
        if self.service.commit(commit_block):
            self.service.store.commit_pending_file.unlink(missing_ok=True)

    def _load_deferred(self) -> list[dict[str, Any]]:
        path = self.service.store.deferred_replies_file
        if not path.exists():
            return []
        try:
            with path.open(encoding="utf-8") as f:
                data = json.load(f)
            return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save_deferred(self, items: list[dict[str, Any]]) -> None:
        save_json_atomic(self.service.store.deferred_replies_file, items[-MAX_DEFERRED_REPLIES:])

    def _enqueue_deferred(self, user_id: str, text: str, key: str | None) -> None:
        with file_lock(self._deferred_lock):
            items = self._load_deferred()
            items.append({"user_id": user_id, "text": text, "key": key, "at": int(time.time())})
            self._save_deferred(items)

    def _deferred_count(self, user_id: str) -> int:
        return sum(1 for item in self._load_deferred() if item.get("user_id") == user_id)

    def _flush_deferred(self, user_id: str, ctx: str | None) -> None:
        if not ctx:
            return
        with file_lock(self._deferred_lock):
            items = self._load_deferred()
            mine = [it for it in items if it.get("user_id") == user_id]
            if not mine:
                return
            others = [it for it in items if it.get("user_id") != user_id]
            remaining: list[dict[str, Any]] = []
            for it in mine:
                res = self.service.send_segments(
                    user_id,
                    ctx,
                    str(it.get("text") or ""),
                    key=it.get("key"),
                    confirm_uncertain=True,
                )
                if res.status == "context_expired":
                    remaining.append(it)
            self._save_deferred(others + remaining)

    def _deliver_reply(self, user_id: str, ctx: str | None, text: str, *, key: str | None = None) -> None:
        with self._state_lock:
            eff_ctx = self._latest_ctx.get(user_id) or ctx
        res = self.service.send_segments(user_id, eff_ctx, text, key=key)
        if res.status == "context_expired":
            self._enqueue_deferred(user_id, text, key)
        elif not res.ok:
            print(f"[warn] send failed user={user_id} status={res.status} detail={res.detail}", file=sys.stderr, flush=True)

    def _is_running(self, user_id: str) -> bool:
        with self._state_lock:
            run = self._active.get(user_id)
            return run is not None and run.thread.is_alive()

    def _message_to_text_and_media(self, msg: dict[str, Any]) -> tuple[str, list[Path]]:
        parts: list[str] = []
        media: list[Path] = []
        quoted = msg.get("quoted_text")
        if quoted:
            parts.append(f"[引用消息：{quoted}]")
        text = str(msg.get("text") or "").strip()
        if text:
            parts.append(text)
        if msg.get("media_path"):
            p = Path(str(msg["media_path"]))
            media.append(p)
            if not text:
                kind = str(msg.get("kind") or "file")
                name = msg.get("file_name") or p.name
                parts.append(f"[收到{kind}：{name}]")
        elif msg.get("media_error"):
            parts.append(f"[附件下载失败：{msg['media_error']}]")
        return "\n".join(parts).strip(), media

    def ingest_messages(self, msgs: list[dict[str, Any]]) -> None:
        for msg in msgs:
            user_id = str(msg.get("from_user_id") or "")
            if not user_id:
                continue
            ctx = msg.get("context_token")
            if ctx:
                with self._state_lock:
                    self._latest_ctx[user_id] = str(ctx)
                self._flush_deferred(user_id, str(ctx))
            body_text, media = self._message_to_text_and_media(msg)
            msg_id = str(msg.get("message_id") or int(time.time() * 1000))

            # Intercept bridge commands immediately (only when single text without media).
            if not media and body_text.startswith("/"):
                res = self.router.handle_command(
                    user_id,
                    body_text,
                    is_running=self._is_running(user_id),
                    deferred_count=self._deferred_count(user_id),
                )
                if res.handled:
                    if res.cancel:
                        with self._state_lock:
                            run = self._active.get(user_id)
                            if run:
                                run.cancel_event.set()
                            self._queues.pop(user_id, None)
                    if res.reset_adapter and res.reset_adapter in self.adapters:
                        self.adapters[res.reset_adapter].reset_session(user_id)
                    if res.reply:
                        self._deliver_reply(user_id, ctx, res.reply, key=f"cmd-{msg_id}")
                    continue

            now = time.monotonic()
            with self._state_lock:
                turn = self._debounce.get(user_id)
                if turn is None:
                    turn = _MergedTurn(
                        user_id=user_id,
                        context_token=str(ctx) if ctx else None,
                        key_base=f"msg-{msg_id}",
                        first_seen=now,
                        last_seen=now,
                    )
                    self._debounce[user_id] = turn
                else:
                    if ctx:
                        turn.context_token = str(ctx)
                    turn.last_seen = now
                if body_text:
                    turn.texts.append(body_text)
                turn.media_paths.extend(media)

    def flush_ready_turns(self, *, force: bool = False) -> None:
        now = time.monotonic()
        ready: list[_MergedTurn] = []
        with self._state_lock:
            for uid in list(self._debounce.keys()):
                turn = self._debounce[uid]
                if force or (now - turn.last_seen) >= self.config.debounce_secs:
                    ready.append(self._debounce.pop(uid))
        for turn in ready:
            self._schedule_turn(turn)

    def _schedule_turn(self, turn: _MergedTurn) -> None:
        with self._state_lock:
            run = self._active.get(turn.user_id)
            if run is not None and run.thread.is_alive():
                q = self._queues.setdefault(turn.user_id, deque())
                if len(q) >= MAX_PENDING_PER_USER:
                    self._deliver_reply(
                        turn.user_id,
                        turn.context_token,
                        "队列已满，请先等待当前任务完成或发送 /stop 中断。",
                        key=f"{turn.key_base}-full",
                    )
                    return
                q.append(turn)
                self._deliver_reply(
                    turn.user_id,
                    turn.context_token,
                    f"当前有任务在执行，已加入队列（第 {len(q)} 条，可发 /stop 中断）。",
                    key=f"{turn.key_base}-queued",
                )
                return
            cancel_ev = threading.Event()
            worker = threading.Thread(
                target=self._run_turn,
                args=(turn, cancel_ev),
                daemon=True,
            )
            self._active[turn.user_id] = _ActiveRun(cancel_event=cancel_ev, thread=worker)
        worker.start()

    def _run_turn(self, turn: _MergedTurn, cancel_ev: threading.Event) -> None:
        uid = turn.user_id
        typing_stop = threading.Event()

        def _typing_loop() -> None:
            self.service.send_typing(uid, active=True)
            while not typing_stop.wait(self.config.typing_interval_secs):
                if cancel_ev.is_set() or self._stop.is_set():
                    break
                self.service.send_typing(uid, active=True)

        typing_thread = threading.Thread(target=_typing_loop, daemon=True)
        typing_thread.start()
        try:
            sess = self.router.get_session(uid)
            adapter = self.adapters.get(sess.backend)
            if adapter is None:
                self._deliver_reply(uid, turn.context_token, f"后端不可用：{sess.backend}", key=f"{turn.key_base}-err")
                return
            req = AgentRequest(
                session_key=uid,
                prompt=turn.to_prompt(),
                cwd=sess.cwd,
                mode=sess.mode,
                session_id=sess.sessions.get(sess.backend),
                media_paths=tuple(turn.media_paths),
                timeout_secs=self.config.agent_timeout_secs,
            )
            result = adapter.send(req, cancel_event=cancel_ev)
            if result.session_id:
                self.router.set_backend_session_id(uid, sess.backend, result.session_id)
            if result.cancelled:
                self._deliver_reply(uid, turn.context_token, "任务已中断。", key=f"{turn.key_base}-cancel")
            elif not result.ok:
                err_msg = result.error or "未知错误"
                prefix = f"[{sess.backend}] 执行失败：{err_msg}"
                body = f"{prefix}\n\n{result.text}" if result.text else prefix
                self._deliver_reply(uid, turn.context_token, body, key=f"{turn.key_base}-fail")
            else:
                reply = result.text or "（已完成，无文本输出）"
                self._deliver_reply(uid, turn.context_token, reply, key=f"{turn.key_base}-reply")
        except Exception as exc:
            self._deliver_reply(
                uid,
                turn.context_token,
                f"执行异常：{type(exc).__name__}: {exc}",
                key=f"{turn.key_base}-exc",
            )
        finally:
            typing_stop.set()
            typing_thread.join(timeout=2)
            self.service.send_typing(uid, active=False)
            next_turn: _MergedTurn | None = None
            with self._state_lock:
                self._active.pop(uid, None)
                if not cancel_ev.is_set() and not self._stop.is_set():
                    q = self._queues.get(uid)
                    if q:
                        next_turn = q.popleft()
                        if not q:
                            self._queues.pop(uid, None)
            if next_turn is not None:
                self._schedule_turn(next_turn)

    def _drain_pending_file(self) -> None:
        pend = self.service.store.pending_file
        if not pend.exists():
            return
        try:
            with pend.open(encoding="utf-8") as f:
                data = json.load(f)
            msgs = data.get("msgs") if isinstance(data, dict) else None
            if isinstance(msgs, list) and msgs:
                self.ingest_messages(msgs)
            pend.unlink(missing_ok=True)
        except (OSError, ValueError):
            quarantine = pend.with_name(f"{pend.name}.corrupt-{int(time.time())}")
            try:
                pend.replace(quarantine)
            except OSError:
                pend.unlink(missing_ok=True)

    def run_once(self, *, poll_timeout: float = 35) -> None:
        self._touch_heartbeat()
        self.flush_ready_turns()
        if not self._flush_commit_pending():
            time.sleep(1.0)
            return
        res = self.service.poll(timeout=poll_timeout)
        if res.status == "ok":
            if res.msgs:
                save_json_atomic(self.service.store.pending_file, {"msgs": res.msgs})
                self._commit_after_queue(res.commit)
                self._drain_pending_file()
            elif res.commit:
                self._commit_after_queue(res.commit)
        elif res.status == "no_token":
            print("[error] not logged in; run `wechat-bridge qrcode` and `login` first", file=sys.stderr, flush=True)
            time.sleep(5.0)
        elif res.status == "token_expired":
            print("[error] token expired; please re-scan QR code", file=sys.stderr, flush=True)
            time.sleep(10.0)
        elif res.status == "token_stale":
            time.sleep(5.0)
        else:
            print(f"[warn] poll error: {res.detail}", file=sys.stderr, flush=True)
            time.sleep(3.0)
        self.flush_ready_turns()

    def run_forever(self) -> int:
        try:
            with file_lock(self.service.store.driver_lock_file, strict=True, blocking=False):
                old_sigterm = signal.signal(signal.SIGTERM, lambda *_: self.request_stop())
                old_sigint = signal.signal(signal.SIGINT, lambda *_: self.request_stop())
                try:
                    self._drain_pending_file()
                    while not self._stop.is_set():
                        # Shorter poll timeout while debounce has buffered messages.
                        with self._state_lock:
                            has_debounce = bool(self._debounce)
                        timeout = 0.5 if has_debounce else 15.0
                        self.run_once(poll_timeout=timeout)
                    return 0
                finally:
                    signal.signal(signal.SIGTERM, old_sigterm)
                    signal.signal(signal.SIGINT, old_sigint)
                    for adapter in self.adapters.values():
                        adapter.close()
        except BlockingIOError:
            print(
                f"another wechat-bridge instance holds {self.service.store.driver_lock_file}",
                file=sys.stderr,
                flush=True,
            )
            return 2
