"""SQLite connection, schema and migrations: the bus every other piece talks through.

The inbox, outbox, timers, approvals, transcript, usage ledger and audit log are all tables
in one WAL-mode database, so a crash or restart loses nothing. Other modules open their own
connection with connect(), group multi-statement updates with `with tx(db):`, and stamp rows
with now(). Timestamps are UTC ISO-8601 text; convert to the local zone only for display.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# Migrations run in order; the number of the last one applied lives in kv.schema_version.
# To change the schema later, append a new script. Never edit one that has shipped.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE inbox (
      id           INTEGER PRIMARY KEY,
      source       TEXT NOT NULL,              -- telegram | web | console | cli | timer | webhook | system
      lane         TEXT NOT NULL,              -- chat | background
      conversation TEXT NOT NULL DEFAULT 'main',
      reply_to     TEXT,                       -- channel that gets the final reply; NULL = silent
      body         TEXT NOT NULL,
      meta         TEXT NOT NULL DEFAULT '{}', -- JSON: timer_id, webhook, telegram_message_id, ...
      dedup_key    TEXT UNIQUE,                -- e.g. 'timer:7:2026-12-12T02:00:00Z'
      status       TEXT NOT NULL DEFAULT 'queued', -- queued -> claimed -> done | failed | skipped
      turn_id      INTEGER REFERENCES turns(id),
      error        TEXT,
      created_at   TEXT NOT NULL,
      claimed_at   TEXT,
      finished_at  TEXT
    );
    CREATE INDEX inbox_queue ON inbox(status, lane, id);

    CREATE TABLE turns (                       -- the usage ledger: one row per model turn
      id INTEGER PRIMARY KEY, lane TEXT, conversation TEXT, engine TEXT, model TEXT,
      session_id TEXT, resumed INTEGER NOT NULL DEFAULT 0,
      prompt TEXT, reply TEXT,
      status TEXT NOT NULL DEFAULT 'running',  -- running | ok | error | timeout
      error TEXT, input_tokens INTEGER, output_tokens INTEGER, cost_estimate_usd REAL,
      tool_calls INTEGER NOT NULL DEFAULT 0,
      started_at TEXT NOT NULL, ended_at TEXT
    );

    CREATE TABLE tool_calls (                  -- permission audit log + live view
      id INTEGER PRIMARY KEY, turn_id INTEGER REFERENCES turns(id),
      tool TEXT NOT NULL, input_json TEXT NOT NULL,
      decision TEXT NOT NULL,                  -- allow | deny | ask (waiting) | approved | denied | expired
      rule TEXT,                               -- which rule matched (audit trail)
      approval_id INTEGER, created_at TEXT NOT NULL
    );

    CREATE TABLE outbox (
      id INTEGER PRIMARY KEY, channel TEXT NOT NULL, conversation TEXT NOT NULL DEFAULT 'main',
      body TEXT NOT NULL,
      kind TEXT NOT NULL DEFAULT 'reply',      -- reply | message | notice | approval | alert
      urgent INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'pending',  -- pending | held | sent | dead
      attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT NOT NULL, last_error TEXT,
      seen_by_chat INTEGER NOT NULL DEFAULT 1, -- 0 = sent by a background turn; chat not told yet
      turn_id INTEGER, approval_id INTEGER, external_id TEXT,
      created_at TEXT NOT NULL, sent_at TEXT
    );
    CREATE INDEX outbox_queue ON outbox(status, next_attempt_at);

    CREATE TABLE timers (
      id INTEGER PRIMARY KEY,
      kind TEXT NOT NULL,                      -- once | cron | interval
      spec TEXT NOT NULL,                      -- ISO time | cron expression | seconds
      prompt TEXT NOT NULL,                    -- self-contained task for a fresh session, or '/reflect'
      owner TEXT NOT NULL DEFAULT 'agent',     -- agent | system | user
      model TEXT, conversation TEXT NOT NULL DEFAULT 'main',
      next_fire_at TEXT, last_fired_at TEXT, fire_count INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'active',   -- active | done | cancelled
      created_at TEXT NOT NULL
    );

    CREATE TABLE approvals (
      id INTEGER PRIMARY KEY, turn_id INTEGER, tool TEXT NOT NULL, input_json TEXT NOT NULL,
      summary TEXT NOT NULL,                   -- human-readable "run `git push origin main`"
      rule TEXT, channel TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',  -- pending | approved | denied | expired
      decided_via TEXT,                        -- telegram | web | cli | timeout | startup
      created_at TEXT NOT NULL, expires_at TEXT NOT NULL, decided_at TEXT
    );

    CREATE TABLE sessions (                    -- the engine session per conversation
      conversation TEXT PRIMARY KEY, engine TEXT NOT NULL, session_id TEXT NOT NULL,
      turns INTEGER NOT NULL DEFAULT 0, last_used_at TEXT NOT NULL
    );

    CREATE TABLE messages (                    -- the transcript: what was said, never tool noise
      id INTEGER PRIMARY KEY, conversation TEXT NOT NULL DEFAULT 'main',
      role TEXT NOT NULL,                      -- user | agent | background
      channel TEXT, body TEXT NOT NULL, inbox_id INTEGER, turn_id INTEGER, created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    -- keys: schema_version, telegram_offset, paused, last_reflect_at, last_chat_channel
    """,
]

# Full-text search over the transcript. Kept out of the migrations because it needs the FTS5
# extension, which a few SQLite builds lack: recall() falls back to LIKE when this is missing.
FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(body, content='messages', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, body) VALUES (new.id, new.body);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.id, old.body);
END;
"""


def now() -> str:
    """Current UTC time as ISO-8601 text, the format of every timestamp column."""
    return datetime.now(timezone.utc).strftime(TS_FORMAT)


def to_ts(dt: datetime) -> str:
    """Format an aware datetime as a stored timestamp."""
    return dt.astimezone(timezone.utc).strftime(TS_FORMAT)


def parse_ts(text: str) -> datetime:
    """Parse a stored timestamp back into an aware UTC datetime."""
    return datetime.strptime(text, TS_FORMAT).replace(tzinfo=timezone.utc)


@contextmanager
def tx(db: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, rolling back if the block raises.

    IMMEDIATE takes the write lock up front, so two workers that both read-then-write
    cannot interleave and corrupt a claim.
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        db.execute("ROLLBACK")
        raise
    else:
        db.execute("COMMIT")


def kv_get(db: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def schema_version(db: sqlite3.Connection) -> int:
    return int(kv_get(db, "schema_version", "0") or 0)


def has_fts(db: sqlite3.Connection) -> bool:
    row = db.execute("SELECT 1 FROM sqlite_master WHERE name='messages_fts'").fetchone()
    return row is not None


def migrate(db: sqlite3.Connection) -> int:
    """Apply any migrations not yet applied. Returns the schema version afterwards."""
    # kv is created here as well as in migration 1 so the version can be read on an empty database.
    db.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    version = schema_version(db)
    for number, script in enumerate(MIGRATIONS, start=1):
        if number <= version:
            continue
        # executescript() runs the whole script in the transaction we open inside it.
        try:
            db.executescript(
                f"BEGIN IMMEDIATE;\n{script}\n"
                f"INSERT INTO kv(key, value) VALUES('schema_version', '{number}') "
                f"ON CONFLICT(key) DO UPDATE SET value=excluded.value;\nCOMMIT;"
            )
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
    try:
        db.executescript(FTS_SQL)
    except sqlite3.OperationalError:
        pass  # no FTS5 in this SQLite build; has_fts() reports it and recall() copes
    return schema_version(db)


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open (creating and migrating if needed) the harness database.

    With no path it uses AOH_DATA_DIR/aoh.db from the settings. Use one connection per
    asyncio task; never share one across threads.
    """
    if path is None:
        from .config import load_settings

        path = load_settings().db_path
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA foreign_keys=ON")
    migrate(db)
    return db
