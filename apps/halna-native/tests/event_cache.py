"""Check event-driven output against Python using isolated databases only."""
import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--root', type=Path, required=True)
    p.add_argument('--binary', type=Path, required=True)
    args = p.parse_args()
    sys.path.insert(0, str(args.root))
    from engine import Engine, TZ
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copytree(args.root/'data', root/'data')
        config = json.loads((root/'data/config.json').read_text())
        reference = Engine(root/'reference.sqlite3', config=config)
        db = root/'cached.sqlite3'
        proc = subprocess.Popen([str(args.binary), '--root', str(root), '--database', str(db), '--eval'],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def send(op, at=None, **extra):
            request = dict(op=op, **extra)
            if at is not None: request['at'] = at.isoformat()
            proc.stdin.write(json.dumps(request,ensure_ascii=False)+'\n');proc.stdin.flush()
            line = proc.stdout.readline()
            if not line: raise AssertionError(proc.stderr.read()[-2000:])
            return json.loads(line)
        def strip_revision(value):
            result = dict(value);result.pop('revision',None)
            return result
        start = datetime(2026,10,11,tzinfo=TZ)
        comparisons = 0
        try:
            # 2 days, including midnight, every activity transition, holding phase,
            # condition expiry and bedtime preparation. Cached progress keeps moving.
            for i in range(0, 48*60, 2):
                at = start+timedelta(minutes=i,seconds=17)
                expected = reference.advance(at)
                actual = send('live_snapshot',at)
                if strip_revision(actual) != strip_revision(expected):
                    for key in actual:
                        if key!='revision' and actual[key]!=expected[key]:
                            raise AssertionError(f'{at} {key}: {actual[key]!r} != {expected[key]!r}')
                comparisons += 1
            # Hundreds of clock reads inside one interval cannot change persisted
            # state, increment its revision, reroll a plan or duplicate events.
            at = start+timedelta(hours=49)
            before = send('live_snapshot',at)
            with sqlite3.connect(db) as conn:
                body = conn.execute('SELECT body FROM state').fetchone()[0]
                events = conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
            for seconds in range(1,201): send('live_snapshot',at+timedelta(seconds=seconds))
            with sqlite3.connect(db) as conn:
                assert conn.execute('SELECT body FROM state').fetchone()[0]==body
                assert conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]==events
            frozen = send('live_snapshot',at+timedelta(seconds=100))
            assert frozen['time']['warning'] and frozen['time']['local']==(at+timedelta(seconds=200)).isoformat()
            # Interaction is explicitly stateful and must invalidate the cache.
            at += timedelta(seconds=201)
            payload=dict(request_id='event-cache-interaction',kind='interaction')
            reference.command(payload,at);send('command',at,payload=payload)
            fresh = send('live_snapshot',at)
            assert fresh['conversation']['idle_seconds']==0
            assert fresh['revision']>before['revision']
            # Explicit temporary activity, pause/resume and early cancellation.
            target_day = (start+timedelta(days=3)).date().isoformat()
            plan = reference.timeline(target_day)
            eligible = [e for e in plan['events'] if e['action']=='activity' and e.get('selection')]
            assert eligible
            event = eligible[0]
            from engine import parse
            at = parse(event['start'])+timedelta(minutes=1)
            reference.advance(at);send('live_snapshot',at)
            payload=dict(request_id='cache-pause',kind='activity',name='临时聊天',minutes=2)
            reference.command(payload,at);result=send('command',at,payload=payload)
            assert result.get('ok'), result
            actual=send('live_snapshot',at);expected=reference.advance(at)
            assert strip_revision(actual)==strip_revision(expected), [(k,actual[k],expected[k]) for k in actual if k!='revision' and actual[k]!=expected[k]]
            at+=timedelta(seconds=30)
            payload=dict(request_id='cache-cancel',kind='cancel_activity')
            reference.command(payload,at);send('command',at,payload=payload)
            for seconds in [0,60,180]:
                current=at+timedelta(seconds=seconds)
                actual=send('live_snapshot',current);expected=reference.advance(current)
                assert strip_revision(actual)==strip_revision(expected), 'temporary activity resume mismatch'
        finally:
            proc.stdin.close();proc.wait(timeout=5)
            assert proc.returncode==0, proc.stderr.read()[-1000:]
        print(json.dumps(dict(snapshot_comparisons=comparisons,zero_write_clock_reads=200,
                             rollback_frozen=True,command_invalidation=True,temporary_activity_resume=True)))


if __name__=='__main__': main()
