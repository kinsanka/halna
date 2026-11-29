"""Write the existing listener's queue format, guarded by trusted turn identity."""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
import uuid


REQUEST_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{8,24}\Z")


def result(**value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def normalized_number(value):
    if not isinstance(value, str) or not re.fullmatch(r"\+?[0-9]{7,15}", value):
        raise ValueError("number must contain 7-15 digits and an optional leading +")
    digits = value.removeprefix("+")
    if len(digits) == 13 and digits.startswith("86"):
        return digits[2:]
    return value


def native_background_turn():
    from gateway.session_context import get_session_env
    source = get_session_env("HERMES_SESSION_SOURCE", "").lower()
    cron = get_session_env("HERMES_CRON_SESSION", "").lower()
    return source in {"cron", "scheduler", "system", "subagent", "api_server", "kanban"} or cron in {"1", "true", "yes"}


def task_card(task, reason):
    if task is None:
        return None
    if not isinstance(task, dict) or set(task) - {"goal", "known_facts", "constraints", "end_when"}:
        raise ValueError("unsupported task card fields")
    goal = task.get("goal", reason)
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 200:
        raise ValueError("task goal must be 1-200 characters")
    card = {"goal": goal.strip()}
    for key in ("known_facts", "constraints", "end_when"):
        items = task.get(key, [])
        if (not isinstance(items, list) or len(items) > 3 or
                any(not isinstance(s, str) or not s.strip() or len(s) > 80 for s in items)):
            raise ValueError("task lists must contain at most 3 nonempty strings of at most 80 characters")
        card[key] = [s.strip() for s in items]
    if len(json.dumps(card, ensure_ascii=False, separators=(",", ":"))) > 600:
        raise ValueError("task card exceeds 600 characters; shorten it without dropping necessary constraints")
    return card


class PhoneTools:
    def __init__(self, home, queue_root=None, clock=time.time, background_check=native_background_turn):
        self.home = Path(home)
        # Operator-owned paths, never accepted from a tool's model-supplied arguments.
        self.queue = Path(queue_root) if queue_root is not None else Path.home() / ".local/state/a7670-call-mode/outbound"
        self.clock, self.background_check = clock, background_check
        self.lock = threading.RLock()
        self.grants = {}

    def owner(self, platform, sender_id):
        platform = str(getattr(platform, "value", platform) or "").lower()
        if platform in {"", "cli", "desktop", "local"}:
            return True
        try:
            cfg = json.loads((self.home / "assistant/config.json").read_text(encoding="utf-8"))
            return bool(cfg.get("platform") and cfg.get("sender_id") and
                        platform == cfg["platform"] and str(sender_id) == str(cfg["sender_id"]))
        except (OSError, ValueError):
            return False

    def capture(self, *, session_id="", turn_id="", platform="", sender_id="",
                parent_session_id="", user_message="", **kwargs):
        if not session_id:
            return
        if isinstance(user_message, list):
            text = "\n".join(p.get("text", "") for p in user_message
                             if isinstance(p, dict) and p.get("type") in {"text", "input_text"})
        else:
            text = str(user_message or "")
        allowed = bool(turn_id and text.strip() and not parent_session_id and
                       not str(session_id).startswith("a7670-friend-") and
                       self.owner(platform, sender_id) and not self.background_check())
        now = self.clock()
        with self.lock:
            self.grants = {sid: g for sid, g in self.grants.items() if now - g["at"] < 21600}
            self.grants.pop(str(session_id), None)
            if allowed:
                self.grants[str(session_id)] = dict(turn=str(turn_id), at=now,
                                                    platform=str(getattr(platform, "value", platform) or "cli"),
                                                    sender=str(sender_id))

    def forget(self, *, session_id="", **kwargs):
        with self.lock:
            self.grants.pop(str(session_id), None)

    def grant(self, session_id):
        with self.lock:
            g = self.grants.get(str(session_id))
            if (not g or self.clock() - g["at"] >= 21600 or self.background_check()
                    or not self.owner(g["platform"], g["sender"])):
                raise PermissionError("only an authenticated owner primary conversation may use phone tools")
            return dict(g)

    def read(self, path):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
                return None
            if hasattr(os, "getuid") and info.st_uid != os.getuid():
                return None
            if info.st_size > 65536:
                return None
            record = json.loads(path.read_text(encoding="utf-8"))
            return record if isinstance(record, dict) else None
        except (OSError, ValueError):
            return None

    def records(self):
        if not self.queue.exists():
            return []
        return [(p, r) for p in sorted(self.queue.glob("*.json"), reverse=True)
                if REQUEST_ID.fullmatch(p.stem) and (r := self.read(p)) is not None]

    @contextmanager
    def queue_lock(self):
        import fcntl  # Linux listener deployment; tests run on Linux too.
        self.queue.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.queue / ".halna-phone.lock", flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    @staticmethod
    def receipt(record, duplicate=False):
        return dict(ok=True, request_id=record["id"], status=record.get("status", "unknown"),
                    number=record.get("number", ""), duplicate=duplicate,
                    note="已登记不等于已接通；completed仅表示程序正常结束。")

    def call(self, args, *, session_id=None, **kwargs):
        try:
            g = self.grant(session_id)
            if not isinstance(args, dict) or set(args) - {"number", "reason", "contact_name", "task"}:
                raise ValueError("unsupported arguments")
            number = normalized_number(args.get("number"))
            reason, name = args.get("reason"), args.get("contact_name", "")
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 600:
                raise ValueError("a nonempty reason of at most 600 characters is required")
            if not isinstance(name, str) or len(name) > 100:
                raise ValueError("contact_name must be at most 100 characters")
            card = task_card(args.get("task"), reason)
            wire_reason = json.dumps(card, ensure_ascii=False, separators=(",", ":")) if card else reason.strip()
            digest = hashlib.sha256(json.dumps([str(self.home), str(session_id), g["turn"], number]).encode()).hexdigest()[:16]
            with self.lock, self.queue_lock():
                for path, record in self.records():
                    if path.stem.endswith("-" + digest):
                        return result(**self.receipt(record, duplicate=True))
                    try:
                        same_number = normalized_number(record.get("number")) == number
                    except ValueError:
                        same_number = False
                    if same_number and record.get("status") in {"queued", "dialing"}:
                        return result(**self.receipt(record, duplicate=True))
                identifier = datetime.fromtimestamp(self.clock()).astimezone().strftime("%Y%m%d-%H%M%S") + "-" + digest
                record = dict(id=identifier, status="queued", number=number, contact_name=name,
                              reason=wire_reason, created_at=datetime.fromtimestamp(self.clock()).astimezone().isoformat(),
                              source="halna_phone_tool", owner_session=str(session_id))
                if card:
                    record["task"] = card
                destination = self.queue / (identifier + ".json")
                temporary = self.queue / (identifier + ".tmp-" + uuid.uuid4().hex)
                try:
                    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(record, f, ensure_ascii=False, indent=2)
                        f.write("\n")
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(temporary, destination)
                finally:
                    temporary.unlink(missing_ok=True)
            return result(**self.receipt(record))
        except (PermissionError, ValueError) as exc:
            return result(ok=False, error=str(exc))
        except OSError:
            return result(ok=False, error="phone_queue_unavailable; do not retry automatically")

    def status(self, args, *, session_id=None, **kwargs):
        try:
            self.grant(session_id)
            if not isinstance(args, dict) or set(args) - {"request_id", "limit"}:
                raise ValueError("unsupported arguments")
            identifier, limit = args.get("request_id", ""), args.get("limit", 5)
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 10:
                raise ValueError("limit must be 1-10")
            if not isinstance(identifier, str) or (identifier and not REQUEST_ID.fullmatch(identifier)):
                raise ValueError("invalid request_id")
            if identifier:
                record = self.read(self.queue / (identifier + ".json"))
                records = [record] if record else []
            else:
                records = [r for _, r in self.records()[:limit]]
            fields = ("id", "status", "number", "contact_name", "created_at", "exit_code")
            return result(ok=True, calls=[{k: r[k] for k in fields if k in r} for r in records],
                          note="completed仅表示程序正常结束；不证明接通或完整听完，未接不自动重拨。")
        except (PermissionError, ValueError) as exc:
            return result(ok=False, error=str(exc))
        except OSError:
            return result(ok=False, error="phone_status_unavailable")
