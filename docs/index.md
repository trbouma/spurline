---
title: Spurline
description: A Nostr relay for public events, private records, and verifiable observations.
---

<section class="spurline-hero" markdown>

# Spurline

<img class="spurline-hero-mark" src="assets/spurline-logo.svg" alt="Spurline logo">

<p class="spurline-tagline">A Nostr relay for public events, private records, and verifiable observations.</p>

<p class="spurline-intro">Spurline lets you publish events openly and restrict selected encrypted records to authenticated reads by their authors. When authorized as a witness, the relay can also issue a signed receipt showing that it observed a specific event—not that it endorses the event’s contents.</p>

<p class="spurline-intro">Run Spurline locally or connect it to the wider Nostr network. You decide which records your relay serves, which it protects, and which events it witnesses.</p>

[Why Spurline?](why-spurline.md){ .md-button .md-button--primary }
[Get started](getting-started.md){ .md-button }

</section>

## Local relay infrastructure

Spurline gives a person, organization, application, or community a local relay
that can preserve the events that matter nearby. Public relays remain the
mainline. Spurline is the spur: connected to the larger network, but useful in
its own local place.

<div class="spurline-grid" markdown>

<article class="spurline-card" markdown>

### Local first

Run a Nostr relay on your own machine, inside a local application stack, or
eventually as part of an appliance.

</article>

<article class="spurline-card" markdown>

### Selective

A spur line carries the traffic that matters for its destination. Spurline is
designed around local relevance rather than whole-network duplication.

</article>

<article class="spurline-card" markdown>

### Durable

Events are validated, stored in PostgreSQL or SQLite, replayed to matching
subscriptions within the relay's retention policy, and served through FastAPI.

</article>

</div>

For deployment gates and the work toward predictable production operation, see
the [production-readiness roadmap](production-readiness.md).

## Private ciphertext need not be public

Spurline supports opt-in author-only reads for Acorn personal records and
catalogs, alongside public relay traffic. This reduces unauthorized ciphertext
collection without requiring the relay to decrypt records. It complements,
rather than replaces, encryption and post-quantum migration.

[Read the quantum-threat policy brief](policy-briefs/quantum-threat-defense-in-depth.md)
and the [protected-kinds deployment guide](protected-kinds-canary.md).

## Part of the Mainstay product family

Spurline is an independently useful sibling in the Mainstay product family.
Acorn safeguards user-controlled keys, funds, and records. Safebox Web provides
the current human workflow surface. Grove stores opaque encrypted blobs.
Spurline provides local event availability and selective synchronization.

```text
Safebox Web -> Acorn -> Spurline
                      -> Grove
```

**Good boundaries, not barriers.** Spurline remains a relay rather than becoming
the wallet, blob store, mint, or application. Standard Nostr events let it
cooperate with those components without making any one deployment permanent.

Spurline is independent enough to run on its own, but shaped to support
Mainstay and the future Lockbox appliance profile alongside Acorn, Safebox Web,
Grove, and optional Clear currencies.

[Read the rationale](why-spurline.md){ .md-button .md-button--primary }
[Review the relay API](relay-api.md){ .md-button }
