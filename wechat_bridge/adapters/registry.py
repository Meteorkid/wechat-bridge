"""Adapter registry — add future agents (e.g., WorkBuddy, Claude, ACP) here."""
from __future__ import annotations

from ..config import BridgeConfig
from .antigravity import AntigravityAdapter
from .base import AgentAdapter
from .codex import CodexAdapter


def build_adapters(config: BridgeConfig) -> dict[str, AgentAdapter]:
    builders = {
        "codex": lambda: CodexAdapter(binary=config.codex_bin, model=config.codex_model),
        "antigravity": lambda: AntigravityAdapter(
            binary=config.agy_bin,
            model=config.agy_model,
            idle_secs=config.agy_idle_secs,
        ),
    }
    adapters: dict[str, AgentAdapter] = {}
    for name in config.enabled_adapters:
        if name not in builders:
            raise ValueError(f"unsupported adapter: {name}")
        adapters[name] = builders[name]()
    return adapters
