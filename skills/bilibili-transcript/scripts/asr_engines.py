#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可插拔中文语音识别（ASR）多引擎注册表（shared/transcore 单源多发）。

支持通过单一配置项（环境变量 ``ASR_ENGINE`` 或显式参数）切换识别后端，
默认保留 ``faster-whisper``（处理中英混杂最稳），并可选接入：
- ``sensevoice``：阿里 FunASR SenseVoice-Small（中文/方言速度极快）；
- ``qwen3-asr``：Qwen3-ASR-0.6B + ForcedAligner（高准确度中文 + 精确词级时间戳）。

所有引擎统一返回标准分段结构 ``[{"start": float, "end": float, "text": str}]``；
可选引擎缺依赖时明确给出可执行安装提示，绝不静默假装通过。
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

ASR_ENGINE_ENV = "ASR_ENGINE"
DEFAULT_ASR_ENGINE = "faster-whisper"


class AsrEngineDependencyError(RuntimeError):
    """可选 ASR 引擎缺少本机依赖时抛出的白话可操作错误。"""


@dataclass(frozen=True)
class AsrEngineInfo:
    name: str
    display_name: str
    default_model: str
    install_hint: str
    strengths: str


ENGINE_CATALOG: dict[str, AsrEngineInfo] = {
    "faster-whisper": AsrEngineInfo(
        name="faster-whisper",
        display_name="Faster-Whisper（默认）",
        default_model="large-v3-turbo",
        install_hint="pip install faster-whisper",
        strengths="中英混杂、长音频稳定、CPU/GPU 通用",
    ),
    "sensevoice": AsrEngineInfo(
        name="sensevoice",
        display_name="SenseVoice-Small（可选）",
        default_model="iic/SenseVoiceSmall",
        install_hint="pip install funasr modelscope",
        strengths="纯中文/方言/带背景音乐吞吐极快",
    ),
    "qwen3-asr": AsrEngineInfo(
        name="qwen3-asr",
        display_name="Qwen3-ASR-0.6B + ForcedAligner（可选）",
        default_model="Qwen/Qwen3-ASR-0.6B",
        install_hint="pip install qwen-asr torch",
        strengths="中文与中英混排低错字率 + 强制对齐时间戳",
    ),
}


def normalize_engine_name(name: str | None = None) -> str:
    raw = (name if name is not None else os.environ.get(ASR_ENGINE_ENV, "")).strip().lower()
    if not raw:
        return DEFAULT_ASR_ENGINE
    aliases = {
        "whisper": "faster-whisper",
        "faster_whisper": "faster-whisper",
        "sensevoice-small": "sensevoice",
        "sense_voice": "sensevoice",
        "qwen3": "qwen3-asr",
        "qwen3_asr": "qwen3-asr",
    }
    normalized = aliases.get(raw, raw)
    if normalized not in ENGINE_CATALOG:
        supported = ", ".join(sorted(ENGINE_CATALOG))
        raise ValueError(f"不支持的 ASR 引擎 {raw!r}，可选：{supported}")
    return normalized


def list_asr_engines() -> list[AsrEngineInfo]:
    return [ENGINE_CATALOG[k] for k in ("faster-whisper", "sensevoice", "qwen3-asr")]


def _normalize_segments(raw_segments: Sequence[Any]) -> list[dict]:
    out: list[dict] = []
    for seg in raw_segments:
        if isinstance(seg, dict):
            start = float(seg.get("start", 0.0) or 0.0)
            end = float(seg.get("end", start) or start)
            text = str(seg.get("text", "") or "").strip()
        else:
            start = float(getattr(seg, "start", 0.0) or 0.0)
            end = float(getattr(seg, "end", start) or start)
            text = str(getattr(seg, "text", "") or "").strip()
        if text:
            out.append({"start": round(start, 3), "end": round(max(end, start), 3), "text": text})
    return out


class AsrBackend(ABC):
    name: str

    @abstractmethod
    def transcribe(self, audio_path: Path | str, **kwargs: Any) -> dict:
        """返回 ``{"engine": str, "language": str, "segments": list[dict], "text": str}``。"""


class FasterWhisperBackend(AsrBackend):
    name = "faster-whisper"

    def __init__(self, *, model_name: str | None = None, device: str = "auto",
                 compute_type: str = "default", runner: Callable[..., Any] | None = None):
        self.model_name = model_name or ENGINE_CATALOG[self.name].default_model
        self.device = device
        self.compute_type = compute_type
        self._runner = runner

    def transcribe(self, audio_path: Path | str, **kwargs: Any) -> dict:
        if self._runner is not None:
            raw = self._runner(Path(audio_path), **kwargs)
            segs = _normalize_segments(raw.get("segments", raw) if isinstance(raw, dict) else raw)
            lang = raw.get("language", "zh") if isinstance(raw, dict) else "zh"
            return {"engine": self.name, "language": lang, "segments": segs,
                    "text": "\n".join(s["text"] for s in segs)}
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise AsrEngineDependencyError(
                f"未安装 faster-whisper，请先执行：{ENGINE_CATALOG[self.name].install_hint}"
            ) from exc
        model = WhisperModel(self.model_name, device=self.device, compute_type=self.compute_type)
        raw_segs, info = model.transcribe(str(audio_path), **kwargs)
        segs = _normalize_segments(list(raw_segs))
        return {
            "engine": self.name,
            "language": getattr(info, "language", "zh") or "zh",
            "segments": segs,
            "text": "\n".join(s["text"] for s in segs),
        }


class SenseVoiceBackend(AsrBackend):
    name = "sensevoice"

    def __init__(self, *, model_name: str | None = None, device: str = "auto",
                 runner: Callable[..., Any] | None = None):
        self.model_name = model_name or ENGINE_CATALOG[self.name].default_model
        self.device = device
        self._runner = runner

    def transcribe(self, audio_path: Path | str, **kwargs: Any) -> dict:
        if self._runner is not None:
            raw = self._runner(Path(audio_path), **kwargs)
            segs = _normalize_segments(raw.get("segments", raw) if isinstance(raw, dict) else raw)
            return {"engine": self.name, "language": "zh", "segments": segs,
                    "text": "\n".join(s["text"] for s in segs)}
        try:
            from funasr import AutoModel
        except ImportError as exc:
            raise AsrEngineDependencyError(
                f"可选引擎 SenseVoice-Small 未安装依赖，请先执行：{ENGINE_CATALOG[self.name].install_hint}"
            ) from exc
        model = AutoModel(model=self.model_name, vad_model="fsmn-vad", device=self.device)
        res = model.generate(input=str(audio_path), language=kwargs.get("language", "auto"), use_itn=True)
        segs = []
        for item in (res or []):
            txt = str(item.get("text", "") if isinstance(item, dict) else item).strip()
            if txt:
                segs.append({"start": 0.0, "end": 0.0, "text": txt})
        return {"engine": self.name, "language": "zh", "segments": segs,
                "text": "\n".join(s["text"] for s in segs)}


class Qwen3AsrBackend(AsrBackend):
    name = "qwen3-asr"

    def __init__(self, *, model_name: str | None = None, aligner: str = "Qwen/Qwen3-ForcedAligner-0.6B",
                 device: str = "auto", runner: Callable[..., Any] | None = None):
        self.model_name = model_name or ENGINE_CATALOG[self.name].default_model
        self.aligner = aligner
        self.device = device
        self._runner = runner

    def transcribe(self, audio_path: Path | str, **kwargs: Any) -> dict:
        if self._runner is not None:
            raw = self._runner(Path(audio_path), **kwargs)
            segs = _normalize_segments(raw.get("segments", raw) if isinstance(raw, dict) else raw)
            return {"engine": self.name, "language": "zh", "segments": segs,
                    "text": "\n".join(s["text"] for s in segs)}
        try:
            import qwen_asr  # type: ignore[import-not-found]
        except ImportError as exc:
            raise AsrEngineDependencyError(
                f"可选引擎 Qwen3-ASR-0.6B + ForcedAligner 未安装依赖，请先执行："
                f"{ENGINE_CATALOG[self.name].install_hint}"
            ) from exc
        model = qwen_asr.Qwen3ASRModel.from_pretrained(self.model_name, forced_aligner=self.aligner)
        res = model.transcribe(str(audio_path))
        raw_segs = res.get("segments") if isinstance(res, dict) else getattr(res, "segments", None)
        if raw_segs:
            segs = _normalize_segments(raw_segs)
        else:
            txt = str(res.get("text", "") if isinstance(res, dict) else getattr(res, "text", res)).strip()
            segs = [{"start": 0.0, "end": 0.0, "text": txt}] if txt else []
        return {"engine": self.name, "language": "zh", "segments": segs,
                "text": "\n".join(s["text"] for s in segs)}


def get_asr_backend(name: str | None = None, **kwargs: Any) -> AsrBackend:
    engine = normalize_engine_name(name)
    if engine == "faster-whisper":
        return FasterWhisperBackend(**kwargs)
    if engine == "sensevoice":
        return SenseVoiceBackend(**kwargs)
    if engine == "qwen3-asr":
        return Qwen3AsrBackend(**kwargs)
    raise ValueError(f"未知引擎：{engine}")
