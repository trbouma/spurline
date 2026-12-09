import hashlib
import json

import pytest

from spurline.import_batches import ImportWriter, TABLES, batches
from spurline.migration import migrate, fingerprint, source_store, MigrationError
from spurline.postgres import PostgreSQLEventStore
from spurline.storage import StorageError
from spurline.store import EventStore
from test_migration import signed, populated


def test_batches_bound_rows_and_bytes():
    rows = [{'raw_json': 'é'*3} for _ in range(5)]
    assert [len(b) for b in batches(rows, max_rows=3, max_bytes=10)] == [1]*5
    assert [len(b) for b in batches(rows, max_rows=2, max_bytes=100)] == [2, 2, 1]
    assert [len(b) for b in batches([{'raw_json': 'x'*20}], max_bytes=10)] == [1]


def test_writer_requires_all_locks_and_rechecks_after_commit(postgres_url):
    target = PostgreSQLEventStore(postgres_url)
    try:
        with target.pool.connection() as db:
            with pytest.raises(StorageError):
                ImportWriter(target, db)
            db.execute('LOCK TABLE ' + ','.join(TABLES) + ' IN ACCESS EXCLUSIVE MODE')
            writer = ImportWriter(target, db)
            writer.finish()
            db.commit()
            with pytest.raises(StorageError):
                writer.write([])
    finally:
        target.close()


def test_full_value_matching_survives_forced_digest_collisions(postgres_url, monkeypatch):
    monkeypatch.setattr('spurline.postgres.digest', lambda value: b'0'*32)
    monkeypatch.setattr('spurline.import_batches.digest', lambda value: b'0'*32)
    from dataclasses import replace
    first = signed(tags=[['x', 'one']])
    second = replace(signed(tags=[['x', 'two']]), pubkey='22'*32)
    target = PostgreSQLEventStore(postgres_url)
    try:
        with target.pool.connection() as db:
            db.execute('LOCK TABLE ' + ','.join(TABLES) + ' IN ACCESS EXCLUSIVE MODE')
            writer = ImportWriter(target, db)
            for event in (first, second):
                writer.write([(event, json.dumps(event.to_dict()).encode())])
            assert db.execute('SELECT count(*) AS n FROM sp_authors').fetchone()['n'] == 2
            writer.finish()
        assert target.query([{'#x': ['one']}]) == [first]
        assert target.query([{'authors': [second.pubkey]}]) == [second]
    finally:
        target.close()


def test_cross_batch_replacement_ties_and_deletions(tmp_path, postgres_url):
    path = tmp_path / 'source.db'
    source = EventStore(path)
    rows = [signed(kind=30000, tags=[['d', 'record'], ['x', 'value\0é']],
                   content=str(i), timestamp=1700000000+i//2) for i in range(403)]
    winner = sorted(rows, key=lambda row: (-row.created_at, row.id))[0]
    try:
        for row in reversed(rows):
            source.save(row)
        source.save(signed(kind=5, tags=[['e', winner.id], ['e', 'ff'*32]]))
    finally:
        source.close()
    assert migrate(path, postgres_url, import_data=True, filter_samples=2)['status'] == 'matched'
    target = PostgreSQLEventStore(postgres_url)
    try:
        assert target.query([{'kinds': [30000]}]) == []
        with target.pool.connection() as db:
            assert db.execute('SELECT count(*) AS n FROM sp_replacements').fetchone()['n'] == 1
    finally:
        target.close()


def test_manifest_bytes_remain_compatible(populated):
    with source_store(populated) as source:
        hashed = hashlib.sha256(b'spurline-sqlite-import-v1\0')
        for name, query, columns in (
            ('events', 'SELECT * FROM events ORDER BY id', ('id', 'raw_json')),
            ('jobs', 'SELECT * FROM witness_jobs ORDER BY rowid', ('digest', 'inputs', 'state', 'receipt', 'broadcast')),
        ):
            for row in source.connection.execute(query):
                data = json.dumps([name, *(row[c] for c in columns)], ensure_ascii=False,
                                  separators=(',', ':')).encode()
                hashed.update(len(data).to_bytes(8, 'big'))
                hashed.update(data)
        assert fingerprint(source)['source_digest'] == hashed.hexdigest()


def test_failure_after_completed_batch_rolls_back(tmp_path, postgres_url, monkeypatch):
    path = tmp_path / 'source.db'
    source = EventStore(path)
    for i in range(201):
        source.save(signed(content=str(i)))
    source.close()
    original = ImportWriter.write
    calls = 0
    def interrupted(self, records):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise MigrationError('injected interruption after first batch')
        return original(self, records)
    monkeypatch.setattr(ImportWriter, 'write', interrupted)
    with pytest.raises(MigrationError):
        migrate(path, postgres_url, import_data=True)
    target = PostgreSQLEventStore(postgres_url)
    try:
        assert target.query([{}]) == []
        with target.pool.connection() as db:
            assert db.execute('SELECT count(*) AS n FROM sp_authors').fetchone()['n'] == 0
    finally:
        target.close()


def test_batch_import_with_restricted_role_without_temp(postgres_url, populated):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from uuid import uuid4
    name = 'spurline_role_test_' + uuid4().hex
    password = uuid4().hex
    with psycopg.connect(postgres_url, autocommit=True) as admin:
        if not admin.execute('SELECT rolsuper FROM pg_roles WHERE rolname=current_user').fetchone()[0]:
            pytest.skip('Restricted-role test requires disposable cluster administration')
        admin.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(sql.Identifier(name), sql.Literal(password)))
        try:
            admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
            try:
                admin.execute(sql.SQL('REVOKE ALL ON DATABASE {} FROM PUBLIC').format(sql.Identifier(name)))
                admin.execute(sql.SQL('GRANT CONNECT ON DATABASE {} TO {}').format(sql.Identifier(name), sql.Identifier(name)))
                database = make_conninfo(postgres_url, dbname=name, options='')
                with psycopg.connect(database) as setup:
                    setup.execute(sql.SQL('CREATE SCHEMA relay AUTHORIZATION {}').format(sql.Identifier(name)))
                restricted = make_conninfo(database, user=name, password=password, options='-c search_path=relay')
                with psycopg.connect(restricted) as connection:
                    assert not connection.execute("SELECT has_database_privilege(current_user,current_database(),'TEMP')").fetchone()[0]
                assert migrate(populated, restricted, import_data=True)['status'] == 'matched'
                with psycopg.connect(restricted) as connection:
                    assert connection.execute("SELECT to_regclass('relay.sp_import_events')").fetchone()[0] is None
                    assert connection.execute("SELECT relpersistence FROM pg_class WHERE oid='relay.sp_events'::regclass").fetchone()[0] == 'p'
            finally:
                admin.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))
        finally:
            admin.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(name)))
