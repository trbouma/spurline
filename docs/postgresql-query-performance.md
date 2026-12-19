# PostgreSQL tag-query performance

## Investigation boundary

On 11 December 2026, operator samples showed about 92 million additional indexed
event-row fetches over 115 seconds, with no additional sequential scans on the
sampled event/author/value tables. Captured active queries combined kind/time
filters with an OR between tag and author-reference subqueries, followed by
timestamp ordering and LIMIT. These were relay reads, not statistics aggregation.
The captured queries had placeholders, not their parameter values or execution
plans. Production causation and expected temperature reduction cannot be inferred
from these samples alone.

The investigation used only a disposable local database. No deployed query was
cancelled, no production configuration was changed, and no Docker image was built.

## Query changes

Previously every tag filter emitted this shape, even when one side was empty:

```sql
e.id IN (SELECT event_id FROM sp_tags WHERE ...)
OR e.id IN (SELECT event_id FROM sp_p_refs WHERE ...)
```

PostgreSQL could scan ordered events and test subplans for each candidate rather
than start with the selective tag/reference index. Index usage alone therefore
did not imply low work. In the local rare-recipient case, the original ordered
scan removed 199,900 rows to return 20 matches from 200,000 stored events.

The new builder uses one candidate relation per tag filter:

- Literal-only filter: an IN subquery over `sp_tags`.
- Profile-qualified reference-only filter: an IN subquery over `sp_p_refs`.
- Mixed filter: one IN subquery containing a UNION of both candidate relations.
- No resolved candidate values: `false`, without scanning events.

This permits semi-join planning using existing indexes. It does not force every
query to start at a tag index: common values or narrow time ranges may benefit
from an event-first plan. No new indexes, schema migration or data rewrite is
required. Candidate sets stay inside PostgreSQL, not unbounded Python lists.

Tag fields still intersect; values within a field and separate filter objects
still form unions. Duplicate candidates cannot consume result slots. Kind/time,
author and ID restrictions, deletion checks, replacement visibility, final sort
order and limits remain unchanged. Author identity is still signature-profile
qualified, and full-value comparisons still protect dictionary digest collisions.

## Prepared plans

Recipient and tag selectivity varies sharply. Testing the first rewrite with
forced generic plans found regressions for rare/empty values: generic estimates
could choose repeated event-first probes. The final implementation passes
`prepare=False` to Psycopg for tagged event reads. Under the normal PostgreSQL
`plan_cache_mode=auto`, these unnamed reads are planned with current parameter
values instead of eventually switching to a reusable generic plan.

This does not interpolate values into SQL: binding remains parameterized. The
tradeoff is repeated planning work. Untagged event reads and dictionary lookups
retain the existing preparation behavior. There is no global PostgreSQL tuning
change; an operator-forced generic-plan policy is outside the tested default.

## Reproduce locally

Use a disposable local PostgreSQL instance with schema-creation permission:

```sh
SPURLINE_TEST_POSTGRES_URL=postgresql://127.0.0.1:55439/postgres \
  poetry run python scripts/benchmark_tag_queries.py \
  --baseline-ref 9d41dcd81e0bd75322e3abd6ff9fb6691e9c9049 \
  --events 200000 \
  --output /tmp/spurline-tag-plans
```

The output directory must not exist. The script refuses non-local database hosts,
creates an isolated schema and drops it afterwards. It loads the baseline query
builder from the specified trusted local Git commit, without modifying the
checkout. Do not use an untrusted revision: its Python code is executed.

Fixtures are synthetic storage rows, not a signature-verification benchmark.
They include old rare matches, common recipients, known and unknown empty
lookups, literal/mixed values, multiple tag fields, a narrow recent interval and
an untagged control. Separate shared conformance tests cover real storage
semantics, including hidden replacements/deletions and PQ identity namespaces.

Each implementation gets a warm-up, followed by three measured runs in
alternating order. JSON files preserve `EXPLAIN (ANALYZE, BUFFERS)` plans;
`summary.json` records median execution/planning times and ordered result digests.
The benchmark requires exact result digests to match. Buffer figures come from
the final plan, not a sum or median. Warm-ups do not guarantee all pages stay
resident; use buffer counts to distinguish cache and execution effects.

Both normal custom planning and a forced-generic baseline are measured. The
optimized tagged path remains parameter-aware in the latter comparison, matching
its new driver policy; untagged queries retain generic planning in both versions.

## Local evidence

On PostgreSQL 14.20, 200,000 synthetic events, with default work memory, the
custom-plan median execution times were:

| Query | Before | After |
| --- | ---: | ---: |
| Rare recipient | 34.500 ms | 0.241 ms |
| Known recipient with no matches | 28.080 ms | 0.013 ms |
| Literal tag | 35.099 ms | 0.108 ms |
| Mixed reference and literal | 41.704 ms | 0.231 ms |
| Two tag filters | 199.450 ms | 0.277 ms |
| Common recipient | 300.398 ms | 0.068 ms |
| No tag filter (control) | 0.023 ms | 0.023 ms |

The rare-recipient plan used 405 shared-buffer hits after the change versus
15,442 before. Its new plan scanned 100 reference candidates, fetched those
events by primary key, applied visibility checks and performed a top-N sort.
Planning cost in that case increased from 0.129 ms to 0.223 ms. Timings above
exclude network round trips, dictionary resolution and Python decoding.

These are local synthetic results, not a promise of production latency or CPU
reduction. The deployment uses PostgreSQL 17 with different data, hardware,
concurrency and cache behavior. Measure again after an operator-controlled deploy.

## Deployment verification

No `.env` change or database migration is needed. After the operator rebuilds and
deploys the relay, run Acorn record-lifecycle and PQ witness checks, then compare
CPU usage and `pg_stat_user_tables` counter deltas over similar traffic windows.
Do not reset counters merely to compare them. Check normal payments only after
reconciling any uncertain previous attempts. Keep signature, replacement and
deletion validation enabled; query efficiency must not weaken those rules.

## Repeated wallet records

For a single exact author and one addressable kind, PostgreSQL can spend most
of a tag lookup examining obsolete events. For a resolved `#d` value the
query now checks for a 32nd indexed match. At that threshold it also restricts
candidates to the author's current replacement IDs for the kind. This is a
query planning heuristic. It changes neither the schema nor the retention
policy. The independent tag check still includes secondary `d` tags, and the
usual protected-read scope, deletions, time filters and ordering apply.

On a disposable PostgreSQL instance with 10,000 versions across three
coordinates for one author and 5,000 distinct records for another, the median
of 15 protected lock reads fell from 8.94 ms to 0.68 ms. A distinct tag went
from 0.37 ms to 0.52 ms. The extra bounded probe has a cost on rare tags.
These measurements cover the database lookup only. They cannot establish
the source of latency in a deployed wallet or predict network response time.

## Protected author lookups

The PostgreSQL read scope previously searched the author dictionary by profile
and key alone. The dictionary indexes the profile-qualified digest. A protected
read could therefore scan the entire dictionary even when the event filter
already identified one author. A query with no candidate events can skip that
work, so an empty wallet is a poor benchmark for existing protected records.

The read scope now uses the same digest function as author insertion. It still
checks the full key and Schnorr profile against the authenticated identities
before applying the result limit. Anonymous reads exclude protected records.
No index build, migration or PostgreSQL configuration change is needed.

A read-only plan comparison on PostgreSQL 17 with a synthetic absent key and
about 1.18 million authors showed a parallel sequential scan taking 76.08 ms
and an index scan taking 0.33 ms. These are individual permission subqueries,
not relay round trips. Cache state and concurrent load affect these timings.

A separate local comparison used 1,177,430 synthetic author rows, 2,400
historical wallet records per wallet, authenticated Spurline, a disposable
Clear mint and Acorn revision `404cd08`. With 35 ms simulated per relay
operation and six withdrawals per version, median withdrawal time fell from
1,228 ms to 936 ms. Median lock reads fell from 74 to 38 ms. Clear proof
loading stayed near 76 ms. Proof and deletion reads need separate investigation
if they remain slow on an existing wallet.

After rollout, compare `acorn clear issue --timings` during planned withdrawals
and sample changes in `pg_stat_user_tables.seq_tup_read` for `sp_authors`
under comparable traffic. Keep token output private. Avoid attributing every
scan to protected queries because prefix searches can also scan this table.

### Clear proof deletion filters

Acorn can query kind 5 with up to 128 candidate event IDs in one
`#e` filter. PostgreSQL resolves multiple normalized values in a single
dictionary query, checking both the indexed digest and the exact bytes.
Author, kind, tag name and result ordering still apply. No migration is required.

On a disposable local database, a 128-ID miss fell from about 2.7 to
1.5 ms (median of 15 warm reads). Five IDs took about 0.4 ms either way.
To repeat, query one synthetic author with kind 5, limit 1024 and five
then 128 distinct proof IDs. Discard three warmups per case. Measure relay
transfer and wallet processing separately. The live Phase 9 Acorn test
used the previous relay deployment and does not measure this server change.
