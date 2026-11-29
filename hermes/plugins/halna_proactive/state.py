"""Shared local configuration and atomic, private schedule state."""
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path.home() / ".local/state/halna-proactive-call"
PROACTIVE_SOURCE = "halna_proactive"
# The running A7670 listener passes only the task's reason string to its voice worker.
PHONE_MARKER = "Halna主动来电：禁止后台任务，挂断或未接后不重拨。"


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {} if default is None else default


def atomic_json(path, data):
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def lock(path, *, nonblocking=False):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield
    finally:
        os.close(fd)


def local_now():
    return datetime.now(TZ)


def short_text(value, limit):
    """Remove credential-shaped fragments and routing identifiers before model use."""
    if not isinstance(value, str):
        return ""
    value = re.sub(r"(?is)-----BEGIN [^-\n]+-----.*?-----END [^-\n]+-----", "[redacted]", value)
    value = re.sub(r"(?i)(?:https?://|mailto:)[^\s<>\"\[\]，。；]+", "[link]", value)
    value = re.sub(r"(?i)\b(?:bearer\s+|(?:[\w.-]*(?:token|secret|password|api[_-]?key|webhook)\s*[:=]\s*))[^\s,\"'，。；]+",
                   "[redacted]", value)
    value = re.sub(r"(?<!\w)(?:ou_|oc_|cli_|sk-|gh[pousr]_)[\w-]{8,}", "[redacted]", value)
    value = re.sub(r"(?<![\d\w])\+?\d(?:[ -]?\d){6,15}(?![\d\w])", "[number]", value)
    return " ".join(value.split())[:limit]


def parse_clock(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("时间请使用 HH:MM（北京时间）")
    return time.fromisoformat(value)


def parse_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        raise ValueError("日期请使用 YYYY-MM-DD（北京时间）")
    return date.fromisoformat(value)


def parse_until(value):
    if not isinstance(value, str):
        raise ValueError("免打扰结束时间需要 ISO 8601 时区")
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("免打扰结束时间需要 ISO 8601 时区") from None
    if result.utcoffset() is None:
        raise ValueError("免打扰结束时间需要时区，例如 +08:00")
    return result.astimezone(TZ)


def interval(day, window):
    start = datetime.combine(day, parse_clock(window["start"]), TZ)
    end = datetime.combine(day, parse_clock(window["end"]), TZ)
    if end < start:
        end += timedelta(days=1)
    if not timedelta(minutes=15) <= end - start <= timedelta(hours=3):
        raise ValueError("作息窗口需为 15 分钟至 3 小时")
    return start, end


def in_window(now, start, end):
    first, last = parse_clock(start), parse_clock(end)
    current = now.time()
    return first <= current < last if first < last else current >= first or current < last


class Store:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        self.path = self.root / "state.json"

    def read(self):
        return read_json(self.path)

    def config(self):
        return read_json(self.root / "config.json")

    def locked(self):
        return lock(self.root / "state.lock")

    def save(self, data):
        atomic_json(self.path, data)

    def record_proactive_feishu(self, *, sent_at, text_excerpt, reason, source, message_id=""):
        """Atomically record the latest proactive Feishu message for unanswered-escalation checks."""
        with self.locked():
            data = self.read()
            existing = data.get("last_proactive_feishu")
            if isinstance(existing, dict) and float(existing.get("sent_at") or 0) > float(sent_at):
                return data
            data["last_proactive_feishu"] = {
                "id": str(message_id or ""),
                "sent_at": float(sent_at),
                "text_excerpt": short_text(text_excerpt, 180),
                "reason": short_text(reason, 60),
                "source": short_text(source, 60),
                "escalated_at": None,
            }
            self.save(data)
            return data

    def update(self, args, now=None, jitter=None):
        now = now or local_now()
        jitter = jitter or (lambda: secrets.randbelow(11) - 5)
        supported = {"wake_window", "sleep_window", "sleep_followup_minutes", "sleep_followup_voice",
                     "sleep_done_date", "mute_until", "unmute", "note"}
        if not isinstance(args, dict) or not args or set(args) - supported:
            raise ValueError("请提供有效的作息调整")
        if "unmute" in args and args["unmute"] is not True:
            raise ValueError("恢复提醒时请设置 unmute=true")
        if "unmute" in args and "mute_until" in args:
            raise ValueError("请只指定免打扰或恢复其中一项")
        if "sleep_done_date" in args and "sleep_followup_minutes" in args:
            raise ValueError("请只指定已睡或安排回催其中一项")
        if "sleep_followup_voice" in args and (
                "sleep_followup_minutes" not in args or type(args["sleep_followup_voice"]) is not bool):
            raise ValueError("只有安排回催时才可设置是否电话")
        if "note" in args and (not isinstance(args["note"], str) or len(args["note"]) > 200):
            raise ValueError("备注最多 200 字")

        today, tomorrow = now.date(), now.date() + timedelta(days=1)
        patch = {}
        for key in ("wake_window", "sleep_window"):
            if key not in args:
                continue
            window = args[key]
            allowed = {"date", "start", "end", "voice"} if key == "sleep_window" else {"date", "start", "end"}
            if (not isinstance(window, dict) or set(window) - allowed or
                    not {"date", "start", "end"} <= set(window) or type(window.get("voice", False)) is not bool):
                raise ValueError("作息窗口需要日期、开始和结束时间")
            day = parse_date(window["date"])
            start, end = interval(day, window)
            if day not in {today, tomorrow} or end <= now:
                raise ValueError("只能安排尚未过期的今天或明天")
            if key == "wake_window" and (start.date() != end.date() or start.hour < 2):
                raise ValueError("起床窗口须在同一个自然日且不早于 02:00")
            patch[key] = dict(window)

        done_dates = None
        if "sleep_done_date" in args:
            day = parse_date(args["sleep_done_date"])
            if day not in {today, tomorrow}:
                raise ValueError("已睡日期需要是今天或明天")
            done_dates = {day.isoformat()}
            if day == today and now.hour >= 9:
                done_dates.add(tomorrow.isoformat())
        if "sleep_followup_minutes" in args:
            minutes = args["sleep_followup_minutes"]
            if type(minutes) is not int or not 1 <= minutes <= 180:
                raise ValueError("回催请设置为 1 至 180 分钟")
            patch["sleep_followup_at"] = (now + timedelta(minutes=max(1, minutes + jitter()))).isoformat()
            patch["sleep_followup_voice"] = args.get("sleep_followup_voice", False)
        if "mute_until" in args:
            until = parse_until(args["mute_until"])
            if not now < until <= now + timedelta(days=2):
                raise ValueError("免打扰结束时间需在接下来两天内")
            patch["mute_until"] = until.isoformat()
        if "note" in args:
            patch["note"] = short_text(args["note"], 200)

        with self.locked():
            data = self.read()
            data.update(patch)
            if done_dates is not None:
                data["sleep_done_date"] = args["sleep_done_date"]
                data["sleep_done_dates"] = sorted(done_dates)
                data.pop("sleep_followup_at", None)
                data.pop("sleep_followup_voice", None)
            if done_dates is None and ("sleep_window" in patch or "sleep_followup_at" in patch):
                data.pop("sleep_done_date", None)
                data.pop("sleep_done_dates", None)
            if "unmute" in args:
                data.pop("mute_until", None)
            if set(args) != {"note"}:
                data["schedule_revision"] = secrets.token_hex(8)
            self.save(data)
        return data


def active_overrides(data, now, followup_minutes):
    result = {}
    for key in ("wake_window", "sleep_window"):
        window = data.get(key)
        if window:
            start, end = interval(parse_date(window["date"]), window)
            if key == "wake_window":
                end = datetime.combine(start.date() + timedelta(days=1), time(), TZ)
            elif start.hour >= 9:
                # An evening override also replaces the default after midnight.
                end = max(end, datetime.combine(start.date() + timedelta(days=1), time(2), TZ))
            elif start.date() == now.date():
                end = max(end, datetime.combine(start.date(), time(2), TZ))
            if end > now:
                result[key] = window
    if data.get("sleep_followup_at"):
        due = parse_until(data["sleep_followup_at"])
        if now < due + timedelta(minutes=followup_minutes):
            result.update(sleep_followup_at=due.isoformat(), sleep_followup_voice=data.get("sleep_followup_voice", False))
    if data.get("mute_until") and parse_until(data["mute_until"]) > now:
        result["mute_until"] = data["mute_until"]
    for key in ("sleep_done_dates", "wake_sent_date", "sleep_sent_dates"):
        values = data.get(key, [])
        if isinstance(values, str):
            values = [values]
        if dates := [value for value in values if value >= now.date().isoformat()]:
            result[key] = dates if key.endswith("dates") else dates[0]
    if data.get("note") and result:
        result["note"] = data["note"]
    return result
