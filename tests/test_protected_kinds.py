import asyncio
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from stroma import Event, Keys

from spurline.access import CANARY_KIND, ReadScope
from spurline.config import Settings
from spurline.events import StoredEvent
from spurline.main import create_app

URL = 'wss://canary.example/'


def signed(key, kind=CANARY_KIND, *, stamp=None, tags=None, content='synthetic canary'):
    event = Event(kind=kind, content=content, tags=tags if tags is not None else [['d', 'canary']],
                  created_at=int(time.time()) if stamp is None else stamp)
    event.sign(key)
    return event.data()


def app_for(tmp_path):
    return create_app(Settings(database_path=tmp_path/'canary.sqlite3', public_url=URL,
                               protected_kinds=(CANARY_KIND,)))


def challenge(ws):
    frame = ws.receive_json()
    assert frame[0] == 'AUTH'
    return frame[1]


def authenticate(ws, key, nonce):
    proof = signed(key, 22242, tags=[['relay', URL], ['challenge', nonce]], content='')
    ws.send_json(['AUTH', proof])
    assert ws.receive_json() == ['OK', proof['id'], True, '']
    return proof


def query(ws, filters, sub='q'):
    ws.send_json(['REQ', sub, *filters])
    rows = []
    while True:
        frame = ws.receive_json()
        if frame[0] == 'EOSE':
            assert frame[1] == sub
            ws.send_json(['CLOSE', sub])
            return rows
        assert frame[:2] == ['EVENT', sub], frame
        rows.append(frame[2])


def publish(ws, event):
    ws.send_json(['EVENT', event])
    assert ws.receive_json()[:3] == ['OK', event['id'], True]


def test_canary_lifecycle_and_wallet_kinds_unchanged(tmp_path):
    app = app_for(tmp_path)
    a, b = Keys(), Keys()
    now = int(time.time())
    old = signed(a, stamp=now-2)
    newest = signed(a, stamp=now-1, content='updated')
    wallet = signed(a, 37375)
    public = signed(a, 1)
    with TestClient(app) as client:
        info = client.get('/', headers={'Accept':'application/nostr+json'}).json()
        assert info['limitation']['auth_required'] is False
        assert info['spurline_access']['protected_kinds'] == [
            {'kind':39991, 'read':'author', 'authentication':'nip42'}]
        assert 42 in info['supported_nips']
        with client.websocket_connect('/') as ws:
            nonce = challenge(ws)
            for event in [old, wallet, public]: publish(ws, event)
            ws.send_json(['REQ','denied',{'kinds':[CANARY_KIND]}])
            assert ws.receive_json() == ['CLOSED','denied','auth-required: protected kind requires author authentication']
            for filters in [[{}], [{'ids':[old['id']]}], [{'authors':[old['pubkey']]}],
                            [{'#d':['canary']}], [{'ids':[old['id']]}, {'kinds':[1]}],
                            [{'authors':[old['pubkey'][:10]], 'read_scope':'forged'}]]:
                assert old['id'] not in {e['id'] for e in query(ws, filters)}
            assert {e['id'] for e in query(ws,[{}])} == {wallet['id'],public['id']}
            authenticate(ws, b, nonce)
            assert query(ws,[{'kinds':[CANARY_KIND]}]) == []
            authenticate(ws, a, nonce)
            assert query(ws,[{'kinds':[CANARY_KIND]}]) == [old]
            publish(ws, newest)
            assert query(ws,[{'kinds':[CANARY_KIND]}]) == [newest]
            assert query(ws,[{'ids':[old['id']]}]) == []
            # Another author cannot delete A's canary.
            publish(ws, signed(b,5,tags=[['e',newest['id']]]))
            assert query(ws,[{'kinds':[CANARY_KIND]}]) == [newest]
            publish(ws, signed(a,5,tags=[['e',newest['id']]]))
            assert query(ws,[{'kinds':[CANARY_KIND]}]) == []
        with client.websocket_connect('/') as ws:
            assert challenge(ws) != nonce
            ws.send_json(['REQ','denied',{'kinds':[CANARY_KIND]}])
            assert ws.receive_json()[0] == 'CLOSED'
    assert not app.state.relay.authentication and not app.state.relay.read_scopes


def test_live_delivery_and_subscription_auth_snapshot(tmp_path):
    a, b = Keys(), Keys()
    with TestClient(app_for(tmp_path)) as client:
        with client.websocket_connect('/') as reader, client.websocket_connect('/') as writer:
            nonce = challenge(reader)
            challenge(writer)
            reader.send_json(['REQ','public-view',{}])
            assert reader.receive_json() == ['EOSE','public-view']
            authenticate(reader,a,nonce)
            # Authentication must not broaden an existing subscription.
            hidden = signed(a)
            publish(writer,hidden)
            marker = signed(b,1)
            publish(writer,marker)
            assert reader.receive_json() == ['EVENT','public-view',marker]
            reader.send_json(['CLOSE','public-view'])
            reader.send_json(['REQ','owner-view',{'kinds':[CANARY_KIND]}])
            assert reader.receive_json() == ['EVENT','owner-view',hidden]
            assert reader.receive_json() == ['EOSE','owner-view']
            publish(writer,signed(b))
            update = signed(a,stamp=int(time.time())+1,content='live update')
            publish(writer,update)
            assert reader.receive_json() == ['EVENT','owner-view',update]


@pytest.mark.parametrize('failure', ['signature','challenge','relay','stale','future','duplicate','wrongkind','pq'])
def test_invalid_auth_never_grants_access(tmp_path, failure):
    a = Keys()
    with TestClient(app_for(tmp_path)) as client, client.websocket_connect('/') as ws:
        nonce = challenge(ws)
        tags = [['relay', URL], ['challenge', nonce]]
        if failure == 'challenge': tags[1][1] = 'another connection'
        if failure == 'relay': tags[0][1] = 'wss://evil.example/'
        if failure == 'duplicate': tags.append(['challenge',nonce])
        proof = signed(a, 1 if failure=='wrongkind' else 22242, tags=tags,
                       stamp=int(time.time()) + (-600 if failure=='stale' else 600 if failure=='future' else 0))
        if failure == 'pq': proof['tags'].append(['alg','ML-DSA-44'])
        if failure == 'signature': proof['sig'] = '0'*128
        ws.send_json(['AUTH',proof])
        assert ws.receive_json()[:3] == ['OK',proof['id'],False]
        ws.send_json(['REQ','denied',{'kinds':[CANARY_KIND]}])
        assert ws.receive_json()[0] == 'CLOSED'


def test_auth_never_stored_and_replay_fails(tmp_path):
    app = app_for(tmp_path)
    a = Keys()
    with TestClient(app) as client:
        with client.websocket_connect('/') as ws:
            proof = authenticate(ws,a,challenge(ws))
            ws.send_json(['EVENT',proof])
            assert ws.receive_json()[:3] == ['OK',proof['id'],False]
            assert query(ws,[{'kinds':[22242]}]) == []
        with client.websocket_connect('/') as ws:
            challenge(ws)
            ws.send_json(['AUTH',proof])
            assert ws.receive_json()[:3] == ['OK',proof['id'],False]
        assert app.state.store.witness_store.query([{'kinds':[22242]}]) == []


def test_auth_limits_preserve_existing_identity(tmp_path):
    app = app_for(tmp_path)
    keys = [Keys() for _ in range(5)]
    with TestClient(app) as client, client.websocket_connect('/') as ws:
        nonce = challenge(ws)
        event = signed(keys[0])
        publish(ws, event)
        for key in keys[:4]:
            authenticate(ws, key, nonce)
        proof = signed(keys[4], 22242, tags=[['relay', URL], ['challenge', nonce]])
        ws.send_json(['AUTH', proof])
        assert ws.receive_json()[:3] == ['OK', proof['id'], False]
        assert query(ws, [{'kinds': [CANARY_KIND]}]) == [event]
        for _ in range(3):
            ws.send_json(['AUTH', {}])
            assert ws.receive_json()[2] is False
        ws.send_json(['AUTH', {}])
        assert ws.receive_json() == ['OK', '', False, 'rate-limited: AUTH attempt limit']
    assert not app.state.relay.authentication


def test_configuration_and_disabled_default(tmp_path):
    with pytest.raises(ValueError,match='proof kinds'): Settings(protected_kinds=(7375,),public_url=URL)
    with pytest.raises(ValueError,match='proof kinds'): Settings(protected_kinds=(7380,),public_url=URL)
    with pytest.raises(ValueError): Settings(protected_kinds=(39991,))
    with pytest.raises(ValueError): Settings(protected_kinds=(39991,),public_url=URL,verify_signatures=False)
    with pytest.raises(ValueError): Settings(protected_kinds=(39991,),public_url=URL,witness_kinds=(39991,))
    with TestClient(create_app(Settings(database_path=tmp_path/'off.db'))) as client:
        assert client.get('/info').json()['spurline_access']['enforcement'] == 'off'
        with client.websocket_connect('/') as ws:
            e = signed(Keys())
            publish(ws,e)  # No unsolicited AUTH when disabled.
            assert query(ws,[{'kinds':[39991]}]) == [e]


@pytest.mark.parametrize('protected_kind', [39991, 37375, 37376])
def test_visibility_before_limits_backend_contract(storage_factory, protected_kind):
    async def run():
        store = storage_factory()
        a,b = Keys(),Keys()
        own = StoredEvent.from_dict(signed(a,protected_kind,stamp=10))
        hidden = StoredEvent.from_dict(signed(b,protected_kind,stamp=20))
        public = StoredEvent.from_dict(signed(a,1,stamp=5))
        try:
            for e in [own,hidden,public]: await store.save(e)
            anonymous = ReadScope((protected_kind,))
            owner = ReadScope((protected_kind,),frozenset([a.public_key_hex()]))
            assert await store.query([{'limit':1}],read_scope=anonymous) == [public]
            assert await store.query([{'limit':1}],read_scope=owner) == [own]
            assert await store.query([{'ids':[hidden.id]}],read_scope=owner) == []
            assert await store.query([{'authors':[b.public_key_hex()[:8]]},{}],read_scope=owner) == [own,public]
        finally:
            await store.close()
    asyncio.run(run())


@pytest.mark.parametrize('kind', [37375, 37376])
def test_personal_records_opt_in_and_proofs_unaffected(tmp_path, kind):
    settings = Settings(database_path=tmp_path/'personal.db', public_url=URL,
                        protected_kinds=(37375, 37376, 39991))
    a, b = Keys(), Keys()
    event = signed(a, kind, stamp=int(time.time())-2)
    with TestClient(create_app(settings)) as client:
        info = client.get('/info').json()['spurline_access']
        assert {row['kind'] for row in info['protected_kinds']} == {37375,37376,39991}
        html = client.get('/', headers={'Accept': 'text/html'}).text
        for row in info['protected_kinds']:
            assert f"<strong>{row['kind']}</strong>" in html
        assert 'Stored events (unprotected kinds)' in html
        notice = 'Event counts for protected kinds are not disclosed.'
        assert notice in html and notice in client.get('/statistics').text
        with client.websocket_connect('/') as reader, client.websocket_connect('/') as writer:
            nonce = challenge(reader)
            challenge(writer)
            publish(writer, event)
            for proof_kind in (7375,7380):
                proof = signed(a, proof_kind)
                publish(writer, proof)
                assert query(reader, [{'ids':[proof['id']]}]) == [proof]
            for f in ({'ids':[event['id']]}, {'authors':[a.public_key_hex()]}, {'#d':['canary']}, {}):
                assert event['id'] not in {e['id'] for e in query(reader,[f])}
            reader.send_json(['REQ','denied',{'kinds':[kind]}])
            assert reader.receive_json()[0] == 'CLOSED'
            authenticate(reader,b,nonce)
            assert query(reader,[{'kinds':[kind]}]) == []
            authenticate(reader,a,nonce)
            assert query(reader,[{'kinds':[kind]}]) == [event]
            reader.send_json(['REQ','live',{'kinds':[kind]}])
            assert reader.receive_json() == ['EVENT','live',event]
            assert reader.receive_json() == ['EOSE','live']
            publish(writer,signed(Keys(),kind))
            updated = signed(a,kind,content='updated')
            publish(writer,updated)
            assert reader.receive_json() == ['EVENT','live',updated]
            reader.send_json(['CLOSE','live'])
            assert query(reader,[{'kinds':[kind]}]) == [updated]
            publish(writer,signed(a,5,tags=[['e',updated['id']]]))
            assert query(reader,[{'kinds':[kind]}]) == []
    assert Settings().protected_kinds == ()
