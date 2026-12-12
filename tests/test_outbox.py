"""Outbox tests: delivery, backoff, dead letters and unknown channels."""

import pytest

from aoh import outbox
from aoh.store import parse_ts, to_ts


class FakeChannel:
    def __init__(self, fail_times=0):
        self.sent, self.fail_times = [], fail_times

    async def send(self, row):
        if self.fail_times:
            self.fail_times -= 1
            raise ConnectionError("network down")
        self.sent.append(row["body"])
        return "ext-1"


def row(db, row_id):
    return db.execute("SELECT * FROM outbox WHERE id=?", (row_id,)).fetchone()


async def test_pending_rows_are_delivered_in_order_and_marked_sent(db):
    first = outbox.post(db, "fake", "one")
    second = outbox.post(db, "fake", "two")
    channel = FakeChannel()
    assert await outbox.dispatch_once(db, {"fake": channel}) == 2
    assert channel.sent == ["one", "two"]
    got = row(db, first)
    assert (got["status"], got["external_id"]) == ("sent", "ext-1") and got["sent_at"]
    assert row(db, second)["status"] == "sent"


async def test_failure_backs_off_then_succeeds(db):
    row_id = outbox.post(db, "fake", "hi")
    channel = FakeChannel(fail_times=1)
    now = to_ts(parse_ts(row(db, row_id)["created_at"]))
    await outbox.dispatch_once(db, {"fake": channel}, at=now)
    failed = row(db, row_id)
    assert (failed["status"], failed["attempts"]) == ("pending", 1) and "network down" in failed["last_error"]
    assert failed["next_attempt_at"] > now
    assert await outbox.dispatch_once(db, {"fake": channel}, at=now) == 0  # not due yet
    later = to_ts(parse_ts(now).replace(year=2100))
    await outbox.dispatch_once(db, {"fake": channel}, at=later)
    assert row(db, row_id)["status"] == "sent" and channel.sent == ["hi"]


async def test_row_goes_dead_after_six_failed_attempts(db):
    row_id = outbox.post(db, "fake", "hi")
    channel = FakeChannel(fail_times=99)
    at = "2100-01-01T00:00:00Z"
    for _ in range(outbox.MAX_ATTEMPTS):
        db.execute("UPDATE outbox SET next_attempt_at='2000-01-01T00:00:00Z' WHERE id=?", (row_id,))
        await outbox.dispatch_once(db, {"fake": channel}, at=at)
    dead = row(db, row_id)
    assert (dead["status"], dead["attempts"]) == ("dead", 6)


async def test_unknown_channel_is_dead_immediately(db):
    row_id = outbox.post(db, "nowhere", "hi")
    await outbox.dispatch_once(db, {})
    got = row(db, row_id)
    assert got["status"] == "dead" and "unknown channel" in got["last_error"]


@pytest.mark.parametrize("kind", ["reply", "message", "notice", "approval", "alert"])
def test_post_stores_kind_and_flags(db, kind):
    row_id = outbox.post(db, "fake", "x", kind, urgent=True, seen_by_chat=False)
    got = row(db, row_id)
    assert (got["kind"], got["urgent"], got["seen_by_chat"], got["status"]) == (kind, 1, 0, "pending")
