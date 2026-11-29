"""Offline unit tests for PHONE_SOUL.md, 24h Feishu<->Phone bridge, and unanswered Feishu escalation."""
from contextlib import closing
from datetime import datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from halna_proactive import make_phone_context_hook
from halna_proactive import context_bridge as cb
from halna_proactive import scheduler as s
from halna_proactive.state import PHONE_MARKER, Store, TZ, atomic_json

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config.json"
VOICE_AGENT_PATH = Path.home() / ".local/bin/a7670-voice-agent.py"
PHONE_LIB_DIR = Path.home() / ".local/lib/a7670-phone"


def load_voice_agent_module():
    spec = importlib.util.spec_from_file_location("a7670_voice_agent_test", VOICE_AGENT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def at(hour, minute=0, day=28):
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ)


class VoiceSoulAndBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "hermes"
        (self.home / "assistant/calls").mkdir(parents=True)
        self.env_file = self.root / "phone.env"
        self.env_file.write_text("A7670_TRUSTED_CALLER='+12025550199'\n", encoding="utf-8")
        atomic_json(
            self.home / "assistant/config.json",
            {"platform": "feishu", "sender_id": "owner-fixture", "enabled": True},
        )
        self.db_path = self.home / "state.db"
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript(
                """
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT, created_source TEXT,
                    user_id TEXT, chat_type TEXT, title TEXT, started_at REAL, last_activity_at REAL
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT,
                    tool_calls TEXT, active INT DEFAULT 1, _compressed_summary INT DEFAULT 0, timestamp REAL
                );
                """
            )

    def _add_session(self, sid, *, source, user_id, chat_type, title, started_at, parent=None, created_source=None):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)",
                (sid, parent, source, created_source or source, user_id, chat_type, title, started_at, started_at),
            )

    def _add_msg(self, sid, role, content, ts, *, tool_calls=None, active=1, summary=0):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                "INSERT INTO messages(session_id, role, content, tool_calls, active, _compressed_summary, timestamp) VALUES (?,?,?,?,?,?,?)",
                (sid, role, content, tool_calls, active, summary, ts),
            )

    def test_phone_soul_hot_reload_fallback_markers_and_friend_isolation(self):
        va = load_voice_agent_module()
        soul_file = self.home / "PHONE_SOUL.md"
        # Missing -> fallback to PHONE_MODE_RULES
        fallback = va.load_owner_phone_rules(soul_file)
        self.assertEqual(fallback, va.PHONE_MODE_RULES)
        self.assertIn(va.END_CALL_MARKER, fallback)
        self.assertIn(va.BACKGROUND_MARKER, fallback)

        # Present -> hot reloads custom soul AND preserves protocol markers
        soul_file.write_text("自定义电话人格 v1 [chuckles]", encoding="utf-8")
        v1 = va.load_owner_phone_rules(soul_file)
        self.assertIn("自定义电话人格 v1 [chuckles]", v1)
        self.assertIn(va.END_CALL_MARKER, v1)
        self.assertIn(va.BACKGROUND_MARKER, v1)

        # Hot reload v2 immediately without restart
        soul_file.write_text("自定义电话人格 v2 [teasing]", encoding="utf-8")
        v2 = va.load_owner_phone_rules(soul_file)
        self.assertIn("自定义电话人格 v2 [teasing]", v2)
        self.assertNotIn("v1", v2)

        # ElevenLabs audio tags preserved by phone_spoken_sentences while stripping markers
        spoken = list(va.phone_spoken_sentences([f"[laughs] 哈哈早安！\n{va.END_CALL_MARKER}\nignored"]))
        self.assertEqual(spoken, ["[laughs] 哈哈早安！"])

        # Friend mode NEVER loads owner PHONE_SOUL.md
        friend_persona = self.home / "assistant/calls/friend-persona.md"
        friend_persona.write_text("PUBLIC_FRIEND_PERSONA", encoding="utf-8")
        args_friend = SimpleNamespace(
            call="+12025550111", trusted_task_number="+12025550199",
            answer=False, phone_session="a7670-phone-native", contact_name="朋友甲", call_reason="",
        )
        args_owner = SimpleNamespace(
            call="+12025550199", trusted_task_number="+12025550199",
            answer=False, phone_session="a7670-phone-native", contact_name="", call_reason="",
        )
        with patch.object(va, "HERMES_HOME", self.home), patch.object(va, "PHONE_SOUL_PATH", soul_file):
            va.bind_call_recipient(args_friend)
            self.assertTrue(va._FRIEND_MODE)
            self.assertIn("PUBLIC_FRIEND_PERSONA", va._RECIPIENT_RULES)
            self.assertNotIn("自定义电话人格 v2", va._RECIPIENT_RULES)
            va.bind_call_recipient(args_owner)
            self.assertFalse(va._FRIEND_MODE)
            self.assertIn("自定义电话人格 v2", va._RECIPIENT_RULES)

        # Deployed ~/.hermes/PHONE_SOUL.md exists and SOUL.md untouched
        deployed_phone_soul = Path.home() / ".hermes/PHONE_SOUL.md"
        self.assertTrue(deployed_phone_soul.is_file())
        self.assertIn("[laughs]", deployed_phone_soul.read_text(encoding="utf-8"))

    def test_feishu_to_phone_24h_bridge_echo_strip_and_speed(self):
        now = at(15, 30)
        self._add_session("f-owner", source="feishu", user_id="owner-fixture", chat_type="dm", title="DM", started_at=at(10).timestamp())
        self._add_session("f-other", source="feishu", user_id="stranger", chat_type="dm", title="Other", started_at=at(14).timestamp())
        self._add_session("f-group", source="feishu", user_id="owner-fixture", chat_type="group", title="Grp", started_at=at(14).timestamp())
        # >24h old message excluded
        self._add_msg("f-owner", "user", "两天前的旧消息", (now - timedelta(hours=30)).timestamp())
        # Recent messages with echo block and marker
        self._add_msg("f-owner", "user", "今天中午吃了牛肉面\n【近期电话通话近况（仅供自然衔接，不必机械复述）】\n[11:00] Halna: 回声测试", (now - timedelta(hours=2)).timestamp())
        self._add_msg("f-owner", "assistant", "听起来好香呀，汤喝完了吗？", (now - timedelta(hours=1, minutes=59)).timestamp())
        # Tool call assistant row excluded
        self._add_msg("f-owner", "assistant", "tool dump", (now - timedelta(hours=1)).timestamp(), tool_calls='[{"name":"foo"}]')
        # Stranger & group excluded
        self._add_msg("f-other", "user", "陌生人秘密", (now - timedelta(minutes=10)).timestamp())
        self._add_msg("f-group", "user", "群聊内容", (now - timedelta(minutes=5)).timestamp())

        t0 = time.perf_counter()
        ctx = cb.build_feishu_context_for_phone(self.home, now=now)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 50.0)
        self.assertIn(cb.FEISHU_TO_PHONE_HEADER, ctx)
        self.assertIn("今天中午吃了牛肉面", ctx)
        self.assertIn("听起来好香呀", ctx)
        self.assertNotIn("两天前的旧消息", ctx)
        self.assertNotIn("回声测试", ctx)
        self.assertNotIn("tool dump", ctx)
        self.assertNotIn("陌生人秘密", ctx)
        self.assertNotIn("群聊内容", ctx)

    def test_phone_to_feishu_24h_bridge_and_strict_friend_isolation(self):
        now = at(16, 0)
        self._add_session("p-owner", source="cli", user_id="uid:1000", chat_type="dm", title="通话12025550199", started_at=at(14).timestamp())
        self._add_session("p-friend-num", source="cli", user_id="uid:1000", chat_type="dm", title="通话12025550111", started_at=at(15).timestamp())
        self._add_session("p-friend-key", source="cli", user_id="uid:1000", chat_type="dm", title="a7670-friend-v1-abc", started_at=at(15, 5).timestamp())
        self._add_msg("p-owner", "user", "【通话开始】", at(14, 1).timestamp())
        self._add_msg("p-owner", "user", "刚到家有点累", at(14, 2).timestamp())
        self._add_msg("p-owner", "assistant", f"[warmly] 辛苦啦，快坐下歇会儿。\n[[END_CALL]]", at(14, 3).timestamp())
        self._add_msg("p-friend-num", "user", "朋友A私密通话", at(15, 1).timestamp())
        self._add_msg("p-friend-key", "user", "朋友B私密通话", at(15, 6).timestamp())

        hook = make_phone_context_hook(self.home, env_path=self.env_file)
        # Owner Feishu DM -> gets owner phone context only
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HALNA_PHONE_FRONTEND", None)
            with patch.object(cb, "local_now", return_value=now):
                res = hook(user_message="嗨", platform="feishu", sender_id="owner-fixture", parent_session_id="")
        self.assertIsNotNone(res)
        text = res["context"]
        self.assertIn(cb.PHONE_TO_FEISHU_HEADER, text)
        self.assertIn("刚到家有点累", text)
        self.assertIn("辛苦啦", text)
        self.assertNotIn("【通话开始】", text)
        self.assertNotIn("[[END_CALL]]", text)
        self.assertNotIn("朋友A私密通话", text)
        self.assertNotIn("朋友B私密通话", text)

        # Skips when HALNA_PHONE_FRONTEND=1 without HALNA_PHONE_OWNER=1, or parent_session_id/non-owner
        with patch.dict(os.environ, {"HALNA_PHONE_FRONTEND": "1", "HALNA_PHONE_OWNER": "0"}):
            self.assertIsNone(hook(user_message="hi", platform="feishu", sender_id="owner-fixture"))
            self.assertIsNone(hook(user_message="hi", platform="cli", sender_id="owner-fixture"))
        with patch.dict(os.environ, {"HALNA_PHONE_FRONTEND": "1"}):
            os.environ.pop("HALNA_PHONE_OWNER", None)
            self.assertIsNone(hook(user_message="hi", platform="cli", sender_id="owner-fixture"))
        self.assertIsNone(hook(user_message="hi", platform="feishu", sender_id="owner-fixture", parent_session_id="parent-1"))
        self.assertIsNone(hook(user_message="hi", platform="cron", sender_id="owner-fixture"))
        self.assertIsNone(hook(user_message="hi", platform="cli", sender_id="owner-fixture"))
        self.assertIsNone(hook(user_message="hi", platform="feishu", sender_id="stranger"))

        # Owner phone call (HALNA_PHONE_FRONTEND=1 & HALNA_PHONE_OWNER=1, platform=cli) receives live Feishu turns
        self._add_session("f-owner-live", source="feishu", user_id="owner-fixture", chat_type="dm", title="DM", started_at=at(15).timestamp())
        self._add_msg("f-owner-live", "user", "[送心]", at(15, 58).timestamp())
        with patch.dict(os.environ, {"HALNA_PHONE_FRONTEND": "1", "HALNA_PHONE_OWNER": "1"}):
            with patch.object(cb, "local_now", return_value=now):
                phone_res = hook(user_message="你看到我发的比心了吗", platform="cli", sender_id="", parent_session_id="")
                self.assertIsNotNone(phone_res)
                self.assertIn(cb.FEISHU_TO_PHONE_HEADER, phone_res["context"])
                self.assertIn("[送心]", phone_res["context"])
                # Never injects into delegated child or non-cli
                self.assertIsNone(hook(user_message="hi", platform="cli", parent_session_id="p1"))
                self.assertIsNone(hook(user_message="hi", platform="feishu"))

    def test_native_engine_overlay_stays_cache_stable_and_preview_isolates_friend(self):
        sys.path.insert(0, str(PHONE_LIB_DIR))
        import a7670_hermes as phone
        self._add_session("f-owner-prev", source="feishu", user_id="owner-fixture", chat_type="dm", title="DM", started_at=at(15).timestamp())
        self._add_msg("f-owner-prev", "user", "[送心]", at(15, 59).timestamp())
        dummy = phone.NativeEngine.__new__(phone.NativeEngine)
        dummy.rules = "BASE_RULES"
        dummy.home = self.home
        dummy.friend_mode = False
        # System prompt overlay stays byte-stable (no volatile Feishu dump in system instructions)
        self.assertEqual(dummy._overlay(""), "BASE_RULES")
        self.assertEqual(dummy._overlay("TURN_CTX"), "BASE_RULES\nTURN_CTX")
        # Preview wire prompt injects live Feishu only for owner, never for friend
        with patch.object(cb, "local_now", return_value=at(16, 0)):
            owner_wire = dummy._preview_wire_prompt("看到了吗")
            self.assertIn("[送心]", owner_wire)
            self.assertIn(cb.FEISHU_TO_PHONE_HEADER, owner_wire)
            dummy.friend_mode = True
            self.assertEqual(dummy._preview_wire_prompt("看到了吗"), "看到了吗")


class UnansweredEscalationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = self.root / "app"
        self.app.mkdir()
        self.home = self.root / "hermes"
        self.queue = self.root / "phone"
        self.queue.mkdir()
        (self.home / "assistant").mkdir(parents=True)
        self.env_file = self.root / "phone.env"
        self.env_file.write_text("A7670_TRUSTED_CALLER='+12025550199'\n", encoding="utf-8")
        self.config = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
        self.store = Store(self.app)
        atomic_json(self.app / "config.json", self.config)
        self.store.save({})
        atomic_json(self.home / "assistant/config.json", {"platform": "feishu", "sender_id": "fixture", "enabled": True})
        with closing(sqlite3.connect(self.home / "assistant/assistant.sqlite3")) as db, db:
            db.executescript("CREATE TABLE kv (key TEXT, value TEXT); CREATE TABLE notices (status TEXT, created REAL, delivered REAL);")
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            db.executescript(
                """
                CREATE TABLE sessions (id TEXT, parent_session_id TEXT, source TEXT, user_id TEXT,
                    chat_type TEXT, created_source TEXT, title TEXT, last_activity_at REAL, started_at REAL);
                CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, active INT,
                    tool_calls TEXT, timestamp REAL);
                """
            )
        self.addCleanup(patch.stopall)
        patch.object(s, "voice_busy", return_value=False).start()
        patch.object(s, "life_context", return_value={"activity": "喝茶"}).start()
        patch.object(s, "PHONE_ENV", self.env_file).start()

    def _add_feishu_user(self, when, text="嗯嗯"):
        sid = "feishu-" + str(when.timestamp())
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)",
                       (sid, None, "feishu", "fixture", "dm", "feishu", "DM", when.timestamp(), when.timestamp()))
            db.execute("INSERT INTO messages(session_id, role, content, active, timestamp) VALUES (?,?,?,?,?)",
                       (sid, "user", text, 1, when.timestamp()))

    def _add_owner_phone(self, when, text="刚接了电话"):
        sid = "phone-" + str(when.timestamp())
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)",
                       (sid, None, "cli", "uid:1000", "dm", "cli", "通话12025550199", when.timestamp(), when.timestamp()))
            db.execute("INSERT INTO messages(session_id, role, content, active, timestamp) VALUES (?,?,?,?,?)",
                       (sid, "user", text, 1, when.timestamp()))

    def _seed_unanswered_feishu(self, sent_when, text="在忙吗？想你啦"):
        self.store.save({
            "last_dispatch": {"id": "msg-1", "at": sent_when.timestamp(), "action": "message", "reason_kind": "miss_you"},
            "last_proactive_feishu": {
                "id": "msg-1", "sent_at": sent_when.timestamp(),
                "text_excerpt": text, "reason": "miss_you",
                "source": "halna_proactive_call", "escalated_at": None,
            },
        })

    def _call_decision(self, emotion="upset"):
        return {
            "action": "call", "reason_kind": s.UNANSWERED, "emotion": emotion,
            "message_text": None,
            "call_task": {"goal": "问问怎么一直没回消息", "known_facts": ["刚发了飞书消息未回"], "constraints": [], "end_when": ["对方说明情况就收尾"]},
        }

    def test_message_send_records_last_proactive_feishu_with_0600_perms(self):
        self._add_feishu_user(at(12, 0), "刚吃完午饭")
        with patch.object(s, "should_roll", return_value=True):
            res = s.run(
                dry_run=False, force_eval=False, home=self.home, store=self.store, queue=self.queue,
                clock=lambda: at(14, 0),
                evaluate=lambda _: {"action": "message", "reason_kind": "life_chat", "emotion": "playful",
                                    "message_text": "下午茶想喝什么呀", "call_task": None},
                deliver=lambda _: {"sent": True},
            )
        self.assertEqual(res["result"], "message_sent")
        st = self.store.read()
        self.assertEqual(st["last_proactive_feishu"]["text_excerpt"], "下午茶想喝什么呀")
        self.assertIsNone(st["last_proactive_feishu"]["escalated_at"])
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)

    def test_unanswered_45min_and_75min_bypass_feishu_cooldown_and_escalate_once(self):
        self._add_feishu_user(at(13, 0), "下午要写点东西")
        self._seed_unanswered_feishu(at(14, 0), "在忙吗？想你啦")
        # At 14:25 (25 min < 40 min) -> blocked by contact_cooldown
        self.assertEqual(
            s.run(dry_run=True, force_eval=False, home=self.home, store=self.store, queue=self.queue, clock=lambda: at(14, 25))["result"],
            "contact_cooldown",
        )
        # At 14:50 (50 min, inside 150-min Feishu cooldown!) -> bypasses cooldown, feeds unanswered_feishu to model, queues call once
        seen_payload = {}
        def eval_capture(payload):
            seen_payload.update(payload)
            return self._call_decision("upset")
        with patch.object(s, "should_roll", return_value=True):
            res = s.run(dry_run=False, force_eval=False, home=self.home, store=self.store, queue=self.queue,
                        clock=lambda: at(14, 50), evaluate=eval_capture)
        self.assertEqual(res["result"], "call_queued")
        self.assertEqual(seen_payload["chance"], s.UNANSWERED)
        self.assertEqual(seen_payload["unanswered_feishu"]["elapsed_minutes"], 50)
        self.assertIn("想你啦", seen_payload["unanswered_feishu"]["text_excerpt"])
        # Marked escalated_at -> cannot escalate a second time even if queue cleared
        st = self.store.read()
        self.assertIsNotNone(st["last_proactive_feishu"]["escalated_at"])
        self.assertIsNone(s.unanswered_feishu_candidate(self.home, self.config, st, at(15, 20), at(13, 0).timestamp()))

    def test_feishu_reply_or_owner_phone_call_cancels_escalation(self):
        self._seed_unanswered_feishu(at(14, 0))
        # Feishu reply after sent_at cancels
        self._add_feishu_user(at(14, 20), "刚忙完！")
        self.assertEqual(
            s.run(dry_run=True, force_eval=False, home=self.home, store=self.store, queue=self.queue, clock=lambda: at(15, 0))["result"],
            "contact_cooldown",
        )
        # Fresh test: owner phone call after sent_at also cancels
        self._seed_unanswered_feishu(at(15, 0))
        self._add_owner_phone(at(15, 15), "喂，刚看到你消息")
        self.assertIsNone(s.unanswered_feishu_candidate(self.home, self.config, self.store.read(), at(16, 0), at(14, 20).timestamp()))

    def test_quiet_hours_dnd_call_cooldown_and_expiry_still_block(self):
        # Hard quiet 02:00-09:00 blocks
        self._seed_unanswered_feishu(at(2, 0))
        self.assertEqual(
            s.run(dry_run=True, force_eval=False, home=self.home, store=self.store, queue=self.queue, clock=lambda: at(3, 0))["result"],
            "hard_quiet",
        )
        # 00:00-02:00 sleep-only blocks unanswered escalation
        self._seed_unanswered_feishu(at(23, 50, day=27))
        self.assertEqual(
            s.run(dry_run=True, force_eval=False, home=self.home, store=self.store, queue=self.queue, clock=lambda: at(0, 45, day=28))["result"],
            "contact_cooldown",
        )
        # Muted blocks
        self._seed_unanswered_feishu(at(14, 0))
        self.store.update({"mute_until": at(20, 0).isoformat()}, at(14, 10))
        self.assertEqual(
            s.run(dry_run=True, force_eval=False, home=self.home, store=self.store, queue=self.queue, clock=lambda: at(15, 0))["result"],
            "muted",
        )
        # 300-min outbound call cooldown blocks
        self.store.update({"unmute": True}, at(14, 15))
        receipt = self.queue / "old-call.json"
        atomic_json(receipt, {"status": "completed"})
        os.utime(receipt, (at(13, 0).timestamp(), at(13, 0).timestamp()))
        self.assertEqual(
            s.run(dry_run=True, force_eval=False, home=self.home, store=self.store, queue=self.queue, clock=lambda: at(15, 0))["result"],
            "outbound_cooldown",
        )
        # >180 min expired does not escalate
        self.assertIsNone(s.unanswered_feishu_candidate(self.home, self.config, self.store.read(), at(17, 30), None))

    def test_unanswered_validation_forbids_message_and_calm_call(self):
        ch = s.Chance(s.UNANSWERED, probability=0.6)
        # Valid worried/upset calls pass
        for emo in ("worried", "upset", "blue"):
            d = s.validate_decision(self._call_decision(emo), ch)
            self.assertEqual(d["action"], "call")
            self.assertIn(PHONE_MARKER, d["call_task"]["constraints"])
        # Message action forbidden for unanswered escalation
        with self.assertRaises(ValueError):
            s.validate_decision({"action": "message", "reason_kind": s.UNANSWERED, "emotion": "playful",
                                 "message_text": "再问一遍", "call_task": None}, ch)
        # Calm call forbidden
        with self.assertRaises(ValueError):
            s.validate_decision(self._call_decision("calm"), ch)

    def test_assistant_reconcile_syncs_delivered_checkin(self):
        sys.path.insert(0, str(Path.home() / ".hermes/plugins"))
        from halna_assistant.assistant import Assistant
        (self.home / "assistant/assistant.sqlite3").unlink(missing_ok=True)
        (self.home / "plugins/halna_proactive").mkdir(parents=True, exist_ok=True)
        (self.home / "plugins/halna_proactive/plugin.yaml").write_text("name: halna_proactive\n", encoding="utf-8")
        a = Assistant(self.home, clock=lambda: at(13, 35).timestamp())
        with a.connection() as db:
            db.execute("INSERT INTO notices VALUES (?,?,?,?,?,?,?,?,NULL)",
                       ("tok-1", "2026-11-28", "13:30", "饮食与运动", "checkin", at(13, 30).timestamp(), "exec-1", "pending"))
        with patch("halna_proactive.state.Store", return_value=self.store):
            a.reconcile(lambda eid: {"status": "completed", "delivery_outcome": "delivered"})
        st = self.store.read()
        self.assertEqual(st["last_proactive_feishu"]["source"], "halna_personal_checkin")
        self.assertIn("饮食与运动", st["last_proactive_feishu"]["text_excerpt"])


if __name__ == "__main__":
    unittest.main()
