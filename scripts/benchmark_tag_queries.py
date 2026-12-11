"""Compare real query builders on synthetic, local-only PostgreSQL data."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
from statistics import median
from types import ModuleType
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from spurline.postgres import PostgreSQLEventStore


class Capture:
    def __init__(self, db):
        self.db = db
        self.statement = None

    def execute(self, query, params=None, **options):
        if query.startswith('SELECT e.raw_json FROM sp_events e WHERE '):
            self.statement = query, params, options
            return []
        return self.db.execute(query, params, **options)


def baseline_class(ref):
    if len(ref) != 40 or any(c not in '0123456789abcdef' for c in ref):
        raise ValueError('baseline-ref must be a trusted full local commit SHA')
    source = subprocess.run(['git', 'show', ref + ':src/spurline/postgres.py'],
                            cwd=Path(__file__).resolve().parents[1], check=True,
                            capture_output=True, text=True).stdout
    module = ModuleType('spurline._query_baseline')
    module.__package__ = 'spurline'
    exec(compile(source, '<trusted local query baseline>', 'exec'), module.__dict__)
    return module.PostgreSQLEventStore


def explain(store, db, query, path, *, generic=False):
    capture = Capture(db)
    store._query([query], connection=capture)
    statement, params, options = capture.statement
    prepared = generic and options.get('prepare') is not False
    db.execute('SET LOCAL plan_cache_mode = auto')
    if prepared:
        # Convert only this builder's positional placeholders to server PREPARE
        # parameters; EXECUTE values are adapted by Psycopg, never interpolated.
        parts = statement.split('%s')
        assert len(parts) == len(params) + 1
        numbered = ''.join(part + f'${i+1}' for i, part in enumerate(parts[:-1])) + parts[-1]
        db.execute('SET LOCAL plan_cache_mode = force_generic_plan')
        db.execute('PREPARE benchmark_query AS ' + numbered)
        statement = psycopg.ClientCursor(db).mogrify('EXECUTE benchmark_query (' + ','.join(['%s']*len(params)) + ')', params)
        params = None
    report = db.execute('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + statement, params, **options).fetchone()['QUERY PLAN'][0]
    path.write_text(json.dumps(report, indent=2) + '\n')
    rows = db.execute(statement, params, **options).fetchall()
    if prepared:
        db.execute('DEALLOCATE benchmark_query')
    # Compare exact returned signed bodies and order, not only row counts.
    result = hashlib.sha256()
    for row in rows:
        raw = bytes(row['raw_json'])
        result.update(len(raw).to_bytes(8, 'big'))
        result.update(raw)
    plan = report['Plan']
    return {'execution_ms': report['Execution Time'], 'rows': len(rows),
            'planning_ms': report['Planning Time'],
            'plan_mode': 'forced generic' if prepared else 'parameter-aware',
            'shared_hit_blocks': plan.get('Shared Hit Blocks', 0),
            'shared_read_blocks': plan.get('Shared Read Blocks', 0),
            'result_digest': result.hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-ref', required=True)
    parser.add_argument('--events', type=int, default=200000)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not 1000 <= args.events <= 2000000:
        parser.error('events must be 1000..2000000')
    url = os.environ['SPURLINE_TEST_POSTGRES_URL']
    if conninfo_to_dict(url).get('host') not in ('localhost', '127.0.0.1', '::1'):
        parser.error('Use an explicitly local disposable PostgreSQL database')
    baseline = baseline_class(args.baseline_ref)
    args.output.mkdir(parents=True, exist_ok=False)
    schema = 'spurline_query_bench_' + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    store = old = None
    try:
        scoped = make_conninfo(url, options=f'-c search_path={schema}')
        store = PostgreSQLEventStore(scoped, statement_timeout_ms=60000)
        old = baseline(scoped, initialize=False, statement_timeout_ms=60000)
        with store.pool.connection() as db:
            authors = [store._author(db, 'schnorr', f'{i:064x}', insert=True) for i in range(1, 5)]
            names = {v: store._value(db, v, insert=True) for v in ('p', 't', 'rare', 'common', 'known-empty')}
            # Synthetic storage rows, not a signature-verification benchmark.
            db.execute('''INSERT INTO sp_events(id,author_id,created_at,kind,raw_json)
                SELECT decode(md5(i::text)||md5(i::text),'hex'), %s, 1700000000+i,
                  1059, convert_to(json_build_object('id',md5(i::text)||md5(i::text),
                    'pubkey',%s::text,'created_at',1700000000+i,'kind',1059,
                    'tags',json_build_array(),'content','synthetic query benchmark','sig',repeat('f',128))::text,'UTF8')
                FROM generate_series(1,%s) i''', (authors[0], f'{1:064x}', args.events))
            for author, predicate in ((authors[1], 'created_at <= 1700000100'),
                                      (authors[2], 'created_at %% 2 = 0')):
                db.execute('INSERT INTO sp_p_refs SELECT %s,id FROM sp_events WHERE ' + predicate, (author,))
            db.execute('INSERT INTO sp_tags SELECT %s,%s,id FROM sp_events WHERE created_at <= 1700000050', (names['p'], names['rare']))
            db.execute('INSERT INTO sp_tags SELECT %s,%s,id FROM sp_events WHERE created_at %% 2 = 0', (names['t'], names['common']))
            db.execute('ANALYZE sp_authors,sp_values,sp_events,sp_p_refs,sp_tags,sp_deletions,sp_replacements')
        cases = {
            'rare_reference': {'#p': [f'{2:064x}']},
            'known_empty_reference': {'#p': [f'{4:064x}']},
            'unknown_reference': {'#p': ['ab'*32]},
            'literal_tag': {'#p': ['rare']},
            'mixed_reference_literal': {'#p': [f'{2:064x}', 'rare']},
            'multiple_tags': {'#p': [f'{2:064x}'], '#t': ['common']},
            'common_reference': {'#p': [f'{3:064x}']},
            'narrow_recent_range': {'#p': [f'{3:064x}'], 'since': 1700000000+args.events-20},
            'no_tags': {},
        }
        results = {}
        with store.pool.connection() as db:
            for generic in (False, True):
                for name, fields in cases.items():
                    label = name + ('-generic' if generic else '-custom')
                    query = {'kinds': [1059], 'since': 1700000000, 'until': 1700000000+args.events, 'limit': 20, **fields}
                    samples = {'before': [], 'after': []}
                    for trial in range(4):
                        order = [('before', old), ('after', store)]
                        if trial % 2:
                            order.reverse()
                        for side, implementation in order:
                            measured = explain(implementation, db, query, args.output / (label + '-' + side + '.json'), generic=generic)
                            if trial:  # Discard each implementation's warm-up.
                                samples[side].append(measured)
                    assert len({r['result_digest'] for side in samples.values() for r in side}) == 1, label
                    results[label] = {side: {**values[-1], 'execution_ms': median(r['execution_ms'] for r in values),
                        'planning_ms': median(r['planning_ms'] for r in values)} for side, values in samples.items()}
                    print(label, json.dumps(results[label]), flush=True)
            version = db.execute('SELECT version() AS v').fetchone()['v']
        (args.output / 'summary.json').write_text(json.dumps({'postgres': version, 'events': args.events,
            'baseline_ref': args.baseline_ref, 'results': results}, indent=2) + '\n')
    finally:
        if old:
            old.close()
        if store:
            store.close()
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


if __name__ == '__main__':
    main()
