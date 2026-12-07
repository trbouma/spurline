"""Opt-in remote smoke test. Publishes one permanent public test record.

Checks deployment behavior and advertised policy, not independent operator trust
or the completeness of the relay's disclosed authorization/revocation history.
"""

import hashlib
import json
import math
import os
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from websockets.sync.client import connect

from spurline.events import validate_event
from spurline.pq import WitnessKey, load_backend, sign_event
from spurline.receipts import signed_event_digest, verify_pq_policy_binding


def check_configuration(info, authorization):
    checks = [
        (info.get('post_quantum', {}).get('enabled') is True,
         'Enable SPURLINE_PQ_ENABLED with the runtime-pq image.'),
        (info.get('post_quantum', {}).get('witness_signing') is True,
         'Configure SPURLINE_PQ_WITNESS_KEY_FILE and approve its public key in the policy.'),
        (info.get('automatic_witness', {}).get('configured') is True,
         'Enable automatic witnessing.'),
        (authorization.get('state') == 'authorized'
         and authorization.get('witnessing_permitted') is True,
         'Witness authorization is absent, expired, revoked, or suspended.'),
        (1415 in authorization.get('subject_kinds', []),
         'Witness authorization must include kind 1415.'),
        (bool(authorization.get('evidence', {}).get('policy')),
         'The public witness policy is missing.'),
    ]
    errors = [message for valid, message in checks if not valid]
    if errors:
        raise ValueError('PQ preflight failed before publication:\n' + '\n'.join(errors))


def test_remote_pq_round_trip():
    target = os.getenv('SPURLINE_TEST_REMOTE_URL')
    if not target:
        pytest.skip('Set SPURLINE_TEST_REMOTE_URL to opt in to public record publication')
    target = target.rstrip('/')
    url = urlsplit(target)
    assert url.scheme in ('https', 'http') and url.netloc and not url.query and not url.fragment
    assert not url.username and not url.password, 'Do not embed credentials in the URL'
    timeout = float(os.getenv('SPURLINE_TEST_REMOTE_TIMEOUT', '60'))
    assert math.isfinite(timeout) and timeout > 0
    algorithm = os.getenv('SPURLINE_TEST_REMOTE_ALGORITHM', 'ML-DSA-44')
    assert algorithm in ('ML-DSA-44', 'ML-DSA-65', 'ML-DSA-87')
    with httpx.Client(timeout=min(timeout, 15)) as client:
        def get(path):
            response = client.get(target + path)
            response.raise_for_status()
            return response.json()

        info = get('/info')
        authorization = get('/v1/witness-authorization')
        check_configuration(info, authorization)
        evidence = authorization['evidence']
        request = evidence['request']
        grant = evidence['authorization']
        validate_event(request)
        validate_event(grant)
        request_body = json.loads(request['content'])
        grant_body = json.loads(grant['content'])
        policy = evidence['policy']
        policy_hash = hashlib.sha256(policy.encode()).hexdigest()
        assert grant['id'] == authorization['authorization_event_id']
        assert grant_body['request_event_id'] == request['id']
        assert grant['pubkey'] == request_body['requested_operator']
        assert grant_body['service'] == request_body['service']
        assert grant_body['service']['pubkey'] == request['pubkey']
        assert grant_body['policy_sha256'] == request_body['policy_sha256'] == policy_hash
        assert grant_body['not_before'] <= time.time()
        if grant_body['not_after'] is None:
            assert grant_body['schema_version'] == 3 and grant_body['validity'] == 'until-revoked'
        else:
            assert time.time() < grant_body['not_after']
        assert 1415 in grant_body['subject_kinds']
        print('PASS: advertised PQ configuration and signed policy authorization')

        library = os.getenv('SPURLINE_TEST_LIBOQS_PATH')
        assert library, 'Set SPURLINE_TEST_LIBOQS_PATH to your trusted native liboqs library'
        backend = load_backend(library)
        signer = backend.for_algorithm(algorithm)
        pair = signer.generate_signing_keypair()
        key = WitnessKey(pair.public_key.hex(), pair.secret_key, algorithm)
        subject = sign_event(dict(kind=1415, created_at=int(time.time()),
            tags=[['t', 'spurline-remote-pq-test']],
            content='Disposable remote PQ test ' + uuid4().hex), key, backend)
        digest = signed_event_digest(subject, pq_backend=backend)
        websocket = ('wss' if url.scheme == 'https' else 'ws') + '://' + url.netloc + (url.path or '/')
        accepted = retrieved = False
        receipt = None
        try:
            with connect(websocket, open_timeout=timeout, close_timeout=5, max_size=1048576) as ws:
                deadline = time.monotonic() + timeout
                ws.send(json.dumps(['REQ', 'receipt', {'kinds': [1418], '#e': [subject['id']]}]))
                ws.send(json.dumps(['EVENT', subject]))
                print(f'Published test event: {subject["id"]}')
                while not (accepted and retrieved and receipt):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('Remote PQ round trip timed out')
                    message = json.loads(ws.recv(timeout=remaining))
                    if message[0] == 'OK' and message[1] == subject['id']:
                        assert message[2] is True, f'Relay rejected record: {message}'
                        accepted = True
                        ws.send(json.dumps(['REQ', 'record', {'ids': [subject['id']]}]))
                    elif message[0] == 'CLOSED':
                        pytest.fail(f'Relay closed subscription: {message}')
                    elif message[0] == 'EVENT' and message[1] == 'record':
                        assert message[2] == subject, 'Retrieved record differs from published record'
                        validate_event(message[2], pq_backend=backend)
                        retrieved = True
                    elif message[0] == 'EVENT' and message[1] == 'receipt':
                        body = verify_pq_policy_binding(message[2], subject, policy=policy,
                            service_pubkey=request['pubkey'], pq_backend=backend)
                        assert body['authorization_event_id'] == grant['id']
                        receipt = message[2]
                print(f'PASS: {algorithm} accepted and retrieved; PQ receipt {receipt["id"]} verified')
        finally:
            # Diagnostic failure must not hide the original test failure.
            try:
                print('Witness status:', json.dumps(get('/v1/witness-status/' + digest)))
            except Exception as exc:
                print('Witness status unavailable:', str(exc))


@pytest.mark.parametrize('missing', ['pq', 'key', 'worker', 'authorization', 'kind', 'policy'])
def test_remote_preflight_rejects_incomplete_configuration(missing):
    info = {'post_quantum': {'enabled': True, 'witness_signing': True},
            'automatic_witness': {'configured': True}}
    authorization = {'state': 'authorized', 'witnessing_permitted': True,
                     'subject_kinds': [1415], 'evidence': {'policy': 'test'}}
    check_configuration(info, authorization)
    if missing == 'pq':
        info['post_quantum']['enabled'] = False
    elif missing == 'key':
        info['post_quantum']['witness_signing'] = False
    elif missing == 'worker':
        info['automatic_witness']['configured'] = False
    elif missing == 'authorization':
        authorization['state'] = 'expired'
    elif missing == 'kind':
        authorization['subject_kinds'] = [1416]
    else:
        authorization['evidence'] = {}
    with pytest.raises(ValueError, match='before publication'):
        check_configuration(info, authorization)
