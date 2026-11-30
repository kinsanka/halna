"""Offline unit tests for nightly 3-tier phone session compaction."""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest

from files import atomic_json, read_json
from phone_compact import (
    ActivePhoneRow,
    MAX_DAILY_SUMMARY_CHARS,
    MAX_MAJOR_EVENTS,
    MAX_OLDER_DIGEST_CHARS,
    TZ,
    compact_phone_session,
    find_owner_phone_session,
    merge_tiers,
    plan_tier_update,
    render_tiered_summary,
)


def _ts(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=TZ).timestamp()


class PhoneCompactTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / ".hermes"
        self.runtime = self.root / "runtime"
        self.home.mkdir()
        self.phone_env = self.root / "phone.env"
        self.phone_num = "1" + "0" * 10
        self.phone_env.write_text(f'A7670_TRUSTED_CALLER="{self.phone_num}"\n', encoding="utf-8")
        self.db_path = self.home / "state.db"
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executescript("""
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY, source TEXT, created_source TEXT, user_id TEXT,
                    chat_type TEXT, title TEXT, parent_session_id TEXT
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, timestamp REAL,
                    content TEXT, active INTEGER, _compressed_summary INTEGER
                );
            """)

    def _add_session(self, sid: str, title: str, *, source: str = "cli", parent: str | None = None) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "INSERT INTO sessions VALUES(?,?,?,?,?,?,?)",
                (sid, source, source, None, None, title, parent),
            )

    def _add_msg(self, sid: str, role: str, ts: float, content: str, *, active: int = 1, summary: int = 0) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "INSERT INTO messages VALUES(NULL,?,?,?,?,?,?)",
                (sid, role, ts, content, active, summary),
            )

    def test_find_owner_phone_session_ignores_friend_and_child_sessions(self) -> None:
        self._add_session("owner-1", f"通话{self.phone_num}")
        self._add_session("a7670-friend-v1-abc", "a7670-friend-v1-abc")
        self._add_session("child-1", f"通话{self.phone_num}", parent="owner-1")
        self.assertEqual(find_owner_phone_session(self.home, self.phone_env), "owner-1")

    def test_plan_splits_three_tiers_and_pairs_boundary_user_row(self) -> None:
        run_day = date(2026, 11, 30)
        rows = [
            ActivePhoneRow(1, "user", _ts(2026, 10, 11, 21, 0), "第一次测试电话", False),
            ActivePhoneRow(2, "assistant", _ts(2026, 10, 11, 21, 1), "喂，听到了", False),
            ActivePhoneRow(3, "user", _ts(2026, 11, 28, 14, 0), "前天聊了电影", False),
            ActivePhoneRow(4, "assistant", _ts(2026, 11, 28, 14, 1), "嗯，电影很好看", False),
            # Boundary crossing: user speaks 23:59 on Nov 28, assistant replies 00:01 on Nov 29.
            ActivePhoneRow(5, "user", _ts(2026, 11, 28, 23, 59), "晚安啦", False),
            ActivePhoneRow(6, "assistant", _ts(2026, 11, 29, 0, 1), "晚安亲爱的", False),
            ActivePhoneRow(7, "user", _ts(2026, 11, 30, 14, 0), "今天中午吃了面", False),
            ActivePhoneRow(8, "assistant", _ts(2026, 11, 30, 14, 1), "哈哈又晕碳啦", False),
        ]
        existing = {
            "daily_summaries": {
                "2026-11-20": "十天前旧摘要，应毕业进入一周前精简层",
                "2026-11-25": "五天前摘要，继续保留在近一周层",
            }
        }
        plan = plan_tier_update(rows, existing, run_day)
        self.assertTrue(plan["needs_work"])
        # Carried tail must include paired user row 5 plus rows 6, 7, 8.
        self.assertEqual(plan["carried_tail_ids"], [5, 6, 7, 8])
        self.assertEqual(sorted(plan["older_raw_by_day"].keys()), ["2026-10-11"])
        self.assertEqual(sorted(plan["week_raw_by_day"].keys()), ["2026-11-28"])
        self.assertEqual(list(plan["surviving_daily"].keys()), ["2026-11-25"])
        self.assertEqual(list(plan["graduated_daily"].keys()), ["2026-11-20"])

    def test_merge_enforces_strict_bounds_and_renders_cleanly(self) -> None:
        run_day = date(2026, 11, 30)
        plan = {
            "watermark_id": 99,
            "surviving_daily": {"2026-11-25": "聊了音乐和作息"},
        }
        llm_out = {
            "daily_summaries": [
                {"date": "2026-11-28", "summary": "A" * 500},
                {"date": "2026-11-30", "summary": "今天不应放进前天摘要"},
                {"date": "2026-10-11", "summary": "超过七天不应放进近一周摘要"},
            ],
            "older_digest": "B" * 400,
            "major_events": [
                {"date": f"2026-10-{i:02d}", "event": f"大事{i}" + "X" * 90}
                for i in range(1, 20)
            ],
        }
        merged = merge_tiers(plan, {}, llm_out, session_id="owner-1", run_day=run_day)
        self.assertEqual(list(merged["daily_summaries"].keys()), ["2026-11-25", "2026-11-28"])
        self.assertLessEqual(len(merged["daily_summaries"]["2026-11-28"]), MAX_DAILY_SUMMARY_CHARS)
        self.assertLessEqual(len(merged["older_digest"]), MAX_OLDER_DIGEST_CHARS)
        self.assertEqual(len(merged["major_events"]), MAX_MAJOR_EVENTS)

        rendered = render_tiered_summary(merged)
        self.assertIn("[CONTEXT COMPACTION — REFERENCE ONLY]", rendered)
        self.assertIn("## 一周前精简脉络与大事记", rendered)
        self.assertIn("## 近一周（前天至7天前）通话摘要", rendered)

    def test_compact_phone_session_end_to_end_and_stale_watermark_safety(self) -> None:
        run_day = date(2026, 11, 30)
        self._add_session("owner-1", f"通话{self.phone_num}")
        self._add_msg("owner-1", "user", _ts(2026, 10, 12, 10, 0), "首次通话测试")
        self._add_msg("owner-1", "assistant", _ts(2026, 10, 12, 10, 1), "听得很清楚")
        self._add_msg("owner-1", "user", _ts(2026, 11, 28, 16, 0), "约定周末吃面")
        self._add_msg("owner-1", "assistant", _ts(2026, 11, 28, 16, 1), "好呀算我一份")
        self._add_msg("owner-1", "user", _ts(2026, 11, 29, 10, 0), "昨天聊的新歌")
        self._add_msg("owner-1", "assistant", _ts(2026, 11, 29, 10, 1), "我很喜欢")

        # 1. Dry run touches nothing.
        dry = compact_phone_session(self.home, self.runtime, self.phone_env, run_day, dry_run=True)
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["to_compact_raw"], 4)
        self.assertEqual(dry["carried_tail"], 2)

        # 2. Stale watermark must NOT write phone_tiers.json.
        def stale_worker(_home: Path, req: dict) -> dict:
            if req["action"] == "summarize":
                return {
                    "daily_summaries": [{"date": "2026-11-28", "summary": "约定周末吃面。"}],
                    "older_digest": "十月中旬完成了早期电话连线。",
                    "major_events": [{"date": "2026-10-12", "event": "早期电话语音通路正式连通"}],
                }
            return {"status": "stale_watermark"}

        res_stale = compact_phone_session(
            self.home, self.runtime, self.phone_env, run_day,
            voice_busy_fn=lambda: False, worker_fn=stale_worker,
        )
        self.assertEqual(res_stale["status"], "stale_watermark")
        self.assertFalse((self.runtime / "phone_tiers.json").exists())

        # 3. Successful apply writes tiers & compacts cleanly.
        applied_requests: list[dict] = []

        def ok_worker(_home: Path, req: dict) -> dict:
            if req["action"] == "summarize":
                return {
                    "daily_summaries": [{"date": "2026-11-28", "summary": "约定周末吃面。"}],
                    "older_digest": "十月中旬完成了早期电话连线。",
                    "major_events": [{"date": "2026-10-12", "event": "早期电话语音通路正式连通"}],
                }
            applied_requests.append(req)
            return {"status": "compacted", "after_active": 1 + len(req["carried_tail_ids"])}

        res_ok = compact_phone_session(
            self.home, self.runtime, self.phone_env, run_day,
            voice_busy_fn=lambda: False, worker_fn=ok_worker,
        )
        self.assertEqual(res_ok["status"], "compacted")
        self.assertEqual(res_ok["before_active"], 6)
        self.assertEqual(res_ok["after_active"], 3)
        self.assertEqual(applied_requests[0]["carried_tail_ids"], [5, 6])
        saved = read_json(self.runtime / "phone_tiers.json")
        self.assertEqual(saved["daily_summaries"]["2026-11-28"], "约定周末吃面。")

        # 4. Active call blocks compaction before any worker call.
        called = []
        res_busy = compact_phone_session(
            self.home, self.runtime, self.phone_env, run_day,
            voice_busy_fn=lambda: True,
            worker_fn=lambda _h, r: called.append(r) or {},
        )
        self.assertEqual(res_busy["status"], "skipped_active_call")
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
