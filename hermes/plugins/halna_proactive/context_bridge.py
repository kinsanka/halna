"""Fast (<5ms) read-only local SQLite bridge for 24h Feishu <-> Owner Phone continuity."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
import json
import re
import shlex
import sqlite3
from pathlib import Path

from .state import TZ, local_now, read_json

HOME = Path.home() / ".hermes"
PHONE_ENV = Path.home() / ".config/a7670-sms-forwarder.env"

FEISHU_TO_PHONE_HEADER = "【系统实时同步·飞书私聊最新消息（刚从本地数据库实时读取；即使前面历史记录里说过看不到飞书，那也是旧情况，下方就是伴侣刚发来的飞书真实原文，请直接依据内容自然回答）】"
PHONE_TO_FEISHU_HEADER = "【近期电话通话近况（仅供自然衔接，不必机械复述）】"

_MARKER_SPLIT_RE = re.compile(r"\[\[(?:BACKGROUND_TASK|FEISHU_HANDOFF|OWNER_REQUEST|END_CALL)\]\]")
_ECHO_BLOCK_RE = re.compile(
    r"(?:【(?:近期(?:飞书聊天|电话通话)近况|已实时同步的近期飞书私聊记录|系统实时同步·飞书私聊最新消息)[^\n]*】|当前生活背景（[^\n]*）：|贴身助手控制已执行：)[^\n]*(?:\n(?:\[[^\]]+\]\s*(?:伴侣|Halna):[^\n]*))*",
)
_SYNTHETIC_PROMPTS = {"【通话开始】", "[通话开始]", "【通话中飞书事件】"}
_SYNTHETIC_PREFIXES = ("【电话连接事件】", "[Cron delivery:", "[Webhook delivery:")


def normalized_phone_number(number: str) -> str:
    digits = re.sub(r"\D", "", str(number or ""))
    return digits[2:] if digits.startswith("86") and len(digits) == 13 else digits


def owner_phone_titles(env_path: Path = PHONE_ENV) -> set[str]:
    """Return exact session titles belonging to the authenticated owner phone line only."""
    try:
        path = Path(env_path)
        if not path.is_file():
            return set()
        for line in path.read_text(encoding="utf-8").splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() == "A7670_TRUSTED_CALLER":
                parts = shlex.split(value, comments=True)
                if len(parts) == 1 and re.fullmatch(r"\+?[0-9]{7,15}", parts[0]):
                    norm = normalized_phone_number(parts[0])
                    if norm:
                        return {"通话" + norm, "a7670-phone-native", "a7670-phone-mode"}
                break
    except (OSError, ValueError):
        return set()
    return set()


def _extract_text(content) -> str:
    if isinstance(content, str):
        s = content.strip()
        if s.startswith("["):
            try:
                parts = json.loads(s)
                if isinstance(parts, list):
                    return " ".join(
                        p["text"] for p in parts
                        if isinstance(p, dict) and p.get("type") in {"text", "input_text"}
                        and isinstance(p.get("text"), str)
                    )
            except ValueError:
                pass
        return content
    if isinstance(content, list):
        return " ".join(
            p["text"] for p in content
            if isinstance(p, dict) and p.get("type") in {"text", "input_text"}
            and isinstance(p.get("text"), str)
        )
    return ""


def _clean_turn_text(content, max_len: int = 180) -> str:
    raw = _extract_text(content)
    if not raw:
        return ""
    raw = _MARKER_SPLIT_RE.split(raw, maxsplit=1)[0]
    raw = _ECHO_BLOCK_RE.sub("", raw)
    cleaned = " ".join(raw.split()).strip()
    if not cleaned or cleaned in _SYNTHETIC_PROMPTS or cleaned.startswith(_SYNTHETIC_PREFIXES):
        return ""
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _format_beijing_stamp(ts: float, now_dt: datetime) -> str:
    dt = datetime.fromtimestamp(ts, TZ)
    if dt.date() == now_dt.date():
        return dt.strftime("%H:%M")
    if dt.date() == now_dt.date() - timedelta(days=1):
        return "昨天 " + dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def _open_ro(db_path: Path, *, timeout=0.5):
    return sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=timeout)


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _fetch_turns(
    db: sqlite3.Connection,
    session_ids: list[str],
    cutoff_ts: float,
    now_ts: float,
    max_turns: int,
) -> list[tuple[str, str, float]]:
    if not session_ids:
        return []
    cols = _table_columns(db, "messages")
    extra_clauses = []
    if "active" in cols:
        extra_clauses.append("(active IS NULL OR active=1)")
    if "_compressed_summary" in cols:
        extra_clauses.append("COALESCE(_compressed_summary, 0)=0")
    if "tool_calls" in cols:
        extra_clauses.append("(role='user' OR tool_calls IS NULL OR tool_calls IN ('[]',''))")
    extra_sql = (" AND " + " AND ".join(extra_clauses)) if extra_clauses else ""
    placeholders = ",".join("?" for _ in session_ids)
    rows = db.execute(
        f"""
        SELECT role, content, timestamp FROM messages
        WHERE session_id IN ({placeholders})
          AND role IN ('user', 'assistant')
          AND timestamp >= ? AND timestamp <= ?
          {extra_sql}
        ORDER BY timestamp DESC, id DESC
        LIMIT ?
        """,
        (*session_ids, cutoff_ts, now_ts + 2.0, max_turns * 4),
    ).fetchall()
    turns: list[tuple[str, str, float]] = []
    for role, content, ts in rows:
        text = _clean_turn_text(content)
        if not text:
            continue
        turns.append((role, text, float(ts)))
        if len(turns) >= max_turns:
            break
    turns.reverse()
    return turns


def _format_digest(header: str, turns: list[tuple[str, str, float]], now_dt: datetime, max_chars: int) -> str:
    if not turns:
        return ""
    lines = [
        f"[{_format_beijing_stamp(ts, now_dt)}] {'伴侣' if role == 'user' else 'Halna'}: {text}"
        for role, text, ts in turns
    ]
    kept: list[str] = []
    budget = max(80, max_chars - len(header) - 1)
    used = 0
    for line in reversed(lines):
        cost = len(line) + (1 if kept else 0)
        if used + cost > budget:
            if not kept:
                kept.append(line[: max(20, budget - 1)] + "…")
            break
        kept.append(line)
        used += cost
    kept.reverse()
    return header + "\n" + "\n".join(kept)


def _feishu_owner_id(home: Path) -> str:
    try:
        owner = read_json(Path(home) / "assistant/config.json")
    except (OSError, ValueError):
        return ""
    if isinstance(owner, dict) and owner.get("platform") == "feishu" and owner.get("sender_id"):
        return str(owner["sender_id"])
    return ""


def _owner_feishu_sessions_sql(cols: set[str]) -> str:
    order_col = "COALESCE(last_activity_at, started_at)" if "last_activity_at" in cols else "started_at"
    created_expr = "COALESCE(created_source, source)='feishu'" if "created_source" in cols else "source='feishu'"
    return f"""
        SELECT id FROM sessions
        WHERE parent_session_id IS NULL
          AND source='feishu' AND {created_expr}
          AND user_id=? AND chat_type='dm'
        ORDER BY {order_col} DESC
        LIMIT 20
        """


def _owner_feishu_sessions(db: sqlite3.Connection, home: Path) -> list[str]:
    owner_id = _feishu_owner_id(home)
    if not owner_id:
        return []
    query = _owner_feishu_sessions_sql(_table_columns(db, "sessions"))
    return [row[0] for row in db.execute(query, (owner_id,))]


def _owner_phone_sessions(db: sqlite3.Connection, env_path: Path) -> list[str]:
    titles = sorted(t for t in owner_phone_titles(env_path) if not t.startswith("a7670-friend-v1-"))
    if not titles:
        return []
    cols = _table_columns(db, "sessions")
    order_col = "COALESCE(last_activity_at, started_at)" if "last_activity_at" in cols else "started_at"
    created_expr = "COALESCE(created_source, source)='cli'" if "created_source" in cols else "source='cli'"
    placeholders = ",".join("?" for _ in titles)
    rows = db.execute(
        f"""
        SELECT id FROM sessions
        WHERE parent_session_id IS NULL
          AND source='cli' AND {created_expr}
          AND title IN ({placeholders})
          AND COALESCE(title, '') NOT LIKE 'a7670-friend-v1-%'
        ORDER BY {order_col} DESC
        LIMIT 20
        """,
        tuple(titles),
    ).fetchall()
    return [row[0] for row in rows]


def latest_owner_phone_activity(
    home: Path = HOME,
    *,
    env_path: Path = PHONE_ENV,
    now: datetime | None = None,
) -> float | None:
    """Return latest message timestamp from owner phone sessions (excluding friend calls)."""
    try:
        db_path = Path(home) / "state.db"
        if not db_path.is_file():
            return None
        now_dt = now or local_now()
        with closing(_open_ro(db_path)) as db:
            sessions = _owner_phone_sessions(db, env_path)
            if not sessions:
                return None
            cols = _table_columns(db, "messages")
            active_sql = " AND (active IS NULL OR active=1)" if "active" in cols else ""
            placeholders = ",".join("?" for _ in sessions)
            row = db.execute(
                f"""
                SELECT MAX(timestamp) FROM messages
                WHERE session_id IN ({placeholders})
                  AND role IN ('user', 'assistant')
                  AND timestamp <= ?
                  {active_sql}
                """,
                (*sessions, now_dt.timestamp() + 2.0),
            ).fetchone()
            return float(row[0]) if row and row[0] is not None else None
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


def build_feishu_context_for_phone(
    home: Path = HOME,
    *,
    now: datetime | None = None,
    window_hours: int = 24,
    max_turns: int = 10,
    max_chars: int = 1200,
) -> str:
    """Read recent owner Feishu DM turns within 24h for owner phone call continuity."""
    try:
        db_path = Path(home) / "state.db"
        if not db_path.is_file():
            return ""
        now_dt = now or local_now()
        cutoff = now_dt.timestamp() - window_hours * 3600
        with closing(_open_ro(db_path)) as db:
            return format_feishu_snapshot(db, _owner_feishu_sessions(db, home), now_dt,
                                          cutoff, max_turns, max_chars)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return ""


def format_feishu_snapshot(db, sessions, now, cutoff, max_turns=10, max_chars=1200):
    turns = _fetch_turns(db, sessions, cutoff, now.timestamp(), max_turns)
    return _format_digest(FEISHU_TO_PHONE_HEADER, turns, now, max_chars)


def build_phone_context_for_feishu(
    home: Path = HOME,
    *,
    env_path: Path = PHONE_ENV,
    now: datetime | None = None,
    window_hours: int = 24,
    max_turns: int = 10,
    max_chars: int = 1000,
) -> str:
    """Read recent owner A7670 phone turns within 24h for Feishu DM continuity (never friend calls)."""
    try:
        db_path = Path(home) / "state.db"
        if not db_path.is_file():
            return ""
        now_dt = now or local_now()
        cutoff = now_dt.timestamp() - window_hours * 3600
        with closing(_open_ro(db_path)) as db:
            sessions = _owner_phone_sessions(db, env_path)
            if not sessions:
                return ""
            turns = _fetch_turns(db, sessions, cutoff, now_dt.timestamp(), max_turns)
        return _format_digest(PHONE_TO_FEISHU_HEADER, turns, now_dt, max_chars)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return ""
