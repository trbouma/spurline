import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from stroma import Event, Keys

from spurline.config import Settings
from spurline.events import validate_event
from spurline.events import EventValidationError
from spurline.main import RelayService, create_app
from spurline.storage import EventStorage
from spurline.storage import SQLiteStorage


def signed_event(number=0):
    event = Event(kind=1, content=f"publication {number}")
    event.sign(Keys())
    return event.data()


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.001)


@pytest.mark.parametrize('witness', [False, True])
def test_concurrent_burst_waits_then_persists_and_broadcasts(tmp_path, monkeypatch, witness):
    release = threading.Event()
    lock = threading.Lock()
    active = peak = calls = 0
    def validate(*args, **kwargs):
        nonlocal active, peak, calls
        with lock:
            active += 1
            calls += 1
            peak = max(peak, active)
        try:
            assert release.wait(5)
            return validate_event(*args, **kwargs)
        finally:
            with lock:
                active -= 1
    monkeypatch.setattr('spurline.main.validate_event', validate)
    async def run():
        store = SQLiteStorage(tmp_path / 'relay.db')
        relay = RelayService(store, verification_concurrency=2,
                             verification_queue_limit=8, verification_wait_seconds=3)
        if witness:
            relay.witness = SimpleNamespace(accept=store._store.save)
        observer = AsyncMock()
        relay.connections[observer] = {'watch': [{'kinds': [1]}]}
        events = [signed_event(i) for i in range(8)]
        sockets = [AsyncMock() for _ in events]
        tasks = [asyncio.create_task(relay._handle_event(ws, ['EVENT', event]))
                 for ws, event in zip(sockets, events)]
        try:
            await until(lambda: relay.verification_waiters == 6 and calls == 2)
            assert all(not ws.send_json.called for ws in sockets)
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            assert peak == 2 and calls == 8
            assert relay.verification_waiters == 0
            for ws, event in zip(sockets, events):
                ws.send_json.assert_awaited_once_with(['OK', event['id'], True, ''])
            assert {event.id for event in await store.query([{}])} == {event['id'] for event in events}
            assert observer.send_json.await_count == 8
            duplicate = AsyncMock()
            await relay._handle_event(duplicate, ['EVENT', events[0]])
            assert duplicate.send_json.call_args.args[0][3].startswith('duplicate:')
            assert observer.send_json.await_count == 8
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await store.close()
    asyncio.run(run())


def test_queue_full_timeout_and_waiter_cancellation_do_not_validate_or_store(monkeypatch):
    validate = AsyncMock()  # Must never be reached while admission is blocked.
    monkeypatch.setattr('spurline.main.validate_event', validate)
    async def run():
        store = AsyncMock(spec=EventStorage)
        relay = RelayService(store, verification_concurrency=1,
                             verification_queue_limit=1, verification_wait_seconds=.1)
        await relay.verifications.acquire()
        raw = signed_event()
        first, second = AsyncMock(), AsyncMock()
        task = asyncio.create_task(relay._handle_event(first, ['EVENT', raw]))
        await until(lambda: relay.verification_waiters == 1)
        await relay._handle_event(second, ['EVENT', raw])
        assert second.send_json.call_args.args[0] == [
            'OK', raw['id'], False, 'rate-limited: verification capacity reached (queue full)']
        await asyncio.wait_for(task, 2)
        assert 'wait timed out' in first.send_json.call_args.args[0][3]
        assert relay.verification_waiters == 0
        cancelled_socket = AsyncMock()
        task = asyncio.create_task(relay._handle_event(cancelled_socket, ['EVENT', raw]))
        await until(lambda: relay.verification_waiters == 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert relay.verification_waiters == 0
        cancelled_socket.send_json.assert_not_called()
        validate.assert_not_called()
        store.save.assert_not_called()
        relay.verifications.release()
        # Admission can be reused after both timeout and cancellation.
        async with relay.verification_slot():
            assert relay.verifications.locked()
        assert not relay.verifications.locked()
    asyncio.run(run())


@pytest.mark.parametrize('stage', ['validation', 'witness'])
def test_repeated_cancellation_keeps_native_work_slot(monkeypatch, stage):
    entered, release = threading.Event(), threading.Event()
    def block():
        entered.set()
        assert release.wait(5)
    def validate(*args, **kwargs):
        if stage == 'validation':
            block()
        return validate_event(*args, **kwargs)
    def accept(event):
        block()
        return True
    monkeypatch.setattr('spurline.main.validate_event', validate)
    async def run():
        relay = RelayService(AsyncMock(spec=EventStorage), verification_concurrency=1, verification_queue_limit=0)
        if stage == 'witness':
            relay.witness = SimpleNamespace(accept=accept)
        socket = AsyncMock()
        task = asyncio.create_task(relay._handle_event(socket, ['EVENT', signed_event()]))
        try:
            await until(entered.is_set)
            task.cancel()
            await asyncio.sleep(.01)
            task.cancel()
            await asyncio.sleep(.01)
            assert relay.verifications.locked() and not task.done()
            refused = AsyncMock()
            await relay._handle_event(refused, ['EVENT', signed_event(1)])
            assert refused.send_json.call_args.args[0][2] is False
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not relay.verifications.locked()
            socket.send_json.assert_not_called()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_queue_does_not_block_health_or_other_subscriptions(tmp_path):
    app = create_app(Settings(database_path=tmp_path / 'relay.db',
                              verification_concurrency=1, verification_queue_limit=2,
                              verification_wait_seconds=2))
    async def run():
        relay = app.state.relay
        await relay.verifications.acquire()
        publisher = AsyncMock()
        task = asyncio.create_task(relay._handle_event(publisher, ['EVENT', signed_event()]))
        try:
            await until(lambda: relay.verification_waiters == 1)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                response = await asyncio.wait_for(client.get('/health'), .5)
            assert response.status_code == 200 and not task.done()
            reader = AsyncMock()
            relay.connections[reader] = {}
            await asyncio.wait_for(relay._handle_req(reader, ['REQ', 'read', {}]), .5)
            reader.send_json.assert_awaited_once_with(['EOSE', 'read'])
        finally:
            relay.verifications.release()
            await task
            await app.state.store.close()
    asyncio.run(run())


@pytest.mark.parametrize('options', [
    {'verification_queue_limit': -1}, {'verification_queue_limit': 1.5},
    {'verification_wait_seconds': 0}, {'verification_wait_seconds': -1},
    {'verification_wait_seconds': float('nan')}, {'verification_wait_seconds': float('inf')},
])
def test_invalid_admission_settings(options):
    with pytest.raises(ValueError):
        Settings(**options)


def test_admission_settings_from_environment(monkeypatch):
    monkeypatch.setenv('SPURLINE_VERIFICATION_QUEUE_LIMIT', '12')
    monkeypatch.setenv('SPURLINE_VERIFICATION_WAIT_SECONDS', '2.5')
    settings = Settings.from_env()
    assert settings.verification_queue_limit == 12
    assert settings.verification_wait_seconds == 2.5


@pytest.mark.parametrize('failure', [EventValidationError('invalid signature'), RuntimeError('backend unavailable')])
def test_failed_verification_releases_capacity(monkeypatch, failure):
    original = validate_event
    def validate(raw, **kwargs):
        if raw['content'] == 'publication 0':
            raise failure
        return original(raw, **kwargs)
    monkeypatch.setattr('spurline.main.validate_event', validate)
    async def run():
        store = AsyncMock(spec=EventStorage)
        store.save.return_value = True
        relay = RelayService(store, verification_concurrency=1)
        rejected, accepted = AsyncMock(), AsyncMock()
        await relay._handle_event(rejected, ['EVENT', signed_event(0)])
        assert rejected.send_json.call_args.args[0][2] is False
        store.save.assert_not_called()
        await relay._handle_event(accepted, ['EVENT', signed_event(1)])
        assert accepted.send_json.call_args.args[0][2] is True
        store.save.assert_awaited_once()
        assert not relay.verifications.locked()
    asyncio.run(run())
