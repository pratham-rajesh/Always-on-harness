"""Harness tool tests: send_message routing, background flags, quiet hours and the end-to-end path."""

from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from aoh import inbox, outbox
from aoh.tools import SEND_MESSAGE, ToolContext, all_tools
from tests.conftest import drain


def ctx_for(db, settings, **kw):
    return ToolContext(settings=settings, db=db, turn_id=None, **kw)


def outbox_rows(db):
    return db.execute("SELECT * FROM outbox ORDER BY id").fetchall()


async def test_chat_send_message_goes_to_the_reply_channel(db, settings):
    out = await SEND_MESSAGE.handler({"text": "one sec"}, ctx_for(db, settings, reply_to="telegram"))
    (row,) = outbox_rows(db)
    assert out == "sent"
    assert (row["channel"], row["kind"], row["body"], row["seen_by_chat"], row["status"]) == (
        "telegram", "message", "one sec", 1, "pending")
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0  # the final reply is what gets recorded


async def test_background_send_message_is_unseen_and_recorded_in_the_transcript(db, settings):
    settings = replace(settings, primary_channel="web")
    await SEND_MESSAGE.handler({"text": "time to stretch"}, ctx_for(db, settings, lane="background", source="timer"))
    (row,) = outbox_rows(db)
    assert (row["channel"], row["seen_by_chat"]) == ("web", 0)  # no reply_to, so the primary channel
    msg = db.execute("SELECT role, channel, body FROM messages").fetchone()
    assert tuple(msg) == ("background", "web", "time to stretch")


async def test_empty_text_sends_nothing(db, settings):
    out = await SEND_MESSAGE.handler({"text": "   "}, ctx_for(db, settings))
    assert "empty" in out and outbox_rows(db) == []


@pytest.fixture
def quiet(monkeypatch):
    end = datetime(2026, 12, 12, 7, 0, tzinfo=ZoneInfo("UTC"))
    monkeypatch.setattr(outbox, "quiet_until", lambda *a, **k: end)


async def test_background_message_is_held_in_quiet_hours_unless_urgent(db, settings, quiet):
    ctx = ctx_for(db, settings, lane="background", source="timer")
    assert await SEND_MESSAGE.handler({"text": "zzz"}, ctx) == "queued for 07:00 (quiet hours)"
    assert await SEND_MESSAGE.handler({"text": "fire!", "urgent": True}, ctx) == "sent"
    assert [r["status"] for r in outbox_rows(db)] == ["held", "pending"]


async def test_chat_message_is_never_held(db, settings, quiet):
    assert await SEND_MESSAGE.handler({"text": "hi"}, ctx_for(db, settings, lane="chat")) == "sent"


def test_send_message_is_a_registered_harness_tool():
    assert [t.name for t in all_tools()] == ["send_message", "set_timer", "schedule", "list_timers", "cancel_timer", "remember", "recall"]
    assert SEND_MESSAGE.input_schema["required"] == ["text"]


async def test_tool_exposed_on_the_aoh_mcp_server_under_its_mcp_name(tmp_path, monkeypatch):
    sdk = pytest.importorskip("claude_agent_sdk")
    from aoh.engines import claude_sdk as adapter
    from tests.test_engines import make_request

    captured, real = {}, sdk.create_sdk_mcp_server

    def spy(name, version="1.0.0", tools=None):
        captured.update(name=name, tools=tools)
        return real(name=name, version=version, tools=tools)

    monkeypatch.setattr(sdk, "create_sdk_mcp_server", spy)
    adapter.build_mcp_server(make_request(tmp_path, tools=all_tools()))
    assert captured["name"] == "aoh"  # the CLI shows it as mcp__aoh__send_message
    assert [t.name for t in captured["tools"]] == [t.name for t in all_tools()]


async def test_heads_up_message_is_queued_before_the_final_reply(make_worker, db):
    inbox.submit(db, "console", "tell me later hello", reply_to="console")
    worker = make_worker()
    await drain(worker)
    rows = outbox_rows(db)
    assert [r["kind"] for r in rows] == ["message", "reply"]  # lower id = delivered first
    assert rows[0]["body"] == "hello" and "send_message" in rows[1]["body"]
    call = db.execute("SELECT tool, decision, rule FROM tool_calls").fetchone()
    assert tuple(call) == ("mcp__aoh__send_message", "allow", "invariant:harness-tools")


async def test_heads_up_has_a_second_phrasing(make_worker, db):
    inbox.submit(db, "console", "In a moment, say the tea is ready", reply_to="console")
    await drain(make_worker())
    assert outbox_rows(db)[0]["body"] == "the tea is ready"
