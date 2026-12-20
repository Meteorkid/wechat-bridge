"""Per-user session state and slash-command routing."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import BridgeConfig, normalize_adapter_name, normalize_mode
from .ilink.store import InstanceStore, file_lock, save_json_atomic

HELP_TEXT = (
    "wechat-bridge 指令：\n"
    "/use codex|agy  切换后端\n"
    "/cd <目录>       切换项目目录（限 allowed_roots 内）\n"
    "/mode ro|rw     切换只读 / 可写沙箱模式（默认 ro）\n"
    "/new            重置当前后端会话\n"
    "/stop           中断当前执行中的任务\n"
    "/status         查看当前状态\n"
    "/help           显示本帮助\n"
    "其他 / 开头指令（如 /compact、/plan）会直接透传给当前 Agent。"
)

BRIDGE_COMMANDS = {"/help", "/status", "/use", "/cd", "/mode", "/new", "/stop"}


@dataclass
class UserSession:
    backend: str
    cwd: Path
    mode: str
    sessions: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "cwd": str(self.cwd),
            "mode": self.mode,
            "sessions": dict(self.sessions),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], config: BridgeConfig) -> UserSession:
        backend = normalize_adapter_name(str(raw.get("backend") or "")) or config.default_adapter
        if backend not in config.enabled_adapters:
            backend = config.default_adapter
        mode = normalize_mode(str(raw.get("mode") or "")) or config.default_mode
        cwd = config.default_cwd
        if raw.get("cwd"):
            try:
                cand = Path(str(raw["cwd"])).expanduser().resolve()
                if cand.is_dir() and _is_within_roots(cand, config.allowed_roots):
                    cwd = cand
            except OSError:
                pass
        raw_sessions = raw.get("sessions")
        sessions = (
            {str(k): str(v) for k, v in raw_sessions.items() if v}
            if isinstance(raw_sessions, dict)
            else {}
        )
        return cls(backend=backend, cwd=cwd, mode=mode, sessions=sessions)


def _is_within_roots(path: Path, roots: tuple[Path, ...]) -> bool:
    for root in roots:
        resolved_root = root.resolve()
        if path == resolved_root or path.is_relative_to(resolved_root):
            return True
    return False


@dataclass(frozen=True)
class CommandResult:
    handled: bool
    reply: str = ""
    cancel: bool = False
    reset_adapter: str | None = None


class SessionRouter:
    """Stores per-user routing state under `<data_dir>/sessions.json`."""

    def __init__(self, config: BridgeConfig, store: InstanceStore) -> None:
        self.config = config
        self.store = store
        self._lock_path = store.sessions_file.with_name(f"{store.sessions_file.name}.lock")

    def get_session(self, user_id: str) -> UserSession:
        data = self.store._load_dict(self.store.sessions_file)
        raw = data.get(user_id)
        if isinstance(raw, dict):
            return UserSession.from_dict(raw, self.config)
        return UserSession(
            backend=self.config.default_adapter,
            cwd=self.config.default_cwd,
            mode=self.config.default_mode,
        )

    def save_session(self, user_id: str, session: UserSession) -> None:
        with file_lock(self._lock_path):
            data = self.store._load_dict(self.store.sessions_file)
            data[user_id] = session.to_dict()
            save_json_atomic(self.store.sessions_file, data)

    def set_backend_session_id(self, user_id: str, backend: str, session_id: str | None) -> None:
        with file_lock(self._lock_path):
            data = self.store._load_dict(self.store.sessions_file)
            raw = data.get(user_id)
            sess = (
                UserSession.from_dict(raw, self.config)
                if isinstance(raw, dict)
                else UserSession(self.config.default_adapter, self.config.default_cwd, self.config.default_mode)
            )
            if session_id:
                sess.sessions[backend] = session_id
            else:
                sess.sessions.pop(backend, None)
            data[user_id] = sess.to_dict()
            save_json_atomic(self.store.sessions_file, data)

    def handle_command(
        self,
        user_id: str,
        text: str,
        *,
        is_running: bool = False,
        deferred_count: int = 0,
    ) -> CommandResult:
        stripped = (text or "").strip()
        if not stripped.startswith("/"):
            return CommandResult(handled=False)
        parts = stripped.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd not in BRIDGE_COMMANDS:
            return CommandResult(handled=False)

        sess = self.get_session(user_id)
        if cmd == "/help":
            return CommandResult(handled=True, reply=HELP_TEXT)

        if cmd == "/status":
            sid = sess.sessions.get(sess.backend) or "（新会话）"
            enabled = ", ".join(self.config.enabled_adapters)
            roots = ", ".join(str(r) for r in self.config.allowed_roots)
            return CommandResult(
                handled=True,
                reply=(
                    f"后端：{sess.backend}（可用：{enabled}）\n"
                    f"目录：{sess.cwd}\n"
                    f"模式：{sess.mode}\n"
                    f"会话：{sid}\n"
                    f"任务状态：{'运行中' if is_running else '空闲'}\n"
                    f"待补发回复：{deferred_count}\n"
                    f"允许目录：{roots}"
                ),
            )

        if cmd == "/stop":
            if not is_running:
                return CommandResult(handled=True, reply="当前没有运行中的任务。")
            return CommandResult(handled=True, reply="正在中断当前任务…", cancel=True)

        if cmd == "/use":
            target = normalize_adapter_name(arg)
            if not target:
                return CommandResult(
                    handled=True,
                    reply=f"用法：/use <{'|'.join(self.config.enabled_adapters)}>",
                )
            if target not in self.config.enabled_adapters:
                return CommandResult(
                    handled=True,
                    reply=f"后端未启用：{target}（已启用：{', '.join(self.config.enabled_adapters)}）",
                )
            sess.backend = target
            self.save_session(user_id, sess)
            return CommandResult(handled=True, reply=f"已切换到后端：{target}（目录：{sess.cwd}，模式：{sess.mode}）")

        if cmd == "/cd":
            if not arg:
                return CommandResult(handled=True, reply="用法：/cd <目录路径>")
            raw_path = Path(arg).expanduser()
            candidate = (raw_path if raw_path.is_absolute() else sess.cwd / raw_path).resolve()
            if not _is_within_roots(candidate, self.config.allowed_roots):
                roots = ", ".join(str(r) for r in self.config.allowed_roots)
                return CommandResult(handled=True, reply=f"拒绝切换：目录超出 allowed_roots（{roots}）")
            if not candidate.is_dir():
                return CommandResult(handled=True, reply=f"目录不存在：{candidate}")
            old_backend = sess.backend
            sess.cwd = candidate
            sess.sessions.pop(old_backend, None)
            self.save_session(user_id, sess)
            return CommandResult(
                handled=True,
                reply=f"已切换目录：{candidate}（已重置 {old_backend} 会话）",
                reset_adapter=old_backend,
            )

        if cmd == "/mode":
            new_mode = normalize_mode(arg)
            if not new_mode:
                return CommandResult(handled=True, reply="用法：/mode ro 或 /mode rw")
            if new_mode == sess.mode:
                return CommandResult(handled=True, reply=f"当前已经是 {new_mode} 模式。")
            sess.mode = new_mode
            self.save_session(user_id, sess)
            desc = "只读沙箱" if new_mode == "ro" else "可写沙箱（安全审批）"
            return CommandResult(
                handled=True,
                reply=f"已切换到 {new_mode}（{desc}）。",
                reset_adapter=sess.backend,
            )

        if cmd == "/new":
            backend = sess.backend
            sess.sessions.pop(backend, None)
            self.save_session(user_id, sess)
            return CommandResult(
                handled=True,
                reply=f"已重置 {backend} 会话，下一条消息将开启新上下文。",
                reset_adapter=backend,
            )

        return CommandResult(handled=False)
