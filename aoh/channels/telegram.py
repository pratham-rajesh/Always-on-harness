"""Telegram channel: long-poll in, sendMessage out. Plain Bot API calls over httpx, no bot library.

Inbound: poll_loop() long-polls getUpdates, saves the offset before processing (a restart never
replays updates), ignores every chat except TELEGRAM_ALLOWED_CHAT_ID (and logs its id, which is how
you find yours), reacts with 👀 and submits the text to the inbox. Outbound: send() is what the
outbox dispatcher calls; long text is split into chunks. typing_loop() shows "typing…" while a
Telegram-bound chat turn is running, found by looking at the inbox table, not by talking to the worker.
Approvals: an approval card is sent with Approve / Deny buttons; a tap (a callback query) or a typed
/approve N goes straight to approvals.resolve, never through the inbox, because the worker is blocked
waiting for that very answer. card_loop() then edits each card to show the outcome (also on expiry).
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3

import httpx

from .. import approvals, inbox
from ..config import Settings
from ..store import kv_get, kv_set

log = logging.getLogger("aoh.telegram")

API = "https://api.telegram.org"
CHUNK = 4000  # Telegram's limit is 4096 characters per message
POLL_TIMEOUT_S = 30
TYPING_EVERY_S = 4.0
CARD_EVERY_S = 1.5
_BUTTON = re.compile(r"ap:(\d+):(approve|deny)")
_OUTCOME = {"approved": "✅ Approved", "denied": "❌ Denied", "expired": "⌛ Expired"}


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
        if row["kind"] == "approval":
            buttons = [[
                {"text": "✅ Approve", "callback_data": f"ap:{row['approval_id']}:approve"},
                {"text": "❌ Deny", "callback_data": f"ap:{row['approval_id']}:deny"},
            ]]
            sent = await self.call(
                "sendMessage", chat_id=chat_id, text=row["body"][:CHUNK], reply_markup={"inline_keyboard": buttons}
            )
            return str(sent["message_id"])
        last = None
        for piece in chunk_text(row["body"]):
            sent = await self.call("sendMessage", chat_id=chat_id, text=piece)
            last = str(sent["message_id"])
        return last

    # --- in -----------------------------------------------------------------

    async def handle_update(self, update: dict) -> None:
        """Turn one Telegram update into an inbox row, an approval decision, or nothing (ignored)."""
        if "callback_query" in update:
            await self.handle_button(update["callback_query"])
            return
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
        if approvals.handle_text(self.db, text, "telegram", "telegram"):
            return  # /approve N and /deny N never touch the inbox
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

    async def handle_button(self, query: dict) -> None:
        """An Approve / Deny tap. Only the allowed chat counts; the answer goes to approvals.resolve."""
        chat_id = str(((query.get("message") or {}).get("chat") or {}).get("id", ""))
        if chat_id != self.settings.telegram_chat_id:
            log.warning("ignoring a button press from chat %s", chat_id)
            return
        m = _BUTTON.fullmatch(query.get("data") or "")
        if m is None:
            answer = "That button is not recognised."
        else:
            approval_id, decision = int(m[1]), m[2]
            status = approvals.resolve(self.db, approval_id, decision, "telegram")
            current = status or approvals.status_of(self.db, approval_id)
            answer = _OUTCOME[status] if status else f"Already {current}" if current else "That request no longer exists."
        try:
            await self.call("answerCallbackQuery", callback_query_id=query["id"], text=answer)
        except Exception as exc:  # cosmetic: the decision is already recorded
            log.debug("could not answer the button press: %s", exc)
        await self.sync_cards()

    async def sync_cards(self) -> None:
        """Edit every decided or expired approval card: show the outcome and remove the buttons."""
        cards = self.db.execute(
            "SELECT o.id, o.external_id, o.body, a.status FROM outbox o JOIN approvals a ON a.id=o.approval_id "
            "WHERE o.channel='telegram' AND o.kind='approval' AND o.status='sent' AND o.external_id IS NOT NULL "
            "AND a.status!='pending' AND NOT EXISTS (SELECT 1 FROM kv WHERE key='tg_card:' || o.id)"
        ).fetchall()
        for card in cards:
            try:
                await self.call(
                    "editMessageText", chat_id=self.settings.telegram_chat_id, message_id=int(card["external_id"]),
                    text=f"{card['body']}\n\n{_OUTCOME[card['status']]}"[:CHUNK], reply_markup={"inline_keyboard": []},
                )
            except RuntimeError as exc:  # Telegram refused (message too old, already edited): retrying will not help
                log.warning("could not update approval card %s: %s", card["id"], exc)
            except httpx.HTTPError:  # network trouble: try again on the next pass
                continue
            kv_set(self.db, f"tg_card:{card['id']}", "done")

    async def card_loop(self) -> None:
        """Keep approval cards in step with their outcome (a timeout has no button press to trigger it)."""
        while True:
            try:
                await self.sync_cards()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("card sync failed: %s", exc)
            await asyncio.sleep(CARD_EVERY_S)

    async def poll_once(self, timeout: int = POLL_TIMEOUT_S) -> int:
        """One getUpdates round. Returns the number of updates handled."""
        offset = int(kv_get(self.db, "telegram_offset", "0") or 0)
        updates = await self.call(
            "getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "edited_message", "callback_query"]
        )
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
