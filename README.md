# spurline
A local relay for the global Nostr network.

Spurline is a small Python Nostr relay intended for local development and experiments. It
implements the core NIP-01 relay flow:

- `EVENT` acceptance with canonical event ID checks and Schnorr signature verification.
- `REQ` subscriptions with stored-event replay.
- `CLOSE` subscription cleanup.
- PostgreSQL event storage, with SQLite retained for local development and existing deployments.
- Live fan-out to matching subscriptions.

## Install

```bash
poetry install --with dev
```

## Run

```bash
poetry run spurline --host 127.0.0.1 --port 8080 --database ./data/spurline.sqlite3
```

The relay runs as a FastAPI application under Uvicorn. For direct ASGI
development, use:

```bash
poetry run uvicorn spurline.main:create_app --factory --host 127.0.0.1 --port 8080 --reload
```

For test fixtures or private local experiments, signature verification can be disabled:

```bash
poetry run spurline --no-verify-signatures
```

Then connect a Nostr client to:

```text
ws://127.0.0.1:8080
```

HTTP probes are available on the same port:

```text
http://127.0.0.1:8080/health
http://127.0.0.1:8080/info
http://127.0.0.1:8080/.well-known/nostr.json
```

Set `SPURLINE_SERVICE_NSEC` to a stable 32-byte hex key or `nsec` to give the
relay a persistent Nostr service identity. Spurline publishes only the derived
`npub` and deterministic FIPS IPv6 address. Once configured, the identity is
bound to the relay data directory and the same private key is required on later
starts.

Clear-style reciprocal service commissioning is available through
`spurline service request`, `commission`, `show`, `verify`, and `publish`.
Commands use the configured service identity and local data directory; the
operator key stays outside Spurline. Public evidence is available at
`/v1/service-identity`. See [Service commissioning](docs/service-commissioning.md)
for the exchange, container commands, and trust boundaries.

The separate `spurline service witness` commands request, import, verify, and
publish operator authorization for witnessing configured kinds (default 1415 and 1416) under
a specific public policy and validity period. Authorization is implemented;
automatic local receipt issuance is opt-in. See
[Automatic Witness Operation](docs/automatic-witness-operation.md) for setup,
clock-monitor requirements, recovery and receipt discovery. Select classical,
ML-DSA, or SLH-DSA receipt signing with `SPURLINE_WITNESS_ALGORITHM`; select
subject kinds with `SPURLINE_WITNESS_KINDS`. The signed grant remains the upper
bound on scope, and receipt kind 1418 cannot itself be witnessed.

Witness lifecycle commands now include `renew`, `revocation-request`, `revoke`,
`suspend`, `resume`, and `history`. See the [lifecycle guide](docs/witness-lifecycle.md)
and frozen [experimental receipt profile](docs/observation-receipt-v1.md), kind 1418.

## Test

```bash
poetry run pytest
```

## Docker

SQLite migrations log startup progress before the relay starts listening.
Compose gives `/tmp` a configurable 1 GB ceiling (`SPURLINE_TMPFS_SIZE=1g` in
`.env`) for temporary index-build files. This consumes RAM/swap as used, not in
advance. See [migration progress and temporary space](docs/storage-backends.md#docker-migration-progress-and-temporary-space)
before upgrading a large database; health checks can fail while migration runs.

Build and run Spurline with a persistent SQLite volume:

```bash
cp .env.example .env
sudo install -d -o 10001 -g 10001 /mnt/bitcoin/spurline
docker compose up --build --detach
docker compose ps
curl http://127.0.0.1:8780/health
```

The example deployment publishes Spurline on loopback port `8780` for a local
reverse proxy and forwards it to container port `8080`. Select a private bind
address explicitly when the proxy runs on another machine, and set
`SPURLINE_PUBLIC_URL` to its external `wss://` URL. The container runs as an
unprivileged user and uses a named Docker volume backed by
`/mnt/bitcoin/spurline` on the host. Create that directory for container UID
and GID `10001` before the first start. See the
[container deployment guide](https://trbouma.github.io/spurline/container-deployment/)
for image publishing, ARM64 support, reverse-proxy guidance, and configuration.

## Query performance and upgrades

Optional ML-DSA-44 record acceptance and PQ witness receipts are available through
the Stroma backend. See [Post Quantum Records and Receipts](docs/post-quantum-operation.md)
for setup, operator authorization, compatibility and security boundaries.

The relay uses an async storage interface with SQLite as its default backend.
See [Storage backends](docs/storage-backends.md) for query limits, failure handling,
and [PostgreSQL operation](docs/postgresql-operation.md) for deployment and cutover requirements.

Existing SQLite relays can use the [offline migration runbook](docs/sqlite-postgresql-migration.md)
to create a snapshot, import it atomically, and compare records and witness state
before selecting PostgreSQL. Setting the database URL alone does not migrate data.

Relay queries apply author, kind, time, ID-prefix, and tag filters in the selected backend
before loading event content. Results remain bounded by the existing relay
limit. Database reads and writes run in worker threads so they do not block
the HTTP/WebSocket event loop.

On the first start after this upgrade, Spurline transactionally backfills a
tag lookup table and creates additional query indexes. Existing events and
deletions are preserved. Back up the database before upgrading, allow extra
startup time and disk space for a large relay, and do not run an older writer
against the upgraded database (it would not maintain the tag lookup table).

After rebuilding/redeploying the relay, check `/health` and the homepage under
normal subscription traffic. This change addresses application-level query
blocking; proxy, host resource, or network bottlenecks still require separate
operational checks.

## Site

```bash
poetry install --with docs
poetry run mkdocs serve
```

### Refresh readiness contract

Use `./refresh-containers.sh --timeout 300` to pull fast-forward updates and
recreate the full deployment with a bounded readiness wait. The timeout is in
seconds (1–3600); it applies to startup readiness, not image build time. All
required services must pass Docker readiness before success is reported.
Docker Compose with `--wait` and `--wait-timeout` support is required. Failures
report service state, recent health-check output and logs; they do not delete
volumes, reset payment records or attempt an automatic data rollback.
Review diagnostic output for secrets before sharing it.

Standalone refresh defaults to 120 seconds; Mainstay and OakGate full-stack
startup default to 300 seconds. OakGate's `./refresh-app.sh --timeout 120`
remains app-only and leaves Keycloak and Redis running. Application checks
(login, public HTTPS, record retrieval and a small payment) remain separate
from container readiness. Never run two refresh operations concurrently.
