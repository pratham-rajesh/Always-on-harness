"""Inbox tests: submit and dedup, chat batching, background claims, and crash recovery."""

from aoh import inbox, store


def status(db, row_id):
    return db.execute("SELECT status FROM inbox WHERE id=?", (row_id,)).fetchone()["status"]


def test_lane_defaults_by_source(db):
    chat = inbox.submit(db, "telegram", "hi", reply_to="telegram")
    timer = inbox.submit(db, "timer", "stretch")
    lanes = {r["id"]: r["lane"] for r in db.execute("SELECT id, lane FROM inbox")}
    assert lanes == {chat: "chat", timer: "background"}


def test_submit_dedup_returns_none_for_a_duplicate(db):
    first = inbox.submit(db, "webhook", "build failed", dedup_key="hook:ci:42")
    assert first is not None
    assert inbox.submit(db, "webhook", "build failed", dedup_key="hook:ci:42") is None
    assert db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 1


def test_user_messages_enter_the_transcript_but_commands_and_timers_do_not(db):
    inbox.submit(db, "console", "remember the milk", reply_to="console")
    inbox.submit(db, "console", "/status", reply_to="console")
    inbox.submit(db, "timer", "background job")
    rows = db.execute("SELECT role, body FROM messages").fetchall()
    assert [(r["role"], r["body"]) for r in rows] == [("user", "remember the milk")]
    assert store.kv_get(db, "last_chat_channel") == "console"


def test_claim_chat_batch_takes_all_queued_messages_together(db):
    ids = [inbox.submit(db, "console", f"m{i}", reply_to="console") for i in range(3)]
    batch = inbox.claim_chat_batch(db)
    assert [r["id"] for r in batch] == ids and {r["status"] for r in batch} == {"claimed"}
    assert inbox.claim_chat_batch(db) == []  # nothing left


def test_batch_stops_before_a_slash_command(db):
    a = inbox.submit(db, "console", "one", reply_to="console")
    b = inbox.submit(db, "console", "two", reply_to="console")
    cmd = inbox.submit(db, "console", "/status", reply_to="console")
    c = inbox.submit(db, "console", "three", reply_to="console")
    assert [r["id"] for r in inbox.claim_chat_batch(db)] == [a, b]
    assert [r["id"] for r in inbox.claim_chat_batch(db)] == [cmd]  # a command at the head goes alone
    assert [r["id"] for r in inbox.claim_chat_batch(db)] == [c]


def test_conversations_are_batched_separately(db):
    inbox.submit(db, "console", "main msg", reply_to="console")
    other = inbox.submit(db, "console", "other msg", reply_to="console", conversation="side")
    assert [r["id"] for r in inbox.claim_chat_batch(db, "side")] == [other]


def test_claim_command_finds_a_command_behind_normal_messages(db):
    inbox.submit(db, "console", "hello", reply_to="console")
    cmd = inbox.submit(db, "console", "  /resume", reply_to="console")
    assert [r["id"] for r in inbox.claim_command(db)] == [cmd]


def test_claim_background_takes_the_oldest_first_and_ignores_chat(db):
    inbox.submit(db, "console", "chat", reply_to="console")
    t1 = inbox.submit(db, "timer", "first")
    t2 = inbox.submit(db, "webhook", "second")
    assert [r["id"] for r in inbox.claim_background(db, 1)] == [t1]
    assert [r["id"] for r in inbox.claim_background(db, 5)] == [t2]


def test_finish_records_the_outcome(db):
    row = inbox.submit(db, "timer", "x")
    inbox.claim_background(db)
    inbox.finish(db, [row], "failed", error="boom")
    got = db.execute("SELECT status, error, finished_at FROM inbox WHERE id=?", (row,)).fetchone()
    assert (got["status"], got["error"]) == ("failed", "boom") and got["finished_at"]


def test_recover_requeues_claimed_rows_and_expires_pending_approvals(db):
    row = inbox.submit(db, "console", "mid-turn", reply_to="console")
    inbox.claim_chat_batch(db)
    db.execute("INSERT INTO turns(status, started_at) VALUES ('running', ?)", (store.now(),))
    db.execute(
        "INSERT INTO approvals(tool, input_json, summary, channel, created_at, expires_at) "
        "VALUES ('Bash', '{}', 'run x', 'console', ?, ?)", (store.now(), store.now()),
    )
    counts = inbox.recover(db)
    assert counts == {"requeued": 1, "interrupted_turns": 1, "expired_approvals": 1}
    assert status(db, row) == "queued"
    approval = db.execute("SELECT status, decided_via FROM approvals").fetchone()
    assert (approval["status"], approval["decided_via"]) == ("expired", "startup")
    assert db.execute("SELECT status FROM turns").fetchone()["status"] == "error"
    assert [r["id"] for r in inbox.claim_chat_batch(db)] == [row]  # and it can be claimed again
