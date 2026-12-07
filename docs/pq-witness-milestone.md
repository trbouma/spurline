---
title: Remote PQ Witness Milestone
description: A successful deployed ML-DSA-44 record and receipt round trip with until-revoked authorization.
---

# Remote PQ Witness Milestone

On December 7, 2026, the operator reported a successful remote post-quantum
witness test against `https://spurline.safebox.dev` after importing an
until-revoked witness authorization. The test passed in **1.52 seconds**.

In plain language: a sender submitted a signed record, Spurline stored and
returned it, and the relay issued a separately signed receipt reporting that it
had observed that exact record. The test verified the receipt against the
advertised operator-approved policy.

## Recorded result

This entry records the operator-supplied test output, not an independently rerun
test or a guarantee of the endpoint's continuing availability.

| Item | Observed result |
| --- | --- |
| Public endpoint | `https://spurline.safebox.dev` |
| Test | `tests/test_remote_pq.py::test_remote_pq_round_trip` |
| Record algorithm | ML-DSA-44 |
| Preflight | Advertised PQ configuration and signed policy authorization passed |
| Record handling | Accepted and retrieved |
| Receipt | PQ signature and policy binding verified |
| Witness status | `issued` |
| Outcome | `1 passed in 1.52s` |

Published test event:

```text
5a34d248ffa2b37a19b8aed25db166874b6e08d4415300eba0d76084cc32de74
```

Issued receipt event:

```text
4c3d697d9077b420aeeadb226332ab063557cec511f7bc4a69eea503cb5450ef
```

The reviewed deployment policy had SHA-256:

```text
6970a962f17f4c7b7b15d1c921dc3c955b912e849f161b1d0fa4d56926eee6fb
```

The test used the public HTTPS and WebSocket route, exercising the deployed
relay through its reverse proxy. It left a disposable public test record.
The elapsed time is one smoke-test result, not a throughput or latency benchmark.

## Three keys, three jobs

| Key | Job | Where it belongs |
| --- | --- | --- |
| Operator key | Approves the witness policy and authorization | Trusted operator workstation; entered at a hidden signing prompt |
| Service key | Identifies the relay and signs its authorization requests | Relay service configuration |
| PQ witness key | Signs observation receipts using ML-DSA | Private persistent key file on the relay |

The operator approves a policy containing the PQ public key. The signed grant
binds the exact policy digest to the commissioned service and permitted record
kinds. Merely enabling PQ support or creating a PQ key does not grant authority
to witness. The operator key is not the service nsec from the relay's `.env`.

## Why authorization changed

The previous timed grant had expired, and its policy described classical
receipts. The operator prepared an amended policy binding the PQ key and
approved a renewal. An earlier remote ML-DSA-44 test then passed in 1.85 seconds.
The subsequent until-revoked renewal removed automatic authorization expiry;
the 1.52-second run above verified the deployed flow after that change.

Thirty days was an example operational choice, not a Nostr requirement. The
new explicit option supports continuity without periodic permission renewal.

| Time limit | Meaning |
| --- | --- |
| Request window | A fresh request must still be signed and imported within 24 hours |
| Timed grant | Permission ends at its signed expiry; `--valid-for` remains available |
| Until-revoked grant | No automatic expiry; an operator explicitly approves this choice |

Until-revoked grants use authorization schema version 3 with
`validity: "until-revoked"` and `not_after: null`. This is separate from
observation receipt schema version 4. Existing timed grants remain unchanged.

## Repeat the authorization process

Upgrade both relay and operator CLI before using `--until-revoked`. Retain the
existing service and PQ keys, commissioning evidence, and approved policy.
Changing a signed grant requires a new signed renewal, not an environment switch.
If the policy itself requires periodic expiry, revise and review it first.

On the relay host, from the deployment directory:

```bash
docker compose exec -T spurline spurline service witness renew \
  --policy /data/witness-policy-pq.txt --until-revoked \
  --kind 1415 --kind 1416 > witness-renewal-request.json
docker compose exec -T spurline spurline service show > commissioning.json
docker compose exec -T spurline spurline service witness show > witness-history.json
docker compose exec -T spurline cat /data/witness-policy-pq.txt > witness-policy-pq.txt
```

Stop on any command error. Shell redirection can leave an empty output file when
a command fails. Preparing the renewal does not replace the currently active grant.

Transfer these four public files to the trusted workstation. In the updated
Spurline checkout, sign using the independently confirmed service identity:

```bash
poetry run spurline operator sign-witness \
  --file witness-renewal-request.json \
  --commissioning-file commissioning.json \
  --history-file witness-history.json \
  --policy witness-policy-pq.txt \
  --service-npub YOUR_CONFIRMED_SERVICE_NPUB \
  > witness-renewal-signed.json
```

Review the policy digest, service, predecessor, sequence, permitted kinds, and
no-automatic-expiry warning. Enter the commissioned operator's private key only
at the hidden local prompt, then explicitly approve. The signer verifies the
supplied lifecycle history; independently confirm that no newer head is omitted.

Return only the successfully signed public JSON to the relay host:

```bash
docker compose exec -T spurline spurline service witness authorize < witness-renewal-signed.json
docker compose exec -T spurline spurline service witness verify
docker compose exec -T spurline spurline service witness publish --relay ws://127.0.0.1:8080
```

Check `state: authorized`, `validity: until-revoked`, `not_after: null`,
`witnessing_permitted: true`, and `evidence_verified: true` in verification output.
If the request expired, generate a fresh request and history export. No new keys
are needed. Keep temporary signing exports out of source control and retain
normal evidence and private-key backups separately.

See the [operator signing guide](operator-signing.md#sign-a-renewal) and
[authorization lifecycle](witness-lifecycle.md#authorization-until-revoked)
for validation details and suspension/revocation procedures.

## Repeat the remote test

From the updated checkout on the deployment host, use a temporary container
based on the same `runtime-pq` image. It mounts the test files read-only and does
not mount production data. Test dependencies are downloaded into temporary memory:

```bash
docker run --rm \
  --read-only \
  --tmpfs /tmp:rw,size=256m,mode=1777 \
  --mount "type=bind,src=$(pwd)/tests,dst=/tests,readonly" \
  -e SPURLINE_TEST_REMOTE_URL=https://spurline.safebox.dev \
  -e SPURLINE_TEST_LIBOQS_PATH=/opt/liboqs/lib/liboqs.so \
  --entrypoint /bin/sh \
  spurline:local -c '
    python -m pip install --no-cache-dir --target /tmp/testdeps pytest httpx &&
    PYTHONPATH=/tmp/testdeps python -m pytest \
      /tests/test_remote_pq.py::test_remote_pq_round_trip \
      -v -s --tb=short -p no:cacheprovider
  '
```

Expect configuration and policy checks to pass, followed by record retrieval,
receipt verification, and `1 passed`. Each successful run publishes a fresh
public test record. The duration and event IDs will differ. This convenience
command does not pin temporary test dependencies; their versions can differ
between runs. Local-checkout testing is also documented in
[PQ operations](post-quantum-operation.md#remote-end-to-end-test).

## What this does not prove

The milestone demonstrates an experimental ML-DSA-44 record-and-receipt flow,
not general production readiness or results for ML-DSA-65/87. It does not certify
record contents, legal validity, or permanent availability, and does not encrypt
records. The system-clock policy does not establish bounded UTC accuracy.

Commissioning and operator authorization still use classical signatures. The
test checks supplied signatures and policy bindings, not independent trust in
the operator or proof that no later revocation evidence has been withheld.
Until-revoked does not mean irrevocable: local suspension and signed revocation
remain effective, as do clock and issuance safeguards. Changes to the approved
policy or witness signing key still require operator approval.
