"""Engine-neutral harness tools: send_message, set_timer, schedule, list_timers, cancel_timer, remember, recall.

Each ToolSpec carries a name, description, JSON schema and async handler. Engine adapters
expose them in whatever shape their SDK wants (the Claude adapter wraps them in an in-process
MCP server, the scripted engine calls the handlers directly), so the tools themselves never
import an SDK. send_message, the timer tools and remember/recall are here.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from . import memory, outbox, scheduler
from .config import Settings
from .store import now, parse_ts, to_ts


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


# --- timers ----------------------------------------------------------------------------------------

TIMER_PROMPT_HINT = (
    "The prompt runs later in a FRESH session that has no memory of this chat, so write it to stand "
    "alone: who it is for, what to do, why, and any links or details it needs."
)


def _need_db(ctx: ToolContext) -> sqlite3.Connection:
    if ctx.db is None:
        raise RuntimeError("this tool needs a database connection in the tool context")
    return ctx.db


def _timer_confirmation(row: sqlite3.Row, ctx: ToolContext) -> str:
    return f"timer #{row['id']} at {scheduler.fmt_local(row['next_fire_at'], ctx.settings.zone)}"


async def set_timer(args: dict[str, Any], ctx: ToolContext) -> str:
    db, zone = _need_db(ctx), ctx.settings.zone
    prompt = str(args.get("prompt", "")).strip()
    if not prompt:
        return "Not set: `prompt` is empty."
    try:
        if args.get("in_minutes") is not None:
            when = scheduler.utc_now() + timedelta(minutes=float(args["in_minutes"]))
        elif args.get("at"):
            try:
                local = datetime.strptime(str(args["at"]).strip(), "%Y-%m-%d %H:%M")
            except ValueError:
                return "Not set: `at` must look like 2026-12-12 18:00 (local time)."
            when = local.replace(tzinfo=zone)
        else:
            return "Not set: give either `in_minutes` or `at`."
        row = scheduler.add_timer(
            db, ctx.settings, "once", to_ts(when), prompt, conversation=ctx.conversation, model=None
        )
    except ValueError as exc:
        return f"Not set: {exc}."
    return _timer_confirmation(row, ctx)


async def schedule(args: dict[str, Any], ctx: ToolContext) -> str:
    prompt = str(args.get("prompt", "")).strip()
    if not prompt:
        return "Not scheduled: `prompt` is empty."
    try:
        row = scheduler.add_timer(
            _need_db(ctx), ctx.settings, "cron", str(args.get("cron", "")), prompt, conversation=ctx.conversation
        )
    except ValueError as exc:
        return f"Not scheduled: {exc}."
    return f"{_timer_confirmation(row, ctx)} (first run), repeating on cron '{row['spec']}'"


async def list_timers(args: dict[str, Any], ctx: ToolContext) -> str:
    return scheduler.describe_active(_need_db(ctx), ctx.settings)


async def cancel_timer(args: dict[str, Any], ctx: ToolContext) -> str:
    try:
        timer_id = int(args.get("timer_id"))
    except (TypeError, ValueError):
        return "Not cancelled: `timer_id` must be a number."
    return scheduler.cancel_timer(_need_db(ctx), timer_id)  # system timers are refused


SET_TIMER = ToolSpec(
    name="set_timer",
    description=(
        "Wake yourself once, later. Use it for 'remind me', 'check on this in an hour' or any one-off future "
        "task. Give either in_minutes (may be fractional) or at (local time, 'YYYY-MM-DD HH:MM'). "
        + TIMER_PROMPT_HINT
    ),
    input_schema={
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "Self-contained instructions for the future turn."},
            "in_minutes": {"type": "number", "description": "Fire this many minutes from now."},
            "at": {"type": "string", "description": "Local date and time, 'YYYY-MM-DD HH:MM'."},
        },
        "required": ["prompt"],
    },
    handler=set_timer,
)

SCHEDULE = ToolSpec(
    name="schedule",
    description=(
        "Wake yourself on a repeating schedule given as a 5-field cron expression in the person's local time "
        "(minute hour day-of-month month weekday), e.g. '0 9 * * 1-5' for weekdays at 9:00. Too-frequent "
        "schedules are rejected. " + TIMER_PROMPT_HINT
    ),
    input_schema={
        "type": "object",
        "properties": {
            "cron": {"type": "string", "description": "5-field cron expression, local time."},
            "prompt": {"type": "string", "description": "Self-contained instructions for each run."},
        },
        "required": ["cron", "prompt"],
    },
    handler=schedule,
)

LIST_TIMERS = ToolSpec(
    name="list_timers",
    description="List the active timers with their next fire time (local), kind and prompt. Check this before adding a duplicate.",
    input_schema={"type": "object", "properties": {}},
    handler=list_timers,
)

CANCEL_TIMER = ToolSpec(
    name="cancel_timer",
    description="Cancel an active timer by number (see list_timers). System timers cannot be cancelled.",
    input_schema={
        "type": "object",
        "properties": {"timer_id": {"type": "integer", "description": "The timer number."}},
        "required": ["timer_id"],
    },
    handler=cancel_timer,
)


# --- memory ----------------------------------------------------------------------------------------

async def remember(args: dict[str, Any], ctx: ToolContext) -> str:
    return memory.remember(ctx.settings, str(args.get("text", "")), (args.get("topic") or None))


async def recall(args: dict[str, Any], ctx: ToolContext) -> str:
    return memory.recall(_need_db(ctx), ctx.settings, str(args.get("query", "")), int(args.get("limit") or 8))


REMEMBER = ToolSpec(
    name="remember",
    description=(
        "Save something lasting: a fact about the person, a preference, a correction or a standing order. "
        "Without `topic` it goes in core.md, which is shown to you every turn, so keep it short and only for what "
        "matters every day. With a `topic` it goes in a separate note (listed in index.md) that you read on demand. "
        "Do this during the turn, not later: you will not remember it otherwise."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "One self-contained fact, in a sentence."},
            "topic": {"type": "string", "description": "Optional note name, e.g. 'school' or 'garden'."},
        },
        "required": ["text"],
    },
    handler=remember,
)

RECALL = ToolSpec(
    name="recall",
    description=(
        "Search the conversation history and the topic notes. Use it when the person refers to something "
        "you cannot see in the memory shown to you. Give a few distinctive words."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "A few words to look for."},
            "limit": {"type": "integer", "description": "Maximum results. Default 8."},
        },
        "required": ["query"],
    },
    handler=recall,
)


def all_tools() -> list[ToolSpec]:
    """The harness tools offered to every turn. Filled in as the phases add them."""
    return [SEND_MESSAGE, SET_TIMER, SCHEDULE, LIST_TIMERS, CANCEL_TIMER, REMEMBER, RECALL]
