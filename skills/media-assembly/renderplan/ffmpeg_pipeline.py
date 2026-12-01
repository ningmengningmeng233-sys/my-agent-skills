"""真实 FFmpeg 拼片引擎 + ffprobe 校验（F-4 ~ F-8）。

本模块只依赖标准库 + 本机 `ffmpeg`/`ffprobe` 可执行文件：
- 探测（`find_ffmpeg` / `find_ffprobe` / `probe_media` / `validate_final_mp4`）；
- 逐镜规范化 + 以配音为准对齐时长（`normalize_shot`）；
- 剧本原文字幕 srt/ass + 中文字体解析（`resolve_cjk_font` / `write_subtitles`）；
- 响度 -14 LUFS 归一 + 可选 BGM 人声压低（`measure_loudness` / `normalize_loudness`）；
- 整片拼接 + 字幕烧录 + 交付清单（`assemble_final` / `write_delivery_manifest`）。

所有 ffmpeg 调用都走子进程，烧字幕时把 `subs.ass` 放进临时工作目录并以 `cwd=work_dir` 只传相对名，
避开 Windows 盘符冒号转义坑。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

TARGET_W = 1080
TARGET_H = 1920
TARGET_FPS = 30
TARGET_SR = 48000
LOUDNESS_TARGET = -14.0
DUR_TOLERANCE = 0.15


class FFmpegMissing(RuntimeError):
    """缺 ffmpeg/ffprobe：真实拼片无法进行。"""


def find_ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def find_ffprobe() -> str | None:
    return shutil.which("ffprobe")


def _require_ffmpeg():
    ff = find_ffmpeg()
    if not ff:
        raise FFmpegMissing(
            "缺 ffmpeg：无法进行真实拼片。请安装 FFmpeg（Windows: winget install Gyan.FFmpeg / "
            "choco install ffmpeg；Ubuntu: sudo apt-get install ffmpeg）后重跑。")
    return ff


def _run(cmd, cwd=None, timeout=600):
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg 调用失败（exit {proc.returncode}）：{' '.join(map(str, cmd))}\n"
                           f"stderr:\n{(proc.stderr or '')[-2000:]}")
    return proc


def probe_media(path) -> dict:
    """用真实 ffprobe 探测媒体：视频/音频轨、时长、分辨率、帧率、像素格式、采样率。"""
    p = Path(path)
    ffprobe = find_ffprobe()
    if not ffprobe:
        raise FFmpegMissing(
            "缺 ffprobe：无法校验真实产物。请安装 FFmpeg（含 ffprobe）后重跑。")
    if not p.is_file():
        raise FileNotFoundError(f"探测失败，文件不存在：{p}")
    proc = _run([ffprobe, "-v", "error", "-print_format", "json",
                 "-show_format", "-show_streams", str(p)])
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    def _float(v, default=0.0):
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    duration = _float(fmt.get("duration"))
    if not duration:
        for s in (video_stream, audio_stream):
            if s and s.get("duration"):
                duration = max(duration, _float(s.get("duration")))
    fps = 0.0
    if video_stream and video_stream.get("avg_frame_rate"):
        num, _, den = str(video_stream["avg_frame_rate"]).partition("/")
        try:
            fps = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            fps = 0.0

    return {
        "has_video": video_stream is not None,
        "has_audio": audio_stream is not None,
        "duration": duration,
        "width": int(video_stream.get("width", 0)) if video_stream else 0,
        "height": int(video_stream.get("height", 0)) if video_stream else 0,
        "fps": round(fps, 3),
        "pix_fmt": video_stream.get("pix_fmt") if video_stream else None,
        "audio_sample_rate": int(audio_stream.get("sample_rate", 0)) if audio_stream else 0,
        "audio_channels": int(audio_stream.get("channels", 0)) if audio_stream else 0,
        "streams": streams,
    }


class FinalMP4Error(RuntimeError):
    """成片校验失败：占位桩/0 字节/缺轨/损坏/时长超差。"""


def validate_final_mp4(path, *, expected_duration=None, tolerance=DUR_TOLERANCE) -> dict:
    """严格校验最终成片：拦下占位桩、0 字节、缺视频轨、缺音轨、损坏容器、时长超差。"""
    p = Path(path)
    if not p.is_file():
        raise FinalMP4Error(f"成片不存在：{p}")
    raw_head = p.read_bytes()[:32]
    if not raw_head:
        raise FinalMP4Error(f"成片为零字节：{p}")
    if raw_head.startswith(b"STUB-CLIP::") or raw_head.startswith(b"STUB-AUDIO::"):
        raise FinalMP4Error(f"成片是占位桩，严禁签发为正式交付：{p}")
    try:
        info = probe_media(p)
    except RuntimeError as exc:
        raise FinalMP4Error(f"成片容器损坏，ffprobe 无法解析：{exc}") from exc
    if not info.get("has_video"):
        raise FinalMP4Error(f"成片缺视频轨（疑为纯音频）：{p}")
    if not info.get("has_audio"):
        raise FinalMP4Error(f"成片缺音频轨（纯视频/静音无轨）：{p}")
    if expected_duration is not None:
        got = float(info.get("duration") or 0.0)
        if abs(got - float(expected_duration)) > tolerance:
            raise FinalMP4Error(
                f"成片时长超差：期望 {float(expected_duration):.2f}s，实测 {got:.2f}s，"
                f"容差 ±{tolerance}s")
    return info


# --------------------------------------------------------------- 字体解析
_LINUX_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
)
_WIN_FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
)


def _package_fonts_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "assets" / "fonts"


def resolve_cjk_font(explicit_path=None) -> Path | None:
    """解析可用的中文字体文件，供 libass 烧字幕（避免方块字）。

    顺序：explicit_path → 环境变量 SUBTITLE_FONT_PATH → 包内 assets/fonts/
    → Windows 常见中文字体 → Linux 开源中文字体。找不到返回 None。
    """
    candidates = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    env = os.environ.get("SUBTITLE_FONT_PATH")
    if env:
        candidates.append(Path(env))
    fonts_dir = _package_fonts_dir()
    if fonts_dir.is_dir():
        for pat in ("*.ttc", "*.ttf", "*.otf", "*.otc"):
            candidates.extend(sorted(fonts_dir.glob(pat)))
    candidates.extend(Path(x) for x in _WIN_FONT_CANDIDATES)
    candidates.extend(Path(x) for x in _LINUX_FONT_CANDIDATES)
    for cand in candidates:
        if cand and cand.is_file():
            return cand
    return None


# --------------------------------------------------------------- 字幕
def _split_cjk(text, max_chars=16):
    """长中文句按标点/长度合理换行，避免超出 1080px 宽度。"""
    text = (text or "").strip()
    if not text:
        return [""]
    parts = re.split(r"(?<=[，。！？；、,.!?;])", text)
    parts = [p for p in parts if p]
    lines, cur = [], ""
    for part in parts:
        while len(part) > max_chars:
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(part[:max_chars])
            part = part[max_chars:]
        if len(cur) + len(part) <= max_chars:
            cur += part
        else:
            if cur:
                lines.append(cur)
            cur = part
    if cur:
        lines.append(cur)
    return lines or [""]


def _srt_timestamp(seconds):
    seconds = max(0.0, float(seconds))
    ms = int(round((seconds - int(seconds)) * 1000))
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"


def _ass_timestamp(seconds):
    seconds = max(0.0, float(seconds))
    cs = int(round((seconds - int(seconds)) * 100))
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{sec:02d}.{cs:02d}"


def build_subtitle_cues(shots, segment_timeline):
    """按各规范化分段的真实累计时间轴，生成字幕条目（内容取剧本原文）。"""
    cues = []
    for shot in shots:
        sid = shot["shot_id"]
        start, duration = segment_timeline.get(sid, (0.0, 0.0))
        if duration <= 0:
            continue
        text = shot.get("dialogue") or shot.get("dialogue_text") or ""
        if not isinstance(text, str) or not text.strip():
            continue
        cues.append({"start": start, "end": start + duration, "text": text.strip()})
    return cues


def render_srt(cues) -> str:
    out = []
    for i, c in enumerate(cues, 1):
        out.append(str(i))
        out.append(f"{_srt_timestamp(c['start'])} --> {_srt_timestamp(c['end'])}")
        out.append(c["text"])
        out.append("")
    return "\n".join(out)


def render_ass(cues, font_name="Noto Sans CJK SC") -> str:
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font_name},60,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,"
        "0,0,0,0,100,100,0,0,1,3,1,2,60,60,80,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = [header]
    for c in cues:
        text = r"\N".join(_split_cjk(c["text"]))
        lines.append(f"Dialogue: 0,{_ass_timestamp(c['start'])},{_ass_timestamp(c['end'])},"
                     f"Default,,0,0,0,,{text}")
    return "\n".join(lines) + "\n"


def font_family_name(font_path) -> str:
    """给 libass 一个稳定字体族名；找不到映射时退回常见中文字体名。"""
    if not font_path:
        return "Noto Sans CJK SC"
    name = Path(font_path).name.lower()
    if "msyh" in name:
        return "Microsoft YaHei"
    if "simhei" in name:
        return "SimHei"
    if "simsun" in name:
        return "SimSun"
    if "noto" in name:
        return "Noto Sans CJK SC"
    if "wqy" in name:
        return "WenQuanYi Zen Hei"
    return "Noto Sans CJK SC"


def write_subtitles(out_dir, cues, *, font_path=None):
    """写出标准 subtitles.srt 与 subtitles.ass，返回两文件路径。"""
    out_dir = Path(out_dir)
    srt = out_dir / "subtitles.srt"
    ass = out_dir / "subtitles.ass"
    srt.write_text(render_srt(cues), encoding="utf-8")
    ass.write_text(render_ass(cues, font_name=font_family_name(font_path)), encoding="utf-8")
    return str(srt), str(ass)


# --------------------------------------------------------------- 逐镜规范化
def normalize_shot(clip_path, audio_path, target_d, out_path, *, use_ffprobe=True):
    """把单镜规范化成 1080×1920 30fps yuv420p H.264 + AAC 48kHz 立体声，以配音为准对齐时长。

    原视频长于目标 → 裁剪；短于目标 → 定格最后一帧补齐。返回规范化媒体的 ffprobe 摘要。
    """
    ff = _require_ffmpeg()
    clip_path = Path(clip_path)
    audio_path = Path(audio_path) if audio_path else None
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    target_d = float(target_d)

    cinfo = probe_media(clip_path)
    dv = float(cinfo.get("duration") or 0.0)

    vf = (f"scale={TARGET_W}:{TARGET_H}:force_original_aspect_ratio=decrease,"
          f"pad={TARGET_W}:{TARGET_H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={TARGET_FPS}")
    if dv < target_d - 0.01:
        pad = max(0.0, target_d - dv + 0.1)
        vf += f",tpad=stop_mode=clone:stop_duration={pad:.3f}"

    has_real_audio = audio_path is not None and audio_path.is_file()
    cmd = [ff, "-y", "-v", "error", "-i", str(clip_path)]
    if has_real_audio:
        cmd += ["-i", str(audio_path)]
    cmd += ["-t", f"{target_d:.3f}", "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-r", str(TARGET_FPS)]
    if has_real_audio:
        cmd += ["-map", "0:v:0", "-map", "1:a:0",
                "-af", f"aresample={TARGET_SR}", "-ac", "2", "-ar", str(TARGET_SR),
                "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate={TARGET_SR}",
                "-map", "0:v:0", "-map", "1:a:0", "-t", f"{target_d:.3f}",
                "-c:a", "aac", "-b:a", "192k", "-shortest"]
    cmd += [str(out_path)]
    _run(cmd)

    info = probe_media(out_path)
    vd = float(info.get("duration") or 0.0)
    if use_ffprobe:
        if not info.get("has_video") or not info.get("has_audio"):
            raise FinalMP4Error(f"规范化分段缺轨：{out_path} -> {info}")
        if abs(vd - target_d) > 0.1:
            raise FinalMP4Error(
                f"规范化分段时长不对齐：目标 {target_d:.2f}s，实测 {vd:.2f}s")
    return {"path": str(out_path), "duration": vd, "target_duration": target_d, "probe": info}


def concat_segments(segment_paths, out_path):
    """用 concat demuxer 无损拼接已规范化的分段（同编码参数）。"""
    ff = _require_ffmpeg()
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        list_file = Path(td) / "segments.txt"
        lines = []
        for p in segment_paths:
            safe = str(Path(p).resolve()).replace("'", "'\\''")
            lines.append(f"file '{safe}'")
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        _run([ff, "-y", "-v", "error", "-f", "concat", "-safe", "0",
              "-i", str(list_file), "-c", "copy", str(out_path)])
    return str(out_path)


# --------------------------------------------------------------- 响度
def measure_loudness(path) -> dict:
    """调用 FFmpeg loudnorm 实测响度，解析 input_i 等 JSON 字段。"""
    ff = _require_ffmpeg()
    proc = _run([ff, "-hide_banner", "-nostats", "-i", str(path),
                 "-af", f"loudnorm=I={LOUDNESS_TARGET}:TP=-1.5:LRA=11:print_format=json",
                 "-f", "null", "-"])
    blob = (proc.stderr or "")
    start = blob.rfind("{")
    end = blob.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise RuntimeError(f"loudnorm 未输出可解析 JSON：{blob[-800:]}")
    data = json.loads(blob[start:end + 1])

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return float("-inf")

    return {
        "input_i": _num(data.get("input_i")),
        "input_tp": _num(data.get("input_tp")),
        "input_lra": _num(data.get("input_lra")),
        "input_thresh": _num(data.get("input_thresh")),
        "target_offset": _num(data.get("target_offset")),
        "output_i": _num(data.get("output_i")),
        "raw": data,
    }


def normalize_loudness(src_media, out_path):
    """两遍 loudnorm 把整片混音压到 -14 LUFS；整片纯静音（input_i=-inf）安全跳过。"""
    ff = _require_ffmpeg()
    src_media = Path(src_media)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    m = measure_loudness(src_media)
    if m["input_i"] == float("-inf") or not math.isfinite(m["input_i"]):
        _run([ff, "-y", "-v", "error", "-i", str(src_media), "-c", "copy", str(out_path)])
        return {"skipped": True, "reason": "整片纯静音，跳过二遍 loudnorm", "before": m}

    measured = [("I", m["input_i"]), ("TP", m["input_tp"]), ("LRA", m["input_lra"]),
                ("thresh", m["input_thresh"])]
    offset_part = f":offset={m['target_offset']}" if math.isfinite(m["target_offset"]) else ""
    filt = (f"loudnorm=I={LOUDNESS_TARGET}:TP=-1.5:LRA=11:linear=true:"
            + ":".join(f"measured_{k}={v}" for k, v in measured)
            + offset_part)
    _run([ff, "-y", "-v", "error", "-i", str(src_media), "-c:v", "copy",
          "-af", filt, "-c:a", "aac", "-b:a", "192k", "-ar", str(TARGET_SR),
          "-ac", "2", "-shortest", str(out_path)])
    after = measure_loudness(out_path)
    return {"skipped": False, "before": m, "after": after}


def mix_bgm(voice_media, bgm_path, total_duration, out_path):
    """BGM 循环截齐到成片总长，用 sidechaincompress 在人声出现时压低背景音，再混音。

    输出保留原视频轨（`-c:v copy`），只重编码混音后的音频。"""
    ff = _require_ffmpeg()
    voice_media = Path(voice_media)
    bgm_path = Path(bgm_path)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    total_duration = float(total_duration)
    fc = (
        f"[1:a]aloop=loop=-1:size=2e9,atrim=0:{total_duration:.3f},"
        f"aresample={TARGET_SR},aformat=channel_layouts=stereo[bgm];"
        f"[0:a]aresample={TARGET_SR},aformat=channel_layouts=stereo,"
        f"asplit=2[voice][sc];"
        f"[bgm][sc]sidechaincompress=threshold=0.05:ratio=8:attack=5:release=300[bgmduck];"
        f"[voice][bgmduck]amix=inputs=2:duration=first:dropout_transition=0,"
        f"alimiter=limit=0.95[out]"
    )
    _run([ff, "-y", "-v", "error", "-i", str(voice_media),
          "-stream_loop", "-1", "-i", str(bgm_path),
          "-filter_complex", fc, "-map", "0:v:0", "-map", "[out]",
          "-t", f"{total_duration:.3f}", "-c:v", "copy",
          "-ar", str(TARGET_SR), "-ac", "2", "-c:a", "aac", "-b:a", "192k",
          str(out_path)])
    return str(out_path)


# --------------------------------------------------------------- 字幕烧录
def burn_subtitles(src_media, subject_ass_path, out_path, *, font_path=None):
    """把字幕烧进视频：ass 放临时目录、cwd 只传相对名，避开 Windows 盘符冒号坑。"""
    ff = _require_ffmpeg()
    src_media = Path(src_media)
    subject_ass_path = Path(subject_ass_path)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        rel_ass = "subs.ass"
        shutil.copyfile(subject_ass_path, work / rel_ass)
        fontsdir = ""
        if font_path:
            font_dir = Path(font_path).resolve().parent
            shutil.copyfile(font_path, work / Path(font_path).name)
            fontsdir = ":fontsdir=."
        _run([ff, "-y", "-v", "error", "-i", str(src_media.resolve()),
              "-vf", f"ass={rel_ass}{fontsdir}",
              "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
              "-c:a", "copy", str(out_path.resolve())], cwd=work)
    return str(out_path)


# --------------------------------------------------------------- 整片拼接
def assemble_ffmpeg(plan, out_dir, *, bgm_path=None, subtitle_font=None):
    """端到端 FFmpeg 拼片：逐镜规范化→拼接→字幕→BGM 压低→-14 LUFS→交付清单。

    前置：clips/<shot_id>.mp4 已是真实（非 STUB-CLIP）媒体；有对白的镜头音频在
    audio/<shot_id>.wav（或 .mp3），无则按镜头 duration 生成等长静音轨。

    返回 {"final_mp4", "subtitles_srt", "subtitles_ass", "manifest", "loudness_lufs",
          "segments": [...], "total_duration": float}。
    任何一镜仍是占位桩 → 抛 `RehearsalStubError`（拒绝伪造成片）。
    """
    out_dir = Path(out_dir)
    clips_dir = out_dir / "clips"
    audio_dir = out_dir / "audio"
    work = out_dir / "_segments"
    work.mkdir(parents=True, exist_ok=True)

    ff = _require_ffmpeg()
    if not find_ffprobe():
        raise FFmpegMissing(
            "缺 ffprobe：无法校验真实成片。请安装 FFmpeg（含 ffprobe）后重跑。")

    shots = plan.get("shots") or []
    if not shots:
        raise FinalMP4Error("工单无镜头，拒绝合成空片")

    font_path = subtitle_font or resolve_cjk_font()
    segment_paths = []
    segment_timeline = {}
    total_duration = 0.0
    segment_report = []

    for shot in shots:
        sid = shot["shot_id"]
        clip = clips_dir / f"{sid}.mp4"
        if not clip.is_file():
            raise FinalMP4Error(f"镜头 {sid} 缺视频片段：{clip}")
        if clip.read_bytes()[:16].startswith(b"STUB-CLIP::"):
            raise RehearsalStubError(
                f"镜头 {sid} 仍是占位桩（STUB-CLIP），拒绝伪造成片。"
                "请先用真实/演练适配器渲染真 MP4 后再 assemble。")

        audio = _pick_audio(audio_dir, sid)
        if audio is not None and audio.read_bytes()[:16].startswith(b"STUB-AUDIO::"):
            audio = None  # 桩音频按无配音处理，生成等长静音轨
        if audio is not None:
            target_d = float(probe_media(audio).get("duration") or 0.0)
        else:
            target_d = float(shot.get("duration") or 1.0)

        seg_out = work / f"{sid}.mp4"
        info = normalize_shot(clip, audio, target_d, seg_out)
        seg_duration = float(info.get("duration") or target_d)
        segment_timeline[sid] = (round(total_duration, 3), round(seg_duration, 3))
        total_duration += seg_duration
        segment_paths.append(seg_out)
        segment_report.append({"shot_id": sid, "clip": str(clip),
                               "audio": str(audio) if audio else None,
                               "duration": seg_duration, "target": target_d})

    # 字幕（剧本原文，绝不 ASR 回填）
    cues = build_subtitle_cues(shots, segment_timeline)
    srt_path, ass_path = write_subtitles(out_dir, cues, font_path=font_path)

    concat_path = work / "concat.mp4"
    concat_segments(segment_paths, concat_path)

    # 字幕烧录（有字幕才烧，避免空 ass 覆盖视频）
    if cues:
        burned = work / "burned.mp4"
        burn_subtitles(concat_path, ass_path, burned, font_path=font_path)
        current = burned
    else:
        current = concat_path

    # BGM 人声压低
    if bgm_path:
        bgm_mixed = work / "with_bgm.mp4"
        mix_bgm(current, bgm_path, total_duration, bgm_mixed)
        current = bgm_mixed

    # 响度归一 -14 LUFS
    norm_path = work / "normalized.mp4"
    loud = normalize_loudness(current, norm_path)
    current = norm_path

    final_mp4 = out_dir / "final.mp4"
    shutil.copyfile(current, final_mp4)

    final_info = validate_final_mp4(final_mp4, expected_duration=total_duration, tolerance=0.5)
    loudness_lufs = None
    try:
        measured = measure_loudness(final_mp4)
        loudness_lufs = measured.get("input_i")
    except Exception:
        pass

    manifest = write_delivery_manifest(
        out_dir, artifacts=["final.mp4", "subtitles.srt", "assemble.json"],
        loudness_lufs=loudness_lufs,
        extra={"total_duration": round(total_duration, 3),
               "segments": segment_report, "loudness_detail": loud})

    return {
        "final_mp4": str(final_mp4),
        "subtitles_srt": srt_path,
        "subtitles_ass": ass_path,
        "manifest": manifest,
        "loudness_lufs": loudness_lufs,
        "segments": segment_report,
        "total_duration": round(total_duration, 3),
        "final_probe": final_info,
    }


class RehearsalStubError(RuntimeError):
    """输入镜头仍是占位桩：拒绝伪造成片。"""


def _pick_audio(audio_dir, shot_id):
    for ext in (".wav", ".mp3", ".m4a"):
        p = Path(audio_dir) / f"{shot_id}{ext}"
        if p.is_file():
            return p
    return None


# --------------------------------------------------------------- 交付清单
def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_delivery_manifest(out_dir, *, artifacts, loudness_lufs=None, extra=None):
    """写出 delivery_manifest.json：每个交付件的相对路径、字节数、SHA-256、ffprobe 摘要与实测响度。"""
    out_dir = Path(out_dir)
    entries = []
    for rel in artifacts:
        p = out_dir / rel
        if not p.is_file():
            continue
        entry = {"path": rel, "bytes": p.stat().st_size, "sha256": sha256_file(p)}
        if p.suffix.lower() in {".mp4", ".wav", ".mp3", ".m4a"}:
            try:
                info = probe_media(p)
                entry["probe"] = {
                    "duration": info.get("duration"),
                    "width": info.get("width"),
                    "height": info.get("height"),
                    "fps": info.get("fps"),
                    "pix_fmt": info.get("pix_fmt"),
                    "audio_sample_rate": info.get("audio_sample_rate"),
                    "has_video": info.get("has_video"),
                    "has_audio": info.get("has_audio"),
                }
            except Exception:
                entry["probe"] = None
        entries.append(entry)
    manifest = {
        "generated_at": None,
        "artifacts": entries,
        "loudness_lufs": loudness_lufs,
        "total_bytes": sum(e["bytes"] for e in entries),
    }
    if extra:
        manifest.update(extra)
    from datetime import datetime, timezone
    manifest["generated_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    mpath = out_dir / "delivery_manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(mpath)
