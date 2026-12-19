"""PostgreSQL event store. Full keys and signed bodies never enter B-tree keys."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from contextlib import nullcontext
from functools import wraps

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout, TooManyRequests
from stroma.event_algorithms import select_algorithm

from .events import StoredEvent
from .filters import filter_limit, validate_filter_bounds
from .namespaces import parse_author_reference, author_prefix, normalized_tag
from .replacement import replacement_key
from .storage import StorageError


SCHEMA = """
CREATE TABLE IF NOT EXISTS sp_statistics (singleton integer PRIMARY KEY CHECK(singleton=1), payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS sp_schema (version integer PRIMARY KEY);
CREATE TABLE IF NOT EXISTS sp_authors (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 profile varchar(64) NOT NULL, key bytea NOT NULL, digest bytea NOT NULL CHECK(octet_length(digest)=32));
CREATE INDEX IF NOT EXISTS sp_authors_digest ON sp_authors(digest);
CREATE TABLE IF NOT EXISTS sp_values (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 value bytea NOT NULL, digest bytea NOT NULL CHECK(octet_length(digest)=32));
CREATE INDEX IF NOT EXISTS sp_values_digest ON sp_values(digest);
CREATE TABLE IF NOT EXISTS sp_events (
 id bytea PRIMARY KEY CHECK(octet_length(id)=32), author_id bigint NOT NULL REFERENCES sp_authors,
 created_at bigint NOT NULL CHECK(created_at>=0), kind integer NOT NULL CHECK(kind BETWEEN 0 AND 65535),
 discriminator bigint REFERENCES sp_values, raw_json bytea NOT NULL);
CREATE INDEX IF NOT EXISTS sp_events_order ON sp_events(created_at DESC, id ASC);
CREATE INDEX IF NOT EXISTS sp_events_author ON sp_events(author_id, created_at DESC, id ASC);
CREATE INDEX IF NOT EXISTS sp_events_kind ON sp_events(kind, created_at DESC, id ASC);
CREATE TABLE IF NOT EXISTS sp_tags (
 name_id bigint REFERENCES sp_values, value_id bigint REFERENCES sp_values,
 event_id bytea REFERENCES sp_events, PRIMARY KEY(name_id, value_id, event_id));
CREATE INDEX IF NOT EXISTS sp_tags_event ON sp_tags(event_id);
CREATE TABLE IF NOT EXISTS sp_p_refs (
 author_id bigint REFERENCES sp_authors, event_id bytea REFERENCES sp_events,
 PRIMARY KEY(author_id, event_id));
CREATE INDEX IF NOT EXISTS sp_p_refs_event ON sp_p_refs(event_id);
CREATE TABLE IF NOT EXISTS sp_replacements (
 author_id bigint REFERENCES sp_authors, kind integer NOT NULL, discriminator bigint REFERENCES sp_values,
 event_id bytea NOT NULL REFERENCES sp_events, created_at bigint NOT NULL,
 PRIMARY KEY(author_id, kind, discriminator));
CREATE TABLE IF NOT EXISTS sp_deletions (
 event_id bytea NOT NULL CHECK(octet_length(event_id)=32), author_id bigint REFERENCES sp_authors,
 PRIMARY KEY(event_id, author_id));
CREATE INDEX IF NOT EXISTS sp_replacements_event ON sp_replacements(event_id);
CREATE TABLE IF NOT EXISTS sp_witness_jobs (
 seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
 digest text PRIMARY KEY CHECK(length(digest)<=64), inputs bytea NOT NULL,
 state text NOT NULL CHECK(state IN ('pending','unavailable','issued')), receipt bytea,
 broadcast integer NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS sp_witness_pending ON sp_witness_jobs(state, broadcast, seq);
"""


def digest(value):
    return hashlib.sha256(value).digest()


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def storage_errors(method):
    @wraps(method)
    def call(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except (psycopg.Error, PoolTimeout, TooManyRequests, OverflowError):
            raise StorageError('PostgreSQL operation failed; no successful commit confirmed') from None
    return call


class PostgreSQLEventStore:
    gift_wrap_retention_days = 30

    @storage_errors
    def prune_events(self, now, batch_size):
        from .retention import policies
        if not 1 <= batch_size <= 1000:
            raise ValueError('Retention batch size must be 1..1000')
        count = 0
        with self.pool.connection() as db:
            db.execute("SET LOCAL statement_timeout = '5s'")
            db.execute("SET LOCAL lock_timeout = '1s'")
            if not db.execute('SELECT pg_try_advisory_xact_lock(73419004) AS acquired').fetchone()['acquired']:
                return 0
            for low, high, age in policies(self.gift_wrap_retention_days):
                rows = db.execute('''SELECT id FROM sp_events
                    WHERE kind BETWEEN %s AND %s AND created_at < %s
                    ORDER BY kind,created_at DESC,id ASC LIMIT %s FOR UPDATE SKIP LOCKED''',
                    (low, high, now - age, batch_size)).fetchall()
                ids = [r['id'] for r in rows]
                if not ids:
                    continue
                db.execute('DELETE FROM sp_tags WHERE event_id=ANY(%s)', (ids,))
                db.execute('DELETE FROM sp_p_refs WHERE event_id=ANY(%s)', (ids,))
                db.execute('DELETE FROM sp_events WHERE id=ANY(%s)', (ids,))
                count += len(ids)
        return count

    @storage_errors
    def read_statistics(self):
        with self.pool.connection() as db:
            row = db.execute('SELECT payload FROM sp_statistics WHERE singleton=1').fetchone()
            return row['payload'] if row else None

    @storage_errors
    def refresh_statistics(self, interval, timeout):
        import time
        from psycopg.types.json import Jsonb
        from .statistics import make_snapshot, is_due
        with self.pool.connection() as db:
            db.execute("SELECT set_config('statement_timeout', %s, true)", (str(timeout * 1000),))
            if not db.execute('SELECT pg_try_advisory_xact_lock(73419003) AS acquired').fetchone()['acquired']:
                return
            row = db.execute('SELECT payload FROM sp_statistics WHERE singleton=1').fetchone()
            if row and not is_due(row['payload'], interval):
                return
            collected = time.time()
            rows = db.execute('SELECT kind,count(*) AS n FROM sp_events GROUP BY kind ORDER BY count(*) DESC,kind').fetchall()
            snapshot = make_snapshot(collected, [(r['kind'], r['n']) for r in rows])
            db.execute('INSERT INTO sp_statistics VALUES(1,%s) ON CONFLICT(singleton) DO UPDATE SET payload=excluded.payload', (Jsonb(snapshot),))

    @storage_errors
    def count_events(self) -> int:
        with self.pool.connection() as db:
            return db.execute('SELECT count(*) AS n FROM sp_events').fetchone()['n']

    def __init__(self, url, *, pool_size=4, timeout=5, statement_timeout_ms=30000, initialize=True):
        def configure(conn):
            conn.execute("SELECT set_config('statement_timeout', %s, false)", (str(statement_timeout_ms),))
            conn.execute("SET default_transaction_isolation TO 'read committed'")
            conn.commit()
        self.pool = ConnectionPool(url, min_size=1, max_size=pool_size, timeout=timeout,
                                   max_waiting=64, open=True, configure=configure,
                                   kwargs={'row_factory': dict_row, 'connect_timeout': 5})
        try:
            self.pool.wait(timeout=timeout)
            if not initialize:
                return
            with self.pool.connection() as db:
                db.execute('SELECT pg_advisory_xact_lock(73419001)')
                db.execute('CREATE TABLE IF NOT EXISTS sp_schema (version integer PRIMARY KEY)')
                versions = db.execute('SELECT version FROM sp_schema').fetchall()
                if versions and versions != [{'version': 1}]:
                    raise StorageError('Unsupported PostgreSQL schema version')
                db.execute(SCHEMA)
                db.execute('INSERT INTO sp_schema VALUES (1) ON CONFLICT DO NOTHING')
        except Exception:
            self.pool.close()
            raise StorageError('PostgreSQL startup failed; check connectivity, credentials and schema') from None

    def close(self):
        self.pool.close()

    @staticmethod
    def _author_digest(profile, key):
        return digest(profile.encode() + b'\0' + bytes.fromhex(key))

    def _author(self, db, profile, key, *, insert=False):
        hashed = self._author_digest(profile, key)
        raw = bytes.fromhex(key)
        row = db.execute('SELECT id FROM sp_authors WHERE digest=%s AND profile=%s AND key=%s',
                         (hashed, profile, raw)).fetchone()
        if row or not insert:
            return row['id'] if row else None
        return db.execute('INSERT INTO sp_authors(profile,key,digest) VALUES (%s,%s,%s) RETURNING id',
                          (profile, raw, hashed)).fetchone()['id']

    def _value(self, db, value, *, insert=False):
        raw = value.encode('utf-8')
        hashed = digest(raw)
        row = db.execute('SELECT id FROM sp_values WHERE digest=%s AND value=%s', (hashed, raw)).fetchone()
        if row or not insert:
            return row['id'] if row else None
        return db.execute('INSERT INTO sp_values(value,digest) VALUES (%s,%s) RETURNING id',
                          (raw, hashed)).fetchone()['id']

    @storage_errors
    def save(self, event, *, witness_job=None, queue_limit=1000, completed=None):
        return self._save(event, witness_job=witness_job, queue_limit=queue_limit, completed=completed)

    def _save(self, event, *, witness_job=None, queue_limit=1000, completed=None,
              connection=None, exclusive_import=False):
        if exclusive_import:
            if connection is None:
                raise StorageError('Exclusive import requires an existing transaction')
            # The importer holds table locks for its whole transaction. Requiring
            # them here makes bypassing per-value locks fail closed for other callers.
            held = connection.execute('''SELECT count(*) AS n FROM pg_locks
                WHERE pid=pg_backend_pid() AND granted AND mode='AccessExclusiveLock'
                  AND relation IN ('sp_authors'::regclass, 'sp_values'::regclass)''').fetchone()['n']
            if held != 2:
                raise StorageError('Exclusive import requires locked author and value tables')
        profile = select_algorithm(event.pubkey, event.tags)
        author = (profile, event.pubkey)
        key = replacement_key(event)
        tags, references = set(), set()
        for tag in event.tags:
            if len(tag) < 2:
                continue
            reference = parse_author_reference(tag[1]) if tag[0] == 'p' else None
            if reference:
                references.add(reference)
            else:
                tags.add((tag[0], normalized_tag(tag[0], tag[1])))
        authors = {author, *references}
        values = {item for pair in tags for item in pair}
        if key:
            values.add(key[3])
        # Lock digest buckets in a stable order before full-value interning.
        # Collisions serialize but never merge identities; equality checks above
        # run in fresh READ COMMITTED statements after acquiring these locks.
        locks = set()
        if not exclusive_import:
            locks = {int.from_bytes(hashlib.sha256(b'a' + self._author_digest(*a)).digest()[:8], 'big', signed=True) for a in authors}
            locks.update(int.from_bytes(hashlib.sha256(b'v' + digest(v.encode())).digest()[:8], 'big', signed=True) for v in values)
        with self.pool.connection() if connection is None else nullcontext(connection) as db:
            if witness_job is not None or completed is not None:
                db.execute('SELECT pg_advisory_xact_lock(73419002)')
            for bucket in sorted(locks):
                db.execute('SELECT pg_advisory_xact_lock(%s)', (bucket,))
            author_ids = {a: self._author(db, *a, insert=True) for a in sorted(authors)}
            value_ids = {v: self._value(db, v, insert=True) for v in sorted(values)}
            author_id = author_ids[author]
            event_id = bytes.fromhex(event.id)
            discriminator = value_ids[key[3]] if key else None
            inserted = db.execute('''INSERT INTO sp_events(id,author_id,created_at,kind,discriminator,raw_json)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id''',
                (event_id, author_id, event.created_at, event.kind, discriminator, _json(event.to_dict()))).fetchone() is not None
            if inserted:
                self._index_tags(db, event_id, tags, references, value_ids, author_ids)
                if key:
                    db.execute('''INSERT INTO sp_replacements VALUES (%s,%s,%s,%s,%s)
                        ON CONFLICT (author_id,kind,discriminator) DO UPDATE
                        SET event_id=EXCLUDED.event_id,created_at=EXCLUDED.created_at
                        WHERE EXCLUDED.created_at > sp_replacements.created_at OR
                        (EXCLUDED.created_at=sp_replacements.created_at AND EXCLUDED.event_id < sp_replacements.event_id)''',
                        (author_id, event.kind, discriminator, event_id, event.created_at))
                if event.kind == 5:
                    for tag in event.tags:
                        if len(tag) >= 2 and tag[0] == 'e' and len(tag[1]) == 64 and all(c in '0123456789abcdef' for c in tag[1]) and tag[1] != event.id:
                            db.execute('INSERT INTO sp_deletions VALUES (%s,%s) ON CONFLICT DO NOTHING', (bytes.fromhex(tag[1]), author_id))
            if witness_job is not None:
                pending = db.execute("SELECT count(*) AS n FROM sp_witness_jobs WHERE state='pending'").fetchone()['n']
                db.execute('INSERT INTO sp_witness_jobs(digest,inputs,state) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                           (witness_job['signed_event_digest'], _json(witness_job), 'pending' if pending < queue_limit else 'unavailable'))
            if completed is not None:
                db.execute("UPDATE sp_witness_jobs SET state='issued',receipt=%s,broadcast=0 WHERE digest=%s AND state='pending'",
                           (_json(event.to_dict()), completed))
            return inserted

    def _index_tags(self, db, event_id, tags, references, value_ids, author_ids):
        for name, value in sorted(tags):
            db.execute('INSERT INTO sp_tags VALUES (%s,%s,%s)', (value_ids[name], value_ids[value], event_id))
        for reference in sorted(references):
            db.execute('INSERT INTO sp_p_refs VALUES (%s,%s)', (author_ids[reference], event_id))

    @storage_errors
    def query(self, filters, retention_now=None, read_scope=None):
        return self._query(filters, retention_now=retention_now, read_scope=read_scope)

    def _query(self, filters, *, connection=None, retention_now=None, read_scope=None):
        validate_filter_bounds(filters)
        limit = filter_limit(filters)
        matches = {}
        with self.pool.connection() if connection is None else nullcontext(connection) as db:
            # All OR branches see one consistent snapshot, without creating dictionary rows.
            if connection is None:
                db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            scope = read_scope.postgres(self._author_digest) if read_scope is not None else None
            for item in filters:
                clauses = ["NOT EXISTS (SELECT 1 FROM sp_deletions d WHERE d.event_id=e.id AND d.author_id=e.author_id)",
                           "NOT EXISTS (SELECT 1 FROM sp_replacements r WHERE r.author_id=e.author_id AND r.kind=e.kind AND r.discriminator=e.discriminator AND r.event_id<>e.id)"]
                params = []
                if scope is not None:
                    restriction, values = scope
                    clauses.append(restriction)
                    params.extend(values)
                if retention_now is not None:
                    from .retention import visibility_sql
                    retained, cutoffs = visibility_sql('e.', '%s', retention_now, self.gift_wrap_retention_days)
                    clauses.extend(retained)
                    params.extend(cutoffs)
                if 'ids' in item:
                    conditions = []
                    for value in item['ids']:
                        if len(value) == 64 and all(c in '0123456789abcdef' for c in value):
                            conditions.append('e.id=%s')
                            params.append(bytes.fromhex(value))
                        elif len(value) < 64 and all(c in '0123456789abcdef' for c in value):
                            conditions.append("encode(e.id,'hex') LIKE %s")
                            params.append(value + '%')
                    clauses.append('(' + (' OR '.join(conditions) or 'false') + ')')
                address_author = None
                if 'authors' in item:
                    conditions = []
                    for value in item['authors']:
                        reference = parse_author_reference(value)
                        if reference:
                            author_id = self._author(db, *reference)
                            if author_id is not None:
                                if (len(item['authors']) == len(item.get('kinds', ())) == 1
                                        and 30000 <= item['kinds'][0] < 40000):
                                    address_author = author_id
                                conditions.append('e.author_id=%s')
                                params.append(author_id)
                        elif author_prefix(value):
                            conditions.append("e.author_id IN (SELECT id FROM sp_authors WHERE profile='schnorr' AND encode(key,'hex') LIKE %s)")
                            params.append(value + '%')
                    clauses.append('(' + (' OR '.join(conditions) or 'false') + ')')
                if 'kinds' in item:
                    clauses.append('e.kind=ANY(%s)')
                    params.append(item['kinds'])
                for field, operator in (('since', '>='), ('until', '<=')):
                    if field in item:
                        clauses.append(f'e.created_at {operator} %s')
                        params.append(item[field])
                for field, values in item.items():
                    if not field.startswith('#'):
                        continue
                    name = field[1:]
                    name_id = self._value(db, name)
                    literal_ids, author_ids = [], []
                    # Wallet deletion checks can name many active proof events.
                    # Resolve the literal set in one trip, retaining exact matching.
                    if name == 'e' and len(values) > 1:
                        raw = list({normalized_tag(name, value).encode('utf-8') for value in values})
                        rows = db.execute(
                            'SELECT id FROM sp_values WHERE digest=ANY(%s) AND value=ANY(%s)',
                            ([digest(value) for value in raw], raw),
                        )
                        literal_ids = [row['id'] for row in rows]
                        values = ()
                    for value in values:
                        reference = parse_author_reference(value) if name == 'p' else None
                        if reference:
                            found = self._author(db, *reference)
                            if found is not None:
                                author_ids.append(found)
                        else:
                            found = self._value(db, normalized_tag(name, value))
                            if found is not None:
                                literal_ids.append(found)
                    if (address_author is not None and name == 'd' and name_id is not None
                            and len(literal_ids) == 1 and db.execute(
                                'SELECT 1 FROM sp_tags WHERE name_id=%s AND value_id=%s '
                                'LIMIT 1 OFFSET 31', (name_id, literal_ids[0])
                            ).fetchone()):
                        # Frequently rewritten tags can have thousands of obsolete
                        # versions. Restrict candidates to this author's winners.
                        # Still match every d tag, including secondary tags, below.
                        clauses.append('e.id IN (SELECT event_id FROM sp_replacements '
                                       'WHERE author_id=%s AND kind=%s)')
                        params.extend([address_author, item['kinds'][0]])
                    # A single candidate relation can become a semi-join. OR of
                    # subqueries instead encourages scanning ordered events and
                    # filtering each row, even for rare or absent recipients.
                    candidates = []
                    if name_id is not None and literal_ids:
                        candidates.append('SELECT event_id FROM sp_tags WHERE name_id=%s AND value_id=ANY(%s)')
                        params.extend([name_id, literal_ids])
                    if author_ids:
                        candidates.append('SELECT event_id FROM sp_p_refs WHERE author_id=ANY(%s)')
                        params.append(author_ids)
                    clauses.append('e.id IN (' + ' UNION '.join(candidates) + ')' if candidates else 'false')
                rows = db.execute('SELECT e.raw_json FROM sp_events e WHERE ' + ' AND '.join(clauses) +
                                  ' ORDER BY e.created_at DESC,e.id ASC LIMIT %s', (*params, limit),
                                  # Recipient/tag selectivity varies dramatically. Avoid
                                  # auto-prepared generic plans for these parameter-sensitive reads.
                                  prepare=False if any(field.startswith('#') for field in item) else None)
                for row in rows:
                    event = StoredEvent.from_dict(json.loads(bytes(row['raw_json'])))
                    matches[event.id] = event
        return sorted(matches.values(), key=lambda e: (-e.created_at, e.id))[:limit]

    @storage_errors
    def witness_rows(self, digest=None):
        with self.pool.connection() as db:
            if digest is not None:
                rows = db.execute('SELECT * FROM sp_witness_jobs WHERE digest=%s', (digest,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM sp_witness_jobs WHERE state='pending' OR (state='issued' AND broadcast=0) ORDER BY seq LIMIT 32").fetchall()
            return [{**row, 'inputs': bytes(row['inputs']).decode(),
                     'receipt': bytes(row['receipt']).decode() if row['receipt'] is not None else None} for row in rows]

    @storage_errors
    def witness_update(self, digest, *, unavailable=False):
        with self.pool.connection() as db:
            if unavailable:
                db.execute("UPDATE sp_witness_jobs SET state='unavailable' WHERE digest=%s AND state='pending'", (digest,))
            else:
                db.execute('UPDATE sp_witness_jobs SET broadcast=1 WHERE digest=%s', (digest,))


class PostgreSQLStorage:
    def configure_retention(self, gift_wrap_days):
        from .retention import policies
        policies(gift_wrap_days)
        self._store.gift_wrap_retention_days = gift_wrap_days

    async def prune_events(self, now, batch_size):
        return await self._call(self._store.prune_events, now, batch_size)

    async def read_statistics(self):
        return await self._call(self._store.read_statistics)

    async def refresh_statistics(self, interval, timeout):
        return await self._call(self._store.refresh_statistics, interval, timeout)

    async def count_events(self) -> int:
        return await self._call(self._store.count_events)

    def __init__(self, url, **options):
        self._store = PostgreSQLEventStore(url, **options)
        self.witness_store = self._store

    async def _call(self, method, *args):
        try:
            return await asyncio.to_thread(method, *args)
        except (psycopg.Error, PoolTimeout, TooManyRequests, OverflowError) as exc:
            raise StorageError('PostgreSQL operation failed') from exc

    async def save(self, event):
        return await self._call(self._store.save, event)

    async def query(self, filters, *, read_scope=None):
        if read_scope is not None:
            return await self._call(self._store.query, filters, int(time.time()), read_scope)
        return await self._call(self._store.query, filters, int(time.time()))

    async def close(self):
        await asyncio.to_thread(self._store.close)
