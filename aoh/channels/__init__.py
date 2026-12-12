"""Channels: adapters that turn outside messages into inbox rows and outbox rows into messages.

A channel that can deliver has `async send(row) -> external_id | None`, where `row` is an outbox
row. The dispatcher (outbox.py) looks channels up by name in a registry dict, so a channel can
be added without touching the core. Inbound work is channel-specific (a poll loop, an HTTP route,
a stdin reader) and simply calls inbox.submit().
"""

from __future__ import annotations

import sqlite3
from typing import Protocol


class Channel(Protocol):
    async def send(self, row: sqlite3.Row) -> str | None: ...
