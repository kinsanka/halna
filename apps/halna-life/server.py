"""Local dashboard + versioned integration API, using Python's standard library."""
from __future__ import annotations
import argparse
import json
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from engine import Conflict, Engine, clock

ROOT=Path(__file__).resolve().parent


def handler(engine):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body, content_type="application/json; charset=utf-8"):
            raw=body if isinstance(body,bytes) else json.dumps(body,ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type",content_type)
            self.send_header("Content-Length",str(len(raw)))
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            try:
                if urllib.parse.urlsplit("http://"+self.headers.get("Host","")).hostname not in ["127.0.0.1","localhost","::1"]:
                    return self.reply(403,{"error":"local_host_required"})
                url=urllib.parse.urlsplit(self.path)
                q=urllib.parse.parse_qs(url.query)
                routes={
                    "/api/v1/health":lambda:{"ok":True,"schema":"halna.life.v1","hermes_connected":engine.hermes_connected},
                    "/api/v1/snapshot":engine.snapshot,
                    "/api/v1/context":engine.context,
                    "/api/v1/timeline":lambda:engine.timeline(q.get("date",[clock().date().isoformat()])[0]),
                    "/api/v1/inventory":engine.inventory,
                    "/api/v1/events":lambda:engine.events(int(q.get("limit",[50])[0])),
                    "/api/v1/rules":lambda:{"config":engine.config,"catalog":engine.catalog,"activity_states":engine.activity_states.catalog()},
                    "/api/v1/objects":lambda:engine.objects.catalog(q.get("room",[None])[0], q.get("category",[None])[0], q.get("handheld",[None])[0]),
                    "/api/v1/openapi.json":lambda:json.loads((ROOT/"openapi.json").read_text(encoding="utf-8")),
                }
                if url.path in ["/","/index.html"]:
                    self.reply(200,(ROOT/"web/index.html").read_bytes(),"text/html; charset=utf-8")
                elif url.path in routes:
                    self.reply(200,routes[url.path]())
                else:
                    self.reply(404,{"error":"not_found","message":"接口不存在"})
            except ValueError as exc:
                self.reply(422,{"error":"invalid_request","message":str(exc)})
            except Exception:
                traceback.print_exc()
                self.reply(500,{"error":"internal_error","message":"内部错误，请检查本地运行日志"})

        def do_POST(self):
            try:
                # Prevent a third-party webpage from writing to this local-only service.
                host=self.headers.get("Host","")
                if urllib.parse.urlsplit("http://"+host).hostname not in ["127.0.0.1","localhost","::1"]:
                    return self.reply(403,{"error":"local_host_required"})
                origin=self.headers.get("Origin")
                if origin and origin not in ["http://"+host,"https://"+host]:
                    return self.reply(403,{"error":"origin_mismatch"})
                if not self.headers.get("Content-Type","").startswith("application/json"):
                    return self.reply(415,{"error":"json_required"})
                length=int(self.headers.get("Content-Length",0))
                if not 0<length<=16384:
                    return self.reply(413,{"error":"body_size"})
                body=json.loads(self.rfile.read(length))
                path=urllib.parse.urlsplit(self.path).path
                if path=="/api/v1/commands":
                    self.reply(200,engine.command(body))
                elif path=="/api/v1/tick":
                    self.reply(200,engine.advance())
                else:
                    self.reply(404,{"error":"not_found"})
            except Conflict as exc:
                self.reply(409,{"error":"conflict","message":str(exc)})
            except (ValueError,TypeError) as exc:
                self.reply(422,{"error":"invalid_request","message":str(exc)})
            except Exception:
                traceback.print_exc()
                self.reply(500,{"error":"internal_error","message":"内部错误，请检查本地运行日志"})
    return Handler


def main():
    parser=argparse.ArgumentParser(description="哈尔娜独立生活程序")
    parser.add_argument("--port",type=int,default=9120)
    parser.add_argument("--database",type=Path)
    parser.add_argument("--snapshot",action="store_true",help="输出第一层状态后退出")
    parser.add_argument("--hermes-connected",action="store_true",help="标记本机已配置Hermes适配；不是实时在线检测")
    args=parser.parse_args()
    engine=Engine(args.database,hermes_connected=args.hermes_connected)
    if args.snapshot:
        print(json.dumps(engine.snapshot(),ensure_ascii=False,indent=2));return
    stop=threading.Event()
    engine.advance()
    def worker():
        while not stop.wait(5):
            try: engine.advance()
            except Exception as exc: print("生活同步失败:",type(exc).__name__,flush=True)
    threading.Thread(target=worker,daemon=True).start()
    server=ThreadingHTTPServer(("127.0.0.1",args.port),handler(engine))
    print(f"生活程序已启动：http://127.0.0.1:{args.port}",flush=True)
    try: server.serve_forever(poll_interval=.5)
    except KeyboardInterrupt: pass
    finally: stop.set();server.server_close()


if __name__=="__main__": main()
