"""Bounded COPY batches for the exclusively locked offline importer only."""
from psycopg import sql
from stroma.event_algorithms import select_algorithm

from .namespaces import normalized_tag, parse_author_reference
from .postgres import digest
from .replacement import replacement_key
from .storage import StorageError


TABLES = ('sp_events', 'sp_authors', 'sp_values', 'sp_tags', 'sp_p_refs',
          'sp_replacements', 'sp_deletions', 'sp_witness_jobs')


def batches(rows, *, max_rows=200, max_bytes=8 * 1024 * 1024):
    batch, size = [], 0
    for row in rows:
        amount = len(row['raw_json'].encode())
        if batch and (len(batch) >= max_rows or size + amount > max_bytes):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += amount
    if batch:
        yield batch


class ImportWriter:
    def __init__(self, store, db):
        self.store, self.db = store, db
        # Fixed relation locks replace unbounded per-value advisory locks. All
        # batches remain in the caller's transaction; none commits independently.
        self._require_locks()
        # The documented runtime role owns its schema but has no database TEMP
        # privilege. Create/drop staging in this same transaction instead. Staging
        # is unlogged; the final event tables remain logged and fully atomic.
        db.execute('''CREATE UNLOGGED TABLE sp_import_authors (profile text,key bytea,digest bytea);
            CREATE UNLOGGED TABLE sp_import_values (value bytea,digest bytea);
            CREATE UNLOGGED TABLE sp_import_events (id bytea,author_id bigint,created_at bigint,kind integer,
                discriminator bigint);
            CREATE UNLOGGED TABLE sp_import_deletions (event_id bytea,author_id bigint)''')
        self.written = 0

    def _require_locks(self):
        held = self.db.execute('''SELECT count(*) AS n FROM pg_locks
            WHERE pid=pg_backend_pid() AND granted AND mode='AccessExclusiveLock'
              AND relation IN (SELECT to_regclass(name) FROM unnest(%s::text[]) name)''',
            (list(TABLES),)).fetchone()['n']
        if held != len(TABLES):
            raise StorageError('Batch import requires exclusive locks on all event-store tables')

    def _copy(self, table, columns, rows):
        statement = sql.SQL('COPY {} ({}) FROM STDIN').format(
            sql.Identifier(table), sql.SQL(',').join(map(sql.Identifier, columns)))
        with self.db.cursor() as cursor, cursor.copy(statement) as copy:
            for row in rows:
                copy.write_row(row)

    def write(self, records):
        self._require_locks()
        db = self.db
        db.execute('TRUNCATE sp_import_authors, sp_import_values, sp_import_events, sp_import_deletions')
        authors, values, prepared = set(), set(), []
        for event, raw in records:
            author = (select_algorithm(event.pubkey, event.tags), bytes.fromhex(event.pubkey))
            key = replacement_key(event)
            tags, refs = set(), set()
            for tag in event.tags:
                if len(tag) < 2:
                    continue
                ref = parse_author_reference(tag[1]) if tag[0] == 'p' else None
                if ref:
                    refs.add((ref[0], bytes.fromhex(ref[1])))
                else:
                    tags.add((tag[0].encode(), normalized_tag(tag[0], tag[1]).encode()))
            authors.update((author, *refs))
            values.update(value for pair in tags for value in pair)
            discriminator = key[3].encode() if key else None
            if key:
                values.add(discriminator)
            prepared.append((event, raw, author, discriminator, tags, refs))
        self._copy('sp_import_authors', ('profile', 'key', 'digest'),
                   ((profile, key, self.store._author_digest(profile, key.hex())) for profile, key in authors))
        self._copy('sp_import_values', ('value', 'digest'), ((value, digest(value)) for value in values))
        db.execute('ANALYZE sp_import_authors, sp_import_values')
        db.execute('''INSERT INTO sp_authors(profile,key,digest)
            SELECT s.profile,s.key,s.digest FROM sp_import_authors s
            WHERE NOT EXISTS (SELECT 1 FROM sp_authors a
                WHERE a.digest=s.digest AND a.profile=s.profile AND a.key=s.key)''')
        db.execute('''INSERT INTO sp_values(value,digest)
            SELECT s.value,s.digest FROM sp_import_values s
            WHERE NOT EXISTS (SELECT 1 FROM sp_values v WHERE v.digest=s.digest AND v.value=s.value)''')
        author_ids = {(r['profile'], bytes(r['key'])): r['id'] for r in db.execute('''
            SELECT a.id,a.profile,a.key FROM sp_import_authors s JOIN sp_authors a
              ON a.digest=s.digest AND a.profile=s.profile AND a.key=s.key''')}
        value_ids = {bytes(r['value']): r['id'] for r in db.execute('''
            SELECT v.id,v.value FROM sp_import_values s JOIN sp_values v
              ON v.digest=s.digest AND v.value=s.value''')}
        self._copy('sp_events', ('id', 'author_id', 'created_at', 'kind', 'discriminator', 'raw_json'),
                   ((bytes.fromhex(e.id), author_ids[a], e.created_at, e.kind,
                     value_ids[d] if d is not None else None, raw)
                    for e, raw, a, d, tags, refs in prepared))
        self._copy('sp_import_events', ('id', 'author_id', 'created_at', 'kind', 'discriminator'),
                   ((bytes.fromhex(e.id), author_ids[a], e.created_at, e.kind,
                     value_ids[d] if d is not None else None)
                    for e, raw, a, d, tags, refs in prepared))
        self._copy('sp_tags', ('name_id', 'value_id', 'event_id'),
                   ((value_ids[n], value_ids[v], bytes.fromhex(e.id))
                    for e, raw, a, d, tags, refs in prepared for n, v in tags))
        self._copy('sp_p_refs', ('author_id', 'event_id'),
                   ((author_ids[ref], bytes.fromhex(e.id))
                    for e, raw, a, d, tags, refs in prepared for ref in refs))
        db.execute('''INSERT INTO sp_replacements(author_id,kind,discriminator,event_id,created_at)
            SELECT DISTINCT ON (author_id,kind,discriminator) author_id,kind,discriminator,id,created_at
            FROM sp_import_events WHERE discriminator IS NOT NULL
            ORDER BY author_id,kind,discriminator,created_at DESC,id ASC
            ON CONFLICT (author_id,kind,discriminator) DO UPDATE
            SET event_id=EXCLUDED.event_id,created_at=EXCLUDED.created_at
            WHERE EXCLUDED.created_at>sp_replacements.created_at OR
              (EXCLUDED.created_at=sp_replacements.created_at AND EXCLUDED.event_id<sp_replacements.event_id)''')
        deleted = set()
        for e, raw, author, d, tags, refs in prepared:
            if e.kind == 5:
                for tag in e.tags:
                    if (len(tag) >= 2 and tag[0] == 'e' and len(tag[1]) == 64
                            and all(c in '0123456789abcdef' for c in tag[1]) and tag[1] != e.id):
                        deleted.add((bytes.fromhex(tag[1]), author_ids[author]))
        self._copy('sp_import_deletions', ('event_id', 'author_id'), deleted)
        db.execute('INSERT INTO sp_deletions SELECT * FROM sp_import_deletions ON CONFLICT DO NOTHING')
        before = self.written
        self.written += len(records)
        if before == 0 or self.written // 10000 > before // 10000:
            # Autovacuum cannot see this uncommitted import. Keep dictionary
            # lookup plans informed as its size grows within the transaction.
            db.execute('ANALYZE sp_authors, sp_values')

    def finish(self):
        self.db.execute('DROP TABLE sp_import_authors, sp_import_values, sp_import_events, sp_import_deletions')
