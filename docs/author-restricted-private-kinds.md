# Protected kinds: author-only reads

## Status and purpose

Updated 12 December 2026. **Canary-only implementation; off by default.**
Kind 39991 is the only permitted protected kind in this release. See the
[canary runbook](protected-kinds-canary.md) for configuration and tests. The broader
policy below remains the design target; it does not imply that existing deployments
have enabled protection. This specializes the
[NIP-42 access-control design](nip42-access-control.md), rather than replacing it.

The eventual application is Acorn's encrypted private records in kind **37375**.
That kind is explicitly disallowed in the current configuration: wallet flows
remain unchanged. The synthetic kind-39991 canary exercises addressable replacement
semantics first. Neither number establishes a universal Nostr confidentiality rule.

**Encryption protects contents; read authorization limits access to ciphertext.**
The relay never receives the user's nsec, derives their encryption keys or
decrypts records to enforce this policy.

## Terminology and responsibilities

**Protected kinds** is the umbrella term for event kinds subject to configured
access restrictions on a particular relay. It describes access policy, not an
encryption format, and does not imply that every event of that kind is encrypted.

- **Author-only reads** is the initial policy: a connection must authenticate as
  the event's author before that event may be retrieved.
- **Public kinds** are available under the relay's ordinary public-read policy;
  being outside the protected set does not override other admission restrictions.
- **Recipient-only reads** and delegated access are possible future policies,
  not implemented capabilities or implicit permissions in this proposal.

Protection is relay-local, not a property permanently attached to a kind number.
Kind 37375 can be protected on one relay and publicly retrievable as ciphertext
on another. The author-only rule covers stored replay and live delivery alike.

Spurline owns enforcement and truthful policy advertisement. Acorn owns deciding
whether a destination is trusted for authentication, choosing the wallet signer,
and handling denied or incomplete access. Stroma provides the NIP-42 transport.
See the [Acorn client guidance](https://trbouma.github.io/safebox-acorn/relay-authentication/)
for implemented configuration and proposed discovery behavior.

## Protocol versus policy

[NIP-42](https://github.com/nostr-protocol/nips/blob/master/42.md) already describes
authentication for restricted reads, including kind-specific private-message
access. Its connection-bound challenge and signed kind-22242 proof establish key
control. Its `auth-required:` and `restricted:` responses support access denial.

The new Spurline feature would be an authorization policy using this mechanism,
not a new event format or a new Nostr protocol. NIP-42 does not mandate author-only
reads for kind 37375 or standardize a list of author-restricted kinds. A shared
policy-discovery convention could be proposed later; any initial Spurline metadata
must be explicitly namespaced and documented as an extension, not a standard field.

## Relay-information advertisement

Use the NIP-11 relay information document for discovery, with a versioned
Spurline extension. The following shows the enabled canary response; it is not
a standard NIP-11 field or configuration syntax:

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

The machine value `author` means the author-only read rule above. Generate this
advertisement from the same validated configuration used by every enforcement
path; do not maintain a separate hand-edited claim. Off and observe modes must
not advertise protection as enforced. Do not publish approved-user lists, private
record inventories or grants identifying particular wallet owners.

Keep standard NIP-11 fields truthful: `auth_required=true` means authentication
is required before other actions, not merely that one kind is protected. A relay
with public access and selected protected kinds may advertise false while still
requiring AUTH for those kinds. Supporting NIP-42 alone says nothing about the
per-kind read policy. The experimental extension supplies that finer description.

Advertisement is a relay claim, not proof of correct enforcement, commissioning
or a trust grant. Missing or unrecognized metadata does not prove public access.
NIP-42 challenge/denial responses remain authoritative for the current operation.
Future clients need bounded policy retrieval/caching and safe refresh on policy
changes; failures must not silently downgrade an explicitly required private read.

Discovery must not broaden the client's approved authentication destinations.
Acorn's configured home relay can be an explicit trust decision, but a URL learned
from a QR code or another user's event is not automatically trusted to learn the
wallet's identity. The current Acorn implementation uses an explicit URL list;
automatic NIP-11 protected-kinds discovery remains future work.

The canary sends an immediate challenge on every connection, advertised by
`challenge_on_connect`, while continuing to serve public kinds without AUTH.
This supports Stroma's required-auth mode without a handshake deadlock. Acorn's
automatic metadata discovery remains future work.

## Initial rule

Let `protected_kinds` be the operator's configured set, and `authenticated_keys`
the keys successfully authenticated on the requesting connection. Subject to
ordinary read grants, admission limits and retention:

```text
visible(event, connection) =
    ordinary_read_policy_allows(event, connection)
    AND (
        event.kind NOT IN protected_kinds
        OR event.author IN connection.authenticated_keys
    )
```

Use exact full-key equality, not prefixes, handles, NIP-05 names, request filter
values or recipient tags. Authentication and event-author identities must use the
same recognized signature profile. The first release targets classical NIP-42
and classical kind-37375 events; do not infer PQ identity equivalence.

| Situation | Result for protected records |
| --- | --- |
| No authenticated key | No protected events returned |
| A authenticated, requesting A's records | Allowed if ordinary read policy also permits |
| A authenticated, requesting B's records | B's records withheld |
| A and B independently authenticated on one connection | Each key's records may be visible within its applicable grants |
| Approved service key authenticated without A | No access to A's protected records |
| Client names A in an `authors` filter or `p` tag | No proof of A's key control; no added access |

Each returned event must satisfy a complete ordinary grant and the author check;
do not combine partial grants from different principals. A membership allowlist
is optional deployment policy, distinct from this rule: anyone may generate a
key, but that key cannot retrieve another author's protected records.

No delegated reader or universal application bypass is included initially.
Authenticating as an author proves key control, not the human's identity or
real-world ownership. A custodial app holding the key can act as that author.

## Query and subscription behavior

Use a documented **authorized intersection** of every filter with the visibility
predicate. Apply it to each OR branch and before database ordering, limits and
pagination. Do not fetch a limited unrestricted page and then filter it in Python:
that can hide authorized results and create avoidable existence signals.

- For an unauthenticated REQ explicitly naming a protected kind, send an AUTH
  challenge and close the subscription with `auth-required:`. For a mixed explicit
  public/private request, close the whole subscription; clients may split it.
- Broad requests omitting `kinds`, ID-only requests and tag-only requests return
  only currently authorized results. They must never bypass the predicate.
- After authentication, a request for another author's protected records produces
  no such results, without revealing whether they exist. Generic scope denials
  may use `restricted:` but must not distinguish missing from hidden records.
- EOSE means completion of the authorized view, not proof of global absence or
  completeness. Do not disclose hidden counts or IDs in errors or cursors.
- Clients must retry rejected operations after successful AUTH. A broad
  subscription made before AUTH must be reissued to obtain newly authorized
  history; authentication does not silently replay historical records.

Capture the authorized principal set for each subscription. Additional successful
AUTH proofs do not silently widen existing subscriptions; a new REQ selects a
new view. Recheck applicable permission at delivery, including queued events.
Disconnect clears authentication and subscriptions. Reconnect uses a new challenge.

## Enforcement boundary

Use a shared authorization predicate for stored replay and live fan-out. Cover
replacement events and existing retained records, not merely new uploads. Keep
SQLite and PostgreSQL behavior equivalent. Test query plans with representative
data before deciding whether additional indexes are needed.

Inventory every other exposure route before calling enforcement complete:

- HTTP event lookups, exports, pagination and any future count/search APIs;
- synchronization, replication, mirroring and administrative download tools;
- logs, diagnostics, dashboards and aggregate statistics;
- automatic witness receipts and public evidence endpoints that might reveal
  private event IDs, authors, tags or digests.

Initially exclude private kinds from generic peer synchronization and public
automatic witnessing. Reject conflicting configuration instead of silently
leaking evidence or changing witness behavior. A peer's admission or forwarding
grant is not permission to read all private events. Public service evidence and
public witness kinds can remain discoverable if they do not expose protected
subjects. Backups and direct database access remain a separate operator boundary.

Do not change event validation, write admission, deletion authorization,
replacement semantics or retention as a side effect of read protection.
Gift-wrapped kind 1059 is not an appropriate author-only default: its author is
normally an ephemeral outer signer. Recipient-restricted access needs its own
policy and compatibility tests.

## Deployment and confidentiality guidance

For sensitive long-lived records, combine restricted reads with private-network
hosting, controlled ingress, protected backups and minimal replication. A VPN
does not help if a public reverse proxy still exposes the relay. Review Grove
separately: relay policy does not restrict its blob downloads or erase copies.

This reduces opportunities to harvest ciphertext; it is **not post-quantum
encryption**. Standard NIP-42 and NIP-44 depend on secp256k1. A future key-recovery
attack could compromise both authentication and confidentiality. A server
operator, compromised host or authorized client can still copy stored ciphertext.
Copies collected before enforcement or held elsewhere remain outside this policy.
Re-encrypting records later cannot revoke previously copied ciphertext.

Use this as defense in depth, alongside a separate migration plan for long-lived
confidentiality, not as a guarantee against harvest-now/decrypt-later attacks.

## Configuration and rollout

The canary uses `SPURLINE_PROTECTED_KINDS=39991` and `SPURLINE_PUBLIC_URL`.
Its empty default is off; it has no observe mode or arbitrary-kind configuration.
The following broader configuration concepts remain future work:

- An explicit set of protected kinds; 37375 is the first canary candidate.
- Off, observe and enforce behavior consistent with the broader access design.
- Explicit public relay URL/aliases for AUTH validation and bounded AUTH attempts.
- Ordinary principal grants and resource budgets, independently configurable.

Upgrades remain off by default. Observe mode is **not confidentiality protection**;
it does not withhold events. In enforce mode, invalid or missing policy must fail
startup closed. Initial policy changes require restart, closing old subscriptions
and requiring fresh authentication. No hot-reload promise is made.

Before enabling, confirm Acorn, Stroma pools, OakGate, Safebox Web and background
workers authenticate each relevant connection, retry safely, and distinguish
authorization failure from an empty wallet. New and recovered wallets need an
onboarding path if membership approval is also required. Reconnect retries must
not create a new mint swap or repeat a payment.

Owner-only access does not implement record sharing or key migration. Sharing
must use an explicit Acorn flow; migrating records requires authorized retrieval
under the old key and new encrypted records under the destination key. Possession
of a blob decryption key alone does not authorize relay retrieval.

Test on an isolated relay first. Rolling enforcement back to off exposes
ciphertext again; require an explicit operator decision, not an automatic
availability fallback. No production deployment change is authorized by this note.

## Acceptance criteria

1. Invalid, expired, replayed, wrong-relay and wrong-connection AUTH proofs grant
   no access; AUTH proofs are never stored, broadcast or witnessed.
2. A reads A's 37375 records; anonymous clients and B cannot, using authors,
   prefixes, IDs, tags, omitted fields, multiple OR filters or mixed kinds.
3. Broad public queries still work; private history, live delivery and queued
   events all enforce the same boundary, including replacement records.
4. Pagination/limits operate on authorized results; hidden records produce no
   counts, identifiers or distinguishable existence errors.
5. Multiple keys, reconnect, restart, policy tightening and bounded retries behave
   as documented, without subscription privilege widening or silent data loss.
6. Alternate retrieval, sync and witness paths cannot expose protected subjects.
7. Acorn record create/read/edit/delete, backup/recovery, sharing and wallet/payment
   workers pass integration tests without interpreting access denial as no records.
8. Both storage backends pass the same negative tests, and broad-query load stays
   within resource budgets. Off-mode behavior remains backward-compatible.

Implementation should proceed only after reviewing these semantics with the
client authentication work in the [production roadmap](production-readiness.md).
