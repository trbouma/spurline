import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from spurline.retention import POLICIES, RetentionWorker, expired
from spurline.storage import StorageError
from test_migration import signed
from test_postgres_storage import event
from test_app import create_test_app


def test_retention_configuration(monkeypatch):
    from spurline.config import Settings
    monkeypatch.delenv('SPURLINE_GIFT_WRAP_RETENTION_DAYS', raising=False)
    assert Settings.from_env().gift_wrap_retention_days == 30
    monkeypatch.setenv('SPURLINE_GIFT_WRAP_RETENTION_DAYS', '7')
    assert Settings.from_env().gift_wrap_retention_days == 7
    for value in (0, -1, 36501, True, 7.5, '7'):
        with pytest.raises(ValueError):
            Settings(gift_wrap_retention_days=value)
    for value in ('0', '-1', '36501', '7.5', 'invalid', ''):
        monkeypatch.setenv('SPURLINE_GIFT_WRAP_RETENTION_DAYS', value)
        with pytest.raises(ValueError):
            Settings.from_env()


@pytest.mark.parametrize('days', [7, 60])
def test_configured_retention_contract(storage_factory, days):
    async def run():
        store = storage_factory()
        now = int(time.time())
        age = days * 86400
        old = event(1, kind=1059, timestamp=now-age-10)
        fresh = event(2, kind=1059, timestamp=now-age+10)
        ephemeral = event(3, kind=24421, timestamp=now-601)
        ordinary = event(4, kind=1, timestamp=1)
        for row in (old, fresh, ephemeral, ordinary):
            await store.save(row)
        store.configure_retention(days)
        assert {e.id for e in await store.query([{}])} == {fresh.id, ordinary.id}
        assert await store.query([{'kinds': [1059], 'limit': 1}]) == [fresh]
        assert await store.query([{'ids': [old.id]}]) == []
        assert await store.prune_events(now, 500) == 2
        assert await store.count_events() == 2
        # Raising the limit does not recover physically deleted records.
        store.configure_retention(90)
        assert await store.query([{'ids': [old.id]}]) == []
        await store.close()
    asyncio.run(run())


@pytest.mark.parametrize('days,event_age_days,accepted', [(7, 10, False), (30, 10, True), (60, 40, True)])
def test_configured_websocket_policy(tmp_path, days, event_age_days, accepted):
    from spurline.config import Settings
    from spurline.main import create_app
    app = create_app(Settings(database_path=tmp_path / 'relay.sqlite3',
                              gift_wrap_retention_days=days))
    assert app.state.retention.gift_wrap_days == days
    row = signed(kind=1059, timestamp=int(time.time())-event_age_days*86400)
    with TestClient(app) as client:
        with client.websocket_connect('/') as ws:
            ws.send_json(['REQ', 'live', {'kinds': [1059]}])
            assert ws.receive_json() == ['EOSE', 'live']
            ws.send_json(['EVENT', row.to_dict()])
            assert ws.receive_json()[:3] == ['OK', row.id, accepted]
            if accepted:
                assert ws.receive_json() == ['EVENT', 'live', row.to_dict()]
            ws.send_json(['REQ', 'replay', {'ids': [row.id]}])
            if accepted:
                assert ws.receive_json() == ['EVENT', 'replay', row.to_dict()]
            assert ws.receive_json() == ['EOSE', 'replay']


def test_configured_boundary_and_ephemeral_policy():
    now = 10000000
    for days in (7, 30, 60):
        cutoff = now-days*86400
        assert expired(event(1, kind=1059, timestamp=cutoff-1), now, gift_wrap_days=days)
        assert not expired(event(1, kind=1059, timestamp=cutoff), now, gift_wrap_days=days)
        assert expired(event(1, kind=24421, timestamp=now-601), now, gift_wrap_days=days)
        assert not expired(event(1, kind=24421, timestamp=now-600), now, gift_wrap_days=days)


def test_worker_reports_configured_window(caplog):
    import logging
    caplog.set_level(logging.INFO, logger='uvicorn.error.retention')
    async def run():
        class Store:
            async def prune_events(self, *args):
                worker.stopping.set()
                return 0
        worker = RetentionWorker(Store(), gift_wrap_days=7)
        await worker.run()
    asyncio.run(run())
    assert 'kind 1059=7 days' in caplog.text


@pytest.mark.parametrize('kind,age', [(20000, 600), (24421, 600), (29999, 600), (1059, 2592000)])
def test_boundary(kind, age):
    now = 4000000
    assert expired(event(1, kind=kind, timestamp=now-age-1), now)
    assert not expired(event(1, kind=kind, timestamp=now-age), now)
    assert not expired(event(1, kind=kind, timestamp=now-age+1), now)


@pytest.mark.parametrize('kind', [1, 5, 1415, 1416, 1418, 19999, 30000, 30078])
def test_other_kinds_untouched(kind):
    assert not expired(event(1, kind=kind, timestamp=0), 4000000)


def test_retention_contract(storage_factory):
    async def run():
        store = storage_factory()
        now = int(time.time())
        stale, keep = [], []
        for low, high, age in POLICIES:
            for kind in {low, high}:
                for offset in (-1, 0, 1):
                    row = event(len(stale)+len(keep)+1, kind=kind, timestamp=now-age+offset,
                                tags=[['p', 'ab'*32], ['p', 'cd'*1312], ['x', 'test'], ['x', 'test']])
                    (stale if offset < 0 else keep).append(row)
        keep += [event(99, kind=1418, timestamp=1), event(100, kind=30078, timestamp=1)]
        for row in stale + keep:
            await store.save(row)
        # Compare at a fixed clock; the direct store remains available to offline
        # migration comparisons, which must inspect even expired signed bodies.
        raw = store.witness_store
        assert len(raw.query([{}])) == len(stale)+len(keep)
        visible = raw.query([{}], now)
        assert {e.id for e in visible} == {e.id for e in keep}
        assert raw.query([{'ids': [stale[0].id]}], now) == []
        assert {e.id for e in raw.query([{'#x': ['test']}], now)} == {e.id for e in keep[:-2]}
        # Hidden expired events cannot consume the replay limit.
        assert raw.query([{'kinds': [1418, 1059], 'until': now-2592001, 'limit': 1}], now) == [keep[-2]]
        deleted = 0
        for _ in range(5):
            batch = await store.prune_events(now, 1)
            assert 0 <= batch <= 2
            deleted += batch
            if not batch:
                break
        assert deleted == len(stale)
        assert await store.count_events() == len(keep)
        assert {e.id for e in raw.query([{}])} == {e.id for e in keep}
        if hasattr(raw, 'connection'):
            for table in ('event_tags', 'matched_tags', 'event_authors'):
                for row in stale:
                    assert raw.connection.execute(f'SELECT count(*) FROM {table} WHERE event_id=?', (row.id,)).fetchone()[0] == 0
        else:
            with raw.pool.connection() as db:
                for table in ('sp_tags', 'sp_p_refs'):
                    assert db.execute(f'SELECT count(*) AS n FROM {table} WHERE event_id=ANY(%s)',
                                      ([bytes.fromhex(r.id) for r in stale],)).fetchone()['n'] == 0
        await store.close()
    asyncio.run(run())


def test_worker_retries_failure_and_waits_for_shutdown():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        class Store:
            async def prune_events(self, now, batch_size):
                calls.append((now, batch_size))
                if len(calls) == 1:
                    raise StorageError('injected failure')
                entered.set()
                await release.wait()
                return 1
        worker = RetentionWorker(Store(), interval=.001)
        task = asyncio.create_task(worker.run())
        await asyncio.wait_for(entered.wait(), 2)
        worker.stopping.set()
        assert not task.done()
        release.set()
        await asyncio.wait_for(task, 2)
        assert len(calls) == 2
    asyncio.run(run())


def test_cleanup_with_concurrent_publication(storage_factory):
    async def run():
        store = storage_factory()
        now = int(time.time())
        for n in range(1, 21):
            await store.save(event(n, kind=24421, timestamp=now-1000))
        fresh = [event(n, kind=1059, timestamp=now) for n in range(100, 120)]
        async def publish():
            for row in fresh:
                await store.save(row)
        async def prune():
            while await store.prune_events(now, 3):
                await asyncio.sleep(0)
        await asyncio.gather(publish(), prune())
        assert await store.count_events() == len(fresh)
        assert {e.id for e in await store.query([{}])} == {e.id for e in fresh}
        await store.close()
    asyncio.run(run())


@pytest.mark.parametrize('key,tags', [('cd'*1312, [['alg', 'ML-DSA-44']]), ('00'+'ab'*32, [['alg', 'SLH-DSA-SHA2-128s']])])
def test_pq_authors_follow_same_retention(storage_factory, key, tags):
    async def run():
        store = storage_factory()
        row = event(1, key=key, tags=tags, kind=1059, timestamp=1)
        await store.save(row)
        assert store.witness_store.query([{}]) == [row]
        assert await store.query([{}]) == []
        assert await store.prune_events(4000000, 500) == 1
        assert await store.count_events() == 0
        await store.close()
    asyncio.run(run())


def test_witness_evidence_and_deletion_tombstones_preserved(storage_factory):
    async def run():
        store = storage_factory()
        row = event(1, kind=1059, timestamp=1)
        job = {'subject': row.to_dict(), 'signed_event_digest': 'a'*64}
        store.witness_store.save(row, witness_job=job)
        receipt = event(2, kind=1418, timestamp=1)
        store.witness_store.save(receipt, completed=job['signed_event_digest'])
        deletion = event(3, kind=5, tags=[['e', row.id]])
        await store.save(deletion)
        evidence = store.witness_store.witness_rows(job['signed_event_digest'])
        assert await store.prune_events(4000000, 500) == 1
        assert store.witness_store.witness_rows(job['signed_event_digest']) == evidence
        assert {e.id for e in await store.query([{}])} == {receipt.id, deletion.id}
        # A replay into raw storage cannot erase the separate deletion tombstone.
        await store.save(row)
        assert store.witness_store.query([{'ids': [row.id]}]) == []
        await store.close()
    asyncio.run(run())


@pytest.mark.parametrize('kind,age', [(24421, 600), (1059, 2592000)])
def test_expired_publication_rejected_and_live_delivery_preserved(tmp_path, kind, age):
    app = create_test_app(tmp_path)
    old = signed(kind=kind, timestamp=int(time.time())-age-10)
    fresh = signed(kind=kind, timestamp=int(time.time()))
    with TestClient(app) as client:
        with client.websocket_connect('/') as ws:
            ws.send_json(['REQ', 'live', {'kinds': [kind]}])
            assert ws.receive_json() == ['EOSE', 'live']
            ws.send_json(['EVENT', old.to_dict()])
            reply = ws.receive_json()
            assert reply[:3] == ['OK', old.id, False]
            assert 'retention' in reply[3]
            ws.send_json(['EVENT', fresh.to_dict()])
            assert ws.receive_json()[:3] == ['OK', fresh.id, True]
            assert ws.receive_json() == ['EVENT', 'live', fresh.to_dict()]
            ws.send_json(['REQ', 'replay', {'ids': [fresh.id]}])
            assert ws.receive_json() == ['EVENT', 'replay', fresh.to_dict()]
            assert ws.receive_json() == ['EOSE', 'replay']


def test_postgres_retention_skips_locked_worker_and_rows(postgres_url):
    from spurline.postgres import PostgreSQLEventStore
    store = PostgreSQLEventStore(postgres_url)
    try:
        row = event(1, kind=1059, timestamp=1)
        store.save(row)
        with store.pool.connection() as db:
            db.execute('SELECT pg_advisory_xact_lock(73419004)')
            assert store.prune_events(4000000, 500) == 0
        with store.pool.connection() as db:
            db.execute('SELECT id FROM sp_events FOR UPDATE')
            assert store.prune_events(4000000, 500) == 0
        assert store.prune_events(4000000, 500) == 1
    finally:
        store.close()


def test_postgres_failure_rolls_back_children(postgres_url):
    from spurline.postgres import PostgreSQLEventStore
    store = PostgreSQLEventStore(postgres_url)
    row = event(1, kind=24421, timestamp=1, tags=[['x', 'test']])
    try:
        store.save(row)
        with store.pool.connection() as db:
            db.execute("""CREATE FUNCTION fail_retention() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'injected'; END $$""")
            db.execute('CREATE TRIGGER fail_retention BEFORE DELETE ON sp_events FOR EACH ROW EXECUTE FUNCTION fail_retention()')
        with pytest.raises(StorageError):
            store.prune_events(4000000, 500)
        assert store.query([{'#x': ['test']}]) == [row]
    finally:
        store.close()


def test_sqlite_failure_rolls_back_children(tmp_path):
    import sqlite3
    from spurline.store import EventStore
    store = EventStore(tmp_path / 'retention.sqlite3')
    row = event(1, kind=24421, timestamp=1, tags=[['x', 'test']])
    try:
        store.save(row)
        store.connection.execute("""CREATE TRIGGER fail_retention BEFORE DELETE ON events
            BEGIN SELECT RAISE(ABORT, 'injected'); END""")
        with pytest.raises(sqlite3.Error):
            store.prune_events(4000000, 500)
        assert store.query([{'#x': ['test']}]) == [row]
    finally:
        store.close()
