#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""light_mode.py - 规模分流与轻量档保真自检（第 0 节轻量档的唯一实现）。

为什么单独成模块：SKILL.md 第 0 节要求对话内 ≤ 3,000 字非文件正文走「纯规则提示词
直接执行」（不调 Python、不装依赖、0 次前置确认），而文件 / 整本 / 批量 / 超长稿才走
v2 用户门。分流阈值与轻量档的四条红线（不编造事实、不制造虚假人味、数字与专有名词
改动为 0、没可靠病灶就 NO-OP）如果只写在提示词里，就没有任何可执行证据；这里把
它们落成纯标准库函数，供测试与宿主复核共用同一份口径。

本模块不读取任何文件、不联网、不导入第三方库：它只做字符串判定，所以轻量档调用它
时仍然是「纯本地、零依赖」。
"""
from __future__ import annotations

import re

# 轻量档规模上限（字符数）。超过即升严格档——阈值只在这里定义一次。
LIGHT_MODE_MAX_CHARS = 3000

TIERS = ("light", "strict")

# 常见模型腔/模板感病灶（轻量档判定「有没有可靠 AI 病灶」的最低依据）。
# 刻意保守：宁可判「没病灶 → NO-OP」，也不为了显得改过而强行动刀。
AI_MARKERS = (
    "综上所述", "总而言之", "总的来说", "值得注意的是", "值得一提的是",
    "首先，", "其次，", "最后，", "不仅如此", "换言之", "换句话说",
    "需要注意的是", "需要指出的是", "不可否认", "毋庸置疑", "显而易见",
    "在当今", "在这个", "随着", "让我们", "本文将", "总而言之",
    "一方面", "另一方面", "与此同时", "进一步来说", "从某种意义上讲",
)

# 虚假人味：原文没有、改写却新塞进来的热梗/俚语/方言填充。命中即判违规。
FAKE_HUMAN_MARKERS = (
    "yyds", "绝绝子", "栓Q", "u1s1", "666", "破防了", "拿捏", "真香",
    "老铁", "铁子", "整挺好", "芜湖", "好家伙", "家人们", "宝子们",
    "咱就是说", "谁懂啊", "属实是", "有一说一", "救命", "哈哈哈哈哈",
)

_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_PERCENT_RE = re.compile(r"\d+(?:\.\d+)?\s*[%％]|百分之[零一二三四五六七八九十百点]+")
_DATE_RE = re.compile(
    r"\d{4}\s*(?:[-/年]\s*\d{1,2}\s*(?:[-/月]\s*\d{1,2}\s*日?)?|\s*年)"
)
_VERSION_RE = re.compile(r"[vV]?\d+\.\d+(?:\.\d+)*")
# 英文专有名词/缩写/标识：连续 ASCII 词，至少含一个字母。
_PROPER_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]*")


def select_tier(text: str, *, is_file: bool = False, is_novel: bool = False,
                is_batch: bool = False) -> str:
    """按规模分流：文件 / 整本 / 批量 / > 3,000 字一律 strict，其余 light。"""
    if is_file or is_novel or is_batch:
        return "strict"
    if len(text or "") > LIGHT_MODE_MAX_CHARS:
        return "strict"
    return "light"


def _tokens(pattern: re.Pattern, text: str) -> list[str]:
    return [m.group(0).strip() for m in pattern.finditer(text or "")]


def _multiset_diff(original: list[str], edited: list[str]) -> tuple[list[str], list[str]]:
    """返回 (丢失, 新增)：按多重集比对，重复次数也算。"""
    from collections import Counter

    a, b = Counter(original), Counter(edited)
    missing = sorted((a - b).elements())
    added = sorted((b - a).elements())
    return missing, added


def _has_any(text: str, markers) -> bool:
    body = text or ""
    low = body.lower()
    return any(m.lower() in low for m in markers)


def _fake_human_added(original: str, edited: str) -> list[str]:
    low_o = (original or "").lower()
    low_e = (edited or "").lower()
    return [m for m in FAKE_HUMAN_MARKERS if m.lower() in low_e and m.lower() not in low_o]


def verify_light_edit(original: str, edited: str) -> dict:
    """轻量档改动保真自检。

    红线：数字、百分比、日期、英文专有名词/版本号改动数必须为 0；不得新增编造或
    虚假人味；原文没有可靠 AI 病灶时必须原样返回（NO-OP）。

    返回 dict：
      verdict    NO-OP（未改，合规）/ CLEANED（改动且全部保真检查通过）/ VIOLATION（违规）
      ok         verdict != "VIOLATION"
      problems   违规明细（中文，可直接回显）
      以及各 token 组的多重集差异（missing / added）。
    """
    original = original or ""
    edited = edited or ""
    changed = original != edited

    groups = {
        "numbers": (_tokens(_NUMBER_RE, original), _tokens(_NUMBER_RE, edited)),
        "percentages": (_tokens(_PERCENT_RE, original), _tokens(_PERCENT_RE, edited)),
        "dates": (_tokens(_DATE_RE, original), _tokens(_DATE_RE, edited)),
        "proper_nouns": (_tokens(_PROPER_RE, original), _tokens(_PROPER_RE, edited)),
        "versions": (_tokens(_VERSION_RE, original), _tokens(_VERSION_RE, edited)),
    }

    problems: list[str] = []
    diff: dict[str, dict[str, list[str]]] = {}
    for name, (orig_tokens, edit_tokens) in groups.items():
        missing, added = _multiset_diff(orig_tokens, edit_tokens)
        diff[name] = {"missing": missing, "added": added}
        if missing:
            problems.append(f"{name} 丢失：{missing}")
        if added:
            problems.append(f"{name} 新增（疑似编造）：{added}")

    fake = _fake_human_added(original, edited)
    if fake:
        problems.append(f"新增虚假人味标记：{fake}")

    marker_present = _has_any(original, AI_MARKERS)
    if changed and not marker_present:
        problems.append("原文没有可靠 AI 病灶却发生改动——应 NO-OP 原样返回")

    if problems:
        verdict = "VIOLATION"
    elif changed:
        verdict = "CLEANED"
    else:
        verdict = "NO-OP"

    return {
        "verdict": verdict,
        "ok": verdict != "VIOLATION",
        "changed": changed,
        "marker_present": marker_present,
        "original_chars": len(original),
        "edited_chars": len(edited),
        "problems": problems,
        "diff": diff,
    }


if __name__ == "__main__":
    import json
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    tier = select_tier("测试文本")
    print(json.dumps({"tier": tier, "tiers": list(TIERS),
                      "max_chars": LIGHT_MODE_MAX_CHARS}, ensure_ascii=False, indent=2))
