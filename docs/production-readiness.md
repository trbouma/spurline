# Production-readiness roadmap

## Purpose and current position

11 December 2026. This is an operational roadmap, not a certification, a measured
capacity claim, or a statement that every gate below has passed. It adds no runtime
settings or enforcement. PostgreSQL is the production storage direction; SQLite
remains useful for local deployments and backend conformance tests.

The objective is predictable service for individuals, applications and communities:
authorized clients can publish and retrieve records, overload has bounded effects,
and an operator can restore service without silently losing evidence or duplicating
payment actions.

| Area | Current position | Evidence still needed |
| --- | --- | --- |
| PostgreSQL storage | Implemented, with shared backend conformance tests and an offline importer/comparison tool | Repeated recovery drills and representative sustained-load results |
| Deployed migration | Operator reported a matched import of 2,098,831 events and 10 witness jobs, followed by working record/payment workflows and a remote PQ witness test | Preserve the actual reports and deployment revisions; one successful migration is not a recurring backup strategy |
| Signature validation and witnessing | Classical/PQ validation and operator-authorized witness issuance implemented | Capacity by algorithm, key recovery and revocation exercises |
| Resource protection | Message/filter/subscription bounds, bounded verification admission, database pool limits and statement timeouts exist | Connection/principal/global budgets and slow-client protection proven under abuse |
| Retention and statistics | Ten-minute ephemeral and configurable kind-1059 retention (thirty-day default); bounded cleanup and saved statistics implemented | Post-cleanup growth baseline, cleanup lag and payment-recovery monitoring |
| Client access control | [Protected kinds](protected-kinds-canary.md) implements opt-in NIP-42 and author-only reads for 39991/37375/37376 | General grants and deployment-specific Acorn/OakGate/worker checks; proof kinds excluded, defaults unchanged |
| Backup restoration | Required below | Automated backup evidence, isolated restoration and measured recovery objectives; no completed restore drill claimed here |

Continue running **one relay process**. PostgreSQL storage does not provide shared
live fan-out between processes. High availability and horizontal scaling are later
work, not something to enable by increasing Uvicorn workers.

## Quantum-threat scope

The [defense-in-depth policy brief](policy-briefs/quantum-threat-defense-in-depth.md)
documents the implemented exposure-reduction controls and the remaining migration
work. Personal-record protection is not post-quantum encryption: current NIP-44
and NIP-42 share classical-key dependencies. PQ event signatures do not upgrade
record confidentiality, AUTH, custody or transport. Private-network deployment,
backup controls and a reviewed cryptographic migration remain separate gates.
Operator-reported successful OakGate use is a deployment observation, not an
independent audit or completed worker/recovery acceptance matrix.

## Delivery sequence

| Stage | Deliverable | Exit gate |
| --- | --- | --- |
| 1. Establish the baseline | Post-cleanup growth measurements, deployment inventory and recovery objectives | Operator records expected workload, disk headroom and alert thresholds |
| 2. Prove recoverability | Scheduled protected backups and a clean-host restore rehearsal | Data, identity, authority and application checks pass within the agreed recovery window |
| 3. Add controlled access | NIP-42 implementation, approved-key scopes and off/observe modes | Acorn/OakGate compatibility matrix and negative authorization tests pass on an isolated relay |
| 4. Bound and measure load | Resource budgets, workload harness, stress/soak/failure reports | Declared workload meets pre-agreed latency/error budgets without unbounded queues or memory |
| 5. Enforce gradually | Approved writes, followed separately by protected reads where needed | Canary remains healthy; rollback and revocation drills pass |
| 6. Maintain readiness | Recurring restores, capacity reviews and dependency/security maintenance | Evidence remains current after material releases and infrastructure changes |

Backup work and client preparation can proceed in parallel. Do not combine new
AUTH enforcement, retention changes, database migration and key rotation in one
production release. Completion is based on evidence, not a target date.

## Access controls

Implement the [NIP-42 design](nip42-access-control.md) without conflating an
authenticated connection, an approved principal, an event author and a witness
operator. Anyone can generate a key; authentication alone is not membership.

Required work:

- Validate connection-bound AUTH proofs and prevent their storage, replay,
  broadcasting or witnessing. Bound attempts and authenticated keys per connection.
- Load explicit approved-key read/write/forwarding grants. Invalid policy in an
  enforcing mode must fail closed, not silently open the relay.
- Authorize gift-wrap forwarding independently of its one-time outer signer.
  A recipient `p` tag alone must not grant publication or read access.
- Apply read scope consistently to replay and live delivery, including broad,
  ID-only and mixed-filter requests. Retain deliberately public witness evidence.
- Test onboarding, restored wallets, external payment ingress, pooled background
  connections, reconnects, revocation and key rotation in Acorn and OakGate.
- Keep client access policy separate from the operator's authorized witness scope.

**Acceptance:** the client matrix in the NIP-42 note passes with enforcement off,
in observe mode and on an enforcing canary. Unapproved clients cannot bypass scope
through alternate filter forms, multiple keys or reconnects. Retrying delivery
uses the same signed event where appropriate; it must not initiate a second mint
swap or Lightning payment. Read enforcement is a separate gate from write access.

## Resource limits and observability

Extend existing safety bounds rather than replacing them. Plan explicit limits
for connections, publications/bytes, AUTH attempts, concurrent queries, active
subscriptions, replay bytes, live-output queues and retained-data growth. Budget
per connection, approved principal and globally; account for community NATs and
trust forwarded addresses only from configured proxies. Counter maps and queues
must themselves have size and lifetime limits.

Separate classical and PQ verification costs in measurements, while preserving a
global compute ceiling. Native work must finish before releasing its admission
slot even after the client disconnects. Define send deadlines and slow-consumer
behavior so one receiver cannot hold unlimited output or stall healthy clients.
Reject overload explicitly; never acknowledge a durable write before commit.

Add private operational metrics and alerts for:

- Publish/query latency and success/rejection reasons, by signature profile and
  query class; pool waits, timeouts and verification queue pressure.
- Active connections/subscriptions, output backlog and dropped slow connections.
- Witness queue age, issuance failures, clock health and authorization state.
- Event/byte growth, retention backlog and failures, statistics freshness,
  PostgreSQL table/index growth, autovacuum activity and disk headroom.
- CPU, memory, swap activity and storage latency; backup age and last successful
  restore rehearsal. Host temperature may help explain sustained throttling.

The public event-kind chart is not a traffic, abuse or capacity monitor. Keep
operational identifiers access-controlled and logs retention-bounded; avoid event
bodies, payment proofs, private keys, database credentials and recipient lists.

**Acceptance:** an overload test produces bounded queues and explicit errors,
healthy authorized traffic continues to make progress, and recovery after load
subsides needs no manual restart. Set measurable alert thresholds before rollout.
Pool size alone is not a capacity plan, and a statement timeout is not a complete
request deadline.

## Load and failure testing

Build a reproducible harness against an **isolated** PostgreSQL-backed relay.
Use synthetic events and test wallets, never production funds or a live relay as
an unapproved stress target. Record the image/code revision, locked dependencies,
liboqs version, PostgreSQL version, host resources, dataset size, indexes and
configuration with every report. Preserve event bytes and use profile-qualified
authors and references in the test corpus.

| Workload | What to measure and verify |
| --- | --- |
| Baseline and steady traffic | Separate publish acknowledgement, query-to-EOSE and live-delivery latency; verify committed events and no missing expected delivery |
| Recipient/tag queries | Rare and common recipients, mixed filters, replacement/deletion visibility, bounded and broad history; inspect execution plans and buffers |
| Crypto mix | Schnorr, ML-DSA and SLH-DSA, valid and invalid signatures, large keys and maximum permitted messages; measure admission and CPU separately |
| Application flows | Record lifecycle, gift-wrap transfer, pending discovery/finalization, journaling and recovery; no duplicate financial effects |
| Witnessing | Each supported receipt profile, authorized/unauthorized scopes, receipt verification, queue saturation and recovery |
| Maintenance overlap | Statistics collection, retention backlog, backup activity and vacuum while ordinary reads/writes continue |
| Adversarial clients | Connection churn, AUTH floods, expensive REQs, excessive subscriptions, malformed data and stalled receivers |
| Failure injection | Database unavailability, process loss, interrupted commit, constrained disk, proxy interruption and clock uncertainty |

Begin with the measured normal workload, then run stepped connection and operation
rates. Explore 100 and 500 connected clients as **test scenarios**, not supported
capacity claims: specify how many are actively publishing/querying and their byte
rates. Test a short burst at twice the planned steady workload and a 24-hour soak
at the intended operating load. Run tests on representative production hardware;
developer-laptop timings alone do not establish Beelink or future Lockbox capacity.

Before each capacity gate, agree numeric p95/p99 latency, error-rate, memory,
database-space and witness-lag budgets for each workload/signature profile. Record
both successes and intentional admission failures; do not hide overload errors
inside an average latency. Publish the highest tested workload that meets those
budgets, its bottleneck and the operating headroom below it.

**Acceptance:** no corruption, no false durable acknowledgements, bounded resource
use, correct filtering and recovery, and no unintended payment resubmissions.
Uncertain commit outcomes must remain reconcilable. Re-run shared conformance and
remote classical/PQ receipt checks after performance changes; fast but incorrect
queries do not pass.

## Backup and restoration

Agree two objectives with the operator: **RPO**, the maximum acceptable data loss
measured in time, and **RTO**, the maximum time to restore usable service. An initial
planning proposal is RPO no worse than 15 minutes and RTO no worse than four hours.
These are unproven targets, not current guarantees. Application operators must
decide whether their records and payment-delivery workflows require tighter ones.

A nightly dump alone cannot meet a fifteen-minute RPO. Evaluate managed physical
backups plus archived WAL for point-in-time recovery, or another measured strategy
that meets the agreed objective. Logical backups can provide additional portability
and validation. Implement monitoring of backup/archive freshness and failures,
not merely a scheduled command returning success.

### Recovery set

Capture the PostgreSQL event database, schema and required role/configuration
definitions using a consistent database backup method, not a file copy of live
`PGDATA`. Include events, reference/replacement/deletion indexes and durable witness
jobs/receipts. Treat derived statistics as rebuildable, not evidence of completeness.

PostgreSQL is only part of the service. Protect the `/data` administrative SQLite
store, service-identity binding, commissioning and witness authorization history,
exact policy files, runtime configuration and required service/PQ signing keys.
Use SQLite-aware backups or a coordinated stopped-service copy that accounts for
WAL contents. Record a cross-store recovery checkpoint; independent copies taken
at different times are not automatically a consistent authority/receipt history.

Encrypt backups, restrict retrieval/decryption privileges, and keep a tested copy
off the relay host. A second directory on the same SSD is not disaster recovery.
Separate key custody from routine data access, document how keys are recovered,
and do not move the operator's offline authorization key onto the relay just for
backup convenience. Record artifact checksums, timestamps and the exact executable
versions needed for restoration.

### Isolated restore drill

1. Restore to fresh storage and a separate database/network. Keep public DNS,
   production credentials and application clients pointed at the live service.
   Prevent the restored identity from acting as a second active production signer.
2. Keep the restored app stopped while validating backup integrity, raw event and
   witness-state completeness, and the cross-store checkpoint. Preserve an untouched
   restored copy: starting the app automatically runs retention cleanup.
3. Restore required keys and administrative evidence under restricted permissions.
   Verify identity and policy digests and establish the **latest** operator
   authorization/revocation state independently of an older backup. Restoring old
   state must not revive revoked authority. If freshness is uncertain, leave
   witnessing disabled until explicitly resolved.
4. Start an isolated instance with witnessing disabled initially. Verify health,
   scoped author/tag queries, replacement/deletion behavior and receipt retrieval.
   Explain expected retention expiry separately from lost data; wall-clock age
   advances during the outage and records can expire immediately after restoration.
5. Re-establish trusted clock status and authorized signing configuration before
   enabling a controlled witness test. Verify existing receipt signatures/digests
   and newly issued test receipts, with no unexplained duplicate issuance.
6. Test Acorn/OakGate recovery using disposable wallets. Reconcile restored payment
   records against actual mint/payment state before any funded action; a database
   restore cannot roll back a mint spend or Lightning payment.
7. Record elapsed restore time, backup age/recovery point, discrepancies, checks
   performed and operator sign-off. Remove or quarantine the isolated credentials
   and data when the drill ends; never leave a duplicate service identity exposed.

**Acceptance:** a second operator can follow the runbook from a clean host, verify
data and authority, and restore usable service within the agreed RPO/RTO. Rehearse
at least quarterly and after material storage, key-management or backup changes.
Cutover requires fencing the old instance, checking for writes newer than the
recovery point, and a reconciliation plan. Simply reverting to an old SQLite
snapshot is not a safe rollback after PostgreSQL has accepted new writes.

## Payment retention and growth review

Keep kind 1059 at **thirty days** while the current cleanup finishes and a new
growth baseline is collected. A seven-day window is a possible later policy,
not a change made by this roadmap. OakGate normally processes incoming transfers
immediately, but successful display or notification is not proof that the resulting
wallet state and journal are durably recoverable.

Before shortening the window, prove receiver outages, worker retries, mint
unavailability, pending finalization, lost acknowledgements and restored-wallet
recovery. Determine which encrypted envelopes must remain available and whether
the sender has a recoverable record of undelivered transfers. Never equate relay
expiry with refund, redemption or proof that ecash is unspent.

Review [retention](event-retention.md) and backup/audit retention together. Ordinary
event cleanup does not erase backups, shared dictionaries or separate witness-job
evidence. Do not promise secure erasure or immediate file-size reduction. Document
any deliberate policy change and give dependent applications time to adapt.

## Release evidence and ownership

Maintain a small readiness record for each deployment: gate, named owner, status
(planned/in progress/passed/blocked), evidence location/date, remaining risks and
next review. Store sanitized reports in version control; secrets and private
operational records belong in restricted storage.

The relay maintainer owns conformance and load-test results; the deployment
operator owns access policy, monitoring and restore drills; Acorn/OakGate
maintainers own payment and reconnect compatibility. These are responsibilities to
assign, not assumptions that separate staff already exist.

A production-readiness review should require:

- An approved access model and completed client rollout tests before enforcement.
- Explicit resource budgets and representative capacity/failure-test evidence.
- A recent successful isolated restore and measured recovery objectives.
- Payment recovery and retention compatibility checks, including uncertain outcomes.
- Reviewed deployment/rollback instructions and a dependency/security update process.
- Monitoring with an accountable responder and documented incident procedures.

Deferred work includes shared multi-process fan-out, automatic failover, distributed
quotas and multi-site synchronization. Each needs its own consistency and recovery
design; none substitutes for passing these single-instance gates first.
