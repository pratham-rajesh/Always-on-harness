"""Engine-neutral harness tools: send_message, set_timer, schedule, list_timers, cancel_timer, remember, recall.

Each ToolSpec carries a name, description, JSON schema and async handler. Engine adapters
expose them in whatever shape their SDK wants (the Claude adapter wraps them in an in-process
MCP server, the scripted engine calls the handlers directly), so the tools themselves never
import an SDK. send_message is here; the timer tools (phase 6) and remember/recall (phase 7)
register themselves in all_tools() as they are built.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from . import outbox
from .config import Settings
from .store import now, parse_ts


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


async def send_message(args: dict[str, Any], ctx: ToolContext) -> str:
    """Queue a message for the person. The only way a background turn can reach them."""
    text = str(args.get("text", "")).strip()
    if not text:
        return "Nothing to send: `text` is empty."
    if ctx.db is None:
        raise RuntimeError("send_message needs a database connection in the tool context")
    channel = ctx.reply_to or ctx.settings.primary_channel
    background = ctx.lane == "background"
    row_id = outbox.post(
        ctx.db, channel, text, "message",
        urgent=bool(args.get("urgent")), turn_id=ctx.turn_id, conversation=ctx.conversation,
        seen_by_chat=not background,  # the next chat turn gets a note about what it missed
        settings=ctx.settings, background=background,
    )
    if background:  # what the agent said on its own initiative belongs in the searchable transcript
        ctx.db.execute(
            "INSERT INTO messages(conversation, role, channel, body, turn_id, created_at) "
            "VALUES (?, 'background', ?, ?, ?, ?)",
            (ctx.conversation, channel, text, ctx.turn_id, now()),
        )
    row = ctx.db.execute("SELECT status, next_attempt_at FROM outbox WHERE id=?", (row_id,)).fetchone()
    if row["status"] == "held":
        at = parse_ts(row["next_attempt_at"]).astimezone(ctx.settings.zone)
        return f"queued for {at:%H:%M} (quiet hours)"
    return "sent"


SEND_MESSAGE = ToolSpec(
    name="send_message",
    description=(
        "Send the person a message right now, without ending your turn. In a chat turn, use it for one short "
        "heads-up before long work; your final message is delivered anyway, so never repeat it here. In a "
        "background turn (a timer or webhook) it is the ONLY way to reach the person, because nobody is "
        "waiting on your final message. Stay quiet if there is nothing worth saying. Messages sent during "
        "quiet hours are held until morning unless you set urgent=true; use that only when it cannot wait."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "The message, plain text."},
            "urgent": {"type": "boolean", "description": "Deliver even during quiet hours. Default false."},
        },
        "required": ["text"],
    },
    handler=send_message,
)


def all_tools() -> list[ToolSpec]:
    """The harness tools offered to every turn. Filled in as the phases add them."""
    return [SEND_MESSAGE]
