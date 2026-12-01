#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G-1 中文语音识别多引擎实测基准对比工具（faster-whisper vs SenseVoice-Small vs Qwen3-ASR）。

用法：
  python scripts/benchmark_asr.py --audio-dir <样本目录> --refs-json <参考文本.json> \
      --engines faster-whisper,sensevoice,qwen3-asr --out-md report.md --out-json report.json

其中 refs-json 为 ``{"文件名.wav": "人工校对的标准参考文本", ...}``。
输出各引擎在方言、中英混杂、背景音乐样本上的错字率（CER）、总耗时、实时率（RTF）与峰值显存。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Callable

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from asr_engines import AsrBackend, get_asr_backend, normalize_engine_name  # noqa: E402

_PUNCT_SPACE_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def normalize_for_cer(text: str) -> str:
    """去空白与标点并小写化，用于中英混排字错率（CER）公平计算。"""
    return _PUNCT_SPACE_RE.sub("", (text or "").lower())


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr.append(min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def compute_cer(reference: str, hypothesis: str) -> float:
    ref = normalize_for_cer(reference)
    hyp = normalize_for_cer(hypothesis)
    if not ref:
        return 0.0 if not hyp else 1.0
    return round(levenshtein(ref, hyp) / len(ref), 4)


def _peak_vram_mb() -> float | None:
    try:
        import torch  # type: ignore[import-not-found]
        if torch.cuda.is_available():
            return round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1)
    except Exception:
        pass
    return None


def run_benchmark(
    samples: list[dict],
    engines: list[str],
    *,
    backend_factory: Callable[[str], AsrBackend] = get_asr_backend,
) -> dict:
    """运行多引擎对比并返回结构化评测报告。

    samples 每项形如 ``{"id": str, "audio_path": Path|str, "reference": str, "duration_seconds": float, "tag": str}``。
    """
    engine_reports: list[dict] = []
    for raw_name in engines:
        ename = normalize_engine_name(raw_name)
        backend = backend_factory(ename)
        rows = []
        total_elapsed = 0.0
        total_audio_dur = 0.0
        errors = 0
        for s in samples:
            t0 = time.perf_counter()
            err = ""
            hyp = ""
            try:
                res = backend.transcribe(s["audio_path"])
                hyp = str(res.get("text", "") or "")
            except Exception as exc:  # noqa: BLE001
                err = str(exc)
                errors += 1
            elapsed = round(time.perf_counter() - t0, 4)
            dur = float(s.get("duration_seconds") or 0.0)
            total_elapsed += elapsed
            total_audio_dur += dur
            cer = compute_cer(s.get("reference", ""), hyp) if not err else None
            rows.append({
                "id": s["id"],
                "tag": s.get("tag", ""),
                "duration_seconds": dur,
                "elapsed_seconds": elapsed,
                "cer": cer,
                "error": err,
            })
        valid_cers = [r["cer"] for r in rows if r["cer"] is not None]
        avg_cer = round(sum(valid_cers) / len(valid_cers), 4) if valid_cers else None
        rtf = round(total_elapsed / total_audio_dur, 4) if total_audio_dur > 0 else None
        engine_reports.append({
            "engine": ename,
            "samples": len(samples),
            "succeeded": len(samples) - errors,
            "errors": errors,
            "avg_cer": avg_cer,
            "total_elapsed_seconds": round(total_elapsed, 4),
            "rtf": rtf,
            "peak_vram_mb": _peak_vram_mb(),
            "details": rows,
        })
    return {"sample_count": len(samples), "engines": engine_reports}


def render_markdown(report: dict) -> str:
    lines = [
        "# 中文 ASR 多引擎实测对比报告",
        "",
        f"样本数：{report['sample_count']}",
        "",
        "| 引擎 | 成功/总数 | 平均错字率 (CER) | 总耗时 (s) | 实时率 (RTF) | 峰值显存 (MB) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for e in report["engines"]:
        cer_s = f"{e['avg_cer'] * 100:.2f}%" if e["avg_cer"] is not None else "N/A"
        rtf_s = f"{e['rtf']:.3f}" if e["rtf"] is not None else "N/A"
        vram_s = f"{e['peak_vram_mb']:.1f}" if e["peak_vram_mb"] is not None else "N/A"
        lines.append(
            f"| `{e['engine']}` | {e['succeeded']}/{e['samples']} | {cer_s} | "
            f"{e['total_elapsed_seconds']:.2f} | {rtf_s} | {vram_s} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="中文 ASR 多引擎对比基准工具（G-1）")
    ap.add_argument("--audio-dir", required=True, help="音频/视频样本目录")
    ap.add_argument("--refs-json", required=True, help="文件名 → 标准参考文本 JSON")
    ap.add_argument("--engines", default="faster-whisper,sensevoice,qwen3-asr",
                    help="逗号分隔引擎列表")
    ap.add_argument("--out-md", help="输出 Markdown 对比报告路径")
    ap.add_argument("--out-json", help="输出 JSON 原始结果路径")
    args = ap.parse_args(argv)

    audio_dir = Path(args.audio_dir)
    refs = json.loads(Path(args.refs_json).read_text(encoding="utf-8"))
    samples = []
    for fname, ref in sorted(refs.items()):
        p = audio_dir / fname
        if p.is_file():
            samples.append({"id": fname, "audio_path": p, "reference": str(ref), "duration_seconds": 0.0})
    if not samples:
        print("未在样本目录找到与 refs-json 匹配的音频文件。", file=sys.stderr)
        return 2

    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    report = run_benchmark(samples, engines)
    md = render_markdown(report)
    if args.out_md:
        Path(args.out_md).write_text(md, encoding="utf-8")
    if args.out_json:
        Path(args.out_json).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
