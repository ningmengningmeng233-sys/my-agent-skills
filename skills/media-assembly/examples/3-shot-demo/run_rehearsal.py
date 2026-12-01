#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""3 镜零费演练：plan → 真 MP4 演练镜头 → 配音 → lip-sync=off → FFmpeg 拼片 → ffprobe 验证。

零费用：视频用 `RehearsalVideoAdapter`（FFmpeg 纯色真 H.264 MP4），配音默认用
`SyntheticTtsAdapter`（FFmpeg 生成真 48kHz WAV），全程不触达任何付费接口。

用法（技能根目录执行）：
    python examples/3-shot-demo/run_rehearsal.py --tts synthetic --out .lemon/3shot
    python examples/3-shot-demo/run_rehearsal.py --tts edge --out .lemon/3shot   # 需 edge-tts>=7.3.0

产出：`final.mp4`、`subtitles.srt`、`delivery_manifest.json`，并打印 ffprobe 验证报告。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL_ROOT = HERE.parent.parent
sys.path.insert(0, str(SKILL_ROOT))

from renderplan.plan import build_plan, load_json  # noqa: E402
from renderplan import stages as ST  # noqa: E402
from renderplan.adapters import RehearsalVideoAdapter, SyntheticTtsAdapter  # noqa: E402
from renderplan import ffmpeg_pipeline as FP  # noqa: E402


def _build_tts(choice):
    if choice == "edge":
        from renderplan.tts_edge import EdgeTtsAdapter
        return EdgeTtsAdapter()
    return SyntheticTtsAdapter()


def main(argv=None):
    ap = argparse.ArgumentParser(description="3 镜零费演练（真实 FFmpeg 拼片，不触付费接口）")
    ap.add_argument("--tts", choices=["synthetic", "edge"], default="synthetic",
                    help="配音引擎：synthetic=FFmpeg 合成音（默认，零费）；edge=Edge-TTS 真配音（需 ≥7.3.0）")
    ap.add_argument("--out", default=".lemon/3shot", help="产物输出目录")
    ap.add_argument("--assemble-mode", default="ffmpeg", choices=["ffmpeg", "auto"],
                    help="合成引擎，默认强制 ffmpeg")
    ap.add_argument("--bgm", default=None, help="可选 BGM 音频")
    args = ap.parse_args(argv)

    if not FP.find_ffmpeg() or not FP.find_ffprobe():
        print("缺 ffmpeg/ffprobe：本演练需要真实 FFmpeg 拼片。请安装后重跑。", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = (Path.cwd() / out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    storyboard = load_json(HERE / "storyboard.json")
    dubbing = load_json(HERE / "dubbing.json")
    asset_ledger = load_json(HERE / "asset_ledger.json")
    plan = build_plan(storyboard, dubbing=dubbing, asset_ledger=asset_ledger)
    plan_path = out_dir / "render_plan.json"
    ST._write_json(plan_path, plan)
    print(f"[1/5] 已推导工单：{plan_path}（{len(plan['shots'])} 镜）")

    vres = ST.run_video_stage(plan, out_dir, RehearsalVideoAdapter())
    print(f"[2/5] video 状态={vres['status']} 成功={vres['succeeded']}")

    tres = ST.run_tts_stage(plan, out_dir, _build_tts(args.tts))
    print(f"[3/5] tts  状态={tres['status']} 成功={tres['succeeded']}")

    lres = ST.run_lipsync_stage(plan, mode="off", out_dir=out_dir)
    print(f"[4/5] lip-sync 状态={lres['status']}（默认 off，画内对白降级为画外音+字幕）")

    ares = ST.run_assemble_stage(plan, out_dir, assemble_mode=args.assemble_mode,
                                 bgm_path=args.bgm)
    print(f"[5/5] assemble 状态={ares['status']}：{ares['note']}")

    final_mp4 = out_dir / "final.mp4"
    if not final_mp4.is_file():
        print("未产出 final.mp4，演练失败。", file=sys.stderr)
        return 2

    info = FP.probe_media(final_mp4)
    loud = FP.measure_loudness(final_mp4)
    manifest = json.loads((out_dir / "delivery_manifest.json").read_text(encoding="utf-8"))
    print("\n===== ffprobe 验证报告 =====")
    print(f"final.mp4: {info['width']}x{info['height']} @ {info['fps']}fps, "
          f"pix_fmt={info['pix_fmt']}, 时长={info['duration']:.2f}s, "
          f"音轨={info['audio_sample_rate']}Hz/{info['audio_channels']}ch, "
          f"有视频={info['has_video']} 有音频={info['has_audio']}")
    print(f"实测响度：{loud['input_i']} LUFS（目标 -14 ± 1）")
    print("交付清单：")
    for a in manifest["artifacts"]:
        print(f"  - {a['path']}  {a['bytes']} bytes  sha256={a['sha256'][:16]}…")
    print(f"\n✅ 零费演练完成：{final_mp4}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
