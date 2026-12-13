"""Slash commands the harness answers itself, with no model turn (/status, /new, /pause ...).

They never count against the daily turn cap. The worker calls run() for a chat row whose body
starts with "/"; an unknown command gets a pointer to /help.
/approve and /deny are listed here for /help, but channels resolve them out of band first
(approvals.handle_text): the worker may be blocked inside the very turn that is waiting for the
answer, so a queued copy could never run. This copy only answers when the worker is free.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable

from . import approvals, memory, scheduler, sessions
from .config import Settings
from .store import kv_get, kv_set, parse_ts, to_ts


@dataclass
class CommandContext:
    db: sqlite3.Connection
    settings: Settings
    engine_name: str
    conversation: str = "main"


Handler = Callable[[CommandContext, str], Awaitable[str]]


def today_start(settings: Settings) -> str:
    """Start of the current local day, as a stored UTC timestamp. The daily turn cap resets then."""
    local = datetime.now(settings.zone).replace(hour=0, minute=0, second=0, microsecond=0)
    return to_ts(local)


def turns_today(db: sqlite3.Connection, settings: Settings) -> int:
    return db.execute("SELECT COUNT(*) FROM turns WHERE started_at>=?", (today_start(settings),)).fetchone()[0]


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


async def cmd_help(ctx: CommandContext, args: str) -> str:
    lines = ["Commands:"]
    lines += [f"  /{name:<8} {desc}" for name, (_, desc) in COMMANDS.items()]
    return "\n".join(lines)


async def cmd_status(ctx: CommandContext, args: str) -> str:
    db, s = ctx.db, ctx.settings
    started = kv_get(db, "started_at")
    uptime = _duration((datetime.now(timezone.utc) - parse_ts(started)).total_seconds()) if started else "unknown"
    queued = db.execute("SELECT COUNT(*) FROM inbox WHERE status='queued'").fetchone()[0]
    running = db.execute("SELECT COUNT(*) FROM inbox WHERE status='claimed'").fetchone()[0]
    ledger = db.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(input_tokens),0) i, COALESCE(SUM(output_tokens),0) o, "
        "COALESCE(SUM(cost_estimate_usd),0) c FROM turns WHERE started_at>=?",
        (today_start(s),),
    ).fetchone()
    timer = db.execute(
        "SELECT id, next_fire_at FROM timers WHERE status='active' AND next_fire_at IS NOT NULL "
        "ORDER BY next_fire_at LIMIT 1"
    ).fetchone()
    pending = db.execute("SELECT COUNT(*) FROM approvals WHERE status='pending'").fetchone()[0]
    session = db.execute("SELECT * FROM sessions WHERE conversation=?", (ctx.conversation,)).fetchone()
    if session:
        session_line = f"resumed session {session['session_id']} ({session['turns']} turns so far)"
    else:
        session_line = "fresh session (the next message starts a new one)"
    paused = kv_get(db, "paused") == "1"
    next_timer = "none"
    if timer:
        local = parse_ts(timer["next_fire_at"]).astimezone(s.zone)
        next_timer = f"#{timer['id']} at {local:%a %d %b %H:%M}"
    return "\n".join(
        [
            f"engine: {ctx.engine_name} · model: {s.model}",
            f"state: {'PAUSED (no new turns; /resume to continue)' if paused else 'running'} · uptime {uptime}",
            f"queue: {queued} queued, {running} in progress",
            f"today: {ledger['n']}/{s.max_turns_per_day} turns · {ledger['i']} in / {ledger['o']} out tokens "
            f"· ~${ledger['c']:.4f}",
            f"next timer: {next_timer}",
            f"pending approvals: {pending}",
            f"session: {session_line}",
        ]
    )


def is_reflect(body: str) -> bool:
    """/reflect needs a model turn, so the worker runs it instead of run() below."""
    words = body.strip().split(None, 1)
    return bool(words) and words[0].startswith("/") and words[0][1:].split("@")[0].lower() == "reflect"


async def cmd_memory(ctx: CommandContext, args: str) -> str:
    s = ctx.settings
    return (
        f"core.md ({len(memory.read_text(memory.core_path(s)))}/{memory.CORE_CAP} chars)\n"
        f"{memory.read_text(memory.core_path(s)).strip() or '(empty)'}\n\n"
        f"index.md ({len(memory.read_text(memory.index_path(s)))}/{memory.INDEX_CAP} chars)\n"
        f"{memory.read_text(memory.index_path(s)).strip() or '(empty)'}"
    )


async def cmd_reflect(ctx: CommandContext, args: str) -> str:
    return "(the worker runs /reflect)"  # listed here so /help shows it


async def cmd_new(ctx: CommandContext, args: str) -> str:
    sessions.forget(ctx.db, ctx.conversation)
    return "Okay, starting fresh. I won't resume the previous session on the next message."


async def cmd_pause(ctx: CommandContext, args: str) -> str:
    kv_set(ctx.db, "paused", "1")
    return "Paused. Messages are still accepted and queued, but I won't start any turns. /resume to continue."


async def cmd_resume(ctx: CommandContext, args: str) -> str:
    kv_set(ctx.db, "paused", "0")
    return "Resumed. Working through the queue."


async def cmd_timers(ctx: CommandContext, args: str) -> str:
    return scheduler.describe_active(ctx.db, ctx.settings)


async def cmd_cancel(ctx: CommandContext, args: str) -> str:
    try:
        timer_id = int(args.strip().lstrip("#"))
    except ValueError:
        return "Usage: /cancel <timer number>  (see /timers)"
    return scheduler.cancel_timer(ctx.db, timer_id)


async def _decide(ctx: CommandContext, decision: str, args: str) -> str:
    word = args.strip().lstrip("#")
    if word and not word.isdigit():
        return f"Usage: /{decision} <approval number>"
    return approvals.command_reply(ctx.db, decision, int(word) if word else None, "chat")


async def cmd_approve(ctx: CommandContext, args: str) -> str:
    # Channels normally resolve /approve themselves (approvals.handle_text), because the worker is
    # blocked inside the turn that is waiting. This copy answers when the worker is free.
    return await _decide(ctx, "approve", args)


async def cmd_deny(ctx: CommandContext, args: str) -> str:
    return await _decide(ctx, "deny", args)


# name -> (handler, one-line help). Later phases add their commands here.
COMMANDS: dict[str, tuple[Handler, str]] = {
    "help": (cmd_help, "list commands"),
    "status": (cmd_status, "engine, queue, today's usage, next timer"),
    "new": (cmd_new, "forget the chat session; start fresh"),
    "memory": (cmd_memory, "show core.md and index.md"),
    "reflect": (cmd_reflect, "tidy the memory files now"),
    "timers": (cmd_timers, "list active timers"),
    "cancel": (cmd_cancel, "cancel a timer: /cancel N"),
    "approve": (cmd_approve, "allow a waiting action: /approve N"),
    "deny": (cmd_deny, "refuse a waiting action: /deny N"),
    "pause": (cmd_pause, "kill switch: stop starting turns"),
    "resume": (cmd_resume, "undo /pause"),
}


async def run(ctx: CommandContext, body: str) -> str:
    """Run one slash command and return the reply text."""
    parts = body.strip().split(None, 1)
    name = parts[0].lstrip("/").split("@")[0].lower()  # Telegram sends /status@MyBot in groups
    args = parts[1] if len(parts) > 1 else ""
    entry = COMMANDS.get(name)
    if entry is None:
        return f"Unknown command /{name}. Try /help."
    return await entry[0](ctx, args)
