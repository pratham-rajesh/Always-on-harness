"""aohctl: the approval commands work through the database, from another process's point of view."""

import pytest

from aoh import approvals, ctl


@pytest.fixture
def ctl_env(monkeypatch, settings):
    monkeypatch.setenv("AOH_DATA_DIR", str(settings.data_dir))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def pending(db, settings):
    return approvals.open_request(
        db, settings, turn_id=None, tool="Bash", tool_input={"command": "git push origin main"}, rule="publish-needs-me", channel="console"
    )


def test_approvals_table_lists_rule_and_status(ctl_env, db, settings, capsys):
    pending(db, settings)
    assert ctl.main(["approvals"]) == 0
    out = capsys.readouterr().out
    assert "publish-needs-me" in out and "pending" in out and "git push origin main" in out


def test_approve_and_deny_by_number(ctl_env, db, settings, capsys):
    first, second = pending(db, settings), pending(db, settings)
    ctl.main(["approve", str(first)])
    ctl.main(["deny", str(second)])
    out = capsys.readouterr().out
    assert f"✅ Approved #{first}" in out and f"❌ Denied #{second}" in out
    assert [r["decided_via"] for r in db.execute("SELECT decided_via FROM approvals ORDER BY id")] == ["cli", "cli"]


def test_approve_without_a_number_means_the_only_pending_one(ctl_env, db, settings, capsys):
    pending(db, settings)
    ctl.main(["approve"])
    assert "✅ Approved #1" in capsys.readouterr().out


def test_say_slash_approve_skips_the_inbox(ctl_env, db, settings, capsys):
    pending(db, settings)
    ctl.main(["say", "/approve 1"])
    assert "✅ Approved #1" in capsys.readouterr().out
    assert db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 0


def test_timers_and_memory_subcommands(ctl_env, db, settings, capsys, monkeypatch):
    from aoh import memory

    monkeypatch.setenv("AOH_WORKSPACE", str(settings.workspace))

    assert ctl.main(["timers"]) == 0
    assert "No active timers" in capsys.readouterr().out
    memory.ensure_memory(settings)
    memory.core_path(settings).write_text("- likes tea\n", encoding="utf-8")
    assert ctl.main(["memory"]) == 0
    out = capsys.readouterr().out
    assert "core.md" in out and "likes tea" in out and "index.md" in out
