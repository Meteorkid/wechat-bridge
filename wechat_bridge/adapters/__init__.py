"""Pluggable agent adapters (Codex, Antigravity, and future backends)."""
from .base import AgentAdapter, AgentEvent, AgentRequest, AgentResult
from .registry import build_adapters

__all__ = ["AgentAdapter", "AgentEvent", "AgentRequest", "AgentResult", "build_adapters"]
