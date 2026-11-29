import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from engine import Engine
from server import handler


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.engine=Engine(Path(self.temp.name)/"life.sqlite3")
        self.engine.advance()
        self.server=ThreadingHTTPServer(("127.0.0.1",0),handler(self.engine))
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.base=f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown();self.thread.join();self.server.server_close();self.temp.cleanup()

    def request(self,path,body=None,headers=None):
        h={"Content-Type":"application/json",**(headers or {})}
        req=urllib.request.Request(self.base+path,data=None if body is None else json.dumps(body).encode(),headers=h)
        with urllib.request.urlopen(req,timeout=10) as r:return json.loads(r.read())

    def test_three_layers_and_contract(self):
        s=self.request("/api/v1/snapshot")
        self.assertFalse(s["interfaces"]["hermes_connected"])
        context=self.request("/api/v1/context")
        self.assertLess(len(json.dumps(context,ensure_ascii=False)),650)
        self.assertTrue(all(key not in context for key in ["schema", "simulation", "time_source", "mood_cause", "activity_states"]))
        self.assertIn("activity", context)
        self.assertIn("holding", context)
        self.assertIn("surroundings", context)
        self.assertTrue(s["simulation"])
        p=self.request("/api/v1/timeline")
        self.assertEqual(p["date"],s["time"]["local"][:10])
        self.assertIn("rice_g",self.request("/api/v1/inventory"))
        self.assertIn("/api/v1/commands",self.request("/api/v1/openapi.json")["paths"])
        self.assertEqual(len(self.request("/api/v1/rules")["catalog"]["baby_food"]),20)
        self.assertIn("看书",self.request("/api/v1/rules")["activity_states"]["names"])

    def test_retry_does_not_duplicate_interaction(self):
        body={"request_id":"http-turn-1","kind":"interaction"}
        receipt=self.request("/api/v1/commands",body)
        self.assertEqual(receipt,self.request("/api/v1/commands",body))
        events=self.request("/api/v1/events?limit=300")
        self.assertEqual(sum(e["kind"]=="command" for e in events),1)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request("/api/v1/commands",{**body,"kind":"cancel_activity"})
        self.assertEqual(caught.exception.code,409)
        caught.exception.close()

    def test_cross_site_write_is_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request("/api/v1/tick",{},headers={"Origin":"https://unrelated.example"})
        self.assertEqual(caught.exception.code,403)
        caught.exception.close()

    def test_object_library_filtering(self):
        data = self.request("/api/v1/objects?room=%E5%8D%A7%E5%AE%A4&handheld=true")
        self.assertGreater(data["count"], 0)
        self.assertTrue(all(o["room"] == "卧室" and o["handheld"] for o in data["objects"]))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request("/api/v1/objects?handheld=maybe")
        self.assertEqual(caught.exception.code, 422)
        caught.exception.close()


if __name__=="__main__":unittest.main()
