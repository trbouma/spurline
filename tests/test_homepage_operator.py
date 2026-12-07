import json

from fastapi.testclient import TestClient
from stroma import Event, Keys

from spurline.main import create_app
from spurline.homepage import safe_profile_url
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
        assert 'Commissioned relay' in html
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
    save_profile(settings, {'name': 'Not authorized'})
    with TestClient(create_app(settings)) as client:
        html = client.get('/', headers={'accept': 'text/html'}).text
        assert 'Commissioned relay' not in html
        assert 'Not authorized' not in html


def test_missing_and_invalid_profiles_leave_commissioning_visible(tmp_path):
    settings = settings_for(tmp_path)
    complete_service(settings)
    with TestClient(create_app(settings)) as client:
        assert 'No public profile' in client.get('/', headers={'accept': 'text/html'}).text
    save_profile(settings, {'name': 'Forged'}, invalid=True)
    with TestClient(create_app(settings)) as client:
        html = client.get('/', headers={'accept': 'text/html'}).text
        assert 'Commissioned relay' in html and 'Forged' not in html
        assert 'No public profile' in html


def test_profile_urls_are_https_only():
    for url in ['javascript:alert(1)', 'data:image/svg+xml,x', '//example.com/a',
                'https://user:password@example.com/a', 'https://example.com/\nfoo',
                'https://example.com\\evil', 'https://[bad']:
        assert safe_profile_url(url) is None
    assert safe_profile_url('https://example.com/?a=1&b=2') == 'https://example.com/?a=1&amp;b=2'
