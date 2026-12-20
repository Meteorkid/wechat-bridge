"""Instance-scoped filesystem persistence with 0600 atomic writes and flock."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # Non-POSIX fallback
    fcntl = None  # type: ignore[assignment]


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def open_private(path: Path, flags: int, mode: int = 0o600) -> int:
    fd = os.open(path, flags, mode)
    try:
        os.fchmod(fd, mode)
    except OSError:
        pass
    return fd


def atomic_write(path: Path, writer: Callable[[Any], None], mode: int = 0o600) -> None:
    ensure_private_dir(path.parent)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    fd = open_private(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        writer(f)
    os.replace(tmp, path)


def save_json_atomic(path: Path, payload: Any, mode: int = 0o600) -> None:
    atomic_write(path, lambda f: json.dump(payload, f, ensure_ascii=False), mode=mode)


def json_file_readable(path: Path) -> bool:
    if not path.exists():
        return True
    try:
        with path.open(encoding="utf-8") as f:
            json.load(f)
        return True
    except (OSError, ValueError):
        return False


@contextlib.contextmanager
def file_lock(lock_path: Path, *, strict: bool = False, blocking: bool = True) -> Iterator[bool]:
    """Acquire an inter-process flock; yields True when locked.

    strict=True raises on open/flock error (used by send ledger and driver lock).
    """
    ensure_private_dir(lock_path.parent)
    fd: int | None = None
    locked = False
    if fcntl is not None:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, flags)
            locked = True
        except BlockingIOError:
            if fd is not None:
                os.close(fd)
                fd = None
            if strict:
                raise
        except OSError:
            if fd is not None:
                os.close(fd)
                fd = None
            if strict:
                raise
    else:
        locked = True
    try:
        yield locked
    finally:
        if fd is not None:
            try:
                if locked:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


class InstanceStore:
    """Owns every state file under one instance's data_dir and state_dir."""

    def __init__(
        self,
        data_dir: Path,
        state_dir: Path,
        *,
        seen_cap: int = 500,
        quote_cache_ttl_days: int = 30,
        quote_cache_cap: int = 10000,
    ) -> None:
        self.data_dir = data_dir
        self.state_dir = state_dir
        self.media_dir = data_dir / "media"
        self.session_file = data_dir / "session.json"
        self.owner_file = data_dir / "owner.json"
        self.contacts_file = data_dir / "contacts.json"
        self.seen_file = data_dir / "seen_ids.json"
        self.unknown_senders_file = data_dir / "unknown_senders.json"
        self.quote_cache_file = data_dir / "quote_cache.json"
        self.token_stale_file = data_dir / "token_stale.json"
        self.send_ledger_file = data_dir / "send_ledger.json"
        self.send_ledger_lock_file = data_dir / "send_ledger.lock"
        self.send_state_file = data_dir / "send_state.json"
        self.send_audit_file = data_dir / "send_audit.jsonl"
        self.delivery_pending_file = data_dir / "delivery_pending.json"
        self.sessions_file = data_dir / "sessions.json"
        self.driver_lock_file = state_dir / "ilink-driver.lock"
        self.pending_file = state_dir / "ilink-pending.json"
        self.commit_pending_file = state_dir / "ilink-commit-pending.json"
        self.deferred_replies_file = state_dir / "deferred_replies.json"
        self.heartbeat_file = state_dir / "ilink-heartbeat"
        self.seen_cap = seen_cap
        self.quote_cache_ttl = quote_cache_ttl_days * 86400
        self.quote_cache_cap = quote_cache_cap
        ensure_private_dir(self.data_dir)
        ensure_private_dir(self.media_dir)
        ensure_private_dir(self.state_dir)

    def _load_dict(self, path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            with path.open(encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def load_session(self) -> dict[str, Any]:
        return self._load_dict(self.session_file)

    def update_session(self, updater: Callable[[dict[str, Any]], None]) -> dict[str, Any] | None:
        with file_lock(self.session_file.with_name(f"{self.session_file.name}.lock")):
            if not json_file_readable(self.session_file):
                return None
            sess = self.load_session()
            updater(sess)
            save_json_atomic(self.session_file, sess)
            return sess

    def load_contacts(self) -> dict[str, Any]:
        return self._load_dict(self.contacts_file)

    def merge_contacts(self, updates: dict[str, dict[str, Any]]) -> bool:
        if not updates:
            return False
        with file_lock(self.contacts_file.with_name(f"{self.contacts_file.name}.lock")):
            if not json_file_readable(self.contacts_file):
                return False
            contacts = self.load_contacts()
            for uid, fields in updates.items():
                contacts.setdefault(uid, {}).update(fields)
            save_json_atomic(self.contacts_file, contacts)
            return True

    def load_owner_ids(self) -> set[str]:
        data = self._load_dict(self.owner_file)
        ids = list(data.get("owner_ids") or [])
        if data.get("owner_id"):
            ids.append(data["owner_id"])
        return {str(i) for i in ids if i}

    def save_owner(self, owner_id: str) -> None:
        owner_id = str(owner_id)
        save_json_atomic(self.owner_file, {"owner_id": owner_id, "owner_ids": [owner_id]})

    def note_unknown_sender(self, from_id: str) -> None:
        with file_lock(self.unknown_senders_file.with_name(f"{self.unknown_senders_file.name}.lock")):
            if not json_file_readable(self.unknown_senders_file):
                return
            book = self._load_dict(self.unknown_senders_file)
            now = int(time.time())
            ent = book.get(from_id) or {"first_seen": now, "count": 0}
            ent["last_seen"] = now
            ent["count"] = int(ent.get("count", 0)) + 1
            book[from_id] = ent
            if len(book) > 100:
                book = dict(
                    sorted(book.items(), key=lambda kv: kv[1].get("last_seen", 0))[-100:]
                )
            save_json_atomic(self.unknown_senders_file, book)

    def load_seen(self) -> list[str]:
        if not self.seen_file.exists():
            return []
        try:
            with self.seen_file.open(encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def filter_seen(self, raw_msgs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
        seen_set = set(self.load_seen())
        kept: list[dict[str, Any]] = []
        new_ids: list[str] = []
        for msg in raw_msgs:
            mid = msg.get("message_id")
            if mid is not None:
                mid_s = str(mid)
                if mid_s in seen_set:
                    continue
                seen_set.add(mid_s)
                new_ids.append(mid_s)
            kept.append(msg)
        return kept, new_ids

    def mark_seen(self, ids: list[str]) -> None:
        if not ids:
            return
        with file_lock(self.seen_file.with_name(f"{self.seen_file.name}.lock")):
            if not json_file_readable(self.seen_file):
                return
            seen = self.load_seen()
            have = set(seen)
            merged = seen + [i for i in (str(x) for x in ids) if i not in have]
            if len(merged) != len(seen):
                keep = max(self.seen_cap, len(ids))
                save_json_atomic(self.seen_file, merged[-keep:])

    def note_token_stale(self) -> int:
        now = int(time.time())
        first = now
        try:
            with self.token_stale_file.open(encoding="utf-8") as f:
                first = int(json.load(f).get("first_seen", now))
        except (OSError, ValueError, TypeError):
            pass
        try:
            save_json_atomic(self.token_stale_file, {"first_seen": first})
        except OSError:
            pass
        return now - first

    def clear_token_stale(self) -> None:
        try:
            self.token_stale_file.unlink()
        except OSError:
            pass

    def load_quote_cache(self) -> dict[str, dict[str, Any]]:
        data = self._load_dict(self.quote_cache_file)
        by_id = data.get("by_id") if isinstance(data.get("by_id"), dict) else {}
        by_svr = data.get("by_svr") if isinstance(data.get("by_svr"), dict) else {}
        return {"by_id": by_id, "by_svr": by_svr}

    def quote_cache_upsert(
        self,
        entries: dict[str, dict[str, Any]],
        svr_map: dict[str, str] | None = None,
    ) -> None:
        if not entries and not svr_map:
            return
        with file_lock(self.quote_cache_file.with_name(f"{self.quote_cache_file.name}.lock")):
            cache = self.load_quote_cache()
            cache["by_id"].update(entries)
            if svr_map:
                cache["by_svr"].update(svr_map)
            now = int(time.time())
            by_id = cache["by_id"]
            if self.quote_cache_ttl > 0:
                for mid in [
                    m for m, e in by_id.items() if now - int(e.get("at", 0) or 0) > self.quote_cache_ttl
                ]:
                    del by_id[mid]
            if self.quote_cache_cap == 0:
                by_id.clear()
            elif len(by_id) > self.quote_cache_cap:
                ordered = sorted(by_id.items(), key=lambda kv: kv[1].get("at", 0))
                for mid, _ in ordered[: len(by_id) - self.quote_cache_cap]:
                    del by_id[mid]
            cache["by_svr"] = {s: m for s, m in cache["by_svr"].items() if m in by_id}
            try:
                save_json_atomic(self.quote_cache_file, cache)
            except OSError:
                pass
