"""Local object lookup and activity-based views; no model or random calls."""
import copy
import json
from pathlib import Path


class ObjectLibrary:
    def __init__(self, path=None):
        self.data = json.loads(Path(path or Path(__file__).parent/"data/objects.json").read_text(encoding="utf-8"))
        self.by_id = {}
        self.by_name = {}
        for obj in self.data["objects"]:
            if obj["id"] in self.by_id:
                raise ValueError("物品ID重复："+obj["id"])
            self.by_id[obj["id"]] = obj
            for name in [obj["name"], *obj.get("aliases", [])]:
                if name in self.by_name:
                    raise ValueError("物品名称或别名重复："+name)
                self.by_name[name] = obj
            if obj["room"] not in self.data["rooms"]:
                raise ValueError("物品的默认空间不存在："+obj["id"])
            if not isinstance(obj["handheld"], bool) or not isinstance(obj["movable"], bool):
                raise ValueError("物品手持与移动标记必须是布尔值")
            if obj["handheld"] and not obj["movable"]:
                raise ValueError("固定物品不能标为手持："+obj["id"])
        for room in self.data["rooms"].values():
            self._check_refs(room["anchors"])
        for name, profile in self.data["activities"].items():
            if "location" in profile and profile["location"] not in self.data["rooms"]:
                raise ValueError("活动空间不存在："+name)
            self._check_refs([*profile["used"], *profile["nearby"]])
            boundary = 0
            for phase in profile["phases"]:
                if not boundary < phase["until"] <= 1:
                    raise ValueError("活动阶段进度须按顺序递增："+name)
                boundary = phase["until"]
                self._check_refs(phase["holding"])
                if any(not self.by_id[x]["handheld"] for x in phase["holding"]):
                    raise ValueError("活动不能手持家具或固定设施："+name)
            if profile["phases"] and boundary != 1:
                raise ValueError("活动阶段须覆盖到结束："+name)
        for key, maximum in [("holding", 5), ("surroundings", 8)]:
            value = self.data["limits"][key]
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError("物品摘要数量上限无效："+key)

    def _check_refs(self, refs):
        for object_id in refs:
            if object_id not in self.by_id:
                raise ValueError("未找到物品引用："+object_id)

    def describe(self, activity):
        profile = self.data["activities"].get(activity["name"])
        location = self.location(activity)
        used = []
        for name in activity.get("items", []):
            used.append(self.by_name[name]["name"] if name in self.by_name else name)
        if profile:
            used.extend(self.by_id[x]["name"] for x in profile["used"])
            phases = profile["phases"]
            held_ids = next((p["holding"] for p in phases if activity.get("progress", 0) < p["until"]), phases[-1]["holding"] if phases else [])
            holding = [self.by_id[x]["name"] for x in held_ids]
            nearby = [self.by_id[x]["name"] for x in profile["nearby"]]
        else:
            holding = [name for name in used if name in self.by_name and self.by_name[name]["handheld"]]
            nearby = []
        holding = list(dict.fromkeys(holding))[:self.data["limits"]["holding"]]
        used.extend(holding)
        anchors = [self.by_id[x]["name"] for x in self.data["rooms"].get(location, {}).get("anchors", [])]
        surroundings = [name for name in dict.fromkeys([*nearby, *anchors]) if name not in holding][:self.data["limits"]["surroundings"]]
        return {"location": location, "items": list(dict.fromkeys(used)), "holding": holding, "surroundings": surroundings}

    def location(self, activity):
        profile = self.data["activities"].get(activity["name"], {})
        return profile.get("location", "家里") if activity["location"] == "家里" else activity["location"]

    def catalog(self, room=None, category=None, handheld=None):
        if room is not None and room not in self.data["rooms"]:
            raise ValueError("未找到物品库空间")
        categories = sorted({o["category"] for o in self.data["objects"]})
        if category is not None and category not in categories:
            raise ValueError("未找到物品分类")
        if handheld is not None and handheld not in ["true", "false"]:
            raise ValueError("handheld 仅支持 true/false")
        result = []
        for obj in self.data["objects"]:
            if room is not None and obj["room"] != room:
                continue
            if category is not None and obj["category"] != category:
                continue
            if handheld is not None and obj["handheld"] != (handheld == "true"):
                continue
            entry = copy.deepcopy(obj)
            entry["activities"] = [name for name, p in self.data["activities"].items() if obj["id"] in p["used"] or obj["id"] in p["nearby"] or any(obj["id"] in phase["holding"] for phase in p["phases"])]
            result.append(entry)
        return {"version": self.data["version"], "total": len(self.by_id), "count": len(result),
                "rooms": copy.deepcopy(self.data["rooms"]), "categories": categories, "objects": result,
                "limits": self.data["limits"], "description": self.data["description"]}
