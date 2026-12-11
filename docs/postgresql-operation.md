# PostgreSQL operation

PostgreSQL is Spurline's production event-storage direction. The backend is now
implemented, including automatic witness persistence. SQLite remains the default
so an upgrade cannot silently switch an existing relay to an empty database.
This release is not an automatic migration or a claim of production load capacity.

See the [production-readiness roadmap](production-readiness.md) for access-control
rollout gates, resource budgets, representative load tests and backup restoration.

For tag/reference query planning, local execution-plan evidence and a reproducible
benchmark, see [PostgreSQL query performance](postgresql-query-performance.md).

## Deployment boundary

Prefer a dedicated PostgreSQL service and data directory for Spurline, on a private
network shared only with the relay. The optional `compose.postgres.yaml` overlay
provides that layout and does not publish port 5432. Keeping its lifecycle separate
from OakGate prevents an OakGate stack refresh from also restarting relay storage.

Sharing OakGate's PostgreSQL server is possible, but use a separate `spurline`
database, a dedicated non-superuser login, and explicit network access. Do not
reuse OakGate's application database or administrator credentials. A Docker network
is connectivity, not database authorization. An external, database-only Docker
network can connect the services without attaching Spurline to OakGate's whole
application network. The URL works with either topology; choose one before cutover.

Run **one Spurline process** for now. PostgreSQL does not yet provide shared live
subscription delivery between relay processes. `/data` remains necessary for
service identity binding, the separate SQLite administrative store, authorization
evidence, and any witness key files. Keep that directory and its existing service
identity when changing event backends. Do not delete the old SQLite database.

## Configuration

```dotenv
# Leave empty on the existing relay until the migration comparison is complete.
SPURLINE_DATABASE_URL=postgresql://spurline:URL_ENCODED_PASSWORD@spurline-postgres:5432/spurline
SPURLINE_POSTGRES_POOL_SIZE=4
SPURLINE_POSTGRES_TIMEOUT_SECONDS=5
SPURLINE_POSTGRES_STATEMENT_TIMEOUT_MS=30000
```

Protect `.env` and avoid sharing rendered Compose configuration containing the
URL. The URL is excluded from the settings representation. Database errors exposed
by the storage adapter do not include credentials. Use TLS and appropriate
certificate verification when the database connection crosses an untrusted network.

Pool acquisition waits at most the configured timeout, with at most 64 queued
pool requests. Each SQL statement has its own timeout; this is not an end-to-end
transaction deadline. A database failure produces a negative acknowledgement or
closed query, never an unverified success. A connection loss during commit can
still leave the outcome uncertain: reconcile payment state before retrying.

### Dedicated server overlay

For a new evaluation deployment, add to `.env`:

```dotenv
COMPOSE_FILE=compose.yaml:compose.postgres.yaml
SPURLINE_POSTGRES_DATA_DIR=/mnt/lexar/spurline-postgres
SPURLINE_POSTGRES_PASSWORD=CHOOSE_A_SEPARATE_ADMIN_PASSWORD
```

Use a new, empty directory for PostgreSQL, separate from `SPURLINE_DATA_DIR`.
Create it on the host before starting the database. The PostgreSQL image manages
its own data-directory ownership; do not reuse Spurline's UID 10001 convention.
The overlay uses PostgreSQL 17 and initializes a `spurline_admin` bootstrap
administrator. That credential is **not** the relay's runtime login.

Start only the database, then provision a restricted runtime role interactively:

```sh
docker compose up -d spurline-postgres
docker compose exec spurline-postgres psql -U spurline_admin -d spurline
```

Inside `psql`:

```sql
CREATE ROLE spurline LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
\password spurline
REVOKE ALL ON DATABASE spurline FROM PUBLIC;
GRANT CONNECT ON DATABASE spurline TO spurline;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA relay AUTHORIZATION spurline;
ALTER ROLE spurline IN DATABASE spurline SET search_path = relay;
```

Set `SPURLINE_DATABASE_URL` with that runtime password, percent-encoding reserved
URL characters. Spurline owns its tables and performs schema setup at startup, so
the runtime role needs ownership of this dedicated schema. Start the relay only
after the cutover gates below, or use an isolated evaluation relay with no existing
data. Changing PostgreSQL image environment variables does not change passwords
or initialization settings in an already initialized cluster.

## Storage and compatibility

Schema version 1 uses these `sp_` tables:

| Tables | Purpose |
| --- | --- |
| `authors` | One binary key per algorithm/key pair, compact local author ID |
| `values` | Binary tag names/values and replacement discriminators |
| `events` | Binary event ID, compact author ID, original signed fields as JSON bytes |
| `tags`, `p_refs` | Compact reference indexes; valid `p` keys share the author dictionary |
| `replacements`, `deletions` | Profile-qualified winner selection and deletion visibility |
| `witness_jobs` | Atomic acceptance, durable pending work, receipt and broadcast state |
| `schema` | Schema version guard |

Only compact IDs and bounded digests enter B-tree indexes. Full verification keys
remain on the wire and in preserved signed event bodies. Digest lookup always
checks full binary equality. Sorted transaction advisory locks serialize interning
of the same digest bucket; collisions never merge distinct keys or values. All
writers must use this storage API, not insert directly into these tables.

Bare 32-byte author references mean Schnorr. PQ references use
`ALGORITHM~fullhexkey`; bare ML-DSA-44 keys remain compatible aliases. The same
normalization applies to valid `p` and `a` references without changing signed tags.
Short author prefixes are supported only for Schnorr. SQLite now follows the same
rules and transactionally backfills auxiliary indexes on its first upgraded start.
Allow time for that scan. Stock strfry is not changed.

Historical replaceable events remain stored, but normal queries expose only the
winner. Deleting a winner does not resurrect its predecessor. Existing limitations,
including no address-target deletion, remain. Ephemeral events now have a
[ten-minute retention window](event-retention.md), and kind 1059 defaults to thirty
days (`SPURLINE_GIFT_WRAP_RETENTION_DAYS`);
shared conformance is a backend contract, not a claim of complete NIP compliance.

## Verification

Use a disposable database with permission to create schemas. Each PostgreSQL test
creates a uniquely named schema and drops only that schema afterward.

```sh
SPURLINE_TEST_POSTGRES_URL=postgresql://USER:PASSWORD@127.0.0.1:5432/spurline_test \
poetry run pytest tests/test_storage_contract.py tests/test_replacement.py \
  tests/test_postgres_storage.py tests/test_postgres_pq.py \
  tests/test_postgres_app.py tests/test_automatic_witness.py tests/test_pq.py -q
```

Without the URL, PostgreSQL cases skip. Set `SPURLINE_TEST_LIBOQS_PATH` to a trusted
liboqs library to include native PQ tests. Tests cover filter parity, same-profile
deletion, replacement ties, replay, large keys and tags, forced digest collisions,
concurrent publication, rollback, timeout recovery, and atomic witness writes.
The replay test uses a synthetic SQLite backup; it is not evidence that the live
relay's dataset has been migrated. CI is configured to exercise PostgreSQL 17 without building
the Spurline image.

## Existing-relay cutover gates

1. Keep the production URL unset while evaluating the backend separately. Capture
   the source version and NIP-PQ draft hash with the test evidence.
2. Take a consistent SQLite backup, including historical events and witness jobs,
   plus the administrative state and keys. Do not copy a live database file while
   ignoring its WAL. Work only on the copy for comparison.
3. Use the [offline importer and comparison runbook](sqlite-postgresql-migration.md).
   It preserves events and witness state without issuing new receipts, including
   unavailable, pending, issued, and broadcast status. Ordinary publication is
   not a migration API.
4. Compare author/tag filtering, replacement, deletion, raw signed bodies, receipt
   retrieval and replay on the real copy. Report intentional namespace corrections
   separately from regressions. Repeat import must not duplicate events or receipts.
5. Load-test representative concurrent publishers and subscribers. Measure pool
   waits, database latency, verification queue saturation, and witness backlog.
6. Stop writes for the final transfer, verify parity again, then select the URL.
   Check health, remote PQ witnessing, and Acorn record lifecycle before funded
   payment testing. Record a rollback plan that accounts for new PostgreSQL writes;
   reverting to an old SQLite snapshot alone would lose those writes.

The importer and automated comparison checks are implemented. Running them on a
production copy and completing representative load tests remain deployment gates.
No Docker image build or deployment is required to run the native backend tests.
