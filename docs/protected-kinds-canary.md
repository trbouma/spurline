# Protected kinds canary

For the policy rationale and quantum-threat limitations, see
[Reducing quantum-era exposure through defense in depth](policy-briefs/quantum-threat-defense-in-depth.md).
Protected reads reduce ciphertext exposure; they do not upgrade NIP-44 encryption
or classical NIP-42 authentication to post-quantum security.

## Scope

This release implements NIP-42 and opt-in author-only reads for **39991, 37375
and 37376**. The synthetic canary is **39991**.
It is an addressable event kind: replacement uses author, kind and the first
`d` tag, like Acorn's record format. It is a local experimental choice, not a
registered Nostr allocation. A source search found no use in the relevant local
wallet/application repositories; no production database inventory was performed.

Use synthetic data and disposable keys on a separate instance/data directory
first. Check any target relay for prior use of 39991 before opting in. Existing
39991 events become restricted when enabled; this cannot revoke earlier copies.

**Defaults remain unchanged: no kinds are protected unless configured.** Only
subsets of 39991/37375/37376 are allowed; proof kinds 7375/7380 are rejected.
This is not the final general
policy engine: membership, delegated readers, recipient rules and write grants
are not implemented. Publication remains governed by existing signature rules.

## Why the canary is 39991, not 30078

[NIP-78](https://github.com/nostr-protocol/nips/blob/master/78.md) defines
`30078` for addressable application data and `78` for multiple ordinary
events. It recommends NIP-42 authentication before accepting or serving either
kind and limiting reads to the authenticated author.

[Acorn private records](https://trbouma.github.io/safebox-acorn/relay-authentication/)
use the same addressable pattern with dedicated kinds: `37375` for encrypted
records and `37376` for the encrypted catalog and state. Spurline can restrict
reads of these kinds independently. It does not require AUTH for publication,
and neither `78` nor `30078` is accepted in `SPURLINE_PROTECTED_KINDS`.

The setting applies to a whole kind, not just a test account or a particular
`d` tag. Using `30078` as a protection canary would change access for unrelated
applications. Keep `39991` for the synthetic test. A pass validates that kind
only. Check the advertised policy and test actual Acorn readers separately
before restricting production records.

## Configure a separate instance

```sh
SPURLINE_DATABASE=/tmp/spurline-canary.sqlite3 \
SPURLINE_PUBLIC_URL=ws://127.0.0.1:8781/ \
SPURLINE_PROTECTED_KINDS=39991 \
poetry run spurline --host 127.0.0.1 --port 8781
```

Use an unused database path. If your environment supplies `SPURLINE_DATABASE_URL`,
unset it for this SQLite example; it otherwise selects PostgreSQL. Keep witnessing
off for the isolated first test. Container deployments pass the same protected-kinds
setting through `compose.yaml`; do not reuse the production volume for a canary.
No schema migration is needed for access control.

```sh
curl -H 'Accept: application/nostr+json' http://127.0.0.1:8781/
```

Expected extension:

```json
{
  "spurline_access": {
    "version": 1,
    "enforcement": "enforced",
    "challenge_on_connect": true,
    "protected_kinds": [
      {"kind": 39991, "read": "author", "authentication": "nip42"}
    ]
  }
}
```

NIP-42 appears in `supported_nips`. Global `limitation.auth_required` remains
false: public operations are still allowed. Every new connection receives an
AUTH challenge immediately so approved clients can authenticate before their
first query. With protection off there is no unsolicited challenge, and the
extension reports off with an empty protected list.

Use an explicit public ws/wss URL. AUTH compares it after normalizing host case,
default port and root trailing slash; different paths or schemes do not match.
It never derives authority from request Host/forwarded headers. URL aliases are
not yet supported. Configuration changes require restarting the relay.

## Enforced behavior

- AUTH proofs use kind 22242, must have a valid classical signature, a timestamp
  within five minutes, and exactly one matching relay and challenge tag.
- Authentication is connection-scoped. At most four keys and eight AUTH attempts
  are allowed per connection. Invalid attempts never clear a previously valid key.
  Verification uses the existing bounded global admission mechanism.
- AUTH proofs are never stored, broadcast or accepted through EVENT. Reconnects
  receive a new challenge; old proofs cannot authenticate the new connection.
- Anonymous REQs explicitly naming a protected kind close with `auth-required:`. Broad,
  ID-only, tag-only and mixed-OR queries use an authorized intersection: they
  cannot reveal another author's canary events.
- Database visibility is enforced before ordering and limits on SQLite and
  PostgreSQL, and checked again on delivery. Filters cannot supply read scope.
- Subscriptions capture their authenticated-key set at creation. Authenticate,
  then reissue REQ to widen the authorized view. Live events obey the same rule.
- Replacement and author-signed deletion retain existing semantics. Authentication
  does not make someone else the author or grant deletion rights.

The relay does not decrypt records. Authorized clients may copy what they read;
operators retain database/filesystem access. Public events, including a user's
own public deletion requests or deliberate references, can reveal identifiers
and activity. This is restricted event retrieval, not full metadata anonymity.

With a single protected kind, public statistics exclude its events entirely.
With multiple configured protected kinds, their counts appear only as one
combined group included in the overall total. The saved snapshot is unchanged.
Configuring the canary as an automatic witness subject is rejected, avoiding new
public receipts for it. Previously public receipts/copies are not retroactively
hidden. General relay synchronization is still a design, not a runtime path;
operator exports/backups must remain private and future sync must enforce policy.

## Validation before wallet enforcement

```sh
poetry run pytest tests/test_protected_kinds.py -q
```

The tests create their own disposable relay/databases and generated keys. They
check owner and non-owner reads, public kind 37375 compatibility, replacement,
deletion, broad/ID/prefix/tag queries, live subscriptions, connection snapshots,
bad signatures, wrong challenge/relay/time, replay and AUTH non-persistence.
The visibility-before-limit contract runs on both storage backends when
`SPURLINE_TEST_POSTGRES_URL` points to a disposable PostgreSQL database.

These are local implementation tests, not a remote deployment certification.
Next exercise the updated Stroma client against the isolated instance, then
verify ordinary OakGate flows with the canary enabled and wallet policy unchanged.
Personal-record enforcement requires the additional rollout checks below.

To disable, clear `SPURLINE_PROTECTED_KINDS` and restart. This makes retained
canary ciphertext public again; it is an explicit policy change, not an automatic
fallback on error. Bad configuration fails startup rather than opening access.

## Opt-in personal records on a deployed relay

Upgrade every Acorn/OakGate reader and worker first. Current Acorn can respond
automatically to its configured home relay's AUTH challenge; other relays still
require explicit authorization. Kind 37375 also includes internal wallet state,
and 37376 includes transfer cursors. This policy affects **all existing authors**,
not just a test wallet. Expect active WebSockets to reconnect during recreation.

After taking a normal operational backup, explicitly set the deployment `.env`:

```dotenv
SPURLINE_PUBLIC_URL=wss://spurline.safebox.dev
SPURLINE_PROTECTED_KINDS=39991,37375,37376
SPURLINE_VERIFY_SIGNATURES=true
```

Use your own public URL. Keep these kinds out of `SPURLINE_WITNESS_KINDS`.
Rebuild/recreate using your normal Compose overrides:

```sh
docker compose up -d --build --force-recreate spurline
```

No schema migration is required. Check the NIP-11 `spurline_access` response
and run from the updated Acorn development checkout:

```sh
poetry run acorn relay-policy --relay wss://spurline.safebox.dev
poetry run acorn test-personal-records --relay wss://spurline.safebox.dev
```

The remote test requires both personal kinds advertised as enforced, preflights
AUTH and anonymous rejection before writing, and uses disposable owner keys.
It covers create/list/read/edit, a fresh owner context, catalog rebuild, reader
isolation, expected anonymous rejection, deletion and verified cleanup. Only
synthetic 37375/37376 events and kind-5 deletion requests are published; no mint,
proof or attachment operations occur. Failed cleanup may leave synthetic data;
temporary keys are not retained. This is not a full deployment certification.

Then check OakGate record and attachment flows and background readers. Metadata
advertisement is not proof of enforcement; an unknown or failed test is not a pass.
For rollback to canary-only, set `SPURLINE_PROTECTED_KINDS=39991` and recreate
the relay. That explicitly makes retained 37375/37376 ciphertext public again;
it does not delete records or undo copies. 7375/7380 access remains unchanged
throughout. Public statistics never list an individual protected kind's count.
