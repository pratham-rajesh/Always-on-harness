"""Store tests: schema creation, idempotence, migrations, FTS triggers, tx() and timestamps."""

import sqlite3

import pytest

from aoh import store

TABLES = {"inbox", "turns", "tool_calls", "outbox", "timers", "approvals", "sessions", "messages", "kv"}


@pytest.fixture
def db(tmp_path):
    conn = store.connect(tmp_path / "aoh.db")
    yield conn
    conn.close()


def table_names(db):
    return {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_schema_creates_every_table_in_wal_mode(db):
    assert TABLES <= table_names(db)
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_connect_twice_is_idempotent(tmp_path):
    path = tmp_path / "aoh.db"
    first = store.connect(path)
    store.kv_set(first, "paused", "1")
    first.close()
    second = store.connect(path)
    assert store.schema_version(second) == len(store.MIGRATIONS)
    assert store.kv_get(second, "paused") == "1"  # data survives a reconnect
    second.close()


def test_a_new_migration_runs_once_and_bumps_the_version(tmp_path, monkeypatch):
    path = tmp_path / "aoh.db"
    store.connect(path).close()
    monkeypatch.setattr(store, "MIGRATIONS", store.MIGRATIONS + ["ALTER TABLE timers ADD COLUMN note TEXT;"])
    db = store.connect(path)
    assert store.schema_version(db) == 2
    assert "note" in {r["name"] for r in db.execute("PRAGMA table_info(timers)")}
    store.connect(path).close()  # a second start must not re-run it (ALTER would fail)


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    path = tmp_path / "aoh.db"
    store.connect(path).close()
    bad = "CREATE TABLE half_done (x); SELECT * FROM does_not_exist;"
    monkeypatch.setattr(store, "MIGRATIONS", store.MIGRATIONS + [bad])
    with pytest.raises(sqlite3.OperationalError):
        store.connect(path)
    monkeypatch.setattr(store, "MIGRATIONS", store.MIGRATIONS[:1])
    db = store.connect(path)
    assert "half_done" not in table_names(db)
    assert store.schema_version(db) == 1


def test_fts_triggers_index_inserts_and_deletes(db):
    if not store.has_fts(db):
        pytest.skip("this SQLite has no FTS5")
    db.execute(
        "INSERT INTO messages(role, body, created_at) VALUES ('user', 'I am vegetarian', ?)", (store.now(),)
    )
    hits = db.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'vegetarian'").fetchall()
    assert len(hits) == 1
    db.execute("DELETE FROM messages")
    assert db.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'vegetarian'").fetchall() == []


def test_tx_commits_and_rolls_back(db):
    with store.tx(db):
        store.kv_set(db, "a", "1")
    with pytest.raises(RuntimeError):
        with store.tx(db):
            store.kv_set(db, "b", "2")
            raise RuntimeError("boom")
    assert store.kv_get(db, "a") == "1"
    assert store.kv_get(db, "b") is None
    assert not db.in_transaction


def test_kv_set_overwrites(db):
    store.kv_set(db, "k", "1")
    store.kv_set(db, "k", "2")
    assert store.kv_get(db, "k") == "2"
    assert store.kv_get(db, "missing", "dflt") == "dflt"


def test_timestamps_round_trip():
    stamp = store.now()
    assert stamp.endswith("Z") and len(stamp) == 20
    assert store.to_ts(store.parse_ts(stamp)) == stamp


def test_connect_with_no_path_uses_the_data_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AOH_DATA_DIR", str(tmp_path / "d"))
    store.connect().close()
    assert (tmp_path / "d" / "aoh.db").is_file()
