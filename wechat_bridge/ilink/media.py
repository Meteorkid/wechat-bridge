"""AES-ECB media encryption/decryption, safe download/upload, and pruning."""
from __future__ import annotations

import base64
import hashlib
from http.client import IncompleteRead
import os
from pathlib import Path
import random
import re
import time
from typing import Any
import urllib.parse
import urllib.request

from .protocol import (
    CDN_BASE_URL,
    ILinkClient,
    ITEM_KEY,
    base_info,
    urlopen_no_redirect,
    validate_wechat_url,
)
from .store import ensure_private_dir, open_private


def aes_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    unpadder = PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def aes_ecb_encrypt(data: bytes, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    padder = PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(padded) + enc.finalize()


def parse_aes_key(aes_key_b64: str) -> bytes:
    raw = base64.b64decode(aes_key_b64)
    if len(raw) == 16:
        return raw
    if len(raw) == 32:
        try:
            return bytes.fromhex(raw.decode("ascii"))
        except ValueError:
            pass
    raise ValueError(f"bad aes_key length: {len(raw)}")


def sanitize_ext(file_name: str, fallback: str = "bin") -> str:
    if "." not in file_name:
        return fallback
    raw = file_name.rsplit(".", 1)[-1]
    return re.sub(r"[^A-Za-z0-9]", "", raw)[:8] or fallback


def http_get_range(url: str, start: int = 0, timeout: float = 60) -> tuple[int, bytes, int | None, bool]:
    headers = {"User-Agent": "Mozilla/5.0"}
    if start:
        headers["Range"] = f"bytes={start}-"
    req = urllib.request.Request(url, headers=headers)
    with urlopen_no_redirect(req, timeout=timeout) as resp:
        status = resp.status
        total: int | None = None
        cr = resp.headers.get("Content-Range")
        if cr and "/" in cr:
            try:
                total = int(cr.rsplit("/", 1)[1])
            except ValueError:
                pass
        if total is None:
            cl = resp.headers.get("Content-Length")
            if cl:
                try:
                    total = int(cl) + (start if status == 206 else 0)
                except ValueError:
                    pass
        try:
            data = resp.read()
            complete = True
        except IncompleteRead as exc:
            data = exc.partial or b""
            complete = False
        return status, data, total, complete


def download_media_item(
    item: dict[str, Any],
    item_type: int,
    media_dir: Path,
    *,
    max_bytes: int = 100 * 1024 * 1024,
    attempts: int = 4,
    timeout: float = 60,
) -> Path | None:
    key_name = ITEM_KEY.get(item_type)
    if not key_name:
        return None
    sub = item.get(key_name) or {}
    media = sub.get("media") or {}
    aes_key_b64 = media.get("aes_key")
    if not aes_key_b64 and sub.get("aeskey"):
        aes_key_b64 = base64.b64encode(bytes.fromhex(sub["aeskey"])).decode("ascii")
    if not aes_key_b64:
        return None
    aes_key = parse_aes_key(aes_key_b64)
    full_url = media.get("full_url")
    eqp = media.get("encrypt_query_param")
    if full_url:
        url = validate_wechat_url(full_url)
        if not url:
            raise ValueError("media full_url outside WeChat allowlist")
    elif eqp:
        url = f"{CDN_BASE_URL}/download?encrypted_query_param={urllib.parse.quote(eqp, safe='')}"
    else:
        return None

    ciphertext = b""
    total: int | None = None
    for attempt in range(attempts):
        try:
            status, chunk, total, complete = http_get_range(url, start=len(ciphertext), timeout=timeout)
        except Exception:
            if attempt + 1 < attempts:
                time.sleep(2 * (attempt + 1))
            continue
        if total is not None and total > max_bytes:
            raise ValueError(f"media too large: {total} > {max_bytes}")
        if status == 206 and ciphertext:
            ciphertext += chunk
        else:
            ciphertext = chunk
        if len(ciphertext) > max_bytes:
            raise ValueError(f"media too large: {len(ciphertext)} > {max_bytes}")
        if total is not None and len(ciphertext) >= total:
            break
        if complete and ciphertext:
            break
        if attempt + 1 < attempts:
            time.sleep(2 * (attempt + 1))

    if not ciphertext or (total is not None and len(ciphertext) < total):
        return None
    plaintext = aes_ecb_decrypt(ciphertext, aes_key)
    ext = {2: "jpg", 3: "silk", 4: "bin", 5: "mp4"}.get(item_type, "bin")
    if item_type == 4:
        ext = sanitize_ext(str(sub.get("file_name") or ""), fallback="bin")
    ensure_private_dir(media_dir)
    dest = media_dir / f"{int(time.time())}_{random.randint(0, 0xFFFFFF):06x}.{ext}"
    fd = open_private(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(plaintext)
    return dest


def upload_media(
    client: ILinkClient,
    to_user_id: str,
    data: bytes,
    media_type: int,
    token: str,
    *,
    stored_base_url: str | None = None,
) -> dict[str, Any]:
    key = os.urandom(16)
    aeskey_hex = key.hex()
    filekey = f"{random.getrandbits(128):032x}"
    ciphertext = aes_ecb_encrypt(data, key)
    upload_type = {2: 1, 3: 4, 4: 3, 5: 2}[media_type]
    raw_md5 = hashlib.md5(data).hexdigest()
    body = {
        "filekey": filekey,
        "media_type": upload_type,
        "to_user_id": to_user_id,
        "rawsize": len(data),
        "rawfilemd5": raw_md5,
        "filesize": len(ciphertext),
        "aeskey": aeskey_hex,
        "no_need_thumb": True,
        "base_info": base_info(),
    }
    resp = client.api(
        "POST",
        "ilink/bot/getuploadurl",
        body,
        token=token,
        timeout=20,
        stored_base_url=stored_base_url,
    )
    upload_param = resp.get("upload_param")
    full_url = resp.get("upload_full_url")
    if not upload_param and not full_url:
        raise RuntimeError("getuploadurl returned no upload_param/upload_full_url")
    validated_full = validate_wechat_url(full_url) if full_url else None
    if full_url and not validated_full and not upload_param:
        raise RuntimeError("upload_full_url outside WeChat allowlist")
    url = validated_full or (
        f"{CDN_BASE_URL}/upload?encrypted_query_param="
        f"{urllib.parse.quote(str(upload_param), safe='')}&filekey={filekey}"
    )
    req = urllib.request.Request(
        url,
        data=ciphertext,
        method="POST",
        headers={"Content-Type": "application/octet-stream"},
    )
    with urlopen_no_redirect(req, timeout=120) as upload_resp:
        dl_param = upload_resp.headers.get("x-encrypted-param")
    if not dl_param:
        raise RuntimeError("CDN upload returned no x-encrypted-param header")
    return {
        "media": {
            "encrypt_query_param": dl_param,
            "aes_key": base64.b64encode(aeskey_hex.encode("ascii")).decode("ascii"),
            "encrypt_type": 1,
        },
        "md5": raw_md5,
        "rawsize": len(data),
        "cipher_size": len(ciphertext),
    }


def build_media_item(path: Path, uploaded: dict[str, Any], media_type: int, playtime_ms: int = 0) -> dict[str, Any]:
    if media_type == 2:
        return {"type": 2, "image_item": {"media": uploaded["media"], "mid_size": uploaded["cipher_size"]}}
    if media_type == 3:
        return {
            "type": 3,
            "voice_item": {
                "media": uploaded["media"],
                "encode_type": 6,
                "bits_per_sample": 16,
                "sample_rate": 24000,
                "playtime": int(playtime_ms),
            },
        }
    if media_type == 5:
        return {"type": 5, "video_item": {"media": uploaded["media"], "video_size": uploaded["cipher_size"]}}
    return {
        "type": 4,
        "file_item": {
            "media": uploaded["media"],
            "file_name": path.name,
            "md5": uploaded["md5"],
            "len": str(uploaded["rawsize"]),
        },
    }


def prune_media(
    media_dir: Path,
    *,
    max_age_days: int = 30,
    max_total_bytes: int = 500 * 1024 * 1024,
    dry_run: bool = False,
) -> tuple[int, int]:
    """Delete expired and oldest-over-cap files; returns (removed_count, removed_bytes)."""
    if not media_dir.is_dir():
        return 0, 0
    now = time.time()
    cutoff = now - (max_age_days * 86400) if max_age_days > 0 else None
    files: list[tuple[float, int, Path]] = []
    for entry in media_dir.iterdir():
        if not entry.is_file():
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, entry))
    files.sort(key=lambda item: item[0])

    to_delete: list[tuple[int, Path]] = []
    remaining: list[tuple[float, int, Path]] = []
    for mtime, size, p in files:
        if cutoff is not None and mtime < cutoff:
            to_delete.append((size, p))
        else:
            remaining.append((mtime, size, p))
    total = sum(size for _, size, _ in remaining)
    idx = 0
    while total > max_total_bytes and idx < len(remaining):
        _, size, p = remaining[idx]
        to_delete.append((size, p))
        total -= size
        idx += 1

    removed_bytes = 0
    removed_count = 0
    for size, p in to_delete:
        if not dry_run:
            try:
                p.unlink()
            except OSError:
                continue
        removed_bytes += size
        removed_count += 1
    return removed_count, removed_bytes
