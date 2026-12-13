---
title: Post Quantum Records and Receipts
description: Enable experimental ML-DSA and SLH-DSA records and operator-authorized PQ witness receipts.
---

# Post Quantum Records and Receipts

For the distinction between PQ signatures, restricted ciphertext retrieval and
the remaining encryption/authentication migration, see the
[quantum-threat defense-in-depth policy brief](policy-briefs/quantum-threat-defense-in-depth.md).

For a plain-language account of the deployed test, the three key roles, and
the authorization process, see the [December 2026 remote PQ witness milestones](pq-witness-milestone.md),
including the December 13 switch to SLH-DSA-SHA2-128s with until-revoked authorization.

Spurline can optionally accept ML-DSA-44/65/87 and SLH-DSA signed records and issue PQ
observation receipts. Both use the Stroma backend and wire convention already
used by PQRelay. Classical operation remains the default; no PQ library is loaded
unless explicitly enabled. PQ mode requires signature verification.

Generic signing and signature verification use Stroma's public `sign_pq_event`
and `validate_signed_event` APIs. Spurline retains relay admission limits,
witness key-file handling, receipt schemas, policies and authorization. Stored
events are not rewritten. Earlier experimental encodings remain archived but
are not automatically accepted by the revised validator.

The signing profile follows the revised [NIP-PQ draft](https://github.com/trbouma/nips/blob/pqc/PQ.md).
Without an `alg` tag, only a 32-byte Schnorr wire key is valid. Schnorr events
must not carry `alg`. Every PQ event requires exactly one two-element declaration
using `ML-DSA-44`, `ML-DSA-65`, `ML-DSA-87`, or an SLH-DSA profile below.
Unknown, malformed, duplicate, or mismatched tags fail without fallback.
Kind numbers remain 0 through 65535 and never select the algorithm.
Receipt v4 is a separate application schema. The `alg` declaration is covered
by the signature like every other tag. The draft's illustrative `delegation-signing`
tag is not interpreted as authority by Spurline.

This is an experimental, nonstandard event extension. Standard Nostr clients
may reject these events. It provides signatures, not encryption. The protocol
signs a SHA-256 event digest, so its security includes that hash construction.
It is not a claim of FIPS certification or complete quantum-resistant identity:
service commissioning and operator authorization still use classical signatures.

## Enable record acceptance

### SLH-DSA opt-in

The implementation additionally supports the twelve pure FIPS 205 profiles
`SLH-DSA-SHA2-{128s,128f,192s,192f,256s,256f}` and
`SLH-DSA-SHAKE-{128s,128f,192s,192f,256s,256f}` through Stroma. This is an
experimental profile extension, not a claim that the linked NIP has been adopted.
Every SLH-DSA event needs an explicit case-sensitive `alg` tag. The four 128-bit
profiles encode `00` plus the 32-byte raw key, giving a 33-byte wire key.
The 192/256 profiles retain raw 48/64-byte wire keys. Signatures
cover the raw 32-byte event ID with empty context, using pure SLH-DSA, not
HashSLH-DSA or legacy SPHINCS+.

### Witness encoding upgrade

New witness key generation defaults to **SLH-DSA-SHA2-128s**: a 33-byte marked
wire key and a 7,856-byte signature. Pass `--algorithm` to select another profile.
`SPURLINE_WITNESS_ALGORITHM=auto` follows the loaded key, so this is the default
for newly provisioned witnesses without silently switching existing ones.
For an explicit SLH-DSA deployment set
`SPURLINE_WITNESS_ALGORITHM=SLH-DSA-SHA2-128s`, load a matching key, and obtain
operator approval of its profile and marked public key. Do not generate a key
over an existing file or reuse a policy authorizing another algorithm.

New witness receipts use Stroma's current wire encoding automatically. Witness
key files retain raw cryptographic key material, so an existing SLH-DSA-128 key
file need not be regenerated. The CLI's public-key output, dashboard, witness
jobs and policy matching use the marked wire key. Key-file contents are not
rewritten. An operator policy naming an unmarked SLH-DSA-128 key must be renewed
with the marked key before issuance resumes. Never modify an already signed
policy or renewal: prepare and sign a new authorization using the normal flow.

Algorithm selection remains governed by `SPURLINE_WITNESS_ALGORITHM` and the
loaded key; encoding changes do not grant authority or create a new private key.
New ML-DSA-44 receipts always carry `alg`, and classical receipts omit it.
PQ subject `p` tags use profile-qualified author references.
Untagged ML-DSA-44, tagged Schnorr and unmarked SLH-DSA-128 experimental events
are rejected under the current NIP. Original stored bytes remain unchanged;
republication in the new format requires signing a new event with a new ID.
Historical receipt verification and migration checks against those old formats
require the matching archived implementation, not normalization of signatures.

The `runtime-pq` Docker build now provisions all twelve parameter sets; rebuild
on the deployment host after pushing the pinned Stroma commit first. Existing
images lacking these native symbols continue to handle their existing algorithms
but cannot accept SLH-DSA. No runtime download or fallback occurs.

New witness keys default to SLH-DSA-SHA2-128s. To choose the faster-signing
128f variant instead, generate a **new** key explicitly:

```sh
spurline pq-keygen --file /data/witness-slh-key.json \
  --liboqs-path /opt/liboqs/lib/liboqs.so \
  --algorithm SLH-DSA-SHA2-128f
```

The generated key file uses `nostr-slh-dsa-sha2-128f-event-id-v1`. Use
`Spurline-Receipt-Profile: slh-dsa-sha2-128f-v4` plus the full public key in the
witness policy. Obtain a fresh operator-approved policy authorization before
switching the configured key. Existing keys, grants, receipts, and defaults are
not migrated or rewritten. The homepage displays the loaded signing algorithm
and public key. Receipts remain schema v4 with an explicit `alg` tag.

The remote test accepts `SPURLINE_TEST_REMOTE_ALGORITHM=SLH-DSA-SHA2-128f`;
the subject algorithm and configured witness algorithm may differ. The client
library must support both. This test publishes a permanent public test record.

SLH-DSA signatures span 7,856 to 49,856 bytes before hexadecimal encoding.
Keep message limits large enough (the default 1 MiB accommodates them) and
benchmark signing and verification on the target hardware. Slow signing can
delay witness queues; `s` variants prioritize smaller signatures over speed.
Commissioning and operator authorization still use classical signatures.

Install `poetry install --extras pq`. Provision native liboqs 0.16.0 separately,
with ML-DSA-44/65/87 and ML-KEM-768 enabled. Older 44-only native builds retain
44 support but cannot validate the additional schemes; they never fall back.
Spurline tracks Stroma's `main` branch. The lockfile records the resolved commit
for reproducible installs, alongside liboqs-python 0.16.0.2. Run
`poetry update stroma-nostr` to adopt a newer Stroma commit, then test and commit
the updated lockfile before deployment.
This wire-format revision requires Stroma commit
`8eebd14718248bb93b54c0d271aa63d5cc92ea17` (recorded in the lockfile). Publish that commit
before deploying this consumer revision; a local-only commit is not fetchable
from GitHub on the target machine.
No native dependency is downloaded or compiled at application startup.

```bash
export SPURLINE_PQ_ENABLED=true
export SPURLINE_PQ_LIBOQS_PATH=/absolute/path/to/liboqs.dylib
poetry run spurline --host 127.0.0.1 --port 8780 --database ./data/spurline.sqlite3
```

Linux uses the corresponding absolute `.so` path. Missing or incompatible
dependencies fail startup; Spurline does not silently fall back to unverified
acceptance. `/info` advertises the extension separately from supported NIPs.

The wire profile is `nostr-ml-dsa-44-event-id-v1`: public keys are 1,312 bytes,
signatures are 2,420 bytes, and both are lowercase hexadecimal. The event ID is
SHA-256 of the usual canonical event serialization. ML-DSA signs the 32 decoded
ID bytes with an empty context, using ordinary ML-DSA, not its prehash mode.
The corresponding profiles for explicit tags are `nostr-ml-dsa-65-event-id-v1`
(1,952-byte public key, 3,309-byte signature) and `nostr-ml-dsa-87-event-id-v1`
(2,592-byte public key, 4,627-byte signature). All sign raw event-ID bytes with
an empty context. Falcon and other profiles are rejected.

Classical author references are bare 64-character keys. PQ references use
`<profile>~<complete-wire-key>`; the bare ML-DSA-44 reference alias is accepted
for matching only. PQ matching is exact and profile-qualified, never a classical
prefix match.
Ordinary relay deletion semantics still apply; this feature does not implement
the separate append-only identity-anchor proposal or decide which authors to trust.
Storage uses profile-qualified replacement and deletion comparisons. Full keys are preserved in events and
tags; application-defined delegations remain outside the relay's authority model.

## Enable PQ witness receipts

First commission the service using its existing classical service identity.
Generate a separate persistent PQ receipt key:

```bash
poetry run spurline pq-keygen --file ./data/witness-pq.json \
  --liboqs-path /absolute/path/to/liboqs.dylib
```

The command prints only the public key and profile, creates the private file
with mode `0600`, and refuses to overwrite an existing file. Back up this key
securely; never commit or publish the file. The runtime user must own/read it.
Loading checks the public/private pair before serving requests.

Add these exact lines to the public witness policy, replacing the placeholder
with the complete public key printed by key generation:

```text
Spurline-Receipt-Profile: slh-dsa-sha2-128s-v4
Spurline-Receipt-Public-Key: FULL_LOWERCASE_HEX_PUBLIC_KEY
```

Retain the clock-policy marker required by your chosen mode: no clock marker
for bounded mode, `Spurline-Clock-Profile: operational-v1` for operational mode,
or `Spurline-Clock-Profile: system-v1` for system mode. Complete the normal
[witness authorization workflow](witness-operator-runbook.md), including operator
approval of the exact policy bytes. For an existing grant, request and authorize
a renewal containing the new policy. The signed policy digest binds the PQ key
to the commissioned service; local key configuration alone grants no authority.

The grant can be timed or explicitly [authorized until revoked](witness-lifecycle.md#authorization-until-revoked).
Changing from a timed grant requires a signed renewal, not new keys or
commissioning. This does not change the experimental PQ receipt format.

Set the following in addition to record acceptance configuration:

```bash
export SPURLINE_WITNESS_ENABLED=true
export SPURLINE_WITNESS_ALGORITHM=SLH-DSA-SHA2-128s
export SPURLINE_PQ_WITNESS_KEY_FILE=/absolute/path/to/witness-pq.json
```

Keep the existing service secret and clock configuration. The witness now issues
v4 receipts for eligible classical AND PQ subjects (default kinds 1415 and 1416).
Classical Schnorr witnesses can also observe PQ subjects, using the
[version-5 receipt format](observation-receipt-v1.md#classical-receipts-for-pq-subjects-version-5).
This requires the PQ verification backend but no PQ witness signing key.
The subject remains PQ-signed; the classical receipt does not provide
quantum-resistant evidence of the witness's observation.
Choose the receipt algorithm and subject kinds using the
[witness configuration settings](automatic-witness-operation.md#receipt-algorithm-and-subject-kinds).
Without a configured PQ witness key, ordinary classical witnessing continues;
PQ records are stored but do not receive classical v1-v3 receipts.

Changing keys requires a matching operator-approved policy renewal and restart.
Pending jobs are bound to their original authorization, policy and signing key;
they are not reinterpreted under a replacement key. Expiry, revocation, local
suspension, clock health and issuance deadlines continue to gate signing.
There is no historical backfill and receipts do not recursively trigger receipts.

## Receipt v4

The outer event remains experimental kind 1418 but has an ML-DSA-44 public key
and signature. Its tag marker is `spurline-observation-receipt-v4`.
The canonical JSON body retains the v1 common fields and adds:

| Field | Value |
| --- | --- |
| `schema_version` | `4` |
| `receipt_profile` | `nostr-ml-dsa-44-event-id-v1` |
| `subject_profile` | Classical profile or `nostr-ml-dsa-44-event-id-v1` |
| `witness_service_pubkey` | Classical public key of the commissioned service |
| `clock_mode` | `bounded`, `operational`, or `system` |

`clock_uncertainty_ms` is numeric only for bounded mode; it is null for the
other modes and makes no numeric UTC-accuracy claim. V4 does not reuse the
v2/v3 `clock_accuracy` or `clock_basis` fields; `clock_mode` is explicit.
The signed-subject digest retains the domain-separated commitment to the event
ID and exact signature bytes, including a PQ subject's full signature.

`verify_receipt(..., pq_backend=backend)` verifies structure, signatures and
subject linkage. After independently checking the commissioning/authorization
chain, lifecycle and time window, consumers can use `verify_pq_policy_binding`
to check the receipt key against the approved policy and service public key.
Neither helper establishes trust in an operator supplied by an untrusted peer.
PQ receipts do not upgrade the subject's original signature or the classical
authorization chain to post-quantum security.

## Docker

The default image remains classical. Set `SPURLINE_BUILD_TARGET=runtime-pq` and
`SPURLINE_PQ_ENABLED=true` in the deployment `.env`, then rebuild on the target
machine using the usual refresh script. The PQ target builds the same pinned
liboqs commit as PQRelay and checks that Stroma can load it at build time.
The container library path is `/opt/liboqs/lib/liboqs.so`.

Generate a key using the PQ image, with the service's existing data volume:

```bash
docker compose run --rm --no-deps spurline spurline pq-keygen \
  --file /data/witness-pq.json --liboqs-path /opt/liboqs/lib/liboqs.so
```

Then set `SPURLINE_PQ_WITNESS_KEY_FILE=/data/witness-pq.json`, approve its public
key in the policy, and recreate the service. The key stays in the data volume,
never in the image or an environment-variable secret.

## Limits and verification

### Remote end-to-end test

The opt-in test checks the deployed HTTP configuration and signed witness policy
authorization before publishing. It then publishes a disposable kind-1415 PQ
record over WebSocket, reads it back, and verifies a kind-1418 PQ receipt against
the exact record and advertised policy. The test record remains public on the
relay; do not put private information in it. No mint or wallet is involved.

From a local Spurline checkout with a trusted native liboqs library installed:

```bash
poetry install --extras pq
SPURLINE_TEST_REMOTE_URL=https://spurline.safebox.dev \
SPURLINE_TEST_LIBOQS_PATH=/absolute/path/to/liboqs.dylib \
poetry run pytest tests/test_remote_pq.py::test_remote_pq_round_trip -v -s --tb=short
```

Linux uses the corresponding `.so` path. Set
`SPURLINE_TEST_REMOTE_ALGORITHM=ML-DSA-65` or `ML-DSA-87` to test those profiles;
the default is ML-DSA-44. `SPURLINE_TEST_REMOTE_TIMEOUT` defaults to 60 seconds
for the WebSocket round trip. HTTP requests have a maximum 15-second timeout.
Without the remote URL the live test skips, so ordinary test runs never publish.

The deployment needs the `runtime-pq` image, PQ acceptance enabled, automatic
witnessing enabled, a configured PQ witness key, and current operator authorization
for kind 1415 under a policy binding that key. Missing configuration fails before
publication. Clock or issuance failures are reported through witness-status
diagnostics if the receipt does not arrive. The production image intentionally
does not include pytest or this test file; run this from a development checkout.

This is a deployment smoke test, not independent certification of the operator,
the completeness of disclosed revocation history, or the accuracy of its clock.
It validates signatures and binding to the policy advertised by the target HTTPS
service. It does not establish an external trust anchor.

Application messages default to 1 MiB, subscriptions to 64 per connection, and
concurrent event verification to four tasks. Short bursts can wait for a slot:
up to 64 publishers per process, for at most 5 seconds each. A full queue or
expired admission wait receives a negative `OK` with `rate-limited:` before
validation or persistence begins for that event. See
[publication admission settings](storage-backends.md#publication-admission).
Verification runs off the event loop. Deployments should also set transport
message limits and connection limits at their server/proxy boundary.

Run the normal test suite for classical regressions and wiring tests. To include
real ML-DSA tests, explicitly provide the trusted native library:

```bash
SPURLINE_TEST_LIBOQS_PATH=/absolute/path/to/liboqs.dylib \
poetry run pytest -q
```

`tests/fixtures/nip-pq-event.json` contains a complete public event vector with
canonical serialization, ID, public key and signature. Its generating secret
key is not retained. Native tests cover malformed length/encoding pairs, tampered
fields, a signed incorrect ID, a nonempty context, and signing the hex ID instead
of its raw bytes.

For bidirectional tests against the sibling PQRelay checkout, additionally set
`SPURLINE_TEST_PQRELAY_SOURCE=/path/to/pqrelay` and optionally
`SPURLINE_TEST_PQRELAY_PYTHON=/path/to/pqrelay/.venv/bin/python` to use its existing
Monstr environment. These integration tests verify actual wire
compatibility; they are not a cryptographic security audit.
