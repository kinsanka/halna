"""Differential migration checks. Temporary databases only; no live-state writes or model calls."""
import argparse
import copy
from datetime import datetime, timedelta
import json
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.root))
    from engine import Engine, Conflict, parse, TZ
    from randomness import stream, normal
    totals = dict(cases=0, requests=0, rng_values=0, migrated_database_checked=False)

    def difference(a, b, path='$'):
        if isinstance(a, dict) and isinstance(b, dict):
            if a.keys() != b.keys(): return f'{path}: keys {a.keys() ^ b.keys()}'
            for key in a:
                result = difference(a[key], b[key], path+'.'+key)
                if result: return result
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b): return f'{path}: length {len(a)} != {len(b)}'
            for i, (x, y) in enumerate(zip(a, b)):
                result = difference(x, y, path+f'[{i}]')
                if result: return result
        elif a != b:
            return f'{path}: {str(a)[:100]!r} != {str(b)[:100]!r}'
        return None

    def db_contents(path):
        db = sqlite3.connect(path)
        try:
            return {table: [[row[0], json.loads(row[-1])] if table in ('state', 'plans') else
                             ([*row[:-1], json.loads(row[-1])]) for row in db.execute(sql)]
                    for table, sql in [('state', 'SELECT id,body FROM state ORDER BY id'),
                                       ('plans', 'SELECT day,body FROM plans ORDER BY day'),
                                       ('events', 'SELECT sequence,event_key,at,kind,body FROM events ORDER BY sequence'),
                                       ('commands', 'SELECT request_id,digest,body FROM commands ORDER BY request_id')]}
        finally: db.close()

    def case(config, requests, live_copy=None):
        with tempfile.TemporaryDirectory(prefix='halna-rust-parity-') as tmp:
            root = Path(tmp)
            shutil.copytree(args.root/'data', root/'data')
            (root/'data/config.json').write_text(json.dumps(config, ensure_ascii=False), encoding='utf8')
            py_db, rs_db = root/'python.sqlite3', root/'rust.sqlite3'
            if live_copy:
                with sqlite3.connect(f'file:{live_copy}?mode=ro', uri=True) as src, sqlite3.connect(py_db) as dst:
                    src.backup(dst)
                shutil.copy2(py_db, rs_db)
            py = Engine(py_db, config, hermes_connected=True)
            proc = subprocess.Popen([str(args.binary), '--root', str(root), '--database', str(rs_db), '--hermes-connected', '--eval'],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                for request in requests:
                    at = parse(request['at']) if 'at' in request else None
                    op = request['op']
                    try:
                        if op == 'rng':
                            g = stream(request['seed'], request['label'])
                            expected = dict(bits=[g.getrandbits(32) for _ in range(10)],
                                            units=[g.random() for _ in range(10)],
                                            choices=[g.choice(list(range(7))) for _ in range(20)],
                                            normal=[normal(g, 0, 10, -40, 40) for _ in range(request.get('count',20))])
                            totals['rng_values'] += request.get('count',20)
                        elif op in ('advance','snapshot'): expected = py.advance(at)
                        elif op == 'context': expected = py.context(py.advance(at))
                        elif op == 'timeline': expected = py.timeline(request['date'])
                        elif op == 'inventory': expected = py.inventory()
                        elif op == 'events': expected = py.events(request.get('limit',50))
                        elif op == 'command': expected = py.command(request['payload'],at)
                        elif op == 'objects': expected = py.objects.catalog(request.get('room'), request.get('category'), request.get('handheld'))
                        else: raise ValueError(op)
                    except (ValueError, TypeError) as error:
                        expected = {'status':409 if isinstance(error,Conflict) else 422}
                    proc.stdin.write(json.dumps(request,ensure_ascii=False)+'\n');proc.stdin.flush()
                    line = proc.stdout.readline()
                    if not line: raise AssertionError('Rust process ended: '+proc.stderr.read()[-1000:])
                    actual = json.loads(line)
                    if 'status' in expected: actual = {'status':actual.get('status')}
                    diff = difference(expected,actual)
                    if diff: raise AssertionError(f"{config['seed']} / {op} / {request.get('at')}: {diff}")
                    if op != 'rng':
                        diff = difference(db_contents(py_db),db_contents(rs_db))
                        if diff: raise AssertionError(f"{config['seed']} / {op} database: {diff}")
                    totals['requests'] += 1
            finally:
                proc.stdin.close();proc.wait(timeout=5)
                if proc.returncode: raise AssertionError(proc.stderr.read()[-1000:])
                proc.stdout.close();proc.stderr.close()
            totals['cases'] += 1

    base = json.loads((args.root/'data/config.json').read_text(encoding='utf8'))
    start = datetime(2026,10,11,tzinfo=TZ)
    for seed in [base['seed'], '兼容性测试-2', 'parity-third-seed']:
        config = copy.deepcopy(base);config['seed'] = seed
        if seed == 'parity-third-seed': config.update(rice_measure='cooked', drink_purchase_scope='per_type')
        requests = [dict(op='rng',seed=seed,label='ziggurat-trace',count=3000)]
        for day in range(8):
            for hour in [0,8,12,14,19,22,23]:
                at = (start+timedelta(days=day,hours=hour)).isoformat()
                requests.extend([dict(op='advance',at=at),dict(op='context',at=at),dict(op='inventory'),dict(op='events',limit=300)])
            requests.append(dict(op='timeline',date=(start+timedelta(days=day)).date().isoformat()))
        t = start+timedelta(days=7,hours=23)
        payload=dict(request_id='compatibility-command',kind='interaction')
        requests.extend([dict(op='command',at=t.isoformat(),payload=payload),
                         dict(op='command',at=t.isoformat(),payload=payload),
                         dict(op='command',at=t.isoformat(),payload={**payload,'kind':'cancel_activity'}),
                         dict(op='command',at=t.isoformat(),payload={'request_id':'small-float','kind':'emotion','cause':'对照测试','valence_delta':1e-8}),
                         dict(op='command',at=t.isoformat(),payload={'request_id':'null-float','kind':'emotion','cause':'对照测试','valence_delta':None}),
                         dict(op='advance',at=(t-timedelta(hours=1)).isoformat()),
                         dict(op='objects'),dict(op='objects',room='卧室',handheld='true')])
        case(config,requests)
    # Read an online SQLite snapshot; the original database remains open and unmodified.
    live = args.root/'runtime/life.sqlite3'
    if live.exists():
        with sqlite3.connect(f'file:{live}?mode=ro',uri=True) as db:
            saved = db.execute('SELECT body FROM state').fetchone()
        if saved:
            at = parse(json.loads(saved[0])['updated_at'])+timedelta(minutes=10)
            requests=[dict(op='advance',at=(at+timedelta(hours=h)).isoformat()) for h in [0,1,4,12,24,48]]
            requests.extend([dict(op='inventory'),dict(op='events',limit=300),dict(op='timeline',date=at.date().isoformat())])
            case(base,requests,live_copy=live);totals['migrated_database_checked']=True
    print(json.dumps(totals,ensure_ascii=False))


if __name__=='__main__': main()
