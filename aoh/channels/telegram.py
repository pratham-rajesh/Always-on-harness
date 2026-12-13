"""Telegram channel: long-poll in, sendMessage out. Plain Bot API calls over httpx, no bot library.

Inbound: poll_loop() long-polls getUpdates, saves the offset before processing (a restart never
replays updates), ignores every chat except TELEGRAM_ALLOWED_CHAT_ID (and logs its id, which is how
you find yours), reacts with 👀 and submits the text to the inbox. Outbound: send() is what the
outbox dispatcher calls; long text is split into chunks. typing_loop() shows "typing…" while a
Telegram-bound chat turn is running, found by looking at the inbox table, not by talking to the worker.
Approve/Deny buttons arrive with the permission phase.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3

import httpx

from .. import inbox
from ..config import Settings
from ..store import kv_get, kv_set

log = logging.getLogger("aoh.telegram")

API = "https://api.telegram.org"
CHUNK = 4000  # Telegram's limit is 4096 characters per message
POLL_TIMEOUT_S = 30
TYPING_EVERY_S = 4.0


def chunk_text(text: str, size: int = CHUNK) -> list[str]:
    """Split text into pieces of at most `size` characters, preferring to cut at a newline or space."""
    text = text.strip() or "(empty message)"
    parts: list[str] = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = text.rfind(" ", 0, size)
        if cut < size // 2:
            cut = size
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    parts.append(text)
    return parts


class TelegramChannel:
    def __init__(self, settings: Settings, db: sqlite3.Connection, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.db = db
        # Long-poll requests wait up to POLL_TIMEOUT_S, so the client timeout has to be longer.
        self.client = client or httpx.AsyncClient(timeout=POLL_TIMEOUT_S + 15)
        self.base = f"{API}/bot{settings.telegram_token}"

    async def call(self, method: str, **params) -> dict | list | bool:
        """Call one Bot API method and return its `result`. Raises if Telegram says no."""
        resp = await self.client.post(f"{self.base}/{method}", json=params)
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code != 200 or not data.get("ok"):
            # Never include the URL: it contains the bot token.
            raise RuntimeError(f"telegram {method} failed: HTTP {resp.status_code} {data.get('description', '')}".strip())
        return data["result"]

    # --- out ----------------------------------------------------------------

    async def send(self, row: sqlite3.Row) -> str | None:
        """Deliver one outbox row. Returns the id of the last message sent."""
        chat_id = self.settings.telegram_chat_id
        if not chat_id:
            raise RuntimeError("TELEGRAM_ALLOWED_CHAT_ID is not set, so there is nowhere to send to")
        last = None
        for piece in chunk_text(row["body"]):
            sent = await self.call("sendMessage", chat_id=chat_id, text=piece)
            last = str(sent["message_id"])
        return last

    # --- in -----------------------------------------------------------------

    async def handle_update(self, update: dict) -> None:
        """Turn one Telegram update into an inbox row (or ignore it)."""
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        chat_id = str(message["chat"]["id"])
        if chat_id != self.settings.telegram_chat_id:
            log.warning("ignoring a message from chat %s (set TELEGRAM_ALLOWED_CHAT_ID=%s to allow it)", chat_id, chat_id)
            return
        text = (message.get("text") or message.get("caption") or "").strip()
        if not text or "edited_message" in update:
            return
        inbox.submit(
            self.db, "telegram", text, reply_to="telegram",
            meta={"telegram_message_id": message["message_id"]},
            dedup_key=f"telegram:{update['update_id']}",
        )
        try:  # 👀 is a cheap "got it"; failing to show it must never lose the message
            await self.call(
                "setMessageReaction", chat_id=chat_id, message_id=message["message_id"],
                reaction=[{"type": "emoji", "emoji": "👀"}],
            )
        except Exception as exc:
            log.debug("reaction failed: %s", exc)

    async def poll_once(self, timeout: int = POLL_TIMEOUT_S) -> int:
        """One getUpdates round. Returns the number of updates handled."""
        offset = int(kv_get(self.db, "telegram_offset", "0") or 0)
        updates = await self.call("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "edited_message"])
        for update in updates:
            # Save the offset first: if handling crashes, we skip one update instead of looping on it forever.
            kv_set(self.db, "telegram_offset", str(update["update_id"] + 1))
            try:
                await self.handle_update(update)
            except Exception:
                log.exception("could not handle telegram update %s", update.get("update_id"))
        return len(updates)

    async def poll_loop(self) -> None:
        """Poll forever. A network error waits a little (growing up to 30s) and tries again."""
        delay = 1.0
        while True:
            try:
                await self.poll_once()
                delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("telegram poll failed (%s); retrying in %.0fs", exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    # --- typing indicator ---------------------------------------------------

    def chat_turn_running(self) -> bool:
        return self.db.execute(
            "SELECT 1 FROM inbox WHERE status='claimed' AND lane='chat' AND reply_to='telegram' LIMIT 1"
        ).fetchone() is not None

    async def typing_loop(self) -> None:
        """Show "typing…" every few seconds while a Telegram-bound chat turn is running."""
        while True:
            try:
                if self.settings.telegram_chat_id and self.chat_turn_running():
                    await self.call("sendChatAction", chat_id=self.settings.telegram_chat_id, action="typing")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("typing indicator failed: %s", exc)
            await asyncio.sleep(TYPING_EVERY_S)
