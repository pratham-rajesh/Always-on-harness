"""Worker tests: replies, batching, failures, timeouts, the daily cap, commands and the kill switch."""

import asyncio

from aoh import inbox, store
from aoh.engines.base import TurnResult
from aoh.engines.scripted import Call, Say, ScriptedEngine
from tests.conftest import drain


class BoomEngine:
    name = "boom"

    async def run(self, req):
        raise RuntimeError("kaboom")


class SlowEngine:
    name = "slow"

    async def run(self, req):
        await asyncio.sleep(5)


class ErrorResultEngine:
    name = "errres"

    async def run(self, req):
        return TurnResult(text="", session_id=None, is_error=True, error="rate limited")


def say(db, text, **kw):
    return inbox.submit(db, "console", text, reply_to="console", **kw)


def outbox_bodies(db, channel="console"):
    return [r["body"] for r in db.execute("SELECT body FROM outbox WHERE channel=? ORDER BY id", (channel,))]


def one(db, sql, *args):
    return db.execute(sql, args).fetchone()


async def test_a_chat_message_gets_exactly_one_reply_and_an_ok_turn(db, make_worker):
    row = say(db, "hello")
    await drain(make_worker())
    replies = outbox_bodies(db)
    assert len(replies) == 1 and 'You said: "hello"' in replies[0]
    turn = one(db, "SELECT * FROM turns")
    assert (turn["status"], turn["lane"], turn["engine"]) == ("ok", "chat", "scripted")
    done = one(db, "SELECT * FROM inbox WHERE id=?", row)
    assert (done["status"], done["turn_id"]) == ("done", turn["id"])
    roles = [r["role"] for r in db.execute("SELECT role FROM messages ORDER BY id")]
    assert roles == ["user", "agent"]  # both sides land in the transcript


async def test_quick_messages_are_batched_into_one_turn_and_one_reply(db, make_worker):
    for text in ("one", "two", "three"):
        say(db, text)
    await drain(make_worker())
    assert db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1
    (reply,) = outbox_bodies(db)
    assert all(f'You said: "{t}"' in reply for t in ("one", "two", "three"))
    assert {r["status"] for r in db.execute("SELECT status FROM inbox")} == {"done"}


async def test_engine_exception_is_recorded_and_the_loop_survives(db, make_worker):
    row = say(db, "boom please")
    worker = make_worker(BoomEngine())
    await drain(worker)
    assert one(db, "SELECT status, error FROM turns")["status"] == "error"
    failed = one(db, "SELECT status, error FROM inbox WHERE id=?", row)
    assert failed["status"] == "failed" and "kaboom" in failed["error"]
    assert "went wrong" in outbox_bodies(db)[0]
    worker.engine = ScriptedEngine()  # the same worker keeps going
    say(db, "still there?")
    await drain(worker)
    assert 'You said: "still there?"' in outbox_bodies(db)[-1]


async def test_engine_reported_error_is_treated_like_a_failure(db, make_worker):
    say(db, "x")
    await drain(make_worker(ErrorResultEngine()))
    assert one(db, "SELECT status FROM turns")["status"] == "error"
    assert "rate limited" in outbox_bodies(db)[0]


async def test_a_slow_turn_times_out(db, make_worker):
    row = say(db, "think hard")
    await drain(make_worker(SlowEngine(), turn_timeout_s=0.05))
    assert one(db, "SELECT status FROM turns")["status"] == "timeout"
    assert one(db, "SELECT status FROM inbox WHERE id=?", row)["status"] == "failed"
    assert outbox_bodies(db) == ["That took too long and I stopped it."]


async def test_daily_cap_skips_the_turn_and_says_so(db, make_worker):
    worker = make_worker(max_turns_per_day=2)
    for text in ("a", "b", "c"):
        say(db, text)
        await drain(worker)
    assert db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 2
    assert "Daily turn limit reached (2)" in outbox_bodies(db)[-1]
    last = one(db, "SELECT status FROM inbox ORDER BY id DESC")
    assert last["status"] == "skipped"


async def test_slash_commands_run_without_a_model_turn_or_cap_use(db, make_worker):
    say(db, "/status")
    await drain(make_worker(max_turns_per_day=1))
    assert db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 0
    assert "engine: scripted" in outbox_bodies(db)[0] and "0/1 turns" in outbox_bodies(db)[0]


async def test_unknown_command_points_to_help(db, make_worker):
    say(db, "/bogus")
    await drain(make_worker())
    assert "Unknown command /bogus" in outbox_bodies(db)[0]


async def test_pause_stops_turns_but_commands_still_work_and_resume_restarts(db, make_worker):
    worker = make_worker()
    say(db, "/pause")
    await drain(worker)
    say(db, "hello while paused")
    for _ in range(3):
        await worker.step()
        await worker.wait_idle()
    assert one(db, "SELECT status FROM inbox WHERE body='hello while paused'")["status"] == "queued"
    assert db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 0
    say(db, "/status")  # commands are still answered while paused
    say(db, "/resume")
    for _ in range(4):
        await worker.step()
        await worker.wait_idle()
    assert any("PAUSED" in b for b in outbox_bodies(db))
    await drain(worker)
    assert 'You said: "hello while paused"' in outbox_bodies(db)[-1]


async def test_background_turn_runs_silently(db, make_worker):
    inbox.submit(db, "timer", "water the plants", meta={"timer_id": 3, "kind": "once"})
    await drain(make_worker())
    turn = one(db, "SELECT * FROM turns")
    assert turn["lane"] == "background" and turn["status"] == "ok"
    assert "A timer you set fired (timer #3, once)" in turn["prompt"]
    assert outbox_bodies(db) == []  # nobody is waiting on a background turn's final message


async def test_failed_background_turn_raises_an_alert(db, make_worker):
    inbox.submit(db, "timer", "do the thing")
    await drain(make_worker(BoomEngine(), primary_channel="console"))
    alert = one(db, "SELECT kind, body FROM outbox")
    assert alert["kind"] == "alert" and "kaboom" in alert["body"]


async def test_gate_allows_harness_tools_denies_others_and_audits_both(db, make_worker):
    from aoh.tools import ToolSpec

    async def ping(args, ctx):
        return "pong"

    engine = ScriptedEngine([Call("ping"), Call("Bash", {"command": "ls"}), Say("done")])
    worker = make_worker(engine)
    import aoh.worker as worker_module

    original = worker_module.all_tools
    worker_module.all_tools = lambda: [ToolSpec("ping", "x", {"type": "object"}, ping)]
    try:
        say(db, "go")
        await drain(worker)
    finally:
        worker_module.all_tools = original
    calls = [(r["tool"], r["decision"], r["rule"]) for r in db.execute("SELECT * FROM tool_calls ORDER BY id")]
    assert calls == [("mcp__aoh__ping", "allow", "invariant:harness-tools"), ("Bash", "deny", "default-deny")]
    assert one(db, "SELECT tool_calls FROM turns")["tool_calls"] == 2


async def test_rows_claimed_before_a_crash_are_answered_after_recovery(db, make_worker):
    say(db, "answer me after the crash")
    inbox.claim_chat_batch(db)  # claimed, then the process "dies"
    worker = make_worker()
    await asyncio.wait_for(_loop_briefly(worker), 5)
    assert 'You said: "answer me after the crash"' in outbox_bodies(db)[0]


async def _loop_briefly(worker):
    task = asyncio.create_task(worker.loop())
    try:
        while not worker.db.execute("SELECT 1 FROM outbox").fetchone():
            await asyncio.sleep(0.05)
    finally:
        task.cancel()
