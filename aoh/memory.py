"""Memory: markdown files the agent edits, plus a searchable transcript (SQLite FTS5).

Also builds the per-turn prompt: the wake reason, the clock and the new message(s). Memory
files, recall, unseen notices and the nightly reflect join it in phase 7. The static persona
lives in the system prompt, so this user message is the only part that changes between turns.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Sequence

from .config import Settings

SEVERAL_HEADER = "The person sent several messages; answer them together:"  # the scripted engine parses this
BACKGROUND_PAYLOAD_LIMIT = 4096


def local_clock(settings: Settings, at: datetime | None = None) -> str:
    """e.g. 'Thu 11 Dec 2026 22:15 PST', in AOH_TZ."""
    return (at or datetime.now(settings.zone)).astimezone(settings.zone).strftime("%a %d %b %Y %H:%M %Z")


def build_turn_prompt(
    db: sqlite3.Connection, settings: Settings, batch: Sequence[sqlite3.Row], lane: str, session_fresh: bool = True
) -> str:
    """Build the user message for one turn from the claimed inbox row(s)."""
    head = batch[0]
    clock = local_clock(settings)
    if lane == "chat":
        if len(batch) == 1:
            new = head["body"]
        else:
            new = SEVERAL_HEADER + "\n" + "\n".join(f"- {r['body']}" for r in batch)
        return (
            f"[Wake] source={head['source']} · lane=chat · local time {clock}\n"
            f"[New message(s)]\n{new}"
        )

    meta = json.loads(head["meta"] or "{}")
    if head["source"] == "timer":
        wake = f"A timer you set fired (timer #{meta.get('timer_id', '?')}, {meta.get('kind', 'once')})."
    elif head["source"] == "webhook":
        wake = f"A webhook arrived ('{meta.get('webhook', '?')}')."
    else:
        wake = f"A {head['source']} job woke you."
    return (
        f"[Wake] {wake} Nobody is waiting on your final message; it is not delivered.\n"
        f"If the person should hear something, call send_message. If there is nothing worth saying, stay quiet.\n"
        f"[Local time] {clock}\n"
        f"Task: {head['body'][:BACKGROUND_PAYLOAD_LIMIT]}"
    )
