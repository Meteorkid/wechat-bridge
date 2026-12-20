"""Unified AgentAdapter contract separating WeChat I/O from agent runtimes."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
import threading
from typing import Callable


@dataclass(frozen=True)
class AgentRequest:
    session_key: str
    prompt: str
    cwd: Path
    mode: str = "ro"  # "ro" | "rw"
    session_id: str | None = None
    media_paths: tuple[Path, ...] = field(default_factory=tuple)
    timeout_secs: int = 900


@dataclass(frozen=True)
class AgentEvent:
    kind: str  # text_delta | tool | status | error
    text: str = ""
    tool_name: str = ""


@dataclass(frozen=True)
class AgentResult:
    ok: bool
    text: str
    session_id: str | None = None
    cancelled: bool = False
    error: str = ""


EventCallback = Callable[[AgentEvent], None]


class AgentAdapter(ABC):
    """Thin boundary for coding agents; future backends (e.g., WorkBuddy, ACP) implement this."""

    name: str

    @abstractmethod
    def send(
        self,
        req: AgentRequest,
        *,
        on_event: EventCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> AgentResult:
        """Execute one turn synchronously and return the final text + session_id."""

    @abstractmethod
    def reset_session(self, session_key: str) -> None:
        """Drop any cached/warm subprocess or runtime state for session_key."""

    @abstractmethod
    def health(self) -> tuple[bool, str]:
        """Return (available, human-readable status)."""

    def close(self) -> None:
        """Release any background processes on daemon shutdown."""
