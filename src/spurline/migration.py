"""Offline snapshot, atomic import, and bounded-memory comparison tools."""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from contextlib import contextmanager, closing
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from .events import validate_event
from .filters import normalize_filters
from .namespaces import author_reference, normalized_tag, parse_author_reference
from .replacement import replacement_key
from .postgres import PostgreSQLEventStore
from .import_batches import ImportWriter, TABLES, batches
from .receipts import signed_event_digest, verify_receipt
from .store import EventStore
from stroma.event_algorithms import select_algorithm


class MigrationError(ValueError):
    pass


MANIFEST = '''CREATE TABLE IF NOT EXISTS sp_import_manifest (
 singleton integer PRIMARY KEY CHECK(singleton=1), format_version integer NOT NULL,
 source_digest text NOT NULL, events bigint NOT NULL, jobs bigint NOT NULL)'''


def progress(message):
    print(message, file=sys.stderr, flush=True)


def snapshot(source: Path, output: Path):
    """SQLite's backup API includes committed WAL contents; never open source writable."""
    source, output = source.resolve(strict=True), output.absolute()
    fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as original:
            if not original.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
                raise MigrationError('Source is not a Spurline event database')
            progress('Copying committed SQLite data, including WAL contents')
            last_report = time.monotonic()
            def copying(status, remaining, total):
                nonlocal last_report
                if time.monotonic() - last_report >= 15:
                    progress(f'SQLite backup: {total - remaining}/{total} pages')
                    last_report = time.monotonic()
            with closing(sqlite3.connect(output)) as copy:
                original.backup(copy, pages=4096, progress=copying)
        progress('Preparing comparison indexes on snapshot only')
        prepared = EventStore(output)
        try:
            if prepared.connection.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise MigrationError('SQLite snapshot integrity check failed')
            prepared.connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            prepared.close()
        with output.open('rb') as stream:
            os.fsync(stream.fileno())
        return {'status': 'snapshot-created', 'snapshot': str(output),
                'note': 'Comparison indexes upgraded on copy only; stop writes for final snapshot.'}
    except BaseException:
        # Only remove the new output reserved by this invocation, never the source.
        output.unlink(missing_ok=True)
        raise


@contextmanager
def source_store(path):
    store = EventStore(Path(path), read_only=True)
    try:
        store.connection.execute('BEGIN')
        started = last_report = time.monotonic()
        progress('Checking SQLite snapshot integrity')
        def checking():
            nonlocal last_report
            now = time.monotonic()
            if now - last_report >= 15:
                progress(f'SQLite integrity check still running ({now - started:.0f}s elapsed)')
                last_report = now
            return 0
        store.connection.set_progress_handler(checking, 100000)
        if store.connection.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise MigrationError('SQLite integrity check failed')
        store.connection.set_progress_handler(None, 0)
        progress(f'SQLite integrity check passed ({time.monotonic() - started:.1f}s)')
        yield store
    finally:
        store.close()


def events(source):
    # Physical order avoids random source-table reads via the event-ID index
    # during the two full validation passes over a snapshot larger than RAM.
    return source.connection.execute('SELECT * FROM events ORDER BY rowid')


def jobs(source):
    return source.connection.execute('SELECT * FROM witness_jobs ORDER BY rowid')


def fingerprint(source):
    checksum = hashlib.sha256(b'spurline-sqlite-import-v1\0')
    counts = {'events': 0, 'jobs': 0}
    for name, rows, columns in (
        # Keep the manifest's original ID ordering and bytes for compatibility,
        # but do not decode redundant content/tag columns during fingerprinting.
        ('events', source.connection.execute('SELECT id,raw_json FROM events ORDER BY id'), ('id', 'raw_json')),
        ('jobs', jobs(source), ('digest', 'inputs', 'state', 'receipt', 'broadcast')),
    ):
        for row in rows:
            encoded = json.dumps([name, *(row[c] for c in columns)], ensure_ascii=False,
                                 separators=(',', ':')).encode()
            checksum.update(len(encoded).to_bytes(8, 'big'))
            checksum.update(encoded)
            counts[name] += 1
            if counts[name] % 10000 == 0:
                progress(f'Fingerprinted {counts[name]} {name}')
    return {'source_digest': checksum.hexdigest(), **counts}


def checked_event(row, backend):
    raw = json.loads(row['raw_json'])
    try:
        event = validate_event(raw, pq_backend=backend)
    except ValueError as exc:
        raise MigrationError('Event verification failed: ' + row['id'] +
                             '; check signature integrity and --liboqs-path for PQ records') from exc
    for field in ('id', 'pubkey', 'created_at', 'kind', 'content', 'sig'):
        if row[field] != getattr(event, field):
            raise MigrationError('SQLite event columns disagree with signed body: ' + event.id)
    if json.loads(row['tags_json']) != event.tags:
        raise MigrationError('SQLite tag column disagrees with signed body: ' + event.id)
    return event


def checked_job(row, source, backend):
    job = json.loads(row['inputs'])
    for field in ('authorization_event_id', 'witness_policy_digest', 'witness_pubkey'):
        value = job.get(field)
        if not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
            raise MigrationError('Invalid witness job field: ' + field)
    observed = job.get('observed_at_ms')
    uncertainty = job.get('clock_uncertainty_ms')
    version = job.get('receipt_version', 1)
    if (type(observed) is not int or observed < 0
            or (uncertainty is not None and (type(uncertainty) is not int or uncertainty < 0))
            or type(version) is not int or version not in (1, 2, 3, 4, 5)):
        raise MigrationError('Invalid witness observation time or receipt version')
    subject = job['subject']
    actual_digest = signed_event_digest(subject, pq_backend=backend)
    if actual_digest != row['digest'] or job['signed_event_digest'] != row['digest']:
        raise MigrationError('Witness job subject digest mismatch')
    if not source.connection.execute('SELECT 1 FROM events WHERE id=?', (subject['id'],)).fetchone():
        raise MigrationError('Witness job has no stored subject')
    if row['state'] not in ('pending', 'unavailable', 'issued') or row['broadcast'] not in (0, 1):
        raise MigrationError('Invalid witness job state')
    if row['state'] != 'issued':
        if row['receipt'] is not None or row['broadcast'] != 0:
            raise MigrationError('Unissued job contains receipt/broadcast state')
    else:
        if not row['receipt']:
            raise MigrationError('Issued job has no receipt')
        receipt = json.loads(row['receipt'])
        body = verify_receipt(receipt, subject, pq_backend=backend)
        service_key = body.get('witness_service_pubkey', receipt['pubkey'])
        if (body['schema_version'] != version or service_key != job['witness_pubkey']
                or (version == 4 and receipt['pubkey'] != job.get('pq_receipt_pubkey'))):
            raise MigrationError('Witness receipt signing identity/version differs from inputs')
        stored = source.connection.execute('SELECT raw_json FROM events WHERE id=?', (receipt['id'],)).fetchone()
        if stored is None or json.loads(stored[0]) != receipt:
            raise MigrationError('Witness receipt differs from stored event')
        for field in ('signed_event_digest', 'observed_at_ms', 'clock_uncertainty_ms',
                      'authorization_event_id', 'witness_policy_digest'):
            if body[field] != job[field]:
                raise MigrationError('Witness receipt differs from observation inputs')
    return job


def query_cases(event):
    reference = author_reference(select_algorithm(event.pubkey, event.tags), event.pubkey)
    yield [{'authors': [reference]}]
    yield [{'kinds': [event.kind], 'until': event.created_at}]
    yield [{'since': event.created_at, 'until': event.created_at}]
    yield [{'authors': [reference], 'kinds': [event.kind], 'limit': 7}]
    yield [{'ids': [event.id[:12]]}, {'authors': [reference], 'limit': 3}]
    for tag in event.tags:
        if len(tag) >= 2 and len(tag[0]) == 1 and len(tag[1]) <= 8192:
            yield [{'#' + tag[0]: [tag[1]]}]


def check_query(source, target, db, query):
    normalized = normalize_filters(query)
    if normalized != query:
        raise MigrationError('Comparison filter contains unsupported fields or types')
    left = [event.to_dict() for event in source.query(query)]
    right = [event.to_dict() for event in target._query(query, connection=db)]
    if left != right:
        label = hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()
        raise MigrationError('Query comparison failed; filter SHA-256: ' + label)


def check_event_indexes(event, row, tags, references, author_lookup):
    identity = (select_algorithm(event.pubkey, event.tags), event.pubkey)
    key = replacement_key(event)
    expected = (identity, event.created_at, event.kind, key[3].encode() if key else None)
    actual = ((row['profile'], bytes(row['key']).hex()), row['created_at'], row['kind'],
              bytes(row['value']) if row['value'] is not None else None)
    if actual != expected or author_lookup(*identity) != row['author_id']:
        raise MigrationError('Event metadata/index mismatch: ' + event.id)
    expected_tags, expected_refs = set(), set()
    for tag in event.tags:
        if len(tag) < 2:
            continue
        ref = parse_author_reference(tag[1]) if tag[0] == 'p' else None
        if ref:
            expected_refs.add(ref)
        else:
            expected_tags.add((tag[0], normalized_tag(tag[0], tag[1])))
    actual_tags = set()
    for tag in tags:
        name, value = bytes(tag['name']), bytes(tag['value'])
        if bytes(tag['nd']) != hashlib.sha256(name).digest() or bytes(tag['vd']) != hashlib.sha256(value).digest():
            raise MigrationError('Tag dictionary digest mismatch')
        actual_tags.add((name.decode(), value.decode()))
    actual_refs = set()
    for ref in references:
        identity = (ref['profile'], bytes(ref['key']).hex())
        if author_lookup(*identity) != ref['id']:
            raise MigrationError('Reference dictionary mismatch')
        actual_refs.add(identity)
    if actual_tags != expected_tags or actual_refs != expected_refs:
        raise MigrationError('Tag/reference index mismatch: ' + event.id)


def comparison_rows(db, ids):
    records = {bytes(r['id']).hex(): r for r in db.execute('''
        SELECT e.*,a.profile,a.key,v.value FROM sp_events e
        JOIN sp_authors a ON a.id=e.author_id LEFT JOIN sp_values v ON v.id=e.discriminator
        WHERE e.id=ANY(%s)''', (ids,))}
    tags, refs = defaultdict(list), defaultdict(list)
    for row in db.execute('''SELECT t.event_id,n.value AS name,v.value,n.digest AS nd,v.digest AS vd
        FROM sp_tags t JOIN sp_values n ON n.id=t.name_id JOIN sp_values v ON v.id=t.value_id
        WHERE t.event_id=ANY(%s)''', (ids,)):
        tags[bytes(row['event_id']).hex()].append(row)
    for row in db.execute('''SELECT p.event_id,a.* FROM sp_p_refs p
        JOIN sp_authors a ON a.id=p.author_id WHERE p.event_id=ANY(%s)''', (ids,)):
        refs[bytes(row['event_id']).hex()].append(row)
    return records, tags, refs


def check_global_indexes(source, db):
    def digest_rows(rows):
        hashed = hashlib.sha256()
        for row in rows:
            values = list(row.values()) if isinstance(row, dict) else list(row)
            encoded = json.dumps([bytes(v).decode() if isinstance(v, (bytes, memoryview)) else v
                                  for v in values], ensure_ascii=False, separators=(',', ':')).encode()
            hashed.update(len(encoded).to_bytes(8, 'big'))
            hashed.update(encoded)
        return hashed.digest()
    cases = [
        ('deletions', 'SELECT event_id,author FROM profiled_deletions ORDER BY event_id,author',
         '''SELECT * FROM (SELECT encode(d.event_id,'hex') AS event_id,
            CASE WHEN a.profile='schnorr' THEN encode(a.key,'hex')
                 ELSE a.profile || '~' || encode(a.key,'hex') END AS author
            FROM sp_deletions d JOIN sp_authors a ON a.id=d.author_id) records
            ORDER BY event_id COLLATE "C", author COLLATE "C"'''),
        ('replacements', '''SELECT r.profile,r.pubkey,r.kind,r.discriminator,r.event_id,r.created_at
            FROM event_replacements r WHERE NOT EXISTS (SELECT 1 FROM event_replacements n
              WHERE n.profile=r.profile AND n.pubkey=r.pubkey AND n.kind=r.kind AND n.discriminator=r.discriminator
              AND (n.created_at>r.created_at OR (n.created_at=r.created_at AND n.event_id<r.event_id)))
            ORDER BY r.profile,r.pubkey,r.kind,r.discriminator''',
         '''SELECT a.profile,encode(a.key,'hex') AS pubkey,r.kind,v.value,
                   encode(r.event_id,'hex') AS event_id,r.created_at
            FROM sp_replacements r JOIN sp_authors a ON a.id=r.author_id
            JOIN sp_values v ON v.id=r.discriminator
            ORDER BY a.profile COLLATE "C",a.key,r.kind,v.value'''),
    ]
    for name, sqlite_query, pg_query in cases:
        with db.cursor(name='compare_' + name) as cursor:
            cursor.execute(pg_query)
            if digest_rows(source.connection.execute(sqlite_query)) != digest_rows(cursor):
                raise MigrationError('Global index mismatch: ' + name)


def compare(source, target, db, manifest, *, backend=None, filter_samples=100, filters=()):
    """All bodies/jobs/ID visibility, plus explicitly reported sampled filters."""
    for table, expected in (('sp_events', manifest['events']), ('sp_witness_jobs', manifest['jobs'])):
        if db.execute(f'SELECT count(*) AS n FROM {table}').fetchone()['n'] != expected:
            raise MigrationError('Target count mismatch: ' + table)
    queries, sampled, index, last_report = 0, 0, 0, 0
    # The comparison holds exclusive table locks, so cached full-identity
    # lookups cannot become stale. PQ key lengths and entry count are bounded.
    @lru_cache(maxsize=1024)
    def author_lookup(profile, key):
        return target._author(db, profile, key)
    stride = max(1, math.ceil(manifest['events'] / filter_samples))
    for batch in batches(events(source)):
        ids = [row['id'] for row in batch]
        records, tags, refs = comparison_rows(db, [bytes.fromhex(value) for value in ids])
        for row in batch:
            event = checked_event(row, backend)
            stored = records.get(event.id)
            if stored is None or bytes(stored['raw_json']) != row['raw_json'].encode():
                raise MigrationError('Target signed body mismatch: ' + event.id)
            check_event_indexes(event, stored, tags[event.id], refs[event.id], author_lookup)
            if index % stride == 0:
                sampled += 1
                for query in query_cases(event):
                    check_query(source, target, db, query)
                    queries += 1
            index += 1
        check_query(source, target, db, [{'ids': ids}])
        if index // 1000 > last_report // 1000 or index == manifest['events']:
            progress(f'Compared {index}/{manifest["events"]} events')
            last_report = index
    for query in ([{}], [{'limit': 1}], *filters):
        check_query(source, target, db, query)
        queries += 1
    for index, row in enumerate(jobs(source), 1):
        checked_job(row, source, backend)
        stored = db.execute('SELECT * FROM sp_witness_jobs WHERE digest=%s', (row['digest'],)).fetchone()
        expected = (row['inputs'].encode(), row['state'],
                    row['receipt'].encode() if row['receipt'] is not None else None, row['broadcast'])
        actual = None if stored is None else (bytes(stored['inputs']), stored['state'],
                    bytes(stored['receipt']) if stored['receipt'] is not None else None, stored['broadcast'])
        if actual != expected or stored['seq'] != index:
            raise MigrationError('Witness job content/order mismatch: ' + row['digest'])
    check_global_indexes(source, db)
    return {**manifest, 'status': 'matched', 'signed_bodies': 'all', 'witness_jobs': 'all', 'indexes': 'all event/tag/reference/replacement/deletion entries',
            'id_visibility': 'all', 'filter_sample_events': sampled, 'filter_cases': queries,
            'semantics': 'current profile-qualified SQLite and PostgreSQL; not legacy raw-key matching'}


def migrate(source_path, url, *, import_data, backend=None, filter_samples=100, filters=(),
            statement_timeout_ms=300000):
    if not url:
        raise MigrationError('Set SPURLINE_DATABASE_URL to the isolated target database')
    if not 1 <= filter_samples <= 10000:
        raise MigrationError('filter-samples must be between 1 and 10000')
    if type(statement_timeout_ms) is not int or not 1 <= statement_timeout_ms <= 3600000:
        raise MigrationError('statement-timeout-ms must be between 1 and 3600000')
    timings = {}
    phase = time.perf_counter()
    with source_store(source_path) as source:
        timings['integrity'] = time.perf_counter() - phase
        progress('Fingerprinting SQLite snapshot')
        phase = time.perf_counter()
        manifest = fingerprint(source)
        timings['fingerprinting'] = time.perf_counter() - phase
        target = PostgreSQLEventStore(url, initialize=import_data, statement_timeout_ms=statement_timeout_ms)
        try:
            with target.pool.connection() as db:
                db.execute("SET LOCAL lock_timeout = '5s'")
                db.execute('SELECT pg_advisory_xact_lock(73419001)')
                if db.execute('SELECT version FROM sp_schema').fetchall() != [{'version': 1}]:
                    raise MigrationError('Unsupported target schema version')
                if import_data:
                    db.execute(MANIFEST)
                elif db.execute("SELECT to_regclass('sp_import_manifest') AS name").fetchone()['name'] is None:
                    raise MigrationError('Target has no completed import manifest')
                db.execute('LOCK TABLE ' + ','.join((*TABLES, 'sp_import_manifest')) + ' IN ACCESS EXCLUSIVE MODE')
                previous = db.execute('SELECT * FROM sp_import_manifest').fetchall()
                if previous:
                    expected = {'singleton': 1, 'format_version': 1, **manifest}
                    if previous != [expected]:
                        raise MigrationError('Target belongs to a different snapshot; use a new empty database/schema')
                elif not import_data:
                    raise MigrationError('Target has no completed import')
                else:
                    for table in TABLES:
                        if db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
                            raise MigrationError('Refusing nonempty target without matching import manifest')
                    phase = time.perf_counter()
                    writer = ImportWriter(target, db)
                    last_report = 0
                    for batch in batches(events(source)):
                        records = [(checked_event(row, backend), row['raw_json'].encode()) for row in batch]
                        writer.write(records)
                        if writer.written // 1000 > last_report // 1000 or writer.written == manifest['events']:
                            seconds = max(time.perf_counter() - phase, 0.001)
                            progress(f'Imported {writer.written}/{manifest["events"]} events (uncommitted; {writer.written/seconds:.1f} events/s)')
                            last_report = writer.written
                    writer.finish()
                    for index, row in enumerate(jobs(source), 1):
                        checked_job(row, source, backend)
                        db.execute('''INSERT INTO sp_witness_jobs(seq,digest,inputs,state,receipt,broadcast)
                            OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s,%s)''',
                            (index, row['digest'], row['inputs'].encode(), row['state'],
                             row['receipt'].encode() if row['receipt'] is not None else None, row['broadcast']))
                    db.execute("SELECT setval(pg_get_serial_sequence('sp_witness_jobs','seq'), %s, %s)",
                               (max(1, manifest['jobs']), manifest['jobs'] > 0))
                    db.execute('INSERT INTO sp_import_manifest VALUES (1,1,%s,%s,%s)',
                               (manifest['source_digest'], manifest['events'], manifest['jobs']))
                    timings['import'] = time.perf_counter() - phase
                # Plan comparisons using the newly loaded data, not empty-table
                # estimates. Never change statistics during comparison-only runs.
                if import_data and not previous:
                    db.execute('ANALYZE ' + ','.join(TABLES))
                progress('Comparing preserved records, visibility, filters, and witness state')
                phase = time.perf_counter()
                result = compare(source, target, db, manifest, backend=backend,
                                 filter_samples=filter_samples, filters=filters)
                timings['comparison'] = time.perf_counter() - phase
                result['timings_seconds'] = {name: round(value, 3) for name, value in timings.items()}
                result['action'] = 'already-imported' if import_data and previous else ('imported' if import_data else 'compared')
            progress('Transaction completed successfully')
            return result
        finally:
            target.close()
