"""Real-time contextual spoken filler generator for phone call wait gaps.

Runs in parallel with the primary Hermes phone turn using a fast, zero-history
chat completion (default: DeepSeek `deepseek-chat`) so callers hear a natural
short vocal reaction (e.g. "[thoughtful] 嗯……我想想") while a slow primary turn
is still thinking. Never writes into Hermes session history and aborts cleanly
if the primary reply becomes ready first or the caller barges in.
"""
from __future__ import annotations

import collections
import json
import os
import re
import time
from pathlib import Path
from typing import Callable


DEFAULT_FILLER_MODEL = "deepseek-chat"
DEFAULT_FILLER_BASE_URL = "https://api.deepseek.com"
DEFAULT_FILLER_MIN_DELAY = 0.45
DEFAULT_FILLER_TIMEOUT = 1.6

_LEADING_TAG_RE = re.compile(r"^\s*(\[[A-Za-z][A-Za-z0-9 ,._'-]{0,31}\])\s*")
_ANY_TAG_RE = re.compile(r"\[[A-Za-z][A-Za-z0-9 ,._'-]{0,31}\]")
_SPEAKABLE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_INNER_SKIP_PUNCT_RE = re.compile(r"[\s，,、。\.！!？\?~～…]+")
_NONE_RE = re.compile(r"^NONE(?:$|[\s:：\.。!！,，])")
_SKIP_UTTERANCE_RE = re.compile(
    r"^(?:那)?(?:好|嗯|行)?(?:"
    r"好|好的|好呀|好哒|好嘞|行|行吧|嗯|嗯嗯|哦|噢|啊|哈+|嘿+|"
    r"拜拜|再见|先挂了|挂了|挂吧|晚安|安安|"
    r"没事|没事了|算了|不用了|知道了|明白|收到|喂|在吗|听得到吗"
    r")[啊呀呢吧嘛哦啦哟哈]*$"
)

OWNER_FILLER_SYSTEM_PROMPT = (
    "你是电话里的25岁伴侣哈尔娜（Halna），正在和亲密伴侣通电话。"
    "对方刚说完话，你的主大脑还在思考回复，请立刻脱口而出一个极短、极其自然的中文过渡反应（2到7个字），垫住空档。\n"
    "规则：\n"
    "1. 开头带一个贴合语境的简短英文声音标签，例如 [softly]、[thoughtful]、[warmly]、[playfully]、[curious]、[chuckles softly]，标签后空一格接中文。\n"
    "2. 绝不回答正题、绝不下结论、绝不复述长句、绝不输出 Markdown 或中文括号旁白。\n"
    "3. 贴合语境自然变化：对方提问/求助/让你想事情时可用「嗯……我想想」「唔，等我想一下」「好的，等我看看」「让我想想看」；"
    "对方起哄/逗你/点歌时可用「哎呀，我想想」「唔……好呀」；"
    "对方倾诉不舒服/难过/委屈/吐槽时只用轻柔共情如「哎呀……」「嗯……」，绝不说「好呀」「好的」。\n"
    "4. 如果对方在道别（拜拜/晚安/挂了）或只是极短敷衍，只输出 NONE。\n"
    "5. 只输出这一行本身，不要任何解释。"
)

FRIEND_FILLER_SYSTEM_PROMPT = (
    "你是电话里的友好语音助手。对方刚说完话，你正在思考回复，"
    "请立刻输出一句极短自然的中文过渡口语（2到7个字），开头带 [softly] 或 [thoughtful]，"
    "例如「[thoughtful] 嗯，我想想」「[softly] 好的，稍等一下」。"
    "绝不使用亲昵称呼，绝不回答正题，不输出 Markdown 或括号旁白。"
    "对方在道别或极短敷衍时只输出 NONE。只输出这一行。"
)


def resolve_deepseek_api_key(env_path: Path | None = None) -> str:
    """Resolve DEEPSEEK_API_KEY from environment or ~/.hermes/.env without logging it."""
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if key:
        return key
    target = env_path if env_path is not None else (Path.home() / ".hermes/.env")
    try:
        for line in target.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            name, value = stripped.split("=", 1)
            if name.strip() == "DEEPSEEK_API_KEY":
                return value.strip().strip("\"'")
    except OSError:
        pass
    return ""


def should_attempt_filler(utterance: str) -> bool:
    """Fast local pre-filter so we never spend an API call on goodbyes or system events."""
    text = (utterance or "").strip()
    if not text or text.startswith("【"):
        return False
    compact = _INNER_SKIP_PUNCT_RE.sub("", text)
    if not compact or _SKIP_UTTERANCE_RE.match(compact):
        return False
    # At least 3 speakable characters so single-syllable noise/backchannels never trigger fillers.
    return len(_SPEAKABLE_RE.findall(compact)) >= 3


def sanitize_filler(raw: str, *, max_speakable_chars: int = 10) -> str:
    """Validate and normalize a short spoken filler; return empty string if unsafe or too long."""
    if not raw:
        return ""
    line = ""
    for candidate in raw.splitlines():
        candidate = candidate.strip()
        if candidate:
            line = candidate
            break
    if not line:
        return ""
    line = line.strip(" \t\r\n\"'“”‘’「」『』*`#")
    line = line.replace("［", "[").replace("］", "]")
    if not line:
        return ""
    if _NONE_RE.match(line.upper()):
        return ""
    if "[[" in line or "]]" in line or "（" in line or "）" in line or "(" in line or ")" in line:
        return ""

    # Normalize at most one leading ElevenLabs audio tag; move trailing tags to the front.
    tag = ""
    lead = _LEADING_TAG_RE.match(line)
    if lead:
        tag = lead.group(1)
        body = line[lead.end() :].strip()
    else:
        found = _ANY_TAG_RE.search(line)
        if found:
            tag = found.group(0)
        body = line
    body = _ANY_TAG_RE.sub("", body).strip()
    body = body.strip(" \t\"'“”‘’「」『』*`#")
    if not body or body.upper() == "NONE":
        return ""
    # Drop stray unmatched brackets so TTS never reads raw symbols.
    if "[" in body or "]" in body:
        return ""

    speakable_count = len(_SPEAKABLE_RE.findall(body))
    if speakable_count < 1 or speakable_count > max_speakable_chars:
        return ""
    if len(body) > max_speakable_chars + 6:
        return ""
    return f"{tag} {body}" if tag else body


class PhoneFillerGenerator:
    """Persistent keep-alive client generating real-time short contextual fillers."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        friend_mode: bool = False,
        min_delay: float = DEFAULT_FILLER_MIN_DELAY,
        timeout: float = DEFAULT_FILLER_TIMEOUT,
        log: Callable[[str], None] = lambda _msg: None,
        http_client=None,
    ) -> None:
        self.api_key = resolve_deepseek_api_key() if api_key is None else api_key.strip()
        self.base_url = (base_url or os.environ.get("HALNA_PHONE_FILLER_BASE_URL") or DEFAULT_FILLER_BASE_URL).rstrip("/")
        self.model = (model or os.environ.get("HALNA_PHONE_FILLER_MODEL") or DEFAULT_FILLER_MODEL).strip()
        self.friend_mode = friend_mode
        self.min_delay = max(0.0, float(min_delay))
        self.timeout = max(0.4, float(timeout))
        self.log = log
        self._recent: collections.deque[str] = collections.deque(maxlen=3)
        self._client = http_client
        self._owns_client = http_client is None

    @property
    def enabled(self) -> bool:
        return bool(self.api_key and self.model)

    def should_attempt(self, utterance: str) -> bool:
        return self.enabled and should_attempt_filler(utterance)

    def remember(self, filler_text: str) -> None:
        cleaned = _ANY_TAG_RE.sub("", filler_text).strip()
        if cleaned:
            self._recent.append(cleaned)

    def _get_client(self):
        if self._client is None:
            import httpx

            self._client = httpx.Client(
                timeout=httpx.Timeout(self.timeout, connect=min(0.8, self.timeout)),
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
            )
        return self._client

    def _build_messages(self, utterance: str) -> list[dict[str, str]]:
        system = FRIEND_FILLER_SYSTEM_PROMPT if self.friend_mode else OWNER_FILLER_SYSTEM_PROMPT
        snippet = " ".join(utterance.strip().splitlines())[:160]
        user_content = f"对方刚说：{snippet}"
        if self._recent:
            user_content += f"\n最近刚用过（请换个说法）：{' / '.join(self._recent)}"
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ]

    def generate(self, utterance: str, abort: Callable[[], bool] | None = None) -> str:
        """Stream a short contextual filler; return empty string on abort, NONE, or error."""
        if not self.should_attempt(utterance):
            return ""
        if abort is not None and abort():
            return ""
        started = time.monotonic()
        payload = {
            "model": self.model,
            "messages": self._build_messages(utterance),
            "max_tokens": 24,
            "temperature": 0.75,
            "stream": True,
        }
        parts: list[str] = []
        try:
            client = self._get_client()
            with client.stream("POST", f"{self.base_url}/chat/completions", json=payload) as response:
                if response.status_code != 200:
                    self.log(f"filler http error: status={response.status_code}")
                    return ""
                for raw_line in response.iter_lines():
                    if abort is not None and abort():
                        return ""
                    if time.monotonic() - started > self.timeout:
                        return ""
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        event = json.loads(data)
                    except ValueError:
                        continue
                    choices = event.get("choices") or ()
                    if not choices:
                        continue
                    delta = (choices[0].get("delta") or {}).get("content")
                    if delta:
                        parts.append(str(delta))
                        # Hard-stop streaming once we clearly have a newline or overly long reply.
                        joined = "".join(parts)
                        if "\n" in joined or len(joined) > 48:
                            break
        except Exception as exc:
            if abort is None or not abort():
                self.log(f"filler unavailable: {type(exc).__name__}")
            return ""
        if abort is not None and abort():
            return ""
        cleaned = sanitize_filler("".join(parts))
        elapsed = time.monotonic() - started
        if cleaned:
            self.log(f"filler generated in {elapsed:.3f}s ({self.model}): {cleaned}")
        else:
            self.log(f"filler suppressed in {elapsed:.3f}s ({self.model})")
        return cleaned

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
