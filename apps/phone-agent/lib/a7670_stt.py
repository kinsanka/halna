"""Phone-only native Scribe adapter: one endpoint and short real context."""
from __future__ import annotations

from array import array
import json
import math
import threading
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from tools.transcription_streaming import ElevenLabsRealtimeSession, open_streaming_session
from tools.transcription_tools import _resolve_provider_key
from tools.transcription_common import ELEVENLABS_STT_BASE_URL


def load_phone_stt_config():
    from tools.transcription_tools import _load_stt_config
    config = dict(_load_stt_config())
    config.update(enabled=True, provider='elevenlabs', language='zh', streaming=True)
    path = Path.home()/'.local/state/a7670-call-mode/doubao-stt.json'
    if path.exists():
        private = json.loads(path.read_text(encoding='utf-8'))
        if private.get('enabled'):
            if not private.get('api_key'):
                raise ValueError('Doubao phone credentials are missing')
            config.update(provider='doubao', doubao=private)
    return config


class PhoneScribeSession(ElevenLabsRealtimeSession):
    def __init__(self, api_key, base_url, on_partial, context, completed, log):
        super().__init__(api_key, base_url, "zh", on_partial)
        parts = urlsplit(self.url)
        query = dict(parse_qsl(parts.query))
        query["commit_strategy"] = "manual"
        self.url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
        self.context = context[:49]
        self.completed = completed
        self.log = log
        self.context_sent = False
        self.end_sent = False
        self.end_lock = threading.Lock()
        self.count = self.squares = self.clipped = self.peak = 0
        self.metrics_logged = False

    def _chunk(self, pcm, commit):
        chunk = json.loads(super()._chunk(pcm, commit))
        if pcm and not commit and not self.context_sent:
            if self.context:
                chunk["previous_text"] = self.context
            self.context_sent = True
        return json.dumps(chunk)

    def push_audio(self, pcm):
        if pcm:
            samples = array("h")
            samples.frombytes(pcm[:len(pcm)//2*2])
            self.count += len(samples)
            self.squares += sum(value * value for value in samples)
            self.clipped += sum(abs(value) >= 32760 for value in samples)
            self.peak = max(self.peak, max((abs(value) for value in samples), default=0))
        super().push_audio(pcm)

    def end_audio(self):
        with self.end_lock:
            if self.end_sent:
                return
            self.end_sent = True
            super().end_audio()

    def finalize(self, timeout=20):
        result = super().finalize(timeout)
        if not self.metrics_logged:
            self.metrics_logged = True
            rms = math.sqrt(self.squares / max(1, self.count))
            clipped = self.clipped / max(1, self.count)
            self.log(f"stt input seconds={self.count/16000:.2f} rms={rms:.0f} peak={self.peak} clipped={clipped:.3%} language=zh commit=manual")
        if result.get("success") and result.get("transcript"):
            self.completed(str(result["transcript"]))
        return result


class PhoneSTT:
    def __init__(self, log):
        self.log = log
        self.context = "中文电话对话，哈尔娜、Hermes、Obsidian、语音识别。"
        self.lock = threading.Lock()
        self.sequence = self.last_completed = 0

    def __call__(self, on_partial, config):
        if config.get('provider') == 'doubao':
            from a7670_doubao import DoubaoSession
            with self.lock:
                self.sequence += 1
                sequence, context = self.sequence, self.context
            def completed(text):
                with self.lock:
                    if sequence >= self.last_completed:
                        self.last_completed = sequence
                        self.context = '中文电话对话。' + text[-40:]
            return DoubaoSession(config['doubao'], on_partial, context, completed, self.log).start()
        if config.get("provider") != "elevenlabs":
            return open_streaming_session(on_partial, config)
        key = _resolve_provider_key("ELEVENLABS_API_KEY", "elevenlabs")
        if not key:
            return None
        section = config.get("elevenlabs") or {}
        with self.lock:
            self.sequence += 1
            sequence = self.sequence
            context = self.context
        def completed(text):
            with self.lock:
                if sequence >= self.last_completed:
                    self.last_completed = sequence
                    self.context = "中文电话对话。" + text[-40:]
        return PhoneScribeSession(key, section.get("base_url") or ELEVENLABS_STT_BASE_URL,
                                  on_partial, context, completed, self.log).start()
