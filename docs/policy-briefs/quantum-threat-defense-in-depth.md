---
title: Reducing Quantum-Era Exposure Through Defense in Depth
description: How Spurline, Safebox Acorn and OakGate reduce ciphertext exposure without claiming that access control is post-quantum encryption.
---

# Reducing quantum-era exposure through defense in depth

**Policy brief · 12 December 2026**  
**Audience:** relay operators, application owners, security reviewers and
organizations responsible for long-lived personal records.

## Executive position

**Encrypting a record is not a reason to make its ciphertext available to
everyone.** On a public relay, anyone can collect a publicly readable encrypted
event today and attempt to decrypt it later. Spurline's role as a specialized
relay is to remove that anonymous collection path for selected kinds without
making the entire relay private. Public events remain readable; for a protected
event, knowing its ID is not enough to retrieve it from Spurline. The reader
must authenticate as its author.

Spurline now implements opt-in, authenticated author-only reads for personal
record kinds **37375 and 37376**, alongside the synthetic **39991** canary.
Safebox Acorn performs the owner's cryptographic operations and authenticates to
its configured home relay when challenged. OakGate delegates those operations
to Acorn while maintaining its browser-session and encrypted-custody boundaries.

Together, these controls reduce opportunities for unauthorized collection today.
They are **defense in depth during a cryptographic transition**, not a claim of
end-to-end quantum safety. Default protection remains off; deploying the code
does not automatically restrict previously public records.

The policy recommendation is to reduce unnecessary ciphertext distribution now,
while pursuing a separate, reviewed migration of vulnerable encryption,
authentication and identity mechanisms. Neither task replaces the other.

## Why long-lived personal records need attention now

An adversary can collect encrypted information before having a practical way to
decrypt it. If the underlying cryptography later becomes vulnerable, retained
copies may become readable. NIST describes this as **harvest now, decrypt
later**; the confidentiality lifetime of the data matters even before a
cryptographically relevant quantum computer exists. This brief makes no
prediction about when such a computer will be available.
[NIST: What is post-quantum cryptography?](https://www.nist.gov/cybersecurity-and-privacy/what-post-quantum-cryptography)

Health records, identity documents and other durable personal information may
remain sensitive long after a session, application deployment or encryption
library has been replaced. A policy that permits unrestricted ciphertext
collection creates an exposure that later software upgrades cannot recall.

The relevant question is therefore not only “Can an outsider decrypt this
today?” It is also “Why should that outsider obtain a copy at all?”

## What has been implemented

| Layer | Implemented measure | Security contribution | Important boundary |
| --- | --- | --- | --- |
| Acorn record encryption | Private record payloads and human-readable labels are encrypted to the owner's key; lookup uses a private deterministic label tag | Keeps ordinary stored record contents opaque to the relay | Classical key compromise can expose retained ciphertext; this is not forward-secret storage |
| Acorn attachments | Separately generated content-encryption keys and encrypted blob bytes; decryption parameters retained in encrypted record metadata | A blob-store copy alone does not provide the attachment key | Recovering the enclosing metadata can reveal that key |
| Spurline protected kinds | Authenticated author-only reads for configured 37375/37376/39991 kinds | Limits ciphertext returned through the relay protocol | Opt-in and local to this relay; operators and backups remain outside this read boundary |
| Acorn relay transport | Automatic challenge-driven authentication to the configured home relay; explicit allowlist for other relays | Uses the appropriate wallet identity without sending it to arbitrary discovery destinations | Choosing a home relay authorizes identity disclosure there; AUTH still uses classical signatures |
| Policy discovery | Bounded read-only NIP-11 retrieval and versioned `spurline_access` interpretation; unknown remains unknown | Lets operators inspect advertised requirements without signing or publishing | Metadata is a claim, not an enforcement test |
| OakGate application boundary | Opaque browser session identifiers, encrypted durable custody and a central Acorn adapter | Separates web sign-in from wallet authority and concentrates user-key operations in Acorn | The running application can access usable custody material; this is not operator-blind custody |
| Optional PQ evidence | Stroma-backed PQ signature validation and authorized PQ witness receipts in Spurline | Provides a separate path for evaluating longer-lived evidence authenticity | Experimental event convention; does not encrypt Acorn records or replace classical AUTH |

The [protected-kinds runbook](../protected-kinds-canary.md) and
[post-quantum operations guide](../post-quantum-operation.md) are the operational
references. The controls in the table are not claims that every deployment has
enabled or independently audited them.

### Personal records and their indexes belong in the same review

Kind **37375** includes user records and some internal wallet records. Kind
**37376** includes the record catalog, balance display snapshots, transfer
checkpoints and trust configuration. A catalog can expose sensitive labels and
relationships even when document contents remain encrypted. Protecting only
the document kind would overlook a useful metadata source.

The current rollout deliberately leaves cash proof kind **7375** and Clear proof
kind **7380** unchanged. They are financially sensitive holdings, but are outside
this personal-data protection phase. Incoming kind **1059** gift wraps also need
a different policy: the intended recipient is not the outer event's author.
Author-only protection must not be applied indiscriminately to incoming messages.

### Enforcement is more than hiding a page

Spurline verifies a connection-bound NIP-42 proof, including its signature,
challenge, relay URL and timestamp. The read scope is applied inside SQLite and
PostgreSQL queries **before ordering and result limits**, and checked in live
delivery. Broad, exact-ID, author-prefix, tag and mixed-filter queries do not
provide a route around the author restriction. Subscriptions capture their
authorized identities; newly authenticated identities require a new request.
Authentication proofs are not stored or broadcast as ordinary events.

NIP-42 supplies the authentication exchange. Spurline's selected-kind author-only
policy and `spurline_access` information fields are relay conventions, not a
claim that Nostr universally assigns confidentiality to these kind numbers.
[NIP-42](https://github.com/nostr-protocol/nips/blob/master/42.md)

Public aggregate statistics are suppressed while protection is enabled, and
protected kinds cannot be configured as automatic witness subjects. These
choices avoid obvious secondary disclosure paths, but do not establish full
metadata anonymity. Public references, deletion requests, network observations
and records previously obtained elsewhere can still reveal information.

## The quantum boundary must remain explicit

### Restricted retrieval is not a replacement for quantum-resistant encryption

NIP-44's key agreement depends on secp256k1. Its current specification explicitly
excludes post-quantum security and forward secrecy from its guarantees.
Encrypting to one's own key does not remove that dependency.
[NIP-44 security properties](https://github.com/nostr-protocol/nips/blob/master/44.md)

Acorn's current record encryption and Spurline's NIP-42 owner authentication
both rely on the owner's classical key. **These layers are not cryptographically
independent against recovery of that key.** An adversary able to derive the
private key from its public key could both decrypt available record ciphertext
and impersonate the owner to a still-classical authentication service.

Consequently, protected reads primarily reduce collection opportunities while
the authentication assumption holds. They do not guarantee confidentiality
after a cryptographic break. Already harvested ciphertext, database theft and
authorized collection remain outside the protection offered by a read gate.

### Separate attachment keys help, but their wrapping matters

Acorn generates a separate symmetric key for a new encrypted attachment, rather
than placing plaintext attachment bytes on the blob server. This is useful
compartmentalization. However, the key and decryption parameters are carried in
the encrypted relay record. If that record is later decrypted, a retained copy
of the associated blob may also become readable.

The migration target must therefore include the **record envelope and the
attachment-key envelope**, not merely the blob cipher. Neither a content digest
nor distributing bytes across separate services provides quantum-safe key
protection by itself.

### PQ signatures solve a different problem

NIST's **ML-DSA** standard addresses digital signatures; **ML-KEM** addresses key
encapsulation for establishing shared secrets. These are different roles.
Adding an ML-DSA signature does not make an existing encrypted record resistant
to future decryption.
[FIPS 204](https://csrc.nist.gov/pubs/fips/204/final),
[FIPS 203](https://csrc.nist.gov/pubs/fips/203/final)

Spurline's optional Stroma-backed PQ event/receipt support is useful work on
evidence authenticity. It is not an implemented ML-KEM migration of Acorn's
personal-record format. Classical event handling remains the default, PQ AUTH
is not implemented, and commissioning/operator authorization retains classical
dependencies. A PQ witness signature does not retroactively upgrade the
subject's encryption or every link in its identity and authorization chain.
See [PQ records and receipts](../post-quantum-operation.md) for supported profiles
and the experimental interoperability boundary. No FIPS module certification
or complete quantum-safe system is claimed.

## Deployment measures that add a different boundary

For long-lived private records, operators should consider a private network,
restricted ingress, an authenticated gateway or other access policy independent
of the record's Nostr key. This can reduce exposure if the record-key boundary
fails. It is a deployment recommendation—not a new Spurline network-security
feature and not evidence that the current deployment has such isolation.

A VPN or TLS connection is not automatically quantum-resistant. Its handshake,
identity, key management and recording threat need their own assessment. Traffic
captured in transit, plaintext processed by OakGate, and backups of relay data
or custody material remain part of the risk inventory.

Protect operator credentials, custody keys, signing services, database exports,
backups and recovery material. Keep public evidence infrastructure and private
record storage distinct where their retention and disclosure objectives differ.
Do not treat the proposed [append-only evidence policy](../append-only-evidence-policy.md)
as an implemented private-record retention control; indefinite evidence retention
and personal-data minimization require different decisions.

## Operational policy and assurance

**Before activation:** inventory all readers, including background workers and
recovery tools; update their Acorn/Stroma dependencies; confirm home-relay
authentication; and preserve a rollback procedure. An enforcing relay affects
all authors' existing records in the selected kinds, not only new test records.

**During validation:** use synthetic disposable identities to test owner access,
other-key isolation, anonymous exact-ID queries, explicit anonymous rejection,
edits, catalog updates, deletion and fresh-context retrieval. Authentication
errors must not become “record absent,” trigger wallet recreation or conceal an
incomplete result. Test real application attachment and worker paths separately.

**After activation:** monitor failures, preserve versioned deployment and test
evidence, rehearse recovery, and review who can obtain stored ciphertext outside
the WebSocket interface. Turning protection off reopens access to retained
ciphertext; it is not a neutral availability toggle. Deletion requests do not
erase someone else's copies or all backups.

The implementation has automated query/live-delivery coverage for SQLite and
PostgreSQL. Acorn has local record/attachment tests and a remote disposable-record
CLI. The remote CLI tests records and catalogs, **not attachments or funded
wallet workflows**. The operator reported normal OakGate operation after enabling
personal-record protection on `spurline.safebox.dev`. That report is a useful
deployment observation, not an independent security audit, a saved complete
acceptance report or proof of quantum resistance.

## Migration priorities

1. **Reduce avoidable distribution now.** Enable tested protected-kind policies
   where appropriate; avoid casually replicating private ciphertext to public
   relays; keep recovery and authorized sharing usable.
2. **Inventory shared cryptographic dependencies.** Include record encryption,
   attachment keys, AUTH, service/operator identities, custody, sessions,
   transport and backup/recovery—not just event signatures.
3. **Design a versioned PQ or reviewed hybrid record envelope.** Specify key
   generation, authentication of replacement keys, recipient discovery,
   downgrade resistance and recovery before deployment. This remains future
   work; it must not be inferred from optional PQ signature support.
4. **Migrate data and authority together.** Re-encryption, new key identities,
   sharing and recovery must preserve authorized access. A later migration cannot
   restore secrecy to old copies already held by an adversary.
5. **Collect independent assurance.** Review implementation and deployment,
   exercise adversarial queries and restore workflows, and publish narrow,
   reproducible claims instead of a blanket “quantum-safe” label.

## Why this matters for a relay

Spurline's differentiator is the combination of local deployment control,
query-level protected reads, discoverable policy and compatible owner-authenticated
clients. The relay does not need plaintext or the owner's private key to limit
who receives encrypted records.

This is not a claim that relay authentication is unique to Spurline. It is a
concrete, tested policy integration for this ecosystem: the relay controls
retrieval, Acorn controls cryptographic operations, and OakGate supplies the
human workflow without becoming the source of protocol authority.

**Reduce exposure now; preserve accurate security claims; migrate the vulnerable
cryptography deliberately.** That is the defense-in-depth position.

## Implementation references

This brief describes the reviewed source baseline, not an automatic upgrade of
any deployment:

- [Spurline `f8e4fa4`](https://github.com/trbouma/spurline/commit/f8e4fa4):
  opt-in personal kinds, scope enforcement and tests;
  [operator runbook](../protected-kinds-canary.md).
- [Acorn `a1a0d7a`](https://github.com/trbouma/safebox-acorn/commit/a1a0d7a):
  remote personal-record test and preceding home-auth/discovery changes;
  [record encryption specification](https://github.com/trbouma/safebox-acorn/blob/a1a0d7a/docs/RECORD-ENCRYPTION-SPEC.md).
- [OakGate `8b47176`](https://github.com/trbouma/oakgate/commit/8b47176):
  reviewed application/dependency baseline;
  [session and custody design](https://github.com/trbouma/oakgate/blob/8b47176/docs/044-session-authentication-and-wallet-custody.md).
