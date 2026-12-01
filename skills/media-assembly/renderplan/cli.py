"""命令行入口：
  python -m renderplan plan --storyboard S.json --out .lemon/render_plan.json
  python -m renderplan preview --plan .lemon/render_plan.json [--out preview.json]
  python -m renderplan run --plan .lemon/render_plan.json --stage video [--retry-failed] --out .lemon/run
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .plan import build_plan, load_json, StoryboardError
from .contract import ContractError, check_plan
from . import ledger as L
from . import stages as ST
from .adapters import (
    StubVideoAdapter, StubTtsAdapter, HttpVideoAdapter, HttpTtsAdapter,
    RehearsalVideoAdapter, SyntheticTtsAdapter,
)
from .preview import (
    BudgetConfirmationRequired, build_batch_preview, enforce_spend_gate,
    DEFAULT_BUDGET_CAP_CNY, DEFAULT_UNIT_COST_CNY,
)


def _eprint(msg):
    print(msg, file=sys.stderr)


def _load_plan_or_error(plan_path):
    """加载并校验工单；返回 (plan, None) 或 (None, exit_code)。纯中文错误。"""
    try:
        plan = load_json(plan_path)
    except FileNotFoundError:
        _eprint(f"找不到工单文件：{plan_path}（请先运行 plan 命令）")
        return None, 2
    except json.JSONDecodeError:
        _eprint(f"工单文件不是合法 JSON：{plan_path}")
        return None, 2
    try:
        check_plan(plan)
    except ContractError as exc:
        _eprint(f"工单不符合 render_plan 契约，已拒绝执行（文件：{plan_path}）：{exc}")
        return None, 2
    return plan, None


def _default_ledger(out_path):
    """文档命令是 `--out .lemon/run`：产物已在 .lemon 下就就近写，别再套一层。"""
    p = Path(out_path)
    for parent in p.parents:
        if parent.name == ".lemon":
            return parent / "run-ledger.jsonl"
    return p.parent / ".lemon" / "run-ledger.jsonl"


def cmd_plan(args):
    try:
        storyboard = load_json(args.storyboard)
    except FileNotFoundError:
        _eprint(f"找不到分镜文件：{args.storyboard}")
        return 2
    except json.JSONDecodeError:
        _eprint(f"分镜文件不是合法 JSON：{args.storyboard}")
        return 2
    dubbing = ledger = None
    try:
        if args.dubbing:
            dubbing = load_json(args.dubbing)
        if args.asset_ledger:
            ledger = load_json(args.asset_ledger)
    except FileNotFoundError as exc:
        _eprint(f"找不到输入文件：{exc}")
        return 2

    try:
        plan = build_plan(storyboard, dubbing=dubbing, asset_ledger=ledger)
    except StoryboardError as exc:
        _eprint(f"分镜不符合 storyboard 契约，已拒绝生成工单：{exc}")
        return 2

    out = Path(args.out)
    ST._write_json(args.out, plan)
    lp = Path(args.ledger) if args.ledger else _default_ledger(out)
    L.append(L.make_record(stage="plan", status="SUCCEEDED", succeeded=len(plan["shots"]),
                           failed=0, skipped=0, artifacts=[str(out)],
                           note=f"由 {os.path.basename(str(args.storyboard))} 推导 {len(plan['shots'])} 个镜头"),
               lp)
    print(f"已写出成片工单：{out}（{len(plan['shots'])} 个镜头）")
    return 0


def cmd_preview(args):
    """付费前批量预览：算逐镜估价、打印中文预览表，写出 preview.json。"""
    plan, code = _load_plan_or_error(args.plan)
    if plan is None:
        return code
    preview = build_batch_preview(plan, provider=args.provider,
                                  budget_cap_cny=args.budget_cap,
                                  unit_cost_cny=args.unit_cost_cny)
    print(preview["summary_text"])
    if args.out:
        ST._write_json(args.out, preview)
        print(f"已写出预览清单：{args.out}")
    return 0


_ACTIVE_ARGS = None


def _adapters():
    """默认离线桩；`--video-provider` / `--tts-provider` 显式选择，兼容旧 RENDER_USE_HTTP=1。

    零参签名保持不变（既有测试以 `lambda: (...)` monkeypatch 本函数）；
    所需 provider 从 `cmd_run` 预置的 `_ACTIVE_ARGS` 读取。
    """
    args = _ACTIVE_ARGS
    video_provider = getattr(args, "video_provider", None) if args else None
    tts_provider = getattr(args, "tts_provider", None) if args else None

    if video_provider is None:
        video_provider = "http" if os.environ.get("RENDER_USE_HTTP", "").strip() in {"1", "true", "yes"} else "stub"
    if tts_provider is None:
        tts_provider = "http" if os.environ.get("RENDER_USE_HTTP", "").strip() in {"1", "true", "yes"} else "stub"

    if video_provider == "http":
        video = HttpVideoAdapter()
    elif video_provider == "rehearsal":
        video = RehearsalVideoAdapter()
    elif video_provider == "minimax":
        from .video_minimax import MiniMaxHailuoVideoAdapter
        video = MiniMaxHailuoVideoAdapter()
    else:
        video = StubVideoAdapter()

    if tts_provider == "http":
        tts = HttpTtsAdapter()
    elif tts_provider == "edge":
        from .tts_edge import EdgeTtsAdapter
        tts = EdgeTtsAdapter()
    elif tts_provider == "synthetic":
        tts = SyntheticTtsAdapter()
    else:
        tts = StubTtsAdapter()
    return video, tts


def cmd_run(args):
    global _ACTIVE_ARGS
    _ACTIVE_ARGS = args
    plan, code = _load_plan_or_error(args.plan)
    if plan is None:
        return code

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    lp = Path(args.ledger) if args.ledger else _default_ledger(out_dir)
    stage = args.stage

    try:
        if stage == "video":
            provider = getattr(args, "video_provider", None)
            if provider == "minimax":
                preview = build_batch_preview(plan, provider="minimax",
                                              budget_cap_cny=args.budget_cap,
                                              unit_cost_cny=DEFAULT_UNIT_COST_CNY)
                try:
                    enforce_spend_gate(preview, confirmed=args.confirm_spend,
                                       allow_over_budget=args.allow_over_budget)
                except BudgetConfirmationRequired as exc:
                    _eprint(str(exc))
                    return 2
                from .video_minimax import MiniMaxHailuoVideoAdapter
                v = MiniMaxHailuoVideoAdapter(out_dir=out_dir)
            else:
                v, _ = _adapters()
            res = ST.run_video_stage(plan, out_dir, v, retry_failed=args.retry_failed, ledger_path=lp)
        elif stage == "tts":
            _, t = _adapters()
            thr = args.drift_threshold if args.drift_threshold is not None else ST.DEFAULT_TTS_DRIFT
            res = ST.run_tts_stage(plan, out_dir, t, threshold=thr, ledger_path=lp)
        elif stage == "assemble":
            res = ST.run_assemble_stage(plan, out_dir, ledger_path=lp,
                                        assemble_mode=args.assemble_mode,
                                        bgm_path=args.bgm,
                                        subtitle_font=args.subtitle_font)
        elif stage == "lip-sync":
            res = ST.run_lipsync_stage(plan, mode=args.lip_sync, out_dir=out_dir, ledger_path=lp)
        else:  # pragma: no cover - argparse 已限制
            _eprint(f"未知阶段：{stage}")
            return 2
    except ContractError as exc:
        # SC-01：阶段内的契约问题（脏断点等）同样收敛为纯中文错误 + exit 2，
        # 与 plan 侧 StoryboardError 同一口径。
        _eprint(f"断点状态不合法，已拒绝执行：{exc}")
        return 2

    print(f"[{stage}] 状态={res['status']} 成功={res.get('succeeded')} "
          f"失败={res.get('failed')} 跳过={res.get('skipped')}")
    if stage == "assemble" and res.get("jianying") == "NOT_RUN":
        print(f"[assemble] {res['note']}")
    status = res.get("status", "")
    if status == "SUCCEEDED":
        return 0
    if status == "FAILED":
        return 2
    if status in ("PARTIAL", "SKIPPED", "NOT_RUN"):
        return 1
    return 1


def build_parser():
    p = argparse.ArgumentParser(prog="renderplan", description="成片合成：分镜 → 工单 → 视频/配音/合成/口型")
    sub = p.add_subparsers(dest="cmd", required=True)

    pp = sub.add_parser("plan", help="由分镜推导逐镜工单")
    pp.add_argument("--storyboard", required=True)
    pp.add_argument("--dubbing", help="配音对齐单 json")
    pp.add_argument("--asset-ledger", help="投产包/资产总账 json")
    pp.add_argument("--out", required=True)
    pp.add_argument("--ledger", help="运行台账路径，默认 <out 同级>/.lemon/run-ledger.jsonl")
    pp.set_defaults(func=cmd_plan)

    pv = sub.add_parser("preview", help="付费前批量预览逐镜估价与预算上限")
    pv.add_argument("--plan", required=True)
    pv.add_argument("--provider", default="minimax", help="计价提供方，默认 minimax")
    pv.add_argument("--budget-cap", type=float, default=DEFAULT_BUDGET_CAP_CNY,
                    help=f"预算上限（元），默认 {DEFAULT_BUDGET_CAP_CNY}")
    pv.add_argument("--unit-cost-cny", type=float, default=DEFAULT_UNIT_COST_CNY,
                    help=f"单价（元/秒），默认 {DEFAULT_UNIT_COST_CNY}")
    pv.add_argument("--out", help="预览清单输出路径（JSON）")
    pv.set_defaults(func=cmd_preview)

    rp = sub.add_parser("run", help="按阶段执行")
    rp.add_argument("--plan", required=True)
    rp.add_argument("--stage", required=True,
                    choices=["video", "tts", "assemble", "lip-sync"])
    rp.add_argument("--out", required=True)
    rp.add_argument("--retry-failed", action="store_true", help="只重跑 failed_items.json 里的镜头")
    rp.add_argument("--lip-sync", default="off", choices=["off", "on"], help="口型同步模式，默认 off")
    rp.add_argument("--drift-threshold", type=float, default=None, help="TTS 时长漂移阈值（秒），默认 0.35")
    rp.add_argument("--video-provider", choices=["stub", "rehearsal", "http", "minimax"],
                    default=None, help="视频适配器；缺省读 RENDER_USE_HTTP")
    rp.add_argument("--tts-provider", choices=["stub", "http", "edge", "synthetic"],
                    default=None, help="配音适配器；synthetic 用 FFmpeg 生成真 48kHz WAV")
    rp.add_argument("--budget-cap", type=float, default=DEFAULT_BUDGET_CAP_CNY,
                    help=f"付费视频预算上限（元），默认 {DEFAULT_BUDGET_CAP_CNY}")
    rp.add_argument("--confirm-spend", action="store_true", help="已审阅预览、确认可付费")
    rp.add_argument("--allow-over-budget", action="store_true", help="显式允许超预算")
    rp.add_argument("--assemble-mode", default="auto",
                    choices=["auto", "ffmpeg", "jianying", "off"], help="合成引擎，默认 auto")
    rp.add_argument("--bgm", default=None, help="可选 BGM 音频：循环截齐并在人声出现时压低")
    rp.add_argument("--subtitle-font", default=None, help="可选中文字体路径（烧字幕用）")
    rp.add_argument("--ledger")
    rp.set_defaults(func=cmd_run)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)
