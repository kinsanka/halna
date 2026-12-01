"""Owner phone RVC a cappella song library and barge-in-safe PCM streaming."""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


DEFAULT_SONGS_DIR = Path.home() / ".hermes/assistant/songs"
PLAY_SONG_RE = re.compile(r"\[\[PLAY_SONG(?:\s*[:：]\s*([A-Za-z0-9_-]+))?\]\]")


@dataclass(frozen=True)
class SongEntry:
    song_id: str
    title: str
    mood: str
    clip_path: Path
    full_path: Path | None
    sample_rate: int
    aliases: tuple[str, ...] = ()
    clip_seconds: float = 0.0


def load_song_catalog(songs_dir: Path | None = None) -> list[SongEntry]:
    """Load available RVC a cappella songs from catalog.json (fail-silent if absent)."""
    root = Path(songs_dir) if songs_dir is not None else DEFAULT_SONGS_DIR
    catalog_file = root / "catalog.json"
    if not catalog_file.is_file():
        return []
    try:
        raw = json.loads(catalog_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries: list[SongEntry] = []
    for item in raw.get("songs") or ():
        if not isinstance(item, dict):
            continue
        song_id = str(item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        clip_rel = str(item.get("clip") or "").strip()
        if not song_id or not title or not clip_rel:
            continue
        clip_path = (root / clip_rel).resolve()
        try:
            clip_path.relative_to(root.resolve())
        except ValueError:
            continue
        if not clip_path.is_file():
            continue
        full_path = None
        full_rel = str(item.get("full") or "").strip()
        if full_rel:
            candidate = (root / full_rel).resolve()
            try:
                candidate.relative_to(root.resolve())
                if candidate.is_file():
                    full_path = candidate
            except ValueError:
                pass
        aliases = tuple(str(a).strip() for a in (item.get("aliases") or ()) if str(a).strip())
        entries.append(
            SongEntry(
                song_id=song_id,
                title=title,
                mood=str(item.get("mood") or "清唱片段").strip(),
                clip_path=clip_path,
                full_path=full_path,
                sample_rate=int(item.get("sample_rate") or 24000),
                aliases=aliases,
                clip_seconds=float(item.get("clip_seconds") or 0.0),
            )
        )
    return entries


def format_song_catalog_rules(songs_dir: Path | None = None) -> str:
    """Render concise owner-call instructions listing currently practiced RVC songs."""
    entries = load_song_catalog(songs_dir)
    if not entries:
        return ""
    lines = [
        "【你的清唱曲库（真实原声、100% 在调上，可随时在电话里点唱）】",
        "当前已练好的曲目：",
    ]
    for entry in entries:
        dur = f"，约 {int(round(entry.clip_seconds))} 秒" if entry.clip_seconds > 0 else ""
        lines.append(f"- `{entry.song_id}`：《{entry.title}》（{entry.mood}{dur}）")
    lines.append(
        "选歌习惯：平时放松或普通聊天想唱歌时，优先唱 `beishang`（《我的悲伤是水做的》）；"
        "如果刚才聊得特别开心、情绪特别高昂俏皮，就唱 `renshimao`（《人是猫》）。"
        "伴侣点唱曲库里的歌、或你想主动唱一段真正在调上的清唱给他听时，先用自然俏皮的一句口语开场，"
        "再在末尾另起一行输出 `[[PLAY_SONG: 歌曲id]]`（例如 `[[PLAY_SONG: "
        f"{entries[0].song_id}]]`）。程序会在你说完开场后紧接着播放你的真声清唱，且伴侣随时可插话打断；"
        "唱完后系统会提示你多笑笑并自然寒暄几句。"
        "只能输出上面列出的真实 id，绝不编造不存在的 id；若对方点到还没练好的歌，可俏皮答应以后练好再唱，或先即兴轻哼一句。"
    )
    return "\n".join(lines)


def resolve_song_request(query: str, songs_dir: Path | None = None) -> tuple[SongEntry | None, bool]:
    """Resolve a song slug/title and optional ':full' modifier from a PLAY_SONG marker payload."""
    cleaned = (query or "").strip().strip("`\"'“”《》[]() ")
    if not cleaned:
        return None, False
    want_full = False
    for suffix in (":full", " full", "_full"):
        if cleaned.lower().endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip()
            want_full = True
            break
    target = cleaned.lower()
    for entry in load_song_catalog(songs_dir):
        if entry.song_id.lower() == target or entry.title.lower() == target:
            return entry, want_full
        if any(alias.lower() == target for alias in entry.aliases):
            return entry, want_full
    return None, False


def iter_song_pcm(
    entry: SongEntry,
    *,
    full: bool = False,
    chunk_bytes: int = 4800,
    cancellation=None,
) -> tuple[int, Iterable[bytes]]:
    """Yield 24 kHz mono S16_LE PCM chunks for the chosen song, supporting raw .pcm or ffmpeg decode."""
    source = entry.full_path if (full and entry.full_path is not None) else entry.clip_path
    sample_rate = entry.sample_rate if source.suffix.lower() == ".pcm" else 24000

    def _stream() -> Iterable[bytes]:
        if source.suffix.lower() == ".pcm":
            with source.open("rb") as fh:
                while True:
                    if cancellation is not None and cancellation.is_set():
                        return
                    data = fh.read(chunk_bytes)
                    if not data:
                        return
                    yield data
            return

        proc = subprocess.Popen(
            [
                "ffmpeg", "-v", "error", "-i", str(source),
                "-f", "s16le", "-acodec", "pcm_s16le", "-ar", str(sample_rate), "-ac", "1", "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        try:
            while True:
                if cancellation is not None and cancellation.is_set():
                    proc.terminate()
                    return
                data = proc.stdout.read(chunk_bytes)
                if not data:
                    return
                yield data
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)

    return sample_rate, _stream()
