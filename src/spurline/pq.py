"""Explicit opt-in Stroma ML-DSA-44 support, compatible with PQRelay."""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from stroma.event_algorithms import ALGORITHMS, select_algorithm

PQ_PROFILE = "nostr-ml-dsa-44-event-id-v1"
CLASSICAL_PROFILE = "nostr-schnorr-secp256k1-v1"
PQ_PUBLIC_HEX = 2624
PQ_SIGNATURE_HEX = 4840
POLICY_PROFILE = "Spurline-Receipt-Profile: ml-dsa-44-v4"
POLICY_KEY = "Spurline-Receipt-Public-Key: "
PQ_PROFILES = {name: f"nostr-{name.lower()}-event-id-v1" for name in ALGORITHMS if name != 'schnorr'}


def event_profile(event):
    algorithm = select_algorithm(event['pubkey'], event['tags'])
    return CLASSICAL_PROFILE if algorithm == 'schnorr' else PQ_PROFILES[algorithm]


def backend_for(backend, algorithm):
    if getattr(backend, 'algorithm', 'ML-DSA-44') == algorithm:
        return backend
    return backend.for_algorithm(algorithm)


def load_backend(path):
    # Importing Spurline never loads native PQ code. Enablement is explicit.
    from stroma.pq import PQBackend
    return PQBackend(path)


def _hex(value, length):
    return (isinstance(value, str) and len(value) == length
            and all(c in "0123456789abcdef" for c in value))


@dataclass(frozen=True)
class WitnessKey:
    public_key: str
    secret_key: bytes = field(repr=False)
    algorithm: str = 'ML-DSA-44'


def load_witness_key(path, backend):
    with Path(path).open("rb") as stream:
        if os.fstat(stream.fileno()).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ValueError("PQ witness key file must be private (mode 0600)")
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError("PQ witness key file is too large")
    try:
        data = json.loads(raw)
        algorithm = next((name for name, profile in PQ_PROFILES.items() if profile == data.get('profile')), None)
        if (set(data) != {"profile", "public_key", "secret_key"} or algorithm is None
                or not _hex(data["public_key"], ALGORITHMS[algorithm].public_bytes * 2)
                or not _hex(data["secret_key"], ALGORITHMS[algorithm].secret_bytes * 2)):
            raise ValueError
        key = WitnessKey(data["public_key"], bytes.fromhex(data["secret_key"]), algorithm)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("invalid PQ witness key file") from None
    backend = backend_for(backend, key.algorithm)
    challenge = b"spurline.witness-key-check.v1"
    signature = backend.sign(challenge, key.secret_key, context=b"")
    if not backend.verify(challenge, signature, bytes.fromhex(key.public_key), context=b""):
        raise ValueError("PQ witness public and private keys do not match")
    return key


def generate_witness_key(path, backend, *, algorithm='ML-DSA-44'):
    if algorithm not in PQ_PROFILES:
        raise ValueError('unsupported witness signing algorithm')
    backend = backend_for(backend, algorithm)
    pair = backend.generate_signing_keypair()
    data = dict(profile=PQ_PROFILES[algorithm], public_key=pair.public_key.hex(), secret_key=pair.secret_key.hex())
    # Never overwrite a persisted key or print secret material.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream)
        stream.flush()
        os.fsync(stream.fileno())
    return {"profile": data['profile'], "public_key": data["public_key"]}


def policy_allows_key(policy, public_key, algorithm='ML-DSA-44'):
    lines = policy.splitlines()
    marker = f'Spurline-Receipt-Profile: {algorithm.lower()}-v4'
    return ([line for line in lines if line.startswith("Spurline-Receipt-Profile:")] == [marker]
            and [line for line in lines if line.startswith("Spurline-Receipt-Public-Key:")]
            == [POLICY_KEY + public_key])


def sign_event(event, key, backend):
    from .events import event_id, validate_event
    data = dict(event, pubkey=key.public_key)
    data['tags'] = [list(tag) for tag in data['tags']]
    if key.algorithm != 'ML-DSA-44' and not any(tag and tag[0] == 'alg' for tag in data['tags']):
        data['tags'].append(['alg', key.algorithm])
    if select_algorithm(key.public_key, data['tags']) != key.algorithm:
        raise ValueError('alg tag does not match signing key profile')
    selected = backend_for(backend, key.algorithm)
    data["id"] = event_id(data)
    data["sig"] = selected.sign(bytes.fromhex(data["id"]), key.secret_key, context=b"").hex()
    validate_event(data, pq_backend=backend)
    return data
