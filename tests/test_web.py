"""The web channel: token auth, chat, approvals from the browser, webhooks and the SSE snapshots."""

import json
from dataclasses import replace

import httpx
import pytest

from aoh import approvals, inbox
from aoh.channels import web
from aoh.store import kv_get
from tests.conftest import drain

WEB_TOKEN, HOOK_TOKEN = "web-secret", "hook-secret"


@pytest.fixture
def cfg(settings):
    return replace(settings, web_token=WEB_TOKEN, webhook_token=HOOK_TOKEN)


@pytest.fixture
async def client(cfg, db):
    app = web.build_app(cfg, db, "scripted")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://aoh") as c:
        yield c


@pytest.fixture
def auth():
    return {"Authorization": f"Bearer {WEB_TOKEN}"}


# --- who may come in ------------------------------------------------------------------------------


async def test_dashboard_and_api_need_the_token(client, auth):
    assert (await client.get("/")).status_code == 401
    assert (await client.get("/api/state")).status_code == 401
    assert (await client.get("/api/state", headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await client.post("/api/chat", json={"text": "hi"})).status_code == 401
    assert (await client.get("/api/state", headers=auth)).status_code == 200


async def test_healthz_is_public_and_reports_the_worker(client, db, make_worker):
    res = await client.get("/healthz")
    assert res.status_code == 503 and res.json()["worker_alive"] is False  # no worker has ticked yet
    await make_worker().step()  # writes the heartbeat
    res = await client.get("/healthz")
    assert res.status_code == 200 and res.json()["ok"] is True


async def test_token_in_the_url_sets_a_cookie_and_redirects(client):
    res = await client.get("/", params={"token": WEB_TOKEN})
    assert res.status_code == 303 and res.headers["location"] == "/"
    cookie = res.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    page = await client.get("/")  # the client keeps the cookie
    assert page.status_code == 200 and "<title>aoh" in page.text


async def test_a_wrong_token_in_the_url_does_not_log_in(client):
    res = await client.get("/", params={"token": "wrong"})
    assert res.status_code == 401 and "set-cookie" not in res.headers


async def test_static_files_are_whitelisted(client, auth):
    assert (await client.get("/static/app.js")).status_code == 401
    js = await client.get("/static/app.js", headers=auth)
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert (await client.get("/static/style.css", headers=auth)).status_code == 200
    assert (await client.get("/static/../channels/web.py", headers=auth)).status_code == 404
    assert (await client.get("/static/index.html", headers=auth)).status_code == 404


# --- chat -----------------------------------------------------------------------------------------


async def test_chat_post_creates_an_inbox_row(client, auth, db):
    res = await client.post("/api/chat", json={"text": "  hello there "}, headers=auth)
    row = db.execute("SELECT * FROM inbox WHERE id=?", (res.json()["id"],)).fetchone()
    assert (row["source"], row["lane"], row["reply_to"], row["body"]) == ("web", "chat", "web", "hello there")


async def test_chat_rejects_empty_and_huge_messages(client, auth):
    assert (await client.post("/api/chat", json={"text": "   "}, headers=auth)).status_code == 400
    assert (await client.post("/api/chat", json={"text": "x" * 5000}, headers=auth)).status_code == 413
    assert (await client.post("/api/chat", json={}, headers=auth)).status_code == 422


async def test_chat_reply_shows_up_in_the_feed(client, auth, db, make_worker):
    await client.post("/api/chat", json={"text": "run ls"}, headers=auth)
    await drain(make_worker())
    feed = (await client.get("/api/state", headers=auth)).json()["parts"]["chat"]
    assert [m["who"] for m in feed] == ["you", "agent"]
    assert feed[0]["body"] == "run ls" and feed[1]["kind"] == "reply"


async def test_a_typed_approval_skips_the_inbox(client, auth, db, settings):
    approval_id = approvals.open_request(db, settings, turn_id=None, tool="Bash", tool_input={"command": "git push"},
                                         rule="publish-needs-me", channel="web")
    res = await client.post("/api/chat", json={"text": f"/approve {approval_id}"}, headers=auth)
    assert res.json()["approval_command"] is True
    assert approvals.status_of(db, approval_id) == "approved"
    assert db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 0


# --- approvals, timers, pause ---------------------------------------------------------------------


async def test_approve_and_deny_from_the_browser(client, auth, db, settings):
    def open_one():
        return approvals.open_request(db, settings, turn_id=None, tool="Bash", tool_input={"command": "git push"},
                                      rule="publish-needs-me", channel="web")

    first, second = open_one(), open_one()
    assert (await client.post(f"/api/approvals/{first}/approve", headers=auth)).json()["status"] == "approved"
    assert (await client.post(f"/api/approvals/{second}/deny", headers=auth)).json()["status"] == "denied"
    row = db.execute("SELECT decided_via FROM approvals WHERE id=?", (first,)).fetchone()
    assert row["decided_via"] == "web"
    again = await client.post(f"/api/approvals/{first}/deny", headers=auth)  # only the first decision counts
    assert again.status_code == 409 and "already approved" in again.json()["detail"]
    assert approvals.status_of(db, first) == "approved"
    assert (await client.post("/api/approvals/999/approve", headers=auth)).status_code == 404
    assert (await client.post(f"/api/approvals/{first}/maybe", headers=auth)).status_code == 404


async def test_cancel_a_timer_from_the_browser(client, auth, db, cfg):
    from aoh import scheduler

    timer = db.execute(
        "INSERT INTO timers(kind, spec, prompt, owner, next_fire_at, created_at) "
        "VALUES ('once', 'x', 'stretch', 'agent', '2999-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    ).lastrowid
    res = await client.post(f"/api/timers/{timer}/cancel", headers=auth)
    assert res.json()["ok"] is True and "Cancelled" in res.json()["message"]
    assert db.execute("SELECT status FROM timers WHERE id=?", (timer,)).fetchone()[0] == "cancelled"
    assert (await client.post(f"/api/timers/{timer}/cancel", headers=auth)).json()["ok"] is False
    scheduler.seed_system_timers(db, cfg)
    system = db.execute("SELECT id FROM timers WHERE owner='system'").fetchone()[0]
    assert (await client.post(f"/api/timers/{system}/cancel", headers=auth)).json()["ok"] is False  # protected


async def test_pause_and_resume(client, auth, db):
    await client.post("/api/pause", headers=auth)
    assert kv_get(db, "paused") == "1"
    state = (await client.get("/api/state", headers=auth)).json()["parts"]["status"]
    assert state["paused"] is True
    await client.post("/api/resume", headers=auth)
    assert kv_get(db, "paused") == "0"


# --- webhooks -------------------------------------------------------------------------------------


def hook(client, name="ci", body='{"event":"build failed"}', token=HOOK_TOKEN, **headers):
    if token:
        headers["X-AOH-Token"] = token
    return client.post(f"/hooks/{name}", content=body, headers=headers)


async def test_webhook_checks_its_own_token(client, auth, db):
    assert (await hook(client, token=None)).status_code == 403
    assert (await hook(client, token="wrong")).status_code == 403
    assert (await client.post("/hooks/ci", content="x", headers=auth)).status_code == 403  # the dashboard token is not enough
    assert db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 0
    res = await hook(client)
    assert res.status_code == 200 and res.json()["queued"] is True
    row = db.execute("SELECT * FROM inbox").fetchone()
    assert (row["source"], row["lane"], row["reply_to"]) == ("webhook", "background", None)
    assert json.loads(row["meta"]) == {"webhook": "ci"} and row["body"] == '{"event": "build failed"}'


async def test_webhooks_are_off_without_a_token(settings, db):
    app = web.build_app(replace(settings, web_token=WEB_TOKEN, webhook_token=None), db)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://aoh") as c:
        assert (await c.post("/hooks/ci", content="x", headers={"X-AOH-Token": "anything"})).status_code == 404


async def test_webhook_duplicate_delivery_is_ignored(client, db):
    first = await hook(client, **{"X-GitHub-Delivery": "abc-1"})
    second = await hook(client, body='{"different": true}', **{"X-GitHub-Delivery": "abc-1"})
    assert first.json()["queued"] is True
    assert second.json() == {"ok": True, "queued": False, "id": None, "duplicate": True}
    assert db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 1
    assert (await hook(client, **{"X-GitHub-Delivery": "abc-2"})).json()["queued"] is True  # a new delivery id


async def test_webhook_without_a_delivery_id_dedups_a_quick_retry_only(client):
    assert (await hook(client, body="same")).json()["queued"] is True
    assert (await hook(client, body="same")).json()["duplicate"] is True  # the sender's immediate retry
    assert (await hook(client, body="other")).json()["queued"] is True
    key = web.hook_dedup_key
    assert key("ci", {}, b"same", at=0) != key("ci", {}, b"same", at=120)  # a minute later it is a new event
    assert key("ci", {}, b"same", at=0) == key("ci", {}, b"same", at=30)


async def test_webhook_input_limits(client, db):
    assert (await hook(client, name="bad name!")).status_code in (400, 404)
    assert (await hook(client, name="x" * 41)).status_code == 400
    assert (await hook(client, body="x" * (web.HOOK_MAX_BYTES + 1))).status_code == 413
    assert (await hook(client, body="plain text, not json")).status_code == 200
    assert db.execute("SELECT body FROM inbox").fetchone()[0] == "plain text, not json"
    big = await hook(client, body="y" * 10_000, **{"X-Delivery-Id": "big"})
    assert big.status_code == 200
    assert len(db.execute("SELECT body FROM inbox WHERE dedup_key='hook:ci:big'").fetchone()[0]) == web.HOOK_KEEP


async def test_a_webhook_wakes_the_agent(client, db, make_worker):
    await hook(client, name="ci", body='{"event":"build failed"}')
    worker = make_worker()
    await drain(worker)
    row = db.execute("SELECT * FROM outbox WHERE kind='message'").fetchone()
    assert row["channel"] == "web"  # no Telegram here, so the primary channel is the dashboard
    assert row["body"].startswith("🔔 Webhook 'ci': ") and "build failed" in row["body"]
    assert db.execute("SELECT status FROM inbox").fetchone()[0] == "done"


# --- the live stream ------------------------------------------------------------------------------


async def read_update(stream):
    text = await anext(stream)
    assert text.startswith("event: update\ndata: ")
    return json.loads(text.split("data: ", 1)[1])


async def test_stream_sends_everything_first_then_only_what_changed(cfg, db):
    stream = web.event_stream(db, cfg, "scripted", interval=0.01)
    first = await read_update(stream)
    assert {"status", "chat", "inbox", "outbox", "timers", "approvals", "tool_calls", "turns", "memory"} <= set(first["parts"])
    assert first["server_time"].endswith("Z")

    inbox.submit(db, "web", "hello", reply_to="web")
    second = await read_update(stream)
    assert set(second["parts"]) == {"status", "chat", "inbox"}  # outbox, timers and the rest did not change
    assert second["parts"]["inbox"][0]["status"] == "queued"
    assert second["parts"]["status"]["queued"] == 1

    db.execute("UPDATE inbox SET status='done'")  # a row changing in place is noticed too
    third = await read_update(stream)
    assert third["parts"]["inbox"][0]["status"] == "done"
    await stream.aclose()


async def test_stream_notices_tool_calls_and_their_rule(cfg, db, make_worker):
    stream = web.event_stream(db, cfg, "scripted", interval=0.01)
    await read_update(stream)
    inbox.submit(db, "web", "run sudo whoami", reply_to="web")
    await drain(make_worker())
    seen = {}
    while "tool_calls" not in seen:
        seen.update((await read_update(stream))["parts"])
    call = seen["tool_calls"][0]
    assert (call["tool"], call["decision"], call["rule"]) == ("Bash", "deny", "no-sudo")
    await stream.aclose()


async def test_stream_keeps_the_connection_alive_when_nothing_changes(cfg, db, monkeypatch):
    monkeypatch.setattr(web, "SSE_KEEPALIVE_S", 0.03)
    stream = web.event_stream(db, cfg, "scripted", interval=0.01)
    await read_update(stream)
    assert await anext(stream) == ": keepalive\n\n"
    await stream.aclose()


async def test_state_shows_pipeline_counts_and_memory(client, auth, db, cfg):
    inbox.submit(db, "web", "one", reply_to="web")
    inbox.submit(db, "web", "two", reply_to="web")
    parts = (await client.get("/api/state", headers=auth)).json()["parts"]
    assert parts["status"]["queued"] == 2 and parts["status"]["engine"] == "scripted"
    assert parts["status"]["webhooks_enabled"] is True and parts["status"]["turn_cap"] == cfg.max_turns_per_day
    assert set(parts["memory"]) >= {"core", "index", "notes", "core_cap"}
