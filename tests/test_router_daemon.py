"""Unit tests for SessionRouter, BridgeDaemon, and multi-instance isolation."""
from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest

from wechat_bridge.adapters.base import AgentAdapter, AgentRequest, AgentResult
from wechat_bridge.config import BridgeConfig, load_config
from wechat_bridge.daemon import BridgeDaemon
from wechat_bridge.ilink.service import ILinkService, PollResult, SendResult
from wechat_bridge.router import SessionRouter


class _FakeAdapter(AgentAdapter):
    def __init__(self, name: str, *, delay: float = 0.0) -> None:
        self.name = name
        self.delay = delay
        self.requests: list[AgentRequest] = []
        self.resets: list[str] = []

    def send(self, req: AgentRequest, *, on_event=None, cancel_event=None) -> AgentResult:
        self.requests.append(req)
        if self.delay:
            deadline = time.monotonic() + self.delay
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return AgentResult(ok=False, text="", session_id="s-1", cancelled=True, error="cancelled")
                time.sleep(0.02)
        return AgentResult(ok=True, text=f"{self.name}:{req.prompt}", session_id=f"{self.name}-sid")

    def reset_session(self, session_key: str) -> None:
        self.resets.append(session_key)

    def health(self) -> tuple[bool, str]:
        return True, "ok"


class _FakeService:
    def __init__(self, cfg: BridgeConfig) -> None:
        self._real = ILinkService(cfg)
        self.store = self._real.store
        self.sent: list[tuple[str, str | None, str, str | None]] = []
        self.expire_next = False
        self.polls: list[PollResult] = []
        self.commits: list[dict] = []

    def poll(self, *, timeout: float = 35) -> PollResult:
        return self.polls.pop(0) if self.polls else PollResult(status="ok")

    def commit(self, commit_block: dict) -> bool:
        self.commits.append(commit_block)
        return True

    def send_segments(self, to_user_id: str, ctx: str | None, text: str, *, key: str | None = None, confirm_uncertain: bool = False) -> SendResult:
        if self.expire_next:
            self.expire_next = False
            return SendResult(status="context_expired", detail="ret=-2")
        self.sent.append((to_user_id, ctx, text, key))
        return SendResult(status="ok", message_id=f"m{len(self.sent)}")

    def send_typing(self, to_user_id: str, *, active: bool = True) -> bool:
        return True


class RouterAndDaemonTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.repo_a = self.root / "repo-a"
        self.repo_a.mkdir()
        self.outside = Path("/tmp").resolve()
        self.cfg = BridgeConfig(
            data_dir=self.root / "bot1",
            state_dir=self.root / "bot1" / "state",
            allowed_roots=(self.root,),
            default_cwd=self.root,
            debounce_secs=0.05,
            typing_interval_secs=5.0,
        )
        self.service = _FakeService(self.cfg)
        self.codex = _FakeAdapter("codex")
        self.agy = _FakeAdapter("antigravity")
        self.router = SessionRouter(self.cfg, self.service.store)
        self.daemon = BridgeDaemon(
            self.cfg,
            self.service,  # type: ignore[arg-type]
            {"codex": self.codex, "antigravity": self.agy},
            router=self.router,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_router_commands_and_allowed_roots(self) -> None:
        # Unknown slash command passes through to the active agent.
        self.assertFalse(self.router.handle_command("u1", "/compact").handled)

        r_use = self.router.handle_command("u1", "/use agy")
        self.assertTrue(r_use.handled)
        self.assertEqual(self.router.get_session("u1").backend, "antigravity")

        # Reject path outside allowed_roots.
        r_bad_cd = self.router.handle_command("u1", f"/cd {self.outside}")
        self.assertIn("拒绝切换", r_bad_cd.reply)
        self.assertEqual(self.router.get_session("u1").cwd, self.root)

        r_ok_cd = self.router.handle_command("u1", f"/cd {self.repo_a}")
        self.assertIn("已切换目录", r_ok_cd.reply)
        self.assertEqual(r_ok_cd.reset_adapter, "antigravity")
        self.assertEqual(self.router.get_session("u1").cwd, self.repo_a)

        r_mode = self.router.handle_command("u1", "/mode rw")
        self.assertIn("rw", r_mode.reply)
        self.assertEqual(self.router.get_session("u1").mode, "rw")

    def test_daemon_debounce_switch_and_stop(self) -> None:
        self.daemon.ingest_messages(
            [
                {"from_user_id": "u1", "context_token": "c1", "message_id": "1", "text": "hello"},
                {"from_user_id": "u1", "context_token": "c2", "message_id": "2", "text": "world"},
            ]
        )
        time.sleep(0.08)
        self.daemon.flush_ready_turns()
        # Wait for worker thread.
        for _ in range(50):
            if self.service.sent:
                break
            time.sleep(0.02)
        self.assertEqual(len(self.codex.requests), 1)
        self.assertEqual(self.codex.requests[0].prompt, "hello\nworld")
        self.assertEqual(self.service.sent[0][1], "c2")
        self.assertEqual(self.service.sent[0][2], "codex:hello\nworld")

        # Switch to antigravity with delay and cancel via /stop.
        self.agy.delay = 2.0
        self.daemon.ingest_messages(
            [{"from_user_id": "u1", "context_token": "c3", "message_id": "3", "text": "/use agy"}]
        )
        self.daemon.ingest_messages(
            [{"from_user_id": "u1", "context_token": "c4", "message_id": "4", "text": "long task"}]
        )
        self.daemon.flush_ready_turns(force=True)
        time.sleep(0.08)
        self.daemon.ingest_messages(
            [{"from_user_id": "u1", "context_token": "c5", "message_id": "5", "text": "/stop"}]
        )
        for _ in range(50):
            if any("任务已中断" in s[2] for s in self.service.sent):
                break
            time.sleep(0.02)
        self.assertTrue(any("任务已中断" in s[2] for s in self.service.sent))

    def test_deferred_reply_flushes_on_next_message(self) -> None:
        self.service.expire_next = True
        self.daemon._deliver_reply("u1", "old-ctx", "deferred answer", key="k-def")
        self.assertEqual(self.daemon._deferred_count("u1"), 1)
        self.daemon.ingest_messages(
            [{"from_user_id": "u1", "context_token": "fresh-ctx", "message_id": "9", "text": "/status"}]
        )
        self.assertEqual(self.daemon._deferred_count("u1"), 0)
        self.assertEqual(self.service.sent[0][2], "deferred answer")
        self.assertEqual(self.service.sent[0][1], "fresh-ctx")

    def test_multi_instance_data_dir_isolation(self) -> None:
        cfg_a = load_config(data_dir=self.root / "inst-a")
        cfg_b = load_config(data_dir=self.root / "inst-b")
        self.assertNotEqual(cfg_a.data_dir, cfg_b.data_dir)
        self.assertNotEqual(cfg_a.state_dir, cfg_b.state_dir)
        svc_a = ILinkService(cfg_a)
        svc_b = ILinkService(cfg_b)
        svc_a.store.save_owner("owner-a")
        self.assertEqual(svc_a.store.load_owner_ids(), {"owner-a"})
        self.assertEqual(svc_b.store.load_owner_ids(), set())


if __name__ == "__main__":
    unittest.main()
