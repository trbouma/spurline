import hashlib
import json
import sqlite3
import time
from dataclasses import replace

import pytest
from stroma import Event, Keys

from spurline.automatic_witness import AutomaticWitness
from spurline.events import validate_event
from spurline.migration import MigrationError, migrate, snapshot
from spurline.postgres import PostgreSQLEventStore
from spurline.receipts import signed_event_digest
from spurline.store import EventStore
from spurline.witness import WitnessAuthorization
from test_commissioning import settings_for, complete_service
from test_witness import signed_authorization


def signed(kind=1, tags=None, content='record', timestamp=1700000000):
    event = Event(kind=kind, tags=tags or [], content=content, created_at=timestamp)
    event.sign(Keys(priv_k='11'*32))
    return validate_event(event.data())


@pytest.fixture
def populated(tmp_path):
    settings = replace(settings_for(tmp_path), witness_enabled=True, witness_clock_mode='system')
    complete_service(settings)
    policy = tmp_path / 'policy.txt'
    policy.write_text('Spurline-Clock-Profile: system-v1\n')
    authority = WitnessAuthorization(settings)
    authority.authorize(signed_authorization(authority.request(policy, valid_for=3600, kinds=[1415])))
    store = EventStore(settings.database_path)
    worker = AutomaticWitness(settings, store)
    worker.clock.sample = lambda: (int(time.time()*1000)+3000, None)
    for i, state in enumerate(('pending', 'unavailable', 'issued', 'issued')):
        event = signed(kind=1415, content=str(i))
        worker.accept(event)
        digest = signed_event_digest(event.to_dict())
        if state == 'unavailable':
            store.witness_update(digest, unavailable=True)
        elif state == 'issued':
            worker.issue(digest)
            if i == 3:
                store.witness_update(digest)
    old = signed(kind=30000, tags=[['d', 'account\0é']], timestamp=1)
    new = signed(kind=30000, tags=[['d', 'account\0é']], timestamp=2)
    for event in (new, old, signed(kind=5, tags=[['e', new.id], ['e', 'ff'*32]]),
                  signed(tags=[['p', '22'*32], ['x', 'text\0value']], content='unicode é')):
        store.save(event)
    with store.connection:
        store.connection.execute('UPDATE events SET raw_json=? WHERE id=?',
                                 (json.dumps(old.to_dict(), indent=2), old.id))
    path = tmp_path / 'snapshot.sqlite3'
    snapshot(settings.database_path, path)
    store.close()
    return path


def test_import_compare_and_identical_replay(populated, postgres_url):
    before = hashlib.sha256(populated.read_bytes()).hexdigest()
    first = migrate(populated, postgres_url, import_data=True)
    assert first['action'] == 'imported' and first['jobs'] == 4
    assert first['signed_bodies'] == first['id_visibility'] == 'all'
    compared = migrate(populated, postgres_url, import_data=False)
    assert compared['status'] == 'matched'
    repeated = migrate(populated, postgres_url, import_data=True)
    assert repeated['action'] == 'already-imported'
    assert hashlib.sha256(populated.read_bytes()).hexdigest() == before


def test_snapshot_includes_wal_and_does_not_upgrade_original(tmp_path):
    source = EventStore(tmp_path / 'live.db')
    event = signed()
    source.save(event)
    with source.connection:
        for table in ('event_authors', 'profiled_deletions', 'matched_tags'):
            source.connection.execute(f'DROP TABLE {table}')
    target = tmp_path / 'copy.db'
    try:
        snapshot(source.database_path, target)
        assert source.connection.execute("SELECT 1 FROM sqlite_master WHERE name='event_authors'").fetchone() is None
        copy = EventStore(target, read_only=True)
        try:
            assert copy.query([{}]) == [event]
        finally:
            copy.close()
        with pytest.raises(FileExistsError):
            snapshot(source.database_path, target)
        assert target.stat().st_mode & 0o777 == 0o600
    finally:
        source.close()


def test_invalid_signature_rolls_back_all_records(populated, postgres_url):
    with sqlite3.connect(populated) as source:
        row = source.execute('SELECT id,raw_json FROM events ORDER BY id DESC LIMIT 1').fetchone()
        raw = json.loads(row[1])
        raw['sig'] = '00'*64
        source.execute('UPDATE events SET raw_json=?,sig=? WHERE id=?', (json.dumps(raw), raw['sig'], row[0]))
    with pytest.raises(ValueError):
        migrate(populated, postgres_url, import_data=True)
    target = PostgreSQLEventStore(postgres_url)
    try:
        with target.pool.connection() as db:
            assert db.execute('SELECT count(*) AS n FROM sp_events').fetchone()['n'] == 0
            assert db.execute('SELECT count(*) AS n FROM sp_witness_jobs').fetchone()['n'] == 0
            assert db.execute("SELECT to_regclass('sp_import_manifest') AS name").fetchone()['name'] is None
    finally:
        target.close()


@pytest.mark.parametrize('mutation', ['extra-event', 'job', 'tag', 'future-deletion', 'replacement'])
def test_comparison_detects_target_changes(populated, postgres_url, mutation):
    migrate(populated, postgres_url, import_data=True)
    target = PostgreSQLEventStore(postgres_url)
    try:
        if mutation == 'extra-event':
            target.save(signed(content='extra'))
        else:
            sql = {'job': "UPDATE sp_witness_jobs SET broadcast=1 WHERE state='pending'",
                   'tag': 'DELETE FROM sp_tags',
                   'future-deletion': "DELETE FROM sp_deletions WHERE event_id=decode(repeat('ff',32),'hex')",
                   'replacement': 'DELETE FROM sp_replacements'}[mutation]
            with target.pool.connection() as db:
                db.execute(sql)
    finally:
        target.close()
    with pytest.raises(MigrationError):
        migrate(populated, postgres_url, import_data=False)


def test_refuses_nonempty_target_and_different_snapshot(populated, postgres_url):
    migrate(populated, postgres_url, import_data=True)
    source = EventStore(populated)
    source.save(signed(content='new-source'))
    source.close()
    with pytest.raises(MigrationError, match='different snapshot'):
        migrate(populated, postgres_url, import_data=True)


def test_refuses_unrelated_target(populated, postgres_url):
    target = PostgreSQLEventStore(postgres_url)
    extra = signed(content='unrelated')
    target.save(extra)
    target.close()
    with pytest.raises(MigrationError, match='nonempty'):
        migrate(populated, postgres_url, import_data=True)
    target = PostgreSQLEventStore(postgres_url)
    try:
        assert target.query([{}]) == [extra]
    finally:
        target.close()


def test_compare_does_not_create_target_schema(populated, postgres_url):
    import psycopg
    with pytest.raises(psycopg.errors.UndefinedTable):
        migrate(populated, postgres_url, import_data=False)
    with psycopg.connect(postgres_url) as db:
        assert db.execute("SELECT to_regclass('sp_events')").fetchone() == (None,)


def test_comparison_failure_rolls_back_import(populated, postgres_url, monkeypatch):
    def fail(*args, **kwargs):
        raise MigrationError('injected comparison failure')
    monkeypatch.setattr('spurline.migration.compare', fail)
    with pytest.raises(MigrationError):
        migrate(populated, postgres_url, import_data=True)
    target = PostgreSQLEventStore(postgres_url)
    try:
        assert target.query([{}]) == []
        assert target.witness_rows() == []
    finally:
        target.close()


def test_snapshot_rejects_wrong_database(tmp_path):
    path = tmp_path / 'unrelated.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE unrelated (id integer)')
    with pytest.raises(MigrationError, match='not a Spurline'):
        snapshot(path, tmp_path / 'copy.db')
    assert not (tmp_path / 'copy.db').exists()


def test_cli_requires_offline_confirmation():
    from spurline.cli import build_parser
    with pytest.raises(SystemExit):
        build_parser().parse_args(['storage', 'import-postgres', '--source', 'copy.db'])


def test_cli_import_report(populated, postgres_url, monkeypatch, capsys):
    from spurline.cli import main
    monkeypatch.setenv('SPURLINE_DATABASE_URL', postgres_url)
    monkeypatch.setattr('sys.argv', ['spurline', 'storage', 'import-postgres',
                                   '--source', str(populated), '--offline'])
    capsys.readouterr()
    main()
    captured = capsys.readouterr()
    assert json.loads(captured.out)['status'] == 'matched'
    assert 'Transaction completed' in captured.err


def test_custom_filter_comparison(populated, postgres_url):
    result = migrate(populated, postgres_url, import_data=True,
                     filters=[[{'kinds': [1418], 'limit': 1}]])
    assert result['filter_cases'] > 0
    with pytest.raises(MigrationError, match='unsupported'):
        migrate(populated, postgres_url, import_data=False, filters=[[{'unsupported': True}]])


def test_invalid_witness_state_rolls_back(populated, postgres_url):
    with sqlite3.connect(populated) as source:
        source.execute("UPDATE witness_jobs SET receipt=NULL WHERE state='issued'")
    with pytest.raises(MigrationError, match='no receipt'):
        migrate(populated, postgres_url, import_data=True)
    target = PostgreSQLEventStore(postgres_url)
    try:
        assert target.query([{}]) == []
        assert target.witness_rows() == []
    finally:
        target.close()


def test_new_witness_sequence_follows_imported_order(populated, postgres_url):
    result = migrate(populated, postgres_url, import_data=True)
    target = PostgreSQLEventStore(postgres_url)
    try:
        event = signed(content='new-after-cutover')
        digest = signed_event_digest(event.to_dict())
        target.save(event, witness_job={'subject': event.to_dict(), 'signed_event_digest': digest})
        assert target.witness_rows(digest)[0]['seq'] == result['jobs'] + 1
    finally:
        target.close()


def test_import_advisory_locks_do_not_grow_with_distinct_values(tmp_path, postgres_url, monkeypatch):
    path = tmp_path / 'many-values.sqlite3'
    source = EventStore(path)
    try:
        # 16,000 distinct values exceed a default test server's lock capacity
        # if the importer retains one transaction advisory lock per value.
        for i in range(400):
            source.save(signed(content=str(i), tags=[['x', f'{i}:{j}'] for j in range(40)]))
    finally:
        source.close()
    original = PostgreSQLEventStore._save
    counts = []
    def observed(self, event, **kwargs):
        result = original(self, event, **kwargs)
        if kwargs.get('exclusive_import'):
            db = kwargs['connection']
            counts.append(db.execute("SELECT count(*) AS n FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory'").fetchone()['n'])
        return result
    monkeypatch.setattr(PostgreSQLEventStore, '_save', observed)
    result = migrate(path, postgres_url, import_data=True, filter_samples=1)
    assert result['events'] == 400
    assert len(counts) == 400 and set(counts) == {1}


def test_import_lock_bypass_requires_exclusive_table_locks(postgres_url):
    from spurline.storage import StorageError
    target = PostgreSQLEventStore(postgres_url)
    try:
        with pytest.raises(StorageError, match='existing transaction'):
            target._save(signed(), exclusive_import=True)
        with target.pool.connection() as db:
            with pytest.raises(StorageError, match='locked author and value'):
                target._save(signed(), connection=db, exclusive_import=True)
            db.execute('LOCK TABLE sp_authors IN ACCESS EXCLUSIVE MODE')
            with pytest.raises(StorageError, match='locked author and value'):
                target._save(signed(), connection=db, exclusive_import=True)
        assert target.query([{}]) == []
    finally:
        target.close()


def test_normal_writes_retain_bucket_locks(postgres_url):
    target = PostgreSQLEventStore(postgres_url)
    try:
        with target.pool.connection() as db:
            target._save(signed(tags=[['x', 'distinct']]), connection=db)
            assert db.execute("SELECT count(*) AS n FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory'").fetchone()['n'] == 3
    finally:
        target.close()


def test_cli_reports_shared_memory_without_leaking_driver_details(monkeypatch, capsys):
    import psycopg
    from types import SimpleNamespace
    from spurline.cli import main
    class SharedMemoryError(psycopg.errors.OutOfMemory):
        @property
        def diag(self):
            return SimpleNamespace(message_primary='out of shared memory')
    def failed(*args, **kwargs):
        raise SharedMemoryError('private connection details must not be printed')
    monkeypatch.setattr('spurline.migration.migrate', failed)
    monkeypatch.setattr('sys.argv', ['spurline', 'storage', 'import-postgres', '--source', 'copy.db', '--offline'])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert 'shared-memory exhaustion' in output.err
    assert '53200' in output.err
    assert 'private connection' not in output.err
    assert output.out == ''
