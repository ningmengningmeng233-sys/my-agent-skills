# -*- coding: utf-8 -*-
"""全仓描述预算、防 SDO 流程重述与触发评测集（evals.json）回归门禁。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import cabinet_tools as ct  # noqa: E402
import eval_triggers as et  # noqa: E402


def test_all_descriptions_within_cabinet_budget_and_no_sdo():
    catalog = ct.load_catalog()
    total = 0
    for p in catalog["products"]:
        skill_md = ROOT / p["folder"] / "SKILL.md"
        lines = len(skill_md.read_text(encoding="utf-8").splitlines())
        assert lines <= ct.MAX_SKILL_MD_LINES, f"{p['id']} SKILL.md 超过 {ct.MAX_SKILL_MD_LINES} 行：{lines}"
        fm = ct.parse_frontmatter(skill_md)
        desc = str(fm.get("description") or "").strip()
        assert 40 <= len(desc) <= ct.MAX_DESC_CHARS, f"{p['id']} description 字数越界：{len(desc)}"
        assert not ct.SDO_WORKFLOW_RE.search(desc), f"{p['id']} description 含流程重述：{desc}"
        total += len(desc)
    assert total <= ct.MAX_TOTAL_DESC_CHARS, f"全仓 description 总字数 {total} > {ct.MAX_TOTAL_DESC_CHARS}"


def test_all_skills_have_valid_evals_and_offline_routing_beats_floor():
    catalog = ct.load_catalog()
    for p in catalog["products"]:
        ev_file = ROOT / p["folder"] / "evals" / "evals.json"
        assert ev_file.is_file(), f"缺少 {ev_file}"
        doc = json.loads(ev_file.read_text(encoding="utf-8"))
        assert doc["skill_name"] == p["skill_name"]
        cases = doc["evals"]
        assert sum(1 for c in cases if c["should_trigger"]) >= 5
        assert sum(1 for c in cases if not c["should_trigger"]) >= 5

    report = et.run_evaluation("offline")
    s = report["summary"]
    assert s["recall"] >= 0.90, f"全仓命中率跌破 90%：{s}"
    assert s["false_trigger_rate"] <= 0.10, f"全仓误触率高于 10%：{s}"
