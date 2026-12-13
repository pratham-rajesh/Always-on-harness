"""Timers: turns due timers into inbox rows. The scheduler never calls the model.

Three kinds live in the `timers` table: once (an ISO time), cron (5-field expression in the
local zone) and interval (seconds). loop() wakes every second and drops a background inbox row
for each timer that is due. A cron or interval timer that was missed during downtime fires
once, not once per missed slot: its next run is computed from now. The inbox dedup_key
(timer id + due time) means a restart can never fire the same slot twice.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from croniter import croniter

from . import inbox
from .config import Settings
from .store import kv_set, now, parse_ts, to_ts

log = logging.getLogger("aoh.scheduler")

TICK_S = 1.0
FREQUENCY_CHECK_RUNS = 6  # how many upcoming runs to inspect when rejecting too-frequent crons


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def fmt_local(ts: str | datetime, zone: ZoneInfo) -> str:
    """e.g. 'Fri 12 Dec 18:00', in the local zone."""
    dt = parse_ts(ts) if isinstance(ts, str) else ts
    return dt.astimezone(zone).strftime("%a %d %b %H:%M")


def next_cron(expr: str, after: datetime, zone: ZoneInfo) -> datetime:
    """The first run of a cron expression strictly after `after`, as an aware UTC datetime."""
    nxt = croniter(expr, after.astimezone(zone)).get_next(datetime)
    return nxt.astimezone(timezone.utc)


def validate_cron(expr: str, settings: Settings) -> str:
    """Return the cleaned expression, or raise ValueError saying what is wrong."""
    expr = " ".join(expr.split())
    if len(expr.split()) != 5 or not croniter.is_valid(expr):
        raise ValueError(f"{expr!r} is not a valid 5-field cron expression (minute hour day month weekday)")
    it = croniter(expr, utc_now().astimezone(settings.zone))
    runs = [it.get_next(datetime) for _ in range(FREQUENCY_CHECK_RUNS)]
    gap = min((b - a for a, b in zip(runs, runs[1:])), default=timedelta.max)
    if gap < timedelta(minutes=settings.min_cron_interval_min):
        raise ValueError(
            f"{expr!r} would fire every {int(gap.total_seconds() // 60)} minute(s); "
            f"the minimum is {settings.min_cron_interval_min} (AOH_MIN_CRON_INTERVAL_MIN)"
        )
    return expr


def active_agent_timers(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM timers WHERE status='active' AND owner='agent'").fetchone()[0]


def add_timer(
    db: sqlite3.Connection,
    settings: Settings,
    kind: str,
    spec: str,
    prompt: str,
    *,
    owner: str = "agent",
    conversation: str = "main",
    model: str | None = None,
) -> sqlite3.Row:
    """Create a timer and return its row. Raises ValueError for anything the person should be told."""
    first: datetime
    if kind == "once":
        first = parse_ts(spec)
        if first <= utc_now():
            raise ValueError("that time is in the past")
    elif kind == "cron":
        spec = validate_cron(spec, settings)
        first = next_cron(spec, utc_now(), settings.zone)
    elif kind == "interval":
        if int(spec) < 1:
            raise ValueError("an interval needs at least 1 second")
        first = utc_now() + timedelta(seconds=int(spec))
    else:
        raise ValueError(f"unknown timer kind {kind!r}")
    if owner == "agent" and active_agent_timers(db) >= settings.max_agent_timers:
        raise ValueError(
            f"already {settings.max_agent_timers} active timers (AOH_MAX_AGENT_TIMERS); cancel one first"
        )
    cur = db.execute(
        "INSERT INTO timers(kind, spec, prompt, owner, model, conversation, next_fire_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (kind, spec, prompt, owner, model, conversation, to_ts(first), now()),
    )
    return db.execute("SELECT * FROM timers WHERE id=?", (cur.lastrowid,)).fetchone()


def cancel_timer(db: sqlite3.Connection, timer_id: int, *, allow_system: bool = False) -> str:
    """Cancel an active timer. Returns a message for the person; system timers are protected."""
    row = db.execute("SELECT * FROM timers WHERE id=?", (timer_id,)).fetchone()
    if row is None:
        return f"There is no timer #{timer_id}."
    if row["status"] != "active":
        return f"Timer #{timer_id} is already {row['status']}."
    if row["owner"] == "system" and not allow_system:
        return f"Timer #{timer_id} is a system timer and cannot be cancelled."
    db.execute("UPDATE timers SET status='cancelled', next_fire_at=NULL WHERE id=?", (timer_id,))
    return f"Cancelled timer #{timer_id}: {row['prompt'][:60]}"


def describe_active(db: sqlite3.Connection, settings: Settings) -> str:
    """The active timers as text, soonest first (used by /timers and the list_timers tool)."""
    rows = db.execute("SELECT * FROM timers WHERE status='active' ORDER BY next_fire_at, id").fetchall()
    if not rows:
        return "No active timers."
    lines = []
    for r in rows:
        when = fmt_local(r["next_fire_at"], settings.zone)
        every = "" if r["kind"] == "once" else f" · {r['kind']} {r['spec']}"
        lines.append(f"#{r['id']} {when}{every} · {r['owner']} · {r['prompt'][:60]}")
    return "\n".join(lines)


def seed_system_timers(db: sqlite3.Connection, settings: Settings) -> None:
    """Make sure the nightly reflect timer exists exactly once (or is removed when disabled)."""
    existing = db.execute("SELECT * FROM timers WHERE owner='system' AND prompt='/reflect' AND status='active'").fetchone()
    if not settings.reflect_cron:
        if existing:
            cancel_timer(db, existing["id"], allow_system=True)
        return
    if existing and existing["spec"] == settings.reflect_cron:
        return
    if existing:  # the schedule changed in .env
        cancel_timer(db, existing["id"], allow_system=True)
    add_timer(db, settings, "cron", settings.reflect_cron, "/reflect", owner="system")


def fire_due(db: sqlite3.Connection, settings: Settings, at: datetime | None = None) -> int:
    """Turn every due timer into a background inbox row. Returns how many fired."""
    at = at or utc_now()
    due = db.execute(
        "SELECT * FROM timers WHERE status='active' AND next_fire_at<=? ORDER BY next_fire_at, id", (to_ts(at),)
    ).fetchall()
    for t in due:
        # submit() is its own transaction. If we crash before the UPDATE below, the dedup_key stops the
        # same slot from being queued twice on the next pass.
        inbox.submit(
            db, "timer", t["prompt"], conversation=t["conversation"],
            meta={"timer_id": t["id"], "kind": t["kind"]},
            dedup_key=f"timer:{t['id']}:{t['next_fire_at']}",
        )
        if t["kind"] == "once":
            nxt, status = None, "done"
        elif t["kind"] == "cron":
            nxt, status = to_ts(next_cron(t["spec"], at, settings.zone)), "active"  # from now, not from the missed slot
        else:
            nxt, status = to_ts(at + timedelta(seconds=int(t["spec"]))), "active"
        db.execute(
            "UPDATE timers SET next_fire_at=?, status=?, last_fired_at=?, fire_count=fire_count+1 WHERE id=?",
            (nxt, status, to_ts(at), t["id"]),
        )
        log.info("timer #%s fired: %s", t["id"], t["prompt"][:60])
    return len(due)


async def loop(db: sqlite3.Connection, settings: Settings) -> None:
    """Check for due timers forever. Errors are logged; the loop never dies."""
    while True:
        try:
            fire_due(db, settings)
            kv_set(db, "scheduler_last_tick", now())
        except Exception:
            log.exception("scheduler pass failed; continuing")
        await asyncio.sleep(TICK_S)
