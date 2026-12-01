#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机技能目录安全迁移与同步工具（默认 --dry-run 只读预览，加 --apply 才改磁盘）。

解决痛点：
  旧版中文带版本号目录（如 `B站转录_v5.5.6/`）与新版英文标准目录（`bilibili-transcript/`）
  同时存在客户端技能根目录时，会被识别成两个同名技能互相抢触发。

用法：
  python scripts/sync_local.py                                  # 默认扫描 ~/.gemini/config/skills（只读预览）
  python scripts/sync_local.py --target ~/.claude/skills        # 指定其他客户端技能目录
  python scripts/sync_local.py --apply                          # 执行：删同名旧目录、同步新目录并核验唯一性
  python scripts/sync_local.py --skill dramacraft --apply       # 仅迁移同步指定技能
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import cabinet_tools as ct  # noqa: E402


def _read_skill_name(folder: Path) -> str | None:
    sm = folder / "SKILL.md"
    if not sm.is_file():
        return None
    try:
        fm = ct.parse_frontmatter(sm)
    except Exception:
        return None
    name = str(fm.get("name") or "").strip()
    return name or None


def scan_target(target_dir: Path) -> dict[str, list[Path]]:
    """扫描目标目录一层子文件夹，按 SKILL.md 的 name 归类。"""
    by_name: dict[str, list[Path]] = {}
    if not target_dir.is_dir():
        return by_name
    for child in sorted(target_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        sname = _read_skill_name(child)
        if sname:
            by_name.setdefault(sname, []).append(child)
    return by_name


def build_plan(
    target_dir: Path,
    products: list[dict],
    only_skills: set[str] | None = None,
) -> dict:
    existing = scan_target(target_dir)
    selected = [
        p for p in products
        if not only_skills or p["skill_name"] in only_skills or p["id"] in only_skills
    ]
    plan_items = []
    for p in selected:
        sname = p["skill_name"]
        src = ROOT / p["folder"]
        dst = target_dir / sname
        matches = existing.get(sname, [])
        obsolete = [m for m in matches if m.resolve() != dst.resolve()]
        plan_items.append({
            "skill_name": sname,
            "version": p["version"],
            "src": src,
            "dst": dst,
            "obsolete_dirs": obsolete,
            "replace_existing": dst.exists(),
        })
    return {"target": target_dir, "items": plan_items}


def _copy_skill_clean(src: Path, dst: Path, folder_rel: str) -> int:
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    copied = 0
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        if ct._should_exclude(rel.parts, path.name, folder_rel):
            continue
        out_file = dst / rel
        out_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, out_file)
        copied += 1
    return copied


def apply_plan(plan: dict) -> dict:
    target_dir: Path = plan["target"]
    target_dir.mkdir(parents=True, exist_ok=True)
    removed: list[str] = []
    installed: list[str] = []
    for item in plan["items"]:
        for old_dir in item["obsolete_dirs"]:
            if old_dir.exists():
                shutil.rmtree(old_dir)
                removed.append(old_dir.name)
        rel_folder = str(item["src"].relative_to(ROOT).as_posix())
        _copy_skill_clean(item["src"], item["dst"], rel_folder)
        installed.append(item["skill_name"])

    after = scan_target(target_dir)
    duplicates = {
        item["skill_name"]: [d.name for d in after.get(item["skill_name"], [])]
        for item in plan["items"]
        if len(after.get(item["skill_name"], [])) != 1
    }
    return {"removed": removed, "installed": installed, "duplicates": duplicates}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安全迁移并同步本机技能目录（默认只读预览）")
    parser.add_argument(
        "--target",
        default=str(Path.home() / ".gemini" / "config" / "skills"),
        help="目标客户端技能目录（默认 ~/.gemini/config/skills）",
    )
    parser.add_argument(
        "--skill",
        action="append",
        help="仅同步指定英文技能名或 catalog id（可多次传入）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="真正执行删除同名旧目录与同步；不传时只读预览",
    )
    args = parser.parse_args(argv)

    catalog = ct.load_catalog()
    only = set(args.skill) if args.skill else None
    plan = build_plan(Path(args.target).expanduser(), catalog.get("products", []), only)

    total_obsolete = sum(len(i["obsolete_dirs"]) for i in plan["items"])
    print(f"目标技能目录：{plan['target']}")
    print(f"计划处理技能：{len(plan['items'])} 套 | 发现同名旧重复目录：{total_obsolete} 个")
    for item in plan["items"]:
        ob = ", ".join(d.name for d in item["obsolete_dirs"]) or "无"
        action = "覆盖更新" if item["replace_existing"] else "全新安装"
        print(f"  - {item['skill_name']:<26s} v{item['version']:<11s} [{action}]  待删旧目录: {ob}")

    if not args.apply:
        print("\n[只读预览] 未修改本机磁盘。确认无误后加 --apply 执行迁移。")
        return 0

    result = apply_plan(plan)
    print(f"\n已完成同步：{len(result['installed'])} 套；清理同名旧目录：{len(result['removed'])} 个。")
    if result["duplicates"]:
        print(f"ERROR: 同步后仍存在非唯一技能名：{json.dumps(result['duplicates'], ensure_ascii=False)}", file=sys.stderr)
        return 1
    print("PASS: 目标目录内所有已同步技能 name 均为唯一一份，无重复冲突。")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
