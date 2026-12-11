# PostgreSQL storage with profile-qualified authors

Status: design proposal, 9 December 2026. No PostgreSQL adapter, migration,
database copy, or cutover is performed by this note. SQLite remains the default.

## Implementation update

The original proposal below records the design baseline, not the current feature
status. PostgreSQL event storage and shared SQLite/PostgreSQL conformance tests
are now implemented. See [PostgreSQL operation](postgresql-operation.md) for the
actual schema, settings, and remaining cutover gates.

The implementation uses a synchronous pooled store behind thread dispatch so the
existing atomic witness engine works with either backend. Transaction advisory
locks serialize digest buckets before full-value comparison, rather than using
the bucket tables sketched below. Valid `p` references share the binary author
dictionary; normalized `a` values use the binary value dictionary. Legacy Schnorr
prefix matching remains available. Author/tag matching and deletion authority
are now profile-qualified on both backends, with SQLite auxiliary-index backfill.
The deployed relay completed its PostgreSQL cutover on 9 December 2026, with
2,098,831 events and 10 witness jobs imported and compared successfully.
Multi-process relay broadcast remains out of scope. Stock strfry is unchanged.

An [offline snapshot/import/comparison CLI](sqlite-postgresql-migration.md) now
implements the migration path. It preserves exact event and witness-job payloads,
checks signatures, and commits only after comparison succeeds. The snapshot and
test evidence for this cutover is summarized in the
[migration milestone](sqlite-postgresql-migration.md#deployed-cutover-milestone).
Future deployments must collect their own evidence.

The dashboard and statistics page share a saved retained-event distribution,
refreshed hourly in the background (daily is configurable). It includes hidden
history rather than applying query visibility rules. See
[Relay statistics](statistics.md) for refresh, failure and performance semantics.
This adds a small derived summary table, without altering signed events or
maintaining counters in the publication transaction.

## Source and boundaries

This design uses the **local, uncommitted** author-namespace and reference rules
in `/Users/trbouma/projects/nips/PQ.md`, branch `pqc`, not the published NIP.
At review, that checkout's HEAD was
`9f62d36eb2a1b68db0c0de20a3cf069c056180d1` and the working file SHA-256 was
`e15b0dce4a53479ee96798d25713b9203a49ab9e1bbce89ad72cb6aa4baeab33`.
The HEAD alone does not contain the draft changes. Preserve a reviewed copy of
the draft with migration test artifacts and re-review if its hash changes.
Do not commit or push the NIP as part of this storage work.

The reviewed Spurline baseline is
`c341a85ba5dc43928e7b4c7b2b153aa62e4624a5`. Its storage is not yet conformant to
these new namespace rules:

- `EventStore` stores/indexes raw hexadecimal `pubkey` and tag values.
- `filters.py` compares raw author keys, including prefixes, and literal tags.
- Deletion visibility compares `deleted_by` with raw `events.pubkey`.
- At that baseline there was no replaceable/addressable winner selection;
  every distinct event ID is retained and queried unless hidden by deletion.
- Automatic witnessing uses synchronous `EventStore` methods directly and
  `create_app` explicitly requires `SQLiteStorage` when witnessing is enabled.

These are migration inputs, not semantics to quietly reproduce as NIP-PQ
conformance. Track baseline parity and intentional corrections separately.

Subsequent SQLite correction: replacement selection now uses a profile-qualified
index, preserves signed history, and exposes only the current winner. Query ties
now sort by ascending event ID. See [storage behavior](storage-backends.md#replaceable-events).
The source manifest must identify whether a snapshot predates this correction;
do not compare an old baseline with corrected behavior as though they were equal.

Stock strfry stays unchanged. It continues serving Schnorr events and must
reject unsupported PQ events. No key truncation, hash substitution, event
rewriting, verification bypass, or algorithm translation is proposed for it.

## Invariants

1. The wire `pubkey` remains the complete lowercase hexadecimal verification
   key. Preserve signed fields, exact signatures, tag contents and tag order.
2. Author equality is `(signature profile, full binary public key)`. Use the
   exact algorithm identifier selected by Stroma, never key length alone.
3. Tagged and inferred ML-DSA-44 with identical key bytes share one author ID;
   identical bytes under Schnorr and SLH-DSA do not. An ID is local to a database,
   not portable evidence, a public identifier, or a trust assertion.
4. Full keys occur once per pair in the normalized lookup dictionary. Original
   events still contain their original keys: deduplicating the lookup copy is
   not permission to remove keys from preserved event data.
5. No unbounded key, tag value, address discriminator, signature, or raw event
   goes into a B-tree key or an `INCLUDE` column. Binary storage alone does not
   solve the large-index-entry problem.
6. Digest equality only selects candidates. Full profile/key equality is always
   checked, including cache hits, interning, filtering, replacement and deletion.

## Proposed schema

The following is a review skeleton, **not an executable migration**. It omits
role grants, interning functions, trigger definitions and migration bookkeeping;
those are required before implementation is accepted. PostgreSQL `bytea` and
`sha256(bytea)` support binary storage and fixed-size lookup digests. See
[binary string functions](https://www.postgresql.org/docs/16/functions-binarystring.html)
and [index types](https://www.postgresql.org/docs/16/indexes-types.html).

```sql
CREATE TABLE signature_profiles (
    profile_id smallint PRIMARY KEY,
    name text COLLATE "C" NOT NULL UNIQUE CHECK (octet_length(name) <= 80),
    public_key_bytes integer NOT NULL CHECK (public_key_bytes > 0)
);

CREATE TABLE author_buckets (
    profile_id smallint NOT NULL REFERENCES signature_profiles,
    key_hash bytea NOT NULL CHECK (octet_length(key_hash) = 32),
    PRIMARY KEY (profile_id, key_hash)
);

CREATE TABLE authors (
    author_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile_id smallint NOT NULL REFERENCES signature_profiles,
    public_key bytea NOT NULL,
    key_hash bytea GENERATED ALWAYS AS (sha256(public_key)) STORED,
    FOREIGN KEY (profile_id, key_hash) REFERENCES author_buckets
);
CREATE INDEX authors_lookup ON authors (profile_id, key_hash);

CREATE TABLE value_buckets (
    value_hash bytea PRIMARY KEY CHECK (octet_length(value_hash) = 32)
);
CREATE TABLE literal_values (
    value_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    value_bytes bytea NOT NULL,
    value_hash bytea GENERATED ALWAYS AS (sha256(value_bytes)) STORED,
    FOREIGN KEY (value_hash) REFERENCES value_buckets
);
CREATE INDEX literal_values_lookup ON literal_values (value_hash);

CREATE TABLE events (
    event_id bytea PRIMARY KEY CHECK (octet_length(event_id) = 32),
    author_id bigint NOT NULL REFERENCES authors,
    created_at bigint NOT NULL CHECK (created_at >= 0),
    kind integer NOT NULL CHECK (kind BETWEEN 0 AND 65535),
    raw_json bytea NOT NULL
);
CREATE INDEX events_order ON events (created_at DESC, event_id DESC);
CREATE INDEX events_kind_order ON events (kind, created_at DESC, event_id DESC);
CREATE INDEX events_author_order ON events (author_id, created_at DESC, event_id DESC);
CREATE INDEX events_author_kind_order ON events (author_id, kind, created_at DESC, event_id DESC);

CREATE TABLE event_p_refs (
    event_id bytea NOT NULL REFERENCES events,
    referenced_author_id bigint NOT NULL REFERENCES authors,
    PRIMARY KEY (referenced_author_id, event_id)
);
CREATE INDEX event_p_refs_event ON event_p_refs (event_id);

CREATE TABLE event_a_refs (
    event_id bytea NOT NULL REFERENCES events,
    referenced_kind integer NOT NULL CHECK (referenced_kind BETWEEN 0 AND 65535),
    referenced_author_id bigint NOT NULL REFERENCES authors,
    d_value_id bigint NOT NULL REFERENCES literal_values,
    PRIMARY KEY (referenced_kind, referenced_author_id, d_value_id, event_id)
);

CREATE TABLE event_literal_tags (
    event_id bytea NOT NULL REFERENCES events,
    name_value_id bigint NOT NULL REFERENCES literal_values,
    value_id bigint NOT NULL REFERENCES literal_values,
    PRIMARY KEY (name_value_id, value_id, event_id)
);

CREATE TABLE deletion_targets (
    target_event_id bytea NOT NULL CHECK (octet_length(target_event_id) = 32),
    deleting_author_id bigint NOT NULL REFERENCES authors,
    deletion_event_id bytea NOT NULL REFERENCES events,
    deleted_at bigint NOT NULL CHECK (deleted_at >= 0),
    PRIMARY KEY (target_event_id, deleting_author_id)
);

-- Future replacement projection, disabled in the legacy-parity phase.
CREATE TABLE replacement_slots (
    author_id bigint NOT NULL REFERENCES authors,
    kind integer NOT NULL CHECK (kind BETWEEN 0 AND 65535),
    d_value_id bigint NOT NULL REFERENCES literal_values,
    current_event_id bytea REFERENCES events,
    PRIMARY KEY (author_id, kind, d_value_id)
);
```

Profile rows are seeded from the reviewed Stroma profile registry, including
exact public-key lengths. Profile IDs and their meanings are immutable. A write
function or trigger must enforce key length for the referenced profile; a
foreign key alone does not enforce this. Unsupported profiles are not guessed.
Author dictionary entries introduced by references do not prove possession of a
signing key or authorization to act.

`raw_json` holds UTF-8 bytes of the preserved event representation. Copy SQLite's
existing `raw_json` exactly, rather than converting it through JSONB. SQLite
already reserializes accepted events; original transport whitespace or unknown
fields it discarded cannot be recovered. Check both copied raw bytes and the
canonical signing payload. Return the existing `StoredEvent` shape from `query`.
Do not re-sign or normalize stored tags to the newer reference syntax.

`literal_values` holds exact UTF-8 bytes without Unicode normalization, allowing
long discriminators and tag values without large B-tree entries. Decode only
when needed. Searchable valid `p` and `a` references use their dedicated tables,
not an additional full-key literal index. Other indexed tag names/values use
dictionary IDs; `#e` retains exact event-ID matching. Repeated tag occurrences
remain in `raw_json`; posting lists may collapse duplicate membership entries.

`deletion_targets` intentionally has no FK to its target: a deletion can arrive
before its subject. Validate that the deleting author ID equals the deletion
event's author ID. Query visibility compares it with the target's author ID,
not just a key digest. Retain the deletion event and its original tags as evidence.

## Collision-safe interning and transactions

Do **not** add `UNIQUE(profile_id, key_hash)`: a hash collision must not merge two
authors or make an otherwise valid different key unrepresentable. Instead:

1. Validate/decode the profile and full key using shared Stroma rules.
2. Compute the digest; insert its bucket with `ON CONFLICT DO NOTHING`.
3. Lock that bucket row with `SELECT ... FOR UPDATE`.
4. Under a fresh READ COMMITTED statement snapshot, read all dictionary rows in
   the bucket and compare the full binary key. Return the existing ID on equality.
5. Otherwise insert a distinct author row, then commit with the event transaction.

All dictionary writes go through one controlled interning function; deny direct
table writes to the runtime role. The function recomputes the hash and validates
length, rather than trusting caller-supplied digests. Exact-pair uniqueness is a
serialized invariant, not provided by the nonunique index alone. Restrict
dictionary updates/deletes; caches must retain the full tuple as their key.
Apply the same protocol to literal values, comparing full bytes on collision.

Intern and lock multiple buckets in a deterministic order. Retry bounded
deadlock/serialization failures; never retry an ambiguous network commit as if
it certainly failed. Inject digest collisions in tests below the production hash
function so exact comparison and concurrent insertion are genuinely exercised.

Event insertion, all postings, deletion effects, and any enabled replacement
projection must commit atomically. Preserve `save` returning false for duplicate
event IDs. Current SQLite keeps the first stored signature for an event ID;
record and quarantine conflicting signature variants during import rather than
overwriting one that an existing receipt may bind. This phase does not redefine
event-ID deduplication or fabricate signature variants lost by the source.

## Reference parsing and query behavior

Use one profile-aware reference parser for SQL queries, in-memory live filters,
replacement and deletion. Move reusable parsing into Stroma when implemented;
do not maintain separate backend-specific interpretations.

| Input | Normalized lookup |
| --- | --- |
| Bare 64-character lowercase hex | Schnorr only, never SLH-DSA |
| `ML-DSA-44~<full key>` | ML-DSA-44 author tuple |
| Bare 2,624-character lowercase hex | ML-DSA-44 only; explicitly enabled compatibility alias |
| Exact `SLH-DSA-...~<full key>` | That exact SLH-DSA profile, even for 32-byte keys |
| `<kind>:<author-reference>:<d>` | Parse the first two colons; preserve the entire remaining `d` |
| Unknown/malformed profile, wrong length, extra `~` | Reject query reference, never broaden or guess |

Resolve a filter reference to `(profile, bytes)`, look up its digest bucket,
compare the entire key and obtain IDs. Read-only queries must not intern new
dictionary entries. `authors` then uses `events.author_id`; `#p` uses
`event_p_refs.referenced_author_id`; `#a` uses the normalized coordinate and
exact discriminator. A missing tuple is an empty match, not removal of a filter.
The optional author in an `e` tag is parsed consistently when used by an
application, but it does not change `#e` into an author lookup.

Malformed historical references remain in preserved events with a diagnostic,
but are not assigned guessed author IDs. In particular, old bare SLH-DSA keys
must not inherit the event signer's algorithm. Existing bare ML-DSA-44 `p`/`a`
values match the qualified spelling only under the documented compatibility alias.

The local draft defines complete author references, not PQ prefix syntax.
Proposed first profile-aware mode rejects partial `authors` references, including
old Schnorr prefixes, rather than dropping the constraint. This is an explicit
compatibility delta needing approval before rollout; legacy SQLite parity tests
continue covering today's prefixes. Event-ID prefix behavior is separate and
must remain compatible, including odd-nibble prefixes and maximum ranges.

Retain current OR-between-filters, AND-within-filter, OR-within-value-list,
deduplication and descending timestamp, ascending event-ID ordering in the
corrected implementation (the historical baseline used descending IDs). Preserve inclusive
time bounds and the existing merged-limit rule (largest supplied limit, default
500, ceiling 5000); changing it is not part of the storage migration. Apply
visibility before limits. Preserve current request bounds, currently 8192
characters per string, and bound SQL execution time and pool concurrency.

## Replacement and deletion rollout

First record what the unmodified SQLite copy returns. The historical baseline
has no replacement projection; current SQLite does. Select the appropriate
oracle from the snapshot manifest. Legacy parity must report the correction as
an intentional delta, not silently hide it during import.

Implement namespace correctness in a separately tested shared behavior mode.
Replacement has now been independently implemented in SQLite: the target PostgreSQL slot is
`(author_id, kind)` for replaceable kinds, and `(author_id, kind, exact d)` for
addressable kinds. Use an interned empty discriminator for non-addressable slots.
Freeze the supported NIP-01 kind ranges, first-`d`/missing-`d` rules, newest-time
selection and lowest-event-ID tie break as explicit fixtures before enabling it.
Ordinary descending query order must not become the replacement tie break.
Keep raw older events as retained evidence; projection visibility is separate.

An ID deletion hides only a target with the same profile-qualified author ID,
including deletion-before-target arrival. A different profile with identical
key bytes cannot delete it. Preserve baseline ID-deletion timing behavior in
the parity phase; no timestamp cutoff is currently applied by SQLite.
Address-target deletion is not implemented today. Specify and test its temporal
cutoff and coordinate parsing in the replacement stage rather than silently
adding it during import. Current SQLite suppresses older candidates even when
the winner is deleted. Preserve this policy; never resurrect history through
a naive recomputation of the latest visible row.

## Storage and witness boundary

Keep `EventStorage.save/query/close`, async errors and `StoredEvent` results as
the relay-facing interface. Implement a future `PostgreSQLStorage` with its own
pool and versioned schema migrations, injected through `create_app`. Stroma
continues cryptographic validation; storage gets the resolved profile from the
validated event path, rechecking profile metadata consistency where necessary.
Never migrate invalid legacy data by disabling signature verification.

Automatic witnessing needs an explicit optional storage capability, not access
to `SQLiteStorage._store`: atomic event-plus-observation enqueue, bounded job
claiming, atomic receipt-plus-job completion, and durable broadcast state.
Define its methods in a companion protocol before enabling PostgreSQL witnesses.
Preserve observation timestamps, exact subject signatures, receipt bytes,
authorization references, queue limits, restart recovery and issuance safeguards.
Replay/import must not enqueue fresh observations or mint new witness receipts.

Commissioning and witness authorization currently use another local SQLite
database plus service identity files. Event storage migration does not make
these distributed. Retain the current refusal to enable automatic witnessing on
an unsupported backend until lifecycle locking and transaction boundaries are
designed and tested. A deployment using witnessing cannot cut over by silently
disabling it. PostgreSQL event storage alone also does not implement cross-process
live delivery; begin with one relay process, and design a durable notification
mechanism before claiming multi-instance operation.

## SQLite-copy migration and test plan

### 1. Snapshot and inventory

Use SQLite's online backup API or a controlled stopped-writer backup, including
WAL-consistent state. Do not copy only a live main `.sqlite3` file. Work solely on
the resulting copy; retain an immutable baseline copy plus a disposable replay
copy. Never run `EventStore` startup migrations against the original to inspect it.

Record source schema/version, snapshot time, row counts, source file hashes,
event/signature/profile counts, largest keys/tags, deleted/visible IDs, witness
job states and a per-event raw-byte checksum. Back up administrative state and
key files separately under restricted access; never include secrets in reports.
Run SQLite integrity checks on the copy. Access to a target-machine database
and authorization to copy it are later operational prerequisites, not assumed.

### 2. Dry-run import, no serving

Build an import manifest with phases, counts and a resume cursor into an isolated
PostgreSQL database. Verify IDs and signatures through Stroma, using provisioned
native backends for PQ, without using current wall-clock admission rules to
rewrite historical evidence. Unsupported or invalid rows block parity acceptance
and receive explicit diagnostics. Preserve them in the immutable source snapshot.

Import original event bytes, derive dictionaries and postings, then rebuild
profile-qualified deletion targets from the signed kind-5 events. Do not trust
legacy raw-key tombstones as proof of matching authors. Compare the rebuilt and
original deletion tables and classify every change. Preserve hidden events,
not just results returned by the public query API. Treat service/witness-state
transfer as a separate mandatory phase for a witness deployment.

Restart the importer at each phase; rerunning it must not duplicate authors,
postings or jobs, overwrite receipt bytes, or republish events. Compact IDs may
differ between independently imported databases; compare full identities and
event results, not numeric IDs. Keep strict single-writer cutover for the first
release rather than an unproven production dual-write mechanism.

### 3. Differential and conformance suites

Extend `tests/test_storage_contract.py` with isolated SQLite-copy and PostgreSQL
factories. Its current fabricated signatures, `#p: recipient`, and author prefix
are useful legacy fixtures, not NIP-PQ conformance vectors. Add verified event
fixtures and a shared profile-aware SQLite reference mode before comparing the
new semantics. The independent expected-results oracle is the reviewed draft
plus explicit fixtures, not PostgreSQL agreeing with its own parser.

| Suite | Required cases and assertions |
| --- | --- |
| Raw preservation | Every original signed field, tag order, signature and raw checksum survives export/import/reopen; no tag rewriting or re-signing. |
| Author identity | All supported profiles; tagged/inferred ML-DSA-44 share an ID; equal synthetic bytes across Schnorr/SLH-DSA and distinct SLH profiles do not. Use synthetic tuple tests without claiming a valid cross-profile signature. |
| Author queries | Qualified full keys, bare Schnorr, optional ML-DSA-44 alias, multiple authors, unknown keys, empty lists, wrong case/length/separators, old prefixes and declared compatibility deltas. |
| Tags | Qualified and aliased `#p`/`#a`, empty and colon-containing `d`, duplicate tags, repeated values, optional `e` author, unrelated literal tags, multi-kilobyte values, missing and malformed references. No malformed filter becomes unrestricted. |
| Query parity | Mixed OR filters, kinds, time edges, limits, ties, ID prefixes, deduplication, hidden targets and stored query versus live subscription matching. Compare ordered IDs and full returned events. |
| Replacement | Baseline all-versions behavior versus explicitly enabled projection; same tuple replaces, other profile does not; timestamp ties, missing/duplicate `d`, long discriminators, concurrent writers and no unintended resurrection. |
| Deletion | Same and different authors/profiles; target by ID, before/after target, duplicate deletes, forged signatures, self-reference, retained tombstones, hidden deletion events and separately gated address deletion. |
| Collisions | Forced author/value digest collisions, full equality on lookup, distinct IDs for distinct keys, same-key concurrency produces one ID, no digest-only replacement/deletion or cache hits. |
| Replay | Snapshot import, duplicate publish, reopen, chronological and shuffled replay into scratch stores; same membership under documented semantics. Preserve legacy last-arrival tombstone metadata separately from stable visibility. Never generate new observation timestamps or receipts. |
| Witness | Original v1--v5 receipt bytes and signed-subject digests; pending/issued/unavailable jobs; crash before/after commit, revocation races, no split event/job transaction, broadcast/reconnect recovery. |
| Failures | Interrupted import, rollback, timeout, connection loss after commit, deadlock retries, storage unavailable, cancellation and pool shutdown; no false publication certainty. |
| Scale | Copied production distribution plus synthetic ML-DSA-87 keys and long tags; query plans use compact indexes, record p50/p95/p99 latency, throughput, index size, memory, WAL and vacuum behavior. |
| Stock strfry | Unmodified isolated instance accepts/retrieves Schnorr fixtures and rejects valid unsupported PQ fixtures, including 32-byte SLH-DSA keys. No bypass, proxy rewrite or production publication. |

Classify mismatches as defects or approved semantic deltas. There must be zero
unexplained differences. For namespace changes, retain before/after query and
visibility reports; a raw-key equality bug is not grandfathered as conformance.
Set performance budgets from baseline measurements before acceptance, not from
invented throughput claims. Use `EXPLAIN (ANALYZE, BUFFERS)` only on the isolated
copy with representative bounded workloads, never as an uncontrolled live load.

### 4. Cutover gate and rollback rehearsal

No cutover until import reconciliation, failure injection, profile-aware SQL/live
parity, witness persistence (where used), and a restore rehearsal pass. Require
operator review of compatibility deltas and the final report. Configure the new
backend explicitly; do not silently switch existing installations on upgrade.

For the first cutover, stop admission and the witness worker, take a final
consistent snapshot, re-import/reconcile the frozen state, then switch a single
relay process and run bounded read/write checks with disposable records.
If writes have reached PostgreSQL, rollback requires preserving and transferring
those acknowledged events, tombstones and witness state with exact signed bytes
to a compatible SQLite target before reopening it. Repointing at the stale
pre-cutover snapshot would lose data. If a tested reverse path is unavailable,
remain stopped and reconcile; do not claim an automatic safe rollback.

## Delivery sequence

1. Approve this design and the local NIP snapshot; settle author-prefix policy.
2. Add shared reference parsing and conformance fixtures; keep old evidence intact.
3. Implement dictionary/schema migrations and adapter contracts in isolated tests.
4. Build the restartable snapshot importer and differential reports.
5. Port the corrected SQLite replacement contract, recording its delta from legacy snapshots rather than treating it as an import side effect.
6. Complete witness/administrative transaction design before witness deployment.
7. Rehearse cutover/rollback and obtain operator approval. No stock strfry changes.
