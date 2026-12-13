"""The README's engine skeleton must keep working: it is run here, through the real worker and gate."""

import re
from pathlib import Path

from aoh import inbox
from tests.conftest import drain

README = Path(__file__).resolve().parent.parent / "README.md"


def skeleton_engine():
    section = README.read_text(encoding="utf-8").split("## Swapping the engine", 1)[1]
    code = re.search(r"```python\n(.*?)```", section, re.S).group(1)
    namespace: dict = {}
    exec(compile(code, "README.md", "exec"), namespace)
    return namespace["MyEngine"]()


async def test_readme_engine_skeleton_runs_through_the_gate(db, make_worker):
    inbox.submit(db, "cli", "anything", reply_to="console")
    await drain(make_worker(skeleton_engine()))
    assert db.execute("SELECT COUNT(*) FROM timers WHERE prompt='stretch'").fetchone()[0] == 1
    call = db.execute("SELECT tool, decision, rule FROM tool_calls").fetchone()
    assert tuple(call) == ("mcp__aoh__set_timer", "allow", "invariant:harness-tools")
    reply = db.execute("SELECT body FROM outbox WHERE kind='reply'").fetchone()[0]
    assert reply.startswith("timer #1 at")
