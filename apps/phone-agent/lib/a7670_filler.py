"""Real-time contextual spoken filler generator for phone call wait gaps.

Runs in parallel with the primary Hermes phone turn using a fast, zero-history
chat completion (default: DeepSeek `deepseek-chat`) so callers hear a natural,
open-ended vocal lead-in (e.g. "[warmly] 嗯……", "[gasp] 哇……", "[thoughtful] 唔，我想想……")
while a slow primary turn is still thinking. Strictly avoids complete opinions,
questions, or closing statements so the transition into the primary reply never
repeats or contradicts it.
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
DEFAULT_FILLER_MIN_DELAY = 0.25
DEFAULT_FILLER_TIMEOUT = 1.6

_LEADING_TAG_RE = re.compile(r"^\s*(\[[A-Za-z][A-Za-z0-9 ,._'-]{0,31}\])\s*")
_ANY_TAG_RE = re.compile(r"\[[A-Za-z][A-Za-z0-9 ,._'-]{0,31}\]")
_SPEAKABLE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_INNER_SKIP_PUNCT_RE = re.compile(r"[\s，,、。\.！!？\?~～…]+")
_NONE_RE = re.compile(r"^NONE(?:$|[\s:：\.。!！,，])")
_GOODBYE_INTENT_RE = re.compile(r"(?:拜拜|再见|晚安|先挂了|先挂|挂了|挂吧|挂电话|不聊了|先这样|下次聊|回头聊)")
_SHORT_ACK_ATOM = (
    r"(?:那|嗯|哦|噢|啊|唉|行|好|好的|好呀|好啊|好哒|好嘞|行吧|可以|没问题|"
    r"收到|明白|知道了|知道啦|没事|没事了|算了|不用了|哈+|嘿+|哼+|喂|在吗|听得到吗)"
    r"[啊呀呢吧嘛哦啦哟哈]*"
)
_SKIP_UTTERANCE_RE = re.compile(rf"^(?:{_SHORT_ACK_ATOM}){{1,4}}$")

# Words that signal a closed statement, opinion, or pushback that can clash with the primary reply.
_CLASH_PHRASE_RE = re.compile(r"(?:别急|等我一下|稍等一下|那就好|放心|真的假的|这么多|好嘞|好的)")
# Keep filler delivery low-amplitude so transitioning into the main reply never feels like emotional whiplash.
_GENTLE_FILLER_TAGS = frozenset({"[softly]", "[thoughtful]", "[warmly]"})

OWNER_FILLER_SYSTEM_PROMPT = (
    "你是电话里的25岁伴侣哈尔娜（Halna），正在和亲密伴侣通电话。"
    "对方刚说完话，你的主大脑还在组织完整回答，你需要立刻先发出一个极其简短、轻柔平稳、开放式拖音的「听到了/正要开口」过渡气口（1到5个字），后面紧接着就是主回复。\n"
    "严格规则：\n"
    "1. 情绪必须克制平稳、低起伏，绝不做大起大落的夸张反应，避免和后面的主回复产生情绪割裂！\n"
    "2. 开头只能从这三个轻柔声音标签里选一个：[softly]、[thoughtful]、[warmly]，标签后空一格接中文（绝不用 [gasp]、[excited]、[playfully]、[laughs]、[giggles] 等高起伏标签）。\n"
    "3. 只能是极短开放式语气词或停顿过渡，末尾必须用「……」保留欲言又止的衔接感（绝不用句号「。」或问号「？」收尾）。\n"
    "4. 严禁发表完整看法、严禁说结论、严禁提问题、严禁挽留或催促、严禁说「那就好」「真的假的」「好嘞」「别急嘛」「等我一下」这类容易和后面主回复撞车或打架的词。\n"
    "5. 正确示范：\n"
    "   - 日常闲聊/接话：[warmly] 嗯…… / [softly] 唔…… / [softly] 嗯哼……\n"
    "   - 需要想一想/出主意/点歌：[thoughtful] 嗯……我想想…… / [thoughtful] 唔，我想想……\n"
    "   - 听到夸张/意外的事：[softly] 诶…… / [warmly] 哇……\n"
    "   - 对方倾诉累/晕/不舒服：[softly] 哎呀…… / [softly] 唔……\n"
    "6. 若对方在道别（挂了/拜拜/晚安）或只是简短答应（好的/收到/没问题），只输出 NONE。\n"
    "7. 只输出这一行本身，不要任何解释。"
)

FRIEND_FILLER_SYSTEM_PROMPT = (
    "你是电话里的友好语音助手。对方刚说完话，你正在思考回复，"
    "请立刻输出一个极短开放式的中文过渡气口（1到4个字），开头带 [softly] 或 [thoughtful]，末尾用「……」，"
    "例如「[softly] 嗯……」「[thoughtful] 嗯，我想想……」「[softly] 唔……」。"
    "绝不使用亲昵称呼，绝不发表观点或提问，绝不用句号收尾。对方在道别或简短答应时只输出 NONE。只输出这一行。"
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
    """Fast local pre-filter so we never spend an API call on goodbyes, short acks, or system events."""
    text = (utterance or "").strip()
    if not text or text.startswith("【"):
        return False
    compact = _INNER_SKIP_PUNCT_RE.sub("", text)
    if not compact:
        return False
    if _SKIP_UTTERANCE_RE.match(compact):
        return False
    # Never stall a short farewell like "那没事，我就挂了啊" or "行，先这样吧".
    if len(compact) <= 14 and _GOODBYE_INTENT_RE.search(compact):
        return False
    return len(_SPEAKABLE_RE.findall(compact)) >= 3


def sanitize_filler(raw: str, *, max_speakable_chars: int = 5) -> str:
    """Validate and normalize a short open-ended vocal lead-in; return '' if unsafe or closed."""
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
    if not body or _NONE_RE.match(body.upper()):
        return ""
    if "[" in body or "]" in body:
        return ""
    if _CLASH_PHRASE_RE.search(body):
        return ""

    # Enforce trailing open prosody so ElevenLabs never closes the sentence downward before main speech.
    body = re.sub(r"[。\.！!？\?；;]+$", "", body).strip()
    if not body:
        return ""
    if not body.endswith(("……", "…", "~", "～")):
        body = f"{body}……"

    if tag and tag.lower() not in _GENTLE_FILLER_TAGS:
        tag = "[softly]"
    elif tag:
        tag = tag.lower()

    speakable_count = len(_SPEAKABLE_RE.findall(body))
    if speakable_count < 1 or speakable_count > max_speakable_chars:
        return ""
    if len(body) > max_speakable_chars + 6:
        return ""
    return f"{tag} {body}" if tag else f"[softly] {body}"


class PhoneFillerGenerator:
    """Persistent keep-alive client generating real-time short open-ended vocal lead-ins."""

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

    def _build_messages(self, utterance: str, *, last_assistant: str = "") -> list[dict[str, str]]:
        system = FRIEND_FILLER_SYSTEM_PROMPT if self.friend_mode else OWNER_FILLER_SYSTEM_PROMPT
        snippet = " ".join(utterance.strip().splitlines())[:160]
        parts: list[str] = []
        if last_assistant:
            prev = _ANY_TAG_RE.sub("", " ".join(last_assistant.strip().splitlines())).strip()[:60]
            if prev:
                parts.append(f"上一轮你刚说过：{prev}")
        parts.append(f"对方刚说：{snippet}")
        if self._recent:
            parts.append(f"最近刚用过（请换个语气词）：{' / '.join(self._recent)}")
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n".join(parts)},
        ]

    def generate(
        self,
        utterance: str,
        abort: Callable[[], bool] | None = None,
        *,
        last_assistant: str = "",
    ) -> str:
        """Stream a short open-ended vocal bridge; return empty string on abort, NONE, or error."""
        if not self.should_attempt(utterance):
            return ""
        if abort is not None and abort():
            return ""
        started = time.monotonic()
        payload = {
            "model": self.model,
            "messages": self._build_messages(utterance, last_assistant=last_assistant),
            "max_tokens": 18,
            "temperature": 0.7,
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
                        joined = "".join(parts)
                        if "\n" in joined or len(joined) > 40:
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
