"""Read-only, call-local Feishu and handoff receipt feed for the phone frontend."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import json
import sqlite3
import threading
import time

POLL_SECONDS = 1.0
QUIET_SECONDS = 1.5


@dataclass(frozen=True)
class Event:
    stamp: float
    text: str
    message_id: int = 0
    receipt_id: str = ""


class LiveFeishu:
    def __init__(self, home, receipt_dir, *, clock=time.monotonic):
        from halna_proactive import context_bridge

        self.bridge = context_bridge
        self.home = Path(home)
        self.db_path = self.home / "state.db"
        self.receipt_dir = Path(receipt_dir)
        self.clock = clock
        self._owner_id = self.bridge._feishu_owner_id(self.home)
        self.last_feishu_msg_id = 0
        self.last_feishu_ts = 0.0
        self._read_id = 0  # Intake can move ahead of acknowledgement while a reply is playing.
        self._receipts = set()
        self._receipt_versions = {}
        self._pending = []
        self._lock = threading.Lock()
        self._changed = 0.0
        self._stop = threading.Event()
        self._thread = None
        now = self.bridge.local_now()
        self._started_at = now.timestamp()
        self._initialized = False
        self.initial_context = self._initial_snapshot(now)

    def _initial_snapshot(self, now):
        if not self._owner_id:
            return ""
        try:
            with closing(self.bridge._open_ro(self.db_path, timeout=.02)) as db:
                db.execute("BEGIN")  # Both views must see the same commit.
                query = self._sessions_sql(db)
                sessions = [row[0] for row in db.execute(query, (self._owner_id,))]
                self._seed_cursor(db, sessions)
                return self.bridge.format_feishu_snapshot(
                    db, sessions, now, self._started_at - 24 * 3600)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return ""

    def _seed_cursor(self, db, sessions, *, recovering=False):
        if sessions:
            placeholders = ",".join("?" for _ in sessions)
            cutoff = " AND timestamp < ?" if recovering else ""
            parameters = (*sessions, self._started_at) if recovering else sessions
            row = db.execute(
                f"SELECT id, timestamp FROM messages WHERE session_id IN ({placeholders}) "
                f"AND role='user'{cutoff} ORDER BY id DESC LIMIT 1",
                parameters,
            ).fetchone()
            if row:
                self._read_id = self.last_feishu_msg_id = int(row[0])
                self.last_feishu_ts = float(row[1] or 0)
        self._initialized = True

    def take_initial_context(self):
        context, self.initial_context = self.initial_context, ""
        return context

    def _sessions_sql(self, db):
        return self.bridge._owner_feishu_sessions_sql(self.bridge._table_columns(db, "sessions"))

    def _message_reader(self, db):
        sessions_sql = self._sessions_sql(db)
        columns = self.bridge._table_columns(db, "messages")
        active = " AND (active IS NULL OR active=1)" if "active" in columns else ""
        compressed = " AND COALESCE(_compressed_summary,0)=0" if "_compressed_summary" in columns else ""
        query = (f"SELECT id, timestamp, content FROM messages WHERE session_id IN ({sessions_sql}) "
                 f"AND role='user' AND id>?{active}{compressed} ORDER BY id LIMIT 64")

        def read():
            if not self._initialized:
                sessions = [row[0] for row in db.execute(sessions_sql, (self._owner_id,))]
                self._seed_cursor(db, sessions, recovering=True)
            return self._read_messages(db.execute(query, (self._owner_id, self._read_id)).fetchall())

        return read

    def _read_messages(self, rows):
        result = []
        for message_id, stamp, content in rows:
            body = self.bridge._clean_turn_text(content, max_len=1800)
            if body:
                try:
                    stamp = float(stamp)
                    when = datetime.fromtimestamp(stamp, self.bridge.TZ).strftime("%H:%M")
                except (TypeError, ValueError, OverflowError, OSError):
                    continue
                result.append(Event(stamp, f"【通话中飞书新消息 · {when}】伴侣刚在飞书发来：{body}",
                                    message_id=message_id))
        if rows:
            self._read_id = rows[-1][0]
        return result

    def _read_receipts(self):
        result = []
        for path in self.receipt_dir.iterdir():
            if path.suffix != ".json" or path.stem in self._receipts:
                continue
            try:
                info = path.stat()
                version = (info.st_ino, info.st_mtime_ns, info.st_size)
                if self._receipt_versions.get(path) == version:
                    continue
                receipt = json.loads(path.read_text(encoding="utf-8"))
                status = receipt.get("status")
                if status not in {"completed", "failed"}:
                    self._receipt_versions[path] = version
                    continue
                if receipt.get("id") != path.stem or receipt.get("call_id") != self.receipt_dir.name:
                    continue
                completed = datetime.fromisoformat(receipt["completed_at"]).astimezone(self.bridge.TZ)
                when = completed.strftime("%H:%M")
                label = "已完成" if status == "completed" else "未完全完成"
                delivery = "结果已发给主人飞书私聊" if receipt.get("delivered_to_feishu") else "结果尚未发到飞书"
                summary = self.bridge._clean_turn_text(receipt.get("summary"), max_len=360)
                result.append(Event(completed.timestamp(), f"【后台转飞书任务{label} · {when}】{delivery}。{summary}",
                                    receipt_id=path.stem))
                self._receipts.add(path.stem)
                self._receipt_versions.pop(path, None)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                continue
        return result

    def poll(self, read_messages=None):
        """One read-only SQLite visit and a scan confined to this call's receipts."""
        events = []
        try:
            if self._owner_id and read_messages is None:
                with closing(self.bridge._open_ro(self.db_path, timeout=0)) as db:
                    events = self._message_reader(db)()
            elif read_messages is not None:
                events = read_messages()
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            events = []
        try:
            events.extend(self._read_receipts())
        except OSError:
            pass
        if events:
            with self._lock:
                self._pending.extend(events)
                self._changed = self.clock()
        return bool(events)

    def start(self, wake):
        def watch():
            db = None
            reader = None
            try:
                while not self._stop.is_set():
                    if self._owner_id and db is None:
                        try:
                            db = self.bridge._open_ro(self.db_path, timeout=0)
                            reader = self._message_reader(db)
                        except (OSError, sqlite3.Error):
                            if db is not None:
                                db.close()
                            db = reader = None
                    if self.poll(reader or (lambda: [])):
                        wake()
                    self._stop.wait(POLL_SECONDS)
            finally:
                if db is not None:
                    db.close()

        self._thread = threading.Thread(target=watch, daemon=True, name="phone-feishu-readonly")
        self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(1.2)

    def ready(self, idle_since, now):
        with self._lock:
            return bool(self._pending) and now - max(idle_since, self._changed) >= QUIET_SECONDS

    def batch(self):
        with self._lock:
            # Select in intake order so a later acknowledgement cannot skip a pending row ID.
            return tuple(self._pending[:16])

    @staticmethod
    def context(batch):
        return "\n".join(event.text for event in sorted(batch, key=lambda event: (event.stamp, event.message_id)))

    def acknowledge(self, batch):
        with self._lock:
            if tuple(self._pending[:len(batch)]) != batch:
                raise RuntimeError("Feishu acknowledgement must match the submitted batch")
            del self._pending[:len(batch)]
            for event in batch:
                if event.message_id:
                    self.last_feishu_msg_id = max(self.last_feishu_msg_id, event.message_id)
                    self.last_feishu_ts = max(self.last_feishu_ts, event.stamp)
