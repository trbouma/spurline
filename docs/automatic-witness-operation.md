# Operating Automatic Witnessing

Spurline can issue experimental kind 1418 observation receipts for independently
verified events of configured, operator-authorized kinds. The default subject
kinds remain 1415 and 1416. This is opt-in and supports both SQLite and PostgreSQL
event storage in a single relay process. See [PostgreSQL operation](postgresql-operation.md)
before changing an existing deployment.
Receipts are published to the local relay and its live subscribers. External
receipt fan-out and historical backfill are not implemented.

For the simplest setup, use [system clock witnessing](system-clock-witness-setup.md):
no monitor or health file, and no synchronization claim.

Three clock modes are available. `bounded` (the unchanged default) issues version 1
receipts with a numeric uncertainty bound. `operational` issues version 2 receipts
with explicit unspecified accuracy and requires an approved operational policy.
`system` issues version 3 receipts using local time alone under its own approved policy.
For ordinary timesyncd-backed timestamps, use the
[operational setup guide](operational-witness-setup.md), bundled host monitor,
and public policy. Existing deployments do not switch modes automatically.

## Enable the worker

First complete [commissioning and witness authorization](witness-operator-runbook.md).
Publish the signed evidence and make the exact approved policy bytes available
to relying parties. Authorization does not enable the worker on its own.

Configure:

```dotenv
SPURLINE_WITNESS_ENABLED=true
SPURLINE_WITNESS_CLOCK_FILE=/run/spurline-clock/health.json
SPURLINE_WITNESS_CLOCK_MODE=bounded
SPURLINE_WITNESS_QUEUE_LIMIT=1000
SPURLINE_WITNESS_MAX_DELAY_SECONDS=60
```

Restart Spurline. For containers, explicitly mount the clock monitor's directory
read-only at `/run/spurline-clock` using a Compose override. Mount the directory,
not an individual file: the monitor must replace the file atomically. The monitor
must measure the same host clock used by Spurline. Keep one application worker
per instance; multi-process live subscription delivery is not supported.

## Receipt algorithm and subject kinds

These settings are passed through Docker Compose and take effect after restart:

```dotenv
SPURLINE_WITNESS_ALGORITHM=SLH-DSA-SHA2-128s
SPURLINE_WITNESS_KINDS=1415,1416
```

`SPURLINE_WITNESS_ALGORITHM` accepts:

New `pq-keygen` keys default to SLH-DSA-SHA2-128s. The runtime `auto` setting
continues to follow the loaded key so existing deployments do not silently
change algorithms. Switching an existing witness requires a matching key and
operator-approved policy; configuration alone is not authorization.

| Value | Signing key |
| --- | --- |
| `auto` (default) | Use the loaded PQ witness key when configured; otherwise the classical service key. Preserves existing deployments. |
| `classical` or `schnorr` | BIP-340 with `SPURLINE_SERVICE_NSEC`; unset `SPURLINE_PQ_WITNESS_KEY_FILE`. |
| `ML-DSA-44`, `ML-DSA-65`, `ML-DSA-87` | Matching PQ witness key file and enabled native backend. |
| Exact SLH-DSA name, e.g. `SLH-DSA-SHA2-128f` | Matching PQ witness key file and enabled native backend. |

Family names such as `ML-DSA` are insufficient: select a parameter set. An
explicit algorithm that disagrees with the key file fails startup. There is no
fallback or key generation on startup. The loaded algorithm appears on the
homepage and in `/info` as `automatic_witness.signing_algorithm`; the configured
value is exposed separately. Subject verification and receipt signing are
independent: either a classical or PQ signer can witness either type of subject.
Classical subjects with classical signers retain receipt versions 1--3; PQ
signers retain version 4. A classical signer observing a PQ subject uses version
5 with explicit subject and receipt profiles. Existing receipts remain unchanged.
PQ subjects still require `SPURLINE_PQ_ENABLED=true` and a compatible liboqs
backend, even when the witness uses its classical service key. Such receipts
provide classical evidence of observation, not quantum-resistant witness evidence.
Authorization, policy, and clock safeguards continue to apply in every combination.
See [receipt wire formats](observation-receipt-v1.md#classical-receipts-for-pq-subjects-version-5).

For PQ signing, keep `SPURLINE_PQ_ENABLED=true`, a compatible liboqs build, and
`SPURLINE_PQ_WITNESS_KEY_FILE` pointing to the matching persistent key. Changing
the algorithm does not convert that key. Generate a new key and renew the signed
policy authorization to bind its algorithm and public key before expecting
receipts. To switch back to classical signing, remove PQ receipt markers from a
new policy and obtain operator approval; the old PQ-specific grant cannot be
silently reused for classical receipts. See [PQ operation](post-quantum-operation.md).

`SPURLINE_WITNESS_KINDS` is a nonempty comma-separated list of integers in
0..65535. Whitespace and duplicate entries are normalized. Kind **1418** is
always prohibited to prevent witness-receipt loops. There is no wildcard.
The scope is the intersection of the local list and the signed authorization;
expanding the environment setting never grants additional authority.

For example, to include kind 1417:

```dotenv
SPURLINE_WITNESS_KINDS=1415,1416,1417
```

Request a renewal with the desired scope, then follow the existing offline
operator-signing and import process:

```sh
docker compose exec -T spurline spurline service witness renew \
  --policy /data/witness-policy-pq.txt --until-revoked \
  --kind 1415 --kind 1416 --kind 1417 > witness-renewal-request.json
```

Both `request` and `renew` accept repeated `--kind`; when omitted they use the
configured list. Review the complete requested list before signing: renewal
does not implicitly union it with the old grant. Review policy prose as well;
it must describe the intended scope. See [witness lifecycle](witness-lifecycle.md).

The homepage and `/info` distinguish configured, authorized, and eligible kinds.
Eligibility is not a promise of issuance: clock, policy, subject signature type,
queue and other safeguards still apply. Scope and signing configuration are
checked again before issuing queued work. Removing a kind makes its pending
jobs unavailable. Already issued receipts are retained and are not rewritten.
Unselected or unauthorized events can still be stored as ordinary relay events.

This broadens experimental witness scope without changing existing serialized
receipts or grants. Older verifiers restricted to 1415/1416 will reject receipts
for new kinds and must be updated explicitly. Witnessing another kind proves
observation and signature validation, not application-specific validity, truth,
or permission to perform the action described by that event.

## Bounded clock monitor contract

Supply a trusted host time-monitor adapter which atomically writes this JSON:

```json
{"synchronized":true,"checked_at_ms":1793443200000,"uncertainty_ms":100}
```

The timestamp above is illustrative, not a usable health file. No bounded-accuracy
adapter is bundled; the bundled timesyncd adapter is operational-only and must
not be used to assert a numeric bound. Do not periodically write `synchronized: true` without
checking a real synchronization source and deriving a conservative uncertainty.
The adapter must declare a bound that covers the host clock throughout the
30-second freshness window, including holdover drift. Operators must ensure
these runtime limits conform to the signed policy; free-form policy prose is
not machine-enforced.

The worker requires an integer check timestamp no more than 30 seconds old and
not in the future, a Boolean true synchronization flag, and an integer uncertainty
between 0 and 1000 milliseconds. Missing, malformed, stale, or unhealthy input
prevents witnessing. A wall-clock/monotonic-clock divergence greater than 250 ms
latches a failure until restart; correct the clock before restarting. This
detects discontinuities during the process lifetime, not dishonest monitoring
or clock changes while the service is stopped. The file and monitor are trusted
operator infrastructure; restrict write access accordingly.

## Submission and recovery

Eligible signatures are checked even if ordinary relay signature checks are
disabled. The subject and original observation job commit in one transaction.
The signing worker rechecks current authorization, suspension, clock health,
permission-window boundaries and the issuance deadline. Administrative changes
serialize with the issuance transaction. Renewal does not silently rebind an old
job to a new grant. Expiry, revocation, suspension or lost clock health makes a
pending job unavailable rather than inventing a later observation time.

The signed receipt, job completion and local broadcast outbox commit together.
After a crash, pending jobs retain their original observation time and committed
receipts are reused byte-for-byte. Broadcast is best-effort, at-least-once;
clients may receive duplicates and must deduplicate by event ID. Disconnected
clients use normal `REQ` discovery. Queue saturation accepts ordinary events but
records unavailable witnessing; the queue limit bounds pending signing work,
not total database size. Apply deployment-level connection/message limits too.

The observation commits to both the subject ID and its exact signature. A
different valid signature for the same ID can therefore have a separate receipt.
Receipts never trigger receipts. No OpenETR semantic validation is asserted:
the claim is observation of an event with a valid ID and signature.

## Inspect results

An ordinary Nostr `OK` confirms event storage, **not receipt issuance**.
`/info` reports whether automatic witnessing is configured, separately from
authorization. `receipt_issuance_enabled` is a configuration flag, not clock
health or a guarantee of receipt delivery.

Use `spurline.receipts.signed_event_digest(subject)` to calculate the lookup key:

```text
GET /v1/witness-status/{signed_event_digest}
```

States are `disabled`, `not-observed`, `pending`, `issued`, or `unavailable`.
`issued` includes `receipt_event_id`. `not-observed` means no durable observation
job exists, including when authorization or clock health prevented acquisition;
it does not prove the subject was absent. Invalid digests return `invalid-digest`.
Terminal unavailable jobs are retained and retries do not replace their history.

Discover receipts independently using ordinary Nostr queries:

```json
["REQ","witnesses",{"kinds":[1418],"#e":["SUBJECT_EVENT_ID"]}]
```

Verify the receipt and exact subject binding, then separately evaluate the
commissioning chain, full authorization lifecycle, policy and recognized
operator. Finding a receipt does not make its timestamp trusted or satisfy
OpenETR's core ruleset automatically.

Back up event/witness storage (SQLite or PostgreSQL), the separate SQLite
administrative database, key files, and identity sentinel consistently. Stopping
the worker does not undo published receipts. Normal relay deletion semantics
have not changed; append-only evidence retention remains a separate policy.
