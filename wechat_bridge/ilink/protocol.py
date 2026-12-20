"""iLink 3.0 protocol helpers, strict outbound URL allowlist, and HTTP client."""
from __future__ import annotations

import base64
import json
import random
import re
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .. import __version__

BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
UPSTREAM_PROTOCOL_VERSION = "3.0.0"
CHANNEL_VERSION = f"{UPSTREAM_PROTOCOL_VERSION}/wechat-bridge-{__version__}"
ILINK_APP_ID = "bot"
_ALLOWED_HOST_SUFFIX = ".weixin.qq.com"

# MessageItemType: TEXT=1, IMAGE=2, VOICE=3, FILE=4, VIDEO=5
ITEM_TYPE_NAMES = {1: "text", 2: "image", 3: "voice", 4: "file", 5: "video"}
ITEM_KEY = {2: "image_item", 3: "voice_item", 4: "file_item", 5: "video_item"}


def sanitize_bot_agent(value: str) -> str:
    value = (value or "").strip()
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._+-]{0,63}",
        value,
    ):
        return ""
    return value[:256]


BOT_AGENT = sanitize_bot_agent(f"WechatBridge/{__version__}")


def client_version_code() -> str:
    parts = [int(x) for x in UPSTREAM_PROTOCOL_VERSION.split(".")[:3]]
    while len(parts) < 3:
        parts.append(0)
    return str((parts[0] << 16) | (parts[1] << 8) | parts[2])


def base_info() -> dict[str, str]:
    info = {"channel_version": CHANNEL_VERSION}
    if BOT_AGENT:
        info["bot_agent"] = BOT_AGENT
    return info


def _host_allowed(host: str) -> bool:
    host = (host or "").strip().lower().rstrip(".")
    return host == "weixin.qq.com" or host.endswith(_ALLOWED_HOST_SUFFIX)


def validate_wechat_url(url: Any) -> str | None:
    """Only allow HTTPS on WeChat domains, standard port, no credentials/fragment."""
    if not isinstance(url, str) or not url or len(url) > 4096:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except (ValueError, UnicodeError):
        return None
    if parts.scheme != "https" or parts.username or parts.password:
        return None
    if port not in (None, 443) or parts.fragment:
        return None
    host = (parts.hostname or "").lower()
    if not _host_allowed(host):
        return None
    try:
        host_ascii = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    netloc = host_ascii if port is None else f"{host_ascii}:443"
    return urllib.parse.urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))


def validate_redirect_host(host: Any) -> str | None:
    if not isinstance(host, str):
        return None
    cleaned = host.strip().lower().rstrip(".")
    if not cleaned or any(c in cleaned for c in "/:@?#[] "):
        return None
    if not _host_allowed(cleaned):
        return None
    return f"https://{cleaned}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def urlopen_no_redirect(req: urllib.request.Request, timeout: float | None = None) -> Any:
    return _OPENER.open(req, timeout=timeout)


def redact(text: Any, limit: int = 200) -> str:
    s = str(text)
    s = re.sub(
        r"(?i)(bot_token|context_token|verify_code|token)([\"'\s:=]+)[^\"'\s,}]+",
        r"\1\2<redacted>",
        s,
    )
    s = re.sub(r"(?i)Bearer\s+[^\s\"']+", "Bearer <redacted>", s)
    return s[:limit]


def build_headers(token: str | None = None, mode: str = "auth") -> dict[str, str]:
    app = {
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": client_version_code(),
    }
    if mode == "status":
        return app
    h = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": base64.b64encode(str(random.randint(0, 0xFFFFFFFF)).encode()).decode(),
    }
    h.update(app)
    if mode == "auth" and token:
        h["Authorization"] = f"Bearer {token}"
    return h


def response_codes(data: Any) -> list[int]:
    if not isinstance(data, dict):
        return []
    codes: list[int] = []
    for key in ("code", "ret", "errcode"):
        val = data.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            codes.append(int(val))
        elif isinstance(val, str) and re.fullmatch(r"-?\d+", val):
            codes.append(int(val))
    return codes


def is_context_expired(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if -2 in response_codes(data):
        return True
    return "prepare failed" in str(data.get("errmsg", "")).lower()


def classify_send_response(data: Any, require_message_id: bool = True) -> str:
    if not isinstance(data, dict):
        return "app_error"
    codes = response_codes(data)
    if -14 in codes:
        return "token_expired"
    if is_context_expired(data):
        return "context_expired"
    if any(c != 0 for c in codes):
        return "app_error"
    if require_message_id and not data.get("message_id"):
        return "app_error"
    return "ok"


def validate_send_text(text: str | None, from_stdin: bool = True) -> str | None:
    if text is None or text.strip() == "":
        return "SEND_TEXT_EMPTY"
    if not from_stdin and text.strip().startswith("--"):
        return "SEND_TEXT_LOOKS_LIKE_FLAG"
    return None


def split_segments(text: str, max_chars: int = 1800) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    units: list[str] = []
    for para in re.split(r"\n{2,}", text):
        para = para.strip()
        if not para:
            continue
        if len(para) <= max_chars:
            units.append(para)
            continue
        buf = ""
        for sent in re.split(r"(?<=[。！？!?；;])", para):
            if buf and len(buf) + len(sent) > max_chars:
                units.append(buf)
                buf = sent
            else:
                buf += sent
            while len(buf) > max_chars:
                units.append(buf[:max_chars])
                buf = buf[max_chars:]
        if buf:
            units.append(buf)
    segments: list[str] = []
    buf = ""
    for unit in units:
        if buf and len(buf) + 2 + len(unit) > max_chars:
            segments.append(buf)
            buf = unit
        else:
            buf = f"{buf}\n\n{unit}" if buf else unit
    if buf:
        segments.append(buf)
    return segments


class ILinkClient:
    """Thin HTTP client enforcing the WeChat domain allowlist on every call."""

    def resolve_base_url(self, explicit: str | None = None, stored: str | None = None) -> str | None:
        if explicit:
            validated = validate_wechat_url(explicit)
            return validated.rstrip("/") if validated else None
        validated = validate_wechat_url(stored or "")
        return validated.rstrip("/") if validated else BASE_URL

    def api(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        token: str | None = None,
        timeout: float = 40,
        base_url: str | None = None,
        stored_base_url: str | None = None,
        header_mode: str = "auth",
    ) -> dict[str, Any]:
        base = self.resolve_base_url(explicit=base_url, stored=stored_base_url)
        if not base:
            raise ValueError("API base URL outside WeChat allowlist")
        if "://" in path or path.startswith("//"):
            raise ValueError("API path must be relative")
        url = f"{base.rstrip('/')}/{path.lstrip('/')}"
        if not validate_wechat_url(url):
            raise ValueError("API URL outside WeChat allowlist")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            headers=build_headers(token=token, mode=header_mode),
            method=method,
        )
        with urlopen_no_redirect(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
