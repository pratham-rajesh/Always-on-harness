"""Shared fixtures: a temp database, settings and a worker driven step by step (no real clock waits)."""

from dataclasses import replace

import pytest

from aoh import store
from aoh.config import load_settings
from aoh.engines.scripted import ScriptedEngine
from aoh.worker import Worker


@pytest.fixture
def settings(tmp_path):
    return load_settings(
        {
            "AOH_DATA_DIR": str(tmp_path / "data"),
            "AOH_WORKSPACE": str(tmp_path / "workspace"),
            "AOH_CONFIG_DIR": str(tmp_path / "config"),
            "AOH_SCRIPTED_DELAY_MS": "0",
            "AOH_TZ": "UTC",
        }
    )


@pytest.fixture
def db(settings):
    conn = store.connect(settings.db_path)
    yield conn
    conn.close()


@pytest.fixture
def make_worker(settings, db):
    def factory(engine=None, **overrides):
        return Worker(replace(settings, **overrides), db, engine or ScriptedEngine())

    return factory


async def drain(worker, rounds=30):
    """Run worker steps until nothing is queued or claimed (or give up, so a bug fails instead of hanging)."""
    for _ in range(rounds):
        await worker.step()
        await worker.wait_idle()
        left = worker.db.execute("SELECT COUNT(*) FROM inbox WHERE status IN ('queued','claimed')").fetchone()[0]
        if not left:
            return
    raise AssertionError("worker did not drain the inbox")
