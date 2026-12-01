"""付费前批量预览 + 预算硬上限拦截（F-1）。

真实视频生成按镜头/时长计价，一旦自动提交就可能重复扣费。本模块在**发出任何付费请求之前**
先按工单算出逐镜估价，产出人类可读的中文预览表，并用 `enforce_spend_gate` 做两道门：

1. 未人工确认（`confirmed=False`）→ 一律抛 `BudgetConfirmationRequired`，不发出任何付费请求；
2. 即便人工确认，只要总估价超过预算上限且未显式 `allow_over_budget=True` → 仍硬停拒绝。

默认单价与上限是保守占位（`DEFAULT_UNIT_COST_CNY=0.80` 元/秒、`DEFAULT_BUDGET_CAP_CNY=5.0` 元），
调用方可用 `--unit-cost-cny` / `--budget-cap` 覆盖。
"""
from __future__ import annotations

DEFAULT_BUDGET_CAP_CNY = 5.0
DEFAULT_UNIT_COST_CNY = 0.80


class BudgetConfirmationRequired(RuntimeError):
    """付费请求前缺少人工确认或超预算：拒绝发出任何付费请求。"""


def _shot_duration(shot) -> float:
    dur = shot.get("duration")
    if not isinstance(dur, (int, float)) or isinstance(dur, bool) or dur < 0:
        return 0.0
    return float(dur)


def _shot_ref_images(shot):
    imgs = shot.get("ref_images")
    if isinstance(imgs, list):
        return list(imgs)
    single = shot.get("first_frame_image") or shot.get("ref_image")
    return [single] if single else []


def _estimate_cost(duration: float, unit_cost_cny: float) -> float:
    return round(max(duration, 0.0) * float(unit_cost_cny), 2)


def _format_summary(provider, shots, total, cap, unit, exceeds):
    lines = [f"付费视频生成预览（provider={provider}，单价 ¥{unit:.2f}/秒，预算上限 ¥{cap:.2f}）"]
    lines.append(f"{'镜号':<16}{'时长(秒)':<10}{'估价(元)':<10}提示词")
    for s in shots:
        prompt = (s["prompt"] or "").replace("\n", " ")
        if len(prompt) > 40:
            prompt = prompt[:40] + "…"
        lines.append(f"{s['shot_id']:<16}{s['duration']:<10.2f}{s['estimated_cost_cny']:<10.2f}{prompt}")
    lines.append(f"合计 {len(shots)} 镜，总估价 ¥{total:.2f}，预算上限 ¥{cap:.2f}")
    lines.append("⚠️ 总估价超出预算上限，需显式 --allow-over-budget 才可继续" if exceeds
                 else "✅ 总估价在上限内，但仍需人工 --confirm-spend 确认后才会发起付费请求")
    return "\n".join(lines)


def build_batch_preview(plan, *, provider="minimax",
                        budget_cap_cny=DEFAULT_BUDGET_CAP_CNY,
                        unit_cost_cny=DEFAULT_UNIT_COST_CNY) -> dict:
    """按工单逐镜估价，返回总量、逐镜明细与是否超预算，并附中文预览表。"""
    shots = plan.get("shots") or []
    cap = float(budget_cap_cny)
    unit = float(unit_cost_cny)
    rows = []
    total = 0.0
    for shot in shots:
        duration = _shot_duration(shot)
        cost = _estimate_cost(duration, unit)
        total += cost
        rows.append({
            "shot_id": shot.get("shot_id"),
            "duration": duration,
            "prompt": shot.get("prompt", ""),
            "ref_images": _shot_ref_images(shot),
            "resolution": shot.get("resolution") or "1080P",
            "estimated_cost_cny": cost,
        })
    total = round(total, 2)
    exceeds = total > cap
    return {
        "provider": provider,
        "shot_count": len(rows),
        "shots": rows,
        "total_estimated_cost_cny": total,
        "budget_cap_cny": cap,
        "unit_cost_cny": unit,
        "exceeds_budget": exceeds,
        "requires_confirmation": True,
        "summary_text": _format_summary(provider, rows, total, cap, unit, exceeds),
    }


def enforce_spend_gate(preview, *, confirmed=False, allow_over_budget=False) -> bool:
    """付费请求前的硬闸门：未确认一律拒绝；超预算且未显式放行也拒绝。"""
    total = float(preview.get("total_estimated_cost_cny", 0.0))
    cap = float(preview.get("budget_cap_cny", DEFAULT_BUDGET_CAP_CNY))
    if not confirmed:
        raise BudgetConfirmationRequired(
            f"付费视频生成需人工确认：本次预计 ¥{total:.2f}（预算上限 ¥{cap:.2f}）。"
            "请先审阅预览表，确认后加 --confirm-spend 再重跑；未确认前不发出任何付费请求。")
    if total > cap and not allow_over_budget:
        raise BudgetConfirmationRequired(
            f"总估价 ¥{total:.2f} 超过预算上限 ¥{cap:.2f}，已硬停拒绝付费请求。"
            "如确需超预算，请显式加 --allow-over-budget 重跑。")
    return True
