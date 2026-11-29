import copy
import json
import math
import statistics
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from engine import Conflict, Engine, TZ, parse
from randomness import normal, stream, uniform


class LifeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/"life.sqlite3"
        self.engine=Engine(self.path)
        self.start=datetime(2026,10,11,0,0,tzinfo=TZ)

    def tearDown(self):
        self.temp.cleanup()

    def state(self):
        with self.engine.connect() as db:
            return json.loads(db.execute("SELECT body FROM state").fetchone()[0])

    def test_no_reroll_or_duplicate_consumption_after_restart(self):
        at=self.start+timedelta(hours=21)
        self.engine.advance(at)
        stock=self.engine.inventory()
        events=self.engine.events(300)
        other=Engine(self.path)
        other.advance(at)
        self.assertEqual(stock,other.inventory())
        self.assertEqual(events,other.events(300))
        self.assertEqual(self.engine.timeline("2026-10-11"),other.timeline("2026-10-11"))

    def test_split_catchup_matches_single_catchup(self):
        self.engine.advance(self.start)
        self.engine.advance(self.start+timedelta(days=10,hours=21))
        expected=self.state()
        e=Engine(Path(self.temp.name)/"second.sqlite3")
        e.advance(self.start)
        for i in range(1,11): e.advance(self.start+timedelta(days=i,hours=21))
        with e.connect() as db:actual=json.loads(db.execute("SELECT body FROM state").fetchone()[0])
        for key in ["stock","rice_g","drinks_ml","last_meal","clothing","shopping_count"]:
            self.assertEqual(expected[key],actual[key],key)
        self.assertEqual(expected["mood"],actual["mood"])

    def test_month_meals_stock_and_laundry_dependencies(self):
        self.engine.advance(self.start)
        self.engine.advance(self.start+timedelta(days=30,hours=22))
        s=self.state()
        self.assertGreaterEqual(s["rice_g"],0)
        self.assertTrue(all(v>=0 for v in s["drinks_ml"].values()))
        self.assertTrue(all(lot["portions"]>=0 for lot in s["stock"]))
        with self.engine.connect() as db:
            meals=[json.loads(r[0]) for r in db.execute("SELECT body FROM events WHERE kind='cooking'")]
            self.assertEqual(len(meals),31*3)
            for meal in meals:
                self.assertTrue(1<=len(meal["dishes"])<=2)
                self.assertEqual(meal["dry_rice_used_g"],500)
                self.assertEqual(meal["drink_ml"],300)
            for row in db.execute("SELECT body FROM plans"):
                p=json.loads(row[0]);events=p["events"]
                for a,b in zip(events,events[1:]):self.assertLessEqual(parse(a["end"]),parse(b["start"]))
                actions=[e["action"] for e in events]
                if p["clothing"]["wash_today"]:
                    self.assertLess(actions.index("wash"),actions.index("hang"))
                    self.assertLess(actions.index("hang"),actions.index("collect"))
                self.assertNotIn("跟伴侣谈心",[e["name"] for e in events])

    def test_backward_clock_does_not_double_count(self):
        at=self.start+timedelta(hours=21)
        self.engine.advance(at);before=self.engine.inventory()
        result=self.engine.advance(at-timedelta(hours=10))
        self.assertIsNotNone(result["time"]["warning"])
        self.assertEqual(before,self.engine.inventory())

    def test_each_period_selects_one_row_activity(self):
        self.engine.advance(self.start)
        baby_food_days = []
        for offset in range(31):
            p = self.engine.timeline((self.start+timedelta(days=offset)).date().isoformat())
            self.assertEqual(set(p["period_choices"]), {"morning", "afternoon", "evening", "night"})
            for period, choice in p["period_choices"].items():
                selected = [e for e in p["events"] if e.get("period") == period and e.get("selection")]
                self.assertEqual(len(selected), 1, (p["date"], period))
                self.assertIn(choice, [a["name"] for a in self.engine.catalog["activities"][period]])
            if p["clothing"]["wash_today"]:
                self.assertEqual(p["period_choices"]["morning"], "洗衣服、晾衣服")
                self.assertEqual(p["period_choices"]["evening"], "收衣服")
            baby_food_days.append(any(e["action"] == "baby_food" for e in p["events"]))
            lunch = next(e for e in p["events"] if e.get("meal") == "午餐" and e["action"] == "eat")
            self.assertIsNotNone(lunch)
        self.assertTrue(any(baby_food_days))
        self.assertFalse(all(baby_food_days))

    def test_only_untouched_old_plans_are_replaced(self):
        self.engine.advance(self.start)
        stock, events = self.engine.inventory(), self.engine.events(300)
        with self.engine.connect() as db:
            p = json.loads(db.execute("SELECT body FROM plans WHERE day='2026-10-11'").fetchone()[0])
            p.pop("selection_policy")
            p["period_choices"] = {"legacy": "重复抽选"}
            db.execute("UPDATE plans SET body=? WHERE day=?", (json.dumps(p), p["date"]))
        other = Engine(self.path)
        self.assertEqual(other.timeline("2026-10-11")["selection_policy"], "one_per_period_v1")
        self.assertEqual(other.inventory(), stock)
        self.assertEqual(other.events(300), events)
        other.advance(self.start+timedelta(hours=12))
        with other.connect() as db:
            p = json.loads(db.execute("SELECT body FROM plans WHERE day='2026-10-11'").fetchone()[0])
            p.pop("selection_policy")
            db.execute("UPDATE plans SET body=? WHERE day=?", (json.dumps(p), p["date"]))
        self.assertNotIn("selection_policy", other.timeline("2026-10-11"))

    def test_concurrent_reads_consume_once(self):
        at=self.start+timedelta(hours=21)
        with ThreadPoolExecutor(max_workers=6) as pool:list(pool.map(lambda _:self.engine.advance(at),range(18)))
        with self.engine.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='cooking'").fetchone()[0],3)

    def test_command_idempotency_and_validation(self):
        at=self.start+timedelta(hours=21)
        payload={"request_id":"mood-1","kind":"emotion","cause":"一次有依据的交流","valence_delta":.1}
        first=self.engine.command(payload,at)
        self.assertEqual(first,self.engine.command(payload,at+timedelta(minutes=10)))
        with self.assertRaises(Conflict):self.engine.command({**payload,"valence_delta":.2},at)
        with self.assertRaises(ValueError):self.engine.command({**payload,"request_id":"bad","valence_delta":float('nan')},at)
        self.engine.command({"request_id":"interaction-1","kind":"interaction"},at)
        self.assertEqual(self.engine.advance(at+timedelta(minutes=31))["conversation"]["topic_state"],"暂时放下")

    def test_temporary_activity_pauses_and_resumes_progress(self):
        self.engine.advance(self.start)
        p=self.engine.timeline("2026-10-11")
        events=p["events"]
        for e in events:
            if e["action"] not in ["activity","rest"]:continue
            start,end=parse(e["start"]),parse(e["end"])
            fixed=[parse(x["start"]) for x in events if parse(x["start"])>start and x["action"] not in ["activity","rest"]]
            if min([parse(p["bedtime"]),*fixed])-end>timedelta(minutes=15):break
        at=start+timedelta(minutes=2)
        prior=self.engine.advance(at)["current"]
        self.engine.command({"request_id":"activity-1","kind":"activity","name":"临时整理东西","minutes":10},at)
        self.assertEqual(self.engine.advance(at+timedelta(minutes=5))["current"]["name"],"临时整理东西")
        resumed=self.engine.advance(at+timedelta(minutes=10))["current"]
        self.assertEqual(resumed["name"],prior["name"])
        self.assertAlmostEqual(resumed["progress"],prior["progress"],places=3)
        self.assertGreater(self.engine.advance(at+timedelta(minutes=12))["current"]["progress"],prior["progress"])

    def test_normal_sampler_distribution_and_bounds(self):
        rng=stream("test","ziggurat")
        values=[normal(rng,0,10,-40,40) for _ in range(20000)]
        self.assertLess(abs(statistics.mean(values)),.3)
        self.assertTrue(9.5<statistics.pstdev(values)<10.5)
        self.assertTrue(all(-40<=v<=40 for v in values))

    def test_filter_ingredients_before_uniform_meals_and_baby_food(self):
        self.engine.advance(self.start)
        s = self.state()
        s["stock"] = [{"name": n, "portions": q, "bought_at": self.start.isoformat(),
                       "expires_at": (self.start+timedelta(days=2)).isoformat()}
                      for n, q in [("葱", 10), ("鸡蛋", 1), ("土豆", 10)]]
        s["rice_g"] = 100000
        s["drinks_ml"] = {n: 10000 for n in self.engine.catalog["drinks"]}
        self.engine.recipes = [{"name": "可做", "ingredients": ["鸡蛋", "葱"]},
                               {"name": "缺牛肉", "ingredients": ["牛肉", "葱"]},
                               {"name": "鸡蛋份数不够", "ingredients": ["鸡蛋", "鸡蛋"]}]
        self.engine.catalog["baby_food"] = copy.deepcopy(self.engine.recipes)
        # Choosing the last candidate deliberately exposes any filtering omission.
        with self.engine.connect() as db, patch('engine.uniform', side_effect=lambda rng, options: options[-1]):
            event = {"id": "test-baby", "start": self.start.isoformat(),
                     "end": (self.start+timedelta(minutes=15)).isoformat(), "action": "baby_food", "name": "给宝宝做辅食"}
            stock_before = copy.deepcopy(s["stock"])
            self.engine._effect(db, s, event, "start")
            detail = json.loads(db.execute("SELECT body FROM events WHERE event_key='test-baby:start'").fetchone()[0])
            self.assertEqual(detail["food"], "可做")
            self.assertEqual(s["stock"], stock_before)
            self.engine._cook(db, s, self.start, "测试餐")
            self.assertEqual(s["last_meal"]["dishes"], ["可做"])
            self.assertEqual(s["last_meal"]["ingredients_used"], {"鸡蛋": 1, "葱": 1})
            event["id"] = "test-empty-baby"
            self.engine._effect(db, s, event, "start")
            self.engine._effect(db, s, event, "end")
            detail = json.loads(db.execute("SELECT body FROM events WHERE event_key='test-empty-baby:start'").fetchone()[0])
            self.assertIsNone(detail["food"])
            self.assertEqual(detail["skipped_reason"], "没有食材齐全的辅食")
            self.assertIsNone(s["baby"]["last_care"])

    def test_discrete_selection_has_no_preference_weights(self):
        self.engine.advance(self.start)
        s = self.state()
        for lot in s["stock"]:
            lot["portions"] = 100
        s["rice_g"] = 100000
        s["drinks_ml"] = {n: 10000 for n in self.engine.catalog["drinks"]}
        # Biases on the catalog must not reach the activity/recipe selection path.
        for pool in self.engine.catalog["activities"].values():
            for index, activity in enumerate(pool):
                activity["weight"] = 10**index
        with self.engine.connect() as db, patch('engine.pick', side_effect=AssertionError('离散选择不应使用偏好权重')), patch('engine.uniform', wraps=uniform) as chooser:
            self.engine._plan(db, s, (self.start+timedelta(days=1)).date())
            self.engine._cook(db, s, self.start, "测试餐")
            self.assertGreaterEqual(chooser.call_count, 6)
            self.assertTrue(all(isinstance(call.args[1], list) for call in chooser.call_args_list))

    def test_uniform_choices_distribution(self):
        rng = stream('test', 'uniform')
        counts = {name: 0 for name in ['a', 'b', 'c', 'd']}
        for _ in range(20000):
            counts[uniform(rng, list(counts))] += 1
        self.assertTrue(all(4700 < count < 5300 for count in counts.values()), counts)

    def test_food_restock_threshold_excludes_onion(self):
        self.assertFalse(self.engine._food_restock_needed({"土豆": 3, "葱": 0}))
        self.assertTrue(self.engine._food_restock_needed({"土豆": 2, "葱": 50}))
        self.engine.recipes = [{"name": "需要牛肉", "ingredients": ["牛肉", "葱"]}]
        self.assertTrue(self.engine._food_restock_needed({"土豆": 10, "葱": 50}))

    def test_pantries_restock_without_buying_more_food(self):
        self.engine.advance(self.start)
        s = self.state()
        s["stock"] = [{"name": "土豆", "portions": 5, "bought_at": self.start.isoformat(),
                       "expires_at": (self.start+timedelta(days=2)).isoformat()}]
        s["rice_g"] = 0
        s["drinks_ml"] = {n: 0 for n in self.engine.catalog["drinks"]}
        with self.engine.connect() as db:
            self.engine._shop(db, s, self.start, "只缺调味和储备")
            self.assertEqual(self.engine._stock(db, s, self.start)["土豆"], 5)
            self.assertEqual(self.engine._food_count(self.engine._stock(db, s, self.start)), 5)
            self.assertEqual(self.engine._stock(db, s, self.start)["葱"], 6)
            detail = json.loads(db.execute("SELECT body FROM events WHERE kind='shopping' ORDER BY sequence DESC LIMIT 1").fetchone()[0])
            self.assertEqual(detail["items"], {"葱": 6})
            self.assertFalse(detail["food_restock"])
            self.assertEqual(s["rice_g"], 15000)
            self.assertEqual(sum(s["drinks_ml"].values()), 2000)

    def test_cooking_uses_existing_food_until_low_and_keeps_leftovers(self):
        self.engine.advance(self.start)
        s = self.state()
        s["stock"] = [{"name": n, "portions": q, "bought_at": self.start.isoformat(),
                       "expires_at": (self.start+timedelta(days=2)).isoformat()}
                      for n, q in [("土豆", 3), ("葱", 1)]]
        original_potatoes = s["stock"][0]
        original_shopping_count = s["shopping_count"]
        with self.engine.connect() as db, patch('engine.uniform', side_effect=lambda rng, options: options[0]):
            self.engine._cook(db, s, self.start, "用剩余食材")
            self.assertEqual(s["shopping_count"], original_shopping_count)
            self.assertEqual(self.engine._stock(db, s, self.start)["土豆"], 2)
            self.engine._shop(db, s, self.start, "接近吃完才补货")
            self.assertIn(original_potatoes, s["stock"])
            self.assertEqual(original_potatoes["portions"], 2)
            self.assertTrue(11 <= self.engine._food_count(self.engine._stock(db, s, self.start)) <= 17)
            self.assertEqual(s["shopping_count"], original_shopping_count+1)


if __name__=="__main__":unittest.main()
