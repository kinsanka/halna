"""Offline tests for phone RVC song catalog, streaming PLAY_SONG markers, and quoted-lyric chunking."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
LIB_DIR = REPO_ROOT / "lib"
BIN_DIR = REPO_ROOT / "bin"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from a7670_duplex import Cancellation  # noqa: E402
from a7670_songs import (  # noqa: E402
    format_song_catalog_rules,
    iter_song_pcm,
    load_song_catalog,
    resolve_song_request,
)


def _load_voice_agent_module():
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

        spec = importlib.util.spec_from_file_location("a7670_voice_agent_songs_test", BIN_DIR / "a7670-voice-agent.py")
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


class SongLibraryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.songs_dir = Path(tmp.name)
        (self.songs_dir / "pipaxing_clip.pcm").write_bytes(b"\x01\x00" * 4000)
        (self.songs_dir / "pipaxing_full.pcm").write_bytes(b"\x02\x00" * 8000)
        (self.songs_dir / "catalog.json").write_text(
            json.dumps(
                {
                    "songs": [
                        {
                            "id": "pipaxing",
                            "title": "琵琶行",
                            "aliases": ["琵琶曲", "戏腔"],
                            "mood": "古风戏腔清唱副歌",
                            "clip": "pipaxing_clip.pcm",
                            "full": "pipaxing_full.pcm",
                            "sample_rate": 24000,
                            "clip_seconds": 32.0,
                        },
                        {
                            "id": "evil",
                            "title": "Traversal",
                            "clip": "../../etc/passwd",
                        },
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def test_catalog_loads_safely_and_formats_rules(self) -> None:
        entries = load_song_catalog(self.songs_dir)
        self.assertEqual([e.song_id for e in entries], ["pipaxing"])
        rules = format_song_catalog_rules(self.songs_dir)
        self.assertIn("pipaxing", rules)
        self.assertIn("《琵琶行》", rules)
        self.assertIn("[[PLAY_SONG:", rules)

    def test_resolve_by_id_title_alias_and_full_modifier(self) -> None:
        entry, full = resolve_song_request("pipaxing", self.songs_dir)
        self.assertIsNotNone(entry)
        self.assertFalse(full)
        entry2, full2 = resolve_song_request("戏腔:full", self.songs_dir)
        self.assertEqual(entry2.song_id, "pipaxing")
        self.assertTrue(full2)
        entry3, _ = resolve_song_request("不存在的歌", self.songs_dir)
        self.assertIsNone(entry3)

    def test_iter_song_pcm_honors_cancellation(self) -> None:
        entry, _ = resolve_song_request("pipaxing", self.songs_dir)
        assert entry is not None
        token = Cancellation()
        rate, stream = iter_song_pcm(entry, chunk_bytes=2000, cancellation=token)
        self.assertEqual(rate, 24000)
        chunks = []
        for c in stream:
            chunks.append(c)
            token.cancel("caller speech")
        self.assertEqual(len(chunks), 1)


class QuotedLyricAndPlaySongMarkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_voice_agent_module()

    def test_chunker_keeps_quoted_song_verse_intact_and_separates_followup(self) -> None:
        chunker = self.mod.PhoneTextChunker()
        text = '[轻柔哼唱] "睡吧，睡吧，我亲爱的宝贝，妈妈的双手轻轻摇着你。" [chuckles softly] 睡意来了没？'
        emitted = chunker.feed(text) + chunker.flush()
        self.assertEqual(emitted[0], '[轻柔哼唱] "睡吧，睡吧，我亲爱的宝贝，妈妈的双手轻轻摇着你。"')
        self.assertEqual(emitted[1], "[chuckles softly] 睡意来了没？")

    def test_speak_hermes_parses_streamed_play_song_marker_without_voicing_it(self) -> None:
        played: list[str] = []

        class _FakeAudio:
            def play_sentences(self, items, cancellation=None):
                for item in items:
                    played.append(item)

        raw_reply = "[playfully] 好呀，那我给你清唱一段《琵琶行》！\n[[PLAY_SONG: pipaxing]]"

        def _fake_stream(*_a, **_kw):
            # Stream 2 characters at a time to stress prefix-holding on [[PLAY_SONG: pipaxing]].
            for i in range(0, len(raw_reply), 2):
                yield raw_reply[i : i + 2]

        orig = self.mod.hermes_stream
        self.mod.hermes_stream = _fake_stream
        try:
            result = self.mod.speak_hermes(
                _FakeAudio(),
                "给我唱一段琵琶行",
                "a7670-phone-native",
                "gpt-6-luna",
                True,
                "none",
                Cancellation(),
            )
        finally:
            self.mod.hermes_stream = orig
        self.assertEqual(played, ["[playfully] 好呀，那我给你清唱一段《琵琶行》！"])
        self.assertEqual(result, "[[PLAY_SONG]]\npipaxing")

    def test_duplex_post_song_banter_and_idle_auto_sing(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        import a7670_duplex as duplex

        calls: list[tuple[str, str]] = []
        songs_played: list[str] = []

        class _FakeCapture:
            def __init__(self) -> None:
                self.activity = MagicMock()
                self.step = 0

            def start(self):
                return self

            def watch_call(self, _modem):
                pass

            def bind(self, _token):
                pass

            def unbind(self, _token):
                pass

            def bind_idle(self, _token):
                return True

            def close(self):
                pass

            def next_transcript(self, _modem, _timeout, *, idle_ready=None):
                self.step += 1
                if self.step == 1:
                    # Simulate 6s of comfortable silence triggering spontaneous singing!
                    assert idle_ready is not None
                    assert idle_ready(100.0, 106.0) is True
                    return duplex.NONVOICE_READY
                if self.step == 2:
                    # Immediately after singing, idle_ready must NOT re-trigger back-to-back!
                    if idle_ready is not None:
                        assert idle_ready(200.0, 206.0) is False
                    return None
                return None

        def _fake_speak(audio, prompt, *_a, **_kw):
            context = _a[5] if len(_a) > 5 else ""
            calls.append((prompt, context))
            if prompt == "【安静片刻·自发清唱】":
                return "[[PLAY_SONG]]\nbeishang"
            return None

        def _fake_play_song(_audio, query, cancellation=None):
            songs_played.append(query)
            return "我的悲伤是水做的"

        fake_args = SimpleNamespace(
            phone_session="a7670-phone-native",
            hermes_model="gpt-6-luna",
            hermes_reasoning="none",
            turns=-1,
            listen_timeout=30,
            idle_sing=True,
            idle_sing_seconds=5.5,
            idle_sing_cooldown=60.0,
        )
        fake_audio = MagicMock()
        fake_modem = MagicMock()

        with (
            patch.object(self.mod, "NATIVE_WORKER_ENABLED", False),
            patch.object(self.mod, "make_call_input", return_value=_FakeCapture()),
            patch.object(self.mod, "has_phone_songs", return_value=True),
            patch.object(self.mod, "speak_hermes", side_effect=_fake_speak),
            patch.object(self.mod, "play_requested_song", side_effect=_fake_play_song),
            patch.object(self.mod, "PHONE_WORKSPACE", Path(tempfile.mkdtemp())),
        ):
            self.mod.run_duplex_turns(fake_audio, fake_modem, fake_args, "哈喽", True, call_id="test-idle-sing")

        self.assertEqual(songs_played, ["beishang"])
        self.assertEqual([c[0] for c in calls], ["【安静片刻·自发清唱】", "【刚唱完清唱：《我的悲伤是水做的》】"])
        self.assertIn("beishang", calls[0][1])
        self.assertIn("renshimao", calls[0][1])
        self.assertIn("[giggles]", calls[1][1])


if __name__ == "__main__":
    unittest.main()
