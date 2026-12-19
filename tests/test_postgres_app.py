from dataclasses import replace
from urllib.parse import urlencode, quote

import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from stroma import Event, Keys

from spurline.config import Settings
from spurline.main import create_app
from spurline.postgres import PostgreSQLStorage


def test_configured_postgres_publication_and_restart(postgres_url, tmp_path):
    # The fixture adds a private search_path via libpq options. Convert its
    # conninfo to a URL to exercise the actual environment-selected app factory.
    parts = conninfo_to_dict(postgres_url)
    host = parts.pop('host', 'localhost')
    port = parts.pop('port', '5432')
    database = parts.pop('dbname', 'postgres')
    # Query parameters preserve Unix socket directories and IPv6 hosts.
    url = 'postgresql:///' + quote(database, safe='') + '?' + urlencode(
        dict(parts, host=host, port=port), quote_via=quote
    )
    settings = Settings(database_path=tmp_path / 'admin.sqlite3', database_url=url)
    event = Event(kind=1, content='PostgreSQL application round trip', tags=[])
    event.sign(Keys())
    raw = event.data()
    for attempt in range(2):
        app = create_app(settings)
        assert isinstance(app.state.store, PostgreSQLStorage)
        with TestClient(app) as client:
            assert client.get('/health').status_code == 200
            with client.websocket_connect('/') as ws:
                if attempt == 0:
                    ws.send_json(['EVENT', raw])
                    assert ws.receive_json()[:3] == ['OK', raw['id'], True]
                ws.send_json(['REQ', 'stored', {'authors': [raw['pubkey']]}])
                assert ws.receive_json() == ['EVENT', 'stored', raw]
                assert ws.receive_json() == ['EOSE', 'stored']
        assert app.state.store.witness_store.pool.closed


def test_database_environment_and_secret_redaction(monkeypatch):
    url = 'postgresql://relay:secret@localhost/relay'
    monkeypatch.setenv('SPURLINE_DATABASE_URL', url)
    monkeypatch.setenv('SPURLINE_POSTGRES_POOL_SIZE', '3')
    settings = Settings.from_env()
    assert settings.database_url == url
    assert settings.postgres_pool_size == 3
    assert 'secret' not in repr(settings)


@pytest.mark.parametrize('change', [
    {'database_url': 'sqlite:///test'}, {'postgres_pool_size': 0},
    {'postgres_pool_size': 65}, {'postgres_timeout_seconds': float('nan')},
    {'postgres_timeout_seconds': 0}, {'postgres_statement_timeout_ms': 0},
])
def test_invalid_postgres_settings(change):
    with pytest.raises(ValueError):
        replace(Settings(), **change)
