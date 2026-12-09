import os
from uuid import uuid4

import pytest

from spurline.storage import SQLiteStorage


@pytest.fixture
def postgres_url():
    url = os.getenv('SPURLINE_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('Set SPURLINE_TEST_POSTGRES_URL to a disposable PostgreSQL database')
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    schema = 'spurline_test_' + uuid4().hex
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    try:
        yield make_conninfo(url, options=f'-c search_path={schema}')
    finally:
        with psycopg.connect(url, autocommit=True) as db:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


@pytest.fixture(params=['sqlite', 'postgres'])
def storage_factory(request, tmp_path):
    instances = []
    if request.param == 'postgres':
        from spurline.postgres import PostgreSQLStorage
        url = request.getfixturevalue('postgres_url')
        def create():
            store = PostgreSQLStorage(url)
            instances.append(store)
            return store
    else:
        def create():
            store = SQLiteStorage(tmp_path / 'contract.sqlite3')
            instances.append(store)
            return store
    yield create
    for store in instances:
        store.witness_store.close()
