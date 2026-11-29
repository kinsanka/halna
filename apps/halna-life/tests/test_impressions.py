import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Engine, TZ, parse, timestamp


class ActivityStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.temp.name)/"life.sqlite3")
        self.start = datetime(2026, 10, 11, tzinfo=TZ)
        self.engine.advance(self.start)

    def tearDown(self):
        self.temp.cleanup()

    def test_every_existing_event_has_reviewed_rule_but_routines_can_be_empty(self):
        data = self.engine.activity_states.catalog()
        names = {a["name"] for row in self.engine.catalog["activities"].values() for a in row}
        self.assertTrue(names <= data["names"].keys())
        for offset in range(7):
            plan = self.engine.timeline((self.start+timedelta(days=offset)).date().isoformat())
            for event in plan["events"]:
                self.assertTrue(event["name"] in data["names"] or event["action"] in data["actions"])
        for name in ["换衣服", "换睡衣", "查看库存，需要时去超市补货", "收衣服"]:
            self.assertFalse(data["names"][name]["during"] or data["names"][name]["after"])
        self.assertEqual(self.engine.activity_states.rule("未知的临时活动")["during"], [])

    def test_integration_marker_does_not_change_simulation_or_enable_delivery(self):
        before = self.engine.inventory()
        integrated = Engine(self.engine.database, hermes_connected=True)
        result = integrated.advance(self.start)
        self.assertTrue(result["interfaces"]["hermes_connected"])
        self.assertFalse(result["interfaces"]["delivery_enabled"])
        self.assertEqual(before, integrated.inventory())

    def test_ordinary_life_does_not_create_or_change_dialogue_emotion(self):
        self.assertIsNone(self.engine.advance(self.start+timedelta(days=2))["mood"])
        at = self.start+timedelta(days=2)
        self.engine.command({"request_id":"talk", "kind":"emotion", "cause":"对话里得到安慰", "valence_delta":.1}, at)
        mood = self.engine.advance(at)["mood"]
        self.assertEqual(mood, self.engine.advance(at+timedelta(days=3))["mood"])
        context = self.engine.context(self.engine.advance(at+timedelta(days=3)))
        self.assertNotIn("mood_cause", context)
        self.assertNotIn("mood", context)
        self.assertNotIn("activity_states", context)

    def test_meal_aftereffect_needs_completion_and_expires(self):
        plan = self.engine.timeline("2026-10-11")
        meal = next(e for e in plan["events"] if e["action"] == "eat")
        self.engine.advance(parse(meal["start"])+timedelta(minutes=1))
        free = {"name":"自由时间", "action":"rest", "start":meal["end"], "end":timestamp(self.start+timedelta(hours=22))}
        with self.engine.connect() as db:
            state = self.engine._load(db, self.start)
            before = self.engine._condition(db, state, parse(meal["end"])-timedelta(seconds=1), free)
            self.assertTrue(before is None or before["cause"] != meal["name"]+"结束后")
        ended = self.engine.advance(parse(meal["end"])+timedelta(seconds=1))
        self.assertEqual(ended["condition"]["phase"], "after")
        self.assertEqual(ended["condition"]["cause"], meal["name"]+"结束后")
        with self.engine.connect() as db:
            state = self.engine._load(db, self.start)
            self.assertIsNone(self.engine._condition(db, state, parse(meal["end"])+timedelta(minutes=60), free))

    def test_paused_activity_has_no_aftereffect_and_sleep_wins(self):
        at = self.start+timedelta(hours=15)
        free = {"name":"自由时间", "action":"rest", "start":timestamp(at), "end":timestamp(at+timedelta(minutes=60))}
        with self.engine.connect() as db:
            state = self.engine._load(db, at)
            self.engine._log(db, "paused-reading", at, "activity", {"name":"看书", "edge":"end", "action":"paused"})
            self.assertIsNone(self.engine._condition(db, state, at, free))
            self.engine._log(db, "finished-reading", at, "activity", {"name":"看书", "edge":"end", "action":"activity"})
            self.assertEqual(self.engine._condition(db, state, at, free)["phase"], "after")
            sleeping = {**free, "name":"睡觉", "action":"sleep"}
            self.assertEqual(self.engine._condition(db, state, at, sleeping)["tags"], ["正在休息"])
            bedtime = parse(self.engine._plan(db, state, at.date())["bedtime"])
            self.assertEqual(self.engine._condition(db, state, bedtime-timedelta(minutes=10), free)["phase"], "bedtime")

    def test_skipped_baby_food_does_not_claim_preparation(self):
        at = self.start+timedelta(hours=18)
        active = {"id":"skip-food", "name":"给宝宝做辅食", "action":"baby_food", "start":timestamp(at), "end":timestamp(at+timedelta(minutes=15))}
        with self.engine.connect() as db:
            state = self.engine._load(db, at)
            self.engine._log(db, "skip-food:start", at, "activity", {"food":None, "skipped_reason":"没有食材齐全的辅食"})
            self.assertIsNone(self.engine._condition(db, state, at, active))

    def test_legacy_emotion_migration_preserves_dialogue_and_history(self):
        at = self.start+timedelta(hours=1)
        with self.engine.connect() as db:
            state = self.engine._load(db, at)
            stock = state["stock"]
            state["mood"] = {"valence":.9, "arousal":.8, "cause":"旧生活活动", "at":timestamp(at)}
            self.engine._log(db, "command:old", at, "command", {"kind":"emotion", "cause":"明确的交流", "valence_delta":.1})
            self.engine._save(db, state)
            event_count = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            migrated = self.engine._load(db, at)
            self.assertAlmostEqual(migrated["mood"]["valence"], .65)
            self.assertEqual(migrated["mood"]["cause"], "明确的交流")
            self.assertEqual(migrated["stock"], stock)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], event_count)


if __name__ == "__main__":
    unittest.main()
