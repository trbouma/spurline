"""Storage projections use synthetic events; admission verifies signatures separately."""

import asyncio
import sqlite3
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from spurline.events import StoredEvent
from spurline.main import RelayService
from spurline.storage import SQLiteStorage
from spurline.store import EventStore


def event(number, timestamp, kind=30001, tags=None, pubkey="a" * 64):
    return StoredEvent(id=f"{number:064x}", pubkey=pubkey, created_at=timestamp,
                       kind=kind, tags=tags if tags is not None else [["d", "one"]],
                       content="", sig="f" * 128)


@pytest.mark.parametrize("kind", [0, 3, 10000, 19999, 30000, 39999])
def test_replacement_storage_contract(storage_factory, kind):
    async def run():
        store = storage_factory()
        old, newest, late, tie = (event(1, 10, kind), event(4, 30, kind),
                                  event(2, 20, kind), event(3, 30, kind))
        try:
            for item in (old, newest, late, tie):
                assert await store.save(item)
            assert not await store.save(tie)
            assert await store.query([{"kinds": [kind]}]) == [tie]
            assert await store.query([{"ids": [old.id]}]) == []
            assert await store.query([{"until": 20}]) == []
        finally:
            await store.close()
        store = storage_factory()
        try:
            assert await store.query([{}]) == [tie]
        finally:
            await store.close()
    asyncio.run(run())


def test_filters_limits_and_slot_boundaries(tmp_path):
    store = EventStore(tmp_path / "relay.db")
    try:
        old = event(1, 10, tags=[["d", "one"], ["p", "old"]])
        newest = event(2, 30)
        other_d = event(3, 20, tags=[["d", "two"]])
        other_author = event(4, 25, pubkey="b" * 64)
        other_kind = event(5, 15, kind=30002)
        for item in (old, newest, other_d, other_author, other_kind):
            store.save(item)
        assert store.query([{"#p": ["old"]}]) == []
        assert store.query([{"limit": 3}]) == [newest, other_author, other_d]
        assert store.query([{"#d": ["one"]}, {"authors": ["b" * 64]}]) == [newest, other_author, other_kind]
        deletion = event(6, 40, kind=5, tags=[["e", newest.id]])
        store.save(deletion)
        assert store.query([{"authors": ["a" * 64], "kinds": [30001], "#d": ["one"]}]) == []
        assert store.connection.execute("SELECT count(*) FROM events").fetchone()[0] == 6
        later = event(7, 50)
        store.save(later)
        assert store.query([{"kinds": [30001], "#d": ["one"], "authors": ["a" * 64]}]) == [later]
    finally:
        store.close()


def test_first_d_empty_d_and_non_addressable_d(tmp_path):
    store = EventStore(tmp_path / "relay.db")
    try:
        items = [event(1, 1, tags=[]), event(2, 2, tags=[["d"]]),
                 event(3, 3, tags=[["d", ""]]),
                 event(4, 4, tags=[["d", "x"], ["d", "y"]]),
                 event(5, 5, tags=[["d", "x"]]),
                 event(6, 6, kind=0, tags=[["d", "x"]]),
                 event(7, 7, kind=0, tags=[["d", "y"]])]
        for item in items:
            store.save(item)
        assert store.query([{}]) == [items[6], items[4], items[2]]
    finally:
        store.close()


@pytest.mark.parametrize("kind", [1, 1415, 1416, 1417, 1418, 9999, 40000])
def test_regular_events_are_not_replaced(tmp_path, kind):
    store = EventStore(tmp_path / "relay.db")
    try:
        first, second = event(1, 10, kind), event(2, 10, kind)
        store.save(second)
        store.save(first)
        assert store.query([{}]) == [first, second]
    finally:
        store.close()


def test_signature_profiles_separate_slots_and_ml_updates_share_slot(tmp_path):
    store = EventStore(tmp_path / "relay.db")
    try:
        classical = event(1, 1, kind=0)
        slh = event(2, 2, kind=0, pubkey='00' + classical.pubkey, tags=[["alg", "SLH-DSA-SHA2-128s"]])
        ml = event(3, 3, kind=0, pubkey="a" * 2624, tags=[["alg", "ML-DSA-44"]])
        tagged_ml = replace(ml, id=f"{4:064x}", created_at=4, tags=[["alg", "ML-DSA-44"]])
        for item in (classical, slh, ml, tagged_ml):
            store.save(item)
        assert store.query([{}]) == [tagged_ml, slh, classical]
    finally:
        store.close()


def test_legacy_backfill_preserves_raw_events_and_is_repeatable(tmp_path):
    path = tmp_path / "relay.db"
    store = EventStore(path)
    old, new = event(1, 1), event(2, 2)
    for item in (old, new):
        store.save(item)
    raw = list(map(tuple, store.connection.execute("SELECT id, raw_json FROM events ORDER BY id")))
    store.connection.execute("DROP TABLE event_replacements")
    store.connection.commit()
    store.close()
    for _ in range(2):
        store = EventStore(path)
        try:
            assert store.query([{}]) == [new]
            assert list(map(tuple, store.connection.execute("SELECT id, raw_json FROM events ORDER BY id"))) == raw
        finally:
            store.close()


def test_failed_projection_write_rolls_back_event_and_tags(tmp_path, monkeypatch):
    store = EventStore(tmp_path / "relay.db")
    def fail(event):
        raise RuntimeError("projection failed")
    monkeypatch.setattr(store, "_index_replacement", fail)
    try:
        with pytest.raises(RuntimeError):
            store.save(event(1, 1))
        assert store.connection.execute("SELECT count(*) FROM events").fetchone()[0] == 0
        assert store.connection.execute("SELECT count(*) FROM event_tags").fetchone()[0] == 0
    finally:
        store.close()


def test_failed_backfill_rolls_back_and_retries(tmp_path, monkeypatch):
    path = tmp_path / "relay.db"
    store = EventStore(path)
    store.save(event(1, 1))
    store.save(event(2, 2))
    store.connection.execute("DROP TABLE event_replacements")
    store.connection.commit()
    store.close()
    original = EventStore._index_replacement
    def fail(self, item):
        original(self, item)
        if item.created_at == 2:
            raise RuntimeError("interrupted backfill")
    with monkeypatch.context() as patch:
        patch.setattr(EventStore, "_index_replacement", fail)
        with pytest.raises(RuntimeError, match="interrupted backfill"):
            EventStore(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='event_replacements'").fetchone() is None
        assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == 2
    store = EventStore(path)
    try:
        assert store.query([{}]) == [event(2, 2)]
    finally:
        store.close()


def test_live_broadcast_suppresses_older_replacements(tmp_path):
    async def run():
        store = SQLiteStorage(tmp_path / "relay.db")
        relay = RelayService(store)
        socket = AsyncMock()
        relay.connections[socket] = {"sub": [{}]}
        old, new = event(1, 1), event(2, 2)
        try:
            await store.save(new)
            await relay.broadcast(new)
            socket.send_json.assert_awaited_once_with(["EVENT", "sub", new.to_dict()])
            socket.send_json.reset_mock()
            await store.save(old)
            await relay.broadcast(old)
            socket.send_json.assert_not_awaited()
        finally:
            await store.close()
    asyncio.run(run())


def test_frequent_address_tag_keeps_scope_secondary_tags_and_tombstones(storage_factory):
    from spurline.access import ReadScope

    async def run():
        store = storage_factory()
        owner = "a" * 64
        scope = ReadScope((37375,), frozenset([owner]))
        filters = [{"authors": [owner], "kinds": [37375], "#d": ["lock"], "limit": 2}]
        try:
            for i in range(1, 40):
                latest = event(i, i, 37375, [["d", "lock"]])
                await store.save(latest)
            secondary = event(40, 40, 37375, [["d", "other"], ["d", "lock"]])
            await store.save(secondary)
            await store.save(event(41, 41, 37375, [["d", "lock"]], "b" * 64))
            assert await store.query(filters, read_scope=scope) == [secondary, latest]
            assert await store.query(filters, read_scope=ReadScope((37375,))) == []
            assert await store.query([dict(filters[0], until=38)], read_scope=scope) == []
            await store.save(event(42, 42, 5, [["e", latest.id]]))
            assert await store.query(filters, read_scope=scope) == [secondary]
        finally:
            await store.close()

    asyncio.run(run())
