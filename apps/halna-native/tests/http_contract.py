"""Real HTTP contract/performance checks using temporary state and loopback only."""
import argparse
from datetime import datetime
import http.client
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import statistics
import subprocess
import tempfile
import time


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--binary',type=Path,required=True)
    args=p.parse_args()
    with tempfile.TemporaryDirectory(prefix='halna-http-') as tmp:
        root=Path(tmp)
        shutil.copytree(args.root/'data',root/'data')
        shutil.copytree(args.root/'web',root/'web')
        shutil.copy2(args.root/'openapi.json',root/'openapi.json')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        proc=subprocess.Popen([str(args.binary),'--root',str(root),'--port',str(port)],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        def request(path,method='GET',payload=None,headers=None):
            c=http.client.HTTPConnection('127.0.0.1',port,timeout=3)
            c.request(method,path,body=payload,headers=headers or {})
            r=c.getresponse();status=r.status;hdr=dict(r.getheaders());raw=r.read();c.close()
            return status,hdr,raw
        try:
            for i in range(100):
                try:
                    if request('/api/v1/health')[0]==200:break
                except OSError: pass
                time.sleep(.05)
            else:raise AssertionError('service did not start')
            status,headers,raw=request('/api/v1/snapshot')
            s=json.loads(raw);assert status==200 and 'X-Halna-Next-Update' in headers
            assert headers['Cache-Control']=='no-store'
            assert request('/')[0]==200
            for name in ['context','inventory','events','rules','objects','openapi.json','timeline']:
                assert request('/api/v1/'+name)[0]==200,name
            assert request('/api/v1/snapshot',headers={'Host':'evil.example'})[0]==403
            assert request('/api/v1/commands','POST','{}',{'Content-Type':'application/json','Origin':'http://evil.example'})[0]==403
            assert request('/api/v1/commands','POST','{}')[0]==415
            assert request('/api/v1/commands','POST','x'*17000,{'Content-Type':'application/json'})[0]==413
            assert request('/api/v1/commands','POST','{',{'Content-Type':'application/json'})[0]==422
            db=root/'runtime/life.sqlite3'
            def state():
                with sqlite3.connect(db) as c:return c.execute('SELECT body FROM state').fetchone()[0]
            before=state();times=[]
            for i in range(1000):
                start=time.perf_counter();code,_,raw=request('/api/v1/context');times.append((time.perf_counter()-start)*1000)
                assert code==200
            if datetime.fromisoformat(headers['X-Halna-Next-Update']).timestamp()>time.time():
                assert state()==before,'ordinary HTTP reads wrote state'
            payload=json.dumps(dict(kind='interaction',request_id='http-check'))
            status,_,raw=request('/api/v1/commands','POST',payload,{'Content-Type':'application/json'})
            assert status==200 and json.loads(raw)['ok']
            assert json.loads(request('/api/v1/snapshot')[2])['conversation']['idle_seconds']<=1
            assert request('/api/v1/commands','POST',payload,{'Content-Type':'application/json'})[0]==200
            payload=json.dumps(dict(kind='cancel_activity',request_id='http-check'))
            assert request('/api/v1/commands','POST',payload,{'Content-Type':'application/json'})[0]==409
            status_text=Path(f'/proc/{proc.pid}/status').read_text()
            rss_kib=int(next(l.split()[1] for l in status_text.splitlines() if l.startswith('VmRSS:')))
            print(json.dumps(dict(http_context_reads=1000,p50_ms=round(statistics.median(times),3),
                                  p95_ms=round(sorted(times)[949],3),rss_kib=rss_kib,
                                  origin_host_body_checks=True,command_deduplication=True)))
        finally:
            proc.terminate();proc.wait(timeout=5)


if __name__=='__main__':main()
