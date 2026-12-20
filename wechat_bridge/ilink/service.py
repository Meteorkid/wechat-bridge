"""High-level instance-scoped iLink 3.0 service (auth, poll/commit, send, health)."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import os
import re
import time
from typing import Any, Callable
import urllib.parse

from ..config import BridgeConfig
from .ledger import LedgerCorrupt, SendLedger, SendStateCorrupt, new_client_id
from .media import build_media_item, download_media_item, upload_media
from .protocol import (
    BASE_URL,
    ILinkClient,
    ITEM_TYPE_NAMES,
    base_info,
    classify_send_response,
    redact,
    response_codes,
    split_segments,
    validate_redirect_host,
    validate_send_text,
    validate_wechat_url,
)
from .store import InstanceStore, ensure_private_dir, open_private


@dataclass
class PollResult:
    status: str  # ok | no_token | token_stale | token_expired | error
    msgs: list[dict[str, Any]] = field(default_factory=list)
    filtered_senders: list[str] = field(default_factory=list)
    commit: dict[str, Any] = field(default_factory=dict)
    detail: str = ""


@dataclass
class SendResult:
    status: str  # ok | already_sent | no_token | token_stale | token_expired | context_expired | uncertain | dead_letter | blocked | error
    detail: str = ""
    message_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "already_sent")


def _quote_media_descriptor(item_type: int, item: dict[str, Any]) -> str:
    if item_type == 2:
        return "[图片]"
    if item_type == 4:
        name = (item.get("file_item") or {}).get("file_name", "")
        return f"[文件：{name}]" if name else "[文件]"
    if item_type == 5:
        return "[视频]"
    return ""


def _resolve_quote(
    loaded: dict[str, dict[str, Any]],
    pending_entries: dict[str, dict[str, Any]],
    pending_svr: dict[str, str],
    ref_msg: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    ref_item = ref_msg.get("message_item") or {}
    target = ref_item.get("msg_id") or ref_msg.get("msg_id")
    if not target and ref_msg.get("svr_id"):
        svr = str(ref_msg["svr_id"])
        target = pending_svr.get(svr) or (loaded.get("by_svr") or {}).get(svr)
    entry = None
    if target:
        entry = pending_entries.get(str(target)) or (loaded.get("by_id") or {}).get(str(target))
    fragment = None
    partial = ref_msg.get("partial_text") or {}
    start, end = partial.get("start"), partial.get("end")
    if start or end:
        fragment = {"start": start, "end": end}
    return entry, fragment


class ILinkService:
    """Composes ILinkClient, InstanceStore, and SendLedger for one bot account."""

    def __init__(
        self,
        config: BridgeConfig,
        *,
        client: ILinkClient | None = None,
        store: InstanceStore | None = None,
        ledger: SendLedger | None = None,
    ) -> None:
        self.config = config
        self.client = client or ILinkClient()
        self.store = store or InstanceStore(
            config.data_dir,
            config.state_dir,
            seen_cap=config.seen_cap,
            quote_cache_ttl_days=config.quote_cache_ttl_days,
            quote_cache_cap=config.quote_cache_cap,
        )
        self.ledger = ledger or SendLedger(
            self.store,
            ledger_ttl_secs=config.send_ledger_ttl_secs,
            send_state_ttl_days=config.send_state_ttl_days,
            send_state_cap=config.send_state_cap,
            audit_cap=config.send_audit_cap,
            echo_timeout_secs=config.delivery_echo_timeout_secs,
            delivery_pending_cap=config.delivery_pending_cap,
        )

    def _report_token_status(self) -> str:
        if self.store.note_token_stale() < self.config.token_stale_window_secs:
            return "token_stale"
        self.store.clear_token_stale()
        return "token_expired"

    def fetch_qrcode(self) -> dict[str, Any]:
        token = self.store.load_session().get("bot_token")
        data = self.client.api(
            "POST",
            "ilink/bot/get_bot_qrcode?bot_type=3",
            {"local_token_list": [token] if token else []},
            base_url=BASE_URL,
            header_mode="qrcode",
        )
        img = data.get("qrcode_img_content", "")
        result: dict[str, Any] = {"qrcode": data["qrcode"]}
        if isinstance(img, str) and img.startswith("data:image/"):
            header, b64 = img.split(",", 1)
            match = re.search(r"data:image/(\w+)", header)
            ext = match.group(1) if match else "png"
            if ext not in ("png", "jpg", "jpeg", "gif", "webp"):
                ext = "png"
            path = self.store.data_dir / f"qrcode.{ext}"
            ensure_private_dir(self.store.data_dir)
            fd = open_private(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(base64.b64decode(b64))
            result["image_path"] = str(path)
        elif isinstance(img, str) and img.startswith("http"):
            validated = validate_wechat_url(img)
            if validated:
                result["image_url"] = validated
        return result

    def _save_login_session(self, status_data: dict[str, Any]) -> bool:
        def _update(sess: dict[str, Any]) -> None:
            sess["bot_token"] = status_data["bot_token"]
            base = validate_wechat_url(status_data.get("baseurl") or "")
            if base:
                sess["baseurl"] = base.rstrip("/")
            else:
                sess.pop("baseurl", None)
            for key in ("ilink_bot_id", "ilink_user_id"):
                if status_data.get(key):
                    sess[key] = status_data[key]
            sess["login_at"] = int(time.time())

        self.store.update_session(_update)
        owner_id = status_data.get("ilink_user_id")
        if owner_id and not self.store.load_owner_ids():
            self.store.save_owner(str(owner_id))
            return True
        return False

    def login_poll(
        self,
        qrcode: str,
        *,
        wait_secs: int = 300,
        pin_provider: Callable[[], str] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> tuple[bool, str]:
        """Poll QR login status until confirmed (protocol 3.0 state machine)."""
        emit = on_event or (lambda _k, _d: None)
        deadline = time.time() + wait_secs
        refreshes = 0
        pending_pin: str | None = None
        status_base = BASE_URL
        while time.time() < deadline:
            path = f"ilink/bot/get_qrcode_status?qrcode={urllib.parse.quote(str(qrcode), safe='')}"
            if pending_pin:
                path += f"&verify_code={urllib.parse.quote(pending_pin, safe='')}"
                pending_pin = None
            try:
                st = self.client.api("GET", path, timeout=35, base_url=status_base, header_mode="status")
            except Exception as exc:
                emit("status_error", {"error": type(exc).__name__})
                time.sleep(3)
                continue
            if not isinstance(st, dict):
                time.sleep(2)
                continue
            status = str(st.get("status") or "")
            emit("scan_status", {"status": status})
            if "need_verifycode" in status:
                code = pin_provider() if pin_provider else ""
                pending_pin = (code or "").strip() or None
                continue
            if status == "confirmed":
                if st.get("bot_token"):
                    auto_bound = self._save_login_session(st)
                    emit("owner_auto_bound" if auto_bound else "login_ok", {})
                    return True, "LOGIN_OK"
                return False, "LOGIN_FAILED:confirmed_no_token"
            if status == "binded_redirect" or st.get("binded_redirect"):
                if st.get("bot_token"):
                    self._save_login_session(st)
                    return True, "LOGIN_OK"
                return False, "LOGIN_FAILED:binded_no_token"
            if status == "scaned_but_redirect":
                new_base = validate_redirect_host(st.get("redirect_host") or "")
                if new_base:
                    status_base = new_base
                emit("redirect_host", {"accepted": bool(new_base)})
                time.sleep(1)
                continue
            if status == "scaned":
                pending_pin = None
                time.sleep(1)
                continue
            if status in ("expired", "verify_code_blocked"):
                if refreshes >= 3:
                    return False, f"LOGIN_FAILED:{status}"
                refreshes += 1
                pending_pin = None
                status_base = BASE_URL
                qr_data = self.fetch_qrcode()
                qrcode = qr_data["qrcode"]
                emit("qr_refreshed", qr_data)
                continue
            if status in ("canceled", "cancelled"):
                return False, f"LOGIN_FAILED:{status}"
            time.sleep(2)
        return False, "LOGIN_TIMEOUT"

    def bind_first_sender(self, wait_secs: int = 600) -> tuple[bool, str]:
        """Explicit fallback window when QR login did not return ilink_user_id."""
        owners = self.store.load_owner_ids()
        if owners:
            return True, f"ALREADY_BOUND:{sorted(owners)[0]}"
        sess = self.store.load_session()
        token = sess.get("bot_token")
        if not token:
            return False, "NO_TOKEN"
        stored_base = sess.get("baseurl")
        buf = str(sess.get("cursor") or "")
        deadline = time.time() + max(0, int(wait_secs))
        while time.time() < deadline:
            try:
                data = self.client.api(
                    "POST",
                    "ilink/bot/getupdates",
                    {"get_updates_buf": buf, "base_info": base_info()},
                    token=token,
                    timeout=40,
                    stored_base_url=stored_base,
                )
            except Exception:
                time.sleep(min(2, max(0, deadline - time.time())))
                continue
            if -14 in response_codes(data):
                return False, "TOKEN_EXPIRED"
            new_buf = str(data.get("get_updates_buf") or buf)
            fresh, new_ids = self.store.filter_seen(data.get("msgs") or [])
            winner: str | None = None
            winner_ctx: str | None = None
            for msg in fresh:
                if msg.get("message_type") != 1:
                    continue
                sender = msg.get("from_user_id")
                if not sender:
                    continue
                sender_s = str(sender)
                if winner is None:
                    winner = sender_s
                    winner_ctx = msg.get("context_token")
                elif sender_s == winner:
                    winner_ctx = msg.get("context_token") or winner_ctx
                else:
                    self.store.note_unknown_sender(sender_s)
            if winner is None:
                if new_buf != buf or new_ids:
                    if new_buf:
                        self.store.update_session(lambda s: s.__setitem__("cursor", new_buf))
                    self.store.mark_seen(new_ids)
                    buf = new_buf
                continue
            self.store.save_owner(winner)
            if winner_ctx:
                now = int(time.time())
                self.store.merge_contacts(
                    {
                        winner: {
                            "context_token": winner_ctx,
                            "updated_at": now,
                            "context_updated_at": now,
                            "last_inbound_at": now,
                        }
                    }
                )
            self.commit({"cursor": new_buf, "ids": new_ids})
            self.send_text(winner, winner_ctx, "绑定成功，当前微信账号已设为 Owner。")
            return True, f"BOUND:{winner}"
        return False, "BIND_TIMEOUT"

    def poll(self, *, timeout: float = 40) -> PollResult:
        sess = self.store.load_session()
        token = sess.get("bot_token")
        if not token:
            return PollResult(status="no_token")
        buf = str(sess.get("cursor") or "")
        stored_base = sess.get("baseurl")
        try:
            data = self.client.api(
                "POST",
                "ilink/bot/getupdates",
                {"get_updates_buf": buf, "base_info": base_info()},
                token=token,
                timeout=timeout,
                stored_base_url=stored_base,
            )
        except Exception as exc:
            return PollResult(status="error", detail=redact(exc))
        if -14 in response_codes(data):
            return PollResult(status=self._report_token_status())
        if not any(c != 0 for c in response_codes(data)):
            self.store.clear_token_stale()
        new_buf = str(data.get("get_updates_buf") or buf)
        fresh, new_ids = self.store.filter_seen(data.get("msgs") or [])
        owners = self.store.load_owner_ids()
        filtered: list[str] = []
        msgs: list[dict[str, Any]] = []
        contact_updates: dict[str, dict[str, Any]] = {}
        quote_cache: dict[str, dict[str, Any]] | None = None
        pending_entries: dict[str, dict[str, Any]] = {}
        pending_svr: dict[str, str] = {}
        echo_ids: set[str] = set()

        for msg in fresh:
            msg_type = msg.get("message_type")
            mid = str(msg["message_id"]) if msg.get("message_id") else None
            if msg_type == 2:
                parts, kinds = [], []
                for item in msg.get("item_list") or []:
                    t = item.get("type") or 0
                    if t == 1:
                        tx = (item.get("text_item") or {}).get("text", "")
                        if tx:
                            parts.append(tx)
                            kinds.append("text")
                    elif t in (2, 4, 5):
                        parts.append(_quote_media_descriptor(t, item))
                        kinds.append(ITEM_TYPE_NAMES.get(t, "text"))
                if parts and mid:
                    pending_entries[mid] = {
                        "text": "\n".join(parts),
                        "kind": kinds[0],
                        "from": "bot",
                        "at": int(time.time()),
                    }
                if mid:
                    echo_ids.add(mid)
                continue
            if msg_type != 1:
                continue
            from_id = str(msg["from_user_id"]) if msg.get("from_user_id") is not None else None
            if not from_id or from_id not in owners:
                if from_id:
                    self.store.note_unknown_sender(from_id)
                    filtered.append(from_id)
                continue
            ctx = msg.get("context_token")
            if ctx:
                now = int(time.time())
                contact_updates.setdefault(from_id, {}).update(
                    {
                        "context_token": ctx,
                        "updated_at": now,
                        "context_updated_at": now,
                        "last_inbound_at": now,
                    }
                )
            cache_parts, cache_kinds = [], []
            cache_media_path: str | None = None
            for item in msg.get("item_list") or []:
                t = item.get("type") or 0
                kind = ITEM_TYPE_NAMES.get(t, f"unknown_{t}")
                entry: dict[str, Any] = {
                    "from_user_id": from_id,
                    "context_token": ctx,
                    "kind": kind,
                    "message_id": msg.get("message_id"),
                }
                if t == 1:
                    entry["text"] = (item.get("text_item") or {}).get("text", "")
                    if entry["text"]:
                        cache_parts.append(entry["text"])
                        cache_kinds.append("text")
                elif t == 3:
                    voice = item.get("voice_item") or {}
                    entry["text"] = voice.get("text", "")
                    entry["voice_duration_ms"] = voice.get("playtime", 0)
                    if entry["text"]:
                        cache_parts.append(entry["text"])
                        cache_kinds.append("voice")
                    try:
                        saved = download_media_item(
                            item, t, self.store.media_dir, max_bytes=self.config.media_max_bytes
                        )
                        if saved:
                            entry["media_path"] = str(saved)
                            cache_media_path = str(saved)
                    except Exception as exc:
                        entry["media_error"] = redact(exc, 100)
                elif t in (2, 4, 5):
                    if t == 4:
                        entry["file_name"] = (item.get("file_item") or {}).get("file_name", "")
                    cache_parts.append(_quote_media_descriptor(t, item))
                    cache_kinds.append(ITEM_TYPE_NAMES.get(t, "text"))
                    try:
                        saved = download_media_item(
                            item, t, self.store.media_dir, max_bytes=self.config.media_max_bytes
                        )
                        if saved:
                            entry["media_path"] = str(saved)
                            cache_media_path = str(saved)
                        else:
                            entry["media_error"] = "download failed"
                    except Exception as exc:
                        entry["media_error"] = redact(exc, 100)
                else:
                    entry["text"] = f"[未知消息类型 {t}]"

                ref_msg = item.get("ref_msg")
                if isinstance(ref_msg, dict) and ref_msg:
                    ref_item = ref_msg.get("message_item") or {}
                    if ref_item.get("msg_id"):
                        entry["ref_msg_id"] = str(ref_item["msg_id"])
                    if ref_msg.get("svr_id"):
                        entry["ref_svr_id"] = str(ref_msg["svr_id"])
                        if ref_item.get("msg_id"):
                            pending_svr[str(ref_msg["svr_id"])] = str(ref_item["msg_id"])
                    if ref_msg.get("title"):
                        entry["quoted_title"] = ref_msg["title"]
                    if quote_cache is None:
                        quote_cache = self.store.load_quote_cache()
                    resolved, fragment = _resolve_quote(quote_cache, pending_entries, pending_svr, ref_msg)
                    if resolved:
                        if resolved.get("text"):
                            entry["quoted_text"] = resolved["text"]
                        entry["quoted_kind"] = resolved.get("kind", "text")
                        if resolved.get("media_path"):
                            entry["quoted_media_path"] = resolved["media_path"]
                    if fragment:
                        entry["quoted_fragment"] = fragment
                msgs.append(entry)
            if (cache_parts or cache_media_path) and mid:
                cache_entry: dict[str, Any] = {
                    "text": "\n".join(cache_parts),
                    "kind": cache_kinds[0] if cache_kinds else "text",
                    "from": "user",
                    "at": int(time.time()),
                }
                if cache_media_path:
                    cache_entry["media_path"] = cache_media_path
                pending_entries[mid] = cache_entry

        if pending_entries or pending_svr:
            self.store.quote_cache_upsert(pending_entries, pending_svr)
        if contact_updates:
            self.store.merge_contacts(contact_updates)
        self.ledger.check_delivery_pending(echo_ids)
        return PollResult(
            status="ok",
            msgs=msgs,
            filtered_senders=sorted(set(filtered)),
            commit={"cursor": new_buf, "ids": new_ids},
        )

    def commit(self, commit_block: dict[str, Any]) -> bool:
        if not isinstance(commit_block, dict):
            return False
        ids = commit_block.get("ids") or []
        cursor = commit_block.get("cursor")
        if not isinstance(ids, list):
            return False
        if cursor is not None and not isinstance(cursor, str):
            return False
        self.store.mark_seen([str(i) for i in ids])
        if cursor:
            self.store.update_session(lambda s: s.__setitem__("cursor", cursor))
        return True

    def _send_item(
        self,
        direction: str,
        to_user_id: str,
        context_token: str | None,
        item: dict[str, Any],
        *,
        quote_meta: dict[str, Any],
        key: str | None = None,
        confirm_uncertain: bool = False,
        client_id: str | None = None,
    ) -> SendResult:
        sess = self.store.load_session()
        token = sess.get("bot_token")
        if not token:
            return SendResult(status="no_token")
        stored_base = sess.get("baseurl")
        cid = client_id or new_client_id()
        body: dict[str, Any] = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": cid,
                "message_type": 2,
                "message_state": 2,
                "item_list": [item],
            },
            "base_info": base_info(),
        }
        if context_token:
            body["msg"]["context_token"] = context_token
        t0 = time.time()
        try:
            resp = self.client.api(
                "POST",
                "ilink/bot/sendmessage",
                body,
                token=token,
                timeout=40,
                stored_base_url=stored_base,
            )
        except Exception as exc:
            self.ledger.audit(direction, to_user_id, cid, "exception", error=type(exc).__name__)
            self.ledger.record_send_state(key, cid, to_user_id, direction, "uncertain", type(exc).__name__)
            return SendResult(status="uncertain", detail=type(exc).__name__)

        outcome = classify_send_response(resp, require_message_id=True)
        self.ledger.audit(
            direction,
            to_user_id,
            cid,
            "ok" if outcome == "ok" else "app_error",
            elapsed_ms=int((time.time() - t0) * 1000),
        )
        if outcome == "token_expired":
            return SendResult(status=self._report_token_status())
        if outcome == "context_expired":
            self.ledger.record_send_state(key, cid, to_user_id, direction, "deferred_context", "ret=-2")
            return SendResult(status="context_expired", detail="ret=-2")
        if outcome != "ok":
            self.ledger.record_send_state(key, cid, to_user_id, direction, "dead_letter", redact(resp))
            return SendResult(status="dead_letter", detail=redact(resp))
        if key:
            try:
                self.ledger.mark_sent(key, cid)
            except Exception as exc:
                self.ledger.audit(direction, to_user_id, cid, "ledger_error", error=type(exc).__name__)
                self.ledger.record_send_state(key, cid, to_user_id, direction, "uncertain", "ledger_write_failed")
                return SendResult(status="uncertain", detail=f"ledger_write_failed: {type(exc).__name__}")
        self.ledger.record_send_state(key, cid, to_user_id, direction, "sent")
        msg_id = str(resp["message_id"]) if resp.get("message_id") else None
        if msg_id:
            self.store.quote_cache_upsert({msg_id: quote_meta})
            self.ledger.record_delivery_pending(msg_id, to_user_id, cid, quote_meta.get("kind", "text"))
        self.store.clear_token_stale()
        return SendResult(status="ok", message_id=msg_id)

    def send_text(
        self,
        to_user_id: str,
        context_token: str | None,
        text: str,
        *,
        key: str | None = None,
        confirm_uncertain: bool = False,
        from_stdin: bool = True,
    ) -> SendResult:
        err = validate_send_text(text, from_stdin=from_stdin)
        if err:
            self.ledger.audit("send", to_user_id, None, "refused", error=err)
            return SendResult(status="error", detail=err)

        def _exec() -> SendResult:
            blocked = self.ledger.blocked_state(key, confirm_uncertain)
            if blocked:
                return SendResult(status="blocked", detail=f"{blocked[0]}:{blocked[1]}")
            cid: str | None = None
            if key:
                try:
                    cid, already_sent = self.ledger.resolve_intent(key)
                except LedgerCorrupt as exc:
                    self.ledger.audit("send", to_user_id, None, "ledger_error", error=type(exc).__name__)
                    return SendResult(status="error", detail=f"LEDGER_CORRUPT:{exc}")
                except Exception as exc:
                    self.ledger.audit("send", to_user_id, None, "ledger_error", error=type(exc).__name__)
                    return SendResult(status="error", detail=f"LEDGER_ERROR:{type(exc).__name__}")
                if already_sent:
                    return SendResult(status="already_sent")
            return self._send_item(
                "send",
                to_user_id,
                context_token,
                {"type": 1, "text_item": {"text": text}},
                quote_meta={"text": text, "kind": "text", "from": "bot", "at": int(time.time())},
                key=key,
                confirm_uncertain=confirm_uncertain,
                client_id=cid,
            )

        if key:
            try:
                with self.ledger.keyed_lock():
                    return _exec()
            except Exception as exc:
                self.ledger.audit("send", to_user_id, None, "lock_error", error=type(exc).__name__)
                return SendResult(status="error", detail=f"LOCK_ERROR:{type(exc).__name__}")
        return _exec()

    def send_segments(
        self,
        to_user_id: str,
        context_token: str | None,
        text: str,
        *,
        key: str | None = None,
        confirm_uncertain: bool = False,
        max_chars: int = 1800,
    ) -> SendResult:
        segments = split_segments(text, max_chars=max_chars)
        if not segments:
            return SendResult(status="error", detail="SEND_TEXT_EMPTY")
        base_key = key or f"seg-{int(time.time() * 1000)}"
        last = SendResult(status="ok")
        for idx, seg in enumerate(segments, 1):
            last = self.send_text(
                to_user_id,
                context_token,
                seg,
                key=f"{base_key}-{idx}",
                confirm_uncertain=confirm_uncertain,
                from_stdin=True,
            )
            if not last.ok:
                return last
        return last

    def send_media(
        self,
        to_user_id: str,
        context_token: str | None,
        path: str | os.PathLike[str],
        media_type: int,
        *,
        key: str | None = None,
        confirm_uncertain: bool = False,
        playtime_ms: int = 0,
    ) -> SendResult:
        from pathlib import Path

        file_path = Path(path)

        def _exec() -> SendResult:
            sess = self.store.load_session()
            token = sess.get("bot_token")
            if not token:
                return SendResult(status="no_token")
            blocked = self.ledger.blocked_state(key, confirm_uncertain)
            if blocked:
                return SendResult(status="blocked", detail=f"{blocked[0]}:{blocked[1]}")
            if key:
                try:
                    if self.ledger.check_sent(key):
                        return SendResult(status="already_sent")
                except LedgerCorrupt as exc:
                    self.ledger.audit("media", to_user_id, None, "ledger_error", error=type(exc).__name__)
                    return SendResult(status="error", detail=f"LEDGER_CORRUPT:{exc}")
            try:
                size = file_path.stat().st_size
            except OSError as exc:
                return SendResult(status="error", detail=f"MEDIA_READ_ERROR:{exc}")
            if size > self.config.media_max_bytes:
                return SendResult(status="error", detail=f"MEDIA_TOO_LARGE:{file_path.name}")
            try:
                raw = file_path.read_bytes()
            except OSError as exc:
                return SendResult(status="error", detail=f"MEDIA_READ_ERROR:{exc}")
            cid: str | None = None
            if key:
                try:
                    cid, already_sent = self.ledger.resolve_intent(key)
                except LedgerCorrupt as exc:
                    self.ledger.audit("media", to_user_id, None, "ledger_error", error=type(exc).__name__)
                    return SendResult(status="error", detail=f"LEDGER_CORRUPT:{exc}")
                except Exception as exc:
                    self.ledger.audit("media", to_user_id, None, "ledger_error", error=type(exc).__name__)
                    return SendResult(status="error", detail=f"LEDGER_ERROR:{type(exc).__name__}")
                if already_sent:
                    return SendResult(status="already_sent")
            try:
                uploaded = upload_media(
                    self.client,
                    to_user_id,
                    raw,
                    media_type,
                    token,
                    stored_base_url=sess.get("baseurl"),
                )
                item = build_media_item(file_path, uploaded, media_type, playtime_ms=playtime_ms)
            except Exception as exc:
                self.ledger.audit("media", to_user_id, cid, "upload_error", error=type(exc).__name__)
                return SendResult(status="error", detail=f"MEDIA_UPLOAD_ERROR:{type(exc).__name__}")
            return self._send_item(
                "media",
                to_user_id,
                context_token,
                item,
                quote_meta={
                    "text": file_path.name,
                    "kind": ITEM_TYPE_NAMES.get(media_type, "file"),
                    "from": "bot",
                    "at": int(time.time()),
                    "media_path": str(file_path),
                },
                key=key,
                confirm_uncertain=confirm_uncertain,
                client_id=cid,
            )

        if key:
            try:
                with self.ledger.keyed_lock():
                    return _exec()
            except Exception as exc:
                self.ledger.audit("media", to_user_id, None, "lock_error", error=type(exc).__name__)
                return SendResult(status="error", detail=f"LOCK_ERROR:{type(exc).__name__}")
        return _exec()

    def _typing_ticket(self, to_user_id: str, token: str, stored_base: str | None, *, force: bool = False) -> str | None:
        entry = self.store.load_contacts().get(to_user_id) or {}
        now = int(time.time())
        if not force and entry.get("typing_ticket") and now - int(entry.get("typing_ticket_at", 0)) < 540:
            return str(entry["typing_ticket"])
        ctx = entry.get("context_token")
        if not ctx:
            return None
        data = self.client.api(
            "POST",
            "ilink/bot/getconfig",
            {"ilink_user_id": to_user_id, "context_token": ctx, "base_info": base_info()},
            token=token,
            timeout=20,
            stored_base_url=stored_base,
        )
        ticket = data.get("typing_ticket") if isinstance(data, dict) else None
        if ticket:
            self.store.merge_contacts({to_user_id: {"typing_ticket": ticket, "typing_ticket_at": now}})
            return str(ticket)
        return None

    def send_typing(self, to_user_id: str, *, active: bool = True) -> bool:
        sess = self.store.load_session()
        token = sess.get("bot_token")
        if not token:
            return False
        stored_base = sess.get("baseurl")
        status = 1 if active else 2
        try:
            ticket = self._typing_ticket(to_user_id, token, stored_base)
            if not ticket:
                return False
            data = self.client.api(
                "POST",
                "ilink/bot/sendtyping",
                {
                    "ilink_user_id": to_user_id,
                    "typing_ticket": ticket,
                    "status": status,
                    "base_info": base_info(),
                },
                token=token,
                timeout=20,
                stored_base_url=stored_base,
            )
            if not isinstance(data, dict) or any(c != 0 for c in response_codes(data)):
                ticket = self._typing_ticket(to_user_id, token, stored_base, force=True)
                if not ticket:
                    return False
                data = self.client.api(
                    "POST",
                    "ilink/bot/sendtyping",
                    {
                        "ilink_user_id": to_user_id,
                        "typing_ticket": ticket,
                        "status": status,
                        "base_info": base_info(),
                    },
                    token=token,
                    timeout=20,
                    stored_base_url=stored_base,
                )
            return isinstance(data, dict) and not any(c != 0 for c in response_codes(data))
        except Exception:
            return False

    def health(self, *, offline: bool = False) -> tuple[int, list[str]]:
        lines: list[str] = []
        warnings: list[str] = []
        problems: list[str] = []
        sess = self.store.load_session()
        token = sess.get("bot_token")
        owners = self.store.load_owner_ids()
        if not token:
            problems.append("not logged in (no bot_token)")
        else:
            lines.append("auth: logged in")
        lines.append(f"owners: {len(owners)} allowlisted")
        if token and not offline and owners:
            owner = sorted(owners)[0]
            ctx = (self.store.load_contacts().get(owner) or {}).get("context_token")
            if ctx:
                try:
                    data = self.client.api(
                        "POST",
                        "ilink/bot/getconfig",
                        {"ilink_user_id": owner, "context_token": ctx, "base_info": base_info()},
                        token=token,
                        timeout=12,
                        stored_base_url=sess.get("baseurl"),
                    )
                    if isinstance(data, dict) and data.get("typing_ticket"):
                        lines.append("probe: token valid")
                    elif isinstance(data, dict) and -14 in response_codes(data):
                        problems.append("token expired (code -14)")
                    else:
                        warnings.append(f"probe unclear: {redact(data, 80)}")
                except Exception as exc:
                    warnings.append(f"probe failed: {type(exc).__name__}")
            else:
                lines.append("probe: skipped (no cached context_token)")
        elif token:
            lines.append("probe: skipped (--offline)")
        try:
            self.ledger.load_ledger()
        except LedgerCorrupt:
            warnings.append("send_ledger.json is corrupt")
        try:
            self.ledger.load_send_state(strict=True)
        except SendStateCorrupt:
            warnings.append("send_state.json is corrupt")
        state_book = self.ledger.load_send_state(strict=False)
        for st in ("dead_letter", "uncertain", "deferred_context"):
            count = sum(1 for v in state_book.values() if isinstance(v, dict) and v.get("status") == st)
            lines.append(f"{st}: {count}")
        lines.extend(f"WARN: {w}" for w in warnings)
        lines.extend(f"BAD: {p}" for p in problems)
        if problems:
            return 2, lines
        if warnings:
            return 1, lines
        return 0, lines
