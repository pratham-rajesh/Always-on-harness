"""aohctl: inspect and control the harness from a terminal.

It opens the same SQLite file as the running process; the database is the interface, so
`say` just adds an inbox row and `pause` just flips a flag the worker checks every tick.
Run it as `aohctl ...` or `python -m aoh ctl ...`.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time

from . import approvals, inbox, memory, scheduler
from .config import load_settings
from .store import connect, kv_get, kv_set

CLEAR = "\033[2J\033[H"


def _clip(value, width: int) -> str:
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def table(rows: list[sqlite3.Row], columns: list[tuple[str, int]]) -> str:
    """Format rows as a plain text table. `columns` is (column name, max width)."""
    if not rows:
        return "(none)"
    columns = [(name, max(w, len(name))) for name, w in columns]
    head = "  ".join(f"{name:<{w}}" for name, w in columns)
    body = ["  ".join(f"{_clip(r[name], w):<{w}}" for name, w in columns) for r in rows]
    return "\n".join([head, *body])


def recent(db: sqlite3.Connection, sql: str, limit: int = 15) -> list[sqlite3.Row]:
    return db.execute(f"{sql} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


INBOX_COLS = [("id", 4), ("status", 8), ("lane", 10), ("source", 8), ("body", 50), ("error", 24)]
OUTBOX_COLS = [("id", 4), ("status", 7), ("channel", 9), ("kind", 8), ("attempts", 3), ("body", 56)]
TURNS_COLS = [("id", 4), ("status", 8), ("lane", 10), ("engine", 9), ("tool_calls", 3), ("input_tokens", 6), ("started_at", 20), ("reply", 40)]
TOOL_COLS = [("id", 4), ("turn_id", 4), ("tool", 22), ("decision", 8), ("rule", 24), ("input_json", 40)]
APPROVAL_COLS = [("id", 4), ("status", 8), ("tool", 10), ("rule", 20), ("decided_via", 9), ("summary", 52), ("expires_at", 20)]


def cmd_say(db, args) -> int:
    if (parsed := approvals.parse_command(args.text)) is not None:  # decisions skip the inbox
        print(approvals.command_reply(db, parsed[0], parsed[1], "cli"))
        return 0
    row_id = inbox.submit(db, "cli", args.text, reply_to="console")
    print(f"queued as inbox #{row_id}")
    if not args.wait:
        return 0
    deadline = time.time() + args.timeout
    last = db.execute("SELECT COALESCE(MAX(id), 0) FROM outbox").fetchone()[0]
    # The reply to this row is the first outbox row for the console after we queued it.
    while time.time() < deadline:
        row = db.execute(
            "SELECT body FROM outbox WHERE channel='console' AND id>? ORDER BY id LIMIT 1", (last,)
        ).fetchone()
        if row:
            print(row["body"])
            return 0
        time.sleep(0.3)
    print(f"(no reply within {args.timeout}s; is `aoh run` running?)", file=sys.stderr)
    return 1


def cmd_decide(db, args) -> int:
    """aohctl approve N / aohctl deny N: written to the database; the waiting turn sees it within ~2 seconds."""
    print(approvals.command_reply(db, args.cmd, args.number, "cli"))
    return 0


def cmd_pause(db, args) -> int:
    kv_set(db, "paused", "1")
    print("paused")
    return 0


def cmd_resume(db, args) -> int:
    kv_set(db, "paused", "0")
    print("resumed")
    return 0


def cmd_timers(db, args) -> int:
    print(scheduler.describe_active(db, load_settings()))
    return 0


def cmd_memory(db, args) -> int:
    s = load_settings()
    for label, path, cap in (("core.md", memory.core_path(s), memory.CORE_CAP), ("index.md", memory.index_path(s), memory.INDEX_CAP)):
        text = memory.read_text(path)
        print(f"{label} ({len(text)}/{cap} chars)\n{text.strip() or '(empty)'}\n")
    return 0


def snapshot(db) -> str:
    """The terminal twin of the dashboard: one screen of the whole pipeline."""
    paused = "PAUSED" if kv_get(db, "paused") == "1" else "running"
    parts = [
        f"aoh watch · worker {paused} · Ctrl+C to quit\n",
        "TIMERS\n" + table(db.execute("SELECT * FROM timers WHERE status='active' ORDER BY next_fire_at LIMIT 8").fetchall(),
                           [("id", 4), ("kind", 8), ("spec", 20), ("next_fire_at", 20), ("prompt", 40)]),
        "INBOX\n" + table(recent(db, "SELECT * FROM inbox", 8), INBOX_COLS),
        "LIVE TOOL CALLS\n" + table(recent(db, "SELECT * FROM tool_calls", 8), TOOL_COLS),
        "OUTBOX\n" + table(recent(db, "SELECT * FROM outbox", 8), OUTBOX_COLS),
        "APPROVALS (pending)\n" + table(db.execute("SELECT * FROM approvals WHERE status='pending' ORDER BY id").fetchall(),
                                        [("id", 4), ("tool", 10), ("rule", 18), ("summary", 50), ("expires_at", 20)]),
    ]
    return "\n\n".join(parts)


def cmd_watch(db, args) -> int:
    try:
        while True:
            print(CLEAR + snapshot(db), flush=True)
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aohctl", description="Inspect and control the always-on harness.")
    sub = p.add_subparsers(dest="cmd", required=True)
    say = sub.add_parser("say", help="send a message as if typed in chat")
    say.add_argument("text")
    say.add_argument("--wait", action="store_true", help="wait for the reply and print it")
    say.add_argument("--timeout", type=int, default=30)
    for name in ("inbox", "outbox", "turns", "tools", "approvals"):
        sub.add_parser(name, help=f"show recent {name}")
    for name in ("approve", "deny"):
        decide = sub.add_parser(name, help=f"{name} a waiting action (no number: the only pending one)")
        decide.add_argument("number", type=int, nargs="?")
    sub.add_parser("timers", help="show active timers")
    sub.add_parser("memory", help="show core.md and index.md")
    for name in ("pause", "resume", "watch", "doctor"):
        sub.add_parser(name)
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    if args.cmd == "doctor":
        from .doctor import main as doctor_main

        return doctor_main()
    db = connect(load_settings().db_path)
    tables = {
        "inbox": ("SELECT * FROM inbox", INBOX_COLS),
        "outbox": ("SELECT * FROM outbox", OUTBOX_COLS),
        "turns": ("SELECT * FROM turns", TURNS_COLS),
        "tools": ("SELECT * FROM tool_calls", TOOL_COLS),
        "approvals": ("SELECT * FROM approvals", APPROVAL_COLS),
    }
    if args.cmd in tables:
        sql, cols = tables[args.cmd]
        print(table(recent(db, sql), cols))
        return 0
    handlers = {"say": cmd_say, "pause": cmd_pause, "resume": cmd_resume, "watch": cmd_watch,
                "approve": cmd_decide, "deny": cmd_decide, "timers": cmd_timers, "memory": cmd_memory}
    return handlers[args.cmd](db, args)


if __name__ == "__main__":
    sys.exit(main())
