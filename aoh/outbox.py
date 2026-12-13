"""The outbox: everything the agent wants to say becomes a row here.

post() queues a message; dispatch_loop() delivers pending rows through the channel adapters, one
row at a time, with exponential backoff on failure and a dead-letter state after six attempts.
Quiet hours hold non-urgent background messages (status 'held') until the window ends; replies,
approval requests and anything marked urgent are never held.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, time, timedelta
from typing import Mapping
from zoneinfo import ZoneInfo

from .channels import Channel
from .config import Settings
from .store import now, parse_ts, to_ts

log = logging.getLogger("aoh.outbox")

BACKOFF_S = [5, 30, 120, 600, 3600]  # wait after the 1st..5th failed attempt
MAX_ATTEMPTS = 6  # the 6th failure marks the row dead


def quiet_until(quiet_hours: str, zone: ZoneInfo, at: datetime | None = None) -> datetime | None:
    """If `at` falls inside the "HH:MM-HH:MM" quiet window, return when the window ends; else None.

    Windows may wrap past midnight (23:00-07:00). An empty or malformed setting means no quiet hours.
    """
    try:
        start_text, end_text = quiet_hours.split("-")
        start, end = time.fromisoformat(start_text.strip()), time.fromisoformat(end_text.strip())
    except ValueError:
        return None
    local = (at or datetime.now(zone)).astimezone(zone)
    clock = local.time().replace(second=0, microsecond=0)
    if start == end:
        return None
    inside = start <= clock < end if start < end else clock >= start or clock < end
    if not inside:
        return None
    end_day = local.date() if (start < end or clock < end) else local.date() + timedelta(days=1)
    return datetime.combine(end_day, end, tzinfo=zone)


def post(
    db: sqlite3.Connection,
    channel: str,
    body: str,
    kind: str = "reply",
    *,
    urgent: bool = False,
    turn_id: int | None = None,
    approval_id: int | None = None,
    seen_by_chat: bool = True,
    conversation: str = "main",
    settings: Settings | None = None,
    background: bool = False,
) -> int:
    """Queue a message for `channel`. Returns the outbox row id.

    Pass `settings` and `background=True` for messages a background turn sends: a non-urgent
    'message' or 'notice' posted during quiet hours is held until the window ends.
    """
    stamp, status, due = now(), "pending", now()
    if settings and background and not urgent and kind in ("message", "notice") and settings.quiet_hours:
        end = quiet_until(settings.quiet_hours, settings.zone)
        if end:
            status, due = "held", to_ts(end)
    cur = db.execute(
        "INSERT INTO outbox(channel, conversation, body, kind, urgent, status, next_attempt_at, "
        "seen_by_chat, turn_id, approval_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (channel, conversation, body, kind, int(urgent), status, due, int(seen_by_chat), turn_id, approval_id, stamp),
    )
    return cur.lastrowid


async def dispatch_once(db: sqlite3.Connection, registry: Mapping[str, Channel], at: str | None = None) -> int:
    """Try every pending row that is due. Returns how many rows were handled (sent or failed)."""
    at = at or now()
    db.execute("UPDATE outbox SET status='pending' WHERE status='held' AND next_attempt_at<=?", (at,))
    rows = db.execute(
        "SELECT * FROM outbox WHERE status='pending' AND next_attempt_at<=? ORDER BY id LIMIT 20", (at,)
    ).fetchall()
    for row in rows:
        channel = registry.get(row["channel"])
        if channel is None:
            db.execute(
                "UPDATE outbox SET status='dead', last_error=? WHERE id=?", (f"unknown channel {row['channel']!r}", row["id"])
            )
            log.error("outbox row %s is dead: unknown channel %r", row["id"], row["channel"])
            continue
        try:
            external_id = await channel.send(row)
        except Exception as exc:  # one bad delivery must never stop the loop
            attempts = row["attempts"] + 1
            if attempts >= MAX_ATTEMPTS:
                db.execute(
                    "UPDATE outbox SET status='dead', attempts=?, last_error=? WHERE id=?", (attempts, str(exc), row["id"])
                )
                log.error("outbox row %s is dead after %d attempts: %s", row["id"], attempts, exc)
            else:
                retry_at = to_ts(parse_ts(at) + timedelta(seconds=BACKOFF_S[attempts - 1]))
                db.execute(
                    "UPDATE outbox SET attempts=?, next_attempt_at=?, last_error=? WHERE id=?",
                    (attempts, retry_at, str(exc), row["id"]),
                )
                log.warning("outbox row %s failed (attempt %d): %s", row["id"], attempts, exc)
        else:
            db.execute(
                "UPDATE outbox SET status='sent', sent_at=?, external_id=?, last_error=NULL WHERE id=?",
                (now(), external_id, row["id"]),
            )
    return len(rows)


async def dispatch_loop(db: sqlite3.Connection, registry: Mapping[str, Channel], interval: float = 0.5) -> None:
    """Deliver pending rows forever."""
    while True:
        try:
            await dispatch_once(db, registry)
        except Exception:
            log.exception("outbox dispatch failed; continuing")
        await asyncio.sleep(interval)
