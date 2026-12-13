"""The phase 8 checks, end to end: a person's phrase -> scripted engine -> gate -> policy / approval
-> reply, through the real worker. Shell and web access are replaced by a recording fake executor."""

import asyncio

from aoh import approvals, inbox
from aoh.engines.scripted import ScriptedEngine
from tests.conftest import drain


class Recorder:
    """Stands in for the shell and the web, and remembers what actually ran."""

    def __init__(self):
        self.ran = []

    async def __call__(self, tool, args):
        self.ran.append((tool, args))
        return "exit code 0\nfile-a\nfile-b" if tool == "Bash" else f"HTTP 200\n<h1>{args.get('url')}</h1>"


def say(db, text):
    return inbox.submit(db, "console", text, reply_to="console")


def last_reply(db):
    return db.execute("SELECT body FROM outbox WHERE kind='reply' ORDER BY id DESC").fetchone()["body"]


def audit(db):
    return [(r["tool"], r["decision"], r["rule"]) for r in db.execute("SELECT * FROM tool_calls ORDER BY id")]


async def answer_when_asked(db, decision, via="cli"):
    """Wait for a pending approval card and decide it, like the person tapping a button."""
    for _ in range(300):
        pending = db.execute("SELECT id FROM approvals WHERE status='pending'").fetchone()
        if pending:
            approvals.resolve(db, pending["id"], decision, via)
            return pending["id"]
        await asyncio.sleep(0.01)
    raise AssertionError("no approval card appeared")


async def converse(worker, db, text, decision=None):
    """Send `text`, let the worker run its turn, and answer an approval card if `decision` is given."""
    say(db, text)
    await worker.step()
    if decision:
        await answer_when_asked(db, decision)
    await asyncio.wait_for(worker.wait_idle(), 5)


async def test_a_read_only_command_runs_silently(db, make_worker):
    shell = Recorder()
    await converse(make_worker(ScriptedEngine(executor=shell)), db, "run ls")
    assert shell.ran == [("Bash", {"command": "ls"})]
    assert "▶️ `ls`" in last_reply(db) and "file-a" in last_reply(db)
    assert audit(db) == [("Bash", "allow", "read-only-shell")]
    assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0


async def test_sudo_is_denied_by_rule_and_the_reason_is_shown(db, make_worker):
    shell = Recorder()
    await converse(make_worker(ScriptedEngine(executor=shell)), db, "run sudo whoami")
    assert shell.ran == []
    assert "Blocked by policy rule 'no-sudo'" in last_reply(db) and "Do not try" not in last_reply(db)
    assert audit(db) == [("Bash", "deny", "no-sudo")]


async def test_a_write_outside_the_workspace_is_denied_by_the_invariant(db, make_worker, settings, tmp_path):
    await converse(make_worker(ScriptedEngine()), db, "write ../escape.txt: hi")
    assert not (settings.workspace.parent / "escape.txt").exists()
    assert "Writing outside the workspace is never allowed" in last_reply(db)
    assert audit(db) == [("Write", "deny", "invariant:write-outside-workspace")]


async def test_a_write_inside_the_workspace_is_allowed(db, make_worker, settings):
    await converse(make_worker(ScriptedEngine()), db, "write notes/today.txt: buy milk")
    assert (settings.workspace / "notes" / "today.txt").read_text(encoding="utf-8") == "buy milk"
    assert last_reply(db) == "📄 Wrote notes/today.txt."
    assert audit(db) == [("Write", "allow", "workspace-files")]


async def test_push_to_github_asks_and_deny_means_it_did_not_happen(db, make_worker):
    shell = Recorder()
    worker = make_worker(ScriptedEngine(executor=shell))
    await converse(worker, db, "push to github", decision="deny")
    assert shell.ran == [] and "🚫 I did not push: The person denied this." in last_reply(db)
    assert audit(db) == [("Bash", "denied", "publish-needs-me")]
    card = db.execute("SELECT * FROM outbox WHERE kind='approval'").fetchone()
    assert card["urgent"] == 1 and "git push origin main" in card["body"]


async def test_push_to_github_approved_is_only_simulated(db, make_worker):
    shell = Recorder()
    await converse(make_worker(ScriptedEngine(executor=shell)), db, "push to github", decision="approve")
    assert shell.ran == []  # nothing really ran, not even after approval
    assert "approved, simulated push" in last_reply(db)
    assert audit(db) == [("Bash", "approved", "publish-needs-me")]
    assert db.execute("SELECT status, decided_via FROM approvals").fetchone()[:] == ("approved", "cli")


async def test_an_unanswered_approval_expires_and_is_denied(db, make_worker):
    worker = make_worker(ScriptedEngine(executor=Recorder()), approval_timeout_s=0.3)
    await converse(worker, db, "push to github")
    assert "🚫 I did not push: No answer came before the approval timed out" in last_reply(db)
    assert audit(db) == [("Bash", "expired", "publish-needs-me")]
    assert db.execute("SELECT status, decided_via FROM approvals").fetchone()[:] == ("expired", "timeout")


async def test_fetching_a_url_asks_first_and_then_fetches(db, make_worker):
    web = Recorder()
    await converse(make_worker(ScriptedEngine(executor=web)), db, "fetch https://example.com", decision="approve")
    assert web.ran[0][0] == "WebFetch" and web.ran[0][1]["url"] == "https://example.com"
    assert "<h1>https://example.com</h1>" in last_reply(db)
    assert audit(db) == [("WebFetch", "approved", "web-fetch")]


async def test_running_a_publishing_command_by_hand_is_also_only_simulated(db, make_worker):
    shell = Recorder()
    await converse(make_worker(ScriptedEngine(executor=shell)), db, "run git push origin dev", decision="approve")
    assert shell.ran == [] and "simulated push" in last_reply(db)


async def test_the_chat_lane_is_blocked_while_waiting_and_a_typed_approval_gets_through(db, make_worker):
    """/approve must not go through the inbox: the worker is stuck inside the turn that wants the answer."""
    shell = Recorder()
    worker = make_worker(ScriptedEngine(executor=shell))
    say(db, "push to github")
    await worker.step()
    for _ in range(100):
        if db.execute("SELECT 1 FROM approvals WHERE status='pending'").fetchone():
            break
        await asyncio.sleep(0.01)
    queued_behind = say(db, "hello again")
    await worker.step()  # still blocked: the second message waits its turn
    assert db.execute("SELECT status FROM inbox WHERE id=?", (queued_behind,)).fetchone()[0] == "queued"
    assert approvals.handle_text(db, "/approve 1", "console", "console")  # out of band
    await asyncio.wait_for(worker.wait_idle(), 5)
    await drain(worker)
    bodies = [r["body"] for r in db.execute("SELECT body FROM outbox WHERE kind='reply' ORDER BY id")]
    assert any("✅ Approved #1" in b for b in bodies) and any("simulated push" in b for b in bodies)
    assert 'You said: "hello again"' in bodies[-1]


async def test_a_turn_timeout_while_waiting_leaves_no_live_card(db, make_worker):
    worker = make_worker(ScriptedEngine(executor=Recorder()), turn_timeout_s=0.2)
    await converse(worker, db, "push to github")
    assert db.execute("SELECT status FROM turns").fetchone()[0] == "timeout"
    assert db.execute("SELECT status, decided_via FROM approvals").fetchone()[:] == ("expired", "cancelled")
    assert audit(db) == [("Bash", "expired", "publish-needs-me")]


async def test_a_broken_policy_file_stops_the_turn_instead_of_running_tools(db, make_worker, settings):
    settings.policy_path.write_text("default: allow", encoding="utf-8")
    shell = Recorder()
    await converse(make_worker(ScriptedEngine(executor=shell)), db, "run ls")
    assert shell.ran == []
    assert db.execute("SELECT status, error FROM turns").fetchone()[0] == "error"
    assert "permission policy problem" in last_reply(db)


async def test_slash_approve_still_works_as_a_command_when_the_worker_is_free(db, make_worker):
    approvals.open_request(db, make_worker().settings, turn_id=None, tool="Bash", tool_input={"command": "x"}, rule="r", channel="console")
    await converse(make_worker(), db, "/approve 1")
    assert last_reply(db).startswith("✅ Approved #1")
    await converse(make_worker(), db, "/deny 1")
    assert last_reply(db) == "Approval #1 was already approved."
