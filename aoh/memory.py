"""Memory: markdown files the agent edits, a searchable transcript, and the per-turn prompt.

Files live in workspace/memory/: core.md (who the person is, standing orders; loaded every turn,
capped), index.md (one line per note; loaded every turn, capped) and notes/<topic>.md (details,
read on demand). The transcript is the `messages` table, searched with SQLite FTS5 (or LIKE if
this SQLite has no FTS5). build_turn_prompt() assembles the one user message a turn gets: the wake
reason, the clock, memory, what background jobs said, recent chat for a fresh session, and the
new message(s). The static persona stays in the system prompt so its cache prefix never changes.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Sequence

from .config import Settings
from .store import has_fts, parse_ts

CORE_CAP = 2500
INDEX_CAP = 2000
SEVERAL_HEADER = "The person sent several messages; answer them together:"  # the scripted engine parses this
BACKGROUND_PAYLOAD_LIMIT = 4096
REFLECT_MESSAGE_BYTES = 15_000
REFLECT_MARKER = "[Reflect]"  # the scripted engine recognizes a reflect turn by this
CHECK_MARKER = "[System check]"


def local_clock(settings: Settings, at: datetime | None = None) -> str:
    """e.g. 'Thu 11 Dec 2026 22:15 PST', in AOH_TZ."""
    return (at or datetime.now(settings.zone)).astimezone(settings.zone).strftime("%a %d %b %Y %H:%M %Z")


# --- files -------------------------------------------------------------------------------------------

def core_path(s: Settings) -> Path:
    return s.memory_dir / "core.md"


def index_path(s: Settings) -> Path:
    return s.memory_dir / "index.md"


def notes_dir(s: Settings) -> Path:
    return s.memory_dir / "notes"


def ensure_memory(s: Settings) -> None:
    """Create the memory folder and seed files if they are missing (a fresh workspace volume)."""
    notes_dir(s).mkdir(parents=True, exist_ok=True)
    for path, heading in ((core_path(s), "# Core memory"), (index_path(s), "# Notes index")):
        if not path.exists():
            path.write_text(heading + "\n", encoding="utf-8")


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def slug(topic: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:40] or "misc"


def remember(s: Settings, text: str, topic: str | None = None) -> str:
    """Save a fact. No topic: a bullet in core.md. With a topic: a bullet in notes/<topic>.md plus an index line."""
    ensure_memory(s)
    text = " ".join(text.split())
    if not text:
        return "Nothing to remember: `text` is empty."
    if not topic:
        with core_path(s).open("a", encoding="utf-8") as f:
            f.write(f"- {text}\n")
        size = len(read_text(core_path(s)))
        if size > CORE_CAP:
            return (
                f"Saved to core.md, but it is now {size}/{CORE_CAP} characters. "
                "Move details into topic notes (remember with a topic) so it stays small."
            )
        return "Saved to core.md."
    name = slug(topic)
    note = notes_dir(s) / f"{name}.md"
    if not note.exists():
        note.write_text(f"# {topic.strip()}\n", encoding="utf-8")
    with note.open("a", encoding="utf-8") as f:
        f.write(f"- {text}\n")
    line = f"- notes/{name}.md: {topic.strip()}"
    index = read_text(index_path(s))
    if f"notes/{name}.md:" not in index:
        with index_path(s).open("a", encoding="utf-8") as f:
            f.write(("" if index.endswith("\n") or not index else "\n") + line + "\n")
    return f"Saved to notes/{name}.md (listed in index.md)."


def oversize(s: Settings) -> list[str]:
    """Human-readable complaints about files over their caps (empty when all is well)."""
    out = []
    for path, cap in ((core_path(s), CORE_CAP), (index_path(s), INDEX_CAP)):
        size = len(read_text(path))
        if size > cap:
            out.append(f"{path.name} is {size} chars, cap {cap}")
    return out


def dedupe_bullets(text: str) -> tuple[str, int]:
    """Drop repeated '- ' lines (ignoring case and spacing), keeping the first. Returns (text, removed)."""
    seen, out, removed = set(), [], 0
    for line in text.splitlines():
        key = " ".join(line.lower().split())
        if line.lstrip().startswith("- "):
            if key in seen:
                removed += 1
                continue
            seen.add(key)
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") or out else ""), removed


def split_overflow(core: str, cap: int) -> tuple[str, list[str]]:
    """If core.md is over `cap`, peel off its oldest bullets (the top ones) until it fits.

    Returns (new core text, the bullets moved out). Headings and non-bullet lines stay.
    """
    lines, moved = core.splitlines(), []
    while len("\n".join(lines)) + 1 > cap:
        i = next((n for n, ln in enumerate(lines) if ln.lstrip().startswith("- ")), None)
        if i is None:
            break
        moved.append(lines.pop(i))
    return "\n".join(lines) + "\n", moved


# --- recall ------------------------------------------------------------------------------------------

def recall(db: sqlite3.Connection, s: Settings, query: str, limit: int = 8) -> str:
    """Search the transcript (FTS5, falling back to LIKE) and the topic notes. Returns compact text."""
    words = re.findall(r"\w+", query)
    if not words:
        return "Nothing to search for: give a few words."
    running = [r[0] for r in db.execute("SELECT id FROM inbox WHERE status='claimed'")]  # this very request
    skip = f"AND (m.inbox_id IS NULL OR m.inbox_id NOT IN ({','.join('?' * len(running))}))" if running else ""
    hits: list[tuple[str, str, str]] = []
    if has_fts(db):
        try:
            rows = db.execute(
                "SELECT m.created_at, m.role, snippet(messages_fts, 0, '[', ']', '…', 14) AS snip "
                "FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
                f"WHERE messages_fts MATCH ? {skip} ORDER BY rank LIMIT ?",
                (" ".join(f'"{w}"' for w in words), *running, limit),
            ).fetchall()
            hits = [(r["created_at"], r["role"], r["snip"]) for r in rows]
        except sqlite3.OperationalError:
            hits = []
    if not hits and not has_fts(db):
        like = " AND ".join("m.body LIKE ?" for _ in words)
        rows = db.execute(
            f"SELECT m.created_at, m.role, m.body AS snip FROM messages m WHERE {like} {skip} ORDER BY m.id DESC LIMIT ?",
            (*[f"%{w}%" for w in words], *running, limit),
        ).fetchall()
        hits = [(r["created_at"], r["role"], r["snip"][:160]) for r in rows]
    lines = []
    for stamp, role, snip in hits:
        day = parse_ts(stamp).astimezone(s.zone)
        lines.append(f"{day:%d %b %H:%M} {role}: {' '.join(snip.split())}")
    wanted = [w.lower() for w in words]
    for note in sorted(notes_dir(s).glob("*.md")) if notes_dir(s).is_dir() else []:
        for line in read_text(note).splitlines():
            if line.startswith("- ") and any(w in line.lower() for w in wanted):
                lines.append(f"notes/{note.name}: {line[2:].strip()}")
    return "\n".join(lines[: limit * 2]) if lines else f"No matches for '{query}'."


# --- prompts -----------------------------------------------------------------------------------------

def build_turn_prompt(
    db: sqlite3.Connection,
    settings: Settings,
    batch: Sequence[sqlite3.Row],
    lane: str,
    *,
    notices: Sequence[dict] = (),
    exchanges: str = "",
) -> str:
    """Build the user message for one turn from the claimed inbox row(s).

    `notices` (see sessions.unseen_notices) and `exchanges` (sessions.recent_exchanges, only for a
    fresh session) are chosen by the worker, which also marks the notices seen afterwards.
    """
    head = batch[0]
    clock = local_clock(settings)
    if lane == "chat":
        new = head["body"] if len(batch) == 1 else SEVERAL_HEADER + "\n" + "\n".join(f"- {r['body']}" for r in batch)
        parts = [
            f"[Wake] source={head['source']} · lane=chat · local time {clock}",
            f"[Memory: core.md]\n{read_text(core_path(settings)).strip() or '(empty)'}",
            f"[Memory: index.md]\n{read_text(index_path(settings)).strip() or '(empty)'}",
        ]
        if notices:
            parts.append("[Since your last chat turn, background jobs sent the person:]\n" + "\n".join(n["line"] for n in notices))
        if exchanges:
            parts.append("[Earlier in this conversation, for context; already answered:]\n" + exchanges)
        parts.append(f"[New message(s)]\n{new}")
        return "\n".join(parts)

    meta = json.loads(head["meta"] or "{}")
    if head["source"] == "timer":
        wake = f"A timer you set fired (timer #{meta.get('timer_id', '?')}, {meta.get('kind', 'once')})."
    elif head["source"] == "webhook":
        wake = f"A webhook arrived ('{meta.get('webhook', '?')}')."
    else:
        wake = f"A {head['source']} job woke you."
    return (
        f"[Wake] {wake} Nobody is waiting on your final message; it is not delivered.\n"
        f"If the person should hear something, call send_message. If there is nothing worth saying, stay quiet.\n"
        f"[Local time] {clock}\n"
        f"Task: {head['body'][:BACKGROUND_PAYLOAD_LIMIT]}"
    )


def build_reflect_prompt(db: sqlite3.Connection, settings: Settings, since: str | None) -> str:
    """The nightly consolidation task: current memory plus what the person said since the last reflect."""
    rows = db.execute(
        "SELECT created_at, body FROM messages WHERE role='user' " + ("AND created_at>? " if since else "") + "ORDER BY id",
        (since,) if since else (),
    ).fetchall()
    said = [f"- [{parse_ts(r['created_at']).astimezone(settings.zone):%d %b %H:%M}] {r['body']}" for r in rows]
    while said and sum(len(x) for x in said) > REFLECT_MESSAGE_BYTES:
        said.pop(0)  # keep the most recent
    return (
        f"{REFLECT_MARKER} Nightly memory consolidation. Nobody is waiting; your final message is the summary the person gets.\n"
        f"[Local time] {local_clock(settings)}\n"
        f"Make small edits to the memory files: add lasting facts from the messages below, merge duplicates, "
        f"remove what is no longer true. Keep core.md under {CORE_CAP} characters and index.md under {INDEX_CAP} "
        f"(move details into notes/<topic>.md, one line per note in index.md). Finish with a 2-3 line summary.\n"
        f"[Memory: core.md]\n{read_text(core_path(settings)).strip() or '(empty)'}\n"
        f"[Memory: index.md]\n{read_text(index_path(settings)).strip() or '(empty)'}\n"
        f"[Messages since the last reflect]\n" + ("\n".join(said) if said else "(none)")
    )
