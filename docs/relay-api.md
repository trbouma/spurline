---
title: Relay API
description: Spurline HTTP and WebSocket surface.
---

# Relay API

## Browser dashboard

Open `/` for relay identity, access policy and active protected kinds;
`/witness` for authorization, signing keys and observation receipt settings; and
`/statistics` for aggregate activity. Public kinds are counted individually.
With two or more configured protected kinds, totals include them as one combined
group. With exactly one, both pages show only public statistics: publishing the
overall total would reveal the protected count by subtraction. Relay information
is available as JSON at `/info`.

## Retention

Ephemeral kinds 20000-29999 have a ten-minute replay window; kind 1059 has a
thirty-day default window, configurable through `SPURLINE_GIFT_WRAP_RETENTION_DAYS`.
Expired events are rejected on publication, hidden from replay
and deleted in background batches, including historical records. Other kinds are
unchanged. See [Event retention](event-retention.md) for timestamp semantics,
witness-evidence exceptions and deployment implications.

Spurline exposes HTTP utility routes and a Nostr WebSocket relay route on the
same FastAPI application.

## WebSocket

```text
WS /
```

Implemented NIP-01 message flow:

- `EVENT`
- `REQ`
- `CLOSE`
- `EOSE`
- `OK`
- `NOTICE`

Events are validated, stored, replayed to matching subscriptions, and broadcast
to live matching subscriptions.

Optional NIP-42 AUTH is implemented for the [protected-kind canary](protected-kinds-canary.md).
It stays off by default. General approved-key membership and forwarding grants
remain a [design proposal](nip42-access-control.md).

The [protected-kinds policy](author-restricted-private-kinds.md) currently permits
explicit opt-in for kinds 39991, 37375 and 37376. When enabled, stored replay and
live delivery require author authentication for selected kinds, and relay
information advertises the actual policy in `spurline_access`. Proof kinds
7375/7380 cannot be configured as protected. The default remains empty.
Protected kinds describe access restrictions, not encryption.

## HTTP

```text
GET /
GET /health
GET /info
GET /.well-known/nostr.json
```

`/` uses content negotiation. Browser requests that accept `text/html` receive
the Spurline instance page. Other clients receive the same JSON relay metadata
as before. WebSocket upgrades on `/` are unaffected.

`/health` returns a minimal readiness response:

```json
{
  "status": "ok",
  "service": "spurline",
  "version": "0.1.0"
}
```

`/info` and `/.well-known/nostr.json` return relay metadata:

```json
{
  "name": "Spurline",
  "description": "A local-first relay for individuals and communities.",
  "software": "spurline",
  "version": "0.1.0",
  "supported_nips": [1]
}
```

## Storage

Spurline uses SQLite for local persistence. The current schema stores event
fields and the raw canonical event JSON. SQLite runs in WAL mode.

The current implementation is designed for a single local relay process.
