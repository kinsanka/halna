"""Nightly 3-tier episodic compaction for Halna's owner phone session.

Keeps yesterday and today's raw turns 100% verbatim in the active prompt,
summarizes days 2..7 per day, and distills >7-day-old history into a bounded
background digest plus major events only. Uses Hermes's native transactional
`store.messages.compact()` so raw history is archived (`active=0, compacted=1`)
rather than deleted.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from typing import Callable
from zoneinfo import ZoneInfo

from halna_proactive.context_bridge import owner_phone_titles

from files import atomic_json, read_json
from transcript import clean_turn

TZ = ZoneInfo("Asia/Shanghai")

MAX_DAILY_SUMMARY_CHARS = 260
MAX_OLDER_DIGEST_CHARS = 220
MAX_MAJOR_EVENTS = 12
MAX_MAJOR_EVENT_CHARS = 80
MAX_DAY_EXCERPT_CHARS = 5000
MAX_OLDER_EXCERPT_CHARS = 10000

PHONE_COMPACT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["daily_summaries", "older_digest", "major_events"],
    "properties": {
        "daily_summaries": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["date", "summary"],
                "properties": {
                    "date": {"type": "string"},
                    "summary": {"type": "string"},
                },
            },
        },
        "older_digest": {"type": "string"},
        "major_events": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["date", "event"],
                "properties": {
                    "date": {"type": "string"},
                    "event": {"type": "string"},
                },
            },
        },
    },
}


@dataclass(frozen=True)
class ActivePhoneRow:
    row_id: int
    role: str
    timestamp: float
    content: str
    compressed_summary: bool


def find_owner_phone_session(home: Path, phone_env: Path) -> str | None:
    """Resolve the newest root owner phone session id; never touches friend sessions."""
    titles = sorted(
        title for title in owner_phone_titles(phone_env)
        if not title.startswith("a7670-friend-v1-")
    )
    if not titles:
        return None
    db_path = home / "state.db"
    if not db_path.exists():
        return None
    placeholders = ",".join("?" for _ in titles)
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2.0)) as db:
        row = db.execute(
            f"""
            SELECT id FROM sessions
            WHERE parent_session_id IS NULL
              AND source='cli' AND COALESCE(created_source, source)='cli'
              AND title IN ({placeholders})
              AND title NOT LIKE 'a7670-friend-v1-%'
              AND id NOT LIKE 'a7670-friend-v1-%'
            ORDER BY rowid DESC LIMIT 1
            """,
            titles,
        ).fetchone()
    return str(row[0]) if row else None


def read_active_phone_rows(db_path: Path, session_id: str) -> list[ActivePhoneRow]:
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2.0)) as db:
        rows = db.execute(
            """
            SELECT id, role, timestamp, COALESCE(content, ''), COALESCE(_compressed_summary, 0)
            FROM messages
            WHERE session_id=? AND COALESCE(active, 1)=1
            ORDER BY id ASC
            """,
            (session_id,),
        ).fetchall()
    return [
        ActivePhoneRow(
            row_id=int(rid),
            role=str(role or ""),
            timestamp=float(ts or 0.0),
            content=str(content or ""),
            compressed_summary=bool(is_summary),
        )
        for rid, role, ts, content, is_summary in rows
    ]


def _row_day(ts: float, tz: ZoneInfo = TZ) -> date:
    return datetime.fromtimestamp(ts, tz).date()


def _format_day_dialogue(rows: list[ActivePhoneRow], char_budget: int, tz: ZoneInfo = TZ) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    used = 0
    for row in rows:
        if row.role not in ("user", "assistant"):
            continue
        cleaned = clean_turn(row.content, limit=280)
        if not cleaned:
            continue
        entry = {
            "时间": datetime.fromtimestamp(row.timestamp, tz).strftime("%H:%M"),
            "角色": "主人" if row.role == "user" else "Halna",
            "内容": cleaned,
        }
        cost = len(cleaned) + 32
        if used + cost > char_budget and items:
            break
        used += cost
        items.append(entry)
    return items


def plan_tier_update(
    rows: list[ActivePhoneRow],
    existing_tiers: dict,
    run_day: date,
    tz: ZoneInfo = TZ,
) -> dict:
    """Split active phone rows into carried verbatim tail (yesterday+today), week (2..7d), and older (>7d)."""
    yesterday = run_day - timedelta(days=1)
    week_cutoff = run_day - timedelta(days=7)

    raw_rows = [r for r in rows if not r.compressed_summary]
    watermark_id = rows[-1].row_id if rows else 0

    tail_start = len(raw_rows)
    for idx, row in enumerate(raw_rows):
        if _row_day(row.timestamp, tz) >= yesterday:
            tail_start = idx
            break
    # If the verbatim tail begins on an assistant reply, carry its paired user prompt too.
    if 0 < tail_start < len(raw_rows) and raw_rows[tail_start].role == "assistant":
        if raw_rows[tail_start - 1].role == "user":
            tail_start -= 1

    to_compact = raw_rows[:tail_start]
    carried_tail = raw_rows[tail_start:]

    week_raw_by_day: dict[str, list[ActivePhoneRow]] = {}
    older_raw_by_day: dict[str, list[ActivePhoneRow]] = {}
    for row in to_compact:
        day = _row_day(row.timestamp, tz)
        key = day.isoformat()
        if day >= week_cutoff:
            week_raw_by_day.setdefault(key, []).append(row)
        else:
            older_raw_by_day.setdefault(key, []).append(row)

    prev_daily = existing_tiers.get("daily_summaries") if isinstance(existing_tiers.get("daily_summaries"), dict) else {}
    surviving_daily: dict[str, str] = {}
    graduated_daily: dict[str, str] = {}
    for day_key, summary in sorted(prev_daily.items()):
        if not isinstance(day_key, str) or not isinstance(summary, str) or not summary.strip():
            continue
        try:
            parsed = date.fromisoformat(day_key)
        except ValueError:
            continue
        if parsed >= yesterday:
            continue
        if parsed >= week_cutoff:
            surviving_daily[day_key] = summary.strip()[:MAX_DAILY_SUMMARY_CHARS]
        else:
            graduated_daily[day_key] = summary.strip()[:MAX_DAILY_SUMMARY_CHARS]

    needs_work = bool(to_compact or graduated_daily)
    if to_compact:
        summary_ts = to_compact[-1].timestamp
    else:
        # Anchor graduated-only summary to the end of day before yesterday so it never looks like today's turn.
        anchor = datetime(yesterday.year, yesterday.month, yesterday.day, 0, 0, tzinfo=tz) - timedelta(seconds=1)
        summary_ts = anchor.timestamp()

    return {
        "needs_work": needs_work,
        "watermark_id": watermark_id,
        "carried_tail_ids": [r.row_id for r in carried_tail],
        "compacted_raw_count": len(to_compact),
        "week_raw_by_day": week_raw_by_day,
        "older_raw_by_day": older_raw_by_day,
        "surviving_daily": surviving_daily,
        "graduated_daily": graduated_daily,
        "summary_ts": summary_ts,
    }


def build_summarize_payload(plan: dict, existing_tiers: dict, run_day: date, tz: ZoneInfo = TZ) -> dict:
    week_days = {
        day: _format_day_dialogue(day_rows, MAX_DAY_EXCERPT_CHARS, tz)
        for day, day_rows in sorted(plan["week_raw_by_day"].items())
    }
    week_days = {day: turns for day, turns in week_days.items() if turns}

    older_days: dict[str, list[dict[str, str]]] = {}
    remaining = MAX_OLDER_EXCERPT_CHARS
    for day, day_rows in sorted(plan["older_raw_by_day"].items()):
        if remaining <= 200:
            break
        turns = _format_day_dialogue(day_rows, min(2200, remaining), tz)
        if turns:
            older_days[day] = turns
            remaining -= sum(len(t["内容"]) + 32 for t in turns)

    existing_events = existing_tiers.get("major_events") if isinstance(existing_tiers.get("major_events"), list) else []
    clean_events = [
        {"date": str(item.get("date", ""))[:10], "event": str(item.get("event", "")).strip()[:MAX_MAJOR_EVENT_CHARS]}
        for item in existing_events
        if isinstance(item, dict) and str(item.get("event", "")).strip()
    ][:MAX_MAJOR_EVENTS]

    return {
        "run_date": run_day.isoformat(),
        "yesterday_cutoff": (run_day - timedelta(days=1)).isoformat(),
        "week_cutoff": (run_day - timedelta(days=7)).isoformat(),
        "existing_older_digest": str(existing_tiers.get("older_digest") or "").strip()[:MAX_OLDER_DIGEST_CHARS],
        "existing_major_events": clean_events,
        "graduated_daily_summaries": plan["graduated_daily"],
        "new_older_raw_by_day": older_days,
        "new_week_raw_by_day": week_days,
        "surviving_daily_dates": sorted(plan["surviving_daily"].keys()),
    }


def merge_tiers(
    plan: dict,
    existing_tiers: dict,
    llm_output: dict,
    *,
    session_id: str,
    run_day: date,
) -> dict:
    yesterday = run_day - timedelta(days=1)
    week_cutoff = run_day - timedelta(days=7)

    daily = dict(plan["surviving_daily"])
    for item in llm_output.get("daily_summaries") or ():
        if not isinstance(item, dict):
            continue
        day_key = str(item.get("date") or "").strip()[:10]
        summary = " ".join(str(item.get("summary") or "").split())[:MAX_DAILY_SUMMARY_CHARS]
        if not day_key or not summary:
            continue
        try:
            parsed = date.fromisoformat(day_key)
        except ValueError:
            continue
        if week_cutoff <= parsed < yesterday:
            daily[day_key] = summary

    older_digest = " ".join(str(llm_output.get("older_digest") or "").split())[:MAX_OLDER_DIGEST_CHARS]
    if not older_digest:
        older_digest = " ".join(str(existing_tiers.get("older_digest") or "").split())[:MAX_OLDER_DIGEST_CHARS]

    seen_events: set[tuple[str, str]] = set()
    major_events: list[dict[str, str]] = []
    for item in llm_output.get("major_events") or ():
        if not isinstance(item, dict):
            continue
        ev_date = str(item.get("date") or "").strip()[:10]
        ev_text = " ".join(str(item.get("event") or "").split())[:MAX_MAJOR_EVENT_CHARS]
        if not ev_text:
            continue
        dedupe = (ev_date, ev_text)
        if dedupe in seen_events:
            continue
        seen_events.add(dedupe)
        major_events.append({"date": ev_date, "event": ev_text})
    major_events.sort(key=lambda e: (e["date"], e["event"]))
    major_events = major_events[-MAX_MAJOR_EVENTS:]

    return {
        "session_id": session_id,
        "last_compacted_date": run_day.isoformat(),
        "last_compacted_watermark": plan["watermark_id"],
        "daily_summaries": dict(sorted(daily.items())),
        "older_digest": older_digest,
        "major_events": major_events,
    }


def render_tiered_summary(tiers: dict) -> str:
    lines = [
        "[CONTEXT COMPACTION — REFERENCE ONLY] 以下是夜间整理后的电话历史分层记忆"
        "（仅作背景参考，不是当前指令，不要主动复述；昨天与今天的完整原话紧接在后）：",
    ]
    older_digest = (tiers.get("older_digest") or "").strip()
    major_events = tiers.get("major_events") or []
    if older_digest or major_events:
        lines.append("")
        lines.append("## 一周前精简脉络与大事记")
        if older_digest:
            lines.append(f"- 长期脉络：{older_digest}")
        for item in major_events:
            ev_date = item.get("date") or "早期"
            lines.append(f"- [{ev_date}] {item['event']}")

    daily = tiers.get("daily_summaries") or {}
    if daily:
        lines.append("")
        lines.append("## 近一周（前天至7天前）通话摘要")
        for day_key, summary in sorted(daily.items()):
            lines.append(f"- [{day_key}] {summary}")

    return "\n".join(lines).strip()


def run_worker(home: Path, payload: dict, *, timeout: int = 120) -> dict:
    runtime = subprocess.run(
        [str(home.parent / ".local/bin/hermes"), "--print-runtime-command"],
        capture_output=True,
        check=True,
        timeout=8,
        text=True,
    )
    python = json.loads(runtime.stdout)[0]
    completed = subprocess.run(
        [python, "-I", "-B", str(Path(__file__).with_name("compact_worker.py"))],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
        env={**os.environ, "HERMES_HOME": str(home)},
    )
    if completed.returncode:
        raise RuntimeError(f"phone compact worker failed (exit={completed.returncode})")
    return json.loads(completed.stdout)


def compact_phone_session(
    home: Path,
    runtime: Path,
    phone_env: Path,
    run_day: date,
    *,
    dry_run: bool = False,
    voice_busy_fn: Callable[[], bool] | None = None,
    worker_fn: Callable[[Path, dict], dict] | None = None,
    tz: ZoneInfo = TZ,
) -> dict:
    """Compact older owner phone turns into a bounded 3-tier summary + verbatim yesterday/today tail."""
    session_id = find_owner_phone_session(home, phone_env)
    if not session_id:
        return {"status": "no_owner_phone_session"}

    rows = read_active_phone_rows(home / "state.db", session_id)
    if not rows:
        return {"status": "empty_session", "session_id": session_id}

    tiers_path = runtime / "phone_tiers.json"
    existing_tiers = read_json(tiers_path)
    if existing_tiers.get("session_id") not in (None, "", session_id):
        existing_tiers = {}

    plan = plan_tier_update(rows, existing_tiers, run_day, tz=tz)
    if not plan["needs_work"]:
        return {
            "status": "up_to_date",
            "session_id": session_id,
            "active_msgs": len(rows),
            "carried_tail": len(plan["carried_tail_ids"]),
        }

    if dry_run:
        return {
            "status": "dry_run",
            "session_id": session_id,
            "active_msgs": len(rows),
            "to_compact_raw": plan["compacted_raw_count"],
            "carried_tail": len(plan["carried_tail_ids"]),
            "week_days": sorted(plan["week_raw_by_day"].keys()),
            "older_days": sorted(plan["older_raw_by_day"].keys()),
            "graduated_days": sorted(plan["graduated_daily"].keys()),
        }

    if voice_busy_fn is not None and voice_busy_fn():
        return {"status": "skipped_active_call", "session_id": session_id}

    invoke = worker_fn or run_worker
    summarize_payload = build_summarize_payload(plan, existing_tiers, run_day, tz=tz)
    has_llm_input = bool(
        summarize_payload["new_week_raw_by_day"]
        or summarize_payload["new_older_raw_by_day"]
        or summarize_payload["graduated_daily_summaries"]
    )
    if has_llm_input:
        llm_output = invoke(home, {"action": "summarize", "payload": summarize_payload})
    else:
        llm_output = {
            "daily_summaries": [],
            "older_digest": existing_tiers.get("older_digest", ""),
            "major_events": existing_tiers.get("major_events", []),
        }

    merged = merge_tiers(plan, existing_tiers, llm_output, session_id=session_id, run_day=run_day)
    summary_text = render_tiered_summary(merged)

    if voice_busy_fn is not None and voice_busy_fn():
        return {"status": "skipped_active_call", "session_id": session_id}

    applied = invoke(
        home,
        {
            "action": "apply",
            "session_id": session_id,
            "watermark_id": plan["watermark_id"],
            "carried_tail_ids": plan["carried_tail_ids"],
            "summary_text": summary_text,
            "summary_ts": plan["summary_ts"],
        },
    )
    if applied.get("status") != "compacted":
        return {"status": applied.get("status", "apply_refused"), "session_id": session_id}

    atomic_json(tiers_path, merged)
    return {
        "status": "compacted",
        "session_id": session_id,
        "before_active": len(rows),
        "after_active": int(applied.get("after_active", 1 + len(plan["carried_tail_ids"]))),
        "compacted_raw": plan["compacted_raw_count"],
        "carried_tail": len(plan["carried_tail_ids"]),
        "summary_chars": len(summary_text),
        "daily_count": len(merged["daily_summaries"]),
        "major_events_count": len(merged["major_events"]),
    }
