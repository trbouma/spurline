import asyncio
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from spurline.config import Settings
from spurline.main import create_app
from spurline.statistics import StatisticsWorker, make_snapshot, render_statistics
from spurline.storage import StorageError
from test_commissioning import settings_for
from test_migration import signed


def test_saved_statistics_contract(storage_factory):
    async def run():
        store = storage_factory()
        try:
            assert await store.read_statistics() is None
            await store.refresh_statistics(3600, 60)
            empty = await store.read_statistics()
            assert empty['total'] == 0
            assert empty['kinds'] == []
            event = signed(kind=30000, content='old')
            newer = signed(kind=30000, content='new', timestamp=event.created_at + 1)
            for row in (event, newer, newer):
                await store.save(row)
            # A fresh summary remains unchanged even after publication.
            await store.refresh_statistics(3600, 60)
            assert await store.read_statistics() == empty
            await store.refresh_statistics(0, 60)
            saved = await store.read_statistics()
            assert saved['total'] == 2
            assert saved['kinds'] == [{'kind': 30000, 'count': 2}]
            assert len(await store.query([{}])) == 1
        finally:
            await store.close()
        store = storage_factory()
        try:
            assert await store.read_statistics() == saved
        finally:
            await store.close()
    asyncio.run(run())


def test_worker_failure_retains_saved_summary():
    snapshot = make_snapshot(1, [(1, 5)])
    class Store:
        async def read_statistics(self):
            return snapshot

        async def refresh_statistics(self, interval, timeout):
            worker.stopping.set()
            raise StorageError('timeout')

    async def run():
        nonlocal worker
        worker = StatisticsWorker(Store(), 3600, 60)
        await worker.run()
        assert worker.snapshot == snapshot
    worker = None
    asyncio.run(run())


def test_failed_collection_keeps_persisted_summary(storage_factory, monkeypatch):
    async def run():
        store = storage_factory()
        try:
            await store.refresh_statistics(0, 60)
            saved = await store.read_statistics()
            def fail(*args):
                raise StorageError('injected collection failure')
            monkeypatch.setattr('spurline.statistics.make_snapshot', fail)
            with pytest.raises(StorageError):
                await store.refresh_statistics(0, 60)
            assert await store.read_statistics() == saved
        finally:
            await store.close()
    asyncio.run(run())


def test_postgres_refresh_skips_when_another_worker_holds_lock(postgres_url):
    from spurline.postgres import PostgreSQLEventStore
    store = PostgreSQLEventStore(postgres_url)
    try:
        with store.pool.connection() as db:
            db.execute('SELECT pg_advisory_xact_lock(73419003)')
            store.refresh_statistics(0, 1)
            assert store.read_statistics() is None
        store.refresh_statistics(0, 1)
        assert store.read_statistics()['total'] == 0
    finally:
        store.close()


def test_worker_uses_fresh_summary_without_rescanning():
    import time
    async def run():
        saved = make_snapshot(time.time(), [(1418, 2)])
        class Store:
            async def read_statistics(self):
                worker.stopping.set()
                return saved
            async def refresh_statistics(self, *args):
                raise AssertionError('Fresh summary must not be recollected')
        worker = StatisticsWorker(Store(), 86400, 60)
        await worker.run()
        assert worker.snapshot == saved
    asyncio.run(run())


def test_postgres_statistics_timeout_preserves_summary(postgres_url):
    from spurline.postgres import PostgreSQLEventStore
    store = PostgreSQLEventStore(postgres_url)
    try:
        store.refresh_statistics(0, 1)
        saved = store.read_statistics()
        with store.pool.connection() as db:
            db.execute('LOCK TABLE sp_events IN ACCESS EXCLUSIVE MODE')
            with pytest.raises(StorageError):
                store.refresh_statistics(0, 1)
        assert store.read_statistics() == saved
        store.refresh_statistics(0, 1)
        assert store.read_statistics()['total'] == 0
    finally:
        store.close()


def test_daily_configuration(monkeypatch):
    monkeypatch.setenv('SPURLINE_STATISTICS_INTERVAL_SECONDS', '86400')
    assert Settings.from_env().statistics_interval_seconds == 86400
    for overrides in ({'statistics_interval_seconds': 0}, {'statistics_timeout_seconds': 0}):
        with pytest.raises(ValueError):
            replace(Settings(), **overrides)


def test_pages_read_same_summary_without_scanning(tmp_path, monkeypatch):
    app = create_app(settings_for(tmp_path))
    async def run():
        return
    monkeypatch.setattr(app.state.statistics, 'run', run)
    async def forbidden(*args):
        raise AssertionError('HTTP requests must not count or refresh')
    monkeypatch.setattr(app.state.store, 'refresh_statistics', forbidden)
    monkeypatch.setattr(app.state.store, 'count_events', forbidden)
    app.state.statistics.snapshot = make_snapshot(1700000000, [(1, 2098831)])
    with TestClient(app) as client:
        home = client.get('/', headers={'accept': 'text/html'}).text
        assert '<dt>Stored events</dt><dd>2,098,831</dd>' in home
        assert 'href="statistics"' in home
        page = client.get('/statistics')
        assert page.status_code == 200
        assert '2,098,831' in page.text
        assert '100.00%' in page.text
        assert 'Summary is overdue' in page.text
        witness = client.get('/witness').text
        for kind in (1415, 1416):
            assert f'Subject (kind {kind})</dt><dd>0' in witness
        assert 'Witness receipts (kind 1418)</dt><dd>0' in witness
        assert client.get('/health').status_code == 200


def test_witness_counts_use_configured_kinds_and_saved_summary(tmp_path, monkeypatch):
    app = create_app(replace(settings_for(tmp_path), witness_kinds=(1, 1417)))
    async def idle():
        pass
    monkeypatch.setattr(app.state.statistics, 'run', idle)
    with TestClient(app) as client:
        page = client.get('/witness').text
        assert 'Awaiting first summary' in page
        assert 'Subject (kind 1417)</dt><dd>Pending' in page
        app.state.statistics.snapshot = make_snapshot(1700000000, [(1, 1234), (1415, 9), (1418, 42)])
        page = client.get('/witness').text
        assert 'Subject (kind 1)</dt><dd>1,234' in page
        assert 'Subject (kind 1417)</dt><dd>0' in page
        assert 'Subject (kind 1415)' not in page
        assert 'Witness receipts (kind 1418)</dt><dd>42' in page
        assert '2023-11-14 22:13:20 UTC' in page


def test_chart_other_and_empty_states():
    assert 'Statistics are not available yet' in render_statistics(None, 3600)
    assert 'No stored events.' in render_statistics(make_snapshot(1, []), 3600)
    page = render_statistics(make_snapshot(1, [(kind, 10) for kind in range(12)]), 86400)
    assert 'Other: 40' in page
    assert '<th scope="row">11</th>' in page
    assert 'conic-gradient' in page


def test_worker_shutdown_waits_for_refresh():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        class Store:
            async def read_statistics(self):
                return None
            async def refresh_statistics(self, interval, timeout):
                entered.set()
                await release.wait()
        worker = StatisticsWorker(Store(), 3600, 60)
        task = asyncio.create_task(worker.run())
        await entered.wait()
        worker.stopping.set()
        assert not task.done()
        release.set()
        await asyncio.wait_for(task, 1)
    asyncio.run(run())


def test_public_snapshot_excludes_protected_counts_without_changing_saved_counts():
    from spurline.statistics import make_snapshot, public_snapshot
    saved = make_snapshot(100, [(37375, 900), (1, 3), (37376, 2)])
    assert public_snapshot(saved, ()) == saved
    assert public_snapshot(saved, (37375,)) == make_snapshot(100, [(1, 3), (37376, 2)])
    grouped = public_snapshot(saved, (37375, 37376))
    assert grouped == dict(make_snapshot(100, [(1, 3)]), total=905, protected_total=902)
    page = render_statistics(grouped, 3600, protected_count=2)
    assert 'Protected events (combined)</th><td>902</td><td>99.67%' in page
    assert '37375' not in page and '37376' not in page
    empty = render_statistics(public_snapshot(make_snapshot(100, []), (37375, 37376)), 3600, protected_count=2)
    assert 'Protected events (combined)</th><td>0</td>' in empty
    assert public_snapshot(None, (37375,)) is None
    assert saved['total'] == 905


@pytest.mark.parametrize('kinds', [(37375,), (37375, 37376)])
def test_aggregate_visibility_on_both_pages(tmp_path, monkeypatch, kinds):
    app = create_app(replace(settings_for(tmp_path), public_url='wss://relay.example', protected_kinds=kinds))
    async def idle():
        pass
    monkeypatch.setattr(app.state.statistics, 'run', idle)
    app.state.statistics.snapshot = make_snapshot(100, [(37375, 1500), (1, 300)])
    with TestClient(app) as client:
        for path in ['/', '/statistics']:
            page = client.get(path, headers={'accept': 'text/html'}).text
            if len(kinds) == 1:
                assert 'Stored events (public kinds)' in page and '>300<' in page
                assert '1,500' not in page and '1,800' not in page
                assert 'Protected events (combined)' not in page
            else:
                assert 'Protected events (combined)' in page
                assert '>1,500<' in page and '>1,800<' in page
