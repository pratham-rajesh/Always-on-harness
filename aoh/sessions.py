"""Sessions: when to resume the engine's chat session, what a fresh one needs, and what the chat missed.

The chat lane keeps one engine session per conversation. Resuming it is cheap while the engine's
prompt cache is warm, so we resume if the last turn was recent and the session is not too long;
otherwise we start fresh and paste in the last few exchanges. Background turns never use this.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Sequence

from .config import Settings
from .store import now, parse_ts, to_ts

EXCHANGES = 3  # how many recent person/agent exchanges a fresh session gets
EXCHANGE_CHARS = 600
NOTICE_CHARS = 200


def pick_session(
    db: sqlite3.Connection, settings: Settings, conversation: str, engine: str, at: datetime | None = None
) -> str | None:
    """The session id to resume, or None to start fresh.

    Resume only when the stored session belongs to this engine, was used within
    AOH_SESSION_IDLE_MINUTES, and has run fewer than AOH_SESSION_MAX_TURNS turns.
    """
    row = db.execute("SELECT * FROM sessions WHERE conversation=?", (conversation,)).fetchone()
    if row is None or row["engine"] != engine:
        return None
    idle = (at or datetime.now(timezone.utc)) - parse_ts(row["last_used_at"])
    if idle >= timedelta(minutes=settings.session_idle_minutes) or row["turns"] >= settings.session_max_turns:
        return None
    return row["session_id"]


def save_session(db: sqlite3.Connection, conversation: str, engine: str, session_id: str | None, resumed: bool) -> None:
    """Remember the session after a successful chat turn. A fresh session starts its turn count at 1."""
    if not session_id:
        return
    db.execute(
        "INSERT INTO sessions(conversation, engine, session_id, turns, last_used_at) VALUES (?, ?, ?, 1, ?) "
        "ON CONFLICT(conversation) DO UPDATE SET engine=excluded.engine, session_id=excluded.session_id, "
        "turns=CASE WHEN ? THEN sessions.turns + 1 ELSE 1 END, last_used_at=excluded.last_used_at",
        (conversation, engine, session_id, now(), int(resumed)),
    )


def forget(db: sqlite3.Connection, conversation: str) -> None:
    db.execute("DELETE FROM sessions WHERE conversation=?", (conversation,))


def recent_exchanges(db: sqlite3.Connection, conversation: str, exclude_inbox_ids: Sequence[int] = ()) -> str:
    """The last few things said in this conversation, oldest first, as text. Empty if there are none."""
    marks = ",".join("?" * len(exclude_inbox_ids))
    rows = db.execute(
        "SELECT role, body FROM messages WHERE conversation=? AND role IN ('user','agent') "
        + (f"AND (inbox_id IS NULL OR inbox_id NOT IN ({marks})) " if exclude_inbox_ids else "")
        + "ORDER BY id DESC LIMIT ?",
        (conversation, *exclude_inbox_ids, EXCHANGES * 2),
    ).fetchall()
    lines = []
    for r in reversed(rows):
        who = "Person" if r["role"] == "user" else "You"
        text = r["body"] if len(r["body"]) <= EXCHANGE_CHARS else r["body"][:EXCHANGE_CHARS] + "…"
        lines.append(f"{who}: {text}")
    return "\n".join(lines)


def unseen_notices(db: sqlite3.Connection, settings: Settings) -> list[dict]:
    """Messages background jobs sent the person that no chat turn has been told about yet."""
    rows = db.execute(
        "SELECT o.id, o.body, o.created_at, i.meta FROM outbox o "
        "LEFT JOIN inbox i ON i.turn_id = o.turn_id AND o.turn_id IS NOT NULL "
        "WHERE o.seen_by_chat=0 AND o.status='sent' ORDER BY o.id"
    ).fetchall()
    notices = []
    for r in rows:
        timer_id = json.loads(r["meta"] or "{}").get("timer_id") if r["meta"] else None
        local = parse_ts(r["created_at"]).astimezone(settings.zone)
        body = r["body"] if len(r["body"]) <= NOTICE_CHARS else r["body"][:NOTICE_CHARS] + "…"
        notices.append(
            {"id": r["id"], "line": f'- {local:%H:%M} "{body}"' + (f" (timer #{timer_id})" if timer_id else "")}
        )
    return notices


def mark_seen(db: sqlite3.Connection, outbox_ids: Sequence[int]) -> None:
    if outbox_ids:
        db.execute(f"UPDATE outbox SET seen_by_chat=1 WHERE id IN ({','.join('?' * len(outbox_ids))})", tuple(outbox_ids))
