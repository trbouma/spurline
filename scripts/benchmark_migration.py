"""Disposable local-only migration benchmark; never point at production."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import tempfile
import time
import subprocess
from types import ModuleType
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from stroma import Event, Keys

from spurline.events import validate_event
from spurline import migration
from spurline.store import EventStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--events', type=int, default=2000)
    parser.add_argument('--baseline-ref', help='Run migration.py from a trusted local full commit SHA for comparison (no checkout changes).')
    args = parser.parse_args()
    if not 1 <= args.events <= 100000:
        parser.error('events must be 1..100000')
    implementation = migration
    if args.baseline_ref:
        if len(args.baseline_ref) != 40 or any(c not in '0123456789abcdef' for c in args.baseline_ref):
            parser.error('baseline-ref must be a trusted full local commit SHA')
        content = subprocess.run(['git', 'show', args.baseline_ref + ':src/spurline/migration.py'],
                                 cwd=Path(__file__).resolve().parents[1], check=True,
                                 capture_output=True, text=True).stdout
        implementation = ModuleType('spurline._benchmark_baseline')
        implementation.__package__ = 'spurline'
        exec(compile(content, '<baseline migration>', 'exec'), implementation.__dict__)
    url = os.environ['SPURLINE_TEST_POSTGRES_URL']
    if conninfo_to_dict(url).get('host') not in ('127.0.0.1', 'localhost', '::1'):
        parser.error('Benchmark requires an explicitly local disposable PostgreSQL server')
    schema = 'spurline_bench_' + uuid4().hex
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    try:
        with tempfile.TemporaryDirectory(prefix='spurline-bench-') as directory:
            path = Path(directory) / 'source.sqlite3'
            source = EventStore(path)
            keys = [Keys(priv_k=f'{i+1:064x}') for i in range(16)]
            try:
                for i in range(args.events):
                    event = Event(kind=30000 if i % 5 == 0 else 1,
                                  created_at=1700000000+i,
                                  content=f'{i}:' + 'x'*4096,
                                  tags=[['d', str(i % 64)], ['p', keys[(i+1)%16].public_key_hex()],
                                        *[['t', f'{i}:{j}'] for j in range(6)]])
                    event.sign(keys[i % 16])
                    source.save(validate_event(event.data()))
            finally:
                source.close()
            statements = Counter()
            execute = psycopg.Cursor.execute
            copy = psycopg.Cursor.copy
            def counted(cursor, query, *values, **options):
                statements[str(query).split()[0]] += 1
                return execute(cursor, query, *values, **options)
            copies = 0
            def counted_copy(cursor, *values, **options):
                nonlocal copies
                copies += 1
                return copy(cursor, *values, **options)
            started = time.perf_counter()
            with patch.object(psycopg.Cursor, 'execute', counted), patch.object(psycopg.Cursor, 'copy', counted_copy):
                result = implementation.migrate(path, make_conninfo(url, options=f'-c search_path={schema}'),
                                                import_data=True, filter_samples=10)
            elapsed = time.perf_counter() - started
            print(json.dumps({'events': args.events, 'seconds': round(elapsed, 3),
                              'baseline_ref': args.baseline_ref,
                              'events_per_second': round(args.events/elapsed, 1),
                              'sql_execute_calls': sum(statements.values()),
                              'copy_operations': copies, 'timings_seconds': result.get('timings_seconds'),
                              'statements': dict(statements), 'status': result['status']}, indent=2))
    finally:
        with psycopg.connect(url, autocommit=True) as db:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


if __name__ == '__main__':
    main()
