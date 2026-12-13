"""Memory, sessions and reflect tests: files and caps, FTS recall, resume vs fresh, unseen notices."""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from aoh import inbox, memory, outbox, sessions
from aoh.engines.base import TurnResult
from aoh.engines.scripted import ScriptedEngine
from aoh.store import kv_get, parse_ts, to_ts
from aoh.tools import RECALL, REMEMBER, ToolContext
from tests.conftest import drain

UTC = timezone.utc


def ctx_for(db, settings, **kw):
    return ToolContext(settings=settings, db=db, **kw)


def replies(db):
    return [r[0] for r in db.execute("SELECT body FROM outbox WHERE kind='reply' ORDER BY id")]


async def say(make_worker, db, text, worker=None):
    inbox.submit(db, "console", text, reply_to="console")
    worker = worker or make_worker()
    await drain(worker)
    return worker


# --- files and caps -----------------------------------------------------------------------------------

def test_remember_without_topic_appends_to_core(settings):
    assert memory.remember(settings, "I'm vegetarian") == "Saved to core.md."
    memory.remember(settings, "I live in Oakland")
    assert memory.read_text(memory.core_path(settings)).splitlines()[-2:] == ["- I'm vegetarian", "- I live in Oakland"]


def test_remember_with_topic_writes_a_note_and_one_index_line(settings):
    memory.remember(settings, "demo is Friday", "School")
    memory.remember(settings, "bring the laptop", "school")
    note = memory.read_text(memory.notes_dir(settings) / "school.md")
    assert note.splitlines() == ["# School", "- demo is Friday", "- bring the laptop"]
    assert memory.read_text(memory.index_path(settings)).count("notes/school.md:") == 1


def test_remember_warns_when_core_goes_over_its_cap(settings):
    memory.remember(settings, "x" * (memory.CORE_CAP + 10))
    out = memory.remember(settings, "one more")
    assert "cap" in out.lower() or f"/{memory.CORE_CAP}" in out
    assert memory.oversize(settings) and "core.md" in memory.oversize(settings)[0]


def test_remember_rejects_empty_text(settings):
    assert "empty" in memory.remember(settings, "   ")


def test_dedupe_keeps_the_first_of_each_bullet_and_everything_else():
    text = "# Core\n- Likes tea\n\nnotes\n- likes   TEA\n- Other\n"
    new, removed = memory.dedupe_bullets(text)
    assert removed == 1 and new == "# Core\n- Likes tea\n\nnotes\n- Other\n"


def test_split_overflow_moves_the_oldest_bullets_and_keeps_headings():
    core = "# Core memory\n" + "".join(f"- bullet {i} " + "x" * 40 + "\n" for i in range(10))
    new, moved = memory.split_overflow(core, 300)
    assert len(new) <= 300 and new.startswith("# Core memory") and moved[0].startswith("- bullet 0")
    assert len(moved) + new.count("- bullet") == 10


# --- recall -------------------------------------------------------------------------------------------

def add_message(db, role, body, inbox_id=None, stamp="2026-12-10T18:00:00Z"):
    db.execute(
        "INSERT INTO messages(conversation, role, channel, body, inbox_id, created_at) VALUES ('main', ?, 'console', ?, ?, ?)",
        (role, body, inbox_id, stamp),
    )


async def test_recall_finds_transcript_messages_with_a_date_and_topic_notes(db, settings):
    add_message(db, "user", "remember that I'm vegetarian")
    add_message(db, "user", "what is the weather")
    memory.remember(settings, "vegetarian dinner on Friday", "meals")
    out = await RECALL.handler({"query": "vegetarian"}, ctx_for(db, settings))
    assert "10 Dec 18:00 user: remember that I'm [vegetarian]" in out
    assert "notes/meals.md: vegetarian dinner on Friday" in out
    assert "weather" not in out


async def test_recall_ignores_punctuation_and_reports_no_matches(db, settings):
    add_message(db, "user", "my dog is called Biscuit")
    assert "Biscuit" in await RECALL.handler({"query": 'dog "Biscuit"; --'}, ctx_for(db, settings))
    assert "No matches" in await RECALL.handler({"query": "zebra"}, ctx_for(db, settings))
    assert "give a few words" in await RECALL.handler({"query": "!!!"}, ctx_for(db, settings))


async def test_recall_skips_the_message_being_answered_right_now(db, settings):
    inbox.submit(db, "console", "search vegetarian", reply_to="console")
    add_message(db, "user", "I'm vegetarian")
    db.execute("UPDATE inbox SET status='claimed'")
    out = await RECALL.handler({"query": "vegetarian"}, ctx_for(db, settings))
    assert "search" not in out and "I'm [vegetarian]" in out


async def test_recall_falls_back_to_like_without_fts(db, settings, monkeypatch):
    monkeypatch.setattr(memory, "has_fts", lambda db: False)
    add_message(db, "user", "my dog is called Biscuit")
    assert "Biscuit" in await RECALL.handler({"query": "biscuit dog"}, ctx_for(db, settings))


async def test_remember_and_recall_tools_round_trip(db, settings):
    await REMEMBER.handler({"text": "demo is Friday", "topic": "school"}, ctx_for(db, settings))
    assert "demo is Friday" in await RECALL.handler({"query": "demo"}, ctx_for(db, settings))


# --- sessions: resume vs fresh (time is controlled by passing `at`) --------------------------------------

def stored(db, minutes_ago=0, turns=1, engine="scripted"):
    last = to_ts(datetime.now(UTC) - timedelta(minutes=minutes_ago))
    db.execute("DELETE FROM sessions")
    db.execute("INSERT INTO sessions VALUES ('main', ?, 'scripted-abc', ?, ?)", (engine, turns, last))


def test_resume_inside_the_idle_window_and_fresh_outside_it(db, settings):
    stored(db, minutes_ago=10)
    assert sessions.pick_session(db, settings, "main", "scripted") == "scripted-abc"
    stored(db, minutes_ago=settings.session_idle_minutes + 1)
    assert sessions.pick_session(db, settings, "main", "scripted") is None


def test_session_is_fresh_after_max_turns_or_for_another_engine_or_none_stored(db, settings):
    assert sessions.pick_session(db, settings, "main", "scripted") is None
    stored(db, turns=settings.session_max_turns)
    assert sessions.pick_session(db, settings, "main", "scripted") is None
    stored(db, engine="claude_sdk")
    assert sessions.pick_session(db, settings, "main", "scripted") is None


def test_save_session_counts_turns_only_while_resuming(db):
    sessions.save_session(db, "main", "scripted", "s1", resumed=False)
    sessions.save_session(db, "main", "scripted", "s1", resumed=True)
    assert db.execute("SELECT turns FROM sessions").fetchone()[0] == 2
    sessions.save_session(db, "main", "scripted", "s2", resumed=False)
    assert tuple(db.execute("SELECT session_id, turns FROM sessions").fetchone()) == ("s2", 1)


async def test_worker_resumes_then_goes_fresh_after_new_or_idle(make_worker, db):
    worker = await say(make_worker, db, "hello")
    first = db.execute("SELECT session_id, resumed FROM turns").fetchone()
    await say(make_worker, db, "again", worker)
    second = db.execute("SELECT session_id, resumed FROM turns ORDER BY id DESC").fetchone()
    assert (second["session_id"], second["resumed"]) == (first["session_id"], 1) and first["resumed"] == 0
    assert db.execute("SELECT turns FROM sessions").fetchone()[0] == 2
    await say(make_worker, db, "/new", worker)
    await say(make_worker, db, "/status", worker)
    assert "fresh session" in replies(db)[-1]
    await say(make_worker, db, "third", worker)
    third = db.execute("SELECT session_id, resumed FROM turns ORDER BY id DESC").fetchone()
    assert third["resumed"] == 0 and third["session_id"] != first["session_id"]
    db.execute("UPDATE sessions SET last_used_at='2000-01-01T00:00:00Z'")  # long idle
    await say(make_worker, db, "fourth", worker)
    assert db.execute("SELECT resumed FROM turns ORDER BY id DESC").fetchone()[0] == 0


class PromptSpy:
    name = "scripted"

    def __init__(self):
        self.prompts, self.sessions = [], []

    async def run(self, req):
        self.prompts.append(req.prompt)
        self.sessions.append(req.session_id)
        return TurnResult(text=f"reply {len(self.prompts)}", session_id=req.session_id or "sess-1")


async def test_fresh_session_prompt_has_memory_and_recent_exchanges_but_resumed_does_not(make_worker, db, settings):
    memory.remember(settings, "I'm vegetarian")
    spy = PromptSpy()
    worker = make_worker(spy)
    await say(make_worker, db, "first question", worker)
    await say(make_worker, db, "second question", worker)
    fresh, resumed = spy.prompts
    assert "[Memory: core.md]\n# Core memory\n- I'm vegetarian" in fresh
    assert "[Earlier in this conversation" not in fresh  # nothing earlier yet, and the new message is excluded
    assert spy.sessions == [None, "sess-1"]
    assert "[Earlier in this conversation" not in resumed  # a resumed session already has its history
    await say(make_worker, db, "/new", worker)
    await say(make_worker, db, "third", worker)
    again = spy.prompts[-1]
    assert "Person: first question\nYou: reply 1\nPerson: second question\nYou: reply 2" in again
    assert "Person: third" not in again.split("[New message(s)]")[0]


def test_recent_exchanges_keeps_only_the_last_three_and_truncates(db):
    for i in range(5):
        add_message(db, "user", f"q{i}")
        add_message(db, "agent", f"a{i}" + "z" * 700)
    lines = sessions.recent_exchanges(db, "main").splitlines()
    assert len(lines) == 6 and lines[0] == "Person: q2"
    assert lines[1].endswith("…") and len(lines[1]) < 620


# --- unseen notices ---------------------------------------------------------------------------------------

def background_message(db, text, status="sent", turn_id=None):
    row = outbox.post(db, "console", text, "message", seen_by_chat=False, turn_id=turn_id)
    db.execute("UPDATE outbox SET status=? WHERE id=?", (status, row))
    return row


async def test_unseen_notices_show_once_then_are_marked_seen(make_worker, db):
    background_message(db, "⏰ call mom")
    background_message(db, "held for morning", status="held")  # not delivered yet, so the person has not seen it
    spy = PromptSpy()
    worker = await say(make_worker, db, "hi", make_worker(spy))
    assert '[Since your last chat turn, background jobs sent the person:]' in spy.prompts[0]
    assert '"⏰ call mom"' in spy.prompts[0] and "held for morning" not in spy.prompts[0]
    await say(make_worker, db, "hi again", worker)
    assert "[Since your last chat turn" not in spy.prompts[1]
    assert db.execute("SELECT seen_by_chat FROM outbox WHERE status='held'").fetchone()[0] == 0


async def test_a_notice_names_the_timer_that_sent_it(db, settings):
    turn = db.execute("INSERT INTO turns(started_at) VALUES ('2026-12-10T18:00:00Z')").lastrowid
    inbox.submit(db, "timer", "x", meta={"timer_id": 12})
    db.execute("UPDATE inbox SET turn_id=?, status='done'", (turn,))
    background_message(db, "Time to call mom", turn_id=turn)
    (notice,) = sessions.unseen_notices(db, settings)
    assert notice["line"].endswith('"Time to call mom" (timer #12)')


# --- reflect -------------------------------------------------------------------------------------------------

async def test_reflect_dedupes_a_duplicate_bullet_and_reports(make_worker, db, settings):
    memory.remember(settings, "I'm vegetarian")
    memory.remember(settings, "I'm  Vegetarian")
    memory.remember(settings, "likes tea")
    await say(make_worker, db, "/reflect")
    assert memory.read_text(memory.core_path(settings)).count("egetarian") == 1
    assert "removed 1 duplicate" in replies(db)[-1]
    assert kv_get(db, "last_reflect_at")
    turn = db.execute("SELECT lane, status FROM turns").fetchone()
    assert tuple(turn) == ("background", "ok")
    assert db.execute("SELECT COUNT(*) FROM tool_calls WHERE tool='Write' AND decision='allow'").fetchone()[0] == 1


async def test_reflect_archives_old_bullets_when_core_is_over_its_cap(make_worker, db, settings):
    for i in range(60):
        memory.remember(settings, f"fact number {i} " + "x" * 50)
    assert memory.oversize(settings)
    await say(make_worker, db, "/reflect")
    assert not memory.oversize(settings)
    archive = memory.read_text(memory.notes_dir(settings) / "archive.md")
    assert "- fact number 0 " in archive and "fact number 59" not in archive  # the oldest moved out
    assert "notes/archive.md:" in memory.read_text(memory.index_path(settings))
    assert "moved" in replies(db)[-1] and "to notes/archive.md" in replies(db)[-1]


async def test_reflect_with_nothing_to_do_says_so(make_worker, db):
    await say(make_worker, db, "/reflect")
    assert "nothing to change" in replies(db)[-1]


async def test_nightly_reflect_timer_posts_a_notice_that_quiet_hours_can_hold(make_worker, db, settings):
    inbox.submit(db, "timer", "/reflect", meta={"timer_id": 1})
    await drain(make_worker(primary_channel="console", quiet_hours="00:00-23:59"))
    (row,) = db.execute("SELECT * FROM outbox").fetchall()
    assert row["kind"] == "notice" and row["status"] == "held" and "Memory tidy-up" in row["body"]
    assert db.execute("SELECT status FROM inbox").fetchone()[0] == "done"


async def test_reflect_prompt_includes_only_messages_since_the_last_reflect(db, settings):
    add_message(db, "user", "old news", stamp="2026-12-01T10:00:00Z")
    add_message(db, "user", "fresh news", stamp="2026-12-10T10:00:00Z")
    add_message(db, "agent", "agent words", stamp="2026-12-10T10:00:00Z")
    prompt = memory.build_reflect_prompt(db, settings, "2026-12-05T00:00:00Z")
    assert "fresh news" in prompt and "old news" not in prompt and "agent words" not in prompt
    assert prompt.startswith(memory.REFLECT_MARKER)


class OversizeEngine:
    """Does nothing on the first reflect turn; records the follow-up so we can check it."""

    name = "fake"

    def __init__(self):
        self.prompts, self.sessions = [], []

    async def run(self, req):
        self.prompts.append(req.prompt)
        self.sessions.append(req.session_id)
        return TurnResult(text=f"turn {len(self.prompts)}", session_id="sess-9")


async def test_size_check_resumes_the_session_once_with_a_cleanup_request(make_worker, db, settings):
    memory.remember(settings, "x" * (memory.CORE_CAP + 100))
    engine = OversizeEngine()
    await say(make_worker, db, "/reflect", make_worker(engine))
    assert len(engine.prompts) == 2 and engine.sessions == [None, "sess-9"]
    assert engine.prompts[1].startswith("[System check] core.md is ") and "cap 2500" in engine.prompts[1]
    assert "Still over the cap" in replies(db)[-1]  # the fake engine never fixed it, and the person is told
    assert db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 2


async def test_reflect_is_refused_while_paused_and_failed_reflect_keeps_last_reflect_at_unset(make_worker, db):
    from aoh.store import kv_set

    kv_set(db, "paused", "1")
    inbox.submit(db, "console", "/reflect", reply_to="console")
    worker = make_worker()
    await worker.step(); await worker.wait_idle()
    assert "paused" in replies(db)[-1] and db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 0
    kv_set(db, "paused", "0")

    class Boom:
        name = "boom"

        async def run(self, req):
            raise RuntimeError("kaboom")

    await say(make_worker, db, "/reflect", make_worker(Boom()))
    assert kv_get(db, "last_reflect_at") is None
    assert db.execute("SELECT status FROM inbox ORDER BY id DESC").fetchone()[0] == "failed"
    assert db.execute("SELECT kind FROM outbox ORDER BY id DESC").fetchone()[0] == "alert"


# --- scripted phrases and slash commands ------------------------------------------------------------------------

async def test_remember_survives_a_new_process_and_what_do_you_remember_shows_it(make_worker, db, settings):
    await say(make_worker, db, "remember that I'm vegetarian")
    assert replies(db)[-1] == "📝 Saved to core.md."
    await say(make_worker, db, "remember for school: demo is Friday")
    assert "notes/school.md" in replies(db)[-1]
    db.close()
    from aoh import store
    from aoh.worker import Worker

    fresh = store.connect(settings.db_path)  # a "restart": new connection, new worker, same files and db
    inbox.submit(fresh, "console", "what do you remember", reply_to="console")
    await drain(Worker(settings, fresh, ScriptedEngine()))
    answer = replies(fresh)[-1]
    assert "I'm vegetarian" in answer and "notes/school.md: school" in answer
    inbox.submit(fresh, "console", "search vegetarian", reply_to="console")
    await drain(Worker(settings, fresh, ScriptedEngine()))
    assert "remember that I'm [vegetarian]" in replies(fresh)[-1]


async def test_memory_slash_command_shows_both_files(make_worker, db, settings):
    memory.remember(settings, "likes tea")
    await say(make_worker, db, "/memory")
    out = replies(db)[-1]
    assert "core.md (" in out and "- likes tea" in out and "index.md (" in out
