"""Telegram channel tests against a fake Bot API (httpx.MockTransport): no network, no bot."""

import json
from dataclasses import replace

import httpx
import pytest

from aoh import approvals, outbox
from aoh.channels.telegram import TelegramChannel, chunk_text
from aoh.store import kv_get

CHAT = "4242"


class FakeTelegram:
    """Records every call and answers like the Bot API. `updates` is what getUpdates returns once."""

    def __init__(self):
        self.calls, self.updates, self.fail = [], [], False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        params = json.loads(request.content)
        self.calls.append((method, params))
        if self.fail:
            return httpx.Response(502, json={"ok": False, "description": "bad gateway"})
        if method == "getUpdates":
            out, self.updates = self.updates, []
            return httpx.Response(200, json={"ok": True, "result": out})
        if method == "sendMessage":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 100 + len(self.calls)}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def of(self, method):
        return [p for m, p in self.calls if m == method]


@pytest.fixture
def fake():
    return FakeTelegram()


@pytest.fixture
def channel(settings, db, fake):
    s = replace(settings, telegram_token="123:SECRET", telegram_chat_id=CHAT)
    return TelegramChannel(s, db, httpx.AsyncClient(transport=httpx.MockTransport(fake)))


def update(update_id, text, chat=CHAT, message_id=7):
    return {"update_id": update_id, "message": {"message_id": message_id, "chat": {"id": int(chat)}, "text": text}}


def inbox_rows(db):
    return db.execute("SELECT * FROM inbox ORDER BY id").fetchall()


def test_chunk_text_splits_long_text_without_losing_it():
    text = ("word " * 1500).strip()
    parts = chunk_text(text, 4000)
    assert len(parts) == 2 and all(len(p) <= 4000 for p in parts)
    assert " ".join(parts).split() == text.split()
    assert chunk_text("short") == ["short"]


async def test_message_from_allowed_chat_becomes_inbox_row_with_eyes_reaction(channel, fake, db):
    fake.updates = [update(10, "hello there")]
    assert await channel.poll_once(timeout=0) == 1
    (row,) = inbox_rows(db)
    assert (row["source"], row["reply_to"], row["body"], row["lane"]) == ("telegram", "telegram", "hello there", "chat")
    assert json.loads(row["meta"])["telegram_message_id"] == 7
    assert fake.of("setMessageReaction")[0]["reaction"] == [{"type": "emoji", "emoji": "👀"}]


async def test_message_from_another_chat_is_ignored(channel, fake, db):
    fake.updates = [update(10, "let me in", chat="999")]
    await channel.poll_once(timeout=0)
    assert inbox_rows(db) == [] and fake.of("setMessageReaction") == []


async def test_offset_is_saved_so_a_restart_does_not_replay(channel, fake, db):
    fake.updates = [update(10, "a"), update(11, "b", message_id=8)]
    await channel.poll_once(timeout=0)
    assert kv_get(db, "telegram_offset") == "12"
    await channel.poll_once(timeout=0)
    assert fake.of("getUpdates")[-1]["offset"] == 12


async def test_a_replayed_update_is_not_submitted_twice(channel, fake, db):
    fake.updates = [update(10, "a")]
    await channel.poll_once(timeout=0)
    fake.updates = [update(10, "a")]
    await channel.poll_once(timeout=0)
    assert len(inbox_rows(db)) == 1


async def test_failed_reaction_does_not_lose_the_message(channel, db, fake):
    fake.fail = True
    await channel.handle_update(update(10, "still arrives"))
    assert [r["body"] for r in inbox_rows(db)] == ["still arrives"]


async def test_slash_commands_go_to_the_inbox_as_commands(channel, fake, db):
    fake.updates = [update(10, "/status")]
    await channel.poll_once(timeout=0)
    assert inbox_rows(db)[0]["body"] == "/status"


async def test_send_chunks_long_replies_and_returns_last_message_id(channel, fake, db):
    row_id = outbox.post(db, "telegram", "line\n" * 1500)
    await outbox.dispatch_once(db, {"telegram": channel})
    sent = fake.of("sendMessage")
    assert len(sent) == 2 and all(p["chat_id"] == CHAT and len(p["text"]) <= 4000 for p in sent)
    row = db.execute("SELECT * FROM outbox WHERE id=?", (row_id,)).fetchone()
    assert row["status"] == "sent" and row["external_id"]


async def test_network_failure_retries_and_error_hides_the_token(channel, fake, db):
    row_id = outbox.post(db, "telegram", "hi")
    fake.fail = True
    await outbox.dispatch_once(db, {"telegram": channel})
    row = db.execute("SELECT * FROM outbox WHERE id=?", (row_id,)).fetchone()
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert "bad gateway" in row["last_error"] and "SECRET" not in row["last_error"]
    fake.fail = False
    await outbox.dispatch_once(db, {"telegram": channel}, at="2100-01-01T00:00:00Z")
    assert db.execute("SELECT status FROM outbox WHERE id=?", (row_id,)).fetchone()[0] == "sent"


async def test_send_without_chat_id_fails_clearly(settings, db, fake):
    ch = TelegramChannel(replace(settings, telegram_token="1:x", telegram_chat_id=None),
                         db, httpx.AsyncClient(transport=httpx.MockTransport(fake)))
    row_id = outbox.post(db, "telegram", "hi")
    await outbox.dispatch_once(db, {"telegram": ch})
    assert "TELEGRAM_ALLOWED_CHAT_ID" in db.execute("SELECT last_error FROM outbox WHERE id=?", (row_id,)).fetchone()[0]


async def test_typing_only_while_a_telegram_chat_turn_is_claimed(channel, db):
    assert not channel.chat_turn_running()
    row_id = (await _submit(channel, db))
    db.execute("UPDATE inbox SET status='claimed' WHERE id=?", (row_id,))
    assert channel.chat_turn_running()
    db.execute("UPDATE inbox SET status='done' WHERE id=?", (row_id,))
    assert not channel.chat_turn_running()


async def _submit(channel, db):
    await channel.handle_update(update(1, "hi"))
    return inbox_rows(db)[0]["id"]


# --- approval cards and buttons -----------------------------------------------------------------------


def make_card(db, settings, command="git push origin main"):
    """An approval request plus its card in the outbox, as the gate creates them."""
    return approvals.open_request(
        db, settings, turn_id=None, tool="Bash", tool_input={"command": command}, rule="publish-needs-me", channel="telegram"
    )


def tap(update_id, data, chat=CHAT, message_id=101):
    return {"update_id": update_id, "callback_query": {
        "id": f"cb{update_id}", "data": data, "message": {"message_id": message_id, "chat": {"id": int(chat)}}}}


async def test_an_approval_card_is_sent_with_approve_and_deny_buttons(channel, fake, db, settings):
    approval_id = make_card(db, settings)
    await outbox.dispatch_once(db, {"telegram": channel})
    (sent,) = fake.of("sendMessage")
    assert sent["text"].startswith("🔐 May I run a command:")
    (buttons,) = sent["reply_markup"]["inline_keyboard"]
    assert [b["callback_data"] for b in buttons] == [f"ap:{approval_id}:approve", f"ap:{approval_id}:deny"]


async def test_tapping_approve_decides_answers_the_tap_and_updates_the_card(channel, fake, db, settings):
    approval_id = make_card(db, settings)
    await outbox.dispatch_once(db, {"telegram": channel})
    card_id = int(db.execute("SELECT external_id FROM outbox").fetchone()[0])
    fake.updates = [tap(20, f"ap:{approval_id}:approve", message_id=card_id)]
    await channel.poll_once(timeout=0)
    assert approvals.status_of(db, approval_id) == "approved"
    assert fake.of("answerCallbackQuery")[0]["text"] == "✅ Approved"
    edit = fake.of("editMessageText")[0]
    assert edit["message_id"] == card_id and edit["text"].endswith("✅ Approved") and edit["reply_markup"] == {"inline_keyboard": []}
    assert db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 0  # a tap never touches the inbox


async def test_a_second_tap_is_told_it_is_already_decided(channel, fake, db, settings):
    approval_id = make_card(db, settings)
    await channel.handle_update(tap(20, f"ap:{approval_id}:deny"))
    await channel.handle_update(tap(21, f"ap:{approval_id}:approve"))
    assert approvals.status_of(db, approval_id) == "denied"
    assert fake.of("answerCallbackQuery")[1]["text"] == "Already denied"


async def test_a_tap_from_another_chat_is_ignored(channel, fake, db, settings):
    approval_id = make_card(db, settings)
    await channel.handle_update(tap(20, f"ap:{approval_id}:approve", chat="999"))
    assert approvals.status_of(db, approval_id) == "pending" and fake.of("answerCallbackQuery") == []


async def test_an_unknown_button_does_nothing(channel, fake, db, settings):
    await channel.handle_update(tap(20, "something-else"))
    assert fake.of("answerCallbackQuery")[0]["text"] == "That button is not recognised."


async def test_an_expired_card_loses_its_buttons_once(channel, fake, db, settings):
    approval_id = make_card(db, settings)
    await outbox.dispatch_once(db, {"telegram": channel})
    await channel.sync_cards()
    assert fake.of("editMessageText") == []  # still pending: leave the buttons
    db.execute("UPDATE approvals SET status='expired' WHERE id=?", (approval_id,))
    await channel.sync_cards()
    await channel.sync_cards()
    (edit,) = fake.of("editMessageText")  # edited exactly once
    assert edit["text"].endswith("⌛ Expired")


async def test_typed_approve_is_resolved_out_of_band_and_never_queued(channel, fake, db, settings):
    approval_id = make_card(db, settings)
    fake.updates = [update(30, f"/approve {approval_id}")]
    await channel.poll_once(timeout=0)
    assert approvals.status_of(db, approval_id) == "approved"
    assert db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 0
    reply = db.execute("SELECT channel, body FROM outbox WHERE kind='reply'").fetchone()
    assert reply["channel"] == "telegram" and reply["body"].startswith("✅ Approved #1")
