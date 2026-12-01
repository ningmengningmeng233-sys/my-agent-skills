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


def test_sync_local_backs_up_outside_and_preserves_runtime_data(tmp_path):
    """sync_local --apply 必须在 skills/ 外部备份旧目录，并无损迁入 .env/.db/state。"""
    import sync_local as sl  # noqa: E402

    skills_dir = tmp_path / "config" / "skills"
    old_dir = skills_dir / "抖音转录_v2.0.7"
    old_dir.mkdir(parents=True)
    (old_dir / "SKILL.md").write_text(
        "---\nname: douyin-auto-transcript\ndescription: legacy\n---\n",
        encoding="utf-8",
    )
    (old_dir / ".env").write_text("SECRET_DEMO=keep_me\n", encoding="utf-8")
    (old_dir / ".db").mkdir()
    (old_dir / ".db" / "transcripts.db").write_bytes(b"SQLITE_DEMO_BYTES")
    (old_dir / "state" / "logs").mkdir(parents=True)
    (old_dir / "state" / "logs" / "run.log").write_text("ok", encoding="utf-8")

    # 模拟 Windows 遗留空英文目录里的只读 .git/objects 文件
    ro_obj = skills_dir / "douyin-auto-transcript" / ".git" / "objects" / "01" / "abcdef"
    ro_obj.parent.mkdir(parents=True)
    ro_obj.write_bytes(b"readonly-git-obj")
    import os, stat  # noqa: E401, E402
    os.chmod(ro_obj, stat.S_IREAD)

    # 第三方无关技能绝不得被误删
    third_party = skills_dir / "my-other-skill"
    third_party.mkdir(parents=True)
    (third_party / "SKILL.md").write_text("---\nname: my-other-skill\n---\n", encoding="utf-8")

    catalog = ct.load_catalog()
    plan = sl.build_plan(skills_dir, catalog["products"], only_skills={"douyin-auto-transcript"})
    assert plan["items"][0]["preserve_runtime"] == [".env", ".db/", "state/"]

    res = sl.apply_plan(plan)
    assert not old_dir.exists()
    assert third_party.is_dir()
    assert res["duplicates"] == {}
    backup_dir = Path(res["backup_dir"])
    assert backup_dir.is_dir()
    assert skills_dir not in backup_dir.parents
    assert (backup_dir / "抖音转录_v2.0.7" / ".db" / "transcripts.db").read_bytes() == b"SQLITE_DEMO_BYTES"

    new_dir = skills_dir / "douyin-auto-transcript"
    assert (new_dir / ".env").read_text(encoding="utf-8") == "SECRET_DEMO=keep_me\n"
    assert (new_dir / ".db" / "transcripts.db").read_bytes() == b"SQLITE_DEMO_BYTES"
    assert (new_dir / "state" / "logs" / "run.log").read_text(encoding="utf-8") == "ok"
