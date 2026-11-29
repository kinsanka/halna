"""Loopback-only bridge. No model calls, shell execution, or chat body storage."""
import hashlib
import json
import logging
import os
import time
import urllib.parse
import urllib.request

LOG = logging.getLogger(__name__)
BASE = "http://127.0.0.1:9120/api/v1/"


class LifeClient:
    def __init__(self, timeout=0.8):
        self.timeout = max(0.1, min(2.0, float(timeout)))
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.last_warning = None

    def request(self, route, body=None, timeout=None):
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(BASE+route, data=payload, headers={"Content-Type":"application/json"})
        with self.opener.open(req, timeout=self.timeout if timeout is None else timeout) as response:
            raw = response.read(131073)
        if len(raw) > 131072:
            raise ValueError("Life response exceeds limit")
        return json.loads(raw)

    def capture(self, *, user_message="", platform="", parent_session_id="", session_id="", turn_id="", **kwargs):
        if parent_session_id:
            return None
        synthetic_opening = False
        if os.environ.get("HALNA_PHONE_FRONTEND") == "1":
            if os.environ.get("HALNA_PHONE_OWNER") != "1":
                return None
            text_msg = str(user_message)
            if text_msg.startswith(("【电话连接事件】", "【通话中飞书事件】")):
                return None
            if text_msg.startswith("【通话开始】"):
                synthetic_opening = True
        # The native host invokes this once per conversation turn; the API receipt
        # remains idempotent if the same turn is replayed by the host.
        start = time.monotonic()
        try:
            if (not synthetic_opening and user_message and str(user_message).strip()
                    and platform not in {"cron", "scheduler", "system"} and turn_id):
                digest = hashlib.sha256((str(session_id)+":"+str(turn_id)).encode()).hexdigest()
                self.request("commands", {"request_id":"hermes-turn-"+digest, "kind":"interaction"})
            remaining = self.timeout-(time.monotonic()-start)
            if remaining <= 0:
                return None
            snapshot = self.request("context", timeout=remaining)
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get("time"), str) or not isinstance(snapshot.get("activity"), str):
                raise ValueError("Invalid life context")
            result = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
            if len(result) > 1800:
                raise ValueError("Life context exceeds limit")
            self.last_warning = None
            return {"context":"当前生活背景（本轮时间为准，按需使用，不必复述）："+result}
        except Exception as exc:
            # Only exception type is logged; no credentials, chat text or remote
            # payload is exposed. Do not block chat or inject a stale cache.
            if self.last_warning is None or time.monotonic()-self.last_warning >= 60:
                LOG.warning("Life context skipped: %s", type(exc).__name__)
                self.last_warning = time.monotonic()
            return None

    def query(self, args, **kwargs):
        try:
            section = args.get("section", "current")
            if section == "current":
                route = "context"
            elif section == "today":
                route = "timeline"
                if args.get("date"):
                    route += "?"+urllib.parse.urlencode({"date":args["date"]})
            elif section == "inventory":
                route = "inventory"
            elif section == "objects":
                q = {k:args[k] for k in ["room", "category"] if args.get(k)}
                if "handheld" in args:
                    if not isinstance(args["handheld"], bool):
                        raise ValueError("handheld must be boolean")
                    q["handheld"] = str(args["handheld"]).lower()
                route = "objects"+("?"+urllib.parse.urlencode(q) if q else "")
            elif section == "events":
                limit = args.get("limit", 12)
                if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
                    raise ValueError("limit must be 1-50")
                route = "events?"+urllib.parse.urlencode({"limit":limit})
            else:
                raise ValueError("Unknown section")
            return json.dumps(self.request(route), ensure_ascii=False, separators=(",", ":"))
        except Exception as exc:
            return json.dumps({"error":"life_query_unavailable", "reason":type(exc).__name__})
