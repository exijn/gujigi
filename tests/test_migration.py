import sqlite3

import pytest

from gujigi.database import SCHEMA, Store


@pytest.mark.asyncio
async def test_upgrade_existing_v5_database_preserves_settings(tmp_path):
    path = tmp_path / "existing.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("ALTER TABLE sources ADD COLUMN verified_at TEXT")
        db.execute("ALTER TABLE sources ADD COLUMN rate_limit_seconds REAL")
        db.execute("ALTER TABLE sources ADD COLUMN limitations TEXT")
        db.execute(
            "CREATE TABLE daily_summaries(local_date TEXT PRIMARY KEY,state TEXT,"
            "content TEXT NOT NULL,message_id TEXT)"
        )
        db.execute("ALTER TABLE jobs ADD COLUMN attempted_at TEXT")
        db.execute("ALTER TABLE collection_runs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
        db.executemany("INSERT INTO schema_migrations(version) VALUES(?)", [(2,), (3,), (4,), (5,)])
        db.execute("INSERT INTO settings(key,value) VALUES('collection_time','07:00')")
        db.execute(
            "INSERT INTO sources(name,policy_status,evidence_url,enabled) "
            "VALUES('lever','DOCUMENTED_PUBLIC_API','https://github.com/lever/postings-api',1)"
        )
        db.commit()
    store = Store(path)
    await store.initialize()
    await store.initialize()
    assert await store.setting("collection_time", "missing") == "07:00"
    assert ("lever", "DOCUMENTED_PUBLIC_API", 1) in await store.source_rows()
    assert not await store.source_deliverable("lever:unknown")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 13
        assert "display_name" in {row[1] for row in db.execute("PRAGMA table_info(sources)")}
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.asyncio
async def test_startup_retries_transient_sqlite_writer_lock(tmp_path, monkeypatch):
    store = Store(tmp_path / "startup.db")
    initialize_once = store._initialize_once
    attempts = 0

    async def transient_lock():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("database is locked")
        return await initialize_once()

    async def no_delay(_seconds):
        return None

    monkeypatch.setattr(store, "_initialize_once", transient_lock)
    monkeypatch.setattr("gujigi.database.asyncio.sleep", no_delay)
    await store.initialize()
    assert attempts == 2
    assert await store.setting("missing", "ready") == "ready"
