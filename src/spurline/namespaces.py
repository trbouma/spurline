"""Profile-qualified matching without changing signed event fields."""
from stroma.event_algorithms import select_algorithm


def author_reference(profile, key):
    return key if profile == 'schnorr' else f'{profile}~{key}'


def parse_author_reference(value):
    if not isinstance(value, str):
        return None
    try:
        if '~' in value:
            profile, key = value.split('~')
            if profile == 'schnorr':
                return None
            select_algorithm(key, [['alg', profile]])
        else:
            key = value
            # Input reference alias only; this does not admit untagged events.
            profile = select_algorithm(key, [['alg', 'ML-DSA-44']] if len(key) == 2624 else [])
        return profile, key
    except ValueError:
        return None


def author_prefix(value):
    return len(value) < 64 and all(c in '0123456789abcdef' for c in value)


def normalized_tag(name, value):
    reference = parse_author_reference(value) if name == 'p' else None
    if reference:
        return author_reference(*reference)
    if name == 'a':
        parts = value.split(':', 2)
        if len(parts) == 3:
            reference = parse_author_reference(parts[1])
            if reference and parts[0].isdigit() and 0 <= int(parts[0]) <= 65535:
                return f'{int(parts[0])}:{author_reference(*reference)}:{parts[2]}'
    # Retain literal non-reference tags for legacy clients, never guess a profile.
    return value
