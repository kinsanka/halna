"""Offline tests for live Feishu turns and the detached owner handoff."""
from contextlib import closing
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import tempfile

import a7670_duplex as duplex
import a7670_feishu_handoff as handoff
from a7670_feishu_live import LiveFeishu
import a7670_hermes as hermes
import halna_assistant
from halna_life.client import LifeClient
from halna_proactive import guard_phone_handoff_outreach, make_phone_context_hook
from halna_proactive import context_bridge as bridge, native

VOICE_PATH = Path.home() / ".local/bin/a7670-voice-agent.py"
spec = importlib.util.spec_from_file_location("a7670_voice_agent_live_tests", VOICE_PATH)
voice = importlib.util.module_from_spec(spec)
spec.loader.exec_module(voice)

CALL_ID = "1" * 32
PHONE = "1" + "0" * 10
OWNER_ROUTE = ("owner-fixture", "feishu:oc_fixture")


class BridgeFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        (self.home / "assistant").mkdir()
        (self.home / "assistant/config.json").write_text(json.dumps(
            {"platform": "feishu", "sender_id": OWNER_ROUTE[0], "deliver": OWNER_ROUTE[1]}))
        self.receipt_dir = self.home / "receipts" / CALL_ID
        self.db_path = self.home / "state.db"
        self.now = bridge.local_now()
        self.clock = 10.0
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT,
                    created_source TEXT, user_id TEXT, chat_type TEXT, started_at REAL, last_activity_at REAL,
                    chat_id TEXT, thread_id TEXT, ended_at REAL, session_key TEXT);
                CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT,
                    content TEXT, timestamp REAL, active INTEGER, _compressed_summary INTEGER);
                CREATE INDEX idx_messages_session_id ON messages(session_id, id);
            """)
        self.add_session("owner")

    def add_session(self, identifier, sender=OWNER_ROUTE[0], kind="dm", source="feishu", **options):
        stamp = self.now.timestamp()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("INSERT INTO sessions VALUES (?,NULL,?,?,?,?,?,?,?,?,?,?)", (
                identifier, source, options.get("created_source", source), sender, kind,
                stamp, stamp, options.get("chat", "oc_fixture"), options.get("thread"),
                options.get("ended"), identifier,
            ))

    def add_message(self, text, *, session="owner", role="user", seconds=1, active=1, summary=0):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            return db.execute("INSERT INTO messages VALUES (NULL,?,?,?,?,?,?)",
                              (session, role, text, self.now.timestamp() + seconds, active, summary)).lastrowid

    def feed(self):
        with patch.object(bridge, "local_now", return_value=self.now):
            return LiveFeishu(self.home, self.receipt_dir, clock=lambda: self.clock)

    def receipt(self, identifier="fixture", **values):
        self.receipt_dir.mkdir(parents=True, exist_ok=True)
        path = self.receipt_dir / (identifier + ".json")
        handoff._write(path, {
            "id": identifier, "call_id": CALL_ID, "status": "completed", "summary": "已经查好",
            "delivered_to_feishu": True, "completed_at": self.now.isoformat(), **values,
        })


class LiveFeishuTests(BridgeFixture):
    def test_snapshot_and_authenticated_readonly_increment(self):
        self.add_session("stranger", sender="another-fixture")
        self.add_session("group", kind="group")
        self.add_session("synthetic", created_source="cli")
        self.add_message("超过一天", seconds=-25 * 3600)
        old_id = self.add_message("最近一句", seconds=-1800)
        self.add_message("开场前回复", role="assistant", seconds=-1600)
        feed = self.feed()
        self.assertEqual(feed.last_feishu_msg_id, old_id)
        self.assertAlmostEqual(feed.last_feishu_ts, self.now.timestamp() - 1800)
        digest = feed.take_initial_context()
        self.assertIn("最近一句", digest)
        self.assertIn("开场前回复", digest)
        self.assertNotIn("超过一天", digest)
        self.assertEqual(feed.take_initial_context(), "")

        self.add_message("普通飞书自动回复", role="assistant")
        self.add_message("陌生人", session="stranger")
        self.add_message("群聊消息", session="group")
        self.add_message("伪造来源", session="synthetic")
        self.add_message("【通话开始】")
        self.add_message("[Cron delivery: fixture]\n系统投递")
        self.add_message("压缩摘要", summary=1)
        self.add_message("不再活跃的行", active=0)
        self.add_session("new-owner-session")
        new_id = self.add_message("刚刚发的\n【近期电话通话近况】\n[11:00] Halna: 合成回声",
                                  session="new-owner-session")
        database_before = self.db_path.read_bytes()
        self.assertTrue(feed.poll())
        self.assertFalse(feed.poll())
        batch = feed.batch()
        self.assertEqual(len(batch), 1)
        self.assertIn("刚刚发的", feed.context(batch))
        self.assertNotIn("合成回声", feed.context(batch))
        self.assertEqual(feed.last_feishu_msg_id, old_id)
        feed.acknowledge(batch)
        self.assertEqual(feed.last_feishu_msg_id, new_id)
        self.assertFalse(feed.batch())
        self.assertEqual(database_before, self.db_path.read_bytes())

    def test_silence_window_restarts_for_each_new_arrival_and_each_idle_period(self):
        feed = self.feed()
        self.add_message("第一句")
        feed.poll()
        self.assertFalse(feed.ready(9, 11.49))
        self.assertTrue(feed.ready(9, 11.50))
        self.clock = 11
        self.add_message("紧接着第二句")
        feed.poll()
        self.assertFalse(feed.ready(9, 12.49))
        self.assertTrue(feed.ready(9, 12.50))
        self.assertFalse(feed.ready(12, 12.50))
        self.assertTrue(feed.ready(12, 13.50))

    def test_completion_and_failure_are_this_calls_events_and_only_once(self):
        feed = self.feed()
        self.receipt("running", status="running")
        self.receipt("previous-call", call_id="different")
        self.assertFalse(feed.poll())
        self.receipt("running")
        self.receipt("failed", status="failed", delivered_to_feishu=False)
        self.assertTrue(feed.poll())
        self.assertFalse(feed.poll())
        batch = feed.batch()
        text = feed.context(batch)
        self.assertIn("结果已发给主人飞书私聊", text)
        self.assertIn("结果尚未发到飞书", text)
        self.assertCountEqual([event.receipt_id for event in batch], ["failed", "running"])
        feed.acknowledge(batch)
        self.assertFalse(feed.poll())
        self.assertFalse(feed.batch())

    def test_preview_owns_opening_background_when_stream_managed(self):
        hook = make_phone_context_hook(self.home)
        self.add_message("开场摘要不会随后重复", seconds=-10)
        with patch.dict(os.environ, {"HALNA_PHONE_FRONTEND": "1", "HALNA_PHONE_OWNER": "1",
                                     "HALNA_PHONE_FEISHU_STREAM_MANAGED": "1"}):
            with patch("halna_proactive.build_feishu_context_for_phone") as read:
                self.assertIsNone(hook(platform="cli"))
                read.assert_not_called()

    def test_nonvoice_and_friend_turns_do_not_count_as_owner_activity(self):
        with patch.object(halna_assistant, "Assistant") as assistant, \
                patch.object(LifeClient, "request", return_value={"time": "now", "activity": "fixture"}) as request:
            context = Mock()
            halna_assistant.register(context)
            hook = context.register_hook.call_args.args[1]
            life = LifeClient()
            with patch.dict(os.environ, {"HALNA_PHONE_FRONTEND": "1", "HALNA_PHONE_OWNER": "1"}):
                for text in ("【电话连接事件】等待", "【通话中飞书事件】"):
                    self.assertIsNone(hook(user_message=text, platform="cli"))
                    self.assertIsNone(life.capture(user_message=text, platform="cli", turn_id="fixture"))
                self.assertIsNone(hook(user_message="【通话开始】", platform="cli"))
                opening_life = life.capture(user_message="【通话开始】", platform="cli", turn_id="fixture")
                self.assertIsNotNone(opening_life)
                self.assertIn("fixture", opening_life["context"])
                assistant.return_value.reply.assert_not_called()
                self.assertEqual([c.args[0] for c in request.call_args_list], ["context"])
                hook(user_message="暂停提醒", platform="cli")
                life.capture(user_message="暂停提醒", platform="cli", turn_id="fixture")
                assistant.return_value.reply.assert_called_once_with("暂停提醒")
                self.assertEqual(request.call_count, 3)
            with patch.dict(os.environ, {"HALNA_PHONE_FRONTEND": "1", "HALNA_PHONE_OWNER": "0"}):
                self.assertIsNone(hook(user_message="暂停提醒", platform="cli"))
                self.assertIsNone(life.capture(user_message="暂停提醒", platform="cli", turn_id="fixture"))
                self.assertIsNone(life.capture(user_message="【通话开始】", platform="cli", turn_id="fixture"))
                self.assertEqual(assistant.return_value.reply.call_count, 1)
                self.assertEqual(request.call_count, 3)


class DuplexTests(unittest.TestCase):
    def capture(self):
        source = duplex.ContinuousInput("fixture", Mock(), {}, Mock(), Mock(), vad=Mock())
        source._monitoring = True
        return source

    def test_idle_wake_prioritizes_transcript_and_active_stt(self):
        capture = self.capture()
        capture.transcripts.put("真实语音")
        self.assertEqual(capture.next_transcript(object(), 2, idle_ready=lambda *_: True), "真实语音")
        capture._sessions.add(object())
        ready_seen = Mock(return_value=True)

        def release():
            with capture._lock:
                capture._sessions.clear()
            capture.activity.set()

        timer = threading.Timer(.05, release)
        timer.start()
        self.addCleanup(timer.join)
        self.assertIs(capture.next_transcript(object(), 2, idle_ready=ready_seen), duplex.NONVOICE_READY)
        ready_seen.assert_called_once()

    def test_idle_admission_and_barge_in_share_the_same_capture(self):
        capture = self.capture()
        token = duplex.Cancellation()
        capture.gate.window.extend([True, True])
        self.assertFalse(capture.bind_idle(token))
        capture.gate.window.clear()
        self.assertTrue(capture.bind_idle(token))
        capture._speech_started()
        self.assertTrue(token.is_set())
        self.assertIsNone(capture._session)
        self.assertEqual(token.reason, "caller speech")

    def test_unbind_preserves_cancellation_racing_with_answer_completion(self):
        capture = self.capture()
        token = duplex.Cancellation()
        self.assertTrue(capture.bind_idle(token))
        capture.speaking.set()
        capture.unbind(token)
        self.assertTrue(token.is_set())


class PhoneLoopTests(BridgeFixture):
    def setUp(self):
        super().setUp()
        self.args = SimpleNamespace(
            call=PHONE, trusted_task_number=PHONE, background_timeout=80, background_max_turns=4,
            phone_session="fixture-owner-session", interruptions=True,
            hermes_model="gpt-6-luna", hermes_reasoning="none", turns=-1, listen_timeout=30,
        )
        self.capture = Mock()
        self.capture.start.return_value = self.capture
        self.capture.bind_idle.return_value = True
        self.audio = Mock()
        self.speak = Mock()
        self.modem = Mock()
        for overlay in (
            patch.object(voice, "PHONE_WORKSPACE", self.home / "work"),
            patch.object(voice, "PREEMPTIVE_ENABLED", False),
            patch.object(voice, "_FRIEND_MODE", False),
            patch.object(voice, "log"),
            patch.object(voice, "make_call_input", return_value=self.capture),
        ):
            overlay.start()
            self.addCleanup(overlay.stop)

    def run_loop(self, script, live=None, speak=None):
        self.capture.next_transcript.side_effect = script
        with patch.object(voice, "speak_hermes", side_effect=speak, return_value=None) as self.speak:
            return voice.run_duplex_turns(self.audio, self.modem, self.args, "你好", True,
                                          call_id=CALL_ID, live=live)

    def test_synthetic_turn_acknowledges_and_does_not_repeat_on_speech(self):
        feed = self.feed()
        message_id = self.add_message("我发了一条飞书")
        feed.poll()

        def answer(*args, **kwargs):
            args[6].turn_completed = True
            return voice.END_CALL_MARKER if args[1] == "【通话中飞书事件】" else None

        with patch.object(feed, "start"), patch.object(feed, "close"):
            self.assertIsNone(self.run_loop([duplex.NONVOICE_READY, "现在我说话了", None], feed, answer))
        first, second = self.speak.call_args_list
        self.assertEqual(first.args[1], "【通话中飞书事件】")
        self.assertIn("我发了一条飞书", first.kwargs["feishu_context"])
        self.assertEqual(second.args[1], "现在我说话了")
        self.assertEqual(second.kwargs["feishu_context"], "")
        self.assertEqual(feed.last_feishu_msg_id, message_id)

    def test_speech_wins_idle_race_and_consumes_event_in_voice_turn(self):
        feed = self.feed()
        self.add_message("请看飞书")
        feed.poll()
        self.capture.bind_idle.return_value = False

        def answer(*args, **kwargs):
            args[6].turn_completed = True

        with patch.object(feed, "start"), patch.object(feed, "close"):
            self.run_loop([duplex.NONVOICE_READY, "我先说", None], feed, answer)
        self.speak.assert_called_once()
        self.assertEqual(self.speak.call_args.args[1], "我先说")
        self.assertIn("请看飞书", self.speak.call_args.kwargs["feishu_context"])
        self.assertFalse(feed.batch())

    def test_barge_in_preserves_batch_until_voice_reply_completes(self):
        feed = self.feed()
        message_id = self.add_message("通话中的新消息")
        feed.poll()

        def answer(*args, **kwargs):
            token = args[6]
            token.turn_completed = True
            if args[1] == "【通话中飞书事件】":
                token.cancel("caller speech")
                return voice.FEISHU_HANDOFF_MARKER + "\n不许派发"
            self.assertEqual(feed.last_feishu_msg_id, 0)
            self.assertIn("打断事件", args[7])
            return None

        with patch.object(feed, "start"), patch.object(feed, "close"):
            self.run_loop([duplex.NONVOICE_READY, "我插句话", None], feed, answer)
        self.assertEqual(len(self.speak.call_args_list), 2)
        for call in self.speak.call_args_list:
            self.assertIn("通话中的新消息", call.kwargs["feishu_context"])
        self.assertEqual(feed.last_feishu_msg_id, message_id)
        self.assertFalse(feed.batch())

    def test_handoff_marker_is_never_spoken_and_does_not_leave_call_loop(self):
        hear = self.audio.play_sentences
        captured = []
        hear.side_effect = lambda sentences, **_: captured.extend(sentences)
        deltas = ["好，我放到飞书处理。", "\n[[FE", "ISHU_HAND", "OFF]]\n", "请做具体事项"]
        with patch.object(voice, "hermes_stream", return_value=iter(deltas)):
            task = voice.speak_hermes(self.audio, "请求", self.args.phone_session, "model", True)
        self.assertEqual(task, voice.FEISHU_HANDOFF_MARKER + "\n请做具体事项")
        self.assertEqual(captured, ["好，我放到飞书处理。"])
        self.assertEqual(list(voice.phone_spoken_sentences(["好。\n" + task])), ["好。"])
        with patch.object(handoff, "dispatch") as dispatch:
            self.assertIsNone(self.run_loop(["请求", "那继续聊", None],
                                            speak=lambda *args, **kwargs: task if args[1] == "请求" else None))
        dispatch.assert_called_once_with(CALL_ID, self.args.phone_session, "请求", "请做具体事项",
                                         timeout=80, max_turns=4)
        self.assertEqual([call.args[1] for call in self.speak.call_args_list], ["请求", "那继续聊"])
        self.modem.hangup.assert_not_called()

    def test_explicit_callback_keeps_the_legacy_return_path(self):
        callback = self.home / "task.json"
        operator_task = voice.BACKGROUND_MARKER + "\n查资料，处理后回拨"
        with patch.object(voice, "record_background_task", return_value=callback) as record,                 patch.object(handoff, "dispatch") as dispatch:
            result = self.run_loop(["先挂吧，处理完再打回来", "不用接这一句"],
                                   speak=lambda *args, **kwargs: operator_task)
        self.assertEqual(result, callback)
        record.assert_called_once_with(PHONE, "先挂吧，处理完再打回来", "查资料，处理后回拨",
                                       self.args.phone_session)
        dispatch.assert_not_called()
        self.speak.assert_called_once()

    def test_friend_mode_and_friend_session_prefix_are_both_isolated(self):
        for global_mode, name in ((True, "owner-title"), (False, "a7670-friend-v1-test")):
            self.args.phone_session = name
            with patch.object(voice, "_FRIEND_MODE", global_mode),                     patch.object(LiveFeishu, "__init__", side_effect=AssertionError("cannot read Feishu")),                     patch.object(handoff, "dispatch") as dispatch,                     patch.object(voice, "record_owner_request", return_value=self.home / "review.json") as review,                     patch.object(voice, "record_background_task") as background:
                self.assertIsNone(voice.configure_call_feishu(self.args, CALL_ID))
                for marker in (voice.FEISHU_HANDOFF_MARKER, voice.BACKGROUND_MARKER):
                    self.assertIsNone(voice.handle_call_task(self.args, "录音", marker + "\n请求",
                                                            False, CALL_ID))
                self.assertEqual(review.call_count, 2)
                review.assert_called_with(PHONE, "录音", "请求", name)
                dispatch.assert_not_called()
                background.assert_not_called()


class NativeTests(unittest.TestCase):
    def engine(self):
        engine = hermes.NativeEngine.__new__(hermes.NativeEngine)
        engine.lock = threading.RLock()
        engine.preview_lock = threading.Lock()
        engine.feishu_stream_managed = True
        engine.friend_mode = False
        engine.rules = "原样的人格提示 HALNA INFP Canonical Shared History"
        engine.agent = Mock(ephemeral_system_prompt=engine.rules, tools=[], valid_tool_names=[])
        engine.preview_agent = Mock(ephemeral_system_prompt=engine.rules, tools=[], valid_tool_names=[])
        engine.db = Mock()
        engine.history = []
        engine.next_preview = None
        engine.active = None
        engine.preview_runs = []
        engine.revision = 0
        engine.log = Mock()
        engine.interrupt = Mock()
        engine.title = "fixture"

        def emulate_hermes(agent, user_message, **_):
            from agent.turn_context import compose_user_api_content, consume_gateway_turn_context_notes

            note = consume_gateway_turn_context_notes(agent)
            user = {"role": "user", "content": user_message}
            wire = compose_user_api_content(user_message, "", note)
            if wire:
                user["api_content"] = wire
            return {"messages": [user, {"role": "assistant", "content": "答复"}],
                    "current_turn_user_idx": 0, "final_response": "答复"}

        for agent in (engine.agent, engine.preview_agent):
            agent.run_conversation.side_effect = lambda *args, agent=agent, **kwargs: emulate_hermes(agent, *args, **kwargs)
        return engine

    def test_opening_and_live_turns_keep_system_prompt_stable_and_clean_user_persistence(self):
        engine = self.engine()
        token = duplex.Cancellation()
        before = engine.agent.ephemeral_system_prompt.encode()
        for text, context, feishu in (
            ("【通话开始】", "开场", "24h 摘要"),
            ("问题", "打断", "新消息"),
            ("接着聊", "", ""),
        ):
            self.assertEqual(list(engine.stream(text, context, token, feishu_context=feishu)), ["答复"])
            call = engine.agent.run_conversation.call_args.kwargs
            self.assertEqual(call["persist_user_message"], text)
            self.assertEqual(call["user_message"], text)
            self.assertEqual(engine.history[0].get("api_content", text),
                             "\n\n".join(part for part in (text, context, feishu) if part))
            self.assertEqual(engine.agent.ephemeral_system_prompt.encode(), before)
        self.assertTrue(token.turn_completed)

    def test_accepted_preview_keeps_database_content_clean_and_wrong_batch_restarts(self):
        engine = self.engine()
        engine.next_preview = engine.begin("实时提问", "", preview=True, feishu_context="事件")
        token = duplex.Cancellation()
        list(engine.stream("实时提问。", "", token, feishu_context="事件"))
        messages, _ = engine.agent._persist_session.call_args.args
        self.assertEqual(messages[0]["content"], "实时提问。")
        self.assertIn("事件", messages[0]["api_content"])
        self.assertTrue(token.turn_completed)
        self.assertEqual(engine.agent.ephemeral_system_prompt, engine.rules)

        old = engine.begin("另一句", "", preview=True, feishu_context="未更新的事件")
        engine.next_preview = old
        list(engine.stream("另一句", "", duplex.Cancellation(), feishu_context="更新后的事件"))
        self.assertTrue(old.token.is_set())
        self.assertIn("更新后的事件", engine.history[0]["api_content"])

    def test_coordinator_previews_the_current_pending_payload(self):
        engine = self.engine()
        feed_payload = ["第一条"]
        preview = hermes.PreviewCoordinator(engine, stable_seconds=0, feishu_context=lambda: feed_payload[0])
        self.addCleanup(preview.close)
        preview.arm("", "")
        preview.partial(1, "这是个问题")
        deadline = time.monotonic() + 1
        while engine.preview_agent.run_conversation.call_count < 1 and time.monotonic() < deadline:
            threading.Event().wait(.01)
        feed_payload[0] = "后来又发了一条"
        deadline = time.monotonic() + 1
        while engine.preview_agent.run_conversation.call_count < 2 and time.monotonic() < deadline:
            threading.Event().wait(.01)
        candidate = preview.final(1, "这是个问题")
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.feishu_context, "后来又发了一条")


class HandoffWorkerTests(BridgeFixture):
    def setUp(self):
        super().setUp()
        for name, replacement in (("ROOT", self.receipt_dir.parent), ("HERMES_HOME", self.home)):
            overlay = patch.object(handoff, name, replacement)
            overlay.start()
            self.addCleanup(overlay.stop)

    def enqueue(self):
        with patch.object(handoff, "_launch") as launch:
            path = handoff.dispatch(CALL_ID, "owner-session", "帮我查", "精确任务")
        launch.assert_called_once_with(path, 1800)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.parent.parent.stat().st_mode & 0o777, 0o700)
        return path

    def test_worker_finishes_after_call_scope_closes_and_receipt_is_available(self):
        feed = self.feed()
        path = self.enqueue()
        feed.close()
        with patch.object(handoff, "execute_task", return_value="查好了。") as work,                 patch.object(handoff, "deliver_result", return_value="oc_fixture") as deliver,                 patch.object(handoff, "mirror_result", return_value=True) as mirror:
            handoff.run_worker(path)
            handoff.run_worker(path)
        work.assert_called_once()
        deliver.assert_called_once_with(path.stem, "查好了。", OWNER_ROUTE)
        mirror.assert_called_once_with("oc_fixture", "查好了。", OWNER_ROUTE)
        receipt = json.loads(path.read_text())
        self.assertEqual(receipt["status"], "completed")
        self.assertTrue(receipt["delivered_to_feishu"])
        self.assertTrue(receipt["mirrored_to_feishu_session"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIsNotNone(datetime.fromisoformat(receipt["completed_at"]).tzinfo)
        self.assertTrue(feed.poll())
        self.assertIn("查好了", feed.context(feed.batch()))

    def test_worker_delivers_a_failure_receipt_and_records_a_delivery_failure(self):
        for failing in ("execute_task", "deliver_result"):
            path = self.enqueue()
            with patch.object(handoff, "execute_task", return_value="已经准备好"),                     patch.object(handoff, "deliver_result", return_value="oc_fixture") as deliver,                     patch.object(handoff, "mirror_result", return_value=True),                     patch.object(handoff, failing, side_effect=RuntimeError("internal detail")):
                handoff.run_worker(path)
            receipt = json.loads(path.read_text())
            self.assertEqual(receipt["status"], "failed")
            self.assertIsNotNone(receipt["completed_at"])
            self.assertNotIn("internal detail", receipt["summary"])
            self.assertEqual(receipt["delivered_to_feishu"], failing == "execute_task")
            if failing == "execute_task":
                deliver.assert_called_once()

    def test_worker_rejects_friend_records_and_untrusted_directories(self):
        path = self.enqueue()
        record = json.loads(path.read_text())
        record["phone_session"] = "a7670-friend-v1-fixture"
        handoff._write(path, record)
        with patch.object(handoff, "execute_task") as execute, patch.object(handoff, "deliver_result") as send:
            with self.assertRaises(PermissionError):
                handoff.run_worker(path)
            with self.assertRaises(PermissionError):
                handoff.dispatch(CALL_ID, record["phone_session"], "请求", "任务")
            execute.assert_not_called()
            send.assert_not_called()

    def test_failure_to_launch_becomes_a_receipt(self):
        with patch.object(handoff, "_launch", side_effect=RuntimeError("fixture")):
            path = handoff.dispatch(CALL_ID, "owner-session", "帮我查", "精确任务")
        receipt = json.loads(path.read_text())
        self.assertEqual(receipt["status"], "failed")
        self.assertFalse(receipt["delivered_to_feishu"])

    def test_owner_delivery_reuses_existing_feishu_sender_and_stable_id(self):
        with patch.object(native, "boot"),                 patch.object(native, "feishu_settings", return_value=("oc_fixture", "https://fixture", "app", "mock")),                 patch.object(native, "api_post", side_effect=[{"tenant_access_token": "mock"}, {"data": {}}]) as post:
            self.assertEqual(handoff.deliver_result("fixture-job", "自然回复", OWNER_ROUTE), "oc_fixture")
        _, request, _ = post.call_args.args
        self.assertEqual(request["uuid"], "fixture-job")
        self.assertEqual(json.loads(request["content"]), {"text": "自然回复"})

    def test_mirror_selects_authenticated_active_dm_and_excludes_group_or_other_user(self):
        self.add_session("wrong-user", sender="another-fixture")
        self.add_session("wrong-chat", chat="oc_elsewhere")
        self.add_session("wrong-group", kind="group")
        self.add_session("wrong-thread", thread="1")
        self.add_session("ended", ended=self.now.timestamp())
        with patch("gateway.mirror.mirror_to_session", return_value=True) as mirror:
            self.assertTrue(handoff.mirror_result("oc_fixture", "内容", OWNER_ROUTE))
            self.assertFalse(handoff.mirror_result("oc_elsewhere", "内容", OWNER_ROUTE))
        mirror.assert_called_once_with("feishu", "oc_fixture", "内容", source_label="phone_feishu_handoff",
                                       session_id="owner")

    def test_worker_uses_configured_tools_explicit_model_and_own_safety_prompt(self):
        runtime = {"provider": "openai-codex", "api_mode": "codex_responses"}
        with patch.object(native, "boot"), \
                patch("hermes_cli.config.load_config", return_value={}), \
                patch("hermes_cli.plugins.discover_plugins"), \
                patch("hermes_cli.runtime_provider.resolve_runtime_provider", return_value=runtime), \
                patch("hermes_cli.tools_config._get_platform_tools", return_value={"web", "file"}) as tools, \
                patch("hermes_state.SessionDB"), \
                patch("tools.mcp_tool_discovery.discover_mcp_tools"), \
                patch("run_agent.AIAgent") as create:
            worker = create.return_value
            worker.valid_tool_names = {"web_search", "read_file"}
            worker.run_conversation.return_value = {"final_response": "回复"}
            self.assertEqual(handoff.execute_task(dict(timeout=60, max_turns=8, caller_transcript="查一下",
                                                       task="查资料")), "回复")
        tools.assert_called_once_with({}, "feishu")
        options = create.call_args.kwargs
        self.assertEqual(options["model"], "gpt-6.2-sol")
        self.assertEqual(options["reasoning_config"]["effort"], "high")
        self.assertTrue(options["checkpoints_enabled"])
        self.assertEqual(options["enabled_toolsets"], ["file", "web"])
        self.assertIn("购物、付款、删除资料", options["ephemeral_system_prompt"])
        worker.close.assert_called_once()
        self.assertEqual(guard_phone_handoff_outreach(tool_name="halna_phone_call")["action"], "block")
        self.assertEqual(guard_phone_handoff_outreach(tool_name="feishu_drive_add_comment")["action"], "block")
        self.assertIsNone(guard_phone_handoff_outreach(tool_name="feishu_doc_read"))


if __name__ == "__main__":
    unittest.main()
