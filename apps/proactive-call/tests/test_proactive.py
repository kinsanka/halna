"""Regression checks using private temporary Hermes, clock and queue fixtures."""
from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from halna_proactive import Tools, is_owner
from halna_proactive.phone_guard import proactive_phone_claim
from halna_proactive import scheduler as s
from halna_proactive.state import PHONE_MARKER, Store, TZ, active_overrides, atomic_json, short_text

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config.json"


def at(hour, minute=0, day=28):
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ)


def response(action, kind, emotion="calm"):
    return {
        "action": action, "reason_kind": kind, "emotion": emotion,
        "message_text": "今天还好吗？" if action == "message" else None,
        "call_task": ({"goal": "轻声问候", "known_facts": [], "constraints": [], "end_when": []}
                      if action == "call" else None),
    }


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.app = self.root / "app"
        self.app.mkdir()
        self.home = self.root / "hermes"
        self.queue = self.root / "phone"
        self.queue.mkdir()
        (self.home / "assistant").mkdir(parents=True)
        self.config = json.loads(DEFAULT_CONFIG.read_text())
        self.store = Store(self.app)
        atomic_json(self.app / "config.json", self.config)
        self.store.save({})
        atomic_json(self.home / "assistant/config.json",
                    {"platform": "feishu", "sender_id": "fixture", "enabled": True})
        with closing(sqlite3.connect(self.home / "assistant/assistant.sqlite3")) as db, db:
            db.executescript("""
                CREATE TABLE kv (key TEXT, value TEXT);
                CREATE TABLE notices (status TEXT, created REAL, delivered REAL);
            """)
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            db.executescript("""
                CREATE TABLE sessions (id TEXT, parent_session_id TEXT, source TEXT, user_id TEXT,
                    chat_type TEXT, created_source TEXT, title TEXT, last_activity_at REAL, started_at REAL);
                CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, active INT,
                    tool_calls TEXT, timestamp REAL);
            """)
        self.addCleanup(patch.stopall)
        patch.object(s, "voice_busy", return_value=False).start()
        patch.object(s, "life_context", return_value={"activity": "散步"}).start()

    def opportunity(self, when, seen=None, recent=()):
        state = self.store.read()
        mode = s.allowed_time(self.config, state, when)
        return s.schedule_chance(self.config, state, when, mode, seen.timestamp() if seen else None, recent)

    def execute(self, clock, *, evaluator=None, dry=True, force=False, deliver=None):
        return s.run(dry_run=dry, force_eval=force, home=self.home, store=self.store, queue=self.queue,
                     clock=lambda: clock, evaluate=evaluator, deliver=deliver)

    def user(self, now, text="在看书", *, user="fixture", source="feishu", title="普通会话", child=False):
        identifier = "session-" + str(now.timestamp()) + user
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)", (
                identifier, "parent" if child else None, source, user, "dm", source, title,
                now.timestamp(), now.timestamp()))
            db.execute("INSERT INTO messages(session_id, role, content, active, timestamp) VALUES (?,?,?,?,?)",
                       (identifier, "user", text, 1, now.timestamp()))

    def test_hard_quiet_edges_and_explicit_early_wake(self):
        for moment in (at(2), at(5, 30), at(8, 59)):
            self.assertEqual(self.execute(moment)["result"], "hard_quiet")
        self.store.update({"wake_window": {"date": "2026-11-29", "start": "08:30", "end": "09:15"}},
                          at(18))
        self.assertEqual(self.execute(at(8, 29, 29))["result"], "hard_quiet")
        self.assertEqual(self.opportunity(at(8, 30, 29))[1].kind, s.WAKE)
        self.assertEqual(self.opportunity(at(9, 30, 29)), ("", None))
        self.assertEqual(self.opportunity(datetime(2026, 11, 30, 9, 15, tzinfo=TZ))[1].kind, s.WAKE)

    def test_midnight_only_sleep_requires_recent_activity(self):
        self.assertEqual(self.opportunity(at(1), at(0, 55))[1].kind, s.SLEEP)
        self.assertEqual(self.opportunity(at(1), at(23, 59, 27))[0], "owner_not_recently_active")
        recent = [{"who": "user", "text": "已经躺下了别催了"}]
        self.assertEqual(self.opportunity(at(1), at(0, 55), recent)[0], "owner_said_goodnight")
        self.store.save({"sleep_sent_dates": ["2026-11-28"]})
        self.assertEqual(self.opportunity(at(1), at(0, 54))[0], "sleep_already_handled")

    def test_wake_activity_and_one_contact_per_day(self):
        self.assertEqual(self.opportunity(at(9, 10), at(8, 50))[0], "owner_already_active")
        self.assertEqual(self.opportunity(at(9, 10), at(1))[1].kind, s.WAKE)
        self.store.save({"wake_sent_date": "2026-11-28"})
        self.assertEqual(self.opportunity(at(9, 20))[0], "wake_already_contacted")
        self.assertEqual(self.opportunity(at(9, 20, 29))[1].kind, s.WAKE)

    def test_early_sleep_then_resets(self):
        self.store.update({"sleep_window": {"date": "2026-11-28", "start": "23:00", "end": "00:15", "voice": True}}, at(18))
        self.assertEqual(self.opportunity(at(23, 12), at(22, 50))[1],
                         s.Chance(s.SLEEP, ("2026-11-29",), voice=True))
        self.assertEqual(self.opportunity(at(0, 30, 29), at(0, 20, 29))[0], "sleep_only")
        self.assertNotIn("sleep_window", active_overrides(self.store.read(), at(3, day=29), 35))
        self.assertEqual(self.opportunity(datetime(2026, 11, 30, 0, 30, tzinfo=TZ),
                                          datetime(2026, 11, 30, 0, 10, tzinfo=TZ))[1].kind, s.SLEEP)

    def test_followup_jitter_bypasses_probability_expires_and_ignores_hard_quiet(self):
        self.store.update({"sleep_followup_minutes": 30}, at(23, 30), jitter=lambda: -5)
        followup = self.opportunity(at(23, 55))[1]
        self.assertEqual(followup.target, at(23, 55).isoformat())
        self.assertTrue(s.should_roll(self.config, followup, lambda: self.fail("follow-up must not roll")))
        self.assertIsNone(self.opportunity(at(0, 40, 29))[1])
        self.store.update({"sleep_followup_minutes": 30}, at(1, 40, 29), jitter=lambda: 5)
        self.assertEqual(self.execute(at(2, 15, 29))["result"], "hard_quiet")
        self.assertIsNone(self.opportunity(at(9, 45, 29), at(9, 30, 29))[1])

    def test_followup_consumed_with_no_redelivery(self):
        self.store.update({"sleep_followup_minutes": 30}, at(22, 30), jitter=lambda: 0)
        got = self.execute(at(23), evaluator=lambda _: response("message", s.SLEEP), dry=False,
                           deliver=lambda _: {"sent": True})
        self.assertEqual(got["result"], "message_sent")
        self.assertNotIn("sleep_followup_at", self.store.read())
        self.assertEqual(self.execute(at(23, 15))["result"], "contact_cooldown")

    def test_sleep_done_cancels_followup_and_next_midnight(self):
        self.store.update({"sleep_followup_minutes": 30}, at(23), jitter=lambda: 0)
        self.store.update({"sleep_done_date": "2026-11-28"}, at(23, 10))
        self.assertNotIn("sleep_followup_at", self.store.read())
        self.assertEqual(self.opportunity(at(1, 5, 29), at(0, 50, 29))[0], "sleep_already_handled")

    def test_mute_expiry_unmute_and_native_gate(self):
        self.store.update({"mute_until": at(0, day=29).isoformat()}, at(10))
        self.assertEqual(self.execute(at(19))["result"], "muted")
        self.assertFalse(s.native_checkin_allowed(self.home, at(19), self.store))
        self.store.update({"unmute": True}, at(19))
        self.assertTrue(s.native_checkin_allowed(self.home, at(19), self.store))
        self.assertFalse(s.native_checkin_allowed(self.home, at(9, 30), self.store))
        self.assertTrue(s.native_checkin_allowed(self.home, at(10, 1), self.store))

    def test_pause_busy_snooze_pending_and_native_cooldown(self):
        checkin = self.home / "assistant/assistant.sqlite3"
        now = at(15)
        for key, value in (("paused", True), ("busy", True), ("snooze_until", at(16).timestamp())):
            with closing(sqlite3.connect(checkin)) as db, db:
                db.execute("DELETE FROM kv")
                db.execute("INSERT INTO kv VALUES (?,?)", (key, json.dumps(value)))
            self.assertEqual(self.execute(now)["result"], "assistant_paused_or_snoozed")
        with closing(sqlite3.connect(checkin)) as db, db:
            db.execute("DELETE FROM kv")
            db.execute("INSERT INTO notices VALUES (?,?,?)", ("pending", now.timestamp() - 60, None))
        self.assertEqual(self.execute(now)["result"], "native_checkin_pending")
        with closing(sqlite3.connect(checkin)) as db, db:
            db.execute("UPDATE notices SET status='acknowledged',delivered=created")
        self.assertEqual(self.execute(now)["result"], "contact_cooldown")

    def test_failed_hangup_cooldown_and_queued_precedence(self):
        path = self.queue / "receipt.json"
        now = at(15)
        for result in ("failed", "completed", "hangup", "no_answer"):
            atomic_json(path, {"status": result})
            os.utime(path, (now.timestamp(), now.timestamp()))
            self.assertEqual(self.execute(at(19, 59))["result"], "outbound_cooldown")
            self.assertFalse(s.eligibility(self.home, self.queue, self.config, {}, at(20))[0])
        atomic_json(path, {"status": "queued"})
        self.assertEqual(self.execute(at(20))["result"], "phone_busy")

    def test_routing_rules_and_no_leaks(self):
        for mood in ("worried", "upset", "blue"):
            call = s.validate_decision(response("call", "mood_care", mood), s.Chance("mood_care"))
            self.assertIn(PHONE_MARKER, call["call_task"]["constraints"])
            with self.assertRaises(ValueError):
                s.validate_decision(response("message", "mood_care", mood), s.Chance("mood_care"))
        for mood in ("calm", "playful"):
            self.assertEqual(s.validate_decision(response("message", "life_chat", mood),
                                                s.Chance("life_chat"))["action"], "message")
            with self.assertRaises(ValueError):
                s.validate_decision(response("call", "life_chat", mood), s.Chance("life_chat"))
        with self.assertRaises(ValueError):
            s.validate_decision(response("message", s.WAKE), s.Chance(s.WAKE, voice=True))
        with self.assertRaises(ValueError):
            s.validate_decision(response("message", "miss_you"), s.Chance(s.SLEEP))
        self.assertNotIn("test.invalid", short_text("https://test.invalid/redact", 100))

    def test_force_eval_in_absolute_quiet_never_sends_or_mutates(self):
        before = self.store.path.read_bytes()
        calls = []
        def evaluate(payload):
            calls.append(payload["chance"])
            return response("message", payload["chance"])
        result = self.execute(at(4), evaluator=evaluate, force=True,
                              deliver=lambda _: self.fail("dry-run invoked real delivery"))
        self.assertEqual(result["gate"], "hard_quiet")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(list(self.queue.iterdir()), [])

    def test_schedule_change_during_model_cancels_dispatch(self):
        self.store.update({"sleep_followup_minutes": 20}, at(22, 40), jitter=lambda: 0)
        def evaluate(payload):
            self.store.update({"mute_until": at(23, 59).isoformat()}, at(23))
            return response("message", payload["chance"])
        result = self.execute(at(23), evaluator=evaluate, dry=False,
                              deliver=lambda _: self.fail("mute changed during decision"))
        self.assertEqual(result["result"], "muted")

    def test_call_queue_claim_and_owner_number_never_fall_back_to_environment(self):
        clock = at(9, 10)
        env = self.root / "phone.env"
        env.write_text("A7670_TRUSTED_CALLER='+12025550100'\n")
        with patch.object(s, "PHONE_ENV", env), patch.object(s, "should_roll", return_value=True):
            result = self.execute(clock, evaluator=lambda _: response("call", s.WAKE), dry=False)
        self.assertEqual(result["result"], "call_queued")
        path, = self.queue.glob("*.json")
        record = json.loads(path.read_text())
        self.assertTrue(record["no_background"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        args = SimpleNamespace(answer=False, call_reason=record["reason"], call=record["number"])
        with self.assertRaises(PermissionError):
            proactive_phone_claim(args, home=self.home, queue=self.queue, store=self.store, env_path=env)
        record["status"] = "dialing"
        atomic_json(path, record)
        self.assertEqual(proactive_phone_claim(args, home=self.home, queue=self.queue,
                                              store=self.store, env_path=env), path.stem)
        self.assertTrue(s.reservation_allowed(self.home, self.queue, self.store,
                                              path.stem, "call", now=clock + timedelta(seconds=40)))
        self.assertFalse(s.reservation_allowed(self.home, self.queue, self.store,
                                               path.stem, "call", now=at(9, 30)))
        self.user(at(9, 11))
        self.assertFalse(s.reservation_allowed(self.home, self.queue, self.store,
                                               path.stem, "call", now=at(9, 12)))

    def test_activity_uses_owner_not_cron_phone_or_child_and_notes_skip_backups(self):
        self.user(at(14), "真的好累")
        self.user(at(14, 5), source="cron")
        self.user(at(14, 10), title="通话fixture", source="cli")
        self.user(at(14, 15), child=True)
        self.user(at(14, 20), user="third-party")
        last, excerpt = s.human_activity(self.home, at(15))
        self.assertEqual(last, at(14).timestamp())
        self.assertEqual([item["text"] for item in excerpt], ["真的好累"])
        vault = self.home / "knowledge-vault"
        for relative in ("recent.md", ".obsidian/ignored.md", "备份/ignored.md", "old.md", "stuff.txt"):
            file = vault / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("example")
            stamp = (at(14) if relative != "old.md" else at(12, day=27)).timestamp()
            os.utime(file, (stamp, stamp))
        self.assertEqual([item["title"] for item in s.note_candidates(self.home, at(15), {})], ["recent"])
        spaced_vault = self.home / "Obsidian Vault"
        (spaced_vault / "Halna").mkdir(parents=True, exist_ok=True)
        note = spaced_vault / "Halna" / "livesync-note.md"
        note.write_text("from obsidian vault")
        os.utime(note, (at(14, 30).timestamp(), at(14, 30).timestamp()))
        (self.home / ".env").write_text(f'OBSIDIAN_VAULT_PATH="{spaced_vault}"\n', encoding="utf-8")
        self.assertEqual([item["title"] for item in s.note_candidates(self.home, at(15), {})], ["livesync-note"])

    def test_native_delivery_rechecks_reservation_before_feishu_message(self):
        from halna_proactive import native
        fixture = {"id": "dispatch-id", "text": "温和的提醒"}
        with patch.object(native, "feishu_settings",
                          return_value=("oc_fixture", "https://example.invalid", "app", "secret")), \
                patch.object(native, "api_post", return_value={"tenant_access_token": "fixture"}) as api, \
                patch.object(s, "reservation_allowed", side_effect=(True, False)):
            self.assertEqual(native.send(fixture), {"sent": False})
            self.assertEqual(api.call_count, 1)
        with patch.object(native, "feishu_settings",
                          return_value=("oc_fixture", "https://example.invalid", "app", "secret")), \
                patch.object(native, "api_post", return_value={"tenant_access_token": "fixture"}) as api, \
                patch.object(s, "reservation_allowed", return_value=True):
            self.assertEqual(native.send(fixture), {"sent": True})
            self.assertEqual(api.call_count, 2)
            self.assertEqual(api.call_args.args[1]["uuid"], "dispatch-id")

    def test_routine_call_will_not_retry_same_owner_context_after_cooldown(self):
        when = at(15)
        self.user(at(14), "我今天真的好累")
        self.store.save({"last_routine_call_owner_at": at(14).timestamp()})
        with patch.object(s, "should_roll", return_value=True):
            result = self.execute(when, evaluator=lambda _: response("call", "mood_care", "worried"),
                                  dry=False)
        self.assertEqual(result["result"], "prior_call_same_context")
        self.assertEqual(list(self.queue.iterdir()), [])

    def test_tool_auth_and_state_update_is_private(self):
        denied = Tools(self.home, self.store, owner=lambda *_: False)
        self.assertFalse(json.loads(denied.run({"unmute": True}, write=True))["ok"])
        allowed = Tools(self.home, self.store, owner=lambda *_: True)
        with patch("halna_proactive.local_now", return_value=at(10)):
            written = json.loads(allowed.run({"mute_until": at(14).isoformat(), "note": "午休"}, write=True))
            self.assertTrue(written["ok"])
            self.assertEqual(written["overrides"]["mute_until"], at(14).isoformat())
            self.assertEqual(json.loads(allowed.run({}))["overrides"]["note"], "午休")
            self.assertFalse(json.loads(allowed.run({"phone": "fixture"}, write=True))["ok"])
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)

    def test_gateway_owner_bound_turn(self):
        from gateway.session_context import clear_session_vars, set_session_vars
        self.assertFalse(is_owner(self.home, "session"))
        for sender, chat, result in (("fixture", "dm", True), ("stranger", "dm", False), ("fixture", "group", False)):
            tokens = set_session_vars(platform="feishu", chat_type=chat, session_id="session",
                                      session_key="key", actor_id=sender)
            try:
                self.assertEqual(is_owner(self.home, "session"), result)
                self.assertFalse(is_owner(self.home, "different-session"))
            finally:
                clear_session_vars(tokens)


if __name__ == "__main__":
    unittest.main()
