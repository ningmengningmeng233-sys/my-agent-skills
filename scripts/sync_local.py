#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机技能目录安全迁移与同步工具（默认只读预览，加 --apply 才改磁盘）。

安全保障：
  1. 清理同名旧重复目录（如 `B站转录_v5.5.6/`）与覆盖现有目录前，
     自动全量备份至目标目录外部的 `<target.parent>/.skills_backup/<时间戳>/`
     （绝不放在 skills/ 内部，避免被客户端二次加载）。
  2. 自动无损迁入旧目录里的个人运行配置与数据（`.env`、`.env.local`、`.db/`、
     `.venv/`、`venv/`、`state/`、`output/`、`outputs/`），只迁移不覆盖新版代码。
  3. 仅处理 `catalog.json` 登记的 16 套技能，绝不碰你装在本机的其他第三方技能。

用法：
  python scripts/sync_local.py                                  # 默认扫描 ~/.gemini/config/skills（只读预览）
  python scripts/sync_local.py --target ~/.claude/skills        # 指定其他客户端技能目录
  python scripts/sync_local.py --apply                          # 执行：先外部备份、保留个人数据、同步新目录并核验唯一性
  python scripts/sync_local.py --skill dramacraft --apply       # 仅迁移同步指定技能
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import cabinet_tools as ct  # noqa: E402

# 迁移时自动保留的用户本地运行配置与数据（顶层名）
PRESERVE_RUNTIME_ENTRIES = (
    ".env",
    ".env.local",
    ".db",
    ".venv",
    "venv",
    "state",
    "output",
    "outputs",
)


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


def _detect_runtime_entries(folder: Path) -> list[str]:
    if not folder.is_dir():
        return []
    found: list[str] = []
    for name in PRESERVE_RUNTIME_ENTRIES:
        p = folder / name
        if p.is_file():
            found.append(name)
        elif p.is_dir() and any(p.rglob("*")):
            found.append(f"{name}/")
    return found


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
        runtime_hits: list[str] = []
        for candidate in [*obsolete, dst]:
            for item in _detect_runtime_entries(candidate):
                if item not in runtime_hits:
                    runtime_hits.append(item)
        plan_items.append({
            "skill_name": sname,
            "version": p["version"],
            "src": src,
            "dst": dst,
            "obsolete_dirs": obsolete,
            "replace_existing": dst.exists(),
            "preserve_runtime": runtime_hits,
        })
    return {"target": target_dir, "items": plan_items}


def _on_rmtree_error(func, path, _exc) -> None:
    """Windows 下清理只读文件（如遗留 .git/objects/*）时先去只读属性再删。"""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except Exception:
        raise


def _rmtree_force(path: Path) -> None:
    shutil.rmtree(path, onexc=_on_rmtree_error)


def _copy_skill_clean(src: Path, dst: Path, folder_rel: str) -> int:
    if dst.exists():
        _rmtree_force(dst)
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


def _backup_dir(src: Path, backup_root: Path) -> Path | None:
    """将非空目录完整备份至 backup_root/<name>（不碰空目录）。"""
    if not src.exists():
        return None
    if not any(src.iterdir()):
        return None
    backup_root.mkdir(parents=True, exist_ok=True)
    dest = backup_root / src.name
    if dest.exists():
        suffix = 1
        while (backup_root / f"{src.name}_{suffix}").exists():
            suffix += 1
        dest = backup_root / f"{src.name}_{suffix}"
    shutil.copytree(src, dest, symlinks=True)
    return dest


def _restore_runtime_entries(backup_dirs: list[Path], dst: Path) -> list[str]:
    """把备份旧目录中的个人配置与数据无损迁入新目录（不覆盖仓库自带代码）。"""
    restored: list[str] = []
    for bdir in backup_dirs:
        if not bdir or not bdir.is_dir():
            continue
        for name in PRESERVE_RUNTIME_ENTRIES:
            src_item = bdir / name
            dst_item = dst / name
            if src_item.is_file():
                if not dst_item.exists():
                    shutil.copy2(src_item, dst_item)
                    restored.append(name)
            elif src_item.is_dir() and any(src_item.rglob("*")):
                shutil.copytree(src_item, dst_item, dirs_exist_ok=True)
                restored.append(f"{name}/")
    return sorted(set(restored))


def apply_plan(plan: dict, *, backup_root: Path | None = None) -> dict:
    target_dir: Path = plan["target"]
    target_dir.mkdir(parents=True, exist_ok=True)
    if backup_root is None:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_root = target_dir.parent / ".skills_backup" / stamp

    removed: list[str] = []
    installed: list[str] = []
    backed_up: list[str] = []
    preserved_map: dict[str, list[str]] = {}

    for item in plan["items"]:
        item_backups: list[Path] = []
        for old_dir in item["obsolete_dirs"]:
            if old_dir.exists():
                b = _backup_dir(old_dir, backup_root)
                if b is not None:
                    item_backups.append(b)
                    backed_up.append(old_dir.name)
                _rmtree_force(old_dir)
                removed.append(old_dir.name)

        if item["dst"].exists():
            b = _backup_dir(item["dst"], backup_root)
            if b is not None:
                item_backups.append(b)
                backed_up.append(item["dst"].name)

        rel_folder = str(item["src"].relative_to(ROOT).as_posix())
        _copy_skill_clean(item["src"], item["dst"], rel_folder)
        restored = _restore_runtime_entries(item_backups, item["dst"])
        if restored:
            preserved_map[item["skill_name"]] = restored
        installed.append(item["skill_name"])

    after = scan_target(target_dir)
    duplicates = {
        item["skill_name"]: [d.name for d in after.get(item["skill_name"], [])]
        for item in plan["items"]
        if len(after.get(item["skill_name"], [])) != 1
    }
    return {
        "removed": removed,
        "installed": installed,
        "backed_up": backed_up,
        "backup_dir": str(backup_root) if backed_up else "",
        "preserved_runtime": preserved_map,
        "duplicates": duplicates,
    }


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
        help="真正执行：先自动外部备份、无损迁移个人数据、同步新目录并核验唯一性",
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
        rt = f" | 自动保留: {', '.join(item['preserve_runtime'])}" if item["preserve_runtime"] else ""
        print(f"  - {item['skill_name']:<26s} v{item['version']:<11s} [{action}]  旧目录: {ob}{rt}")

    if not args.apply:
        print("\n[只读预览] 未修改本机磁盘。确认无误后加 --apply 执行迁移（执行前会自动外部备份）。")
        return 0

    result = apply_plan(plan)
    print(f"\n已完成同步：{len(result['installed'])} 套；清理同名旧目录：{len(result['removed'])} 个。")
    if result["backup_dir"]:
        print(f"已自动备份 {len(result['backed_up'])} 个旧目录至：{result['backup_dir']}")
    if result["preserved_runtime"]:
        print("已无损迁入个人运行文件：")
        for sname, entries in sorted(result["preserved_runtime"].items()):
            print(f"  - {sname}: {', '.join(entries)}")
    if result["duplicates"]:
        print(f"ERROR: 同步后仍存在非唯一技能名：{json.dumps(result['duplicates'], ensure_ascii=False)}", file=sys.stderr)
        return 1
    print("PASS: 目标目录内所有已同步技能 name 均为唯一一份，无重复冲突。")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
