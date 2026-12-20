"""Idempotency ledger, send outcome state machine, audit log, and echo tracker."""
from __future__ import annotations

import json
import os
import random
import threading
import time
from typing import Any

from .protocol import redact
from .store import InstanceStore, atomic_write, file_lock, open_private, save_json_atomic


class LedgerCorrupt(Exception):
    """send_ledger.json exists but is unreadable or malformed (fail closed)."""


class SendStateCorrupt(Exception):
    """send_state.json exists but is unreadable or malformed (fail closed)."""


def new_client_id() -> str:
    return f"wechat-bridge-{random.randint(0, 0xFFFFFFFF):08x}"


class SendLedger:
    """Per-instance send idempotency, state tracking, audit log, and echo watch."""

    def __init__(
        self,
        store: InstanceStore,
        *,
        ledger_ttl_secs: int = 86400,
        send_state_ttl_days: int = 30,
        send_state_cap: int = 1000,
        audit_cap: int = 1000,
        echo_timeout_secs: int = 120,
        delivery_pending_cap: int = 200,
    ) -> None:
        self.store = store
        self.ledger_ttl_secs = ledger_ttl_secs
        self.send_state_ttl_secs = send_state_ttl_days * 86400
        self.send_state_cap = send_state_cap
        self.audit_cap = audit_cap
        self.echo_timeout_secs = echo_timeout_secs
        self.delivery_pending_cap = delivery_pending_cap
        self._lock_state = threading.local()

    def keyed_lock(self):
        return _ReentrantFileLock(self.store.send_ledger_lock_file, self._lock_state)

    def audit(
        self,
        direction: str,
        to_user_id: str | None,
        client_id: str | None,
        result: str,
        *,
        error: str | None = None,
        attempt: int = 1,
        elapsed_ms: int | None = None,
    ) -> None:
        """Append one metadata-only JSON line (never text or tokens)."""
        try:
            entry: dict[str, Any] = {
                "ts": int(time.time()),
                "direction": direction,
                "to": to_user_id,
                "client_id": client_id,
                "result": result,
                "attempt": attempt,
            }
            if error:
                entry["error"] = redact(error, 120)
            if elapsed_ms is not None:
                entry["elapsed_ms"] = elapsed_ms
            fd = open_private(
                self.store.send_audit_file,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            with self.store.send_audit_file.open(encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) > self.audit_cap:
                atomic_write(
                    self.store.send_audit_file,
                    lambda wf: wf.writelines(lines[-self.audit_cap :]),
                )
        except Exception:
            pass

    def load_ledger(self) -> dict[str, Any]:
        try:
            with self.store.send_ledger_file.open(encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise LedgerCorrupt(f"send ledger unreadable: {exc}") from exc
        if not isinstance(data, dict):
            raise LedgerCorrupt("send ledger is not an object")
        return data

    def _is_sent(self, entry: dict[str, Any] | None) -> bool:
        if not entry:
            return False
        if entry.get("status") == "sent":
            return True
        return entry.get("status") is None and entry.get("result") == "ok"

    def _is_fresh(self, entry: dict[str, Any], now: int) -> bool:
        try:
            return now - int(entry.get("at", 0)) < self.ledger_ttl_secs
        except (TypeError, ValueError):
            return False

    def check_sent(self, key: str | None) -> dict[str, Any] | None:
        if not key:
            return None
        entry = self.load_ledger().get(key)
        if not isinstance(entry, dict):
            return None
        if self._is_sent(entry) and self._is_fresh(entry, int(time.time())):
            return entry
        return None

    def resolve_intent(self, key: str) -> tuple[str, bool]:
        """Must be called under keyed_lock(). Returns (client_id, already_sent)."""
        now = int(time.time())
        book = self.load_ledger()
        ent = book.get(key)
        if isinstance(ent, dict) and self._is_fresh(ent, now):
            if self._is_sent(ent):
                return str(ent.get("client_id") or ""), True
            if ent.get("status") == "intent" and ent.get("client_id"):
                return str(ent["client_id"]), False
        cid = new_client_id()
        pruned = {k: v for k, v in book.items() if isinstance(v, dict) and self._is_fresh(v, now)}
        pruned[key] = {"client_id": cid, "at": now, "status": "intent"}
        save_json_atomic(self.store.send_ledger_file, pruned)
        return cid, False

    def mark_sent(self, key: str, client_id: str) -> None:
        now = int(time.time())
        book = self.load_ledger()
        pruned = {k: v for k, v in book.items() if isinstance(v, dict) and self._is_fresh(v, now)}
        pruned[key] = {"client_id": client_id, "at": now, "status": "sent", "result": "ok"}
        save_json_atomic(self.store.send_ledger_file, pruned)

    def load_send_state(self, *, strict: bool = False) -> dict[str, Any]:
        try:
            with self.store.send_state_file.open(encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            if strict:
                raise SendStateCorrupt(f"send state unreadable: {exc}") from exc
            return {}
        if not isinstance(data, dict):
            if strict:
                raise SendStateCorrupt("send state is not an object")
            return {}
        return data

    def _prune_send_state(self, book: dict[str, Any], now: int) -> dict[str, Any]:
        kept: dict[str, Any] = {}
        non_uncertain: list[tuple[str, dict[str, Any]]] = []
        for key, ent in book.items():
            if not isinstance(ent, dict):
                continue
            if ent.get("status") == "uncertain":
                kept[key] = ent
                continue
            try:
                age = now - int(ent.get("at", 0))
            except (TypeError, ValueError):
                age = 0
            if age <= self.send_state_ttl_secs:
                non_uncertain.append((key, ent))
        if len(non_uncertain) > self.send_state_cap:
            non_uncertain.sort(key=lambda kv: kv[1].get("at", 0))
            non_uncertain = non_uncertain[-self.send_state_cap :]
        for key, ent in non_uncertain:
            kept[key] = ent
        return kept

    def record_send_state(
        self,
        key: str | None,
        client_id: str | None,
        to_user_id: str,
        kind: str,
        status: str,
        error: str | None = None,
    ) -> None:
        state_key = str(key or client_id or "")
        if not state_key:
            return
        lock_path = self.store.send_state_file.with_name(f"{self.store.send_state_file.name}.lock")
        with file_lock(lock_path):
            try:
                book = self.load_send_state(strict=True)
            except SendStateCorrupt:
                return
            now = int(time.time())
            if status == "sent":
                book.pop(state_key, None)
            else:
                book[state_key] = {
                    "status": status,
                    "client_id": client_id,
                    "to": to_user_id,
                    "kind": kind,
                    "at": now,
                    "error": redact(error, 120) if error else None,
                }
            pruned = self._prune_send_state(book, now)
            try:
                save_json_atomic(self.store.send_state_file, pruned)
            except OSError:
                pass

    def blocked_state(self, key: str | None, confirm_uncertain: bool = False) -> tuple[str, str] | None:
        """Return (status, reason) if a keyed send must pause before calling API."""
        if not key:
            return None
        try:
            ent = self.load_send_state(strict=True).get(str(key))
        except SendStateCorrupt as exc:
            return ("send_state_corrupt", str(exc))
        if not isinstance(ent, dict) or confirm_uncertain:
            return None
        status = str(ent.get("status") or "")
        if status in ("uncertain", "dead_letter", "deferred_context"):
            return (status, f"key {key} is currently {status}; confirm before resending")
        return None

    def list_send_state(self, status: str) -> list[dict[str, Any]]:
        book = self.load_send_state(strict=False)
        rows = []
        for key, ent in sorted(book.items()):
            if isinstance(ent, dict) and ent.get("status") == status:
                rows.append({"key": key, **ent})
        return rows

    def record_delivery_pending(self, message_id: str, to_user_id: str, client_id: str, kind: str) -> None:
        lock_path = self.store.delivery_pending_file.with_name(f"{self.store.delivery_pending_file.name}.lock")
        with file_lock(lock_path):
            pending = self.store._load_dict(self.store.delivery_pending_file)
            pending[str(message_id)] = {
                "to": to_user_id,
                "client_id": client_id,
                "at": int(time.time()),
                "kind": kind,
            }
            if len(pending) > self.delivery_pending_cap:
                for mid in sorted(pending, key=lambda m: pending[m].get("at", 0))[
                    : len(pending) - self.delivery_pending_cap
                ]:
                    del pending[mid]
            try:
                save_json_atomic(self.store.delivery_pending_file, pending)
            except OSError:
                pass

    def check_delivery_pending(self, echo_ids: set[str], now: int | None = None) -> tuple[list[str], list[str]]:
        ts = int(now if now is not None else time.time())
        lock_path = self.store.delivery_pending_file.with_name(f"{self.store.delivery_pending_file.name}.lock")
        with file_lock(lock_path):
            pending = self.store._load_dict(self.store.delivery_pending_file)
            if not pending:
                return [], []
            confirmed = [mid for mid in pending if mid in echo_ids]
            unconfirmed = [
                mid
                for mid, ent in pending.items()
                if mid not in echo_ids and ts - int(ent.get("at", 0)) > self.echo_timeout_secs
            ]
            if not confirmed and not unconfirmed:
                return [], []
            for mid in unconfirmed:
                ent = pending.get(mid) or {}
                self.audit("delivery", ent.get("to"), ent.get("client_id"), "no_echo")
            for mid in confirmed + unconfirmed:
                pending.pop(mid, None)
            try:
                save_json_atomic(self.store.delivery_pending_file, pending)
            except OSError:
                pass
            return confirmed, unconfirmed


class _ReentrantFileLock:
    def __init__(self, lock_path, thread_state: threading.local) -> None:
        self._lock_path = lock_path
        self._state = thread_state
        self._cm = None

    def __enter__(self) -> None:
        depth = getattr(self._state, "depth", 0)
        if depth > 0:
            self._state.depth = depth + 1
            return
        self._cm = file_lock(self._lock_path, strict=True, blocking=True)
        self._cm.__enter__()
        self._state.depth = 1

    def __exit__(self, exc_type, exc, tb) -> None:
        depth = getattr(self._state, "depth", 0)
        if depth > 1:
            self._state.depth = depth - 1
            return
        self._state.depth = 0
        if self._cm is not None:
            cm = self._cm
            self._cm = None
            cm.__exit__(exc_type, exc, tb)
