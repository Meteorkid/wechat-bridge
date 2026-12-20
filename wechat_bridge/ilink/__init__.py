"""Tencent iLink / ClawBot 3.0 protocol package (instance-scoped)."""
from .protocol import ILinkClient, validate_redirect_host, validate_wechat_url
from .service import ILinkService, PollResult, SendResult

__all__ = [
    "ILinkClient",
    "ILinkService",
    "PollResult",
    "SendResult",
    "validate_redirect_host",
    "validate_wechat_url",
]
