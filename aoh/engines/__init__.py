"""Engines: the pluggable brains. get_engine() returns an adapter that implements the Engine protocol.

`auto` is where the $0 rule is enforced: it picks the Claude engine only when someone has set
CLAUDE_CODE_OAUTH_TOKEN, and the free rule-based engine otherwise.
"""

from __future__ import annotations

from ..config import Settings
from .base import Engine


def get_engine(settings: Settings, name: str | None = None) -> Engine:
    """Build the engine for `name` (default: the configured one, `auto` resolved)."""
    name = settings.resolve_engine(name)[0]
    if name == "scripted":
        from .scripted import ScriptedEngine

        return ScriptedEngine(delay_ms=settings.scripted_delay_ms)
    if name == "claude_sdk":
        from .claude_sdk import ClaudeSdkEngine

        return ClaudeSdkEngine(settings)
    raise SystemExit(f"unknown engine {name!r}")
