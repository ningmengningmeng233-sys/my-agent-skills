# -*- coding: utf-8 -*-
"""E-3：轻量档规模分流 + 20 篇固定样文回归 + SKILL.md 第 0/10 节口径。

三组断言：
1. 规模分流：≤3000 字非文件 → light；3001 字 / is_file / is_novel / is_batch → strict。
2. 20 篇固定中文样文：≥8 篇干净无 AI 味必须 NO-OP 原样返回；其余含常见模型腔样文，
   清理后数字/百分比/日期/英文专有名词/版本号改动数为 0，且不引入编造信息或假人味。
3. SKILL.md 必须包含「先定规模」「3,000」「轻量档」，且第 10 节不再声称「覆盖所有输出面」。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from light_mode import (  # noqa: E402
    LIGHT_MODE_MAX_CHARS,
    select_tier,
    verify_light_edit,
)

PKG_ROOT = Path(__file__).resolve().parents[1]

# ---- 样文：干净样文（无 AI 病灶，必须 NO-OP）------------------------------------
# 每篇都带数字/日期/专有名词/版本号，用于证明「NO-OP 之后这些 token 一个没动」。
CLEAN_SAMPLES = [
    "2024 年 3 月 15 日，团队在北京完成了 v2.1.0 的灰度发布，覆盖 37 台机器。",
    "他把背包放在门口，转身去厨房烧水。窗外的雨一直没停，路灯把水洼照成一片橙色。",
    "本季度营收 1,250 万元，同比增长 18%。华东区贡献 62%，主要由三相数据线拉动。",
    "报告依据 GB/T 19001-2016 编制，第 4.2 节引用了 ISO 9001 的条款编号。",
    "她在地铁口站了十分钟，手机电量还剩 12%，最后决定走回去，路程大约 2.3 公里。",
    "会议定在周四 14:30，会议室 B2，参会的有 AWS、GCP 和 Azure 三个云平台的负责人。",
    "这本书 2023 年 9 月首印 8,000 册，定价 68 元，作者在序言里提到写作用了 5 年。",
    "他试了三次才把螺丝拧进 M4 孔位，扭矩按手册控制在 2.5 N·m，前后一共花了半小时。",
]


# ---- 样文：含常见模型腔（清理后必须 0 事实改动、不引入假人味）-------------------
DIRTY_SAMPLES = [
    # (原文, 清理后)
    ("综上所述，该方案在 2024 年使成本下降 15%，值得推广。",
     "该方案在 2024 年使成本下降 15%。"),
    ("值得注意的是，API 延迟从 320ms 降到 180ms，提升了 44%。",
     "API 延迟从 320ms 降到 180ms，提升了 44%。"),
    ("总而言之，v3.2.1 版本修复了 12 个缺陷，覆盖 5 个模块。",
     "v3.2.1 版本修复了 12 个缺陷，覆盖 5 个模块。"),
    ("首先，我们需要在 6 月 30 日前完成迁移；其次，预算控制在 50 万元以内。",
     "需要在 6 月 30 日前完成迁移，预算控制在 50 万元以内。"),
    ("换句话说，Redis 的命中率只有 71%，而 PostgreSQL 的查询延迟是 8ms。",
     "Redis 的命中率只有 71%，PostgreSQL 的查询延迟是 8ms。"),
    ("不仅如此，Kubernetes 集群规模扩展到 240 个节点，增长了 33%。",
     "Kubernetes 集群规模扩展到 240 个节点，增长了 33%。"),
    ("不可否认，这次双十一销售额 5,600 万元，同比增长 21%。",
     "这次双十一销售额 5,600 万元，同比增长 21%。"),
    ("毋庸置疑，GPT-4o 在 2025-01-08 的评测中得分 92.5 分。",
     "GPT-4o 在 2025-01-08 的评测中得分 92.5 分。"),
    ("显而易见，团队用 3 周把 LT-9000 的良率从 88% 提到 96%。",
     "团队用 3 周把 LT-9000 的良率从 88% 提到 96%。"),
    ("与此同时，macOS 14 与 Windows 11 的用户占比分别为 27% 和 41%。",
     "macOS 14 与 Windows 11 的用户占比分别为 27% 和 41%。"),
    ("需要指出的是，本次重构涉及 Python 3.12 与 Node 22 两个运行时。",
     "本次重构涉及 Python 3.12 与 Node 22 两个运行时。"),
    ("让我们回顾一下：Q3 的 MAU 达到 1.8 亿，环比增长 9.6%。",
     "Q3 的 MAU 达到 1.8 亿，环比增长 9.6%。"),
]


# ---- 分流 ---------------------------------------------------------------------

def test_tier_light_for_short_non_file_text():
    assert select_tier("一段普通短文。") == "light"
    assert select_tier("字" * LIGHT_MODE_MAX_CHARS) == "light"


def test_tier_strict_for_oversize_text():
    assert select_tier("字" * (LIGHT_MODE_MAX_CHARS + 1)) == "strict"
    assert select_tier("字" * 3001) == "strict"


def test_tier_strict_for_file_novel_batch():
    assert select_tier("短", is_file=True) == "strict"
    assert select_tier("短", is_novel=True) == "strict"
    assert select_tier("短", is_batch=True) == "strict"
    # 短文本 + 非文件：仍为 light
    assert select_tier("短", is_file=False, is_novel=False, is_batch=False) == "light"


# ---- 干净样文：必须 NO-OP -----------------------------------------------------

@pytest.mark.parametrize("sample", CLEAN_SAMPLES)
def test_clean_samples_are_noop(sample):
    result = verify_light_edit(sample, sample)
    assert result["verdict"] == "NO-OP", result
    assert result["ok"] is True
    assert result["original_chars"] == result["edited_chars"]


def test_at_least_eight_clean_noop_samples():
    noop = [s for s in CLEAN_SAMPLES if verify_light_edit(s, s)["verdict"] == "NO-OP"]
    assert len(noop) >= 8, f"干净样文 NO-OP 数量不足：{len(noop)}"


# ---- 模型腔样文：清理后 0 事实改动 ---------------------------------------------

@pytest.mark.parametrize("original,edited", DIRTY_SAMPLES)
def test_dirty_cleanup_preserves_all_facts(original, edited):
    result = verify_light_edit(original, edited)
    assert result["verdict"] == "CLEANED", result
    assert result["ok"] is True
    for group in ("numbers", "percentages", "dates", "proper_nouns", "versions"):
        assert result["diff"][group]["missing"] == [], (group, result["diff"][group])
        assert result["diff"][group]["added"] == [], (group, result["diff"][group])
    # 不含新增假人味
    assert not any("虚假人味" in p for p in result["problems"]), result["problems"]


def test_all_samples_within_light_tier():
    for sample in list(CLEAN_SAMPLES) + [o for o, _ in DIRTY_SAMPLES]:
        assert select_tier(sample) == "light", sample


# ---- 护栏：编造数字 / 假人味 / 无病灶却改动 都必须判违规 ------------------------

def test_fabricated_number_is_violation():
    """原文无此数字、改写却新增 → 判违规（编造事实）。"""
    result = verify_light_edit("这季度增长了。", "这季度增长了 37%。")
    assert result["verdict"] == "VIOLATION"
    assert result["ok"] is False
    assert any("新增" in p for p in result["problems"])


def test_dropped_date_is_violation():
    result = verify_light_edit("会议定在 2026-09-23 上午。", "会议定在上午。")
    assert result["verdict"] == "VIOLATION"
    assert any("丢失" in p for p in result["problems"])


def test_fake_human_flavor_is_violation():
    result = verify_light_edit(
        "综上所述，这个方案可行。", "好家伙，这个方案属实是可行。")
    assert result["verdict"] == "VIOLATION"
    assert any("虚假人味" in p for p in result["problems"])


def test_edit_without_marker_is_violation():
    """原文没有可靠病灶却改动 → 应 NO-OP 原样返回。"""
    result = verify_light_edit("今天天气不错。", "今日天气很好。")
    assert result["verdict"] == "VIOLATION"
    assert any("NO-OP" in p for p in result["problems"])


def test_same_text_is_noop_verdict():
    result = verify_light_edit("今天天气不错。", "今天天气不错。")
    assert result["verdict"] == "NO-OP"


# ---- SKILL.md 第 0/10 节口径 --------------------------------------------------

def test_skill_md_has_tier_section_and_threshold():
    text = (PKG_ROOT / "SKILL.md").read_text(encoding="utf-8")
    for token in ("先定规模", "3,000", "轻量档", "严格档"):
        assert token in text, f"SKILL.md 缺少口径：{token}"


def test_skill_md_section10_no_longer_covers_all_outputs():
    text = (PKG_ROOT / "SKILL.md").read_text(encoding="utf-8")
    lines = text.splitlines()
    heading_idx = next(i for i, ln in enumerate(lines)
                       if ln.startswith("## 10.") and "v2 任务入口" in ln)
    section = "\n".join(lines[heading_idx:heading_idx + 3])
    assert "覆盖所有输出面" not in section, \
        f"第 10 节标题/正文仍声称「覆盖所有输出面」：{section!r}"
    assert "文件、整本与超 3,000 字长稿" in section, section
