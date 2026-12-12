from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .events import StoredEvent
from .filters import exact_key_length, filter_limit, validate_filter_bounds
from .replacement import replacement_key
from .namespaces import author_reference, parse_author_reference, author_prefix, normalized_tag
from stroma.event_algorithms import select_algorithm

logger = logging.getLogger("uvicorn.error.storage")


class EventStore:
    gift_wrap_retention_days = 30

    def prune_events(self, now, batch_size):
        from .retention import policies
        if not 1 <= batch_size <= 1000:
            raise ValueError('Retention batch size must be 1..1000')
        count = 0
        with self.lock:
            deadline = time.monotonic() + 5
            self.connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
            try:
                with self.connection:
                    self.connection.execute('BEGIN IMMEDIATE')
                    for low, high, age in policies(self.gift_wrap_retention_days):
                        rows = self.connection.execute('''SELECT id,tags_json FROM events
                            WHERE kind BETWEEN ? AND ? AND created_at < ?
                            ORDER BY kind,created_at DESC,id ASC LIMIT ?''',
                            (low, high, now - age, batch_size)).fetchall()
                        for row in rows:
                            tags = json.loads(row['tags_json'])
                            # Use the existing tag primary keys, avoiding a full-table
                            # scan per batch or a large startup index migration.
                            self.connection.executemany('DELETE FROM event_tags WHERE name=? AND value=? AND event_id=?',
                                [(t[0], t[1], row['id']) for t in tags if len(t) >= 2])
                            self.connection.executemany('DELETE FROM matched_tags WHERE name=? AND value=? AND event_id=?',
                                [(t[0], normalized_tag(t[0], t[1]), row['id']) for t in tags if len(t) >= 2])
                            self.connection.execute('DELETE FROM event_authors WHERE event_id=?', (row['id'],))
                            self.connection.execute('DELETE FROM events WHERE id=?', (row['id'],))
                        count += len(rows)
                return count
            finally:
                self.connection.set_progress_handler(None, 0)

    def read_statistics(self):
        with self.lock:
            row = self.connection.execute('SELECT payload FROM relay_statistics WHERE singleton=1').fetchone()
            return json.loads(row[0]) if row else None

    def refresh_statistics(self, interval, timeout):
        from .statistics import make_snapshot, is_due
        with self.lock:
            deadline = time.monotonic() + timeout
            self.connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
            try:
                self.connection.execute('BEGIN IMMEDIATE')
                row = self.connection.execute('SELECT payload FROM relay_statistics WHERE singleton=1').fetchone()
                if row and not is_due(json.loads(row[0]), interval):
                    self.connection.rollback()
                    return
                collected = time.time()
                counts = self.connection.execute('SELECT kind,count(*) FROM events GROUP BY kind ORDER BY count(*) DESC,kind').fetchall()
                snapshot = make_snapshot(collected, [(r[0], r[1]) for r in counts])
                self.connection.execute('INSERT INTO relay_statistics VALUES(1,?) ON CONFLICT(singleton) DO UPDATE SET payload=excluded.payload', (json.dumps(snapshot),))
                self.connection.commit()
            except BaseException:
                self.connection.rollback()
                raise
            finally:
                self.connection.set_progress_handler(None, 0)

    def count_events(self) -> int:
        with self.lock:
            return self.connection.execute('SELECT count(*) FROM events').fetchone()[0]

    def __init__(self, database_path: Path, *, read_only=False) -> None:
        self.database_path = database_path
        if read_only:
            self.connection = sqlite3.connect(self.database_path.resolve().as_uri() + '?mode=ro',
                                             uri=True, check_same_thread=False)
        else:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(self.database_path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        if not read_only:
            self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        try:
            if read_only:
                required = {'events', 'witness_jobs', 'event_authors', 'matched_tags',
                            'profiled_deletions', 'event_replacements'}
                tables = {row[0] for row in self.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not required <= tables:
                    raise ValueError('Use storage snapshot to prepare current comparison indexes first')
            else:
                self._migrate()
        except Exception:
            self.connection.close()
            raise

    def close(self) -> None:
        with self.lock:
            self.connection.close()

    def save(self, event: StoredEvent, *, witness_job=None, queue_limit=1000, completed=None) -> bool:
        with self.lock, self.connection:
            if witness_job is not None:
                pending = self.connection.execute("SELECT count(*) FROM witness_jobs WHERE state='pending'").fetchone()[0]
                state = 'pending' if pending < queue_limit else 'unavailable'
                self.connection.execute("INSERT OR IGNORE INTO witness_jobs(digest, inputs, state) VALUES (?, ?, ?)",
                                        (witness_job['signed_event_digest'], json.dumps(witness_job), state))
            cursor = self.connection.execute(
                """
                INSERT OR IGNORE INTO events
                  (id, pubkey, created_at, kind, tags_json, content, sig, raw_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.pubkey,
                    event.created_at,
                    event.kind,
                    json.dumps(event.tags, separators=(",", ":")),
                    event.content,
                    event.sig,
                    json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":")),
                ),
            )
            if cursor.rowcount > 0:
                self._index_tags(event.id, event.tags)
                self._index_replacement(event)
                self._index_namespace(event)
            if event.kind == 5:
                self._record_deletions(event)
            if completed is not None:
                self.connection.execute("UPDATE witness_jobs SET state='issued', receipt=?, broadcast=0 WHERE digest=? AND state='pending'",
                                        (json.dumps(event.to_dict()), completed))
            self.connection.commit()
            return cursor.rowcount > 0

    def witness_rows(self, digest=None):
        with self.lock:
            if digest is not None:
                rows = self.connection.execute("SELECT * FROM witness_jobs WHERE digest=?", (digest,)).fetchall()
            else:
                rows = self.connection.execute("SELECT * FROM witness_jobs WHERE state='pending' OR (state='issued' AND broadcast=0) ORDER BY rowid LIMIT 32").fetchall()
            return [dict(row) for row in rows]

    def witness_update(self, digest, *, unavailable=False):
        with self.lock, self.connection:
            if unavailable:
                self.connection.execute("UPDATE witness_jobs SET state='unavailable' WHERE digest=? AND state='pending'", (digest,))
            else:
                self.connection.execute("UPDATE witness_jobs SET broadcast=1 WHERE digest=? AND state='issued'", (digest,))

    def query(self, filters: list[dict[str, Any]], retention_now=None, read_scope=None) -> list[StoredEvent]:
        validate_filter_bounds(filters)
        limit = filter_limit(filters)
        matches: dict[str, StoredEvent] = {}
        with self.lock:
            for relay_filter in filters:
                clauses = ["""NOT EXISTS (SELECT 1 FROM profiled_deletions d
                    JOIN event_authors a ON a.event_id=events.id
                    WHERE d.event_id=events.id AND d.author=a.author)"""]
                # Compare against all versions, including deleted winners, so old
                # state cannot resurface through a restrictive filter or deletion.
                clauses.append("""NOT EXISTS (
                    SELECT 1 FROM event_replacements current
                    JOIN event_replacements newer
                      ON newer.profile = current.profile AND newer.pubkey = current.pubkey
                     AND newer.kind = current.kind AND newer.discriminator = current.discriminator
                    WHERE current.event_id = events.id
                      AND (newer.created_at > current.created_at OR
                           (newer.created_at = current.created_at AND newer.event_id < current.event_id))
                )""")
                parameters: list[Any] = []
                if read_scope is not None:
                    restriction, values = read_scope.sqlite()
                    clauses.append(restriction)
                    parameters.extend(values)
                if retention_now is not None:
                    from .retention import visibility_sql
                    retained, cutoffs = visibility_sql('', '?', retention_now, self.gift_wrap_retention_days)
                    clauses.extend(retained)
                    parameters.extend(cutoffs)
                if 'authors' in relay_filter:
                    conditions = []
                    for value in relay_filter['authors']:
                        reference = parse_author_reference(value)
                        if reference:
                            conditions.append('author = ?')
                            parameters.append(author_reference(*reference))
                        elif author_prefix(value):
                            conditions.append("(profile='schnorr' AND author >= ? AND author < ?)")
                            parameters.extend([value, value + '\U0010ffff'])
                    clauses.append('id IN (SELECT event_id FROM event_authors WHERE ' +
                                   (' OR '.join(conditions) or '0') + ')')
                for key, column in (("ids", "id"),):
                    if key not in relay_filter:
                        continue
                    prefixes = relay_filter[key]
                    conditions = []
                    exact = [prefix for prefix in prefixes if exact_key_length(key, prefix)]
                    if exact:
                        conditions.append(f"{column} IN (" + ",".join("?" for _ in exact) + ")")
                        parameters.extend(exact)
                    for prefix in prefixes:
                        if exact_key_length(key, prefix):
                            continue
                        else:
                            conditions.append(f"({column} >= ? AND {column} < ?)")
                            parameters.extend([prefix, prefix + "\U0010ffff"])
                    clauses.append("(" + " OR ".join(conditions) + ")" if conditions else "0")
                if "kinds" in relay_filter:
                    values = relay_filter["kinds"]
                    clauses.append("kind IN (" + ",".join("?" for _ in values) + ")")
                    parameters.extend(values)
                for key, operator in (("since", ">="), ("until", "<=")):
                    if key in relay_filter:
                        clauses.append(f"created_at {operator} ?")
                        parameters.append(relay_filter[key])
                for key, values in relay_filter.items():
                    if key.startswith("#"):
                        clauses.append("id IN (SELECT event_id FROM matched_tags WHERE name = ? AND value IN (" + ",".join("?" for _ in values) + "))")
                        parameters.extend([key[1:], *(normalized_tag(key[1:], value) for value in values)])
                rows = self.connection.execute(
                    "SELECT raw_json FROM events WHERE " + " AND ".join(clauses)
                    + " ORDER BY created_at DESC, id ASC LIMIT ?",
                    [*parameters, limit],
                )
                for row in rows:
                    event = StoredEvent.from_dict(json.loads(row["raw_json"]))
                    matches[event.id] = event
        return sorted(matches.values(), key=lambda event: (-event.created_at, event.id))[:limit]

    def _index_replacement(self, event: StoredEvent) -> None:
        key = replacement_key(event)
        if key is not None:
            self.connection.execute(
                "INSERT INTO event_replacements (event_id, profile, pubkey, kind, discriminator, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (event.id, *key, event.created_at),
            )

    def _index_tags(self, event_id: str, tags: list[list[str]]) -> None:
        self.connection.executemany(
            "INSERT OR IGNORE INTO event_tags (event_id, name, value) VALUES (?, ?, ?)",
            [(event_id, tag[0], tag[1]) for tag in tags if len(tag) >= 2],
        )

    def _index_namespace(self, event):
        profile = select_algorithm(event.pubkey, event.tags)
        author = author_reference(profile, event.pubkey)
        self.connection.execute('INSERT INTO event_authors VALUES (?, ?, ?)', (event.id, profile, author))
        self.connection.executemany('INSERT OR IGNORE INTO matched_tags VALUES (?, ?, ?)',
            [(event.id, tag[0], normalized_tag(tag[0], tag[1])) for tag in event.tags if len(tag) >= 2])
        if event.kind == 5:
            for tag in event.tags:
                if len(tag) >= 2 and tag[0] == 'e' and _is_lower_hex(tag[1], 64) and tag[1] != event.id:
                    self.connection.execute('INSERT OR IGNORE INTO profiled_deletions VALUES (?, ?)', (tag[1], author))

    def _migrate(self) -> None:
        started = time.monotonic()
        last_report = started
        self._migration_stage = "schema and base indexes"
        logger.info("SQLite migration starting; relay will listen after startup completes")

        def progress() -> int:
            nonlocal last_report
            now = time.monotonic()
            if now - last_report >= 15:
                logger.info("SQLite migration working: %s (%.1fs elapsed)",
                            self._migration_stage, now - started)
                last_report = now
            return 0

        self.connection.set_progress_handler(progress, 100000)
        try:
            self._migrate_schema()
        except Exception:
            logger.exception("SQLite migration failed during %s after %.1fs; "
                             "if disk is full, check database storage AND temporary space "
                             "(Docker /tmp: SPURLINE_TMPFS_SIZE)",
                             self._migration_stage, time.monotonic() - started)
            raise
        finally:
            self.connection.set_progress_handler(None, 0)
        logger.info("SQLite migration complete (%.1fs); schema and indexes ready",
                    time.monotonic() - started)

    def _migration_index(self, name: str, definition: str) -> None:
        if self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)
        ).fetchone():
            return
        self._migration_stage = f"index {name}"
        started = time.monotonic()
        logger.info("SQLite migration building %s", name)
        self.connection.execute(f"CREATE INDEX {name} ON {definition}")
        logger.info("SQLite migration built %s (%.1fs; awaiting commit)",
                    name, time.monotonic() - started)

    def _migrate_schema(self) -> None:
        with self.lock:
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                  id TEXT PRIMARY KEY,
                  pubkey TEXT NOT NULL,
                  created_at INTEGER NOT NULL,
                  kind INTEGER NOT NULL,
                  tags_json TEXT NOT NULL,
                  content TEXT NOT NULL,
                  sig TEXT NOT NULL,
                  raw_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS relay_statistics (
                  singleton INTEGER PRIMARY KEY CHECK(singleton=1), payload TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS witness_jobs (
                  digest TEXT PRIMARY KEY, inputs TEXT NOT NULL,
                  state TEXT NOT NULL, receipt TEXT, broadcast INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS witness_jobs_state ON witness_jobs(state, broadcast);

                CREATE INDEX IF NOT EXISTS idx_events_created_at ON events (created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_events_pubkey ON events (pubkey);
                CREATE INDEX IF NOT EXISTS idx_events_kind ON events (kind);

                CREATE TABLE IF NOT EXISTS deletions (
                  event_id TEXT NOT NULL,
                  deleted_by TEXT NOT NULL,
                  deletion_event_id TEXT NOT NULL,
                  deleted_at INTEGER NOT NULL,
                  PRIMARY KEY (event_id, deleted_by)
                );

                CREATE INDEX IF NOT EXISTS idx_deletions_deleted_by
                  ON deletions (deleted_by);
                """
            )
            # Backfill once, transactionally, so existing relay data is retained.
            # A failed migration rolls back the table and is retried next startup.
            with self.connection:
                self.connection.execute("BEGIN")
                exists = self.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_tags'"
                ).fetchone()
                self.connection.execute(
                    "CREATE TABLE IF NOT EXISTS event_tags (event_id TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (name, value, event_id))"
                )
                if not exists:
                    self._migration_stage = "tag backfill"
                    logger.info("SQLite migration backfilling tag index")
                    for row in self.connection.execute("SELECT id, tags_json FROM events"):
                        self._index_tags(row["id"], json.loads(row["tags_json"]))
                replacements_exist = self.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_replacements'"
                ).fetchone()
                self.connection.execute("""CREATE TABLE IF NOT EXISTS event_replacements (
                    event_id TEXT PRIMARY KEY, profile TEXT NOT NULL, pubkey TEXT NOT NULL,
                    kind INTEGER NOT NULL, discriminator TEXT NOT NULL, created_at INTEGER NOT NULL
                )""")
                self._migration_index("idx_replacement_slot",
                    "event_replacements(profile, pubkey, kind, discriminator, created_at DESC, event_id ASC)")
                if not replacements_exist:
                    self._migration_stage = "replacement backfill"
                    logger.info("SQLite migration backfilling replacement index")
                    count = 0
                    for row in self.connection.execute("""SELECT raw_json FROM events
                        WHERE kind IN (0, 3) OR kind >= 10000 AND kind < 20000
                           OR kind >= 30000 AND kind < 40000"""):
                        self._index_replacement(StoredEvent.from_dict(json.loads(row["raw_json"])))
                        count += 1
                        if count % 10000 == 0:
                            logger.info("SQLite replacement backfill: %d events indexed", count)
                    logger.info("SQLite replacement backfill finished: %d events (awaiting commit)", count)
                for name, definition in (
                    ("idx_events_nip01_order", "events(created_at DESC, id ASC)"),
                    ("idx_events_kind_nip01_order", "events(kind, created_at DESC, id ASC)"),
                    ("idx_events_author_nip01_order", "events(pubkey, created_at DESC, id ASC)"),
                    ("idx_events_order", "events(created_at DESC, id DESC)"),
                    ("idx_events_kind_order", "events(kind, created_at DESC, id DESC)"),
                    ("idx_events_author_order", "events(pubkey, created_at DESC, id DESC)"),
                ):
                    self._migration_index(name, definition)
                self._migration_stage = "commit"
                namespace_exists = self.connection.execute("SELECT 1 FROM sqlite_master WHERE name='event_authors'").fetchone()
                self.connection.execute('CREATE TABLE IF NOT EXISTS event_authors (event_id TEXT PRIMARY KEY, profile TEXT NOT NULL, author TEXT NOT NULL)')
                self.connection.execute('CREATE INDEX IF NOT EXISTS idx_event_authors ON event_authors(author, event_id)')
                self.connection.execute('CREATE TABLE IF NOT EXISTS matched_tags (event_id TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(name, value, event_id))')
                self.connection.execute('CREATE TABLE IF NOT EXISTS profiled_deletions (event_id TEXT NOT NULL, author TEXT NOT NULL, PRIMARY KEY(event_id, author))')
                if not namespace_exists:
                    self._migration_stage = 'profile-qualified author and tag backfill'
                    logger.info('SQLite migration backfilling profile-qualified matching')
                    for row in self.connection.execute('SELECT raw_json FROM events'):
                        self._index_namespace(StoredEvent.from_dict(json.loads(row['raw_json'])))
                self._migration_stage = 'commit'
                logger.info("SQLite migration committing")
            self.connection.commit()

    def _record_deletions(self, event: StoredEvent) -> None:
        for tag in event.tags:
            if len(tag) < 2 or tag[0] != "e":
                continue
            target_id = tag[1]
            if not _is_lower_hex(target_id, 64) or target_id == event.id:
                continue
            self.connection.execute(
                """
                INSERT OR REPLACE INTO deletions
                  (event_id, deleted_by, deletion_event_id, deleted_at)
                VALUES (?, ?, ?, ?)
                """,
                (target_id, event.pubkey, event.id, event.created_at),
            )


def _is_lower_hex(value: str, length: int) -> bool:
    return len(value) == length and all(char in "0123456789abcdef" for char in value)
