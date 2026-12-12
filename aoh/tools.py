"""Engine-neutral harness tools: send_message, set_timer, schedule, list_timers, cancel_timer, remember, recall.

Each ToolSpec carries a name, description, JSON schema and async handler. Engine adapters
expose them in whatever shape their SDK wants (the Claude adapter wraps them in an in-process
MCP server, the scripted engine calls the handlers directly), so the tools themselves never
import an SDK. The concrete tools arrive in phases 5-7; this file holds the shared types.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .config import Settings


@dataclass
class ToolContext:
    """Who is running the turn, so a tool knows where to send things and what to touch."""

    settings: Settings
    db: sqlite3.Connection | None = None
    turn_id: int | None = None
    lane: str = "chat"  # chat | background
    conversation: str = "main"
    reply_to: str | None = None  # channel that gets the final reply; None = silent
    source: str = "cli"  # what woke the agent: telegram | web | timer | webhook | ...


Handler = Callable[[dict[str, Any], ToolContext], Awaitable[str]]


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]  # JSON Schema for the arguments
    handler: Handler


def all_tools() -> list[ToolSpec]:
    """The harness tools offered to every turn. Filled in as the phases add them."""
    return []
