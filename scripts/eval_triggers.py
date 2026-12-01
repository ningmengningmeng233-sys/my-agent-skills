#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""16 套技能触发评测集（evals/evals.json）自动化评测器。

支持两种模式：
  1. --mode offline（默认，零成本、确定性、可进 CI）：
     把全仓 16 套技能的 description 放进同一竞争池，基于中文/英文触发词与「不适用」
     排除词做 16 路竞争路由，输出每套的命中率（Recall）、误触率（False Trigger Rate）
     以及兄弟技能抢活明细。
  2. --mode llm（需配置 OPENAI_API_KEY / --base-url / --model）：
     模拟真实宿主，把全部 16 套 name + description 注入独立零上下文请求，
     让大模型在 16 个技能或 NONE 中做路由选择，用于跨模型（快模型 + 强模型）抽样复核。

用法：
  python scripts/eval_triggers.py --out docs/trigger-eval-report.json
  python scripts/eval_triggers.py --compare docs/trigger-eval-baseline.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import cabinet_tools as ct  # noqa: E402

STOP_TERMS = {
    "使用", "技能", "本技能", "用户", "要求", "处理", "支持", "提供", "生成",
    "进行", "执行", "自动", "本地", "文件", "内容", "任务", "工具", "模式",
    "方法", "系统", "问题", "普通", "常规", "通用", "相关", "其他", "以及",
    "或者", "需要", "不要", "不归", "不得", "不触发", "不适用", "当用户",
    "同样适用", "同样触发", "触发词", "症状", "输出", "独立", "功能", "操作",
}


def _extract_phrases(text: str) -> list[str]:
    """从 description 正向部分抽取引号内触发词、英文标识及中文实词短语。"""
    quoted = re.findall(r"[「『“\"]([^」』”\"]{2,24})[」』”\"]", text)
    english = re.findall(r"[A-Za-z][A-Za-z0-9_./-]{1,28}", text)
    # 去掉标点拆出中文片段
    zh_chunks = re.findall(r"[\u4e00-\u9fff]{2,14}", text)
    phrases: list[str] = []
    seen = set()
    for p in quoted + english + zh_chunks:
        key = p.strip().lower()
        if len(key) < 2 or key in STOP_TERMS or key in seen:
            continue
        seen.add(key)
        phrases.append(p.strip())
    return phrases


def _split_pos_neg(desc: str) -> tuple[str, str]:
    m = re.search(r"(?:不适用：|不要仅因|不触发[：:]|普通润色.*不应隐式触发|没有索引来源.*不触发|Claude 原生兼容性)", desc)
    if not m:
        return desc, ""
    return desc[:m.start()], desc[m.start():]


def _score_skill_offline(prompt: str, skill_name: str, display_name: str, desc: str) -> float:
    pos_text, neg_text = _split_pos_neg(desc)
    p_low = prompt.lower()

    # 显式点名机器 ID 或中文显示名，强命中
    score = 0.0
    if skill_name.lower() in p_low:
        score += 12.0
    if display_name and len(display_name) >= 2 and display_name.lower() in p_low:
        score += 9.0

    # 引号内高权重具体触发词
    for q in re.findall(r"[「『“\"]([^」』”\"]{2,24})[」』”\"]", pos_text):
        ql = q.strip().lower()
        if len(ql) >= 2 and ql in p_low:
            score += 4.5 + min(len(ql), 8) * 0.25

    # 正向领域词与英文标识（含 2~4 字子词滑窗）
    pos_phrases = _extract_phrases(pos_text)
    matched_tokens = set()
    for ph in pos_phrases:
        pl = ph.lower()
        if pl in p_low and pl not in matched_tokens:
            matched_tokens.add(pl)
            score += 2.2 + min(len(pl), 6) * 0.2
        elif re.fullmatch(r"[\u4e00-\u9fff]{4,14}", ph):
            # 对较长中文短语抽 2~4 字关键子串，提升口语表达召回
            for n in (4, 3, 2):
                for i in range(0, len(ph) - n + 1):
                    sub = ph[i:i + n]
                    if sub in STOP_TERMS or sub in matched_tokens:
                        continue
                    if sub in prompt:
                        matched_tokens.add(sub)
                        score += 0.65 * n

    # 负向排除句惩罚：命中明确排除边界时大幅扣分
    if neg_text:
        neg_phrases = _extract_phrases(neg_text)
        neg_hits = 0
        for np in neg_phrases:
            npl = np.lower()
            if len(npl) >= 2 and npl in p_low:
                neg_hits += 1
        # 对被括号指名的“归 XX 技能”降低本技能得分
        if neg_hits >= 2:
            score -= min(neg_hits * 2.2, 8.0)

    return round(score, 3)


def route_offline(prompt: str, catalog_skills: list[dict], threshold: float = 3.2) -> tuple[str | None, list[tuple[str, float]]]:
    scored = [
        (s["name"], _score_skill_offline(prompt, s["name"], s["display_name"], s["description"]))
        for s in catalog_skills
    ]
    scored.sort(key=lambda x: x[1], reverse=True)
    top_name, top_score = scored[0]
    if top_score < threshold:
        return None, scored[:3]
    return top_name, scored[:3]


def route_llm(prompt: str, catalog_skills: list[dict], base_url: str, api_key: str, model: str) -> str | None:
    menu = "\n".join(f"- {s['name']}: {s['description']}" for s in catalog_skills)
    sys_msg = (
        "你是技能路由器。根据用户请求从以下技能目录中选择最匹配的一个技能名；"
        "如果没有任何技能适用，输出 NONE。只输出技能名或 NONE，不要解释。\n\n"
        + menu
    )
    payload = json.dumps({
        "model": model,
        "temperature": 0,
        "max_tokens": 32,
        "messages": [
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": prompt},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    raw = (data["choices"][0]["message"]["content"] or "").strip()
    valid = {s["name"] for s in catalog_skills}
    for token in re.findall(r"[a-z0-9-]+|NONE", raw):
        if token == "NONE":
            return None
        if token in valid:
            return token
    return None


def load_skills_and_evals() -> tuple[list[dict], dict[str, list[dict]]]:
    catalog = ct.load_catalog()
    skills: list[dict] = []
    evals_by_skill: dict[str, list[dict]] = {}
    for p in sorted(catalog["products"], key=lambda x: x["skill_name"]):
        folder = ROOT / p["folder"]
        fm = ct.parse_frontmatter(folder / "SKILL.md")
        sname = fm["name"]
        skills.append({
            "name": sname,
            "display_name": str((fm.get("metadata") or {}).get("display_name") or ""),
            "description": str(fm["description"]).strip(),
            "desc_chars": len(str(fm["description"]).strip()),
        })
        ev_file = folder / "evals" / "evals.json"
        if ev_file.is_file():
            ev_doc = json.loads(ev_file.read_text(encoding="utf-8"))
            evals_by_skill[sname] = ev_doc.get("evals", [])
        else:
            evals_by_skill[sname] = []
    return skills, evals_by_skill


def run_evaluation(mode: str, base_url: str = "", api_key: str = "", model: str = "") -> dict:
    skills, evals_by_skill = load_skills_and_evals()
    per_skill = []
    tot_tp = tot_fn = tot_fp = tot_tn = 0

    for s in skills:
        sname = s["name"]
        cases = evals_by_skill.get(sname, [])
        tp = fn = fp = tn = 0
        misses = []
        false_pos = []
        for c in cases:
            prompt = c["prompt"]
            should = bool(c["should_trigger"])
            if mode == "llm":
                picked = route_llm(prompt, skills, base_url, api_key, model)
                top3 = [(picked or "NONE", 1.0)]
            else:
                picked, top3 = route_offline(prompt, skills)
            triggered = (picked == sname)
            if should and triggered:
                tp += 1
            elif should and not triggered:
                fn += 1
                misses.append({"prompt": prompt, "picked": picked, "top3": top3})
            elif not should and triggered:
                fp += 1
                false_pos.append({"prompt": prompt, "picked": picked, "top3": top3})
            else:
                tn += 1

        tot_tp += tp; tot_fn += fn; tot_fp += fp; tot_tn += tn
        pos_total = tp + fn
        neg_total = fp + tn
        per_skill.append({
            "skill": sname,
            "desc_chars": s["desc_chars"],
            "cases": len(cases),
            "tp": tp,
            "fn": fn,
            "fp": fp,
            "tn": tn,
            "recall": round(tp / pos_total, 4) if pos_total else 0.0,
            "false_trigger_rate": round(fp / neg_total, 4) if neg_total else 0.0,
            "accuracy": round((tp + tn) / len(cases), 4) if cases else 0.0,
            "misses": misses,
            "false_positives": false_pos,
        })

    total_cases = tot_tp + tot_fn + tot_fp + tot_tn
    summary = {
        "mode": mode,
        "total_skills": len(skills),
        "total_desc_chars": sum(s["desc_chars"] for s in skills),
        "total_cases": total_cases,
        "tp": tot_tp,
        "fn": tot_fn,
        "fp": tot_fp,
        "tn": tot_tn,
        "recall": round(tot_tp / (tot_tp + tot_fn), 4) if (tot_tp + tot_fn) else 0.0,
        "false_trigger_rate": round(tot_fp / (tot_fp + tot_tn), 4) if (tot_fp + tot_tn) else 0.0,
        "accuracy": round((tot_tp + tot_tn) / total_cases, 4) if total_cases else 0.0,
    }
    return {"summary": summary, "per_skill": per_skill}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="16 套技能触发评测器")
    parser.add_argument("--mode", choices=("offline", "llm"), default="offline")
    parser.add_argument("--out", help="将详细评测结果写入 JSON 文件")
    parser.add_argument("--compare", help="与基线 JSON 文件对比")
    parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", ""))
    parser.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""))
    parser.add_argument("--model", default=os.environ.get("EVAL_MODEL", ""))
    args = parser.parse_args(argv)

    if args.mode == "llm" and (not args.base_url or not args.api_key or not args.model):
        print("LLM 模式需要提供 --base-url、--api-key、--model（或对应环境变量）。", file=sys.stderr)
        return 2

    report = run_evaluation(args.mode, args.base_url, args.api_key, args.model)
    s = report["summary"]
    print(
        f"[{s['mode']}] 技能={s['total_skills']} | 描述总字数={s['total_desc_chars']} | "
        f"用例={s['total_cases']} | 命中率={s['recall']*100:.1f}% ({s['tp']}/{s['tp']+s['fn']}) | "
        f"误触率={s['false_trigger_rate']*100:.1f}% ({s['fp']}/{s['fp']+s['tn']}) | "
        f"总准确率={s['accuracy']*100:.1f}%"
    )
    for item in report["per_skill"]:
        flag = "" if (item["fn"] == 0 and item["fp"] == 0) else f"  [漏={item['fn']} 误={item['fp']}]"
        print(
            f"  {item['skill']:<28s} 字数={item['desc_chars']:>3d}  "
            f"命中={item['tp']}/{item['tp']+item['fn']}  误触={item['fp']}/{item['fp']+item['tn']}{flag}"
        )

    if args.out:
        out_p = Path(args.out) if Path(args.out).is_absolute() else (ROOT / args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"评测报告已写出：{out_p}")

    if args.compare:
        base_p = Path(args.compare) if Path(args.compare).is_absolute() else (ROOT / args.compare)
        base = json.loads(base_p.read_text(encoding="utf-8"))["summary"]
        print(
            f"\n对比基线：描述字数 {base['total_desc_chars']} → {s['total_desc_chars']} "
            f"({s['total_desc_chars']-base['total_desc_chars']:+d}) | "
            f"命中率 {base['recall']*100:.1f}% → {s['recall']*100:.1f}% | "
            f"误触率 {base['false_trigger_rate']*100:.1f}% → {s['false_trigger_rate']*100:.1f}% | "
            f"准确率 {base['accuracy']*100:.1f}% → {s['accuracy']*100:.1f}%"
        )
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
