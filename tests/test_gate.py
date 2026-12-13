"""Gate tests: the policy decision becomes a GateResult and an audit row; "ask" waits for the person."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from aoh import approvals
from aoh.gate import make_gate
from aoh.policy import load_policy


def build(db, settings, **kw):
    kw.setdefault("turn_id", None)
    kw.setdefault("lane", "chat")
    return make_gate(settings, db, load_policy(settings), **kw)


def audit(db):
    return [(r["tool"], r["decision"], r["rule"], r["approval_id"]) for r in db.execute("SELECT * FROM tool_calls ORDER BY id")]


async def test_allow_is_silent_and_audited_with_its_rule(db, settings):
    result = await build(db, settings)("Bash", {"command": "ls"})
    assert result.allow is True
    assert audit(db) == [("Bash", "allow", "read-only-shell", None)]
    assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0


async def test_deny_names_the_rule_and_tells_the_model_not_to_work_around_it(db, settings):
    result = await build(db, settings)("Bash", {"command": "sudo whoami"})
    assert result.allow is False
    assert "'no-sudo'" in result.reason and "Do not try to achieve the same thing another way" in result.reason
    assert audit(db) == [("Bash", "deny", "no-sudo", None)]


async def test_the_invariant_denial_is_audited_with_its_own_rule_id(db, settings):
    result = await build(db, settings)("Write", {"file_path": "../escape.txt", "content": "x"})
    assert result.allow is False
    assert audit(db)[0][1:3] == ("deny", "invariant:write-outside-workspace")


async def decide_when_asked(db, decision):
    for _ in range(200):
        pending = db.execute("SELECT id FROM approvals WHERE status='pending'").fetchone()
        if pending:
            approvals.resolve(db, pending["id"], decision, "cli")
            return pending["id"]
        await asyncio.sleep(0.01)
    raise AssertionError("no approval was requested")


async def test_ask_waits_and_approve_lets_the_call_through(db, settings):
    gate = build(db, settings)
    task = asyncio.create_task(gate("Bash", {"command": "git push origin main"}))
    await decide_when_asked(db, "approve")
    assert (await task).allow is True
    assert audit(db) == [("Bash", "approved", "publish-needs-me", 1)]


async def test_ask_denied_by_the_person(db, settings):
    gate = build(db, settings)
    task = asyncio.create_task(gate("Bash", {"command": "git push origin main"}))
    await decide_when_asked(db, "deny")
    result = await task
    assert result.allow is False and "The person denied this" in result.reason and "another way" in result.reason
    assert audit(db)[0][1] == "denied"


async def test_ask_with_no_answer_expires_and_is_refused(db, settings):
    gate = build(db, replace(settings, approval_timeout_s=0.2))
    result = await gate("WebFetch", {"url": "https://example.com"})
    assert result.allow is False and "timed out" in result.reason
    assert audit(db) == [("WebFetch", "expired", "web-fetch", 1)]


async def test_a_cancelled_turn_settles_its_audit_row(db, settings):
    gate = build(db, settings)
    task = asyncio.create_task(gate("Bash", {"command": "git push"}))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert audit(db)[0][1] == "expired"
    assert db.execute("SELECT status FROM approvals").fetchone()[0] == "expired"


async def test_a_chat_turn_asks_on_the_channel_the_person_is_using(db, settings):
    s = replace(settings, primary_channel="telegram")
    task = asyncio.create_task(build(db, s, reply_to="web")("Bash", {"command": "git push"}))
    await decide_when_asked(db, "deny")
    await task
    assert db.execute("SELECT channel FROM outbox WHERE kind='approval'").fetchone()[0] == "web"


async def test_a_background_turn_asks_on_the_primary_channel(db, settings):
    s = replace(settings, primary_channel="telegram")
    task = asyncio.create_task(build(db, s, lane="background", reply_to="web")("Bash", {"command": "git push"}))
    await decide_when_asked(db, "deny")
    await task
    assert db.execute("SELECT channel FROM outbox WHERE kind='approval'").fetchone()[0] == "telegram"


def quiet_policy(settings, monkeypatch, quiet):
    monkeypatch.setattr(
        "aoh.gate.outbox.quiet_until", lambda *a, **k: datetime(2100, 1, 1, tzinfo=timezone.utc) if quiet else None
    )
    path = settings.policy_path
    path.write_text(path.read_text(encoding="utf-8").replace("background_ask: wait", "background_ask: deny"), encoding="utf-8")


async def test_background_ask_deny_does_not_page_during_quiet_hours(db, settings, monkeypatch):
    quiet_policy(settings, monkeypatch, quiet=True)
    result = await build(db, settings, lane="background")("Bash", {"command": "git push"})
    assert result.allow is False and "not paging during quiet hours" in result.reason
    assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert audit(db)[0][1] == "denied"


async def test_background_ask_deny_still_pages_outside_quiet_hours_and_in_chat(db, settings, monkeypatch):
    quiet_policy(settings, monkeypatch, quiet=False)
    task = asyncio.create_task(build(db, settings, lane="background")("Bash", {"command": "git push"}))
    await decide_when_asked(db, "approve")
    assert (await task).allow is True
    quiet_policy(settings, monkeypatch, quiet=True)  # chat turns are never refused for quiet hours
    task = asyncio.create_task(build(db, settings, lane="chat")("Bash", {"command": "git push"}))
    await decide_when_asked(db, "approve")
    assert (await task).allow is True


async def test_with_nobody_to_ask_an_ask_is_a_refusal(db, settings):
    result = await build(db, settings, can_ask=False)("Bash", {"command": "git push"})
    assert result.allow is False and "nobody to ask" in result.reason
    assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
    assert audit(db)[0][1] == "denied"
