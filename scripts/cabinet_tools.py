#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自制 Agent 技能柜 · 根级自动化校验与分发打包工具（stdlib + PyYAML）。

用法：
  python scripts/cabinet_tools.py check                      # 全仓一致性与契约体检
  python scripts/cabinet_tools.py status                     # 输出全部公开技能状态总览
  python scripts/cabinet_tools.py pack --all                 # 打包全部公开技能至 dist/
  python scripts/cabinet_tools.py pack --id lemon-thinking   # 打包指定单套技能至 dist/
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

try:
    import yaml
except ImportError:
    print("缺少 PyYAML，请先安装 PyYAML 后运行。", file=sys.stderr)
    sys.exit(2)

ROOT = Path(__file__).resolve().parent.parent
KEBAB_RE = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,63}$")
ALLOWED_FRONTMATTER_KEYS = {
    "name",
    "description",
    "license",
    "compatibility",
    "allowed-tools",
    "metadata",
}
MAX_DESC_CHARS = 280
MAX_TOTAL_DESC_CHARS = 2800
MAX_SKILL_MD_LINES = 300
SDO_WORKFLOW_RE = re.compile(r"依次执行|按顺序执行|第一步.*第二步|先[^。]{2,15}再[^。]{2,15}然后[^。]{2,15}最后")

# ---- 版本下限一致性门禁（防止文档再次写下 CI 未实测的旧下限）----
PY_DECL_RE = re.compile(r"Python\s*(≥|>=)\s*3\.(\d+)")
REQUIRES_PY_RE = re.compile(r'requires-python\s*=\s*">=3\.(\d+)"')
NODE_DECL_RE = re.compile(r"Node(\.js)?\s*(≥|>=)\s*(\d+)")
ENTRY_DOC_NAMES = ("SKILL.md", "INSTALL.md", "README.md", "QUICKSTART.md", "USAGE.md",
                   "pyproject.toml")
VERSION_FLOOR_SKIP = ("node_modules", "vendor", "package/", "third-party", "third_party",
                      "docs/验收", "changelog", "third_party_notices")

EXCLUDE_DIRS = {
    ".git",
    ".github",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "output",
    "state",
    ".db",
    ".lemon",
    ".logs",
}
EXCLUDE_FILES = {".env", ".DS_Store", "Thumbs.db"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".pyd"}
FIXED_ZIP_TIME = (2026, 11, 24, 0, 0, 0)


def load_catalog() -> dict:
    return json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))


def parse_frontmatter(skill_path: Path) -> dict:
    text = skill_path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise ValueError(f"{skill_path} 缺少 YAML frontmatter")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise ValueError(f"{skill_path} frontmatter 未闭合")
    data = yaml.safe_load(parts[1])
    if not isinstance(data, dict):
        raise ValueError(f"{skill_path} frontmatter 不是键值映射")
    return data


def extract_version(fm: dict) -> str | None:
    meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
    v = meta.get("version") or fm.get("version")
    return str(v).strip() if v is not None else None


def _ci_python_floor(ci_text: str) -> int | None:
    """从 ci.yml 取 CI 实测的最低 Python 次版本号（matrix 列表 + python-version 字面量）。"""
    minors: list[int] = []
    for m in re.finditer(r"python:\s*\[([^\]]*)\]", ci_text):
        minors += [int(x) for x in re.findall(r"[\"']?3\.(\d+)[\"']?", m.group(1))]
    for m in re.finditer(r"python-version:\s*[\"']?(\d+)\.(\d+)", ci_text):
        if m.group(1) == "3":
            minors.append(int(m.group(2)))
    return min(minors) if minors else None


def _ci_node_floor(ci_text: str) -> int | None:
    """从 ci.yml 取 CI 实测的最低 Node 主版本号。"""
    majors = [int(m.group(1)) for m in
              re.finditer(r"node-version:\s*[\"']?(\d+)", ci_text)]
    return min(majors) if majors else None


def _entry_doc_paths(root: Path) -> list[Path]:
    """入口文档集合：skills/* 及平铺技能目录六个入口文件 + 根 README + docs 起步/技能指南。"""
    paths: list[Path] = []
    scan_bases = []
    skills_root = root / "skills"
    if skills_root.is_dir():
        scan_bases.append(skills_root)
    scan_bases.append(root)
    for base in scan_bases:
        try:
            names = sorted(os.listdir(base))
        except OSError:
            names = []
        for name in names:
            if name.startswith(".") or name in EXCLUDE_DIRS or (base == root and name == "skills"):
                continue
            folder = base / name
            if not folder.is_dir():
                continue
            for file_name in ENTRY_DOC_NAMES:
                candidate = folder / file_name
                if candidate.is_file():
                    paths.append(candidate)
    for rel in ("README.md", "docs/getting-started.md"):
        candidate = root / rel
        if candidate.is_file():
            paths.append(candidate)
    skills_dir = root / "docs" / "skills"
    if skills_dir.is_dir():
        paths.extend(sorted(skills_dir.glob("*.md")))
    return paths


def find_version_floor_violations(root: Path, ci_text: str) -> list[str]:
    """检查入口文档声明的 Python/Node 下限是否低于 CI 实际实测的下限。

    返回中文错误列表；路径含 node_modules / vendor / 验收记录 / CHANGELOG 等一律跳过。
    """
    py_floor = _ci_python_floor(ci_text)
    node_floor = _ci_node_floor(ci_text)
    root = Path(root)
    violations: list[str] = []
    for path in _entry_doc_paths(root):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = path.as_posix()
        low = rel.casefold()
        if any(marker.casefold() in low for marker in VERSION_FLOOR_SKIP):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if py_floor is not None:
                for m in PY_DECL_RE.finditer(line):
                    minor = int(m.group(2))
                    if minor < py_floor:
                        violations.append(
                            f"[{rel}:{lineno}] 声明 Python ≥ 3.{minor}，"
                            f"但 CI 只实测 3.{py_floor} 起")
                for m in REQUIRES_PY_RE.finditer(line):
                    minor = int(m.group(1))
                    if minor < py_floor:
                        violations.append(
                            f"[{rel}:{lineno}] 声明 Python ≥ 3.{minor}，"
                            f"但 CI 只实测 3.{py_floor} 起")
            if node_floor is not None:
                for m in NODE_DECL_RE.finditer(line):
                    major = int(m.group(3))
                    if major < node_floor:
                        violations.append(
                            f"[{rel}:{lineno}] 声明 Node ≥ {major}，"
                            f"但 CI 只实测 {node_floor} 起")
    return violations


def cmd_check(_args: argparse.Namespace) -> int:
    catalog = load_catalog()
    products = catalog.get("products", [])
    errors: list[str] = []

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    ci_path = ROOT / ".github" / "workflows" / "ci.yml"
    ci_text = ci_path.read_text(encoding="utf-8") if ci_path.is_file() else ""
    total_desc_chars = 0

    for p in products:
        pid = p["id"]
        ver = p["version"]
        folder_name = p["folder"]
        folder = ROOT / folder_name
        if not folder.is_dir():
            errors.append(f"[{pid}] 目录不存在：{folder_name}")
            continue

        skill = folder / "SKILL.md"
        if not skill.is_file():
            errors.append(f"[{pid}] 缺少入口：{folder_name}/SKILL.md")
            continue

        try:
            fm = parse_frontmatter(skill)
        except Exception as exc:
            errors.append(f"[{pid}] SKILL.md frontmatter 解析失败：{exc}")
            continue

        sname = str(fm.get("name") or "").strip()
        if not KEBAB_RE.match(sname):
            errors.append(f"[{pid}] SKILL.md name 必须符合 agentskills.io 规范（小写字母/数字/单连字符，≤64字），实测：{sname!r}")

        if folder.name != sname:
            errors.append(f"[{pid}] 所在目录名 ({folder.name}) 必须与 SKILL.md name ({sname}) 完全一致")

        extra_top = sorted(k for k in fm.keys() if k not in ALLOWED_FRONTMATTER_KEYS)
        if extra_top:
            errors.append(f"[{pid}] SKILL.md frontmatter 含非标顶层字段（应移入 metadata）：{extra_top}")

        compat = str(fm.get("compatibility") or "").strip()
        if not compat:
            errors.append(f"[{pid}] SKILL.md frontmatter 缺少 compatibility 字段")
        elif len(compat) > 500:
            errors.append(f"[{pid}] SKILL.md compatibility 超过 500 字符上限（实测 {len(compat)}）")

        desc_str = str(fm.get("description") or "").strip()
        total_desc_chars += len(desc_str)
        if len(desc_str) > MAX_DESC_CHARS:
            errors.append(f"[{pid}] SKILL.md description 超长：{len(desc_str)} > {MAX_DESC_CHARS} 字")
        if SDO_WORKFLOW_RE.search(desc_str):
            errors.append(f"[{pid}] SKILL.md description 含多步流程重述（SDO 风险）")

        skill_lines = len(skill.read_text(encoding="utf-8").splitlines())
        if skill_lines > MAX_SKILL_MD_LINES:
            errors.append(f"[{pid}] SKILL.md 行数超限：{skill_lines} > {MAX_SKILL_MD_LINES} 行")

        ev_path = folder / "evals" / "evals.json"
        if not ev_path.is_file():
            errors.append(f"[{pid}] 缺少触发评测集：{folder_name}/evals/evals.json")
        else:
            try:
                ev = json.loads(ev_path.read_text(encoding="utf-8"))
                cases = ev.get("evals") or []
                pos_cnt = sum(1 for c in cases if c.get("should_trigger") is True)
                neg_cnt = sum(1 for c in cases if c.get("should_trigger") is False)
                if ev.get("skill_name") != sname or pos_cnt < 5 or neg_cnt < 5:
                    errors.append(f"[{pid}] evals.json 不合规（skill_name={ev.get('skill_name')}, 正例={pos_cnt}, 负例={neg_cnt}）")
            except Exception as exc:
                errors.append(f"[{pid}] evals.json 解析失败：{exc}")

        if "skill_name" in p and p["skill_name"] != sname:
            errors.append(f"[{pid}] catalog skill_name ({p['skill_name']}) != SKILL.md name ({sname})")

        sv = extract_version(fm)
        if sv != ver:
            errors.append(f"[{pid}] 版本不一致：catalog={ver} vs SKILL.md={sv}")

        for req_key in ("description", "author", "license"):
            if not str(fm.get(req_key) or (fm.get("metadata") or {}).get(req_key) or "").strip():
                errors.append(f"[{pid}] SKILL.md frontmatter 缺少字段：{req_key}")

        meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
        if not str(meta.get("display_name") or "").strip():
            errors.append(f"[{pid}] SKILL.md metadata 缺少 display_name")

        # License / third-party notice presence
        has_lic = (
            (folder / "LICENSE").is_file()
            or (folder / "LICENSE-PONYTAIL").is_file()
            or (folder / "package" / "THIRD_PARTY_NOTICES.md").is_file()
        )
        if not has_lic:
            errors.append(f"[{pid}] 缺少 LICENSE 或 THIRD_PARTY_NOTICES.md")

        # No stray nested .github/
        if (folder / ".github").exists():
            errors.append(f"[{pid}] 存在未清理的子 .github/ 目录")

        # README & docs guide check
        expected_link = f"{folder_name}/SKILL.md"
        if expected_link not in readme:
            errors.append(f"[{pid}] README.md 未链接到 {expected_link}")
        guide = ROOT / "docs" / "skills" / f"{pid}.md"
        if not guide.is_file():
            errors.append(f"[{pid}] 缺少中文使用指南 docs/skills/{pid}.md")

        # Root CI coverage
        if f'"{folder_name}"' not in ci_text:
            errors.append(f"[{pid}] 根 CI (.github/workflows/ci.yml) 未收录 {folder_name}")

    # 全仓常驻描述总预算控制
    if total_desc_chars > MAX_TOTAL_DESC_CHARS:
        errors.append(f"全仓 16 套 description 总字数 {total_desc_chars} 超过预算上限 {MAX_TOTAL_DESC_CHARS}")

    # 单源多发共享内核字节一致性校验（shared/manifest.json）
    shared_manifest = ROOT / "shared" / "manifest.json"
    if shared_manifest.is_file():
        try:
            sm_doc = json.loads(shared_manifest.read_text(encoding="utf-8"))
            for entry in sm_doc.get("entries", []):
                src = ROOT / entry["source"]
                if not src.is_file():
                    errors.append(f"[shared] 源文件缺失：{entry['source']}")
                    continue
                src_bytes = src.read_bytes()
                for tgt_rel in entry.get("targets", []):
                    tgt = ROOT / tgt_rel
                    if not tgt.is_file():
                        errors.append(f"[shared] 目标副本缺失：{tgt_rel}")
                    elif tgt.read_bytes() != src_bytes:
                        errors.append(
                            f"[shared] 副本偏离单源：{tgt_rel} != {entry['source']}"
                            f"（请改 shared/ 源文件后运行 python scripts/cabinet_tools.py sync-shared）"
                        )
        except Exception as exc:
            errors.append(f"[shared/manifest.json] 解析失败：{exc}")

    # 入口文档声明的 Python/Node 下限不得低于 CI 实际实测下限
    errors.extend(find_version_floor_violations(ROOT, ci_text))

    # Claude Code 插件市场清单校验
    mp_path = ROOT / ".claude-plugin" / "marketplace.json"
    if not mp_path.is_file():
        errors.append("缺少 .claude-plugin/marketplace.json")
    else:
        try:
            mp = json.loads(mp_path.read_text(encoding="utf-8"))
            mp_names = {item.get("name"): item for item in mp.get("plugins", [])}
            for p in products:
                sname = p.get("skill_name", p["id"])
                if sname not in mp_names:
                    errors.append(f"[{p['id']}] .claude-plugin/marketplace.json 未收录 {sname}")
                else:
                    src = str(mp_names[sname].get("source") or "")
                    if src.startswith("./") and not (ROOT / src[2:]).is_dir():
                        errors.append(f"[{p['id']}] marketplace.json source 目录不存在：{src}")
        except Exception as exc:
            errors.append(f".claude-plugin/marketplace.json 解析失败：{exc}")

    # 站内文档相对链接死链检查（README.md + PIPELINE.md + docs/skills/*.md）
    link_docs = [ROOT / "README.md", ROOT / "PIPELINE.md"] + sorted((ROOT / "docs" / "skills").glob("*.md"))
    for doc in link_docs:
        if not doc.is_file():
            continue
        text = doc.read_text(encoding="utf-8", errors="replace")
        for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)\s]*)?\)", text):
            if re.match(r"^(?:https?://|mailto:|#)", target):
                continue
            resolved = (doc.parent / target).resolve()
            if not resolved.exists():
                errors.append(f"[{doc.relative_to(ROOT).as_posix()}] 站内链接悬空：{target}")

    # Run schemas/contract_check.py
    cc = subprocess.run(
        [sys.executable, "-X", "utf8", str(ROOT / "schemas" / "contract_check.py")],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if cc.returncode != 0:
        errors.append(f"[schemas/contract_check.py] 契约门禁失败：\n{cc.stdout}\n{cc.stderr}")

    if errors:
        print(f"FAIL: 共发现 {len(errors)} 项问题：", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print(f"PASS: 全部 {len(products)} 套技能包元数据、文档导航、许可声明、CI 矩阵与跨技能契约 100% 对齐！")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    catalog = load_catalog()
    print(f"Cabinet Revision: {catalog.get('cabinet_revision')} | State: {catalog.get('state')}")
    print(f"{'ID':26s} {'VERSION':12s} {'SKILL_NAME':28s} {'FOLDER'}")
    print("-" * 100)
    for p in catalog.get("products", []):
        fm = parse_frontmatter(ROOT / p["folder"] / "SKILL.md")
        print(f"{p['id']:26s} {p['version']:12s} {str(fm.get('name', '-')):28s} {p['folder']}")
    return 0


def _should_exclude(rel_parts: tuple[str, ...], file_name: str, folder_name: str) -> bool:
    base_name = Path(folder_name).name
    for part in rel_parts[:-1]:
        if part in EXCLUDE_DIRS:
            # 保留 UMH 预置包内的只读目录结构
            if (base_name == "universal-memory-hub" or base_name.startswith("全局记忆UMH")) and part == "dist":
                continue
            return True
    if file_name in EXCLUDE_FILES:
        return True
    if any(file_name.endswith(suf) for suf in EXCLUDE_SUFFIXES):
        return True
    return False


def pack_product(product: dict, out_dir: Path) -> tuple[Path, str, int]:
    folder = ROOT / product["folder"]
    skill_dir_name = folder.name
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{skill_dir_name}.zip"
    count = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(folder.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(folder)
            if _should_exclude(rel.parts, path.name, product["folder"]):
                continue
            arcname = f"{skill_dir_name}/{rel.as_posix()}"
            info = zipfile.ZipInfo(arcname, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, path.read_bytes())
            count += 1
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    return zip_path, digest, count


def cmd_pack(args: argparse.Namespace) -> int:
    catalog = load_catalog()
    products = catalog.get("products", [])
    if args.id:
        targets = [p for p in products if p["id"] == args.id]
        if not targets:
            print(f"未找到技能 id: {args.id}", file=sys.stderr)
            return 2
    elif args.all:
        targets = products
    else:
        print("请指定 --all 或 --id <技能ID>", file=sys.stderr)
        return 2

    out_dir = Path(args.out) if Path(args.out).is_absolute() else (ROOT / args.out)
    sums: list[str] = []
    for p in targets:
        zp, sha, cnt = pack_product(p, out_dir)
        size_kb = zp.stat().st_size / 1024.0
        sums.append(f"{sha}  {zp.name}")
        print(f"  PACKED {zp.name:38s} | {cnt:4d} files | {size_kb:8.1f} KB | {sha[:12]}")

    sum_file = out_dir / "SHA256SUMS.txt"
    sum_file.write_text("\n".join(sums) + "\n", encoding="utf-8", newline="\n")
    print(f"完成：已输出 {len(targets)} 个干净分发包及校验清单 -> {sum_file}")
    return 0


def cmd_sync_shared(_args: argparse.Namespace) -> int:
    """将 shared/manifest.json 声明的单源共享内核逐字节同步至各技能包副本。"""
    manifest_path = ROOT / "shared" / "manifest.json"
    if not manifest_path.is_file():
        print("未找到 shared/manifest.json", file=sys.stderr)
        return 2
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    copied = 0
    for entry in doc.get("entries", []):
        src = ROOT / entry["source"]
        if not src.is_file():
            print(f"缺失源文件：{entry['source']}", file=sys.stderr)
            return 2
        raw = src.read_bytes()
        for tgt_rel in entry.get("targets", []):
            tgt = ROOT / tgt_rel
            tgt.parent.mkdir(parents=True, exist_ok=True)
            tgt.write_bytes(raw)
            copied += 1
            print(f"  SYNC {entry['source']} -> {tgt_rel}")
    print(f"完成：已同步 {copied} 份共享内核副本。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="自制 Agent 技能柜根级校验与分发打包工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="全仓元数据、许可、CI 矩阵与跨技能契约体检")
    sub.add_parser("status", help="输出全部公开技能状态总览")
    sub.add_parser("sync-shared", help="同步 shared/ 单源共享内核到各技能副本")

    p_pack = sub.add_parser("pack", help="生成干净可分发 ZIP 压缩包与 SHA256SUMS")
    p_pack.add_argument("--all", action="store_true", help="打包全部公开技能")
    p_pack.add_argument("--id", help="仅打包指定 catalog id")
    p_pack.add_argument("--out", default="dist", help="输出目录（默认 dist/）")

    args = parser.parse_args(argv)
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "sync-shared":
        return cmd_sync_shared(args)
    if args.cmd == "pack":
        return cmd_pack(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
