import json
import pytest

from fastapi.testclient import TestClient
from stroma import Event, Keys

from spurline.main import create_app
from spurline.homepage import safe_profile_url
from spurline.homepage import render_witness
from spurline.homepage import render_pq, render_homepage
from spurline.store import EventStore
from spurline.events import StoredEvent
from test_commissioning import settings_for, complete_service, OPERATOR_KEYS


def save_profile(settings, content, *, keys=OPERATOR_KEYS, timestamp=100, invalid=False):
    event = Event(kind=0, content=json.dumps(content), created_at=timestamp)
    event.sign(keys)
    data = event.data()
    if invalid:
        data['sig'] = '00' * 64
    store = EventStore(settings.database_path)
    try:
        store.save(StoredEvent.from_dict(data))
    finally:
        store.close()


def test_homepage_commissioned_operator_and_signed_profile(tmp_path):
    settings = settings_for(tmp_path)
    complete_service(settings)
    save_profile(settings, {'name': 'Old name'})
    save_profile(settings, {'display_name': 'Operator <name>', 'about': '<script>alert(1)</script>',
                           'picture': 'https://images.example/avatar.png',
                           'website': 'javascript:alert(1)'}, timestamp=200)
    save_profile(settings, {'name': 'Imposter'}, keys=Keys(), timestamp=300)
    with TestClient(create_app(settings)) as client:
        response = client.get('/', headers={'accept': 'text/html'})
        assert response.status_code == 200
        html = response.text
        assert 'Operator relationship verified' in html
        assert 'Operator authorization</h2>' in html
        assert 'View operator authorization evidence' in html
        assert 'acceptance of residual risk' in html
        assert 'Commissioned relay' not in html
        assert OPERATOR_KEYS.public_key_bech32() in html
        assert 'Operator &lt;name&gt;' in html
        assert '&lt;script&gt;' in html and '<script>alert(1)' not in html
        assert 'javascript:alert' not in html
        assert 'Old name' not in html and 'Imposter' not in html
        assert 'referrerpolicy="no-referrer"' in html
        assert 'Self-published Nostr profile' in html
        assert client.get('/').json()['service_identity']['state'] == 'commissioned'


def test_uncommissioned_does_not_claim_operator_authorization(tmp_path):
    settings = settings_for(tmp_path)
    save_profile(settings, {'name': 'Uncommissioned profile name'})
    with TestClient(create_app(settings)) as client:
        html = client.get('/', headers={'accept': 'text/html'}).text
        assert 'Operator relationship verified' not in html
        assert 'Operator authorization</h2>' not in html
        assert 'Uncommissioned profile name' not in html
        assert 'href="witness"' in html and 'No kinds are protected' in html
        assert 'No active PQ witness signing key' not in html
        html = client.get('/witness').text
        assert 'Authorization</dt><dd>Not authorized' in html
        assert 'PQ event verification</dt><dd>Disabled' in html
        assert 'No active PQ witness signing key is loaded' in html


def test_missing_and_invalid_profiles_leave_commissioning_visible(tmp_path):
    settings = settings_for(tmp_path)
    complete_service(settings)
    with TestClient(create_app(settings)) as client:
        assert 'No public profile' in client.get('/', headers={'accept': 'text/html'}).text
    save_profile(settings, {'name': 'Forged'}, invalid=True)
    with TestClient(create_app(settings)) as client:
        html = client.get('/', headers={'accept': 'text/html'}).text
        assert 'Operator relationship verified' in html and 'Forged' not in html
        assert 'No public profile' in html


def test_profile_urls_are_https_only():
    for url in ['javascript:alert(1)', 'data:image/svg+xml,x', '//example.com/a',
                'https://user:password@example.com/a', 'https://example.com/\nfoo',
                'https://example.com\\evil', 'https://[bad']:
        assert safe_profile_url(url) is None
    assert safe_profile_url('https://example.com/?a=1&b=2') == 'https://example.com/?a=1&amp;b=2'


def test_until_revoked_witness_summary():
    html = render_witness({'state': 'authorized', 'witnessing_permitted': True,
                          'validity': 'until-revoked', 'not_after': None,
                          'subject_kinds': [1415, 1416]},
                         enabled=True, pq_enabled=True, policy_matches=True)
    assert 'Authorized until revoked' in html
    assert 'PQ witnessing</dt><dd>Enabled' in html
    assert '1415, 1416' in html
    assert 'v1/witness-authorization' in html


@pytest.mark.parametrize('state', ['expired', 'revoked', 'suspended', 'pending', 'not-authorized'])
def test_inactive_witness_never_claims_pq_enabled(state):
    html = render_witness({'state': state, 'witnessing_permitted': False,
                          'validity': 'until-revoked', 'not_after': None},
                         enabled=True, pq_enabled=True, policy_matches=True)
    assert 'PQ witnessing</dt><dd>Enabled' not in html
    assert 'Authorized until revoked' not in html
    assert 'Configured; not issuing' in html


def test_timed_and_policy_mismatch_witness_summary():
    html = render_witness({'state': 'authorized', 'witnessing_permitted': True,
                          'validity': 'timed', 'not_after': 1796074275},
                         enabled=True, pq_enabled=True, policy_matches=False)
    assert '2026-11-30 21:31 UTC' in html
    assert 'Configured; not issuing' in html
    assert 'Not confirmed' in html
    assert 'PQ witnessing</dt><dd>Disabled' in render_witness({})


@pytest.mark.parametrize('algorithm,size', [('ML-DSA-44', 1312), ('ML-DSA-65', 1952), ('ML-DSA-87', 2592)])
def test_public_pq_signing_key_details(algorithm, size):
    import hashlib
    public = 'ab' * size
    html = render_pq(verification_enabled=True, public_key=public,
                     algorithm=algorithm, issuing=True)
    assert 'PQ event verification</dt><dd>Enabled' in html
    assert 'PQ witness receipt issuance</dt><dd>Enabled' in html
    assert algorithm in html
    assert f'{size:,} bytes' in html
    assert hashlib.sha256(bytes.fromhex(public)).hexdigest() in html
    assert f'<code>{public}</code>' in html
    assert 'View full public signing key' in html


@pytest.mark.parametrize('state,policy_matches,enabled,expected', [
    ('authorized', True, True, 'Enabled'),
    ('authorized', False, True, 'Not issuing'),
    ('revoked', True, True, 'Not issuing'),
    ('expired', True, True, 'Not issuing'),
    ('suspended', True, True, 'Not issuing'),
    ('authorized', True, False, 'Not issuing'),
])
def test_homepage_pq_issuance_requires_authorization(state, policy_matches, enabled, expected):
    html = render_homepage(info={'automatic_witness': {'clock_mode':'system', 'publication':'local',
        'receipt_version':1, 'pq_subject_receipt_version':5, 'status_url':'/test'}},
        witness_page=True, version='test', relay_url='ws://localhost', verify_signatures=True,
        supported_nips=[1], service_npub=None, service_fips_ipv6_address=None,
        service_management='local', service_state='commissioned',
        witness_status={'state': state, 'witnessing_permitted': True},
        witness_enabled=enabled, pq_witness_enabled=True, witness_policy_matches=policy_matches,
        pq_verification_enabled=True, pq_public_key='ab' * 1312, pq_algorithm='ML-DSA-44')
    assert f'PQ witness receipt issuance</dt><dd>{expected}' in html
    assert 'PQ event verification</dt><dd>Enabled' in html
