"""Opt-in author-restricted reads. Never accepts policy from client filters."""
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from stroma.event_algorithms import select_algorithm

CANARY_KIND = 39991
PROTECTABLE_KINDS = frozenset({37375, 37376, CANARY_KIND})
AUTH_KIND = 22242


def relay_url(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        raise ValueError('AUTH requires an explicit public ws/wss relay URL')
    parsed = urlsplit(value)
    if (parsed.scheme not in ('ws', 'wss') or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment or '*' in parsed.hostname):
        raise ValueError('AUTH requires a ws/wss URL without credentials, query or fragment')
    host = parsed.hostname.lower()
    if ':' in host:
        host = f'[{host}]'
    if parsed.port and parsed.port != (443 if parsed.scheme == 'wss' else 80):
        host += f':{parsed.port}'
    return urlunsplit((parsed.scheme, host, '' if parsed.path == '/' else parsed.path, '', ''))


@dataclass(frozen=True)
class ReadScope:
    protected_kinds: tuple[int, ...]
    authors: frozenset[str] = frozenset()

    def allows(self, event):
        if event.kind == AUTH_KIND:
            return False
        return event.kind not in self.protected_kinds or (
            event.pubkey in self.authors and select_algorithm(event.pubkey, event.tags) == 'schnorr')

    def sqlite(self):
        placeholders = ','.join('?' for _ in self.protected_kinds)
        owner = '0'
        values = [AUTH_KIND, *self.protected_kinds]
        if self.authors:
            owner = ("events.id IN (SELECT event_id FROM event_authors WHERE profile='schnorr' "
                     "AND author IN (" + ','.join('?' for _ in self.authors) + '))')
            values.extend(sorted(self.authors))
        return f'(events.kind != ? AND (events.kind NOT IN ({placeholders}) OR {owner}))', values

    def postgres(self, author_digest):
        values = [AUTH_KIND, list(self.protected_kinds)]
        owner = 'false'
        if self.authors:
            # Use the same index as author interning. A digest only narrows the
            # candidates. The profile and full authenticated key decide access.
            keys = sorted(self.authors)
            owner = ("e.author_id IN (SELECT id FROM sp_authors "
                     "WHERE digest=ANY(%s) AND profile='schnorr' AND key=ANY(%s))")
            values.extend([[author_digest('schnorr', key) for key in keys],
                           [bytes.fromhex(key) for key in keys]])
        return f"(e.kind<>%s AND (NOT (e.kind=ANY(%s)) OR {owner}))", values
