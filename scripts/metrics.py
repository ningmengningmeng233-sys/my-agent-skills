#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""基线指标脚本（仅标准库）：运行后写出 docs/metrics.json。

口径：
- 技能清单取自 catalog.json 的 products；
- description_chars：SKILL.md frontmatter 里 description 的字符数（优先 PyYAML，缺失时简单解析）；
- py_files / py_lines：非测试 .py 文件（路径含 test、或位于 测试/ _审查测试/ 目录的算测试）；
- test_functions：测试文件里匹配 ``^\\s*def test_`` 的个数；
- git_tracked_files / package_bytes：``git ls-files`` 统计全部被 Git 追踪的文件（含 node_modules，
  用来衡量仓库瘦身）。
- 代码与测试指标只看 Git 追踪的文件（换机器结果一致），并排除 __pycache__、.pytest_cache、
  node_modules、.venv。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_PARTS = {"__pycache__", ".pytest_cache", "node_modules", ".venv"}
TEST_FUNC_RE = re.compile(r"^\s*def test_")
OUT_PATH = ROOT / "docs" / "metrics.json"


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


def description_chars(skill_path: Path) -> int:
    try:
        text = skill_path.read_text(encoding="utf-8")
    except OSError:
        return 0
    block = _frontmatter_block(text)
    if block is None:
        return 0
    try:
        import yaml  # 本机已装 PyYAML；缺失时退回简单解析
    except ImportError:
        return len(_fallback_description(block))
    try:
        data = yaml.safe_load(block)
    except Exception:  # noqa: BLE001
        return len(_fallback_description(block))
    if isinstance(data, dict) and isinstance(data.get("description"), str):
        return len(data["description"])
    return len(_fallback_description(block))


def product_metrics(product: dict) -> dict:
    folder_name = product["folder"]
    folder = ROOT / folder_name
    skill_md = folder / "SKILL.md"

    tracked = _git_ls(folder_name)
    py_files = py_lines = test_functions = 0
    for rel_posix in tracked:
        if not rel_posix.endswith(".py") or not _rel_ok(rel_posix):
            continue
        path = ROOT / rel_posix
        if not path.is_file():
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

    return {
        "id": product["id"],
        "folder": folder_name,
        "skill_md_lines": _count_lines(skill_md),
        "description_chars": description_chars(skill_md),
        "py_files": py_files,
        "py_lines": py_lines,
        "test_functions": test_functions,
        "package_bytes": package_bytes,
        "git_tracked_files": len(tracked),
    }


def main() -> int:
    catalog = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))
    products = sorted(catalog.get("products", []), key=lambda p: p["id"])
    metrics = [product_metrics(p) for p in products]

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
        },
        "products": metrics,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    print(f"写出 {OUT_PATH.relative_to(ROOT).as_posix()}：{len(metrics)} 个产品，"
          f"{len(all_tracked)} 个追踪文件")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
