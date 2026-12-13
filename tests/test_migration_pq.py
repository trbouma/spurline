import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from spurline.automatic_witness import AutomaticWitness
from spurline.events import validate_event
from spurline.migration import migrate, snapshot, MigrationError
from spurline.pq import PQ_PROFILES
from spurline.receipts import signed_event_digest
from spurline.store import EventStore
from spurline.witness import WitnessAuthorization
from test_commissioning import settings_for, complete_service
from test_witness import signed_authorization
from test_pq import backend, key, pq_event


def test_pq_event_receipt_and_pending_job_migration(tmp_path, postgres_url, backend, key):
    keyfile = tmp_path / 'witness.json'
    keyfile.write_text(json.dumps({'profile': PQ_PROFILES[key.algorithm],
                                  'public_key': key.raw_public_key, 'secret_key': key.secret_key.hex()}))
    keyfile.chmod(0o600)
    settings = replace(settings_for(tmp_path), witness_enabled=True, witness_clock_mode='system',
                       witness_algorithm=key.algorithm, pq_enabled=True, pq_liboqs_path=Path('/unused'),
                       pq_witness_key_file=keyfile)
    complete_service(settings)
    policy = tmp_path / 'policy.txt'
    policy.write_text(f'Spurline-Receipt-Profile: {key.algorithm.lower()}-v4\n'
                      f'Spurline-Receipt-Public-Key: {key.public_key}\nSpurline-Clock-Profile: system-v1\n')
    authority = WitnessAuthorization(settings)
    authority.authorize(signed_authorization(authority.request(policy, valid_for=3600, kinds=[1415])))
    store = EventStore(settings.database_path)
    try:
        worker = AutomaticWitness(settings, store, pq_backend=backend)
        worker.clock.sample = lambda: (int(time.time()*1000)+3000, None)
        subject = pq_event(key, backend)
        worker.accept(validate_event(subject, pq_backend=backend))
        worker.issue(signed_event_digest(subject, pq_backend=backend))
        worker.accept(validate_event(pq_event(key, backend, content='pending'), pq_backend=backend))
        path = tmp_path / 'snapshot.db'
        snapshot(settings.database_path, path)
    finally:
        store.close()
    with pytest.raises(MigrationError, match='verification failed'):
        migrate(path, postgres_url, import_data=True)
    result = migrate(path, postgres_url, import_data=True, backend=backend)
    assert result['events'] == 3 and result['jobs'] == 2
    assert migrate(path, postgres_url, import_data=False, backend=backend)['status'] == 'matched'
