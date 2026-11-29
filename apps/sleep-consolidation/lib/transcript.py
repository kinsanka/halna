"""Authenticated dialogue and privacy filtering."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import re
import sqlite3

from halna_proactive.context_bridge import _extract_text, owner_phone_titles
from halna_proactive.state import short_text

from files import read_json

SECRETS = re.compile(
    r"(?is)-----BEGIN[^\n]*-----.*?(?:-----END[^\n]*-----|\Z)"
    r"|(?i:-----BEGIN|(?:sk-|gh[pousr]_|ou_|oc_|cli_|xox[baprs]-|AKIA)[\w-]*|\bBearer\b(?:[ \t]+[^\s,，。；]+)?)"
    r"|(?i:(?:[\w.-]*(?:token|secret|password|api[_-]?key|webhook)|密码|口令|密钥|令牌)\s*[:=：]\s*"
    r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,，。；]+))"
    r"|(?i:(?:https?://|mailto:)[^\s<>\"\[\]，。；]+)"
    r"|(?i:[\w.-]+\.[a-z]{2,}(?:/[^\s<>\"\[\]，。；?]*)?\?[^\s<>\"\[\]，。；]+)"
    r"|(?<!\d)(?!\d{4}[-.]\d{1,2}[-.]\d{1,2}(?![\d.-]))"
    r"(?:\+\s*86[ \t().-]*|\+)?\d(?:[ \t().-]*\d){6,15}(?!\d)"
    r"|\+\s*86(?!\d)"
)
# Anchored continuation lines match the injected summaries, not subsequent dialogue.
ECHO = re.compile(
    r"(?m)【近期[^】\n]*近况[^】\n]*】[^\n]*"
    r"(?:\n[ \t]*(?:\[[^\]\n]+\][ \t]*)?(?:伴侣|Halna)[:：][^\n]*)*"
    r"|(?m:^\s*当前生活背景[^\n]*(?:\n[ \t]*(?:时间|日期|地点|活动|状态|环境|位置|正在|手持|进度|周围|上次用餐)[:：][^\n]*)*)"
    r"|(?m:^[ \t]*贴身助手控制已执行[:：][^\n]*)"
    r"|【通话开始】|\[通话开始\]"
)


@dataclass(frozen=True)
class Turn:
    channel: str
    role: str
    timestamp: float
    text: str


def redact(text: str) -> str:
    return SECRETS.sub("[已隐去]", text)


def without_injections(content):
    text = _extract_text(content)
    text = re.split(r"\[\[(?:BACKGROUND_TASK|OWNER_REQUEST|END_CALL)\]\]", text, maxsplit=1)[0]
    return ECHO.sub("", text).strip()


def clean_turn(content, limit=650):
    text = short_text(redact(without_injections(content)), limit)
    if not any(char.isalnum() for char in text.replace("[已隐去]", "").replace("[redacted]", "")):
        return ""
    return text


@contextmanager
def owner_rows(home, phone_env, start, end, *, activity_only=False):
    owner = read_json(home / "assistant/config.json")
    sender = owner.get("sender_id") if owner.get("platform") == "feishu" else None
    titles = sorted(title for title in owner_phone_titles(phone_env)
                    if not title.startswith("a7670-friend-v1-"))
    if activity_only and (not sender or not titles):
        raise ValueError("owner activity authentication unavailable")
    if not sender and not titles:
        raise ValueError("owner authentication missing")
    database = home / "state.db"
    title_args = ",".join("?" for _ in titles) if titles else "NULL"
    role_filter = "m.role='user'" if activity_only else "m.role IN ('user','assistant')"
    order = "DESC" if activity_only else "ASC"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1.5)) as db:
        rows = db.execute(f"""
            SELECT s.source, m.role, m.timestamp, m.content
            FROM messages AS m JOIN sessions AS s ON s.id=m.session_id
            WHERE s.parent_session_id IS NULL
              AND (
                (s.source='feishu' AND COALESCE(s.created_source,s.source)='feishu'
                 AND s.user_id=? AND s.chat_type='dm')
                OR
                (s.source='cli' AND COALESCE(s.created_source,s.source)='cli'
                 AND s.title IN ({title_args}) AND s.title NOT LIKE 'a7670-friend-v1-%'
                 AND s.id NOT LIKE 'a7670-friend-v1-%')
              )
              AND {role_filter} AND m.timestamp>? AND m.timestamp<=?
              AND COALESCE(m.active,1)=1 AND COALESCE(m._compressed_summary,0)=0
              AND COALESCE(m.observed,0)=0
              AND COALESCE(m.tool_call_id,'')='' AND COALESCE(m.tool_name,'')=''
              AND (m.tool_calls IS NULL OR m.tool_calls IN ('[]',''))
            ORDER BY m.timestamp {order}, m.id {order}
        """, (sender, *titles, start, end))
        yield rows


def read_turns(home, phone_env, start, end):
    with owner_rows(home, phone_env, start, end) as rows:
        turns = []
        for source, role, timestamp, content in rows:
            text = clean_turn(content)
            if text:
                turns.append(Turn("飞书" if source == "feishu" else "电话", role, timestamp, text))
        return turns


def owner_active(home, phone_env, start, end):
    with owner_rows(home, phone_env, start, end, activity_only=True) as rows:
        for _, _, _, content in rows:
            if without_injections(content):
                return True
            # Attachments and other structured owner input can be active chatter without text.
            if isinstance(content, str) and content.lstrip().startswith("[{") and not _extract_text(content):
                return True
        return False
