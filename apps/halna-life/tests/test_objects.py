import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from objects import ObjectLibrary
from engine import Engine, TZ


class ObjectTests(unittest.TestCase):
    def setUp(self):
        self.library = ObjectLibrary()

    def view(self, name, location="家里", progress=.5, items=None):
        return self.library.describe(dict(name=name, location=location, progress=progress, items=items or []))

    def test_catalog_references_and_filters(self):
        data = self.library.catalog()
        self.assertEqual(len({o["id"] for o in data["objects"]}), data["total"])
        self.assertGreaterEqual(data["total"], 100)
        self.assertTrue(all(not o["handheld"] for o in self.library.catalog(category="家具")["objects"]))
        self.assertTrue(all(o["handheld"] for o in self.library.catalog(handheld="true")["objects"]))
        self.assertTrue(all(not o["owned"] for o in self.library.catalog(room="公园")["objects"]))
        self.assertEqual(self.library.by_name["杯子"]["id"], "water_cup")
        self.assertEqual(self.library.by_name["家居服 3"]["id"], "home_clothes")

    def test_handheld_follows_action_phase_not_furniture(self):
        self.assertEqual(self.view("准备午餐", "厨房", .1)["holding"], ["菜刀"])
        self.assertEqual(self.view("准备午餐", "厨房", .6)["holding"], ["锅铲"])
        self.assertEqual(self.view("准备午餐", "厨房", .95)["holding"], ["盘子"])
        self.assertEqual(self.view("睡觉", "卧室")["holding"], [])
        self.assertEqual(self.view("看看宝宝")["holding"], [])
        self.assertEqual(self.view("给宝宝喂奶")["holding"], ["奶瓶"])
        self.assertEqual(self.view("玩 PS5")["holding"], ["PS5 手柄"])
        self.assertEqual(self.view("玩 Xbox")["holding"], ["Xbox 手柄"])
        self.assertEqual(self.view("磨豆煮咖啡", progress=.8)["holding"], ["咖啡杯"])
        self.assertEqual(self.view("洗衣服")["location"], "阳台")
        self.assertEqual(self.view("写日记")["location"], "卧室")

    def test_unknown_activity_preserves_custom_items_and_limits(self):
        view = self.view("临时处理事务", items=["手机", "电视", "书", "水杯", "新物品"])
        self.assertEqual(view["holding"], ["手机", "书"])
        self.assertIn("新物品", view["items"])
        self.assertNotIn("电视", view["holding"])
        for name in self.library.data["activities"]:
            view = self.view(name)
            self.assertLessEqual(len(view["holding"]), 2)
            self.assertLessEqual(len(view["surroundings"]), 5)
            self.assertFalse(set(view["holding"]) & set(view["surroundings"]))
            self.assertTrue(set(view["holding"]).issubset(view["items"]))

    def test_invalid_fixed_handheld_reference_is_rejected(self):
        data = copy.deepcopy(self.library.data)
        data["activities"]["看书"]["phases"][0]["holding"] = ["sofa"]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"objects.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ValueError):
                ObjectLibrary(path)

    def test_current_view_uses_library_without_changing_inventory(self):
        with tempfile.TemporaryDirectory() as folder:
            engine = Engine(Path(folder)/"life.db")
            at = datetime(2026, 10, 11, tzinfo=TZ)
            engine.advance(at)
            inventory = engine.inventory()
            wake = datetime.fromisoformat(engine.timeline("2026-10-11")["wake"])
            snapshot = engine.advance(wake+timedelta(minutes=1))
            self.assertEqual(snapshot["current"]["holding"], ["牙刷"])
            self.assertIn("洗手台", snapshot["current"]["surroundings"])
            self.assertEqual(inventory, engine.inventory())
            context = engine.context(snapshot)
            self.assertNotIn("objects", context)
            self.assertLess(len(json.dumps(context, ensure_ascii=False)), 650)
