"""Small descriptive activity cues; no emotion scores or model requests."""
import copy
import json
from pathlib import Path


class ActivityStates:
    def __init__(self):
        self.data = json.loads((Path(__file__).parent/"data/activity_states.json").read_text(encoding="utf-8"))
        for rule in [*self.data["names"].values(), *self.data["actions"].values()]:
            if not 0 <= rule["after_minutes"] <= 60:
                raise ValueError("活动余韵持续时间须在0—60分钟内")
            for key in ["during", "after"]:
                if len(rule[key]) > 2 or any(not isinstance(tag, str) or not 1 <= len(tag) <= 40 for tag in rule[key]):
                    raise ValueError("活动小状态最多2个简短标签")

    def rule(self, name, action=None):
        return copy.deepcopy(self.data["names"].get(name, self.data["actions"].get(action, {"during": [], "after": [], "after_minutes": 0})))

    def catalog(self):
        return copy.deepcopy(self.data)
