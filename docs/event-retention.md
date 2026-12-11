# Event retention

Spurline applies these relay-wide limits automatically on SQLite and PostgreSQL:

| Kind | Retention |
| --- | --- |
| 20000 through 29999, inclusive | 10 minutes |
| 1059 (gift wrap) | 30 days by default; configurable |
| All other kinds | Unchanged by this policy |

Age is measured from the signed `created_at` Unix timestamp, not arrival time.
An event is expired when its timestamp is **strictly older** than the cutoff.
Exactly ten minutes or thirty days old remains eligible until the next second.
Clock accuracy matters. Previously stored future-dated events age from their
declared timestamp; this is not a receipt-time TTL.

This is a local retention policy, not a promise of archival storage. In particular,
recipients must retrieve gift wraps within the configured window. Downloaded client copies,
backups, other relays and exports are outside this cleanup. Thirty days is the
default retrieval window; a shorter configuration reduces it. Applications that use
gift wraps as their only durable wallet or record store need a separate persistence
and recovery strategy before deploying this policy.

NIP-01 describes ephemeral events as not expected to be stored. Spurline's
ten-minute replay buffer is an explicit local compatibility choice, **not a
NIP-01 ten-minute deletion rule**. NIP-40 `expiration` tags are separate and are
not implemented by this change.

## Publication, replay and cleanup

Configure kind-1059 retention in the deployment `.env`:

```dotenv
SPURLINE_GIFT_WRAP_RETENTION_DAYS=30
```

Omitting the variable keeps thirty days. For a seven-day policy, use `7`.
Only whole numbers from 1 to 36500 are accepted; zero does not disable retention.
The ephemeral window remains ten minutes. Compose passes this setting into the
container; recreate the relay after changing it. Native runs must export the
variable into the process environment. No database migration is required.

Publication checks, replay, live delivery and cleanup use the same configured
window on both backends. The startup log reports the selected number of days.
**Shortening the window also deletes existing envelopes beyond the new cutoff.**
Increasing it cannot recover records already deleted. Review pending payment
delivery and recovery before reducing the value.

Expired publications receive a negative `OK` with a `blocked:` retention message;
they are neither stored nor broadcast nor queued for witnessing. Query filtering
excludes expired events before applying result limits, even while the physical
cleanup backlog is draining. Live delivery also checks expiry.

A background worker starts with the app, without waiting for historical cleanup
before serving requests. It deletes up to 500 events **per policy** in each
transaction. After a nonempty batch it pauses one second; when caught up or after
a storage error it waits sixty seconds. Cleanup scheduling and batch sizes remain
built-in defaults. PostgreSQL uses a nonblocking advisory lock and skips rows
locked by other transactions. SQLite serializes each bounded batch with its other
storage operations. SQL work has timeouts and each batch commits or rolls back
together with its tag/author-reference index removals.

**Deployment removes existing expired events too.** A large historical backlog can
take time to delete. Monitor logs for `Event retention enabled`, `Event retention
deleted` and `Event retention batch failed`. Stop the relay to stop cleanup;
completed batches cannot be undone except from a separate backup.

No event bodies are rewritten. Replacement history for other kinds, deletion
tombstones, and issued kind-1418 witness receipts are preserved. The separate
witness audit/job store is not purged: if an operator explicitly configured
witnessing for these short-lived kinds, its observation evidence can still contain
the subject. Default witnessing of kinds 1415/1416 is unaffected. Retention of that
audit evidence must be addressed in the operator's witness policy, not silently
changed by ordinary relay-event cleanup.

PostgreSQL author and tag-value dictionaries remain shared and may retain unused
keys/values. Cleanup removes event rows and their search associations, not every
historical copy of metadata. This is not secure erasure. PostgreSQL vacuum and
SQLite free pages generally make space reusable; files need not shrink. Do not run
blocking `VACUUM FULL` on the live relay just to reduce the displayed file size.

The [statistics summary](statistics.md) catches up on its next scheduled refresh.
It can include expired events pending physical cleanup, and retains its displayed
collection time. Offline migration comparison tools deliberately inspect all
stored events; creating a snapshot or importing one does not run this app worker.

## Verification

Shared backend tests cover cutoff boundaries, bounded batches, literal and
profile-qualified tag cleanup, replay limits, unrelated kinds and rollback.
WebSocket tests cover expired publication rejection and fresh live/replay delivery.
Run the PostgreSQL tests only against a disposable database using
`SPURLINE_TEST_POSTGRES_URL`; never point the test harness at production.
