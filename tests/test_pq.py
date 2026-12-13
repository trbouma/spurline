"""Wiring checks and optional real Stroma/PQRelay interoperability."""
import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from stroma import Event, Keys
from stroma.event_algorithms import ALGORITHMS

from spurline.automatic_witness import AutomaticWitness
from spurline.config import Settings
from spurline.events import EventValidationError, canonical_event_payload, validate_event
from spurline.filters import matches_filter
from spurline.main import create_app
from spurline.pq import (PQ_PROFILE, PQ_PROFILES, POLICY_PROFILE, POLICY_KEY, generate_witness_key,
                        load_backend, load_witness_key, sign_event, policy_allows_key)
from spurline.receipts import signed_event_digest, verify_receipt, verify_pq_policy_binding
from spurline.store import EventStore
from spurline.witness import WitnessAuthorization
from test_commissioning import settings_for, complete_service
from test_witness import signed_authorization
from spurline.commissioning import CommissioningError, canonical_json


class WiringBackend:
    """Noncryptographic test double, never evidence of PQ security."""
    def __init__(self, algorithm='ML-DSA-44'):
        self.algorithm = algorithm

    def for_algorithm(self, algorithm):
        return WiringBackend(algorithm)

    def generate_signing_keypair(self):
        seed = os.urandom(32)
        sizes = ALGORITHMS[self.algorithm]
        return SimpleNamespace(public_key=(seed * 100)[:sizes.public_bytes], secret_key=(seed * 200)[:sizes.secret_bytes])

    def sign(self, message, secret_key, *, context):
        assert context == b''
        size = ALGORITHMS[self.algorithm].signature_bytes
        return (hashlib.sha256(secret_key[:32] + message).digest() * (size // 32 + 1))[:size]

    def verify(self, message, signature, public_key, *, context):
        return signature == self.sign(message, public_key[:32] * 80, context=context)


@pytest.fixture(params=['wiring', 'native'])
def backend(request):
    if request.param == 'wiring':
        return WiringBackend()
    path = os.getenv('SPURLINE_TEST_LIBOQS_PATH')
    if not path:
        pytest.skip('Set SPURLINE_TEST_LIBOQS_PATH for real ML-DSA tests')
    return load_backend(path)


@pytest.fixture(params=['ML-DSA-44', 'ML-DSA-65', 'ML-DSA-87', 'SLH-DSA-SHA2-128f', 'SLH-DSA-SHAKE-256f'])
def key(tmp_path, backend, request):
    path = tmp_path / 'pq-key.json'
    generate_witness_key(path, backend, algorithm=request.param)
    return load_witness_key(path, backend)


def pq_event(key, backend, **changes):
    fields = dict(kind=1415, created_at=int(time.time()) - 10, tags=[['t', 'test']], content='record')
    fields.update(changes)
    return sign_event(fields, key, backend)


@pytest.mark.parametrize('mode', ['bounded', 'operational', 'system'])
def test_classical_witness_of_pq_subject(tmp_path, backend, key, mode, storage_factory):
    settings = replace(settings_for(tmp_path), witness_enabled=True,
        witness_algorithm='classical', witness_clock_mode=mode,
        witness_clock_file=tmp_path / 'clock.json', pq_enabled=True,
        pq_liboqs_path=Path('/test'))
    complete_service(settings)
    policy = tmp_path / 'policy.txt'
    policy.write_text('Classical service witness\n' + (
        f'Spurline-Clock-Profile: {mode}-v1\n' if mode != 'bounded' else ''))
    authority = WitnessAuthorization(settings)
    authority.authorize(signed_authorization(authority.request(policy, valid_for=3600, kinds=[1415])))
    store = storage_factory().witness_store
    try:
        worker = AutomaticWitness(settings, store, pq_backend=backend)
        worker.clock.sample = lambda: (int(time.time() * 1000) + 3000, 10 if mode == 'bounded' else None)
        subject = pq_event(key, backend)
        digest = signed_event_digest(subject, pq_backend=backend)
        worker.accept(validate_event(subject, pq_backend=backend))
        # The stored observation survives a worker restart without a PQ signing key.
        worker = AutomaticWitness(settings, store, pq_backend=backend)
        worker.clock.sample = lambda: (int(time.time() * 1000) + 3000, 10 if mode == 'bounded' else None)
        worker.issue(digest)
        receipt = json.loads(store.witness_rows(digest)[0]['receipt'])
        body = verify_receipt(receipt, subject, pq_backend=backend)
        assert body['schema_version'] == 5
        assert body['receipt_profile'] == 'nostr-schnorr-secp256k1-v1'
        assert body['subject_profile'] == PQ_PROFILES[key.algorithm]
        assert body['witness_service_pubkey'] == receipt['pubkey']
        assert body['clock_mode'] == mode
        assert not any(tag[0] == 'alg' for tag in receipt['tags'])
        assert worker.status(digest)['state'] == 'issued'
        for field, wrong in [('subject_profile', 'nostr-schnorr-secp256k1-v1'),
                             ('receipt_profile', PQ_PROFILES[key.algorithm]),
                             ('witness_service_pubkey', '00' * 32),
                             ('signed_event_digest', '00' * 32),
                             ('clock_mode', 'unknown')]:
            bad = Event(kind=1418, created_at=receipt['created_at'], tags=receipt['tags'],
                        content=canonical_json({**body, field: wrong}))
            bad.sign(Keys(priv_k=settings.service_nsec))
            with pytest.raises(CommissioningError):
                verify_receipt(bad.data(), subject, pq_backend=backend)
        with pytest.raises(CommissioningError):
            verify_pq_policy_binding(receipt, subject, policy=policy.read_text(),
                service_pubkey=receipt['pubkey'], pq_backend=backend)
        invalid = {**subject, 'sig': '00' * (len(subject['sig']) // 2)}
        with pytest.raises(EventValidationError):
            verify_receipt(receipt, invalid, pq_backend=backend)
    finally:
        store.close()


@pytest.mark.parametrize('subject_algorithm', ['ML-DSA-44', 'SLH-DSA-SHA2-128f'])
def test_remote_runner_against_local_app(tmp_path, backend, monkeypatch, subject_algorithm):
    from contextlib import contextmanager, nullcontext
    import test_remote_pq as remote

    path = tmp_path / 'remote-witness.json'
    generate_witness_key(path, backend, algorithm='ML-DSA-44')
    witness_key = load_witness_key(path, backend)
    settings = replace(settings_for(tmp_path), witness_enabled=True, witness_clock_mode='system',
                       pq_enabled=True, pq_liboqs_path=Path('/test'), pq_witness_key_file=path)
    complete_service(settings)
    policy = tmp_path / 'remote-policy.txt'
    policy.write_text(POLICY_PROFILE + '\n' + POLICY_KEY + witness_key.public_key
                      + '\nSpurline-Clock-Profile: system-v1\n')
    authority = WitnessAuthorization(settings)
    authority.authorize(signed_authorization(authority.request(policy, valid_for=3600, kinds=[1415])))
    monkeypatch.setattr('spurline.main.load_backend', lambda path: backend)
    monkeypatch.setattr(remote, 'load_backend', lambda path: backend)
    monkeypatch.setenv('SPURLINE_TEST_REMOTE_URL', 'http://testserver')
    monkeypatch.setenv('SPURLINE_TEST_LIBOQS_PATH', '/test')
    monkeypatch.setenv('SPURLINE_TEST_REMOTE_ALGORITHM', subject_algorithm)
    with TestClient(create_app(settings)) as client:
        @contextmanager
        def connect(*args, **kwargs):
            with client.websocket_connect('/') as ws:
                yield SimpleNamespace(send=ws.send_text, recv=lambda timeout: ws.receive_text())

        monkeypatch.setattr(remote, 'connect', connect)
        monkeypatch.setattr(remote.httpx, 'Client', lambda **kwargs: nullcontext(client))
        remote.test_remote_pq_round_trip()


def test_validation_and_pqrelay_wire(key, backend):
    data = pq_event(key, backend)
    assert Event.load(data).calculate_id() == data['id']
    assert validate_event(data, pq_backend=backend).pubkey == key.public_key
    with pytest.raises(EventValidationError):
        validate_event(data)
    with pytest.raises(EventValidationError):
        validate_event(data, pq_backend=backend, verify_signature=False)
    for changes in ({'content': 'tampered'}, {'sig': '00' * 2420}, {'sig': '00' * 64},
                    {'created_at': True}, {'kind': 65536}, {'pubkey': 'aa' * 897},
                    {'pubkey': data['pubkey'].upper()}, {'sig': data['sig'].upper()},
                    {'id': data['id'].upper()}, {'tags': [['p', 'changed']]}):
        with pytest.raises(EventValidationError):
            validate_event(dict(data, **changes), pq_backend=backend)
    # A genuine signature over a supplied but incorrect event ID is still invalid.
    incorrect_id = dict(data, id='01' * 32)
    signer = backend.for_algorithm(key.algorithm)
    incorrect_id['sig'] = signer.sign(bytes.fromhex(incorrect_id['id']), key.secret_key, context=b'').hex()
    with pytest.raises(EventValidationError, match='id does not match'):
        validate_event(incorrect_id, pq_backend=backend)
    hex_signed = dict(data, sig=signer.sign(data['id'].encode(), key.secret_key, context=b'').hex())
    with pytest.raises(EventValidationError):
        validate_event(hex_signed, pq_backend=backend)
    if not isinstance(backend, WiringBackend):
        contextual = dict(data, sig=signer.sign(bytes.fromhex(data['id']), key.secret_key, context=b'wrong').hex())
        with pytest.raises(EventValidationError):
            validate_event(contextual, pq_backend=backend)


def test_native_cross_implementation(key, backend):
    source = os.getenv('SPURLINE_TEST_PQRELAY_SOURCE')
    if isinstance(backend, WiringBackend) or not source:
        pytest.skip('Native backend and SPURLINE_TEST_PQRELAY_SOURCE required')
    code = '''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from nqsafe import PQEvent, get_backend
from stroma.event_algorithms import select_algorithm
data = json.load(sys.stdin)
assert PQEvent.load(data).is_valid()
algorithm = select_algorithm(data['pubkey'], data['tags'])
keys = get_backend(algorithm).generate_signing_keypair()
tags = [] if algorithm == 'ML-DSA-44' else [['alg', algorithm]]
event = PQEvent(kind=1415, content="from pqrelay", pub_key=keys.public_key.hex(), tags=tags)
event.sign(keys.secret_key.hex())
print(json.dumps(event.data()))
'''
    result = subprocess.run([os.getenv('SPURLINE_TEST_PQRELAY_PYTHON', sys.executable),
        '-c', code, str(Path(source) / 'app')], input=json.dumps(pq_event(key, backend)),
        text=True, capture_output=True, check=True, timeout=30,
        env=dict(os.environ, PQRELAY_LIBOQS_PATH=os.environ['SPURLINE_TEST_LIBOQS_PATH']))
    event = json.loads(result.stdout)
    assert validate_event(event, pq_backend=backend).id == event['id']


def test_key_file_protection(tmp_path, backend):
    path = tmp_path / 'key.json'
    public = generate_witness_key(path, backend)
    assert 'secret_key' not in public
    assert public['profile'] == PQ_PROFILES['SLH-DSA-SHA2-128s']
    assert len(public['public_key']) == 66 and public['public_key'].startswith('00')
    with pytest.raises(FileExistsError):
        generate_witness_key(path, backend)
    path.chmod(0o644)
    with pytest.raises(ValueError, match='private'):
        load_witness_key(path, backend)
    path.chmod(0o600)
    data = json.loads(path.read_text())
    data['public_key'] = 'ff' * 32
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='do not match'):
        load_witness_key(path, backend)


@pytest.mark.parametrize('algorithm', ['SLH-DSA-SHA2-128s', 'SLH-DSA-SHA2-128f',
                                     'SLH-DSA-SHAKE-128s', 'SLH-DSA-SHAKE-128f'])
def test_witness_wire_key_and_policy_upgrade(tmp_path, backend, algorithm):
    path = tmp_path / 'witness.json'
    output = generate_witness_key(path, backend, algorithm=algorithm)
    original = path.read_bytes()
    key = load_witness_key(path, backend)
    assert len(key.raw_public_key) == 64
    assert output['public_key'] == key.public_key == '00' + key.raw_public_key
    policy = f'Spurline-Receipt-Profile: {algorithm.lower()}-v4\n'
    assert not policy_allows_key(policy + POLICY_KEY + key.raw_public_key, key.public_key, algorithm)
    assert policy_allows_key(policy + POLICY_KEY + key.public_key, key.public_key, algorithm)
    event = pq_event(key, backend)
    assert event['pubkey'] == key.public_key
    assert event['tags'][-1] == ['alg', algorithm]
    assert validate_event(event, pq_backend=backend).id == event['id']
    assert path.read_bytes() == original


def test_pq_roundtrip_and_author_matching(tmp_path, monkeypatch, key, backend):
    from spurline.namespaces import author_reference
    monkeypatch.setattr('spurline.main.load_backend', lambda path: backend)
    settings = Settings(database_path=tmp_path / 'relay.db', pq_enabled=True, pq_liboqs_path=Path('/test'))
    data = pq_event(key, backend)
    with TestClient(create_app(settings)) as client:
        with client.websocket_connect('/') as ws:
            reference = author_reference(key.algorithm, key.public_key)
            ws.send_json(['REQ', 'live', {'authors': [reference]}])
            assert ws.receive_json() == ['EOSE', 'live']
            ws.send_json(['EVENT', data])
            assert ws.receive_json()[2] is True
            assert ws.receive_json() == ['EVENT', 'live', data]
            ws.send_json(['REQ', 'stored', {'authors': [reference]}])
            assert ws.receive_json() == ['EVENT', 'stored', data]
            assert ws.receive_json() == ['EOSE', 'stored']
            short_key = key.public_key[:64] if len(key.public_key) > 64 else ('0' if key.public_key[0] != '0' else '1') + key.public_key[1:]
            ws.send_json(['REQ', 'short', {'authors': [short_key]}])
            assert ws.receive_json() == ['EOSE', 'short']
            assert not matches_filter(validate_event(data, pq_backend=backend), {'authors': [short_key]})
        assert client.get('/info').json()['post_quantum']['enabled']


@pytest.mark.parametrize('mode', ['bounded', 'operational', 'system'])
@pytest.mark.parametrize('algorithm', ['ML-DSA-44', 'ML-DSA-65', 'ML-DSA-87', 'SLH-DSA-SHA2-128s', 'SLH-DSA-SHA2-128f', 'SLH-DSA-SHAKE-256f'])
def test_pq_witness_receipts(tmp_path, backend, mode, algorithm, monkeypatch, storage_factory, subject_kind=1415):
    path = tmp_path / 'witness.json'
    generate_witness_key(path, backend, algorithm=algorithm)
    key = load_witness_key(path, backend)
    settings = replace(settings_for(tmp_path), witness_enabled=True, witness_clock_mode=mode,
                       witness_kinds=(subject_kind,), witness_algorithm=algorithm,
                       witness_clock_file=tmp_path / 'clock.json', pq_enabled=True,
                       pq_liboqs_path=Path('/test'), pq_witness_key_file=path)
    complete_service(settings)
    policy = tmp_path / 'policy.txt'
    text = f'Spurline-Receipt-Profile: {algorithm.lower()}-v4\n' + POLICY_KEY + key.public_key + '\n'
    if mode != 'bounded':
        text += f'Spurline-Clock-Profile: {mode}-v1\n'
    policy.write_text(text)
    authority = WitnessAuthorization(settings)
    authority.authorize(signed_authorization(authority.request(policy, valid_for=3600, kinds=[subject_kind])))
    store = storage_factory().witness_store
    worker = AutomaticWitness(settings, store, pq_backend=backend)
    worker.clock.sample = lambda: (int(time.time() * 1000) + 3000, 10 if mode == 'bounded' else None)
    try:
        for is_pq in (False, True):
            classical = Event(kind=subject_kind, content='classical', created_at=int(time.time()) - 10)
            classical.sign(Keys())
            subject = pq_event(key, backend, kind=subject_kind) if is_pq else classical.data()
            event = validate_event(subject, pq_backend=backend)
            digest = signed_event_digest(subject, pq_backend=backend)
            assert worker.accept(event)
            worker.issue(digest)
            receipt = json.loads(store.witness_rows(digest)[0]['receipt'])
            body = verify_pq_policy_binding(receipt, subject, policy=text,
                service_pubkey=Keys(priv_k=settings.service_nsec).public_key_hex(), pq_backend=backend)
            assert body['schema_version'] == 4
            assert body['clock_mode'] == mode
            assert body['subject_profile'] == (PQ_PROFILES[algorithm] if is_pq else 'nostr-schnorr-secp256k1-v1')
            assert body['receipt_profile'] == PQ_PROFILES[algorithm]
            worker.issue(digest)
            assert json.loads(store.witness_rows(digest)[0]['receipt']) == receipt
            with pytest.raises(ValueError):
                verify_pq_policy_binding(receipt, subject, policy=text + 'changed',
                    service_pubkey=body['witness_service_pubkey'], pq_backend=backend)
            changed_body = dict(body, schema_version=1)
            forged = sign_event(dict(kind=1418, created_at=receipt['created_at'],
                tags=receipt['tags'], content=json.dumps(changed_body, sort_keys=True, separators=(',', ':'))), key, backend)
            with pytest.raises(ValueError):
                verify_receipt(forged, subject, pq_backend=backend)
        monkeypatch.setattr('spurline.main.load_backend', lambda path: backend)
        monkeypatch.setattr('spurline.automatic_witness.WitnessClock.sample', lambda self: worker.clock.sample())
        live = pq_event(key, backend, content='live-receipt', kind=subject_kind)
        with TestClient(create_app(settings, store=storage_factory())) as client:
            with client.websocket_connect('/') as ws:
                ws.send_json(['REQ', 'receipt', {'kinds': [1418], '#e': [live['id']]}])
                assert ws.receive_json() == ['EOSE', 'receipt']
                ws.send_json(['EVENT', live])
                assert ws.receive_json()[2] is True
                response = ws.receive_json()
                assert response[:2] == ['EVENT', 'receipt']
                assert verify_receipt(response[2], live, pq_backend=backend)['schema_version'] == 4
        pending = pq_event(key, backend, content='pending-rotation', kind=subject_kind)
        worker.accept(validate_event(pending, pq_backend=backend))
        other_path = tmp_path / 'replacement.json'
        generate_witness_key(other_path, backend)
        worker.pq_key = load_witness_key(other_path, backend)
        digest = signed_event_digest(pending, pq_backend=backend)
        worker.issue(digest)
        assert worker.status(digest)['state'] == 'unavailable'
        unapproved = pq_event(key, backend, content='unapproved-key', kind=subject_kind)
        worker.accept(validate_event(unapproved, pq_backend=backend))
        assert worker.status(signed_event_digest(unapproved, pq_backend=backend))['state'] == 'not-observed'
        worker.pq_key = key
        authority.control('suspend', 'test')
        blocked = pq_event(key, backend, content='suspended', kind=subject_kind)
        worker.accept(validate_event(blocked, pq_backend=backend))
        assert worker.status(signed_event_digest(blocked, pq_backend=backend))['state'] == 'not-observed'
    finally:
        store.close()


def test_pq_configuration_is_explicit():
    with pytest.raises(ValueError):
        Settings(pq_enabled=True)
    with pytest.raises(ValueError):
        Settings(pq_enabled=True, pq_liboqs_path=Path('/test'), verify_signatures=False)
    with pytest.raises(ValueError):
        Settings(pq_witness_key_file=Path('/test'))


def test_public_nip_vector(backend):
    if isinstance(backend, WiringBackend):
        pytest.skip('Public ML-DSA vector requires the native backend')
    fixture = json.loads((Path(__file__).parent / 'fixtures/nip-pq-event.json').read_text())
    event = fixture['event']
    assert canonical_event_payload(event) == fixture['canonical_serialization']
    # Preserve the published experimental vector, but do not admit its now
    # forbidden untagged ML-DSA wire encoding as a current NIP-PQ event.
    with pytest.raises(EventValidationError):
        validate_event(event, pq_backend=backend)


def test_classical_startup_does_not_load_pq(tmp_path, monkeypatch):
    def forbidden(path):
        pytest.fail('Classical startup must not load liboqs')
    monkeypatch.setattr('spurline.main.load_backend', forbidden)
    with TestClient(create_app(Settings(database_path=tmp_path / 'relay.db'))) as client:
        assert client.get('/info').json()['post_quantum']['enabled'] is False


def test_message_and_subscription_limits(tmp_path):
    from starlette.websockets import WebSocketDisconnect
    app = create_app(Settings(database_path=tmp_path / 'relay.db', max_message_bytes=16384))
    with TestClient(app) as client:
        with client.websocket_connect('/') as ws:
            for i in range(64):
                ws.send_json(['REQ', str(i), {}])
                assert ws.receive_json() == ['EOSE', str(i)]
            ws.send_json(['REQ', 'overflow', {}])
            assert ws.receive_json()[0] == 'CLOSED'
            ws.send_json(['CLOSE', '0'])
            ws.send_json(['REQ', 'replacement', {}])
            assert ws.receive_json() == ['EOSE', 'replacement']
            ws.send_text('x' * 16385)
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 1009


def test_verification_admission_is_bounded(tmp_path, monkeypatch):
    import asyncio
    import threading
    from unittest.mock import AsyncMock
    from spurline.main import RelayService
    from spurline.storage import EventStorage
    release, entered = threading.Event(), threading.Event()
    event = Event(kind=1, content='test')
    event.sign(Keys())
    def slow_validate(*args, **kwargs):
        entered.set()
        release.wait(3)
        return validate_event(*args, **kwargs)
    monkeypatch.setattr('spurline.main.validate_event', slow_validate)
    async def run():
        store = AsyncMock(spec=EventStorage)
        store.save.return_value = True
        relay = RelayService(store, verification_concurrency=1, verification_queue_limit=0)
        first, second = AsyncMock(), AsyncMock()
        task = asyncio.create_task(relay._handle_event(first, ['EVENT', event.data()]))
        try:
            for _ in range(100):
                if entered.is_set():
                    break
                await asyncio.sleep(.005)
            assert entered.is_set()
            await relay._handle_event(second, ['EVENT', event.data()])
            response = second.send_json.call_args.args[0]
            assert response[2] is False and response[3].startswith('rate-limited:')
        finally:
            release.set()
            await task
    asyncio.run(run())
