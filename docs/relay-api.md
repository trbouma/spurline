---
title: Relay API
description: Spurline HTTP and WebSocket surface.
---

# Relay API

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

NIP-42 client authentication and approved-key access are currently a
[design proposal](nip42-access-control.md), not an implemented access restriction.
The proposal keeps enforcement off by default and gates rollout on Acorn/OakGate
compatibility, including gift-wrapped records and background payment workers.

The proposed [protected-kinds policy](author-restricted-private-kinds.md)
would require author authentication to retrieve configured private kinds such as
37375. This restriction and its proposed versioned NIP-11 advertisement are not
currently implemented. Protected kinds describe access restrictions, not whether
the stored event content is encrypted.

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
