"""Approvals: a risky tool call waits here until the person presses Approve or Deny.

open_request() writes an `approvals` row and posts an approval card to the outbox; wait() blocks
the tool call until the row is decided. Decisions come from a Telegram button, the dashboard,
`/approve N` typed in a channel, or `aohctl approve N`, and all land in resolve(): one atomic
UPDATE, so only the first decision counts. A timeout, a cancelled turn and a restart all count as deny.

Decisions never go through the inbox. The worker is blocked inside the very turn that is
waiting for the answer, so a "/approve 3" queued in the inbox could never be read. Channels call
handle_text() (or resolve() directly) before they would submit anything to the inbox.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from datetime import timedelta
from typing import Literal

from . import outbox
from .config import Settings
from .store import now, parse_ts, to_ts

log = logging.getLogger("aoh.approvals")

Outcome = Literal["approved", "denied", "expired"]
POLL_S = 2.0  # how often a waiter re-reads the row, so a decision made by another process (aohctl) is seen
GRACE_S = 10  # expire_stale() leaves a row alone this long past expires_at, so the waiter can finish first
_events: dict[int, asyncio.Event] = {}  # approval id -> woken by resolve() in this process

_COMMAND = re.compile(r"^\s*/(approve|deny)(?:@\w+)?(?:\s+#?(\d+))?\s*$", re.IGNORECASE)


def summarize(tool: str, tool_input: dict) -> str:
    """What the person is being asked, in plain words. It follows "May I ..." on the card."""
    if tool == "Bash":
        text = f"run a command:\n`{str(tool_input.get('command', ''))[:800]}`"
        if tool_input.get("description"):
            text += f"\n({str(tool_input['description'])[:200]})"
        return text
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = tool_input.get("file_path") or tool_input.get("notebook_path") or "?"
        body = tool_input.get("content") or tool_input.get("new_string") or ""
        verb = "write to" if tool == "Write" else "edit"
        return f"{verb} {path}:\n{str(body)[:300]}"
    if tool == "WebFetch":
        return f"fetch a web page:\n{tool_input.get('url', '?')}"
    return f"use {tool}:\n{json.dumps(tool_input, default=str, ensure_ascii=False)[:800]}"


def open_request(
    db: sqlite3.Connection, settings: Settings, *, turn_id: int | None, tool: str, tool_input: dict,
    rule: str | None, channel: str,
) -> int:
    """Create the approval and post its card. Returns the approval id. Synchronous, so nothing is missed."""
    expires = to_ts(parse_ts(now()) + timedelta(seconds=settings.approval_timeout_s))
    summary = summarize(tool, tool_input)
    approval_id = db.execute(
        "INSERT INTO approvals(turn_id, tool, input_json, summary, rule, channel, status, created_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (turn_id, tool, json.dumps(tool_input, default=str)[:4000], summary, rule, channel, now(), expires),
    ).lastrowid
    _events[approval_id] = asyncio.Event()
    # Approval cards are urgent and kind='approval', so quiet hours never hold them.
    outbox.post(db, channel, f"🔐 May I {summary}?", "approval", urgent=True, turn_id=turn_id, approval_id=approval_id)
    return approval_id


def status_of(db: sqlite3.Connection, approval_id: int) -> str | None:
    row = db.execute("SELECT status FROM approvals WHERE id=?", (approval_id,)).fetchone()
    return row["status"] if row else None


async def wait(db: sqlite3.Connection, settings: Settings, approval_id: int, poll_s: float = POLL_S) -> Outcome:
    """Block until the approval is decided or the timeout passes. Never leaves the row pending."""
    event = _events.setdefault(approval_id, asyncio.Event())
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + settings.approval_timeout_s  # the row's expires_at only has whole seconds
        while (status := status_of(db, approval_id)) == "pending":
            left = deadline - loop.time()
            if left <= 0:
                db.execute(
                    "UPDATE approvals SET status='expired', decided_via='timeout', decided_at=? "
                    "WHERE id=? AND status='pending'", (now(), approval_id),
                )
                status = status_of(db, approval_id)  # a decision may have landed a moment earlier
                break
            try:
                await asyncio.wait_for(event.wait(), min(poll_s, left))
            except asyncio.TimeoutError:
                pass
            event.clear()  # woken or not, look at the row again; never spin on a set event
        return status if status in ("approved", "denied") else "expired"  # type: ignore[return-value]
    finally:
        _events.pop(approval_id, None)
        # A cancelled turn (the turn timeout, a shutdown) must not leave a card that can still be tapped.
        db.execute(
            "UPDATE approvals SET status='expired', decided_via='cancelled', decided_at=? WHERE id=? AND status='pending'",
            (now(), approval_id),
        )


async def request(
    db: sqlite3.Connection, settings: Settings, *, turn_id: int | None, tool: str, tool_input: dict,
    rule: str | None, channel: str, poll_s: float = POLL_S,
) -> Outcome:
    """open_request() then wait(): ask the person and return approved, denied or expired."""
    approval_id = open_request(db, settings, turn_id=turn_id, tool=tool, tool_input=tool_input, rule=rule, channel=channel)
    return await wait(db, settings, approval_id, poll_s)


def resolve(db: sqlite3.Connection, approval_id: int, decision: str, via: str) -> str | None:
    """Record a decision ("approve" or "deny"). Returns the new status, or None if it was not pending.

    The UPDATE only touches a pending row, so a double tap, or Approve racing the timeout, counts once.
    """
    status = {"approve": "approved", "deny": "denied"}[decision]
    changed = db.execute(
        "UPDATE approvals SET status=?, decided_via=?, decided_at=? WHERE id=? AND status='pending'",
        (status, via, now(), approval_id),
    ).rowcount
    if event := _events.get(approval_id):
        event.set()
    return status if changed else None


def expire_stale(db: sqlite3.Connection) -> int:
    """Expire pending approvals whose time is up and that nobody is waiting on. Returns how many."""
    cutoff = to_ts(parse_ts(now()) - timedelta(seconds=GRACE_S))
    return db.execute(
        "UPDATE approvals SET status='expired', decided_via='timeout', decided_at=? "
        "WHERE status='pending' AND expires_at<?", (now(), cutoff),
    ).rowcount


# --- typed commands: /approve N and /deny N -----------------------------------------------------


def parse_command(text: str) -> tuple[str, int | None] | None:
    """("approve" | "deny", id or None) if `text` is /approve or /deny, else None."""
    m = _COMMAND.match(text)
    return (m[1].lower(), int(m[2]) if m[2] else None) if m else None


def command_reply(db: sqlite3.Connection, decision: str, approval_id: int | None, via: str) -> str:
    """Carry out /approve or /deny and word the answer. Without a number, it means the only pending one."""
    if approval_id is None:
        pending = [r["id"] for r in db.execute("SELECT id FROM approvals WHERE status='pending' ORDER BY id")]
        if not pending:
            return "Nothing is waiting for approval."
        if len(pending) > 1:
            return f"Several approvals are waiting ({', '.join(f'#{i}' for i in pending)}). Say /{decision} N."
        approval_id = pending[0]
    status = resolve(db, approval_id, decision, via)
    row = db.execute("SELECT status, summary FROM approvals WHERE id=?", (approval_id,)).fetchone()
    if row is None:
        return f"There is no approval #{approval_id}."
    if status is None:
        return f"Approval #{approval_id} was already {row['status']}."
    icon = "✅ Approved" if status == "approved" else "❌ Denied"
    what = " ".join(row["summary"].split())[:120]  # the whole request on one line, not just "run a command:"
    return f"{icon} #{approval_id}: {what}"


def handle_text(db: sqlite3.Connection, text: str, via: str, channel: str) -> bool:
    """For channels: if `text` is /approve or /deny, resolve it now and reply on `channel`; True if it was.

    Call this before inbox.submit(). It is what keeps decisions out of the inbox.
    """
    parsed = parse_command(text)
    if parsed is None:
        return False
    outbox.post(db, channel, command_reply(db, parsed[0], parsed[1], via), "reply")
    return True
