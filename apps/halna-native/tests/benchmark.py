"""Same-machine comparison, isolated databases, no models or real phone calls."""
import argparse
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import statistics
import subprocess
import tempfile
import time


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--binary',type=Path,required=True)
    args=p.parse_args();results={}
    with tempfile.TemporaryDirectory(prefix='halna-benchmark-') as tmp:
        for kind in ['python','rust']:
            root=Path(tmp)/kind;root.mkdir();shutil.copytree(args.root/'data',root/'data')
            db=root/'runtime/life.sqlite3';db.parent.mkdir()
            with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
            cmd=['python3','-E','-s',str(args.root/'server.py'),'--database',str(db),'--port',str(port)] if kind=='python' else [str(args.binary),'--root',str(root),'--port',str(port)]
            proc=subprocess.Popen(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            def read():
                c=http.client.HTTPConnection('127.0.0.1',port,timeout=3);c.request('GET','/api/v1/context');r=c.getresponse();raw=r.read();c.close();assert r.status==200;return json.loads(raw)
            def revision():
                with sqlite3.connect(db) as conn:return json.loads(conn.execute('SELECT body FROM state').fetchone()[0])['revision']
            def cpu():
                fields=Path(f'/proc/{proc.pid}/stat').read_text().split();return (int(fields[13])+int(fields[14]))/os.sysconf('SC_CLK_TCK')
            try:
                for _ in range(100):
                    try:read();break
                    except (OSError,ValueError):time.sleep(.05)
                else:raise AssertionError('benchmark service startup failed')
                for _ in range(10):read()
                before=revision();cpu_start=cpu();latencies=[]
                for _ in range(500):
                    start=time.perf_counter();read();latencies.append((time.perf_counter()-start)*1000)
                cpu_reads=cpu()-cpu_start;read_revisions=revision()-before
                status=Path(f'/proc/{proc.pid}/status').read_text()
                rss=int(next(l.split()[1] for l in status.splitlines() if l.startswith('VmRSS:')))
                before=revision();cpu_start=cpu();start=time.monotonic();time.sleep(12);idle=time.monotonic()-start
                idle_cpu=cpu()-cpu_start
                results[kind]=dict(rss_kib=rss,context_reads=500,p50_ms=round(statistics.median(latencies),3),p95_ms=round(sorted(latencies)[474],3),
                                   read_cpu_ms=round(cpu_reads*1000,2),read_revisions=read_revisions,
                                   idle_seconds=round(idle,2),idle_cpu_ms=round(idle_cpu*1000,2),idle_revisions=revision()-before)
            finally:proc.terminate();proc.wait(timeout=5)
    print(json.dumps(results))


if __name__=='__main__':main()
