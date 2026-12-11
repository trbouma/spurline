# Storage backends

Spurline supports PostgreSQL for production event storage and SQLite for
self-contained development and existing installations. The relay calls
the asynchronous `EventStorage` interface (`save`, `query`, `count_events`,
`read_statistics`, `refresh_statistics`, `prune_events`, and `close`).
`configure_retention` sets the backend's instance policy before requests or
background workers start, including for an injected backend.
`SQLiteStorage` owns thread dispatch; the synchronous `EventStore` maintains the
existing database format, indexes, and migrations. `PostgreSQLStorage` uses a
bounded Psycopg connection pool with thread dispatch. Set `SPURLINE_DATABASE_URL`
to select it; leaving the URL empty retains SQLite. This does not import data.
See [PostgreSQL operation](postgresql-operation.md) before changing a deployment.

Backend injection is available through `create_app(settings, store=backend)`.
The application owns the injected backend and closes it at lifespan shutdown.
Backend setup currently happens before requests are served.

Both backends implement [bounded event retention](event-retention.md). The app
starts cleanup in the background, not as a blocking historical migration.
Runtime queries apply retention before limits; direct synchronous queries used by
offline migration/comparison tools keep access to all signed bodies by default.
PostgreSQL adds an event-ID index on its replacement table so foreign-key checks
during deletion do not repeatedly scan replacement slots. No new full-event or
tag-index backfill is required.

## Query and failure contract

Filters are ORed, results are deduplicated, same-author deletions hide their
targets, and results are ordered by descending creation time, then ascending
event ID for timestamp ties. The largest requested limit applies to the merged
result, with a default of 500 and a ceiling of 5000.

Requests allow at most 16 filters, 2000 values per filter, 128 partial prefixes
per ID/author field, and 8192 characters per string. Integers must fit a signed
64-bit value. Complete IDs use SQL `IN` expressions. Invalid requests receive
`CLOSED` while their WebSocket remains usable. Backend failures raise
`StorageError`: queries receive `CLOSED`, and publications receive an unsuccessful
`OK` without claiming that a commit definitely did not happen. Connection cleanup
runs even when a handler fails unexpectedly.

SQLite inserts the event, tag entries, replacement index, and deletion records in one transaction;
failed writes roll back. Its single connection and lock still serialize database
work. Moving that work to threads protects the event loop, but does not provide
parallel database access. PostgreSQL uses independent pooled connections, bounded
pool acquisition, and a per-statement timeout. Filter limits bound request
complexity; the statement timeout is not an overall request deadline.

## Stored event count

The dashboard's **Stored events** value is an exact row count at the time of its
last background collection, shared with the [Statistics page](statistics.md).
It includes retained
replacement history, deletion-hidden records, and witness receipts. It is not a
count of visible query results, unique authors, or witness jobs. Duplicate event
publications do not increase it.

Background aggregation runs through the async storage boundary with thread
dispatch, hourly by default. The total is the sum of the grouped counts from one
database snapshot, not a separately collected count. PostgreSQL `sp_statistics`
and SQLite `relay_statistics` persist one JSON summary. HTTP requests read the
worker's in-memory copy and never scan events or wait for a refresh. Failures
preserve the last saved summary; without one the total is **Unavailable**.
Statistics tables are derived data, not signed evidence or part of the migration
fingerprint. They are rebuilt after migration. PostgreSQL uses a transaction
advisory lock and rechecks freshness under the lock; SQLite serializes refreshes
with its connection lock and write transaction. PostgreSQL does not block event
writes for the scan, but shares pool and I/O resources. SQLite refreshes can delay
publication while its lock is held. The configurable query timeout bounds scan
work; it is not an overall pool-acquisition/shutdown deadline.

## Replaceable events

Following [NIP-01](https://github.com/nostr-protocol/nips/blob/master/01.md#kinds),
normal queries return only the newest event for each replacement identity:

- Kinds 0, 3, and 10000-19999: signature profile, full author key, and kind.
- Kinds 30000-39999: the same identity plus the first `d` tag value. A missing
  `d` tag or a first `d` tag without a value uses the empty string.
- Greatest `created_at` wins; equal timestamps select the lowest event ID.

Profile qualification follows the local NIP-PQ draft. Tagged and inferred
ML-DSA-44 keys share an identity; a Schnorr key and an SLH-DSA key with identical
bytes do not. Both backends now use profile-qualified author filtering, `p`/`a`
reference matching, and deletion authority. Bare 32-byte keys mean Schnorr;
other algorithms use `ALGORITHM~fullhexkey`, with the legacy bare ML-DSA-44 key
accepted as an alias. Short author prefixes match Schnorr only. SQLite backfills
auxiliary matching indexes on upgrade; original signed fields are not rewritten.

All original signed events remain stored unchanged. Replacement selection is
global within a slot, before request filtering and limits: an old version does
not reappear through an ID, tag, or historical time filter. Deleting the winner
hides it without resurrecting an older version. A subsequent newer event can
become the winner. Live subscriptions suppress already-superseded arrivals;
events previously delivered to clients cannot be retracted.

The replacement index is backfilled transactionally on first startup after an
upgrade. Back up the SQLite database using a consistent SQLite backup before
deployment, and allow time for the first-start scan. No signed event is rewritten
or re-witnessed. If historical replacement metadata cannot be interpreted,
startup fails rather than silently assigning a different author identity.

### Docker migration progress and temporary space

Compose defaults `/tmp` to a 1 GB tmpfs ceiling, configurable in `.env`:

```dotenv
SPURLINE_TMPFS_SIZE=1g
```

This is not preallocated memory. Usage consumes RAM/swap and counts toward any
container memory limit. Large SQLite index builds may need more temporary space;
1 GB is not a guarantee for every database. Free space on `/data` does not mean
the separate `/tmp` filesystem has space. Changing this setting requires container
recreation, not an image rebuild. Keep deployment-specific values in `.env`
rather than modifying the tracked Compose file.

Follow startup with `docker compose logs -f --tail=100 spurline`. Logs identify
backfills and index builds, include elapsed time, and report activity roughly
every 15 seconds while SQLite executes enough instructions. This is an activity
signal, not a percentage or completion estimate; a blocked disk operation may
delay updates. Existing indexes are skipped on subsequent starts. Completion
is logged only after the migration commits.

The relay does not listen until startup finishes. Health checks can therefore
report unhealthy during a long migration. A refresh readiness failure does not
necessarily mean migration failed: inspect logs before restarting. Use
`docker stats --no-stream spurline` and `docker exec spurline df -h /tmp /data`
to inspect activity and free space. Do not delete database, WAL, or SHM files.

Check the actual deployed storage with `docker volume inspect spurline-data`.
An existing named volume retains its bind options even if `SPURLINE_DATA_DIR`
changes; changing that environment variable does not relocate the database.

Kinds 1415-1418 remain regular events: distinct records and witness receipts are
not collapsed. This change does not add address-target deletion, change ephemeral
event storage, or change the merged-limit rule. PostgreSQL implementations must
also pass the replacement contract in `tests/test_replacement.py`.

## Publication admission

Short publication bursts wait for signature-verification capacity rather than
being immediately rejected. Configure these per-process bounds in `.env`:

```dotenv
SPURLINE_VERIFICATION_CONCURRENCY=4
SPURLINE_VERIFICATION_QUEUE_LIMIT=64
SPURLINE_VERIFICATION_WAIT_SECONDS=5
```

The queue limit counts waiting publishers, not active verification workers.
Zero disables waiting and restores immediate rejection when busy. The wait must
be finite and positive. Queue capacity checks do not yield, and cancellation or
timeout removes the waiter. The semaphore preserves queued acquisition order.

The timeout covers only waiting for admission: it does not interrupt signature
verification, witness acceptance, or database writes. A running native task
retains its slot until it finishes, even if its caller is cancelled. Signature
checks, duplicate handling, and acknowledgement-after-storage semantics remain
unchanged. Automatic witness acceptance continues to hold the same slot through
its synchronous persistence operation.

When the queue is full or the wait expires, Spurline returns a negative `OK`
with `rate-limited: verification capacity reached` and a queue-full or timeout
detail. That event has not been validated or stored by this attempt. This does
**not** establish the outcome of a multi-step payment: earlier mint or relay
operations may already have succeeded. Reconcile uncertain payments instead of
blindly retrying them.

Health checks and requests on other connections remain responsive while
publishers wait. Messages on a publishing connection are still handled in order;
the next message on that connection waits for its current publication handler.
Queued events consume memory up to the configured message limit plus decoded
object overhead, so do not raise queue capacity without considering memory.
These bounds are not a substitute for proxy connection limits or per-client
abuse controls, and they do not solve sustained storage overload.

No database migration or witness reauthorization is needed for these settings.
Rebuild/recreate the relay on the target host to deploy the code; then check
health and logs. Reconcile the source wallet before repeating funded Acorn tests.

## PostgreSQL path

The implemented backend uses binary author dictionaries and compact event and
reference indexes. Hashes select candidates; full values establish equality.
It supports atomic event/witness-job acceptance and receipt completion using the
same witness engine as SQLite. A synchronous pool behind thread dispatch preserves
that atomic interface without blocking the event loop.

Shared conformance tests cover filtering, replacement, deletion, replay, and
witness persistence on both backends. PostgreSQL-specific tests cover concurrent
publication, digest collisions, rollback, and statement timeout recovery. A
synthetic SQLite backup is replayed twice and compared with PostgreSQL, including
preserved signed bodies. This is not a completed migration of the deployed relay.

The [original design and migration test plan](postgresql-profile-qualified-storage.md)
remain useful for production cutover. The [offline importer](sqlite-postgresql-migration.md)
now provides atomic transfer and comparison; a successful comparison against a
copy of real data and representative load tests are still required.
Do not point an existing deployment at an empty PostgreSQL database expecting
its SQLite records and witness jobs to appear there.

Multiple relay processes also need shared event notifications. The current
broadcast mechanism only reaches clients in the process that receives an event;
shared PostgreSQL storage alone does not provide cross-process delivery. Design
notification delivery, duplicate handling, and reconnect recovery alongside that
deployment model. Service identity binding uses a local sentinel file, and
commissioning evidence uses a separate local SQLite administrative database.
Both need an explicit shared-state design before multi-instance deployment.
See [Service commissioning](service-commissioning.md) for backup requirements.
