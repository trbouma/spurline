import json
from dataclasses import replace
from pathlib import Path

import pytest

from spurline.automatic_witness import AutomaticWitness
from spurline.commissioning import CommissioningError
from spurline.config import Settings
from spurline.homepage import render_witness
from spurline.main import relay_info
from spurline.pq import generate_witness_key
from spurline.receipts import signed_event_digest, verify_receipt
from spurline.store import EventStore
from test_automatic_witness import runtime, subject
from test_commissioning import settings_for
from test_pq import backend
from test_pq import test_pq_witness_receipts as _pq_receipt_round_trip
from test_witness import configured, signed_authorization
from spurline.witness import WitnessAuthorization
from spurline.cli import build_parser, witness_command


def test_environment_selection(monkeypatch):
    monkeypatch.setenv('SPURLINE_WITNESS_ALGORITHM', 'classical')
    monkeypatch.setenv('SPURLINE_WITNESS_KINDS', '1417, 1,1415,1')
    settings = Settings.from_env()
    assert settings.witness_algorithm == 'classical'
    assert settings.witness_kinds == (1, 1415, 1417)


def test_default_witness_key_algorithm():
    args = build_parser().parse_args(['pq-keygen', '--file', 'key.json', '--liboqs-path', '/unused'])
    assert args.algorithm == 'SLH-DSA-SHA2-128s'


@pytest.mark.parametrize('action', ['request', 'renew'])
def test_cli_kind_defaults_and_override(monkeypatch, action):
    settings = Settings(witness_kinds=(1, 1417))
    monkeypatch.setattr(WitnessAuthorization, 'request', lambda self, policy, **kwargs: kwargs)
    args = ['service', 'witness', action, '--policy', 'policy.txt', '--until-revoked']
    default = witness_command(build_parser().parse_args(args), settings)
    assert default['kinds'] == [1, 1417]
    explicit = witness_command(build_parser().parse_args(args + ['--kind', '0', '--kind', '65535']), settings)
    assert explicit['kinds'] == [0, 65535]


@pytest.mark.parametrize('algorithm', ['classical', 'schnorr'])
def test_explicit_classical_signer(runtime, algorithm):
    worker, _, _ = runtime
    configured = AutomaticWitness(replace(worker.settings, witness_algorithm=algorithm), worker.store)
    assert configured.signing_algorithm == 'schnorr'
    event = subject(algorithm)
    digest = signed_event_digest(event.to_dict())
    configured.accept(event)
    configured.issue(digest)
    receipt = json.loads(configured.store.witness_rows(digest)[0]['receipt'])
    assert verify_receipt(receipt, event.to_dict())['subject_profile'] == 'nostr-schnorr-secp256k1-v1'


@pytest.mark.parametrize('value', ['', '1,', 'anything', '-1', '65536', '1418', '1,1418'])
def test_invalid_kind_configuration(monkeypatch, value):
    monkeypatch.setenv('SPURLINE_WITNESS_KINDS', value)
    with pytest.raises(ValueError):
        Settings.from_env()


@pytest.mark.parametrize('kinds', [(True,), (), (1415, 1415), (1418,)])
def test_invalid_programmatic_kinds(kinds):
    with pytest.raises(ValueError):
        Settings(witness_kinds=kinds)


def test_explicit_algorithm_configuration_fails_closed():
    for name in ('ML-DSA', 'SLH-DSA', 'unknown', 'ml-dsa-44'):
        with pytest.raises(ValueError):
            Settings(witness_algorithm=name)
    with pytest.raises(ValueError, match='requires SPURLINE_PQ_WITNESS_KEY_FILE'):
        Settings(witness_algorithm='ML-DSA-44')
    with pytest.raises(ValueError, match='to be unset'):
        Settings(witness_algorithm='classical', pq_witness_key_file=Path('/unused'))
    assert Settings().witness_algorithm == 'auto'
    assert Settings().witness_kinds == (1415, 1416)


@pytest.mark.parametrize('algorithm', ['ML-DSA-44', 'ML-DSA-65', 'SLH-DSA-SHA2-128f'])
def test_explicit_pq_selection_matches_key(tmp_path, backend, algorithm):
    key = tmp_path / 'key.json'
    generate_witness_key(key, backend, algorithm=algorithm)
    settings = replace(settings_for(tmp_path), witness_enabled=True, witness_clock_mode='system',
        pq_enabled=True, pq_liboqs_path=Path('/unused'), pq_witness_key_file=key,
        witness_algorithm=algorithm)
    store = EventStore(settings.database_path)
    try:
        assert AutomaticWitness(settings, store, pq_backend=backend).signing_algorithm == algorithm
        assert AutomaticWitness(replace(settings, witness_algorithm='auto'), store,
                                pq_backend=backend).signing_algorithm == algorithm
        other = 'ML-DSA-87' if algorithm != 'ML-DSA-87' else 'ML-DSA-44'
        with pytest.raises(ValueError, match='does not match'):
            AutomaticWitness(replace(settings, witness_algorithm=other), store, pq_backend=backend)
    finally:
        store.close()


@pytest.mark.parametrize('kinds', [[1418], [True], [-1], [65536], []])
def test_invalid_authorization_scope(configured, kinds):
    settings, policy = configured
    with pytest.raises(CommissioningError):
        WitnessAuthorization(settings).request(policy, valid_for=3600, kinds=kinds)


def test_new_kinds_require_both_local_selection_and_signed_grant(runtime, tmp_path):
    worker, authority, clock = runtime
    worker.settings = replace(worker.settings, witness_kinds=(1, 1415, 1417), witness_algorithm='classical')
    event = subject('not yet authorized', kind=1)
    worker.accept(event)
    assert worker.store.witness_rows(signed_event_digest(event.to_dict())) == []

    policy = tmp_path / 'extended-policy.txt'
    policy.write_text('Witness records of additional kinds')
    authority.authorize(signed_authorization(authority.request(policy, valid_for=3600,
        kinds=[0, 1, 1415, 1417], renew=True)))
    clock[0] += 1
    for kind in (1, 1417):
        event = subject('new authorized record', kind=kind)
        digest = signed_event_digest(event.to_dict())
        assert worker.accept(event)
        worker.issue(digest)
        row = worker.store.witness_rows(digest)[0]
        receipt = json.loads(row['receipt'])
        assert verify_receipt(receipt, event.to_dict())['event_id'] == event.id
    # Granted but locally unselected still does not issue a receipt.
    excluded = subject('locally unselected', kind=0)
    worker.accept(excluded)
    assert worker.store.witness_rows(signed_event_digest(excluded.to_dict())) == []
    info = relay_info(worker.settings, witness_algorithm=worker.signing_algorithm)['automatic_witness']
    assert info['configured_subject_kinds'] == [1, 1415, 1417]
    assert info['authorized_subject_kinds'] == [0, 1, 1415, 1417]
    assert info['eligible_subject_kinds'] == [1, 1415, 1417]
    assert info['signing_algorithm'] == 'schnorr'


def test_narrowed_scope_invalidates_pending_job(runtime):
    worker, _, _ = runtime
    event = subject()
    digest = signed_event_digest(event.to_dict())
    worker.accept(event)
    restarted = AutomaticWitness(replace(worker.settings, witness_kinds=(1416,)), worker.store)
    restarted.issue(digest)
    assert restarted.status(digest)['state'] == 'unavailable'
    assert worker.store.query([{'kinds': [1418]}]) == []


@pytest.mark.parametrize('algorithm', ['ML-DSA-44', 'SLH-DSA-SHA2-128f'])
def test_pq_receipts_for_extended_kind(tmp_path, backend, monkeypatch, algorithm, storage_factory):
    _pq_receipt_round_trip(tmp_path, backend, 'system', algorithm, monkeypatch, storage_factory, subject_kind=1417)


def test_homepage_distinguishes_local_and_signed_scope():
    html = render_witness({'state': 'authorized', 'witnessing_permitted': True,
        'subject_kinds': [1415, 1416]}, enabled=True, configured_kinds=(1416, 1417),
        signing_algorithm='schnorr', policy_matches=True)
    assert 'Configured subject kinds</dt><dd>1416, 1417' in html
    assert 'Authorized subject kinds</dt><dd>1415, 1416' in html
    assert 'Effective subject kinds</dt><dd>1416' in html
    assert 'Loaded signing algorithm</dt><dd>schnorr' in html
    assert 'Authorized but not selected</dt><dd>1415' in html
    assert 'Selected but not authorized</dt><dd>1417' in html


@pytest.mark.parametrize('state,enabled,matching', [
    ('revoked', True, True), ('authorized', False, True), ('authorized', True, False)])
def test_homepage_does_not_advertise_blocked_scope(state, enabled, matching):
    html = render_witness({'state': state, 'witnessing_permitted': True,
        'subject_kinds': [1415], 'evidence': {'policy':
        'Spurline-Receipt-Profile: slh-dsa-sha2-128f-v4'}},
        enabled=enabled, policy_matches=matching, configured_kinds=(1415,),
        signing_algorithm='ML-DSA-44', configured_algorithm='ML-DSA-44')
    assert 'Authorized signing profile</dt><dd>slh-dsa-sha2-128f-v4' in html
    assert 'Configured algorithm</dt><dd>ML-DSA-44' in html
    assert 'Effective subject kinds</dt><dd>None' in html
    assert 'Issuance configuration</dt><dd>Not ready' in html
