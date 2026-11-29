import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "hermes/plugins"))
from engine import Engine
from server import handler
from halna_life import register
from halna_life.client import LifeClient


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.temp.name)/"life.sqlite3")
        self.engine.advance()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler(self.engine))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = patch("halna_life.client.BASE", f"http://127.0.0.1:{self.server.server_port}/api/v1/")
        self.base.start()
        self.client = LifeClient()

    def tearDown(self):
        self.base.stop(); self.server.shutdown(); self.thread.join()
        self.server.server_close(); self.temp.cleanup()

    def test_native_registration_and_actual_context_no_duplicate_turn(self):
        class Context:
            def __init__(self): self.hook = None; self.tool = None
            def get_config(self, name, default): return default
            def register_hook(self, name, cb): self.hook = cb
            def register_tool(self, **kwargs): self.tool = kwargs
        ctx = Context(); register(ctx)
        args = dict(user_message="你好", session_id="test", turn_id="turn-one", platform="cli")
        result = ctx.hook(**args)
        self.assertIn("当前生活背景", result["context"])
        self.assertLess(len(result["context"]), 1800)
        ctx.hook(**args)
        commands = [e for e in self.engine.events(300) if e["kind"] == "command"]
        self.assertEqual(len(commands), 1)
        self.assertNotIn("你好", json.dumps(commands, ensure_ascii=False))
        self.assertIn("rice_g", json.loads(ctx.tool["handler"]({"section":"inventory"})))

    def test_cron_and_delegation_do_not_count_as_human_reply(self):
        self.assertIsNotNone(self.client.capture(user_message="scheduled prompt", platform="cron", turn_id="cron-turn"))
        self.assertIsNone(self.client.capture(user_message="read files", parent_session_id="root", turn_id="child-turn"))
        self.assertFalse(any(e["kind"] == "command" for e in self.engine.events(300)))

    def test_missing_service_skips_without_stale_context_or_chat_body(self):
        with patch.object(self.client, "request", side_effect=TimeoutError()):
            self.assertIsNone(self.client.capture(user_message="private message", turn_id="failed"))
            self.assertEqual(json.loads(self.client.query({"section":"today"}))["error"], "life_query_unavailable")

    def test_filtered_object_query_and_query_validation(self):
        result = json.loads(self.client.query({"section":"objects", "room":"卧室", "handheld":True}))
        self.assertGreater(result["count"], 0)
        self.assertTrue(all(o["room"] == "卧室" and o["handheld"] for o in result["objects"]))
        for args in [{"section":"elsewhere"}, {"section":"events", "limit":999}, {"section":"objects", "handheld":"true"}]:
            self.assertIn("error", json.loads(self.client.query(args)))


if __name__ == "__main__": unittest.main()
