"""Unit tests for wechat_bridge.ilink (protocol, store, media, ledger, service)."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
from unittest import mock

from wechat_bridge.config import BridgeConfig
from wechat_bridge.ilink.ledger import LedgerCorrupt
from wechat_bridge.ilink.media import (
    aes_ecb_decrypt,
    aes_ecb_encrypt,
    download_media_item,
    prune_media,
    sanitize_ext,
)
from wechat_bridge.ilink.protocol import (
    ILinkClient,
    classify_send_response,
    redact,
    split_segments,
    validate_redirect_host,
    validate_send_text,
    validate_wechat_url,
)
from wechat_bridge.ilink.service import ILinkService
from wechat_bridge.ilink.store import open_private


def _make_config(tmp: str) -> BridgeConfig:
    dd = Path(tmp) / "data"
    return BridgeConfig(
        data_dir=dd,
        state_dir=dd / "state",
        allowed_roots=(Path(tmp).resolve(),),
        default_cwd=Path(tmp).resolve(),
    )


class ProtocolAndMediaTest(unittest.TestCase):
    def test_url_and_redirect_allowlist(self) -> None:
        self.assertIsNotNone(validate_wechat_url("https://ilinkai.weixin.qq.com/ilink/bot/getupdates"))
        self.assertIsNotNone(validate_wechat_url("https://novac2c.cdn.weixin.qq.com:443/c2c/dl?x=1"))
        for bad in (
            "http://ilinkai.weixin.qq.com/a",
            "https://evil.example.com/a",
            "https://ilinkai.weixin.qq.com.evil.com/a",
            "https://user:pass@ilinkai.weixin.qq.com/a",
            "https://ilinkai.weixin.qq.com:8443/a",
            "https://ilinkai.weixin.qq.com/a#frag",
        ):
            self.assertIsNone(validate_wechat_url(bad), bad)
        self.assertEqual(validate_redirect_host("ilinkai.weixin.qq.com"), "https://ilinkai.weixin.qq.com")
        self.assertIsNone(validate_redirect_host("evil.example.com"))

    def test_redact_and_classify_and_validate_text(self) -> None:
        cleaned = redact("bot_token=secret123 Bearer tok999")
        self.assertNotIn("secret123", cleaned)
        self.assertNotIn("tok999", cleaned)
        self.assertEqual(classify_send_response({"ret": -2, "errmsg": "prepare failed"}), "context_expired")
        self.assertEqual(classify_send_response({"errcode": -14}), "token_expired")
        self.assertEqual(classify_send_response({"code": 0}), "app_error")
        self.assertEqual(classify_send_response({"code": 0, "message_id": "m1"}), "ok")
        self.assertIsNone(validate_send_text("---\nheading", from_stdin=True))
        self.assertEqual(validate_send_text("--key", from_stdin=False), "SEND_TEXT_LOOKS_LIKE_FLAG")
        self.assertEqual(validate_send_text("  ", from_stdin=True), "SEND_TEXT_EMPTY")

    def test_split_segments_respects_limit(self) -> None:
        text = ("第一段内容。" * 250) + "\n\n" + ("第二段内容。" * 250)
        segs = split_segments(text, max_chars=800)
        self.assertGreaterEqual(len(segs), 2)
        self.assertTrue(all(len(s) <= 800 for s in segs))

    def test_aes_roundtrip_and_sanitize_ext_and_download(self) -> None:
        self.assertEqual(sanitize_ext("evil.a/../../x/y"), "xy")
        self.assertEqual(sanitize_ext("noext"), "bin")
        key = b"\x02" * 16
        plain = b"hello wechat bridge"
        cipher = aes_ecb_encrypt(plain, key)
        self.assertEqual(aes_ecb_decrypt(cipher, key), plain)
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = Path(tmp) / "media"
            item = {
                "file_item": {
                    "file_name": "report.p../x",
                    "media": {
                        "aes_key": base64.b64encode(key).decode("ascii"),
                        "full_url": "https://novac2c.cdn.weixin.qq.com/c2c/f",
                    },
                }
            }
            with mock.patch(
                "wechat_bridge.ilink.media.http_get_range",
                return_value=(200, cipher, len(cipher), True),
            ):
                saved = download_media_item(item, 4, media_dir, max_bytes=1024)
            assert saved is not None
            self.assertEqual(saved.parent, media_dir)
            self.assertEqual(saved.read_bytes(), plain)
            self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)

    def test_open_private_mode_and_prune_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret = Path(tmp) / "secret"
            old_umask = os.umask(0)
            try:
                fd = open_private(secret, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write("s")
            finally:
                os.umask(old_umask)
            self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)

            old_file = Path(tmp) / "old.bin"
            old_file.write_bytes(b"1234")
            old_ts = time.time() - 40 * 86400
            os.utime(old_file, (old_ts, old_ts))
            count, nbytes = prune_media(Path(tmp), max_age_days=30, max_total_bytes=100)
            self.assertEqual(count, 1)
            self.assertEqual(nbytes, 4)
            self.assertFalse(old_file.exists())


class ServiceAndLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = _make_config(self._tmp.name)
        self.client = mock.Mock(spec=ILinkClient)
        self.service = ILinkService(self.cfg, client=self.client)
        self.service.store.update_session(lambda s: s.update({"bot_token": "tok", "cursor": ""}))
        self.service.store.save_owner("owner1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_poll_filters_strangers_and_two_phase_commit(self) -> None:
        self.client.api.return_value = {
            "get_updates_buf": "CUR2",
            "msgs": [
                {
                    "message_id": 1,
                    "message_type": 1,
                    "from_user_id": "stranger",
                    "item_list": [{"type": 1, "text_item": {"text": "hack"}}],
                },
                {
                    "message_id": 2,
                    "message_type": 1,
                    "from_user_id": "owner1",
                    "context_token": "ctx-9",
                    "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
                },
            ],
        }
        res = self.service.poll()
        self.assertEqual(res.status, "ok")
        self.assertEqual(len(res.msgs), 1)
        self.assertEqual(res.msgs[0]["text"], "hi")
        self.assertEqual(res.filtered_senders, ["stranger"])
        # Cursor not advanced before commit.
        self.assertEqual(self.service.store.load_session()["cursor"], "")
        self.assertTrue(self.service.commit(res.commit))
        self.assertEqual(self.service.store.load_session()["cursor"], "CUR2")
        self.assertEqual(self.service.store.load_seen(), ["1", "2"])

    def test_send_idempotency_and_corrupt_state_fail_closed(self) -> None:
        self.client.api.return_value = {"code": 0, "message_id": "m1"}
        r1 = self.service.send_text("owner1", "ctx", "---\nmd", key="k1", from_stdin=True)
        r2 = self.service.send_text("owner1", "ctx", "---\nmd", key="k1", from_stdin=True)
        self.assertEqual(r1.status, "ok")
        self.assertEqual(r2.status, "already_sent")
        self.assertEqual(self.client.api.call_count, 1)

        self.service.store.send_state_file.write_text("{bad", encoding="utf-8")
        r3 = self.service.send_text("owner1", "ctx", "next", key="k2")
        self.assertEqual(r3.status, "blocked")
        self.assertIn("send_state_corrupt", r3.detail)
        code, lines = self.service.health(offline=True)
        self.assertEqual(code, 1)
        self.assertTrue(any("send_state.json is corrupt" in ln for ln in lines))

    def test_send_state_prunes_expired_dead_letter_keeps_uncertain(self) -> None:
        old_ts = int(time.time()) - 40 * 86400
        self.service.store.send_state_file.write_text(
            json.dumps(
                {
                    "dl-old": {"status": "dead_letter", "at": old_ts},
                    "un-old": {"status": "uncertain", "at": old_ts},
                }
            ),
            encoding="utf-8",
        )
        self.service.ledger.record_send_state("dl-new", "c1", "owner1", "send", "dead_letter", "err")
        saved = json.loads(self.service.store.send_state_file.read_text(encoding="utf-8"))
        self.assertNotIn("dl-old", saved)
        self.assertIn("un-old", saved)
        self.assertIn("dl-new", saved)

    def test_media_upload_error_not_uncertain_and_ledger_fail_is_uncertain(self) -> None:
        pic = Path(self._tmp.name) / "pic.jpg"
        pic.write_bytes(b"img")
        missing = Path(self._tmp.name) / "missing.jpg"
        r_miss = self.service.send_media("owner1", "ctx", missing, 2, key="mm")
        self.assertFalse(r_miss.ok)
        self.assertFalse(self.service.store.send_ledger_file.exists())

        with mock.patch("wechat_bridge.ilink.service.upload_media", side_effect=RuntimeError("cdn")):
            r_up = self.service.send_media("owner1", "ctx", pic, 2, key="mu")
        self.assertEqual(r_up.status, "error")
        self.assertIn("MEDIA_UPLOAD_ERROR", r_up.detail)
        self.assertEqual(self.service.ledger.list_send_state("uncertain"), [])

        fake_up = {"media": {"encrypt_query_param": "p", "aes_key": "k", "encrypt_type": 1}, "cipher_size": 8, "md5": "m", "rawsize": 3}
        self.client.api.return_value = {"code": 0, "message_id": "m9"}
        with mock.patch("wechat_bridge.ilink.service.upload_media", return_value=fake_up), mock.patch.object(
            self.service.ledger, "mark_sent", side_effect=OSError("disk full")
        ):
            r_lw = self.service.send_media("owner1", "ctx", pic, 2, key="mlw")
        self.assertEqual(r_lw.status, "uncertain")
        self.assertEqual(len(self.service.ledger.list_send_state("uncertain")), 1)

    def test_health_uses_unified_ret_minus_14_and_corrupt_ledger_blocks(self) -> None:
        self.service.store.merge_contacts({"owner1": {"context_token": "ctx"}})
        self.client.api.return_value = {"ret": -14}
        code, lines = self.service.health(offline=False)
        self.assertEqual(code, 2)
        self.assertTrue(any("token expired" in ln for ln in lines))

        self.service.store.send_ledger_file.write_text("bad{", encoding="utf-8")
        with self.assertRaises(LedgerCorrupt):
            self.service.ledger.load_ledger()

    def test_login_auto_binds_owner(self) -> None:
        self.service.store.owner_file.unlink()
        self.client.api.return_value = {
            "status": "confirmed",
            "bot_token": "new-tok",
            "ilink_user_id": "auto-owner",
            "baseurl": "https://ilinkai.weixin.qq.com",
        }
        events = []
        ok, msg = self.service.login_poll("QR1", on_event=lambda k, d: events.append(k))
        self.assertTrue(ok, msg)
        self.assertIn("owner_auto_bound", events)
        self.assertEqual(self.service.store.load_owner_ids(), {"auto-owner"})


if __name__ == "__main__":
    unittest.main()
