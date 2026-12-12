# NIP-42 access control

## Status and purpose

Design proposal, 11 December 2026; status updated 12 December. A narrow
[protected-kind canary](protected-kinds-canary.md) now implements NIP-42 AUTH and
author-only reads for explicitly selected kinds 39991, 37375 and 37376. It is **off by default**. General membership,
approved-write/forwarding grants and observe mode below remain proposals.

The companion [protected-kinds design](author-restricted-private-kinds.md)
specifies an initial owner-only read policy for Acorn kind 37375, including broad
queries, live delivery, synchronization boundaries and private-network guidance.
Personal kinds remain unprotected unless explicitly configured; proof kinds are excluded.

Spurline is intended to preserve records for individuals, applications and
communities, not necessarily accept unlimited traffic from the entire network.
[NIP-42](https://github.com/nostr-protocol/nips/blob/master/42.md) supplies a
connection-authentication mechanism. It does not itself define membership,
permissions, rate limits, or proof of a person's identity.

Separate three decisions:

| Decision | Meaning |
| --- | --- |
| Authentication | Which keys proved control on this connection? |
| Authorization | Which operations and scopes may those keys use? |
| Resource admission | Does this request fit connection, principal and relay budgets? |

Allowing every authenticated key is not an anti-abuse policy: anyone can generate
keys. Approved-key access and bounded resource consumption are both necessary.
Authorization to submit an event also does not establish its truth or legal effect.

## Observations informing the design

The deployed relay's retained-record distribution reported 922,603 kind-1059
events (42.90%). [NIP-59 gift wraps](https://github.com/nostr-protocol/nips/blob/master/59.md)
use one-time outer signing keys; neither that count nor a large number of distinct
authors establishes spam or a corresponding number of people. A relay cannot
infer the encrypted application's purpose from kind 1059 alone. NIP-59 explicitly
discusses NIP-42 authentication for spam protection and recipient-aware access.

Recent CPU investigation also found expensive recipient/tag-filtered reads.
Write admission alone will not address abusive or accidental read load. Keep the
[query-planning improvements](postgresql-query-performance.md) and add admission
controls rather than replacing correctness checks with filtering shortcuts.

Several reported kinds fall in NIP-01's 20000-29999 ephemeral range. The separately
implemented [retention policy](event-retention.md) now gives those kinds a
ten-minute window and kind 1059 a thirty-day window, including historical cleanup.
Review application dependencies before deploying that policy; do not couple later
retention changes to authentication enforcement. AUTH kind 22242 has an explicit
no-storage/no-broadcast requirement for the proposed AUTH path regardless of
broader retention choices.

## Connection authentication

Implement the standard AUTH flow independently of access-policy enforcement:

1. Generate a cryptographically random, bounded challenge for each connection.
2. Accept an AUTH event of kind 22242, validate its ID and signature, relay URL,
   current challenge and timestamp within a documented configurable skew window.
3. Reply with an OK identifying the AUTH event, and add the verified principal
   to that connection's authenticated-key set only after successful validation.
4. Evaluate subsequent EVENT and REQ operations against policy and budgets.

Multiple successful AUTH messages may authenticate multiple keys on one
connection, as NIP-42 specifies. Bound AUTH attempts and authenticated-set size;
reject excess attempts rather than silently replacing previously accepted keys.
Authentication lasts for that connection, not across reconnects. Use a fresh
challenge after reconnect. Challenge rotation, if added, must define explicit
reauthentication behavior and cannot allow stale challenges to add principals.

Validate even if ordinary event signature checks are relaxed. Compare relay URLs
against an explicit configured public URL/alias set, with defined normalization;
do not derive authority from an untrusted Host or forwarded header. Never accept
a challenge issued to another connection or relay. Never persist, replay, witness
or broadcast kind-22242 AUTH proofs, including attempts sent through EVENT.

An invalid AUTH must not grant access or erase another principal's valid session.
Never log the proof body, private keys, encrypted event content, or challenges.
Reject malformed, oversized or duplicate/conflicting security-critical tags.

For protected operations without authentication, return `auth-required:` using
OK for publication or CLOSED for a subscription. After authentication, denied
scope uses `restricted:`. Send the challenge before expecting the client to
authenticate; when advertising NIP-11 `auth_required=true`, send it immediately
upon connection. A successful AUTH acknowledges authentication, not event storage.
Clients must explicitly retry the rejected operation; do not replay it silently.

## Approved-key policy

Start with an operator-managed local policy file loaded and validated at startup.
Provision public keys only; the relay never needs client private keys. Policy
changes initially require a deliberate relay recreation so all connections are
reauthenticated. Avoid a second, partially live authorization cache in the first
implementation. Future hot reload must recheck active subscriptions as well as
new requests and handle revocation explicitly.

Each grant should identify a principal, a label for private operator diagnostics,
read/write scopes, forwarding permissions, quotas, and optional validity bounds.
For classical principals, accept npub or hex input and normalize to a Schnorr
profile plus full key. Reject ambiguous or malformed identities. PQ AUTH is not
assumed interoperable with standard NIP-42: defer it until an explicit profile
and client tests exist. Future PQ grants must use `(signature profile, full key)`,
never key length alone. Classical AUTH may admit supported PQ-signed records when
an explicit forwarding grant allows it; these remain separate signatures.

An approved connection key is not necessarily the event author:

- **Self-publication grant:** permits a principal's own signed records in scope.
- **Forwarding grant:** permits an explicitly trusted application or sync peer to
  submit other authors' signed records within configured kinds/recipient scopes.
- **Read grant:** permits specified query scopes; it does not imply write access.

An operation must satisfy one complete grant; do not accidentally combine partial
permissions from unrelated authenticated keys to create broader access. Charge
the chosen principal plus connection/global budgets so multiple AUTH keys do not
bypass limits. Forwarding does not delegate ownership, deletion rights or witness
authority. Ordinary signatures and profile-qualified deletion rules still apply.

Gift wrapping is a concrete reason not to require `AUTH pubkey == EVENT pubkey`:
its outer signer is normally a one-time key. A granted wallet or service principal
may forward a gift wrap without becoming its author. Do not approve every outer
gift-wrap key, count it as a new member, or grant access merely because a `p` tag
names an approved recipient; anyone can construct such a tag.

For reads, begin with explicit public scopes and granted scopes. A broad REQ must
not bypass protected kinds. Enforce scope both on stored replay and live fan-out,
including filters that omit `kinds`, ID-only queries and mixed OR filters. Either
reject out-of-scope subscriptions clearly or apply a documented authorized
intersection in the database query; never silently expose protected results.
Recipient-only gift-wrap reads require proof of the recipient key or an explicit
recipient delegation, not blanket approval of any authenticated reader. Generic
approved-key access is not, by itself, a confidentiality policy.

## Modes and safe defaults

Proposed policy modes, to be finalized during implementation:

| Mode | Behavior |
| --- | --- |
| Off (default) | Existing publication/read access; no access-policy denial |
| Observe | Evaluate proposed decisions without denying existing operations |
| Approved writes | Require an approved publication grant; reads remain as explicitly configured |
| Approved reads and writes | Enforce both directions after compatibility tests |

Optional AUTH support can operate in off/observe modes, but introducing challenges
must itself pass compatibility tests for clients that ignore unfamiliar messages.
Observe mode cannot infer which principal an unauthenticated application would
use; classify that traffic as unknown, not proven unauthorized.

In enforcing modes, a missing, unreadable or invalid policy must fail startup
closed with a clear operator error, never silently revert to open access. An
empty allowlist must not become allow-all. Maintain an out-of-band administration
route and a reviewed known-good policy to avoid locking out legitimate services.
Do not put a universal bypass key in application code or expose it to browsers.

Keep HTTP discovery, minimal health and public operator/witness evidence available
unless separately configured otherwise. Authentication is for WebSocket access,
not a reason to hide evidence needed to assess receipts. Publish accurate NIP-11
capabilities only when implemented; display configured enforcement and policy
version on the dashboard without exposing the membership list.

## Resource budgets

Existing message-size/filter bounds, verification admission, PostgreSQL pool limits
and statement timeouts remain in place. Additional proposed budgets are:

| Budget | Scope and response |
| --- | --- |
| Connections and idle unauthenticated sessions | Per trusted client address and global ceiling; close excess sessions |
| AUTH attempts and signature work | Per connection/address plus shared crypto admission; bounded queue and timeout |
| Publications and bytes | Per approved principal, connection and global rate/burst budgets |
| REQ frequency and concurrent database reads | Per principal/connection and global admission before expensive work |
| Active subscriptions and filters | Bounded per connection and principal, including reconnect churn |
| Replay/output bytes and slow receivers | Bounded output queues, replay budget and send deadlines |
| Retained storage growth | Explicit principal/community admission quota; do not auto-prune existing evidence |

Measure before choosing numeric defaults. Roll out new restrictive budgets in
observe mode first; existing safety bounds are not disabled. Gate unauthenticated
protected requests before expensive verification/query work where possible, but
always cryptographically verify accepted events. Native verification work must
finish before its concurrency slot is released, even after disconnect.

Use bounded token buckets/counters with expiry and capacity limits, not unlimited
maps keyed by attacker-supplied pubkeys or IPs. A proxy's connection address may
represent many users: trust forwarded addresses only from explicitly trusted
proxies and account for community NATs. Per-IP limits alone are insufficient.
Use standard rate-limit/error responses, not misleading authorization failures;
never acknowledge storage before the existing atomic write completes.

## Acorn and OakGate rollout

Compatibility is a release gate, not an assumption. A targeted source search did
not establish an end-to-end NIP-42 flow for the current Acorn/Stroma/OakGate stack.
Authentication to OakGate's web UI is not relay AUTH, and library support alone
does not prove every pooled connection or background worker authenticates.

### Phase 1: inventory and observe

Inventory clients, connection pools, relays, signer custody and permitted kinds.
Include Acorn CLI, OakGate foreground requests and inbox workers, Safebox workers,
OpenETR/Etrix, PQ clients, sync peers and external payment ingress. Deploy protocol
handling with enforcement off, then observe proposed scopes and resource budgets.
Record aggregate allowed/denied/unknown counts, query duration, queue pressure and
AUTH errors. Keep audit identifiers access-controlled and retention-bounded.

### Phase 2: client support and isolated canary

Clients must authenticate each connection, acknowledge successful AUTH, reconnect
with a new challenge, and retry a denied REQ or the same signed EVENT only after
authentication succeeds. Bound retries; distinguish `restricted:` from a temporary
failure. Never trigger a new mint swap or Lightning payment to retry relay delivery.
Uncertain funded operations require the existing reconciliation path.

Test the following on a separate canary relay before enabling production rules:

| Workflow | Required evidence |
| --- | --- |
| Existing wallet load and record lifecycle | Read, write, list, replace and delete succeed with the selected principal |
| New wallet and recovery | A fresh/restored wallet can obtain its required access before its first protected publication |
| Incoming and outgoing payments | Lightning ingress, direct ecash, pending discovery/finalization and journal writes succeed without duplicate payment actions |
| OakGate inbox/background workers | Every pooled/reconnected connection authenticates; failures remain pending/retryable, not silently lost |
| Gift wraps and ephemeral signers | Approved forwarding works without whitelisting each outer key or broadening unrelated access |
| Public OpenETR and witness discovery | Public evidence remains discoverable under the intended read policy |
| PQ publication and receipts | AUTH policy and subject/witness signature profiles stay separate; remote tests pass |
| Adversarial and burst traffic | Rejected traffic stays bounded while approved ordinary work still progresses |

Fresh wallet onboarding cannot depend on first writing a membership record to the
same protected relay. Preprovision access or use a deliberate trusted onboarding
service with narrowly scoped forwarding. Define how users of direct CLI wallets
obtain approval. Preserve external payment delivery routes: unauthenticated
external senders may need a separately budgeted ingress service, not an implicit
recipient-tag bypass. Do not enable approved writes until these routes are proven.

### Phase 3: approved writes, then protected reads

Stage the policy and client releases first. Validate the canary matrix, preserve
pending transactions and keep a rollback configuration. Enable approved writes
only after all intended publishers can authenticate. Use explicit kinds and
forwarding grants rather than silently assuming one service key covers all users.
Observe payment delivery and record retrieval before changing read access.

Enable approved reads only after recipient delegation, anonymous discovery and
public evidence access have been tested separately. Do not combine new AUTH
enforcement with unrelated retention, schema or key migrations in one deployment.

### Phase 4: revocation and operations

Removing a principal or rotating its key must terminate/reassess its active
subscriptions and invalidate admission on new operations. With startup-only
policy loading, a relay recreation closes all connections and applies the new
policy. Keep a short, deliberate overlap for routine key rotation; compromised
keys require immediate removal instead. Reconcile uncertain deliveries before
resuming funded operations after any disruption.

Rollback restores the reviewed previous policy/mode and client configuration,
not the database. Disabling enforcement reopens access and is an explicit security
tradeoff; it must not happen automatically after AUTH or policy errors. Already
stored records remain unchanged, and historical public exposure is not undone.

## Witness authority remains separate

Client access policy is not operator commissioning or witness authorization.
An authenticated/approved client cannot change authorized witness algorithms,
kinds, signing keys or time policy. Internally issued receipts still require
their existing operator grant and validation safeguards; avoid an AUTH loop for
internal receipt persistence, without exempting client-submitted kind-1418 events
from ordinary access policy. An access grant is not a witness grant.

## Implementation acceptance tests

- Off mode preserves existing Acorn/OakGate behavior and existing safety limits.
- Valid AUTH succeeds; invalid signatures, stale times, wrong relay/challenge,
  cross-connection replay and malformed tags fail without granting access.
- Multiple keys, reconnects, revocation and bounded AUTH attempts behave correctly.
- AUTH events never enter event storage, replay, fan-out, statistics or witnessing.
- Unapproved authenticated principals receive restricted responses; unknown
  unauthenticated clients receive the appropriate auth-required flow.
- No EVENT/REQ is silently retried by the relay; client retries do not repeat
  financial actions and retain signed-event identity where delivery is retried.
- Replay and live delivery enforce the same read scopes across all filter forms.
- Forwarding allows the intended gift wraps/PQ records without changing authorship.
- Policy parse failures cannot downgrade enforcing mode; quotas cannot be evaded
  through multiple keys, connections or spoofed forwarding headers.
- SQLite and PostgreSQL preserve existing conformance, atomic writes and witness
  behavior. New audit data, if retained, does not rewrite signed event bodies.

No production switch should occur until the client matrix and these tests pass.
