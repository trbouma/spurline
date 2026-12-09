"""NIP-01 replacement identities, qualified by the NIP-PQ signature profile."""

from stroma.event_algorithms import select_algorithm

from .events import StoredEvent


def is_replaceable(kind: int) -> bool:
    return kind in (0, 3) or 10000 <= kind < 20000 or 30000 <= kind < 40000


def replacement_key(event: StoredEvent) -> tuple[str, str, int, str] | None:
    if not is_replaceable(event.kind):
        return None
    discriminator = ""
    if 30000 <= event.kind < 40000:
        discriminator = next((tag[1] if len(tag) > 1 else ""
                              for tag in event.tags if tag and tag[0] == "d"), "")
    return select_algorithm(event.pubkey, event.tags), event.pubkey, event.kind, discriminator
