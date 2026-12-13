"""Approval tests: approve / deny / timeout, first decision wins, decisions from another process,
cancellation, the approval card, and the typed /approve and /deny commands."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from aoh import approvals, store
from aoh.store import to_ts


def ask(db, settings, command="git push origin main", **kw):
    return approvals.request(
        db, settings, turn_id=None, tool="Bash", tool_input={"command": command}, rule="publish-needs-me",
        channel="console", **kw,
    )


def row(db, approval_id=1):
    return db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()


async def started(db, settings, **kw):
    """Start a request and let it reach its wait."""
    task = asyncio.create_task(ask(db, settings, **kw))
    await asyncio.sleep(0)
    return task


async def test_approve_returns_approved_and_records_who_decided(db, settings):
    task = await started(db, settings)
    assert approvals.resolve(db, 1, "approve", "telegram") == "approved"
    assert await task == "approved"
    r = row(db)
    assert (r["status"], r["decided_via"], r["rule"]) == ("approved", "telegram", "publish-needs-me")


async def test_deny_returns_denied(db, settings):
    task = await started(db, settings)
    approvals.resolve(db, 1, "deny", "web")
    assert await task == "denied"


async def test_no_answer_expires_and_counts_as_denied(db, settings):
    outcome = await ask(db, replace(settings, approval_timeout_s=0.2))
    assert outcome == "expired"
    assert (row(db)["status"], row(db)["decided_via"]) == ("expired", "timeout")


async def test_only_the_first_decision_counts(db, settings):
    task = await started(db, settings)
    assert approvals.resolve(db, 1, "deny", "cli") == "denied"
    assert approvals.resolve(db, 1, "approve", "telegram") is None  # too late
    assert await task == "denied" and row(db)["decided_via"] == "cli"


async def test_a_decision_after_the_timeout_does_not_revive_the_request(db, settings):
    await ask(db, replace(settings, approval_timeout_s=0.1))
    assert approvals.resolve(db, 1, "approve", "telegram") is None
    assert row(db)["status"] == "expired"


async def test_a_decision_made_by_another_process_is_seen_by_polling(db, settings):
    other = store.connect(settings.db_path)  # `aohctl approve` opens its own connection
    task = await started(db, settings, poll_s=0.05)
    await asyncio.sleep(0.02)
    other.execute("UPDATE approvals SET status='approved', decided_via='cli' WHERE id=1")
    assert await asyncio.wait_for(task, 2) == "approved"
    other.close()


async def test_a_cancelled_wait_leaves_nothing_pending(db, settings):
    task = await started(db, settings)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (row(db)["status"], row(db)["decided_via"]) == ("expired", "cancelled")
    assert approvals.resolve(db, 1, "approve", "telegram") is None  # its card can no longer be used


async def test_the_card_is_an_urgent_approval_row_that_quiet_hours_do_not_hold(db, settings):
    s = replace(settings, quiet_hours="00:00-23:59")
    task = await started(db, s)
    card = db.execute("SELECT * FROM outbox").fetchone()
    assert (card["kind"], card["urgent"], card["status"], card["approval_id"]) == ("approval", 1, "pending", 1)
    assert card["body"].startswith("🔐 May I run a command:") and "git push origin main" in card["body"]
    approvals.resolve(db, 1, "deny", "cli")
    await task


def test_expire_stale_only_touches_pending_rows_that_are_long_overdue(db):
    old = to_ts(datetime.now(timezone.utc) - timedelta(minutes=5))
    recent = to_ts(datetime.now(timezone.utc) - timedelta(seconds=2))
    future = to_ts(datetime.now(timezone.utc) + timedelta(minutes=5))
    for status, expires in (("pending", old), ("pending", recent), ("pending", future), ("approved", old)):
        db.execute(
            "INSERT INTO approvals(tool, input_json, summary, channel, status, created_at, expires_at) "
            "VALUES ('Bash', '{}', 's', 'console', ?, ?, ?)", (status, store.now(), expires),
        )
    assert approvals.expire_stale(db) == 1
    assert [r["status"] for r in db.execute("SELECT status FROM approvals ORDER BY id")] == [
        "expired", "pending", "pending", "approved",
    ]


# --- summaries --------------------------------------------------------------------------------------


def test_summaries_say_what_is_being_asked():
    assert approvals.summarize("Bash", {"command": "ls", "description": "list files"}) == "run a command:\n`ls`\n(list files)"
    write = approvals.summarize("Write", {"file_path": "a.txt", "content": "x" * 500})
    assert write.startswith("write to a.txt:\n") and len(write) < 330
    assert approvals.summarize("Edit", {"file_path": "a.txt", "new_string": "new"}) == "edit a.txt:\nnew"
    assert approvals.summarize("WebFetch", {"url": "https://example.com"}) == "fetch a web page:\nhttps://example.com"
    assert len(approvals.summarize("Other", {"blob": "x" * 5000})) <= 820


# --- /approve and /deny -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/approve 3", ("approve", 3)),
        ("/deny #12", ("deny", 12)),
        ("  /APPROVE@MyBot 7 ", ("approve", 7)),
        ("/approve", ("approve", None)),
        ("/approve three", None),
        ("approve 3", None),
        ("/status", None),
    ],
)
def test_parse_command(text, expected):
    assert approvals.parse_command(text) == expected


async def test_command_reply_resolves_the_named_approval(db, settings):
    task = await started(db, settings)
    reply = approvals.command_reply(db, "approve", 1, "console")
    assert reply.startswith("✅ Approved #1: run a command:") and await task == "approved"
    assert approvals.command_reply(db, "deny", 1, "console") == "Approval #1 was already approved."
    assert approvals.command_reply(db, "deny", 99, "console") == "There is no approval #99."


async def test_without_a_number_the_only_pending_approval_is_meant(db, settings):
    assert approvals.command_reply(db, "approve", None, "cli") == "Nothing is waiting for approval."
    first = await started(db, settings)
    second = await started(db, settings, command="git push origin dev")
    assert "Several approvals are waiting (#1, #2)" in approvals.command_reply(db, "approve", None, "cli")
    approvals.resolve(db, 1, "deny", "cli")
    assert approvals.command_reply(db, "approve", None, "cli").startswith("✅ Approved #2")
    assert (await first, await second) == ("denied", "approved")


def test_handle_text_replies_on_the_channel_and_ignores_other_text(db):
    assert approvals.handle_text(db, "hello", "console", "console") is False
    assert approvals.handle_text(db, "/approve 5", "console", "console") is True
    reply = db.execute("SELECT channel, kind, body FROM outbox").fetchone()
    assert (reply["channel"], reply["kind"], reply["body"]) == ("console", "reply", "There is no approval #5.")
    assert db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 0  # decisions never touch the inbox
