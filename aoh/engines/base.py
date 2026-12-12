"""Engine contract: Engine protocol, TurnRequest, TurnResult, EngineEvent and GateResult.

This is the only module the rest of the harness needs to know about engines. The worker builds
a TurnRequest, awaits engine.run(), and gets a TurnResult back. Every tool call an engine makes
MUST go through req.gate first: that is how the harness-owned policy (policy.py) stays in charge
no matter which SDK or rule set is doing the thinking.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Protocol

from ..tools import ToolContext, ToolSpec

# Harness tools are exposed to model-backed engines as an MCP server called "aoh".
MCP_PREFIX = "mcp__aoh__"


def harness_tool_name(name: str) -> str:
    """The name the policy gate sees for a harness tool (`send_message` -> `mcp__aoh__send_message`)."""
    return MCP_PREFIX + name


@dataclass
class EngineEvent:
    """A normalized step of a turn, for logging and the live dashboard."""

    kind: Literal["text", "tool_call", "tool_result", "final", "error"]
    data: dict[str, Any]


@dataclass
class GateResult:
    allow: bool
    reason: str = ""  # shown to the model when the call is denied


Gate = Callable[[str, dict], Awaitable[GateResult]]  # (tool_name, tool_input)
EventSink = Callable[[EngineEvent], Awaitable[None]]


@dataclass
class TurnRequest:
    prompt: str  # the user-message text for this turn (dynamic context included)
    system_append: str  # persona + harness rules (static, so the prompt cache stays warm)
    session_id: str | None  # resume this session, or None for a fresh one
    model: str
    cwd: Path  # the workspace
    tools: list[ToolSpec]  # harness tools; the adapter exposes them however its SDK wants
    tool_ctx: ToolContext
    gate: Gate  # consulted for every tool call the engine makes
    on_event: EventSink
    max_turns: int = 30


@dataclass
class TurnResult:
    text: str
    session_id: str | None
    is_error: bool = False
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_estimate_usd: float = 0.0
    tool_calls: int = 0
    # None means "as requested". An engine sets False when a resume failed and it started fresh.
    resumed: bool | None = None


class Engine(Protocol):
    name: str

    async def run(self, req: TurnRequest) -> TurnResult: ...
