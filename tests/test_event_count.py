import asyncio

from fastapi.testclient import TestClient

from spurline.main import create_app
from spurline.storage import EventCountCache, StorageError
from test_commissioning import settings_for


def test_count_cache_coalesces_refreshes_and_failures():
    class Store:
        calls = 0
        fail = False

        async def count_events(self):
            self.calls += 1
            await asyncio.sleep(0)
            if self.fail:
                raise StorageError('unavailable')
            return 2098831

    async def run():
        store = Store()
        cache = EventCountCache(store)
        assert await asyncio.gather(*(cache.get() for _ in range(20))) == [2098831]*20
        assert store.calls == 1
        cache.expires = 0
        store.fail = True
        assert await cache.get() is None
        assert await cache.get() is None
        assert store.calls == 2
        cache.expires = 0
        store.fail = False
        assert await cache.get() == 2098831
    asyncio.run(run())


def test_dashboard_count_and_json_requests(tmp_path, monkeypatch):
    app = create_app(settings_for(tmp_path))
    calls = []

    async def count():
        calls.append(True)
        return 2098831

    monkeypatch.setattr(app.state.store, 'count_events', count)
    with TestClient(app) as client:
        assert client.get('/').status_code == 200
        assert not calls
        for _ in range(2):
            response = client.get('/', headers={'accept': 'text/html'})
            assert response.status_code == 200
            assert '<dt>Stored events</dt><dd>2,098,831</dd>' in response.text
            assert 'Durable SQLite storage' not in response.text
        assert len(calls) == 1


def test_dashboard_count_failure_is_not_zero(tmp_path, monkeypatch):
    app = create_app(settings_for(tmp_path))

    async def count():
        raise StorageError('database unavailable')

    monkeypatch.setattr(app.state.store, 'count_events', count)
    with TestClient(app) as client:
        response = client.get('/', headers={'accept': 'text/html'})
        assert response.status_code == 200
        assert '<dt>Stored events</dt><dd>Unavailable</dd>' in response.text
