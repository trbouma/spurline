# Protected kinds canary

## Scope

This release implements NIP-42 and author-only reads for **kind 39991 only**.
It is an addressable event kind: replacement uses author, kind and the first
`d` tag, like Acorn's record format. It is a local experimental choice, not a
registered Nostr allocation. A source search found no use in the relevant local
wallet/application repositories; no production database inventory was performed.

Use synthetic data and disposable keys on a separate instance/data directory
first. Check any target relay for prior use of 39991 before opting in. Existing
39991 events become restricted when enabled; this cannot revoke earlier copies.

**Kind 37375 and all existing wallet kinds remain unchanged.** Configuration
rejects any protected set except empty or 39991. This is not the final general
policy engine: membership, delegated readers, recipient rules and write grants
are not implemented. Publication remains governed by existing signature rules.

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
- Anonymous REQs explicitly naming 39991 close with `auth-required:`. Broad,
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

Public aggregate statistics are suppressed while the canary is enabled, rather
than leaking protected counts. Internal statistics remain available to operators.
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
Do not configure Acorn's home-relay AUTH requirement on production yet solely
because this feature exists. Kind-37375 enforcement remains a separate release
gate requiring disposable wallet, worker and payment-recovery testing.

To disable, clear `SPURLINE_PROTECTED_KINDS` and restart. This makes retained
canary ciphertext public again; it is an explicit policy change, not an automatic
fallback on error. Bad configuration fails startup rather than opening access.
