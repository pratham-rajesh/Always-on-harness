"""The inbox: everything that can wake the agent becomes a row here.

Channels, webhooks and the scheduler call submit(); the worker claims rows atomically (chat rows
in batches, background rows one at a time) and finish() records the outcome. recover() runs at
startup and puts rows left mid-flight by a crash back in the queue, so nothing is lost.
Functions take an open connection first; none of them awaits, so each runs as one short transaction.
"""

from __future__ import annotations

import json
import sqlite3

from .store import kv_set, now, tx

CHAT_SOURCES = {"telegram", "web", "console", "cli"}


def default_lane(source: str) -> str:
    """People talk in the chat lane; timers, webhooks and system jobs run in the background lane."""
    return "chat" if source in CHAT_SOURCES else "background"


def is_command(body: str) -> bool:
    """Slash commands are answered by the harness itself, with no model turn."""
    return body.lstrip().startswith("/")


def submit(
    db: sqlite3.Connection,
    source: str,
    body: str,
    *,
    lane: str | None = None,
    reply_to: str | None = None,
    conversation: str = "main",
    meta: dict | None = None,
    dedup_key: str | None = None,
) -> int | None:
    """Queue one wake-up. Returns the new row id, or None if `dedup_key` was already used."""
    lane = lane or default_lane(source)
    with tx(db):
        row = db.execute(
            "INSERT INTO inbox(source, lane, conversation, reply_to, body, meta, dedup_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(dedup_key) DO NOTHING RETURNING id",
            (source, lane, conversation, reply_to, body, json.dumps(meta or {}), dedup_key, now()),
        ).fetchone()
        if row is None:
            return None
        if lane == "chat" and not is_command(body):
            # What the person said goes in the transcript right away, so recall can find it.
            db.execute(
                "INSERT INTO messages(conversation, role, channel, body, inbox_id, created_at) "
                "VALUES (?, 'user', ?, ?, ?, ?)",
                (conversation, reply_to or source, body, row["id"], now()),
            )
            kv_set(db, "last_chat_channel", reply_to or source)
        return row["id"]


def _claim(db: sqlite3.Connection, ids: list[int]) -> list[sqlite3.Row]:
    """Mark rows claimed and return them as they now are. Call inside a transaction."""
    marks = ",".join("?" * len(ids))
    db.execute(f"UPDATE inbox SET status='claimed', claimed_at=? WHERE id IN ({marks})", (now(), *ids))
    return db.execute(f"SELECT * FROM inbox WHERE id IN ({marks}) ORDER BY id", ids).fetchall()


def claim_chat_batch(db: sqlite3.Connection, conversation: str = "main") -> list[sqlite3.Row]:
    """Claim the oldest queued chat row plus every later one in the same conversation.

    Several quick messages are answered with one turn. A slash command at the head is claimed
    alone; one further down ends the batch (it stays queued for the next round).
    """
    with tx(db):
        rows = db.execute(
            "SELECT * FROM inbox WHERE status='queued' AND lane='chat' AND conversation=? ORDER BY id",
            (conversation,),
        ).fetchall()
        if not rows:
            return []
        batch: list[sqlite3.Row] = []
        for row in rows:
            if is_command(row["body"]):
                if not batch:
                    batch.append(row)
                break
            batch.append(row)
        return _claim(db, [r["id"] for r in batch])


def claim_command(db: sqlite3.Connection, conversation: str = "main") -> list[sqlite3.Row]:
    """Claim the oldest queued slash command, wherever it sits. Used while paused, so /resume still works."""
    with tx(db):
        row = db.execute(
            "SELECT id FROM inbox WHERE status='queued' AND lane='chat' AND conversation=? "
            "AND ltrim(body) LIKE '/%' ORDER BY id LIMIT 1",
            (conversation,),
        ).fetchone()
        return _claim(db, [row["id"]]) if row else []


def claim_background(db: sqlite3.Connection, limit: int = 1) -> list[sqlite3.Row]:
    """Claim the oldest queued background rows (timers, webhooks, system jobs)."""
    with tx(db):
        ids = [
            r["id"]
            for r in db.execute(
                "SELECT id FROM inbox WHERE status='queued' AND lane='background' ORDER BY id LIMIT ?", (limit,)
            )
        ]
        return _claim(db, ids) if ids else []


def finish(
    db: sqlite3.Connection, ids: list[int], status: str, turn_id: int | None = None, error: str | None = None
) -> None:
    """Record the outcome (done | failed | skipped) for claimed rows."""
    marks = ",".join("?" * len(ids))
    db.execute(
        f"UPDATE inbox SET status=?, turn_id=?, error=?, finished_at=? WHERE id IN ({marks})",
        (status, turn_id, error, now(), *ids),
    )


def recover(db: sqlite3.Connection) -> dict[str, int]:
    """Undo what a crash left behind. Called once at startup, before the worker starts.

    * claimed inbox rows go back to queued, so they get answered after the restart;
    * turns still marked running are closed as errors (their process is gone);
    * pending approvals expire, because the coroutine waiting for them died with the old process.
    """
    with tx(db):
        requeued = db.execute("UPDATE inbox SET status='queued', claimed_at=NULL WHERE status='claimed'").rowcount
        interrupted = db.execute(
            "UPDATE turns SET status='error', error='interrupted by a restart', ended_at=? WHERE status='running'",
            (now(),),
        ).rowcount
        expired = db.execute(
            "UPDATE approvals SET status='expired', decided_via='startup', decided_at=? WHERE status='pending'",
            (now(),),
        ).rowcount
    return {"requeued": requeued, "interrupted_turns": interrupted, "expired_approvals": expired}
