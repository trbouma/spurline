# SQLite to PostgreSQL migration

Spurline provides three offline operator commands:

- `storage snapshot`: create a consistent SQLite copy, including committed WAL data,
  and prepare current comparison indexes on that copy only.
- `storage import-postgres`: verify and import all historical events and witness
  jobs into an empty PostgreSQL target, then compare before committing.
- `storage compare-postgres`: independently repeat comparison against the same
  snapshot and its completed import manifest. It does not initialize target schema.

These commands never publish events, load a signing key, create observations, or
issue new receipts. Verification of PQ signatures needs a trusted liboqs library.
There is no signature-verification bypass and no automatic repair of invalid data.

## Safety boundary

Rehearse against a **separate empty database/schema** first. The production source
remains unchanged. Use the [PostgreSQL setup guide](postgresql-operation.md) to
provision the server and dedicated runtime role. Do not use OakGate's application
database or its administrator credentials.

Stop every relay process using the target before importing or comparing. Both
commands require `--offline` as an explicit acknowledgement and take exclusive
locks on Spurline's tables; this is not an online migration. Lock acquisition has
a five-second timeout, so unexpected users cause failure rather than indefinite
waiting. The flag does not stop processes for you.

Migration SQL statements default to a five-minute timeout, separate from the
runtime relay setting. `--statement-timeout-ms` can raise this to at most 3600000
(one hour) for a measured large-data comparison. This is not a total-import timer.

One transaction covers imported events, indexes, witness jobs, the import manifest,
and verification. An error or cancellation rolls back those writes. Initial empty
schema creation and PostgreSQL sequence allocation may remain. The importer is
bounded-memory but deliberately uses a long transaction: provision disk/WAL space,
allow a maintenance window, and measure runtime on the rehearsal copy. It may take
substantial time on a large relay; there is no resumable partial-batch import.

A rerun with the **identical** snapshot checks existing data and reports
`already-imported`. Different snapshots or unrelated target records are refused.
If the connection is lost during commit, rerun with the same snapshot to determine
the outcome. Do not assume that a missing success message proves rollback.

## What comparison checks

- Every original signed event body is preserved byte-for-byte as stored in SQLite,
  including signature and tag order. All source signatures and IDs are verified.
- All event metadata, tag/reference indexes, replacement winners and deletion
  records match, including future-target deletion records.
- Every event's visible/hidden result matches, checked in bounded ID batches.
- Every witness job's original inputs, state, receipt, broadcast flag and relative
  processing order match. Receipt signatures and subject bindings are verified.
- Deterministically spaced event samples drive extra author, tag, kind, time,
  prefix, OR and limit queries. Default: 100 sampled events. Reports distinguish
  these sampled filter checks from the exhaustive record/index/job checks.

Use `--filter-samples 1000` for broader query sampling. `--filters-file` accepts
additional filter sets, for example:

```json
[
  [{"kinds": [1415, 1416]}],
  [{"kinds": [1418], "limit": 100}],
  [{"authors": ["FULL_AUTHOR_REFERENCE"]}]
]
```

Replace the placeholder with a real reference. PQ authors use
`ALGORITHM~fullhexkey`; bare ML-DSA-44 keys remain compatible aliases. Comparisons
use **current profile-qualified semantics** on both stores. Upgrading the snapshot's
indexes can intentionally correct legacy raw-key author/deletion behavior; this
does not claim parity with an older relay's ambiguous raw-key semantics. The
production source itself is not upgraded by these commands.

## Deployment procedure

Build the new image on your target machine first, using the PQ runtime if your
data contains PQ events. Do not run `refresh-containers.sh` during the transfer:
it starts services, while the migration requires the relay to remain stopped.
The commands below assume the existing container paths `/data/spurline.sqlite3`
and `/opt/liboqs/lib/liboqs.so`. Adjust them to your actual deployment.

1. Rehearse on a copy and a separate target. Record the Spurline commit, reviewed
   NIP-PQ draft, report, dataset size, runtime and required disk space. A rehearsal
   while production continues receiving writes is not the final cutover snapshot.
2. For final transfer, stop the relay and keep it stopped. Preserve a consistent
   backup of the entire data directory, `.env`, administrative database and keys.
   Keep any WAL/SHM files with their databases; never delete them to force startup.

```sh
docker compose stop spurline
docker compose run --rm -T --no-deps --entrypoint spurline spurline \
  storage snapshot --source /data/spurline.sqlite3 \
  --output /data/migration-final.sqlite3
```

The output must be a new filename. It is created mode 0600. Ensure enough free
space for the copy and its index backfill; SQLite index builds can also need more
temporary space than the configured `/tmp` tmpfs. The original event database is
opened read-only. The SQLite backup API includes committed WAL records.

3. Point `SPURLINE_DATABASE_URL` in `.env` at the **fresh final** PostgreSQL target.
   Ensure PostgreSQL is running and reachable, but do not start Spurline yet. Keep
   `SPURLINE_DATABASE` and its `/data` mount unchanged: they still locate the
   administrative SQLite database and service-identity sentinel. Keep the same
   service and witness keys, policy, and operator authorization evidence.

```sh
docker compose run --rm -T --no-deps --entrypoint spurline spurline \
  storage import-postgres --source /data/migration-final.sqlite3 --offline \
  --liboqs-path /opt/liboqs/lib/liboqs.so \
  > migration-import-report.json
```

For a purely classical source, omit `--liboqs-path`. Progress goes to stderr; the
success report is JSON on stdout. Check the command's exit status and require
`"status": "matched"` with `"action": "imported"` or `"already-imported"`.
The report contains a logical SHA-256 fingerprint of all preserved source events
and ordered jobs, not the physical SQLite file hash or a database password.

4. Independently compare before allowing new writes:

```sh
docker compose run --rm -T --no-deps --entrypoint spurline spurline \
  storage compare-postgres --source /data/migration-final.sqlite3 --offline \
  --liboqs-path /opt/liboqs/lib/liboqs.so \
  > migration-compare-report.json
```

5. Only after both checks succeed, start the relay with its PostgreSQL URL:

```sh
docker compose up -d --no-deps --force-recreate spurline
docker compose logs --tail=100 spurline
curl --max-time 10 -fsS http://127.0.0.1:8780/health
```

Confirm operator/witness status, then run the remote PQ test and Acorn record
lifecycle test. Reconcile any uncertain payments before funded payment testing.
Run only one relay process; PostgreSQL does not yet provide cross-process live
subscription fan-out. Database migration does not require a new witness grant if
the service identity, signing key, policy and authorization scope remain unchanged.

## Deployed cutover milestone

On 9 December 2026, the operator reported a successful import and PostgreSQL
cutover for `spurline.safebox.dev`. The relay had remained stopped since snapshot
creation. The import report returned `status: matched` and `action: imported`:

- 2,098,831 signed event bodies and 10 witness jobs checked.
- All event/tag/reference/replacement/deletion indexes and ID visibility checked.
- 738 filter cases across 100 sampled events matched.
- Source digest: `bbc1393914a6a558b11e82fa3cbe726ecbdbe919f6609d95933fe7491e268fb1`.
- Integrity 784.699s; fingerprinting 610.879s; import 2551.614s;
  comparison 4785.869s (about 2 hours 26 minutes total across these phases).

The import's full comparison completed before commit. A separate post-import
comparison was not reported as completed for this cutover. Acorn's remote record
lifecycle passed, and the operator confirmed OakGate payments working after
unlocking the mint's LND backend. The remote PQ test passed in 1.31 seconds:
ML-DSA-44 event `6b39f6c605b3533a28ff7e330f73afa33f73b042842ec58ac39c6f16c367636f`
was accepted and retrieved, and PQ witness receipt
`d217dead02d0649bc30d98a4bb29daf202181c401589a20d5de2b36adc443b7a`
was issued and verified against the advertised signed authorization.

These are functional cutover checks, not a sustained-load benchmark or proof of
disaster recovery. Retain the snapshot and reports; tested PostgreSQL backups,
restore drills, monitoring and load testing remain operational follow-up work.

## Witness continuity and rollback

The administrative authorization database is **not** imported into PostgreSQL.
Keep `spurline.sqlite3.service.sqlite3`, `service-identity.json`, key files, and
configuration with their existing paths and permissions. Preserve exact policy
bytes. The event-store importer alone is not a complete service backup.

Pending jobs retain their original observation times. On restart the worker checks
their original deadline, current authorization and clock policy. Jobs that expire
during downtime may become unavailable; migration must not refresh timestamps to
make them eligible. Already-issued but unbroadcast receipts retain at-least-once
broadcast behavior; issued receipts are not regenerated.

Before any PostgreSQL writes, rollback can select the original SQLite backend
again. After PostgreSQL accepts records or advances witness jobs, simply reverting
to the old SQLite snapshot loses that new state. Stop writes and preserve both
stores for reconciliation; a reverse importer is not provided. Likewise, an exact
snapshot comparison is expected to fail once normal relay activity changes the
target. Keep the successful pre-start reports as the cutover record.

## Recovering from shared-memory exhaustion

An early importer version reused normal publication's per-author/value advisory
locks inside the single import transaction. Distinct keys and tags accumulated
locks until PostgreSQL could raise `OutOfMemory` (SQLSTATE 53200), with server
diagnostics `out of shared memory` and a `max_locks_per_transaction` hint. This is
not necessarily exhaustion of the container's RAM. PostgreSQL advisory locks use
a finite [shared lock table](https://www.postgresql.org/docs/17/explicit-locking.html#ADVISORY-LOCKS).

The corrected importer relies on its existing exclusive table locks instead of
accumulating per-value advisory locks. The storage helper verifies that it holds
both dictionary-table locks before enabling this path. Normal relay publication
retains its bucket locks and collision-safe full-value comparisons. Atomic import,
validation, comparison, and rollback behavior are unchanged.

Keep the completed SQLite snapshot. Update and rebuild the image on the target
without running the refresh script or recreating the live relay, then rerun the
same rehearsal import against the same rehearsal database. A failed pre-commit
transaction rolls back; if the commit outcome is uncertain, the matching manifest
and comparison determine whether the snapshot was already imported. Do not clear
tables or raise lock limits just to bypass this error. No database tuning is
required for this fix. Repeated imports still perform the full integrity scan and
verification; they do not resume at the last logged record count.

If failure persists, inspect PostgreSQL logs to distinguish lock-table exhaustion
from other memory errors. The CLI now reports shared-memory exhaustion explicitly
without printing SQL statements, event contents, or connection credentials.

## Import throughput and progress

The offline importer uses PostgreSQL COPY and set-based dictionary lookups rather
than calling the live publication path for every record. It batches at most 200
events or 8 MiB of source JSON; one oversized event is processed alone. These are
batch limits, not a total process-memory limit. Full profile/key and tag-value
comparisons remain collision-safe. The signed JSON bytes go directly into the
logged event table without an additional rewrite.

Small unlogged staging tables live in the destination schema and are dropped in
the same transaction. They do not require database TEMP privileges. Final tables
remain logged. Every batch requires exclusive locks on all event-store tables;
there are no intermediate commits, and failures still roll back the entire import.
Normal relay publication is unchanged.

Comparison fetches metadata and tag indexes in bounded batches, while still
verifying every event and comparing its exact signed body. Replacement, deletion,
visibility, witness jobs and sampled filters are checked before commit. Import
and comparison scan SQLite in physical row order to reduce random reads. Filter
samples therefore follow that order; the fingerprint retains its original ID
order and framing, so existing snapshot manifests remain compatible.

The integrity scan reports elapsed-time heartbeats, not a percentage. Import
progress reports average events/second; the JSON report includes phase timings.
Large snapshots, signatures, indexes, storage speed and final comparison can still
make migration lengthy. Progress marked `uncommitted` is not a resumable checkpoint.

For reproducible local measurements, use a disposable PostgreSQL cluster:

```sh
SPURLINE_TEST_POSTGRES_URL=postgresql://127.0.0.1:55439/postgres \
  poetry run python scripts/benchmark_migration.py --events 20000
```

The script creates synthetic signed events and a temporary schema, then removes
them. It refuses non-local database hosts. Use `--baseline-ref FULL_COMMIT_SHA`
to compare a trusted local revision of the importer without changing the checkout.
Timings exclude fixture creation and include import, comparison and commit; they
are not a prediction for the deployed database.

A local PostgreSQL 14 measurement on December 9, 2026 used 20,000 synthetic
events with 4 KiB content, 16 authors and six unique tag values per event. The
previous importer (`3c84a1a32310aef441fb642aecf79df78f3e44d6`) completed in
147.55 seconds; the batched importer completed in 19.50 seconds, about 7.6 times
faster. Both returned `matched`. SQL execute calls fell from 684,539 to 1,680,
plus 700 COPY operations. This is a development benchmark, not a production
capacity or completion-time guarantee.

An already-running import continues using its loaded code; it cannot be upgraded
in place. To deliberately restart with the updated installation/image, stop only
the one-off importer and wait for it to exit before retrying. Uncommitted work
rolls back. Keep the prepared snapshot and do not restart the relay or reset the
database. If commit completed just before cancellation, the matching manifest and
comparison make the retry an `already-imported` check instead. Integrity checking
and fingerprinting run again; the retry cannot resume from a progress counter.
