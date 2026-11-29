"""Persistent character-life simulation. No Hermes, LLM or external-service dependency."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import sqlite3
from contextlib import contextmanager
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from randomness import normal, pick, stream, uniform
from objects import ObjectLibrary
from impressions import ActivityStates

ROOT = Path(__file__).resolve().parent
TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
SCHEMA = "halna.life.v1"


def timestamp(value):
    return value.astimezone(TZ).isoformat(timespec="seconds")


def parse(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("时间必须包含时区")
    return result.astimezone(TZ)


def clock():
    return datetime.now(TZ)


class Conflict(ValueError):
    pass


class Engine:
    def __init__(self, database=None, config=None, *, hermes_connected=False):
        self.database = Path(database or ROOT / "runtime/life.sqlite3")
        self.hermes_connected = bool(hermes_connected)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.config = copy.deepcopy(config or json.loads((ROOT / "data/config.json").read_text(encoding="utf-8")))
        self.config.setdefault("food_restock_remaining", 2)
        self.catalog = json.loads((ROOT / "data/catalog.json").read_text(encoding="utf-8"))
        self.objects = ObjectLibrary()
        self.activity_states = ActivityStates()
        self.ingredients = {i["name"]: i for i in self.catalog["ingredients"]}
        self.recipes = self.catalog["recipes"]
        self._validate_config()
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS plans (day TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_key TEXT UNIQUE NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS commands (request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, body TEXT NOT NULL);
            """)

    def _validate_config(self):
        c = self.config
        for name in ["rice_per_meal_g", "rice_purchase_g", "drink_per_meal_ml", "drink_purchase_ml", "basket_target", "onion_minimum", "catchup_days"]:
            value = c[name]
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} 必须为正整数")
        if c["onion_minimum"] >= c["basket_target"] or c["basket_target"] < 10:
            raise ValueError("购物目标至少10份，葱保底须少于总份数")
        threshold = c["food_restock_remaining"]
        if isinstance(threshold, bool) or not isinstance(threshold, int) or not 0 <= threshold < c["basket_target"]-c["onion_minimum"]-3:
            raise ValueError("补菜阈值须为非负整数，且小于非葱库存目标的下界")
        if c["rice_per_meal_g"] > c["rice_purchase_g"] or c["drink_per_meal_ml"] > c["drink_purchase_ml"]:
            raise ValueError("每餐消耗不能超过一次补货量")
        if c["rice_measure"] not in ["dry", "cooked"]:
            raise ValueError("rice_measure 仅支持 dry/cooked")
        if c["drink_purchase_scope"] not in ["total", "per_type"]:
            raise ValueError("drink_purchase_scope 仅支持 total/per_type")
        for key in ["wake_minute","lunch_minute","dinner_minute","bedtime_minute"]:
            if isinstance(c[key],bool) or not isinstance(c[key],int) or not 0<=c[key]<1440:
                raise ValueError(f"{key} 必须为0—1439的整数")
        if not 1 <= c["cooked_to_dry_ratio"] <= 10:
            raise ValueError("熟饭与干米比例必须在1—10之间")
        if not isinstance(c["seed"], str) or not c["seed"]:
            raise ValueError("seed 不可为空")
        if set(c["weights"]) != set(self.ingredients) or any(not math.isfinite(v) or v <= 0 for v in c["weights"].values()):
            raise ValueError("食材权重必须完整且均为正数")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _log(self, db, key, at, kind, detail):
        db.execute("INSERT OR IGNORE INTO events(event_key,at,kind,body) VALUES(?,?,?,?)",
                   (key, timestamp(at), kind, json.dumps(detail, ensure_ascii=False)))

    def _initial(self, db, at):
        midnight = at.replace(hour=0, minute=0, second=0, microsecond=0)
        s = {"schema": SCHEMA, "revision": 0, "initialized_at": timestamp(at),
             "start_day": midnight.date().isoformat(), "updated_at": timestamp(midnight),
             "stock": [], "rice_g": 0, "drinks_ml": {x: 0 for x in self.catalog["drinks"]},
             "shopping_count": 0, "last_meal": None, "last_interaction": None,
             "clothing": {"outfit": "家居服 1", "dirty": 0, "laundry": "无待洗衣物"},
             "mood": None,
             "baby": {"last_care": None}, "override": None, "paused": None}
        self._shop(db, s, midnight, "initial", bootstrap=True)
        return s

    def _load(self, db, at):
        row = db.execute("SELECT body FROM state WHERE id=1").fetchone()
        s = json.loads(row[0]) if row else self._initial(db, at)
        if s.get("mood") and s["mood"].get("source") != "dialogue":
            # Preserve explicit dialogue commands while dropping legacy automatic mood effects.
            s["mood"] = None
            for event in db.execute("SELECT at,body FROM events WHERE kind='command' AND json_extract(body,'$.kind')='emotion' ORDER BY sequence"):
                payload = json.loads(event["body"])
                mood = s["mood"] or {"valence": .55, "arousal": .30}
                s["mood"] = {"valence": max(0, min(1, mood["valence"]+payload.get("valence_delta", 0))),
                             "arousal": max(0, min(1, mood["arousal"]+payload.get("arousal_delta", 0))),
                             "cause": payload["cause"], "at": event["at"], "source": "dialogue"}
        return s

    def _save(self, db, s):
        db.execute("INSERT INTO state VALUES(1,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                   (json.dumps(s, ensure_ascii=False),))

    def _stock(self, db, s, at):
        expired = [lot for lot in s["stock"] if parse(lot["expires_at"]) <= at and lot["portions"] > 0]
        if expired:
            self._log(db, "expire:"+timestamp(at), at, "inventory", {"expired": expired})
        s["stock"] = [lot for lot in s["stock"] if lot["portions"] > 0 and parse(lot["expires_at"]) > at]
        return Counter({name: sum(lot["portions"] for lot in s["stock"] if lot["name"] == name) for name in self.ingredients})

    @staticmethod
    def _food_count(counts):
        return sum(q for name, q in counts.items() if name != "葱")

    def _food_restock_needed(self, counts):
        # Missing seasoning alone must not trigger a new basket of food.
        possible_without_onion = any(all(counts.get(n, 0) >= q for n, q in Counter(r["ingredients"]).items() if n != "葱") for r in self.recipes)
        return self._food_count(counts) <= self.config["food_restock_remaining"] or not possible_without_onion

    def _shop(self, db, s, at, label, bootstrap=False):
        counts = self._stock(db, s, at)
        rng = stream(self.config["seed"], f"shopping:{timestamp(at)}:{s['shopping_count']}:{label}")
        purchases = Counter()

        def add(name, amount):
            if amount <= 0:
                return
            counts[name] += amount
            purchases[name] += amount
            s["stock"].append({"name": name, "portions": amount, "bought_at": timestamp(at),
                               "expires_at": timestamp(at+timedelta(days=self.ingredients[name]["rotation_days"]))})

        refill_food = bootstrap or self._food_restock_needed(counts)
        if refill_food or counts["葱"] == 0:
            add("葱", max(0, self.config["onion_minimum"]-counts["葱"]))
        if refill_food:
            # Seasoning is reserved separately and never masks remaining food.
            for group in ["vegetable", "protein"]:
                names = [i["name"] for i in self.catalog["ingredients"] if i["group"] == group]
                while sum(counts[n] for n in names) < 3:
                    add(pick(rng, [(n, self.config["weights"][n]) for n in names]), 1)
            target = normal(rng, self.config["basket_target"], 1.5, self.config["basket_target"]-3, self.config["basket_target"]+3)-self.config["onion_minimum"]
            food_weights = [(n, w) for n, w in self.config["weights"].items() if n != "葱"]
            while self._food_count(counts) < target:
                add(pick(rng, food_weights), 1)
        rice = 0
        if s["rice_g"] < self._rice_cost()*3:
            rice = self.config["rice_purchase_g"]
            s["rice_g"] += rice
        beverages = {}
        if self.config["drink_purchase_scope"] == "per_type":
            drinks = [n for n in self.catalog["drinks"] if s["drinks_ml"][n] < self.config["drink_per_meal_ml"]]
        else:
            needs_drink = sum(s["drinks_ml"].values()) < self.config["drink_per_meal_ml"]*3 or max(s["drinks_ml"].values()) < self.config["drink_per_meal_ml"]
            drinks = [uniform(rng, self.catalog["drinks"])] if needs_drink else []
        for name in drinks:
                amount = self.config["drink_purchase_ml"]
                s["drinks_ml"][name] += amount
                beverages[name] = amount
        if purchases or rice or beverages:
            s["shopping_count"] += 1
            self._log(db, f"shopping:{s['shopping_count']}", at, "bootstrap" if bootstrap else "shopping",
                      {"items": dict(purchases), "rice_g": rice, "drinks_ml": beverages,
                       "note": "初始模拟库存" if bootstrap else "菜接近吃完后补货" if refill_food else "单独补充葱、大米或饮品",
                       "food_restock": refill_food})

    def _rice_cost(self):
        amount = self.config["rice_per_meal_g"]
        return amount if self.config["rice_measure"] == "dry" else math.ceil(amount/self.config["cooked_to_dry_ratio"])

    def _needs_stock(self,s,at):
        usable=Counter()
        for lot in s["stock"]:
            if parse(lot["expires_at"])>at+timedelta(minutes=60):usable[lot["name"]]+=lot["portions"]
        return self._food_restock_needed(usable) or usable["葱"]==0 or s["rice_g"]<self._rice_cost()*3 or max(s["drinks_ml"].values())<self.config["drink_per_meal_ml"]

    def _cook(self, db, s, at, meal):
        counts = self._stock(db, s, at)
        if self._food_restock_needed(counts) or counts["葱"] == 0 or s["rice_g"] < self._rice_cost() or max(s["drinks_ml"].values()) < self.config["drink_per_meal_ml"]:
            self._shop(db, s, at, meal)
            counts = self._stock(db, s, at)
        rng = stream(self.config["seed"], f"meal:{timestamp(at)}:{meal}")
        chosen = []
        available = counts.copy()
        for _ in range(uniform(rng, [1, 2])):
            candidates = [r for r in self.recipes if all(available[n] >= amount for n, amount in Counter(r["ingredients"]).items()) and r["name"] not in chosen]
            if not candidates:
                if chosen:
                    break
                raise RuntimeError("补货后仍无食材齐全的菜品，无法生成这一餐")
            recipe = uniform(rng, candidates)
            chosen.append(recipe["name"])
            available.subtract(recipe["ingredients"])
        used = counts-available
        for name, amount in used.items():
            for lot in sorted(s["stock"], key=lambda lot: lot["expires_at"]):
                if lot["name"] == name:
                    take = min(amount, lot["portions"])
                    lot["portions"] -= take
                    amount -= take
            if amount:
                raise RuntimeError("库存预留失败")
        s["rice_g"] -= self._rice_cost()
        drink = uniform(rng, [name for name, amount in s["drinks_ml"].items() if amount >= self.config["drink_per_meal_ml"]])
        s["drinks_ml"][drink] -= self.config["drink_per_meal_ml"]
        s["last_meal"] = {"at": timestamp(at), "meal": meal, "dishes": chosen, "ingredients_used": dict(used),
                          "rice_g": self.config["rice_per_meal_g"], "rice_measure": self.config["rice_measure"],
                          "dry_rice_used_g": self._rice_cost(), "drink": drink, "drink_ml": self.config["drink_per_meal_ml"], "status": "准备中"}
        self._log(db, "cook:"+timestamp(at), at, "cooking", s["last_meal"])

    def _clothes(self, start_day, day):
        cursor = datetime.fromisoformat(start_day).date()
        cycle = 1
        while True:
            days = normal(stream(self.config["seed"], f"clothes:{cursor}"), 3, .65, 2, 4)
            change = cursor+timedelta(days=days)
            if day < change:
                return {"cycle": cycle, "days": days, "worn_days": (day-cursor).days+1,
                        "wash_today": cycle > 1 and day == cursor, "outfit": f"家居服 {(cycle-1)%4+1}"}
            cursor = change
            cycle += 1

    def _plan(self, db, s, day):
        key = day.isoformat()
        row = db.execute("SELECT body FROM plans WHERE day=?", (key,)).fetchone()
        if row:
            saved = json.loads(row[0])
            if saved.get("selection_policy") == "one_per_period_v1" and saved.get("random_policy") == "uniform_choices_normal_quantity_time_v1":
                return saved
            # Keep executed history and explicit commands; only replace untouched plans.
            started = db.execute("SELECT 1 FROM events WHERE kind='activity' AND event_key LIKE ? LIMIT 1", (key+":%",)).fetchone()
            if started or any(e.get("temporary") or e.get("interrupted") for e in saved["events"]):
                return saved
            db.execute("DELETE FROM plans WHERE day=?", (key,))
        rng = stream(self.config["seed"], "plan:"+key)
        midnight = datetime.combine(day, datetime.min.time(), TZ)
        shift = normal(rng, 0, 12, -35, 35)
        previous = db.execute("SELECT body FROM plans WHERE day=?", ((day-timedelta(days=1)).isoformat(),)).fetchone()
        wake = midnight+timedelta(minutes=self.config["wake_minute"]+shift)
        if previous:
            wake = max(wake, parse(json.loads(previous[0])["bedtime"])+timedelta(minutes=normal(rng, 480, 10, 450, 510)))
        bedtime = midnight+timedelta(minutes=self.config["bedtime_minute"]+shift+normal(rng, 0, 8, -20, 20))
        clothes = self._clothes(s["start_day"], day)
        events = []
        def add(at, minutes, name, action="activity", **extra):
            event = {"id": f"{key}:{len(events)}", "start": timestamp(at), "end": timestamp(at+timedelta(minutes=minutes)),
                     "name": name, "action": action, "location": extra.pop("location", "家里"), "items": extra.pop("items", []), **extra}
            events.append(event)
            return parse(event["end"])
        cursor = add(wake, 15, "起床洗漱", "wake", location="浴室", items=["牙刷", "毛巾"])
        cursor = add(cursor, 10, "看看宝宝", "baby", items=["婴儿床"])
        if uniform(rng, [True, False]):
            cursor = add(cursor, 15, "给宝宝喂奶", "baby", items=["奶瓶"])
        cursor = add(cursor, 5, "换衣服", "clothes", items=[clothes["outfit"]])
        def meal(at, name):
            at = add(at,15,"查看库存，需要时去超市补货","stockcheck",location="厨房")
            at = add(at, normal(rng, 30, 5, 20, 40), "准备"+name, "cook", meal=name, location="厨房", items=["锅", "餐具"])
            at = add(at, 20, "吃"+name, "eat", meal=name, location="餐桌")
            at = add(at, 5, "饭后喝饮品", items=["杯子"])
            return add(at, 12, "收拾餐具", location="厨房", items=["餐具"])
        cursor = meal(cursor, "早餐")
        lunch = midnight+timedelta(minutes=self.config["lunch_minute"]+shift-35)
        dinner = midnight+timedelta(minutes=self.config["dinner_minute"]+shift-35)
        choices = {}
        def fill(at, end, period, required=None):
            if required == "wash":
                choices[period] = "洗衣服、晾衣服"
                at = add(at, 35, "洗衣服", "wash", items=["待洗衣物", "洗衣机"], period=period, selection=True)
                at = add(at, 10, "晾衣服", "hang", location="阳台", items=["衣架"], period=period, linked=True)
            elif required == "collect":
                choices[period] = "收衣服"
                at = add(at, 10, "收衣服", "collect", location="阳台", items=["晾晒的衣服"], period=period, selection=True)
            elif (end-at).total_seconds() >= 10*60:
                pool = [a for a in self.catalog["activities"][period] if a.get("action") not in ["wash", "collect"]]
                activity = uniform(rng, pool)
                remaining = int((end-at).total_seconds()/60)
                duration = min(remaining, normal(rng, activity["minutes"], max(2, activity["minutes"]//5), 10, 100))
                choices[period] = activity["name"]
                # Evaluate conditional shopping at execution time, not while planning future days.
                action = activity.get("action", "activity")
                at = add(at, duration, activity["name"], "stockcheck" if action == "shopping" else action, location=activity.get("location", "家里"), items=activity.get("items", []), period=period, selection=True)
            if at < end:
                add(at, (end-at).total_seconds()/60, "自由时间", "rest", period=period, background=True)
        morning_end = cursor+timedelta(minutes=45 if clothes["wash_today"] else 0)
        if lunch <= morning_end or dinner <= lunch+timedelta(hours=1) or bedtime <= dinner+timedelta(hours=2):
            raise ValueError("饭点或睡眠配置导致日程重叠")
        fill(cursor, lunch, "morning", "wash" if clothes["wash_today"] else None)
        cursor = meal(lunch, "午餐")
        evening = max(cursor, midnight+timedelta(minutes=17*60+shift))
        fill(cursor, evening, "afternoon")
        cursor = evening
        fill(cursor, dinner, "evening", "collect" if clothes["wash_today"] else None)
        cursor = meal(dinner, "晚餐")
        cursor = add(cursor, 20, "洗澡", location="浴室", items=["毛巾"])
        cursor = add(cursor, 5, "换睡衣", "pajamas", items=["睡衣"])
        fill(cursor, bedtime, "night")
        plan = {"date": key, "wake": timestamp(wake), "bedtime": timestamp(bedtime), "clothing": clothes, "events": events,
                "opportunities": [{"name": "跟伴侣谈心", "requires": "实际交流"}, {"name": "伴侣亲密相处", "requires": "双方明确选择"}],
                "origin": "seeded_simulation", "seed_scheme": "date+event", "normal_sampler": "ziggurat_128_v1",
                "selection_policy": "one_per_period_v1", "period_choices": choices,
                "random_policy": "uniform_choices_normal_quantity_time_v1"}
        db.execute("INSERT INTO plans VALUES(?,?)", (key, json.dumps(plan, ensure_ascii=False)))
        return plan

    def _effect(self, db, s, event, edge):
        at = parse(event[edge])
        key = event["id"]+":"+edge
        if db.execute("SELECT 1 FROM events WHERE event_key=?", (key,)).fetchone():
            return
        action = event["action"]
        detail = {"name": event["name"], "edge": edge, "action": action, "planned_id": event["id"], "origin": "simulated_life"}
        if edge == "start":
            if action == "stockcheck":
                event["name"]="去超市补货" if self._needs_stock(s,at) else "查看库存"
                event["location"]="超市" if self._needs_stock(s,at) else "厨房"
                event["items"]=["购物袋"] if event["location"]=="超市" else []
                event["restock_required"]=event["location"]=="超市"
                row=db.execute("SELECT body FROM plans WHERE day=?",(at.date().isoformat(),)).fetchone()
                plan=json.loads(row[0])
                plan["events"]=[event if e["id"]==event["id"] else e for e in plan["events"]]
                db.execute("UPDATE plans SET body=? WHERE day=?",(json.dumps(plan,ensure_ascii=False),plan["date"]))
                detail["name"]=event["name"]
            elif action == "cook":
                self._cook(db, s, at, event["meal"])
            elif action == "clothes":
                c = self._clothes(s["start_day"], at.date())
                s["clothing"]["outfit"] = c["outfit"]
                if c["wash_today"]:
                    s["clothing"]["dirty"] += 1
                    s["clothing"]["laundry"] = "待洗"
            elif action == "pajamas":
                s["clothing"]["outfit"] = "睡衣"
            elif action == "wash":
                if s["clothing"]["dirty"] <= 0:
                    raise RuntimeError("没有待洗衣物")
                s["clothing"]["laundry"] = "洗涤中"
            elif action == "shopping":
                self._shop(db, s, at, event["id"])
            elif action == "baby_food":
                available = self._stock(db, s, at)
                eligible = [r for r in self.catalog["baby_food"] if all(available[n] >= q for n, q in Counter(r["ingredients"]).items())]
                detail["food"] = uniform(stream(self.config["seed"], key), [r["name"] for r in eligible]) if eligible else None
                detail["consumed"] = False
                if not eligible:
                    detail["skipped_reason"] = "没有食材齐全的辅食"
            elif action == "eat" and s["last_meal"]:
                s["last_meal"]["status"] = "用餐中"
        else:
            if action == "stockcheck" and event.get("restock_required"):
                self._shop(db,s,at,event["id"])
            elif action == "wash":
                s["clothing"]["laundry"] = "待晾"
            elif action == "hang":
                if s["clothing"]["laundry"] != "待晾":
                    raise RuntimeError("衣物尚未洗完")
                s["clothing"]["laundry"] = "晾晒中"
            elif action == "collect":
                if s["clothing"]["laundry"] != "晾晒中":
                    raise RuntimeError("衣物尚未晾晒")
                s["clothing"].update(dirty=0, laundry="已收好")
            elif action == "baby" or (action == "baby_food" and db.execute("SELECT 1 FROM events WHERE event_key=? AND json_extract(body, '$.food') IS NOT NULL", (event["id"]+":start",)).fetchone()):
                s["baby"]["last_care"] = {"at": timestamp(at), "activity": event["name"]}
            elif action == "eat" and s["last_meal"]:
                s["last_meal"]["status"] = "已吃完"
        self._log(db, key, at, "activity", detail)

    def _advance(self, db, s, requested):
        last = parse(s["updated_at"])
        if requested < last:
            return {"warning": "系统时间回退，保存进度保持不变", "pending": False}
        until = min(requested, last+timedelta(days=self.config["catchup_days"]))
        day = last.date()
        edges = []
        while day <= until.date():
            plan = self._plan(db, s, day)
            for event in plan["events"]:
                for edge in ["start", "end"]:
                    moment = parse(event[edge])
                    if last <= moment <= until:
                        # End before start at a shared boundary (wash -> hang, etc.).
                        edges.append((moment, 0 if edge == "end" else 1, event, edge))
            day += timedelta(days=1)
        for moment, _, event, edge in sorted(edges, key=lambda e:(e[0], e[1])):
            s["updated_at"] = timestamp(moment)
            self._effect(db, s, event, edge)
        s["updated_at"] = timestamp(until)
        self._stock(db, s, until)
        if s["override"] and parse(s["override"]["end"]) <= until:
            s["override"] = None
            s["paused"] = None
        s["revision"] += 1
        return {"warning": None, "pending": until < requested}

    def _current(self, db, s, at):
        plan = self._plan(db, s, at.date())
        active = next((copy.deepcopy(e) for e in plan["events"] if parse(e["start"]) <= at < parse(e["end"])), None)
        if active is None:
            prev = db.execute("SELECT body FROM plans WHERE day=?", ((at.date()-timedelta(days=1)).isoformat(),)).fetchone()
            start = parse(json.loads(prev[0])["bedtime"]) if prev and at < parse(plan["wake"]) else (parse(plan["bedtime"]) if at >= parse(plan["bedtime"]) else at.replace(hour=0,minute=0,second=0,microsecond=0))
            sleeping = at < parse(plan["wake"]) or at >= parse(plan["bedtime"])
            finish = plan["wake"] if at < parse(plan["wake"]) else self._plan(db,s,at.date()+timedelta(days=1))["wake"] if sleeping else timestamp(at+timedelta(minutes=10))
            active = {"name": "睡觉" if sleeping else "自己的时间", "start": timestamp(start),
                      "end": finish, "location": "卧室" if sleeping else "家里", "items": [], "action": "sleep" if sleeping else "activity"}
        duration = max(1, active.get("total_seconds", (parse(active["end"])-parse(active["start"])).total_seconds()))
        elapsed = active.get("elapsed_before",0)+(at-parse(active["start"])).total_seconds()
        active["progress"] = round(max(0, min(1, elapsed/duration)), 3)
        active.update(self.objects.describe(active))
        return active

    def _condition(self, db, s, at, active):
        rule = self.activity_states.rule(active["name"], active["action"])
        if active["action"] == "baby_food":
            result = db.execute("SELECT body FROM events WHERE event_key=?", (active.get("id", "")+":start",)).fetchone()
            if result and not json.loads(result[0]).get("food"):
                return None
        if rule["during"]:
            return {"tags": rule["during"], "cause": active["name"]+"进行中", "phase": "during", "since": active["start"], "until": active["end"]}
        plan = self._plan(db, s, at.date())
        bedtime = parse(plan["bedtime"])
        if active["name"] in ["自由时间", "自己的时间"] and timedelta(0) < bedtime-at <= timedelta(minutes=30):
            return {"tags": ["临睡前较平静", "节奏放缓"], "cause": "接近日常就寝时间", "phase": "bedtime", "since": timestamp(bedtime-timedelta(minutes=30)), "until": timestamp(bedtime)}
        for row in db.execute("SELECT at,body FROM events WHERE kind='activity' AND at>=? AND at<=? AND json_extract(body,'$.edge')='end' ORDER BY at DESC,sequence DESC", (timestamp(at-timedelta(minutes=60)), timestamp(at))):
            event = json.loads(row["body"])
            if event.get("action") == "paused":
                continue
            rule = self.activity_states.rule(event["name"], event.get("action"))
            until = parse(row["at"])+timedelta(minutes=rule["after_minutes"])
            if rule["after"] and at < until:
                return {"tags": rule["after"], "cause": event["name"]+"结束后", "phase": "after", "since": row["at"], "until": timestamp(until)}
        return None

    def advance(self, at=None):
        at = parse(timestamp(at or clock()))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            s = self._load(db, at)
            status = self._advance(db, s, at)
            self._save(db, s)
            return self._snapshot(db, s, status)

    def _snapshot(self, db, s, status):
        at = parse(s["updated_at"])
        active = self._current(db, s, at)
        idle = None if not s["last_interaction"] else max(0, int((at-parse(s["last_interaction"])).total_seconds()))
        return {"schema": SCHEMA, "revision": s["revision"], "simulation": True,
                "time": {"local": timestamp(at), "timezone": "Asia/Shanghai", "source": "system_clock", "network_checked_by_program": False, **status},
                "current": {k:active[k] for k in ["name", "location", "items", "holding", "surroundings", "start", "end", "progress"]},
                "last_meal": s["last_meal"], "clothing": s["clothing"], "baby": s["baby"],
                "mood": None if s["mood"] is None else {**s["mood"], "valence": round(s["mood"]["valence"], 3), "arousal": round(s["mood"]["arousal"], 3)},
                "condition": self._condition(db, s, at, active),
                "conversation": {"last_interaction": s["last_interaction"], "idle_seconds": idle,
                                 "topic_state": "暂时放下" if idle is not None and idle>=1800 else "未判定"},
                "paused": s["paused"], "interfaces": {"hermes_connected": self.hermes_connected, "delivery_enabled": False}}

    def snapshot(self):
        return self.advance()

    def timeline(self, date):
        day = datetime.fromisoformat(date).date()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            s = self._load(db, clock())
            current = parse(s["updated_at"])
            if abs((day-current.date()).days) > 366:
                raise ValueError("查看日期须在当前模拟日期前后一年内")
            plan = self._plan(db, s, day)
            self._save(db, s)
            result = copy.deepcopy(plan)
            for event in result["events"]:
                event["location"] = self.objects.location(event)
                state_hint = self.activity_states.rule(event["name"], event["action"])
                if state_hint["during"] or state_hint["after"]:
                    event["state_hint"] = state_hint
                done=db.execute("SELECT 1 FROM events WHERE event_key=?",(event["id"]+":end",)).fetchone()
                event["status"] = "interrupted" if event.get("interrupted") and parse(event["end"])<=current else "completed" if done else "active" if parse(event["start"])<=current<parse(event["end"]) else "not_replayed" if parse(event["end"])<=current else "planned"
            return result

    def inventory(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            s = self._load(db, clock())
            counts=dict(self._stock(db,s,parse(s["updated_at"])))
            self._save(db,s)
            return {"schema": SCHEMA, "ingredients": counts,
                    "lots": s["stock"], "rice_g": s["rice_g"], "drinks_ml": s["drinks_ml"], "shopping_count": s["shopping_count"]}

    def events(self, limit=50):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM events ORDER BY sequence DESC LIMIT ?", (max(1, min(300, limit)),)).fetchall()
            return [{"sequence":r["sequence"], "at":r["at"], "kind":r["kind"], "detail":json.loads(r["body"])} for r in rows]

    def context(self, snapshot=None):
        s = snapshot or self.snapshot()
        c = s["current"]
        # Facts/fields only: this does not prescribe the character's next utterance.
        result = {"time":s["time"]["local"], "activity":c["name"], "location":c["location"],
                  "progress":c["progress"], "until":c["end"], "holding":c["holding"],"surroundings":c["surroundings"]}
        if s.get("condition"):
            result["condition"] = {k:s["condition"][k] for k in ["tags", "cause"]}
        if s["last_meal"]:
            result["last_meal"] = {"dishes":s["last_meal"]["dishes"], "status":s["last_meal"]["status"]}
        return result

    def command(self, payload, at=None):
        if not isinstance(payload, dict):
            raise ValueError("命令必须是 JSON 对象")
        request_id = payload.get("request_id", "")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ValueError("需要1—128字符的 request_id")
        kind = payload.get("kind")
        if kind not in ["interaction", "emotion", "activity", "cancel_activity"]:
            raise ValueError("不支持的命令类型")
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        at = parse(timestamp(at or clock()))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM commands WHERE request_id=?", (request_id,)).fetchone()
            if old:
                if old["digest"] != digest:
                    raise Conflict("同一 request_id 不可携带不同命令")
                return json.loads(old["body"])
            s = self._load(db, at)
            status = self._advance(db, s, at)
            effective = parse(s["updated_at"])
            if effective > at or status["pending"]:
                raise Conflict("生活时间尚未同步；请等待校时/补算完成后重试")
            if kind == "interaction":
                s["last_interaction"] = timestamp(effective)
            elif kind == "emotion":
                cause = payload.get("cause")
                delta = payload.get("valence_delta", 0)
                arousal = payload.get("arousal_delta", 0)
                if not isinstance(cause, str) or not 1<=len(cause)<=160:
                    raise ValueError("情绪需要1—160字符的具体原因")
                if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or abs(v)>.2 for v in [delta,arousal]):
                    raise ValueError("情绪变化须为 -0.2—0.2 的有限数值")
                mood = s["mood"] or {"valence": .55, "arousal": .30}
                s["mood"] = {"valence":max(0,min(1,mood["valence"]+delta)), "arousal":max(0,min(1,mood["arousal"]+arousal)), "cause":cause, "at":timestamp(effective), "source":"dialogue"}
            elif kind == "activity":
                name, minutes = payload.get("name"), payload.get("minutes",30)
                if not isinstance(name,str) or not 1<=len(name)<=80 or isinstance(minutes,bool) or not isinstance(minutes,int) or not 1<=minutes<=180:
                    raise ValueError("活动名称1—80字符，时长1—180分钟")
                active = self._current(db,s,effective)
                if active["action"] not in ["activity","rest"]:
                    raise Conflict("当前为睡眠、用餐、育儿或家务，请完成后再安排临时活动")
                if s["override"]:
                    raise Conflict("已有临时活动，请先完成或取消")
                plan = self._plan(db,s,effective.date())
                original=next((e for e in plan["events"] if e["id"]==active.get("id")),None)
                if not original:
                    raise Conflict("当前没有可暂停的已安排活动")
                next_fixed = [parse(e["start"]) for e in plan["events"] if parse(e["start"])>effective and e["action"] not in ["activity","rest"]]
                boundary=min([parse(plan["bedtime"]),*next_fixed])
                remaining=(parse(original["end"])-effective).total_seconds()
                end=effective+timedelta(minutes=minutes)
                resume_end=end+timedelta(seconds=remaining)
                if resume_end>boundary:
                    raise Conflict("这段时间不足以安排临时活动并接续原活动；请缩短时长")
                total=active.get("total_seconds",(parse(original["end"])-parse(original["start"])).total_seconds())
                elapsed=active.get("elapsed_before",0)+(effective-parse(original["start"])).total_seconds()
                resume={**original,"id":original["id"]+":resume:"+request_id,"start":timestamp(end),"end":timestamp(resume_end),"elapsed_before":elapsed,"total_seconds":total}
                prefix={**original,"end":timestamp(effective),"action":"paused","interrupted":True}
                override={"id":"override:"+request_id,"name":name,"start":timestamp(effective),"end":timestamp(end),"action":"activity","location":active["location"],"items":[],"temporary":True}
                future=[]
                for event in plan["events"]:
                    if event["id"]==original["id"]:
                        future.append(prefix)
                    elif parse(event["end"])<=effective or parse(event["start"])>=resume_end:
                        future.append(event)
                    elif parse(event["end"])>resume_end:
                        future.append({**event,"start":timestamp(resume_end)})
                plan["events"]=sorted([*future,override,resume],key=lambda e:e["start"])
                db.execute("UPDATE plans SET body=? WHERE day=?",(json.dumps(plan,ensure_ascii=False),plan["date"]))
                s["paused"]={"name":active["name"],"progress":active["progress"],"resume_at":timestamp(end)}
                s["override"]=override
            else:
                if s["override"]:
                    plan=self._plan(db,s,effective.date())
                    override=next(e for e in plan["events"] if e["id"]==s["override"]["id"])
                    resume=next(e for e in plan["events"] if e.get("elapsed_before") is not None and e["start"]==override["end"])
                    duration=parse(resume["end"])-parse(resume["start"])
                    override["end"]=timestamp(effective)
                    resume["start"]=timestamp(effective)
                    resume["end"]=timestamp(effective+duration)
                    plan["events"]=sorted(plan["events"],key=lambda e:e["start"])
                    db.execute("UPDATE plans SET body=? WHERE day=?",(json.dumps(plan,ensure_ascii=False),plan["date"]))
                s["override"] = None
                s["paused"] = None
            self._log(db,"command:"+request_id,effective,"command",{k:v for k,v in payload.items() if k!="request_id"})
            self._save(db,s)
            result = {"ok":True,"request_id":request_id,"revision":s["revision"],"effective_at":timestamp(effective)}
            db.execute("INSERT INTO commands VALUES(?,?,?)",(request_id,digest,json.dumps(result)))
            return result
