"""Offline tests for real-time phone waiting filler generation and race safety."""
from __future__ import annotations

import importlib.util
import sys
import threading
import time
import types
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
LIB_DIR = REPO_ROOT / "lib"
BIN_DIR = REPO_ROOT / "bin"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from a7670_duplex import Cancellation  # noqa: E402
from a7670_filler import (  # noqa: E402
    PhoneFillerGenerator,
    resolve_deepseek_api_key,
    sanitize_filler,
    should_attempt_filler,
)


def _load_voice_agent_module():
    """Import a7670-voice-agent.py without requiring a live Hermes installation."""
    saved = {name: sys.modules.get(name) for name in (
        "hermes_bootstrap",
        "tools",
        "tools.transcription_streaming",
        "tools.transcription_tools",
        "tools.tts_streaming",
        "tools.tts_tool",
    )}
    try:
        sys.modules["hermes_bootstrap"] = types.ModuleType("hermes_bootstrap")
        tools_pkg = types.ModuleType("tools")
        ts_mod = types.ModuleType("tools.transcription_streaming")
        ts_mod.open_streaming_session = lambda *a, **kw: None
        tt_mod = types.ModuleType("tools.transcription_tools")
        tt_mod._load_stt_config = lambda: {}
        tts_s = types.ModuleType("tools.tts_streaming")
        tts_s.resolve_streaming_provider = lambda *a, **kw: None
        tts_t = types.ModuleType("tools.tts_tool")
        tts_t._load_tts_config = lambda: {}
        sys.modules["tools"] = tools_pkg
        sys.modules["tools.transcription_streaming"] = ts_mod
        sys.modules["tools.transcription_tools"] = tt_mod
        sys.modules["tools.tts_streaming"] = tts_s
        sys.modules["tools.tts_tool"] = tts_t

        spec = importlib.util.spec_from_file_location("a7670_voice_agent_test", BIN_DIR / "a7670-voice-agent.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


class _FakeSSEResponse:
    def __init__(self, chunks: list[str], delay: float = 0.0, status_code: int = 200) -> None:
        self._chunks = chunks
        self._delay = delay
        self.status_code = status_code

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def iter_lines(self):
        for chunk in self._chunks:
            if self._delay:
                time.sleep(self._delay)
            yield f'data: {{"choices":[{{"delta":{{"content":{chunk!r}}}}}]}}'.replace("'", '"')
        yield "data: [DONE]"


class _FakeHTTPClient:
    def __init__(self, response: _FakeSSEResponse) -> None:
        self._response = response
        self.calls: list[dict] = []

    def stream(self, method: str, url: str, json: dict):
        self.calls.append({"method": method, "url": url, "json": json})
        return self._response


class FillerUnitTests(unittest.TestCase):
    def test_should_attempt_filters_goodbyes_and_system_events(self) -> None:
        for skip in (
            "",
            "   ",
            "好，拜拜。",
            "拜拜",
            "晚安啦",
            "嗯",
            "好的",
            "没事",
            "好的好的，收到收到。",
            "好的好的，没问题。",
            "嗯，好啊好啊。",
            "那没事，我就挂了啊。",
            "【电话连接事件】超时",
        ):
            self.assertFalse(should_attempt_filler(skip), f"should skip {skip!r}")
        for keep in ("我想听你唱歌了。", "帮我想想晚上吃什么好。", "我今天摔了一跤，膝盖好疼。", "吃了，得一盆吧？"):
            self.assertTrue(should_attempt_filler(keep), f"should attempt {keep!r}")

    def test_sanitize_filler_normalizes_and_guards(self) -> None:
        self.assertEqual(sanitize_filler("[thoughtful] 嗯……我想想"), "[thoughtful] 嗯……我想想……")
        self.assertEqual(sanitize_filler("嗯，我想想[softly]"), "[softly] 嗯，我想想……")
        self.assertEqual(sanitize_filler("［softly］ 哎呀……"), "[softly] 哎呀……")
        # Dramatic tags are clamped to [softly] so there is no emotional whiplash into the main reply.
        self.assertEqual(sanitize_filler("[gasp] 哇！"), "[softly] 哇……")
        self.assertEqual(sanitize_filler("[playfully] 诶？"), "[softly] 诶……")
        # Closed opinions / clash phrases are rejected.
        for bad in (
            "NONE",
            "none.",
            "好的 [[END_CALL]]",
            "（轻笑）嗯……",
            "[warmly] 哎呀那就好",
            "[curious] 哎呀真的假的",
            "[playfully] 哇，这么多啊？",
            "[softly] 嗯……别急嘛",
            "[warmly] 嘿，等我一下",
            "[warmly] 晚上我觉得我们可以吃火锅或者烤肉呀",
        ):
            self.assertEqual(sanitize_filler(bad), "", f"should reject {bad!r}")

    def test_resolve_key_from_dotenv(self) -> None:
        tmp = Path(self._testMethodName + ".env")
        try:
            tmp.write_text("# comment\nDEEPSEEK_API_KEY='sk-test-123'\n", encoding="utf-8")
            old = os.environ.pop("DEEPSEEK_API_KEY", None)
            try:
                self.assertEqual(resolve_deepseek_api_key(tmp), "sk-test-123")
            finally:
                if old is not None:
                    os.environ["DEEPSEEK_API_KEY"] = old
        finally:
            tmp.unlink(missing_ok=True)

    def test_generator_streams_and_isolates_friend_mode(self) -> None:
        fake = _FakeHTTPClient(_FakeSSEResponse(["[thoughtful] ", "嗯……", "我想想……"]))
        gen = PhoneFillerGenerator(api_key="sk-test", friend_mode=True, http_client=fake)
        out = gen.generate("帮我查一下明天天气怎么样", last_assistant="你刚才说什么呀？")
        self.assertEqual(out, "[thoughtful] 嗯……我想想……")
        system_msg = fake.calls[0]["json"]["messages"][0]["content"]
        self.assertNotIn("哈尔娜", system_msg)
        self.assertNotIn("伴侣", system_msg)
        self.assertIn("你刚才说什么呀？", fake.calls[0]["json"]["messages"][1]["content"])
        gen.remember(out)
        self.assertIn("嗯……我想想……", gen._build_messages("再来一个问题")[1]["content"])

    def test_generator_aborts_mid_stream(self) -> None:
        fake = _FakeHTTPClient(_FakeSSEResponse(["[softly] ", "嗯……", "我想想"], delay=0.05))
        gen = PhoneFillerGenerator(api_key="sk-test", http_client=fake)
        flag = threading.Event()
        threading.Timer(0.03, flag.set).start()
        self.assertEqual(gen.generate("帮我想想办法", abort=flag.is_set), "")

    def test_chunker_keeps_punct_clusters_and_strips_stage_parens(self) -> None:
        mod = _load_voice_agent_module()
        chunker = mod.PhoneTextChunker()
        emitted = chunker.feed("一盆？！亲爱的，你这是煮面还是给一支队伍开饭呀。") + chunker.flush()
        self.assertEqual(emitted[0], "一盆？！")
        self.assertTrue(emitted[1].startswith("亲爱的"))
        spoken = list(mod.phone_spoken_sentences(["（笑着）收到就好。", "（轻叹）真是拿你没办法。"]))
        self.assertEqual(spoken, ["收到就好。", "真是拿你没办法。"])


class SpeakHermesFillerRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_voice_agent_module()

    def _run_turn(self, *, main_delay: float, filler_delay: float, min_delay: float, cancel_after: float | None = None):
        played: list[str] = []

        class _FakeAudio:
            def play_sentences(self, items, cancellation=None):
                for item in items:
                    if cancellation is not None and cancellation.is_set():
                        return
                    played.append(item)

        class _FakeFiller:
            def __init__(self) -> None:
                self.min_delay = min_delay
                self.remembered: list[str] = []

            def should_attempt(self, utterance: str) -> bool:
                return should_attempt_filler(utterance)

            def generate(self, utterance: str, abort=None, *, last_assistant: str = "") -> str:
                deadline = time.monotonic() + filler_delay
                while time.monotonic() < deadline:
                    if abort and abort():
                        return ""
                    time.sleep(0.01)
                return "" if (abort and abort()) else "[thoughtful] 嗯……我想想"

            def remember(self, text: str) -> None:
                self.remembered.append(text)

        def _fake_hermes_stream(*_args, **_kwargs):
            deadline = time.monotonic() + main_delay
            while time.monotonic() < deadline:
                if token.is_set():
                    return
                time.sleep(0.01)
            if not token.is_set():
                yield "晚上吃番茄鸡蛋面吧，加个溏心蛋。"

        token = Cancellation()
        if cancel_after is not None:
            threading.Timer(cancel_after, lambda: token.cancel("caller speech")).start()

        filler = _FakeFiller()
        orig_stream = self.mod.hermes_stream
        self.mod.hermes_stream = _fake_hermes_stream
        try:
            self.mod.speak_hermes(
                _FakeAudio(),
                "帮我想想晚上吃什么",
                "a7670-phone-native",
                "gpt-6-luna",
                True,
                "none",
                token,
                filler_generator=filler,
                filler_utterance="帮我想想晚上吃什么",
            )
        finally:
            self.mod.hermes_stream = orig_stream
        return played, filler.remembered

    def test_slow_main_plays_filler_before_main(self) -> None:
        played, remembered = self._run_turn(main_delay=0.30, filler_delay=0.05, min_delay=0.10)
        self.assertEqual(played, ["[thoughtful] 嗯……我想想", "晚上吃番茄鸡蛋面吧，加个溏心蛋。"])
        self.assertEqual(remembered, ["[thoughtful] 嗯……我想想"])

    def test_fast_main_suppresses_filler_atomically(self) -> None:
        played, remembered = self._run_turn(main_delay=0.04, filler_delay=0.02, min_delay=0.15)
        self.assertEqual(played, ["晚上吃番茄鸡蛋面吧，加个溏心蛋。"])
        self.assertEqual(remembered, [])

    def test_barge_in_cancels_both_filler_and_main(self) -> None:
        played, remembered = self._run_turn(main_delay=0.35, filler_delay=0.20, min_delay=0.10, cancel_after=0.05)
        self.assertEqual(played, [])
        self.assertEqual(remembered, [])


import os  # noqa: E402

if __name__ == "__main__":
    unittest.main()
