"""Scheduler and timer tests: once/cron/interval firing, catch-up, dedup, limits and the timer tools."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from aoh import inbox, scheduler
from aoh.store import parse_ts, to_ts
from aoh.tools import CANCEL_TIMER, LIST_TIMERS, SCHEDULE, SET_TIMER, ToolContext
from tests.conftest import drain

UTC = timezone.utc


def ctx_for(db, settings, **kw):
    return ToolContext(settings=settings, db=db, **kw)


def timer(db, tid):
    return db.execute("SELECT * FROM timers WHERE id=?", (tid,)).fetchone()


def inbox_rows(db):
    return db.execute("SELECT * FROM inbox ORDER BY id").fetchall()


def make_due(db, tid, when):
    db.execute("UPDATE timers SET next_fire_at=? WHERE id=?", (to_ts(when), tid))


# --- firing -----------------------------------------------------------------------------------------

def test_once_timer_fires_one_background_row_then_is_done(db, settings):
    t = scheduler.add_timer(db, settings, "once", to_ts(datetime.now(UTC) + timedelta(minutes=5)), "stretch")
    assert scheduler.fire_due(db, settings) == 0  # not due yet
    later = datetime.now(UTC) + timedelta(minutes=6)
    assert scheduler.fire_due(db, settings, at=later) == 1
    assert scheduler.fire_due(db, settings, at=later) == 0  # done timers never fire again
    (row,) = inbox_rows(db)
    assert (row["source"], row["lane"], row["body"], row["reply_to"]) == ("timer", "background", "stretch", None)
    assert f'"timer_id": {t["id"]}' in row["meta"]
    done = timer(db, t["id"])
    assert (done["status"], done["next_fire_at"], done["fire_count"]) == ("done", None, 1)


def test_cron_timer_fires_once_after_three_hours_of_downtime(db, settings):
    t = scheduler.add_timer(db, settings, "cron", "*/5 * * * *", "drink water")
    make_due(db, t["id"], datetime.now(UTC) - timedelta(hours=3))  # the process was down for 3h: ~36 missed slots
    assert scheduler.fire_due(db, settings) == 1
    assert len(inbox_rows(db)) == 1
    after = timer(db, t["id"])
    assert after["status"] == "active" and parse_ts(after["next_fire_at"]) > datetime.now(UTC)
    assert scheduler.fire_due(db, settings) == 0


def test_interval_timer_reschedules_from_now(db, settings):
    t = scheduler.add_timer(db, settings, "interval", "90", "ping")
    at = datetime.now(UTC) + timedelta(hours=1)
    scheduler.fire_due(db, settings, at=at)
    assert parse_ts(timer(db, t["id"])["next_fire_at"]) == (at + timedelta(seconds=90)).replace(microsecond=0)


def test_dedup_key_stops_a_double_fire_after_a_crash(db, settings):
    t = scheduler.add_timer(db, settings, "cron", "*/5 * * * *", "x")
    due = datetime.now(UTC) - timedelta(minutes=1)
    make_due(db, t["id"], due)
    scheduler.fire_due(db, settings)
    make_due(db, t["id"], due)  # as if the UPDATE after the first fire never happened
    scheduler.fire_due(db, settings)
    assert len(inbox_rows(db)) == 1


def test_cancelled_timer_does_not_fire(db, settings):
    t = scheduler.add_timer(db, settings, "once", to_ts(datetime.now(UTC) + timedelta(minutes=1)), "x")
    assert "Cancelled" in scheduler.cancel_timer(db, t["id"])
    assert scheduler.fire_due(db, settings, at=datetime.now(UTC) + timedelta(hours=1)) == 0


# --- system timers -----------------------------------------------------------------------------------

def test_system_timer_is_seeded_once_and_follows_the_setting(db, settings):
    settings = replace(settings, reflect_cron="0 3 * * *")
    scheduler.seed_system_timers(db, settings)
    scheduler.seed_system_timers(db, settings)
    rows = db.execute("SELECT * FROM timers WHERE owner='system' AND status='active'").fetchall()
    assert len(rows) == 1 and rows[0]["prompt"] == "/reflect"
    scheduler.seed_system_timers(db, replace(settings, reflect_cron="0 4 * * *"))  # changed in .env
    assert [r["spec"] for r in db.execute("SELECT spec FROM timers WHERE status='active'")] == ["0 4 * * *"]
    scheduler.seed_system_timers(db, replace(settings, reflect_cron=""))  # disabled
    assert db.execute("SELECT COUNT(*) FROM timers WHERE status='active'").fetchone()[0] == 0


def test_system_timers_cannot_be_cancelled_by_the_tool(db, settings):
    scheduler.seed_system_timers(db, replace(settings, reflect_cron="0 3 * * *"))
    sid = db.execute("SELECT id FROM timers").fetchone()[0]
    assert "system timer" in scheduler.cancel_timer(db, sid)
    assert timer(db, sid)["status"] == "active"


# --- tools ----------------------------------------------------------------------------------------

async def test_set_timer_in_minutes_and_confirmation_text(db, settings):
    out = await SET_TIMER.handler({"prompt": "stretch", "in_minutes": 2}, ctx_for(db, settings))
    assert out.startswith("timer #1 at ")
    t = timer(db, 1)
    assert (t["kind"], t["owner"], t["status"]) == ("once", "agent", "active")
    assert timedelta(seconds=100) < parse_ts(t["next_fire_at"]) - datetime.now(UTC) < timedelta(seconds=125)


async def test_set_timer_at_parses_local_time_in_aoh_tz(db, settings):
    settings = replace(settings, tz="America/Los_Angeles")  # UTC-8 in winter
    year = datetime.now(UTC).year + 1
    out = await SET_TIMER.handler({"prompt": "x", "at": f"{year}-01-15 18:00"}, ctx_for(db, settings))
    assert out.startswith("timer #1") and "15 Jan 18:00" in out
    assert timer(db, 1)["next_fire_at"] == f"{year}-01-16T02:00:00Z"


@pytest.mark.parametrize(
    "args, message",
    [
        ({"prompt": "x", "at": "2001-01-01 10:00"}, "in the past"),
        ({"prompt": "x", "in_minutes": -5}, "in the past"),
        ({"prompt": "x", "at": "tomorrow"}, "must look like"),
        ({"prompt": "x"}, "either"),
        ({"prompt": "  ", "in_minutes": 1}, "empty"),
    ],
)
async def test_set_timer_rejects_bad_input(db, settings, args, message):
    out = await SET_TIMER.handler(args, ctx_for(db, settings))
    assert out.startswith("Not set") and message in out
    assert db.execute("SELECT COUNT(*) FROM timers").fetchone()[0] == 0


async def test_agent_timers_are_capped(db, settings):
    settings = replace(settings, max_agent_timers=2)
    ctx = ctx_for(db, settings)
    for _ in range(2):
        assert (await SET_TIMER.handler({"prompt": "x", "in_minutes": 5}, ctx)).startswith("timer")
    out = await SET_TIMER.handler({"prompt": "x", "in_minutes": 5}, ctx)
    assert "already 2 active timers" in out
    await CANCEL_TIMER.handler({"timer_id": 1}, ctx)
    assert (await SET_TIMER.handler({"prompt": "x", "in_minutes": 5}, ctx)).startswith("timer")  # room again


async def test_schedule_validates_cron_and_frequency(db, settings):
    ctx = ctx_for(db, settings)
    ok = await SCHEDULE.handler({"cron": "0 9 * * 1-5", "prompt": "standup"}, ctx)
    assert "first run" in ok and "0 9 * * 1-5" in ok
    for bad, why in [("every day", "not a valid"), ("0 0 9 * * *", "not a valid"), ("* * * * *", "minimum is 5"),
                     ("*/2 * * * *", "minimum is 5"), ("0,2 * * * *", "minimum is 5")]:
        out = await SCHEDULE.handler({"cron": bad, "prompt": "x"}, ctx)
        assert out.startswith("Not scheduled") and why in out, (bad, out)
    assert (await SCHEDULE.handler({"cron": "*/5 * * * *", "prompt": "x"}, ctx)).startswith("timer")
    assert db.execute("SELECT COUNT(*) FROM timers").fetchone()[0] == 2


async def test_list_and_cancel_tools(db, settings):
    ctx = ctx_for(db, settings)
    assert await LIST_TIMERS.handler({}, ctx) == "No active timers."
    await SET_TIMER.handler({"prompt": "stretch", "in_minutes": 5}, ctx)
    listing = await LIST_TIMERS.handler({}, ctx)
    assert "#1" in listing and "stretch" in listing
    assert "Cancelled timer #1" in await CANCEL_TIMER.handler({"timer_id": 1}, ctx)
    assert "already cancelled" in await CANCEL_TIMER.handler({"timer_id": 1}, ctx)
    assert "no timer #9" in await CANCEL_TIMER.handler({"timer_id": 9}, ctx)
    assert "must be a number" in await CANCEL_TIMER.handler({"timer_id": "abc"}, ctx)


# --- through the worker (scripted engine, rules mode) --------------------------------------------------

def bodies(db, kind=None):
    sql = "SELECT body FROM outbox" + (" WHERE kind=?" if kind else "") + " ORDER BY id"
    return [r[0] for r in db.execute(sql, (kind,) if kind else ())]


async def say(make_worker, db, text):
    inbox.submit(db, "console", text, reply_to="console")
    worker = make_worker()
    await drain(worker)
    return worker


async def test_remind_me_in_creates_a_timer_which_later_sends_a_reminder(make_worker, db, settings):
    worker = await say(make_worker, db, "remind me in 2 minutes to stretch")
    assert "Set timer #1" in bodies(db, "reply")[-1]
    make_due(db, 1, datetime.now(UTC) - timedelta(seconds=1))
    scheduler.fire_due(db, settings)
    await drain(worker)
    sent = db.execute("SELECT * FROM outbox WHERE kind='message'").fetchone()
    assert sent["body"] == "⏰ stretch" and sent["seen_by_chat"] == 0
    assert db.execute("SELECT status FROM inbox WHERE source='timer'").fetchone()[0] == "done"
    assert db.execute("SELECT lane FROM turns ORDER BY id DESC").fetchone()[0] == "background"


@pytest.mark.parametrize(
    "phrase, spec",
    [
        ("every 5 minutes drink water", "*/5 * * * *"),
        ("every 2 hours stand up", "0 */2 * * *"),
        ("every day at 9:30 check mail", "30 9 * * *"),
        ("every day at 6pm wind down", "0 18 * * *"),
        ("cron 15 7 * * 1-5 | standup notes", "15 7 * * 1-5"),
    ],
)
async def test_repeat_phrasings_map_to_cron(make_worker, db, phrase, spec):
    await say(make_worker, db, phrase)
    assert [r["spec"] for r in db.execute("SELECT spec FROM timers")] == [spec]


async def test_too_frequent_repeat_is_refused_in_the_reply(make_worker, db):
    await say(make_worker, db, "every 1 minutes ping me")
    assert "minimum is 5" in bodies(db, "reply")[-1]
    assert db.execute("SELECT COUNT(*) FROM timers").fetchone()[0] == 0


async def test_remind_at_a_clock_time_sets_a_future_timer(make_worker, db):
    await say(make_worker, db, "remind me at 6pm to call mom")
    t = timer(db, 1)
    assert t["prompt"] == "call mom" and parse_ts(t["next_fire_at"]) > datetime.now(UTC)
    assert parse_ts(t["next_fire_at"]) - datetime.now(UTC) <= timedelta(hours=24, minutes=1)


async def test_list_and_cancel_timers_by_phrase_and_slash_command(make_worker, db):
    await say(make_worker, db, "remind me in 10 minutes to stretch")
    await say(make_worker, db, "list my timers")
    assert "#1" in bodies(db, "reply")[-1] and "stretch" in bodies(db, "reply")[-1]
    await say(make_worker, db, "/timers")
    assert "stretch" in bodies(db, "reply")[-1]
    await say(make_worker, db, "/cancel 1")
    assert "Cancelled timer #1" in bodies(db, "reply")[-1]
    await say(make_worker, db, "/cancel nope")
    assert "Usage" in bodies(db, "reply")[-1]
    await say(make_worker, db, "cancel timer 1")
    assert "already cancelled" in bodies(db, "reply")[-1]
