# -*- coding: utf-8 -*-
"""agentskills.io 开放标准、插件市场清单与本机迁移去重回归测试。"""
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import cabinet_tools as ct  # noqa: E402
import sync_local as sl  # noqa: E402


def test_all_skills_conform_to_agentskills_standard():
    catalog = ct.load_catalog()
    for p in catalog["products"]:
        folder = ROOT / p["folder"]
        assert folder.parent.name == "skills", f"{p['id']} 应位于 skills/ 下"
        fm = ct.parse_frontmatter(folder / "SKILL.md")
        sname = fm["name"]
        assert folder.name == sname, f"目录名 {folder.name} != name {sname}"
        assert ct.KEBAB_RE.match(sname), f"非法 name: {sname}"
        extra = set(fm.keys()) - ct.ALLOWED_FRONTMATTER_KEYS
        assert not extra, f"{sname} 存在非标顶层字段：{extra}"
        compat = str(fm.get("compatibility") or "").strip()
        assert 0 < len(compat) <= 500, f"{sname} compatibility 缺失或超长"


def test_claude_plugin_marketplace_covers_all_products():
    mp = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    catalog = ct.load_catalog()
    names = {item["name"]: item for item in mp["plugins"]}
    for p in catalog["products"]:
        sname = p["skill_name"]
        assert sname in names, f"marketplace 缺少 {sname}"
        src = names[sname]["source"]
        assert src == f"./skills/{sname}"
        assert (ROOT / src[2:] / "SKILL.md").is_file()


def test_sync_local_deduplicates_old_chinese_dirs(tmp_path):
    # 模拟本机同时存在旧中文带版本号目录与待同步目录
    old_dir = tmp_path / "B站转录_v5.5.6"
    old_dir.mkdir()
    (old_dir / "SKILL.md").write_text(
        "---\nname: bilibili-transcript\ndescription: old\n---\n", encoding="utf-8"
    )
    unrelated = tmp_path / "other-custom-skill"
    unrelated.mkdir()
    (unrelated / "SKILL.md").write_text(
        "---\nname: other-custom-skill\ndescription: keep\n---\n", encoding="utf-8"
    )

    catalog = ct.load_catalog()
    plan = sl.build_plan(tmp_path, catalog["products"], {"bilibili-transcript"})
    assert len(plan["items"]) == 1
    assert [d.name for d in plan["items"][0]["obsolete_dirs"]] == ["B站转录_v5.5.6"]

    # 未 apply 时旧目录仍存在
    assert old_dir.exists()

    # apply 后删除旧目录、安装新目录、保留无关自定义技能，且 name 唯一
    res = sl.apply_plan(plan)
    assert res["duplicates"] == {}
    assert not old_dir.exists()
    assert (tmp_path / "bilibili-transcript" / "SKILL.md").is_file()
    assert (unrelated / "SKILL.md").is_file()
