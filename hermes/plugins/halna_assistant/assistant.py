"""Small, durable personal-assistant state. No model or network calls at idle."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")
DEFAULTS = {
    "timezone": "Asia/Shanghai", "enabled": False,
    "platform": "", "sender_id": "", "deliver": "", "reminder_job_id": "",
    "quiet_start": 23, "quiet_end": 8, "followup_minutes": 60,
    "max_followups": 2, "max_messages_per_day": 5,
    "slots": [["09:30", "睡眠与早餐"], ["13:30", "饮食与运动"],
              ["21:30", "学习与今日资料"]],
}


def human_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(x.get("text", "") for x in value
                         if isinstance(x, dict) and x.get("type") in {"text", "input_text"})
    return ""


def proactive_allows_checkin(home, now):
    """Apply the shared proactive quiet window and avoid two concurrent check-ins."""
    plugins = home / "plugins"
    if not (plugins / "halna_proactive/plugin.yaml").is_file():
        return True
    import sys
    if str(plugins) not in sys.path:
        sys.path.insert(0, str(plugins))
    from halna_proactive.scheduler import native_checkin_allowed
    return native_checkin_allowed(home, datetime.fromtimestamp(now, BEIJING))


def record_proactive_checkin(home, token, topic, delivered_at):
    """Best-effort sync of delivered native check-in to halna-proactive-call unanswered tracker."""
    try:
        plugins = Path(home) / "plugins"
        if not (plugins / "halna_proactive/plugin.yaml").is_file():
            return
        import sys
        if str(plugins) not in sys.path:
            sys.path.insert(0, str(plugins))
        from halna_proactive.state import Store
        Store().record_proactive_feishu(
            sent_at=delivered_at,
            text_excerpt=f"日常主动关心（{topic}）",
            reason=f"checkin:{topic}",
            source="halna_personal_checkin",
            message_id=str(token or ""),
        )
    except Exception:
        return


class Assistant:
    def __init__(self, home, clock=time.time):
        self.home = Path(home)
        self.root = self.home / "assistant"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.clock = clock
        self.db = self.root / "assistant.sqlite3"
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS notices (
                    token TEXT PRIMARY KEY, day TEXT, slot TEXT, topic TEXT, kind TEXT,
                    created REAL, execution_id TEXT, status TEXT, delivered REAL);
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def config(self):
        path = self.root / "config.json"
        return {**DEFAULTS, **(json.loads(path.read_text(encoding="utf-8")) if path.exists() else {})}

    def is_owner(self, platform, sender_id):
        platform = str(getattr(platform, "value", platform) or "").lower()
        if platform in {"", "cli"}:
            return True  # Local, authorized primary CLI, never cron/API/child turns.
        cfg = self.config()
        return bool(cfg["platform"] and cfg["sender_id"] and
                    platform == cfg["platform"] and str(sender_id) == str(cfg["sender_id"]))

    @staticmethod
    def get(db, key, default=None):
        row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def put(db, key, value):
        db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value, ensure_ascii=False)))

    def reply(self, text):
        now = self.clock()
        clean = text.strip().rstrip("。！!~～ ")
        result = None
        with self.connection() as db:
            self.put(db, "last_reply", now)
            # A reply only acknowledges reminders already being generated or delivered.
            db.execute("UPDATE notices SET status='acknowledged' WHERE status IN ('pending','delivered')")
            if clean in {"暂停提醒", "不要再提醒", "停止提醒"}:
                self.put(db, "paused", True)
                result = "主动关心已暂停；说“恢复提醒”可恢复。"
            elif clean in {"恢复提醒", "继续提醒"}:
                self.put(db, "paused", False)
                self.put(db, "snooze_until", 0)
                result = "主动关心已恢复，仍遵守安静时段。"
            elif clean in {"我要睡了", "我睡了", "睡觉了", "今晚别提醒了"}:
                tomorrow = datetime.fromtimestamp(now, BEIJING).replace(hour=8, minute=0, second=0, microsecond=0)
                if tomorrow.timestamp() <= now:
                    tomorrow += timedelta(days=1)
                self.put(db, "snooze_until", tomorrow.timestamp())
                result = "已安静到北京时间下一次08:00。"
            elif clean in {"我在忙", "忙一会儿", "两小时后再提醒"}:
                self.put(db, "snooze_until", now + 7200)
                result = "已延后两小时，这段时间不追问。"
        return result

    def reconcile(self, get_execution):
        """Only native delivery receipts allow follow-ups; unknown/failure stays quiet."""
        with self.connection() as db:
            rows = db.execute("SELECT * FROM notices WHERE status='pending'").fetchall()
            for row in rows:
                receipt = get_execution(row["execution_id"]) if row["execution_id"] else None
                if receipt and receipt.get("status") in {"completed", "failed", "unknown"}:
                    sent = receipt.get("status") == "completed" and receipt.get("delivery_outcome") == "delivered"
                    suppressed = receipt.get("status") == "completed" and receipt.get("delivery_outcome") == "suppressed"
                    delivered_ts = self.clock() if sent else None
                    db.execute("UPDATE notices SET status=?,delivered=? WHERE token=?",
                               ("delivered" if sent else "suppressed" if suppressed else "delivery_unknown",
                                delivered_ts, row["token"]))
                    if sent:
                        record_proactive_checkin(self.home, row["token"], row["topic"], delivered_ts)
                elif self.clock() - row["created"] > 7200:
                    db.execute("UPDATE notices SET status='delivery_unknown' WHERE token=?", (row["token"],))

    def due(self, execution_id):
        cfg, now = self.config(), self.clock()
        local = datetime.fromtimestamp(now, BEIJING)
        quiet = (local.hour >= cfg["quiet_start"] or local.hour < cfg["quiet_end"])
        if not (cfg["enabled"] and cfg["deliver"] and cfg["sender_id"] and execution_id) or quiet:
            return {"wakeAgent": False}
        if not proactive_allows_checkin(self.home, now):
            return {"wakeAgent": False}
        day = local.date().isoformat()
        with self.connection() as db:
            if self.get(db, "paused", False) or self.get(db, "snooze_until", 0) > now:
                return {"wakeAgent": False}
            if now - self.get(db, "last_reply", 0) < 1800:
                return {"wakeAgent": False}
            rows = db.execute("SELECT * FROM notices WHERE day=? ORDER BY created", (day,)).fetchall()
            if any(r["status"] == "pending" for r in rows) or len(rows) >= cfg["max_messages_per_day"]:
                return {"wakeAgent": False}
            # A native suppressed receipt proves nothing was sent. Permit a bounded
            # retry within the original slot; uncertain delivery still blocks it.
            rows = [r for r in rows if r["status"] != "suppressed"]
            if rows and now - max(r["created"] for r in rows) < cfg["followup_minutes"] * 60:
                return {"wakeAgent": False}
            unanswered = [r for r in rows if r["status"] == "delivered" and r["created"] > self.get(db, "last_reply", 0)]
            topic, slot, kind = None, None, "checkin"
            if unanswered and sum(r["kind"] == "followup" for r in rows) < cfg["max_followups"]:
                last = unanswered[-1]
                if now - last["delivered"] >= cfg["followup_minutes"] * 60:
                    topic, slot, kind = last["topic"], last["slot"], "followup"
            if topic is None:
                for candidate, subject in cfg["slots"]:
                    hour, minute = map(int, candidate.split(":"))
                    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()
                    if 0 <= now - target < 2700 and not any(r["slot"] == candidate for r in rows):
                        topic, slot = subject, candidate
                        break
            if topic is None:
                return {"wakeAgent": False}
            token = hashlib.sha256(f"{execution_id}:{day}:{slot}:{kind}".encode()).hexdigest()[:24]
            db.execute("INSERT INTO notices VALUES (?,?,?,?,?,?,?,?,NULL)",
                       (token, day, slot, topic, kind, now, execution_id, "pending"))
            # "token" is a secret-bearing key in Hermes's native prompt redactor.
            return {"wakeAgent": True, "notice_id": token, "time": local.isoformat(),
                    "topic": topic, "kind": kind, "unanswered_count": len(unanswered)}

    def guard(self, token):
        cfg = self.config()
        now = self.clock()
        local = datetime.fromtimestamp(now, BEIJING)
        if not proactive_allows_checkin(self.home, now):
            return False
        with self.connection() as db:
            row = db.execute("SELECT * FROM notices WHERE token=?", (token,)).fetchone()
            return bool(row and row["status"] == "pending" and now - row["created"] < 1800 and
                        cfg["enabled"] and not self.get(db, "paused", False) and
                        self.get(db, "snooze_until", 0) <= now and
                        not (local.hour >= cfg["quiet_start"] or local.hour < cfg["quiet_end"]))

    def status(self):
        with self.connection() as db:
            paused = self.get(db, "paused", False)
        return {"enabled": self.config()["enabled"], "paused": paused, "knowledge": "native llm-wiki / obsidian"}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--home", type=Path, default=Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")))
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    gate = sub.add_parser("guard"); gate.add_argument("token")
    reply = sub.add_parser("reply"); reply.add_argument("text")
    args = p.parse_args()
    a = Assistant(args.home)
    if args.command == "status": result = a.status()
    elif args.command == "guard": result = {"send": a.guard(args.token)}
    elif args.command == "reply": result = {"control": a.reply(args.text)}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
