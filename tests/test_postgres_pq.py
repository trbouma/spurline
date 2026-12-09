import asyncio

from spurline.events import validate_event
from spurline.namespaces import author_reference
from stroma.event_algorithms import select_algorithm
from test_pq import backend, key, pq_event


def test_pq_signed_event_round_trip(storage_factory, backend, key):
    raw = pq_event(key, backend)
    profile = select_algorithm(raw['pubkey'], raw['tags'])
    stored = validate_event(raw, pq_backend=backend)
    async def run():
        store = storage_factory()
        try:
            assert await store.save(stored)
            result = await store.query([{'authors': [author_reference(profile, raw['pubkey'])]}])
            assert [r.to_dict() for r in result] == [raw]
            validate_event(result[0].to_dict(), pq_backend=backend)
        finally:
            await store.close()
    asyncio.run(run())
