"""Console channel: reads stdin lines into the inbox and prints outbox rows addressed to it.

`send` is always registered, so replies to `aohctl say` print in the terminal that runs the
harness. `read_loop` (enabled with `aoh run --console`) turns typed lines into inbox rows
(source=console). Stdin is read on a daemon thread, so Ctrl+C is never stuck waiting for a line.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import threading

from .. import approvals, inbox


class ConsoleChannel:
    async def send(self, row: sqlite3.Row) -> str | None:
        label = {"approval": "approval needed", "alert": "alert"}.get(row["kind"], "agent")
        body = row["body"]
        if row["kind"] == "approval":
            n = row["approval_id"]
            body += f"\n(answer with /approve {n} or /deny {n}, or `aohctl approve {n}` from another terminal)"
        print(f"\n[{label}] {body}\n", flush=True)
        return None


async def read_loop(db: sqlite3.Connection) -> None:
    """Submit each line typed on stdin as a chat message. Ends at end-of-input."""
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[str | None] = asyncio.Queue()

    def reader() -> None:
        for line in sys.stdin:
            loop.call_soon_threadsafe(lines.put_nowait, line)
        loop.call_soon_threadsafe(lines.put_nowait, None)

    threading.Thread(target=reader, daemon=True, name="aoh-console-stdin").start()
    print("console ready: type a message and press Enter (Ctrl+C to stop)", flush=True)
    while (line := await lines.get()) is not None:
        text = line.strip()
        if text and not approvals.handle_text(db, text, "console", "console"):  # approvals skip the inbox
            inbox.submit(db, "console", text, reply_to="console")
