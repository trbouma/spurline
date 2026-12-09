import logging

import pytest

from spurline.store import EventStore


def test_migration_logs_builds_but_does_not_rebuild_on_restart(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.storage")
    path = tmp_path / "relay.db"
    EventStore(path).close()
    assert "building idx_events_nip01_order" in caplog.text
    assert "backfilling replacement index" in caplog.text
    assert "migration complete" in caplog.text
    caplog.clear()
    EventStore(path).close()
    assert "migration complete" in caplog.text
    assert "building" not in caplog.text
    assert "backfilling" not in caplog.text


def test_migration_failure_is_logged_without_success(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="uvicorn.error.storage")
    def fail(self):
        raise RuntimeError("simulated failure")
    monkeypatch.setattr(EventStore, "_migrate_schema", fail)
    with pytest.raises(RuntimeError):
        EventStore(tmp_path / "relay.db")
    assert "migration failed during schema and base indexes" in caplog.text
    assert "SPURLINE_TMPFS_SIZE" in caplog.text
    assert "migration complete" not in caplog.text


def test_sqlite_progress_reports_and_is_removed_after_migration(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="uvicorn.error.storage")
    ticks = iter(range(0, 100000, 20))
    monkeypatch.setattr("spurline.store.time.monotonic", lambda: next(ticks))
    query = """WITH RECURSIVE numbers(n) AS (
        SELECT 1 UNION ALL SELECT n+1 FROM numbers WHERE n<20000
    ) SELECT sum(n) FROM numbers"""
    original = EventStore._migrate_schema
    def migrate(self):
        original(self)
        self.connection.execute(query).fetchone()
    monkeypatch.setattr(EventStore, "_migrate_schema", migrate)
    store = EventStore(tmp_path / "relay.db")
    try:
        assert "migration working:" in caplog.text
        caplog.clear()
        store.connection.execute(query).fetchone()
        assert "migration working:" not in caplog.text
    finally:
        store.close()
