"""Edge-TTS 7.3+ 配音适配器（F-2）：真实配音 + 带时间点 SRT 字幕。

`edge-tts` 是可选真实配音依赖（`edge-tts>=7.3.0`）。包基础单测不依赖它：
`EdgeTtsAdapter` 只在真正 synthsize 时才异步消费 `edge_tts.Communicate`；测试可注入
桩模块与 `sleep_fn` 无延迟验证。版本守卫 `check_edge_tts_version()` 在缺失或 < 7.3.0 时
抛明确中文错误。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

MIN_EDGE_TTS_VERSION = (7, 3, 0)
DEFAULT_VOICE = "zh-CN-YunxiNeural"
DEFAULT_RATE = "+0%"
DEFAULT_MIN_INTERVAL_SEC = 0.6


def _parse_version(raw):
    parts = []
    for seg in str(raw).split("."):
        num = ""
        for ch in seg:
            if ch.isdigit():
                num += ch
            else:
                break
        if num == "":
            break
        parts.append(int(num))
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def check_edge_tts_version():
    """解析 edge_tts.__version__；缺失或 < 7.3.0 抛明确中文 RuntimeError。"""
    try:
        import edge_tts
    except ImportError as exc:
        raise RuntimeError(
            "缺 edge-tts 配音依赖：请安装 `pip install \"edge-tts>=7.3.0\"` 后重跑，"
            "或改用离线桩（--tts-provider stub/synthetic）。"
        ) from exc
    raw = getattr(edge_tts, "__version__", None)
    if raw is None:
        raise RuntimeError(
            "edge-tts 未暴露 __version__，无法确认版本下限 7.3.0；"
            "请升级 `pip install -U \"edge-tts>=7.3.0\"`。")
    parsed = _parse_version(raw)
    if parsed < MIN_EDGE_TTS_VERSION:
        raise RuntimeError(
            f"edge-tts 版本过低：实测 {raw}，需 ≥ 7.3.0。"
            "请升级 `pip install -U \"edge-tts>=7.3.0\"` 后重跑。")
    return parsed


def boundaries_to_srt(boundaries, fallback_text="", total_duration=0.0) -> str:
    """把 [{offset_sec, duration_sec, text}] 边界转成标准 SRT；纯函数便于精确单测。"""
    cues = []
    for b in boundaries or []:
        offset = float(b.get("offset_sec", 0.0))
        dur = float(b.get("duration_sec", 0.0))
        text = (b.get("text") or "").strip()
        if dur <= 0:
            continue
        cues.append({"start": offset, "end": offset + dur, "text": text})
    if not cues and fallback_text and total_duration > 0:
        cues = [{"start": 0.0, "end": float(total_duration), "text": fallback_text.strip()}]
    lines = []
    for i, c in enumerate(cues, 1):
        lines.append(str(i))
        lines.append(f"{_srt_ts(c['start'])} --> {_srt_ts(c['end'])}")
        lines.append(c["text"])
        lines.append("")
    return "\n".join(lines)


def _srt_ts(seconds):
    seconds = max(0.0, float(seconds))
    ms = int(round((seconds - int(seconds)) * 1000))
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"


class _MonotonicThrottle:
    """单调时钟节流：确保相邻真实请求间至少间隔 min_interval_sec（默认 0.6s 防限流）。"""

    def __init__(self, min_interval_sec, sleep_fn=None, clock_fn=None):
        self.min_interval_sec = float(min_interval_sec)
        self.sleep_fn = sleep_fn or time.sleep
        self.clock_fn = clock_fn or time.monotonic
        self._last = None

    def wait(self):
        now = self.clock_fn()
        if self._last is not None:
            elapsed = now - self._last
            remain = self.min_interval_sec - elapsed
            if remain > 0:
                self.sleep_fn(remain)
                now = self.clock_fn()
        self._last = now


class EdgeTtsAdapter:
    """Edge-TTS 配音：异步流式收集音频字节与边界时间点，落盘音频 + SRT。"""

    def __init__(self, voice=DEFAULT_VOICE, rate=DEFAULT_RATE,
                 min_interval_sec=DEFAULT_MIN_INTERVAL_SEC, *, sleep_fn=None,
                 clock_fn=None, communicate_factory=None, ffmpeg_available=None):
        self.voice = voice
        self.rate = rate
        self._throttle = _MonotonicThrottle(min_interval_sec, sleep_fn=sleep_fn, clock_fn=clock_fn)
        self._communicate_factory = communicate_factory
        self._ffmpeg_available = ffmpeg_available

    def _text_of(self, shot):
        for key in ("dialogue", "dialogue_text"):
            val = shot.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        raise ValueError("EMPTY_DIALOGUE: 镜头缺真实台词 dialogue，拒绝发送 TTS 请求（空请求不得付费出片）")

    def _collect(self, text):
        """异步消费 Communicate 流，收集音频字节与边界时间点。"""
        if self._communicate_factory is not None:
            communicate = self._communicate_factory(text, self.voice, self.rate)
        else:
            import edge_tts
            communicate = edge_tts.Communicate(text, self.voice, rate=self.rate,
                                               boundary="SentenceBoundary")
        audio = bytearray()
        boundaries = []

        async def _run():
            async for chunk in communicate.stream():
                if chunk.get("type") == "audio":
                    audio.extend(chunk.get("data", b""))
                elif chunk.get("type") in ("SentenceBoundary", "WordBoundary"):
                    boundaries.append({
                        "offset_sec": round(chunk.get("offset", 0) / 1e7, 3),
                        "duration_sec": round(chunk.get("duration", 0) / 1e7, 3),
                        "text": chunk.get("text", ""),
                    })

        asyncio.run(_run())
        return bytes(audio), boundaries

    def synthesize(self, shot):
        text = self._text_of(shot)
        self._throttle.wait()
        audio_bytes, boundaries = self._collect(text)
        if not audio_bytes:
            raise RuntimeError("EDGE_TTS_EMPTY: Edge-TTS 未产出音频字节，拒绝写入空文件")

        audio_path = Path(shot["_audio_path"])
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        want_wav = audio_path.suffix.lower() == ".wav"
        use_ffmpeg = want_wav and (self._ffmpeg_available if self._ffmpeg_available is not None
                                   else _ffmpeg_present())

        mp3_path = audio_path.with_suffix(".mp3")
        mp3_path.write_bytes(audio_bytes)

        if use_ffmpeg:
            from .ffmpeg_pipeline import _require_ffmpeg, _run, TARGET_SR
            ff = _require_ffmpeg()
            _run([ff, "-y", "-v", "error", "-i", str(mp3_path),
                  "-ar", str(TARGET_SR), "-ac", "2", str(audio_path)])
            final_audio = audio_path
            try:
                mp3_path.unlink()
            except OSError:
                pass
        else:
            final_audio = mp3_path if not want_wav else mp3_path

        from .adapters import _write_bytes_atomic_validated  # noqa: F401  (保持契约口径)
        from .ffmpeg_pipeline import probe_media
        info = probe_media(final_audio)
        if not info.get("has_audio"):
            raise RuntimeError(f"EDGE_TTS_NO_AUDIO: 产出缺音频轨：{final_audio}")

        srt_path = audio_path.with_suffix(".srt")
        srt_path.write_text(
            boundaries_to_srt(boundaries, fallback_text=text,
                             total_duration=float(info.get("duration") or 0.0)),
            encoding="utf-8")

        return {
            "path": str(final_audio),
            "duration_seconds": float(info.get("duration") or 0.0),
            "srt_path": str(srt_path),
            "boundaries": boundaries,
        }


def _ffmpeg_present():
    from .ffmpeg_pipeline import find_ffmpeg
    return find_ffmpeg() is not None
