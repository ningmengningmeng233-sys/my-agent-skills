#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全仓指标与 README 质量看板自动生成脚本（仅标准库）：写出 docs/metrics.json，
并可通过 ``--sync-readme`` 同步 README.md 中 ``<!-- AUTO-METRICS:START/END -->`` 区块。

口径：
- 技能清单取自 catalog.json 的 products；
- description_chars：SKILL.md frontmatter 里 description 的字符数（优先 PyYAML，缺失时简单解析）；
- py_files / py_lines：非测试 .py 文件（路径含 test、或位于 测试/ _审查测试/ 目录的算测试）；
- test_functions：Python 测试文件里匹配 ``^\\s*def test_`` 的个数；
- js_test_cases：Node 测试文件（``*.test.mjs`` / ``*.test.js``）里匹配 ``^\\s*test\\(`` 的个数；
- git_tracked_files / package_bytes：``git ls-files`` 统计全部被 Git 追踪的文件（含 node_modules，
  用来衡量仓库瘦身）；
- core_branch_coverage / last_real_verification：来自 ``docs/verification-ledger.json`` 的实测登记。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_PARTS = {"__pycache__", ".pytest_cache", "node_modules", ".venv"}
TEST_FUNC_RE = re.compile(r"^\s*def test_")
JS_TEST_RE = re.compile(r"^\s*test\(")
OUT_PATH = ROOT / "docs" / "metrics.json"
LEDGER_PATH = ROOT / "docs" / "verification-ledger.json"
README_PATH = ROOT / "README.md"
START_MARKER = "<!-- AUTO-METRICS:START -->"
END_MARKER = "<!-- AUTO-METRICS:END -->"


def _git_ls(folder: str) -> list[str]:
    """git ls-files -z <folder>：返回相对仓库根的追踪文件路径；失败时回退磁盘遍历。"""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--", folder],
            cwd=str(ROOT), capture_output=True,
        )
        if proc.returncode == 0:
            return [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]
    except OSError:
        pass
    return []


def _rel_ok(rel_posix: str) -> bool:
    return not any(part in EXCLUDE_PARTS for part in rel_posix.split("/"))


def _is_test_file(rel: Path) -> bool:
    low = rel.as_posix().casefold()
    if "test" in low:
        return True
    return any(part in ("测试", "_审查测试") for part in rel.parts[:-1])


def _count_lines(path: Path) -> int:
    try:
        return len(path.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return 0


def _frontmatter_block(text: str) -> str | None:
    if not text.startswith("---"):
        return None
    parts = text.split("---", 2)
    return parts[1] if len(parts) >= 3 else None


def _fallback_description(block: str) -> str:
    lines = block.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^description:\s*(.*)$", line)
        if not m:
            continue
        value = m.group(1).strip()
        if value in ("|", ">", "|-", ">-", "|+", ">+"):
            body = []
            for follow in lines[i + 1:]:
                if follow.strip() and not follow.startswith((" ", "\t")):
                    break
                body.append(follow)
            if value.startswith(">"):
                return " ".join(b.strip() for b in body).strip()
            return "\n".join(b.strip() for b in body).strip()
        return value.strip("\"'")
    return ""


def _parse_frontmatter(skill_path: Path) -> dict:
    try:
        text = skill_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    block = _frontmatter_block(text)
    if block is None:
        return {}
    try:
        import yaml
        data = yaml.safe_load(block)
        if isinstance(data, dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"description": _fallback_description(block)}


def description_chars(skill_path: Path) -> int:
    data = _parse_frontmatter(skill_path)
    desc = data.get("description")
    return len(desc) if isinstance(desc, str) else 0


def _load_ledger() -> dict:
    if not LEDGER_PATH.is_file():
        return {}
    try:
        data = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
        return data.get("skills", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def product_metrics(product: dict, ledger: dict) -> dict:
    folder_name = product["folder"]
    folder = ROOT / folder_name
    skill_md = folder / "SKILL.md"
    fm = _parse_frontmatter(skill_md)
    meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
    display_name = str(meta.get("display_name") or product["id"])

    tracked = _git_ls(folder_name)
    py_files = py_lines = test_functions = js_test_cases = 0
    for rel_posix in tracked:
        if not _rel_ok(rel_posix):
            continue
        path = ROOT / rel_posix
        if not path.is_file():
            continue
        if rel_posix.endswith((".test.mjs", ".test.js")):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            js_test_cases += sum(1 for line in text.splitlines()
                                 if JS_TEST_RE.match(line))
            continue
        if not rel_posix.endswith(".py"):
            continue
        rel = path.relative_to(folder)
        if _is_test_file(rel):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            test_functions += sum(1 for line in text.splitlines()
                                  if TEST_FUNC_RE.match(line))
        else:
            py_files += 1
            py_lines += _count_lines(path)

    package_bytes = 0
    for rel in tracked:
        full = ROOT / rel
        try:
            package_bytes += full.stat().st_size
        except OSError:
            pass

    entry = ledger.get(product["id"], {})
    return {
        "id": product["id"],
        "skill_name": product.get("skill_name", Path(folder_name).name),
        "display_name": display_name,
        "version": product.get("version", ""),
        "folder": folder_name,
        "skill_md_lines": _count_lines(skill_md),
        "description_chars": description_chars(skill_md),
        "py_files": py_files,
        "py_lines": py_lines,
        "test_functions": test_functions,
        "js_test_cases": js_test_cases,
        "package_bytes": package_bytes,
        "git_tracked_files": len(tracked),
        "core_branch_coverage": entry.get("core_branch_coverage", "未单独测量"),
        "last_real_verification": entry.get("last_real_verification", "待本机小样本实测"),
    }


def render_readme_table(metrics: list[dict]) -> str:
    lines = [
        "| 技能（目录名） | 版本 | 自动化用例数 | 核心分支覆盖率（实测口径） | 最近真实业务验收 |",
        "| :--- | :--- | ---: | :--- | :--- |",
    ]
    for m in metrics:
        tc = f"{m['test_functions']} Py"
        if m["js_test_cases"]:
            tc += f" + {m['js_test_cases']} Node"
        label = f"{m['display_name']}（`{m['skill_name']}`）"
        lines.append(
            f"| {label} | `{m['version']}` | {tc} | {m['core_branch_coverage']} | {m['last_real_verification']} |"
        )
    lines.append("")
    lines.append("> 注：上表由 `python scripts/metrics.py --sync-readme` 结合 `docs/verification-ledger.json` 自动生成，测试数统计被 Git 追踪的真实测试函数，绝不把未实测的外部业务场景计为通过。")
    return "\n".join(lines)


def sync_readme(metrics: list[dict]) -> bool:
    if not README_PATH.is_file():
        return False
    text = README_PATH.read_text(encoding="utf-8")
    if START_MARKER not in text or END_MARKER not in text:
        print(f"提示：README.md 未找到 {START_MARKER} / {END_MARKER} 标记，跳过写入")
        return False
    before, rest = text.split(START_MARKER, 1)
    _, after = rest.split(END_MARKER, 1)
    table = render_readme_table(metrics)
    updated = f"{before}{START_MARKER}\n{table}\n{END_MARKER}{after}"
    README_PATH.write_text(updated, encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成全仓指标与可选同步 README 质量看板")
    parser.add_argument("--sync-readme", action="store_true", help="同步更新 README.md 中的逐包指标表")
    args = parser.parse_args(argv)

    catalog = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))
    ledger = _load_ledger()
    products = sorted(catalog.get("products", []), key=lambda p: p["id"])
    metrics = [product_metrics(p, ledger) for p in products]

    all_tracked = _git_ls(".")
    repo_bytes = 0
    for rel in all_tracked:
        try:
            repo_bytes += (ROOT / rel).stat().st_size
        except OSError:
            pass

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "git_tracked_files": len(all_tracked),
        "repo_bytes_tracked": repo_bytes,
        "totals": {
            "description_chars": sum(m["description_chars"] for m in metrics),
            "py_lines": sum(m["py_lines"] for m in metrics),
            "test_functions": sum(m["test_functions"] for m in metrics),
            "js_test_cases": sum(m["js_test_cases"] for m in metrics),
        },
        "products": metrics,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    print(f"写出 {OUT_PATH.relative_to(ROOT).as_posix()}：{len(metrics)} 个产品，"
          f"{len(all_tracked)} 个追踪文件")
    if args.sync_readme:
        if sync_readme(metrics):
            print("已同步 README.md 逐包质量看板")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
