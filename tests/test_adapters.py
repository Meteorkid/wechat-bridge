"""Unit tests for CodexAdapter and AntigravityAdapter using fake CLI scripts."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest

from wechat_bridge.adapters.antigravity import AntigravityAdapter
from wechat_bridge.adapters.base import AgentRequest
from wechat_bridge.adapters.codex import CodexAdapter


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class CodexAdapterTest(unittest.TestCase):
    def test_command_shapes_for_new_and_resume(self) -> None:
        adapter = CodexAdapter(binary="codex", model="gpt-test")
        cwd = Path("/tmp/demo-repo")
        img = Path("/tmp/screen.png")
        doc = Path("/tmp/spec.pdf")
        last_msg = Path("/tmp/last.txt")

        cmd_new, prompt_new = adapter.build_command(
            AgentRequest("u1", "check", cwd=cwd, mode="ro", media_paths=(img, doc)),
            last_msg,
        )
        self.assertIn("-C", cmd_new)
        self.assertIn("-s", cmd_new)
        self.assertIn("read-only", cmd_new)
        self.assertIn("-i", cmd_new)
        self.assertIn(str(img), cmd_new)
        self.assertIn(str(doc), prompt_new)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd_new)

        cmd_res, _ = adapter.build_command(
            AgentRequest("u1", "follow up", cwd=cwd, mode="rw", session_id="tid-123"),
            last_msg,
        )
        self.assertIn("resume", cmd_res)
        self.assertNotIn("-C", cmd_res)
        self.assertNotIn("-s", cmd_res)
        self.assertIn('sandbox_mode="workspace-write"', cmd_res)
        self.assertIn('approvals_reviewer="auto_review"', cmd_res)
        self.assertIn("tid-123", cmd_res)

    def test_jsonl_parsing_ignores_config_warning_and_returns_final(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = _write_exec(
                Path(tmp) / "fake_codex.py",
                """
import json, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.177.3"); sys.exit(0)
if "sleep-mode" in " ".join(sys.argv):
    time.sleep(10)
print(json.dumps({"type": "thread.started", "thread_id": "thread-abc"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "error", "message": "ignored setting"}}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "PONG", "phase": "final_answer"}}), flush=True)
print(json.dumps({"type": "turn.completed"}), flush=True)
""",
            )
            adapter = CodexAdapter(binary=str(fake))
            res = adapter.send(AgentRequest("u1", "ping", cwd=Path(tmp)))
            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.text, "PONG")
            self.assertEqual(res.session_id, "thread-abc")

            cancel = threading.Event()
            threading.Timer(0.3, cancel.set).start()
            res_cancel = adapter.send(
                AgentRequest("u1", "sleep-mode", cwd=Path(tmp), timeout_secs=10),
                cancel_event=cancel,
            )
            self.assertTrue(res_cancel.cancelled)


class AntigravityAdapterTest(unittest.TestCase):
    def test_persistent_stream_json_and_media_paths_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = _write_exec(
                Path(tmp) / "fake_agy.py",
                """
import json, os, sys, time
if "--version" in sys.argv:
    print("agy 1.6.0"); sys.exit(0)
pid = os.getpid()
print(json.dumps({"event": "init", "conversation_id": "conv-1", "init": {"pid": pid}}), flush=True)
turns = 0
for line in sys.stdin:
    msg = json.loads(line)
    content = msg["message"]["content"]
    if "HANG" in content:
        time.sleep(10)
        continue
    turns += 1
    assert isinstance(content, str)
    print(json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-1", "step_type": "agent_response", "text_delta": f"pid={pid} turn={turns} "}}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": "conv-1", "status": "SUCCESS", "response": f"pid={pid} turn={turns} content={content}"}}), flush=True)
""",
            )
            adapter = AntigravityAdapter(binary=str(fake), idle_secs=60)
            try:
                cmd = adapter.build_command(AgentRequest("u1", "hi", cwd=Path(tmp), mode="ro"))
                self.assertIn("--sandbox", cmd)
                self.assertNotIn("--dangerously-skip-permissions", cmd)

                r1 = adapter.send(
                    AgentRequest("u1", "first", cwd=Path(tmp), media_paths=(Path(tmp) / "a.png",))
                )
                self.assertTrue(r1.ok, r1.error)
                self.assertEqual(r1.session_id, "conv-1")
                self.assertIn("turn=1", r1.text)
                self.assertIn("a.png", r1.text)

                r2 = adapter.send(AgentRequest("u1", "second", cwd=Path(tmp), session_id="conv-1"))
                self.assertTrue(r2.ok, r2.error)
                self.assertIn("turn=2", r2.text)
                # Same warm process reused across turns!
                pid1 = r1.text.split()[0]
                pid2 = r2.text.split()[0]
                self.assertEqual(pid1, pid2)

                cancel = threading.Event()
                threading.Timer(0.3, cancel.set).start()
                r3 = adapter.send(
                    AgentRequest("u1", "HANG", cwd=Path(tmp), session_id="conv-1", timeout_secs=10),
                    cancel_event=cancel,
                )
                self.assertTrue(r3.cancelled)
            finally:
                adapter.close()

    def test_crash_recovery_retries_once_with_conversation_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "crashed_once"
            fake = _write_exec(
                Path(tmp) / "flaky_agy.py",
                f"""
import json, pathlib, sys
m = pathlib.Path({str(marker)!r})
print(json.dumps({{"event": "init", "conversation_id": "conv-9"}}), flush=True)
for line in sys.stdin:
    if not m.exists():
        m.write_text("1")
        sys.stderr.write("boom\\n"); sys.stderr.flush()
        sys.exit(1)
    print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-9", "status": "SUCCESS", "response": "recovered"}}}}), flush=True)
""",
            )
            adapter = AntigravityAdapter(binary=str(fake))
            try:
                res = adapter.send(AgentRequest("u1", "hello", cwd=Path(tmp), session_id="conv-9"))
                self.assertTrue(res.ok, res.error)
                self.assertEqual(res.text, "recovered")
            finally:
                adapter.close()


if __name__ == "__main__":
    unittest.main()
