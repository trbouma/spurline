import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from spurline.events import StoredEvent
from spurline.filters import matches_any_filter
from spurline.postgres import PostgreSQLStorage
from spurline.storage import StorageError


def event(n, *, key='ab'*32, kind=1, tags=None, timestamp=None):
    return StoredEvent(id=f'{n:064x}', pubkey=key, kind=kind, created_at=n if timestamp is None else timestamp,
                       tags=tags or [], content='record\0with Unicode: é', sig='ff'*64)


def test_profile_namespaces_filters_and_deletions(storage_factory):
    async def run():
        store = storage_factory()
        key = 'ab'*32
        slh = 'SLH-DSA-SHA2-128s'
        mlkey = 'cd'*1312
        rows = [event(1, kind=30000, tags=[['d', 'x:y']]),
                event(2, key='00'+key, kind=30000, tags=[['alg', slh], ['d', 'x:y']]),
                event(3, key=mlkey, tags=[['alg', 'ML-DSA-44'], ['p', mlkey], ['a', f'30000:{mlkey}:x:y']]),
                event(4, key=mlkey, tags=[['alg', 'ML-DSA-44'], ['p', f'ML-DSA-44~{mlkey}']])]
        try:
            for row in rows:
                await store.save(row)
            cases = [({'authors': [key]}, [rows[0]]),
                     ({'authors': [f'{slh}~00{key}']}, [rows[1]]),
                     ({'authors': [f'ML-DSA-44~{mlkey}']}, rows[2:][::-1]),
                     ({'#p': [mlkey]}, rows[2:][::-1]),
                     ({'#p': [f'ML-DSA-44~{mlkey}']}, rows[2:][::-1]),
                     ({'#a': [f'30000:ML-DSA-44~{mlkey}:x:y']}, [rows[2]]),
                     ({'authors': ['UNKNOWN~' + key]}, [])]
            for filters, expected in cases:
                assert await store.query([filters]) == expected
                assert sorted([r for r in rows if matches_any_filter(r, [filters])], key=lambda r: -r.created_at) == expected
            # A Schnorr deletion cannot delete the same key's SLH event.
            await store.save(event(5, kind=5, tags=[['e', rows[1].id]]))
            assert await store.query([{'ids': [rows[1].id]}]) == [rows[1]]
            await store.save(event(6, key='00'+key, kind=5, tags=[['alg', slh], ['e', rows[1].id]]))
            assert await store.query([{'ids': [rows[1].id]}]) == []
            future = event(9)
            await store.save(event(7, kind=5, tags=[['e', future.id]]))
            await store.save(future)
            assert await store.query([{'ids': [future.id]}]) == []
        finally:
            await store.close()
    asyncio.run(run())


def test_shared_filter_contract(storage_factory):
    async def run():
        store = storage_factory()
        rows = [event(i+1, key=('ab' if i%2 else 'cd')*32, kind=1 if i%3 else 1415,
                      timestamp=i//2, tags=[['p', 'recipient'], ['x', 'even' if i%2 else 'odd']]) for i in range(30)]
        try:
            for row in reversed(rows):
                await store.save(row)
            filters = [[{}], [{'kinds': []}], [{'authors': []}], [{'#p': []}],
                       [{'authors': ['ab'], 'since': 4, 'until': 10}],
                       [{'#x': ['even'], 'kinds': [1]}], [{'ids': ['000']}],
                       [{'kinds': [1415]}, {'#x': ['even']}], [{'#x': ["' OR 1=1 --"]}]]
            for query in filters:
                expected = sorted([r for r in rows if matches_any_filter(r, query)], key=lambda r: (-r.created_at, r.id))
                assert await store.query(query) == expected
            assert len(await store.query([{'limit': 4}])) == 4
        finally:
            await store.close()
    asyncio.run(run())


def test_tag_candidate_union_and_intersection_contract(storage_factory):
    """Tag candidates must preserve namespace, AND/OR, ordering and limits."""
    async def run():
        store = storage_factory()
        key, mlkey = 'ab'*32, 'cd'*1312
        slh = 'SLH-DSA-SHA2-128s~00' + key
        rows = [
            event(1, timestamp=20, tags=[['p', key], ['p', 'literal'], ['t', 'x'], ['t', 'x']]),
            event(2, timestamp=20, tags=[['p', slh], ['t', 'x']]),
            event(3, timestamp=20, tags=[['p', 'literal'], ['t', 'y']]),
            event(4, timestamp=21, tags=[['p', mlkey], ['p', 'ML-DSA-44~'+mlkey], ['t', 'x']]),
            event(5, timestamp=22, tags=[['p', key], ['t', 'y']]),
            event(6, timestamp=23, tags=[['p', 'UNKNOWN~'+key], ['t', 'x']]),
            event(7, kind=1415, timestamp=24, tags=[['p', key], ['p', slh], ['t', 'x']]),
            event(8, timestamp=25, tags=[['a', '30000:'+mlkey+':record'], ['x', 'value\0é']]),
        ]
        queries = [
            [{'#p': [key]}], [{'#p': [slh]}], [{'#p': [mlkey]}],
            [{'#p': ['ML-DSA-44~'+mlkey]}], [{'#p': [key, 'literal', key]}],
            [{'#p': ['literal', 'literal']}], [{'#p': [key, slh, mlkey, 'literal']}],
            [{'#p': [key, 'literal'], '#t': ['x']}],
            [{'#p': [key], '#t': ['y'], 'since': 22, 'until': 22}],
            [{'#p': [key, 'literal'], 'kinds': [1], 'limit': 2}],
            [{'#p': ['literal'], 'limit': 1}, {'#p': [key], 'limit': 3}],
            [{'#p': [key], 'authors': [key[:4]]}],
            [{'#p': ['literal'], 'ids': [rows[0].id]}],
            [{'#p': ['literal'], 'ids': ['000']}],
            [{'#p': ['UNKNOWN~'+key]}],
            [{'#a': ['30000:ML-DSA-44~'+mlkey+':record'], '#x': ['value\0é']}],
            [{'#p': []}], [{'#p': ['missing']}], [{'#t': ['literal']}],
            [{'#missing': ['x']}], [{'#p': ['00'*32]}],
            [{'#p': ['missing']}, {'#t': ['y']}],
            [{'#p': [key], '#t': []}], [{'#p': [key], 'kinds': []}],
            [{'#p': [key, 'literal'], 'since': 21, 'until': 20}],
        ]
        from spurline.filters import filter_limit
        try:
            for row in reversed(rows):
                await store.save(row)
            for query in queries:
                expected = sorted((r for r in rows if matches_any_filter(r, query)),
                                  key=lambda r: (-r.created_at, r.id))[:filter_limit(query)]
                assert await store.query(query) == expected, query
        finally:
            await store.close()
    asyncio.run(run())


def test_tag_candidates_apply_visibility_before_limit(storage_factory):
    async def run():
        store = storage_factory()
        key = 'ab'*32
        old = event(1, kind=30000, timestamp=10, tags=[['d', 'record'], ['p', key], ['t', 'old-only']])
        new = event(2, kind=30000, timestamp=20, tags=[['d', 'record'], ['p', 'literal']])
        visible = event(3, timestamp=15, tags=[['p', key], ['p', 'literal']])
        deleted = event(4, timestamp=30, tags=[['p', key]])
        deletion = event(5, kind=5, timestamp=40, tags=[['e', deleted.id]])
        try:
            for row in (old, new, visible, deleted, deletion):
                await store.save(row)
            assert await store.query([{'#p': [key], 'limit': 1}]) == [visible]
            assert await store.query([{'#p': [key, 'literal'], 'limit': 2}]) == [new, visible]
            assert await store.query([{'#t': ['old-only']}]) == []
            assert await store.query([{'#p': [key], 'until': 10}]) == []
            assert await store.query([{'#p': [key], 'ids': [deleted.id]}]) == []
        finally:
            await store.close()
    asyncio.run(run())


def test_tag_reads_do_not_auto_prepare_generic_plans(postgres_url):
    store = PostgreSQLStorage(postgres_url).witness_store
    row = event(1, tags=[['p', 'ab'*32]])
    try:
        store.save(row)
        with store.pool.connection() as db:
            db.prepare_threshold = 0
            for _ in range(8):
                assert store._query([{'#p': ['ab'*32]}], connection=db) == [row]
            prepared = db.execute('SELECT statement FROM pg_prepared_statements').fetchall()
            assert not any(r['statement'].startswith('SELECT e.raw_json FROM sp_events e WHERE ') for r in prepared)
            for _ in range(2):
                assert store._query([{'kinds': [1]}], connection=db) == [row]
            prepared = db.execute('SELECT statement FROM pg_prepared_statements').fetchall()
            assert any(r['statement'].startswith('SELECT e.raw_json FROM sp_events e WHERE ') for r in prepared)
    finally:
        store.close()


def test_concurrent_interning_and_duplicate_publication(postgres_url):
    store = PostgreSQLStorage(postgres_url)
    raw = event(1, key='ab'*2592, tags=[['alg', 'ML-DSA-87'], ['p', 'SLH-DSA-SHA2-128s~00' + 'ab'*32], ['x', 'z'*16000]])
    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(store.witness_store.save, [raw]*16))
        assert sum(results) == 1
        with store.witness_store.pool.connection() as db:
            assert db.execute('SELECT count(*) AS n FROM sp_authors').fetchone()['n'] == 2
            assert db.execute('SELECT count(*) AS n FROM sp_events').fetchone()['n'] == 1
        assert store.witness_store.query([{'authors': ['ML-DSA-87~'+raw.pubkey]}]) == [raw]
    finally:
        store.witness_store.close()


def test_digest_collisions_do_not_merge_keys_or_tags(postgres_url, monkeypatch):
    monkeypatch.setattr('spurline.postgres.digest', lambda _: b'0'*32)
    store = PostgreSQLStorage(postgres_url).witness_store
    try:
        first = event(1, tags=[['x', 'one']])
        second = event(2, key='cd'*32, tags=[['x', 'two']])
        store.save(first)
        store.save(second)
        assert store.query([{'authors': [first.pubkey]}]) == [first]
        assert store.query([{'#x': ['two']}]) == [second]
    finally:
        store.close()


def test_failed_witness_write_rolls_back_event(postgres_url):
    store = PostgreSQLStorage(postgres_url).witness_store
    try:
        with pytest.raises(StorageError):
            store.save(event(1), witness_job={'signed_event_digest': 'x'*65})
        assert store.query([{}]) == []
        assert store.witness_rows() == []
    finally:
        store.close()


def test_concurrent_replacement_winner_is_stable(postgres_url):
    store = PostgreSQLStorage(postgres_url).witness_store
    rows = [event(i, kind=30000, timestamp=10, tags=[['d', 'test']]) for i in range(1, 21)]
    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(store.save, reversed(rows)))
        assert store.query([{}]) == [rows[0]]
        with store.pool.connection() as db:
            assert db.execute('SELECT count(*) AS n FROM sp_events').fetchone()['n'] == 20
    finally:
        store.close()


def test_sqlite_snapshot_replay_matches_postgres(tmp_path, postgres_url):
    from spurline.store import EventStore
    source = EventStore(tmp_path / 'source.db')
    rows = [event(1, kind=30000, tags=[['d', 'record']]),
            event(2, kind=30000, tags=[['d', 'record']]),
            event(3, tags=[['p', 'ab'*32], ['x', 'kept']]),
            event(4, kind=5, tags=[['e', f'{3:064x}']]),
            event(5, key='cd'*1312, tags=[['alg', 'ML-DSA-44']])]
    for row in rows:
        source.save(row)
    snapshot_path = tmp_path / 'snapshot.db'
    with sqlite3.connect(snapshot_path) as snapshot:
        source.connection.backup(snapshot)
    source.close()
    snapshot = EventStore(snapshot_path)
    target = PostgreSQLStorage(postgres_url).witness_store
    try:
        originals = snapshot.connection.execute('SELECT id,raw_json FROM events ORDER BY id').fetchall()
        for _ in range(2):
            for row in originals:
                target.save(StoredEvent.from_dict(json.loads(row['raw_json'])))
        for query in ([{}], [{'authors': ['ab'*32]}], [{'authors': ['ML-DSA-44~'+'cd'*1312]}],
                      [{'kinds': [30000]}], [{'#p': ['ab'*32]}], [{'#d': ['record']}],
                      [{'until': 1}], [{'limit': 2}]):
            assert target.query(query) == snapshot.query(query)
        with target.pool.connection() as db:
            copied = db.execute("SELECT encode(id,'hex') AS id, raw_json FROM sp_events ORDER BY id").fetchall()
        assert [(r['id'], bytes(r['raw_json'])) for r in copied] == [(r['id'], r['raw_json'].encode()) for r in originals]
    finally:
        target.close()
        snapshot.close()


def test_statement_timeout_rolls_back_and_pool_recovers(postgres_url, monkeypatch):
    store = PostgreSQLStorage(postgres_url, statement_timeout_ms=1000).witness_store
    original = store._index_tags
    def fail(db, *args):
        db.execute("SET LOCAL statement_timeout = '10ms'")
        db.execute('SELECT pg_sleep(0.1)')
    monkeypatch.setattr(store, '_index_tags', fail)
    try:
        with pytest.raises(StorageError):
            store.save(event(1))
        assert store.query([{}]) == []
        monkeypatch.setattr(store, '_index_tags', original)
        assert store.save(event(1))
    finally:
        store.close()


def test_first_signed_representation_is_preserved(storage_factory):
    async def run():
        store = storage_factory()
        first = event(1)
        try:
            assert await store.save(first)
            assert not await store.save(replace(first, sig='aa'*64))
            assert await store.query([{'ids': [first.id]}]) == [first]
        finally:
            await store.close()
    asyncio.run(run())


def test_pool_wait_is_bounded_and_recovers(postgres_url):
    store = PostgreSQLStorage(postgres_url, pool_size=1, timeout=0.1).witness_store
    try:
        with store.pool.connection():
            with pytest.raises(StorageError):
                store.query([{}])
        assert store.query([{}]) == []
    finally:
        store.close()


def test_newer_schema_is_rejected_without_changes(postgres_url):
    import psycopg
    with psycopg.connect(postgres_url) as db:
        db.execute('CREATE TABLE sp_schema (version integer PRIMARY KEY)')
        db.execute('INSERT INTO sp_schema VALUES (2)')
    with pytest.raises(StorageError):
        PostgreSQLStorage(postgres_url)
    with psycopg.connect(postgres_url) as db:
        assert db.execute('SELECT version FROM sp_schema').fetchall() == [(2,)]
        assert db.execute("SELECT to_regclass('sp_events')").fetchone() == (None,)


def test_sqlite_namespace_upgrade_preserves_signed_data(tmp_path):
    from spurline.store import EventStore
    path = tmp_path / 'old.sqlite3'
    store = EventStore(path)
    slh = 'SLH-DSA-SHA2-128s'
    subject = event(1, key='00'+'ab'*32, tags=[['alg', slh], ['p', 'cd'*1312]])
    deletion = event(2, kind=5, tags=[['e', subject.id]])
    store.save(subject)
    store.save(deletion)
    original = store.connection.execute('SELECT raw_json FROM events ORDER BY id').fetchall()
    with store.connection:
        for table in ('event_authors', 'matched_tags', 'profiled_deletions'):
            store.connection.execute(f'DROP TABLE {table}')
    store.close()
    upgraded = EventStore(path)
    try:
        assert upgraded.query([{'authors': [slh+'~'+subject.pubkey]}]) == [subject]
        assert upgraded.query([{'#p': ['ML-DSA-44~'+'cd'*1312]}]) == [subject]
        assert upgraded.connection.execute('SELECT raw_json FROM events ORDER BY id').fetchall() == original
    finally:
        upgraded.close()


def test_protected_reads_use_indexed_candidates_and_full_keys(postgres_url, monkeypatch):
    from spurline.access import ReadScope

    # All keys occupy the same test bucket. Visibility must still be exact.
    monkeypatch.setattr('spurline.postgres.digest', lambda _: b'0' * 32)
    store = PostgreSQLStorage(postgres_url).witness_store
    try:
        first, second, other = [
            event(n, key=key * 32, kind=37375, tags=[['d', 'lock']])
            for n, key in enumerate(['ab', 'cd', 'ef'], 1)
        ]
        public = event(4, kind=1)
        for row in (first, second, other, public):
            store.save(row)
        scope = ReadScope((37375,), frozenset([first.pubkey, second.pubkey]))
        predicate, params = scope.postgres(store._author_digest)
        assert 'digest=ANY' in predicate
        assert params[2] == [b'0' * 32] * 2
        assert store.query([{'#d': ['lock']}], read_scope=scope) == [second, first]
        assert store.query([{'ids': [other.id]}], read_scope=scope) == []
        assert store.query([{'limit': 2}], read_scope=scope) == [public, second]
        assert store.query([{}], read_scope=ReadScope((37375,))) == [public]
        assert store.query([{}], read_scope=ReadScope((37375,), frozenset(['11'*32]))) == [public]
    finally:
        store.close()


def test_batch_deletion_targets(storage_factory):
    async def run():
        store = storage_factory()
        targets = [f'{n:064x}' for n in range(100, 228)]
        rows = [event(n, kind=5, tags=[['e', targets[i]]]) for n, i in enumerate((0, 63, 127), 1)]
        try:
            for row in rows:
                await store.save(row)
            await store.save(event(4, kind=5, tags=[['e', 'ff'*32], ['x', targets[0]]]))
            filters = {'kinds': [5], '#e': targets + targets[:1]}
            assert await store.query([filters]) == rows[::-1]
            assert await store.query([{'#e': targets[1:63]}]) == []
        finally:
            await store.close()
    asyncio.run(run())
